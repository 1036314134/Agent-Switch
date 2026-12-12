"""Isolated pipeline regressions. All agent replies and workspaces are synthetic."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from agent_switch.research_pipeline import BEIJING_TZ, ResearchPipelineManager


def reply(text, run_id="run"):
    return {"id": run_id, "node_id": "fake", "provider_name": "Fake", "result_text": text}


class PipelineSafetyTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.ws = root / "workspace"
        self.ws.mkdir()
        db = sqlite3.connect(":memory:", check_same_thread=False)
        self.addCleanup(db.close)
        db.row_factory = sqlite3.Row
        db_lock = threading.Lock()

        @contextmanager
        def connect():
            with db_lock, db:
                yield db

        agents = SimpleNamespace(
            store=SimpleNamespace(root=root / "data"), _connect=connect,
            _broadcast=Mock(), get_settings=lambda: {},
            list_pool=lambda: [{"node_id": "fake", "name": "Fake", "enabled": True, "protocol": "openai"}],
        )
        self.manager = ResearchPipelineManager(agents)
        self.addCleanup(self.manager.close)
        self.manager._spawn_and_wait_one = Mock(return_value=reply("done"))

    def _wait(self, pid):
        self.assertTrue(self.manager._done_events[pid].wait(10))
        return self.manager.get_pipeline(pid)

    def _start(self, stages, **options):
        pipe = self.manager.start_pipeline({
            "topic": "synthetic test", "workspace_dir": str(self.ws), "stages": stages, **options,
        })
        return self._wait(pipe["id"])

    def test_m8_never_checks_an_unrelated_or_stale_pdf(self):
        self.manager._run_banlist_gate = Mock(return_value={"ran": False})
        source = self.ws / "paper_main.tex"
        source.write_text("new draft", encoding="utf-8")
        unrelated = self.ws / "reference.pdf"
        unrelated.write_bytes(b"unrelated")
        target = source.with_suffix(".pdf")
        step = {"module_id": "typeset_archive", "max_repair_rounds": 1, "enable_version_archive": False}
        with patch("agent_switch.research_pipeline.subprocess.run") as checker:
            missing = self._start([step])
            target.write_bytes(b"older version")
            os.utime(target, (1_500_000_000, 1_500_000_000))
            stale = self._start([step])
            disabled = self._start([{**step, "enable_layout_gate": False}])
            checker.assert_not_called()
        for pipe in (missing, stale):
            self.assertEqual(pipe["status"], "completed_with_warnings", pipe.get("error_message"))
            self.assertIn("paper_main.pdf", pipe["stages"][0]["summary"])
            self.assertIn("复核", pipe["stages"][0]["summary"])
        self.assertEqual(disabled["status"], "completed")
        self.assertEqual(self.manager._spawn_and_wait_one.call_count, 3)
        self.assertEqual(unrelated.read_bytes(), b"unrelated")

    def test_m8_strict_layout_report_triggers_repair_and_recheck(self):
        self.manager._run_banlist_gate = Mock(return_value={"ran": False})
        self.manager._find_layout_script = Mock(return_value=self.ws / "check_pdf_layout.py")
        (self.ws / "paper_main.tex").write_text("draft", encoding="utf-8")
        target = self.ws / "paper_main.pdf"
        target.write_bytes(b"target")
        (self.ws / "newer.pdf").write_bytes(b"unrelated")
        passed = {"pdf": str(target), "total_pages": 12, "page_quota_ok": True,
                  "short_last_line_count": 0, "em_dash_count": 0}
        failed = {**passed, "short_last_line_count": 2}
        reports = [subprocess.CompletedProcess([], rc, stdout=json.dumps(report)) for rc, report in (
            (1, failed), (0, passed),
        )]
        with patch("agent_switch.research_pipeline.subprocess.run", side_effect=reports) as checker:
            pipe = self._start([{
                "module_id": "typeset_archive", "max_repair_rounds": 1, "enable_version_archive": False,
            }], page_limit=12)
        self.assertEqual(pipe["status"], "completed", pipe.get("error_message"))
        self.assertEqual(checker.call_count, 2)
        for call in checker.call_args_list:
            cmd = call.args[0]
            self.assertIn(str(target), cmd)
            self.assertIn("--strict", cmd)
            self.assertIn("--json", cmd)
            self.assertEqual(cmd[cmd.index("--expected-pages") + 1], "12")
        spawn = self.manager._spawn_and_wait_one
        self.assertEqual(spawn.call_count, 2)
        self.assertEqual(spawn.call_args.kwargs["role"], "Typesetter")
        self.assertIn(str(target), spawn.call_args.kwargs["prompt"])

    def test_layout_checks_report_fields_even_when_custom_script_exits_zero(self):
        source = self.ws / "paper.tex"
        source.write_text("draft", encoding="utf-8")
        source.with_suffix(".pdf").write_bytes(b"target")
        script = self.ws / "layout.py"
        script.write_text("# simulated", encoding="utf-8")
        config = {"layout_script": str(script), "page_limit": 12}
        base = {"page_quota_ok": True, "short_last_line_count": 0}
        for report, ran, passed in (
            ({**base, "short_last_line_count": 1}, True, False),
            ({**base, "em_dash_count": 1}, True, False),
            ({**base, "page_quota_ok": False}, True, False),
            ({**base, "total_pages": 11}, True, False),
            ({**base, "passed": False}, True, False),
            ({"passed": True}, True, True),
            ({"ok": False}, True, False),
            ({"passed": "false"}, False, False),
            ({"pdf": "wrong.pdf", "passed": True}, False, False),
            ({}, False, False),
        ):
            with self.subTest(report=report), patch("agent_switch.research_pipeline.subprocess.run") as checker:
                checker.return_value = subprocess.CompletedProcess([], 0, stdout=json.dumps(report))
                gate = self.manager._run_layout_gate(self.ws, source, config)
                self.assertEqual((gate["ran"], gate["passed"]), (ran, passed))
                self.assertNotIn("--strict", checker.call_args.args[0])

    def test_archive_preserves_versioned_source_and_unrelated_files(self):
        today = datetime.now(BEIJING_TZ).strftime("%Y%m%d")
        source = self.ws / f"paper_{today}_v3.tex"
        source.write_bytes(b"source\r\n")
        source.with_suffix(".pdf").write_bytes(b"source preview")
        keep = ["training.log", "experiment.out", "references.bbl", "paper.aux"]
        for name in keep:
            (self.ws / name).write_bytes(b"keep")
        backups = self.ws / "working" / "manuscript_backups"
        backups.mkdir(parents=True)
        old = self.ws / "paper_20200101_v1.tex"
        old.write_bytes(b"old source")
        old.with_suffix(".pdf").write_bytes(b"old preview")
        (backups / old.name).write_bytes(b"earlier source")
        (backups / old.with_suffix(".pdf").name).write_bytes(b"earlier preview")

        snapshot = Path(self.manager._archive_manuscript_version(self.ws, source))
        self.assertEqual(snapshot.name, f"paper_{today}_v4.tex")
        self.assertEqual(snapshot.read_bytes(), b"source\r\n")
        self.assertEqual(source.read_bytes(), b"source\r\n")
        self.assertEqual(source.with_suffix(".pdf").read_bytes(), b"source preview")
        for name in keep:
            self.assertEqual((self.ws / name).read_bytes(), b"keep")
        self.assertEqual((backups / old.name).read_bytes(), b"earlier source")
        self.assertEqual((backups / old.with_suffix(".pdf").name).read_bytes(), b"earlier preview")
        copied = next(backups.glob("paper_20200101_v1_*.tex"))
        self.assertEqual(copied.read_bytes(), b"old source")
        self.assertEqual(copied.with_suffix(".pdf").read_bytes(), b"old preview")

    def test_invalid_audit_never_triggers_repair_or_pass_and_warning_survives_resume(self):
        spawn = self.manager._spawn_and_wait_one
        spawn.return_value = reply("Could not inspect the experiment.")
        pipe = self._start([
            {"module_id": "data_audit", "max_repair_rounds": 2, "checkpoint_after": True},
            {"module_id": "blueprint_spec"},
        ])
        self.assertEqual(pipe["status"], "waiting_confirm")
        self.assertEqual(spawn.call_count, 1)
        audit = pipe["stages"][0]
        self.assertEqual(audit["status"], "completed_with_warnings")
        self.assertIn("AUDIT_VERDICT_JSON", audit["summary"])
        self.assertNotIn("审计通过", str(audit["gate_notes"]))
        self.manager.resume_pipeline(pipe["id"])
        self.assertEqual(self._wait(pipe["id"])["status"], "completed_with_warnings")

        spawn.return_value = reply('<AUDIT_VERDICT_JSON>{"verdict":"pass","blocking_issues":[]}</AUDIT_VERDICT_JSON>')
        self.manager.resume_pipeline(pipe["id"], from_stage=0)
        self.assertEqual(self._wait(pipe["id"])["status"], "waiting_confirm")
        self.manager.resume_pipeline(pipe["id"])
        self.assertEqual(self._wait(pipe["id"])["status"], "completed")

    def test_malformed_and_incomplete_verdicts_remain_unverified(self):
        for module, tag in (("data_audit", "AUDIT_VERDICT_JSON"), ("cross_review", "REVIEW_VERDICT_JSON")):
            for body in ('{x}', '{"verdict":"pass"}', '{"verdict":"unknown","blocking_issues":[]}',
                         '{"verdict":"pass","blocking_issues":[{}]}'):
                with self.subTest(module=module, body=body):
                    text = f"<{tag}>{body}</{tag}>"
                    self.manager._spawn_and_wait_one.return_value = reply(text)
                    pipe = self._start([{"module_id": module, "review_mode": "single"}])
                    self.assertEqual(pipe["status"], "completed_with_warnings")
                    stage = pipe["stages"][0]
                    self.assertIn(tag, stage["summary"])
                    self.assertEqual(Path(stage["artifacts"][0]).read_text(encoding="utf-8"), text)

    def test_partial_review_keeps_known_issues_without_claiming_complete_count(self):
        replies = [
            reply('<REVIEW_VERDICT_JSON>{"verdict":"revise","blocking_issues":["missing proof"]}</REVIEW_VERDICT_JSON>', "a"),
            reply("No review verdict", "b"),
        ]
        self.manager._spawn_and_wait_one.side_effect = replies
        self.manager._spawn_and_wait_parallel = Mock(return_value=replies)
        pipe = self._start([{"module_id": "cross_review"}])
        self.assertEqual(pipe["status"], "completed_with_warnings")
        verdict_path = Path(pipe["config"]["pipeline_dir"]) / "07_review_verdict.json"
        verdict = json.loads(verdict_path.read_text(encoding="utf-8"))
        self.assertIsNone(verdict["blocking_count"])
        self.assertEqual(verdict["blocking_issues"], ["missing proof"])
        self.assertEqual(verdict["invalid_run_ids"], ["b"])

    def test_simultaneous_resume_starts_one_worker(self):
        pid = self._start([{"module_id": "blueprint_spec"}])["id"]
        barrier = threading.Barrier(2, timeout=5)
        local = threading.local()
        read = self.manager.get_pipeline

        def read_together(pipeline_id):
            pipe = read(pipeline_id)
            if getattr(local, "first_read", False):
                local.first_read = False
                barrier.wait()
            return pipe

        def resume():
            local.first_read = True
            try:
                self.manager.resume_pipeline(pid)
            except ValueError as exc:
                self.assertIn("另一请求", str(exc))
                return False
            return True

        self.manager._spawn_and_wait_one.reset_mock()
        with patch.object(self.manager, "get_pipeline", read_together), ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(resume) for _ in range(2)]
            self.assertCountEqual([f.result() for f in futures], [True, False])
        self.assertEqual(self._wait(pid)["status"], "completed")
        self.manager._spawn_and_wait_one.assert_called_once()

    def test_concurrent_children_all_recorded_once(self):
        pid = self._start([{"module_id": "blueprint_spec"}])["id"]
        ids = [f"child-{i}" for i in range(8)]
        barrier = threading.Barrier(len(ids), timeout=5)

        def register(run_id):
            barrier.wait()
            self.manager._register_child_run(pid, run_id)

        with ThreadPoolExecutor(max_workers=len(ids)) as pool:
            list(pool.map(register, ids))
        self.manager._register_child_run(pid, ids[0])
        self.assertCountEqual(self.manager.get_pipeline(pid)["child_run_ids"], ids)
