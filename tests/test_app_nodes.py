"""Offline desktop account workers using real scheduler threads and local stand-in executables."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from agent_switch.app_nodes import app_profile
from agent_switch.mcp_server import _mcp_tools
from agent_switch.storage import Store
from agent_switch.subagents import SubagentManager
from tests.test_subagents import MemoryCipher


FAKE_WORKER = r'''
import json, os, sys, time
from pathlib import Path
client, *args = sys.argv[1:]
root = Path(__file__).parent
payload = sys.stdin.buffer.read().decode("utf-8")
record = {
    "home": os.environ.get("CODEX_HOME"), "args": args,
    "provider_key": "AGENT_SWITCH_CODEX_PROVIDER_KEY" in os.environ,
    "prompt": payload if client == "codex" else json.loads(payload)["message"]["content"],
}
(root / (client + ".json")).write_text(json.dumps(record), encoding="utf-8")
if (root / "check_overlap").exists():
    for _ in range(100):
        if all((root / (name + ".json")).is_file() for name in ("codex", "antigravity")):
            break
        time.sleep(.05)
    else:
        sys.exit(2)
if client == "codex":
    print(json.dumps({"type":"item.completed", "item":{"type":"agent_message","text":"Codex output"}}))
    print(json.dumps({"type":"turn.completed", "usage":{"input_tokens":1, "output_tokens":2}}))
else:
    print(json.dumps({"event":"result", "result":{"status":"SUCCESS", "response":"Antigravity output"}}))
'''


class AppNodeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.home = self.root / "app"
        self.home.mkdir()
        self.work = self.root / "paper"
        self.work.mkdir()
        (self.home / "auth.json").write_text("{}", encoding="utf-8")
        (self.home / "config.toml").write_text(
            'model="gpt-test"\nmodel_reasoning_effort="ultra"\n[windows]\nsandbox="elevated"\n', encoding="utf-8")
        script = self.root / "standin.py"
        script.write_text(FAKE_WORKER, encoding="utf-8")
        self.commands = {client: [sys.executable, str(script), client] for client in ("codex", "antigravity")}
        self.store = Store(self.root / "state", cipher=MemoryCipher())
        self.manager = SubagentManager(self.store, Mock(), "http://127.0.0.1:0",
                                       codex_home=self.home, gemini_home=self.root / "gemini")
        self.manager.app_commands = self.commands
        self.addCleanup(self.manager.close)

    def desktop_manager(self):
        self.enterContext(patch.dict(os.environ, LOCALAPPDATA=str(self.root)))
        self.enterContext(patch("agent_switch.app_nodes.shutil.which", return_value=None))
        manager = SubagentManager(Store(self.root / "desktop", cipher=MemoryCipher()), Mock(),
                                  "http://127.0.0.1:0", codex_home=self.home, desktop_accounts=True)
        self.addCleanup(manager.close)
        return manager

    def codex_binary(self, version):
        binary = self.root / "OpenAI" / "Codex" / "bin" / version / "codex.exe"
        binary.parent.mkdir(parents=True, exist_ok=True)
        binary.touch()
        return binary

    def test_codex_recovers_after_update_without_restarting_or_changing_policy(self):
        manager = self.desktop_manager()
        self.assertIn("未找到", manager._find_node("app:codex")["unavailable_reason"])
        old = self.codex_binary("old")
        self.assertFalse(manager._find_node("app:codex")["enabled"])
        manager.update_pool_node({"node_id": "app:codex", "enabled": True,
                                  "max_permission_mode": "workspace_read", "model_override": "gpt-test-2"})
        events = manager.subscribe()
        old.unlink()
        missing = manager._find_node("app:codex")
        self.assertFalse(missing["enabled"])
        self.assertTrue(missing["configured_enabled"])
        self.assertEqual(events.get_nowait()["type"], "pool_updated")
        new = self.codex_binary("new")
        live = manager._find_node("app:codex")
        self.assertTrue(live["enabled"])
        self.assertEqual(live["model"], "gpt-test-2")
        self.assertEqual(live["max_permission_mode"], "workspace_read")
        self.assertEqual(manager.app_commands["codex"], [str(new)])
        self.assertEqual(events.get_nowait()["data"], {"node_id": "app:codex"})
        manager.list_pool()
        self.assertTrue(events.empty())
        (self.home / "config.toml").write_text('model_provider="custom"', encoding="utf-8")
        self.assertIn("第三方", manager._find_node("app:codex")["unavailable_reason"])

    def test_discovery_prefers_new_version_even_if_previous_binary_remains(self):
        old = self.codex_binary("old")
        os.utime(old, (1000000000, 1000000000))
        manager = self.desktop_manager()
        self.assertEqual(manager.app_commands["codex"], [str(old)])
        new = self.codex_binary("new")
        manager.list_pool()
        self.assertEqual(manager.app_commands["codex"], [str(new)])

    def test_update_between_selection_and_process_creation_launches_new_worker_once(self):
        old = self.codex_binary("old")
        manager = self.desktop_manager()
        manager.update_pool_node({"node_id": "app:codex", "enabled": True})
        launch = subprocess.Popen
        attempts = []

        def replace_binary(cmd, **kwargs):
            if Path(cmd[0]).name != "codex.exe":
                return launch(cmd, **kwargs)
            attempts.append(cmd[0])
            if len(attempts) == 1:
                old.unlink()
                self.codex_binary("new")
                raise FileNotFoundError()
            return launch([*self.commands["codex"], *cmd[1:]], **kwargs)

        with patch("agent_switch.codex_cli_runner.subprocess.Popen", side_effect=replace_binary):
            run = manager.spawn(title="update", prompt="test", node_id="app:codex",
                                workspace_dir=str(self.work), permission_mode="workspace_read")
            done = manager.wait([run["id"]], timeout_seconds=10)[0]
        self.assertEqual(done["status"], "completed", done.get("error_message"))
        self.assertEqual(done["result_text"], "Codex output")
        self.assertEqual(attempts, [str(old), str(old.parents[1] / "new" / "codex.exe")])

    def test_off_by_default_and_switching_to_third_party_disables_official_login(self):
        self.assertEqual(self.manager.batch_enable_pool_nodes({"protocol": "all"})["enabled_count"], 0)
        self.assertFalse(any(n["enabled"] for n in self.manager.list_pool()))
        self.manager.update_pool_node({"node_id": "app:codex", "enabled": True})
        (self.home / "config.toml").write_text('model_provider="custom"', encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "第三方"):
            self.manager.spawn(title="x", prompt="x", node_id="app:codex", permission_mode="workspace_read")
        self.assertIn("agy", app_profile("antigravity", self.root, [])["unavailable_reason"])
        self.assertFalse((self.root / "codex.json").exists())

    def test_per_node_model_and_effort_survive_enabling_and_reopening(self):
        node = self.manager._find_node("app:antigravity")
        self.assertEqual((node["model"], node["effort"]), ("gemini-4-neon", "high"))
        self.manager.update_pool_node({"node_id": "app:antigravity", "enabled": True})
        self.manager.update_pool_node({"node_id": "app:antigravity", "model_override": "gemini-4-hydrogen",
                                       "effort": "medium", "max_concurrency": 4})
        self.manager.update_pool_node({"node_id": "app:codex", "enabled": True,
                                       "model_override": "gpt-second", "effort": "low"})
        other = SubagentManager(self.store, Mock(), "http://127.0.0.1:0",
                                codex_home=self.home, gemini_home=self.root / "gemini")
        self.addCleanup(other.close)
        other.app_commands = self.commands
        nodes = {n["node_id"]: n for n in other.list_pool()}
        self.assertEqual(nodes["app:antigravity"]["max_concurrency"], 4)
        for name, model, effort in [("codex", "gpt-second", "low"), ("antigravity", "gemini-4-hydrogen", "medium")]:
            r = other.spawn(node_id="app:" + name, title="verify", prompt="test",
                            workspace_dir=str(self.work), permission_mode="workspace_read")
            self.assertEqual(other.wait([r["id"]], timeout_seconds=10)[0]["status"], "completed")
            args = json.loads((self.root / (name + ".json")).read_text("utf-8"))["args"]
            self.assertIn(model, args)
            self.assertTrue(any(effort in a for a in args))
        other.update_pool_node({"node_id": "app:antigravity", "model_override": "", "effort": ""})
        self.assertEqual(other._find_node("app:antigravity")["model"], "app-default")
        self.assertEqual(other._find_node("app:antigravity")["effort"], "")

    def test_app_workers_overlap_and_keep_main_config_intact(self):
        (self.root / "check_overlap").touch()
        before = {p.name: p.read_bytes() for p in self.home.iterdir()}
        order = ["app:codex", "app:antigravity"]
        for nid in order:
            self.manager.update_pool_node({"node_id": nid, "enabled": True, "max_permission_mode": "workspace_read"})
        pipe = self.manager.pipelines.start_pipeline({
            "workspace_dir": str(self.work), "topic": "test both apps", "node_order": order,
            "stages": [{"parallel": True, "steps": [
                {"module_id": "custom_task", "permission_mode": "workspace_read", "title": label}
                for label in ("review A", "review B")
            ]}],
        }, client_source="codex")
        done = self.manager.pipelines.wait_pipeline(pipe["id"], timeout_seconds=20)
        self.assertEqual(done["status"], "completed", done.get("error_message"))
        stage = done["stages"][0]
        runs = [self.manager.get_run(rid) for rid in stage["run_ids"]]
        self.assertEqual([r["node_id"] for r in runs], order)
        self.assertEqual([r["result_text"] for r in runs], ["Codex output", "Antigravity output"])
        self.assertEqual([Path(p).read_text("utf-8") for p in stage["artifacts"]], ["Codex output", "Antigravity output"])
        codex = json.loads((self.root / "codex.json").read_text("utf-8"))
        self.assertEqual(codex["home"], str(self.home))
        self.assertFalse(codex["provider_key"])
        for arg in ("--ephemeral", "--ignore-user-config", "gpt-test", "read-only",
                    'model_reasoning_effort="ultra"', 'windows.sandbox="elevated"'):
            self.assertIn(arg, codex["args"])
        agy = json.loads((self.root / "antigravity.json").read_text("utf-8"))
        self.assertIn("gemini-4-neon", agy["args"])
        self.assertIn("high", agy["args"])
        self.assertEqual(before, {p.name: p.read_bytes() for p in self.home.iterdir()})

    def test_mcp_schema_and_wait_scope(self):
        tools = {t["name"]: t["inputSchema"] for t in _mcp_tools(self.manager)}
        for name in ("pipeline_save_template", "pipeline_run"):
            self.assertIn("node_order", tools[name]["properties"])
        self.manager.update_pool_node({"node_id": "app:codex", "enabled": True})
        (self.root / "check_overlap").touch()
        r = self.manager.spawn(title="busy", prompt="wait", node_id="app:codex",
                               permission_mode="workspace_read", client_source="codex")
        self.assertEqual(self.manager.active_run_ids(client_source="codex"), [r["id"]])
        self.assertEqual(self.manager.active_run_ids(client_source="antigravity"), [])
        self.manager.cancel(r["id"])
        self.assertEqual(self.manager.wait([r["id"]], timeout_seconds=10)[0]["status"], "cancelled")
