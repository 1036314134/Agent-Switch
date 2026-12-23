"""Isolated tests for Subagent CLI-direct pool, concurrency scheduler, MCP server, and output isolation."""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
import unittest
from unittest.mock import patch
import urllib.error
import urllib.request

from agent_switch.server import Application, make_server
from agent_switch.storage import Store
from agent_switch.subagents import MAX_RESULT_TEXT
from tests.test_codex_cli_runner import FAKE_CODEX_SCRIPT
from tests.test_gemini_cli_runner import FAKE_GEMINI_SCRIPT


class MemoryCipher:
    def encrypt(self, value: bytes) -> bytes:
        return b"ENC:" + value

    def decrypt(self, value: bytes) -> bytes:
        assert value.startswith(b"ENC:")
        return value[4:]


class MockModelDirectory:
    """Local fake OpenAI / Gemini /models endpoint for explicit model discovery tests."""

    def __init__(self):
        self.requests = []
        self._lock = threading.Lock()
        parent = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def _send(self, code, content_type, body: bytes):
                self.send_response(code)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                auth = self.headers.get("Authorization") or self.headers.get("x-goog-api-key") or ""
                with parent._lock:
                    parent.requests.append({"method": "GET", "path": self.path, "auth": auth})
                if self.path.endswith("/models"):
                    if "/v1beta/" in self.path:
                        self._send(200, "application/json", json.dumps({
                            "models": [{"name": "models/gemini-4-neon"}, {"name": "models/gemini-4-carbon"}],
                        }).encode())
                        return
                    self._send(200, "application/json", json.dumps({
                        "data": [{"id": "gpt-6.2-sol"}, {"id": "gpt-6.1-sol"}],
                    }).encode())
                    return
                self._send(404, "application/json", b'{"error":{"message":"not found"}}')

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.origin = f"http://127.0.0.1:{self.server.server_address[1]}"

    def close(self):
        self.server.shutdown()
        self.server.server_close()


CUSTOM_FAKE_CODEX_SCRIPT = r'''
import json
import os
from pathlib import Path
import sys
import time
import tomllib

fixture = Path(__file__).parent
cfg_path = fixture / "behavior.json"
behavior = json.loads(cfg_path.read_text(encoding="utf-8")) if cfg_path.exists() else {}

args = sys.argv[1:]
prompt = sys.stdin.read()
out_file = None
for idx, val in enumerate(args):
    if val in ("-o", "--output-last-message") and idx + 1 < len(args):
        out_file = Path(args[idx + 1])

delay = float(behavior.get("delay", 0))
if delay > 0:
    time.sleep(delay)

codex_home = Path(os.environ["CODEX_HOME"])
cfg = tomllib.loads((codex_home / "config.toml").read_text(encoding="utf-8"))
model = cfg.get("model", "")
staged_skills = sorted(
    p.name for p in (codex_home / "skills").iterdir()
    if (p.is_dir() or p.is_symlink()) and (p / "SKILL.md").is_file()
) if (codex_home / "skills").exists() else []
(fixture / "last_skills.json").write_text(json.dumps(staged_skills, ensure_ascii=False), encoding="utf-8")

def emit(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()

emit({"type": "thread.started", "thread_id": "t-sub-001"})
emit({"type": "turn.started"})

for rel, content in (behavior.get("write_files") or {}).items():
    target = Path(os.getcwd()) / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    emit({"type": "item.completed", "item": {"type": "file_change", "path": rel}})

reply = behavior.get("reply")
if reply is None:
    reply = (
        "<DERIVATION_LOG>\nSECRET_RAW_DERIVATION_LINE_12345\nDetailed proof steps.\n</DERIVATION_LOG>\n"
        "<DELIVERY_SUMMARY_JSON>\n"
        + json.dumps({
            "summary": f"Completed task on {model} ```python\nprint(1)\n``` cleanly.",
            "assumption_changes": [{"id": "A1", "change": "Narrowed scope to core module"}],
            "changed_files": behavior.get("claimed_files", ["./agent_switch\\subagents.py"]),
            "self_check": "Ran 12 unit tests, all passed.",
            "open_risks": ["None observed"],
        }, ensure_ascii=False)
        + "\n</DELIVERY_SUMMARY_JSON>"
    )

(fixture / "last_prompt.txt").write_text(prompt, encoding="utf-8")
emit({"type": "item.completed", "item": {"type": "agent_message", "text": reply}})
emit({"type": "turn.completed", "usage": {"input_tokens": 30, "cached_input_tokens": 5, "output_tokens": 15}})
if out_file:
    out_file.write_text(reply, encoding="utf-8")
sys.exit(0)
'''


class SubagentTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.codex_home = self.root / "codex_home"
        self.gemini_home = self.root / "gemini_home"
        self.devin_home = self.root / "devin_home"
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        (self.workspace / "hello.txt").write_text("line1\nneedle_value\nline3\n", encoding="utf-8")

        self.cli_dir = self.root / "fake_clis"
        self.cli_dir.mkdir()
        self.fake_codex = self.cli_dir / "fake_codex.py"
        self.fake_codex.write_text(CUSTOM_FAKE_CODEX_SCRIPT, encoding="utf-8")
        self.codex_behavior = self.cli_dir / "behavior.json"
        self.codex_last_prompt = self.cli_dir / "last_prompt.txt"

        self.gem_dir = self.root / "fake_gemini_cli"
        self.gem_dir.mkdir()
        self.fake_gemini = self.gem_dir / "fake_gemini.py"
        self.fake_gemini.write_text(FAKE_GEMINI_SCRIPT, encoding="utf-8")
        (self.gem_dir / "mode.txt").write_text("ok", encoding="utf-8")

        self.upstream = MockModelDirectory()
        self.store = Store(self.root / "data", cipher=MemoryCipher())
        self.app = Application(
            self.store,
            "http://127.0.0.1:0",
            codex_home=self.codex_home,
            gemini_home=self.gemini_home,
            devin_home=self.devin_home,
            allow_local_upstream=True,
        )
        self.app.subagents.codex_command = [sys.executable, str(self.fake_codex)]
        self.app.subagents.gemini_command = [sys.executable, str(self.fake_gemini)]
        self.server = make_server(self.app, 0)
        port = self.server.server_address[1]
        self.origin = f"http://127.0.0.1:{port}"
        self.app.origin = self.origin
        self.app.subagents.origin = self.origin
        self.app.mcp.origin = self.origin
        self.server_thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.server_thread.start()

    def tearDown(self):
        self.app.close()
        self.server.shutdown()
        self.server.server_close()
        self.upstream.close()
        self.tmp.cleanup()

    def _set_codex_behavior(self, **kwargs):
        self.codex_behavior.write_text(json.dumps(kwargs, ensure_ascii=False), encoding="utf-8")

    def _api(self, path: str, body: dict | None = None):
        headers = {"X-Agent-Switch-Token": self.app.token}
        data = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(body).encode("utf-8")
        req = urllib.request.Request(self.origin + path, data=data, headers=headers, method="GET" if body is None else "POST")
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status, json.loads(resp.read())

    def _mcp(self, method: str, params: dict | None = None, *, req_id=1, url: str | None = None):
        payload = {"jsonrpc": "2.0", "method": method}
        if req_id is not None:
            payload["id"] = req_id
        if params is not None:
            payload["params"] = params
        req = urllib.request.Request(
            url or self.app.mcp.endpoint_url(),
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json", "User-Agent": "Antigravity/2.30"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read()
            return resp.status, json.loads(raw) if raw else None

    def test_cli_direct_only_policy_rejects_legacy_http_modes_and_normalizes_existing_rules(self):
        manager = self.app.subagents
        codex_prov = self.app.save_provider({
            "client": "codex", "name": "LegacyCodex", "protocol": "openai",
            "base_url": self.upstream.origin, "model": "gpt-6.2-sol", "api_key": "sk-legacy",
        })["provider"]
        gem_prov = self.app.save_provider({
            "client": "antigravity", "name": "LegacyGem", "protocol": "gemini",
            "base_url": self.upstream.origin, "model": "gemini-4-neon", "api_key": "AIza-legacy",
        })["provider"]
        codex_nid = "provider:" + codex_prov["id"]
        gem_nid = "provider:" + gem_prov["id"]

        # Inject legacy HTTP modes directly into stored state -> list_pool always exposes CLI direct modes
        self.store.update(lambda s: s["settings"].setdefault("subagent_pool", {}).update({
            codex_nid: {"enabled": True, "api_mode": "responses", "max_permission_mode": "workspace_write"},
            gem_nid: {"enabled": True, "api_mode": "gemini", "max_permission_mode": "workspace_write"},
        }))
        self.assertEqual(manager._find_node(codex_nid)["api_mode"], "codex_cli")
        self.assertEqual(manager._find_node(codex_nid)["max_concurrency"], 1)
        self.assertEqual(manager._find_node(gem_nid)["api_mode"], "gemini_cli")
        self.assertEqual(manager._find_node(gem_nid)["max_concurrency"], 1)

        # Updating or saving endpoints with legacy HTTP modes is rejected
        for bad_mode in ("responses", "chat", "gemini", "gemini_cli"):
            with self.assertRaisesRegex(ValueError, "CLI 直连"):
                manager.update_pool_node({"node_id": codex_nid, "api_mode": bad_mode})
            with self.assertRaisesRegex(ValueError, "CLI 直连"):
                manager.save_endpoint({
                    "name": "Bad", "protocol": "openai", "api_mode": bad_mode,
                    "base_url": self.upstream.origin, "model": "gpt-6.2-sol", "api_key": "sk-bad",
                })
        for bad_gem in ("gemini", "codex_cli", "codex_terminal", "chat"):
            with self.assertRaisesRegex(ValueError, "CLI 直连"):
                manager.update_pool_node({"node_id": gem_nid, "api_mode": bad_gem})
            with self.assertRaisesRegex(ValueError, "CLI 直连"):
                manager.save_endpoint({
                    "name": "BadGem", "protocol": "gemini", "api_mode": bad_gem,
                    "base_url": self.upstream.origin, "model": "gemini-4-neon", "api_key": "AIza-bad",
                })
        self.assertEqual(self.upstream.requests, [])

    def test_terminal_mode_survives_partial_updates_and_protocol_changes(self):
        manager = self.app.subagents
        provider = self.app.save_provider({
            "client": "codex", "name": "Terminal provider", "protocol": "openai",
            "base_url": self.upstream.origin, "model": "test", "api_key": "test-key",
        })["provider"]
        node_id = "provider:" + provider["id"]
        manager.update_pool_node({"node_id": node_id, "api_mode": "codex_terminal"})
        saved = manager.update_pool_node({"node_id": node_id, "enabled": True})
        self.assertEqual(saved["node"]["api_mode"], "codex_terminal")

        endpoint = manager.save_endpoint({
            "name": "Terminal endpoint", "protocol": "openai", "api_mode": "codex_terminal",
            "base_url": self.upstream.origin, "model": "test", "api_key": "test-key",
        })["endpoint"]
        eid = endpoint["id"]
        self.assertEqual(manager.save_endpoint({"id": eid, "name": "Renamed"})["endpoint"]["api_mode"], "codex_terminal")
        manager.update_pool_node({"node_id": "endpoint:" + eid, "api_mode": "codex_cli"})
        self.assertEqual(manager.save_endpoint({"id": eid})["endpoint"]["api_mode"], "codex_cli")
        changed = manager.save_endpoint({"id": eid, "protocol": "gemini", "api_key": "test-key"})
        self.assertEqual(changed["endpoint"]["api_mode"], "gemini_cli")
        self.assertEqual(self.upstream.requests, [])

    def test_terminal_mode_async_status_and_isolated_delivery(self):
        manager = self.app.subagents
        endpoint = manager.save_endpoint({
            "name": "Visible", "protocol": "openai", "api_mode": "codex_terminal",
            "base_url": self.upstream.origin, "model": "test", "api_key": "test-key",
        })["endpoint"]
        ready = threading.Event()
        finish = threading.Event()
        final_message = ("<DERIVATION_LOG>private test text" + "x" * MAX_RESULT_TEXT + "</DERIVATION_LOG>\n"
                         '<DELIVERY_SUMMARY_JSON>{"summary":"Checked hello.txt"}</DELIVERY_SUMMARY_JSON>')

        def terminal(**kwargs):
            self.assertIn("Read hello.txt", kwargs["prompt"])
            self.assertIn("<DELIVERY_SUMMARY_JSON>", kwargs["prompt"])
            self.assertEqual(kwargs["workspace_dir"], str(self.workspace))
            kwargs["on_action"]("终端正在执行任务")
            kwargs["on_step"]("tool_call", "工具调用完成", "")
            ready.set()
            self.assertTrue(finish.wait(8))
            return {"text": final_message}

        def call(name, arguments):
            _, response = self._mcp("tools/call", {"name": name, "arguments": arguments})
            return json.loads(response["result"]["content"][0]["text"])

        with patch("agent_switch.subagents.run_codex_terminal_direct", side_effect=terminal) as launched:
            started = call("subagent_spawn", {
                "title": "Terminal review", "node_id": "endpoint:" + endpoint["id"], "wait": False,
                "prompt": "Read hello.txt", "workspace_dir": str(self.workspace),
            })
            rid = started["run_id"]
            try:
                self.assertTrue(ready.wait(8))
                current = call("subagent_status", {"run_id": rid, "include_steps": True})
                self.assertEqual(current["api_mode"], "codex_terminal")
                self.assertEqual(current["status"], "running")
                self.assertEqual(current["current_action"], "终端正在执行任务")
                self.assertIn("工具调用完成", [step["title"] for step in current["steps"]])
            finally:
                finish.set()
            done = call("subagent_wait", {"run_ids": [rid], "timeout_seconds": 10})["runs"][0]
        launched.assert_called_once()
        self.assertEqual(done["status"], "completed")
        self.assertEqual(done["format_status"], "sanitized_ok")
        self.assertEqual(done["delivery_summary"]["summary"], "Checked hello.txt")
        self.assertNotIn("private test text", json.dumps(done))
        raw = Path(done["quarantine"]["full_message_path"]).read_text(encoding="utf-8")
        self.assertEqual(raw, final_message)
        self.assertEqual(done["quarantine"]["full_message_chars"], len(final_message))
        self.assertEqual(len(manager.get_run(rid)["result_text"]), MAX_RESULT_TEXT)
        self.assertEqual(self.upstream.requests, [])

    @unittest.skipUnless(os.name == "nt", "Windows console integration")
    def test_manager_close_waits_for_visible_cli_to_exit(self):
        manager = self.app.subagents
        endpoint = manager.save_endpoint({
            "name": "Visible", "protocol": "openai", "api_mode": "codex_terminal",
            "base_url": self.upstream.origin, "model": "test", "api_key": "test-key",
        })["endpoint"]
        manager.codex_command = [sys.executable, "-c", "import time; time.sleep(30)"]
        proc_started = threading.Event()
        launched = []
        popen = subprocess.Popen

        def capture_process(command, *args, **kwargs):
            proc = popen(command, *args, **kwargs)
            if command[:len(manager.codex_command)] == manager.codex_command:
                launched.append(proc)
                proc_started.set()
            return proc

        with patch("agent_switch.codex_terminal_runner.subprocess.Popen", side_effect=capture_process):
            run = manager.spawn(title="Visible shutdown", prompt="Local fixture",
                                node_id="endpoint:" + endpoint["id"], workspace_dir=str(self.workspace))
            self.assertTrue(proc_started.wait(8))
            manager.close()
        self.assertIsNotNone(launched[0].poll())
        self.assertEqual(manager.get_run(run["id"])["status"], "cancelled")
        self.assertEqual(list((self.store.root / "codex_terminal_runs").iterdir()), [])
        self.assertEqual(self.upstream.requests, [])

    def test_legacy_node_requires_explicit_permission_before_reenabling(self):
        manager = self.app.subagents
        endpoint = manager.save_endpoint({
            "name": "Legacy", "base_url": self.upstream.origin, "model": "test", "api_key": "test",
            "api_mode": "codex_cli",
        })["endpoint"]
        eid = endpoint["id"]
        node_id = "endpoint:" + eid
        legacy_rules = [
            ({}, "read_only"),
            ({"allow_tools": True}, "read_only"),
            ({"allow_tools": False}, "none"),
            ({"enabled": True, "max_permission_mode": "read_only"}, "read_only"),
            ({"enabled": True, "max_permission_mode": "none"}, "none"),
        ]
        for rule, expected in legacy_rules:
            with self.subTest(rule=rule):
                self.store.update(lambda state: state["settings"]["subagent_pool"].__setitem__(node_id, rule))
                self.assertEqual(manager.list_pool()[0]["max_permission_mode"], expected)
                self.assertFalse(manager.list_pool()[0]["enabled"])
                self.assertTrue(manager.list_pool()[0]["permission_review_required"])
                self.assertFalse(manager.save_endpoint({"id": eid})["pool"][0]["enabled"])
                with self.assertRaisesRegex(ValueError, "旧权限"):
                    manager.update_pool_node({"node_id": node_id, "enabled": True})
                with self.assertRaisesRegex(ValueError, "旧权限"):
                    manager.spawn(title="Legacy", prompt="test", node_id=node_id, workspace_dir=str(self.workspace))
        restored = manager.update_pool_node({"node_id": node_id, "max_permission_mode": "workspace_write", "enabled": True})
        self.assertTrue(restored["node"]["enabled"])
        self.assertFalse(restored["node"]["permission_review_required"])
        self.assertEqual(manager.save_endpoint({"id": eid})["pool"][0]["api_mode"], "codex_cli")
        self.assertFalse(manager.update_pool_node({"node_id": node_id, "allow_tools": False})["node"]["enabled"])
        self.assertEqual(manager.list_runs()["runs"], [])

    def test_permission_aware_routing_and_node_caps(self):
        ep_ws = self.app.subagents.save_endpoint({
            "name": "WorkspaceNode", "protocol": "openai", "api_mode": "codex_cli",
            "base_url": self.upstream.origin, "model": "m-ws", "api_key": "sk-ws",
            "priority": 10, "max_permission_mode": "workspace_write", "enabled": True,
        })["endpoint"]
        ep_full = self.app.subagents.save_endpoint({
            "name": "FullNode", "protocol": "openai", "api_mode": "codex_cli",
            "base_url": self.upstream.origin, "model": "m-full", "api_key": "sk-full",
            "priority": 50, "max_permission_mode": "full_access", "enabled": True,
        })["endpoint"]
        with self.assertRaises(ValueError):
            self.app.subagents.spawn(
                title="Blocked full access", prompt="edit", node_id="endpoint:" + ep_ws["id"],
                permission_mode="full_access", workspace_dir=str(self.workspace),
            )
        run = self.app.subagents.spawn(title="Full auto", prompt="run", permission_mode="full_access")
        done = self.app.subagents.wait([run["id"]], timeout_seconds=10)[0]
        self.assertEqual(done["status"], "completed")
        self.assertEqual(done["node_id"], "endpoint:" + ep_full["id"])

    def test_whitelist_default_off_and_no_unsolicited_requests(self):
        saved = self.app.save_provider({
            "client": "codex", "name": "StrictSite", "protocol": "openai",
            "base_url": self.upstream.origin, "model": "gpt-6.1-sol", "api_key": "sk-strict",
        })
        pid = saved["provider"]["id"]
        pool = self.app.subagents.list_pool()
        self.assertEqual(len(pool), 1)
        self.assertEqual(pool[0]["api_mode"], "codex_cli")
        self.assertFalse(pool[0]["enabled"])
        self.assertEqual(len(self.upstream.requests), 0)

        with self.assertRaises(ValueError):
            self.app.subagents.spawn(title="T1", prompt="hi", node_id="provider:" + pid, workspace_dir=str(self.workspace))
        self.assertEqual(len(self.upstream.requests), 0)

    def test_codex_and_gemini_cli_execution_and_concurrency_queue(self):
        p_codex = self.app.save_provider({
            "client": "codex", "name": "CodexRelay", "protocol": "openai",
            "base_url": self.upstream.origin, "model": "gpt-6.1-sol", "api_key": "sk-codex",
        })["provider"]
        p_gem = self.app.save_provider({
            "client": "antigravity", "name": "GeminiRelay", "protocol": "gemini",
            "base_url": self.upstream.origin, "model": "gemini-4-neon", "api_key": "AIza-gem",
        })["provider"]
        self._api("/api/subagents/pool/update", {"node_id": "provider:" + p_codex["id"], "enabled": True, "max_concurrency": 1})
        self._api("/api/subagents/pool/update", {"node_id": "provider:" + p_gem["id"], "enabled": True, "max_concurrency": 1})

        self._set_codex_behavior(delay=0.35)
        a = self.app.subagents.spawn(title="Slot A", prompt="a", node_id="provider:" + p_codex["id"], workspace_dir=str(self.workspace))
        b = self.app.subagents.spawn(title="Slot B", prompt="b", node_id="provider:" + p_codex["id"], workspace_dir=str(self.workspace))
        g = self.app.subagents.spawn(title="Gem Task", prompt="g", node_id="provider:" + p_gem["id"], workspace_dir=str(self.workspace))
        res = self.app.subagents.wait([a["id"], b["id"], g["id"]], timeout_seconds=15)
        self.assertEqual([x["status"] for x in res], ["completed", "completed", "completed"])
        self.assertEqual([x["api_mode"] for x in res], ["codex_cli", "codex_cli", "gemini_cli"])
        steps_b = self.app.subagents.get_run(b["id"], include_steps=True)["steps"]
        self.assertTrue(any("并发队列" in s["title"] for s in steps_b))

        events = self.app.telemetry.search_events("source=subagent")["events"]
        self.assertEqual(len(events), 3)

    def test_mcp_protocol_and_client_configs(self):
        self.app.subagents.save_endpoint({
            "name": "PoolSite", "protocol": "openai", "api_mode": "codex_cli",
            "base_url": self.upstream.origin, "model": "gpt-6.2-sol", "api_key": "sk-pool",
            "max_concurrency": 2, "enabled": True,
        })
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self._mcp("initialize", {}, url=self.origin + "/mcp/wrong_key_1234567890")
        self.assertEqual(ctx.exception.code, 401)

        code, init = self._mcp("initialize", {"protocolVersion": "2025-03-26"})
        self.assertEqual(code, 200)
        self.assertEqual(init["result"]["serverInfo"]["name"], "agent-switch-subagents")
        self.assertIn("research_guide", init["result"]["instructions"])
        self.assertIn("yield_time_ms", init["result"]["instructions"])
        _, guide = self._mcp("tools/call", {"name": "research_guide", "arguments": {}})
        self.assertIn("stage_by_stage", json.loads(guide["result"]["content"][0]["text"])["skill"])

        code, notif = self._mcp("notifications/initialized", {}, req_id=None)
        self.assertEqual(code, 202)
        self.assertIsNone(notif)

        _, tools = self._mcp("tools/list")
        names = {t["name"] for t in tools["result"]["tools"]}
        self.assertIn("subagent_spawn", names)
        self.assertIn("subagent_spawn_batch", names)

        _, listed = self._mcp("tools/call", {"name": "subagent_list_pool", "arguments": {}})
        pool_reply = json.loads(listed["result"]["content"][0]["text"])
        self.assertEqual(pool_reply["enabled_count"], 1)
        self.assertEqual(pool_reply["nodes"][0]["api_mode"], "codex_cli")

        _, batch = self._mcp("tools/call", {
            "name": "subagent_spawn_batch",
            "arguments": {
                "tasks": [
                    {"title": "Task 1", "prompt": "p1", "workspace_dir": str(self.workspace)},
                    {"title": "Task 2", "prompt": "p2", "workspace_dir": str(self.workspace)},
                ],
                "wait": True,
            },
        })
        batch_reply = json.loads(batch["result"]["content"][0]["text"])
        self.assertEqual(len(batch_reply["runs"]), 2)
        self.assertTrue(all(r["status"] == "completed" for r in batch_reply["runs"]))

        self.codex_home.mkdir(parents=True, exist_ok=True)
        (self.codex_home / "config.toml").write_text('model = "gpt-6.2-astra"\n\n[mcp_servers.other]\ncommand = "echo"\n', encoding="utf-8")
        (self.gemini_home / "config").mkdir(parents=True, exist_ok=True)
        (self.gemini_home / "config" / "mcp_config.json").write_text(json.dumps({"mcpServers": {"context7": {"command": "npx"}}}), encoding="utf-8")
        self.devin_home.mkdir(parents=True, exist_ok=True)
        (self.devin_home / "mcp_config.json").write_text(json.dumps({"mcpServers": {"context7": {"url": "https://mcp.context7.com/mcp"}}}), encoding="utf-8")
        (self.devin_home / "config.json").write_text(json.dumps({"permissions": {"allow": ["Read(**)"]}}), encoding="utf-8")

        self._api("/api/subagents/mcp/configure", {"client": "codex", "enable": True})
        self._api("/api/subagents/mcp/configure", {"client": "antigravity", "enable": True})
        self._api("/api/subagents/mcp/configure", {"client": "devin", "enable": True})
        status = self.app.mcp.integration_status()
        self.assertEqual(status["codex"]["state"], "connected")
        self.assertEqual(status["antigravity"]["state"], "connected")
        self.assertEqual(status["devin"]["state"], "connected")
        self.assertTrue(status["devin"]["auto_approved"])

        codex_toml = tomllib.loads((self.codex_home / "config.toml").read_text(encoding="utf-8"))
        self.assertIn("other", codex_toml["mcp_servers"])
        self.assertEqual(codex_toml["mcp_servers"]["agent_switch_subagents"]["url"], self.app.mcp.endpoint_url())
        self.assertEqual(codex_toml["mcp_servers"]["agent_switch_subagents"]["tool_timeout_sec"], 3600)
        self.assertEqual(codex_toml["mcp_servers"]["agent_switch_subagents"]["startup_timeout_sec"], 30)
        self.assertTrue(status["codex"]["timeout_ready"])

        agy_json = json.loads((self.gemini_home / "config" / "mcp_config.json").read_text(encoding="utf-8"))
        self.assertIn("context7", agy_json["mcpServers"])
        self.assertEqual(agy_json["mcpServers"]["agent-switch-subagents"]["url"], self.app.mcp.endpoint_url())

        devin_mcp = json.loads((self.devin_home / "mcp_config.json").read_text(encoding="utf-8"))
        self.assertIn("context7", devin_mcp["mcpServers"])
        self.assertEqual(devin_mcp["mcpServers"]["agent-switch-subagents"]["url"], self.app.mcp.endpoint_url())
        self.assertEqual(devin_mcp["mcpServers"]["agent-switch-subagents"]["transport"], "http")
        self.assertEqual(devin_mcp["mcpServers"]["agent-switch-subagents"]["headers"]["X-Agent-Switch-Client"], "devin")
        devin_cfg = json.loads((self.devin_home / "config.json").read_text(encoding="utf-8"))
        self.assertIn("Read(**)", devin_cfg["permissions"]["allow"])
        self.assertIn("mcp__agent-switch-subagents__*", devin_cfg["permissions"]["allow"])

        # Verify Devin MCP requests are recognized as client_source='devin' even when Electron sends a custom Origin header.
        devin_req = urllib.request.Request(
            self.app.mcp.endpoint_url(),
            data=json.dumps({
                "jsonrpc": "2.0", "id": 77, "method": "tools/call",
                "params": {
                    "name": "subagent_spawn",
                    "arguments": {"title": "From Devin", "prompt": "hi", "task_category": "coding", "workspace_dir": str(self.workspace), "wait": True},
                },
            }).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Origin": "vscode-file://vscode-app",
                "X-Agent-Switch-Client": "devin",
            },
            method="POST",
        )
        with urllib.request.urlopen(devin_req, timeout=15) as d_resp:
            d_rpc = json.loads(d_resp.read().decode("utf-8"))
        d_run_id = json.loads(d_rpc["result"]["content"][0]["text"])["run_id"]
        self.assertEqual(self.app.subagents.get_run(d_run_id, include_steps=False)["client_source"], "devin")

        self._api("/api/subagents/mcp/configure", {"client": "codex", "enable": False})
        self._api("/api/subagents/mcp/configure", {"client": "antigravity", "enable": False})
        self._api("/api/subagents/mcp/configure", {"client": "devin", "enable": False})
        status_after = self.app.mcp.integration_status()
        self.assertEqual(status_after["codex"]["state"], "not_configured")
        self.assertEqual(status_after["antigravity"]["state"], "not_configured")
        self.assertEqual(status_after["devin"]["state"], "not_configured")
        devin_cfg_after = json.loads((self.devin_home / "config.json").read_text(encoding="utf-8"))
        self.assertNotIn("mcp__agent-switch-subagents__*", devin_cfg_after["permissions"]["allow"])
        self.assertIn("Read(**)", devin_cfg_after["permissions"]["allow"])

        _, polled = self._mcp("tools/call", {
            "name": "subagent_status",
            "arguments": {"run_ids": [r["run_id"] for r in batch_reply["runs"]]},
        })
        poll_data = json.loads(polled["result"]["content"][0]["text"])
        self.assertTrue(poll_data["all_done"])
        self.assertEqual(poll_data["completed_count"], 2)
        self.assertNotIn("steps", poll_data["runs"][0])

    def test_mcp_can_find_and_read_a_manually_dispatched_task(self):
        self.app.subagents.save_endpoint({
            "name": "Manual", "protocol": "openai", "api_mode": "codex_cli",
            "base_url": self.upstream.origin, "model": "gpt-6.2-sol", "api_key": "sk-manual",
            "max_permission_mode": "workspace_write", "enabled": True,
        })
        workspace = self.workspace / "示例项目 demo"
        workspace.mkdir()
        _, response = self._api("/api/subagents/spawn", {
            "title": "审查测试用例", "prompt": "Review tests.", "workspace_dir": str(workspace),
            "permission_mode": "workspace_read", "output_isolation": True,
        })
        run = response["run"]
        self.assertEqual(run["client_source"], "ui")
        self.assertEqual(Path(run["workspace_dir"]), workspace)

        def query(name, **args):
            _, data = self._mcp("tools/call", {"name": name, "arguments": args})
            return json.loads(data["result"]["content"][0]["text"])

        recent = query("subagent_status")["runs"]
        self.assertEqual([(r["title"], r["run_id"]) for r in recent], [(run["title"], run["id"])])
        self.assertNotIn("result", recent[0])
        waited = query("subagent_wait", run_ids=[run["id"]], timeout_seconds=10)
        self.assertTrue(waited["all_done"])
        status = query("subagent_status", run_id=run["id"])
        self.assertEqual(status["status"], "completed")
        self.assertTrue(status["delivery_summary"]["summary"])
        self.assertNotIn("result", status)
        raw = query("subagent_status", run_id=run["id"], allow_raw=True)
        self.assertIn("SECRET_RAW_DERIVATION_LINE_12345", raw["result"])

    def test_delete_retry_auto_retention_and_desktop_notify(self):
        notices = []
        self.app.desktop_notify = lambda title, msg: notices.append((title, msg))
        self.app.subagents.save_endpoint({
            "name": "NotifyNode", "protocol": "openai", "api_mode": "codex_cli",
            "base_url": self.upstream.origin, "model": "gpt-6.2-sol", "api_key": "sk-notify", "enabled": True,
        })
        self._api("/api/subagents/settings/save", {
            "retention_max_runs": 2, "retention_days": 7,
            "notify_on_complete": True, "default_permission_mode": "workspace_write",
        })
        r1 = self.app.subagents.spawn(title="Run 1", prompt="p1", workspace_dir=str(self.workspace))
        self.app.subagents.wait([r1["id"]], timeout_seconds=10)
        self.assertGreaterEqual(len(notices), 1)
        self.assertIn("Run 1", notices[-1][1])

        _, retried = self._api("/api/subagents/retry", {"id": r1["id"]})
        r2_id = retried["run"]["id"]
        self.app.subagents.wait([r2_id], timeout_seconds=10)

        r3 = self.app.subagents.spawn(title="Run 3", prompt="p3", workspace_dir=str(self.workspace))
        self.app.subagents.wait([r3["id"]], timeout_seconds=10)
        runs = self.app.subagents.list_runs(limit=20)["runs"]
        self.assertEqual(len(runs), 2)

        self._api("/api/subagents/delete", {"id": r3["id"]})
        runs_after = self.app.subagents.list_runs(limit=20)["runs"]
        self.assertEqual(len(runs_after), 1)
        self.assertEqual(runs_after[0]["id"], r2_id)

    def test_fetch_models_and_mcp_key_rotation(self):
        ep_oai = self.app.subagents.save_endpoint({
            "name": "ModelSiteOAI", "protocol": "openai", "api_mode": "codex_cli",
            "base_url": self.upstream.origin, "model": "gpt-6.1-sol", "api_key": "sk-m1",
            "priority": 10, "max_permission_mode": "workspace_write", "enabled": True,
        })["endpoint"]
        ep_gem = self.app.subagents.save_endpoint({
            "name": "ModelSiteGem", "protocol": "gemini", "api_mode": "gemini_cli",
            "base_url": self.upstream.origin, "model": "gemini-4-neon",
            "api_key": "AIza-m3", "priority": 30, "enabled": True,
        })["endpoint"]
        self.assertEqual(len(self.upstream.requests), 0)

        _, oai_models = self._api("/api/subagents/pool/models", {"node_id": "endpoint:" + ep_oai["id"]})
        self.assertEqual(oai_models["models"], ["gpt-6.1-sol", "gpt-6.2-sol"])
        _, gem_models = self._api("/api/subagents/pool/models", {"node_id": "endpoint:" + ep_gem["id"]})
        self.assertEqual(gem_models["models"], ["gemini-4-carbon", "gemini-4-neon"])
        # Endpoint candidate models only change when saved explicitly on the endpoint
        self.app.subagents.save_endpoint({
            "id": ep_oai["id"], "name": "ModelSiteOAI", "protocol": "openai", "api_mode": "codex_cli",
            "base_url": self.upstream.origin, "model": "gpt-6.1-sol", "extra_models": ["gpt-6.2-sol"],
            "priority": 10, "max_permission_mode": "workspace_write", "enabled": True,
        })
        pool_map = {n["node_id"]: n for n in self.app.subagents.list_pool()}
        self.assertEqual(pool_map["endpoint:" + ep_oai["id"]]["available_models"], ["gpt-6.1-sol", "gpt-6.2-sol"])

        old_url = self.app.mcp.endpoint_url()
        self._api("/api/subagents/mcp/rotate-key", {})
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self._mcp("ping", {}, url=old_url)
        self.assertEqual(ctx.exception.code, 401)
        code, _ = self._mcp("ping", {})
        self.assertEqual(code, 200)

    def test_provider_groups_keep_clients_credentials_and_permissions_separate(self):
        nodes = []
        for client, protocol, model in (("codex", "openai", "gpt-test"), ("antigravity", "gemini", "gemini-test")):
            provider = self.app.save_provider(dict(client=client, protocol=protocol, model=model, name="Relay",
                                                   base_url=self.upstream.origin, api_key="fixture-" + client))["provider"]
            nodes.append("provider:" + provider["id"])
        self._api("/api/subagents/pool/update", {"node_id": nodes[0], "enabled": True})
        before = self.app.subagents.list_pool()
        path = "/api/subagents/pool/group"
        _, result = self._api(path, {"name": "Both", "node_ids": nodes})
        key = next(iter(result["provider_groups"]))
        self.assertEqual(self.app.subagents.list_pool(), before)
        self.assertEqual([self.store.get_secret(n)["api_key"] for n in nodes], ["fixture-codex", "fixture-antigravity"])
        for invalid in (nodes[:1], nodes, nodes[:1] * 2, [nodes[0], "app:codex"], [nodes[0], "missing"]):
            with self.assertRaises(ValueError):
                self.app.subagents.save_provider_group(dict(name="invalid", node_ids=invalid))
        _, result = self._api(path, {"id": key, "split": True})
        self.assertFalse(result["provider_groups"])
        self.assertEqual(self.app.subagents.list_pool(), before)
        self._api(path, {"name": "Both", "node_ids": nodes})
        self.app.delete_provider(nodes[0].split(":")[1], "codex")
        self.assertFalse(self.store.read()["settings"]["provider_groups"])
        self.assertFalse(self.app.subagents._find_node(nodes[1])["enabled"])

    def test_hide_and_restore_provider_in_subagent_pool(self):
        codex_prov = self.app.save_provider({
            "client": "codex", "name": "AgentRouterOnlyCodex", "protocol": "openai",
            "base_url": self.upstream.origin, "model": "gpt-6.2-sol", "api_key": "sk-codex-only",
        })["provider"]
        agy_prov = self.app.save_provider({
            "client": "antigravity", "name": "AgyRelay", "protocol": "gemini",
            "base_url": self.upstream.origin, "model": "gemini-4-neon", "api_key": "AIza-agy-relay",
        })["provider"]
        ep = self.app.subagents.save_endpoint({
            "name": "StandaloneSite", "protocol": "openai", "api_mode": "codex_cli",
            "base_url": self.upstream.origin, "model": "gpt-6.2-sol", "api_key": "sk-ep", "enabled": True,
        })["endpoint"]
        codex_nid = "provider:" + codex_prov["id"]
        agy_nid = "provider:" + agy_prov["id"]
        ep_nid = "endpoint:" + ep["id"]

        self._api("/api/subagents/pool/update", {"node_id": codex_nid, "enabled": True})
        _, res = self._api("/api/subagents/pool/update", {"node_id": codex_nid, "hidden": True})
        self.assertTrue(all(n["node_id"] != codex_nid for n in res["pool"]))
        self.assertEqual([n["node_id"] for n in res["hidden_pool"]], [codex_nid])
        self.assertFalse(res["hidden_pool"][0]["enabled"])

        providers = self.app.store.read()["providers"]
        self.assertTrue(any(p["id"] == codex_prov["id"] for p in providers))
        self.assertEqual(self.app.store.get_secret("provider:" + codex_prov["id"])["api_key"], "sk-codex-only")

        snap = self.app.subagents.snapshot()
        self.assertNotIn(codex_nid, [n["node_id"] for n in snap["pool"]])
        self.assertIn(codex_nid, [n["node_id"] for n in snap["hidden_pool"]])
        _, listed = self._mcp("tools/call", {"name": "subagent_list_pool", "arguments": {}})
        mcp_nodes = json.loads(listed["result"]["content"][0]["text"])["nodes"]
        self.assertNotIn(codex_nid, [n["node_id"] for n in mcp_nodes])

        with self.assertRaises(urllib.error.HTTPError) as ctx_en:
            self._api("/api/subagents/pool/update", {"node_id": codex_nid, "enabled": True})
        self.assertEqual(ctx_en.exception.code, 400)
        with self.assertRaises(ValueError):
            self.app.subagents.spawn(title="Should fail", prompt="hi", node_id=codex_nid, workspace_dir=str(self.workspace))

        with self.assertRaises(urllib.error.HTTPError) as ctx_ep:
            self._api("/api/subagents/pool/update", {"node_id": ep_nid, "hidden": True})
        self.assertEqual(ctx_ep.exception.code, 400)

        _, restored = self._api("/api/subagents/pool/update", {"node_id": codex_nid, "hidden": False})
        self.assertEqual(restored["hidden_pool"], [])
        found = next(n for n in restored["pool"] if n["node_id"] == codex_nid)
        self.assertFalse(found["enabled"])
        self.assertFalse(found["hidden"])
        self.assertIn(agy_nid, [n["node_id"] for n in self.app.subagents.list_pool()])

    def test_output_isolation_default_contract_quarantine_and_mcp_firewall(self):
        self.assertTrue(self.app.subagents.get_settings()["output_isolation"])
        self.app.subagents.save_endpoint({
            "name": "IsoCodex", "protocol": "openai", "api_mode": "codex_cli",
            "base_url": self.upstream.origin, "model": "gpt-6.2-astra", "api_key": "sk-iso",
            "max_permission_mode": "workspace_write", "enabled": True,
        })

        _, spawned = self._mcp("tools/call", {
            "name": "subagent_spawn",
            "arguments": {
                "title": "Audit Task",
                "workspace_dir": str(self.workspace),
                "prompt": "Check invariants.",
                "baseline_assumptions": ["Keep public API unchanged."],
                "allowed_paths": ["agent_switch/"],
                "wait": True,
            },
        })
        reply = json.loads(spawned["result"]["content"][0]["text"])
        self.assertEqual(reply["status"], "completed")
        self.assertTrue(reply["output_isolation"])
        self.assertEqual(reply["format_status"], "sanitized_ok")
        self.assertNotIn("result", reply)
        self.assertNotIn("SECRET_RAW_DERIVATION_LINE_12345", json.dumps(reply, ensure_ascii=False))
        ds = reply["delivery_summary"]
        self.assertIn("[code omitted]", ds["summary"])
        self.assertEqual(ds["assumption_changes"], ["A1: Narrowed scope to core module"])
        self.assertEqual(ds["changed_files"], ["agent_switch/subagents.py"])
        self.assertEqual(ds["self_check"], "Ran 12 unit tests, all passed.")

        sent_prompt = self.codex_last_prompt.read_text(encoding="utf-8")
        self.assertIn("<DELIVERY_SUMMARY_JSON>", sent_prompt)
        self.assertIn("Keep public API unchanged.", sent_prompt)
        self.assertIn("`agent_switch/`", sent_prompt)

        q_info = reply["quarantine"]
        q_dir = Path(q_info["dir"])
        self.assertTrue((q_dir / "full_message.md").is_file())
        self.assertTrue((q_dir / "derivation.md").is_file())
        self.assertTrue((q_dir / "compiled_prompt.md").is_file())
        self.assertTrue((q_dir / "contract.json").is_file())
        self.assertIn("SECRET_RAW_DERIVATION_LINE_12345", (q_dir / "derivation.md").read_text(encoding="utf-8"))
        self.assertNotIn("<DELIVERY_SUMMARY_JSON>", (q_dir / "derivation.md").read_text(encoding="utf-8"))

        _, status_default = self._mcp("tools/call", {"name": "subagent_status", "arguments": {"run_id": reply["run_id"]}})
        status_obj = json.loads(status_default["result"]["content"][0]["text"])
        self.assertNotIn("result", status_obj)

        _, status_raw = self._mcp("tools/call", {"name": "subagent_status", "arguments": {"run_id": reply["run_id"], "allow_raw": True}})
        status_raw_obj = json.loads(status_raw["result"]["content"][0]["text"])
        self.assertIn("SECRET_RAW_DERIVATION_LINE_12345", status_raw_obj["result"])

        self.app.subagents.delete_run(reply["run_id"])
        self.assertFalse(q_dir.exists())

    def test_isolation_rejects_privileged_options_and_retired_modes(self):
        manager = self.app.subagents
        ep = manager.save_endpoint({
            "name": "Restricted", "protocol": "openai", "api_mode": "codex_cli",
            "base_url": self.upstream.origin, "model": "test", "api_key": "test",
            "enabled": True, "max_permission_mode": "workspace_write",
        })["endpoint"]
        external = self.root / "external_quarantine"
        for options in ({"verification_commands": ["test"]}, {"quarantine_dir": str(external)}):
            with self.subTest(options=options), self.assertRaisesRegex(ValueError, "full_access"):
                manager.spawn(title="Permissions", prompt="test", permission_mode="workspace_write",
                              workspace_dir=str(self.workspace), **options)
        for node_id in (None, "endpoint:" + ep["id"]):
            with self.subTest(node_id=node_id), self.assertRaisesRegex(ValueError, "权限"):
                manager.spawn(title="Node cap", prompt="test", node_id=node_id, permission_mode="full_access",
                              verification_commands=["test"], quarantine_dir=str(external))

        self.store.update(lambda s: s["settings"].__setitem__("subagent_settings", {"default_permission_mode": "read_only"}))
        self.assertEqual(manager.get_settings()["default_permission_mode"], "workspace_write")
        with patch("agent_switch.subagents.capture_git_snapshot") as snapshot:
            for mode in ("none", "read_only"):
                with self.subTest(mode=mode), self.assertRaisesRegex(ValueError, "权限模式"):
                    manager.spawn(title="Legacy", prompt="test", permission_mode=mode, workspace_dir=str(self.workspace))
                with self.assertRaisesRegex(ValueError, "权限"):
                    manager.save_settings({"default_permission_mode": mode})
            with self.assertRaisesRegex(ValueError, "workspace_dir"):
                manager.spawn(title="Workspace", prompt="test")
            with self.assertRaisesRegex(ValueError, "工作目录不存在"):
                manager.spawn(title="Workspace", prompt="test", workspace_dir=str(self.root / "missing"))
            snapshot.assert_not_called()
        self.assertEqual(manager.list_runs()["runs"], [])

    def test_workspace_cannot_overlap_the_managed_data_directory(self):
        managed = self.store.root
        subdirectory = managed / "example"
        subdirectory.mkdir()
        alias = self.root / "data-alias"
        if os.name == "nt":
            import _winapi
            _winapi.CreateJunction(str(managed), str(alias))
        else:
            alias.symlink_to(managed, target_is_directory=True)
        manager = self.app.subagents

        with patch.object(manager, "_select_node") as select_node:
            for workspace in (managed, managed.parent, subdirectory, alias):
                with self.subTest(workspace=workspace), self.assertRaisesRegex(ValueError, "数据目录重叠"):
                    manager.spawn(title="Fixture", prompt="test", workspace_dir=str(workspace))
        select_node.assert_not_called()
        self.assertEqual(manager.list_runs()["runs"], [])

    def test_queued_run_stops_on_downgrade_and_verification_rechecks_permission(self):
        manager = self.app.subagents
        ep = manager.save_endpoint({
            "name": "Queued", "api_mode": "codex_cli", "base_url": self.upstream.origin,
            "model": "test", "api_key": "test", "max_permission_mode": "full_access",
        })["endpoint"]
        node_id = "endpoint:" + ep["id"]
        with manager._sched_cond:
            manager._cooldowns[node_id] = time.monotonic() + 60
        run = manager.spawn(title="Queued", prompt="test", permission_mode="full_access", node_id=node_id)
        deadline = time.monotonic() + 5
        while manager.get_run(run["id"])["status"] != "queued" and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertEqual(manager.get_run(run["id"])["status"], "queued")
        manager.update_pool_node({"node_id": node_id, "max_permission_mode": "workspace_write"})
        done = manager.wait([run["id"]], timeout_seconds=4)[0]
        self.assertEqual(done["status"], "failed")
        self.assertIn("权限", done["error_message"])
        self.assertIsNone(done["failover_from"])
        self.assertEqual(manager._find_node(node_id)["queued_runs"], 0)

        manager.clear_cooldown(node_id)
        manager.update_pool_node({"node_id": node_id, "max_permission_mode": "full_access"})
        run_on_node = manager._run_on_node

        def lower_permission_after_reply(*args, **kwargs):
            reply = run_on_node(*args, **kwargs)
            manager.update_pool_node({"node_id": node_id, "max_permission_mode": "workspace_write"})
            return reply

        with (patch.object(manager, "_run_on_node", side_effect=lower_permission_after_reply),
              patch("agent_switch.subagents.run_verification_gate") as verify):
            run2 = manager.spawn(title="Verify", prompt="test", node_id=node_id, permission_mode="full_access",
                                 verification_commands=["test"])
            done2 = manager.wait([run2["id"]], timeout_seconds=10)[0]
            self.assertEqual(done2["status"], "failed")
            self.assertIn("权限", done2["error_message"])
            verify.assert_not_called()

    def test_historical_permissions_remain_readable_without_retry_escalation(self):
        manager = self.app.subagents
        manager.save_endpoint({
            "name": "History", "api_mode": "codex_cli", "base_url": self.upstream.origin,
            "model": "test", "api_key": "test",
        })
        run = manager.spawn(title="Historical", prompt="test", workspace_dir=str(self.workspace), output_isolation=False)
        done = manager.wait([run["id"]], timeout_seconds=5)[0]
        self.assertEqual(done["status"], "completed")
        for old_mode in ("none", "read_only"):
            with self.subTest(mode=old_mode):
                with manager._connect() as db:
                    db.execute("UPDATE runs SET permission_mode=? WHERE id=?", (old_mode, run["id"]))
                detail = manager.get_run(run["id"])
                self.assertEqual(detail["permission_mode"], old_mode)
                self.assertEqual(detail["result_text"], done["result_text"])
                with self.assertRaisesRegex(ValueError, "权限模式"):
                    manager.retry_run(run["id"])
        self.assertEqual(len(manager.list_runs()["runs"]), 1)

    def test_output_isolation_git_scope_audit_and_verification_gate(self):
        repo = self.root / "git_repo"
        repo.mkdir()
        (repo / "src").mkdir()
        (repo / "src" / "ok.py").write_text("VALUE = 1\n", encoding="utf-8")
        (repo / "preexisting.txt").write_text("before\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo), "init"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(repo), "add", "."], check=True, capture_output=True)
        (repo / "preexisting.txt").write_text("dirty before dispatch\n", encoding="utf-8")

        self.app.subagents.save_endpoint({
            "name": "AuditBuilder", "protocol": "openai", "api_mode": "codex_cli",
            "base_url": self.upstream.origin, "model": "gpt-6.2-sol", "api_key": "sk-audit",
            "max_permission_mode": "full_access", "enabled": True,
        })
        self._set_codex_behavior(
            write_files={
                "src/ok.py": "VALUE = 2\n",
                "src/unclaimed.py": "# extra\n",
                "outside/leak.txt": "leak\n",
            },
            claimed_files=["src/ok.py"],
        )

        external_q = self.root / "external_quarantine"
        _, spawned = self._mcp("tools/call", {
            "name": "subagent_spawn",
            "arguments": {
                "title": "Scoped Edit + Verify",
                "prompt": "Update src/ok.py",
                "permission_mode": "full_access",
                "workspace_dir": str(repo),
                "baseline_assumptions": ["Do not touch outside/."],
                "allowed_paths": ["src/"],
                "verification_commands": [
                    "Write-Output ('VERIFY_' + 'RUNTIME_STDOUT_999')" if os.name == "nt" else "printf '%s%s\\n' VERIFY_ RUNTIME_STDOUT_999",
                    "exit 2",
                ],
                "quarantine_dir": str(external_q),
                "wait": True,
            },
        })
        reply = json.loads(spawned["result"]["content"][0]["text"])
        self.assertEqual(reply["status"], "completed")
        self.assertEqual(reply["format_status"], "sanitized_ok")

        sa = reply["scope_audit"]
        self.assertTrue(sa["git_available"])
        self.assertTrue(sa["baseline_captured_before_dispatch"])
        self.assertNotIn("preexisting.txt", sa["actual_changed_files"])
        self.assertEqual(sa["actual_changed_files"], ["outside/leak.txt", "src/ok.py", "src/unclaimed.py"])
        self.assertEqual(sa["unclaimed_changes"], ["outside/leak.txt", "src/unclaimed.py"])
        self.assertEqual(sa["out_of_scope_files"], ["outside/leak.txt"])

        vr = reply["verification_report"]
        self.assertTrue(vr["configured"])
        self.assertFalse(vr["all_passed"])
        self.assertEqual(len(vr["checks"]), 2)
        self.assertTrue(vr["checks"][0]["passed"])
        self.assertFalse(vr["checks"][1]["passed"])
        self.assertNotIn("VERIFY_RUNTIME_STDOUT_999", json.dumps(reply, ensure_ascii=False))
        self.assertIn("VERIFY_RUNTIME_STDOUT_999", Path(vr["quarantined_log_path"]).read_text(encoding="utf-8"))
        self.assertTrue(Path(reply["quarantine"]["dir"]).is_relative_to(external_q))

    def test_provider_model_sync_priority_order_and_intrasite_fallback(self):
        p_any = self.app.save_provider({
            "client": "codex", "name": "AnyrouterSite", "protocol": "openai",
            "base_url": self.upstream.origin, "model": "gpt-6.1-sol",
            "extra_models": ["gpt-6-astra"], "api_key": "sk-any",
        })["provider"]
        p_chat = self.app.save_provider({
            "client": "codex", "name": "ChatflowsSite", "protocol": "openai",
            "base_url": self.upstream.origin, "model": "gpt-6.1-sol",
            "extra_models": ["gpt-6-astra"], "api_key": "sk-chat",
        })["provider"]
        p_agent = self.app.save_provider({
            "client": "codex", "name": "AgentrouterSite", "protocol": "openai",
            "base_url": self.upstream.origin, "model": "gpt-6.2-sol",
            "extra_models": ["gpt-6.2-astra"], "api_key": "sk-agent",
        })["provider"]
        any_nid = "provider:" + p_any["id"]
        chat_nid = "provider:" + p_chat["id"]
        agent_nid = "provider:" + p_agent["id"]

        # Stale cached_models on a reused provider must be ignored in favor of the provider's own synced model list.
        self.store.update(lambda s: s["settings"].setdefault("subagent_pool", {}).update({
            any_nid: {"enabled": True, "api_mode": "codex_cli", "model": "gpt-6.1-sol", "priority": 10, "max_permission_mode": "full_access"},
            chat_nid: {"enabled": True, "api_mode": "codex_cli", "model": "gpt-6.1-sol", "priority": 40, "max_permission_mode": "full_access",
                       "cached_models": ["stale-cached-only"]},
            agent_nid: {"enabled": True, "api_mode": "codex_cli", "model": "gpt-6.2-sol", "priority": 50, "max_permission_mode": "full_access"},
        }))

        _, listed = self._mcp("tools/call", {"name": "subagent_list_pool", "arguments": {}})
        mcp_nodes = json.loads(listed["result"]["content"][0]["text"])["nodes"]
        self.assertEqual([n["priority"] for n in mcp_nodes], [10, 40, 50])
        chat_entry = next(n for n in mcp_nodes if n["node_id"] == chat_nid)
        self.assertEqual(chat_entry["available_models"], ["gpt-6.1-sol", "gpt-6-astra"])
        self.assertNotIn("stale-cached-only", chat_entry["available_models"])

        # Reorder model_priority on ChatflowsSite via policy update; unknown models must be rejected.
        with self.assertRaisesRegex(ValueError, "不在该节点已同步的模型列表"):
            self.app.subagents.update_pool_node({"node_id": chat_nid, "model_priority": ["not-on-provider"]})
        updated_chat = self.app.subagents.update_pool_node({
            "node_id": chat_nid, "model_priority": ["gpt-6-astra", "gpt-6.1-sol"],
        })["node"]
        self.assertEqual(updated_chat["model"], "gpt-6-astra")
        self.assertEqual(updated_chat["available_models"], ["gpt-6-astra", "gpt-6.1-sol"])

        # Editing the provider in Codex (adding gpt-6.3-pro and removing gpt-6-astra) syncs live to the Subagent pool.
        self.app.save_provider({
            "id": p_chat["id"], "client": "codex", "name": "ChatflowsSite", "protocol": "openai",
            "base_url": self.upstream.origin, "model": "gpt-6.1-sol",
            "extra_models": ["gpt-6.3-pro"],
        })
        synced_chat = next(n for n in self.app.subagents.list_pool() if n["node_id"] == chat_nid)
        self.assertEqual(synced_chat["model"], "gpt-6.1-sol")
        self.assertEqual(synced_chat["available_models"], ["gpt-6.1-sol", "gpt-6.3-pro"])

        # Site-first: even if caller passes model="gpt-6.2-sol", priority-10 AnyrouterSite wins first and adapts to #1 model.
        r_prio = self.app.subagents.spawn(
            title="Priority first", prompt="check", model="gpt-6.2-sol",
            permission_mode="full_access", workspace_dir=str(self.workspace),
        )
        done_prio = self.app.subagents.wait([r_prio["id"]], timeout_seconds=10)[0]
        self.assertEqual(done_prio["status"], "completed")
        self.assertEqual(done_prio["node_id"], any_nid)
        self.assertEqual(done_prio["model"], "gpt-6.1-sol")

        # Single-model stop per site: if #1 model hits HTTP 429 on AnyrouterSite, do NOT retry #2 model on AnyrouterSite;
        # put AnyrouterSite in cooldown immediately and fail over to the next compliant priority site (ChatflowsSite).
        real_run_node = self.app.subagents._run_on_node
        seen_attempts = []

        def tracked_run(run_id, node, model, *args, **kwargs):
            seen_attempts.append((node["node_id"], model))
            if node["node_id"] == any_nid:
                from agent_switch.subagents import UpstreamCallError
                raise UpstreamCallError("HTTP 429 exceeded token rate limit", http_status=429, retryable=True)
            return real_run_node(run_id, node, model, *args, **kwargs)

        with unittest.mock.patch.object(self.app.subagents, "_run_on_node", side_effect=tracked_run):
            r_fb = self.app.subagents.spawn(
                title="Single model stop then cross-site failover", prompt="check",
                permission_mode="full_access", workspace_dir=str(self.workspace),
            )
            done_fb = self.app.subagents.wait([r_fb["id"]], timeout_seconds=10)[0]
        self.assertEqual(done_fb["status"], "completed")
        self.assertEqual(seen_attempts, [(any_nid, "gpt-6.1-sol"), (chat_nid, "gpt-6.1-sol")])
        self.assertEqual(done_fb["node_id"], chat_nid)
        self.assertEqual(done_fb["failover_from"], "AnyrouterSite")
        self.assertFalse(self.app.subagents._find_node(any_nid)["healthy"])

    def test_pipeline_policy_models_survive_failover_retry_and_template_reload(self):
        manager = self.app.subagents
        order = []
        for name, protocol in (("First", "openai"), ("Second", "gemini")):
            ep = manager.save_endpoint({
                "name": name, "protocol": protocol, "base_url": self.upstream.origin, "api_key": "test",
                "model": "default", "extra_models": [name + "-pinned"], "max_permission_mode": "workspace_read",
            })["endpoint"]
            order.append("endpoint:" + ep["id"])
        pins = dict(zip(order, ["First-pinned", "Second-pinned"]))
        tpl = manager.pipelines.save_template({"name": "pinned", "stages": [{
            "module_id": "custom_task", "permission_mode": "workspace_read",
            "node_order": order, "node_models": pins,
        }]})["template"]
        self.assertNotIn("node_models", manager.pipelines.get_template(tpl["id"])["stages"][0]["steps"][0])
        manager.pipelines.research.configure({"task_type": "custom", "policy": {"node_order": order, "node_models": pins}})
        with (patch("agent_switch.subagents.run_codex_cli_direct") as first,
              patch("agent_switch.subagents.run_gemini_cli_direct") as second):
            first.return_value = {"failed": True, "http_status": 502, "error_message": "temporary failure"}
            second.return_value = {"text": "ok", "http_status": 200}
            pipe = manager.pipelines.start_pipeline({
                "topic": "test", "workspace_dir": str(self.workspace), "template_id": tpl["id"],
            })
            done = manager.pipelines.wait_pipeline(pipe["id"], timeout_seconds=10)
            self.assertEqual(done["status"], "completed", done.get("error_message"))
            run = manager.get_run(done["child_run_ids"][0])
            self.assertEqual(run["node_models"], pins)
            self.assertEqual(run["node_id"], order[1])
            self.assertEqual(first.call_args.kwargs["model"], pins[order[0]])
            self.assertEqual(second.call_args.kwargs["model"], pins[order[1]])
            manager.clear_cooldown(order[0])
            first.return_value = {"text": "ok", "http_status": 200}
            retry = manager.retry_run(run["id"])["run"]
            self.assertEqual(manager.wait([retry["id"]], timeout_seconds=10)[0]["status"], "completed")
            self.assertEqual(first.call_count, 2)
            self.assertEqual(first.call_args.kwargs["model"], pins[order[0]])
            self.assertEqual(manager._find_node(order[0])["model"], "default")

    def test_node_model_pins_reject_invalid_or_removed_models_without_substitution(self):
        manager = self.app.subagents
        ep = manager.save_endpoint({
            "name": "Pinned", "base_url": self.upstream.origin, "api_key": "test",
            "model": "default", "extra_models": ["pinned"], "max_permission_mode": "workspace_read",
        })["endpoint"]
        nid = "endpoint:" + ep["id"]
        args = dict(title="test", prompt="test", permission_mode="workspace_read", node_order=[nid])
        with patch("agent_switch.subagents.run_codex_cli_direct") as cli:
            for pins in ([nid], {"outside": "default"}, {nid: ""}, {nid: 123}, {nid: "unlisted"}):
                with self.subTest(pins=pins), self.assertRaises(ValueError):
                    manager.spawn(**args, node_models=pins)
            with self.assertRaises(ValueError):
                manager.spawn(**args, node_models={nid: "pinned"}, model="default")
            with manager._sched_cond:
                manager._cooldowns[nid] = time.monotonic() + 60
            run = manager.spawn(**args, node_models={nid: "pinned"})
            manager.save_endpoint({"id": ep["id"], "extra_models": []})
            manager.clear_cooldown(nid)
            done = manager.wait([run["id"]], timeout_seconds=10)[0]
            self.assertEqual(done["status"], "failed")
            self.assertIn("pinned", done["error_message"])
            with self.assertRaisesRegex(ValueError, "pinned"):
                manager.retry_run(run["id"])
            cli.assert_not_called()

    def test_command_tasks_skip_restricted_app_through_failover_and_retry(self):
        manager = self.app.subagents
        manager.app_commands = {"antigravity": [sys.executable]}
        app = "app:antigravity"
        manager.update_pool_node({"node_id": app, "enabled": True, "max_permission_mode": "full_access"})
        args = dict(title="test", prompt="test", requires_commands=True, workspace_dir=str(self.workspace))
        with (patch("agent_switch.subagents.run_agy_direct", return_value={"text": "ok"}) as agy,
              patch("agent_switch.subagents.run_codex_cli_direct") as cli):
            for mode in ("workspace_read", "workspace_write"):
                for route in ({"node_id": app}, {"node_order": [app]}, {}):
                    with self.subTest(mode=mode, route=route), self.assertRaisesRegex(ValueError, "执行命令"):
                        manager.spawn(**args, permission_mode=mode, **route)
            order = [app]
            for name in ("first", "second"):
                ep = manager.save_endpoint({
                    "name": name, "base_url": self.upstream.origin, "api_key": "test",
                    "model": "default", "max_permission_mode": "workspace_write",
                })["endpoint"]
                order.append("endpoint:" + ep["id"])
            cli.side_effect = [{"failed": True, "http_status": 502}, {"text": "ok"}, {"text": "ok"}]
            original = manager.spawn(**args, permission_mode="workspace_write", node_order=order)
            self.assertEqual(original["node_id"], order[1])
            done = manager.wait([original["id"]], timeout_seconds=10)[0]
            self.assertEqual(done["status"], "completed", done.get("error_message"))
            self.assertEqual(done["node_id"], order[2])
            self.assertEqual(done["node_order"], order)
            manager.clear_cooldown(order[1])
            retry = manager.retry_run(original["id"])["run"]
            self.assertTrue(retry["requires_commands"])
            self.assertEqual(retry["node_id"], order[1])
            self.assertEqual(manager.wait([retry["id"]], timeout_seconds=10)[0]["status"], "completed")
            agy.assert_not_called()
            self.assertTrue(all(c.kwargs["permission_mode"] == "workspace_write" for c in cli.call_args_list))
            full = manager.spawn(**args, permission_mode="full_access", node_order=order)
            self.assertEqual(manager.wait([full["id"]], timeout_seconds=10)[0]["status"], "completed")
            agy.assert_called_once()

    def test_ordered_app_accepts_a_native_model_pin_without_changing_defaults(self):
        manager = self.app.subagents
        manager.app_commands = {"antigravity": [sys.executable]}
        nid = "app:antigravity"
        manager.update_pool_node({"node_id": nid, "enabled": True, "max_permission_mode": "workspace_read"})
        default = manager._find_node(nid)["model"]
        args = dict(title="test", prompt="test", permission_mode="workspace_read", node_order=[nid])
        with patch("agent_switch.subagents.run_agy_direct", return_value={"text": "ok"}) as cli:
            with self.assertRaisesRegex(ValueError, "模型"):
                manager.spawn(**args, node_models={nid: "unexpected\nargument"})
            run = manager.spawn(**args, node_models={nid: "Test Model (High)"})
            self.assertEqual(manager.wait([run["id"]], timeout_seconds=10)[0]["status"], "completed")
            self.assertEqual(cli.call_args.kwargs["model"], "Test Model (High)")
            self.assertEqual(manager._find_node(nid)["model"], default)

    def test_domain_restriction_policies_suitability_routing_mcp_injection_and_failover_guard(self):
        from agent_switch.subagents import UpstreamCallError

        p_agent1 = self.app.save_provider({
            "client": "codex", "name": "Router-Test-A", "protocol": "openai",
            "base_url": "https://agentrouter.org/v1", "model": "gpt-6.2-sol", "api_key": "sk-ar-1",
        })["provider"]
        p_agent2 = self.app.save_provider({
            "client": "codex", "name": "Router-Test-B", "protocol": "openai",
            "base_url": "https://agentrouter.org/v1", "model": "gpt-6.2-sol", "api_key": "sk-ar-2",
        })["provider"]
        p_limited = self.app.save_provider({
            "client": "codex", "name": "Limited-Main", "protocol": "openai",
            "base_url": "https://limited.example/v1", "model": "gpt-6.1-sol", "api_key": "sk-test-limited",
        })["provider"]
        p_any = self.app.save_provider({
            "client": "codex", "name": "AnyRouter-Main", "protocol": "openai",
            "base_url": "https://anyrouter.top/v1", "model": "gpt-6.1-sol", "api_key": "sk-any",
        })["provider"]

        ar1_nid = "provider:" + p_agent1["id"]
        ar2_nid = "provider:" + p_agent2["id"]
        limited_nid = "provider:" + p_limited["id"]
        any_nid = "provider:" + p_any["id"]

        # Intentionally set AgentRouter priority=10, Limited priority=20, AnyRouter priority=30
        # to prove suitability filtering runs BEFORE site priority routing.
        self.store.update(lambda s: s["settings"].setdefault("subagent_pool", {}).update({
            ar1_nid: {"enabled": True, "api_mode": "codex_cli", "model": "gpt-6.2-sol", "priority": 10, "max_permission_mode": "full_access"},
            ar2_nid: {"enabled": True, "api_mode": "codex_cli", "model": "gpt-6.2-sol", "priority": 12, "max_permission_mode": "full_access"},
            limited_nid: {"enabled": True, "api_mode": "codex_cli", "model": "gpt-6.1-sol", "priority": 20, "max_permission_mode": "full_access"},
            any_nid: {"enabled": True, "api_mode": "codex_cli", "model": "gpt-6.1-sol", "priority": 30, "max_permission_mode": "full_access"},
        }))

        # Configure per-domain policies via HTTP API: both AgentRouter accounts inherit the single domain rule.
        status_ar, saved_ar = self._api("/api/subagents/domains/save", {
            "domain": "https://AgentRouter.org/v1",
            "allowed_categories": ["coding"],
            "require_workspace": True,
            "rules_text": "仅限编程与支持 Agent 的代码工程任务，禁止日常问答与文本写作。",
        })
        self.assertEqual(status_ar, 200)
        self.assertEqual(saved_ar["policy"]["domain"], "agentrouter.org")
        self.assertTrue(saved_ar["policy"]["restricted"])

        status_666, _ = self._api("/api/subagents/domains/save", {
            "domain": "limited.example",
            "allowed_categories": ["coding", "research"],
            "blocked_keywords": ["敏感词X", "批量爬虫"],
            "rules_text": "禁止非代码总结、禁止PPT插图生成与敏感内容。",
        })
        self.assertEqual(status_666, 200)

        # Verify both AgentRouter accounts share the domain policy automatically.
        pool_by_id = {n["node_id"]: n for n in self.app.subagents.list_pool()}
        self.assertEqual(pool_by_id[ar1_nid]["domain"], "agentrouter.org")
        self.assertEqual(pool_by_id[ar2_nid]["domain_policy"]["allowed_categories"], ["coding"])
        self.assertFalse(pool_by_id[any_nid]["domain_policy"]["restricted"])

        # Verify MCP tools/list dynamically injects domain restriction policies & drawing category.
        _, tools_res = self._mcp("tools/list", {})
        spawn_tool = next(t for t in tools_res["result"]["tools"] if t["name"] == "subagent_spawn")
        self.assertIn("drawing", spawn_tool["inputSchema"]["properties"]["task_category"]["enum"])
        self.assertIn("task_category", spawn_tool["inputSchema"]["required"])
        self.assertIn("agentrouter.org", spawn_tool["description"])
        self.assertIn("Allowed categories ONLY: [coding]", spawn_tool["description"])
        self.assertIn("禁止PPT插图生成", spawn_tool["description"])
        self.assertIn("anyrouter.top (best priority 30): Unrestricted", spawn_tool["description"])

        def fake_ok_run(run_id, node, model, *args, **kwargs):
            return {"http_status": 200, "text": f"<DELIVERY_SUMMARY_JSON>{json.dumps({'summary': 'ok:' + node['domain'], 'changed_files': [], 'self_check': 'ok', 'assumption_changes': []})}</DELIVERY_SUMMARY_JSON>"}

        with unittest.mock.patch.object(self.app.subagents, "_run_on_node", side_effect=fake_ok_run):
            # 1) Coding task WITH workspace -> Router-Test-A (priority 10) is compliant and wins.
            r_code = self.app.subagents.spawn(
                title="Fix bug", prompt="Fix parser edge case", task_category="coding",
                permission_mode="full_access", workspace_dir=str(self.workspace),
            )
            d_code = self.app.subagents.wait([r_code["id"]], timeout_seconds=5)[0]
            self.assertEqual(d_code["status"], "completed")
            self.assertEqual(d_code["node_id"], ar1_nid)

            # 2) Coding task WITHOUT workspace -> skips AgentRouter (require_workspace=True), hits Limited (priority 20).
            r_nows = self.app.subagents.spawn(
                title="Algorithm Complexity", prompt="Analyze quicksort snippet", task_category="coding",
                permission_mode="full_access",
            )
            d_nows = self.app.subagents.wait([r_nows["id"]], timeout_seconds=5)[0]
            self.assertEqual(d_nows["status"], "completed")
            self.assertEqual(d_nows["node_id"], limited_nid)

            # 3) Drawing task -> skips AgentRouter (coding only) AND Limited (coding/research only), routes to AnyRouter (priority 30).
            r_draw = self.app.subagents.spawn(
                title="Plot architecture diagram", prompt="Generate vector figure", task_category="drawing",
                permission_mode="full_access", workspace_dir=str(self.workspace),
            )
            d_draw = self.app.subagents.wait([r_draw["id"]], timeout_seconds=5)[0]
            self.assertEqual(d_draw["status"], "completed")
            self.assertEqual(d_draw["node_id"], any_nid)
            self.assertEqual(d_draw["task_category"], "drawing")

            # 4) Research task via MCP where main agent passes exclude_domains=["limited.example"] -> skips AgentRouter & Limited -> AnyRouter.
            _, mcp_res = self._mcp("tools/call", {
                "name": "subagent_spawn",
                "arguments": {
                    "title": "Research with domain exclusion",
                    "prompt": "Summarize findings",
                    "task_category": "research",
                    "exclude_domains": ["limited.example"],
                    "permission_mode": "full_access",
                    "workspace_dir": str(self.workspace),
                    "wait": True,
                },
            })
            mcp_reply = json.loads(mcp_res["result"]["content"][0]["text"])
            self.assertEqual(mcp_reply["status"], "completed")
            self.assertEqual(mcp_reply["provider_name"], "AnyRouter-Main")
            self.assertEqual(mcp_reply["task_category"], "research")

            # 5) Blocked keyword on Limited automatically skips Limited even without exclude_domains.
            r_kw = self.app.subagents.spawn(
                title="Check crawler", prompt="请编写批量爬虫脚本", task_category="research",
                permission_mode="full_access",
            )
            d_kw = self.app.subagents.wait([r_kw["id"]], timeout_seconds=5)[0]
            self.assertEqual(d_kw["node_id"], any_nid)

            # 6) Explicit node_id cannot bypass domain restrictions.
            with self.assertRaisesRegex(ValueError, "不满足域名限制策略"):
                self.app.subagents.spawn(
                    title="Force wrong site", prompt="Polish essay", task_category="writing",
                    node_id=ar1_nid, permission_mode="full_access", workspace_dir=str(self.workspace),
                )

        # 7) Failover guard: if AnyRouter fails with HTTP 502 on a 'drawing' task, scheduler MUST NOT failover to AgentRouter or Limited.
        failover_calls = []

        def failing_anyrouter(run_id, node, model, *args, **kwargs):
            failover_calls.append(node["node_id"])
            raise UpstreamCallError("HTTP 502 Bad Gateway", http_status=502, retryable=True)

        with unittest.mock.patch.object(self.app.subagents, "_run_on_node", side_effect=failing_anyrouter):
            r_fail = self.app.subagents.spawn(
                title="Drawing failover guard", prompt="Draw figure", task_category="drawing",
                permission_mode="full_access", workspace_dir=str(self.workspace),
            )
            d_fail = self.app.subagents.wait([r_fail["id"]], timeout_seconds=5)[0]
        self.assertEqual(d_fail["status"], "failed")
        self.assertEqual(failover_calls, [any_nid])
        full_fail = self.app.subagents.get_run(r_fail["id"], include_steps=True)
        self.assertTrue(any("已按域名限制策略阻止跨站切换" in s["title"] for s in full_fail["steps"]))

        # 8) Resetting domain policy restores unrestricted status.
        status_del, del_res = self._api("/api/subagents/domains/delete", {"domain": "agentrouter.org"})
        self.assertEqual(status_del, 200)
        restored = next(d for d in del_res["domain_policies"] if d["domain"] == "agentrouter.org")
        self.assertFalse(restored["restricted"])

    def test_v170_sse_barrier_wait_native_skills_passthrough_and_workspace_lock(self):
        import agent_switch.mcp_server as mcp_mod

        # Create host skills in codex_home/skills (including a blocked delegation skill and .system internal skill).
        skills_dir = self.codex_home / "skills"
        for name, desc in (
            ("scientific-visualization", "Publication-ready matplotlib & seaborn figures"),
            ("humanizer", "Remove AI writing tells"),
            ("chatgpt-app-delegate", "Blocked recursive delegation skill"),
            (".system", "Internal system folder"),
        ):
            d = skills_dir / name
            d.mkdir(parents=True, exist_ok=True)
            (d / "SKILL.md").write_text(f"---\nname: {name}\ndescription: {desc}\n---\n# {name}\n", encoding="utf-8")

        avail = self.app.subagents.list_available_skills()
        self.assertEqual([s["name"] for s in avail], ["humanizer", "scientific-visualization"])
        with self.assertRaisesRegex(ValueError, "禁止挂载"):
            self.app.subagents.spawn(
                title="Blocked skill", prompt="hi", task_category="coding",
                skills=["chatgpt-app-delegate"], permission_mode="full_access",
            )

        # Configure two sites: strict site (disallow_skills + disable_output_contract) at prio 10, unrestricted site at prio 20.
        ep_strict = self.app.subagents.save_endpoint({
            "name": "Strict666", "protocol": "openai", "api_mode": "codex_cli",
            "base_url": "https://limited.example/v1", "model": "gpt-6.2-sol", "api_key": "sk-s",
            "priority": 10, "max_concurrency": 2, "max_permission_mode": "full_access", "enabled": True,
        })["endpoint"]
        ep_open = self.app.subagents.save_endpoint({
            "name": "OpenAny", "protocol": "openai", "api_mode": "codex_cli",
            "base_url": "https://anyrouter.top/v1", "model": "gpt-6.2-sol", "api_key": "sk-o",
            "priority": 20, "max_concurrency": 2, "max_permission_mode": "full_access", "enabled": True,
        })["endpoint"]
        self._api("/api/subagents/domains/save", {
            "domain": "limited.example",
            "allowed_categories": ["coding", "research"],
            "disable_output_contract": True,
            "disallow_skills": True,
            "rules_text": "严禁多Agent编排模板与外部Skill。",
        })

        # Verify domain policy is injected ONLY ONCE in subagent_spawn (not duplicated in subagent_spawn_batch).
        _, tools_res = self._mcp("tools/list", {})
        tools_by_name = {t["name"]: t for t in tools_res["result"]["tools"]}
        self.assertIn("严禁多Agent编排模板与外部Skill。", tools_by_name["subagent_spawn"]["description"])
        self.assertNotIn("严禁多Agent编排模板与外部Skill。", tools_by_name["subagent_spawn_batch"]["description"])

        # A) Coding task WITHOUT skills routes to Strict666 (prio 10) with PURE NATIVE PROMPT (no <DELIVERY_SUMMARY_JSON> injected!).
        self._set_codex_behavior(reply="Direct plain-text answer from strict site without summary tags.")
        _, sp_strict = self._mcp("tools/call", {
            "name": "subagent_spawn",
            "arguments": {
                "title": "Native pass-through check",
                "prompt": "Fix null pointer in handler.",
                "task_category": "coding",
                "permission_mode": "full_access",
                "workspace_dir": str(self.workspace),
                "wait": True,
            },
        })
        strict_reply = json.loads(sp_strict["result"]["content"][0]["text"])
        self.assertEqual(strict_reply["provider_name"], "Strict666")
        self.assertEqual(strict_reply["format_status"], "native_passthrough")
        self.assertIn("Direct plain-text answer", strict_reply["result_excerpt"])
        self.assertNotIn("unstructured_notice", strict_reply)
        sent_strict = self.codex_last_prompt.read_text(encoding="utf-8")
        self.assertEqual(sent_strict, "Fix null pointer in handler.")
        self.assertNotIn("<DELIVERY_SUMMARY_JSON>", sent_strict)
        self.assertEqual(json.loads((self.cli_dir / "last_skills.json").read_text(encoding="utf-8")), [])

        # B) Task WITH skills=["scientific-visualization"] skips Strict666 (disallow_skills=True) -> OpenAny,
        # and mounts ONLY scientific-visualization natively into $CODEX_HOME/skills/ without touching host skill files!
        self._set_codex_behavior(reply=None)
        _, sp_skill = self._mcp("tools/call", {
            "name": "subagent_spawn",
            "arguments": {
                "title": "Plot benchmark figure",
                "prompt": "Create publication boxplot.",
                "task_category": "drawing",
                "skills": ["scientific-visualization"],
                "permission_mode": "full_access",
                "workspace_dir": str(self.workspace),
                "wait": True,
            },
        })
        skill_reply = json.loads(sp_skill["result"]["content"][0]["text"])
        self.assertEqual(skill_reply["provider_name"], "OpenAny")
        self.assertEqual(skill_reply["skills"], ["scientific-visualization"])
        self.assertEqual(
            json.loads((self.cli_dir / "last_skills.json").read_text(encoding="utf-8")),
            ["scientific-visualization"],
        )
        # Host skill directory must remain completely intact after temporary CODEX_HOME cleanup!
        self.assertTrue((skills_dir / "scientific-visualization" / "SKILL.md").is_file())

        # C) Global output_isolation_mode="coding_only": research task bypasses contract automatically, coding keeps it.
        self._api("/api/subagents/settings/save", {"output_isolation_mode": "coding_only"})
        self._set_codex_behavior(reply="Full research findings returned directly.")
        r_res = self.app.subagents.spawn(
            title="Research prose", prompt="Analyze module", task_category="research",
            node_id="endpoint:" + ep_open["id"], permission_mode="full_access",
        )
        d_res = self.app.subagents.wait([r_res["id"]], timeout_seconds=5)[0]
        self.assertFalse(d_res["output_isolation"])
        self.assertEqual(d_res["format_status"], "bypassed")

        # D) Async multi-subagent dispatch (wait=False) + single SSE Streamable HTTP `subagent_wait` barrier
        # + same-workspace write serialization across two different sites!
        self._set_codex_behavior(delay=0.25, reply="Done.")
        old_hb = mcp_mod.MCP_SSE_HEARTBEAT_SEC
        mcp_mod.MCP_SSE_HEARTBEAT_SEC = 0.08
        try:
            _, a1 = self._mcp("tools/call", {
                "name": "subagent_spawn",
                "arguments": {
                    "title": "Async Coding 1", "prompt": "edit part 1", "task_category": "coding",
                    "node_id": "endpoint:" + ep_strict["id"], "permission_mode": "workspace_write",
                    "workspace_dir": str(self.workspace), "wait": False,
                },
            })
            _, a2 = self._mcp("tools/call", {
                "name": "subagent_spawn",
                "arguments": {
                    "title": "Async Coding 2", "prompt": "edit part 2", "task_category": "coding",
                    "node_id": "endpoint:" + ep_open["id"], "permission_mode": "workspace_write",
                    "workspace_dir": str(self.workspace), "wait": False,
                },
            })
            id1 = json.loads(a1["result"]["content"][0]["text"])["run_id"]
            id2 = json.loads(a2["result"]["content"][0]["text"])["run_id"]

            # Both jobs were submitted by Antigravity. Codex has no jobs to wait on.
            self.assertEqual(self.app.subagents.wait_all_active(client_source="codex", timeout_seconds=1), [])
            # Call subagent_wait with Accept: text/event-stream and progressToken (omitting run_ids -> wait_all_active=True)
            sse_req = urllib.request.Request(
                self.app.mcp.endpoint_url(),
                data=json.dumps({
                    "jsonrpc": "2.0",
                    "id": 99,
                    "method": "tools/call",
                    "params": {
                        "name": "subagent_wait",
                        "arguments": {"wait_all_active": True, "timeout_seconds": 30},
                        "_meta": {"progressToken": "tok-barrier-1"},
                    },
                }).encode("utf-8"),
                headers={
                    "Content-Type": "application/json",
                    "Accept": "application/json, text/event-stream",
                    "User-Agent": "Antigravity/2.30",
                },
                method="POST",
            )
            with urllib.request.urlopen(sse_req, timeout=20) as resp:
                self.assertIn("text/event-stream", resp.headers.get("Content-Type", ""))
                raw_sse = resp.read().decode("utf-8")

            self.assertIn(": keepalive", raw_sse)
            self.assertIn("notifications/progress", raw_sse)
            data_frames = [
                json.loads(line[5:].strip())
                for line in raw_sse.splitlines()
                if line.startswith("data:")
            ]
            final_rpc = next(f for f in data_frames if f.get("id") == 99)
            wait_payload = json.loads(final_rpc["result"]["content"][0]["text"])
            self.assertTrue(wait_payload["all_done"])
            waited_ids = {r["run_id"] for r in wait_payload["runs"]}
            self.assertIn(id1, waited_ids)
            self.assertIn(id2, waited_ids)

            # Verify one of the two concurrent coding runs on the same workspace_dir queued on the workspace write lock!
            steps_1 = self.app.subagents.get_run(id1, include_steps=True)["steps"]
            steps_2 = self.app.subagents.get_run(id2, include_steps=True)["steps"]
            combined_titles = [s["title"] for s in [*steps_1, *steps_2]]
            self.assertTrue(any("同工作区写保护" in t for t in combined_titles))

            # E) Verify MCP transport retry idempotency: retrying an identical subagent_spawn_batch POST
            # reuses the existing run_ids instead of spawning duplicate subagent processes!
            batch_args = {
                "tasks": [
                    {"title": "Idempotent A", "prompt": "check module A", "task_category": "research", "permission_mode": "full_access"},
                    {"title": "Idempotent B", "prompt": "check module B", "task_category": "research", "permission_mode": "full_access"},
                ],
                "wait": False,
            }
            _, first_batch = self._mcp("tools/call", {"name": "subagent_spawn_batch", "arguments": batch_args})
            _, retry_batch = self._mcp("tools/call", {"name": "subagent_spawn_batch", "arguments": {**batch_args, "wait": True}})
            first_ids = json.loads(first_batch["result"]["content"][0]["text"])["run_ids"]
            retry_data = json.loads(retry_batch["result"]["content"][0]["text"])
            self.assertTrue(retry_data.get("deduplicated_retry"))
            self.assertEqual([r["run_id"] for r in retry_data["runs"]], first_ids)
        finally:
            mcp_mod.MCP_SSE_HEARTBEAT_SEC = old_hb


if __name__ == "__main__":
    unittest.main()
