"""Isolated tests for Subagent pool, scheduler, protocol runners, MCP server, and client config."""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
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
from agent_switch.subagents import _FILE_LOCKS, execute_readonly_tool, execute_tool


class MemoryCipher:
    def encrypt(self, value: bytes) -> bytes:
        return b"ENC:" + value

    def decrypt(self, value: bytes) -> bytes:
        assert value.startswith(b"ENC:")
        return value[4:]


class MockUpstream:
    """Local fake OpenAI Responses / Chat / Gemini upstream with controllable failures and tool calls."""

    def __init__(self):
        self.requests = []
        self.mode = "ok"
        self.delay = 0.0
        self.fail_once_keys = set()
        self.fail_always_keys = set()
        self.fail_turn2_once_keys = set()
        self.fail_turn2_always_keys = set()
        self.tool_call_once = False
        self.write_tool_once = False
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
                            "models": [{"name": "models/gemini-2.5-pro"}, {"name": "models/gemini-2.5-flash"}],
                        }).encode())
                        return
                    self._send(200, "application/json", json.dumps({
                        "data": [{"id": "gpt-6.2-sol"}, {"id": "gpt-6.1-sol"}],
                    }).encode())
                    return
                self._send(404, "application/json", b'{"error":{"message":"not found"}}')

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length)
                body = json.loads(raw) if raw else {}
                auth = self.headers.get("Authorization") or self.headers.get("x-goog-api-key") or ""
                with parent._lock:
                    parent.requests.append({"path": self.path, "auth": auth, "body": body})
                    has_tool_out = any(
                        isinstance(item, dict) and item.get("type") == "function_call_output"
                        for item in (body.get("input") or [])
                    )
                    fail_code = 0
                    if auth in parent.fail_always_keys:
                        fail_code = 429
                    elif auth in parent.fail_once_keys:
                        parent.fail_once_keys.remove(auth)
                        fail_code = 429
                    elif has_tool_out and auth in parent.fail_turn2_always_keys:
                        fail_code = 502
                    elif has_tool_out and auth in parent.fail_turn2_once_keys:
                        parent.fail_turn2_once_keys.remove(auth)
                        fail_code = 502
                    do_tool = parent.tool_call_once
                    if do_tool:
                        parent.tool_call_once = False
                    do_write = parent.write_tool_once
                    if do_write:
                        parent.write_tool_once = False
                    delay = parent.delay
                if delay:
                    time.sleep(delay)
                if fail_code == 429:
                    self._send(429, "application/json", json.dumps({"error": {"message": "rate limited"}}).encode())
                    return
                if fail_code == 502:
                    self._send(502, "application/json", json.dumps({"error": {"message": "upstream gateway error"}}).encode())
                    return

                if self.path.endswith("/responses"):
                    if do_write:
                        sse = (
                            "event: response.output_item.done\n"
                            + "data: " + json.dumps({
                                "type": "response.output_item.done",
                                "item": {"type": "reasoning", "id": "rs_1", "summary": [{"type": "summary_text", "text": "thinking"}]},
                            }) + "\n\n"
                            + "event: response.output_item.done\n"
                            + "data: " + json.dumps({
                                "type": "response.output_item.done",
                                "item": {"type": "function_call", "call_id": "call_w1", "name": "write_file",
                                         "arguments": json.dumps({"path": "side_effect.txt", "content": "x", "append": True})},
                            }) + "\n\n"
                            + "event: response.completed\n"
                            + "data: " + json.dumps({
                                "type": "response.completed",
                                "response": {"id": "resp_w1", "model": body.get("model"), "output": [],
                                             "usage": {"input_tokens": 12, "output_tokens": 6}},
                            }) + "\n\n"
                        ).encode("utf-8")
                        self._send(200, "text/event-stream; charset=utf-8", sse)
                        return
                    if do_tool:
                        sse = (
                            "event: response.output_item.done\n"
                            + "data: " + json.dumps({
                                "type": "response.output_item.done",
                                "item": {"type": "function_call", "call_id": "call_1", "name": "read_file",
                                         "arguments": json.dumps({"path": "hello.txt"})},
                            }) + "\n\n"
                            + "event: response.completed\n"
                            + "data: " + json.dumps({
                                "type": "response.completed",
                                "response": {"id": "resp_tool_1", "model": body.get("model"), "output": [],
                                             "usage": {"input_tokens": 20, "output_tokens": 10}},
                            }) + "\n\n"
                        ).encode("utf-8")
                        self._send(200, "text/event-stream; charset=utf-8", sse)
                        return
                    # Echo tool output if present, else simple answer.
                    tool_out = ""
                    for item in body.get("input", []):
                        if isinstance(item, dict) and item.get("type") == "function_call_output":
                            tool_out = item.get("output", "")
                    answer = f"RESPONSES_OK:{body.get('model')}:{tool_out[:120]}" if tool_out else f"RESPONSES_OK:{body.get('model')}"
                    sse = (
                        "event: response.output_text.delta\n"
                        + "data: " + json.dumps({"type": "response.output_text.delta", "delta": answer}) + "\n\n"
                        + "event: response.completed\n"
                        + "data: " + json.dumps({
                            "type": "response.completed",
                            "response": {
                                "id": "resp_2",
                                "model": body.get("model"),
                                "output": [{"type": "message", "content": [{"type": "output_text", "text": answer}]}],
                                "usage": {
                                    "input_tokens": 30,
                                    "output_tokens": 15,
                                    "input_tokens_details": {"cached_tokens": 5},
                                    "output_tokens_details": {"reasoning_tokens": 4},
                                },
                            },
                        }) + "\n\n"
                    ).encode("utf-8")
                    self._send(200, "text/event-stream; charset=utf-8", sse)
                    return

                if self.path.endswith("/chat/completions"):
                    if do_tool:
                        reply = {
                            "id": "chat_tool_1",
                            "model": body.get("model"),
                            "choices": [{"message": {
                                "role": "assistant",
                                "content": None,
                                "tool_calls": [{"id": "tc_1", "type": "function",
                                                "function": {"name": "search_text", "arguments": json.dumps({"query": "needle"})}}],
                            }}],
                            "usage": {"prompt_tokens": 15, "completion_tokens": 8},
                        }
                        self._send(200, "application/json", json.dumps(reply).encode())
                        return
                    reply = {
                        "id": "chat_2",
                        "model": body.get("model"),
                        "choices": [{"message": {"role": "assistant", "content": f"CHAT_OK:{body.get('model')}"}}],
                        "usage": {"prompt_tokens": 25, "completion_tokens": 12},
                    }
                    self._send(200, "application/json", json.dumps(reply).encode())
                    return

                if ":generateContent" in self.path:
                    if do_tool:
                        reply = {
                            "responseId": "gem_1",
                            "modelVersion": "gemini-2.5-pro",
                            "candidates": [{"content": {"role": "model", "parts": [
                                {"functionCall": {"name": "list_dir", "args": {"path": "."}}}
                            ]}}],
                            "usageMetadata": {"promptTokenCount": 18, "candidatesTokenCount": 6, "thoughtsTokenCount": 3},
                        }
                        self._send(200, "application/json", json.dumps(reply).encode())
                        return
                    reply = {
                        "responseId": "gem_2",
                        "modelVersion": "gemini-2.5-pro",
                        "candidates": [{"content": {"role": "model", "parts": [
                            {"text": "internal thought", "thought": True},
                            {"text": "GEMINI_OK"},
                        ]}}],
                        "usageMetadata": {"promptTokenCount": 40, "candidatesTokenCount": 10, "thoughtsTokenCount": 5},
                    }
                    self._send(200, "application/json", json.dumps(reply).encode())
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


class SubagentTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.codex_home = self.root / "codex_home"
        self.gemini_home = self.root / "gemini_home"
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        (self.workspace / "hello.txt").write_text("line1\nneedle_value\nline3\n", encoding="utf-8")
        self.outside = self.root / "secret.txt"
        self.outside.write_text("TOP_SECRET", encoding="utf-8")

        self.upstream = MockUpstream()
        self.store = Store(self.root / "data", cipher=MemoryCipher())
        self.app = Application(
            self.store,
            "http://127.0.0.1:0",
            codex_home=self.codex_home,
            gemini_home=self.gemini_home,
            allow_local_upstream=True,
        )
        self.server = make_server(self.app, 0)
        port = self.server.server_address[1]
        self.origin = f"http://127.0.0.1:{port}"
        self.app.origin = self.origin
        self.app.subagents.origin = self.origin
        self.app.subagents.turn_retry_delays = (0.02, 0.04)
        self.app.mcp.origin = self.origin
        self.server_thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.server_thread.start()

    def tearDown(self):
        self.app.close()
        self.server.shutdown()
        self.server.server_close()
        self.upstream.close()
        self.tmp.cleanup()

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

    def test_readonly_tool_confinement(self):
        _, out = execute_readonly_tool(self.workspace, "read_file", {"path": "hello.txt"})
        self.assertIn("needle_value", out)
        with self.assertRaises(ValueError):
            execute_readonly_tool(self.workspace, "read_file", {"path": "../secret.txt"})
        with self.assertRaises(ValueError):
            execute_tool(self.workspace, "write_file", {"path": "a.txt", "content": "x"}, permission_mode="read_only")
        with self.assertRaises(ValueError):
            execute_tool(self.workspace, "run_command", {"command": "echo hi"}, permission_mode="workspace_write")

    def test_workspace_search_only_opens_files_inside_workspace(self):
        candidates = [(self.workspace, [], ["hello.txt"]), (self.root, [], [self.outside.name])]
        for mode in ("read_only", "workspace_write"):
            with self.subTest(mode=mode), patch("agent_switch.subagents.os.walk", return_value=candidates):
                with patch.object(Path, "read_bytes", autospec=True, side_effect=Path.read_bytes) as read:
                    _, out = execute_tool(self.workspace, "search_text", {"query": "needle_value"}, permission_mode=mode)
                read.assert_called_once_with((self.workspace / "hello.txt").resolve())
                self.assertIn("hello.txt:2: needle_value", out)

    def test_legacy_node_permissions_remain_read_only(self):
        manager = self.app.subagents
        endpoint = manager.save_endpoint({
            "name": "Legacy", "base_url": self.upstream.origin, "model": "test", "api_key": "test",
            "allow_tools": True,
        })["endpoint"]
        eid = endpoint["id"]
        node_id = "endpoint:" + eid
        self.assertEqual(manager.list_pool()[0]["max_permission_mode"], "read_only")
        for rule, expected in (({}, "read_only"), ({"allow_tools": True}, "read_only"), ({"allow_tools": False}, "none")):
            with self.subTest(rule=rule):
                self.store.update(lambda s: s["settings"]["subagent_pool"].__setitem__(node_id, rule))
                self.assertEqual(manager.list_pool()[0]["max_permission_mode"], expected)
                saved = manager.save_endpoint({"id": eid})
                self.assertEqual(saved["pool"][0]["max_permission_mode"], expected)
        updated = manager.update_pool_node({"node_id": node_id, "allow_tools": True})
        self.assertEqual(updated["node"]["max_permission_mode"], "read_only")
        manager.update_pool_node({"node_id": node_id, "max_permission_mode": "workspace_write"})
        self.assertEqual(manager.save_endpoint({"id": eid})["pool"][0]["max_permission_mode"], "workspace_write")
        self.assertEqual(manager.save_endpoint({"id": eid, "allow_tools": True})["pool"][0]["max_permission_mode"], "read_only")

    def test_workspace_write_and_full_access_tools_and_node_caps(self):
        # workspace_write: create, edit, delete inside workspace; reject outside
        _, out = execute_tool(self.workspace, "write_file", {"path": "sub/demo.txt", "content": "alpha\nbeta\n"}, permission_mode="workspace_write")
        self.assertIn("OK:", out)
        self.assertEqual((self.workspace / "sub/demo.txt").read_text(encoding="utf-8"), "alpha\nbeta\n")

        _, out = execute_tool(self.workspace, "edit_file", {"path": "sub/demo.txt", "target": "beta", "replacement": "gamma"}, permission_mode="workspace_write")
        self.assertIn("OK:", out)
        self.assertEqual((self.workspace / "sub/demo.txt").read_text(encoding="utf-8"), "alpha\ngamma\n")

        with self.assertRaises(ValueError):
            execute_tool(self.workspace, "write_file", {"path": "../escape.txt", "content": "bad"}, permission_mode="workspace_write")

        _, out = execute_tool(self.workspace, "delete_file", {"path": "sub/demo.txt"}, permission_mode="workspace_write")
        self.assertIn("OK:", out)
        self.assertFalse((self.workspace / "sub/demo.txt").exists())

        # full_access: direct approval-free command execution
        _, out = execute_tool(self.workspace, "run_command", {"command": "echo FULL_ACCESS_OK"}, permission_mode="full_access")
        self.assertIn("Exit code: 0", out)
        self.assertIn("FULL_ACCESS_OK", out)

        # Node max_permission_mode enforcement & permission-aware auto-routing
        ep_ro = self.app.subagents.save_endpoint({
            "name": "ReadOnlyNode", "protocol": "openai", "api_mode": "chat",
            "base_url": self.upstream.origin, "model": "m-ro", "api_key": "sk-ro",
            "priority": 10, "max_permission_mode": "read_only", "enabled": True,
        })["endpoint"]
        ep_full = self.app.subagents.save_endpoint({
            "name": "FullNode", "protocol": "openai", "api_mode": "chat",
            "base_url": self.upstream.origin, "model": "m-full", "api_key": "sk-full",
            "priority": 50, "max_permission_mode": "full_access", "enabled": True,
        })["endpoint"]
        with self.assertRaises(ValueError):
            self.app.subagents.spawn(
                title="Blocked write", prompt="edit", node_id="endpoint:" + ep_ro["id"],
                permission_mode="workspace_write", workspace_dir=str(self.workspace),
            )
        # Auto-routing for full_access skips ReadOnlyNode (higher priority) and selects FullNode
        run = self.app.subagents.spawn(title="Full auto", prompt="run", permission_mode="full_access")
        done = self.app.subagents.wait([run["id"]], timeout_seconds=10)[0]
        self.assertEqual(done["status"], "completed")
        self.assertEqual(done["node_id"], "endpoint:" + ep_full["id"])

    def test_in_place_retry_and_partial_token_persistence(self):
        ep = self.app.subagents.save_endpoint({
            "name": "RetryNode", "protocol": "openai", "api_mode": "responses",
            "base_url": self.upstream.origin, "model": "gpt-6.1-sol", "api_key": "sk-retry",
            "enabled": True,
        })["endpoint"]
        # 1. Transient 502 on turn #2 -> retries in-place and preserves turn #1 tool output
        self.upstream.tool_call_once = True
        self.upstream.fail_turn2_once_keys.add("Bearer sk-retry")
        run = self.app.subagents.spawn(
            title="Transient 502", prompt="read hello", node_id="endpoint:" + ep["id"],
            permission_mode="read_only", workspace_dir=str(self.workspace), allow_failover=False,
        )
        done = self.app.subagents.wait([run["id"]], timeout_seconds=10)[0]
        self.assertEqual(done["status"], "completed")
        self.assertIn("needle_value", done["result_text"])
        detail = self.app.subagents.get_run(run["id"], include_steps=True)
        self.assertTrue(any(s["kind"] == "retry" for s in detail["steps"]))

        # 2. Persistent 502 on turn #2 -> fails, yet preserves turn #1 token usage (20 in / 10 out)
        self.upstream.tool_call_once = True
        self.upstream.fail_turn2_always_keys.add("Bearer sk-retry")
        run2 = self.app.subagents.spawn(
            title="Persistent 502", prompt="read hello", node_id="endpoint:" + ep["id"],
            permission_mode="read_only", workspace_dir=str(self.workspace), allow_failover=False,
        )
        done2 = self.app.subagents.wait([run2["id"]], timeout_seconds=10)[0]
        self.assertEqual(done2["status"], "failed")
        self.assertEqual(done2["input_tokens"], 20)
        self.assertEqual(done2["output_tokens"], 10)
        self.upstream.fail_turn2_always_keys.discard("Bearer sk-retry")

    def test_whitelist_default_off_and_no_unsolicited_requests(self):
        saved = self.app.save_provider({
            "client": "codex", "name": "StrictSite", "protocol": "openai",
            "base_url": self.upstream.origin, "model": "gpt-6.1-sol", "api_key": "sk-strict",
        })
        pid = saved["provider"]["id"]
        pool = self.app.subagents.list_pool()
        self.assertEqual(len(pool), 1)
        self.assertFalse(pool[0]["enabled"])
        self.assertEqual(len(self.upstream.requests), 0)

        with self.assertRaises(ValueError):
            self.app.subagents.spawn(title="T1", prompt="hi", node_id="provider:" + pid)
        self.assertEqual(len(self.upstream.requests), 0)

    def test_responses_chat_gemini_and_readonly_tools(self):
        # 1. Codex provider -> Responses API + read-only tool loop
        p1 = self.app.save_provider({
            "client": "codex", "name": "RespNode", "protocol": "openai",
            "base_url": self.upstream.origin, "model": "gpt-6.1-sol", "api_key": "sk-resp",
        })["provider"]
        self._api("/api/subagents/pool/update", {"node_id": "provider:" + p1["id"], "enabled": True, "api_mode": "responses"})

        self.upstream.tool_call_once = True
        run = self.app.subagents.spawn(
            title="Read file", prompt="Inspect hello.txt", role="Researcher",
            node_id="provider:" + p1["id"], permission_mode="read_only", workspace_dir=str(self.workspace),
        )
        done = self.app.subagents.wait([run["id"]], timeout_seconds=10)[0]
        self.assertEqual(done["status"], "completed")
        self.assertIn("needle_value", done["result_text"])
        self.assertEqual(done["input_tokens"], 50)
        self.assertEqual(done["output_tokens"], 25)
        detail = self.app.subagents.get_run(run["id"], include_steps=True)
        self.assertTrue(any(s["kind"] == "tool_call" for s in detail["steps"]))

        # 2. Standalone OpenAI Chat endpoint
        ep_chat = self._api("/api/subagents/endpoints/save", {
            "name": "ChatNode", "protocol": "openai", "api_mode": "chat",
            "base_url": self.upstream.origin, "model": "gpt-4.1-mini", "api_key": "sk-chat", "enabled": True,
        })[1]["endpoint"]
        self.upstream.tool_call_once = True
        run2 = self.app.subagents.spawn(
            title="Search", prompt="Find needle", node_id="endpoint:" + ep_chat["id"],
            permission_mode="read_only", workspace_dir=str(self.workspace),
        )
        done2 = self.app.subagents.wait([run2["id"]], timeout_seconds=10)[0]
        self.assertEqual(done2["status"], "completed")
        self.assertIn("CHAT_OK:gpt-4.1-mini", done2["result_text"])

        # 3. Standalone Gemini native endpoint
        ep_gem = self._api("/api/subagents/endpoints/save", {
            "name": "GemNode", "protocol": "gemini", "api_mode": "gemini",
            "base_url": self.upstream.origin, "model": "gemini-2.5-pro", "api_key": "AIza-test", "enabled": True,
        })[1]["endpoint"]
        self.upstream.tool_call_once = True
        run3 = self.app.subagents.spawn(
            title="List", prompt="List workspace", node_id="endpoint:" + ep_gem["id"],
            permission_mode="read_only", workspace_dir=str(self.workspace),
        )
        done3 = self.app.subagents.wait([run3["id"]], timeout_seconds=10)[0]
        self.assertEqual(done3["status"], "completed")
        self.assertEqual(done3["result_text"], "GEMINI_OK")
        self.assertEqual(done3["reasoning_tokens"], 8)

        # Verify telemetry captured subagent source
        events = self.app.telemetry.search_events("source=subagent")["events"]
        self.assertGreaterEqual(len(events), 6)

    def test_concurrency_queue_and_failover(self):
        ep1 = self.app.subagents.save_endpoint({
            "name": "PrimarySite", "protocol": "openai", "api_mode": "chat",
            "base_url": self.upstream.origin, "model": "m1", "api_key": "sk-primary",
            "max_concurrency": 1, "priority": 10, "enabled": True,
        })["endpoint"]
        ep2 = self.app.subagents.save_endpoint({
            "name": "BackupSite", "protocol": "openai", "api_mode": "chat",
            "base_url": self.upstream.origin, "model": "m2", "api_key": "sk-backup",
            "max_concurrency": 2, "priority": 20, "enabled": True,
        })["endpoint"]

        # Trigger persistent 429 on PrimarySite -> exhausts in-place retries, cools down, and fails over to BackupSite
        self.upstream.fail_always_keys.add("Bearer sk-primary")
        r = self.app.subagents.spawn(title="Failover test", prompt="hello", node_id="endpoint:" + ep1["id"])
        done = self.app.subagents.wait([r["id"]], timeout_seconds=10)[0]
        self.upstream.fail_always_keys.discard("Bearer sk-primary")
        self.assertEqual(done["status"], "completed")
        self.assertEqual(done["provider_name"], "BackupSite")
        self.assertEqual(done["failover_from"], "PrimarySite")
        pool = {n["node_id"]: n for n in self.app.subagents.list_pool()}
        self.assertFalse(pool["endpoint:" + ep1["id"]]["healthy"])

        # Reset cooldown and test concurrency queue on single explicit node
        self.app.subagents.clear_cooldown("endpoint:" + ep1["id"])
        self.upstream.delay = 0.25
        a = self.app.subagents.spawn(title="Slot A", prompt="a", node_id="endpoint:" + ep1["id"])
        b = self.app.subagents.spawn(title="Slot B", prompt="b", node_id="endpoint:" + ep1["id"])
        res = self.app.subagents.wait([a["id"], b["id"]], timeout_seconds=10)
        self.assertEqual([x["status"] for x in res], ["completed", "completed"])
        steps_b = self.app.subagents.get_run(b["id"], include_steps=True)["steps"]
        self.assertTrue(any("并发队列" in s["title"] for s in steps_b))

    def test_mcp_protocol_and_client_configs(self):
        self.app.subagents.save_endpoint({
            "name": "PoolSite", "protocol": "openai", "api_mode": "chat",
            "base_url": self.upstream.origin, "model": "gpt-4.1-mini", "api_key": "sk-pool", "enabled": True,
        })
        # Bad key rejected
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self._mcp("initialize", {}, url=self.origin + "/mcp/wrong_key_1234567890")
        self.assertEqual(ctx.exception.code, 401)

        # Initialize & tools/list
        code, init = self._mcp("initialize", {"protocolVersion": "2025-03-26"})
        self.assertEqual(code, 200)
        self.assertEqual(init["result"]["serverInfo"]["name"], "agent-switch-subagents")

        code, notif = self._mcp("notifications/initialized", {}, req_id=None)
        self.assertEqual(code, 202)
        self.assertIsNone(notif)

        _, tools = self._mcp("tools/list")
        names = {t["name"] for t in tools["result"]["tools"]}
        self.assertIn("subagent_spawn", names)
        self.assertIn("subagent_spawn_batch", names)

        # tools/call subagent_list_pool
        _, listed = self._mcp("tools/call", {"name": "subagent_list_pool", "arguments": {}})
        pool_reply = json.loads(listed["result"]["content"][0]["text"])
        self.assertEqual(pool_reply["enabled_count"], 1)

        # tools/call subagent_spawn_batch with wait=True
        _, batch = self._mcp("tools/call", {
            "name": "subagent_spawn_batch",
            "arguments": {
                "tasks": [{"title": "Task 1", "prompt": "p1"}, {"title": "Task 2", "prompt": "p2"}],
                "wait": True,
            },
        })
        batch_reply = json.loads(batch["result"]["content"][0]["text"])
        self.assertEqual(len(batch_reply["runs"]), 2)
        self.assertTrue(all(r["status"] == "completed" for r in batch_reply["runs"]))

        # One-click Codex & Antigravity config preservation + removal + backup restore
        self.codex_home.mkdir(parents=True, exist_ok=True)
        (self.codex_home / "config.toml").write_text('model = "gpt-6.2-astra"\n\n[mcp_servers.other]\ncommand = "echo"\n', encoding="utf-8")
        (self.gemini_home / "config").mkdir(parents=True, exist_ok=True)
        (self.gemini_home / "config" / "mcp_config.json").write_text(json.dumps({"mcpServers": {"context7": {"command": "npx"}}}), encoding="utf-8")

        self._api("/api/subagents/mcp/configure", {"client": "codex", "enable": True})
        self._api("/api/subagents/mcp/configure", {"client": "antigravity", "enable": True})
        status = self.app.mcp.integration_status()
        self.assertEqual(status["codex"]["state"], "connected")
        self.assertEqual(status["antigravity"]["state"], "connected")

        codex_toml = tomllib.loads((self.codex_home / "config.toml").read_text(encoding="utf-8"))
        self.assertIn("other", codex_toml["mcp_servers"])
        self.assertEqual(codex_toml["mcp_servers"]["agent_switch_subagents"]["url"], self.app.mcp.endpoint_url())

        agy_json = json.loads((self.gemini_home / "config" / "mcp_config.json").read_text(encoding="utf-8"))
        self.assertIn("context7", agy_json["mcpServers"])
        self.assertEqual(agy_json["mcpServers"]["agent-switch-subagents"]["url"], self.app.mcp.endpoint_url())

        # Remove & verify clean
        self._api("/api/subagents/mcp/configure", {"client": "codex", "enable": False})
        self._api("/api/subagents/mcp/configure", {"client": "antigravity", "enable": False})
        status_after = self.app.mcp.integration_status()
        self.assertEqual(status_after["codex"]["state"], "not_configured")
        self.assertEqual(status_after["antigravity"]["state"], "not_configured")

        # Compact batch polling via subagent_status(run_ids=[...])
        _, polled = self._mcp("tools/call", {
            "name": "subagent_status",
            "arguments": {"run_ids": [r["run_id"] for r in batch_reply["runs"]]},
        })
        poll_data = json.loads(polled["result"]["content"][0]["text"])
        self.assertTrue(poll_data["all_done"])
        self.assertEqual(poll_data["completed_count"], 2)
        self.assertNotIn("steps", poll_data["runs"][0])

    def test_delete_retry_auto_retention_and_desktop_notify(self):
        notices = []
        self.app.desktop_notify = lambda title, msg: notices.append((title, msg))
        self.app.subagents.save_endpoint({
            "name": "NotifyNode", "protocol": "openai", "api_mode": "chat",
            "base_url": self.upstream.origin, "model": "gpt-4.1-mini", "api_key": "sk-notify", "enabled": True,
        })
        # Save tight retention policy (keep 2 finished runs)
        self._api("/api/subagents/settings/save", {
            "retention_max_runs": 2, "retention_days": 7,
            "notify_on_complete": True, "default_permission_mode": "read_only",
        })
        r1 = self.app.subagents.spawn(title="Run 1", prompt="p1")
        self.app.subagents.wait([r1["id"]], timeout_seconds=10)
        self.assertGreaterEqual(len(notices), 1)
        self.assertIn("Run 1", notices[-1][1])

        # Retry endpoint
        _, retried = self._api("/api/subagents/retry", {"id": r1["id"]})
        r2_id = retried["run"]["id"]
        self.app.subagents.wait([r2_id], timeout_seconds=10)

        # Spawn third -> auto-retention prunes oldest so only 2 remain
        r3 = self.app.subagents.spawn(title="Run 3", prompt="p3")
        self.app.subagents.wait([r3["id"]], timeout_seconds=10)
        runs = self.app.subagents.list_runs(limit=20)["runs"]
        self.assertEqual(len(runs), 2)

        # Delete single run
        self._api("/api/subagents/delete", {"id": r3["id"]})
        runs_after = self.app.subagents.list_runs(limit=20)["runs"]
        self.assertEqual(len(runs_after), 1)
        # Verify newest remaining run is r2 (oldest r1 was pruned)
        self.assertEqual(runs_after[0]["id"], r2_id)

    def test_fetch_models_side_effect_guard_cancel_and_protocol_compat(self):
        # 1. Explicit fetch_node_models for OpenAI and Gemini nodes + cached_models persistence
        ep_oai = self.app.subagents.save_endpoint({
            "name": "ModelSiteOAI", "protocol": "openai", "api_mode": "responses",
            "base_url": self.upstream.origin, "model": "gpt-6.1-sol", "api_key": "sk-m1",
            "priority": 10, "max_permission_mode": "workspace_write", "enabled": True,
        })["endpoint"]
        ep_bak = self.app.subagents.save_endpoint({
            "name": "ModelSiteBak", "protocol": "openai", "api_mode": "responses",
            "base_url": self.upstream.origin, "model": "gpt-6.1-sol", "api_key": "sk-m2",
            "priority": 20, "max_permission_mode": "workspace_write", "enabled": True,
        })["endpoint"]
        ep_gem = self.app.subagents.save_endpoint({
            "name": "ModelSiteGem", "protocol": "gemini", "api_mode": "gemini",
            "base_url": self.upstream.origin, "model": "gemini-2.5-pro", "effort": "high",
            "api_key": "AIza-m3", "priority": 30, "enabled": True,
        })["endpoint"]
        # Saving alone sent zero requests
        self.assertEqual(len(self.upstream.requests), 0)

        _, oai_models = self._api("/api/subagents/pool/models", {"node_id": "endpoint:" + ep_oai["id"]})
        self.assertEqual(oai_models["models"], ["gpt-6.1-sol", "gpt-6.2-sol"])
        _, gem_models = self._api("/api/subagents/pool/models", {"node_id": "endpoint:" + ep_gem["id"]})
        self.assertEqual(gem_models["models"], ["gemini-2.5-flash", "gemini-2.5-pro"])
        # Cached models persisted in pool listing
        pool_map = {n["node_id"]: n for n in self.app.subagents.list_pool()}
        self.assertIn("gpt-6.2-sol", pool_map["endpoint:" + ep_oai["id"]]["available_models"])

        # 2. Gemini 2.5 sends thinkingBudget (not thinkingLevel)
        rg = self.app.subagents.spawn(title="Gem25", prompt="hi", node_id="endpoint:" + ep_gem["id"])
        self.app.subagents.wait([rg["id"]], timeout_seconds=10)
        gem_req = [r for r in self.upstream.requests if ":generateContent" in r["path"]][-1]
        self.assertEqual(gem_req["body"]["generationConfig"]["thinkingConfig"], {"thinkingBudget": 8192})

        # 3. Side-effecting write_file blocks replay failover on turn #2 502 AND preserves Responses reasoning item
        self.upstream.write_tool_once = True
        self.upstream.fail_turn2_always_keys.add("Bearer sk-m1")
        rw = self.app.subagents.spawn(
            title="Side effect", prompt="append x", node_id="endpoint:" + ep_oai["id"],
            permission_mode="workspace_write", workspace_dir=str(self.workspace), allow_failover=True,
        )
        done_w = self.app.subagents.wait([rw["id"]], timeout_seconds=10)[0]
        self.upstream.fail_turn2_always_keys.discard("Bearer sk-m1")
        self.assertEqual(done_w["status"], "failed")
        self.assertIsNone(done_w["failover_from"])
        # File was written only ONCE (no replay on backup node) and _FILE_LOCKS reclaimed
        self.assertEqual((self.workspace / "side_effect.txt").read_text(encoding="utf-8"), "x")
        self.assertEqual(len(_FILE_LOCKS), 0)
        # Verify reasoning item rs_1 was forwarded on turn #2 request
        t2_reqs = [r for r in self.upstream.requests if r.get("auth") == "Bearer sk-m1" and r["path"].endswith("/responses")]
        self.assertTrue(any(
            any(isinstance(item, dict) and item.get("type") == "reasoning" and item.get("id") == "rs_1" for item in req["body"].get("input", []))
            for req in t2_reqs
        ))

        # 4. In-flight cancellation cannot be overwritten to completed & parent finished run not resurrected
        self.upstream.delay = 0.35
        rc = self.app.subagents.spawn(title="Cancel race", prompt="slow", node_id="endpoint:" + ep_bak["id"])
        time.sleep(0.08)
        self.app.subagents.cancel(rc["id"])
        final_c = self.app.subagents.wait([rc["id"]], timeout_seconds=10)[0]
        self.upstream.delay = 0.0
        self.assertEqual(final_c["status"], "cancelled")

        # Finished parent stays finished when wait(parent_run_id=...) is called
        child = self.app.subagents.spawn(title="Child", prompt="ok", node_id="endpoint:" + ep_bak["id"], parent_id=rg["id"])
        self.app.subagents.wait([child["id"]], timeout_seconds=10, parent_run_id=rg["id"])
        self.assertEqual(self.app.subagents.get_run(rg["id"], include_steps=False)["status"], "completed")

        # 5. MCP key rotation invalidates old key immediately
        old_url = self.app.mcp.endpoint_url()
        self._api("/api/subagents/mcp/rotate-key", {})
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self._mcp("ping", {}, url=old_url)
        self.assertEqual(ctx.exception.code, 401)
        code, _ = self._mcp("ping", {})
        self.assertEqual(code, 200)

    def test_hide_and_restore_provider_in_subagent_pool(self):
        # Create Codex and Antigravity providers + one standalone endpoint
        codex_prov = self.app.save_provider({
            "client": "codex", "name": "AgentRouterOnlyCodex", "protocol": "openai",
            "base_url": self.upstream.origin, "model": "gpt-6.2-sol", "api_key": "sk-codex-only",
        })["provider"]
        agy_prov = self.app.save_provider({
            "client": "antigravity", "name": "AgyRelay", "protocol": "gemini",
            "base_url": self.upstream.origin, "model": "gemini-2.5-pro", "api_key": "AIza-agy-relay",
        })["provider"]
        ep = self.app.subagents.save_endpoint({
            "name": "StandaloneSite", "protocol": "openai", "api_mode": "chat",
            "base_url": self.upstream.origin, "model": "gpt-4.1-mini", "api_key": "sk-ep", "enabled": True,
        })["endpoint"]
        codex_nid = "provider:" + codex_prov["id"]
        agy_nid = "provider:" + agy_prov["id"]
        ep_nid = "endpoint:" + ep["id"]

        # Enable codex provider first, then hide it from Subagent pool
        self._api("/api/subagents/pool/update", {"node_id": codex_nid, "enabled": True})
        _, res = self._api("/api/subagents/pool/update", {"node_id": codex_nid, "hidden": True})
        self.assertTrue(all(n["node_id"] != codex_nid for n in res["pool"]))
        self.assertEqual([n["node_id"] for n in res["hidden_pool"]], [codex_nid])
        self.assertFalse(res["hidden_pool"][0]["enabled"])

        # Underlying Codex provider & secret remain completely intact
        providers = self.app.store.read()["providers"]
        self.assertTrue(any(p["id"] == codex_prov["id"] for p in providers))
        self.assertEqual(self.app.store.get_secret("provider:" + codex_prov["id"])["api_key"], "sk-codex-only")

        # Snapshot and MCP subagent_list_pool both exclude the hidden provider
        snap = self.app.subagents.snapshot()
        self.assertNotIn(codex_nid, [n["node_id"] for n in snap["pool"]])
        self.assertIn(codex_nid, [n["node_id"] for n in snap["hidden_pool"]])
        _, listed = self._mcp("tools/call", {"name": "subagent_list_pool", "arguments": {}})
        mcp_nodes = json.loads(listed["result"]["content"][0]["text"])["nodes"]
        self.assertNotIn(codex_nid, [n["node_id"] for n in mcp_nodes])

        # Cannot enable or dispatch to a hidden provider directly
        with self.assertRaises(urllib.error.HTTPError) as ctx_en:
            self._api("/api/subagents/pool/update", {"node_id": codex_nid, "enabled": True})
        self.assertEqual(ctx_en.exception.code, 400)
        with self.assertRaises(ValueError):
            self.app.subagents.spawn(title="Should fail", prompt="hi", node_id=codex_nid)

        # Standalone endpoint cannot be hidden (must use delete)
        with self.assertRaises(urllib.error.HTTPError) as ctx_ep:
            self._api("/api/subagents/pool/update", {"node_id": ep_nid, "hidden": True})
        self.assertEqual(ctx_ep.exception.code, 400)

        # Restore provider back to Subagent pool -> returns disabled (strict whitelist)
        _, restored = self._api("/api/subagents/pool/update", {"node_id": codex_nid, "hidden": False})
        self.assertEqual(restored["hidden_pool"], [])
        found = next(n for n in restored["pool"] if n["node_id"] == codex_nid)
        self.assertFalse(found["enabled"])
        self.assertFalse(found["hidden"])

        # Antigravity provider & Codex provider can both fetch models via /api/providers/models
        _, codex_models = self._api("/api/providers/models", {"client": "codex", "id": codex_prov["id"]})
        self.assertEqual(codex_models["models"], ["gpt-6.1-sol", "gpt-6.2-sol"])
        _, agy_models = self._api("/api/providers/models", {"client": "antigravity", "id": agy_prov["id"]})
        self.assertEqual(agy_models["models"], ["gemini-2.5-flash", "gemini-2.5-pro"])
        self.assertIn(agy_nid, [n["node_id"] for n in self.app.subagents.list_pool()])


if __name__ == "__main__":
    unittest.main()
