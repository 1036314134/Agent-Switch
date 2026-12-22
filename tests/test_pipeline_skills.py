"""Offline workers check native skill directories during a real pipeline dispatch."""
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from agent_switch.codex_terminal_runner import run_codex_terminal_direct
from agent_switch.skill_bindings import SkillReadCheck
from agent_switch.storage import Store
from agent_switch.subagents import SubagentManager
from tests.test_subagents import MemoryCipher


WORKER = r'''
import json, os, re, sys
from pathlib import Path
client, *args = sys.argv[1:]
prompt = sys.stdin.buffer.read().decode("utf-8")
if client == "antigravity":
    home = Path(next(x.split("=", 1)[1] for x in args if x.startswith("--gemini_dir="))) / "config"
    prompt = json.loads(prompt)["message"]["content"]
elif client == "gemini":
    home = Path(os.environ["GEMINI_CLI_HOME"]) / ".gemini"
else:
    home = Path(os.environ["CODEX_HOME"])
skills = sorted(p.parent.name for p in (home / "skills").glob("*/SKILL.md") if p.read_text() == "private fixture")
record = {"prompt": prompt, "home": str(home), "skills": skills}
answer = "ok"
if "【必读 Skill】" in prompt:
    files = [Path(s) for s in prompt.split("【必读 Skill】")[-1].splitlines()[1:] if s.strip()]
    assert all(p.is_absolute() and p.suffix.lower() == ".md" for p in files)
    receipts = []
    for file in files:
        raw = file.read_text(encoding="utf-8")
        assert raw.startswith("private fixture")
        receipts.append(re.search(r"AS-READ-[0-9a-f]{16}", raw).group(0))
    record["files"] = [str(f) for f in files]
    if "skip-last" in prompt:
        receipts.pop()
    if "skip-cli-only" in prompt and client == "cli":
        receipts.clear()
    answer += "\n" + " ".join(receipts)
Path(__file__).with_name(client + ".json").write_text(json.dumps(record), encoding="utf-8")
if "throttle-after-read" in prompt and client == "cli":
    command = "Get-Content -Raw -Encoding UTF8 -LiteralPath '" + str(files[0]) + "'"
    if "mixed-command" in prompt:
        command += "; Update-File"
    item = {"id":"c1", "type":"command_execution", "command":command}
    print(json.dumps({"type":"item.started", "item":item}))
    print(json.dumps({"type":"item.completed", "item":dict(item, exit_code=0, aggregated_output=raw)}))
    print(json.dumps({"type":"error", "message":"HTTP 429 Too Many Requests"}))
    sys.exit(1)
if client == "antigravity":
    print(json.dumps({"event":"result", "result":{"status":"SUCCESS", "response":answer}}))
elif client == "gemini":
    print(json.dumps({"type":"message", "role":"assistant", "content":answer, "delta":True}))
    print(json.dumps({"type":"result", "status":"success"}))
else:
    print(json.dumps({"type":"item.completed", "item":{"type":"agent_message","text":answer}}))
    print(json.dumps({"type":"turn.completed"}))
'''


class PipelineSkillTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.home = self.root / "codex"
        self.home.mkdir()
        (self.home / "auth.json").write_text("{}")
        self.work = self.root / "project"
        self.work.mkdir()
        script = self.root / "worker.py"
        script.write_text(WORKER, encoding="utf-8")
        cmd = [sys.executable, str(script)]
        agents = self.agents = SubagentManager(
            Store(self.root / "state", cipher=MemoryCipher()), Mock(), "http://127.0.0.1:0",
            allow_local_upstream=True, codex_home=self.home, gemini_home=self.root / "gemini",
            codex_command=cmd + ["cli"], gemini_command=cmd + ["gemini"],
        )
        self.addCleanup(agents.close)
        agents.app_commands = {name: cmd + [name] for name in ("codex", "antigravity")}
        self.pm = agents.pipelines
        self.nodes = []
        for i, (name, protocol) in enumerate((("codex", "openai"), ("gemini", "gemini"))):
            ep = agents.save_endpoint({
                "name": "Worker" + str(i), "protocol": protocol, "api_mode": name + "_cli",
                "base_url": f"http://127.0.0.1:{8100 + i}", "api_key": "test", "model": "test",
                "max_permission_mode": "workspace_write", "enabled": True,
            })["endpoint"]
            self.nodes.append("endpoint:" + ep["id"])

    def install(self, name, *, gemini=False):
        skill = (self.root / "gemini/config" if gemini else self.home) / "skills" / name
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text("private fixture")
        return skill

    def dispatch(self, nodes, *, status="completed", **data):
        pipe = self.pm.start_pipeline({"workspace_dir": str(self.work), "topic": "test", "node_order": nodes, **data})
        done = self.pm.wait_pipeline(pipe["id"], timeout_seconds=15)
        self.assertEqual(done["status"], status, done["error_message"])
        return done

    def capture(self, client):
        record = json.loads((self.root / (client + ".json")).read_text("utf-8"))
        self.assertNotIn("private fixture", record["prompt"])
        if client != "codex":
            self.assertFalse(Path(record["home"]).exists())
        return record

    def test_empty_installation_can_run_a_template_and_an_optional_override(self):
        self.assertEqual(self.agents.list_available_skills(), [])
        tid = self.pm.save_template({"name": "No installation", "stages": [
            {"task_type": "writing"},
            {"task_type": "review", "skill_bindings": [{"name": "missing", "modules": ["review.md"]}]},
        ]})["template"]["id"]
        result = self.dispatch(self.nodes[:1], template_id=tid)
        self.assertEqual(len(result["child_run_ids"]), 2)
        for rid in result["child_run_ids"]:
            run = self.agents.get_run(rid)
            self.assertEqual(run["skills"], [])
            self.assertEqual(run["result_text"], "ok")
        self.assertNotIn("missing", self.capture("cli")["prompt"])

    def test_template_skills_reach_parallel_cli_homes_and_omit_missing_skills(self):
        root = self.install("paper-workflow")
        for folder in ("00-planning", "06-review"):
            (root / folder).mkdir()
            (root / folder / "MODULE.md").write_text("private fixture module")
        self.install("academic-research-suite")
        self.install("extra-tool", gemini=True)
        self.install("research-iteration")
        self.install("unrelated")
        tid = self.pm.save_template({"name": "Example", "stages": [{"parallel": True, "steps": [
            {"task_type": "review", "custom_instructions": "调用 extra-tool 技能。"},
            {"module_id": "blueprint_spec"},
        ]}]})["template"]["id"]
        self.dispatch(self.nodes, template_id=tid)
        first, second = self.capture("cli"), self.capture("gemini")
        self.assertEqual(first["skills"], ["extra-tool", "paper-workflow"])
        self.assertIn(self.pm.research.purpose("review"), first["prompt"])
        self.assertIn("paper-workflow/06-review/MODULE.md", first["prompt"])
        self.assertNotIn("00-planning", first["prompt"])
        self.assertEqual(first["prompt"].count("extra-tool"), 1)
        self.assertEqual(second["skills"], ["paper-workflow"])
        self.assertIn("paper-workflow/00-planning/MODULE.md", second["prompt"])
        self.assertNotIn("experiment-design.md", second["prompt"])
        self.assertNotIn("academic-research-suite", second["prompt"])
        self.assertTrue((root / "SKILL.md").is_file())

    def test_explicit_skill_name_does_not_make_recommended_modules_required(self):
        root = self.install("paper-workflow")
        (root / "07-literature").mkdir()
        (root / "07-literature/MODULE.md").write_text("private fixture module")
        self.install("academic-research-suite")
        self.dispatch(self.nodes[:1], stages=[{"module_id": "lit_survey", "permission_mode": "workspace_read",
                                               "custom_instructions": "调用 paper-workflow 技能。"}])
        record = self.capture("cli")
        self.assertEqual(record["skills"], ["paper-workflow"])
        self.assertIn("paper-workflow/07-literature/MODULE.md", record["prompt"])
        self.assertNotIn("【必读 Skill】", record["prompt"])

    def test_temporary_steps_use_policy_and_desktop_native_directories(self):
        root = self.install("paper-workflow")
        (root / "02-figures").mkdir()
        (root / "02-figures/MODULE.md").write_text("private fixture module")
        self.install("scientific-visualization", gemini=True)
        self.install("extra-tool", gemini=True)
        nodes = ["app:codex", "app:antigravity"]
        for node in nodes:
            self.agents.update_pool_node({"node_id": node, "enabled": True, "max_permission_mode": "workspace_read"})
        self.pm.research.configure({"task_type": "review", "policy": {"instructions": "使用 $extra-tool"}})
        self.dispatch(nodes, stages=[{"parallel": True, "steps": [{"task_type": "figure_design"}, {"task_type": "review"}]}])
        codex, agy = self.capture("codex"), self.capture("antigravity")
        self.assertEqual(Path(codex["home"]), self.home)
        self.assertIn("paper-workflow/02-figures/MODULE.md", codex["prompt"])
        self.assertNotIn("scientific-visualization", codex["prompt"])
        self.assertEqual(agy["skills"], ["extra-tool", "paper-workflow"])
        self.assertIn("使用 $extra-tool", agy["prompt"])
        blocked = self.dispatch(nodes[:1], stages=[{"task_type": "review"}], status="failed")
        self.assertIn("extra-tool", blocked["error_message"])
        routed = self.dispatch(nodes, stages=[{"task_type": "review"}])
        self.assertEqual(self.agents.get_run(routed["child_run_ids"][0])["node_id"], "app:antigravity")
        self.assertEqual([p.name for p in (self.home / "skills").iterdir()], ["paper-workflow"])

    def test_negative_instructions_exclude_auto_suggestions(self):
        self.install("paper-workflow")
        self.install("helper")
        self.dispatch(self.nodes[:1], stages=[{
            "task_type": "review", "custom_instructions": "不要调用 paper-workflow 技能，使用 helper 技能。",
        }])
        record = self.capture("cli")
        self.assertEqual(record["skills"], ["helper"])
        self.assertEqual(record["prompt"].count("paper-workflow"), 1)

    def test_required_documents_reach_each_runner_and_do_not_leak_into_results(self):
        source = self.install("paper-workflow")
        doc = source / "review/MODULE.md"
        doc.parent.mkdir()
        doc.write_text("private fixture module")
        bindings = [{"name": source.name, "required": True, "modules": ["review/MODULE.md"]}]
        self.pm.research.configure({"task_type": "review", "policy": {"skill_bindings": bindings}})
        self.assertEqual(self.agents.snapshot()["available_skills"][0]["modules"], ["review/MODULE.md"])
        for name, node in zip(("cli", "gemini", "codex", "antigravity"), [*self.nodes, "app:codex", "app:antigravity"]):
            with self.subTest(client=name):
                if node.startswith("app:"):
                    self.agents.update_pool_node({"node_id": node, "enabled": True, "max_permission_mode": "workspace_read"})
                result = self.dispatch([node], stages=[{"task_type": "review"}])
                run = self.agents.get_run(result["child_run_ids"][0])
                self.assertEqual(run["result_text"], "ok")
                self.assertEqual(run["skill_bindings"], bindings)
                self.assertTrue(any("已核验" in s["title"] and "review/MODULE.md" in s["detail"]
                                    for s in run["steps"]))
                self.assertNotIn("AS-READ-", str(run["result_text"]))
                record = self.capture(name)
                self.assertNotRegex(record["prompt"], r"AS-READ-[0-9a-f]{16}")
                self.assertEqual(len(record["files"]), 2)
                self.assertFalse(any(Path(f).exists() for f in record["files"]))
                self.assertEqual(doc.read_text(), "private fixture module")
                self.assertEqual((source / "SKILL.md").read_text(), "private fixture")

    def test_missing_receipt_stops_the_pipeline_and_missing_optional_module_does_not(self):
        source = self.install("paper-workflow")
        (source / "rules.md").write_text("private fixture rules")
        binding = {"name": source.name, "required": True, "modules": ["rules.md"]}
        step = {"task_type": "review", "skill_bindings": [binding], "custom_instructions": "skip-last"}
        failed = self.dispatch(self.nodes, stages=[step, {"task_type": "writing"}], status="failed")
        self.assertIn("rules.md", failed["error_message"])
        self.assertIn("阅读回执", failed["error_message"])
        self.assertEqual(len(failed["child_run_ids"]), 1)
        self.assertFalse((self.root / "gemini.json").exists())
        binding["modules"] = ["missing.md"]
        absent = self.dispatch(self.nodes, stages=[step], status="failed")
        self.assertEqual(absent["child_run_ids"], [])
        self.assertIn("missing.md", absent["error_message"])
        binding["required"] = False
        self.dispatch(self.nodes[:1], stages=[step])
        self.assertNotIn("missing.md", self.capture("cli")["prompt"])

    def test_only_unread_readonly_task_can_try_another_allowed_node(self):
        skill = self.install("paper-workflow")
        step = {"task_type": "writing", "skill_bindings": [{"name": skill.name, "required": True}],
                "custom_instructions": "skip-cli-only"}
        self.dispatch(self.nodes, stages=[step], status="failed")
        self.assertFalse((self.root / "gemini.json").exists())
        step["task_type"] = "review"
        result = self.dispatch(self.nodes, stages=[step])
        self.assertEqual(len(result["child_run_ids"]), 1)
        self.assertNotEqual(self.capture("gemini")["files"], self.capture("cli")["files"])

    def test_throttled_revision_can_switch_after_a_verified_skill_read_only(self):
        skill = self.install("paper-workflow")
        step = {"task_type": "revision", "skill_bindings": [{"name": skill.name, "required": True}],
                "custom_instructions": "throttle-after-read"}
        pipe = self.dispatch(self.nodes, stages=[step])
        self.assertEqual(len(pipe["child_run_ids"]), 1)
        run = self.agents.get_run(pipe["child_run_ids"][0])
        self.assertIn("读取 Skill 后中断", [s["title"] for s in run["steps"]])
        self.assertEqual(sum(s["kind"] == "failover" for s in run["steps"]), 1)
        self.assertNotEqual(self.capture("gemini")["files"], self.capture("cli")["files"])

    def test_mixed_skill_command_cannot_authorize_replaying_a_revision(self):
        skill = self.install("paper-workflow")
        step = {"task_type": "revision", "skill_bindings": [{"name": skill.name, "required": True}],
                "custom_instructions": "throttle-after-read mixed-command"}
        pipe = self.dispatch(self.nodes, stages=[step], status="failed")
        self.assertIn("先核对文件", pipe["error_message"])
        self.assertFalse((self.root / "gemini.json").exists())

    def test_receipts_are_attempt_specific_and_empty_answers_fail(self):
        src = self.install("tool")
        checks = []
        for i in range(2):
            check = SkillReadCheck([{"name": src.name, "required": True, "modules": []}])
            check.copy_skill(src, self.root / str(i))
            checks.append(check)
        marker = next(iter(checks[0].receipts.values()))
        with self.assertRaisesRegex(ValueError, "未收到"):
            checks[1].verify("ok\n" + marker)
        with self.assertRaisesRegex(ValueError, "缺少任务结果"):
            checks[0].verify(marker)

    def test_missing_or_blocked_explicit_skills_stop_before_launch(self):
        self.install("helper")
        self.install("research-iteration")
        for text in ("调用 missing-skill 技能", "调用技能 missing-skill", "$missing-skill",
                     "调用 helper、missing-skill 技能", "使用技能：`missing-skill`"):
            with self.subTest(text=text), self.assertRaisesRegex(ValueError, "未找到.*missing-skill"):
                self.pm._pipeline_skills([], text)
        for text in ("调用 research-iteration 技能", "$research-iteration"):
            with self.subTest(text=text), self.assertRaisesRegex(ValueError, "禁止挂载"):
                self.pm._pipeline_skills([], text)
        failed = self.dispatch(self.nodes, stages=[{"task_type": "review",
                                                  "custom_instructions": "调用 missing-skill 技能"}], status="failed")
        self.assertIn("missing-skill", failed["error_message"])
        self.assertEqual(failed["child_run_ids"], [])
        self.assertFalse((self.root / "cli.json").exists())

    def test_prose_numbers_environment_and_math_are_not_skills(self):
        for text in ("使用 CPU 并检查 GPU 变量", "Use the English title and figure labels.",
                     "每次收取 $12.50，最多 $100", "$env:PATH 和 $CODEX_HOME、$HOME、${VAR}、$work_dir",
                     "公式 $x$ 或 $alpha$。", "禁止调用技能 missing-skill。无需使用 $missing-skill。"):
            with self.subTest(text=text):
                self.assertEqual(self.pm._pipeline_skills(["absent"], text), ([], []))

    def test_site_restrictions_drop_only_optional_skills(self):
        self.install("paper-workflow")
        self.agents.save_domain_policy({"domain": "127.0.0.1", "disallow_skills": True})
        self.dispatch(self.nodes[:1], stages=[{"task_type": "writing"}])
        capture = self.capture("cli")
        self.assertEqual(capture["skills"], [])
        self.assertNotIn("paper-workflow", capture["prompt"])
        failed = self.dispatch(self.nodes, stages=[{"task_type": "writing", "custom_instructions": "调用 paper-workflow"}],
                               status="failed")
        self.assertIn("禁止挂载", failed["error_message"])

    @unittest.skipUnless(os.name == "nt", "Visible terminal is Windows only")
    def test_terminal_uses_the_isolated_home_without_opening_a_console(self):
        skill = self.install("paper-workflow")
        reading = SkillReadCheck([{"name": skill.name, "required": True, "modules": []}])
        def check(args, *, env, **kwargs):
            home = Path(env["CODEX_HOME"])
            self.assertNotEqual(home, self.home)
            self.assertTrue((home / "skills/paper-workflow/SKILL.md").is_file())
            self.assertIn("paper-workflow", args[-1])
            self.assertNotIn("private fixture", args[-1])
            copy = Path(args[-1].splitlines()[-1])
            self.assertNotEqual(copy.resolve(), (skill / "SKILL.md").resolve())
            self.assertEqual((home / "skills/paper-workflow/SKILL.md").read_text(), "private fixture")
            monitor.final_text = "ok\n" + copy.read_text().splitlines()[-1]
            return Mock()

        monitor = Mock(status="completed", final_text="ok", usage=None, poll=lambda: [])
        with (patch("agent_switch.codex_terminal_runner.subprocess.Popen", side_effect=check),
              patch("agent_switch.codex_terminal_runner.CodexRolloutMonitor", return_value=monitor)):
            res = run_codex_terminal_direct(
                codex_command=[sys.executable], base_url="http://127.0.0.1:0", api_key="secret", model="test",
                effort="", prompt="test", permission_mode="workspace_read", workspace_dir=str(self.work),
                timeout_seconds=10, cancel_event=threading.Event(), closing_check=lambda: False, node_name="Test",
                skill_dirs=[skill], required_skills=[skill.name], skill_check=reading, runtime_root=self.root / "runs")
        self.assertFalse(res["failed"])
        self.assertEqual(reading.verify(res["text"]), "ok")
