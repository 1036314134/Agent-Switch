import base64
import copy
import json
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from agent_switch.antigravity import AntigravityManager, CREDENTIAL_TARGET, session_identity
from agent_switch.storage import Store


def credential(email="alice@example.test", token="fixture-token"):
    raw = json.dumps({"id_token_email": email, "access_token": token, "refresh_token": "refresh-fixture"}).encode()
    return {"blob_b64": base64.b64encode(raw).decode(), "username": "antigravity", "persist": 2,
            "comment": "fixture", "attributes": []}


class FakeCredentials:
    supported = True

    def __init__(self):
        self.value = credential()
        self.writes = []
        self.corrupt_next = False

    def read(self):
        return copy.deepcopy(self.value)

    def write(self, value):
        self.writes.append(copy.deepcopy(value))
        self.value = credential("broken@example.test") if self.corrupt_next else copy.deepcopy(value)
        self.corrupt_next = False


class FakeStore:
    check_backup_relay = Store.check_backup_relay

    def __init__(self, root):
        self.root = root
        self.lock = threading.RLock()
        self.state = {"antigravity_accounts": [], "providers": [], "active": {}}
        self.secrets, self.backups = {}, []

    def read(self):
        return copy.deepcopy(self.state)

    def update(self, mutator):
        mutator(self.state)
        return self.read()

    def put_secret(self, key, value):
        self.secrets[key] = copy.deepcopy(value)

    def get_secret(self, key):
        return copy.deepcopy(self.secrets.get(key))

    def backup(self, kind, payload):
        self.backups.append({"kind": kind, "payload": copy.deepcopy(payload)})
        return str(len(self.backups))

    def load_backup(self, bid):
        return copy.deepcopy(self.backups[int(bid) - 1]["payload"])


class AntigravityTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.store = FakeStore(self.root / "state")
        self.credentials = FakeCredentials()
        self.launches = []
        self.running = []
        self.exe = self.root / "agy.exe"
        self.exe.write_bytes(b"test fixture, never executed")
        self.env = {"PATH": "", "LOCALAPPDATA": str(self.root / "local"),
                    "GEMINI_API_KEY": "inherited-sensitive", "GOOGLE_GEMINI_BASE_URL": "https://old.invalid",
                    "CLOUD_CODE_URL": "https://old.invalid", "CUSTOM_VAR": "keep", "PROGRAMDATA": str(self.root / "admin")}
        self.manager = AntigravityManager(self.store, "http://127.0.0.1:8787", credential_store=self.credentials,
                                          launcher=self.launch, process_checker=lambda: self.running,
                                          environment=self.env, home=self.root, version_reader=lambda _: "2.35.2")

    def tearDown(self):
        self.temp.cleanup()

    def launch(self, args, **kwargs):
        self.launches.append((args, kwargs))
        return SimpleNamespace(pid=1234)

    def add_provider(self, **extra):
        provider = {"id": "provider1", "name": "test", "client": "antigravity", "protocol": "gemini", "model": "gemini-test",
                    "effort": "high", "base_url": "https://fixture.example/v1", **extra}
        self.store.state["providers"].append(provider)
        self.store.put_secret("provider:provider1", {"api_key": "upstream-secret", "proxy_key": "local-secret"})
        return provider

    def accounts(self):
        alice = self.manager.save_account("Alice")["account"]
        self.credentials.value = credential("bob@example.test")
        bob = self.manager.save_account("Bob")["account"]
        return alice, bob

    def test_supported_session_envelopes(self):
        current = credential()
        self.assertEqual(session_identity(current), "alice@example.test")
        raw = base64.b64decode(current["blob_b64"])
        for wrapped in (base64.b64encode(raw), b"go-keyring-base64:" + base64.b64encode(raw)):
            self.assertEqual(session_identity({"blob_b64": base64.b64encode(wrapped).decode()}), "alice@example.test")

    def test_unknown_session_is_rejected(self):
        for raw in (b"not-json", b'[]', b'{"id_token_email":"alice@example.test"}', b'{"id_token_email":"bad","token":"x"}'):
            with self.assertRaises(ValueError):
                session_identity({"blob_b64": base64.b64encode(raw).decode()})

    def test_save_keeps_secrets_out_of_public_state(self):
        saved = self.manager.save_account("Alice")
        self.assertTrue(saved["created"])
        public = json.dumps([self.store.state, saved, self.manager.status()])
        self.assertNotIn("fixture-token", public)
        self.assertNotIn("blob_b64", public)
        self.assertEqual(len(self.store.secrets), 1)
        self.assertFalse(self.credentials.writes)

    def test_save_refreshes_identity_and_rejects_name_collision(self):
        first = self.manager.save_account("Alice")["account"]
        self.credentials.value = credential(token="rotated")
        saved = self.manager.save_account("Alice latest")
        self.assertFalse(saved["created"])
        self.assertEqual(saved["account"]["id"], first["id"])
        self.credentials.value = credential("bob@example.test")
        with self.assertRaises(ValueError):
            self.manager.save_account("Alice latest")

    def test_switch_backs_up_and_restashes_rotated_outgoing(self):
        alice, bob = self.accounts()
        rotated = credential("bob@example.test", "rotated-bob")
        self.credentials.value = rotated
        result = self.manager.switch_account(alice["id"])
        self.assertEqual(result["backup_id"], "1")
        self.assertEqual(self.store.backups[0]["payload"]["credential"], rotated)
        self.assertEqual(self.store.get_secret("antigravity:" + bob["id"])["credential"], rotated)
        self.assertEqual(session_identity(self.credentials.read()), "alice@example.test")
        self.assertTrue(result["restart_required"])

    def test_switch_same_identity_does_not_restore_stale_tokens(self):
        account = self.manager.save_account("Alice")["account"]
        rotated = credential(token="new-token")
        self.credentials.value = rotated
        self.manager.switch_account(account["id"])
        self.assertEqual(self.credentials.value, rotated)
        self.assertEqual(self.store.get_secret("antigravity:" + account["id"])["credential"], rotated)

    def test_switch_rejects_running_clients(self):
        alice, _ = self.accounts()
        self.running = ["Antigravity.exe"]
        with self.assertRaises(ValueError):
            self.manager.switch_account(alice["id"])
        self.assertFalse(self.credentials.writes)
        self.assertFalse(self.store.backups)

    def test_failed_verification_restores_previous_credential(self):
        alice, _ = self.accounts()
        previous = self.credentials.read()
        self.credentials.corrupt_next = True
        with self.assertRaisesRegex(ValueError, "原登录态已恢复"):
            self.manager.switch_account(alice["id"])
        self.assertEqual(self.credentials.read(), previous)
        self.assertEqual(len(self.credentials.writes), 2)

    def test_switch_fails_closed_on_mismatching_saved_identity(self):
        alice, _ = self.accounts()
        self.store.put_secret("antigravity:" + alice["id"], {"credential": credential("intruder@example.test")})
        with self.assertRaises(ValueError):
            self.manager.switch_account(alice["id"])
        self.assertFalse(self.credentials.writes)

    def test_restore_is_scoped_and_verified(self):
        alice, _ = self.accounts()
        self.manager.switch_account(alice["id"])
        payload = self.store.backups[0]["payload"]
        self.manager.restore_backup(payload)
        self.assertEqual(session_identity(self.credentials.read()), "bob@example.test")
        with self.assertRaises(ValueError):
            self.manager.restore_backup({"target": "another:app", "credential": credential()})

    def test_provider_launch_uses_private_settings_and_only_local_key(self):
        self.add_provider(antigravity_model="Gemini 3.1 Pro (High)")
        result = self.manager.launch("provider", provider_id="provider1", executable=str(self.exe))
        args, kwargs = self.launches[0]
        self.assertEqual(result["pid"], 1234)
        self.assertNotIn("--effort", args)
        self.assertNotIn("GEMINI_API_KEY", kwargs["env"])
        self.assertNotIn("GOOGLE_GEMINI_BASE_URL", kwargs["env"])
        self.assertNotIn("CLOUD_CODE_URL", kwargs["env"])
        self.assertNotIn("upstream-secret", json.dumps([args, kwargs]))
        self.assertEqual(kwargs["env"]["CUSTOM_VAR"], "keep")
        self.assertIn("--gemini_dir=" + str(self.manager.cli.home), args)
        self.assertNotIn("local-secret", json.dumps([args, kwargs, result, self.store.state]))
        path = self.manager.cli.home / "config/config.json"
        raw = path.read_text(encoding="utf-8")
        self.assertNotIn("upstream-secret", raw)
        self.assertEqual(json.loads(raw)["models"]["list"][0]["displayName"], "Gemini 3.1 Pro (High)")
        self.assertEqual(json.loads(raw)["gateway"], {"enabled": True, "wireProtocol": "genai",
                         "apiKey": "local-secret", "url": "http://127.0.0.1:8787/proxy/provider1"})
        self.assertFalse((self.root / ".gemini").exists())
        self.assertEqual(self.env["GEMINI_API_KEY"], "inherited-sensitive")

    def test_provider_path_traversal_is_rejected(self):
        self.add_provider(id="../escape")
        with self.assertRaises(ValueError):
            self.manager.launch("provider", provider_id="../escape", executable=str(self.exe))
        self.assertFalse(self.launches)

    def test_other_client_provider_is_neither_recognized_nor_launched(self):
        provider = self.add_provider(client="codex", protocol="openai")
        for surface in ("desktop", "cli"):
            with self.assertRaises(ValueError):
                self.manager.launch("provider", provider_id=provider["id"], surface=surface, executable=str(self.exe))
        self.assertFalse(self.launches)
        self.assertFalse(self.desktop_path().exists())
        for url, key in (("http://127.0.0.1:8787/proxy/provider1", "local-secret"),
                         ("https://fixture.example", "upstream-secret")):
            self.write_desktop(json.dumps({"gateway": {"enabled": True, "url": url, "apiKey": key,
                                                       "wireProtocol": "openai"}}))
            gateway = self.manager._desktop_details(str(self.exe))['gateway']
            self.assertEqual(gateway['mode'], 'external')
            self.assertIsNone(gateway['provider_id'])

    def test_legacy_gateway_requires_old_key_and_restores_to_the_antigravity_clone(self):
        old, clone_id = "a" * 32, "b" * 32
        self.add_provider(id=clone_id, protocol="openai", legacy_proxy_id=old)
        self.store.put_secret("provider:" + clone_id, {"api_key": "private", "proxy_key": "new", "legacy_proxy_key": "old"})
        config = {"gateway": {"enabled": True, "url": self.manager.proxy_origin + "/proxy/" + old,
                              "apiKey": "old", "wireProtocol": "openai"},
                  "models": {"defaultModelId": "gemini-test", "list": [{"modelId": "gemini-test"}]}}
        path = self.write_desktop(json.dumps(config))
        status = self.manager._desktop_details(str(self.exe))["gateway"]
        self.assertEqual(status["provider_id"], clone_id)
        self.assertFalse(status["stale"])
        with self.assertRaisesRegex(ValueError, "Antigravity"):
            self.manager.configure_desktop("provider", old, str(self.exe))
        backup = {"path": str(path), "config": base64.b64encode(path.read_bytes()).decode(),
                  "active": {"mode": "provider", "provider_id": old, "surface": "desktop", "proxy_enabled": True}}
        self.manager.restore_desktop_backup(backup)
        self.assertEqual(self.store.state["active"]["antigravity"]["provider_id"], clone_id)
        config["gateway"]["apiKey"] = "new"
        raw = json.dumps(config).encode()
        with self.assertRaisesRegex(ValueError, "旧 Antigravity 代理密钥"):
            self.manager.restore_desktop_backup({**backup, "config": base64.b64encode(raw).decode()})
        self.assertEqual(json.loads(path.read_bytes())["gateway"]["apiKey"], "old")
        path.write_bytes(raw)
        self.assertEqual(self.manager._desktop_details(str(self.exe))["gateway"]["mode"], "external")

        self.manager.restore_desktop_backup(backup)
        with patch.object(self.store, "update", side_effect=OSError("disk full")):
            with self.assertRaisesRegex(ValueError, "原配置已恢复"):
                self.manager.configure_desktop("provider", clone_id, str(self.exe))
        self.assertFalse(self.store.state["providers"][0].get("legacy_proxy_retired"))
        self.assertEqual(json.loads(path.read_bytes())["gateway"]["apiKey"], "old")
        self.manager.configure_desktop("provider", clone_id, str(self.exe))
        self.assertTrue(self.store.state["providers"][0]["legacy_proxy_retired"])
        original_backup = copy.deepcopy(backup)
        restored = self.manager.restore_desktop_backup(backup)
        self.assertIn("专属代理", restored["message"])
        self.assertEqual(backup, original_backup)
        current = json.loads(path.read_bytes())
        self.assertEqual(current["gateway"]["url"], self.manager.proxy_origin + "/proxy/" + clone_id)
        self.assertEqual(current["gateway"]["apiKey"], "new")
        self.assertTrue(self.store.state["providers"][0]["legacy_proxy_retired"])
        self.assertEqual(self.store.state["active"]["antigravity"]["provider_id"], clone_id)

    def test_switching_away_retires_verified_legacy_gateway_only_after_success(self):
        destination = self.add_provider(id="d" * 32, protocol="openai", legacy_proxy_id="e" * 32)
        self.store.put_secret("provider:" + destination["id"], {"api_key": "other-api", "proxy_key": "other-proxy"})
        for index, mode in enumerate(("official", "provider"), 1):
            with self.subTest(mode=mode):
                old_id, clone_id = f"{index:032x}", f"{index + 4:032x}"
                clone = self.add_provider(id=clone_id, protocol="openai", legacy_proxy_id=old_id)
                self.store.put_secret("provider:" + clone_id, {"api_key": "upstream", "proxy_key": "new", "legacy_proxy_key": "old"})
                gateway = {"enabled": True, "url": self.manager.proxy_origin + "/proxy/" + old_id,
                           "apiKey": "old", "wireProtocol": "openai"}
                path = self.write_desktop(json.dumps({"gateway": gateway}))
                previous = path.read_bytes()
                selected = destination["id"] if mode == "provider" else None
                with patch.object(self.store, "update", side_effect=OSError("disk full")):
                    with self.assertRaisesRegex(ValueError, "原配置已恢复"):
                        self.manager.configure_desktop(mode, selected, str(self.exe))
                self.assertEqual(path.read_bytes(), previous)
                self.assertFalse(clone.get("legacy_proxy_retired"))
                self.assertFalse(destination.get("legacy_proxy_retired"))
                self.manager.configure_desktop(mode, selected, str(self.exe))
                self.assertTrue(clone["legacy_proxy_retired"])
                self.assertEqual(bool(destination.get("legacy_proxy_retired")), mode == "provider")
                self.assertEqual(self.store.read()["active"]["antigravity"]["provider_id"], selected)

    def test_cli_clearing_model_override_removes_old_private_display_name(self):
        provider = self.add_provider(antigravity_model="Previous CLI model")
        self.manager.launch("provider", provider_id="provider1", executable=str(self.exe))
        provider["antigravity_model"] = ""
        self.manager.launch("provider", provider_id="provider1", executable=str(self.exe))
        path = self.manager.cli.home / "config/config.json"
        self.assertNotIn("displayName", json.loads(path.read_bytes())["models"]["list"][0])

    def test_cli_accepts_openai_and_rejects_unknown_protocol_and_invalid_effort(self):
        self.add_provider(protocol="openai")
        self.manager.launch("provider", provider_id="provider1", executable=str(self.exe))
        path = self.manager.cli.home / "config/config.json"
        raw = path.read_bytes()
        self.assertEqual(json.loads(raw)["gateway"]["wireProtocol"], "openai")
        self.store.state["providers"][0].update(protocol="unsupported")
        with self.assertRaises(ValueError):
            self.manager.launch("provider", provider_id="provider1", executable=str(self.exe))
        self.store.state["providers"][0].update(protocol="openai")
        with self.assertRaises(ValueError):
            self.manager.cli.launch(str(self.exe), effort="ultra")
        self.assertEqual(len(self.launches), 1)
        self.assertEqual(path.read_bytes(), raw)
        self.manager.cli.launch(str(self.exe), effort="high")
        self.assertEqual(self.launches[-1][0][-2:], ["--effort", "high"])

    def test_official_launch_clears_relay_env(self):
        self.manager.environment["AGY_LLM_GATEWAY_API_KEY"] = "from-another-shell"
        self.manager.launch("official", executable=str(self.exe))
        args, kwargs = self.launches[0]
        self.assertEqual(args, [str(self.exe.resolve()), "--gemini_dir=" + str(self.manager.cli.home)])
        for key in ("GEMINI_API_KEY", "CLOUD_CODE_URL", "GOOGLE_GEMINI_BASE_URL", "AGY_LLM_GATEWAY_API_KEY"):
            self.assertNotIn(key, kwargs["env"])
        self.assertEqual(kwargs["env"]["CUSTOM_VAR"], "keep")

    def test_official_cli_ignores_global_api_mode_and_desktop_gateway_without_mutation(self):
        path = self.root / ".gemini/antigravity-cli/settings.json"
        path.parent.mkdir(parents=True)
        raw = '{"modelProvider":"gemini", "custom":"keep"}'
        path.write_text(raw, encoding="utf-8")
        self.add_provider()
        self.manager.configure_desktop("provider", "provider1", str(self.exe))
        desktop = self.desktop_path().read_bytes()
        self.running = ["Antigravity.exe"]
        self.manager.launch("official", executable=str(self.exe))
        self.assertEqual(path.read_text(encoding="utf-8"), raw)
        self.assertEqual(self.desktop_path().read_bytes(), desktop)
        self.assertNotIn("gateway", json.loads((self.manager.cli.home / "config/config.json").read_bytes()))
        self.assertEqual(self.store.state["active"]["antigravity"]["provider_id"], "provider1")
        self.assertEqual(self.store.state["active"]["antigravity_cli"], {"mode": "official"})
        self.assertFalse(self.credentials.writes)

    def test_cli_relay_survives_desktop_official_restore_and_uses_independent_proxy_setting(self):
        self.add_provider(protocol="openai", extra_models=["another"])
        self.store.state["settings"] = {"antigravity_proxy_enabled": False, "antigravity_cli_proxy_enabled": True}
        self.manager.configure_desktop("provider", "provider1", str(self.exe))
        self.manager.cli.switch("provider", "provider1")
        path = self.manager.cli.home / "config/config.json"
        cli = path.read_bytes()
        self.assertIn(b"local-secret", cli)
        self.assertIn(b"upstream-secret", self.desktop_path().read_bytes())
        self.running = ["agy.exe"]
        self.manager.configure_desktop("official", executable=str(self.exe))
        self.assertEqual(path.read_bytes(), cli)
        self.assertEqual(self.manager.status()["cli"]["mode"], "provider")
        self.assertEqual(self.store.state["active"]["antigravity"]["mode"], "official")
        self.assertNotIn("gateway", json.loads(self.desktop_path().read_bytes()))
        self.assertFalse(self.credentials.writes)

    def desktop_path(self):
        return self.root / ".gemini/config/config.json"

    def write_desktop(self, text):
        path = self.desktop_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def test_desktop_launch_writes_native_gateway_without_upstream_key(self):
        self.add_provider(protocol="openai", model="gemini-4-carbon")
        self.manager.environment.update({"AGY_LLM_GATEWAY_API_KEY": "old-private-key", "AGY_LLM_GATEWAY_MODELS": "old-model"})
        result = self.manager.launch("provider", provider_id="provider1", surface="desktop", executable=str(self.exe))
        args, kwargs = self.launches[0]
        config = json.loads(self.desktop_path().read_text(encoding="utf-8"))
        self.assertEqual(args, [str(self.exe.resolve())])
        self.assertEqual(config["gateway"], {"enabled": True, "url": "http://127.0.0.1:8787/proxy/provider1",
                                            "apiKey": "local-secret", "wireProtocol": "openai"})
        self.assertEqual(config["models"], {"defaultModelId": "gemini-4-carbon", "list": [{"modelId": "gemini-4-carbon"}]})
        self.assertEqual(kwargs["env"]["AGY_LLM_GATEWAY_MODELS"], "gemini-4-carbon")
        self.assertEqual(kwargs["env"]["AGY_LLM_GATEWAY_API_KEY"], "local-secret")
        self.assertNotIn("GEMINI_API_KEY", kwargs["env"])
        self.assertNotIn("--gemini_dir", " ".join(args))
        self.assertNotIn("upstream-secret", json.dumps([args, kwargs, config, result]))
        self.assertEqual(result["surface"], "desktop")
        self.assertIs(result["proxy_enabled"], True)
        self.assertFalse(self.credentials.writes)
        self.assertEqual(self.manager.environment["AGY_LLM_GATEWAY_API_KEY"], "old-private-key")

    def test_desktop_gemini_native_wire_protocol(self):
        self.add_provider(model="gemini-4-carbon")
        result = self.manager.configure_desktop("provider", "provider1", str(self.exe))
        config = json.loads(self.desktop_path().read_text(encoding="utf-8"))
        self.assertEqual(config["gateway"]["wireProtocol"], "genai")
        self.assertTrue(result["restart_required"])
        self.assertFalse(self.launches)
        self.assertFalse(self.credentials.writes)

    def test_desktop_proxy_and_direct_publish_each_model_and_detect_stale_list(self):
        provider = self.add_provider(model="gemini-b", extra_models=["gemini-a", "gemini-c"])
        for protocol in ("gemini", "openai"):
            provider['protocol'] = protocol
            for relay in (True, False):
                self.store.state["settings"] = {"antigravity_proxy_enabled": relay}
                self.manager.launch("provider", provider_id=provider["id"], surface="desktop", executable=str(self.exe))
                config = json.loads(self.desktop_path().read_bytes())
                self.assertEqual(config["models"]["defaultModelId"], "gemini-b")
                self.assertEqual([r["modelId"] for r in config["models"]["list"]], ["gemini-b", "gemini-a", "gemini-c"])
                self.assertEqual(self.launches[-1][1]["env"]["AGY_LLM_GATEWAY_MODELS"], "gemini-b,gemini-a,gemini-c")
                self.assertFalse(self.manager._desktop_details(str(self.exe))["gateway"]["stale"])
        provider["extra_models"].pop()
        self.assertTrue(self.manager._desktop_details(str(self.exe))["gateway"]["stale"])

    def test_desktop_switch_preserves_google_defaults_and_unrelated_settings(self):
        original = {"theme": "dark", "models": {"defaultModelId": "google-model", "list": [{"modelId": "google-model", "displayName": "Google"}],
                   "listSource": "https://catalog.example/models", "extra": {"keep": True}}, "custom": [1, 2]}
        path = self.write_desktop(json.dumps(original))
        self.add_provider(model="first-model")
        first = self.manager.configure_desktop("provider", "provider1", str(self.exe))
        self.add_provider(id="provider2", protocol="openai", model="second-model")
        self.store.put_secret("provider:provider2", {"api_key": "second-key", "proxy_key": "second-local"})
        second = self.manager.configure_desktop("provider", "provider2", str(self.exe))
        current = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(current["models"]["defaultModelId"], "second-model")
        self.assertNotIn("listSource", current["models"])
        self.assertEqual(current["models"]["extra"], {"keep": True})
        self.manager.configure_desktop("official", executable=str(self.exe))
        self.assertEqual(json.loads(path.read_text(encoding="utf-8")), original)
        self.assertEqual(self.store.backups[0]["kind"], "antigravity-desktop-config")
        self.assertEqual(json.loads(base64.b64decode(self.store.backups[0]["payload"]["config"])), original)
        self.assertIsNotNone(first["backup_id"])
        self.assertIsNotNone(second["backup_id"])
        self.assertFalse(self.credentials.writes)

    def test_desktop_jsonc_backup_is_exact_and_removes_old_authentication(self):
        original = '// native JSONC\n{"gateway":{"url":"https://old.example", "apiKey":"old-key", "customHeaders":{"Authorization":"old-header"},},\n"theme":"dark", "models":{"listSource":"https://old.example/models", "context": 200000,},}\n'
        path = self.write_desktop(original)
        original_bytes = path.read_bytes()
        self.add_provider()
        self.manager.configure_desktop("provider", "provider1", str(self.exe))
        updated = json.loads(path.read_text(encoding="utf-8"))
        self.assertNotIn("customHeaders", updated["gateway"])
        self.assertNotIn("listSource", updated["models"])
        self.assertEqual(updated["theme"], "dark")
        self.assertEqual(updated["models"]["context"], 200000)
        backup = self.store.backups[0]["payload"]
        self.assertEqual(base64.b64decode(backup["config"]), original_bytes)
        self.manager.restore_desktop_backup(backup)
        self.assertEqual(path.read_bytes(), original_bytes)

    def test_desktop_configuration_requires_full_app_exit_without_mutation(self):
        path = self.write_desktop('{"theme":"keep"}')
        self.add_provider()
        self.running.append("Antigravity.exe")
        with self.assertRaisesRegex(ValueError, "完全退出"):
            self.manager.configure_desktop("provider", "provider1", str(self.exe))
        with self.assertRaisesRegex(ValueError, "完全退出"):
            self.manager.launch("provider", provider_id="provider1", surface="desktop", executable=str(self.exe))
        self.assertEqual(path.read_text(encoding="utf-8"), '{"theme":"keep"}')
        self.assertFalse(self.store.backups)
        self.assertFalse(self.launches)

    def test_desktop_old_and_unknown_versions_refuse_mutation(self):
        self.add_provider()
        for version in ("2.14.9", None):
            self.manager.version_reader = lambda _, value=version: value
            with self.assertRaisesRegex(ValueError, "2.15.0"):
                self.manager.configure_desktop("provider", "provider1", str(self.exe))
        self.assertFalse(self.desktop_path().exists())
        self.assertFalse(self.store.backups)

    def test_legacy_desktop_versions_use_legacy_native_config(self):
        self.manager.version_reader = lambda _: "2.29.9"
        self.add_provider()
        result = self.manager.configure_desktop("provider", "provider1", str(self.exe))
        path = self.root / ".antigravity/settings.json"
        self.assertEqual(result["config_path"], str(path))
        self.assertTrue(path.is_file())
        self.assertFalse(self.desktop_path().exists())

    def test_desktop_admin_partial_values_and_disabled_flag_prevent_switch(self):
        self.add_provider()
        admin = self.root / "admin/Antigravity/admin_settings.json"
        admin.parent.mkdir(parents=True)
        for config in ({"gateway": {"enabled": False}}, {"gateway": {"apiKey": "admin-secret"}},
                       {"gateway": {"url": "https://admin.example"}}, {"models": {"listSource": "https://catalog.example"}},
                       {"caCertPath": "C:/company.pem"}):
            admin.write_text(json.dumps(config), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "管理员"):
                self.manager.configure_desktop("provider", "provider1", str(self.exe))
        self.assertFalse(self.desktop_path().exists())
        self.assertFalse(self.store.backups)
        self.assertFalse(self.launches)

    def test_desktop_empty_admin_values_do_not_block_gateway(self):
        self.add_provider()
        admin = self.root / "admin/Antigravity/admin_settings.json"
        admin.parent.mkdir(parents=True)
        admin.write_text('{"gateway":{"url":"", "apiKey":""}, "models":{"list":[]}}', encoding="utf-8")
        self.manager.configure_desktop("provider", "provider1", str(self.exe))
        self.assertTrue(self.desktop_path().is_file())

    def test_desktop_malformed_native_config_is_not_overwritten(self):
        self.add_provider()
        for original in ('{"gateway":', '[]', '{"gateway": true}', '{"models": []}', '{"theme":1,"theme":2}'):
            path = self.write_desktop(original)
            with self.assertRaises(ValueError):
                self.manager.configure_desktop("provider", "provider1", str(self.exe))
            self.assertEqual(path.read_text(encoding="utf-8"), original)
        self.assertFalse(self.store.backups)

    def test_desktop_failed_write_restores_original_config(self):
        from agent_switch.storage import atomic_write
        self.add_provider()
        path = self.write_desktop('{"theme":"keep"}')
        calls = []
        def corrupt_once(destination, data):
            calls.append(destination)
            atomic_write(destination, b"{}" if len(calls) == 1 else data)
        with patch("agent_switch.antigravity.atomic_write", side_effect=corrupt_once):
            with self.assertRaisesRegex(ValueError, "原配置已恢复"):
                self.manager.configure_desktop("provider", "provider1", str(self.exe))
        self.assertEqual(path.read_text(encoding="utf-8"), '{"theme":"keep"}')
        self.assertEqual(len(calls), 2)
        self.assertNotIn("antigravity", self.store.state["active"])

    def test_desktop_state_failure_rolls_back_config_and_defaults(self):
        self.add_provider()
        path = self.write_desktop('{"theme":"keep"}')
        with patch.object(self.store, "update", side_effect=OSError("disk full")):
            with self.assertRaisesRegex(ValueError, "原配置已恢复"):
                self.manager.configure_desktop("provider", "provider1", str(self.exe))
        self.assertEqual(path.read_text(encoding="utf-8"), '{"theme":"keep"}')
        self.assertIsNone(self.store.get_secret(self.manager._defaults_key(path)))

    def test_desktop_concurrent_config_change_is_preserved(self):
        self.add_provider()
        path = self.write_desktop('{"theme":"before"}')
        backup = self.store.backup
        def concurrent_edit(kind, payload):
            path.write_text('{"theme":"concurrent"}', encoding="utf-8")
            return backup(kind, payload)
        with patch.object(self.store, "backup", side_effect=concurrent_edit):
            with self.assertRaisesRegex(ValueError, "发生变化"):
                self.manager.configure_desktop("provider", "provider1", str(self.exe))
        self.assertEqual(path.read_text(encoding="utf-8"), '{"theme":"concurrent"}')

    def test_desktop_restore_removes_only_config_created_from_empty_state(self):
        self.add_provider()
        self.manager.configure_desktop("provider", "provider1", str(self.exe))
        backup = self.store.backups[0]["payload"]
        self.assertIsNone(backup["config"])
        self.manager.restore_desktop_backup(backup)
        self.assertFalse(self.desktop_path().exists())
        with self.assertRaises(ValueError):
            self.manager.restore_desktop_backup({"path": str(self.root / "another-app.json"), "config": None})

    def test_desktop_direct_connection_uses_root_url_and_native_key_without_public_leak(self):
        self.add_provider(protocol="openai", model="gemini-4-carbon")
        self.store.state["settings"] = {"antigravity_proxy_enabled": False}
        result = self.manager.launch("provider", provider_id="provider1", surface="desktop", executable=str(self.exe))
        config = json.loads(self.desktop_path().read_text(encoding="utf-8"))
        self.assertEqual(config["gateway"]["url"], "https://fixture.example")
        self.assertEqual(config["gateway"]["apiKey"], "upstream-secret")
        self.assertEqual(self.launches[0][1]["env"]["AGY_LLM_GATEWAY_API_KEY"], "upstream-secret")
        self.assertIs(result["proxy_enabled"], False)
        self.assertNotIn("upstream-secret", json.dumps(result))
        detail = self.manager._desktop_details(str(self.exe))
        self.assertEqual(detail["gateway"]["mode"], "provider")
        self.assertEqual(detail["gateway"]["provider_id"], "provider1")
        self.assertIs(detail["gateway"]["proxy_enabled"], False)
        self.assertNotIn("upstream-secret", json.dumps(detail))

    def test_desktop_status_detects_stale_provider_model_and_connection_choice(self):
        provider = self.add_provider()
        self.manager.configure_desktop("provider", "provider1", str(self.exe))
        detail = self.manager._desktop_details(str(self.exe))
        self.assertFalse(detail["gateway"]["stale"])
        provider["model"] = "changed-model"
        self.assertTrue(self.manager._desktop_details(str(self.exe))["gateway"]["stale"])
        provider["model"] = "gemini-test"
        self.store.state["settings"] = {"antigravity_proxy_enabled": False}
        self.assertTrue(self.manager._desktop_details(str(self.exe))["gateway"]["stale"])

    def test_official_desktop_launch_preflights_config_before_credential_write(self):
        alice, _ = self.accounts()
        previous = self.credentials.read()
        path = self.write_desktop('{"theme":"keep"}')
        admin = self.root / "admin/Antigravity/admin_settings.json"
        admin.parent.mkdir(parents=True)
        cases = (
            ('{"gateway":{"enabled":false}}', b'{"theme":"keep"}'),
            ('{}', b'{bad json'),
        )
        for admin_text, native_bytes in cases:
            with self.subTest(admin=admin_text):
                admin.write_text(admin_text, encoding="utf-8")
                path.write_bytes(native_bytes)
                with self.assertRaises(ValueError):
                    self.manager.launch("official", account_id=alice["id"], surface="desktop", executable=str(self.exe))
                self.assertEqual(path.read_bytes(), native_bytes)
                self.assertEqual(self.credentials.read(), previous)
        self.assertFalse(self.credentials.writes)
        self.assertFalse(self.store.backups)
        self.assertFalse(self.launches)

    def test_official_desktop_launch_rejects_invalid_account_before_config_write(self):
        alice, _ = self.accounts()
        self.add_provider()
        self.manager.configure_desktop("provider", "provider1", str(self.exe))
        path = self.desktop_path()
        previous = path.read_bytes()
        backups = len(self.store.backups)
        for account_id in ("missing", alice["id"]):
            with self.subTest(account_id=account_id):
                if account_id == alice["id"]:
                    self.credentials.value = None
                with self.assertRaises(ValueError):
                    self.manager.launch("official", account_id=account_id, surface="desktop", executable=str(self.exe))
                self.assertEqual(path.read_bytes(), previous)
                self.assertEqual(len(self.store.backups), backups)
        self.assertFalse(self.credentials.writes)
        self.assertFalse(self.launches)

    def test_desktop_backup_restores_exact_bytes_over_malformed_current_config(self):
        from agent_switch import antigravity_config
        self.add_provider()
        path = self.write_desktop("{}")
        original = b'\xef\xbb\xbf// saved native settings\r\n{"theme":"keep",}\r\n'
        path.write_bytes(original)
        self.manager.configure_desktop("provider", "provider1", str(self.exe))
        backup = self.store.backups[0]["payload"]
        self.assertFalse(path.read_bytes().startswith(b"\xef\xbb\xbf"))
        damaged = b"{bad json"
        path.write_bytes(damaged)
        result = self.manager.restore_desktop_backup(backup)
        self.assertTrue(result["restored"])
        self.assertEqual(path.read_bytes(), original)
        self.assertEqual(antigravity_config.parse_config(path.read_bytes()), {"theme": "keep"})
        self.assertEqual(base64.b64decode(self.store.backups[-1]["payload"]["config"]), damaged)
        self.assertFalse(self.credentials.writes)

    def test_desktop_official_launch_clears_gateway_config_and_all_gateway_env(self):
        self.add_provider()
        self.manager.configure_desktop("provider", "provider1", str(self.exe))
        self.manager.environment.update({"AGY_LLM_GATEWAY_URL": "https://old.example", "AGY_LLM_GATEWAY_API_KEY": "old-key",
                                         "AGY_LLM_GATEWAY_MODELS": "old-model", "AGY_LLM_GATEWAY_EXTRA": "old-value"})
        self.manager.launch("official", surface="desktop", executable=str(self.exe))
        self.assertNotIn("gateway", json.loads(self.desktop_path().read_text(encoding="utf-8")))
        self.assertFalse(any(key.startswith("AGY_LLM_GATEWAY_") for key in self.launches[-1][1]["env"]))
        self.assertFalse(self.credentials.writes)

    def test_desktop_invalid_provider_input_rejected_before_write(self):
        self.add_provider(protocol="gemini", model="models/gemini-test")
        for provider_id in ("provider1", "../escape", [], None):
            with self.assertRaises(ValueError):
                self.manager.configure_desktop("provider", provider_id, str(self.exe))
        with self.assertRaises(ValueError):
            self.manager.configure_desktop([], executable=str(self.exe))
        self.assertFalse(self.desktop_path().exists())
        self.assertFalse(self.store.backups)

    def test_missing_cli_has_actionable_status(self):
        state = self.manager.status()
        self.assertFalse(state["cli"]["installed"])
        self.assertIn("LOCALAPPDATA", state["cli"]["reason"])
        self.assertEqual(state["credential"]["target"], CREDENTIAL_TARGET)

    def test_proxy_must_be_local(self):
        with self.assertRaises(ValueError):
            AntigravityManager(self.store, "https://remote.invalid", credential_store=self.credentials)


if __name__ == "__main__":
    unittest.main()
