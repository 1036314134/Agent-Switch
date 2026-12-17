"""Opt-in native Gemini CLI integration test. The model endpoint is a loopback fixture."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from agent_switch.gemini_cli_runner import build_cli_env, find_gemini_command, run_gemini_cli_direct
from agent_switch.skill_bindings import SkillReadCheck


@unittest.skipUnless(os.environ.get("AGENT_SWITCH_TEST_REAL_CLI") == "1", "Requires installed Gemini CLI")
class GeminiSkillIntegrationTests(unittest.TestCase):
    def test_read_only_skill_copies_do_not_widen_project_access(self):
        self._check_skill_reads(disconnect=False)

    def test_network_recovery_keeps_original_skill_result_and_prompt(self):
        self._check_skill_reads(disconnect=True)

    def _check_skill_reads(self, *, disconnect):
        command = find_gemini_command()
        base = Path(__file__).resolve().parents[1] / ".test-tmp"
        base.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(dir=base)
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        runtime = root / "运行目录, with spaces"
        project = root / "paper"
        (project / ".git").mkdir(parents=True)
        (project / "working").mkdir()
        (project / ".gitignore").write_text("/*\n!/main.md\n/working/\n", encoding="utf-8")
        (project / "main.md").write_text("Visible project fixture", encoding="utf-8")
        (project / "working" / "mirror.md").write_text("Ignored fixture", encoding="utf-8")
        private = root / "outside.md"
        private.write_text("Outside fixture", encoding="utf-8")
        src = root / "sample"
        (src / "review").mkdir(parents=True)
        # Approximate research suites with multi-page entry and module documents.
        entry = "---\nname: sample\ndescription: Synthetic fixture\n---\nRead the entry"
        (src / "SKILL.md").write_text(entry + "\nSynthetic research entry paragraph for the local fixture." * 950)
        (src / "review" / "MODULE.md").write_text("Read the module\n" + "Research module test paragraph.\n" * 1500)
        check = SkillReadCheck([{"name": src.name, "required": True, "modules": ["review/MODULE.md"]}])
        paths = []
        results = []
        restored = []

        class Model(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                parts = [part for msg in data.get("contents", []) for part in msg.get("parts", [])]
                if not paths:
                    for part in parts:
                        paths.extend(line.strip() for line in part.get("text", "").splitlines()
                                     if "required_reading" in line and line.endswith(".md"))
                    if len(paths) != 2 or not all(Path(p).resolve().is_relative_to(runtime) for p in paths):
                        self.send_error(400, "Expected the two generated skill paths")
                        return
                    paths.extend([str(project / "main.md"), str(project / "working" / "mirror.md"), str(private)])
                elif disconnect and len(results) == 4 and not restored:
                    # Capture the request following the forced mid-session disconnect.
                    restored.extend(parts)
                elif len(results) < len(paths):
                    results.append(str(parts[-1].get("functionResponse", {}).get("response", "")))
                    if disconnect and len(results) == 4:
                        # Break the connection after three reads and an ignored file.
                        time.sleep(1)
                        self.close_connection = True
                        return
                if len(results) < len(paths):
                    output = {"functionCall": {"name": "read_file", "args": {"file_path": paths[len(results)]}}}
                else:
                    # Let the CLI's startup I/O drain before closing its Windows event loop.
                    time.sleep(1)
                    receipts = re.findall(r"AS-READ-[a-f0-9]{16}", " ".join(results))
                    output = {"text": "Done\n" + " ".join(receipts)}
                reply = {"candidates": [{"content": {"role": "model", "parts": [output]}, "finishReason": "STOP"}]}
                raw = json.dumps(reply).encode()
                streaming = ":streamGenerateContent" in self.path
                body = b"data: " + raw + b"\n\n" if streaming else raw
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream" if streaming else "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        server = ThreadingHTTPServer(("127.0.0.1", 0), Model)
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        env = build_cli_env()
        for key in ("HOME", "USERPROFILE", "LOCALAPPDATA", "APPDATA", "TEMP", "TMP", "TMPDIR"):
            env[key] = str(root)
        env.update(HTTP_PROXY="http://127.0.0.1:1", HTTPS_PROXY="http://127.0.0.1:1",
                   ALL_PROXY="http://127.0.0.1:1", NO_PROXY="127.0.0.1,localhost")
        steps = []
        with patch("agent_switch.gemini_cli_runner.build_cli_env", return_value=env):
            result = run_gemini_cli_direct(
                gemini_command=command, base_url=f"http://127.0.0.1:{server.server_port}", api_key="test-local",
                model="gemini-2.5-flash", effort="", prompt="Check the files.", permission_mode="workspace_read",
                workspace_dir=str(project), timeout_seconds=45, cancel_event=threading.Event(),
                closing_check=lambda: False, node_name="Local", runtime_root=runtime,
                pipeline_recovery=disconnect,
                skill_dirs=[src], required_skills=[src.name], skill_check=check,
                on_step=lambda *args: steps.append(args))
        self.assertFalse(result.get("failed"), result.get("error_message"))
        if disconnect:
            self.assertEqual(sum(s[0] == "retry" for s in steps), 1)
            self.assertEqual(sum("Check the files." in p.get("text", "") for p in restored), 1)
            restored_tools = [p["functionResponse"] for p in restored if "functionResponse" in p]
            self.assertEqual(len(restored_tools), 4)
            self.assertIn("Read the entry", str(restored_tools[0]))
            self.assertIn("ignored", str(restored_tools[3]).lower())
        self.assertEqual(len(results), 5)
        self.assertIn("Read the entry", results[0])
        self.assertIn("Read the module", results[1])
        self.assertIn("Visible project fixture", results[2])
        self.assertIn("ignored", results[3].lower())
        self.assertIn("not in workspace", results[4].lower())
        self.assertEqual(set(re.findall(r"AS-READ-[a-f0-9]{16}", result["text"])), set(check.receipts.values()))
        self.assertEqual(check.verify(result["text"]), "Done")
        self.assertNotIn("Read the entry", str(steps))
        self.assertNotIn("AS-READ-", str(steps))
        self.assertFalse(any(Path(f).exists() for f in paths[:2]))
