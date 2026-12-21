from contextlib import closing
from copy import deepcopy
import http.client
import io
import json
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from agent_switch.claude_relay import chat_events, stream_messages
from agent_switch.proxy import Proxy, StreamMetadata, _sse_frames, gemini_tool_pricing
from agent_switch.telemetry import Telemetry


class ResponseMetadataTests(unittest.TestCase):
    def test_claude_stream_handles_fragmentation_parallel_calls_and_bad_termination(self):
        def frame(delta, reason=None):
            chunk = {"choices": [{"delta": delta, "finish_reason": reason}]}
            raw = json.dumps({"data": chunk}, ensure_ascii=False).encode()
            return b"data: " + raw + b"\r\n\r\n"

        start = frame({"content": "你好"}) + frame({"tool_calls": [
            {"index": i, "id": f"call_{i}", "function": {"name": "Read", "arguments": '{"path":'}}
            for i in (0, 1)]})
        finish = frame({"tool_calls": [
            {"index": i, "function": {"arguments": '"file%d"}' % i}} for i in (1, 0)]}, "tool_calls")
        for tail, expected in [(finish, "message_stop"), (b"", "error"), (frame({}, "tool_calls"), "error"),
                               (finish.replace(b'"tool_calls"}', b'"error"}'), "error"),
                               (b'data: {"error":{"message":"PRIVATE"}}\n\n', "error")]:
            with self.subTest(expected=expected):
                raw = b": heartbeat\r\n\r\n" + start + tail + b"data: [DONE]\n\n"
                chunks = (raw[i:i + 1] for i in range(len(raw)))
                observed = StreamMetadata("openai", True)
                output = stream_messages(chat_events(_sse_frames(chunks)), observed, "m")
                events = [json.loads(row.split(b"data: ")[1]) for row in output]
                self.assertEqual(events[2]["delta"]["text"], "你好")
                self.assertEqual(events[-1]["type"], expected)
                self.assertNotIn("PRIVATE", str(events) + str(observed.values))
                inputs = [json.loads(row["delta"]["partial_json"]) for row in events
                          if row.get("delta", {}).get("type") == "input_json_delta"]
                self.assertEqual(inputs, [{"path": "file0"}, {"path": "file1"}] if tail == finish else [])
                self.assertEqual(observed.failed or observed.incomplete, expected == "error")

    def test_anthropic_events_keep_input_cache_and_terminal_signal(self):
        observed = StreamMetadata("anthropic", True)
        for data in [
            {"type": "message_start", "message": {"id": "msg_test", "model": "claude-test",
                "usage": {"input_tokens": 8, "cache_read_input_tokens": 6, "cache_creation_input_tokens": 4}}},
            {"type": "content_block_delta", "delta": {"text": "PRIVATE"}},
            {"type": "message_delta", "usage": {"output_tokens": 9}},
            {"type": "message_stop"},
        ]:
            observed.feed(b"event: " + data["type"].encode() + b"\ndata: " + json.dumps(data).encode() + b"\n\n")
        observed.finish()
        self.assertTrue(observed.terminal)
        self.assertEqual(observed.values["input_tokens"], 18)
        self.assertEqual(observed.values["cached_input_tokens"], 6)
        self.assertEqual(observed.values["cache_write_tokens"], 4)
        self.assertEqual(observed.values["output_tokens"], 9)
        self.assertEqual(observed.values["response_model"], "claude-test")
        self.assertNotIn("PRIVATE", str(observed.values))

    def test_gemini_tool_input_separate_from_prompt_and_no_private_tool_metadata(self):
        observer = StreamMetadata("gemini", True)
        observer.observe({"usageMetadata": {"promptTokenCount": 27, "toolUsePromptTokenCount": 10309}})
        observer.observe({"usageMetadata": {"promptTokenCount": 27, "candidatesTokenCount": 45, "thoughtsTokenCount": 31}})
        self.assertEqual(observer.values["input_tokens"] + observer.values["output_tokens"], 10412)
        self.assertEqual(observer.values["tool_input_tokens"], 10309)
        self.assertEqual(gemini_tool_pricing([{"urlContext": {}}, {"file_search": {"secret": "fixture"}}]), "retrieval")
        self.assertEqual(gemini_tool_pricing([{"googleSearch": {}}]), "search")
        self.assertEqual(gemini_tool_pricing([{"googleSearch": {}}, {"fileSearch": {}}]), "unknown")
        self.assertEqual(gemini_tool_pricing([{"unknownTool": {}}]), "unknown")

    def test_effective_model_from_headers_precedes_body_and_terminal_alias(self):
        observer = StreamMetadata("openai", True)
        observer.observe_model_header({"OpenAI-Model": "http-served", "Authorization": "PRIVATE"})
        observer.observe({"type": "response.created", "response": {"model": "alias", "id": "r"}})
        self.assertEqual(observer.values["response_model"], "http-served")
        observer.observe({"type": "response.metadata", "headers": {"OPENAI-MODEL": ["stream-served"]}})
        observer.observe({"type": "response.done", "response": {"id": "r", "model": "alias",
                         "headers": {"openai-model":"final-served"}, "reasoning": {"effort": "high"}}})
        self.assertEqual(observer.values["response_model"], "final-served")
        self.assertEqual(observer.values["response_model_source"], "upstream_header")
        self.assertEqual(observer.values["response_effort_source"], "upstream_response")
        self.assertTrue(observer.terminal)
        self.assertNotIn("PRIVATE", json.dumps(observer.values))

    def test_compatibility_envelope_and_cache_fields(self):
        observer = StreamMetadata("openai", False)
        observer.observe({"data": {"id": "r", "model":"returned", "choices": [],
                         "usage": {"prompt_tokens": 20, "completion_tokens": 10,
                                   "cache_read_input_tokens": 0, "prompt_cache_hit_tokens": 7,
                                   "prompt_tokens_details":{"cached_tokens":0, "cache_write_tokens":3,
                                      "cache_write_tokens_details":{"ttl_30m_tokens":1, "ttl_12h_tokens":2}}}}})
        self.assertEqual(observer.values["response_model"], "returned")
        self.assertEqual(observer.values["cached_input_tokens"], 7)
        self.assertEqual(observer.values["cache_write_tokens"], 3)
        self.assertEqual(observer.values["cache_write_30m_tokens"], 1)
        self.assertEqual(observer.values["cache_write_12h_tokens"], 2)
        self.assertIsNone(observer.values.get("response_effort"))


