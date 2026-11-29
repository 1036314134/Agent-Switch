"""Exercise Gemini tool-stream recovery through the local HTTP proxy."""
import io
import json
import threading
import unittest
import urllib.error
from contextlib import closing
from unittest.mock import patch


STREAM_PATH = "/v1beta/models/desktop-alias:streamGenerateContent?alt=sse"
UPSTREAM_MODEL = "https://anyrouter.top/v1beta/models/gemini-test"
CONTENTS = [{"role": "user", "parts": [{"text": "Read the synthetic fixture."}]}]
FUNCTIONS = [{"functionDeclarations": [{"name": "read_fixture", "parameters": {
    "type": "OBJECT", "properties": {"name": {"type": "STRING", "minLength": "1"}},
}}]}]
FAILED_THOUGHT = {"thought": True, "text": "discarded-attempt", "thoughtSignature": "Zmlyc3Q="}
TOOL = {"functionCall": {"name": "read_fixture", "args": {"name": "test.txt"}},
        "thoughtSignature": "c2Vjb25k"}


def candidate(parts, finish=None):
    value = {"content": {"role": "model", "parts": parts}}
    if finish:
        value["finishReason"] = finish
    return {"candidates": [value]}


def frame(obj):
    return b"data: " + json.dumps(obj).encode() + b"\n\n"


def upstream(body, mime="text/event-stream"):
    response = io.BytesIO(body)
    response.status = 200
    response.headers = {"Content-Type": mime}
    return response


def data_events(raw):
    return [json.loads(line[5:]) for line in raw.splitlines() if line.startswith(b"data:")]


