"""Isolated tests for Subagent pool, scheduler, protocol runners, MCP server, and client config."""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import subprocess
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
        self.chat_reply_queue = []
        self.responses_reply_queue = []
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
                    queued_chat = parent.chat_reply_queue.pop(0) if (self.path.endswith("/chat/completions") and parent.chat_reply_queue) else None
                    queued_resp = parent.responses_reply_queue.pop(0) if (self.path.endswith("/responses") and parent.responses_reply_queue) else None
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
                    if queued_resp is not None:
                        if isinstance(queued_resp, dict) and queued_resp.get("tool_calls"):
                            events = []
                            for tc in queued_resp["tool_calls"]:
                                events.append(
                                    "event: response.output_item.done\n"
                                    + "data: " + json.dumps({
                                        "type": "response.output_item.done",
                                        "item": {
                                            "type": "function_call",
                                            "call_id": tc["id"],
                                            "name": tc["name"],
                                            "arguments": json.dumps(tc["arguments"]),
                                        },
                                    }) + "\n\n"
                                )
                            events.append(
                                "event: response.completed\n"
                                + "data: " + json.dumps({
                                    "type": "response.completed",
                                    "response": {"id": "resp_q_tool", "model": body.get("model"), "output": [],
                                                 "usage": {"input_tokens": 10, "output_tokens": 5}},
                                }) + "\n\n"
                            )
                            self._send(200, "text/event-stream; charset=utf-8", "".join(events).encode("utf-8"))
                            return
                        text_val = queued_resp if isinstance(queued_resp, str) else str(queued_resp.get("text", ""))
                        sse = (
                            "event: response.completed\n"
                            + "data: " + json.dumps({
                                "type": "response.completed",
                                "response": {
                                    "id": "resp_q_text",
                                    "model": body.get("model"),
                                    "output": [{"type": "message", "content": [{"type": "output_text", "text": text_val}]}],
                                    "usage": {"input_tokens": 11, "output_tokens": 7},
                                },
                            }) + "\n\n"
                        ).encode("utf-8")
                        self._send(200, "text/event-stream; charset=utf-8", sse)
                        return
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
                    if queued_chat is not None:
                        if isinstance(queued_chat, dict) and queued_chat.get("tool_calls"):
                            reply = {
                                "id": "chat_q_tool",
                                "model": body.get("model"),
                                "choices": [{"message": {
                                    "role": "assistant",
                                    "content": None,
                                    "tool_calls": [
                                        {"id": tc["id"], "type": "function",
                                         "function": {"name": tc["name"], "arguments": json.dumps(tc["arguments"])}}
                                        for tc in queued_chat["tool_calls"]
                                    ],
                                }}],
                                "usage": {"prompt_tokens": 10, "completion_tokens": 5},
                            }
                            self._send(200, "application/json", json.dumps(reply).encode())
                            return
                        text_val = queued_chat if isinstance(queued_chat, str) else str(queued_chat.get("text", ""))
                        reply = {
                            "id": "chat_q_text",
                            "model": body.get("model"),
                            "choices": [{"message": {"role": "assistant", "content": text_val}}],
                            "usage": {"prompt_tokens": 14, "completion_tokens": 9},
                        }
                        self._send(200, "application/json", json.dumps(reply).encode())
                        return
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

    def test_legacy_node_requires_explicit_permission_before_reenabling(self):
        manager = self.app.subagents
        endpoint = manager.save_endpoint({
            "name": "Legacy", "base_url": self.upstream.origin, "model": "test", "api_key": "test",
            "api_mode": "responses",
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
        self.assertEqual(manager.save_endpoint({"id": eid})["pool"][0]["api_mode"], "responses")
        self.assertFalse(manager.update_pool_node({"node_id": node_id, "allow_tools": False})["node"]["enabled"])
        self.assertEqual(manager.list_runs()["runs"], [])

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
        ep_ws = self.app.subagents.save_endpoint({
            "name": "WorkspaceNode", "protocol": "openai", "api_mode": "chat",
            "base_url": self.upstream.origin, "model": "m-ro", "api_key": "sk-ro",
            "priority": 10, "max_permission_mode": "workspace_write", "enabled": True,
        })["endpoint"]
        ep_full = self.app.subagents.save_endpoint({
            "name": "FullNode", "protocol": "openai", "api_mode": "chat",
            "base_url": self.upstream.origin, "model": "m-full", "api_key": "sk-full",
            "priority": 50, "max_permission_mode": "full_access", "enabled": True,
        })["endpoint"]
        with self.assertRaises(ValueError):
            self.app.subagents.spawn(
                title="Blocked full access", prompt="edit", node_id="endpoint:" + ep_ws["id"],
                permission_mode="full_access", workspace_dir=str(self.workspace),
            )
        # Auto-routing for full_access skips WorkspaceNode (higher priority) and selects FullNode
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
            permission_mode="workspace_write", workspace_dir=str(self.workspace), allow_failover=False,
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
            permission_mode="workspace_write", workspace_dir=str(self.workspace), allow_failover=False,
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
            self.app.subagents.spawn(title="T1", prompt="hi", node_id="provider:" + pid, workspace_dir=str(self.workspace))
        self.assertEqual(len(self.upstream.requests), 0)

    def test_responses_chat_gemini_and_workspace_tools(self):
        # 1. Codex provider -> Responses API + workspace reading tool loop
        p1 = self.app.save_provider({
            "client": "codex", "name": "RespNode", "protocol": "openai",
            "base_url": self.upstream.origin, "model": "gpt-6.1-sol", "api_key": "sk-resp",
        })["provider"]
        self._api("/api/subagents/pool/update", {"node_id": "provider:" + p1["id"], "enabled": True, "api_mode": "responses"})

        self.upstream.tool_call_once = True
        run = self.app.subagents.spawn(
            title="Read file", prompt="Inspect hello.txt", role="Researcher",
            node_id="provider:" + p1["id"], permission_mode="workspace_write", workspace_dir=str(self.workspace),
            output_isolation=False,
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
            permission_mode="workspace_write", workspace_dir=str(self.workspace),
            output_isolation=False,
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
            permission_mode="workspace_write", workspace_dir=str(self.workspace),
            output_isolation=False,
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
        r = self.app.subagents.spawn(title="Failover test", prompt="hello", node_id="endpoint:" + ep1["id"], workspace_dir=str(self.workspace))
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
        a = self.app.subagents.spawn(title="Slot A", prompt="a", node_id="endpoint:" + ep1["id"], workspace_dir=str(self.workspace))
        b = self.app.subagents.spawn(title="Slot B", prompt="b", node_id="endpoint:" + ep1["id"], workspace_dir=str(self.workspace))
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
            "notify_on_complete": True, "default_permission_mode": "workspace_write",
        })
        r1 = self.app.subagents.spawn(title="Run 1", prompt="p1", workspace_dir=str(self.workspace))
        self.app.subagents.wait([r1["id"]], timeout_seconds=10)
        self.assertGreaterEqual(len(notices), 1)
        self.assertIn("Run 1", notices[-1][1])

        # Retry endpoint
        _, retried = self._api("/api/subagents/retry", {"id": r1["id"]})
        r2_id = retried["run"]["id"]
        self.app.subagents.wait([r2_id], timeout_seconds=10)

        # Spawn third -> auto-retention prunes oldest so only 2 remain
        r3 = self.app.subagents.spawn(title="Run 3", prompt="p3", workspace_dir=str(self.workspace))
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
        rg = self.app.subagents.spawn(title="Gem25", prompt="hi", node_id="endpoint:" + ep_gem["id"], output_isolation=False, workspace_dir=str(self.workspace))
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
        rc = self.app.subagents.spawn(title="Cancel race", prompt="slow", node_id="endpoint:" + ep_bak["id"], workspace_dir=str(self.workspace))
        time.sleep(0.08)
        self.app.subagents.cancel(rc["id"])
        final_c = self.app.subagents.wait([rc["id"]], timeout_seconds=10)[0]
        self.upstream.delay = 0.0
        self.assertEqual(final_c["status"], "cancelled")

        # Finished parent stays finished when wait(parent_run_id=...) is called
        child = self.app.subagents.spawn(title="Child", prompt="ok", node_id="endpoint:" + ep_bak["id"], parent_id=rg["id"], workspace_dir=str(self.workspace))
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
            self.app.subagents.spawn(title="Should fail", prompt="hi", node_id=codex_nid, workspace_dir=str(self.workspace))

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

    def test_output_isolation_default_contract_quarantine_and_mcp_firewall(self):
        self.assertTrue(self.app.subagents.get_settings()["output_isolation"])
        self.app.subagents.save_endpoint({
            "name": "IsoChat", "protocol": "openai", "api_mode": "chat",
            "base_url": self.upstream.origin, "model": "gpt-6.2-astra", "api_key": "sk-iso",
            "max_permission_mode": "workspace_write", "enabled": True,
        })

        structured_reply = (
            "<DERIVATION_LOG>\nSECRET_RAW_DERIVATION_LINE_12345\nDetailed proof steps.\n</DERIVATION_LOG>\n"
            "<DELIVERY_SUMMARY_JSON>\n"
            "{\n"
            '  "summary": "Completed audit ```python\\nprint(1)\\n``` cleanly.",\n'
            '  "assumption_changes": [{"id": "A1", "change": "Narrowed scope to core module"}],\n'
            '  "changed_files": ["./agent_switch\\\\subagents.py"],\n'
            '  "self_check": "Ran 12 unit tests, all passed.",\n'
            '  "open_risks": ["None observed"]\n'
            "}\n"
            "</DELIVERY_SUMMARY_JSON>"
        )
        self.upstream.chat_reply_queue.append(structured_reply)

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
        # Raw prose is stripped from MCP response
        self.assertNotIn("result", reply)
        self.assertNotIn("SECRET_RAW_DERIVATION_LINE_12345", json.dumps(reply, ensure_ascii=False))
        # Sanitized summary strips code blocks and normalizes paths
        ds = reply["delivery_summary"]
        self.assertIn("[code omitted]", ds["summary"])
        self.assertEqual(ds["assumption_changes"], ["A1: Narrowed scope to core module"])
        self.assertEqual(ds["changed_files"], ["agent_switch/subagents.py"])
        self.assertEqual(ds["self_check"], "Ran 12 unit tests, all passed.")

        # Prompt sent to upstream contained two-zone contract & baseline assumption
        sent_user = self.upstream.requests[-1]["body"]["messages"][-1]["content"]
        self.assertIn("<DELIVERY_SUMMARY_JSON>", sent_user)
        self.assertIn("Keep public API unchanged.", sent_user)
        self.assertIn("`agent_switch/`", sent_user)

        # Quarantine files written on disk
        q_info = reply["quarantine"]
        q_dir = Path(q_info["dir"])
        self.assertTrue((q_dir / "full_message.md").is_file())
        self.assertTrue((q_dir / "derivation.md").is_file())
        self.assertTrue((q_dir / "compiled_prompt.md").is_file())
        self.assertTrue((q_dir / "contract.json").is_file())
        self.assertIn("SECRET_RAW_DERIVATION_LINE_12345", (q_dir / "derivation.md").read_text(encoding="utf-8"))
        self.assertNotIn("<DELIVERY_SUMMARY_JSON>", (q_dir / "derivation.md").read_text(encoding="utf-8"))

        # subagent_status blocks raw by default, and returns raw only when allow_raw=True
        _, status_default = self._mcp("tools/call", {
            "name": "subagent_status",
            "arguments": {"run_id": reply["run_id"]},
        })
        status_obj = json.loads(status_default["result"]["content"][0]["text"])
        self.assertNotIn("result", status_obj)
        self.assertEqual(status_obj["format_status"], "sanitized_ok")

        _, status_raw = self._mcp("tools/call", {
            "name": "subagent_status",
            "arguments": {"run_id": reply["run_id"], "allow_raw": True},
        })
        status_raw_obj = json.loads(status_raw["result"]["content"][0]["text"])
        self.assertIn("SECRET_RAW_DERIVATION_LINE_12345", status_raw_obj["result"])

        # Deleting the run removes managed quarantine directory
        self.app.subagents.delete_run(reply["run_id"])
        self.assertFalse(q_dir.exists())

    def test_output_isolation_auto_format_repair_and_unstructured_fallback(self):
        self.app.subagents.save_endpoint({
            "name": "RepairNode", "protocol": "openai", "api_mode": "chat",
            "base_url": self.upstream.origin, "model": "gpt-6.2-astra", "api_key": "sk-rep",
            "max_permission_mode": "workspace_write", "enabled": True,
        })

        # Case A: First response omits tag -> 1-shot format-only repair succeeds with tools=[]
        self.upstream.chat_reply_queue.extend([
            "UNSTRUCTURED_PROSE_SECRET_A with long derivations.",
            '<DELIVERY_SUMMARY_JSON>{"summary":"Repaired summary ok.","assumption_changes":[],"changed_files":[],"self_check":"none","open_risks":[]}</DELIVERY_SUMMARY_JSON>',
        ])
        _, spawned_a = self._mcp("tools/call", {
            "name": "subagent_spawn",
            "arguments": {
                "title": "Repair OK",
                "prompt": "Analyze workspace",
                "permission_mode": "workspace_write",
                "workspace_dir": str(self.workspace),
                "wait": True,
            },
        })
        res_a = json.loads(spawned_a["result"]["content"][0]["text"])
        self.assertEqual(res_a["format_status"], "repaired_via_subagent")
        self.assertEqual(res_a["delivery_summary"]["summary"], "Repaired summary ok.")
        self.assertNotIn("result", res_a)
        self.assertNotIn("UNSTRUCTURED_PROSE_SECRET_A", json.dumps(res_a, ensure_ascii=False))
        # Verify the repair request had NO tools enabled
        repair_req = self.upstream.requests[-1]["body"]
        self.assertNotIn("tools", repair_req)

        # Case B: Both initial and repair omit tag -> quarantined_unstructured, raw prose NEVER leaked
        self.upstream.chat_reply_queue.extend([
            "UNSTRUCTURED_PROSE_SECRET_B raw dump.",
            "Still not valid JSON sorry.",
        ])
        _, spawned_b = self._mcp("tools/call", {
            "name": "subagent_spawn",
            "arguments": {"title": "Repair Fail", "prompt": "Say hi", "workspace_dir": str(self.workspace), "wait": True},
        })
        res_b = json.loads(spawned_b["result"]["content"][0]["text"])
        self.assertEqual(res_b["format_status"], "quarantined_unstructured")
        self.assertIsNone(res_b["delivery_summary"])
        self.assertIn("unstructured_notice", res_b)
        self.assertNotIn("result", res_b)
        self.assertNotIn("UNSTRUCTURED_PROSE_SECRET_B", json.dumps(res_b, ensure_ascii=False))
        self.assertIn("UNSTRUCTURED_PROSE_SECRET_B", Path(res_b["quarantine"]["full_message_path"]).read_text(encoding="utf-8"))

    def test_isolation_rejects_privileged_options_before_task_creation(self):
        manager = self.app.subagents
        ep = manager.save_endpoint({
            "name": "Restricted", "protocol": "openai", "api_mode": "chat",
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
        self.assertEqual(manager.list_runs()["runs"], [])
        self.assertFalse(external.exists())
        self.assertFalse(manager.quarantine_root.exists())
        self.assertEqual(self.upstream.requests, [])

    def test_retired_task_modes_and_missing_workspace_fail_before_audit(self):
        manager = self.app.subagents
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
        self.assertEqual(self.upstream.requests, [])

    def test_queued_run_stops_on_downgrade_without_dispatch_or_failover(self):
        manager = self.app.subagents
        ep = manager.save_endpoint({
            "name": "Queued", "api_mode": "chat", "base_url": self.upstream.origin,
            "model": "test", "api_key": "test", "max_permission_mode": "full_access",
        })["endpoint"]
        manager.save_endpoint({
            "name": "Backup", "api_mode": "chat", "base_url": self.upstream.origin,
            "model": "backup", "api_key": "backup", "max_permission_mode": "full_access",
        })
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
        self.assertEqual(self.upstream.requests, [])

    def test_historical_permissions_remain_readable_without_retry_escalation(self):
        manager = self.app.subagents
        manager.save_endpoint({
            "name": "History", "api_mode": "chat", "base_url": self.upstream.origin,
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

    def test_codex_node_defaults_and_existing_provider_transport_are_preserved(self):
        manager = self.app.subagents
        provider = self.app.save_provider({
            "client": "codex", "name": "Existing provider", "protocol": "openai",
            "base_url": self.upstream.origin, "model": "test", "api_key": "test",
        })["provider"]
        node_id = "provider:" + provider["id"]
        self.assertEqual(manager._find_node(node_id)["api_mode"], "codex_cli")
        rule = {"enabled": True, "max_permission_mode": "workspace_write"}
        self.store.update(lambda s: s["settings"].setdefault("subagent_pool", {}).__setitem__(node_id, rule))
        self.assertEqual(manager._find_node(node_id)["api_mode"], "responses")
        ep = manager.save_endpoint({"name": "New", "base_url": self.upstream.origin, "model": "test", "api_key": "test"})["endpoint"]
        standalone = manager._find_node("endpoint:" + ep["id"])
        self.assertEqual(standalone["api_mode"], "codex_cli")
        self.assertEqual(standalone["max_concurrency"], 1)
        manager.update_pool_node({"node_id": standalone["node_id"], "api_mode": "responses", "max_concurrency": 3})
        manager.save_endpoint({"id": ep["id"], "name": "Renamed"})
        saved = manager._find_node(standalone["node_id"])
        self.assertEqual(saved["api_mode"], "responses")
        self.assertEqual(saved["max_concurrency"], 3)
        self.assertEqual(self.upstream.requests, [])

    def test_verification_rechecks_node_permission_after_provider_returns(self):
        manager = self.app.subagents
        ep = manager.save_endpoint({
            "name": "Verify", "protocol": "openai", "api_mode": "chat",
            "base_url": self.upstream.origin, "model": "test", "api_key": "test",
            "enabled": True, "max_permission_mode": "full_access",
        })["endpoint"]
        node_id = "endpoint:" + ep["id"]
        run_on_node = manager._run_on_node

        def lower_permission_after_reply(*args, **kwargs):
            reply = run_on_node(*args, **kwargs)
            manager.update_pool_node({"node_id": node_id, "max_permission_mode": "workspace_write"})
            return reply

        with (patch.object(manager, "_run_on_node", side_effect=lower_permission_after_reply),
              patch("agent_switch.subagents.run_verification_gate") as verify):
            run = manager.spawn(title="Verify", prompt="test", node_id=node_id, permission_mode="full_access",
                                verification_commands=["test"], auto_repair_format=False)
            done = manager.wait([run["id"]], timeout_seconds=10)[0]
            self.assertEqual(done["status"], "failed")
            self.assertIn("权限", done["error_message"])
            verify.assert_not_called()

    def test_output_isolation_git_scope_audit_and_verification_gate(self):
        repo = self.root / "git_repo"
        repo.mkdir()
        (repo / "src").mkdir()
        (repo / "src" / "ok.py").write_text("VALUE = 1\n", encoding="utf-8")
        (repo / "preexisting.txt").write_text("before\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo), "init"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.com"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(repo), "add", "."], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True)
        # Dirty file BEFORE dispatch — must not be blamed on the subagent
        (repo / "preexisting.txt").write_text("dirty before dispatch\n", encoding="utf-8")

        self.app.subagents.save_endpoint({
            "name": "AuditBuilder", "protocol": "openai", "api_mode": "responses",
            "base_url": self.upstream.origin, "model": "gpt-6.2-sol", "api_key": "sk-audit",
            "max_permission_mode": "full_access", "enabled": True,
        })

        self.upstream.responses_reply_queue.extend([
            {
                "tool_calls": [
                    {"id": "c1", "name": "write_file", "arguments": {"path": "src/ok.py", "content": "VALUE = 2\n"}},
                    {"id": "c2", "name": "write_file", "arguments": {"path": "src/unclaimed.py", "content": "# extra\n"}},
                    {"id": "c3", "name": "write_file", "arguments": {"path": "outside/leak.txt", "content": "leak\n"}},
                ]
            },
            (
                "<DERIVATION_LOG>Applied edits.</DERIVATION_LOG>\n"
                '<DELIVERY_SUMMARY_JSON>{"summary":"Updated VALUE to 2.","assumption_changes":[],'
                '"changed_files":["src/ok.py"],"self_check":"edited ok.py","open_risks":[]}</DELIVERY_SUMMARY_JSON>'
            ),
        ])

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

        # Scope audit excludes untouched preexisting.txt, flags unclaimed & out-of-scope files
        sa = reply["scope_audit"]
        self.assertTrue(sa["git_available"])
        self.assertTrue(sa["baseline_captured_before_dispatch"])
        self.assertNotIn("preexisting.txt", sa["actual_changed_files"])
        self.assertEqual(sa["actual_changed_files"], ["outside/leak.txt", "src/ok.py", "src/unclaimed.py"])
        self.assertEqual(sa["unclaimed_changes"], ["outside/leak.txt", "src/unclaimed.py"])
        self.assertEqual(sa["out_of_scope_files"], ["outside/leak.txt"])

        # Verification report captures pass & fail while keeping raw command output quarantined
        vr = reply["verification_report"]
        self.assertTrue(vr["configured"])
        self.assertFalse(vr["all_passed"])
        self.assertEqual(len(vr["checks"]), 2)
        self.assertTrue(vr["checks"][0]["passed"])
        self.assertFalse(vr["checks"][1]["passed"])
        self.assertEqual(vr["checks"][1]["exit_code"], 2)
        self.assertNotIn("VERIFY_RUNTIME_STDOUT_999", json.dumps(reply, ensure_ascii=False))
        vlog = Path(vr["quarantined_log_path"])
        self.assertTrue(vlog.is_file())
        self.assertIn("VERIFY_RUNTIME_STDOUT_999", vlog.read_text(encoding="utf-8"))

        # retry_run preserves isolation contract fields
        self.upstream.responses_reply_queue.append(
            '<DELIVERY_SUMMARY_JSON>{"summary":"Retried.","assumption_changes":[],"changed_files":[],"self_check":"","open_risks":[]}</DELIVERY_SUMMARY_JSON>'
        )
        retried = self.app.subagents.retry_run(reply["run_id"])["run"]
        retried_done = self.app.subagents.wait([retried["id"]], timeout_seconds=10)[0]
        self.assertTrue(retried_done["output_isolation"])
        self.assertEqual(retried_done["isolation"]["allowed_paths"], ["src/"])
        self.assertEqual(retried_done["isolation"]["baseline_assumptions"], ["Do not touch outside/."])

        # Deleting a run with external custom quarantine_dir does NOT delete external user directory
        self.app.subagents.delete_run(reply["run_id"])
        self.assertTrue(vlog.is_file())


if __name__ == "__main__":
    unittest.main()
