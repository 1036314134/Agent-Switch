"""Isolated regression checks for credentials, Codex switching and check-ins."""
import base64
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import gzip
import hashlib
import http.client
import json
import os
from pathlib import Path
import tempfile
import threading
import tomllib
import unittest
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfoNotFoundError

from agent_switch.checkin import CheckinManager, zoned_now
from agent_switch.codex import CodexManager, patch_config
from agent_switch.storage import DPAPI, SecretError, Store
from agent_switch.server import Application, make_server
from agent_switch.site_balance import site_balance
from agent_switch.anyrouter import save_balance_session
from agent_switch.instance import InstanceGuard
from agent_switch.network import json_request
from agent_switch.site_balance import site_balance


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
        self.provider = {"id": "provider1", "name": "Fixture", "client": "codex", "protocol": "openai", "model": "third-party-model",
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

    def test_codex_excludes_antigravity_even_when_url_protocol_and_keys_match(self):
        foreign = {**self.provider, "id": "other", "client": "antigravity", "has_key": True}
        self.store.update(lambda s: s['providers'].append(foreign))
        self.store.put_secret('provider:other', self.store.get_secret('provider:provider1'))
        with self.assertRaisesRegex(ValueError, 'Codex'):
            self.manager.plan('provider', 'other')
        with self.assertRaisesRegex(ValueError, 'Codex'):
            self.manager.plan('aggregation', None, {'members': ['other'], 'default_id': 'other'})
        self.store.update(lambda s: s['active'].update(codex={'kind': 'provider', 'id': 'other'}))
        cfg = {'model_provider': 'custom', 'model_providers': {'custom': {
               'base_url': foreign['base_url'], 'experimental_bearer_token': 'upstream-test-secret'}}}
        self.assertEqual(self.manager._current(self.store.read(), cfg, {})['id'], 'provider1')
        cfg['model_providers']['custom'].update(base_url=self.manager.proxy_origin + '/proxy/other/v1',
                                               experimental_bearer_token='local-test-secret')
        self.assertIsNone(self.manager._current(self.store.read(), cfg, {}))

    def test_changed_file_invalidates_preview(self):
        preview = self.manager.plan("provider", "provider1")
        self.manager.config.write_text('model="changed elsewhere"\n', encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "变化"):
            self.manager.activate(preview["plan_id"])
        self.assertEqual(tomllib.loads(self.manager.config.read_text())["model"], "changed elsewhere")
        self.assertEqual(json.loads(self.manager.auth.read_text()), official())

    def test_single_provider_direct_omits_catalog_and_proxy_persists_catalog_across_backups(self):
        self.store.update(lambda state: state["providers"][0].update(extra_models=["model-b", "model-c"]))
        self.store.update(lambda state: state["settings"].update(codex_proxy_enabled=False))
        direct_plan = self.manager.plan("provider", "provider1")
        self.assertEqual(direct_plan["files"], [str(self.manager.config)])
        self.manager.activate(direct_plan["plan_id"])
        direct_config = tomllib.loads(self.manager.config.read_text())
        self.assertNotIn("model_catalog_json", direct_config)
        self.assertEqual(direct_config["model"], "third-party-model")
        self.assertEqual(direct_config["model_reasoning_effort"], "low")
        self.assertFalse((self.store.root / "catalogs").exists())

        self.store.update(lambda state: state["settings"].update(codex_proxy_enabled=True))
        self.manager.activate(self.manager.plan("provider", "provider1")["plan_id"])
        config = tomllib.loads(self.manager.config.read_text())
        catalog_path = Path(config["model_catalog_json"])
        before = catalog_path.read_bytes()
        self.assertEqual([m["slug"] for m in json.loads(before)["models"]], ["third-party-model", "model-b", "model-c"])
        self.assertEqual(config["model"], "third-party-model")
        self.assertNotIn("model_reasoning_effort", config)

        self.store.update(lambda state: state["providers"][0].update(model="model-c", extra_models=["third-party-model"]))
        activation = self.manager.activate(self.manager.plan("provider", "provider1")["plan_id"])
        config = tomllib.loads(self.manager.config.read_text())
        self.assertEqual(config["model"], "model-c")
        self.assertNotEqual(config["model_catalog_json"], str(catalog_path))
        self.assertEqual(catalog_path.read_bytes(), before)
        self.manager.restore_backup(self.store.load_backup(activation['backup_id']))
        self.assertEqual(tomllib.loads(self.manager.config.read_text())["model_catalog_json"], str(catalog_path))

        self.store.update(lambda state: state["settings"].update(codex_proxy_enabled=False))
        self.manager.activate(self.manager.plan("provider", "provider1")["plan_id"])
        cleared = tomllib.loads(self.manager.config.read_text())
        self.assertNotIn("model_catalog_json", cleared)
        self.assertEqual(cleared["model"], "model-c")
        self.assertEqual(cleared["model_reasoning_effort"], "low")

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


class CheckinTests(TemporaryStoreCase):
    def setUp(self):
        super().setUp()
        self.calls, self.routes = [], {}
        owner = self
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def handle_request(self):
                size = int(self.headers.get("Content-Length", "0"))
                data = self.rfile.read(size) if size else b""
                owner.calls.append((self.command, self.path, dict(self.headers), data))
                status, body, headers = owner.routes.get((self.command, urlsplit(self.path).path), (404, {"success": False}, {}))
                content = body if isinstance(body, bytes) else json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(content)))
                for key, value in headers.items():
                    self.send_header(key, value)
                self.end_headers()
                self.wfile.write(content)

            do_GET = do_POST = handle_request
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.worker = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.worker.start()
        self.base = "http://127.0.0.1:" + str(self.httpd.server_port)
        self.manager = CheckinManager(self.store, allow_local=True)

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.worker.join(2)
        super().tearDown()

    def site(self, **extra):
        data = {"name": "Fixture", "base_url": self.base, "adapter": "newapi",
                "credential": "test-only-token", "timezone": "Asia/Shanghai", **extra}
        return self.manager.save_site(data)["site"]

    def route(self, method, path, body, status=200, headers=None):
        self.routes[method, path] = status, body, headers or {}

    def test_newapi_success_then_local_idempotence(self):
        site = self.site()
        self.route("GET", "/api/user/checkin", {"success": True, "data": {"checked_in_today": False}})
        self.route("POST", "/api/user/checkin", {"success": True, "data": {"quota_awarded": 12}})
        first = self.manager.run(site["id"])["results"][0]
        self.assertEqual(first["status"], "success")
        self.assertEqual(first["reward"], 12)
        second = self.manager.run(site["id"])["results"][0]
        self.assertIn("跳过", second["message"])
        self.assertEqual(len(self.calls), 2)
        for _, _, headers, _ in self.calls:
            self.assertEqual(headers["Authorization"], "Bearer test-only-token")
            self.assertNotIn("Cookie", headers)
        self.assertNotIn("test-only-token", json.dumps(self.store.read()))

    def test_balance_queries_only_the_selected_account_and_never_posts(self):
        self.site(adapter="wududu", credential="fixture-first")
        site = self.site(adapter="wududu", auth_mode="bearer", credential="fixture-second", user_id="9", enabled=False)
        self.route("GET", "/api/user/self", {"success": True, "data": {"id": 9, "quota": 0, "used_quota": 300}})
        self.route("GET", "/api/status", {"success": True, "data": {"quota_per_unit": 500000, "quota_display_type": "USD"}})
        result = site_balance(self.store, site["id"], True)
        self.assertEqual((result["status"], result["amount"], result["unit"]), ("ok", 0, "USD"))
        self.assertIsNotNone(datetime.fromisoformat(result["checked_at"]).tzinfo)
        self.assertEqual([(method, path) for method, path, *_ in self.calls],
                         [("GET", "/api/user/self"), ("GET", "/api/status")])
        self.assertEqual(self.calls[0][2]["Authorization"], "Bearer fixture-second")
        self.assertEqual(self.calls[0][2]["New-Api-User"], "9")
        self.assertNotIn("Authorization", self.calls[1][2])
        self.assertFalse(self.store.read()["checkins"])

    def test_balance_keeps_raw_units_and_rejects_mismatched_identity_or_malformed_profile(self):
        site = self.site(user_id="12")
        def query(profile):
            self.route("GET", "/api/user/self", {"success": True, "data": profile})
            return site_balance(self.store, site["id"], True)
        result = query({"id": "12", "quota": -15})
        self.assertEqual((result["amount"], result["unit"]), (-15, "站内额度"))
        self.assertEqual(query({"id": 13, "quota": 90})["status"], "manual_required")
        for quota in (True, None, "0", float("inf")):
            self.assertEqual(query({"id": 12, "quota": quota})["status"], "unavailable")

    def test_balance_does_not_follow_a_replaced_account_or_regress_an_observation(self):
        site = self.site()

        def replace_account(*args):
            self.manager.save_site({**site, "credential": "replacement-token", "user_id": "76"})
            return {"status": "ok", "amount": 10, "unit": "USD", "checked_at": "2026-10-01T08:00:00Z"}

        with patch("agent_switch.site_balance._live", side_effect=replace_account):
            result = site_balance(self.store, site["id"], True)
        self.assertEqual(result["status"], "unavailable")
        self.assertNotIn("amount", result)
        self.assertNotIn("last_balance", self.store.read()["sites"][0])
        latest = {"amount": 0, "unit": "USD", "checked_at": "2026-10-02T08:00:00Z"}
        older = {"amount": 5, "unit": "USD", "checked_at": "2026-10-01T08:00:00Z"}
        with patch("agent_switch.site_balance._live", side_effect=[
                {"status": "ok", **latest}, {"status": "ok", **older}]):
            site_balance(self.store, site["id"], True)
            site_balance(self.store, site["id"], True)
        self.assertEqual(self.store.read()["sites"][0]["last_balance"], latest)
        self.assertFalse(self.store.read()["checkins"])

    def test_balance_redirect_does_not_forward_token_or_mark_as_signed(self):
        site = self.site()
        self.route("GET", "/api/user/self", {}, status=307, headers={"Location": self.base + "/trap"})
        self.assertEqual(site_balance(self.store, site["id"], True)["status"], "unavailable")
        self.assertEqual([row[1] for row in self.calls], ["/api/user/self"])
        self.assertFalse(self.store.read()["checkins"])

    def test_custom_anyrouter_password_balance_authenticates_once_and_only_reads_profile(self):
        site = self.site(adapter="anyrouter", auth_mode="password", username="alice", password="fixture-pass")
        login = {"success": True, "data": {"username": "alice", "id": 19}}
        self.route("POST", "/api/user/login", login, headers={"Set-Cookie": "session=local-fixture; Path=/"})
        self.route("GET", "/api/user/self", {"success": True, "data": {"id": 19, "username": "alice", "quota": 420}})
        self.route("GET", "/api/status", {"success": True, "data": {"quota_display_type": "USD", "quota_per_unit": 100}})
        balance = site_balance(self.store, site["id"], True)
        self.assertEqual((balance["status"], balance["amount"]), ("ok", 4.2))
        self.assertEqual([(m, p) for m, p, *_ in self.calls],
                         [("POST", "/api/user/login"), ("GET", "/api/user/self"), ("GET", "/api/status")])
        self.assertEqual(self.calls[1][2]["Cookie"], "session=local-fixture")
        self.assertEqual(self.calls[1][2]["New-Api-User"], "19")
        self.assertFalse(self.store.read()["checkins"])
        self.calls.clear()
        self.route("POST", "/api/user/login", {}, status=307, headers={"Location": self.base + "/trap"})
        self.assertEqual(site_balance(self.store, site["id"], True)["status"], "manual_required")
        self.assertEqual([(m, p) for m, p, *_ in self.calls], [("POST", "/api/user/login")])

    def test_anyrouter_balance_reuses_verified_session_and_drops_it_when_account_changes(self):
        site = self.site(base_url="https://anyrouter.top", adapter="anyrouter", auth_mode="password",
                         username="alice", password="fixture-pass")
        cookie = {"name": "session", "value": "local-fixture", "domain": "anyrouter.top", "path": "/"}
        session = {"user_id": "4", "username": "alice", "cookies": [cookie]}
        observed = {"status": "observed", "claim": "accepted", "balance": 34, "historicUsage": 2,
                    "username": "alice", "user_id": "4", "balance_session": session}
        stop = threading.Event()
        with patch("agent_switch.anyrouter._login", return_value=observed) as browser:
            first = site_balance(self.store, site["id"], cancel_event=stop)
        self.assertEqual((first["status"], first["amount"]), ("ok", 34))
        browser.assert_called_once_with("alice", "fixture-pass", balance_only=True, cancel_event=stop)
        self.assertFalse(self.store.read()["checkins"])
        # The previous release recorded this observation on a password check-in.
        # The updated official site only accepts a verified token check-in.
        record = {"anyrouter_account": hashlib.sha256(b"https://anyrouter.top\nalice").hexdigest(),
                  "timestamp": datetime.now(timezone.utc).isoformat(), "balance": 34}
        self.store.update(lambda state: state["checkins"].append(record))
        self.assertNotIn("local-fixture", json.dumps(record) + json.dumps(self.store.read()))
        secret = self.store.get_secret("site:" + site["id"])
        self.assertEqual(secret["balance_session"], session)
        with patch("agent_switch.site_balance.json_request", side_effect=[
            {"success": True, "data": {"id": 4, "username": "alice", "quota": 78000}},
            {"success": True, "data": {"quota_per_unit": 100, "display_in_currency": True}},
        ]) as fetch:
            result = site_balance(self.store, site["id"])
        self.assertEqual((result["amount"], result["unit"]), (780, "USD"))
        self.assertEqual(fetch.call_args_list[0].kwargs["headers"], {"Cookie": "session=local-fixture", "New-API-User": "4"})
        with patch("agent_switch.site_balance.json_request", return_value={"_status": 403}), \
                patch("agent_switch.anyrouter._login", return_value={"status": "manual_required"}):
            historical = site_balance(self.store, site["id"])
        self.assertEqual((historical["status"], historical["amount"]), ("historical", 34))
        self.manager.save_site({**site, "username": "bob", "password": "new-fixture"})
        save_balance_session(self.store, site, secret, session)
        self.assertNotIn("balance_session", self.store.get_secret("site:" + site["id"]))
        with patch("agent_switch.anyrouter._login", return_value={"status": "manual_required"}):
            self.assertEqual(site_balance(self.store, site["id"])["status"], "manual_required")

    def test_external_script_balance_reads_each_accounts_own_latest_observation(self):
        path = self.root / "run.cjs"
        path.write_text("// anyrouter.top verifiedCreditCount", encoding="utf-8")
        old = {"id": "legacy", "name": "Legacy", "adapter": "anyrouter-script", "auth_mode": "script",
               "base_url": "https://anyrouter.top", "script_path": str(path)}
        self.store.update(lambda state: state["sites"].append(old))
        site = self.manager.save_site(old)["site"]
        self.assertEqual(site_balance(self.store, site["id"], True)["status"], "unavailable")
        def row(name, date, amount):
            return {"username": name, "checkedAtUtc": date + "T08:00:00+00:00", "login": "success", "balance": amount}
        days = {"earlier": {"accounts": {"a": row("a", "2026-10-01", 50), "b": row("b", "2026-10-01", 3)}},
                "later": {"accounts": {"a": row("a", "2026-10-02", 8), "b": row("wrong", "2026-10-02", 100)}}}
        path.with_name("anyrouter-local-daily-log.json").write_text(json.dumps(days), encoding="utf-8")
        result = site_balance(self.store, site["id"], True)
        self.assertEqual(result["status"], "historical")
        self.assertEqual([(v["name"], v["amount"]) for v in result["accounts"]], [("a", 8), ("b", 3)])
        self.assertFalse(self.calls)

    def test_chatflows_uses_official_status_on_both_sides_of_noon_and_in_batch(self):
        site = self.manager.save_site({"adapter": "chatflows", "auth_mode": "bearer", "name": "ChatFlows",
                                       "credential": "fixture-session", "timezone": "UTC",
                                       "checkin_path": "/api/user/checkin"})["site"]
        self.assertEqual((site["base_url"], site["checkin_path"], site["timezone"]),
                         ("https://ai.chatflowsai.com", "/api/checkin", "Asia/Shanghai"))
        before = zoned_now("Asia/Shanghai", datetime(2026, 11, 29, 3, 59, tzinfo=timezone.utc))
        after = zoned_now("Asia/Shanghai", datetime(2026, 11, 29, 4, 0, tzinfo=timezone.utc))
        with patch("agent_switch.checkin.zoned_now", side_effect=[before, after, after]), \
                patch("agent_switch.chatflows.checkin") as check:
            check.side_effect = [{"status": s, "message": "fixture", "reward": None}
                                 for s in ("already", "success", "already")]
            first = self.manager.run(site["id"])["results"][0]
            second = self.manager.run(all_sites=True)["results"][0]
            third = self.manager.run(site["id"])["results"][0]
        self.assertEqual([(r["day"], r["status"]) for r in (first, second, third)],
                         [("2026-11-28", "already"), ("2026-11-29", "success"), ("2026-11-29", "already")])
        self.assertEqual(check.call_count, 3)
        self.assertNotIn("fixture-session", json.dumps(self.store.read()))

    def test_chatflows_credentials_remain_bound_to_login_and_origin(self):
        fields = {"adapter": "chatflows", "name": "ChatFlows", "username": "alice@example.test",
                  "password": "fixture-password"}
        site = self.manager.save_site(fields)["site"]
        self.assertEqual(site["auth_mode"], "password")
        secret = self.store.get_secret("site:" + site["id"])
        self.assertEqual(secret, {"username": fields["username"], "password": fields["password"]})
        self.assertNotIn(fields["username"], json.dumps(self.store.read()))
        for edit in ({"base_url": self.base}, {"base_url": "https://ai.chatflowsai.com.example.test"},
                     {"auth_mode": "cookie"}, {"auth_mode": "bearer"}, {"username": "bob@example.test"}):
            with self.subTest(edit=edit), self.assertRaises(ValueError):
                self.manager.save_site({"id": site["id"], "name": "ChatFlows", **edit})
        self.assertEqual(self.store.get_secret("site:" + site["id"]), secret)

    def test_retired_browser_modes_are_rejected_on_save(self):
        for adapter in ("chatflows", "check_in", "newapi", "wududu", "sign_in"):
            for mode in ("chrome", "cookie"):
                with self.subTest(adapter=adapter, mode=mode), self.assertRaises(ValueError):
                    self.manager.save_site({"name": "Fixture", "adapter": adapter, "auth_mode": mode,
                                            "base_url": "https://daily.example.test", "credential": "session=fixture"})
        self.assertFalse(self.store.read()["sites"])

    def test_legacy_cookie_is_never_forwarded_as_a_token(self):
        site = self.site(credential="session=legacy-fixture")
        self.store.update(lambda state: state["sites"][0].update(auth_mode="cookie"))
        result, = self.manager.run(all_sites=True, start_if=lambda: True)["results"]
        self.assertIn(result["status"], ("error", "manual_required"))
        self.assertNotIn("amount", site_balance(self.store, site["id"], allow_local=True))
        self.assertFalse(self.calls)
        self.assertNotIn("session=legacy-fixture", json.dumps(self.store.read()))

    def test_daily_formats_default_to_password_and_keep_site_specific_paths(self):
        saved = [self.manager.save_site({"name": "Daily", "adapter": adapter, "username": "alice@example.test",
                                         "password": "test-only", **extra})["site"]
                 for adapter, extra in (("chatflows", {}), ("check_in", {}),
                                        ("chatflows", {"base_url": "https://daily.example.test/"}))]
        self.assertTrue(all(site["auth_mode"] == "password" and site["has_credential"] for site in saved))
        self.assertEqual(saved[1]["base_url"], "https://gogo.aiqingxiang.xyz")
        self.assertEqual(saved[1]["page_path"], "/check-in")
        self.assertEqual(saved[2]["page_path"], "/custom/daily-checkin")
        with patch("agent_switch.chatflows.checkin", return_value={"status": "already"}) as run:
            self.manager.run(all_sites=True, start_if=lambda: True)
        self.assertEqual([c.args[0]["base_url"] for c in run.call_args_list], [s["base_url"] for s in saved])
        self.assertEqual([c.args[1]["username"] for c in run.call_args_list], ["alice@example.test"] * len(saved))

    def test_daily_check_in_status_balance_reward_and_repeat(self):
        site = self.site(adapter="check_in", auth_mode="bearer", credential="daily-test")
        status, claim = "/api/v1/check-in/status", "/api/v1/check-in"
        self.assertEqual((site["status_path"], site["checkin_path"], site["reset_time"]), (status, claim, "00:00"))
        data = {"enabled": True, "checked_in_today": False, "balance": 9.25}
        self.route("GET", status, {"code": 0, "data": data})
        self.route("POST", claim, {"code": 0, "data": {"reward_amount": "0.75"}})
        self.assertEqual(site_balance(self.store, site["id"], allow_local=True)["amount"], 9.25)
        cached = self.store.read()["sites"][0]["last_balance"]
        self.assertEqual((cached["amount"], cached["unit"]), (9.25, "站内额度"))
        self.assertIsNotNone(datetime.fromisoformat(cached["checked_at"]).tzinfo)
        self.assertFalse(self.store.read()["checkins"])
        result, = self.manager.run(site["id"])["results"]
        self.assertEqual((result["status"], result["reward"]), ("success", 0.75))
        self.route("GET", status, {"code": 0, "data": {**data, "checked_in_today": True}})
        self.assertEqual(self.manager.run(site["id"])["results"][0]["status"], "already")
        self.assertEqual([(m, p) for m, p, _, _ in self.calls],
                         [("GET", status), ("GET", status), ("POST", claim), ("GET", status)])
        for _, _, headers, body in self.calls:
            self.assertEqual(headers["Authorization"], "Bearer daily-test")
            self.assertEqual(body, b"")
        self.assertNotIn("daily-test", json.dumps(self.store.read()))

    def test_daily_skips_claim_when_status_unknown_or_feature_off(self):
        site = self.site(adapter="check_in", auth_mode="bearer", credential="daily-test")
        for payload in ({"enabled": False, "checked_in_today": False}, {"enabled": True},
                        {"enabled": True, "checked_in_today": "false"}, {"can_checkin": True}):
            self.route("GET", site["status_path"], {"code": 0, "data": payload})
            self.assertEqual(self.manager.run(site["id"])["results"][0]["status"], "unverified")
        self.assertEqual([m for m, *_ in self.calls], ["GET"] * 4)

    def test_custom_daily_paths_and_credential_binding(self):
        site = self.site(adapter="chatflows", auth_mode="bearer", credential="daily-test",
                         status_path="/api/daily/status", checkin_path="/api/daily/claim", reset_time="03:30")
        self.route("GET", "/api/daily/status", {"code": 0, "data": {"can_checkin": True}})
        self.route("POST", "/api/daily/claim", {"code": 0, "data": {"amount": 2}})
        self.assertEqual(self.manager.run(site["id"])["results"][0]["reward"], 2)
        for field, value in (("status_path", "//another.test/api"), ("checkin_path", "/api/../admin"),
                             ("page_path", "https://another.test/"), ("reset_time", "24:00"),
                             ("base_url", "https://another.test")):
            with self.subTest(field=field), self.assertRaises(ValueError):
                self.manager.save_site({**site, field: value})
        secret = self.store.get_secret("site:" + site["id"])
        self.assertEqual(secret["origin"], self.base)
        change = {**site, "base_url": "https://another.test", "credential": "new-token"}
        with patch.object(self.store, "update", side_effect=OSError("write failed")), self.assertRaises(OSError):
            self.manager.save_site(change)
        self.assertEqual(self.store.get_secret("site:" + site["id"]), secret)
        updated = self.manager.save_site(change)["site"]
        self.assertNotEqual(updated["account_revision"], site.get("account_revision"))
        self.assertEqual(self.store.get_secret("site:" + site["id"])["origin"], updated["base_url"])
        self.assertEqual(len(self.calls), 2)

    def test_direct_sign_in_submits_once_without_status_and_skips_local_repeat(self):
        site = self.site(adapter="sign_in")
        self.route("POST", "/api/user/sign_in", {"success": True, "data": {"quota": 7}})
        for _ in range(2):
            self.assertEqual(self.manager.run(site["id"])["results"][0]["reward"], 7)
        self.assertEqual([(m, p) for m, p, _, _ in self.calls], [("POST", "/api/user/sign_in")])
        self.assertEqual(self.calls[0][2]["Authorization"], "Bearer test-only-token")

    def test_chatflows_mode_changes_never_forward_old_credentials(self):
        fields = {"adapter": "chatflows", "name": "Fixture", "auth_mode": "bearer", "credential": "old-token"}
        site = self.manager.save_site(fields)["site"]
        for mode in ("chrome", "cookie"):
            with self.subTest(mode=mode), self.assertRaises(ValueError):
                self.manager.save_site({**site, "auth_mode": mode, "credential": "fixture"})
        self.assertEqual(self.store.get_secret("site:" + site["id"]), {"credential": "old-token"})
        changed = self.manager.save_site({**site, "auth_mode": "password", "username": "alice@example.test",
                                          "password": "test-password"})["site"]
        self.assertEqual(self.store.get_secret("site:" + site["id"]),
                         {"username": "alice@example.test", "password": "test-password"})
        with self.assertRaises(ValueError):
            self.manager.save_site({**changed, "auth_mode": "bearer"})

    def test_chatflows_balance_batch_claim_and_repeat_over_http(self):
        login = "/api/v1/auth/login"
        status = "/api/checkin/status"
        claim = "/api/checkin"
        email = "campus@example.test"
        self.route("POST", login, {"code": 0, "data": {"access_token": "test-token", "user": {"email": email}}})
        self.route("GET", status, {"code": 0, "data": {"balance": 2.5, "can_checkin": True}})
        self.route("POST", claim, {"code": 0, "data": {"amount": 50}})
        with patch("agent_switch.chatflows.ORIGIN", self.base):
            site = self.manager.save_site({"adapter": "chatflows", "name": "ChatFlows", "username": email,
                                           "password": "test-password"})["site"]
            live = site_balance(self.store, site["id"], allow_local=True)
            self.assertEqual((live["status"], live["amount"], live["unit"]), ("ok", 2.5, "站内额度"))
            self.assertFalse(self.store.read()["checkins"])
            claimed, = self.manager.run(all_sites=True)["results"]
            self.assertEqual((claimed["status"], claimed["reward"]), ("success", 50))
            self.route("GET", status, {"code": 0, "data": {"balance": 52.5, "can_checkin": False}})
            already, = self.manager.run(site["id"])["results"]
            self.assertEqual(already["status"], "already")
        self.assertEqual([(method, path) for method, path, _, _ in self.calls], [
            ("POST", login), ("GET", status), ("POST", login), ("GET", status), ("POST", claim),
            ("POST", login), ("GET", status)])
        for _, path, headers, body in self.calls:
            if path == login:
                self.assertEqual(json.loads(body), {"email": email, "password": "test-password"})
            else:
                self.assertEqual(headers["Authorization"], "Bearer test-token")
                self.assertEqual(body, b"")

    def test_script_is_not_a_new_site_type(self):
        with self.assertRaisesRegex(ValueError, "选择 AnyRouter"):
            self.site(adapter="anyrouter-script", auth_mode="script")
        existing = self.site()
        with self.assertRaisesRegex(ValueError, "选择 AnyRouter"):
            self.manager.save_site({**existing, "adapter": "anyrouter-script", "auth_mode": "script"})

    def test_compressed_account_response_is_bounded_after_decoding(self):
        for body, expected in ((gzip.compress(b'{"success":true}'), {"success": True}),
                               (gzip.compress(b'a' * (1024 * 1024 + 1)), {"_error": "response_too_large"}),
                               (b'truncated', {"_error": "invalid_response"})):
            with self.subTest(expected=expected):
                self.route("GET", "/api/status", body, headers={"Content-Encoding": "gzip"})
                self.assertEqual(json_request(self.base + "/api/status"), expected)

    def test_http_protocol_errors_have_a_redacted_connection_error(self):
        opener = MagicMock()
        response = opener.open.return_value.__enter__.return_value
        for error in (http.client.IncompleteRead(b"fixture-only", 8), http.client.HTTPException()):
            with self.subTest(error=type(error).__name__):
                response.read.side_effect = error
                with self.assertRaisesRegex(ValueError, r"^无法连接服务商或读取响应中断。$"):
                    json_request(self.base + "/api/status", opener=opener)

    def test_newapi_nested_stats_already_does_not_post(self):
        site = self.site()
        self.route("GET", "/api/user/checkin", {"success": True, "data": {"stats": {"checked_in_today": True}}})
        result = self.manager.run(site["id"])["results"][0]
        self.assertEqual(result["status"], "already")
        self.assertEqual([row[0] for row in self.calls], ["GET"])

    def test_get_challenge_does_not_submit_checkin(self):
        site = self.site()
        self.route("GET", "/api/user/checkin", {"success": False, "message": "captcha required"})
        self.route("POST", "/api/user/checkin", {"success": True})
        result = self.manager.run(site["id"])["results"][0]
        self.assertEqual(result["status"], "manual_required")
        self.assertEqual([row[0] for row in self.calls], ["GET"])

    def test_html_challenge_is_manual(self):
        site = self.site()
        self.route("GET", "/api/user/checkin", b"<html>Verify human</html>")
        self.assertEqual(self.manager.run(site["id"])["results"][0]["status"], "manual_required")
        self.assertEqual(len(self.calls), 1)

    def test_redirect_does_not_forward_credentials(self):
        site = self.site()
        self.route("GET", "/api/user/checkin", {}, status=302, headers={"Location": self.base + "/other"})
        self.route("GET", "/other", {"success": True})
        result = self.manager.run(site["id"])["results"][0]
        self.assertEqual(result["status"], "error")
        self.assertEqual(len(self.calls), 1)

    def test_anyrouter_login_success_is_not_checkin_success(self):
        site = self.site(adapter="anyrouter", auth_mode="password", username="alice", password="fixture-password")
        self.route("POST", "/api/user/login", {"success": True, "data": {"username": "alice", "id": 3}},
                   headers={"Set-Cookie": "session=logged-in; Path=/"})
        self.route("POST", "/api/user/sign_in", {"success": False, "message": "not credited"})
        result = self.manager.run(site["id"])["results"][0]
        self.assertEqual(result["status"], "unverified")
        self.assertEqual(len(self.calls), 2)
        self.assertIn("session=logged-in", self.calls[1][2]["Cookie"])
        self.assertEqual(self.calls[1][2]["New-Api-User"], "3")

    def test_official_anyrouter_migrates_and_checks_each_enabled_account_despite_old_history(self):
        sites = [self.site(adapter="anyrouter", base_url="https://anyrouter.top", auth_mode="password",
                           username=name, password="test-only", enabled=name != "disabled")
                 for name in ("alice", "bob", "disabled")]
        self.assertEqual(self.manager.run(sites[0]["id"])["results"][0]["status"], "manual_required")
        for site in sites:
            self.manager.save_site({**site, "auth_mode": "bearer", "credential": "fixture-" + site["id"]})
        old_record = {"site_id": sites[0]["id"], "day": "2026-11-30", "status": "success",
                      "message": "Legacy login reward"}
        self.store.update(lambda s: s["checkins"].append(old_record))
        instant = datetime(2026, 11, 30, 10, 0, tzinfo=timezone.utc)
        replies = [{"status": "success", "anyrouter_user_id": str(i), "reward": i,
                    "message": "Confirmed by test site"} for i in (21, 22)]
        with patch("agent_switch.anyrouter.token_action", side_effect=replies) as action, \
                patch("agent_switch.checkin.zoned_now", return_value=instant):
            results = self.manager.run(all_sites=True)["results"]
        self.assertEqual([r["site_id"] for r in results], [s["id"] for s in sites[:2]])
        self.assertEqual([c.args[1]["username"] for c in action.call_args_list], ["alice", "bob"])
        self.assertEqual([c.args[1]["password"] for c in action.call_args_list], ["test-only"] * 2)
        self.assertEqual([c.kwargs["day"] for c in action.call_args_list], ["2026-11-30"] * 2)
        self.assertEqual([s["user_id"] for s in self.store.read()["sites"]], ["21", "22", ""])
        self.assertTrue(all(s["checkin_path"] == "/api/user/checkin" for s in self.store.read()["sites"]))
        self.assertNotIn("test-only", json.dumps(self.store.read()))
        self.assertFalse(self.calls)

    def test_one_broken_account_vault_does_not_abort_the_batch(self):
        broken = self.site()
        working = self.site()
        self.store._secret_path('site:' + broken['id']).write_bytes(b'broken-fixture')
        self.route("GET", "/api/user/checkin", {"success": True, "data": {"checked_in_today": True}})
        results = self.manager.run(all_sites=True)["results"]
        self.assertEqual([(r["site_id"], r["status"]) for r in results],
                         [(broken["id"], "error"), (working["id"], "already")])
        self.assertEqual(len(self.calls), 1)

    def test_anyrouter_login_identity_mismatch_stops(self):
        site = self.site(adapter="anyrouter", auth_mode="password", username="alice", password="fixture-password")
        self.route("POST", "/api/user/login", {"success": True, "data": {"username": "bob", "id": 3}})
        self.assertEqual(self.manager.run(site["id"])["results"][0]["status"], "error")
        self.assertEqual(len(self.calls), 1)

    def test_changing_site_origin_requires_new_credentials(self):
        site = self.site()
        with self.assertRaises(ValueError):
            self.manager.save_site({**site, "base_url": "http://127.0.0.1:9"})
        self.assertEqual(self.store.read()["sites"][0]["base_url"], self.base)

    def test_plain_http_is_rejected_without_test_override(self):
        real_manager = CheckinManager(self.store)
        with self.assertRaises(ValueError):
            real_manager.save_site({"name": "Fixture", "base_url": self.base, "credential": "fixture"})

    def test_malformed_newapi_stats_does_not_break_batch(self):
        site = self.site()
        self.route("GET", "/api/user/checkin", {"success": True, "data": {"stats": ["unexpected"]}})
        self.route("POST", "/api/user/checkin", {"success": False, "message": "unverified"})
        result = self.manager.run(site["id"])["results"][0]
        self.assertIn(result["status"], {"error", "unverified"})

    def test_malformed_anyrouter_login_does_not_break_batch(self):
        site = self.site(adapter="anyrouter", auth_mode="password", username="alice", password="fixture-password")
        self.route("POST", "/api/user/login", {"success": True, "data": ["unexpected"]})
        result = self.manager.run(site["id"])["results"][0]
        self.assertIn(result["status"], {"error", "unverified"})
        self.assertEqual(len(self.calls), 1)

    def test_checkin_month_uses_each_site_timezone(self):
        instant = datetime(2026, 12, 1, 1, 0, tzinfo=timezone.utc)
        self.route("GET", "/api/user/checkin", {"success": True, "data": {"stats": {"checked_in_today": True}}})
        cases = [("Asia/Shanghai", "2026-12", "2026-12-01"),
                 ("America/Los_Angeles", "2026-11", "2026-11-30")]
        for zone, expected_month, expected_day in cases:
            with self.subTest(timezone=zone):
                site = self.site(timezone=zone, adapter="wududu")
                with patch("agent_switch.checkin.zoned_now", side_effect=lambda name: zoned_now(name, instant)):
                    result = self.manager.run(site["id"])["results"][0]
                request = self.calls[-1]
                self.assertEqual(request[0], "GET")
                self.assertEqual(parse_qs(urlsplit(request[1]).query), {"month": [expected_month]})
                self.assertEqual(result["day"], expected_day)
                self.assertEqual(result["status"], "already")

    def test_nonfinite_reward_is_unknown_and_does_not_break_record(self):
        self.route("GET", "/api/user/checkin", {"success": True, "data": {"stats": {"checked_in_today": False}}})
        for reward in (float("nan"), float("inf"), -1):
            with self.subTest(reward=str(reward)):
                site = self.site()
                self.route("POST", "/api/user/checkin", {"success": True, "data": {"quota_awarded": reward}})
                result = self.manager.run(site["id"])["results"][0]
                self.assertEqual(result["status"], "success")
                self.assertIsNone(result["reward"])
        json.dumps(self.store.read(), allow_nan=False)

    def test_malformed_stats_does_not_prevent_following_site(self):
        first = self.site(name="Malformed stats", checkin_path="/api/user/first")
        second = self.site(name="Valid site", checkin_path="/api/user/second")
        self.route("GET", "/api/user/first", {"success": True, "data": {"stats": ["unexpected"]}})
        self.route("POST", "/api/user/first", {"success": False, "message": "unverified"})
        self.route("GET", "/api/user/second", {"success": True, "data": {"stats": {"checked_in_today": True}}})
        records = self.manager.run(all_sites=True)["results"]
        self.assertEqual([row["site_id"] for row in records], [first["id"], second["id"]])
        self.assertIn(records[0]["status"], {"error", "unverified"})
        self.assertEqual(records[1]["status"], "already")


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


