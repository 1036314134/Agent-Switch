"""Offline regression tests for direct Gemini CLI subagent execution and monitoring."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from agent_switch.gemini_cli_runner import (
    build_direct_gemini_settings,
    find_gemini_command,
    normalize_gemini_base_url,
    run_gemini_cli_direct,
)
from agent_switch.mcp_server import SubagentMCP
from agent_switch.skill_bindings import SkillReadCheck
from agent_switch.storage import Store
from agent_switch.subagents import SubagentManager
from agent_switch.telemetry import Telemetry
from tests.test_core import TestCipher


FAKE_GEMINI_SCRIPT = r'''
import json
import os
from pathlib import Path
import sys
import time

fixture = Path(__file__).parent
mode = (fixture / "mode.txt").read_text(encoding="utf-8")
capture_path = fixture / "capture.json"
counter_path = fixture / "counter.txt"

count = int(counter_path.read_text(encoding="utf-8")) if counter_path.exists() else 0
counter_path.write_text(str(count + 1), encoding="utf-8")

args = sys.argv[1:]
if mode == "stall_stdin":
    time.sleep(30)
prompt = sys.stdin.read()

gemini_home = Path(os.environ["GEMINI_CLI_HOME"])
settings = json.loads((gemini_home / ".gemini" / "settings.json").read_text(encoding="utf-8"))
sys_settings = json.loads(Path(os.environ["GEMINI_CLI_SYSTEM_SETTINGS_PATH"]).read_text(encoding="utf-8"))
secret = os.environ["GEMINI_API_KEY"]

record = {
    "args": args,
    "cwd": os.getcwd(),
    "prompt": prompt,
    "gemini_home": str(gemini_home),
    "base_url": os.environ.get("GOOGLE_GEMINI_BASE_URL"),
    "settings": settings,
    "system_settings": sys_settings,
    "openai_api_key_present": "OPENAI_API_KEY" in os.environ,
    "unrelated_key_present": "GITHUB_TOKEN" in os.environ,
}
capture_path.write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")

def emit(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()

if mode.startswith("resume_"):
    sid = "d7040e52-2bff-45df-b442-8965d01b1037"
    if count and mode == "resume_wrong_init":
        sid = "f7040e52-2bff-45df-b442-8965d01b1037"
    emit({"type": "init", "session_id": sid, "model": "gemini-4-neon"})
    chats = gemini_home / ".gemini" / "tmp" / "workspace" / "chats"
    file = chats / ("session-date-" + sid[:8] + ".jsonl")
    if count:
        assert count == 1 and args[args.index("--resume") + 1] == "d7040e52-2bff-45df-b442-8965d01b1037"
        assert "Describe the workspace" not in prompt
        if mode != "resume_wrong_init":
            assert file.is_file()
        if mode != "resume_twice":
            emit({"type": "message", "role": "assistant", "content": "Continued"})
            emit({"type": "result", "status": "success", "stats": {"input_tokens": 5}})
            sys.exit(0)
    else:
        tool = "write_file" if mode == "resume_pending" else "custom_action" if mode == "resume_unknown" else "read_file"
        if mode != "resume_before_tool":
            emit({"type": "tool_use", "tool_id": "r1", "tool_name": tool})
            if mode != "resume_pending":
                emit({"type": "tool_result", "tool_id": "r1", "status": "success"})
        if mode != "resume_no_file":
            chats.mkdir(parents=True)
            result = [{"functionResponse": {"name": tool, "id": "r1", "response": {"output": "text"}}}]
            journal = [
                {"sessionId": "other" if mode == "resume_wrong_id" else sid},
                {"type": "user", "content": "other" if mode == "resume_wrong_prompt" else prompt},
                {"type": "gemini", "toolCalls": [{
                    "name": tool, "id": "r1", "status": "success",
                    "result": [] if mode == "resume_unsaved" else result,
                }]},
            ]
            if mode in ("resume_ignored", "resume_search", "resume_failed_write", "resume_permission", "resume_mismatch"):
                failed = {"resume_failed_write": "write_file", "resume_search": "google_web_search"}.get(mode, "read_file")
                msg = "permission denied" if mode == "resume_permission" else "file ignored"
                emit({"type": "tool_use", "tool_id": "t2", "tool_name": failed})
                emit({"type": "tool_result", "tool_id": "t2", "status": "error", "error": {"message": msg}})
                journal.append({"type": "gemini", "toolCalls": [{
                    "id": "t2", "name": failed, "status": "success" if mode == "resume_mismatch" else "error",
                    "result": [{"functionResponse": {"name": failed, "id": "t2", "response": {"error": msg}}}],
                }]})
                sys.stderr.write("HTTP 404: unrelated diagnostic\n")
            file.write_text("\n".join(json.dumps(row) for row in journal), encoding="utf-8")
        emit({"type": "message", "role": "assistant", "content": "Partial"})
    error = {"resume_quota": "429 Too many requests", "resume_denied": "Permission denied",
             "resume_limit": "token limit", "resume_tool": "Tool execution failed"}.get(mode, "fetch failed")
    emit({"type": "result", "status": "error", "error": {"message": error}, "stats": {"input_tokens": 3}})
    sys.exit(1)

emit({"type": "init", "session_id": "gem-sess-001", "model": "gemini-4-neon"})

if mode == "fail_429":
    emit({"type": "error", "message": f"429 Too Many Requests for key {secret}"})
    emit({
        "type": "result",
        "status": "error",
        "error": {"type": "ApiError", "message": f"429 Too Many Requests with {secret}"},
        "stats": {"input_tokens": 50, "cached": 10, "output_tokens": 0},
    })
    sys.stderr.write(f"upstream failed: 429 Too Many Requests token={secret}\n")
    sys.stderr.flush()
    sys.exit(1)

if mode == "early_exit":
    sys.exit(0)

if mode in ("skill_read", "skill_status_only", "skill_error"):
    for i, filename in enumerate(line for line in prompt.splitlines() if line.endswith(".md")):
        emit({"type": "tool_use", "tool_id": str(i), "tool_name": "read_file",
              "parameters": {"file_path": filename}})
        emit({"type": "tool_result", "tool_id": str(i),
              "status": "error" if mode == "skill_error" else "success",
              "output": "" if mode == "skill_status_only" else Path(filename).read_text(encoding="utf-8")})
    emit({"type": "message", "role": "assistant", "content": "Finished", "delta": True})
    emit({"type": "result", "status": "success", "stats": {}})
    sys.exit(0)

if mode == "oversized_event":
    emit({"type": "tool_result", "tool_id": "t-big", "status": "success", "output": "x" * (2 * 1024 * 1024)})

if mode == "echo_key":
    emit({"type": "tool_use", "tool_id": "t1", "tool_name": "read_file", "parameters": {"path": secret}})
    emit({"type": "tool_result", "tool_id": "t1", "status": "success", "output": "o" * 594 + secret})
    emit({"type": "message", "role": "assistant", "content": "result: " + secret, "delta": True})
    emit({"type": "result", "status": "success", "stats": {"input_tokens": 10, "cached": 0, "output_tokens": 5}})
    sys.stderr.write("stderr: " + secret)
    sys.exit(0)

if mode == "unstructured":
    emit({"type": "message", "role": "assistant", "content": "Plain raw response without delivery JSON contract.", "delta": True})
    emit({"type": "result", "status": "success", "stats": {"input_tokens": 120, "cached": 20, "output_tokens": 45}})
    sys.exit(0)

emit({"type": "message", "role": "assistant", "content": "Checking workspace...", "delta": True})
emit({"type": "tool_use", "tool_id": "t1", "tool_name": "read_file", "parameters": {"path": "hello.txt"}})
emit({"type": "tool_result", "tool_id": "t1", "status": "success", "output": "needle"})
structured = (
    "<DERIVATION_LOG>\nLong raw derivation that must stay quarantined.\n</DERIVATION_LOG>\n"
    "<DELIVERY_SUMMARY_JSON>\n"
    + json.dumps({
        "status": "done",
        "summary": "Direct Gemini CLI completed cleanly.",
        "changed_files": [],
        "assumption_changes": [],
        "open_risks": [],
        "self_check": "verified via fake gemini cli",
    }, ensure_ascii=False)
    + "\n</DELIVERY_SUMMARY_JSON>\n"
)
emit({"type": "message", "role": "assistant", "content": structured[:60], "delta": True})
emit({"type": "message", "role": "assistant", "content": structured[60:], "delta": True})
emit({"type": "result", "status": "success", "stats": {"input_tokens": 240, "cached": 40, "output_tokens": 90}})
sys.exit(0)
'''


class GeminiCliRunnerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        (self.workspace / "hello.txt").write_text("needle\n", encoding="utf-8")

        self.fake_cli = self.root / "fake_gemini.py"
        self.fake_cli.write_text(FAKE_GEMINI_SCRIPT, encoding="utf-8")
        self.capture_path = self.root / "capture.json"
        self.counter_path = self.root / "counter.txt"
        self.mode_path = self.root / "mode.txt"
        self.mode_path.write_text("ok", encoding="utf-8")

        self.store = Store(self.root / "state", cipher=TestCipher())
        self.telemetry = Telemetry(self.root / "state" / "usage.sqlite3")
        self.notifications = []
        self.subagents = SubagentManager(
            self.store,
            self.telemetry,
            "http://127.0.0.1:19876",
            allow_local_upstream=True,
            on_notify=lambda title, body: self.notifications.append((title, body)),
            gemini_command=[sys.executable, str(self.fake_cli)],
        )
        self.mcp = SubagentMCP(self.store, self.subagents, "http://127.0.0.1:19876")

        self.provider_id = "gemini-site-1"
        self.store.update(lambda s: s["providers"].append({
            "id": self.provider_id,
            "name": "Test-Gemini",
            "client": "antigravity",
            "protocol": "gemini",
            "base_url": "http://127.0.0.1:19997",
            "model": "gemini-4-neon",
            "extra_models": ["gemini-4-carbon"],
            "effort": "",
            "has_key": True,
        }))
        self.store.put_secret("provider:" + self.provider_id, {"api_key": "AIza-top-secret-999", "proxy_key": "local-key"})

    def tearDown(self):
        self.subagents.close()
        self.temp.cleanup()

    def _run_cli(self, **overrides):
        kwargs = dict(
            base_url="https://anyrouter.top/v1beta",
            api_key="AIza-top-secret-999",
            model="gemini-4-neon",
            effort="",
            prompt="Describe the workspace",
            permission_mode="workspace_write",
            workspace_dir=str(self.workspace),
            timeout_seconds=15,
            cancel_event=threading.Event(),
            closing_check=lambda: False,
            node_name="GeminiNode",
            quarantine_dir=self.root / "quarantine",
            runtime_root=self.root / "runs",
            gemini_command=[sys.executable, str(self.fake_cli)],
        )
        return run_gemini_cli_direct(**(kwargs | overrides))

    def test_build_direct_gemini_settings_disables_retries_hooks_and_telemetry(self):
        cfg = build_direct_gemini_settings()
        self.assertEqual(cfg["security"]["auth"]["selectedType"], "gemini-api-key")
        self.assertEqual(cfg["security"]["auth"]["enforcedType"], "gemini-api-key")
        self.assertEqual(cfg["general"]["maxAttempts"], 1)
        self.assertFalse(cfg["general"]["retryFetchErrors"])
        self.assertFalse(cfg["hooksConfig"]["enabled"])
        self.assertFalse(cfg["telemetry"]["enabled"])
        self.assertFalse(cfg["privacy"]["usageStatisticsEnabled"])
        self.assertEqual(cfg["mcpServers"], {})
        self.assertNotIn("context", cfg)
        self.assertEqual(normalize_gemini_base_url("https://anyrouter.top/v1beta/"), "https://anyrouter.top")
        self.assertEqual(normalize_gemini_base_url("https://wududu.edu.kg/v1"), "https://wududu.edu.kg")

    def test_resume_requires_progress_and_a_matching_completed_journal(self):
        for mode in ("before_tool", "pending", "unsaved", "wrong_id", "no_file", "quota", "denied", "limit",
                     "tool", "disabled", "revoked", "failed_write", "permission", "mismatch", "wrong_prompt"):
            with self.subTest(mode=mode):
                self.counter_path.write_text("0")
                self.mode_path.write_text("resume_" + mode)
                progress = []
                result = self._run_cli(pipeline_recovery=mode != "disabled", can_resume=lambda: mode != "revoked",
                                       on_progress=lambda: progress.append(True))
                self.assertEqual(self.counter_path.read_text(), "1")
                self.assertTrue(result["failed"])
                self.assertEqual(progress, [] if mode == "before_tool" else [True])

    def test_pipeline_resumes_once_with_same_session(self):
        for mode in ("ok", "twice", "wrong_init", "ignored", "search", "unknown"):
            with self.subTest(mode=mode):
                self.counter_path.write_text("0")
                self.mode_path.write_text("resume_" + mode)
                steps, usage, progress, effects = [], [], [], []
                result = self._run_cli(pipeline_recovery=True, on_progress=lambda: progress.append(True),
                                       on_side_effect=lambda: effects.append(True),
                                       on_step=lambda *values: steps.append(values), on_usage=usage.append)
                self.assertEqual(self.counter_path.read_text(), "2")
                self.assertEqual(progress, [True])
                self.assertEqual(effects, [True] if mode == "unknown" else [])
                self.assertEqual(sum(e[0] == "retry" for e in steps), 1)
                self.assertEqual(result["failed"], mode in ("twice", "wrong_init"))
                if not result["failed"]:
                    self.assertEqual(result["text"], "Continued")
                    self.assertEqual(result["usage"]["input_tokens"], 8)
                    self.assertEqual(result["usage"], usage[-1])
                    self.assertEqual(result["session_id"], "d7040e52-2bff-45df-b442-8965d01b1037")
                self.assertFalse(list((self.root / "runs").iterdir()))

    def test_resume_obeys_cancel_and_original_deadline(self):
        self.mode_path.write_text("resume_ok")
        for mode in ("cancel", "elapsed"):
            self.counter_path.write_text("0")
            cancel = threading.Event()
            with patch("agent_switch.gemini_cli_runner.time") as clock:
                clock.monotonic.return_value = 0

                def check_budget():
                    if mode == "cancel":
                        cancel.set()
                    else:
                        clock.monotonic.return_value = 16
                    return True

                result = self._run_cli(pipeline_recovery=True, cancel_event=cancel, can_resume=check_budget)
            self.assertTrue(result["cancelled" if mode == "cancel" else "failed"])
            self.assertEqual(self.counter_path.read_text(), "1")

    def test_required_reading_includes_only_temp_copies_and_validates_tool_output(self):
        src = self.root / "sample"
        src.mkdir()
        for name in ("SKILL.md", "module.md"):
            (src / name).write_text("Fixture-private content" + "x" * 900)
        for mode in ("skill_read", "skill_status_only", "skill_error"):
            with self.subTest(mode=mode):
                check = SkillReadCheck([{"name": src.name, "required": True, "modules": ["module.md"]}])
                steps = []
                self.mode_path.write_text(mode, encoding="utf-8")
                result = self._run_cli(permission_mode="workspace_read", skill_dirs=[src],
                                       required_skills=[src.name], skill_check=check,
                                       on_step=lambda *args: steps.append(args))
                self.assertFalse(result["failed"])
                record = json.loads(self.capture_path.read_text(encoding="utf-8"))
                copies = Path(record["gemini_home"]) / ".gemini" / "required_reading"
                self.assertEqual(record["settings"]["context"]["includeDirectories"], [str(copies)])
                self.assertIn("plan", record["args"])
                self.assertFalse(copies.exists())
                log = Path(result["cli_events_path"]).read_text(encoding="utf-8")
                self.assertNotIn("Fixture-private content", log + str(steps))
                self.assertNotIn("AS-READ-", str(steps))
                if mode == "skill_read":
                    self.assertEqual(check.verify(result["text"]), "Finished")
                else:
                    with self.assertRaises(ValueError):
                        check.verify(result["text"])

    def test_gemini_provider_defaults_to_gemini_cli_and_serial_concurrency(self):
        pool = self.subagents.list_pool()
        self.assertEqual(len(pool), 1)
        node = pool[0]
        self.assertEqual(node["api_mode"], "gemini_cli")
        self.assertEqual(node["max_concurrency"], 1)
        self.assertFalse(node["enabled"])

    def test_gemini_cli_direct_mcp_async_monitoring_and_output_isolation(self):
        self.subagents.update_pool_node({
            "node_id": "provider:" + self.provider_id,
            "enabled": True,
            "api_mode": "gemini_cli",
            "max_permission_mode": "workspace_write",
        })
        spawned, is_err = self.mcp._dispatch_tool("subagent_spawn", {
            "title": "Inspect repo via Gemini",
            "prompt": "Check hello.txt and summarize",
            "node_id": "provider:" + self.provider_id,
            "permission_mode": "workspace_write",
            "workspace_dir": str(self.workspace),
            "wait": False,
        }, "antigravity")
        self.assertFalse(is_err)
        run_id = spawned["run_id"]
        self.assertEqual(spawned["api_mode"], "gemini_cli")

        done = self.subagents.wait([run_id], timeout_seconds=15)[0]
        self.assertEqual(done["status"], "completed")
        self.assertEqual(done["api_mode"], "gemini_cli")
        self.assertEqual(done["input_tokens"], 240)
        self.assertEqual(done["cached_input_tokens"], 40)
        self.assertEqual(done["output_tokens"], 90)

        status_res, is_err = self.mcp._dispatch_tool("subagent_status", {"run_id": run_id}, "antigravity")
        self.assertFalse(is_err)
        self.assertTrue(status_res["all_done"])
        self.assertEqual(status_res["format_status"], "sanitized_ok")
        self.assertEqual(status_res["delivery_summary"]["summary"], "Direct Gemini CLI completed cleanly.")
        self.assertNotIn("result", status_res)
        q_info = status_res["quarantine"]
        self.assertTrue(Path(q_info["cli_events_path"]).is_file())
        self.assertNotIn("AIza-top-secret-999", Path(q_info["cli_events_path"]).read_text(encoding="utf-8"))

        captured = json.loads(self.capture_path.read_text(encoding="utf-8"))
        self.assertEqual(captured["base_url"], "http://127.0.0.1:19997")
        self.assertFalse(captured["openai_api_key_present"])
        self.assertIn("stream-json", captured["args"])
        self.assertIn("auto_edit", captured["args"])
        self.assertFalse(Path(captured["gemini_home"]).exists())
        self.assertEqual(len(self.notifications), 1)

    def test_gemini_cli_failure_has_no_retry_no_failover_and_redacts_secret(self):
        self.mode_path.write_text("fail_429", encoding="utf-8")
        self.subagents.update_pool_node({
            "node_id": "provider:" + self.provider_id,
            "enabled": True,
            "api_mode": "gemini_cli",
            "max_permission_mode": "workspace_write",
            "cooldown_seconds": 30,
        })
        self.subagents.save_endpoint({
            "name": "BackupGemini",
            "protocol": "gemini",
            "api_mode": "gemini_cli",
            "base_url": "http://127.0.0.1:19996",
            "model": "gemini-4-neon",
            "api_key": "AIza-backup-key",
            "enabled": True,
            "max_permission_mode": "workspace_write",
        })
        run = self.subagents.spawn(
            title="Fail fast",
            prompt="Check",
            node_id="provider:" + self.provider_id,
            permission_mode="workspace_write",
            workspace_dir=str(self.workspace),
            allow_failover=False,
        )
        done = self.subagents.wait([run["id"]], timeout_seconds=15)[0]
        self.assertEqual(done["status"], "failed")
        self.assertEqual(done["http_status"], 429)
        self.assertIsNone(done["failover_from"])
        self.assertNotIn("AIza-top-secret-999", done["error_message"])
        self.assertIn("[REDACTED]", done["error_message"])
        self.assertEqual(int(self.counter_path.read_text(encoding="utf-8")), 1)
        node = next(n for n in self.subagents.list_pool() if n["node_id"] == "provider:" + self.provider_id)
        self.assertFalse(node["healthy"])

    def test_gemini_cli_permission_flags_and_cancel(self):
        self.subagents.update_pool_node({
            "node_id": "provider:" + self.provider_id,
            "enabled": True,
            "api_mode": "gemini_cli",
            "max_permission_mode": "full_access",
        })
        for perm, expected_flag in (("workspace_write", "auto_edit"), ("full_access", "yolo")):
            with self.subTest(permission_mode=perm):
                self.capture_path.unlink(missing_ok=True)
                run = self.subagents.spawn(
                    title=f"Perm {perm}",
                    prompt="Do work",
                    node_id="provider:" + self.provider_id,
                    permission_mode=perm,
                    workspace_dir=str(self.workspace),
                )
                done = self.subagents.wait([run["id"]], timeout_seconds=15)[0]
                self.assertEqual(done["status"], "completed")
                captured = json.loads(self.capture_path.read_text(encoding="utf-8"))
                self.assertIn(expected_flag, captured["args"])

        self.mode_path.write_text("stall_stdin", encoding="utf-8")
        run = self.subagents.spawn(
            title="Long sleep",
            prompt="x" * (64 * 1024),
            node_id="provider:" + self.provider_id,
            permission_mode="workspace_write",
            workspace_dir=str(self.workspace),
        )
        for _ in range(50):
            if int(self.counter_path.read_text(encoding="utf-8")) >= 3:
                break
            time.sleep(0.1)
        self.subagents.cancel(run["id"])
        done = self.subagents.wait([run["id"]], timeout_seconds=10)[0]
        self.assertEqual(done["status"], "cancelled")

    def test_key_redaction_oversized_event_early_exit_and_restrictions(self):
        for mode in ("none", "read_only", "unknown"):
            with self.subTest(mode=mode), self.assertRaisesRegex(ValueError, "仅支持"):
                self._run_cli(permission_mode=mode)
        with self.assertRaisesRegex(ValueError, "workspace_dir"):
            self._run_cli(workspace_dir=None)

        self.mode_path.write_text("echo_key", encoding="utf-8")
        actions, steps = [], []
        with patch.dict(os.environ, {"OPENAI_API_KEY": "unrelated", "GITHUB_TOKEN": "unrelated"}):
            result = self._run_cli(on_action=actions.append, on_step=lambda *values: steps.append(values))
        self.assertEqual(result["text"], "result: [REDACTED]")
        capture = json.loads(self.capture_path.read_text(encoding="utf-8"))
        self.assertFalse(capture["unrelated_key_present"] or capture["openai_api_key_present"])
        saved = [Path(result[k]).read_text(encoding="utf-8") for k in ("cli_events_path", "cli_stderr_path")]
        self.assertIn("[REDACTED]", saved[0])
        self.assertNotIn("AIza-top-", str((actions, steps, result, saved)))

        self.mode_path.write_text("oversized_event", encoding="utf-8")
        res_big = self._run_cli()
        self.assertFalse(res_big["failed"])
        self.assertLess(len(Path(res_big["cli_events_path"]).read_bytes()), 10_000)

        self.mode_path.write_text("early_exit", encoding="utf-8")
        self.assertTrue(self._run_cli()["failed"])

    @unittest.skipUnless(os.name == "nt", "Windows npm launchers")
    def test_windows_launches_native_exe_or_node_js_without_batch_shell(self):
        scripts = self.root / "scripts & tools"
        entry = scripts / "node_modules" / "@google" / "gemini-cli" / "bundle" / "gemini.js"
        entry.parent.mkdir(parents=True)
        entry.touch()
        (scripts / "gemini.cmd").touch()
        (scripts / "node.exe").touch()
        with patch.dict(os.environ, {"PATH": str(scripts)}):
            self.assertEqual(find_gemini_command(), [str(scripts / "node.exe"), str(entry)])
            (scripts / "gemini.exe").touch()
            self.assertEqual(find_gemini_command(), [str(scripts / "gemini.exe")])
            with self.assertRaises(ValueError):
                find_gemini_command(str(scripts / "gemini.cmd"))
