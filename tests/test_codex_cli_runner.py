"""Offline regression tests for direct Codex CLI subagent execution and monitoring."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import tomllib
import unittest
from unittest.mock import patch

from agent_switch.codex_cli_runner import (
    CODEX_NATIVE_MAX_RETRIES, PROVIDER_KEY_ENV, _plain_skill_read, build_cli_env,
    build_direct_codex_config, find_codex_command, normalize_codex_cli_effort,
    prepare_windows_elevated_sandbox, run_codex_cli_direct,
)
from agent_switch.mcp_server import SubagentMCP
from agent_switch.storage import Store
from agent_switch.subagents import SubagentManager
from agent_switch.telemetry import Telemetry
from tests.test_core import TestCipher


FAKE_CODEX_SCRIPT = r'''
import json
import os
from pathlib import Path
import sys
import time
import tomllib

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

out_file = None
for idx, val in enumerate(args):
    if val in ("-o", "--output-last-message") and idx + 1 < len(args):
        out_file = Path(args[idx + 1])

codex_home = Path(os.environ["CODEX_HOME"])
cfg_text = (codex_home / "config.toml").read_text(encoding="utf-8")
cfg = tomllib.loads(cfg_text)
secret = os.environ[cfg["model_providers"]["custom"]["env_key"]]

record = {
    "args": args,
    "cwd": os.getcwd(),
    "device_limits": [os.environ.get(k) for k in ("CUDA_VISIBLE_DEVICES", "HIP_VISIBLE_DEVICES", "ROCR_VISIBLE_DEVICES")],
    "prompt": prompt,
    "codex_home": str(codex_home),
    "config": cfg,
    "openai_api_key_present": "OPENAI_API_KEY" in os.environ,
    "openai_base_url_present": "OPENAI_BASE_URL" in os.environ,
    "unrelated_key_present": "GITHUB_TOKEN" in os.environ,
}
capture_path.write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")

def emit(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()

if mode.startswith("pipeline_"):
    tid = "decafbad-1234-5678-9000-123456789abc"
    emit({"type": "thread.started", "thread_id": tid})
    emit({"type": "turn.started"})
    if "resume" in args:
        first = json.loads((fixture / "initial.json").read_bytes())
        assert args[-3:] == ["resume", tid, "-"] and args[:-3] == first["args"][:-1]
        assert (record["cwd"], record["config"], record["codex_home"]) == (first["cwd"], first["config"], first["codex_home"])
        assert prompt and first["prompt"] not in prompt
        if mode != "pipeline_twice":
            emit({"type": "item.completed", "item": {"type": "agent_message", "text": "continued"}})
            emit({"type": "turn.completed"})
            sys.exit(0)
    else:
        record["args"][args.index("-o") + 1] = str(out_file.with_name("resumed_message.md"))
        (fixture / "initial.json").write_text(json.dumps(record))
        out_file.write_text("unfinished")
        folder = codex_home / "sessions" / "2026" / "01" / "23"
        folder.mkdir(parents=True)
        metadata = {"id": tid, "source": "exec", "model_provider": "custom", "cwd": os.getcwd()}
        if mode == "pipeline_wrong_id":
            metadata["id"] = "different"
        rows = [{"type": "session_meta", "payload": metadata},
                {"type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"text": prompt}]}}]
        if mode != "pipeline_early":
            for idx in (1, 2):
                emit({"type": "item.completed", "item": {"type": "command_execution", "command": "dir", "exit_code": 0}})
                rows.append({"type": "response_item", "payload": {"type": "function_call", "call_id": str(idx)}})
                if mode != "pipeline_incomplete" or idx == 1:
                    rows.append({"type": "response_item", "payload": {"type": "function_call_output", "call_id": str(idx), "output": "done"}})
        if mode == "pipeline_pending":
            emit({"type": "item.started", "item": {"type": "file_change", "id": "writing"}})
        (folder / f"rollout-test-{tid}.jsonl").write_text("\n".join(map(json.dumps, rows)))
    msg = {"pipeline_http": "429 Too Many Requests", "pipeline_auth": "403 permission denied"}.get(mode, "stream disconnected")
    emit({"type": "turn.failed", "error": {"message": msg}})
    sys.exit(1)

emit({"type": "thread.started", "thread_id": "thread-fake-001"})
emit({"type": "turn.started"})

if mode == "fail_429":
    emit({"type": "error", "message": f"429 Too Many Requests for key {secret}"})
    emit({"type": "turn.failed", "error": {"message": f"429 Too Many Requests with {secret}"}})
    sys.stderr.write(f"upstream failed: 429 Too Many Requests token={secret}\n")
    sys.stderr.flush()
    sys.exit(1)

if mode == "fail_first_disconnect":
    if count == 0:
        emit({"type": "error", "message": "Reconnecting... 1/5 (stream disconnected)"})
        emit({"type": "error", "message": "stream disconnected before completion: error sending request for url"})
        emit({"type": "turn.failed", "error": {"message": "stream disconnected before completion: error sending request for url"}})
        sys.exit(1)

if mode == "recover_after_reconnect":
    emit({"type": "error", "message": "Reconnecting... 1/5"})
    emit({"type": "error", "message": "stream disconnected - retrying sampling request (2/5 in 400ms)..."})

if mode == "stall_after_event":
    emit({"type": "item.started", "item": {"type": "command_execution", "command": "dir"}})
    sys.stderr.write("partial stderr before timeout\n")
    sys.stderr.flush()
    time.sleep(30)

if mode == "early_exit":
    sys.exit(0)

if mode == "oversized_event":
    emit({"type": "item.completed", "item": {"type": "command_execution", "command": "x" * (2 * 1024 * 1024)}})

if mode == "echo_key":
    cmd = "p" * 62 + secret
    emit({"type": "item.started", "item": {"type": "command_execution", "command": cmd}})
    emit({"type": "item.completed", "item": {"type": "command_execution", "command": cmd, "aggregated_output": "o" * 594 + secret}})
    emit({"type": "item.completed", "item": {"type": "agent_message", "text": secret}})
    emit({"type": "turn.completed"})
    out_file.write_text("result: " + secret, encoding="utf-8")
    sys.stderr.write("stderr: " + secret)
    sys.exit(0)

if mode == "unstructured":
    reply = "Plain raw response without delivery JSON contract."
    emit({"type": "item.completed", "item": {"type": "agent_message", "text": reply}})
    emit({"type": "turn.completed", "usage": {"input_tokens": 120, "cached_input_tokens": 20, "output_tokens": 45}})
    if out_file:
        out_file.write_text(reply, encoding="utf-8")
    sys.exit(0)

emit({"type": "item.started", "item": {"type": "command_execution", "command": "dir"}})
emit({"type": "item.completed", "item": {"type": "command_execution", "command": "dir", "exit_code": 0, "aggregated_output": "hello.txt"}})
structured = (
    "<DERIVATION_LOG>\nLong raw derivation that must stay quarantined.\n</DERIVATION_LOG>\n"
    "<DELIVERY_SUMMARY_JSON>\n"
    + json.dumps({
        "status": "done",
        "summary": "Direct Codex CLI completed cleanly.",
        "changed_files": [],
        "assumption_changes": [],
        "open_risks": [],
        "self_check": "verified via fake codex cli",
    }, ensure_ascii=False)
    + "\n</DELIVERY_SUMMARY_JSON>\n"
)
emit({"type": "item.completed", "item": {"type": "agent_message", "text": structured}})
emit({"type": "turn.completed", "usage": {"input_tokens": 210, "cached_input_tokens": 50, "output_tokens": 80}})
if out_file:
    out_file.write_text(structured, encoding="utf-8")
sys.exit(0)
'''


class CodexCliRunnerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        (self.workspace / "hello.txt").write_text("needle\n", encoding="utf-8")

        self.fake_cli = self.root / "fake_codex.py"
        self.fake_cli.write_text(FAKE_CODEX_SCRIPT, encoding="utf-8")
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
            codex_command=[sys.executable, str(self.fake_cli)],
        )
        self.mcp = SubagentMCP(self.store, self.subagents, "http://127.0.0.1:19876")

        self.provider_id = "codex-site-1"
        self.store.update(lambda s: s["providers"].append({
            "id": self.provider_id,
            "name": "StrictRelay",
            "client": "codex",
            "protocol": "openai",
            "base_url": "http://127.0.0.1:19999/v1",
            "model": "gpt-6.2-sol",
            "extra_models": ["gpt-6.2-astra"],
            "effort": "high",
            "has_key": True,
        }))
        self.store.put_secret("provider:" + self.provider_id, {"api_key": "sk-top-secret-999", "proxy_key": "local-key"})

    def tearDown(self):
        self.subagents.close()
        self.temp.cleanup()

    def _run_cli(self, **overrides):
        kwargs = dict(
            base_url="https://strict.example/v1", api_key="sk-top-secret-999", model="model",
            effort="", prompt="Describe the workspace", permission_mode="workspace_write",
            workspace_dir=str(self.workspace), timeout_seconds=15, cancel_event=threading.Event(),
            closing_check=lambda: False, node_name="TestNode", quarantine_dir=self.root / "quarantine",
            runtime_root=self.root / "runs", codex_command=[sys.executable, str(self.fake_cli)],
        )
        return run_codex_cli_direct(**(kwargs | overrides))

    def test_cpu_only_is_scoped_to_the_requested_worker(self):
        with patch.dict(os.environ, {"CUDA_VISIBLE_DEVICES": "2"}):
            self._run_cli(cpu_only=True)
            limited = json.loads(self.capture_path.read_text(encoding="utf-8"))
            self.assertEqual(limited["device_limits"], ["-1"] * 3)
            self._run_cli()
            standard = json.loads(self.capture_path.read_text(encoding="utf-8"))
            self.assertNotEqual(standard["device_limits"], limited["device_limits"])
            self.assertEqual(os.environ["CUDA_VISIBLE_DEVICES"], "2")

    def test_build_direct_codex_config_has_no_catalog_or_prompt_override(self):
        text = build_direct_codex_config("https://strict.example/v1", "gpt-6.2-sol", "medium")
        parsed = tomllib.loads(text)
        self.assertEqual(parsed["model_provider"], "custom")
        self.assertEqual(parsed["model"], "gpt-6.2-sol")
        self.assertEqual(parsed["model_reasoning_effort"], "medium")
        self.assertEqual(normalize_codex_cli_effort("max"), "xhigh")
        self.assertEqual(normalize_codex_cli_effort("ultra"), "xhigh")
        self.assertEqual(normalize_codex_cli_effort("unknown_tier"), "")
        self.assertEqual(parsed["approval_policy"], "never")
        self.assertNotIn("model_catalog_json", parsed)
        self.assertNotIn("base_instructions", parsed)
        self.assertNotIn("mcp_servers", parsed)
        route = parsed["model_providers"]["custom"]
        self.assertEqual(route["base_url"], "https://strict.example/v1")
        self.assertEqual(route["wire_api"], "responses")
        self.assertEqual(route["env_key"], PROVIDER_KEY_ENV)
        self.assertNotIn("experimental_bearer_token", route)
        self.assertIn(PROVIDER_KEY_ENV, parsed["shell_environment_policy"]["exclude"])
        self.assertEqual(route["request_max_retries"], CODEX_NATIVE_MAX_RETRIES)
        self.assertEqual(route["stream_max_retries"], CODEX_NATIVE_MAX_RETRIES)
        self.assertFalse(route["supports_websockets"])
        self.assertFalse(route["requires_openai_auth"])

        elevated = tomllib.loads(build_direct_codex_config(
            "https://strict.example/v1", "gpt-6.2-sol", "medium", windows_elevated_sandbox=True,
        ))
        self.assertEqual(elevated["windows"]["sandbox"], "elevated")
        self.assertTrue(elevated["sandbox_workspace_write"]["network_access"])

    def test_nested_workspace_ignores_project_provider_overrides(self):
        (self.workspace / ".git").mkdir()
        nested = self.workspace / "components" / "nested"
        nested.mkdir(parents=True)
        result = self._run_cli(workspace_dir=str(nested))
        self.assertFalse(result["failed"])
        capture = json.loads(self.capture_path.read_text(encoding="utf-8"))
        for directory in (self.workspace, nested):
            self.assertEqual(capture["config"]["projects"][str(directory.resolve())]["trust_level"], "untrusted")
        self.assertIn("workspace-write", capture["args"])

    def test_codex_provider_defaults_to_codex_cli_and_serial_concurrency(self):
        pool = self.subagents.list_pool()
        self.assertEqual(len(pool), 1)
        node = pool[0]
        self.assertEqual(node["api_mode"], "codex_cli")
        self.assertEqual(node["max_concurrency"], 1)
        self.assertFalse(node["enabled"])

    def test_codex_cli_direct_mcp_async_monitoring_and_output_isolation(self):
        self.subagents.update_pool_node({
            "node_id": "provider:" + self.provider_id,
            "enabled": True,
            "api_mode": "codex_cli",
            "max_permission_mode": "workspace_write",
        })
        spawned, is_err = self.mcp._dispatch_tool("subagent_spawn", {
            "title": "Inspect repo",
            "prompt": "Check hello.txt and summarize",
            "node_id": "provider:" + self.provider_id,
            "permission_mode": "workspace_write",
            "workspace_dir": str(self.workspace),
            "wait": False,
        }, "antigravity")
        self.assertFalse(is_err)
        run_id = spawned["run_id"]
        self.assertEqual(spawned["api_mode"], "codex_cli")

        done = self.subagents.wait([run_id], timeout_seconds=15)[0]
        self.assertEqual(done["status"], "completed")
        self.assertEqual(done["api_mode"], "codex_cli")
        self.assertEqual(done["input_tokens"], 210)
        self.assertEqual(done["cached_input_tokens"], 50)
        self.assertEqual(done["output_tokens"], 80)

        status_res, is_err = self.mcp._dispatch_tool("subagent_status", {"run_id": run_id}, "antigravity")
        self.assertFalse(is_err)
        self.assertTrue(status_res["all_done"])
        run_summary = status_res
        self.assertEqual(run_summary["format_status"], "sanitized_ok")
        self.assertEqual(run_summary["delivery_summary"]["summary"], "Direct Codex CLI completed cleanly.")
        self.assertNotIn("result", run_summary)
        q_info = run_summary["quarantine"]
        self.assertTrue(Path(q_info["cli_events_path"]).is_file())
        self.assertNotIn("sk-top-secret-999", Path(q_info["cli_events_path"]).read_text(encoding="utf-8"))

        captured = json.loads(self.capture_path.read_text(encoding="utf-8"))
        self.assertEqual(captured["config"]["model_providers"]["custom"]["base_url"], "http://127.0.0.1:19999/v1")
        self.assertNotIn("model_catalog_json", captured["config"])
        self.assertFalse(captured["openai_api_key_present"])
        self.assertFalse(captured["openai_base_url_present"])
        self.assertIn("--json", captured["args"])
        self.assertIn("--ephemeral", captured["args"])
        self.assertIn("plugins", captured["args"])
        self.assertIn("multi_agent", captured["args"])
        self.assertIn("workspace-write", captured["args"])
        self.assertFalse(Path(captured["codex_home"]).exists())
        self.assertEqual(len(self.notifications), 1)

    def test_codex_cli_failure_respects_allow_failover_false_and_redacts_secret(self):
        self.mode_path.write_text("fail_429", encoding="utf-8")
        self.subagents.update_pool_node({
            "node_id": "provider:" + self.provider_id,
            "enabled": True,
            "api_mode": "codex_cli",
            "max_permission_mode": "workspace_write",
            "cooldown_seconds": 30,
        })
        self.subagents.save_endpoint({
            "name": "BackupNode",
            "protocol": "openai",
            "api_mode": "codex_cli",
            "base_url": "http://127.0.0.1:19998/v1",
            "model": "gpt-6.2-sol",
            "api_key": "sk-backup-key",
            "enabled": True,
            "max_permission_mode": "workspace_write",
        })
        run = self.subagents.spawn(
            title="Fail fast",
            prompt="Check",
            node_id="provider:" + self.provider_id,
            permission_mode="workspace_write", workspace_dir=str(self.workspace),
            allow_failover=False,
        )
        done = self.subagents.wait([run["id"]], timeout_seconds=15)[0]
        self.assertEqual(done["status"], "failed")
        self.assertEqual(done["http_status"], 429)
        self.assertIsNone(done["failover_from"])
        self.assertNotIn("sk-top-secret-999", done["error_message"])
        self.assertIn("[REDACTED]", done["error_message"])
        self.assertEqual(int(self.counter_path.read_text(encoding="utf-8")), 1)
        node = next(n for n in self.subagents.list_pool() if n["node_id"] == "provider:" + self.provider_id)
        self.assertFalse(node["healthy"])

    def test_codex_cli_persistent_disconnect_triggers_cooldown_and_switches_site(self):
        self.mode_path.write_text("fail_first_disconnect", encoding="utf-8")
        self.subagents.update_pool_node({
            "node_id": "provider:" + self.provider_id,
            "enabled": True,
            "api_mode": "codex_cli",
            "priority": 10,
            "max_permission_mode": "workspace_write",
            "cooldown_seconds": 30,
        })
        ep = self.subagents.save_endpoint({
            "name": "BackupNode",
            "protocol": "openai",
            "api_mode": "codex_cli",
            "base_url": "http://127.0.0.1:19998/v1",
            "model": "gpt-6.1-sol",
            "api_key": "sk-backup-key",
            "priority": 40,
            "enabled": True,
            "max_permission_mode": "workspace_write",
        })["endpoint"]
        run = self.subagents.spawn(
            title="Auto failover",
            prompt="Check workspace",
            permission_mode="workspace_write",
            workspace_dir=str(self.workspace),
        )
        done = self.subagents.wait([run["id"]], timeout_seconds=15)[0]
        self.assertEqual(done["status"], "completed")
        self.assertEqual(done["failover_from"], "StrictRelay")
        self.assertEqual(done["node_id"], "endpoint:" + ep["id"])
        self.assertEqual(done["model"], "gpt-6.1-sol")
        self.assertEqual(int(self.counter_path.read_text(encoding="utf-8")), 2)
        first_node = next(n for n in self.subagents.list_pool() if n["node_id"] == "provider:" + self.provider_id)
        self.assertFalse(first_node["healthy"])
        steps = self.subagents.get_run(run["id"], include_steps=True)["steps"]
        self.assertTrue(any(s["kind"] == "failover" for s in steps))

    def test_native_reconnect_warnings_record_retry_steps_and_complete(self):
        self.mode_path.write_text("recover_after_reconnect", encoding="utf-8")
        steps = []
        result = self._run_cli(on_step=lambda *vals: steps.append(vals))
        self.assertFalse(result["failed"])
        self.assertGreaterEqual(sum(1 for kind, *_ in steps if kind == "retry"), 2)

    def test_pipeline_resumes_fresh_matching_session_once_after_tools(self):
        for case in ("disconnect", "http", "twice"):
            with self.subTest(case=case):
                self.mode_path.write_text("pipeline_" + case, encoding="utf-8")
                self.counter_path.write_text("0")
                steps, progress = [], []
                result = self._run_cli(pipeline_recovery=True, can_resume=lambda: True,
                                       on_progress=lambda: progress.append(True),
                                       on_step=lambda *vals: steps.append(vals))
                self.assertEqual(self.counter_path.read_text(), "2")
                self.assertEqual(len(progress), 2)
                self.assertEqual(sum(s[0] == "retry" for s in steps), 1)
                self.assertEqual(result["failed"], case == "twice", result)
                if not result["failed"]:
                    self.assertEqual(result["text"], "continued")
                self.assertEqual(list((self.root / "runs").iterdir()), [])

    def test_no_pipeline_resume_without_verified_progress_or_authorization(self):
        for case in ("early", "auth", "wrong_id", "pending", "incomplete", "cutoff", "ordinary"):
            with self.subTest(case=case):
                self.mode_path.write_text("pipeline_" + case, encoding="utf-8")
                self.counter_path.write_text("0")
                result = self._run_cli(pipeline_recovery=case != "ordinary", can_resume=lambda: case != "cutoff")
                self.assertTrue(result["failed"])
                self.assertEqual(self.counter_path.read_text(), "1")
                self.assertEqual(list((self.root / "runs").iterdir()), [])

    def test_only_a_single_exact_staged_skill_read_is_classified_as_safe(self):
        path = str(self.root / "required_reading" / "fixture" / "SKILL.md")
        read = f"Get-Content -Raw -Encoding UTF8 -LiteralPath '{path}'"
        self.assertTrue(_plain_skill_read(read, {path}))
        for cmd in (read + "; foo", read + "\nfoo", "foo | " + read, read + " > test",
                    read.replace("fixture", "other"), read.replace("Get-Content", "Set-Content")):
            self.assertFalse(_plain_skill_read(cmd, {path}))

    def test_timeout_persists_quarantine_events_and_stderr_for_diagnostics(self):
        self.mode_path.write_text("stall_after_event", encoding="utf-8")
        q_dir = self.root / "timeout_q"
        with patch("agent_switch.codex_cli_runner.max", side_effect=lambda a, b: b):
            result = self._run_cli(timeout_seconds=1, quarantine_dir=q_dir)
        self.assertTrue(result["failed"])
        self.assertIn("执行超时", result["error_message"])
        self.assertTrue(Path(result["cli_events_path"]).is_file())
        self.assertTrue(Path(result["cli_stderr_path"]).is_file())
        self.assertIn("partial stderr", Path(result["cli_stderr_path"]).read_text(encoding="utf-8"))

    def test_cli_env_system_proxy_fallback_and_loopback_bypass(self):
        with patch.dict(os.environ, {}, clear=True), \
             patch("urllib.request.getproxies", return_value={"http": "127.0.0.1:7890", "https": "http://127.0.0.1:7890"}):
            env = build_cli_env()
        self.assertEqual(env["HTTP_PROXY"], "http://127.0.0.1:7890")
        self.assertEqual(env["HTTPS_PROXY"], "http://127.0.0.1:7890")
        self.assertIn("127.0.0.1", env["NO_PROXY"])

    def _make_elevated_sandbox_host(self):
        host_home = self.root / "host_codex"
        (host_home / ".sandbox-bin").mkdir(parents=True)
        (host_home / ".sandbox-bin" / "codex-command-runner.exe").write_bytes(b"MZ")
        (host_home / ".sandbox-secrets").mkdir()
        (host_home / ".sandbox-secrets" / "sandbox_users.json").write_text("{}", encoding="utf-8")
        (host_home / ".sandbox").mkdir()
        (host_home / ".sandbox" / "setup_marker.json").write_text("{}", encoding="utf-8")
        (host_home / "auth.json").write_text('{"OPENAI_API_KEY":"secret"}', encoding="utf-8")
        (host_home / "config.toml").write_text('[windows]\nsandbox = "elevated"\n', encoding="utf-8")
        return host_home

    @unittest.skipUnless(os.name == "nt", "Windows sandbox junction setup")
    def test_windows_elevated_sandbox_mounts_junctions_without_copying_auth(self):
        host_home = self._make_elevated_sandbox_host()
        isolated = self.root / "isolated_home"
        isolated.mkdir()
        with patch("agent_switch.codex_cli_runner.subprocess.run") as run_icacls:
            run_icacls.return_value.returncode = 0
            mounted = prepare_windows_elevated_sandbox(
                isolated, ["codex.exe"], host_codex_home=host_home,
            )
        self.assertTrue(mounted)
        self.assertTrue((isolated / ".sandbox-bin" / "codex-command-runner.exe").is_file())
        self.assertTrue((isolated / ".sandbox-secrets" / "sandbox_users.json").is_file())
        self.assertTrue((isolated / ".sandbox" / "setup_marker.json").is_file())
        self.assertFalse((isolated / "auth.json").exists())

    @unittest.skipUnless(os.name == "nt", "Windows sandbox junction setup")
    def test_windows_elevated_sandbox_keeps_preexisting_paths_on_failure(self):
        host_home = self._make_elevated_sandbox_host()
        isolated = self.root / "isolated_home"
        marker = isolated / ".sandbox" / "setup_marker.json"
        marker.parent.mkdir(parents=True)
        marker.write_text("existing marker", encoding="utf-8")
        previous_secrets = isolated / ".sandbox-secrets"
        previous_secrets.mkdir()

        with patch("agent_switch.codex_cli_runner.tomllib.loads", side_effect=ValueError("fixture config failure")):
            self.assertFalse(prepare_windows_elevated_sandbox(isolated, ["codex.exe"], host_codex_home=host_home))
        self.assertEqual(marker.read_text(encoding="utf-8"), "existing marker")
        self.assertTrue(previous_secrets.is_dir())

        self.assertFalse(prepare_windows_elevated_sandbox(isolated, ["codex.exe"], host_codex_home=host_home))
        self.assertEqual(marker.read_text(encoding="utf-8"), "existing marker")
        self.assertTrue(previous_secrets.is_dir())
        self.assertFalse(os.path.lexists(isolated / ".sandbox-bin"))

    @unittest.skipUnless(os.name == "nt", "Windows sandbox junction setup")
    def test_windows_elevated_sandbox_removes_new_paths_on_late_failure(self):
        host_home = self._make_elevated_sandbox_host()
        isolated = self.root / "isolated_home"
        isolated.mkdir()
        with (patch("agent_switch.codex_cli_runner.subprocess.run") as run_icacls,
              patch("agent_switch.codex_cli_runner.atomic_write", side_effect=OSError("fixture marker failure")) as write):
            run_icacls.return_value.returncode = 0
            self.assertFalse(prepare_windows_elevated_sandbox(isolated, ["codex.exe"], host_codex_home=host_home))
        write.assert_called_once()
        self.assertEqual(list(isolated.iterdir()), [])
        self.assertTrue((host_home / ".sandbox-bin" / "codex-command-runner.exe").is_file())
        self.assertTrue((host_home / ".sandbox-secrets" / "sandbox_users.json").is_file())

    def test_codex_cli_unstructured_output_skips_auto_repair_turn(self):
        self.mode_path.write_text("unstructured", encoding="utf-8")
        self.subagents.update_pool_node({
            "node_id": "provider:" + self.provider_id,
            "enabled": True,
            "api_mode": "codex_cli",
            "max_permission_mode": "workspace_write",
        })
        run = self.subagents.spawn(
            title="Unstructured",
            prompt="Answer directly",
            node_id="provider:" + self.provider_id,
            permission_mode="workspace_write", workspace_dir=str(self.workspace),
            output_isolation=True,
            auto_repair_format=True,
        )
        done = self.subagents.wait([run["id"]], timeout_seconds=15)[0]
        self.assertEqual(done["status"], "completed")
        self.assertEqual(done["format_status"], "quarantined_unstructured")
        self.assertEqual(int(self.counter_path.read_text(encoding="utf-8")), 1)

    def test_codex_cli_cancel_terminates_running_process(self):
        self.mode_path.write_text("stall_stdin", encoding="utf-8")
        self.subagents.update_pool_node({
            "node_id": "provider:" + self.provider_id,
            "enabled": True,
            "api_mode": "codex_cli",
            "max_permission_mode": "workspace_write",
        })
        run = self.subagents.spawn(
            title="Long sleep",
            prompt="x" * (120 * 1024),
            node_id="provider:" + self.provider_id,
            permission_mode="workspace_write", workspace_dir=str(self.workspace),
        )
        for _ in range(50):
            if self.counter_path.exists():
                break
            time.sleep(0.1)
        self.assertTrue(self.counter_path.exists())
        self.subagents.cancel(run["id"])
        done = self.subagents.wait([run["id"]], timeout_seconds=10)[0]
        self.assertEqual(done["status"], "cancelled")

    def test_codex_cli_permission_flags_mapping(self):
        self.subagents.update_pool_node({
            "node_id": "provider:" + self.provider_id,
            "enabled": True,
            "api_mode": "codex_cli",
            "max_permission_mode": "full_access",
        })
        cases = [
            ("workspace_write", str(self.workspace), "workspace-write"),
            ("full_access", str(self.workspace), "--dangerously-bypass-approvals-and-sandbox"),
        ]
        for perm, ws, expected_flag in cases:
            with self.subTest(permission_mode=perm):
                self.capture_path.unlink(missing_ok=True)
                run = self.subagents.spawn(
                    title=f"Perm {perm}",
                    prompt="Do work",
                    node_id="provider:" + self.provider_id,
                    permission_mode=perm,
                    workspace_dir=ws,
                )
                done = self.subagents.wait([run["id"]], timeout_seconds=15)[0]
                self.assertEqual(done["status"], "completed")
                captured = json.loads(self.capture_path.read_text(encoding="utf-8"))
                self.assertIn(expected_flag, captured["args"])
                self.assertEqual(Path(captured["cwd"]).resolve(), self.workspace.resolve())

    def test_restricted_permissions_fail_before_launch(self):
        for mode in ("none", "read_only", "unknown"):
            with self.subTest(mode=mode), self.assertRaisesRegex(ValueError, "仅支持"):
                self._run_cli(permission_mode=mode)
        with self.assertRaisesRegex(ValueError, "workspace_dir"):
            self._run_cli(workspace_dir=None)
        self.assertFalse(self.counter_path.exists())

    def test_key_is_redacted_before_clipping_and_not_stored_in_config(self):
        self.mode_path.write_text("echo_key", encoding="utf-8")
        actions, steps = [], []
        with patch.dict(os.environ, {"OPENAI_API_KEY": "unrelated", "GITHUB_TOKEN": "unrelated"}):
            result = self._run_cli(on_action=actions.append, on_step=lambda *values: steps.append(values))
        self.assertEqual(result["text"], "result: [REDACTED]")
        capture = json.loads(self.capture_path.read_text(encoding="utf-8"))
        self.assertFalse(capture["unrelated_key_present"] or capture["openai_api_key_present"])
        self.assertNotIn("sk-top-secret", json.dumps(capture))
        saved = [Path(result[k]).read_text(encoding="utf-8") for k in ("cli_events_path", "cli_stderr_path")]
        self.assertIn("[REDACTED]", saved[0])
        self.assertNotIn("sk-top-", str((actions, steps, result, saved)))

    def test_large_event_does_not_consume_the_transcript_or_hide_completion(self):
        self.mode_path.write_text("oversized_event", encoding="utf-8")
        result = self._run_cli()
        self.assertFalse(result["failed"])
        events = Path(result["cli_events_path"]).read_bytes()
        self.assertLess(len(events), 10_000)
        self.assertIn(b"turn.completed", events)

    def test_zero_exit_without_completion_fails(self):
        self.mode_path.write_text("early_exit", encoding="utf-8")
        self.assertTrue(self._run_cli()["failed"])

    def test_permission_revocation_interrupts_blocked_input_and_cleans_runtime(self):
        self.mode_path.write_text("stall_stdin", encoding="utf-8")

        def check_permission():
            if self.counter_path.exists():
                raise ValueError("节点权限已撤回")
            return False

        started = time.monotonic()
        with self.assertRaisesRegex(ValueError, "已撤回"):
            self._run_cli(prompt="x" * 128_000, closing_check=check_permission)
        self.assertLess(time.monotonic() - started, 12)
        self.assertFalse((self.root / "quarantine").exists())
        self.assertEqual(list((self.root / "runs").iterdir()), [])

    @unittest.skipUnless(os.name == "nt", "Windows npm launchers")
    def test_windows_launches_native_exe_or_node_js_without_batch_shell(self):
        scripts = self.root / "scripts & tools"
        entry = scripts / "node_modules" / "@openai" / "codex" / "bin" / "codex.js"
        entry.parent.mkdir(parents=True)
        entry.touch()
        (scripts / "codex.cmd").touch()
        (scripts / "node.exe").touch()
        with patch.dict(os.environ, {"PATH": str(scripts)}):
            self.assertEqual(find_codex_command(), [str(scripts / "node.exe"), str(entry)])
            (scripts / "codex.exe").touch()
            self.assertEqual(find_codex_command(), [str(scripts / "codex.exe")])
            with self.assertRaises(ValueError):
                find_codex_command(str(scripts / "codex.cmd"))
