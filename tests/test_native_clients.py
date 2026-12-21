"""Exercise the switching API without user homes, installed CLIs or external services."""
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from ruamel.yaml import YAML

from agent_switch import client_config
from agent_switch.dsh_config import CREDENTIALS, PATCHES
from agent_switch.server import Application
from agent_switch.storage import Store
from tests.test_server import TestCipher


def yaml_doc(path):
    return YAML(typ="safe", pure=True).load(path.read_text(encoding="utf-8-sig"))


class NativeClientTests(unittest.TestCase):
    def setUp(self):
        root = Path(__file__).resolve().parents[1] / ".test-tmp"
        root.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(dir=root)
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = Store(self.root / "data", TestCipher())
        self.app = Application(self.store, "http://127.0.0.1:19876", codex_home=self.root / ".codex",
                               gemini_home=self.root / ".gemini", claude_home=self.root / ".claude", dsh_home=self.root / ".dsh")
        self.addCleanup(self.app.close)
        self.dsh = self.app.dsh.home
        self.settings = self.app.claude.home / "settings.json"
        self.app.antigravity.credentials.supported = False

    def save(self, client, **opts):
        args = dict(client=client, name="Example", model="model-a", extra_models=["model-b"],
                    base_url="https://test.example/relay/v1", api_key="upstream-fixture")
        args.update(opts)
        return self.app.post("/api/providers/save", args)["provider"]

    def switch(self, client, provider=None):
        data = ({"mode": "provider", "provider_id": provider["id"]} if provider else {"mode": "official"})
        return self.app.post("/api/" + client + "/switch", data)

    def restore(self, backup):
        return self.app.post("/api/backups/restore", {"id": backup["backup_id"]})

    def test_status_does_not_create_native_files_or_return_external_secrets(self):
        state = self.app.state()
        for key in ("antigravity_cli", "dsh", "claude"):
            self.assertFalse(state[key]["configured"])
            self.assertFalse(Path(state[key]["home"]).exists())
        self.settings.parent.mkdir()
        self.settings.write_text('{"env":{"ANTHROPIC_AUTH_TOKEN":"private-external"}}')
        state = self.app.state()
        self.assertEqual(state["claude"]["mode"], "external")
        self.assertNotIn("private-external", json.dumps(state))

    def test_claude_switch_both_auth_modes_official_and_exact_backup(self):
        self.settings.parent.mkdir()
        original = (b'{"env":{"ANTHROPIC_API_KEY":"old-key","ANTHROPIC_BASE_URL":"https://old.example",'
                    b'"MCP_TIMEOUT":"1000","ANTHROPIC_DEFAULT_OPUS_MODEL_NAME":"obsolete"},'
                    b'"permissions":{"deny":["Bash"]},"hooks":{},"apiKeyHelper":"old-helper"}\r\n')
        self.settings.write_bytes(original)
        provider = self.save("claude", model_aliases={"haiku": "model-b"})
        self.assertEqual(provider["base_url"], "https://test.example/relay")
        result = self.switch("claude", provider)
        document = json.loads(self.settings.read_bytes())
        env = document["env"]
        self.assertEqual(env["ANTHROPIC_BASE_URL"], self.app.origin + "/proxy/" + provider["id"])
        self.assertNotIn("ANTHROPIC_API_KEY", env)
        self.assertNotIn("apiKeyHelper", document)
        self.assertEqual(document["model"], "model-a")
        self.assertEqual(env["ANTHROPIC_DEFAULT_HAIKU_MODEL"], "model-b")
        self.assertEqual(env["ANTHROPIC_DEFAULT_OPUS_MODEL"], "model-a")
        self.assertNotIn("ANTHROPIC_DEFAULT_OPUS_MODEL_NAME", env)
        self.assertNotEqual(env["ANTHROPIC_AUTH_TOKEN"], "upstream-fixture")
        for secret in (env["ANTHROPIC_AUTH_TOKEN"], "upstream-fixture", "old-key"):
            self.assertNotIn(secret, json.dumps([result, self.app.state(), self.store.read()]))
        self.assertFalse(self.app.claude.status()["stale"])
        self.app.post("/api/settings/save", {"claude_proxy_enabled": False})
        self.assertTrue(self.app.claude.status()["stale"])
        other = self.save("claude", auth_type="api_key", name="Other")
        self.switch("claude", other)
        env = json.loads(self.settings.read_bytes())["env"]
        self.assertNotIn("ANTHROPIC_AUTH_TOKEN", env)
        self.assertEqual(env["ANTHROPIC_API_KEY"], "upstream-fixture")
        self.assertEqual(env["ANTHROPIC_BASE_URL"], other["base_url"])
        self.switch("claude")
        self.assertEqual(json.loads(self.settings.read_bytes()),
                         {"env": {"MCP_TIMEOUT": "1000"}, "hooks": {}, "permissions": {"deny": ["Bash"]}})
        self.restore(result)
        self.assertEqual(self.settings.read_bytes(), original)
        self.assertNotIn("claude", self.store.read()["active"])

    def test_claude_openai_forces_local_relay_without_changing_direct_preference(self):
        self.app.post("/api/settings/save", {"claude_proxy_enabled": False})
        direct = self.save("claude", auth_type="api_key", api_key="direct-fixture")
        self.assertEqual(direct["protocol"], "anthropic")
        self.assertFalse(self.switch("claude", direct)["proxy_enabled"])
        with self.assertRaisesRegex(ValueError, "重新填写"):
            self.save("claude", id=direct["id"], protocol="openai", api_key="")

        provider = self.save("claude", id=direct["id"], protocol="openai", base_url="https://test.example/relay",
                             model_aliases={"haiku": "model-b"})
        self.assertEqual(provider["base_url"], "https://test.example/relay/v1")
        self.assertEqual(provider["auth_type"], "auth_token")
        self.assertTrue(self.app.claude.status()["stale"])
        result = self.switch("claude", provider)
        self.assertTrue(result["proxy_enabled"])
        self.assertFalse(self.app.claude.status()["stale"])
        self.assertFalse(self.store.read()["settings"]["claude_proxy_enabled"])
        raw = self.settings.read_text(encoding="utf-8-sig")
        env = json.loads(raw)["env"]
        self.assertEqual(env["ANTHROPIC_BASE_URL"], self.app.origin + "/proxy/" + provider["id"])
        self.assertEqual(env["ANTHROPIC_AUTH_TOKEN"], self.store.get_secret("provider:" + provider["id"])["proxy_key"])
        self.assertEqual(env["ANTHROPIC_DEFAULT_HAIKU_MODEL"], "model-b")
        self.assertNotIn("ANTHROPIC_API_KEY", env)
        self.assertNotIn("upstream-fixture", raw)
        self.assertNotIn("direct-fixture", raw)
        self.assertFalse(self.switch("claude", self.save("claude"))["proxy_enabled"])

    def test_dsh_preinstall_switch_and_restore_without_clobbering_native_data(self):
        provider = self.save("dsh")
        with patch("agent_switch.dsh_config.shutil.which", return_value=None):
            self.assertFalse(self.app.dsh.status()["installed"])
            result = self.switch("dsh", provider)
        ref = None
        for name in PATCHES[:2]:
            rows = {row["id"]: row["config"] for row in yaml_doc(self.dsh / name)}
            default = rows["agent-default-model"]
            self.assertEqual(default["model"], "model-a")
            entry = rows["llm-pi-ai"]["providers"][default["provider"]]
            self.assertEqual(entry["models"], [{"id": "model-a"}, {"id": "model-b"}])
            self.assertEqual(entry["api"], "openai-completions")
            self.assertEqual(entry["baseURL"], self.app.origin + "/proxy/" + provider["id"] + "/v1")
            self.assertNotIn("upstream-fixture", (self.dsh / name).read_text())
            ref = entry["apiKeyEnv"]
        self.assertFalse((self.dsh / PATCHES[2]).exists())
        self.assertFalse((self.dsh / PATCHES[3]).exists())
        credentials = yaml_doc(self.dsh / CREDENTIALS)
        self.assertEqual(credentials["version"], 1)
        self.assertNotEqual(credentials["refs"][ref], "upstream-fixture")
        self.assertNotIn(credentials["refs"][ref], json.dumps(self.app.state()))
        self.assertEqual(self.app.dsh.status()["mode"], "provider")
        self.assertIsNone(self.switch("dsh", provider)["backup_id"])
        self.app.post("/api/settings/save", {"dsh_proxy_enabled": False})
        other = self.save("dsh", protocol="responses", model="second-model", effort="high")
        self.switch("dsh", other)
        doc = yaml_doc(self.dsh / PATCHES[0])
        self.assertEqual(len(doc[0]["config"]["providers"]), 1)
        self.assertIn("openai-responses", str(doc))
        self.assertEqual(doc[1]["config"]["reasoningEffort"], "high")
        self.assertEqual(doc[1]["config"]["model"], "second-model")
        credentials = yaml_doc(self.dsh / CREDENTIALS)
        self.assertNotIn(ref, credentials["refs"])
        self.assertEqual(list(credentials["refs"].values()), ["upstream-fixture"])
        self.switch("dsh")
        self.assertEqual(yaml_doc(self.dsh / PATCHES[0]), [])
        self.assertEqual(yaml_doc(self.dsh / CREDENTIALS)["refs"], {})
        self.restore(result)
        self.assertFalse(any((self.dsh / name).exists() for name in (*PATCHES, CREDENTIALS)))

    def test_claude_official_models_survive_two_providers_and_new_permissions(self):
        self.settings.parent.mkdir()
        original = {"model": "opus", "env": {"ANTHROPIC_DEFAULT_HAIKU_MODEL": "my-haiku",
                                             "CLAUDE_CODE_SUBAGENT_MODEL": "sonnet"}}
        self.settings.write_text(json.dumps(original))
        first = self.save("claude")
        second = self.save("claude", model="second")
        self.switch("claude", first)
        self.assertIsNone(self.switch("claude", first)["backup_id"])
        self.switch("claude", second)
        changed = json.loads(self.settings.read_bytes())
        changed["permissions"] = {"allow": ["Read"]}
        self.settings.write_text(json.dumps(changed))
        self.switch("claude")
        self.assertEqual(json.loads(self.settings.read_bytes()), {**original, "permissions": changed["permissions"]})

    def test_agy_cli_retains_native_model_changes_and_restores_official_settings(self):
        cli = self.app.antigravity.cli
        config = cli.home / "config/config.json"
        prefs = cli.home / "antigravity-cli/settings.json"
        for path in (config, prefs):
            path.parent.mkdir(parents=True)
        config.write_text('{"models":{"defaultModelId":"official-choice"}}')
        prefs.write_text('{"model":"official-choice","theme":"light"}')
        self.switch("antigravity-cli", self.save("antigravity"))
        self.assertNotIn("model", json.loads(prefs.read_bytes()))
        prefs.write_text('{"model":"model-b","theme":"dark"}')
        self.assertFalse(cli.status()["stale"])
        self.switch("antigravity-cli")
        self.assertEqual(json.loads(config.read_bytes()), {"models": {"defaultModelId": "official-choice"}})
        self.assertEqual(json.loads(prefs.read_bytes()), {"model": "official-choice", "theme": "dark"})

    def test_dsh_restores_prior_default_and_preserves_later_plugin_changes(self):
        headless = self.dsh / PATCHES[2]
        headless.parent.mkdir(parents=True)
        original = b"- id: agent-default-model\n  config: {provider: deepseek-official, model: native, reasoningEffort: low}\n"
        headless.write_bytes(original)
        self.switch("dsh", self.save("dsh"))
        headless.write_bytes(headless.read_bytes() + b"- id: another-plugin\n  config: {enabled: true}\n")
        self.switch("dsh")
        rows = yaml_doc(headless)
        self.assertEqual(rows[0]["config"], {"provider": "deepseek-official", "model": "native", "reasoningEffort": "low"})
        self.assertEqual(rows[1:], [{"id": "another-plugin", "config": {"enabled": True}}])

    def test_dsh_never_removes_a_shared_credential(self):
        self.switch("dsh", self.save("dsh"))
        credentials = self.dsh / CREDENTIALS
        original = credentials.read_bytes()
        ref = next(iter(yaml_doc(credentials)["refs"]))
        profile = self.dsh / PATCHES[0]
        data = yaml_doc(profile)
        data[0]["config"]["providers"]["personal"] = {"apiKeyEnv": ref}
        profile.write_text(json.dumps(data))
        with self.assertRaisesRegex(ValueError, "仍引用"):
            self.switch("dsh")
        self.assertEqual(credentials.read_bytes(), original)
        self.assertEqual(yaml_doc(profile), data)

    def test_dsh_includes_initialized_profiles_without_patches_and_accepts_empty_credentials(self):
        headless = self.dsh / PATCHES[2]
        headless.parent.mkdir(parents=True)
        native = headless.with_name("cordis.yml")
        native.write_bytes(b"# boot root\n")
        (self.dsh / CREDENTIALS).write_bytes(b"{}\n")
        self.assertEqual(self.app.dsh.status()["profiles"], ["web", "desktop", "headless"])
        self.switch("dsh", self.save("dsh"))
        self.assertIn({"id": "credentials", "disabled": False}, yaml_doc(headless))
        self.assertEqual(native.read_bytes(), b"# boot root\n")
        self.assertEqual(yaml_doc(self.dsh / CREDENTIALS)["version"], 1)
        self.assertFalse((self.dsh / PATCHES[3]).exists())

    def test_dsh_rejects_ambiguous_yaml_without_changing_other_plugins(self):
        profile = self.dsh / PATCHES[0]
        profile.parent.mkdir(parents=True)
        source = (b"- id: another-plugin\n  config: &shared {providers: {}}\n"
                  b"- id: llm-pi-ai\n  config: *shared\n")
        profile.write_bytes(source)
        with self.assertRaisesRegex(ValueError, "YAML"):
            self.switch("dsh", self.save("dsh"))
        self.assertEqual(profile.read_bytes(), source)
        self.assertFalse((self.dsh / CREDENTIALS).exists())

    def test_dsh_merge_preserves_other_plugins_providers_login_and_skips_sdk(self):
        before = (b"# owned by user\r\n- id: mcp\r\n  config: {custom: 123}\r\n- id: llm-pi-ai\r\n"
                  b"  config:\r\n    providers:\r\n      old: {apiKeyEnv: MY_KEY}\r\n")
        sdk = "profiles/sdk/cordis.patch.yml"
        for name in (*PATCHES, sdk):
            path = self.dsh / name
            path.parent.mkdir(parents=True)
            path.write_bytes(before)
        login = b"version: 1\nrefs: {MY_KEY: secret-existing}\nrecords: {other: {id: saved}}\n"
        (self.dsh / CREDENTIALS).write_bytes(login)
        provider = self.save("dsh", protocol="anthropic")
        result = self.switch("dsh", provider)
        self.assertEqual((self.dsh / sdk).read_bytes(), before)
        for name in PATCHES:
            rows = yaml_doc(self.dsh / name)
            self.assertEqual(rows[0]["config"]["custom"], 123)
            providers = rows[1]["config"]["providers"]
            self.assertEqual(providers["old"], {"apiKeyEnv": "MY_KEY"})
            self.assertIn("anthropic-messages", str(providers))
            self.assertIn(b"# owned by user\r\n", (self.dsh / name).read_bytes())
            if name == PATCHES[2]:
                self.assertIn({"id": "credentials", "disabled": False}, rows)
        credentials = yaml_doc(self.dsh / CREDENTIALS)
        self.assertEqual(credentials["refs"]["MY_KEY"], "secret-existing")
        self.assertEqual(credentials["records"], {"other": {"id": "saved"}})
        self.assertNotIn("secret-existing", json.dumps(self.app.state()))
        self.restore(result)
        for name in PATCHES:
            self.assertEqual((self.dsh / name).read_bytes(), before)
        self.assertEqual((self.dsh / CREDENTIALS).read_bytes(), login)

    def test_bad_configs_and_locks_fail_before_writing_other_files(self):
        self.dsh.mkdir()
        provider = self.save("dsh")
        credentials = self.dsh / CREDENTIALS
        for raw in (b"version: 2\n", b"version: 1\nrefs: [hidden-private\n", b"refs: {}\nrefs: {}\n",
                    b"version: 1\nrefs: {BAD: 123}\n", b"version: 1\nrefs: {BAD-REF: hidden-private}\n"):
            credentials.write_bytes(raw)
            with self.assertRaises(ValueError) as caught:
                self.switch("dsh", provider)
            self.assertNotIn("hidden-private", str(caught.exception))
            self.assertEqual(credentials.read_bytes(), raw)
            self.assertFalse((self.dsh / PATCHES[0]).exists())
        credentials.write_bytes(b"version: 1\nrefs: {}\n")
        lock = self.dsh / (CREDENTIALS + ".lock")
        lock.mkdir()
        with self.assertRaisesRegex(ValueError, "正在更新"):
            self.switch("dsh", provider)
        self.assertTrue(lock.exists())
        self.assertNotIn("dsh", self.store.read()["active"])
        self.settings.parent.mkdir()
        self.settings.write_bytes(b'{"env":[]}')
        with self.assertRaises(ValueError):
            self.switch("claude", self.save("claude"))
        self.assertEqual(self.settings.read_bytes(), b'{"env":[]}')

    def test_dsh_write_error_rolls_back_all_files_and_active_provider(self):
        provider = self.save("dsh")
        original = client_config.atomic_write

        def fail(path, data):
            if path == self.dsh / PATCHES[1]:
                raise OSError("client owns file")
            original(path, data)

        with patch.object(client_config, "atomic_write", side_effect=fail), self.assertRaisesRegex(ValueError, "回退"):
            self.switch("dsh", provider)
        self.assertFalse(any((self.dsh / name).exists() for name in (*PATCHES, CREDENTIALS)))
        self.assertNotIn("dsh", self.store.read()["active"])
        self.assertFalse(list(self.dsh.rglob("*.lock")))

    def test_client_boundaries_and_active_credential_protection(self):
        claude, dsh, agy = self.save("claude"), self.save("dsh"), self.save("antigravity")
        for client, provider in (("claude", dsh), ("dsh", claude), ("antigravity-cli", dsh)):
            with self.assertRaises(ValueError):
                self.switch(client, provider)
        for args in ({"protocol": "responses"}, {"auth_type": "unknown"}, {"model_aliases": {"haiku": "bad\nid"}}):
            with self.assertRaises(ValueError):
                self.save("claude", **args)
        for provider in (claude, dsh, agy):
            owner = provider["client"]
            page = "antigravity-cli" if owner == "antigravity" else owner
            self.switch(page, provider)
            with self.assertRaises(ValueError):
                self.app.delete_provider(provider["id"], owner)
        self.assertEqual({n["provider_id"] for n in self.app.subagents.snapshot()["pool"]
                          if n["source_kind"] == "provider"}, {agy["id"]})
        for key in ("claude", "dsh", "antigravity_cli"):
            self.assertEqual(self.app.state()[key]["mode"], "provider")

    def test_own_client_backup_rejects_unknown_paths_and_deleted_relays(self):
        provider = self.save("claude")
        self.switch("claude", provider)
        result = self.switch("claude")
        payload = self.store.load_backup(result["backup_id"])
        with self.assertRaises(ValueError):
            self.app.claude.restore({**payload, "files": {"../elsewhere": None}})
        self.app.delete_provider(provider["id"], "claude")
        with self.assertRaises(ValueError):
            self.restore(result)

    def test_claude_and_dsh_model_discovery_use_protocol_auth(self):
        for client, auth in (("claude", "api_key"), ("claude", "auth_token"), ("dsh", "api_key")):
            p = self.save(client, protocol="anthropic", auth_type=auth)
            with patch("agent_switch.server.validate_upstream"), patch(
                    "agent_switch.server.json_request", return_value={"data": [{"id": "model-x"}]}) as fetch:
                result = self.app.post("/api/providers/models", {"client": client, "id": p["id"]})
            self.assertEqual(result["models"], ["model-x"])
            self.assertEqual(fetch.call_args.args[0], "https://test.example/relay/v1/models")
            headers = fetch.call_args.kwargs["headers"]
            self.assertIn("anthropic-version", headers)
            self.assertIn("Authorization" if auth == "auth_token" else "x-api-key", headers)

    def test_claude_openai_model_discovery_uses_upstream_bearer(self):
        provider = self.save("claude", protocol="openai")
        with patch("agent_switch.server.validate_upstream"), patch(
                "agent_switch.server.json_request", return_value={"data": [{"id": "model-x"}]}) as fetch:
            result = self.app.post("/api/providers/models", {"client": "claude", "id": provider["id"]})
        self.assertEqual(result["models"], ["model-x"])
        fetch.assert_called_once_with("https://test.example/relay/v1/models",
                                      headers={"Authorization": "Bearer upstream-fixture"})

    def install_agy(self):
        manager = self.app.antigravity
        exe = self.root / "local/agy/bin/agy.exe"
        exe.parent.mkdir(parents=True)
        exe.write_bytes(b"stand-in")
        manager.environment = {"LOCALAPPDATA": str(self.root / "local"), "PATH": ""}
        manager.cli.path_store.value = "first" + os.pathsep + "second"
        return manager.cli

    def test_agy_auto_setup_is_idle_until_installed_and_repairs_only_its_own_entry(self):
        manager = self.app.antigravity
        manager.environment = {"LOCALAPPDATA": str(self.root / "local"), "PATH": ""}
        self.assertIsNone(manager.cli.ensure_shim())
        self.assertFalse(manager.cli.home.exists())
        cli = self.install_agy()
        path = cli.path_store
        self.assertFalse(cli.status()["shim"]["enabled"])
        self.assertFalse(cli.bin.exists())
        previous = path.value
        desktop = self.root / ".gemini/config/config.json"
        desktop.parent.mkdir(parents=True)
        desktop.write_bytes(b'{"models":{"defaultModelId":"keep"}}')
        self.assertTrue(cli.ensure_shim()["enabled"])
        self.assertEqual(cli.status()["mode"], "official")
        self.assertEqual(path.value, str(cli.bin) + os.pathsep + previous)
        script = cli.bin / "agy.cmd"
        original = script.read_bytes()
        with patch.object(path, "write") as write, patch.object(self.store, "backup") as backup:
            self.assertTrue(cli.ensure_shim()["enabled"])
            self.assertTrue(cli.status()["shim"]["enabled"])
            write.assert_not_called()
            backup.assert_not_called()
        script.write_bytes(original.replace(b"agy.exe", b"old-agy.exe"))
        self.assertTrue(cli.ensure_shim()["enabled"])
        self.assertEqual(script.read_bytes(), original)
        self.assertEqual(path.value, str(cli.bin) + os.pathsep + previous)
        self.assertEqual(desktop.read_bytes(), b'{"models":{"defaultModelId":"keep"}}')

    def test_agy_terminal_conflict_keeps_custom_script_and_provider_switch(self):
        cli = self.install_agy()
        cli.bin.mkdir()
        script = cli.bin / "agy.cmd"
        script.write_bytes(b"custom-script")
        old_path = cli.path_store.value
        result = self.switch("antigravity-cli", self.save("antigravity"))
        self.assertFalse(result["shim"]["enabled"])
        self.assertIn("未覆盖", cli.status()["shim"]["error"])
        self.assertEqual(cli.status()["mode"], "provider")
        self.assertEqual(script.read_bytes(), b"custom-script")
        self.assertEqual(cli.path_store.value, old_path)

    def test_agy_failed_path_write_is_retried_on_direct_launch(self):
        cli = self.install_agy()
        old_path = cli.path_store.value
        with patch.object(cli.path_store, "write", side_effect=OSError("access denied")):
            self.assertFalse(cli.ensure_shim()["enabled"])
        self.assertFalse((cli.bin / "agy.cmd").exists())
        self.assertEqual(cli.path_store.value, old_path)
        self.assertIn("error", cli.status()["shim"])
        with patch.object(self.app.antigravity, "launcher") as launch:
            self.app.post("/api/antigravity-cli/launch", {})
            self.assertIn("--gemini_dir=" + str(cli.home), launch.call_args.args[0])
        self.assertTrue(cli.status()["shim"]["enabled"])
        self.assertNotIn("error", cli.status()["shim"])

    def test_agy_cli_mcp_initializes_blank_files_and_restores_exact_bytes(self):
        path = self.app.antigravity.cli.home / "config/mcp_config.json"
        path.parent.mkdir(parents=True)
        for raw in (b"", b" \n\t", b"\xef\xbb\xbf\r\n"):
            with self.subTest(raw=raw):
                path.write_bytes(raw)
                status = self.app.mcp.integration_status()
                self.assertEqual(status["antigravity_cli"]["state"], "not_configured")
                self.assertEqual(path.read_bytes(), raw)
                result = self.app.post("/api/subagents/mcp/configure", {"client": "antigravity_cli", "enable": True})
                self.assertEqual(result["status"]["antigravity_cli"]["state"], "connected")
                entry = json.loads(path.read_bytes())["mcpServers"]["agent-switch-subagents"]
                self.assertEqual(entry["url"], self.app.mcp.endpoint_url())
                self.assertFalse((self.root / ".gemini/config/mcp_config.json").exists())
                backup = self.store.read()["backups"][-1]
                self.assertEqual(backup["kind"], "antigravity-cli-mcp")
                self.restore({"backup_id": backup["id"]})
                self.assertEqual(path.read_bytes(), raw)

    def test_agy_cli_mcp_refuses_damaged_config_without_overwriting(self):
        path = self.app.antigravity.cli.home / "config/mcp_config.json"
        path.parent.mkdir(parents=True)
        for raw in (b"{", b"\xff", b"[]", b'{"mcpServers":[]}', b'{"mcpServers":{},"mcpServers":{}}'):
            with self.subTest(raw=raw):
                path.write_bytes(raw)
                self.assertEqual(self.app.mcp.integration_status()["antigravity_cli"]["state"], "unreadable")
                with self.assertRaisesRegex(ValueError, "mcp_config.json"):
                    self.app.post("/api/subagents/mcp/configure", {"client": "antigravity_cli", "enable": True})
                self.assertEqual(path.read_bytes(), raw)

    def test_agy_cli_mcp_recognizes_native_http_entries(self):
        path = self.app.antigravity.cli.home / "config/mcp_config.json"
        path.parent.mkdir(parents=True)
        native = {"serverUrl": self.app.mcp.endpoint_url(), "disabled": False}
        other = {"command": "example"}
        for disabled, expected in ((False, "connected"), (True, "disabled")):
            native["disabled"] = disabled
            path.write_text(json.dumps({"mcpServers": {"agent-switch-subagents": native, "other": other}}))
            self.assertEqual(self.app.mcp.integration_status()["antigravity_cli"]["state"], expected)
        self.app.post("/api/subagents/mcp/configure", {"client": "antigravity_cli", "enable": False})
        self.assertEqual(json.loads(path.read_bytes())["mcpServers"], {"other": other})

    def test_agy_cli_terminal_and_mcp_are_independent_of_default_paths(self):
        manager = self.app.antigravity
        self.install_agy()
        previous = manager.cli.path_store.value
        result = self.switch("antigravity-cli", self.save("antigravity", effort="high"))
        self.assertTrue(result["shim"]["enabled"])
        script = manager.cli.bin / "agy.cmd"
        self.assertNotIn(b"upstream-fixture", script.read_bytes())
        self.assertIn(b"--gemini_dir=", script.read_bytes())
        shim_backup = next(b for b in self.store.read()["backups"] if b["kind"] == "antigravity-cli-shim")
        self.restore({"backup_id": shim_backup["id"]})
        self.assertFalse(script.exists())
        self.assertEqual(manager.cli.path_store.value, previous)
        self.app.post("/api/subagents/mcp/configure", {"client": "antigravity_cli", "enable": True})
        mcp = self.app.mcp.integration_status()
        self.assertEqual(mcp["antigravity_cli"]["state"], "connected")
        self.assertEqual(mcp["antigravity"]["state"], "not_configured")
        self.switch("antigravity-cli")
        self.assertTrue(manager.cli.shim_status()["enabled"])
        self.assertEqual(self.app.mcp.integration_status()["antigravity_cli"]["state"], "connected")
        self.assertFalse((self.root / ".gemini/config/config.json").exists())


if __name__ == "__main__":
    unittest.main()
