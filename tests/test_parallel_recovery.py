"""Synthetic workers, local temporary workspaces and in-memory pipeline state only."""
from collections import Counter
from pathlib import Path
import threading
import unittest
from unittest.mock import Mock, patch

from agent_switch.research_pipeline import (
    ChildFailure, PipelineCancelled, normalize_pipeline_stages, pipeline_warning_summary,
)
from tests import test_pipeline_safety as safety, test_research_tasks as tasks


def parallel(*types, **fields):
    return {"title": "parallel", "steps": [{"task_type": key, "title": key} for key in types], **fields}


class ParallelRecoveryTests(unittest.TestCase):
    setUp = safety.PipelineSafetyTests.setUp
    _wait = safety.PipelineSafetyTests._wait
    _start = safety.PipelineSafetyTests._start

    def resume(self, pipe, **fields):
        self.manager.resume_pipeline(pipe["id"], **fields)
        return self._wait(pipe["id"])

    def test_slow_sibling_finishes_and_only_missing_step_retries(self):
        failed = threading.Event()
        prompts = []

        def worker(pid, cancel_ev, *, task_type, prompt, **kwargs):
            prompts.append((task_type, prompt))
            if task_type == "audit" and not failed.is_set():
                failed.set()
                raise ChildFailure("offline", "bad")
            if task_type == "review":
                self.assertTrue(failed.wait(3))
                self.assertFalse(cancel_ev.wait(0.05))
            return safety.reply("delivered-" + task_type, task_type)

        self.manager._spawn_and_wait_one.side_effect = worker
        pipe = self._start([parallel("review", "audit"), {"task_type": "writing"}])
        stage = pipe["stages"][0]
        self.assertEqual(pipe["status"], "failed")
        self.assertIn("1/2", pipe["error_message"])
        self.assertEqual(stage["run_ids"], ["review", "bad"])
        path = stage["artifacts"][0]
        self.assertEqual(Path(path).read_text(encoding="utf-8").strip(), "delivered-review")
        self.assertEqual([r["status"] for r in stage["step_results"]], ["completed", "failed"])
        done = self.resume(pipe, steering_note="try again")
        self.assertEqual(done["status"], "completed", done["error_message"])
        self.assertEqual(done["stages"][0]["artifacts"][0], path)
        self.assertTrue(done["stages"][0]["step_results"][0]["reused"])
        self.assertEqual([k for k, _ in prompts[2:]], ["audit", "writing"])
        self.assertNotIn("delivered-review", prompts[2][1])
        self.assertIn("try again", prompts[2][1])
        for text in ("delivered-audit", "delivered-review"):
            self.assertIn(text, prompts[3][1])
        with self.assertRaisesRegex(ValueError, "from_stage"):
            self.resume(done)
        self.assertEqual(len(prompts), 4)
        rerun = self.resume(done, from_stage=0)
        self.assertNotEqual(rerun["stages"][0]["artifacts"][0], path)
        self.assertCountEqual([k for k, _ in prompts[4:]], ["audit", "review", "writing"])

    def test_write_is_never_replayed_or_reused_after_inputs_change(self):
        draft = self.ws / "paper_main.tex"
        writes = []

        def worker(*args, task_type, **kwargs):
            if task_type == "writing":
                writes.append(True)
                draft.write_text("draft", encoding="utf-8")
                return safety.reply("written")
            raise RuntimeError("offline")

        self.manager._spawn_and_wait_one.side_effect = worker
        pipe = self._start([parallel("writing", "review")])
        pipe = self.resume(pipe)
        self.assertEqual(pipe["status"], "failed")
        self.assertEqual(len(writes), 1)
        report = Path(pipe["stages"][0]["artifacts"][0])
        for path in (draft, report):
            original = path.read_bytes()
            path.write_text("edited", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "from_stage"):
                self.resume(pipe)
            path.write_bytes(original)
        self.manager.research.configure({"task_type": "writing", "policy": {"instructions": "changed"}})
        with self.assertRaisesRegex(ValueError, "from_stage"):
            self.resume(pipe)
        self.assertEqual(len(writes), 1)

    def test_partial_success_has_warnings_and_reaches_next_stage_with_only_actual_reports(self):
        downstream = []

        def worker(*args, task_type, prompt, **kwargs):
            if task_type == "writing":
                downstream.append(prompt)
            return safety.reply(" " if task_type == "audit" else "received-" + task_type, task_type)

        self.manager._spawn_and_wait_one.side_effect = worker
        for policy in (dict(completion_policy="any"), dict(completion_policy="minimum", min_success=2)):
            pipe = self._start([parallel("review", "audit", "literature", **policy), {"task_type": "writing"}])
            self.assertEqual(pipe["status"], "completed_with_warnings", pipe["error_message"])
            self.assertIn("2/3", pipe["stages"][0]["summary"])
            self.assertEqual(len(pipe["stages"][0]["artifacts"]), 2)
            for text in ("未完成", "audit", "received-review", "received-literature"):
                self.assertIn(text, downstream[-1])
        for policy in ("any", "minimum", "collect"):
            pipe = self._start([parallel("audit", "audit", completion_policy=policy, min_success=1)])
            self.assertEqual(pipe["status"], "failed")

    def test_terminal_partial_retry_and_cancellation(self):
        def worker(pid, cancel, *, task_type, **kwargs):
            if task_type == "review":
                return safety.reply("review")
            if task_type == "audit":
                raise RuntimeError("missing")
            cancel.set()
            raise PipelineCancelled()

        self.manager._spawn_and_wait_one.side_effect = worker
        pipe = self._start([parallel("review", "audit", completion_policy="any")])
        self.assertEqual(pipe["status"], "completed_with_warnings")
        with self.assertRaises(ValueError):
            self.resume(pipe, retry_failed=True, from_stage=0)
        self.manager._spawn_and_wait_one.side_effect = None
        self.assertEqual(self.resume(pipe)["status"], "completed")
        self.assertEqual(self.manager._spawn_and_wait_one.call_count, 3)
        with self.assertRaises(ValueError):
            self.resume(pipe, retry_failed=True)
        with self.assertRaisesRegex(ValueError, "from_stage"):
            self.resume(pipe)
        self.assertEqual(self.manager._spawn_and_wait_one.call_count, 3)
        self.manager._spawn_and_wait_one.side_effect = worker
        cancelled = self._start([parallel("review", "literature", completion_policy="any")])
        self.assertEqual(cancelled["status"], "cancelled")

    def test_autonomous_stages_keep_earlier_gaps_and_gate_warnings_without_error_logs(self):
        received = {}

        def worker(*args, task_type, prompt, **kwargs):
            received[task_type] = prompt
            if task_type == "literature":
                raise ChildFailure("private upstream error", "failed")
            return safety.reply("delivered-" + task_type, task_type)

        self.manager._spawn_and_wait_one.side_effect = worker
        pipe = self._start([
            parallel("review", "literature", completion_policy="any"),
            {"module_id": "data_audit", "max_repair_rounds": 0},
            {"task_type": "revision"},
        ])
        self.assertEqual(pipe["status"], "completed_with_warnings", pipe["error_message"])
        warnings = pipeline_warning_summary(pipe)
        self.assertEqual([w["stage_index"] for w in warnings], [0, 1])
        self.assertEqual(warnings[0]["missing"], ["literature"])
        self.assertIn("AUDIT_VERDICT_JSON", str(warnings[1]["warnings"]))
        self.assertIn("delivered-review", received["audit"])
        self.assertIn("未完成：literature", received["revision"])
        self.assertIn("AUDIT_VERDICT_JSON", received["revision"])
        self.assertNotIn("private upstream error", str(warnings) + str(received))

    def test_only_read_only_parallel_steps_may_relax_the_threshold(self):
        for stage in [
            parallel("writing", "review", completion_policy="any"),
            parallel("audit", "review", parallel=False, completion_policy="collect"),
            parallel("audit", "review", completion_policy="unknown"),
            *(parallel("audit", "review", completion_policy="minimum", min_success=n)
              for n in (None, 0, 3, True, 1.0, "1")),
        ]:
            with self.assertRaises(ValueError):
                normalize_pipeline_stages([stage])

    def test_legacy_internal_parallel_jobs_keep_completed_children(self):
        for step in ({"module_id": "cross_review"},
                     {"module_id": "section_writer", "writing_mode": "parallel", "enable_banlist_gate": False}):
            with self.subTest(step=step):
                calls, replies = Counter(), {}

                def worker(*args, title, parallel_index=None, **kwargs):
                    calls[title] += 1
                    if parallel_index == 0 and calls[title] == 1:
                        raise ChildFailure("timeout", "interrupted-child")
                    replies[title] = {**safety.reply("delivered-" + title, title), "status": "completed"}
                    return replies[title]

                self.manager._spawn_and_wait_one.side_effect = worker
                self.manager.subagents.get_run = lambda rid, **kw: replies[rid]
                pipe = self._start([step], sections=["anchor", "first", "second", "tail"])
                self.assertEqual(pipe["status"], "failed", pipe["error_message"])
                self.assertIn("interrupted-child", pipe["stages"][0]["run_ids"])
                saved = pipe["stages"][0]["child_batches"]["0"]["completed"]["1"]
                done = self.resume(pipe, retry_failed=True)
                self.assertIn(done["status"], ("completed", "completed_with_warnings"), done["error_message"])
                self.assertIn(saved, done["stages"][0]["run_ids"])
                self.assertEqual(calls[saved], 1)
                self.assertEqual(sum(calls.values()), len(calls) + 1)


