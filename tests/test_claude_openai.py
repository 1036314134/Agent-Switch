import json
import unittest
from copy import deepcopy

from agent_switch.claude_openai import to_anthropic, to_openai, tool_block, usage_to_anthropic


class ClaudeOpenAIConversionTests(unittest.TestCase):
    def test_streaming_request_only_sends_chat_fields(self):
        request = {"model": "chat", "stream": True, "max_tokens": 800, "top_p": 0.5, "temperature": 0,
                   "stop_sequences": ["STOP"], "metadata": {"user_id": "PRIVATE"}, "thinking": {"type": "adaptive"},
                   "system": [{"type": "text", "text": "first", "cache_control": {"type": "ephemeral"}},
                              {"type": "text", "text": "second"}],
                   "messages": [{"role": "user", "content": "你好"}]}
        original = deepcopy(request)
        self.assertEqual(to_openai(request), {
            "model": "chat", "stream": True, "stream_options": {"include_usage": True},
            "max_tokens": 800, "temperature": 0, "top_p": 0.5, "stop": ["STOP"],
            "messages": [{"role": "system", "content": "first\nsecond"}, {"role": "user", "content": "你好"}]})
        self.assertEqual(request, original)

    def test_reasoning_models_use_completion_limit(self):
        for model in ("gpt-5.2", "openai/gpt-5-mini", "o3", "o4-mini"):
            request = {"model": model, "temperature": 1, "top_p": 1, "max_tokens": 1024, "system": "test",
                       "messages": [{"role": "user", "content": "hi"}]}
            self.assertEqual(to_openai(request), {"model": model, "stream": False, "max_completion_tokens": 1024,
                              "messages": [{"role": "system", "content": "test"}, *request["messages"]]})

    def test_tool_choice_and_schema(self):
        schema = {"type": "object", "properties": {"path": {"type": "string"}}}
        request = {"model": "chat", "messages": [{"role": "user", "content": "read"}],
                   "tools": [{"name": "Read", "description": "read file", "input_schema": schema,
                              "defer_loading": True, "cache_control": {"type": "ephemeral"}}]}
        for kind, expected in [("tool", {"type": "function", "function": {"name": "Read"}}),
                               ("any", "required"), ("auto", "auto"), ("none", "none")]:
            request["tool_choice"] = {"type": kind, "name": "Read", "disable_parallel_tool_use": True}
            chat = to_openai(request)
            self.assertEqual(chat["tool_choice"], expected)
            self.assertFalse(chat["parallel_tool_calls"])
            self.assertEqual(chat["tools"], [{"type": "function", "function": {
                "name": "Read", "description": "read file", "parameters": schema}}])

    def test_parallel_tool_round_trip_with_images_and_follow_up(self):
        calls = [{"type": "function", "id": name, "function": {"name": "Read", "arguments": json.dumps({"path": name})}}
                 for name in ("a", "b")]
        response = {"id": "chat-1", "model": "actual", "choices": [{"finish_reason": "tool_calls",
                    "message": {"content": "read", "tool_calls": calls, "reasoning_content": "PRIVATE"}}]}
        message = to_anthropic(response, "alias")
        self.assertEqual(message["stop_reason"], "tool_use")
        self.assertEqual(message["model"], "alias")
        self.assertEqual(message["content"][1], {"type": "tool_use", "id": "a", "name": "Read", "input": {"path": "a"}})
        message["content"].insert(0, {"type": "thinking", "thinking": "PRIVATE", "signature": "PRIVATE"})
        blocks = [{"type": "tool_result", "tool_use_id": "a", "content": [
                      {"type": "text", "text": "a.png"},
                      {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "QQ=="}}]},
                  {"type": "tool_result", "tool_use_id": "b", "is_error": True, "content": "missing"},
                  {"type": "text", "text": "compare"},
                  {"type": "image", "source": {"type": "url", "url": "https://example.org/file.jpg"}}]
        history = [{"role": "user", "content": "go"}, message, {"role": "user", "content": blocks}]
        chat = to_openai({"model": "alias", "messages": history})["messages"]
        self.assertNotIn("PRIVATE", str(chat))
        self.assertEqual(chat[1]["content"], "read")
        for original, returned in zip(calls, chat[1]["tool_calls"], strict=True):
            self.assertEqual(returned["id"], original["id"])
            self.assertEqual(json.loads(returned["function"]["arguments"]), {"path": original["id"]})
        self.assertEqual(chat[2:], [{"role": "tool", "tool_call_id": "a", "content": "a.png"},
                                   {"role": "tool", "tool_call_id": "b", "content": "Error: missing"},
                                   {"role": "user", "content": [
                                       {"type": "image_url", "image_url": {"url": "data:image/png;base64,QQ=="}},
                                       {"type": "text", "text": "compare"},
                                       {"type": "image_url", "image_url": {"url": "https://example.org/file.jpg"}}]}])

    def test_messages_merges_adjacent_calls_before_their_replies(self):
        history = [{"role": "user", "content": "go"}]
        for name in ("a", "b"):
            history.append({"role": "assistant", "content": [
                {"type": "tool_use", "id": name, "name": "Read", "input": {"path": name}}]})
        for name in ("a", "b"):
            history.append({"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": name, "content": name},
                {"type": "text", "text": "follow " + name}]})
        chat = to_openai({"model": "m", "messages": history})["messages"]
        self.assertEqual([m["role"] for m in chat], ["user", "assistant", "tool", "tool", "user"])
        self.assertEqual([t["id"] for t in chat[1]["tool_calls"]], ["a", "b"])
        self.assertEqual(chat[-1]["content"], "follow a\nfollow b")

    def test_usage_and_stop_reasons(self):
        for reason, expected in (("stop", "end_turn"), ("length", "max_tokens"), ("content_filter", "refusal")):
            response = {"id": "r", "usage": {"prompt_tokens": 100, "completion_tokens": 12,
                        "prompt_tokens_details": {"cached_tokens": 20, "cache_write_tokens": 10}},
                        "choices": [{"finish_reason": reason, "message": {"content": "答复"}}]}
            self.assertEqual(to_anthropic(response, "m"), {
                "type": "message", "id": "r", "model": "m", "role": "assistant", "stop_reason": expected,
                "stop_sequence": None, "content": [{"type": "text", "text": "答复"}],
                "usage": {"input_tokens": 70, "output_tokens": 12, "cache_read_input_tokens": 20,
                          "cache_creation_input_tokens": 10}})
        self.assertEqual(usage_to_anthropic({"prompt_tokens": 8, "prompt_cache_hit_tokens": 8})["input_tokens"], 0)
        self.assertEqual(usage_to_anthropic(None)["output_tokens"], 0)

    def test_invalid_payloads_fail_without_echoing_contents(self):
        for bad in ("PRIVATE", "", "[]", None, '{"n":NaN}', '{"n":1e999}', '{"path":"PRIVATE"'):
            with self.assertRaises(ValueError) as caught:
                tool_block({"id": "call", "function": {"name": "Read", "arguments": bad}})
            self.assertNotIn("PRIVATE", str(caught.exception))
        for bad in ({"choices": []}, {"error": {"message": "PRIVATE"}}, {"choices": [{}]},
                    {"choices": [{"message": {"content": None}, "finish_reason": "tool_calls"}]}):
            with self.assertRaises(ValueError):
                to_anthropic(bad, "chat")
        for bad in ({"stream": "true"}, {"max_tokens": -1}, {"messages": [{"role": "system", "content": "PRIVATE"}]},
                    {"messages": [{"role": "user", "content": [{"type": "image", "source": {}}]}]},
                    {"tools": [{"name": "Bad"}]}, {"messages": [None]}):
            with self.assertRaises(ValueError):
                to_openai({"model": "chat", "messages": [{"role": "user", "content": "hi"}], **bad})

    def test_truncated_or_filtered_call_is_not_executable(self):
        call = {"id": "a", "function": {"name": "Run", "arguments": '{"partial":'}}
        for reason, stop in (("length", "max_tokens"), ("content_filter", "refusal")):
            choice = {"message": {"tool_calls": [call]}, "finish_reason": reason}
            message = to_anthropic({"choices": [choice]}, "m")
            self.assertEqual(message["content"], [])
            self.assertEqual(message["stop_reason"], stop)
        call["function"]["arguments"] = "{}"
        for reason in (None, "error", "safety"):
            choice = {"message": {"tool_calls": [call]}, "finish_reason": reason}
            with self.assertRaises(ValueError):
                to_anthropic({"choices": [choice]}, "m")
