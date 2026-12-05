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
import urllib.error
import urllib.request

from agent_switch.server import Application, make_server
from agent_switch.storage import Store
from agent_switch.subagents import execute_readonly_tool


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
        self.tool_call_once = False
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

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length)
                body = json.loads(raw) if raw else {}
                auth = self.headers.get("Authorization") or self.headers.get("x-goog-api-key") or ""
                with parent._lock:
                    parent.requests.append({"path": self.path, "auth": auth, "body": body})
                    should_429 = auth in parent.fail_once_keys
                    if should_429:
                        parent.fail_once_keys.remove(auth)
                    do_tool = parent.tool_call_once
                    if do_tool:
                        parent.tool_call_once = False
                    delay = parent.delay
                if delay:
                    time.sleep(delay)
                if should_429:
                    self._send(429, "application/json", json.dumps({"error": {"message": "rate limited"}}).encode())
                    return

                if self.path.endswith("/responses"):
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

        # Trigger 429 on PrimarySite -> auto failover to BackupSite
        self.upstream.fail_once_keys.add("Bearer sk-primary")
        r = self.app.subagents.spawn(title="Failover test", prompt="hello")
        done = self.app.subagents.wait([r["id"]], timeout_seconds=10)[0]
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


if __name__ == "__main__":
    unittest.main()