class ChildWaitTests(unittest.TestCase):
    setUp = safety.PipelineSafetyTests.setUp
    _wait = safety.PipelineSafetyTests._wait
    _start = safety.PipelineSafetyTests._start

    def simulate(self, *, progress, completed=None, cutoff=None):
        agents = self.manager.subagents
        agents.spawn = Mock(return_value={"id": "child"})
        agents.cancel = Mock(return_value={"status": "cancelled"})
        agents.get_run = Mock(return_value={**safety.reply("delivered", "child"), "status": "completed"})
        elapsed = 0

        def wait(ids, *, timeout_seconds):
            nonlocal elapsed
            elapsed += timeout_seconds
            if progress(elapsed):
                self.manager.note_child_progress(ids[0])
            return [{"status": "completed" if completed and elapsed >= completed else "running"}]

        agents.wait = wait

        def dispatch(pid, cancel, **kwargs):
            return self.manager._run_child(
                pid, cancel, task_id="test" if cutoff else None, role="Worker", title="review", prompt="test",
                task_category="analysis", permission_mode="workspace_read", workspace_dir=str(self.ws),
                timeout_seconds=kwargs["timeout_seconds"])

        self.manager._spawn_and_wait_one.side_effect = dispatch
        with patch("agent_switch.research_pipeline.time") as clock, patch.object(self.manager.research, "get"), \
                patch("agent_switch.research_tasks.remaining", side_effect=lambda task: cutoff - elapsed):
            clock.monotonic.side_effect = lambda: elapsed
            pipe = self._start([{"task_type": "review"}], step_timeout_seconds=315)
        self.assertEqual(pipe["stages"][0]["run_ids"], ["child"], pipe.get("error_message"))
        self.assertFalse(self.manager._child_progress)
        agents.spawn.assert_called_once()
        return pipe, elapsed

    def test_progress_preserves_inflight_delivery_after_original_wait(self):
        pipe, elapsed = self.simulate(progress=lambda t: t == 365, completed=410)
        self.assertEqual((pipe["status"], elapsed), ("completed", 410))
        self.manager.subagents.cancel.assert_not_called()

    def test_no_progress_stale_progress_hard_cap_and_live_research_cutoff(self):
        for progress, cutoff, expected in [
                (lambda t: False, None, 375),
                (lambda t: t == 300, None, 615),
                (lambda t: True, None, 945),
                (lambda t: True, 397, 397)]:
            with self.subTest(expected=expected):
                pipe, elapsed = self.simulate(progress=progress, cutoff=cutoff)
                self.assertEqual((pipe["status"], elapsed), ("failed", expected))
                self.assertIn("超时", pipe["error_message"])
                self.manager.subagents.cancel.assert_called_once_with("child")


