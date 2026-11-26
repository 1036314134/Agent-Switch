import base64

from datetime import datetime, timezone

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import http.client

import json

import os

from pathlib import Path

import tempfile

import threading

import tomllib

import unittest

from unittest.mock import patch

from urllib.parse import parse_qs, urlsplit

from zoneinfo import ZoneInfoNotFoundError

from agent_switch.codex import CodexManager, patch_config

from agent_switch.storage import DPAPI, SecretError, Store

from agent_switch.instance import InstanceGuard

class TestCipher:
    """Deterministic test-only cipher; production DPAPI is tested separately."""
    def encrypt(self, value):
        return b"TEST-ONLY:" + base64.b64encode(value)

    def decrypt(self, value):
        if not value.startswith(b"TEST-ONLY:"):
            raise SecretError("invalid test ciphertext")
        return base64.b64decode(value[10:])

def official(account="account-a", email="alice@example.test", token="fixture-old"):
    payload = base64.urlsafe_b64encode(json.dumps({"email": email}).encode()).rstrip(b"=").decode()
    return {"auth_mode": "chatgpt", "tokens": {"account_id": account, "id_token": "x." + payload + ".x",
                                               "access_token": token, "refresh_token": token + "-refresh"}}

class TemporaryStoreCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.store = Store(self.root / "state", cipher=TestCipher())

    def tearDown(self):
        self.temp.cleanup()

class StorageTests(TemporaryStoreCase):
    @unittest.skipUnless(os.name == "nt", "Windows DPAPI integration")
    def test_real_dpapi_roundtrip_and_tamper_rejection(self):
        cipher = DPAPI()
        original = b"test-only-secret:\x00\xff"
        encrypted = cipher.encrypt(original)
        self.assertNotEqual(encrypted, original)
        self.assertNotIn(original, encrypted)
        self.assertEqual(cipher.decrypt(encrypted), original)
        tampered = bytearray(encrypted)
        tampered[-1] ^= 0x80
        with self.assertRaises(SecretError):
            cipher.decrypt(bytes(tampered))

    @unittest.skipUnless(os.name == "nt", "Windows DPAPI integration")
    def test_real_store_never_puts_secret_in_metadata(self):
        store = Store(self.root / "dpapi")
        value = {"api_key": "test-only-super-secret"}
        store.put_secret("provider:test", value)
        backup_id = store.backup("test", value)
        self.assertEqual(store.get_secret("provider:test"), value)
        self.assertEqual(store.load_backup(backup_id), value)
        for file in store.root.rglob("*"):
            if file.is_file():
                self.assertNotIn(b"test-only-super-secret", file.read_bytes())

    def test_corrupt_state_is_not_overwritten(self):
        self.store.path.write_text("not-json", encoding="utf-8")
        with self.assertRaises(ValueError):
            self.store.update(lambda state: state.update(version=1))
        self.assertEqual(self.store.path.read_text(), "not-json")

    def test_backup_id_cannot_traverse(self):
        with self.assertRaises(ValueError):
            self.store.load_backup("../../something")

class ConfigTests(unittest.TestCase):
    def test_multiline_toml_and_quoted_keys_preserved(self):
        unrelated = 'instructions = """line one\n[not_a_table]\nmodel = "keep in text"\n"""\n'
        text = '# preserve\n"model" = "old"\n\'model_reasoning_effort\' = "low"\n' + unrelated + '[mcp_servers.demo]\ncommand = "keep"\n'
        result = patch_config(text, {"model": "new", "model_reasoning_effort": "high"})
        parsed = tomllib.loads(result)
        self.assertEqual(parsed["model"], "new")
        self.assertEqual(parsed["model_reasoning_effort"], "high")
        self.assertIn(unrelated, result)
        self.assertEqual(parsed["mcp_servers"]["demo"]["command"], "keep")

    def test_multiline_string_ending_with_literal_quote(self):
        text = 'instructions = """ends in a quote""""\nmodel = "old"\n'
        self.assertEqual(tomllib.loads(text)["instructions"], 'ends in a quote"')
        result = patch_config(text, {"model": "new"})
        self.assertEqual(tomllib.loads(result)["model"], "new")
        self.assertEqual(tomllib.loads(result)["instructions"], 'ends in a quote"')

    def test_unrelated_provider_and_crlf_preserved(self):
        text = 'model = "old"\r\n[model_providers.custom]\r\nname = "Other"\r\nbase_url = "https://example.test/v1"\r\n'
        result = patch_config(text, {"model": "new"}, {"name": "Agent Switch local relay", "wire_api": "responses"})
        self.assertIn('[model_providers.custom]\r\nname = "Other"', result)
        self.assertEqual(tomllib.loads(result)["model_providers"]["custom"]["base_url"], "https://example.test/v1")
        self.assertNotIn("\n", result.replace("\r\n", ""))

    def test_foreign_provider_collision_rejected(self):
        with self.assertRaises(ValueError):
            patch_config('[model_providers.agent_switch]\nname="User original"\n', {"model": "new"}, {"name": "Agent Switch local relay"})

