"""No live API credentials or model calls. Exercise the real store and pool with a fake HTTP transport."""
from __future__ import annotations

from io import BytesIO
import json
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch
import urllib.error

from agent_switch.model_probe import ProbeClient, ProbeError
from agent_switch.proxy import NoRedirect
from agent_switch.storage import Store
from agent_switch.subagents import SubagentManager


class ModelProbeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Store(tmp.name, cipher=Mock(encrypt=lambda x: x, decrypt=lambda x: x))
        self.pool = SubagentManager(self.store, None, "http://127.0.0.1:1234", allow_local_upstream=True)
        self.addCleanup(self.pool.close)
        self.assertTrue(any(isinstance(h, NoRedirect) for h in self.pool.opener.handlers))
        self.pool.opener.open = Mock()
        self.client = ProbeClient(self.store, self.pool)
        self.provider = dict(id="a", name="A", model="model-a", extra_models=["alias"], has_key=True,
                             base_url="https://private.invalid/v1", client="codex", protocol="openai")
        self.store.put_secret("provider:a", {"api_key": "test-secret-a"})
        self.store.update(lambda state: state["providers"].append(self.provider))

    def reply(self, data, *, code=200, stream=False):
        response = BytesIO(data if isinstance(data, bytes) else json.dumps(data).encode())
        response.status = code
        response.headers = {"Content-Type": "text/event-stream" if stream else "application/json"}
        self.pool.opener.open.return_value = response
        return response

    def ask(self, target="provider:a", model="model-a", effort="", **kwargs):
        kwargs.setdefault("platform", "api")
        kwargs.setdefault("expected_identity", self.client.identity(target))
        return self.client.ask(target, model, effort, "sample", 1024, **kwargs)

    def endpoint(self, **kwargs):
        result = self.pool.save_endpoint(dict(name="Public", base_url="https://public.invalid",
                                              model="model-a", api_key="test-secret-b", **kwargs))
        return "endpoint:" + result["endpoint"]["id"]

    def test_exact_target_and_model_only_with_config_change_guard(self):
        with unittest.mock.patch.object(self.store, "get_secret", side_effect=AssertionError("secret read")):
            target, = self.client.targets()
            self.assertEqual(target["identity"], self.client.identity("provider:a"))
        self.assertEqual(target["models"], ["model-a", "alias"])
        self.assertNotIn("private.invalid", json.dumps(target))
        self.assertNotIn("secret", json.dumps(target))
        for args in [("https://private.invalid",), ("provider:a", "undeclared"),
                     ("node:provider:a",), ("provider:a", "model-a", "unlisted")]:
            with self.assertRaises(ValueError):
                self.ask(*args)
        self.store.update(lambda state: state["providers"][0].update(base_url="https://new.invalid"))
        with self.assertRaisesRegex(ValueError, "已变更"):
            self.ask(expected_identity=target["identity"])
        self.pool.opener.open.assert_not_called()

    def test_responses_stream_uses_header_and_does_not_duplicate_text(self):
        events = [
            {"type": "response.output_text.delta", "delta": "foo"},
            {"type": "response.completed", "response": {
                "output": [{"type": "message", "content": [{"type": "output_text", "text": "foo"}]}],
                "model": "alias", "reasoning": {"effort": "medium"},
                "usage": {"input_tokens": 13, "output_tokens": 42, "output_tokens_details": {"reasoning_tokens": 37}},
            }},
        ]
        payload = "".join("data: " + json.dumps(e) + "\r\n\r\n" for e in events)
        self.reply(payload.encode(), stream=True).headers["openai-model"] = "upstream"
        result = self.ask(model="alias", effort="high")
        self.assertEqual(result, dict(text="foo", model="upstream", effort="medium",
                                     input_tokens=13, output_tokens=42, reasoning_tokens=37))
        req = self.pool.opener.open.call_args.args[0]
        self.assertEqual(req.full_url, "https://private.invalid/v1/responses")
        self.assertEqual(req.headers["Authorization"], "Bearer test-secret-a")
        body = json.loads(req.data)
        self.assertEqual((body["model"], body["reasoning"]["effort"], body["max_output_tokens"]),
                         ("alias", "high", 1024))
        self.assertFalse(body["store"])

    def test_replacing_provider_key_stops_pending_retests_and_invalidates_catalog(self):
        target = "provider:a"
        identity = self.client.identity(target)
        self.client.cache_models(target, identity, ["alias", "new-model"])
        self.assertEqual(self.client.targets()[0]["models"], ["model-a", "alias", "new-model"])
        time.sleep(.015)
        self.store.put_secret(target, {"api_key": "new-key"})
        with self.assertRaisesRegex(ValueError, "已变更"):
            self.ask(target, expected_identity=identity)
        with self.assertRaisesRegex(ValueError, "已变更"):
            self.client.cache_models(target, identity, ["new-model"])
        self.assertNotIn("new-model", self.client.targets()[0]["models"])
        self.pool.opener.open.assert_not_called()

    def test_only_client_providers_and_dynamic_platform_defaults(self):
        nid = self.endpoint()
        self.pool.update_pool_node({"node_id": "provider:a", "enabled": True, "api_mode": "codex_terminal",
                                    "max_permission_mode": "workspace_read"})
        target, = self.client.targets()
        self.assertEqual((target["id"], target["platform"]), ("provider:a", "codex_terminal"))
        self.assertEqual([p["id"] for p in target["platforms"]], ["codex_cli", "codex_terminal", "api"])
        for rejected in ("node:provider:a", "node:" + nid):
            with self.assertRaises(ValueError):
                self.ask(target=rejected)
        for client, protocol, expected in [
                ("antigravity", "gemini", "gemini_cli"), ("claude", "anthropic", "api"),
                ("dsh", "openai", "api"), ("dsh", "responses", "codex_cli")]:
            self.store.update(lambda s: s["providers"][0].update(client=client, protocol=protocol))
            self.assertEqual(self.client.targets()[0]["platform"], expected)
        with self.assertRaisesRegex(ValueError, "平台"):
            self.ask(platform="gemini_cli")
        self.pool.opener.open.assert_not_called()

    @patch("agent_switch.model_probe.run_cli_probe")
    def test_cli_sends_single_validated_request_and_never_falls_back(self, runner):
        self.store.update(lambda s: s["providers"][0].update(client="antigravity"))
        self.reply({"output_text": "answer", "model": "model-a"})
        payload = {"input": [{"content": "sample"}], "model": "model-a", "stream": True}
        def local_cli(**kwargs):
            self.assertEqual(kwargs["platform"], "codex_cli")
            return kwargs["send"](payload, {"originator": "codex_exec", "Authorization": "local"})
        runner.side_effect = local_cli
        self.assertEqual(self.ask(platform="codex_cli")["text"], "answer")
        req = self.pool.opener.open.call_args.args[0]
        self.assertEqual(req.full_url, "https://private.invalid/v1/responses")
        self.assertEqual(json.loads(req.data), payload)
        self.assertEqual(req.headers["Authorization"], "Bearer test-secret-a")
        self.assertEqual(req.headers["Originator"], "codex_exec")
        runner.side_effect = ValueError("CLI 启动失败")
        with self.assertRaisesRegex(ValueError, "CLI"):
            self.ask(platform="codex_terminal")
        self.pool.opener.open.assert_called_once()
        self.assertEqual(self.pool._active_slots["provider:a"], 0)

    @patch("agent_switch.model_probe.run_cli_probe")
    def test_cli_startup_revalidates_identity_and_cancellation(self, runner):
        stop = threading.Event()
        def cancel(**kwargs):
            stop.set()
            return kwargs["send"]({}, {})
        runner.side_effect = cancel
        with self.assertRaisesRegex(ValueError, "已停止"):
            self.ask(platform="codex_cli", cancel_event=stop)
        def change(**kwargs):
            self.store.update(lambda s: s["providers"][0].update(base_url="https://new.invalid"))
            return kwargs["send"]({}, {})
        runner.side_effect = change
        with self.assertRaisesRegex(ValueError, "已变更"):
            self.ask(platform="codex_cli")
        self.pool.opener.open.assert_not_called()

    def test_chat_and_anthropic_credentials_and_metadata(self):
        self.store.update(lambda state: state["providers"][0].update(client="claude"))
        self.reply({"model": "dirty name!", "reasoning_effort": "private\ninfo",
                    "choices": [{"message": {"content": "result"}}], "usage": {"completion_tokens": 8}})
        result = self.ask(effort="high")
        self.assertEqual((result["model"], result["effort"], result["output_tokens"]), ("", "", 8))
        req = self.pool.opener.open.call_args.args[0]
        self.assertTrue(req.full_url.endswith("/v1/chat/completions"))
        self.assertEqual(json.loads(req.data)["reasoning_effort"], "high")
        for auth in ("api_key", "auth_token"):
            self.store.update(lambda state: state["providers"][0].update(protocol="anthropic", auth_type=auth))
            self.reply({"content": [{"type": "thinking", "thinking": "hidden"}, {"type": "text", "text": "ok"}]})
            self.assertEqual(self.ask(effort="high")["text"], "ok")
            req = self.pool.opener.open.call_args.args[0]
            self.assertEqual(req.full_url, "https://private.invalid/v1/messages")
            self.assertEqual(json.loads(req.data)["output_config"]["effort"], "high")
            self.assertEqual("X-api-key" in req.headers, auth == "api_key")
            self.assertEqual("Authorization" in req.headers, auth == "auth_token")

    def test_gemini_provider(self):
        self.store.update(lambda s: s["providers"][0].update(client="antigravity", protocol="gemini"))
        self.reply({"modelVersion": "gemini-version",
                    "candidates": [{"content": {"parts": [{"thought": True, "text": "hidden"}, {"text": "ok"}]}}],
                    "usageMetadata": {"promptTokenCount": 9, "candidatesTokenCount": 2}})
        result = self.ask(effort="high")
        self.assertEqual(result, dict(text="ok", model="gemini-version", effort="",
                                     input_tokens=9, output_tokens=2, reasoning_tokens=None))
        req = self.pool.opener.open.call_args.args[0]
        self.assertEqual(req.full_url, "https://private.invalid/v1beta/models/model-a:generateContent")
        self.assertEqual(req.headers["X-goog-api-key"], "test-secret-a")
        self.assertEqual(json.loads(req.data)["generationConfig"]["thinkingConfig"]["thinkingLevel"], "HIGH")
        self.assertEqual(self.pool._active_slots["provider:a"], 0)
        self.assertFalse(self.pool.list_runs()["runs"])

    def test_gemini_end_reasons_are_redacted_and_do_not_turn_into_success(self):
        self.store.update(lambda s: s["providers"][0].update(client="antigravity", protocol="gemini"))
        for reason in ("MAX_TOKENS", "SAFETY", "RECITATION", "OTHER", "test-secret-a"):
            body = {"candidates": [{"finishReason": reason, "content": {"parts": [{"text": "partial"}]}}]}
            for stream in (False, True):
                self.reply(("data: " + json.dumps(body) + "\n\n").encode() if stream else body, stream=stream)
                with self.assertRaises(ProbeError) as caught:
                    self.ask()
                err = caught.exception
                self.assertEqual((err.failure["stage"], err.failure["http_status"]), ("response", 200))
                if reason == "test-secret-a":
                    self.assertNotIn("reason", err.failure)
                    self.assertNotIn("secret", str(err))
                else:
                    self.assertEqual(err.failure["reason"], reason)
                    self.assertIn(reason, str(err))
                self.assertNotIn("partial", str(err))
        self.assertEqual(self.pool.opener.open.call_count, 10)

    def test_probe_distinguishes_http_errors_network_and_truncation(self):
        for code in (401, 403, 404, 429, 503):
            self.pool._cooldowns.clear()
            self.reply({"error": "private"}, code=code)
            with self.assertRaises(ProbeError) as caught:
                self.ask()
            self.assertEqual(caught.exception.failure, {"stage": "http", "http_status": code})
            self.assertNotIn("private", str(caught.exception))
        self.pool._cooldowns.clear()
        self.reply({"status": "incomplete", "incomplete_details": {"reason": "max_output_tokens"}})
        with self.assertRaises(ProbeError) as caught:
            self.ask()
        self.assertEqual(caught.exception.failure,
                         {"stage": "response", "http_status": 200, "reason": "max_output_tokens"})
        self.pool.opener.open.side_effect = TimeoutError("private")
        with self.assertRaises(ProbeError) as caught:
            self.ask()
        self.assertEqual(caught.exception.failure, {"stage": "network"})
        self.assertNotIn("private", str(caught.exception))

    @patch("agent_switch.model_probe.run_cli_probe")
    def test_cli_failure_after_real_response_is_not_a_local_rejection(self, runner):
        def after_reply(**kwargs):
            kwargs["send"]({}, {})
            raise ValueError("CLI 未完成本题。")

        self.reply({"output_text": "answer", "model": "model-a"})
        runner.side_effect = after_reply
        with self.assertRaises(ProbeError) as caught:
            self.ask(platform="codex_cli")
        self.assertEqual(caught.exception.failure, {"stage": "client", "http_status": 200})
        self.pool.opener.open.assert_called_once()

    def test_pool_guards_on_provider(self):
        nid = target = "provider:a"
        self.pool.update_pool_node({"node_id": nid, "enabled": True, "max_permission_mode": "workspace_read",
                                    "reserve_quota_usd": 3})
        self.pool._active_slots[nid] = 1
        with self.assertRaisesRegex(ValueError, "繁忙"):
            self.ask(target)
        self.pool._active_slots.clear()
        self.pool._cooldowns[nid] = time.monotonic() + 2
        with self.assertRaisesRegex(ValueError, "冷却"):
            self.ask(target)
        self.pool._cooldowns.clear()
        self.store.update(lambda s: s["settings"].update(
            subagent_domain_policies={"private.invalid": {"blocked_keywords": ["sample"]}}))
        with self.assertRaisesRegex(ValueError, "域名策略"):
            self.ask(target)
        self.store.update(lambda s: s["sites"].append({"name": "A", "last_balance": {"amount": 1}}))
        with self.assertRaisesRegex(ValueError, "保底"):
            self.ask(target)
        self.pool.opener.open.assert_not_called()

    def test_shared_provider_slot_and_cooldown_no_retry(self):
        pid = "provider:a"
        self.pool.update_pool_node({"node_id": pid, "enabled": True, "max_permission_mode": "workspace_read"})
        self.pool._active_slots[pid] = 1
        with self.assertRaisesRegex(ValueError, "繁忙"):
            self.ask()
        self.pool._active_slots.clear()
        self.pool.opener.open.side_effect = urllib.error.HTTPError(
            self.provider["base_url"], 429, "test-secret-a", {}, BytesIO(b"test-secret-a"))
        with self.assertRaisesRegex(ValueError, "HTTP 429") as err:
            self.ask(pid)
        self.assertNotIn("secret", str(err.exception))
        self.assertEqual(self.pool._active_slots[pid], 0)
        with self.assertRaisesRegex(ValueError, "冷却"):
            self.ask()
        self.pool.opener.open.assert_called_once()

    def test_redirect_invalid_incomplete_or_oversized_responses(self):
        for data, status, stream in [
            (b"test-secret-a", 302, False), (b"test-secret-a", 200, False),
            ({"output_text": "test-secret-a"}, 200, False),
            ({"output_text": "truncated", "status": "incomplete"}, 200, False),
            (b'data: {"type":"response.output_text.delta","delta":"fragment"}\n\n', 200, True),
            (b"A" * (2 * 1024 * 1024 + 1), 200, False),
        ]:
            self.reply(data, code=status, stream=stream)
            with self.assertRaises(ValueError) as err:
                self.ask()
            self.assertNotIn("secret", str(err.exception))
            self.assertEqual(self.pool._active_slots["provider:a"], 0)

    def test_block_local_destination(self):
        self.pool.allow_local = False
        self.store.update(lambda state: state["providers"][0].update(base_url="https://localhost/v1"))
        with self.assertRaisesRegex(ValueError, "上游地址"):
            self.ask()
        self.pool.opener.open.assert_not_called()
