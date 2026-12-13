"""Pipeline-to-scheduler integration with local storage and simulated CLI responses."""
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from agent_switch.mcp_server import SubagentMCP
from agent_switch.storage import Store
from agent_switch.subagents import SubagentManager
from tests.test_subagents import MemoryCipher


class PipelineNodeOrderTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        workspace = root / "paper"
        workspace.mkdir()
        self.request = {"topic": "synthetic routing test", "workspace_dir": str(workspace)}
        self.calls = []
        self.fail = set()
        self.barrier = None
        for runner in ("run_codex_cli_direct", "run_gemini_cli_direct"):
            self.enterContext(patch("agent_switch.subagents." + runner, side_effect=self._cli))
        store = Store(root / "state", cipher=MemoryCipher())
        origin = "http://127.0.0.1:0"
        self.agents = SubagentManager(
            store, Mock(), origin, allow_local_upstream=True,
            codex_home=root / "codex", gemini_home=root / "gemini",
        )
        self.addCleanup(self.agents.close)
        self.pipelines = self.agents.pipelines
        self.mcp = SubagentMCP(store, self.agents, origin, codex_home=root / "codex",
                               gemini_home=root / "gemini", devin_home=root / "devin")
        opened = self.pipelines.research.open({**self.request, "goal": "Routing"}, "codex")
        self.request.update({k: opened[k] for k in ("task_id", "lead_key")})
        # The globally preferred endpoint must never receive tasks with a narrower order.
        self.outside = self._node("Outside", "openai", 1)
        self.codex = self._node("Codex", "openai", 50)
        self.gemini = self._node("Gemini", "gemini", 80, permission="workspace_read")

    def _node(self, name, protocol, priority, permission="full_access"):
        saved = self.agents.save_endpoint({
            "name": name, "priority": priority, "protocol": protocol, "enabled": True,
            "base_url": f"http://127.0.0.1:{9000 + priority}", "api_key": "synthetic",
            "api_mode": "codex_cli" if protocol == "openai" else "gemini_cli",
            "model": "gpt-test" if protocol == "openai" else "gemini-test",
            "max_permission_mode": permission,
        })
        return "endpoint:" + saved["endpoint"]["id"]

    def _cli(self, *, node_name, prompt, **kwargs):
        self.calls.append(node_name)
        if self.barrier:
            self.barrier.wait(timeout=10)
        if node_name in self.fail:
            return {"failed": True, "http_status": 502, "error_message": "simulated failure"}
        text = "reply from " + node_name
        if "REVIEW_VERDICT_JSON" in prompt:
            text += '\n<REVIEW_VERDICT_JSON>{"verdict":"pass","blocking_issues":[]}</REVIEW_VERDICT_JSON>'
        return {"text": text, "http_status": 200}

    def _start(self, **kwargs):
        pipe, error = self.mcp._dispatch_tool("pipeline_run", {**self.request, **kwargs, "timeout_seconds": 30, "detail": True}, "codex")
        self.assertFalse(error, pipe.get("error") or pipe.get("error_message"))
        self.assertEqual(pipe["status"], "completed")
        self.assertTrue(self.pipelines._done_events[pipe["id"]].wait(5))
        return pipe

    def _stage_runs(self, pipe, index=0):
        return [self.agents.get_run(rid, include_steps=False) for rid in pipe["stages"][index]["run_ids"]]

    def test_template_order_run_override_and_step_subset(self):
        order = [self.gemini, self.codex]
        saved, error = self.mcp._dispatch_tool("pipeline_save_template", {
            "name": "ordered", "node_order": order,
            "stages": [
                {"module_id": "blueprint_spec", "preferred_protocol": "openai"},
                {"module_id": "custom_task", "permission_mode": "workspace_read", "node_order": [self.codex]},
            ],
        }, "codex")
        self.assertFalse(error, saved)
        tid = saved["template"]["id"]
        pipe = self._start(template_id=tid)
        self.assertEqual(pipe["config"]["node_order"], order)
        self.assertEqual(self._stage_runs(pipe, 1)[0]["node_order"], [self.codex])
        self.assertEqual(self.calls, ["Gemini", "Codex"])
        self.calls.clear()
        self._start(template_id=tid, node_order=order[::-1])
        self.assertEqual(self.calls, ["Codex", "Codex"])
        self.assertEqual(self.pipelines.get_template(tid)["node_order"], order)
        with self.assertRaisesRegex(ValueError, "范围以外"):
            self.pipelines.start_pipeline({**self.request, "template_id": tid, "node_order": [self.gemini]})

    def test_parallel_stage_and_dual_review_overlap_on_successive_nodes(self):
        self.barrier = threading.Barrier(2)
        order = [self.gemini, self.codex]
        pipe = self._start(node_order=order, stages=[
            {"parallel": True, "steps": [
                {"module_id": "blueprint_spec"},
                {"module_id": "custom_task", "permission_mode": "workspace_read"},
            ]},
            {"module_id": "cross_review", "review_mode": "dual_blind"},
        ])
        for idx in range(2):
            runs = self._stage_runs(pipe, idx)
            self.assertEqual([r["node_id"] for r in runs], order)
            self.assertEqual([r["node_order"] for r in runs], [order, order[::-1]])
        self.assertCountEqual(pipe["child_run_ids"], [r for stage in pipe["stages"] for r in stage["run_ids"]])

    def test_parallel_review_skips_an_unavailable_first_choice(self):
        self.barrier = threading.Barrier(2)
        order = ["unavailable", self.gemini, self.codex]
        pipe = self._start(node_order=order, stages=[{"module_id": "cross_review"}])
        self.assertEqual([r["node_id"] for r in self._stage_runs(pipe)], order[1:])

    def test_failover_retry_and_resume_never_leave_selected_nodes(self):
        self.fail.add("Codex")
        self.agents.update_pool_node({"node_id": self.gemini, "effort": "high"})
        self.agents.update_pool_node({"node_id": self.codex, "effort": "low"})
        order = [self.codex, self.gemini]
        pipe = self._start(node_order=order, stages=[{"module_id": "blueprint_spec"}])
        original = self._stage_runs(pipe)[0]
        self.assertEqual(self.calls, ["Codex", "Gemini"])
        self.assertEqual(original["node_order"], order)
        self.assertEqual(original["failover_from"], "Codex")
        self.assertEqual(original["node_id"], self.gemini)
        self.assertEqual(original["model"], "gemini-test")
        self.assertEqual(original["effort"], "high")
        old_path = Path(pipe["stages"][0]["artifacts"][0])
        old_path.write_text("previous version", encoding="utf-8")

        self.calls.clear()
        self.agents.clear_cooldown(self.codex)
        self.fail.add("Gemini")
        retried = self.agents.retry_run(original["id"])["run"]
        self.assertEqual(retried["effort"], "low")
        done = self.agents.wait([retried["id"]], timeout_seconds=15)[0]
        self.assertEqual(done["status"], "failed")
        self.assertEqual(self.calls, ["Codex", "Gemini"])
        self.calls.clear()
        self.fail.clear()
        self.agents.clear_cooldown(self.gemini)
        self.agents.update_pool_node({"node_id": self.codex, "enabled": False})
        self.pipelines.resume_pipeline(pipe["id"], from_stage=0)
        self.assertTrue(self.pipelines._done_events[pipe["id"]].wait(15))
        resumed = self.pipelines.get_pipeline(pipe["id"])
        self.assertEqual(resumed["status"], "completed", resumed.get("error_message"))
        self.assertEqual(self._stage_runs(resumed)[0]["node_order"], order)
        new_path = Path(resumed["stages"][0]["artifacts"][0])
        self.assertNotEqual(new_path, old_path)
        self.assertEqual(old_path.read_text("utf-8"), "previous version")
        self.assertEqual(new_path.read_text("utf-8"), "reply from Gemini")
        self.agents.update_pool_node({"node_id": self.gemini, "enabled": False})
        with self.assertRaisesRegex(ValueError, "未启用|不可用"):
            self.pipelines.resume_pipeline(pipe["id"])
        with self.assertRaisesRegex(ValueError, "未启用|不可用"):
            self.agents.retry_run(original["id"])
        self.assertEqual(self.calls, ["Gemini"])

    def test_duplicate_mcp_request_never_respawns_after_timeout_or_failure(self):
        args = ("codex", "subagent_spawn", {"prompt": "test"})
        fingerprint = self.mcp._spawn_fingerprint(*args)
        creator = Mock()
        for error, message in ((None, "仍在处理中"), (ValueError("first failure"), "first failure")):
            waiting = Mock()
            slot = {"ready": False, "event": waiting, "error": None}
            self.mcp._spawn_dedup[fingerprint] = slot

            def wait(timeout):
                if error:
                    self.mcp._spawn_dedup.pop(fingerprint)["error"] = error
                return bool(error)

            waiting.wait.side_effect = wait
            with self.assertRaisesRegex(ValueError, message):
                self.mcp._dedup_or_create_runs(*args, creator)
            creator.assert_not_called()

    def test_invalid_or_insufficient_selection_cannot_expand_to_global_pool(self):
        stages = [{"module_id": "code_experiment"}]
        for order in (None, self.codex, [self.codex, self.codex], [""], ["missing"]):
            with self.subTest(order=order), self.assertRaises(ValueError):
                self.pipelines.start_pipeline({**self.request, "stages": stages, "node_order": order})
        with self.assertRaisesRegex(ValueError, "范围以外"):
            self.pipelines.save_template({
                "name": "invalid", "node_order": [self.codex],
                "stages": [{"module_id": "custom_task", "node_order": [self.outside]}],
            })
        with self.assertRaisesRegex(ValueError, "权限"):
            self.agents.spawn(title="denied", prompt="write", permission_mode="full_access", node_order=[self.gemini])
        self.assertEqual(self.calls, [])
        self._start(stages=stages, node_order=["missing", self.gemini, self.codex])
        self.assertEqual(self.calls, ["Codex"])

    def test_legacy_template_keeps_protocol_preference(self):
        legacy = {"name": "legacy", "stages": [{"module_id": "blueprint_spec", "preferred_protocol": "gemini"}]}
        self.agents.store.update(lambda s: s["settings"].update(research_pipeline_templates={"old": legacy}))
        pipe = self._start(template_id="old")
        self.assertEqual(pipe["config"]["node_order"], [])
        self.assertEqual(self._stage_runs(pipe)[0]["node_order"], [])
        self.assertEqual(self.calls, ["Gemini"])