class TimezoneTests(unittest.TestCase):
    def test_day_boundary_is_per_site(self):
        instant = datetime(2026, 11, 25, 1, 0, tzinfo=timezone.utc)
        self.assertEqual(zoned_now("Asia/Shanghai", instant).date().isoformat(), "2026-11-25")
        self.assertEqual(zoned_now("America/Los_Angeles", instant).date().isoformat(), "2026-11-24")

    def test_windows_fallback_dst_transition(self):
        with patch("agent_switch.checkin.ZoneInfo", side_effect=ZoneInfoNotFoundError):
            before = zoned_now("America/Los_Angeles", datetime(2026, 3, 8, 9, 59, tzinfo=timezone.utc))
            after = zoned_now("America/Los_Angeles", datetime(2026, 3, 8, 10, 0, tzinfo=timezone.utc))
            self.assertEqual((before.hour, before.minute), (1, 59))
            self.assertEqual((after.hour, after.minute), (3, 0))
            november = zoned_now("America/Los_Angeles", datetime(2026, 11, 1, 9, 0, tzinfo=timezone.utc))
            self.assertEqual(november.hour, 1)
            with self.assertRaises(ValueError):
                zoned_now("Unknown/Timezone", datetime(2026, 1, 1, tzinfo=timezone.utc))


