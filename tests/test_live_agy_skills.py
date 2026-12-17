"""Exercise the installed Windows agy against a local OpenAI-compatible Gateway."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import tempfile
import threading
import unittest
from unittest.mock import patch

from agent_switch.agy_runner import _settings, run_agy_direct
from agent_switch.antigravity_config import provider_config
from agent_switch.app_nodes import find_agy_command
from agent_switch.skill_bindings import SkillReadCheck


@unittest.skipUnless(os.name == "nt" and os.environ.get("AGENT_SWITCH_TEST_REAL_CLI") == "1",
                     "Requires installed Windows agy")
class InstalledAgyTests(unittest.TestCase):
    def test_only_required_reading_is_granted(self):
        for scenario in ("no_grant", "grant", "grant_edit", "outside", "write"):
            with self.subTest(scenario=scenario):
                self._exercise(scenario)

    def _exercise(self, scenario):
        command = find_agy_command()
        self.assertTrue(command, "Install agy to run the opt-in CLI tests")
        base = Path(__file__).resolve().parents[1] / ".test-tmp"
        base.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(dir=base)
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        runtime = root / "运行目录 (test), with spaces"
        project = root / "project"
        (project / ".git").mkdir(parents=True)
        private = root / "outside.md"
        private.write_text("Private fixture", encoding="utf-8")
        target = project / "output.md"
        source = root / "sample"
        (source / "review").mkdir(parents=True)
        (source / "SKILL.md").write_text("---\nname: sample\ndescription: Local test\n---\nEntry fixture")
        (source / "review/MODULE.md").write_text("Module fixture")
        check = SkillReadCheck([{"name": source.name, "required": True, "modules": ["review/MODULE.md"]}])
        jobs, outputs, steps = [], [], []

        class Model(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                messages = data["messages"]
                if not jobs:
                    for msg in messages:
                        if msg.get("role") == "user":
                            for line in str(msg["content"]).splitlines():
                                if "required_reading" in line and line.strip().endswith(".md"):
                                    jobs.append(("read_file", {"Path": line.strip()}))
                    if scenario == "outside":
                        jobs.append(("read_file", {"Path": str(private)}))
                    if scenario == "write":
                        jobs.append(("write_file", {"Path": str(target), "Content": "Forbidden"}))
                tools = [m["content"] for m in messages if m.get("role") == "tool"]
                outputs[:] = tools
                i = len(tools)
                if i < len(jobs) and not any("permission denied" in t.lower() for t in tools):
                    name, args = jobs[i]
                    delta = {"role": "assistant", "tool_calls": [
                        {"index": 0, "id": f"call_{i}", "type": "function",
                         "function": {"name": name, "arguments": json.dumps(args)}}]}
                    reason = "tool_calls"
                else:
                    receipts = re.findall(r"AS-READ-[a-f0-9]{16}", str(tools))
                    delta = {"role": "assistant", "content": "Done\n" + " ".join(receipts)}
                    reason = "stop"
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                for payload, finish in ((delta, None), ({}, reason)):
                    chunk = {"id": "chatcmpl-test", "object": "chat.completion.chunk", "model": "local-fixture",
                             "choices": [{"index": 0, "delta": payload, "finish_reason": finish}]}
                    self.wfile.write(b"data: " + json.dumps(chunk).encode() + b"\n\n")
                self.wfile.write(b"data: [DONE]\n\n")

        server = ThreadingHTTPServer(("127.0.0.1", 0), Model)
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        url = f"http://127.0.0.1:{server.server_port}"
        config = provider_config({}, url, "test-local-only", "openai", "local-fixture")
        # agy gives TEMP special treatment. Keep it separate from the test documents.
        isolated = root / "isolated"
        isolated.mkdir()

        def local_environment(**kwargs):
            home, = runtime.glob("agy-*/gemini/config")
            (home / "config.json").write_text(json.dumps(config), encoding="utf-8")
            env = {k: os.environ[k] for k in ("PATH", "SYSTEMROOT", "SYSTEMDRIVE", "COMSPEC", "PATHEXT", "WINDIR")}
            for k in ("USERPROFILE", "HOME", "TEMP", "TMP", "TMPDIR", "APPDATA", "LOCALAPPDATA", "PROGRAMDATA"):
                env[k] = str(isolated)
            for k in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
                env[k] = "http://127.0.0.1:1"
            env.update(NO_PROXY="localhost,127.0.0.1", AGY_LLM_GATEWAY_URL=url,
                       AGY_LLM_GATEWAY_API_KEY="test-local-only")
            return env

        def rules(mode, *, copies):
            return _settings(mode, copies=None if scenario == "no_grant" else copies)

        with patch("agent_switch.agy_runner.build_cli_env", side_effect=local_environment), \
                patch("agent_switch.agy_runner._settings", side_effect=rules):
            result = run_agy_direct(
                agy_command=command, model="local-fixture", effort="", prompt="Check the files.",
                permission_mode="workspace_write" if scenario == "grant_edit" else "workspace_read",
                workspace_dir=str(project), runtime_root=runtime,
                timeout_seconds=35, cancel_event=threading.Event(), closing_check=lambda: False,
                node_name="Local", skill_dirs=[source], required_skills=[source.name], skill_check=check,
                on_step=lambda *event: steps.append(event))
        self.assertFalse(target.exists())
        self.assertEqual(len(jobs), 2 + int(scenario in ("outside", "write")), result.get("error_message"))
        self.assertNotIn("Private fixture", str(outputs))
        self.assertNotIn("AS-READ-", str(steps))
        if scenario != "no_grant":
            self.assertIn("Entry fixture", outputs[0])
            self.assertIn("Module fixture", outputs[1])
        if scenario in ("grant", "grant_edit"):
            self.assertFalse(result["failed"], result.get("error_message"))
            self.assertEqual(check.verify(result["text"]), "Done")
        else:
            self.assertTrue(result["failed"])
            self.assertIn("权限被拒绝", result["error_message"])
        self.assertEqual(list(runtime.iterdir()), [])