class AnyRouterRecoveryTests(unittest.TestCase):
    def setUp(self):
        if __package__:
            from .test_proxy import ProxyTests
        else:
            from test_proxy import ProxyTests
        self.http = ProxyTests()
        self.http.setUp()
        self.addCleanup(self.http.tearDown)
        self.provider = self.http.store.providers[0]
        self.provider.update(client="antigravity", protocol="gemini", model="gemini-test",
                             base_url="https://anyrouter.top")
        self.payload = {"contents": CONTENTS, "tools": FUNCTIONS,
                        "generationConfig": {"maxOutputTokens": 65536}}
        opener = patch.object(self.http.proxy.opener, "open")
        self.send = opener.start()
        self.addCleanup(opener.stop)

    def post(self, payload=None):
        conn, response = self.http.request(STREAM_PATH, self.payload if payload is None else payload)
        with closing(conn), response:
            return response.status, response.read()

    def test_first_visible_frame_arrives_before_upstream_finishes(self):
        first = candidate([{"text": "first"}])
        last = candidate([], "STOP")
        first_sent, release, tail_sent = threading.Event(), threading.Event(), threading.Event()
        response = upstream(frame(last))

        def read_chunk(size):
            if not first_sent.is_set():
                first_sent.set()
                return frame(first)
            release.wait(3)
            tail_sent.set()
            return response.read(size)

        response.read1 = read_chunk
        self.send.return_value = response
        try:
            conn, incoming = self.http.request(STREAM_PATH, self.payload)
            with closing(conn), incoming:
                self.assertEqual(incoming.status, 200)
                self.assertEqual(data_events(incoming.readline()), [first])
                self.assertFalse(tail_sent.is_set())
                release.set()
                self.assertEqual(data_events(incoming.read()), [last])
        finally:
            release.set()
        self.send.assert_called_once()

    def test_empty_stop_or_eof_recovers_with_same_request_and_model(self):
        usage = {"usageMetadata": {"promptTokenCount": 12}}
        thought = candidate([FAILED_THOUGHT])
        for lead, final_part in (
            (frame(thought) + frame(candidate([], "STOP")), {"text": "recovered", "thoughtSignature": "dGV4dA=="}),
            (frame(thought), TOOL),
            (frame(usage), TOOL),
        ):
            with self.subTest(final_part=final_part):
                self.send.reset_mock()
                replacement = {**candidate([final_part], "STOP"), "modelVersion": "gemini-test",
                               "usageMetadata": {"promptTokenCount": 12, "candidatesTokenCount": 5}}
                self.send.side_effect = [upstream(lead), upstream(json.dumps(replacement).encode(), "application/json")]
                status, raw = self.post()
                self.assertEqual(status, 200)
                self.assertEqual(data_events(raw), [replacement])
                self.assertNotIn(FAILED_THOUGHT["text"].encode(), raw)
                self.assertNotIn(FAILED_THOUGHT["thoughtSignature"].encode(), raw)
                initial, retry = [entry.args[0] for entry in self.send.call_args_list]
                self.assertEqual(initial.full_url, UPSTREAM_MODEL + ":streamGenerateContent?alt=sse")
                self.assertEqual(retry.full_url, UPSTREAM_MODEL + ":generateContent")
                self.assertEqual(initial.get_method(), retry.get_method())
                self.assertEqual(initial.data, retry.data)
                self.assertEqual(json.loads(retry.data)["contents"], CONTENTS)
                for request in (initial, retry):
                    headers = {k.lower(): v for k, v in request.header_items()}
                    self.assertEqual(headers.get("x-goog-api-key"), "UPSTREAM-SECRET")
                    self.assertNotIn("cookie", headers)
                    self.assertNotIn("authorization", headers)

    def test_empty_retry_ends_with_an_error_without_a_third_request(self):
        stop = candidate([], "STOP")
        self.send.side_effect = [upstream(frame(stop)), upstream(json.dumps(stop).encode(), "application/json")]
        status, raw = self.post()
        self.assertTrue(status >= 400 or any("error" in item for item in data_events(raw)))
        self.assertEqual(self.send.call_count, 2)

    @patch("agent_switch.proxy.GEMINI_HEADER_GRACE", 5)
    def test_fast_recovery_errors_use_http_status_and_gemini_json(self):
        for status, rpc_status in ((401, "UNAUTHENTICATED"), (429, "RESOURCE_EXHAUSTED"), (503, "UNAVAILABLE")):
            with self.subTest(status=status):
                self.send.reset_mock()
                self.http.recorded.clear()
                self.send.side_effect = [
                    upstream(frame(candidate([], "STOP"))),
                    urllib.error.HTTPError(UPSTREAM_MODEL, status, "private upstream detail", {}, io.BytesIO()),
                ]
                conn, res = self.http.request(STREAM_PATH, self.payload)
                with closing(conn), res:
                    self.assertEqual(res.status, status)
                    self.assertEqual(res.headers.get_content_type(), "application/json")
                    body = json.load(res)
                self.assertEqual(body["error"]["code"], status)
                self.assertEqual(body["error"]["status"], rpc_status)
                self.assertNotIn("private", body["error"]["message"])
                self.assertEqual(self.send.call_count, 2)
                self.assertTrue(self.http.recorded.wait(2))
                event = self.http.telemetry.list_events()[0]
                self.assertEqual((event["status"], event["http_status"]), ("error", status))
                self.assertEqual(event["recovery_reason"], "upstream_empty_gemini_output")

    @patch("agent_switch.proxy.GEMINI_HEADER_GRACE", 0.03)
    def test_late_recovery_error_keeps_one_sse_error_and_failure_status(self):
        release = threading.Event()

        def open_upstream(request, **kwargs):
            if request.full_url.endswith("?alt=sse"):
                return upstream(frame(candidate([], "STOP")))
            if not release.wait(3):
                raise AssertionError("client did not receive heartbeat headers")
            raise urllib.error.HTTPError(UPSTREAM_MODEL, 503, "private upstream detail", {}, io.BytesIO())

        self.send.side_effect = open_upstream
        try:
            conn, res = self.http.request(STREAM_PATH, self.payload)
            with closing(conn), res:
                self.assertEqual(res.status, 200)
                self.assertEqual(res.headers.get_content_type(), "text/event-stream")
                release.set()
                events = data_events(res.read())
        finally:
            release.set()
        self.assertEqual(len(events), 1)
        error = events[0]["error"]
        self.assertEqual((error["code"], error["status"]), (503, "UNAVAILABLE"))
        self.assertNotIn("private", error["message"])
        self.assertEqual(self.send.call_count, 2)
        self.assertTrue(self.http.recorded.wait(2))
        event = self.http.telemetry.list_events()[0]
        self.assertEqual((event["status"], event["http_status"]), ("error", 503))
        self.assertEqual(event["recovery_reason"], "upstream_empty_gemini_output")

    def test_eof_after_text_or_a_tool_never_replays_it(self):
        for part in ({"text": "already visible"}, TOOL):
            with self.subTest(part=part):
                first = candidate([part])
                self.send.reset_mock()
                self.send.side_effect = [upstream(frame(first))]
                status, raw = self.post()
                self.assertEqual(status, 200)
                events = data_events(raw)
                self.assertEqual(events[0], first)
                self.assertIn("error", events[-1])
                self.send.assert_called_once()

    def test_provider_blocks_limits_and_explicit_errors_are_not_retried(self):
        for value in ({"promptFeedback": {"blockReason": "SAFETY"}}, candidate([], "SAFETY"),
                      candidate([], "MAX_TOKENS"), candidate([], "MALFORMED_FUNCTION_CALL"),
                      {"error": {"code": 429, "status": "RESOURCE_EXHAUSTED"}}):
            with self.subTest(value=value):
                self.send.reset_mock()
                self.send.side_effect = [upstream(frame(value))]
                _, raw = self.post()
                self.assertEqual(data_events(raw), [value])
                self.send.assert_called_once()

    def test_other_origins_and_queries_without_custom_functions_do_not_retry(self):
        for host, tools in (("anyrouter.top.example", FUNCTIONS), ("anyrouter.top", []),
                            ("anyrouter.top", [{"googleSearch": {}}]),
                            ("anyrouter.top", [{"functionDeclarations": []}])):
            with self.subTest(host=host, tools=tools):
                self.send.reset_mock()
                self.send.side_effect = [upstream(frame(candidate([], "STOP")))]
                self.provider["base_url"] = "https://" + host
                status, raw = self.post({"contents": CONTENTS, "tools": tools})
                self.assertTrue(status >= 400 or any("error" in item for item in data_events(raw)))
                self.send.assert_called_once()
