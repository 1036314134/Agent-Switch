"""Exercise the real loopback boundary with simulated CLI clients and a fake model."""
from __future__ import annotations

import http.client
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import tempfile
import threading
import tomllib
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from urllib.parse import urlsplit

import zstandard

from agent_switch.model_cli_probe import run_cli_probe
from agent_switch.codex_cli_runner import CODEX_NATIVE_MAX_RETRIES, build_cli_env, build_direct_codex_config


class CliProbeTests(unittest.TestCase):
    def setUp(self):
        self.prompt = "本地测试 9 + 5"
        self.pool = SimpleNamespace(_closing=False, codex_command=["codex.exe"], gemini_command=["gemini.exe"])
        self.response = dict(text="14", model="reported-variant", effort="medium",
                             input_tokens=32, output_tokens=20, reasoning_tokens=17)
        self.send = Mock(return_value=self.response)
        self.cancel = threading.Event()
        self.declaration = {
            "type": "additional_tools", "id": "private_id", "role": "developer",
            "tools": [{"type": "namespace", "name": "private_tool", "description": "private",
                       "tools": [{"type": "custom", "name": "private_action"}]}],
        }
        self.body = {
            "model": "example", "stream": True, "instructions": "private",
            "metadata": {"path": "private"}, "tools": [{"type": "shell"}],
            "reasoning": {"effort": "high", "summary": "auto", "extra": "private"},
            "input": [{"role": "developer", "content": "private"},
                      {"role": "user", "content": [{"type": "input_text", "text": self.prompt}]}],
        }

    def run_probe(self, runner, platform="codex_cli", effort="high"):
        with patch("agent_switch.model_cli_probe.run_" + platform + "_direct", side_effect=runner):
            return run_cli_probe(pool=self.pool, platform=platform, model="example", effort=effort,
                                 prompt=self.prompt, limit=100, cancel_event=self.cancel, send=self.send)

    def post(self, args, body, *, path="/v1/responses", auth=None, compressed=False, headers=None):
        url = urlsplit(args["base_url"])
        self.assertEqual((url.hostname, url.scheme), ("127.0.0.1", "http"))
        data = json.dumps(body).encode()
        fields = {"Authorization": "Bearer " + (auth or args["api_key"]), "Cookie": "private",
                  "X-Session": "private", "originator": "codex_exec", "User-Agent": "private", **(headers or {})}
        if compressed:
            fields["Content-Encoding"] = "zstd"
            data = zstandard.compress(data)
        conn = http.client.HTTPConnection(url.hostname, url.port, timeout=3)
        try:
            conn.request("POST", path, data, fields)
            response = conn.getresponse()
            return response.status, response.read()
        finally:
            conn.close()

    def test_exec_and_terminal_one_dispatch_and_no_sensitive_context(self):
        keys, replies = [], []

        def runner(**kwargs):
            keys.append(kwargs["api_key"])
            self.assertEqual(kwargs["permission_mode"], "workspace_read")
            self.assertIsNone(kwargs["workspace_dir"])
            self.assertIsNone(kwargs.get("skill_dirs"))
            self.assertTrue(kwargs["probe_mode"])
            replies.append(self.post(kwargs, self.body, compressed=True))
            replies.append(self.post(kwargs, self.body))
            return {"text": "14"}

        for platform in ("codex_cli", "codex_terminal"):
            self.assertEqual(self.run_probe(runner, platform), self.response)
        self.assertNotEqual(*keys)
        self.assertEqual([code for code, _ in replies], [200, 400, 200, 400])
        self.assertIn(b"response.completed", replies[0][1])
        self.assertEqual(self.send.call_count, 2)
        payload, headers = self.send.call_args.args
        self.assertNotIn("private", json.dumps([payload, headers]))
        self.assertNotIn("tools", payload)
        self.assertEqual(headers, {"originator": "codex_exec"})
        self.assertEqual(payload["input"][0]["content"][0]["text"], self.prompt)
        self.assertEqual(payload["max_output_tokens"], 100)
        self.assertEqual(payload["reasoning"], {"effort": "high", "summary": "auto"})
        for key in keys:
            self.assertNotIn(key, str(self.send.call_args_list))

    def test_cli_default_effort_is_respected_without_fabricating_response_metadata(self):
        self.response["effort"] = ""

        def runner(**kwargs):
            self.post(kwargs, self.body)
            return {"text": "14"}

        result = self.run_probe(runner, effort="")
        self.assertEqual(result["effort"], "")
        self.assertEqual(self.send.call_args.args[0]["reasoning"]["effort"], "high")
        self.body.pop("reasoning")
        self.run_probe(runner, effort="")
        self.assertNotIn("reasoning", self.send.call_args.args[0])

    def test_codex_leading_developer_tool_declarations_are_stripped(self):
        def runner(**kwargs):
            body = dict(self.body, input=[self.declaration, *self.body["input"]])
            self.assertEqual(self.post(kwargs, body, compressed=True)[0], 200)
            return {"text": "14"}

        self.assertEqual(self.run_probe(runner, effort=""), self.response)
        self.send.assert_called_once()
        payload, headers = self.send.call_args.args
        self.assertEqual(payload["input"], [dict(self.body["input"][-1], type="message")])
        self.assertNotIn("private", json.dumps([payload, headers]))
        self.assertNotIn("tools", payload)

    def test_codex_declarations_cannot_hide_a_call_result_or_different_request(self):
        declaration = self.declaration
        first, question = self.body["input"]
        call = {"type": "function_call", "name": "private_action", "arguments": "{}"}
        result = {"type": "function_call_output", "call_id": "private_id", "output": "private"}
        bad_inputs = [
            [dict(declaration, role="user"), question], [dict(declaration, tools="private"), question],
            [dict(declaration, tools=[call]), question], [dict(declaration, output="private"), question],
            [first, declaration, question], [declaration], [question, declaration],
            [declaration, call, question], [declaration, result, question],
            [declaration, dict(first, content=[call]), question],
            [declaration, dict(question, role="assistant")],
            [declaration, dict(question, content=[{"type": "input_text", "text": "private"}])],
        ]

        def runner(**kwargs):
            for items in bad_inputs:
                self.assertEqual(self.post(kwargs, dict(self.body, input=items))[0], 400)
            wrong_model = dict(self.body, model="other", input=[declaration, question])
            self.assertEqual(self.post(kwargs, wrong_model)[0], 400)
            return {"failed": True, "error_message": "private"}

        with self.assertRaisesRegex(ValueError, "未通过本地校验") as error:
            self.run_probe(runner)
        self.assertNotIn("private", str(error.exception))
        self.send.assert_not_called()

    def test_parallel_retries_cannot_dispatch_twice_or_deliver_tools(self):
        self.response["tool_calls"] = [{"name": "not_a_local_command"}]
        responses = []

        def runner(**kwargs):
            with ThreadPoolExecutor(max_workers=4) as workers:
                responses.extend(workers.map(lambda _: self.post(kwargs, self.body), range(4)))
            return {"text": "14"}

        self.run_probe(runner)
        self.send.assert_called_once()
        self.assertEqual(sorted(code for code, _ in responses), [200, 400, 400, 400])
        self.assertNotIn(b"not_a_local_command", b"".join(data for _, data in responses))

    def test_private_environment_and_retry_policy_are_scoped_to_probes(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {
            "HOME": "private", "APPDATA": "private", "HTTP_PROXY": "http://private",
            "NO_PROXY": "private", "ALL_PROXY": "http://private", "GITHUB_TOKEN": "private",
        }):
            root = Path(tmp).resolve()
            env = build_cli_env(probe_home=root)
            for k in ("HOME", "APPDATA", "USERPROFILE", "TEMP", "TMP"):
                self.assertEqual(env[k], str(root))
            self.assertNotIn("GITHUB_TOKEN", env)
            self.assertNotIn("private", env["HTTP_PROXY"])
            self.assertIn("127.0.0.1", env["NO_PROXY"])
            self.assertEqual(build_cli_env()["HTTP_PROXY"], "http://private")
        for probe, retries in [(True, 0), (False, CODEX_NATIVE_MAX_RETRIES)]:
            cfg = tomllib.loads(build_direct_codex_config("http://127.0.0.1:1", "example", probe_mode=probe))
            self.assertEqual(cfg["model_providers"]["custom"]["request_max_retries"], retries)
            self.assertEqual(cfg["model_providers"]["custom"]["stream_max_retries"], retries)

    def test_wrong_key_route_model_prompt_effort_or_continuation_blocked(self):
        codes = []

        def runner(**kwargs):
            for mismatch in ({"model": "other"}, {"reasoning": {"effort": "low"}},
                             {"input": [{"role": "user", "content": [{"type": "input_text", "text": "private"}]}]},
                             {"previous_response_id": "resp_1"}, {"input": [{"type": "function_call_output"}]}):
                codes.append(self.post(kwargs, {**self.body, **mismatch})[0])
            for opts in ({"auth": "invalid"}, {"headers": {"Origin": "http://unknown"}}, {"path": "/other"}):
                codes.append(self.post(kwargs, self.body, **opts)[0])
            return {"failed": True, "error_message": "private"}

        with self.assertRaisesRegex(ValueError, "未通过本地校验"):
            self.run_probe(runner)
        self.assertEqual(len(codes), 8)
        self.assertTrue(all(code >= 400 for code in codes))
        self.send.assert_not_called()

    def test_cli_process_without_a_request_does_not_leak_stderr(self):
        runner = Mock(return_value={"failed": True, "error_message": "private"})
        with self.assertRaisesRegex(ValueError, "未收到 CLI") as error:
            self.run_probe(runner)
        self.assertNotIn("private", str(error.exception))
        self.send.assert_not_called()

    def test_gemini_stream_converts_only_exact_user_text(self):
        replies = []

        def runner(**kwargs):
            data = {"systemInstruction": {"parts": [{"text": "private"}]}, "tools": [{"name": "private"}],
                    "contents": [{"role": "user", "parts": [{"text": "private"}, {"text": self.prompt}]}]}
            replies.append(self.post(kwargs, data, headers={"x-goog-api-key": kwargs["api_key"]},
                                     path="/v1beta/models/example:streamGenerateContent?alt=sse"))
            return {"text": "14"}

        self.assertEqual(self.run_probe(runner, "gemini_cli"), self.response)
        self.assertEqual(replies[0][0], 200)
        self.assertTrue(replies[0][1].startswith(b"data: "))
        payload, _ = self.send.call_args.args
        self.assertNotIn("private", str(payload))
        self.assertEqual(payload["contents"], [{"role": "user", "parts": [{"text": self.prompt}]}])
        self.assertEqual(payload["generationConfig"]["thinkingConfig"]["thinkingLevel"], "HIGH")

    def test_errors_are_localized_and_no_fallback(self):
        def runner(**kwargs):
            self.post(kwargs, self.body)
            return {"failed": True, "error_message": "private"}

        self.send.side_effect = ValueError("检测线路已变更")
        with self.assertRaisesRegex(ValueError, "^检测线路已变更$"):
            self.run_probe(runner)
        self.send.assert_called_once()
        self.send.side_effect = OSError("private")
        with self.assertRaisesRegex(ValueError, "^检测请求失败"):
            self.run_probe(runner)
        self.send.side_effect = None
        with self.assertRaisesRegex(ValueError, "^CLI 未完成"):
            self.run_probe(runner)
        with self.assertRaisesRegex(ValueError, "^CLI 启动失败"):
            self.run_probe(RuntimeError("private"))

    def test_sanitized_upstream_errors_keep_their_type_and_metadata(self):
        class ProviderFailure(ValueError):
            pass

        def runner(**kwargs):
            self.assertEqual(self.post(kwargs, self.body)[0], 400)
            if raises:
                raise RuntimeError("private")
            return {"failed": True, "error_message": "private"}

        for raises in (True, False):
            failure = ProviderFailure("模型未正常结束。")
            failure.reason = "MAX_TOKENS"
            self.send.side_effect = failure
            with self.assertRaises(ProviderFailure) as error:
                self.run_probe(runner)
            self.assertIs(error.exception, failure)
            self.assertEqual(error.exception.reason, "MAX_TOKENS")

    def test_cancel_and_tools_never_score(self):
        def runner(**kwargs):
            self.post(kwargs, self.body)
            kwargs["on_step"]("tool_call", "private")
            return {"text": "14"}

        with self.assertRaisesRegex(ValueError, "工具调用"):
            self.run_probe(runner)
        self.cancel.set()
        with self.assertRaisesRegex(ValueError, "已停止"):
            self.run_probe(runner)
        self.send.assert_called_once()
