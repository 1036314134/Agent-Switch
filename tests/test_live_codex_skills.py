"""Exercise the installed CLI's actual file tool against a local Responses fixture."""
import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import re
import tempfile
import threading
import unittest
from unittest.mock import patch

from agent_switch.codex_cli_runner import run_codex_cli_direct
from agent_switch.skill_bindings import SkillReadCheck


@unittest.skipUnless(os.name == "nt" and os.environ.get("AGENT_SWITCH_TEST_REAL_CLI") == "1",
                     "requires local Windows Codex CLI, uses no model account")
class InstalledCodexTests(unittest.TestCase):
    def test_read_only_files_from_ignored_project(self):
        self._exercise_reads(disconnect=False)

    def test_resume_after_first_tool_keeps_its_output(self):
        # Force the first disconnect to reach the runner without waiting through CLI backoff.
        with patch("agent_switch.codex_cli_runner.CODEX_NATIVE_MAX_RETRIES", 0):
            self._exercise_reads(disconnect=True)

    def _exercise_reads(self, *, disconnect):
        base = Path(__file__).resolve().parents[1] / ".test-tmp"
        base.mkdir(exist_ok=True)
        sandbox = tempfile.TemporaryDirectory(dir=base)
        self.addCleanup(sandbox.cleanup)
        root = Path(sandbox.name)
        runtime = root / "cli runs"
        project = root / "project"
        project.mkdir()
        (project / ".gitignore").write_text("/*\n/working/\n")
        skill = root / "fixture-review"
        (skill / "review").mkdir(parents=True)
        (skill / "SKILL.md").write_text("---\nname: fixture-review\ndescription: Testing\n---\nEntry-Content")
        (skill / "review/MODULE.md").write_text("Module-Content")
        check = SkillReadCheck([{"name": skill.name, "required": True, "modules": ["review/MODULE.md"]}])
        responses = []
        calls = []
        failures = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                if not self.path.endswith("/responses"):
                    self.send_error(404)
                    return
                try:
                    body = self.rfile.read(int(self.headers["Content-Length"]))
                    if self.headers.get("Content-Encoding") == "zstd":
                        import zstandard
                        body = zstandard.ZstdDecompressor().decompress(body, max_output_size=4000000)
                    request = json.loads(body)
                    item = self.answer(request)
                except Exception as exc:
                    failures.append(str(exc))
                    self.send_error(400)
                    return
                response = {"id": "resp_" + str(len(calls)), "object": "response", "model": request["model"]}
                events = [
                    {"type": "response.created", "response": {**response, "status": "in_progress"}},
                    {"type": "response.output_item.added", "output_index": 0, "item": item},
                    {"type": "response.output_item.done", "output_index": 0, "item": item},
                    {"type": "response.completed", "response": {**response, "status": "completed", "output": [item],
                        "usage": {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15}}},
                ]
                if disconnect and len(calls) == 2:
                    events = events[:1]
                data = "".join("event: " + e["type"] + "\ndata: " + json.dumps(e) + "\n\n" for e in events).encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def answer(self, request):
                outputs = [m["output"] for m in request["input"] if m.get("type") == "function_call_output"]
                calls.append(len(outputs))
                if len(calls) > len(check.receipts) + 1 + int(disconnect):
                    raise AssertionError("missing or repeated tool output")
                if len(outputs) < len(check.receipts):
                    names = [t.get("name") for t in request["tools"]]
                    tool = "exec_command" if "exec_command" in names else "shell_command"
                    assert tool in names, names
                    messages = "\n".join(c.get("text", "") for m in request["input"] if m.get("role") == "user"
                                         for c in m.get("content", []))
                    assert not re.search(r"AS-READ-[a-f0-9]{16}", messages)
                    paths = [Path(line) for line in messages.splitlines() if "required_reading" in line and line.endswith(".md")]
                    assert len(paths) == len(check.receipts) and all(p.resolve().is_relative_to(runtime) for p in paths)
                    index = len(outputs)
                    command = "Get-Content -Raw -Encoding UTF8 -LiteralPath '" + str(paths[index]).replace("'", "''") + "'"
                    key = "cmd" if tool == "exec_command" else "command"
                    args = {key: command}
                    if key == "cmd":
                        args.update(max_output_tokens=12000, login=False)
                    return {"type": "function_call", "name": tool, "call_id": f"call_read_{index}",
                            "id": f"fc_{index}", "arguments": json.dumps(args)}
                responses.extend(outputs)
                return {"type": "message", "id": "msg_final", "role": "assistant", "status": "completed",
                        "content": [{"type": "output_text", "text": "Review completed", "annotations": []}]}

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        steps = []
        effects = []
        # Keep the installed sandbox's proxy ports. Changing them can trigger
        # Windows setup for every isolated CLI home, even for local tests.
        with patch.dict(os.environ, {"NO_PROXY": "localhost,127.0.0.1,::1"}):
            result = run_codex_cli_direct(
                base_url=f"http://127.0.0.1:{server.server_port}/v1", api_key="test-local-only",
                model="gpt-5.4", effort="low", node_name="Local", prompt="Review the example.",
                permission_mode="workspace_read", workspace_dir=str(project), runtime_root=runtime,
                skill_dirs=[skill], required_skills=[skill.name], skill_check=check,
                timeout_seconds=45, cancel_event=threading.Event(), closing_check=lambda: False,
                pipeline_recovery=disconnect, on_side_effect=lambda: effects.append(True),
                on_step=lambda *s: steps.append(s))
        self.assertFalse(failures, failures)
        self.assertFalse(result.get("failed"), result.get("error_message"))
        output = str(responses)
        self.assertNotIn("tokens truncated", output)
        self.assertIn("Entry-Content", output)
        self.assertIn("Module-Content", output)
        self.assertEqual(set(re.findall(r"AS-READ-[a-f0-9]{16}", output)), set(check.receipts.values()))
        self.assertEqual(check.verify(result["text"]), "Review completed")
        if disconnect:
            self.assertEqual(calls, [0, 1, 1, 2])
            self.assertEqual(sum("续接原会话" in title for _, title, _ in steps), 1)
            self.assertFalse(effects)
        self.assertNotIn("AS-READ-", str(steps))
        self.assertEqual(list(runtime.iterdir()), [])