class ManagedCollectionTests(unittest.TestCase):
    setUp = tasks.ResearchTaskTests.setUp
    open = tasks.ResearchTaskTests.open
    call = tasks.ResearchTaskTests.call
    worker = tasks.ResearchTaskTests.worker

    def test_collect_uses_a_fresh_handoff_and_never_advances_on_retry(self):
        original = self.pm._spawn_and_wait_one

        def fail_audit(*args, task_type, **kwargs):
            if task_type == "audit":
                raise RuntimeError("offline")
            return original(*args, task_type=task_type, **kwargs)

        with patch.object(self.pm, "_spawn_and_wait_one", side_effect=fail_audit):
            pipe = self.call("pipeline_run", {**self.lead, "topic": "test", "stages": [
                parallel("review", "audit", completion_policy="collect"), {"task_type": "writing"}]})
        self.assertEqual(pipe["status"], "awaiting_agent")
        self.assertFalse(pipe["all_done"])
        self.assertEqual(pipe["last_result"]["step_results"][1]["status"], "failed")
        resume = {**self.lead, "pipeline_id": pipe["id"], "handoff_id": pipe["handoff_id"]}
        with patch("agent_switch.research_tasks.remaining", return_value=-1):
            self.call("pipeline_resume", {**resume, "retry_failed": True}, fails=True)
        retried = self.call("pipeline_resume", {**resume, "retry_failed": True})
        self.assertEqual(retried["status"], "awaiting_agent")
        self.assertNotEqual(retried["handoff_id"], pipe["handoff_id"])
        self.assertTrue(retried["last_result"]["step_results"][0]["reused"])
        self.assertEqual(len(self.calls), 2)
        self.call("pipeline_resume", resume, fails=True)
        done = self.call("pipeline_resume", {**resume, "handoff_id": retried["handoff_id"]})
        self.assertEqual(done["status"], "completed")
        self.assertEqual(len(self.calls), 3)
