"""Check requirements and model selection at the final child-dispatch boundary."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock

from agent_switch import method_paper
from agent_switch.storage import Store
from agent_switch.subagents import SubagentManager
from tests.test_subagents import MemoryCipher


class PipelinePolicyDispatchTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        paper = root / "paper"
        paper.mkdir()
        agents = SubagentManager(Store(root / "data", cipher=MemoryCipher()), Mock(), "http://127.0.0.1:0",
                                 codex_home=root / "codex", gemini_home=root / "gemini")
        self.addCleanup(agents.close)
        agents.list_pool = Mock(return_value=[
            {"node_id": key, "enabled": True, "available_models": ["default", "second"]} for key in ("a", "b")
        ])
        self.pm = agents.pipelines
        self.child = self.pm._run_child = Mock(return_value={"id": "child", "result_text": "ok"})
        task = self.pm.research.open({"workspace_dir": str(paper), "goal": "Check", "resources": "CPU only"}, "codex")
        self.request = {"workspace_dir": str(paper), "task_id": task["task_id"], "topic": "Check"}

    def dispatch(self, **fields):
        self.child.reset_mock()
        pipe = self.pm.start_pipeline({**self.request, **fields})
        result = self.pm.wait_pipeline(pipe["id"], timeout_seconds=10)
        self.assertIn(result["status"], ("completed", "completed_with_warnings"), result.get("error_message"))
        return [call.kwargs for call in self.child.call_args_list]

    def test_starter_tracks_live_types_until_saved_and_preserves_legacy_takeover(self):
        legacy = method_paper.template()
        legacy["stages"][5]["steps"][0].update(node_order=["b"], custom_instructions="旧版返修")
        self.pm.store.update(lambda s: s["settings"].update(research_pipeline_templates={"method_paper": legacy}))
        research = self.pm.research
        key = research.configure({"type_definition": {"name": "论文图设计复核"}})["task_type"]
        research.configure({"task_type": "polish", "policy": {"node_order": ["a"], "instructions": "只润色"}})
        order = list(reversed(research.types()))
        research.configure({"type_order": order})
        starter = self.pm.get_template("method_paper")
        self.assertEqual([st["title"] for st in starter["stages"]], [t["name"] for t in research.type_list()])
        self.assertEqual([st["steps"][0]["task_type"] for st in starter["stages"]], order)
        self.assertTrue(all(st["steps"][0]["module_id"] == "custom_task" for st in starter["stages"]))
        polish = starter["stages"][order.index("polish")]["steps"][0]
        self.assertEqual(polish["custom_instructions"], "只润色")
        self.assertEqual(polish["node_order"], [])
        self.pm.save_template({**starter, "stages": [{"task_type": key}, {"task_type": "polish"}]})
        research.configure({"type_order": order[::-1]})
        research.configure({"task_type": "polish", "policy": {"node_order": ["a"], "instructions": "新要求"}})
        first, second = self.dispatch(template_id="method_paper")
        self.assertIn("论文图设计", first["prompt"])
        self.assertIn("只润色", second["prompt"])
        self.assertNotIn("新要求", second["prompt"])
        self.assertEqual(second["node_order"], ["a"])
        restored = self.pm.get_template("method_paper", legacy_method=True)
        self.assertEqual(restored["stages"][5]["steps"][0]["custom_instructions"], "旧版返修")
        self.pm.save_template({**restored, "monitor_minutes": 45})
        self.assertEqual(self.pm.get_template("method_paper", legacy_method=True)["monitor_minutes"], 45)
        self.assertEqual(len(self.pm.get_template("method_paper")["stages"]), 2)

    def test_saved_legacy_model_overrides_are_ignored_even_if_the_old_node_was_removed(self):
        template = {"name": "旧模板", "stages": [{"module_id": "custom_task", "task_type": "review",
                    "custom_instructions": "", "node_models": {"removed": "obsolete"}}]}
        self.pm.store.update(lambda s: s["settings"].update(research_pipeline_templates={"old": template}))
        self.pm.research.configure({"task_type": "review", "policy": {
            "instructions": "策略要求", "node_order": ["b"], "node_models": {"b": "second"}}})
        child, = self.dispatch(template_id="old")
        self.assertNotIn("策略要求", child["prompt"])
        self.assertEqual(child["node_models"], {"b": "second"})
        child, = self.dispatch(stages=[{"module_id": "review"}])
        self.assertIn("策略要求", child["prompt"])

    def test_template_uses_saved_notes_including_blank_and_live_model_choices(self):
        step = {"task_type": "polish", "node_order": ["a", "b"], "node_models": {"a": "second"}}
        tid = self.pm.save_template({"name": "Polish", "stages": [
            {"title": "摘要复核", "steps": [{**step, "custom_instructions": "模板要求"}]},
            {**step, "custom_instructions": ""},
        ]})["template"]["id"]
        choices = [{"node_id": "a", "model": "default"}, {"node_id": "b", "model": "second"},
                   {"node_id": "a", "model": "second"}]
        self.pm.research.configure({"task_type": "polish", "policy": {
            "instructions": "策略要求", "node_choices": choices,
        }})
        first, second = self.dispatch(template_id=tid)
        self.assertEqual(first["prompt"].count("模板要求"), 1)
        self.assertIn("论文语言润色", first["prompt"])
        self.assertIn("摘要复核", first["prompt"])
        self.assertNotIn("M9", first["title"])
        self.assertNotIn("模板要求", second["prompt"])
        for child in (first, second):
            self.assertNotIn("策略要求", child["prompt"])
            self.assertIn("CPU only", child["prompt"])
            self.assertEqual(child["node_choices"], choices)
        # The second step already has the initial model pins in the running pipeline.
        def clear_policy(*args, **kwargs):
            if self.child.call_count == 1:
                self.pm.research.configure({"task_type": "polish", "policy": None})
            return self.child.return_value

        self.child.side_effect = clear_policy
        first, second = self.dispatch(template_id=tid)
        self.assertEqual(first["node_choices"], choices)
        self.assertEqual(second["node_models"], {})
        self.assertNotIn("node_choices", second)

    def test_temporary_steps_use_policy_before_inline_notes_and_models(self):
        step = {"task_type": "review", "node_order": ["a"], "node_models": {"a": "second"},
                "custom_instructions": "临时说明"}
        self.pm.research.configure({"task_type": "review", "policy": {
            "instructions": "策略要求", "node_order": ["a"],
        }})
        child, = self.dispatch(stages=[step])
        self.assertEqual(child["prompt"].count("策略要求"), 1)
        self.assertNotIn("临时说明", child["prompt"])
        self.assertEqual(child["node_models"], {})
        self.assertEqual(child["node_choices"], [{"node_id": "a", "model": ""}])
        self.pm.research.configure({"task_type": "review", "policy": None})
        child, = self.dispatch(stages=[step])
        self.assertEqual(child["prompt"].count("临时说明"), 1)
        self.assertEqual(child["node_models"], {"a": "second"})

    def test_parallel_reviewers_receive_step_notes_once_each(self):
        self.pm.research.configure({"task_type": "review", "policy": {"instructions": "策略要求"}})
        tid = self.pm.save_template({"name": "Review", "stages": [
            {"module_id": "cross_review", "custom_instructions": "并行审稿要求"},
        ]})["template"]["id"]
        children = self.dispatch(template_id=tid)
        self.assertEqual(len(children), 2)
        for child in children:
            self.assertEqual(child["prompt"].count("并行审稿要求"), 1)
            self.assertNotIn("策略要求", child["prompt"])
