"""Tests for independent Codex App (~/.codex) and Codex CLI (~/.codex-cli) management."""
from __future__ import annotations

import base64
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import tomllib
import unittest
import urllib.request

from agent_switch.codex_cli_shim import CodexCliShimManager, InMemoryUserPathStore, PROFILE_BEGIN
from agent_switch.server import Application, make_server
from agent_switch.storage import Store


class FakeCipher:
    def encrypt(self, value: bytes) -> bytes:
        return b"enc:" + value

    def decrypt(self, value: bytes) -> bytes:
        assert value.startswith(b"enc:")
        return value[4:]


def _fake_official_auth(account_id: str = "acct_official_1", email: str = "user@example.com") -> dict:
    payload = base64.urlsafe_b64encode(
        json.dumps({"email": email, "sub": "sub_" + account_id}).encode()
    ).decode().rstrip("=")
    return {
        "tokens": {
            "account_id": account_id,
            "id_token": f"eyJhbGciOiJub25lIn0.{payload}.sig",
            "access_token": "at_" + account_id,
            "refresh_token": "rt_" + account_id,
        }
    }


class CodexCliSplitTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.app_home = self.root / "codex-app"
        self.cli_home = self.root / "codex-cli"
        self.gemini_home = self.root / "gemini"
        self.app_home.mkdir(parents=True)
        (self.app_home / "skills" / "demo-skill").mkdir(parents=True)
        (self.app_home / "skills" / "demo-skill" / "SKILL.md").write_text("# Demo\n", encoding="utf-8")
        (self.app_home / "rules").mkdir(parents=True)
        (self.app_home / "AGENTS.md").write_text("# Shared Global Rules\n", encoding="utf-8")
        (self.app_home / "config.toml").write_text(
            'model = "gpt-5.4"\ncli_auth_credentials_store = "file"\n\n[windows]\nsandbox = "elevated"\n',
            encoding="utf-8",
        )
        (self.app_home / "auth.json").write_text(json.dumps(_fake_official_auth()), encoding="utf-8")

        self.store = Store(self.root / "data", cipher=FakeCipher())
        self.path_store = InMemoryUserPathStore(r"C:\Windows\System32;C:\FakeNpm")
        self.ps_profile = self.root / "profiles" / "Microsoft.PowerShell_profile.ps1"
        self.ps_profile.parent.mkdir(parents=True)
        self.ps_profile.write_text("# Existing user profile line\n", encoding="utf-8")

        self.shim = CodexCliShimManager(
            self.store,
            self.cli_home,
            app_home=self.app_home,
            path_store=self.path_store,
            profile_paths=[self.ps_profile],
        )
        self.app = Application(
            self.store,
            "http://127.0.0.1:0",
            codex_home=self.app_home,
            codex_cli_home=self.cli_home,
            gemini_home=self.gemini_home,
            allow_local_upstream=True,
            cli_shim=self.shim,
        )
        self.server = make_server(self.app, 0)
        self.port = self.server.server_address[1]
        self.origin = f"http://127.0.0.1:{self.port}"
        self.app.origin = self.origin
        self.app.codex.proxy_origin = self.origin
        self.app.codex_cli.proxy_origin = self.origin
        self.app.mcp.origin = self.origin

    def tearDown(self):
        self.app.close()
        self.server.server_close()
        self._tmp.cleanup()

    def test_app_and_cli_switch_independently_while_sharing_account_and_provider_pools(self):
        # Save App's official account into the shared pool.
        saved_acct = self.app.post("/api/codex/save", {"name": "ChatGPT Plus"})["account"]
        p1 = self.app.save_provider({
            "client": "codex", "name": "PublicSite-A", "protocol": "openai",
            "base_url": "https://site-a.example/v1", "model": "gpt-5.4-mini", "api_key": "key-site-a",
        })["provider"]
        p2 = self.app.save_provider({
            "client": "codex", "name": "PublicSite-B", "protocol": "openai",
            "base_url": "https://site-b.example/v1", "model": "gpt-5.4", "api_key": "key-site-b",
        })["provider"]

        app_cfg_before = (self.app_home / "config.toml").read_text(encoding="utf-8")
        app_auth_before = (self.app_home / "auth.json").read_text(encoding="utf-8")

        # Switch Codex CLI to PublicSite-A -> App config/auth must stay untouched, shim auto-enables.
        res = self.app.post("/api/codex-cli/switch", {"kind": "provider", "id": p1["id"]})
        self.assertTrue(res["shim"]["enabled"])
        self.assertEqual((self.app_home / "config.toml").read_text(encoding="utf-8"), app_cfg_before)
        self.assertEqual((self.app_home / "auth.json").read_text(encoding="utf-8"), app_auth_before)

        cli_cfg = tomllib.loads((self.cli_home / "config.toml").read_text(encoding="utf-8"))
        self.assertEqual(cli_cfg["model_provider"], "custom")
        self.assertEqual(cli_cfg["model"], "gpt-5.4-mini")
        self.assertEqual(cli_cfg["model_providers"]["custom"]["base_url"], "https://site-a.example/v1")
        self.assertEqual(cli_cfg["windows"]["sandbox"], "elevated")
        # Shared skills & AGENTS.md are linked into cli_home, while config.toml is distinct.
        self.assertTrue((self.cli_home / "AGENTS.md").is_file())
        self.assertTrue((self.cli_home / "skills" / "demo-skill" / "SKILL.md").is_file())

        # Deleting p1 must be blocked because Codex CLI uses it, even though Codex App does not.
        with self.assertRaisesRegex(ValueError, "Codex CLI"):
            self.app.delete_provider(p1["id"], "codex")

        # Switch Codex App to PublicSite-B while Codex CLI stays on PublicSite-A.
        self.app.post("/api/codex/switch", {"kind": "provider", "id": p2["id"]})
        state = self.app.state()
        self.assertEqual(state["codex"]["active"], {"kind": "provider", "id": p2["id"]})
        self.assertEqual(state["codex_cli"]["active"], {"kind": "provider", "id": p1["id"]})

        # Switch Codex CLI to the shared official account while Codex App remains on PublicSite-B.
        self.app.post("/api/codex-cli/switch", {"kind": "official", "id": saved_acct["id"]})
        state = self.app.state()
        self.assertEqual(state["codex"]["active"], {"kind": "provider", "id": p2["id"]})
        self.assertEqual(state["codex_cli"]["active"], {"kind": "official", "id": saved_acct["id"]})

        # Now p1 is unused by both App and CLI, so deletion succeeds.
        deleted = self.app.delete_provider(p1["id"], "codex")
        self.assertTrue(deleted["deleted"])

    def test_simultaneous_app_and_cli_model_aggregations_coexist_in_proxy(self):
        import threading
        t = threading.Thread(target=self.server.serve_forever, daemon=True)
        t.start()
        try:
            p1 = self.app.save_provider({
                "client": "codex", "name": "Agg-A", "protocol": "openai",
                "base_url": "https://agg-a.example/v1", "model": "model-a", "api_key": "key-a",
            })["provider"]
            p2 = self.app.save_provider({
                "client": "codex", "name": "Agg-B", "protocol": "openai",
                "base_url": "https://agg-b.example/v1", "model": "model-b", "api_key": "key-b",
            })["provider"]

            app_plan = self.app.post("/api/codex/plan", {
                "kind": "aggregation", "selection": {"members": [p1["id"]], "default_id": p1["id"]}
            })
            self.app.post("/api/codex/activate", {"plan_id": app_plan["plan_id"]})

            cli_plan = self.app.post("/api/codex-cli/plan", {
                "kind": "aggregation", "selection": {"members": [p2["id"]], "default_id": p2["id"]}
            })
            self.app.post("/api/codex-cli/activate", {"plan_id": cli_plan["plan_id"]})

            app_toml = tomllib.loads((self.app_home / "config.toml").read_text(encoding="utf-8"))
            cli_toml = tomllib.loads((self.cli_home / "config.toml").read_text(encoding="utf-8"))
            for cfg, expected_model in ((app_toml, "model-a"), (cli_toml, "model-b")):
                custom = cfg["model_providers"]["custom"]
                req = urllib.request.Request(
                    custom["base_url"] + "/models",
                    headers={"Authorization": "Bearer " + custom["experimental_bearer_token"]},
                )
                with urllib.request.urlopen(req, timeout=5) as resp:
                    data = json.loads(resp.read())
                ids = [entry["id"] for entry in data["data"]]
                self.assertTrue(any(expected_model in mid for mid in ids), ids)
        finally:
            self.server.shutdown()

    def test_mcp_and_history_sync_support_both_codex_homes(self):
        # Configure MCP for Codex CLI only; Codex App config.toml must not get mcp_servers.
        res = self.app.post("/api/subagents/mcp/configure", {"client": "codex_cli", "enable": True})
        self.assertEqual(res["status"]["codex"]["state"], "not_configured")
        self.assertEqual(res["status"]["codex_cli"]["state"], "connected")

        # HistorySync scans sessions in both App and CLI homes.
        for idx, home in enumerate((self.app_home, self.cli_home), 1):
            sess = home / "sessions" / f"rollout-{idx}.jsonl"
            sess.parent.mkdir(parents=True, exist_ok=True)
            sess.write_text(
                json.dumps({
                    "type": "token_usage_record",
                    "payload": {"response_id": f"resp-{idx}", "usage": {"input_tokens": 10 * idx, "output_tokens": 5}},
                }) + "\n",
                encoding="utf-8",
            )
        self.app.history._scan()
        self.assertEqual(self.app.history.snapshot()["codex_files"], 2)
        self.assertEqual(self.app.telemetry.summary()["requests"], 2)

    @unittest.skipUnless(os.name == "nt", "Windows terminal shim execution test")
    def test_windows_powershell_and_cmd_shims_route_to_cli_home_without_recursion(self):
        fake_npm = self.root / "fake-npm"
        fake_npm.mkdir(parents=True)
        (fake_npm / "codex.ps1").write_text(
            'Write-Output ("HOME=" + $env:CODEX_HOME + "|ARGS=" + ($args -join ","))\nexit 0\n',
            encoding="utf-8",
        )
        (fake_npm / "codex.cmd").write_text(
            '@ECHO off\r\nECHO HOME=%CODEX_HOME%^|ARGS=%*\r\nEXIT /B 0\r\n',
            encoding="utf-8",
        )
        self.shim.configure(True)
        self.assertIn(PROFILE_BEGIN, self.ps_profile.read_text(encoding="utf-8-sig"))
        self.assertTrue(self.path_store.read()[0].startswith(str(self.shim.shim_dir)))

        env = os.environ.copy()
        env.pop("CODEX_HOME", None)
        app_bin = self.root / "app-bin"
        app_bin.mkdir()
        (app_bin / "codex.exe").touch()
        (fake_npm / "codex").touch()
        env["PATH"] = f"{self.shim.shim_dir};{fake_npm};{app_bin};{env.get('PATH', '')}"

        ps_exe = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32/WindowsPowerShell/v1.0/powershell.exe"
        ps_run = subprocess.run(
            [
                str(ps_exe), "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command",
                "codex exec hello; Write-Output ('AFTER=' + [string]$env:CODEX_HOME)",
            ],
            env=env, capture_output=True, text=True, timeout=15,
        )
        self.assertEqual(ps_run.returncode, 0, ps_run.stderr)
        lines = [ln.strip() for ln in ps_run.stdout.splitlines() if ln.strip()]
        self.assertIn(f"HOME={self.cli_home}|ARGS=exec,hello", lines)
        self.assertIn("AFTER=", lines)

        # Explicit caller CODEX_HOME (e.g. Subagent isolated run) must NOT be overridden.
        explicit_env = {**env, "CODEX_HOME": str(self.root / "explicit-subagent-home")}
        ps_explicit = subprocess.run(
            [str(ps_exe), "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", "codex --version"],
            env=explicit_env, capture_output=True, text=True, timeout=15,
        )
        self.assertEqual(ps_explicit.returncode, 0, ps_explicit.stderr)
        self.assertIn(f"HOME={self.root / 'explicit-subagent-home'}|ARGS=--version", ps_explicit.stdout)

        # CMD execution also routes to cli_home when CODEX_HOME is unset.
        cmd_exe = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32/cmd.exe"
        cmd_run = subprocess.run(
            [str(cmd_exe), "/d", "/c", "codex status"],
            env=env, capture_output=True, text=True, timeout=15,
        )
        self.assertEqual(cmd_run.returncode, 0, cmd_run.stderr)
        self.assertIn(f"HOME={self.cli_home}|ARGS=status", cmd_run.stdout)

        # Disabling cleanly strips the managed profile block while keeping user lines intact.
        off = self.shim.configure(False)
        self.assertFalse(off["shim"]["enabled"])
        profile_after = self.ps_profile.read_text(encoding="utf-8-sig")
        self.assertNotIn(PROFILE_BEGIN, profile_after)
        self.assertIn("# Existing user profile line", profile_after)

    @unittest.skipUnless(os.name == "nt", "Windows terminal shim execution test")
    def test_windows_cmd_shim_passes_literal_arguments_to_the_npm_js_entry(self):
        node = shutil.which("node.exe")
        if not node:
            self.skipTest("Node.js is required for the npm launcher fixture")
        fake_npm = self.root / "npm & tools"
        entry = fake_npm / "node_modules" / "@openai" / "codex" / "bin" / "codex.js"
        entry.parent.mkdir(parents=True)
        entry.write_text(
            "process.stdout.write(JSON.stringify({home: process.env.CODEX_HOME, args: process.argv.slice(2)}));\n"
            "process.exitCode = 19;\n", encoding="utf-8",
        )
        (fake_npm / "codex.cmd").write_bytes(b"@EXIT /B 91\r\n")
        self.shim.configure(True)

        system32 = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32"
        env = os.environ.copy()
        env.pop("CODEX_HOME", None)
        env["PATH"] = os.pathsep.join(map(str, (self.shim.shim_dir, fake_npm, Path(node).parent)))
        env["AS_SHIM_TEST_NESTED"] = "changed"
        env["AS_SHIM_TEST_ARGS"] = '"%AS_SHIM_TEST_NESTED%" "literal!value!" "two & words"'
        result = subprocess.run(
            [str(system32 / "cmd.exe"), "/d", "/v:on", "/c", "codex !AS_SHIM_TEST_ARGS!"],
            env=env, capture_output=True, text=True, timeout=15,
        )
        self.assertEqual(result.returncode, 19, result.stderr)
        self.assertEqual(json.loads(result.stdout), {
            "home": str(self.cli_home),
            "args": ["%AS_SHIM_TEST_NESTED%", "literal!value!", "two & words"],
        })

    @unittest.skipUnless(os.name == "nt", "Windows terminal shim execution test")
    def test_windows_cmd_shim_passes_literal_arguments_to_an_exe(self):
        system32 = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32"
        native_dir = self.root / "native & tools"
        native_dir.mkdir()
        shutil.copyfile(system32 / "where.exe", native_dir / "codex.exe")
        fixture = native_dir / "%AS_SHIM_TEST_NESTED%-literal!value!.txt"
        fixture.touch()
        self.shim.configure(True)

        env = {**os.environ, "PATH": os.pathsep.join(map(str, (self.shim.shim_dir, native_dir))),
               "AS_SHIM_TEST_ARGS": f'"{fixture.name}"', "AS_SHIM_TEST_NESTED": "changed"}
        result = subprocess.run(
            [str(system32 / "cmd.exe"), "/d", "/v:on", "/c", "codex !AS_SHIM_TEST_ARGS!"],
            env=env, capture_output=True, text=True, timeout=15,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(Path(result.stdout.strip()).resolve(), fixture.resolve())


if __name__ == "__main__":
    unittest.main()
