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
            {"node_id": key, "name": key, "enabled": True, "model": "default",
             "available_models": ["default", "second"]} for key in ("a", "b")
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

    def test_skill_inheritance_is_live_and_step_selection_can_override_clear_or_reset(self):
        self.pm.subagents.list_available_skills = Mock(return_value=[
            {"name": "paper-workflow"}, {"name": "extra-tool"}])
        first = [{"name": "paper-workflow", "required": True, "modules": ["06-review/MODULE.md"]}]
        second = [{"name": "extra-tool", "required": False, "modules": ["notes.md"]}]
        research = self.pm.research
        research.configure({"task_type": "review", "policy": {"skill_bindings": first}})
        step = {"task_type": "review"}
        saved = self.pm.save_template({"name": "Review", "stages": [
            step, step, {**step, "skill_bindings": first}, {**step, "skill_bindings": []}
        ]})["template"]
        self.assertIsNone(saved["stages"][0]["steps"][0].get("skill_bindings"))

        def change_policy(*args, **kwargs):
            if self.child.call_count == 1:
                research.configure({"task_type": "review", "policy": {"skill_bindings": second}})
            return self.child.return_value

        self.child.side_effect = change_policy
        initial, live, overridden, disabled = self.dispatch(template_id=saved["id"])
        for child in (initial, overridden):
            self.assertEqual(child["skill_bindings"], first)
            self.assertEqual(child["required_skills"], ["paper-workflow"])
        self.assertEqual(live["skill_bindings"], second)
        self.assertEqual(live["skills"], ["extra-tool"])
        self.assertEqual(live["required_skills"], [])
        self.assertEqual(disabled["skills"], [])
        self.assertNotIn("skill_bindings", disabled)
        saved["stages"][2]["steps"][0]["skill_bindings"] = None
        self.pm.save_template(saved)
        self.assertEqual(self.dispatch(template_id=saved["id"])[2]["skill_bindings"], second)
        self.assertEqual(self.dispatch(stages=[{**step, "skill_bindings": first}])[0]["skill_bindings"], first)

    def test_uninstalled_optional_skills_do_not_block_and_required_skills_stop_before_dispatch(self):
        step = {"task_type": "writing"}
        missing = {"name": "missing-tool", "modules": ["example.md"]}
        self.pm.subagents.list_available_skills = Mock(return_value=[])
        for child in self.dispatch(stages=[step, {**step, "skill_bindings": [missing]}]):
            self.assertEqual(child["skills"], [])
            self.assertNotIn("skill_bindings", child)
        self.child.reset_mock()
        self.pm.research.configure({"task_type": "writing", "policy": {
            "skill_bindings": [{**missing, "required": True}]}})
        pipe = self.pm.start_pipeline({**self.request, "stages": [step]})
        result = self.pm.wait_pipeline(pipe["id"], timeout_seconds=10)
        self.assertEqual(result["status"], "failed")
        self.assertIn("missing-tool", result["error_message"])
        self.child.assert_not_called()

    def test_skill_selections_preserve_explicit_instructions_and_parallel_review_overrides(self):
        self.pm.subagents.list_available_skills = Mock(return_value=[
            {"name": "paper-workflow"}, {"name": "optional"}, {"name": "other"}])
        task = {"task_type": "review", "custom_instructions": "调用 paper-workflow 技能。"}
        self.assertEqual(self.dispatch(stages=[{**task, "skill_bindings": []}])[0]["required_skills"],
                         ["paper-workflow"])
        skill = {"name": "paper-workflow", "required": False, "modules": ["06-review/MODULE.md"]}
        saved = self.pm.save_template({"name": "Review", "stages": [{
            "module_id": "cross_review", "custom_instructions": "调用 paper-workflow 技能。不要使用 optional 技能。",
            "skill_bindings": [skill, {"name": "optional"}],
        }]})["template"]
        children = self.dispatch(template_id=saved["id"])
        self.assertEqual(len(children), 2)
        for child in children:
            self.assertEqual(child["skills"], ["paper-workflow"])
            self.assertEqual(child["required_skills"], ["paper-workflow"])
            self.assertEqual(child["skill_bindings"], [{**skill, "required": True}])
        with self.assertRaisesRegex(ValueError, "必需技能"):
            self.pm._pipeline_skills([], "禁用 paper-workflow 技能。", [{**skill, "required": True}])

    def test_focused_templates_pass_results_between_paper_and_code_workspaces(self):
        code = Path(self.request["workspace_dir"]).parent / "code"
        code.mkdir()
        templates = [t for t in self.pm.list_templates() if t["id"] != "method_paper"]
        self.assertEqual(len(templates), 5)
        for template in templates:
            with self.subTest(name=template["name"]):
                stages = template["stages"]
                self.child.side_effect = [{"id": str(i), "result_text": f"checked-result-{i}"} for i in range(len(stages))]
                children = self.dispatch(template_id=template["id"], code_workspace_dir=str(code))
                self.assertEqual(len(children), len(stages))
                for i, child in enumerate(children):
                    step = stages[i]["steps"][0]
                    self.assertIn(step["custom_instructions"], child["prompt"])
                    self.assertIn(stages[i]["title"], child["prompt"])
                    is_code = step["task_type"] in ("coding", "experiment")
                    self.assertEqual(child["workspace_dir"], str(code) if is_code else self.request["workspace_dir"])
                    self.assertEqual(child["requires_commands"], is_code)
                    if i:
                        self.assertIn(f"checked-result-{i - 1}", child["prompt"])
                    if i > 1:
                        self.assertNotIn(f"checked-result-{i - 2}", child["prompt"])

    def test_revision_follows_review_in_new_and_upgraded_method_templates(self):
        template = self.pm.get_template("method_paper")
        def types(item):
            return [stage["steps"][0]["task_type"] for stage in item["stages"]]

        self.assertEqual(types(template)[-4:], ["review", "revision", "final", "custom"])
        old = {**template, "stages": [s for s in template["stages"]
                                     if s["steps"][0]["task_type"] not in ("revision", "custom")]}
        old["stages"][-2]["steps"][0].update(custom_instructions="检查可复现性", node_order=["a"])
        self.pm.store.update(lambda s: s["settings"].update(research_pipeline_templates={
            "method_paper": old, "separate": {**old, "id": "separate"}}))
        before = self.pm.store.path.read_bytes()
        self.pm.research.configure({"task_type": "revision", "policy": {"node_order": ["b"]}})
        loaded = self.pm.get_template("method_paper")
        self.assertEqual(types(loaded), types(template)[:-1])
        self.assertEqual([s["index"] for s in loaded["stages"]], list(range(13)))
        self.assertEqual(types(self.pm.get_template("separate")), types(old))
        self.assertEqual(self.pm.store.path.read_bytes(), before)
        self.child.side_effect = [{"id": str(i), "result_text": "审稿指出缺少对照" if t == "review" else t}
                                  for i, t in enumerate(types(loaded))]
        children = self.dispatch(template_id="method_paper")
        self.assertEqual(len(children), 13)
        review, revision, final = children[-3:]
        self.assertEqual(review["node_order"], ["a"])
        self.assertIn("检查可复现性", review["prompt"])
        self.assertEqual(review["permission_mode"], "workspace_read")
        self.assertEqual(revision["node_order"], ["b"])
        self.assertEqual(revision["permission_mode"], "workspace_write")
        self.assertIn("审稿指出缺少对照", revision["prompt"])
        self.assertIn("逐条核实", revision["prompt"])
        self.assertIn("排版与最终核验", final["prompt"])
        self.pm.save_template(loaded)
        self.assertEqual(types(self.pm.get_template("method_paper")), types(loaded))
        self.pm.save_template(old)
        self.assertEqual(types(self.pm.get_template("method_paper")), types(old))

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

    def test_unpinned_template_uses_all_current_models_inside_the_run_boundary(self):
        pool = self.pm.subagents.list_pool.return_value
        pool.extend([{**pool[0], "node_id": "disabled", "enabled": False},
                     {**pool[1], "node_id": "offline", "unavailable_reason": "未安装"}])
        saved = self.pm.save_template({"name": "复核", "stages": [{"task_type": "review"}]})["template"]
        a = {"node_id": "a", "model": "default"}
        a2 = {"node_id": "a", "model": "second"}
        b = {"node_id": "b", "model": "default"}
        b2 = {"node_id": "b", "model": "second"}
        child, = self.dispatch(template_id=saved["id"])
        self.assertEqual(child["node_choices"], [a, a2, b, b2])
        child, = self.dispatch(template_id=saved["id"], node_order=["b"])
        self.assertEqual(child["node_choices"], [b, b2])
        self.pm.research.configure({"task_type": "review", "policy": {"node_choices": [b2, a2, b]}})
        child, = self.dispatch(template_id=saved["id"])
        self.assertEqual(child["node_choices"], [b2, a2, b])
        self.assertEqual(self.pm.get_template(saved["id"]), saved)
        self.pm.research.configure({"task_type": "review", "policy": None})
        child, = self.dispatch(stages=[{"task_type": "review"}])
        self.assertNotIn("node_choices", child)

    def test_shared_plan_updates_automatic_steps_and_respects_pinned_models_and_run_scope(self):
        research = self.pm.research
        a = {"node_id": "a", "model": "default"}
        alt = {"node_id": "a", "model": "second"}
        b = {"node_id": "b", "model": "second"}
        plan = research.configure({"route_plan": {"name": "Shared", "node_choices": [a, b, alt],
                                                  "task_types": ["review", "audit"]}})["route_plan_id"]
        research.configure({"task_type": "review", "policy": {"instructions": "Live review"}})
        saved = self.pm.save_template({"name": "Review and audit", "stages": [
            {"task_type": "review", "custom_instructions": "Saved review"},
            {"task_type": "audit", "custom_instructions": "Saved audit"},
            {"task_type": "review", "node_choices": [a, alt]},
        ]})["template"]

        def update_plan(*args, **kwargs):
            if self.child.call_count == 1:
                research.configure({"route_plan": {"id": plan, "name": "Shared", "node_choices": [b, alt, a]}})
            return self.child.return_value

        self.child.side_effect = update_plan
        first, second, pinned = self.dispatch(template_id=saved["id"])
        self.assertEqual(first["node_choices"], [a, b, alt])
        self.assertIn("Saved review", first["prompt"])
        self.assertNotIn("Live review", first["prompt"])
        self.assertIn("Saved audit", second["prompt"])
        self.assertEqual(second["node_choices"], [b, alt, a])
        self.assertEqual(pinned["node_choices"], [a, alt])
        self.assertEqual(self.pm.get_template(saved["id"])["stages"], saved["stages"])
        self.child.side_effect = None
        first, second, pinned = self.dispatch(template_id=saved["id"], node_order=["a"])
        self.assertEqual(first["node_choices"], [alt, a])
        self.assertEqual(second["node_choices"], [alt, a])
        self.assertEqual(pinned["node_choices"], [a, alt])
        research.configure({"route_plan": {"id": plan, "name": "Shared", "node_choices": [b]}})
        with self.assertRaisesRegex(ValueError, "许可范围|节点与模型"):
            self.pm.start_pipeline({**self.request, "template_id": saved["id"]})

    def test_template_interleaves_individual_models_and_rechecks_the_live_policy(self):
        a = {"node_id": "a", "model": "default"}
        alt = {"node_id": "a", "model": "second"}
        b = {"node_id": "b", "model": "second"}
        def policy(rows):
            self.pm.research.configure({"task_type": "review", "policy": {"node_choices": rows}})

        policy([a, alt, b])
        saved = self.pm.save_template({"name": "复核", "node_choices": [b, a, alt], "stages": [
            {"task_type": "review", "node_choices": [alt, b, a]},
            {"task_type": "review", "node_choices": [alt]},
            {"task_type": "review"},
        ]})["template"]
        loaded = self.pm.get_template(saved["id"])
        self.assertEqual(loaded["node_order"], ["b", "a"])
        self.assertEqual(loaded["node_choices"], [b, a, alt])
        self.assertNotIn("node_choices", loaded["stages"][2]["steps"][0])
        first, second, third = self.dispatch(template_id=saved["id"])
        self.assertEqual(first["node_choices"], [alt, b, a])
        self.assertEqual(first["node_order"], ["a", "b"])
        self.assertEqual(first["node_models"], {"a": "second", "b": "second"})
        self.assertEqual(second["node_choices"], [alt])
        self.assertEqual(third["node_choices"], [b, a, alt])
        policy([a, b])
        with self.assertRaisesRegex(ValueError, "节点与模型"):
            self.pm.start_pipeline({**self.request, "template_id": saved["id"]})
        policy([alt, b])
        first, second, third = self.dispatch(template_id=saved["id"])
        self.assertEqual(first["node_choices"], [alt, b])
        self.assertEqual(third["node_choices"], [b, alt])

    def test_model_selection_is_not_reset_when_the_task_policy_is_removed(self):
        rows = [{"node_id": "a", "model": "second"}]
        self.pm.research.configure({"task_type": "review", "policy": {"node_choices": rows}})
        saved = self.pm.save_template({"name": "复核", "stages": [
            {"task_type": "review", "node_choices": rows},
            {"task_type": "review", "node_choices": rows},
        ]})["template"]

        def change(*args, **kwargs):
            if self.child.call_count == 1:
                self.pm.research.configure({"task_type": "review", "policy": None})
            return self.child.return_value

        self.child.side_effect = change
        first, second = self.dispatch(template_id=saved["id"])
        for child in (first, second):
            self.assertEqual(child["node_choices"], rows)
            self.assertEqual(child["node_models"], {"a": "second"})

    def test_step_node_order_applies_after_model_filtering_and_empty_steps_fail_before_launch(self):
        a = {"node_id": "a", "model": "default"}
        alt = {"node_id": "a", "model": "second"}
        b = {"node_id": "b", "model": "default"}
        tid = self.pm.save_template({"name": "复核", "node_choices": [a, b, alt], "stages": [
            {"task_type": "review"},
            {"task_type": "review", "node_order": ["a", "b"]},
            {"task_type": "review", "node_choices": [alt]},
        ]})["template"]["id"]
        self.pm.research.configure({"task_type": "review", "policy": {"node_choices": [b, alt]}})
        first, second, last = self.dispatch(template_id=tid)
        self.assertEqual(first["node_choices"], [b, alt])
        self.assertEqual(second["node_choices"], [alt, b])
        self.assertEqual(last["node_choices"], [alt])
        self.pm.subagents.list_pool.return_value[0]["available_models"] = ["default"]
        self.child.reset_mock()
        with self.assertRaisesRegex(ValueError, "所选模型均不可用"):
            self.pm.start_pipeline({**self.request, "template_id": tid})
        self.child.assert_not_called()

    def test_template_rejects_duplicate_unavailable_and_out_of_scope_models(self):
        a = {"node_id": "a", "model": "default"}
        alt = {"node_id": "a", "model": "second"}

        def save(step, **route):
            return self.pm.save_template({"name": "test", **route, "stages": [{"task_type": "review", **step}]})

        for bad in ([], [a, a], [a, {"node_id": "a"}], [{"node_id": "a", "model": "missing"}],
                    [{"node_id": "missing", "model": "default"}]):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                save({"node_choices": bad})
        with self.assertRaises(ValueError):
            save({"node_choices": [alt], "node_order": ["b"]})
        with self.assertRaises(ValueError):
            save({"node_choices": [alt]}, node_choices=[a])
        self.pm.research.configure({"task_type": "review", "policy": {"node_order": ["a"]}})
        with self.assertRaises(ValueError):
            save({"node_choices": [alt]})
        tid = save({"node_choices": [a]})["template"]["id"]
        child, = self.dispatch(template_id=tid)
        self.assertEqual(child["node_choices"], [a])

    def test_parallel_reviewers_receive_step_notes_once_each(self):
        self.pm.research.configure({"task_type": "review", "policy": {"instructions": "策略要求"}})
        self.pm.research.configure({"route_plan": {"name": "Reviewers", "task_types": ["review"],
            "node_choices": [{"node_id": "a", "model": "second"}, {"node_id": "b", "model": "default"}]}})
        tid = self.pm.save_template({"name": "Review", "stages": [
            {"module_id": "cross_review", "custom_instructions": "并行审稿要求"},
        ]})["template"]["id"]
        children = self.dispatch(template_id=tid)
        self.assertEqual(len(children), 2)
        self.assertCountEqual([child["node_order"] for child in children], [["a", "b"], ["b", "a"]])
        for child in children:
            self.assertEqual(child["node_choices"][0]["node_id"], child["node_order"][0])
            self.assertEqual(child["prompt"].count("并行审稿要求"), 1)
            self.assertNotIn("策略要求", child["prompt"])