class CodexTests(TemporaryStoreCase):
    def setUp(self):
        super().setUp()
        self.home = self.root / "codex"
        self.home.mkdir()
        self.manager = CodexManager(self.store, "http://127.0.0.1:8787", home=self.home)
        self.enterContext(patch.object(self.manager, "_preserve_login", return_value=True))
        self.manager.config.write_text('model="official-model"\nmodel_reasoning_effort="high"\n[mcp_servers.keep]\ncommand="original"\n', encoding="utf-8")
        self.write_auth(official())
        self.account = self.manager.save_account("Alice")["account"]
        self.provider = {"id": "provider1", "name": "Fixture", "protocol": "openai", "model": "third-party-model",
                         "base_url": "https://provider.test/v1", "effort": "low"}
        self.store.update(lambda state: state["providers"].append(self.provider))
        self.store.put_secret("provider:provider1", {"api_key": "upstream-test-secret", "proxy_key": "local-test-secret"})

    def write_auth(self, value):
        self.manager.auth.write_text(json.dumps(value), encoding="utf-8")

    def test_preview_has_no_secret_and_does_not_mutate_files(self):
        original_config, original_auth = self.manager.config.read_bytes(), self.manager.auth.read_bytes()
        preview = self.manager.plan("provider", "provider1")
        self.assertEqual(self.manager.config.read_bytes(), original_config)
        self.assertEqual(self.manager.auth.read_bytes(), original_auth)
        self.assertNotIn("test-secret", json.dumps(preview))

    def test_changed_file_invalidates_preview(self):
        preview = self.manager.plan("provider", "provider1")
        self.manager.config.write_text('model="changed elsewhere"\n', encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "变化"):
            self.manager.activate(preview["plan_id"])
        self.assertEqual(tomllib.loads(self.manager.config.read_text())["model"], "changed elsewhere")
        self.assertEqual(json.loads(self.manager.auth.read_text()), official())

    def test_changed_target_invalidates_preview(self):
        preview = self.manager.plan("provider", "provider1")
        self.store.update(lambda state: state["providers"][0].update(model="changed"))
        with self.assertRaisesRegex(ValueError, "改变"):
            self.manager.activate(preview["plan_id"])
        self.assertEqual(json.loads(self.manager.auth.read_text()), official())

    def test_successful_switch_and_official_defaults_restore(self):
        preview = self.manager.plan("provider", "provider1")
        activated = self.manager.activate(preview["plan_id"])
        self.assertIn("backup_id", activated)
        self.assertEqual(json.loads(self.manager.auth.read_text()), official())
        config = tomllib.loads(self.manager.config.read_text())
        self.assertEqual(config["model"], "third-party-model")
        self.assertEqual(config["mcp_servers"]["keep"]["command"], "original")
        self.assertEqual(config["model_provider"], "custom")
        route = config["model_providers"]["custom"]
        self.assertEqual(route["base_url"], self.provider["base_url"])
        self.assertEqual(route["experimental_bearer_token"], "upstream-test-secret")
        self.assertTrue(route["requires_openai_auth"])
        self.assertEqual(self.manager.status()["active"], {"kind": "provider", "id": "provider1"})
        self.assertEqual(self.manager.status()["connection"], "direct")
        official_plan = self.manager.plan("official", self.account["id"])
        self.manager.activate(official_plan["plan_id"])
        config = tomllib.loads(self.manager.config.read_text())
        self.assertEqual(config["model"], "official-model")
        self.assertEqual(config["model_reasoning_effort"], "high")
        self.assertNotIn("model_provider", config)
        self.assertNotIn("upstream-test-secret", self.manager.config.read_text())
        self.assertEqual(self.manager.status()["active"], {"kind": "official", "id": self.account["id"]})
        self.assertEqual(self.manager.status()["connection"], "official")

    def test_provider_to_provider_does_not_capture_relay_model_as_official(self):
        self.manager.activate(self.manager.plan("provider", "provider1")["plan_id"])
        other = {**self.provider, "id": "p2", "model": "another-model"}
        self.store.update(lambda s: s["providers"].append(other))
        self.store.put_secret("provider:p2", {"api_key": "different-secret", "proxy_key": "other-local"})
        self.manager.activate(self.manager.plan("provider", "p2")["plan_id"])
        self.assertEqual(self.manager.status()["active"]["id"], "p2")
        self.manager.activate(self.manager.plan("official", self.account["id"])["plan_id"])
        self.assertEqual(tomllib.loads(self.manager.config.read_text())["model"], "official-model")

    def test_proxy_choice_stale_plan_and_relay_auth_without_replacing_official_login(self):
        initial = self.manager.plan("provider", "provider1")
        self.store.update(lambda s: s["settings"].update(codex_proxy_enabled=True))
        with self.assertRaisesRegex(ValueError, "重新预览"):
            self.manager.activate(initial["plan_id"])
        plan = self.manager.plan("provider", "provider1")
        self.assertTrue(plan["proxy_enabled"])
        self.manager.activate(plan["plan_id"])
        route = tomllib.loads(self.manager.config.read_text())["model_providers"]["custom"]
        self.assertEqual(route["base_url"], "http://127.0.0.1:8787/proxy/provider1/v1")
        self.assertEqual(route["experimental_bearer_token"], "local-test-secret")
        self.assertFalse(route["supports_websockets"])
        self.assertEqual(json.loads(self.manager.auth.read_text()), official())
        self.assertEqual(self.manager.status()["active"]["id"], "provider1")
        self.assertEqual(self.manager.status()["connection"], "proxy")

    def test_absent_empty_and_unrelated_native_credentials_on_direct_switch(self):
        for native in (None, {}, {"auth_mode": "apikey", "OPENAI_API_KEY": "independent-native-key"}):
            with self.subTest(native_present=native is not None):
                if native is None:
                    self.manager.auth.unlink(missing_ok=True)
                else:
                    self.write_auth(native)
                plan = self.manager.plan("provider", "provider1")
                self.assertFalse(any(k in json.dumps(plan) for k in ("upstream-test-secret", "independent-native-key")))
                self.manager.activate(plan["plan_id"])
                if native is None:
                    self.assertFalse(self.manager.auth.exists())
                else:
                    self.assertEqual(json.loads(self.manager.auth.read_text()), native)
                route = tomllib.loads(self.manager.config.read_text())["model_providers"]["custom"]
                self.assertEqual(route['requires_openai_auth'], bool(native))
                self.assertEqual(self.manager.status()["connection"], "direct")

    def test_legacy_proxy_credentials_and_root_routing_residue(self):
        self.write_auth({"auth_mode": "apikey", "OPENAI_API_KEY": "local-test-secret"})
        self.manager.config.write_text('model_provider="agent_switch"\nopenai_base_url="https://old.test/v1"\n'
                                      'disable_response_storage=true\nexperimental_bearer_token="private"\n'
                                      '[model_providers.agent_switch]\nname="Agent Switch local relay"\n'
                                      'requires_openai_auth=true\nbase_url="http://127.0.0.1:8787/proxy/provider1/v1"\n')
        self.assertEqual(self.manager.status()["active"]["id"], "provider1")
        plan = self.manager.plan("provider", "provider1")
        self.assertNotIn("private", json.dumps(plan))
        self.manager.activate(plan["plan_id"])
        self.assertFalse(self.manager.auth.exists())
        config = tomllib.loads(self.manager.config.read_text())
        self.assertFalse(config["model_providers"]["custom"]["requires_openai_auth"])
        self.assertNotIn("agent_switch", config["model_providers"])
        for key in ("experimental_bearer_token", "openai_base_url", "disable_response_storage"):
            self.assertNotIn(key, config)

    def test_same_workspace_distinct_official_users_keep_separate_tokens(self):
        second = official(email="bob@example.test", token="bob-token")
        self.write_auth(second)
        bob = self.manager.save_account("Bob")["account"]
        self.manager.activate(self.manager.plan("official", self.account["id"])["plan_id"])
        self.assertEqual(json.loads(self.manager.auth.read_text()), official())
        self.assertEqual(self.store.get_secret("codex:" + bob["id"]), second)

    def test_external_selectors_and_key_match_both_required(self):
        self.manager.config.write_text('model_provider="custom"\n[model_providers.custom]\n'
                                      'base_url="https://provider.test/v1"\nexperimental_bearer_token="another"\n')
        self.assertIsNone(self.manager.status()["active"])
        self.assertEqual(self.manager.status()["auth_mode"], "api")

    def test_active_profile_is_allowed_unless_it_overrides_the_selected_route(self):
        self.manager.config.write_text('profile="work"\n[profiles.work]\nmodel_reasoning_effort="high"\n')
        self.manager.plan("provider", "provider1")
        self.manager.config.write_text('profile="work"\n[profiles.work]\nmodel_provider="other"\n')
        with self.assertRaisesRegex(ValueError, "profile"):
            self.manager.plan("provider", "provider1")

    def test_dotted_provider_config_keeps_following_settings_at_root(self):
        self.manager.config.write_text('model_providers.other.name="mine"\n# shared\nallow_login_shell=true\n')
        self.manager.activate(self.manager.plan("provider", "provider1")["plan_id"])
        text = self.manager.config.read_text()
        self.assertIn("# shared", text)
        cfg = tomllib.loads(text)
        self.assertTrue(cfg["allow_login_shell"])
        self.assertEqual(cfg["model_provider"], "custom")
        self.assertEqual(cfg["model_providers"]["other"]["name"], "mine")

    def test_same_official_account_retains_live_refreshed_tokens(self):
        refreshed = official(token="refreshed-token")
        self.write_auth(refreshed)
        preview = self.manager.plan("official", self.account["id"])
        self.manager.activate(preview["plan_id"])
        self.assertEqual(json.loads(self.manager.auth.read_text()), refreshed)
        self.assertEqual(self.store.get_secret("codex:" + self.account["id"]), refreshed)

    def test_outgoing_official_account_is_restashed(self):
        refreshed = official(token="refreshed-token")
        self.write_auth(refreshed)
        preview = self.manager.plan("provider", "provider1")
        self.manager.activate(preview["plan_id"])
        self.assertEqual(self.store.get_secret("codex:" + self.account["id"]), refreshed)

    def test_second_file_write_failure_rolls_back_both_files(self):
        before_config, before_auth = self.manager.config.read_bytes(), self.manager.auth.read_bytes()
        preview = self.manager.plan("provider", "provider1")
        from agent_switch import codex
        real_write = codex.atomic_write
        failed = False
        def injected(path, data):
            nonlocal failed
            if path == self.manager.config and not failed:
                failed = True
                raise OSError("simulated disk failure")
            real_write(path, data)
        with patch("agent_switch.codex.atomic_write", injected):
            with self.assertRaises(OSError):
                self.manager.activate(preview["plan_id"])
        self.assertEqual(self.manager.config.read_bytes(), before_config)
        self.assertEqual(self.manager.auth.read_bytes(), before_auth)

    def test_keyring_snapshot_is_rejected(self):
        self.manager.config.write_text('cli_auth_credentials_store="keyring"\n', encoding="utf-8")
        with self.assertRaises(ValueError):
            self.manager.save_account("Potentially stale")

    def test_restore_failure_rolls_back_to_state_before_restore(self):
        first = self.manager.activate(self.manager.plan("provider", "provider1")["plan_id"])
        payload = self.store.load_backup(first["backup_id"])
        before_config, before_auth = self.manager.config.read_bytes(), self.manager.auth.read_bytes()
        from agent_switch import codex
        real_write = codex.atomic_write
        failed = False
        def injected(path, data):
            nonlocal failed
            if path == self.manager.auth and not failed:
                failed = True
                raise OSError("simulated restore failure")
            real_write(path, data)
        with patch("agent_switch.codex.atomic_write", injected):
            with self.assertRaises(OSError):
                self.manager.restore_backup(payload)
        self.assertEqual(self.manager.config.read_bytes(), before_config)
        self.assertEqual(self.manager.auth.read_bytes(), before_auth)

    def test_malformed_auth_status_does_not_raise(self):
        self.write_auth({"tokens": ["not", "an", "object"]})
        result = self.manager.status()
        self.assertIsInstance(result, dict)
        self.assertNotEqual(result.get("auth_mode"), "official")

class InstanceGuardTests(TemporaryStoreCase):
    def test_two_instances_are_exclusive_and_close_releases_once(self):
        first, second, third = [InstanceGuard(self.store.root) for _ in range(3)]
        try:
            first.acquire()
            with self.assertRaises(ValueError):
                second.acquire()
            self.assertIsNone(second.stream)
            first.close()
            second.acquire()
            first.close()  # Repeated close must not release the second instance's lock.
            with self.assertRaises(ValueError):
                third.acquire()
            second.close()
            third.acquire()
            self.assertIsNotNone(third.stream)
        finally:
            first.close()
            second.close()
            third.close()

    def test_independent_data_directories_can_run(self):
        other = self.root / "other"
        other.mkdir()
        first, second = InstanceGuard(self.store.root), InstanceGuard(other)
        try:
            first.acquire()
            second.acquire()
            self.assertIsNotNone(first.stream)
            self.assertIsNotNone(second.stream)
        finally:
            first.close()
            second.close()

if __name__ == "__main__":
    unittest.main()