class FakeStore:
    def __init__(self, upstream):
        self.lock = threading.RLock()
        self.providers = [dict(id="p", name="fake", client="codex", protocol="openai", base_url=upstream + "/v1", model="m",
                               prices={"input": 2.0, "cached_input": 0.5, "output": 8.0})]
        self.secrets = {"provider:p": {"api_key": "UPSTREAM-SECRET", "proxy_key": "LOCAL-SECRET"}}

    def read(self):
        return {"providers": self.providers}

    def get_secret(self, key):
        return self.secrets.get(key)


class ProxyTests(unittest.TestCase):
    def setUp(self):
        temporary_root = Path(__file__).resolve().parents[1] / ".test-tmp"
        temporary_root.mkdir(exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(dir=temporary_root)
        self.telemetry = Telemetry(Path(self.tmp.name))
        self.recorded = threading.Event()
        original_record = self.telemetry.record

        def notify_record(event):
            result = original_record(event)
            self.recorded.set()
            return result

        self.telemetry.record = notify_record
        self.seen = []
        self.mode = "json"
        self.catalog_status = 200
        self.catalog_content_type = "application/json"
        self.stream_release = threading.Event()
        self.stream_first = threading.Event()
        self.stream_finished = threading.Event()
        owner = self

        class Upstream(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                owner.seen.append((self.path, dict(self.headers), json.loads(body)))
                if owner.mode in ("delayed_gemini_headers", "delayed_gemini_body", "delayed_429", "fast_429"):
                    if owner.mode in ("delayed_gemini_headers", "delayed_429"):
                        owner.stream_first.set()
                        if not owner.stream_release.wait(8):
                            return
                    if owner.mode in ("delayed_429", "fast_429"):
                        raw = b'{"error":{"code":429,"message":"PRIVATE upstream account detail"}}'
                        self.send_response(429)
                        self.send_header("Content-Type", "application/json")
                    else:
                        raw = b'data: {"candidates":[{"content":{"parts":[{"text":"hello"}]},"finishReason":"STOP"}]}\n\n'
                        self.send_response(200)
                        self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    if owner.mode == "delayed_gemini_body":
                        self.wfile.flush()
                        owner.stream_first.set()
                        if not owner.stream_release.wait(8):
                            return
                    self.wfile.write(raw)
                    return
                if owner.mode in ("gemini_buffered", "gemini_empty", "empty_body", "upstream_html", "wrong_wire_format"):
                    replies = {
                        "gemini_buffered": ("application/json", json.dumps([
                            {"candidates": [{"content": {"parts": [{"text": "Hello"}]}}]},
                            {"candidates": [{"content": {"parts": [{"functionCall": {"name": "clock"}}]}, "finishReason": "STOP"}]}
                        ]).encode()),
                        "gemini_empty": ("text/event-stream", b": heartbeat\n\n"),
                        "empty_body": ("text/event-stream", b""),
                        "upstream_html": ("text/html", b"<html>PRIVATE WEB PAGE</html>"),
                        "wrong_wire_format": ("application/json", b'{"choices":[{"message":{"content":"private reply"}}]}'),
                    }
                    mime, raw = replies[owner.mode]
                    self.send_response(200)
                    self.send_header("Content-Type", mime)
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                    return
                if owner.mode == "redirect":
                    self.send_response(302)
                    self.send_header("Location", owner.upstream_url + "/stolen")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if owner.mode in ("chat_stream", "gemini_stream"):
                    if owner.mode == "chat_stream":
                        first = {"id": "chat1", "object": "chat.completion.chunk", "model": "gemini-4-carbon",
                                 "choices": [{"index": 0, "delta": {"role": "assistant", "tool_calls": [
                                     {"index": 0, "id": "call1", "type": "function",
                                      "function": {"name": "read_file", "arguments": '{"path":'}}]},
                                              "finish_reason": None}]}
                        terminal = {"id": "chat1", "object": "chat.completion.chunk", "model": "gemini-4-carbon",
                                    "choices": [{"index": 0, "delta": {"tool_calls": [
                                        {"index": 0, "function": {"arguments": '"main.py"}'}}]},
                                                 "finish_reason": "tool_calls"}]}
                        usage = {"id": "chat1", "object": "chat.completion.chunk", "model": "gemini-4-carbon",
                                 "choices": [], "usage": {"prompt_tokens": 100, "completion_tokens": 30,
                                     "prompt_tokens_details": {"cached_tokens": 25},
                                     "completion_tokens_details": {"reasoning_tokens": 10}}}
                        tail = [terminal, usage]
                    else:
                        first = {"responseId": "g2", "modelVersion": "gemini-4-carbon",
                                 "candidates": [{"content": {"role": "model", "parts": [{"text": "hello"}]}}]}
                        tail = [{"responseId": "g2", "modelVersion": "gemini-4-carbon",
                                 "candidates": [{"content": {"role": "model", "parts": [{"text": " world"}]},
                                                 "finishReason": "STOP"}],
                                 "usageMetadata": {"promptTokenCount": 100, "cachedContentTokenCount": 25,
                                                   "candidatesTokenCount": 20, "thoughtsTokenCount": 10}}]
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.wfile.write(b"data: " + json.dumps(first).encode() + b"\n\n")
                    self.wfile.flush()
                    owner.stream_first.set()
                    owner.stream_release.wait(3)
                    owner.stream_finished.set()
                    for chunk in tail:
                        self.wfile.write(b"data: " + json.dumps(chunk).encode() + b"\n\n")
                    if owner.mode == "chat_stream":
                        self.wfile.write(b"data: [DONE]\n\n")
                    self.wfile.flush()
                    self.close_connection = True
                    return
                if owner.mode == "chat_json":
                    data = {"id": "chat-id", "model": "actual", "choices": [{"finish_reason": "stop",
                            "message": {"role": "assistant", "content": "hello"}}],
                            "usage": {"prompt_tokens": 42, "completion_tokens": 6}}
                elif owner.mode == "gemini":
                    data = {"modelVersion": "gemini-upstream", "responseId": "g1", "candidates": [{"finishReason": "STOP"}],
                            "usageMetadata": {"promptTokenCount": 100, "cachedContentTokenCount": 25,
                                              "candidatesTokenCount": 20, "thoughtsTokenCount": 10}}
                else:
                    data = {"id": "r1", "model": "m", "status": "completed", "reasoning": {"effort": "high"},
                            "usage": {"input_tokens": 1000, "input_tokens_details": {"cached_tokens": 400},
                                      "output_tokens": 200, "output_tokens_details": {"reasoning_tokens": 150}}}
                    if owner.mode == "cache_write":
                        data["usage"]["cache_write_input_tokens"] = 200
                if owner.mode in ("stream", "error", "truncated"):
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    first = b'data: {"type":"response.created","response":{"id":"r1","model":"m"}}\n\n'
                    self.wfile.write(first)
                    self.wfile.flush()
                    owner.stream_first.set()
                    if owner.mode == "stream":
                        owner.stream_release.wait(3)
                        final = {"type": "response.completed", "response": data}
                    elif owner.mode == "error":
                        final = {"type": "error", "error": {"message": "private upstream content"}}
                    else:
                        self.close_connection = True
                        return
                    self.wfile.write(b"data: " + json.dumps(final).encode() + b"\n\n")
                    self.wfile.flush()
                    self.close_connection = True
                    return
                raw = json.dumps(data).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                owner.seen.append((self.path, dict(self.headers), None))
                if owner.store.providers[0]["protocol"] == "gemini":
                    catalog = {"models": [{"name": "models/gemini-4-carbon", "displayName": "Gemini Carbon"}]}
                else:
                    catalog = {"object": "list", "data": [{"id": "gemini-4-carbon", "object": "model"}]}
                raw = json.dumps(catalog).encode()
                self.send_response(owner.catalog_status)
                self.send_header("Content-Type", owner.catalog_content_type)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        self.upstream = ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
        self.upstream_url = f"http://127.0.0.1:{self.upstream.server_port}"
        self.store = FakeStore(self.upstream_url)
        self.route_id = "p"
        self.proxy = Proxy(self.store, self.telemetry, allow_local_upstream=True)

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def do_POST(self):
                owner.proxy.handle(self, owner.route_id, self.path)

            do_GET = do_POST

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.threads = [threading.Thread(target=s.serve_forever, daemon=True) for s in (self.upstream, self.server)]
        for thread in self.threads:
            thread.start()

    def tearDown(self):
        self.stream_release.set()
        for server in (self.server, self.upstream):
            server.shutdown()
            server.server_close()
        for thread in self.threads:
            thread.join(2)
        self.tmp.cleanup()

    def request(self, path="/v1/responses", payload=None, headers=None, method="POST"):
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        body = json.dumps(payload or {"model": "m", "reasoning": {"effort": "high"}, "input": "DO NOT LOG"})
        hdrs = {"Authorization": "Bearer LOCAL-SECRET", "Content-Type": "application/json",
                "Cookie": "GOOGLE-SESSION-SECRET", "X-Account-Id": "PRIVATE-ACCOUNT"}
        if headers:
            hdrs.update(headers)
        connection.request(method, path, body if method == "POST" else None, hdrs)
        return connection, connection.getresponse()

    def finish(self, connection, response):
        body = response.read()
        connection.close()
        # Record is committed by the handler before its thread closes the socket.
        return body

    def test_json_auth_boundary_and_accounting(self):
        connection, response = self.request(headers={"x-openai-subagent": "collab_spawn"})
        self.assertEqual(response.status, 200)
        data = json.loads(self.finish(connection, response))
        self.assertEqual(data["model"], "m")
        sent = {k.lower(): v for k, v in self.seen[0][1].items()}
        self.assertEqual(sent["authorization"], "Bearer UPSTREAM-SECRET")
        self.assertNotIn("cookie", sent)
        self.assertNotIn("x-account-id", sent)
        event = self.telemetry.list_events()[0]
        self.assertEqual(event["status"], "success")
        self.assertEqual(event["role"], "subagent")
        self.assertEqual(event["response_effort"], "high")
        self.assertAlmostEqual(event["estimate_usd"], .003)
        self.assertNotIn("DO NOT LOG", json.dumps(event))
        self.assertNotIn("SECRET", json.dumps(event))

    def test_anthropic_messages_and_counting_delegate_only_supported_auth_headers(self):
        for client, auth in (("claude", "api_key"), ("claude", "auth_token"), ("dsh", "api_key")):
            self.store.providers[0].update(client=client, protocol="anthropic", auth_type=auth,
                                           base_url=self.upstream_url + "/relay")
            for path in ("/v1/messages?beta=true", "/v1/messages/count_tokens"):
                headers = {"anthropic-version": "2023-06-01", "anthropic-beta": "some-feature",
                           "x-other-secret": "PRIVATE"}
                if auth == "api_key":
                    headers.update({"Authorization": "", "x-api-key": "LOCAL-SECRET"})
                connection, response = self.request(path, headers=headers)
                self.finish(connection, response)
                self.assertEqual(response.status, 200)
                endpoint, sent, _ = self.seen[-1]
                self.assertEqual(endpoint, "/relay" + path)
                sent = {k.lower(): v for k, v in sent.items()}
                self.assertEqual(sent["anthropic-version"], "2023-06-01")
                self.assertEqual(sent["anthropic-beta"], "some-feature")
                if auth == "api_key":
                    self.assertEqual(sent["x-api-key"], "UPSTREAM-SECRET")
                    self.assertNotIn("authorization", sent)
                else:
                    self.assertEqual(sent["authorization"], "Bearer UPSTREAM-SECRET")
                    self.assertNotIn("x-api-key", sent)
                self.assertNotIn("cookie", sent)
                self.assertNotIn("x-other-secret", sent)
                self.assertNotIn("LOCAL-SECRET", str(sent))
        self.assertEqual(len(self.telemetry.list_events()), 3)
        for path in ("/v1/messages?secret=abc", "/v1/responses", "/v1/chat/completions"):
            connection, response = self.request(path)
            self.finish(connection, response)
            self.assertIn(response.status, (400, 404))
        self.assertEqual(len(self.seen), 6)

    def test_claude_chat_maps_messages_models_and_bearer_without_leaking_local_headers(self):
        self.mode = "chat_json"
        self.store.providers[0].update(client="claude", model_aliases={"haiku": "small"},
                                       base_url=self.upstream_url + "/relay/v1")
        payload = {"model": "claude-haiku-4-5", "messages": [{"role": "user", "content": "DO NOT LOG"}],
                   "max_tokens": 150, "metadata": {"user_id": "PRIVATE"}}
        headers = {"Authorization": "", "x-api-key": "LOCAL-SECRET", "anthropic-beta": "PRIVATE",
                   "anthropic-version": "PRIVATE", "OpenAI-Beta": "PRIVATE"}
        conn, res = self.request("/v1/messages?beta=true", payload, headers)
        reply = json.loads(self.finish(conn, res))
        self.assertEqual(res.status, 200)
        self.assertEqual((reply["model"], reply["stop_reason"]), ("claude-haiku-4-5", "end_turn"))
        self.assertEqual(reply["content"], [{"type": "text", "text": "hello"}])
        self.assertEqual(reply["usage"]["input_tokens"], 42)
        path, sent, chat = self.seen[-1]
        self.assertEqual(path, "/relay/v1/chat/completions")
        self.assertEqual(sent["Authorization"], "Bearer UPSTREAM-SECRET")
        self.assertEqual(chat["model"], "small")
        self.assertEqual(chat["messages"], payload["messages"])
        self.assertNotIn("PRIVATE", str(sent) + str(chat))
        self.assertNotIn("LOCAL-SECRET", str(sent))
        event, = self.telemetry.list_events()
        self.assertEqual((event["status"], event["response_model"], event["forwarded_model"]),
                         ("success", "actual", "small"))
        self.assertNotIn("DO NOT LOG", str(event))
        conn, res = self.request("/v1/messages/count_tokens?beta=true", payload)
        self.assertGreater(json.loads(self.finish(conn, res))["input_tokens"], 0)
        self.assertEqual(len(self.seen), 1)
        conn, res = self.request("/v1/models?limit=1", method="GET")
        catalog = json.loads(self.finish(conn, res))
        self.assertEqual(self.seen[-1][0], "/relay/v1/models")
        self.assertEqual(catalog["data"][0]["type"], "model")
        self.assertEqual(catalog["last_id"], "gemini-4-carbon")
        self.assertEqual(len(self.telemetry.list_events()), 1)

    def test_claude_chat_stream_starts_live_and_includes_trailing_usage(self):
        self.mode = "chat_stream"
        self.store.providers[0].update(client="claude")
        payload = {"model": "m", "messages": [{"role": "user", "content": "read"}], "stream": True,
                   "tools": [{"name": "read_file", "input_schema": {"type": "object"}}]}
        conn, res = self.request("/v1/messages", payload)
        try:
            self.assertEqual(res.readline(), b"event: message_start\n")
            self.assertFalse(self.stream_finished.is_set())
        finally:
            self.stream_release.set()
        raw = self.finish(conn, res)
        self.assertNotIn(b"[DONE]", raw)
        events = [json.loads(row[6:]) for row in raw.splitlines() if row.startswith(b"data: ")]
        self.assertEqual([ev["type"] for ev in events], ["message_start", "content_block_start",
                         "content_block_delta", "content_block_stop", "message_delta", "message_stop"])
        self.assertEqual(events[1]["content_block"]["id"], "call1")
        self.assertEqual(json.loads(events[2]["delta"]["partial_json"]), {"path": "main.py"})
        self.assertEqual(events[-2]["delta"]["stop_reason"], "tool_use")
        self.assertEqual(events[-2]["usage"]["input_tokens"], 75)
        self.assertEqual(events[-2]["usage"]["cache_read_input_tokens"], 25)
        event, = self.telemetry.list_events()
        self.assertEqual((event["status"], event["input_tokens"], event["output_tokens"],
                          event["cached_input_tokens"], event["reasoning_tokens"]), ("success", 100, 30, 25, 10))
        self.assertNotIn("main.py", str(event))

    def test_claude_chat_scopes_routes_and_sanitizes_failures(self):
        self.store.providers[0].update(client="claude")
        for route in ("/v1/responses", "/v1/chat/completions", "/v1/messages?beta=false", "/v1/messages"):
            conn, res = self.request(route)
            self.finish(conn, res)
            self.assertIn(res.status, (400, 404))
        self.assertFalse(self.seen)
        payload = {"model": "m", "messages": [{"role": "user", "content": "hi"}], "stream": True}
        for self.mode, code in (("fast_429", 429), ("upstream_html", 502), ("redirect", 502)):
            conn, res = self.request("/v1/messages", payload)
            error = json.loads(self.finish(conn, res))
            self.assertEqual(res.status, code)
            self.assertEqual(error["type"], "error")
            self.assertNotIn("PRIVATE", str(error))
        self.mode = "chat_json"
        conn, res = self.request("/v1/messages", payload)
        self.assertEqual(res.getheader("Content-Type").split(";")[0], "text/event-stream")
        self.assertIn(b"event: message_stop", self.finish(conn, res))

    def test_dsh_openai_protocols_are_scoped_to_their_own_endpoint(self):
        for protocol, expected, denied in (("openai", "/v1/chat/completions", "/v1/responses"),
                                           ("responses", "/v1/responses", "/v1/chat/completions")):
            self.store.providers[0].update(client="dsh", protocol=protocol)
            connection, response = self.request(expected, {"model": "custom-model"})
            self.finish(connection, response)
            self.assertEqual(response.status, 200)
            self.assertEqual(self.seen[-1][0], expected)
            self.assertEqual(self.seen[-1][2]["model"], "custom-model")
            connection, response = self.request(denied)
            self.finish(connection, response)
            self.assertEqual(response.status, 404)

    def test_relay_allows_only_safe_media_types_and_adds_security_headers(self):
        for status, content_type, expected_type in (
            (200, "application/json; charset=utf-8", "application/json; charset=utf-8"),
            (200, "application/problem+json", "application/problem+json"),
            (200, "text/event-stream", "text/event-stream"),
            (200, "text/plain", "text/plain"),
            (200, "text/html; charset=utf-8", "application/octet-stream"),
            (200, "image/svg+xml", "application/octet-stream"),
            (400, "application/javascript", "application/octet-stream"),
            (400, "application/json; param=value, text/html", "application/octet-stream"),
        ):
            with self.subTest(status=status, content_type=content_type):
                self.catalog_status = status
                self.catalog_content_type = content_type
                connection, response = self.request("/v1/models", method="GET")
                body = self.finish(connection, response)
                self.assertEqual(response.status, status)
                self.assertEqual(response.getheader("Content-Type"), expected_type)
                self.assertEqual(response.getheader("X-Content-Type-Options"), "nosniff")
                self.assertEqual(response.getheader("Content-Security-Policy"), "default-src 'none'")
                self.assertEqual(json.loads(body)["object"], "list")

    def test_wrong_key_does_not_contact_upstream(self):
        # Exercise Windows' unread-request-data close behavior repeatedly.
        for _ in range(25):
            connection, response = self.request(headers={"Authorization": "Bearer REAL-GOOGLE-OAUTH"})
            self.assertEqual(response.status, 401)
            self.finish(connection, response)
        self.assertEqual(self.seen, [])

    def test_denied_slow_body_does_not_delay_error_indefinitely(self):
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=3)
        connection.putrequest("POST", "/v1/responses")
        connection.putheader("Authorization", "Bearer WRONG")
        connection.putheader("Content-Length", "20")
        started = time.monotonic()
        connection.endheaders()  # Deliberately omit the body declared above.
        response = connection.getresponse()
        self.assertEqual(response.status, 401)
        self.finish(connection, response)
        self.assertLess(time.monotonic() - started, 2)
        self.assertEqual(self.seen, [])

    def test_redirect_does_not_relay_credentials(self):
        self.mode = "redirect"
        connection, response = self.request()
        self.assertEqual(response.status, 502)
        self.finish(connection, response)
        self.assertEqual(len(self.seen), 1)
        self.assertTrue(self.recorded.wait(3), "proxy did not persist its redirect outcome")
        self.assertEqual(self.telemetry.list_events()[0]["error_code"], "upstream_redirect_blocked")

    def test_sse_is_delivered_before_upstream_finishes(self):
        self.mode = "stream"
        connection, response = self.request(payload={"model": "m", "stream": True})
        try:
            self.assertTrue(self.stream_first.wait(1))
            first = response.read1(4096)
            self.assertIn(b"response.created", first)
            self.assertFalse(self.stream_release.is_set())
        finally:
            self.stream_release.set()
        tail = self.finish(connection, response)
        self.assertIn(b"response.completed", tail)
        self.assertEqual(self.telemetry.list_events()[0]["status"], "success")

    def test_sse_error_is_not_success(self):
        self.mode = "error"
        connection, response = self.request()
        self.finish(connection, response)
        event = self.telemetry.list_events()[0]
        self.assertEqual(event["status"], "error")
        self.assertNotIn("private upstream content", json.dumps(event))

    def test_stream_without_terminal_event_is_incomplete(self):
        self.mode = "truncated"
        connection, response = self.request()
        self.finish(connection, response)
        self.assertEqual(self.telemetry.list_events()[0]["status"], "incomplete")

    def test_gemini_mapping_and_reasoning_usage(self):
        self.mode = "gemini"
        self.store.providers[0].update(client="antigravity", protocol="gemini", base_url=self.upstream_url, model="gemini-upstream")
        body = {"generationConfig": {"thinkingConfig": {"thinkingLevel": "HIGH", "thinkingBudget": 2000}}, "contents": []}
        connection, response = self.request("/v1beta/models/gemini-ui:streamGenerateContent?alt=sse", body)
        self.finish(connection, response)
        path, headers, sent = self.seen[0]
        lower = {k.lower(): v for k, v in headers.items()}
        self.assertEqual(path, "/v1beta/models/gemini-upstream:streamGenerateContent?alt=sse")
        self.assertEqual(lower["x-goog-api-key"], "UPSTREAM-SECRET")
        self.assertNotIn("authorization", lower)
        self.assertEqual(sent, body)
        # An HTTP error with Content-Length can be read before the handler records it.
        self.assertEqual(response.status, 502)
        self.assertTrue(self.recorded.wait(5))
        event = self.telemetry.list_events()[0]
        self.assertEqual(event["error_code"], "upstream_empty_gemini_output")
        self.assertEqual(event["request_model"], "gemini-ui")
        self.assertEqual(event["forwarded_model"], "gemini-upstream")
        self.assertEqual(event["requested_effort"], "HIGH")
        self.assertIsNone(event["response_effort"])
        self.assertEqual(event["output_tokens"], 30)
        self.assertEqual(event["reasoning_tokens"], 10)

    def test_desktop_chat_routes_stripped_model_ids_and_records_the_original_request(self):
        default = "gemini-4-neon-xhigh"
        extra = ["gemini-4-hydrogen-high", "gemini-4-hydrogen-xhigh", "gemini-4-neon-high",
                 "gemini-4-carbon-xhigh", "gemini-4-carbon"]
        self.store.providers[0].update(client="antigravity", model=default, extra_models=extra)
        for requested, effort, expected in (
            ("gemini-4-neon", None, default),
            ("gemini-4-hydrogen", None, "gemini-4-hydrogen-high"),
            ("gemini-4-hydrogen", "xhigh", "gemini-4-hydrogen-xhigh"),
            ("gemini-4-hydrogen-xhigh", "high", "gemini-4-hydrogen-xhigh"),
            ("gemini-4-carbon", "xhigh", "gemini-4-carbon"),
            ("client-private-alias", None, default),
        ):
            with self.subTest(requested=requested, effort=effort):
                body = {"model": requested, "messages": [{"role": "user", "content": "hi"}], "stream": False}
                if effort:
                    body["reasoning_effort"] = effort
                self.recorded.clear()
                conn, resp = self.request("/v1/chat/completions", body)
                self.finish(conn, resp)
                self.assertEqual(resp.status, 200)
                self.assertEqual(self.seen[-1][2], {**body, "model": expected})
                self.assertTrue(self.recorded.wait(2))
                event = next(item for item in self.telemetry.list_events()
                             if item["request_id"] == resp.getheader("X-Agent-Switch-Request-Id"))
                self.assertEqual((event["request_model"], event["forwarded_model"]), (requested, expected))

    def test_gemini_selected_extra_model_keeps_its_real_id_and_cli_alias_maps_to_default(self):
        self.mode = "gemini"
        self.store.providers[0].update(client="antigravity", protocol="gemini", base_url=self.upstream_url, model="gemini-a", extra_models=["gemini-b"])
        for requested, forwarded in (("gemini-a", "gemini-a"), ("gemini-b", "gemini-b"), ("cli-alias", "gemini-a")):
            conn, resp = self.request("/v1beta/models/" + requested + ":generateContent", {"contents": []})
            self.assertEqual(resp.status, 200)
            self.finish(conn, resp)
            self.assertEqual(self.seen[-1][0], "/v1beta/models/" + forwarded + ":generateContent")

    def test_anyrouter_normalizes_only_native_function_schema_limits_on_the_wire(self):
        literal = {"minLength": "1", "properties": {"x": {"maxItems": "12"}}}
        schema = {"type": "OBJECT", "minProperties": "0", "maxProperties": str(2**53 - 1),
                  "default": literal, "example": literal, "properties": {
                      "minLength": {"type": "ARRAY", "minItems": "1", "maxItems": "12", "items": {
                          "anyOf": [{"type": "STRING", "minLength": "1", "maxLength": str(2**53),
                                     "enum": ["001", "12"]}, {"type": "STRING", "maxLength": "80"}]}},
                      "precision": {"type": "INTEGER", "default": 2**53 + 1}}}
        declaration = {"name": "lookup", "parameters": schema, "response": {"type": "STRING", "maxLength": "6"}}
        standard = {"name": "alternate", "parametersJsonSchema": {"type": "object", "example": literal}}
        contents = [{"role": "model", "parts": [{"functionCall": {"name": "lookup", "args": literal}}]}]
        payload = {"tools": [{"functionDeclarations": [declaration, standard]}], "contents": contents,
                   "systemInstruction": {"parts": [{"text": "instruction"}]}, "generationConfig": {"maxOutputTokens": 65536}}
        expected = deepcopy(payload)
        converted = expected["tools"][0]["functionDeclarations"][0]["parameters"]
        converted.update(minProperties=0, maxProperties=2**53 - 1)
        array = converted["properties"]["minLength"]
        array.update(minItems=1, maxItems=12)
        variants = array["items"]["anyOf"]
        variants[0]["minLength"] = 1
        variants[1]["maxLength"] = 80

        with patch.object(self.proxy.opener, "open") as send:
            for host, protocol, body, normalized in (
                ("anyrouter.top", "gemini", payload, True),
                ("anyrouter.top.example", "gemini", payload, False),
                ("anyrouter.top", "openai", {"model": "demo", **payload}, False),
                ("anyrouter.top", "gemini", {"contents": contents}, False),
            ):
                with self.subTest(host=host, protocol=protocol, tools="tools" in body):
                    self.store.providers[0].update(client="antigravity", protocol=protocol, model="demo",
                                                   base_url="https://" + host)
                    if protocol == "gemini":
                        path = "/v1beta/models/demo:streamGenerateContent?alt=sse"
                        chunk = {"candidates": [{"content": {"parts": [{"text": "ok"}]}, "finishReason": "STOP"}]}
                    else:
                        path = "/v1/chat/completions"
                        chunk = {"choices": [{"delta": {"content": "ok"}, "finish_reason": "stop"}]}
                    reply = io.BytesIO(b"data: " + json.dumps(chunk).encode() + b"\n\n")
                    reply.status, reply.headers = 200, {"Content-Type": "text/event-stream"}
                    send.return_value = reply
                    conn, resp = self.request(path, body)
                    self.finish(conn, resp)
                    self.assertEqual(resp.status, 200)
                    outgoing = send.call_args.args[0]
                    self.assertEqual(outgoing.full_url, "https://" + host + path)
                    if normalized:
                        self.assertEqual(json.loads(outgoing.data), expected)
                    else:
                        self.assertEqual(outgoing.data, json.dumps(body).encode())

    @patch("agent_switch.proxy.GEMINI_HEADER_GRACE", 0.05)
    def test_gemini_sends_keepalive_before_delayed_headers_body_or_error(self):
        self.store.providers[0].update(client="antigravity", protocol="gemini", base_url=self.upstream_url)
        path = "/v1beta/models/m:streamGenerateContent?alt=sse"
        for mode in ("delayed_gemini_headers", "delayed_gemini_body", "delayed_429"):
            with self.subTest(mode=mode):
                self.mode = mode
                self.stream_first.clear()
                self.stream_release.clear()
                self.recorded.clear()
                self.seen.clear()
                try:
                    connection, response = self.request(path, {"contents": []})
                    with closing(connection), response:
                        self.assertTrue(self.stream_first.wait(2), "upstream did not reach its delay")
                        self.assertEqual(response.status, 200)
                        self.assertEqual(response.headers.get_content_type(), "text/event-stream")
                        self.assertEqual(response.readline(), b"\n")
                        self.assertEqual(response.readline(), b"\n")
                        self.stream_release.set()
                        body = response.read()
                finally:
                    self.stream_release.set()
                self.assertTrue(self.recorded.wait(2))
                self.assertEqual(len(self.seen), 1)
                events = [json.loads(line[5:]) for line in body.splitlines() if line.startswith(b"data:")]
                self.assertEqual(len(events), 1)
                if mode == "delayed_429":
                    self.assertEqual(events[0]["error"]["code"], 429)
                    self.assertNotIn(b"PRIVATE", body)
                    request_id = response.getheader("X-Agent-Switch-Request-Id")
                    event = next(item for item in self.telemetry.list_events() if item["request_id"] == request_id)
                    self.assertEqual((event["status"], event["http_status"]), ("error", 429))
                    self.assertNotIn("PRIVATE", json.dumps(event))
                else:
                    candidate = events[0]["candidates"][0]
                    self.assertEqual(candidate["content"]["parts"], [{"text": "hello"}])
                    self.assertEqual(candidate["finishReason"], "STOP")

    def test_gemini_fast_error_keeps_upstream_http_status(self):
        self.mode = "fast_429"
        self.store.providers[0].update(client="antigravity", protocol="gemini", base_url=self.upstream_url)
        connection, response = self.request("/v1beta/models/m:streamGenerateContent?alt=sse", {"contents": []})
        self.assertEqual(response.status, 429)
        self.assertEqual(response.headers.get_content_type(), "application/json")
        self.finish(connection, response)
        self.assertEqual(len(self.seen), 1)

    def test_desktop_gemini_stream_adapts_json_and_diagnoses_empty_or_invalid_replies(self):
        model = "gemini-4-neon"
        self.store.providers[0].update(client="antigravity", protocol="gemini", base_url=self.upstream_url, model=model)
        path = "/v1beta/models/" + model + ":streamGenerateContent?alt=sse"
        for mode in ("gemini_buffered", "gemini_empty", "empty_body", "upstream_html", "wrong_wire_format"):
            with self.subTest(mode=mode):
                self.mode = mode
                self.recorded.clear()
                conn, res = self.request(path, {"contents": []})
                raw = self.finish(conn, res)
                self.assertTrue(self.recorded.wait(2))
                event = self.telemetry.latest_model_proxy_event("p", model)
                if mode == "gemini_buffered":
                    self.assertEqual(res.status, 200)
                    self.assertIn("text/event-stream", res.getheader("Content-Type"))
                    chunks = [json.loads(line.removeprefix(b"data: ")) for line in raw.splitlines() if line]
                    self.assertEqual(chunks[0]["candidates"][0]["content"]["parts"][0]["text"], "Hello")
                    self.assertEqual(chunks[1]["candidates"][0]["content"]["parts"][0]["functionCall"], {"name": "clock"})
                    self.assertEqual(event["status"], "success")
                elif mode == "gemini_empty":
                    self.assertEqual(event["error_code"], "upstream_empty_gemini_output")
                    self.assertEqual(json.loads(raw.splitlines()[-2].removeprefix(b"data: "))["error"]["code"], 502)
                elif mode == "empty_body":
                    self.assertEqual(res.status, 502)
                    self.assertEqual(event["error_code"], "upstream_empty_gemini_output")
                else:
                    self.assertEqual(res.status, 502)
                    self.assertNotIn(b"private", raw.lower())
                    self.assertEqual(event["http_status"], 200)
                    self.assertEqual(event["error_code"], "upstream_non_gemini_response")
        self.assertIsNone(self.telemetry.latest_model_proxy_event("other", model))
        self.assertIsNone(self.telemetry.latest_model_proxy_event("p", "other"))

    def test_gateway_openai_chat_stream_keeps_tool_calls_and_terminal_usage(self):
        self.mode = "chat_stream"
        self.store.providers[0].update(client="antigravity", model="gemini-4-carbon")
        payload = {"model": "gemini-4-carbon", "stream": True, "stream_options": {"include_usage": True},
                   "messages": [{"role": "user", "content": "DO NOT LOG"}], "reasoning_effort": "high",
                   "tools": [{"type": "function", "function": {"name": "read_file",
                       "parameters": {"type": "object", "properties": {"path": {"type": "string"}}}}}]}
        for base_suffix in ("", "/v1"):
            with self.subTest(base_suffix=base_suffix):
                self.seen.clear()
                self.recorded.clear()
                self.stream_first.clear()
                self.stream_finished.clear()
                self.stream_release.clear()
                self.store.providers[0]["base_url"] = self.upstream_url + base_suffix
                connection, response = self.request("/v1/chat/completions", payload)
                self.assertEqual(response.status, 200)
                request_id = response.getheader("X-Agent-Switch-Request-Id")
                try:
                    self.assertTrue(self.stream_first.wait(1))
                    first = response.readline()
                    self.assertIn(b'"tool_calls"', first)
                    self.assertFalse(self.stream_release.is_set())
                    self.assertFalse(self.stream_finished.is_set())
                finally:
                    self.stream_release.set()
                raw = first + self.finish(connection, response)
                self.assertIn(b"data: [DONE]", raw)
                chunks = [json.loads(line[6:]) for line in raw.splitlines()
                          if line.startswith(b"data: ") and line != b"data: [DONE]"]
                arguments = "".join(call.get("function", {}).get("arguments", "")
                                    for chunk in chunks for choice in chunk["choices"]
                                    for call in choice.get("delta", {}).get("tool_calls", []))
                self.assertEqual(json.loads(arguments), {"path": "main.py"})
                path, headers, sent = self.seen[0]
                self.assertEqual(path, "/v1/chat/completions")
                self.assertEqual({k.lower(): v for k, v in headers.items()}["authorization"],
                                 "Bearer UPSTREAM-SECRET")
                self.assertEqual(sent, payload)
                self.assertTrue(self.recorded.wait(3))
                event = next(e for e in self.telemetry.list_events() if e["request_id"] == request_id)
                self.assertEqual(event["status"], "success")
                self.assertEqual(event["request_model"], "gemini-4-carbon")
                self.assertEqual(event["response_model"], "gemini-4-carbon")
                self.assertEqual(event["requested_effort"], "high")
                self.assertEqual((event["input_tokens"], event["cached_input_tokens"],
                                  event["output_tokens"], event["reasoning_tokens"]), (100, 25, 30, 10))
                self.assertNotIn("DO NOT LOG", json.dumps(event))
                self.assertNotIn("SECRET", json.dumps(event))

    def test_gateway_genai_bearer_stream_preserves_body_and_usage(self):
        self.mode = "gemini_stream"
        self.store.providers[0].update(client="antigravity", protocol="gemini", model="gemini-4-carbon")
        payload = {"contents": [{"role": "user", "parts": [{"text": "DO NOT LOG"}]}],
                   "generationConfig": {"thinkingConfig": {"thinkingLevel": "HIGH", "thinkingBudget": 2000}},
                   "tools": [{"functionDeclarations": [{"name": "read_file",
                       "parameters": {"type": "OBJECT", "properties": {"path": {"type": "STRING"}}}}]}]}
        for base_suffix in ("", "/v1", "/v1beta"):
            with self.subTest(base_suffix=base_suffix):
                self.seen.clear()
                self.recorded.clear()
                self.stream_first.clear()
                self.stream_finished.clear()
                self.stream_release.clear()
                self.store.providers[0]["base_url"] = self.upstream_url + base_suffix
                connection, response = self.request("/v1beta/models/gemini-ui:streamGenerateContent?alt=sse", payload)
                self.assertEqual(response.status, 200)
                request_id = response.getheader("X-Agent-Switch-Request-Id")
                try:
                    self.assertTrue(self.stream_first.wait(1))
                    first = response.readline()
                    self.assertIn(b'"hello"', first)
                    self.assertFalse(self.stream_release.is_set())
                    self.assertFalse(self.stream_finished.is_set())
                finally:
                    self.stream_release.set()
                raw = first + self.finish(connection, response)
                chunks = [json.loads(line[6:]) for line in raw.splitlines() if line.startswith(b"data: ")]
                self.assertEqual("".join(part.get("text", "") for chunk in chunks
                                         for candidate in chunk["candidates"]
                                         for part in candidate["content"]["parts"]), "hello world")
                path, headers, sent = self.seen[0]
                lower = {k.lower(): v for k, v in headers.items()}
                self.assertEqual(path, "/v1beta/models/gemini-4-carbon:streamGenerateContent?alt=sse")
                self.assertEqual(lower["x-goog-api-key"], "UPSTREAM-SECRET")
                self.assertNotIn("authorization", lower)
                self.assertEqual(sent, payload)
                self.assertTrue(self.recorded.wait(3))
                event = next(e for e in self.telemetry.list_events() if e["request_id"] == request_id)
                self.assertEqual(event["status"], "success")
                self.assertEqual(event["request_model"], "gemini-ui")
                self.assertEqual(event["forwarded_model"], "gemini-4-carbon")
                self.assertEqual(event["response_model"], "gemini-4-carbon")
                self.assertEqual(event["thinking_budget"], 2000)
                self.assertEqual((event["input_tokens"], event["cached_input_tokens"],
                                  event["output_tokens"], event["reasoning_tokens"]), (100, 25, 30, 10))
                self.assertNotIn("DO NOT LOG", json.dumps(event))
                self.assertNotIn("SECRET", json.dumps(event))

    def test_gateway_model_catalogs_use_bearer_auth_without_inference_records(self):
        routes = [("openai", "", "/v1/models"), ("openai", "/v1", "/v1/models"),
                  ("gemini", "", "/v1beta/models"), ("gemini", "/v1beta", "/v1beta/models"),
                  ("gemini", "/v1", "/v1/models")]
        for protocol, base_suffix, path in routes:
            with self.subTest(protocol=protocol, base_suffix=base_suffix, path=path):
                self.seen.clear()
                self.store.providers[0].update(client="antigravity", protocol=protocol, base_url=self.upstream_url + base_suffix)
                connection, response = self.request(path, method="GET")
                self.assertEqual(response.status, 200)
                catalog = json.loads(self.finish(connection, response))
                upstream_path, headers, sent = self.seen[0]
                lower = {k.lower(): v for k, v in headers.items()}
                self.assertEqual(upstream_path, path)
                self.assertIsNone(sent)
                if protocol == "openai":
                    self.assertEqual(catalog["data"][0]["id"], "gemini-4-carbon")
                    self.assertEqual(lower["authorization"], "Bearer UPSTREAM-SECRET")
                    self.assertNotIn("x-goog-api-key", lower)
                else:
                    self.assertEqual(catalog["models"][0]["name"], "models/gemini-4-carbon")
                    self.assertEqual(lower["x-goog-api-key"], "UPSTREAM-SECRET")
                    self.assertNotIn("authorization", lower)
        self.assertEqual(self.telemetry.list_events(), [])

    def test_reported_cache_write_keeps_cost_unknown_without_write_rate(self):
        self.mode = "cache_write"
        connection, response = self.request()
        self.finish(connection, response)
        event = self.telemetry.list_events()[0]
        self.assertEqual(event["cache_write_tokens"], 200)
        self.assertIsNone(event["estimate_usd"])

    def test_path_traversal_rejected(self):
        connection, response = self.request("/v1/../steal")
        self.assertEqual(response.status, 404)
        self.finish(connection, response)
        self.assertFalse(self.seen)

    def test_foreign_client_endpoints_are_rejected_before_forwarding(self):
        for client, protocol, path, method in (
                ("codex", "openai", "/v1/chat/completions", "POST"),
                ("codex", "openai", "/v1beta/models", "GET"),
                ("codex", "gemini", "/v1beta/models/demo:generateContent", "POST"),
                ("antigravity", "openai", "/v1/responses", "POST"),
                ("antigravity", "openai", "/v1/responses/compact", "POST"),
                ("antigravity", "gemini", "/v1/responses", "POST"),
                (None, "openai", "/v1/models", "GET")):
            with self.subTest(client=client, protocol=protocol, path=path):
                self.store.providers[0].update(client=client, protocol=protocol)
                conn, res = self.request(path, method=method)
                self.assertEqual(res.status, 404)
                self.finish(conn, res)
        self.assertEqual(self.seen, [])

    def test_old_shared_gateway_uses_only_legacy_key_for_the_chat_endpoint(self):
        old_id, clone_id = "a" * 32, "b" * 32
        original = self.store.providers[0]
        original["id"] = old_id
        self.store.secrets["provider:" + old_id] = self.store.secrets.pop("provider:p")
        clone = {**original, "id": clone_id, "client": "antigravity", "legacy_proxy_id": old_id}
        self.store.providers.append(clone)
        self.store.secrets["provider:" + clone_id] = {
            "proxy_key": "NEW-LOCAL", "legacy_proxy_key": "LOCAL-SECRET", "api_key": "CLONE-UPSTREAM"}

        def call(pid, path, key, expected_code, upstream_key=None):
            self.route_id = pid
            before = len(self.seen)
            conn, response = self.request(path, method="GET" if path.endswith("/models") else "POST",
                                          headers={"Authorization": "Bearer " + key})
            self.assertEqual(response.status, expected_code)
            self.finish(conn, response)
            if upstream_key:
                self.assertEqual(self.seen[-1][1]["Authorization"], "Bearer " + upstream_key)
            else:
                self.assertEqual(len(self.seen), before)

        chat = "/v1/chat/completions"
        call(old_id, chat, "LOCAL-SECRET", 200, "CLONE-UPSTREAM")
        call(old_id, "/v1/responses", "LOCAL-SECRET", 200, "UPSTREAM-SECRET")
        call(old_id, "/v1/models", "LOCAL-SECRET", 200, "UPSTREAM-SECRET")
        call(old_id, chat, "NEW-LOCAL", 401)
        call(clone_id, chat, "LOCAL-SECRET", 401)
        call(clone_id, chat, "NEW-LOCAL", 200, "CLONE-UPSTREAM")
        call(clone_id, "/v1/responses", "NEW-LOCAL", 404)
        self.store.providers.remove(original)
        call(old_id, chat, "LOCAL-SECRET", 200, "CLONE-UPSTREAM")
        clone["legacy_proxy_retired"] = True
        call(old_id, chat, "LOCAL-SECRET", 404)
        call(clone_id, chat, "NEW-LOCAL", 200, "CLONE-UPSTREAM")
        clone.pop("legacy_proxy_retired")
        self.store.secrets["provider:" + clone_id].pop("legacy_proxy_key")
        call(old_id, chat, "LOCAL-SECRET", 404)


if __name__ == "__main__":
    unittest.main()
