"""Offline tests for the native Antigravity stream-json runner."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from agent_switch.agy_runner import run_agy_direct
from agent_switch.skill_bindings import SkillReadCheck
from agent_switch.storage import Store
from agent_switch.subagents import SubagentManager
from agent_switch.telemetry import Telemetry
from tests.test_core import TestCipher


FAKE_AGY = r'''
import json
import os
from pathlib import Path
import sys
import time

mode, *args = sys.argv[1:]
root = Path(__file__).parent
home = Path(next(x.split("=", 1)[1] for x in args if x.startswith("--gemini_dir=")))
settings = json.loads((home / "antigravity-cli/settings.json").read_text(encoding="utf-8"))
session = home.parent.name
record = {
    "args": args, "home": str(home), "cwd": os.getcwd(), "settings": settings,
    "secret_vars": sorted(key for key in os.environ if key in (
        "OPENAI_API_KEY", "GEMINI_API_KEY", "GOOGLE_GEMINI_BASE_URL", "AGY_LLM_GATEWAY_URL", "GITHUB_TOKEN",
    )),
    "skill": (home / "config/skills/test-skill/SKILL.md").is_file(),
}
if mode == "stall":
    (root / "started").touch()
    time.sleep(30)
record["input"] = json.loads(sys.stdin.buffer.read())
(root / (mode + ".json")).write_text(json.dumps(record), encoding="utf-8")

def emit(event, **data):
    print(json.dumps(dict(event=event, **data)), flush=True)

if mode.startswith("parallel"):
    for i in range(80):
        if len(list(root.glob("parallel*.json"))) == 2:
            break
        time.sleep(0.05)
    else:
        sys.exit(3)
if mode == "auth":
    print("authentication required: private-login-diagnostic", file=sys.stderr)
    sys.exit(1)
if mode == "old":
    print("unknown flag: --input-format", file=sys.stderr)
    sys.exit(1)
emit("init", conversation_id=session, init={
    "permission_mode": "always-proceed" if "--dangerously-skip-permissions" in args or mode == "unsafe" else "request-review"
})
emit("step_update", step_update={"step_type": "agent_response", "state": "ACTIVE", "text_delta": "partial"})
if mode == "exit":
    sys.exit(0)
tool = "write_to_file" if mode == "write" else "view_file"
if mode.startswith("reading"):
    tool = "read_file"
if mode == "write" and Path.cwd().is_relative_to(root.resolve()):
    Path("paper.md").write_text("Revised", encoding="utf-8")
info = {"name": tool, "output": "private tool transcript"}
if mode.startswith("reading"):
    copies = home / "config/required_reading"
    assert settings["permissions"].get("allow") == [f"read_file({copies})"]
    paths = [Path(s) for s in record["input"]["message"]["content"].splitlines()
             if "required_reading" in s and s.endswith(".md")]
    assert len(paths) == 2 and all(p.is_relative_to(copies) for p in paths)
    info["output"] = "\n".join(p.read_text(encoding="utf-8") for p in paths)
    if mode == "reading-denied":
        info["error"] = {"type": "PERMISSION_DENIED"}
    if mode == "reading-empty":
        info.pop("output")
if mode == "deny":
    info["error"] = {"type": "PERMISSION_DENIED", "message": "access blocked"}
if mode == "soft_deny":
    print("Tool run_command denied. Add command(...) to permissions.allow", file=sys.stderr)
emit("step_update", step_update={"step_type": "tool", "state": "DONE", "tool_name": tool, "tool_info": info})
result = {
    "conversation_id": session if mode != "mismatch" else "other-session",
    "response": "  " if mode == "empty" else "final answer",
    "status": "WAITING" if mode == "waiting" else "SUCCESS",
    "usage": {"input_tokens": 220, "cache_read_tokens": 46, "output_tokens": 23, "thinking_tokens": 19},
}
if mode == "fail":
    result.update(status="ERROR", error="429 Too Many Requests, private diagnostics")
if mode == "model":
    result.update(status="ERROR", error="invalid model selection")
emit("result", result=result)
if mode == "duplicate":
    emit("result", result=result)
if mode == "bad_exit":
    sys.exit(1)
'''


class AgyRunnerTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.workspace = self.root / "project space"
        self.workspace.mkdir()
        self.cli = self.root / "fake_agy.py"
        self.cli.write_text(FAKE_AGY, encoding="utf-8")

    def run_cli(self, mode="ok", **options):
        defaults = dict(
            agy_command=[sys.executable, str(self.cli), mode], model="app-default", effort="",
            prompt="审核第一章\n检查图 1。", permission_mode="workspace_read",
            workspace_dir=str(self.workspace), timeout_seconds=10, cancel_event=threading.Event(),
            closing_check=lambda: False, node_name="Antigravity App", runtime_root=self.root / "runs",
            quarantine_dir=self.root / ("quarantine-" + mode),
        )
        return run_agy_direct(**(defaults | options))

    def capture(self, mode):
        return json.loads((self.root / f"{mode}.json").read_text(encoding="utf-8"))

    def test_isolated_read_only_login_stream_usage_and_skill_cleanup(self):
        skill = self.root / "test-skill"
        skill.mkdir()
        (skill / "SKILL.md").write_text("fixture", encoding="utf-8")
        seen, tools, effects = [], [], []
        with patch.dict(os.environ, {k: "hidden" for k in (
            "GEMINI_API_KEY", "GOOGLE_GEMINI_BASE_URL", "AGY_LLM_GATEWAY_URL", "OPENAI_API_KEY", "GITHUB_TOKEN",
        )}):
            result = self.run_cli(
                skill_dirs=[skill], on_usage=seen.append, on_step=lambda *args: tools.append(args),
                on_side_effect=lambda: effects.append(True),
            )
        self.assertFalse(result["failed"], result)
        self.assertEqual(result["text"], "final answer")
        self.assertEqual(result["usage"], {
            "input_tokens": 220, "cached_input_tokens": 46, "output_tokens": 23, "reasoning_tokens": 19,
        })
        self.assertEqual(seen, [result["usage"]])
        self.assertIn("view_file", tools[-1][1])
        self.assertFalse(effects)
        rec = self.capture("ok")
        self.assertEqual(rec["secret_vars"], [])
        self.assertEqual(Path(rec["cwd"]), self.workspace.resolve())
        self.assertEqual(rec["input"], {"event": "user", "message": {"content": "审核第一章\n检查图 1。"}})
        for flag in ("--input-format", "--output-format"):
            self.assertEqual(rec["args"][rec["args"].index(flag) + 1], "stream-json")
        self.assertEqual(Path(rec["args"][rec["args"].index("--settings") + 1]),
                         Path(rec["home"]) / "antigravity-cli" / "settings.json")
        for forbidden in ("--model", "--continue", "--conversation", "-p", "--dangerously-skip-permissions"):
            self.assertNotIn(forbidden, rec["args"])
        self.assertCountEqual(rec["settings"]["permissions"]["deny"], [
            "write_file(*)", "command(*)", "mcp(*)", "read_url(*)", "execute_url(*)",
        ])
        self.assertNotIn("modelProvider", rec["settings"])
        self.assertNotIn("allow", rec["settings"]["permissions"])
        self.assertTrue(rec["skill"])
        self.assertFalse(Path(rec["home"]).exists())
        self.assertTrue((skill / "SKILL.md").is_file())
        log = Path(result["cli_events_path"]).read_text(encoding="utf-8")
        self.assertIn("view_file", log)
        self.assertNotIn("private tool transcript", log)

    def test_required_reading_scoped_to_each_run_without_widening_workspace(self):
        skill = self.root / "test-skill"
        (skill / "references").mkdir(parents=True)
        for name in ("SKILL.md", "references/details.md"):
            (skill / name).write_text("private fixture", encoding="utf-8")
        copies = set()
        for mode in ("reading", "reading-write", "reading-denied", "reading-empty"):
            with self.subTest(mode=mode):
                check = SkillReadCheck([{"name": skill.name, "required": True, "modules": ["references/details.md"]}])
                effects, steps = [], []
                writable = mode == "reading-write"
                result = self.run_cli(mode, permission_mode="workspace_write" if writable else "workspace_read",
                                      skill_dirs=[skill], required_skills=[skill.name], skill_check=check,
                                      runtime_root=self.root / "测试 (isolated runs)",
                                      on_side_effect=lambda: effects.append(True),
                                      on_step=lambda *args: steps.append(args))
                rec = self.capture(mode)
                folder = Path(rec["home"]) / "config/required_reading"
                self.assertNotIn(folder, copies)
                copies.add(folder)
                self.assertFalse(folder.exists())
                perms = rec["settings"]["permissions"]
                self.assertEqual(perms["allow"], [f"read_file({folder})"])
                self.assertEqual("write_file(*)" in perms["deny"], not writable)
                self.assertIn("command(*)", perms["deny"])
                self.assertIn("mcp(*)", perms["deny"])
                self.assertNotIn("--add-dir", rec["args"])
                self.assertNotIn("--dangerously-skip-permissions", rec["args"])
                self.assertFalse(effects)
                self.assertEqual(result["failed"], mode == "reading-denied")
                if mode in ("reading-denied", "reading-empty"):
                    self.assertFalse(check.observed)
                else:
                    self.assertEqual(check.verify(result["text"]), "final answer")
                    self.assertIn("CLI 读取必需 Skill", [s[1] for s in steps])
                log = Path(result["cli_events_path"]).read_text(encoding="utf-8")
                self.assertNotIn("AS-READ-", log + str(steps))
                self.assertNotIn("private fixture", log + str(steps))
        self.assertEqual((skill / "SKILL.md").read_text(), "private fixture")

    def test_permissions_and_explicit_model_effort(self):
        effects = []
        manuscript = self.workspace / "paper.md"
        manuscript.write_text("Draft", encoding="utf-8")
        result = self.run_cli("write", permission_mode="workspace_write", model="gemini-4-neon", effort="high",
                              on_side_effect=lambda: effects.append(True))
        self.assertFalse(result["failed"], result)
        self.assertEqual(effects, [True])
        rec = self.capture("write")
        self.assertEqual(Path(rec["cwd"]), self.workspace.resolve())
        self.assertFalse(Path(rec["home"]).exists())
        self.assertEqual(manuscript.read_text(encoding="utf-8"), "Revised")
        denied = rec["settings"]["permissions"]["deny"]
        self.assertNotIn("write_file(*)", denied)
        self.assertIn("command(*)", denied)
        for flag, value in (("--mode", "accept-edits"), ("--model", "gemini-4-neon"), ("--effort", "high")):
            self.assertEqual(rec["args"][rec["args"].index(flag) + 1], value)
        self.assertNotIn("--dangerously-skip-permissions", rec["args"])
        self.assertFalse(self.run_cli("full", permission_mode="full_access", workspace_dir=None)["failed"])
        self.assertIn("--dangerously-skip-permissions", self.capture("full")["args"])
        with self.assertRaises(ValueError):
            self.run_cli(permission_mode="workspace_write", workspace_dir=None)

    def test_project_hooks_and_mcp_do_not_launch_in_restricted_modes(self):
        (self.workspace / ".agents").mkdir()
        for filename in ("hooks.json", "mcp_config.json"):
            with self.subTest(filename=filename):
                path = self.workspace / ".agents" / filename
                path.write_text("{}", encoding="utf-8")
                with self.assertRaisesRegex(ValueError, filename):
                    self.run_cli()
                path.unlink()
                self.assertFalse((self.root / "ok.json").exists())

    def test_fail_closed_on_partial_empty_denied_and_ambiguous_results(self):
        for mode in ("exit", "empty", "deny", "soft_deny", "waiting", "bad_exit", "mismatch", "duplicate", "unsafe"):
            with self.subTest(mode=mode):
                result = self.run_cli(mode)
                self.assertTrue(result["failed"], result)
                self.assertFalse(result["text"])
                if "deny" in mode:
                    self.assertIn("权限", result["error_message"])
        failed = self.run_cli("fail")
        self.assertEqual(failed["http_status"], 429)
        self.assertNotIn("private", failed["error_message"])
        auth = self.run_cli("auth")
        self.assertIn("登录", auth["error_message"])
        self.assertNotIn("private", auth["error_message"])
        self.assertIn("版本", self.run_cli("old")["error_message"])
        self.assertIn("模型", self.run_cli("model")["error_message"])

    def test_parallel_processes_have_distinct_homes_and_sessions(self):
        with ThreadPoolExecutor(max_workers=2) as pool:
            first, second = pool.map(self.run_cli, ["parallel-a", "parallel-b"])
        self.assertFalse(first["failed"] or second["failed"])
        self.assertNotEqual(first["session_id"], second["session_id"])
        self.assertNotEqual(self.capture("parallel-a")["home"], self.capture("parallel-b")["home"])
        self.assertEqual(list((self.root / "runs").iterdir()), [])

    def test_dispatch_uses_desktop_model_without_a_provider_key_or_settings_edits(self):
        home = self.root / "fake-home" / ".gemini"
        config = home / "config" / "config.json"
        config.parent.mkdir(parents=True)
        content = '{"models": {"defaultModelId": "gemini-4-neon-high"}}'
        config.write_text(content, encoding="utf-8")
        store = Store(self.root / "state", cipher=TestCipher())
        telemetry = Telemetry(store.root / "usage.sqlite3")
        commands = {"antigravity": [sys.executable, str(self.cli), "dispatch"]}
        with patch("agent_switch.subagents.find_app_commands", return_value=commands):
            manager = SubagentManager(store, telemetry, "http://127.0.0.1:19876",
                                      desktop_accounts=True, gemini_home=home)
        self.addCleanup(manager.close)
        manager.update_pool_node({
            "node_id": "app:antigravity", "enabled": True, "max_permission_mode": "workspace_read",
        })
        run = manager.spawn(
            title="Review", prompt="Read the paper", node_id="app:antigravity",
            permission_mode="workspace_read", workspace_dir=str(self.workspace), output_isolation=False,
        )
        done = manager.wait([run["id"]], timeout_seconds=10)[0]
        self.assertEqual(done["status"], "completed", done)
        self.assertEqual(done["api_mode"], "antigravity_app")
        self.assertEqual(done["input_tokens"], 220)
        args = self.capture("dispatch")["args"]
        self.assertEqual(args[args.index("--model") + 1], "gemini-4-neon-high")
        self.assertEqual(config.read_text(encoding="utf-8"), content)
        self.assertFalse((home / "antigravity-cli").exists())

    def test_stalled_input_cancellation_timeout_and_revocation(self):
        start = time.monotonic()
        cancel = threading.Event()
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(self.run_cli, "stall", cancel_event=cancel, prompt="x" * 130000)
            while not (self.root / "started").exists() and time.monotonic() - start < 4:
                time.sleep(.05)
            cancel.set()
            self.assertTrue(pending.result(timeout=5)["cancelled"])
        self.assertTrue((self.root / "started").exists())
        self.assertIn("超时", self.run_cli("stall", timeout_seconds=1)["error_message"])

        def revoke():
            if (self.root / "started").exists():
                raise ValueError("revoked")
            return False

        (self.root / "started").unlink()
        with self.assertRaisesRegex(ValueError, "revoked"):
            self.run_cli("stall", closing_check=revoke)
        self.assertEqual(list((self.root / "runs").iterdir()), [])