class DashboardTests(TemporaryStoreCase):
    def setUp(self):
        super().setUp()
        self.app = Application(self.store, "http://127.0.0.1:0", codex_home=self.root / "codex", allow_local_upstream=True)
        self.httpd = make_server(self.app, 0)
        self.app.origin = "http://127.0.0.1:" + str(self.httpd.server_port)
        self.worker = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.worker.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.worker.join(2)
        super().tearDown()

    def request(self, path="/api/backups", method="GET", body=None, **overrides):
        connection = http.client.HTTPConnection("127.0.0.1", self.httpd.server_port, timeout=5)
        headers = {"X-Agent-Switch-Token": self.app.token, **overrides}
        if body is not None:
            headers.setdefault("Content-Type", "application/json")
        connection.request(method, path, body=body, headers=headers)
        response = connection.getresponse()
        payload = response.read()
        status = response.status
        connection.close()
        return status, json.loads(payload)

    def test_api_rejects_wrong_token(self):
        status, _ = self.request(**{"X-Agent-Switch-Token": "wrong"})
        self.assertEqual(status, 401)

    def test_api_rejects_cross_origin_and_host(self):
        for headers in ({"Origin": "https://malicious.invalid"}, {"Host": "malicious.invalid"}):
            status, _ = self.request(**headers)
            self.assertEqual(status, 403)

    def test_backups_do_not_return_encrypted_payload_or_secret(self):
        self.store.backup("codex", {"auth": "fixture-super-secret"})
        status, payload = self.request()
        self.assertEqual(status, 200)
        self.assertNotIn("fixture-super-secret", json.dumps(payload))
        self.assertEqual(len(payload["backups"]), 1)
        self.assertNotIn("payload", payload["backups"][0])

    def test_api_rejects_non_json_and_invalid_json(self):
        status, _ = self.request("/api/settings/save", "POST", "{}", **{"Content-Type": "text/plain"})
        self.assertEqual(status, 415)
        status, payload = self.request("/api/settings/save", "POST", "{bad-sensitive-test-text")
        self.assertEqual(status, 400)
        self.assertNotIn("sensitive-test-text", json.dumps(payload))

    def test_provider_edit_origin_requires_new_key(self):
        saved = self.app.save_provider({"name": "Fixture", "client": "codex", "base_url": "https://example.test/v1", "protocol": "openai",
                                        "model": "test-model", "api_key": "fixture-key"})["provider"]
        with self.assertRaises(ValueError):
            self.app.save_provider({**saved, "base_url": "https://other.test/v1"})
        self.assertEqual(self.store.read()["providers"][0]["base_url"], "https://example.test/v1")

    def test_provider_rejects_invalid_prices_and_header_injection(self):
        data = {"name": "Fixture", "client": "codex", "base_url": "https://example.test/v1", "protocol": "openai",
                "model": "test-model", "api_key": "fixture-key"}
        with self.assertRaises(ValueError):
            self.app.save_provider({**data, "prices": {"input": float("nan")}})
        with self.assertRaises(ValueError):
            self.app.save_provider({**data, "api_key": "fixture\r\nInjected: value"})
        self.assertFalse(self.store.read()["providers"])


if __name__ == "__main__":
    unittest.main()
