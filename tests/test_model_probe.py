"""No live API credentials or model calls. Exercise the real store and pool with a fake HTTP transport."""
from __future__ import annotations

from io import BytesIO
import json
import tempfile
import time
import unittest
from unittest.mock import Mock
import urllib.error

from agent_switch.model_probe import ProbeClient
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

    def test_replacing_public_node_key_stops_pending_retests(self):
        nid = self.endpoint()
        target = "node:" + nid
        identity = self.client.identity(target)
        time.sleep(.015)
        self.store.put_secret("subagent_endpoint:" + nid.split(":")[1], {"api_key": "new-key"})
        with self.assertRaisesRegex(ValueError, "已变更"):
            self.ask(target, expected_identity=identity)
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

    def test_gemini_public_endpoint(self):
        nid = self.endpoint(protocol="gemini")
        self.reply({"modelVersion": "gemini-version",
                    "candidates": [{"content": {"parts": [{"thought": True, "text": "hidden"}, {"text": "ok"}]}}],
                    "usageMetadata": {"promptTokenCount": 9, "candidatesTokenCount": 2}})
        result = self.ask("node:" + nid, effort="high")
        self.assertEqual(result, dict(text="ok", model="gemini-version", effort="",
                                     input_tokens=9, output_tokens=2, reasoning_tokens=None))
        req = self.pool.opener.open.call_args.args[0]
        self.assertEqual(req.full_url, "https://public.invalid/v1beta/models/model-a:generateContent")
        self.assertEqual(req.headers["X-goog-api-key"], "test-secret-b")
        self.assertEqual(json.loads(req.data)["generationConfig"]["thinkingConfig"]["thinkingLevel"], "HIGH")
        self.assertEqual(self.pool._active_slots[nid], 0)
        self.assertFalse(self.pool.list_runs()["runs"])

    def test_pool_guards_on_public_endpoint(self):
        nid = self.endpoint(reserve_quota_usd=3)
        target = "node:" + nid
        self.pool._active_slots[nid] = 1
        with self.assertRaisesRegex(ValueError, "繁忙"):
            self.ask(target)
        self.pool._active_slots.clear()
        self.pool._cooldowns[nid] = time.monotonic() + 2
        with self.assertRaisesRegex(ValueError, "冷却"):
            self.ask(target)
        self.pool._cooldowns.clear()
        self.store.update(lambda s: s["settings"].update(
            subagent_domain_policies={"public.invalid": {"blocked_keywords": ["sample"]}}))
        with self.assertRaisesRegex(ValueError, "域名策略"):
            self.ask(target)
        self.store.update(lambda s: s["sites"].append({"name": "Public", "last_balance": {"amount": 1}}))
        with self.assertRaisesRegex(ValueError, "保底"):
            self.ask(target)
        self.pool.update_pool_node({"node_id": nid, "enabled": False})
        with self.assertRaisesRegex(ValueError, "未启用"):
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
            self.ask("node:" + pid)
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
