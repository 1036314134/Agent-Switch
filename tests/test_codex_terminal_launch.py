"""Native console ownership, task delivery and supervision without an upstream key."""
from __future__ import annotations

from contextlib import ExitStack
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

from agent_switch.codex_terminal_runner import (
    _terminal_args, find_codex_terminal_command, run_codex_terminal_direct,
)


FAKE_TERMINAL = r'''
import json, os, sys, time, tomllib
from pathlib import Path

root = Path(__file__).parent
home = Path(os.environ["CODEX_HOME"])
args = sys.argv[2:]
task = args[-1]
capture = {"args": args, "tty": [s.isatty() for s in (sys.stdin, sys.stdout, sys.stderr)],
           "home": str(home), "cwd": os.getcwd(), "inherited_token": "GITHUB_TOKEN" in os.environ,
           "config": tomllib.loads((home / "config.toml").read_text(encoding="utf-8"))}
(root / "capture.json").write_text(json.dumps(capture), encoding="utf-8")
if sys.argv[1] == "close":
    sys.exit(0)
log_dir = home / "sessions" / "2026" / "12" / "01"
log_dir.mkdir(parents=True)
with (log_dir / "rollout-test.jsonl").open("w", encoding="utf-8") as log:
    def emit(kind, **payload):
        log.write(json.dumps({"type": kind, "payload": payload}) + "\n")
    emit("session_meta", id="session-test", source="cli")
    emit("event_msg", type="task_started", turn_id="turn-test")
    emit("event_msg", type="user_message", message=task)
    emit("event_msg", type="exec_command_begin", command=["private-argument"])
    emit("event_msg", type="exec_command_end", aggregated_output="private-output")
    if sys.argv[1] == "complete":
        emit("event_msg", type="task_complete", last_agent_message="done")
time.sleep(30)
'''


@unittest.skipUnless(os.name == "nt", "Windows console integration")
class CodexTerminalLaunchTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.script = self.root / "native fixture.py"
        self.script.write_text(FAKE_TERMINAL, encoding="utf-8")

    def _launch(self, mode, **kwargs):
        return run_codex_terminal_direct(
            base_url="http://127.0.0.1:1/v1", api_key="fake-site-key", model="fixture-model",
            effort="low", prompt='review "quoted"\n--flag & ü 🦊', permission_mode="workspace_write",
            workspace_dir=str(self.root), timeout_seconds=5, cancel_event=kwargs.pop("cancel_event", threading.Event()),
            closing_check=lambda: False, node_name="fixture", runtime_root=self.root / "runtime",
            codex_command=[sys.executable, str(self.script), mode], **kwargs,
        )

    def test_console_tty_auto_task_and_first_turn_completion(self):
        steps, effects = [], []
        with patch.dict(os.environ, {"GITHUB_TOKEN": "fake-host-token", "TERM": "dumb"}):
            result = self._launch("complete", on_step=lambda *step: steps.append(step),
                                  on_side_effect=lambda: effects.append(True))
        self.assertEqual(result["text"], "done", result)
        capture = json.loads((self.root / "capture.json").read_text(encoding="utf-8"))
        self.assertEqual(capture["tty"], [True, True, True])
        self.assertEqual(Path(capture["cwd"]), self.root)
        self.assertEqual(capture["args"][-2:], ["--", 'review "quoted"\n--flag & ü 🦊'])
        self.assertNotIn("exec", capture["args"])
        self.assertNotIn("--json", capture["args"])
        self.assertNotIn("fake-site-key", json.dumps(capture))
        self.assertFalse(capture["inherited_token"])
        self.assertFalse(Path(capture["home"]).exists())
        self.assertTrue(effects)
        self.assertNotIn("private-", str(steps))

    def test_window_closed_without_target_completion_fails(self):
        result = self._launch("close")
        self.assertTrue(result["failed"])
        self.assertIn("终端已关闭", result["error_message"])

    def test_cancel_cleans_up_live_tui(self):
        cancel = threading.Event()
        result = self._launch("stall", cancel_event=cancel, on_side_effect=cancel.set)
        self.assertTrue(result["cancelled"])
        self.assertEqual(list((self.root / "runtime").iterdir()), [])

    def test_oversized_unicode_task_is_preserved_off_command_line(self):
        task = '🦊"\\' * 14000
        with ExitStack() as cleanup:
            args, initial = _terminal_args(["codex.exe"], self.root, "full_access", task, self.root, cleanup)
        self.assertEqual(args[-1], initial)
        self.assertLess(len(initial), 400)
        self.assertIn("--dangerously-bypass-approvals-and-sandbox", args)
        self.assertEqual((self.root / "initial-task.txt").read_text(encoding="utf-8"), task)

    def test_npm_wrapper_fits_but_native_overflows_and_workspace_can_read_task(self):
        workspace = self.root / "workspace"
        workspace.mkdir()
        existing = workspace / ".agent-switch-task-existing.txt"
        existing.write_text("user file", encoding="utf-8")
        npm = [str(self.root / "node.exe"), str(self.root / "npm/codex.js")]
        native = str(self.root / "npm/node_modules/@openai/codex-win32-x64/vendor/x86_64-pc-windows-msvc/codex/codex.exe")
        with ExitStack() as cleanup:
            args, _ = _terminal_args(npm, workspace, "workspace_write", "x", self.root, cleanup)
            # Fill the actual wrapper command, including its args and quotes, up to 32,760.
            base = len(subprocess.list2cmdline(args).encode("utf-16-le")) // 2
            task = "x" * (32761 - base)
            inline = [*args[:-1], task]
            self.assertEqual(len(subprocess.list2cmdline(inline).encode("utf-16-le")) // 2, 32760)
            self.assertGreaterEqual(len(subprocess.list2cmdline([native, *inline[2:]]).encode("utf-16-le")) // 2, 32767)
            result, initial = _terminal_args(npm, workspace, "workspace_write", task, self.root, cleanup)
            self.assertEqual(result[-1], initial)
            staged, = set(workspace.glob(".agent-switch-task-*.txt")) - {existing}
            self.assertIn(str(staged), initial)
            self.assertEqual(staged.read_bytes(), task.encode("utf-8"))
            self.assertNotIn("--add-dir", result)
        self.assertEqual(list(workspace.iterdir()), [existing])

    def test_temporary_task_cleanup_preserves_user_replacement(self):
        with ExitStack() as cleanup:
            _terminal_args(["codex.exe"], self.root, "workspace_write", "a" * 35000, self.root, cleanup)
            staged, = self.root.glob(".agent-switch-task-*.txt")
            staged.rename(self.root / "original-input.txt")
            staged.write_text("replacement", encoding="utf-8")
        self.assertEqual(staged.read_text(encoding="utf-8"), "replacement")

    def test_path_order_prefers_earlier_official_npm_shim(self):
        npm, desktop = self.root / "npm", self.root / "desktop"
        entry = npm / "node_modules" / "@openai" / "codex" / "bin" / "codex.js"
        entry.parent.mkdir(parents=True)
        entry.touch()
        (npm / "codex.cmd").touch()
        (npm / "node.exe").touch()
        desktop.mkdir()
        (desktop / "codex.exe").touch()
        with patch.dict(os.environ, {"PATH": f"{npm};{desktop}"}):
            self.assertEqual(find_codex_terminal_command(), [str(npm / "node.exe"), str(entry)])
        with patch.dict(os.environ, {"PATH": f"{desktop};{npm}"}):
            self.assertEqual(find_codex_terminal_command(), [str(desktop / "codex.exe")])
