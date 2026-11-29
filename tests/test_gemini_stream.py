import http.client
import json
import unittest
from unittest.mock import patch

from agent_switch.proxy import StreamMetadata, gemini_stream_chunks


def event(obj, newline=b"\n"):
    return b"data: " + json.dumps(obj).encode("ascii") + newline * 2


def candidate(parts=(), reason=None):
    item = {"content": {"role": "model", "parts": list(parts)}}
    if reason:
        item["finishReason"] = reason
    return {"candidates": [item]}


def collect(chunks):
    metadata = StreamMetadata("gemini", True)
    return list(gemini_stream_chunks(chunks, metadata)), metadata


def interrupt_after(*chunks):
    yield from chunks
    raise http.client.IncompleteRead(b"")


class GeminiStreamTests(unittest.TestCase):
    def assert_error(self, frame):
        failure = json.loads(frame.strip().removeprefix(b"data: "))
        self.assertEqual(failure["error"]["code"], 502)
        self.assertNotIn("candidates", failure)

    def test_text_and_tool_calls_with_signatures_survive_each_byte_split(self):
        for newline in (b"\n", b"\r\n", b"\r"):
            with self.subTest(newline=newline):
                thought = event(candidate([{"text": "thinking", "thought": True, "thoughtSignature": "a"}]), newline)
                tool = event(candidate([{"functionCall": {"name": "clock", "args": {}}, "thoughtSignature": "b"}]), newline)
                stop = event(candidate(reason="STOP"), newline)
                data = thought + tool + stop
                frames, meta = collect(data[i:i+1] for i in range(len(data)))
                self.assertEqual(frames, [thought, tool, stop])
                self.assertTrue(meta.terminal and meta.gemini_output)
                self.assertFalse(meta.gemini_stream_error or meta.failed or meta.incomplete)

    def test_no_output_stop_is_replaced_before_it_reaches_the_client(self):
        thought = event(candidate([{"thought": True, "text": "internal"}]))
        stop = event(candidate(reason="STOP"))
        for prior in (b"", thought):
            with self.subTest(prior=prior):
                frames, meta = collect([prior + stop])
                self.assertEqual(b"".join(frames[:-1]), prior)
                self.assert_error(frames[-1])
                self.assertNotIn(b'"STOP"', b"".join(frames))
                self.assertEqual(meta.values["error_code"], "upstream_empty_gemini_output")

    def test_comment_only_heartbeat_is_normalized_and_does_not_count_as_output(self):
        comment = b": keepalive\r\n: next\r\n\r\n"
        tool = event(candidate([{"functionCall": {"name": "clock"}, "thoughtSignature": "abc"}], "STOP"))
        frames, meta = collect([comment + tool])
        self.assertEqual(frames, [b"\n\n", tool])
        self.assertTrue(meta.gemini_output and meta.terminal)
        frames, meta = collect([comment])
        self.assertEqual(frames[0], b"\n\n")
        self.assert_error(frames[1])
        self.assertFalse(meta.gemini_output)

    def test_complete_tool_and_stop_at_eof_without_a_blank_line(self):
        tool = event(candidate([{"functionCall": {"name": "clock"}, "thoughtSignature": "abc"}], "STOP"))
        line = tool.rstrip(b"\n")
        for suffix in (b"", b"\n", b"\r\n"):
            with self.subTest(suffix=suffix):
                frames, meta = collect([line[:19], line[19:] + suffix])
                self.assertEqual(frames, [tool])
                self.assertTrue(meta.terminal and meta.gemini_output)
                self.assertFalse(meta.incomplete or meta.failed)

    def test_truncated_first_json_object_at_eof_does_not_become_a_data_event(self):
        for suffix in (b"", b"\n"):
            with self.subTest(suffix=suffix):
                frames, meta = collect([b'data: {"candidates":[{"content":' + suffix])
                self.assertEqual(len(frames), 1)
                self.assert_error(frames[0])
                self.assertTrue(meta.incomplete)
                self.assertEqual(meta.values["error_code"], "upstream_incomplete")

    def test_continuation_is_forwarded_as_an_incomplete_response(self):
        upstream = event(candidate([{"text": "partial"}], "CONTINUATION"))
        frames, meta = collect([upstream])
        self.assertEqual(frames, [upstream])
        self.assertTrue(meta.terminal and meta.incomplete)
        self.assertFalse(meta.failed or meta.gemini_stream_error)
        self.assertEqual(meta.values["error_code"], "upstream_continuation")

    def test_real_upstream_limits_errors_and_prompt_blocks_are_preserved(self):
        cases = [
            (candidate(reason="MAX_TOKENS"), "upstream_output_limit"),
            (candidate(reason="MALFORMED_FUNCTION_CALL"), "upstream_malformed_function_call"),
            (candidate(reason="SAFETY"), "upstream_generation_stopped"),
            ({"promptFeedback": {"blockReason": "SAFETY"}}, "upstream_prompt_blocked"),
            ({"error": {"code": 429, "status": "RESOURCE_EXHAUSTED"}}, "upstream_reported_error"),
        ]
        for obj, code in cases:
            with self.subTest(code=code):
                upstream = event(obj)
                frames, meta = collect(interrupt_after(upstream))
                self.assertEqual(frames, [upstream])
                self.assertTrue(meta.terminal)
                self.assertFalse(meta.gemini_stream_error)
                self.assertEqual(meta.values["error_code"], code)

    def test_missing_terminal_and_read_exception_after_partial_text_report_errors(self):
        first = event(candidate([{"text": "partial"}]))
        for source, code in (([first], "upstream_incomplete"), (interrupt_after(first), "transport_interrupted"),
                             ([first, b'data: {"candidates": ['], "upstream_incomplete"),
                             ([first, b"data: [DONE]\n\n"], "upstream_incomplete")):
            with self.subTest(code=code):
                frames, meta = collect(source)
                self.assertEqual(frames[:-1], [first])
                self.assert_error(frames[-1])
                self.assertEqual(meta.values["error_code"], code)
                self.assertTrue(meta.gemini_stream_error and meta.incomplete)

    def test_streaming_does_not_wait_for_end_and_emits_no_error_after_completion(self):
        first = event(candidate([{"text": "first"}]))
        stop = event(candidate(reason="STOP"))
        observed = StreamMetadata("gemini", True)
        stream = gemini_stream_chunks(interrupt_after(first, stop), observed)
        self.assertEqual(next(stream), first)
        self.assertFalse(observed.terminal)
        self.assertEqual(list(stream), [stop])
        self.assertTrue(observed.terminal)
        self.assertFalse(observed.gemini_stream_error)

    def test_uninspectable_large_media_is_preserved_with_split_terminal(self):
        media = event(candidate([{"inlineData": {"mimeType": "image/png", "data": "a" * 500}}]))
        stop = event(candidate(reason="STOP"))
        data = media + stop
        with patch("agent_switch.proxy.MAX_METADATA", 128):
            frames, meta = collect(data[i:i+31] for i in range(0, len(data), 31))
        self.assertEqual(b"".join(frames), data)
        self.assertTrue(meta.metadata_truncated and meta.terminal)
        self.assertFalse(meta.gemini_stream_error)

    def test_blank_stop_is_invalid_and_trailing_openai_sentinel_is_not_gemini_json(self):
        frames, meta = collect([event(candidate([{"text": "  \n"}], "STOP"))])
        self.assert_error(frames[0])
        self.assertEqual(meta.values["error_code"], "upstream_empty_gemini_output")
        normal = event(candidate([{"text": "ok"}], "STOP"))
        frames, meta = collect([normal + b"data: [DONE]\n\n"])
        self.assertEqual(frames, [normal])
        self.assertFalse(meta.gemini_stream_error)
