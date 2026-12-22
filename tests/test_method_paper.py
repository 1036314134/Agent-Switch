"""Exercise autonomous and lead-driven runs against isolated storage and a simulated CLI."""
from __future__ import annotations

import json
from pathlib import Path
import re
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

from agent_switch import method_paper
from agent_switch.mcp_server import SubagentMCP
from agent_switch.storage import Store
from agent_switch.subagents import SubagentManager
from tests.test_subagents import MemoryCipher


PROTOCOL = {"method": "new", "benchmark": "fixture", "metric": "error",
            "aggregation": "macro", "direction": "min", "baselines": ["a", "b"]}
AGY = "app:antigravity"


def run_method_stages(manager, request):
    """One dispatch and one wait. A handoff must be visible to the caller."""
    pid = manager.start_pipeline(request)["id"]
    return manager.wait_pipeline(pid, timeout_seconds=120)


class MethodPaperTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.ws = root / "paper"
        self.ws.mkdir()
        self.code = self.ws / "code"
        self.code.mkdir()
        store = Store(root / "state", cipher=MemoryCipher())
        origin = "http://127.0.0.1:0"
        self.agents = SubagentManager(store, Mock(), origin, allow_local_upstream=True,
                                      codex_home=root / "codex", gemini_home=root / "gemini")
        self.addCleanup(self.agents.close)
        self.pm = self.agents.pipelines
        self.mcp = SubagentMCP(store, self.agents, origin, codex_home=root / "codex",
                               gemini_home=root / "gemini", devin_home=root / "devin")
        ep = self.agents.save_endpoint({
            "name": "Worker", "protocol": "openai", "api_mode": "codex_cli",
            "base_url": "http://127.0.0.1:9999", "api_key": "test", "model": "test",
            "extra_models": ["pinned"], "max_permission_mode": "workspace_write", "enabled": True,
        })["endpoint"]
        self.node = "endpoint:" + ep["id"]
        self.request = {"topic": "fixture research", "workspace_dir": str(self.ws),
                        "code_workspace_dir": str(self.code), "git_commit": False,
                        "template_id": "method_paper", "workflow": "method_paper", "manuscript_format": "markdown"}
        self.enterContext(patch("agent_switch.subagents.run_codex_cli_direct", side_effect=self._worker))
        self.pm._run_banlist_gate = Mock(return_value={"ran": True, "passed": True})
        self.calls = []
        self.decisions = []
        self.prompts = []
        self.models = []
        self.score = 1
        self.event = "complete"
        self.with_figures = True

    def _worker(self, *, prompt, model, **kwargs):
        stage = int(re.search(r"方法论文任务 (\d)/7", prompt).group(1))
        self.calls.append(stage)
        self.prompts.append(prompt)
        self.models.append(model)
        decision = self.decisions.pop(0)
        result = {"decision": decision, "summary": f"result-{decision}"}
        if stage == 1:
            result["protocol"] = PROTOCOL
        if stage == 2:
            run = re.search(r"运行标识 (\w+)", prompt).group(1)
            folder = self.code / "working" / "pipelines" / run
            folder.mkdir(parents=True, exist_ok=True)
            self.folder = folder
            self.run_id = run
            self.write_scores(3 if self.decisions and self.decisions[0] == "improve" else self.score)
            (folder / "latest.json").write_text(json.dumps({"run_id": run, "snapshot": {
                "state": "running", "stage": "evaluation", "counts": {"done": 7, "total": 10},
                "detail": "Checking", "unrelated": "private"}}), "utf-8")
            if self.event:
                self.write_event(self.event)
        if stage == 3:
            result["rank"] = 3 if decision == "improve" else 1
        if stage == 4:
            (self.ws / "paper_main.md").write_text("Draft", encoding="utf-8")
            if self.with_figures:
                (self.ws / "figure.svg").write_text("<svg/>", encoding="utf-8")
        if stage in (4, 7):
            result.update(figures=["figure.svg"])
        if stage == 5:
            result["blocking_issues"] = ["more evidence"] if decision == "revise" else []
        return {"text": f"<RESEARCH_RESULT>{json.dumps(result)}</RESEARCH_RESULT>", "http_status": 200}

    def write_scores(self, score):
        (self.folder / "scores.json").write_text(json.dumps({
            "run_id": self.run_id, "protocol": PROTOCOL, "split": "validation",
            "complete": True, "scores": {"new": score, "a": 1, "b": 2},
        }), encoding="utf-8")

    def write_event(self, value):
        (self.folder / "event.json").write_text(json.dumps({
            "run_id": self.run_id, "event_id": "event1", "state": value,
        }), encoding="utf-8")

    def execute(self, **overrides):
        return run_method_stages(self.pm, {**self.request, **overrides})

    def _enable_antigravity(self, limit="full_access"):
        self.agents.app_commands = {"antigravity": [sys.executable]}
        self.agents.update_pool_node({"node_id": AGY, "enabled": True, "max_permission_mode": limit})
        return self.enterContext(patch("agent_switch.subagents.run_agy_direct", side_effect=self._worker))

    def test_legacy_stages_combine_current_recommendations_without_retired_skills(self):
        root = self.agents.codex_home / "skills"
        for name in ("paper-workflow", "academic-research-suite", "scientific-visualization"):
            (root / name).mkdir(parents=True)
            (root / name / "SKILL.md").write_text("test skill")
        for file in ("07-literature/MODULE.md", "00-planning/MODULE.md", "01-writing/MODULE.md",
                     "02-figures/MODULE.md", "06-review/rebuttal.md"):
            path = root / "paper-workflow" / file
            path.parent.mkdir(exist_ok=True)
            path.write_text("test module")
        self.decisions = ["feasible", "ready", "first", "draft", "accept", "revised", "final"]
        pipe = self.execute()
        self.assertEqual(pipe["status"], "completed", pipe["error_message"])
        runs = [self.agents.get_run(stage["run_ids"][0]) for stage in pipe["stages"]]
        self.assertEqual([r["skills"] for r in runs], [["paper-workflow"]] * 7)
        modules = [r["skill_bindings"][0]["modules"] for r in runs]
        self.assertEqual(modules[0], ["07-literature/MODULE.md", "00-planning/MODULE.md"])
        self.assertEqual(modules[3], ["01-writing/MODULE.md", "02-figures/MODULE.md"])
        self.assertIn("06-review/rebuttal.md", modules[5])

    def test_explicit_antigravity_permissions_and_policy_models_in_legacy_workflow(self):
        agy = self._enable_antigravity()
        tpl = self.pm.get_template("method_paper", legacy_method=True)
        tpl["node_order"] = [AGY]
        for number in (2, 4, 6, 7):
            tpl["stages"][number - 1]["steps"][0].update(
                permission_mode="full_access", node_order=[AGY], node_models={AGY: f"model-{number}"})
        self.pm.save_template(tpl)
        for key in ("experiment", "writing", "final"):
            self.pm.research.configure({"task_type": key, "policy": {
                "node_order": [AGY], "node_models": {AGY: f"model-{key}"}, "permission_mode": "full_access",
            }})
        self.decisions = ["feasible", "ready", "first", "draft", "accept", "revised", "final"]
        pipe = self.execute()
        self.assertEqual(pipe["status"], "completed", pipe["error_message"])
        self.assertEqual(agy.call_count, 7)
        for number, call in enumerate(agy.call_args_list, 1):
            command_stage = number in (2, 4, 6, 7)
            self.assertEqual(call.kwargs["permission_mode"], "full_access" if command_stage else "workspace_read")
            self.assertEqual(Path(call.kwargs["workspace_dir"]), self.code if number in (2, 3) else self.ws)
            if command_stage:
                self.assertEqual(call.kwargs["model"], "model-" + pipe["stages"][number - 1]["steps"][0]["task_type"])
            run = self.agents.get_run(pipe["stages"][number - 1]["run_ids"][0])
            self.assertEqual(run["node_order"], [AGY])
            self.assertEqual(run["requires_commands"], command_stage)

    def test_no_implicit_antigravity_elevation_or_shared_full_access(self):
        agy = self._enable_antigravity()
        self.agents.update_pool_node({"node_id": self.node, "max_permission_mode": "full_access"})
        for number, mode, order in (
            (1, "full_access", [AGY]), (3, "full_access", [AGY]), (5, "full_access", [AGY]),
            (2, None, [AGY]), (7, "invalid", [AGY]), (2, "workspace_write", [AGY]),
            (2, "full_access", []), (4, "full_access", [self.node]), (6, "full_access", [AGY, self.node]),
        ):
            stages = self.pm.get_template("method_paper", legacy_method=True)["stages"]
            step = stages[number - 1]["steps"][0]
            step["node_order"] = order
            if mode is None:
                del step["permission_mode"]
            else:
                step["permission_mode"] = mode
            with self.subTest(number=number, mode=mode, order=order), self.assertRaises(ValueError):
                self.pm.start_pipeline({**self.request, "stages": stages})
        agy.assert_not_called()
        self.assertFalse(self.calls)

    def test_antigravity_cap_rechecked_at_start_and_resume_without_failover(self):
        agy = self._enable_antigravity("workspace_write")
        self.agents.update_pool_node({"node_id": self.node, "max_permission_mode": "full_access"})
        stages = self.pm.get_template("method_paper", legacy_method=True)["stages"]
        stages[0]["steps"][0]["node_order"] = [self.node]
        stages[1]["steps"][0].update(permission_mode="full_access", node_order=[AGY])
        with self.assertRaises(ValueError):
            self.pm.start_pipeline({**self.request, "stages": stages})
        self.agents.update_pool_node({"node_id": AGY, "max_permission_mode": "full_access"})
        self.decisions = ["feasible"]
        pipe = self.execute(stages=stages, node_order=[AGY, self.node], execution_mode="stage_by_stage")
        self.assertEqual(pipe["status"], "awaiting_agent", pipe["error_message"])
        handoff = pipe["artifacts"]["research"]["handoff_id"]
        self.agents.update_pool_node({"node_id": AGY, "max_permission_mode": "workspace_write"})
        with self.assertRaises(ValueError):
            self.pm.resume_pipeline(pipe["id"], handoff_id=handoff)
        agy.assert_not_called()
        self.agents.update_pool_node({"node_id": AGY, "max_permission_mode": "full_access"})
        agy.side_effect = [{"failed": True, "http_status": 502, "error_message": "offline"}]
        self.pm.resume_pipeline(pipe["id"], handoff_id=handoff)
        result = self.pm.wait_pipeline(pipe["id"], timeout_seconds=10)
        self.assertEqual(result["status"], "failed")
        self.assertIn("offline", result["error_message"])
        agy.assert_called_once()
        self.assertEqual(self.calls, [1])

    def test_both_loops_and_review_supplement_return_to_open_revision(self):
        self.decisions = ["feasible", "ready", "improve", "monitor", "first", "draft",
                          "revise", "supplement", "ready", "first", "revised", "accept", "revised", "final"]
        stages = self.pm.get_template("method_paper", legacy_method=True)["stages"]
        stages[4]["steps"][0].update(node_order=[self.node], node_models={self.node: "pinned"})
        self.pm.research.configure({"task_type": "review", "policy": {
            "node_order": [self.node], "node_models": {self.node: "pinned"},
        }})
        pipe = self.execute(stages=stages)
        self.assertEqual(pipe["status"], "completed", pipe["error_message"])
        self.assertEqual(pipe["config"]["execution_mode"], "autonomous")
        self.assertNotIn("handoff_id", pipe["artifacts"]["research"])
        self.assertEqual(self.calls, [1, 2, 3, 2, 3, 4, 5, 6, 2, 3, 6, 5, 6, 7])
        self.assertEqual([m for m, st in zip(self.models, self.calls) if st == 5], ["pinned", "pinned"])
        self.assertIn("result-improve", self.prompts[3])
        self.assertIn("result-supplement", self.prompts[8])
        self.assertIn("watch.py", self.prompts[1])
        state = pipe["artifacts"]["research"]
        self.assertEqual((state["experiment_round"], state["review_round"], state["rank"]), (3, 2, 1))
        self.assertEqual(pipe["completed_stages"], 7)
        self.assertEqual(len(pipe["child_run_ids"]), 14)
        self.assertEqual(len({h["path"] for h in state["history"]}), 14)
        self.assertTrue(all(Path(h["path"]).is_file() for h in state["history"]))
        self.pm._run_banlist_gate.assert_called_once()

    def test_mcp_default_wait_runs_to_completion_without_intermediate_handoffs(self):
        self.decisions = ["feasible", "ready", "first", "draft", "accept", "revised", "final"]
        opened = self.pm.research.open({**self.request, "goal": "Verify"}, "codex")
        credentials = {k: opened[k] for k in ("task_id", "lead_key")}
        with patch.object(self.pm, "resume_pipeline", wraps=self.pm.resume_pipeline) as resume:
            done, err = self.mcp._dispatch_tool("pipeline_run", {**self.request, **credentials}, "codex")
        self.assertFalse(err, done)
        self.assertEqual(done["status"], "completed")
        self.assertTrue(done["all_done"])
        self.assertNotIn("handoff_id", done)
        self.assertEqual(done["last_result"]["decision"], "final")
        self.assertEqual(self.calls, list(range(1, 8)))
        self.assertEqual(self.pm.research.get(opened["task_id"])["status"], "lead")
        resume.assert_not_called()

    def test_legacy_method_run_still_requires_a_fresh_handoff(self):
        self.decisions = ["feasible", "ready"]
        plan = self.execute(execution_mode="stage_by_stage")
        self.assertEqual(plan["status"], "awaiting_agent")
        handoff = plan["artifacts"]["research"]["handoff_id"]
        config = plan["config"]
        config.pop("execution_mode")
        self.pm._save_pipeline_state(plan["id"], config_json=config)
        self.pm.resume_pipeline(plan["id"], handoff_id=handoff)
        result = self.pm.wait_pipeline(plan["id"], timeout_seconds=30)
        self.assertEqual(result["status"], "awaiting_agent", result["error_message"])
        self.assertNotEqual(result["artifacts"]["research"]["handoff_id"], handoff)
        self.assertEqual(self.calls, [1, 2])

    def test_mcp_wait_handoff_replay_guard_and_lead_only_resume(self):
        self.decisions = ["feasible", "ready", "first", "draft", "accept", "revised", "final"]
        opened = self.pm.research.open({**self.request, "goal": "Verify"}, "codex")
        credentials = {k: opened[k] for k in ("task_id", "lead_key")}
        self.request.update(credentials, execution_mode="stage_by_stage")
        plan, err = self.mcp._dispatch_tool("pipeline_run", self.request, "codex")
        self.assertFalse(err, plan)
        self.assertEqual(plan["status"], "awaiting_agent")
        self.assertFalse(plan["all_done"])
        self.assertEqual(plan["last_result"]["decision"], "feasible")
        self.assertEqual(self.calls, [1])
        duplicate, _ = self.mcp._dispatch_tool("pipeline_run", self.request, "codex")
        self.assertEqual(plan["id"], duplicate["id"])
        resume = {**credentials, "pipeline_id": plan["id"], "handoff_id": plan["handoff_id"], "steering_note": "reuse seed 57"}
        _, error = self.mcp._dispatch_tool("pipeline_resume", {**resume, "from_stage": 6}, "codex")
        self.assertTrue(error)
        next_task, err = self.mcp._dispatch_tool("pipeline_resume", resume, "codex")
        self.assertFalse(err, next_task)
        self.assertIn("reuse seed 57", self.prompts[-1])
        self.assertEqual(self.calls, [1, 2])
        self.assertEqual(next_task["rank"], 1)
        _, error = self.mcp._dispatch_tool("pipeline_resume", resume, "codex")
        self.assertTrue(error)
        self.assertEqual(self.calls, [1, 2])
        done, err = self.mcp._dispatch_tool("pipeline_resume", {
            **resume, "handoff_id": next_task["handoff_id"], "auto_continue": True,
        }, "codex")
        self.assertTrue(err)
        done = next_task
        for _ in range(5):
            done, err = self.mcp._dispatch_tool("pipeline_resume", {
                **resume, "handoff_id": done["handoff_id"],
            }, "codex")
            self.assertFalse(err, done)
        self.assertTrue(done["all_done"])
        self.assertEqual(done["status"], "completed")
        self.assertEqual(self.calls, list(range(1, 8)))

    def test_caps_and_rank_mismatch_stop_before_writing_or_finalizing(self):
        self.decisions = ["feasible", "ready", "improve"]
        result = self.execute(max_experiment_rounds=1)
        self.assertIn("实验上限", result["error_message"])
        self.assertEqual(self.calls, [1, 2, 3])
        self.decisions = ["feasible", "ready", "first"]
        self.score = 3
        self.assertIn("排名不一致", self.execute()["error_message"])
        self.assertNotIn(4, self.calls)
        self.score = 1
        self.decisions = ["feasible", "ready", "first", "draft", "revise", "revised"]
        self.assertIn("审稿上限", self.execute(max_review_rounds=1)["error_message"])
        self.assertNotIn(7, self.calls)

    def test_monitor_interrupt_reconnect_and_no_repeat_experiment(self):
        self.event = "interrupted"
        self.decisions = ["feasible", "monitor", "first"]
        plan = self.execute(execution_mode="stage_by_stage")
        self.pm.resume_pipeline(plan["id"], handoff_id=plan["artifacts"]["research"]["handoff_id"])
        result = self.pm.wait_pipeline(plan["id"], timeout_seconds=30)
        self.assertEqual(result["status"], "failed")
        self.assertIn("interrupted", result["error_message"])
        self.assertEqual(self.calls, [1, 2])
        self.write_event("complete")
        self.pm.resume_pipeline(result["id"])
        done = self.pm.wait_pipeline(result["id"], timeout_seconds=10)
        self.assertEqual(done["status"], "awaiting_agent", done["error_message"])
        self.assertEqual(done["artifacts"]["research"]["experiment_round"], 1)
        self.assertEqual(self.calls, [1, 2])
        self.write_scores(0.5)
        self.pm.resume_pipeline(result["id"], handoff_id=done["artifacts"]["research"]["handoff_id"])
        changed = self.pm.wait_pipeline(result["id"], timeout_seconds=10)
        self.assertIn("验收后发生变化", changed["error_message"])
        self.assertEqual(self.calls, [1, 2])

    def test_cancellation_during_silent_supervision(self):
        self.event = None
        self.decisions = ["feasible", "monitor"]
        pid = self.pm.start_pipeline(self.request)["id"]
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if self.pm.get_pipeline(pid)["artifacts"]["research"].get("monitor"):
                break
            time.sleep(.05)
        state = self.pm.get_pipeline(pid)["artifacts"]["research"]
        self.assertEqual(state["experiment_pending"], "monitor")
        self.assertEqual(state["monitor"]["counts"], {"done": 7, "total": 10})
        self.assertEqual(state["monitor"]["stage"], "evaluation")
        self.assertNotIn("unrelated", state["monitor"])
        self.pm.cancel_pipeline(pid)
        self.assertEqual(self.pm.wait_pipeline(pid, timeout_seconds=10)["status"], "cancelled")
        self.assertEqual(self.calls, [1, 2])

    def test_malformed_evidence_and_missing_paper_files_fail_closed(self):
        self.decisions = ["blocked"]
        self.assertIn("受阻", self.execute()["error_message"])
        self.with_figures = False
        self.decisions = ["feasible", "ready", "first", "draft"]
        self.assertIn("图文件", self.execute()["error_message"])
        self.assertNotIn(5, self.calls)
        self.with_figures = True
        self.pm._run_banlist_gate.return_value = {"ran": False}
        self.decisions = ["feasible", "ready", "first", "draft", "accept", "revised", "final"]
        self.assertIn("术语检查", self.execute()["error_message"])
        for data in (None, {}, {"decision": "accept", "summary": "x", "blocking_issues": ["x"]}):
            with self.assertRaises(ValueError):
                method_paper.decode_result(data, 4)

    def test_protocol_coverage_and_metric_direction(self):
        state = {"run_id": "one", "protocol": {**PROTOCOL, "direction": "max"}}
        obj = {**state, "split": "validation", "complete": True, "scores": {"new": 2, "a": 1, "b": 3}}
        self.assertEqual(method_paper.rank_scores(obj, state), 2)
        for changes in ({"scores": {"new": 9}}, {"split": "test"}, {"protocol": PROTOCOL}, {"complete": False},
                        {"scores": {"new": float("nan"), "a": 2, "b": 3}}, {"run_id": "other"}):
            with self.assertRaises(ValueError):
                method_paper.rank_scores({**obj, **changes}, state)

    def test_settings_and_workflow_boundaries(self):
        for data in ({"auto_continue": True}, {"max_review_rounds": 0}, {"git_commit": "false"}, {"monitor_minutes": -1},
                     {"execution_mode": "unknown"}, {"execution_mode": True},
                     {"workflow": "custom"}, {"stages": [{"module_id": "custom_task"}]},
                     {"max_experiment_rounds": 101}, {"git_commit": True}):
            with self.subTest(data=data), self.assertRaises(ValueError):
                self.pm.start_pipeline({**self.request, **data})
        self.assertEqual(self.calls, [])
