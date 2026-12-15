"""Existing-paper runs against an isolated scheduler and simulated local CLI."""
from __future__ import annotations

from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import sqlite3
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from agent_switch.mcp_server import SubagentMCP
from agent_switch.storage import Store
from agent_switch.subagents import SubagentManager
from tests.test_subagents import MemoryCipher
from tests.test_method_paper import run_method_stages


FOCUSED = {"objective": "Measure the ablation effect", "checks": ["ablation"]}
RANKED = {"method": "ours", "benchmark": "fixture", "metric": "error",
          "aggregation": "mean", "direction": "min", "baselines": ["base"]}


class PaperTakeoverTests(unittest.TestCase):
    def setUp(self):
        scratch = Path(__file__).resolve().parents[1] / ".test-tmp"
        scratch.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(dir=scratch)
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.ws = root / "paper"
        self.main = self.ws / "稿件" / "existing.md"
        self.main.parent.mkdir(parents=True)
        self.original = b"# Existing manuscript\r\nOriginal text.\r\n"
        self.main.write_bytes(self.original)
        self.fig = self.ws / "plot.svg"
        self.fig.write_bytes(b"<svg/>")
        self.code = self.ws / "code"
        self.code.mkdir()
        self.request = {
            "template_id": "method_paper", "topic": "Improve only the requested parts",
            "start_mode": "existing", "takeover_scopes": ["auto"], "git_commit": False,
            "workspace_dir": str(self.ws), "code_workspace_dir": str(self.code),
            "manuscript_format": "markdown", "manuscript_filename": "稿件/existing.md",
        }
        store = Store(root / "state", cipher=MemoryCipher())
        origin = "http://127.0.0.1:0"
        homes = {"codex_home": root / "codex", "gemini_home": root / "gemini"}
        # Keep task and handoff state across worker threads without a disk sync for every event.
        db = sqlite3.connect(":memory:", check_same_thread=False)
        db.row_factory = sqlite3.Row
        self.addCleanup(db.close)
        lock = threading.Lock()

        class MemoryManager(SubagentManager):
            @contextmanager
            def _connect(self):
                with lock, db:
                    yield db

        agents = MemoryManager(store, Mock(), origin, allow_local_upstream=True, **homes)
        self.addCleanup(agents.close)
        self.pm = agents.pipelines
        self.mcp = SubagentMCP(store, agents, origin, **homes, devin_home=root / "devin")
        agents.save_endpoint({
            "name": "Editor", "protocol": "openai", "api_mode": "codex_cli",
            "base_url": "http://127.0.0.1:9999", "api_key": "test", "model": "test",
            "max_permission_mode": "workspace_write", "enabled": True,
        })
        self.pm._run_banlist_gate = Mock(return_value={"ran": True, "passed": True})
        self.enterContext(patch("agent_switch.subagents.run_codex_cli_direct", side_effect=self.worker))
        self.calls, self.prompts = [], []
        self.actions = ["text"]
        self.figures = [self.fig.name]
        self.protocol = FOCUSED
        self.decisions = ["assessed", "updated", "accept", "revised", "final"]
        self.evidence = self.code / "ablation.csv"
        self.score_override = {}
        self.on_stage = {}

    def worker(self, *, prompt, workspace_dir, permission_mode, **kwargs):
        number = int(re.search(r"方法论文任务 (\d)/7", prompt).group(1))
        self.calls.append(number)
        self.prompts.append(prompt)
        self.assertEqual(Path(workspace_dir), self.code if number in (2, 3) else self.ws)
        self.assertEqual(permission_mode, "workspace_read" if number in (1, 3, 5) else "workspace_write")
        decision = self.decisions.pop(0)
        result = {"decision": decision, "summary": f"fixture-{decision}", "files": []}
        if number == 1:
            result.update(actions=self.actions, figures=self.figures)
            if "experiments" in self.actions:
                result["protocol"] = self.protocol
        elif number == 2:
            self.write_experiment(prompt)
        elif number == 3 and self.protocol == RANKED:
            result["rank"] = 1
        elif number == 4:
            if "figures" in self.actions:
                self.fig.write_bytes(b"<svg><title>Improved</title></svg>")
            if self.actions != ["figures"]:
                self.main.write_bytes(self.original + b"Updated.\n")
                result["files"] = [str(self.main)]
            result["figures"] = self.figures
        elif number == 5:
            result["blocking_issues"] = ["Missing evidence"] if decision == "revise" else []
        elif number in (6, 7):
            result["figures"] = self.figures
            if decision == "supplement":
                result["protocol"] = self.protocol
        if number in self.on_stage:
            self.on_stage[number](result)
        return {"text": f"<RESEARCH_RESULT>{json.dumps(result)}</RESEARCH_RESULT>", "http_status": 200}

    def write_experiment(self, prompt):
        run_id = re.search(r"运行标识 (\w+)", prompt).group(1)
        folder = self.code / "working" / "pipelines" / run_id
        folder.mkdir(parents=True, exist_ok=True)
        self.evidence.write_text("ablation\n0.2\n", encoding="utf-8")
        scores = {"run_id": run_id, "complete": True, "protocol": self.protocol}
        if self.protocol == RANKED:
            scores.update(split="validation", scores={"ours": 0.2, "base": 0.2})
        else:
            scores.update(observations={"ablation": 0.2}, evidence=[self.evidence.name])
        scores.update(self.score_override)
        (folder / "scores.json").write_text(json.dumps(scores), "utf-8")
        (folder / "event.json").write_text(
            json.dumps({"run_id": run_id, "event_id": "done", "state": "complete"}), "utf-8")

    def execute(self, *, expected="completed", **overrides):
        done = run_method_stages(self.pm, {**self.request, **overrides})
        self.assertEqual(done["status"], expected, done["error_message"])
        return done

    def test_auto_mcp_handoff_skips_ranking_and_preserves_nested_original(self):
        self.figures = []
        opened = self.pm.research.open({**self.request, "goal": "Take over"}, "codex")
        credentials = {k: opened[k] for k in ("task_id", "lead_key")}
        self.request.update(credentials, execution_mode="stage_by_stage")
        first, err = self.mcp._dispatch_tool("pipeline_run", self.request, "codex")
        self.assertFalse(err, first)
        self.assertEqual(first["status"], "awaiting_agent")
        self.assertEqual(first["current_stage_idx"], 3)
        self.assertEqual(self.calls, [1])
        self.assertEqual(self.main.read_bytes(), self.original)
        reply = first
        for _ in range(4):
            reply, err = self.mcp._dispatch_tool("pipeline_resume", {
                **credentials, "pipeline_id": first["id"], "handoff_id": reply["handoff_id"],
                "steering_note": "Keep the abstract",
            }, "codex")
            self.assertFalse(err, reply)
        self.assertEqual(reply["status"], "completed")
        self.assertEqual(self.calls, [1, 4, 5, 6, 7])
        self.assertIn("Keep the abstract", self.prompts[1])
        pipe = self.pm.get_pipeline(first["id"])
        self.assertEqual([s["status"] for s in pipe["stages"][1:3]], ["skipped", "skipped"])
        self.assertEqual(pipe["artifacts"]["research"]["experiment_round"], 0)
        self.assertEqual(Path(pipe["artifacts"]["manuscript_path"]), self.main)
        self.assertEqual(Path(pipe["artifacts"]["original_manuscript_path"]).read_bytes(), self.original)
        self.assertTrue(self.main.read_bytes().endswith(b"Updated.\n"))
        self.assertFalse((self.ws / self.main.name).exists())
        self.pm._run_banlist_gate.assert_called_once()

    def test_figure_only_ignores_unavailable_experiment_routes_and_preserves_text(self):
        self.pm.research.configure({"task_type": "experiment", "policy": {"permission_mode": "workspace_read"}})
        self.actions = ["figures"]
        stages = self.pm.get_template("method_paper", legacy_method=True)["stages"]
        stages[1]["steps"][0].update(permission_mode="full_access", node_order=["app:antigravity"])
        stages[2]["steps"][0]["node_order"] = ["disabled"]
        self.execute(takeover_scopes=self.actions, stages=stages)
        self.assertEqual(self.calls, [1, 4, 5, 6, 7])
        self.assertEqual(self.main.read_bytes(), self.original)
        self.assertIn(b"Improved", self.fig.read_bytes())

    def test_nested_latex_and_local_commit_keep_the_original_paths(self):
        self.main = self.main.with_suffix(".tex")
        self.main.write_bytes(self.original)
        pdf = self.main.with_suffix(".pdf")
        self.on_stage[7] = lambda result: pdf.write_bytes(b"%PDF-1.4")
        with patch("agent_switch.research_pipeline.ResearchGit") as git:
            git.return_value.baseline.return_value = {}
            git.return_value.commit.side_effect = lambda title, files: ["a" * 40] if files else []
            done = self.execute(takeover_scopes=self.actions, git_commit=True, manuscript_format="latex",
                                manuscript_filename="稿件/existing.tex")
        self.assertEqual(Path(done["artifacts"]["pdf_path"]), pdf)
        committed = [c.args[1] for c in git.return_value.commit.call_args_list if c.args[1]]
        self.assertEqual(committed, [[str(self.main)]])
        history = done["artifacts"]["research"]["history"]
        self.assertEqual([h["stage"] for h in history if h["commits"]], [4])

    def test_review_and_focused_experiment_repeat_without_rank_and_return_to_original(self):
        self.actions = ["text", "review", "experiments"]
        self.decisions = ["assessed", "ready", "improve", "monitor", "verified",
                          "updated", "revise", "revised", "accept", "revised", "final"]
        feedback = "Reviewer 2 asks for an ablation"
        done = self.execute(takeover_scopes=self.actions, review_feedback=feedback)
        self.assertEqual(self.calls, [1, 2, 3, 2, 3, 4, 5, 6, 5, 6, 7])
        self.assertIn(feedback, self.prompts[0])
        self.assertIn("watch.py", self.prompts[1])
        research = done["artifacts"]["research"]
        self.assertEqual((research["experiment_round"], research["review_round"]), (2, 2))
        self.assertIsNone(research.get("rank"))
        self.assertEqual(self.fig.read_bytes(), b"<svg/>")

    def test_existing_ranked_experiment_still_verifies_the_comparison(self):
        self.actions = ["experiments"]
        self.protocol = RANKED
        self.decisions[1:1] = ["ready", "first"]
        done = self.execute(takeover_scopes=self.actions)
        self.assertEqual(self.calls, list(range(1, 8)))
        self.assertEqual(done["artifacts"]["research"]["rank"], 1)

    def test_auto_can_supplement_after_review_then_resume_open_revision(self):
        self.decisions = ["assessed", "updated", "revise", "supplement", "ready",
                          "verified", "revised", "accept", "revised", "final"]
        done = self.execute()
        self.assertEqual(self.calls, [1, 4, 5, 6, 2, 3, 6, 5, 6, 7])
        self.assertEqual(done["artifacts"]["research"]["experiment_round"], 1)
        self.assertEqual([s["status"] for s in done["stages"][1:3]], ["completed", "completed"])

    def test_supplement_cannot_overwrite_previously_accepted_evidence(self):
        self.actions = ["experiments"]
        self.decisions = ["assessed", "ready", "verified", "updated", "revise", "supplement", "ready"]

        def overwrite(result):
            if self.calls.count(2) == 2:
                self.evidence.write_bytes(b"overwrote the original measurements")

        self.on_stage[2] = overwrite
        failed = self.execute(expected="failed")
        self.assertEqual(self.calls, [1, 2, 3, 4, 5, 6, 2])
        self.assertIn("原始证据", failed["error_message"])

    def test_old_pdf_cannot_pass_after_figure_only_revision(self):
        self.actions = ["figures"]
        self.main = self.main.with_suffix(".tex")
        self.main.write_bytes(self.original)
        old_pdf = self.main.with_suffix(".pdf")
        old_pdf.write_bytes(b"%PDF-1.4")
        os.utime(self.main, (1000000000, 1000000000))
        os.utime(old_pdf, (1000000010, 1000000010))
        failed = self.execute(expected="failed", takeover_scopes=self.actions,
                              manuscript_format="latex", manuscript_filename="稿件/existing.tex")
        self.assertEqual(self.calls, [1, 4, 5, 6, 7])
        self.assertIn("PDF", failed["error_message"])

    def test_final_check_rejects_unreviewed_chapter_edits(self):
        self.on_stage[7] = lambda result: result.update(files=["sections/method.tex"])
        failed = self.execute(expected="failed")
        self.assertIn("复审", failed["error_message"])

    def test_changed_original_backup_blocks_the_next_dispatch(self):
        first = self.execute(expected="awaiting_agent", execution_mode="stage_by_stage")
        backup = Path(first["artifacts"]["original_manuscript_path"])
        backup.write_bytes(b"not the original")
        self.pm.resume_pipeline(first["id"], handoff_id=first["artifacts"]["research"]["handoff_id"])
        failed = self.pm.wait_pipeline(first["id"], timeout_seconds=20)
        self.assertEqual(failed["status"], "failed")
        self.assertIn("原稿备份", failed["error_message"])
        self.assertEqual(self.calls, [1])

    def test_autonomous_takeover_rechecks_permissions_and_requires_explicit_recovery(self):
        def restrict_writing(result):
            self.pm.research.configure({"task_type": "writing", "policy": {"permission_mode": "workspace_read"}})

        self.on_stage[1] = restrict_writing
        failed = self.execute(expected="failed", takeover_scopes=["text"])
        self.assertEqual(self.calls, [1])
        self.assertEqual(failed["current_stage_idx"], 3)
        self.assertIn("权限上限", failed["error_message"])
        self.assertEqual(self.main.read_bytes(), self.original)
        self.pm.research.configure({"task_type": "writing", "policy": None})
        self.pm.resume_pipeline(failed["id"])
        done = self.pm.wait_pipeline(failed["id"], timeout_seconds=30)
        self.assertEqual(done["status"], "completed", done["error_message"])
        self.assertEqual(self.calls, [1, 4, 5, 6, 7])

    def test_waiting_for_user_interrupts_autonomous_takeover_before_first_edit(self):
        opened = self.pm.research.open({**self.request, "goal": "Take over"}, "codex")
        credentials = {k: opened[k] for k in ("task_id", "lead_key")}
        release = threading.Event()

        def pause(result):
            self.pm.research.update({**credentials, "status": "waiting_user", "action": "Confirm scope"}, "codex")
            release.wait(10)

        self.on_stage[1] = pause
        try:
            paused, err = self.mcp._dispatch_tool("pipeline_run", {**self.request, **credentials}, "codex")
            self.assertFalse(err, paused)
            self.assertEqual(paused["wait_reason"], "waiting_user")
            self.assertFalse(paused["timed_out"])
        finally:
            release.set()
        plan = self.pm.wait_pipeline(paused["id"], timeout_seconds=30)
        self.assertEqual(plan["status"], "awaiting_agent")
        self.assertEqual(self.calls, [1])
        self.assertEqual(self.main.read_bytes(), self.original)
        resume = {**credentials, "pipeline_id": plan["id"], "handoff_id": plan["artifacts"]["research"]["handoff_id"]}
        _, err = self.mcp._dispatch_tool("pipeline_resume", resume, "codex")
        self.assertTrue(err)
        self.pm.research.update({**credentials, "status": "lead"}, "codex")
        done, err = self.mcp._dispatch_tool("pipeline_resume", resume, "codex")
        self.assertFalse(err, done)
        self.assertEqual(done["status"], "completed")
        self.assertEqual(self.calls, [1, 4, 5, 6, 7])

    def test_unreported_out_of_scope_changes_stop_before_review(self):
        for scope, protected in (("text", self.fig), ("figures", self.main)):
            self.calls.clear()
            self.decisions = ["assessed", "updated"]
            self.main.write_bytes(self.original)
            self.fig.write_bytes(b"<svg/>")
            self.actions = [scope]

            def overwrite(result, protected=protected, scope=scope):
                protected.write_bytes(b"Out of scope")
                if scope == "text":
                    result["figures"] = []  # Omitting a protected figure must not bypass its check.

            self.on_stage[4] = overwrite
            with self.subTest(scope=scope):
                done = self.execute(takeover_scopes=self.actions, expected="failed")
                self.assertEqual(self.calls, [1, 4])
                self.assertEqual(Path(done["artifacts"]["original_manuscript_path"]).read_bytes(), self.original)

    def test_changed_experiment_file_stops_before_review_even_with_unchanged_scores(self):
        self.actions = ["experiments"]
        self.decisions[1:1] = ["ready", "verified"]
        self.on_stage[4] = lambda result: self.evidence.write_bytes(b"Changed evidence")
        self.execute(takeover_scopes=self.actions, expected="failed")
        self.assertEqual(self.calls, [1, 2, 3, 4])

    def test_manual_scope_cannot_expand_during_assessment_or_revision(self):
        self.actions = ["text", "experiments"]
        self.execute(takeover_scopes=["text"], expected="failed")
        self.assertEqual(self.calls, [1])
        self.actions = ["text"]
        self.calls.clear()
        self.decisions = ["assessed", "updated", "revise", "supplement"]
        self.execute(takeover_scopes=["text"], expected="failed")
        self.assertEqual(self.calls, [1, 4, 5, 6])

    def test_incomplete_focused_evidence_stops_before_editing(self):
        self.actions = ["experiments"]
        for override in ({"observations": {}}, {"evidence": ["missing.csv"]}, {"run_id": "stale"}):
            self.calls.clear()
            self.decisions = ["assessed", "ready"]
            self.score_override = override
            with self.subTest(override=override):
                self.execute(takeover_scopes=self.actions, expected="failed")
                self.assertEqual(self.calls, [1, 2])
                self.assertEqual(self.main.read_bytes(), self.original)

    def test_invalid_takeover_parameters_never_dispatch(self):
        for override in ({"start_mode": "unknown"}, {"start_mode": "new"}, {"takeover_scopes": []},
                         {"takeover_scopes": ["unknown"]}, {"takeover_scopes": ["text", "text"]},
                         {"takeover_scopes": ["auto", "text"]}, {"takeover_scopes": "text"},
                         {"review_feedback": "a" * 16001},
                         {"manuscript_filename": ""}, {"manuscript_filename": "missing.md"},
                         {"manuscript_filename": "../existing.md"}, {"manuscript_format": "latex"}):
            with self.subTest(override=override), self.assertRaises(ValueError):
                self.pm.start_pipeline({**self.request, **override})
        self.assertFalse(self.calls)
        self.assertFalse(self.pm.list_pipelines())
