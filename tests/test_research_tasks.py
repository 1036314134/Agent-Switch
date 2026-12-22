"""Exercise complete research sessions without workspaces or model accounts from the host."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

from agent_switch.mcp_server import SubagentMCP, _mcp_tools
from agent_switch.research_tasks import BEIJING, ResearchTasks, parse_deadline, policy_choices
from agent_switch.storage import Store
from agent_switch.subagents import SubagentManager
from tests.test_subagents import MemoryCipher


class ResearchTaskTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.paper = self.root / "paper"
        self.code = self.root / "code"
        self.other = self.root / "other"
        for folder in (self.paper, self.code, self.other):
            folder.mkdir()
        store = Store(self.root / "data", cipher=MemoryCipher())
        home = {"codex_home": self.root / "codex", "gemini_home": self.root / "gemini"}
        origin = "http://127.0.0.1:0"
        self.agents = SubagentManager(store, Mock(), origin, allow_local_upstream=True, **home)
        self.addCleanup(self.agents.close)
        self.pm = self.agents.pipelines
        self.mcp = SubagentMCP(store, self.agents, origin, **home, devin_home=self.root / "devin")
        self.calls = []
        self.runner = self.enterContext(patch("agent_switch.subagents.run_codex_cli_direct", side_effect=self.worker))
        self.nodes = []
        for i in range(3):
            ep = self.agents.save_endpoint({
                "name": "Worker" + str(i), "priority": 10 + i, "protocol": "openai", "api_mode": "codex_cli",
                "base_url": "http://127.0.0.1:" + str(8900 + i), "api_key": "test", "model": "test",
                "max_permission_mode": "workspace_write", "extra_models": ["pinned"], "enabled": True,
            })["endpoint"]
            self.nodes.append("endpoint:" + ep["id"])
        self.lead = self.open(venue="TII", language="bilingual", conventions="Bilingual drafts",
                              manuscript_filename="paper/manuscript.md", experiment_protocol="Validation only",
                              resources="CPU only", code_workspace_dir=str(self.code))

    def worker(self, **kwargs):
        self.calls.append(kwargs)
        return {"text": "review complete", "http_status": 200}

    def call(self, tool, args=None, *, source="codex", fails=False):
        result, err = self.mcp._dispatch_tool(tool, args or {}, source)
        self.assertEqual(err, fails, result.get("error") or result.get("error_message"))
        return result

    def open(self, **fields):
        result = self.call("research_open", {"goal": "Review", "workspace_dir": str(self.paper), **fields})
        return {k: result[k] for k in ("task_id", "lead_key")}

    def start(self, topic="Review evidence", *, fails=False, lead=None, **options):
        return self.call("pipeline_run", {**(lead or self.lead), "task_type": "review", "topic": topic, **options}, fails=fails)

    def check(self, **kwargs):
        return self.call("research_status", {"task_id": self.lead["task_id"], **kwargs})

    def test_recommendations_use_task_specific_paper_workflow_modules(self):
        types = {t["id"]: t for t in self.pm.list_modules()}
        for key, task in types.items():
            bindings = task["recommended_skill_bindings"]
            self.assertEqual(task["recommended_skills"], [b["name"] for b in bindings])
            if key in ("coding", "custom"):
                self.assertEqual(bindings, [])
                continue
            self.assertEqual(task["recommended_skills"], ["paper-workflow"])
            self.assertFalse(bindings[0]["required"])
            self.assertTrue(bindings[0]["modules"])
        for key, path in (("literature", "07-literature/MODULE.md"), ("theory", "00-planning/MODULE.md"),
                          ("audit", "05-experiments/references/result-checks.md"),
                          ("figure_design", "02-figures/MODULE.md"), ("figures", "02-figures/verification.md"),
                          ("review", "06-review/MODULE.md"), ("revision", "06-review/rebuttal.md"),
                          ("final", "04-typesetting/MODULE.md")):
            self.assertIn(path, types[key]["recommended_skill_bindings"][0]["modules"])

    def test_skill_policy_round_trip_is_independent_of_routes_permissions_and_plan_changes(self):
        research = self.pm.research
        types = {t["id"]: t["recommended_skills"] for t in research.type_list()}
        self.assertEqual(types["revision"], ["paper-workflow"])
        self.assertEqual(types["coding"], [])
        policy = {"node_order": self.nodes[1:2], "node_models": {self.nodes[1]: "pinned"},
                  "permission_mode": "workspace_read", "effort": "high", "max_parallel": 2,
                  "instructions": "Keep sources"}
        skills = [{"name": "example", "required": True, "modules": ["guides/entry.md"]}]
        research.configure({"task_type": "writing", "policy": policy})
        research.configure({"task_type": "writing", "policy": {"skill_bindings": skills}})
        self.assertEqual(ResearchTasks(self.pm).policy("writing"), {**policy, "skill_bindings": skills})
        research.configure({"task_type": "writing", "policy": {"effort": "low"}})
        self.assertEqual(research.policy("writing")["skill_bindings"], skills)
        research.configure({"task_type": "writing", "policy": {"skill_bindings": None}})
        self.assertEqual(research.policy("writing"), {**policy, "effort": "low"})
        plan = research.configure({"route_plan": {"name": "Reviewers", "task_types": ["review"],
            "node_choices": [{"node_id": self.nodes[1]}]}})["route_plan_id"]
        research.configure({"task_type": "review", "policy": {"skill_bindings": []}})
        self.assertEqual(research.policy("review")["route_plan_id"], plan)
        research.configure({"task_types": ["review"], "use_pool": True})
        self.assertEqual(ResearchTasks(self.pm).policy("review")["skill_bindings"], [])
        before = research.path.read_bytes()
        invalid = [{"name": "example", "modules": ["../private.md"]}]
        with self.assertRaises(ValueError):
            research.configure({"task_type": "review", "policy": {"skill_bindings": invalid}})
        self.assertEqual(research.path.read_bytes(), before)
        with self.assertRaises(ValueError):
            self.pm.save_template({"name": "Bad", "stages": [{"task_type": "review", "skill_bindings": invalid}]})

    def checkpoint(self):
        return self.call("pipeline_run", {**self.lead, "topic": "verify", "stages": [
            {"module_id": "custom_task", "title": "Audit", "task_type": "audit",
             "permission_mode": "workspace_read", "checkpoint_after": True},
            {"module_id": "custom_task", "title": "Review", "task_type": "review",
             "permission_mode": "workspace_read"}]})

    def test_remove_and_restore_completed_project_without_losing_history(self):
        research = self.pm.research
        project_id = self.check()["project"]["id"]
        manuscript = self.paper / "keep.md"
        manuscript.write_text("draft")
        with self.assertRaisesRegex(ValueError, "结束"):
            research.set_project_deleted(project_id, True)
        self.call("research_update", {**self.lead, "status": "completed", "summary": "done"})
        with patch.object(self.pm, "summaries", return_value=[dict(task_id=self.lead["task_id"], status="awaiting_agent")]):
            with self.assertRaisesRegex(ValueError, "待交接"):
                research.set_project_deleted(project_id, True)
        research.set_project_deleted(project_id, True)
        self.assertTrue(ResearchTasks(self.pm).snapshot()["projects"][0]["deleted_at"])
        self.assertEqual(self.check()["task"]["reports"][-1]["summary"], "done")
        research.set_project_deleted(project_id, False)
        self.assertNotIn("deleted_at", research.snapshot()["projects"][0])
        research.set_project_deleted(project_id, True)
        self.open()
        self.assertNotIn("deleted_at", research.snapshot()["projects"][0])
        self.assertEqual(len(research.snapshot()["tasks"]), 2)
        self.assertEqual(manuscript.read_text(), "draft")

    def test_schema_and_embedded_guide(self):
        tools = {v["name"]: v["inputSchema"] for v in _mcp_tools(self.agents)}
        for tool in ("pipeline_run", "pipeline_resume", "pipeline_cancel", "research_update", "research_wait"):
            self.assertTrue({"task_id", "lead_key"}.issubset(tools[tool]["required"]))
            self.assertNotIn("auto_continue", tools[tool]["properties"])
        for name in ("pipeline_run", "pipeline_save_template"):
            self.assertEqual(tools[name]["properties"]["execution_mode"]["enum"], ["autonomous", "stage_by_stage"])
        for name in ("pipeline_run", "pipeline_resume", "pipeline_status"):
            self.assertTrue(tools[name]["properties"]["wait"]["default"])
        guide = self.call("research_guide")["skill"]
        for term in ("research_open", "autonomous", "stage_by_stage", "yield_time_ms", "research_wait", "wait=true"):
            self.assertIn(term, guide)
        self.assertNotIn("enum", tools["pipeline_run"]["properties"]["task_type"])
        self.assertIn("polish", {t["id"] for t in self.call("research_guide")["types"]})

    def test_writing_and_polishing_are_independent_and_upgrade_preserves_old_limits(self):
        research = self.pm.research
        research.configure({"task_type": "writing", "policy": {"node_order": [self.nodes[0]],
                                                              "permission_mode": "workspace_read"}})
        legacy = json.loads(research.path.read_text(encoding="utf-8"))
        legacy.pop("type_overrides")
        research.path.write_text(json.dumps(legacy), encoding="utf-8")
        research = self.pm.research = ResearchTasks(self.pm)
        self.assertEqual(research.policy("polish"), research.policy("writing"))
        research.configure({"task_type": "polish", "policy": {"node_order": [self.nodes[1]],
                                                             "node_models": {self.nodes[1]: "pinned"}}})
        self.start("Draft", task_type="writing")
        self.start("Polish", task_type="polish")
        self.assertEqual([k["node_name"] for k in self.calls], ["Worker0", "Worker1"])
        self.assertEqual(self.calls[-1]["model"], "pinned")
        self.assertIn("保留原意", self.calls[-1]["prompt"])
        research.configure({"task_type": "polish", "policy": None})
        self.assertFalse(ResearchTasks(self.pm).policy("polish"))

    def test_clean_catalog_and_upgrade_preserve_saved_task_ids_and_custom_purposes(self):
        research = self.pm.research
        entries = research.type_list()
        self.assertEqual(len(entries), 14)
        self.assertTrue(all(30 < len(entry["purpose"]) <= 600 for entry in entries))
        self.assertEqual(research.data["policies"], {})
        before = research.data.copy()
        before.pop("catalog_version")
        before.update(type_overrides={
            "task_demo": {"name": "论文图设计", "category": "drawing", "permission_mode": "workspace_read", "purpose": ""},
            "theory": {"name": "方案", "category": "research", "permission_mode": "workspace_read", "purpose": "保持我的要求"},
        }, policies={"task_demo": {"node_order": ["demo"]}}, type_order=["task_demo", "theory"])
        research.path.write_text(json.dumps(before), encoding="utf-8")
        loaded = ResearchTasks(self.pm)
        self.assertEqual(len(loaded.types()), 14)
        self.assertEqual(list(loaded.types())[:2], ["task_demo", "theory"])
        self.assertNotIn("figure_design", loaded.types())
        self.assertEqual(loaded.purpose("theory"), "保持我的要求")
        self.assertEqual(loaded.purpose("task_demo"), research.purpose("figure_design"))
        self.assertEqual(loaded.skills("task_demo"), ["paper-workflow"])
        self.assertEqual(loaded.recommended_bindings("task_demo"), research.recommended_bindings("figure_design"))
        self.assertEqual(loaded.data["policies"], before["policies"])
        self.assertEqual(json.loads(research.path.read_text(encoding="utf-8")), before)
        loaded.configure({"type_definition": {"id": "task_demo", "name": "新图设计", "purpose": ""}})
        restored = ResearchTasks(self.pm)
        self.assertNotIn("figure_design", restored.types())
        self.assertEqual(restored.purpose("task_demo"), "")
        self.assertEqual(restored.preset_id("figure_design"), "task_demo")
        self.assertEqual(restored.group_id("task_demo"), "figures")

    def test_revision_upgrade_respects_writing_routes_and_saved_order_only_once(self):
        research = self.pm.research
        plan = research.configure({"route_plan": {"name": "写作模型", "task_types": ["writing"],
            "node_choices": [{"node_id": self.nodes[1], "model": "pinned"}]}})["route_plan_id"]
        research.configure({"task_type": "writing", "policy": {
            "instructions": "仅用于起草", "permission_mode": "full_access"}})
        old = json.loads(research.path.read_text(encoding="utf-8"))
        old.update(catalog_version=1, type_order=["polish", "review", "final", "writing"])
        research.path.write_text(json.dumps(old), encoding="utf-8")
        loaded = self.pm.research = ResearchTasks(self.pm)
        self.assertEqual(json.loads(research.path.read_text(encoding="utf-8")), old)
        self.assertEqual(list(loaded.types())[:5], ["polish", "review", "revision", "final", "writing"])
        self.assertEqual(loaded.types()["revision"], ("依据审稿意见返修", "writing", "workspace_write"))
        self.assertEqual(loaded.skills("revision"), ["paper-workflow"])
        self.assertEqual(loaded.policy("revision")["route_plan_id"], plan)
        self.assertEqual(loaded.policy("revision")["permission_mode"], "workspace_write")
        self.assertEqual(loaded.policy("writing"), old["policies"]["writing"])
        self.start("修订第 3 节", task_type="revision")
        self.assertEqual(self.calls[-1]["node_name"], "Worker1")
        self.assertEqual(self.calls[-1]["model"], "pinned")
        self.assertNotIn("仅用于起草", self.calls[-1]["prompt"])
        loaded.configure({"task_type": "revision", "policy": None})
        self.assertFalse(ResearchTasks(self.pm).policy("revision"))

    def test_display_groups_preserve_all_types_site_categories_and_custom_order(self):
        research = self.pm.research
        original = research.types()
        order = list(reversed(original))
        snapshot = research.configure({"type_order": order})["research"]
        self.assertEqual([t["id"] for t in snapshot["types"]], order)
        self.assertEqual([g["name"] for g in snapshot["type_groups"]],
                         ["研究与理论", "代码与实验", "论文写作", "论文制图", "审核与交付"])
        groups = {t["id"]: t["group_id"] for t in snapshot["types"]}
        self.assertEqual(groups, {
            "literature": "research", "theory": "research", "theory_extension": "research",
            "coding": "experiments", "experiment": "experiments", "audit": "experiments",
            "writing": "writing", "polish": "writing", "figures": "figures", "figure_design": "figures",
            "review": "review", "revision": "review", "final": "review", "custom": "",
        })
        copied = research.configure({"type_definition": {"copy_from": "audit", "name": "复核"}})["task_type"]
        self.assertEqual(research.group_id(copied), "experiments")
        research.configure({"type_definition": {"id": copied, "name": "复核", "group_id": "review"}})
        restored = ResearchTasks(self.pm)
        self.assertEqual(restored.group_id(copied), "review")
        self.assertEqual(restored.types()[copied][1:], original["audit"][1:])
        self.assertEqual(list(restored.types()), order + [copied])
        with self.assertRaises(ValueError):
            research.configure({"type_definition": {"name": "无效分组", "group_id": "missing"}})

    def test_type_order_persists_across_rename_copy_new_types_and_guide(self):
        research = self.pm.research
        key = research.configure({"type_definition": {"name": "摘要校对"}})["task_type"]
        research.configure({"task_type": key, "policy": {"instructions": "只检查摘要"}})
        order = list(reversed(research.types()))
        result = research.configure({"type_order": order})["research"]
        self.assertEqual([t["id"] for t in result["types"]], order)
        research.configure({"type_definition": {"id": key, "name": "摘要检查"}})
        copy = research.configure({"type_definition": {"copy_from": key, "name": "英文检查"}})["task_type"]
        new = research.configure({"type_definition": {"name": "排版检查"}})["task_type"]
        self.pm.research = ResearchTasks(self.pm)
        expected = order + [copy, new]
        self.assertEqual(list(self.pm.research.types()), expected)
        self.assertEqual(self.pm.research.type_list()[0]["name"], "摘要检查")
        self.assertEqual([t["id"] for t in self.call("research_guide")["types"]], expected)
        self.assertEqual(self.pm.research.policy(copy)["instructions"], "只检查摘要")

    def test_type_order_rejects_stale_duplicate_unknown_and_mixed_updates(self):
        research = self.pm.research
        order = list(research.types())
        before = research.path.read_bytes()
        for value in (None, "review", order[:-1], order + ["unknown"], [*order[1:], "unknown"],
                      [*order[1:], order[-1]], [*order[1:], {}]):
            with self.subTest(order=value), self.assertRaises(ValueError):
                research.configure({"type_order": value})
        with self.assertRaises(ValueError):
            research.configure({"type_order": order, "preferences": "ignored"})
        self.assertEqual(research.path.read_bytes(), before)
        self.assertEqual(list(research.types()), order)

    def test_create_copy_rename_and_dispatch_task_types_through_templates(self):
        research = self.pm.research
        def edit(**fields):
            return research.configure({"type_definition": fields})["task_type"]
        key = edit(name="摘要校对", category="writing", permission_mode="workspace_read", purpose="只处理摘要")
        research.configure({"task_type": key, "policy": {"node_order": self.nodes[1:2], "instructions": "保持语义"}})
        copied = edit(copy_from=key, name="英文摘要校对", purpose="仅校对英文")
        self.assertNotEqual(copied, key)
        research.configure({"task_type": key, "policy": None})
        self.assertEqual(research.policy(copied)["node_order"], self.nodes[1:2])
        template = self.pm.save_template({"name": "Custom", "stages": [
            {"module_id": "custom_task", "task_type": copied}]})["template"]
        self.assertEqual(edit(id=copied, name="英文摘要核对", purpose="仅核对英文"), copied)
        self.pm.research = ResearchTasks(self.pm)
        types = {t["id"]: t for t in self.call("research_guide")["types"]}
        self.assertEqual(types[copied]["name"], "英文摘要核对")
        self.assertEqual(self.pm.get_template(template["id"])["stages"][0]["steps"][0]["task_type"], copied)
        self.call("pipeline_run", {**self.lead, "template_id": template["id"], "topic": "Check language"})
        self.start("Check again", task_type=copied)
        self.assertEqual(len(self.calls), 2)
        for call in self.calls:
            self.assertEqual(call["node_name"], "Worker1")
            self.assertEqual(call["permission_mode"], "workspace_read")
            self.assertIn("仅核对英文", call["prompt"])
            self.assertIn("保持语义", call["prompt"])
        self.start(task_type="absent", fails=True)
        with self.assertRaises(ValueError):
            edit(name="摘要校对")
        with self.assertRaises(ValueError):
            edit(name="错误权限", permission_mode="full_access")

    def test_no_dispatch_side_effect_on_open_or_duplicate_project(self):
        self.assertEqual(self.check()["pipelines"], [])
        self.call("research_open", {"goal": "Duplicate", "workspace_dir": str(self.paper)}, fails=True)
        self.assertFalse((self.paper / "working").exists())
        self.assertFalse(self.calls)
        self.call("pipeline_run", {"workspace_dir": str(self.paper), "topic": "no owner"}, fails=True)
        self.call("research_update", {**self.lead, "action": "wrong client"}, source="devin", fails=True)
        self.start(fails=True, lead_key="another session")
        self.start(fails=True, git_commit=True)
        self.start(fails=True, workspace_dir=str(self.other))
        self.start(fails=True, code_workspace_dir=str(self.other))
        self.start(fails=True, auto_continue=True)
        self.assertEqual(self.check()["pipelines"], [])

    def test_lead_credentials_never_in_dashboard_manifests_or_children(self):
        q = self.agents.subscribe()
        pipe = self.start(detail=True)
        self.agents.unsubscribe(q)
        captures = [json.dumps(x, default=str) for x in (
            self.check(), self.agents.snapshot(), self.call("pipeline_list"), self.call("pipeline_status"),
            self.call("pipeline_status", {"pipeline_id": pipe["id"]}), pipe, list(q.queue), self.calls,
        )]
        captures.extend(p.read_text(encoding="utf-8") for p in self.paper.rglob("*.json"))
        self.assertNotIn(self.lead["lead_key"], "".join(captures) + self.pm.research.path.read_text(encoding="utf-8"))
        self.assertNotIn(self.pm.research.get(self.lead["task_id"])["owner"], "".join(captures))
        self.assertEqual(pipe["config"]["language"], "bilingual")
        self.assertEqual(pipe["config"]["venue"], "TII")
        self.assertIn("CPU only", self.calls[0]["prompt"])
        self.assertTrue(self.calls[0]["cpu_only"])
        self.assertEqual(self.calls[0]["permission_mode"], "workspace_read")
        self.assertIn("Bilingual drafts", self.calls[0]["prompt"])
        self.assertIn("Validation only", self.calls[0]["prompt"])
        self.assertIn("paper/manuscript.md", self.calls[0]["prompt"])
        self.assertIn("markdown", self.calls[0]["prompt"])
        self.assertIn("Review evidence", pipe["title"])

    def test_compact_handoff_and_typed_defaults(self):
        self.start(fails=True, permission_mode="invalid")
        self.call("research_status", {"workspace_dir": "."}, fails=True)
        pipe = self.call("pipeline_run", {**self.lead, "topic": "Verify", "stages": [
            {"module_id": "custom_task", "task_type": "review", "title": "Verify", "checkpoint_after": True},
            {"module_id": "custom_task", "task_type": "writing", "title": "Write"}]})
        self.assertNotIn("config", pipe)
        self.assertNotIn("stages", pipe)
        self.assertEqual(pipe["last_result"]["title"], "Verify")
        self.assertTrue(pipe["last_result"]["artifacts"])
        self.assertEqual(self.calls[0]["permission_mode"], "workspace_read")
        full = self.call("pipeline_status", {"pipeline_id": pipe["id"], "detail": True})
        self.assertEqual(full["stages"][1]["steps"][0]["permission_mode"], "workspace_write")
        self.assertEqual(pipe["next_stage"], "Write")
        self.assertEqual(full["handoff_id"], pipe["handoff_id"])

    def test_linear_template_can_pause_at_every_stage_or_run_continuously(self):
        template = {"name": "Review steps", "execution_mode": "stage_by_stage", "stages": [
            {"module_id": "custom_task", "title": title, "task_type": task_type}
            for title, task_type in (("Audit", "audit"), ("Read", "review"), ("Check", "review"))]}
        self.call("pipeline_save_template", {**template, "execution_mode": "invalid"}, fails=True)
        saved = self.call("pipeline_save_template", template)["template"]
        request = {**self.lead, "template_id": saved["id"], "topic": "Verify evidence"}
        pipe = self.call("pipeline_run", request)
        seen = set()
        for number in (1, 2):
            self.assertEqual(pipe["status"], "awaiting_agent")
            self.assertEqual(len(self.calls), number)
            self.assertNotIn(pipe["handoff_id"], seen)
            seen.add(pipe["handoff_id"])
            pipe = self.call("pipeline_resume", {**self.lead, "pipeline_id": pipe["id"],
                                                 "handoff_id": pipe["handoff_id"]})
        self.assertEqual(pipe["status"], "completed")
        self.assertEqual(len(self.calls), 3)
        done = self.call("pipeline_run", {**request, "execution_mode": "autonomous", "detail": True})
        self.assertEqual(done["status"], "completed")
        self.assertEqual(done["config"]["execution_mode"], "autonomous")
        self.assertEqual(len(self.calls), 6)
        self.assertEqual(self.pm.get_template(saved["id"])["execution_mode"], "stage_by_stage")

    def test_previous_handoffs_survive_more_than_forty_runs(self):
        first = self.checkpoint()
        for i in range(41):
            self.start("Revision " + str(i))
        view = self.pm.snapshot()
        self.assertEqual(len(view["pipelines"]), 40)
        self.assertEqual(len(view["summaries"]), 42)
        self.assertEqual(len(self.check()["pipelines"]), 42)
        self.assertIn(first["id"], [p["id"] for p in self.call("pipeline_status")["pipelines"]])
        event = self.call("research_wait", {**self.lead, "pipeline_ids": [first["id"]]})["events"][0]
        self.assertFalse(event["all_done"])
        self.assertTrue(event["last_result"]["artifacts"])
        done = self.call("pipeline_resume", {**self.lead, "pipeline_id": first["id"], "handoff_id": event["handoff_id"]})
        self.assertTrue(done["all_done"])

    def test_checkpoint_replay_foreign_session_and_task_closure(self):
        pipe = self.checkpoint()
        self.assertIn("handoff_id", pipe)
        self.assertFalse(pipe["all_done"])
        self.assertEqual(pipe["status"], "awaiting_agent")
        resume = {"pipeline_id": pipe["id"], "handoff_id": pipe["handoff_id"]}
        other = self.open(workspace_dir=str(self.other))
        self.call("pipeline_resume", {**resume, **other}, fails=True)
        self.call("pipeline_cancel", {**resume, **other}, fails=True)
        self.call("research_wait", {**other, "pipeline_ids": [pipe["id"]]}, fails=True)
        self.call("research_update", {**self.lead, "status": "completed", "summary": "premature"}, fails=True)
        self.call("pipeline_resume", {**resume, **self.lead, "from_stage": 0}, fails=True)
        done = self.call("pipeline_resume", {**self.lead, **resume})
        self.assertTrue(done["all_done"])
        self.call("pipeline_resume", {**self.lead, **resume}, fails=True)
        self.assertEqual(len(self.calls), 2)
        self.assertIn(pipe["last_result"]["artifacts"][0], self.calls[1]["prompt"])
        self.assertEqual(self.check()["task"]["status"], "lead")
        self.start("Next review")
        self.assertEqual(len(self.check()["pipelines"]), 2)

    def test_scope_refresh_and_history_on_restart(self):
        pipe = self.start()
        report = {**self.lead, "pipeline_id": pipe["id"], "version": "v1", "summary": "Audit",
                  "artifacts": ["draft.tex"], "issues": ["check figure", "check figure"]}
        self.call("research_update", report)
        self.call("research_update", {**self.lead, "version": "v2", "issues": [], "summary": "Checked"})
        self.pm.research = ResearchTasks(self.pm)
        restored = self.check()["task"]
        self.assertEqual(restored["reports"][0]["issues"], ["check figure"])
        self.assertEqual(restored["reports"][1]["issues"], [])
        self.assertEqual(restored["reports"][0]["pipeline_id"], pipe["id"])
        self.call("research_update", {**self.lead, "status": "completed", "summary": "Delivered"})
        self.start(fails=True)
        new = self.open()
        current = self.check(task_id=new["task_id"])
        self.assertFalse(current["task"]["allow_git_commit"])
        self.assertNotIn("resources", current["task"])
        self.assertFalse(current["task"]["cpu_only"])
        self.assertNotIn("deadline", current["task"])
        self.assertEqual(current["project"]["venue"], "TII")
        self.assertEqual(current["project"]["code_workspace_dir"], str(self.code))
        self.assertEqual(len(self.call("research_status", {"workspace_dir": str(self.paper)})["tasks"]), 2)
        self.assertEqual(self.call("research_status", {"workspace_dir": str(self.other)})["tasks"], [])

    def test_owner_can_pause_for_user_and_revise_focus(self):
        self.call("research_update", {**self.lead, "status": "waiting_user", "action": "Authorize?"})
        self.start(fails=True)
        self.call("research_update", {**self.lead, "status": "lead", "resources": "GPU allowed", "cpu_only": False, "focus": "New focus"})
        self.start(task_type="coding")
        child = self.calls[-1]
        self.assertEqual(Path(child["workspace_dir"]), self.code)
        self.assertEqual(child["permission_mode"], "workspace_write")
        self.assertIn("GPU allowed", child["prompt"])
        self.assertIn("New focus", child["prompt"])
        self.assertNotIn("CPU only", child["prompt"])
        self.assertFalse(child.get("cpu_only"))

    def test_policy_model_effort_permissions_and_failover(self):
        self.pm.research.configure({"task_type": "review", "preferences": "Keep sources", "policy": {
            "node_order": self.nodes[1:], "node_models": {self.nodes[2]: "pinned"},
            "permission_mode": "workspace_read", "effort": "high", "instructions": "No editing",
        }})
        self.start(fails=True, node_order=[self.nodes[0]])
        self.start(fails=True, permission_mode="workspace_write")
        def failure(**kwargs):
            if kwargs["node_name"] == "Worker1":
                return {"failed": True, "http_status": 502, "error_message": "synthetic error"}
            return self.worker(**kwargs)
        self.runner.side_effect = failure
        pipe = self.start()
        self.assertEqual([c.kwargs["node_name"] for c in self.runner.call_args_list], ["Worker1", "Worker2"])
        run = self.agents.get_run(pipe["child_run_ids"][0], include_steps=False)
        self.assertEqual(run["node_order"], self.nodes[1:])
        self.assertEqual(run["model"], "pinned")
        self.assertEqual(run["effort"], "high")
        self.assertEqual(run["pipeline_id"], pipe["id"])
        self.assertIn("No editing", self.calls[0]["prompt"])
        self.assertIn("Keep sources", self.calls[0]["prompt"])

    def test_explicit_model_choices_preserve_interleaving_retry_and_node_boundary(self):
        a, b, _ = self.nodes
        choices = [{"node_id": a, "model": "test"}, {"node_id": b, "model": "test"},
                   {"node_id": a, "model": "pinned"}]
        config = {"task_type": "review", "policy": {"node_choices": choices}}
        self.pm.research.configure(config)
        self.assertEqual(ResearchTasks(self.pm).policy("review")["node_choices"], choices)
        def worker(**kwargs):
            if kwargs["model"] != "pinned":
                return {"failed": True, "http_status": 429, "error_message": "model rate limit"}
            return self.worker(**kwargs)
        self.runner.side_effect = worker
        result = self.start()
        calls = [(c.kwargs["node_name"], c.kwargs["model"]) for c in self.runner.call_args_list]
        self.assertEqual(calls, [("Worker0", "test"), ("Worker1", "test"), ("Worker0", "pinned")])
        run = self.agents.get_run(result["child_run_ids"][0], include_steps=False)
        self.assertEqual(run["node_choices"], choices)
        self.runner.reset_mock()
        self.start(node_order=[a])
        self.assertEqual([c.kwargs["model"] for c in self.runner.call_args_list], ["test", "pinned"])
        self.assertTrue(all(c.kwargs["node_name"] == "Worker0" for c in self.runner.call_args_list))
        self.assertEqual(self.agents._find_node(a)["model"], "test")
        self.assertFalse(self.agents._find_node(a)["active_runs"])

    def test_account_concurrency_limit_skips_same_node_models(self):
        a, b, _ = self.nodes
        choices = [{"node_id": a, "model": "test"}, {"node_id": a, "model": "pinned"},
                   {"node_id": b, "model": "test"}]
        self.pm.research.configure({"task_type": "review", "policy": {"node_choices": choices}})

        def worker(**kwargs):
            if kwargs["node_name"] == "Worker0":
                return {"failed": True, "http_status": 429, "error_message": "Concurrency limit exceeded for account"}
            return self.worker(**kwargs)

        self.runner.side_effect = worker
        self.start()
        calls = [(c.kwargs["node_name"], c.kwargs["model"]) for c in self.runner.call_args_list]
        self.assertEqual(calls, [("Worker0", "test"), ("Worker1", "test")])
        self.assertGreater(self.agents._find_node(a)["cooldown_remaining"], 0)

    def test_interrupted_write_does_not_repeat_on_failover(self):
        def worker(**kwargs):
            kwargs["on_side_effect"]()
            return {"failed": True, "http_status": 502, "error_message": "upstream disconnected"}

        self.runner.side_effect = worker
        result = self.call("pipeline_run", {**self.lead, "task_type": "writing", "topic": "Revise",
                                           "node_order": self.nodes}, fails=True)
        self.assertEqual(result["status"], "failed")
        self.assertIn("先核对文件", result["error_message"])
        self.assertEqual(self.runner.call_count, 1)

    def test_pipeline_connection_failure_and_recovery_stay_in_one_child(self):
        seen = []
        def worker(**kwargs):
            self.assertTrue(kwargs["pipeline_recovery"])
            self.assertTrue(kwargs["can_resume"]())
            seen.append(kwargs["node_name"])
            if len(seen) == 1:
                return {"failed": True, "error_message": "TypeError: fetch failed sending request"}
            kwargs["on_progress"]()
            kwargs["on_step"]("retry", "续接原会话", "")
            return self.worker(**kwargs)

        self.runner.side_effect = worker
        self.agents._on_notify = Mock()
        done = self.start(node_order=self.nodes)
        self.assertEqual(seen, ["Worker0", "Worker1"])
        self.assertEqual(len(done["child_run_ids"]), 1)
        run = self.agents.get_run(done["child_run_ids"][0])
        self.assertEqual(run["status"], "completed")
        titles = [e["title"] for e in run["steps"]]
        self.assertIn("未确认任务进展", titles)
        self.assertIn("续接原会话", titles)
        self.assertFalse(any("Subagent" in c.args[0] for c in self.agents._on_notify.call_args_list))

    def test_disabling_a_running_read_only_node_routes_to_the_next_candidate(self):
        def worker(**kwargs):
            if kwargs["node_name"] == "Worker0":
                self.agents.update_pool_node({"node_id": self.nodes[0], "enabled": False})
                kwargs["closing_check"]()
            return self.worker(**kwargs)

        self.runner.side_effect = worker
        self.start(node_order=self.nodes)
        self.assertEqual([c.kwargs["node_name"] for c in self.runner.call_args_list], ["Worker0", "Worker1"])

    def test_no_new_attempt_after_live_cutoff(self):
        responses = []
        def worker(**kwargs):
            responses.append(kwargs["can_resume"]())
            self.call("research_update", {**self.lead, "deadline": "2001-01-01T03:00:00+08:00"})
            responses.append(kwargs["can_resume"]())
            return {"failed": True, "http_status": 503, "error_message": "upstream unavailable"}

        self.runner.side_effect = worker
        result = self.start(node_order=self.nodes, wait=False)
        drained = self.call("research_wait", {**self.lead, "pipeline_ids": [result["id"]], "drain": True})
        self.assertEqual(drained["events"][0]["status"], "failed")
        self.assertEqual(responses, [True, False])
        self.assertEqual(self.runner.call_count, 1)
        rid, = self.pm.get_pipeline(result["id"])["child_run_ids"]
        self.assertNotIn("failover", [s["kind"] for s in self.agents.get_run(rid)["steps"]])

    def test_disabling_a_node_during_a_write_does_not_repeat_work(self):
        def worker(**kwargs):
            kwargs["on_side_effect"]()
            self.agents.update_pool_node({"node_id": self.nodes[0], "enabled": False})
            kwargs["closing_check"]()

        self.runner.side_effect = worker
        result = self.call("pipeline_run", {**self.lead, "task_type": "revision", "topic": "Revise",
                                           "node_order": self.nodes}, fails=True)
        self.assertIn("已停用", result["error_message"])
        self.assertEqual(self.runner.call_count, 1)

    def test_permission_denial_and_tool_results_are_separate_from_no_progress(self):
        def worker(**kwargs):
            if kwargs["node_name"] == "Worker0":
                kwargs["on_step"]("tool_call", "CLI 工具：read_file", "status=success")
                return {"failed": True, "error_message": "fetch failed"}
            return {"failed": True, "error_message": "Antigravity 工具权限被拒绝（read_file）。"}

        self.runner.side_effect = worker
        result = self.start(node_order=self.nodes[:2], fails=True)
        rid, = result["child_run_ids"]
        titles = [s["title"] for s in self.agents.get_run(rid)["steps"]]
        self.assertIn("收到工具结果后中断", titles)
        self.assertIn("工具权限被拒绝", titles)
        self.assertNotIn("未确认任务进展", titles)

    def test_autonomous_partial_stage_warns_on_delivery_without_early_handoff(self):
        def worker(**kwargs):
            if kwargs["node_name"] == "Worker0":
                return {"failed": True, "http_status": 502, "error_message": "provider failed"}
            return self.worker(**kwargs)

        self.runner.side_effect = worker
        pipe = self.call("pipeline_run", {**self.lead, "topic": "Verify evidence", "stages": [
            {"parallel": True, "completion_policy": "minimum", "min_success": 1, "steps": [
                {"task_type": "review", "title": "optional-check", "node_order": self.nodes[:1]},
                {"task_type": "audit", "node_order": self.nodes[1:2]}]},
            {"task_type": "review", "node_order": self.nodes[2:]}]})
        self.assertEqual(pipe["status"], "completed_with_warnings")
        self.assertEqual(pipe["stage_warnings"][0]["missing"], ["optional-check"])
        self.assertNotIn("handoff_id", pipe)
        self.assertNotIn("provider failed", self.calls[-1]["prompt"])
        self.assertIn("optional-check", self.calls[-1]["prompt"])

    def test_default_template_retries_a_second_pool_model_without_a_type_policy(self):
        saved = self.pm.save_template({"name": "Review", "stages": [{"task_type": "review"}]})["template"]

        def worker(**kwargs):
            if kwargs["model"] == "test":
                return {"failed": True, "http_status": 429, "error_message": "model rate limit"}
            return self.worker(**kwargs)

        self.runner.side_effect = worker
        result = self.call("pipeline_run", {**self.lead, "template_id": saved["id"], "topic": "Verify",
                                             "node_order": self.nodes[1:2]})
        run = self.agents.get_run(result["child_run_ids"][0], include_steps=False)
        self.assertEqual(run["node_choices"], [{"node_id": self.nodes[1], "model": m} for m in ("test", "pinned")])
        self.assertEqual([(c.kwargs["node_name"], c.kwargs["model"]) for c in self.runner.call_args_list],
                         [("Worker1", "test"), ("Worker1", "pinned")])

    def test_template_retry_follows_saved_model_order_and_excludes_unchecked_models(self):
        a, b, _ = self.nodes
        choices = [{"node_id": a, "model": "test"}, {"node_id": b, "model": "test"},
                   {"node_id": a, "model": "pinned"}]
        policy = [choices[2], {"node_id": b, "model": "pinned"}, *choices[:2]]
        self.pm.research.configure({"task_type": "review", "policy": {"node_choices": policy}})
        saved = self.pm.save_template({"name": "Review", "stages": [
            {"task_type": "review", "node_choices": choices},
            {"task_type": "review", "node_choices": [choices[2]]},
        ]})["template"]

        def worker(**kwargs):
            if kwargs["model"] != "pinned":
                return {"failed": True, "http_status": 429, "error_message": "model rate limit"}
            return self.worker(**kwargs)

        self.runner.side_effect = worker
        result = self.call("pipeline_run", {**self.lead, "template_id": saved["id"], "topic": "Verify"})
        calls = [(c.kwargs["node_name"], c.kwargs["model"]) for c in self.runner.call_args_list]
        self.assertEqual(calls, [("Worker0", "test"), ("Worker1", "test"), ("Worker0", "pinned"), ("Worker0", "pinned")])
        runs = [self.agents.get_run(rid, include_steps=False) for rid in result["child_run_ids"]]
        self.assertEqual([r["node_choices"] for r in runs], [choices, [choices[2]]])
        self.assertEqual(self.pm.research.policy("review")["node_choices"], policy)

    def test_model_copy_cannot_repeat_identical_or_unlisted_models_and_site_failure_skips_siblings(self):
        a, b, _ = self.nodes
        choices = [{"node_id": a, "model": "test"}, {"node_id": a, "model": "pinned"},
                   {"node_id": b, "model": "test"}]
        for bad in ([], [choices[0]] * 2, [choices[0], {"node_id": a}],
                    [{"node_id": a, "model": "other"}], [None]):
            with self.assertRaises(ValueError):
                self.pm.research.configure({"task_type": "review", "policy": {"node_choices": bad}})
        self.pm.research.configure({"task_type": "review", "policy": {"node_choices": choices}})
        def worker(**kwargs):
            if kwargs["node_name"] == "Worker0":
                return {"failed": True, "http_status": 401, "error_message": "unauthorized"}
            return self.worker(**kwargs)
        self.runner.side_effect = worker
        self.start()
        self.assertEqual([c.kwargs["node_name"] for c in self.runner.call_args_list], ["Worker0", "Worker1"])
        self.assertGreater(self.agents._find_node(a)["cooldown_remaining"], 0)

    def test_short_assignment_defaults_are_bounded_and_the_lead_skill_is_private(self):
        self.pm.research.configure({"task_type": "writing", "policy": {"permission_mode": "workspace_read"}})
        self.start("Suggest revisions", task_type="writing")
        self.assertEqual(self.calls[-1]["permission_mode"], "workspace_read")
        self.start("Write", task_type="writing", permission_mode="workspace_write", fails=True)
        self.pm.research.configure({"task_type": "writing", "policy": None})
        self.start("Revise", task_type="writing")
        self.assertEqual(self.calls[-1]["permission_mode"], "workspace_write")
        with self.assertRaisesRegex(ValueError, "主代理"):
            self.agents._resolve_requested_skills(["research-iteration"])
        self.call("pipeline_run", {**self.lead, "topic": "No default on invalid stages", "stages": []}, fails=True)
        self.call("research_open", {"goal": "bad path", "workspace_dir": str(self.other),
                                    "manuscript_filename": "../other.md"}, fails=True)
        self.assertEqual(len(self.calls), 2)

    def test_project_changes_do_not_rewrite_past_tasks(self):
        self.call("research_update", {**self.lead, "status": "completed", "summary": "Delivered"})
        new = self.open(venue="New journal", manuscript_filename="new.tex")
        self.assertEqual(self.check()["project"]["venue"], "TII")
        self.assertEqual(self.check(task_id=new["task_id"])["project"]["venue"], "New journal")

    def test_route_plan_updates_only_linked_routes_and_preserves_task_settings_after_restart(self):
        research = self.pm.research
        a, b, c = self.nodes
        read = {"permission_mode": "workspace_read", "instructions": "Evidence", "effort": "high", "max_parallel": 1}
        write = {"permission_mode": "workspace_write", "instructions": "Revise", "effort": "low", "max_parallel": 2}
        for key, settings in (("review", read), ("writing", write), ("polish", write)):
            research.configure({"task_type": key, "policy": {**settings, "node_order": [c]}})
        first = [{"node_id": c, "model": ""}]
        plan = research.configure({"route_plan": {"name": "Primary", "node_choices": first,
                                                   "task_types": ["writing", "review"]}})["route_plan_id"]
        research.configure({"task_types": ["audit"], "route_plan_id": plan})
        research.configure({"task_type": "review", "policy": {"instructions": "New evidence"}})
        read["instructions"] = "New evidence"
        rows = [{"node_id": b, "model": "pinned"}, {"node_id": a, "model": "test"},
                {"node_id": b, "model": "test"}]
        with patch.object(self.agents, "_broadcast") as broadcast:
            result = research.configure({"route_plan": {"id": plan, "name": "Revised", "node_choices": rows}})
            broadcast.assert_called_once_with("research_updated", result["research"])
        self.pm.research = research = ResearchTasks(self.pm)
        self.assertEqual(research.snapshot(), result["research"])
        self.assertEqual(research.snapshot()["route_plans"][plan]["name"], "Revised")
        for name in ("writing", "review", "audit"):
            self.assertEqual(research.policy(name)["route_plan_id"], plan)
            self.assertEqual(policy_choices(research.policy(name)), rows)
        self.assertTrue(research.policy("audit")["inherit_permissions"])
        self.assertEqual(policy_choices(research.policy("polish")), first)
        self.assertNotIn("route_plan_id", research.policy("polish"))
        for name, settings in (("writing", write), ("review", read)):
            self.assertEqual({k: research.policy(name)[k] for k in settings}, settings)
            self.start(task_type=name)
            self.assertIn(settings["instructions"], self.calls[-1]["prompt"])
            self.assertEqual(self.calls[-1]["permission_mode"], settings["permission_mode"])
            self.assertEqual((self.calls[-1]["node_name"], self.calls[-1]["model"]), ("Worker1", "pinned"))

    def test_route_plan_switch_detach_copy_and_delete_keep_the_last_order(self):
        research = self.pm.research
        a, b, c = self.nodes
        first = [{"node_id": a, "model": "test"}, {"node_id": b, "model": "test"},
                 {"node_id": a, "model": "pinned"}]
        second = [{"node_id": c, "model": "pinned"}]
        plan = research.configure({"route_plan": {"name": "A", "node_choices": first,
            "task_types": ["review", "writing", "figures", "audit", "theory"]}})["route_plan_id"]
        other = research.configure({"route_plan": {"name": "B", "node_choices": second}})["route_plan_id"]
        research.configure({"task_type": "writing", "policy": {"route_plan_id": other}})
        research.configure({"task_type": "audit", "policy": {"route_plan_id": ""}})
        research.configure({"task_types": ["theory"], "node_choices": second})
        research.configure({"route_plan": {"id": plan, "name": "A", "node_choices": second, "task_types": ["review"]}})
        for key in ("figures", "audit"):
            self.assertEqual(policy_choices(research.policy(key)), first)
            self.assertNotIn("route_plan_id", research.policy(key))
        self.assertNotIn("route_plan_id", research.policy("theory"))
        self.assertEqual(research.policy("writing")["route_plan_id"], other)
        self.assertNotIn("node_choices", research.policy("writing"))
        self.assertEqual(policy_choices(research.policy("review")), second)
        research.configure({"remove_route_plan": plan})
        research = ResearchTasks(self.pm)
        self.assertEqual(list(research.snapshot()["route_plans"]), [other])
        self.assertEqual(policy_choices(research.policy("review")), second)
        self.assertNotIn("route_plan_id", research.policy("review"))
        self.assertTrue(research.policy("review")["inherit_permissions"])
        self.assertEqual(research.policy("writing")["route_plan_id"], other)

    def test_route_plan_rejects_inconsistent_targets_order_and_partial_writes(self):
        research = self.pm.research
        rows = [{"node_id": self.nodes[0], "model": "test"}]
        entry = {"name": "Primary", "node_choices": rows, "task_types": ["review"]}
        plan = research.configure({"route_plan": entry})["route_plan_id"]
        before, saved = research.snapshot(), research.path.read_bytes()
        for bad in ({"route_plan": {**entry, **delta}} for delta in (
            {}, {"name": "primary"}, {"id": "missing"}, {"id": plan, "name": " "},
            {"id": plan, "node_choices": []}, {"id": plan, "node_choices": rows * 2},
            {"id": plan, "task_types": ["review", "missing"]}, {"id": plan, "task_types": ["review"] * 2},
            {"id": plan, "permission_mode": "full_access"}, {"id": plan, "instructions": "overwrite"},
            {"id": plan, "node_choices": [{"node_id": self.nodes[0], "model": "missing"}]},
        )):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                research.configure(bad)
        for bad in ({"remove_route_plan": "missing"}, {"task_types": ["audit"], "route_plan_id": "missing"},
                    {"task_type": "audit", "policy": {"route_plan_id": plan, "node_order": self.nodes[1:]}},
                    {"task_types": ["audit"], "route_plan_id": plan, "node_choices": rows}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                research.configure(bad)
        with patch("agent_switch.research_tasks.atomic_write", side_effect=OSError), self.assertRaises(OSError):
            research.configure({"route_plan": {**entry, "id": plan, "task_types": ["audit"]}})
        self.assertEqual(research.snapshot(), before)
        self.assertEqual(research.path.read_bytes(), saved)

    def test_handoff_uses_the_latest_linked_plan_without_replaying_completed_steps(self):
        research = self.pm.research
        plan = research.configure({"route_plan": {"name": "Shared", "task_types": ["review", "audit"],
            "node_choices": [{"node_id": self.nodes[0]}]}})["route_plan_id"]
        pipe = self.checkpoint()
        research.configure({"route_plan": {"name": "Shared", "id": plan,
            "node_choices": [{"node_id": self.nodes[2], "model": "pinned"}]}})
        self.call("pipeline_resume", {**self.lead, "pipeline_id": pipe["id"], "handoff_id": pipe["handoff_id"]})
        self.assertEqual([(c["node_name"], c["model"]) for c in self.calls],
                         [("Worker0", "test"), ("Worker2", "pinned")])

    def test_batch_applies_ordered_models_once_and_preserves_each_type_settings(self):
        research = self.pm.research
        a, b, c = self.nodes
        custom = research.configure({"type_definition": {"name": "摘要检查", "category": "writing"}})["task_type"]
        read = {"permission_mode": "workspace_read", "instructions": "Read only", "max_parallel": 2, "effort": "high"}
        write = {"permission_mode": "workspace_write", "instructions": "Keep figures", "max_parallel": 1, "effort": "low"}
        for name, config in (("review", read), ("writing", write), ("polish", read)):
            research.configure({"task_type": name, "policy": {**config, "node_order": [c]}, "preferences": "CPU"})
        before = research.snapshot()
        choices = [{"node_id": a, "model": "pinned"}, {"node_id": b, "model": "test"},
                   {"node_id": a, "model": "test"}]
        names = ["review", "writing", custom]
        with patch.object(self.agents, "_broadcast") as broadcast, patch.object(research, "_commit", wraps=research._commit) as commit:
            result = research.configure({"task_types": names, "node_choices": choices})
        commit.assert_called_once()
        broadcast.assert_called_once_with("research_updated", result["research"])
        self.assertFalse(self.calls)
        self.pm.research = research = ResearchTasks(self.pm)
        self.assertEqual(research.snapshot(), result["research"])
        for name in names:
            self.assertEqual(research.policy(name)["node_choices"], choices)
            self.assertEqual(research.policy(name)["node_order"], [a, b])
            self.assertEqual(research.policy(name)["node_models"], {a: "pinned", b: "test"})
        for name, settings in (("review", read), ("writing", write)):
            self.assertEqual({k: research.policy(name)[k] for k in settings}, settings)
        for key in ("tasks", "projects", "preferences", "types"):
            self.assertEqual(research.snapshot()[key], before[key])
        self.assertEqual(research.policy("polish"), before["policies"]["polish"])
        self.start(task_type="review")
        self.start(task_type="writing")
        self.start(task_type=custom)
        self.assertEqual([(c["node_name"], c["model"]) for c in self.calls], [("Worker0", "pinned")] * 3)
        self.assertEqual([c["permission_mode"] for c in self.calls], ["workspace_read", "workspace_write", "workspace_read"])
        research.configure({"task_types": ["review", custom], "node_choices": [{"node_id": c}]})
        self.assertNotIn("node_choices", research.policy("review"))
        self.assertEqual(research.policy("review")["node_models"], {})
        self.assertEqual(research.policy("writing")["node_choices"], choices)
        research.configure({"task_types": ["review", custom], "use_pool": True})
        self.assertEqual(research.policy("review"), {**read, "node_order": [], "node_models": {}})
        self.assertFalse(research.policy(custom))

    def test_batch_sets_no_new_cap_on_templates_and_preserves_existing_caps(self):
        research = self.pm.research
        research.configure({"task_type": "review", "policy": {"permission_mode": "workspace_read"}})
        research.configure({"task_types": ["audit", "review"], "node_choices": [{"node_id": self.nodes[1]}]})
        def run_step(name, topic, fails=False):
            return self.call("pipeline_run", {**self.lead, "topic": topic, "stages": [
                {"module_id": "custom_task", "task_type": name, "permission_mode": "workspace_write"}]}, fails=fails)
        run_step("audit", "first audit")
        self.assertEqual(self.calls[-1]["permission_mode"], "workspace_write")
        self.assertEqual(self.calls[-1]["node_name"], "Worker1")
        run_step("review", "review cap", fails=True)
        research.configure({"task_type": "audit", "policy": {"instructions": "Check dates", "node_order": self.nodes[1:2]}})
        run_step("audit", "second audit")
        self.assertIn("Check dates", self.calls[-1]["prompt"])
        research.configure({"task_type": "audit", "policy": {"permission_mode": "workspace_read"}})
        run_step("audit", "new audit cap", fails=True)

    def test_batch_rejects_invalid_targets_routes_and_mixed_operations_before_writing(self):
        research = self.pm.research
        a, b, _ = self.nodes
        research.configure({"task_type": "review", "policy": {"node_order": [b]}})
        self.agents.update_pool_node({"node_id": b, "enabled": False})
        before, raw = research.snapshot(), research.path.read_bytes()
        valid = {"task_types": ["review", "writing"], "node_choices": [{"node_id": a, "model": "test"}]}
        invalid = [{"task_types": names} for names in (None, "review", [], ["review", "bad"], ["review", {}], ["review"] * 2)]
        invalid += [{"node_choices": items} for items in ([], None, [None], [{"node_id": a}, {"node_id": b}],
                    [{"node_id": a, "model": "removed"}], [{"node_id": a, "model": "pinned"}] * 2)]
        invalid += [{"permission_mode": "full_access"}, {"preferences": "ignored"}, {"type_definition": {}},
                    {"task_type": "review"}, {"use_pool": True}, {"policy": None}]
        with patch.object(self.agents, "_broadcast") as broadcast:
            for update in invalid:
                with self.subTest(update=update), self.assertRaises(ValueError):
                    research.configure({**valid, **update})
            for extra in ({}, {"use_pool": False}, {"use_pool": 1}):
                with self.assertRaises(ValueError):
                    research.configure({"task_types": ["review"], **extra})
            with self.assertRaises(ValueError):
                research.configure({"node_choices": valid["node_choices"]})
            with patch("agent_switch.research_tasks.atomic_write", side_effect=OSError("write failed")), self.assertRaises(OSError):
                research.configure(valid)
        broadcast.assert_not_called()
        self.assertEqual(research.snapshot(), before)
        self.assertEqual(research.path.read_bytes(), raw)

    def test_policy_only_adds_enabled_nodes_and_keeps_existing_limits_when_unavailable(self):
        review = {"task_type": "review", "policy": {"node_order": self.nodes[:1]}}
        self.pm.research.configure(review)
        self.agents.update_pool_node({"node_id": self.nodes[0], "enabled": False})
        with self.assertRaisesRegex(ValueError, "候选节点"):
            self.pm.research.configure({**review, "task_type": "writing"})
        self.pm.research.configure(review)
        self.start(fails=True)
        self.assertFalse(self.calls)
        with self.assertRaisesRegex(ValueError, "指定模型"):
            self.pm.research.configure({"task_type": "review", "policy": {
                "node_order": self.nodes[1:], "node_models": {self.nodes[1]: "removed"}}})
        self.agents.update_pool_node({"node_id": self.nodes[0], "enabled": True})
        self.start()
        self.assertEqual(self.calls[-1]["node_name"], "Worker0")

    def test_policy_revocation_before_handoff(self):
        pipe = self.checkpoint()
        self.pm.research.configure({"task_type": "review", "policy": {"node_order": self.nodes[:1]}})
        self.agents.delete_endpoint(self.nodes[0].split(":")[1])
        resume = {**self.lead, "pipeline_id": pipe["id"], "handoff_id": pipe["handoff_id"]}
        self.call("pipeline_resume", resume, fails=True)
        self.assertEqual(len(self.calls), 1)
        self.pm.research.configure({"task_type": "review", "policy": {"node_order": self.nodes[2:]}})
        self.call("pipeline_resume", resume)
        self.assertEqual(self.calls[-1]["node_name"], "Worker2")

    def test_cutoff_allows_exact_handoff_but_no_new_runs_or_reruns(self):
        pipe = self.checkpoint()
        self.call("research_update", {**self.lead, "deadline": "2001-01-01T03:00:00+08:00"})
        self.start("blocked", fails=True)
        resume = {**self.lead, "pipeline_id": pipe["id"], "handoff_id": pipe["handoff_id"]}
        self.call("pipeline_resume", {**resume, "from_stage": 0}, fails=True)
        self.assertTrue(self.check()["task"]["expired"])
        done = self.call("pipeline_resume", resume)
        self.assertEqual(done["status"], "completed")
        self.call("pipeline_resume", {**self.lead, "pipeline_id": pipe["id"]}, fails=True)
        self.assertEqual(len(self.calls), 2)

    def test_chinese_deadlines_cross_month_and_validate(self):
        now = datetime(2030, 12, 31, 22, 30, tzinfo=BEIJING)
        for phrase in ("明早5点", "明天早上五点", "北京时间明天 05：00", "2031-01-01 05:00", "2030-12-31T21:00Z"):
            self.assertEqual(parse_deadline(phrase, now), "2031-01-01T05:00:00+08:00")
        self.assertEqual(parse_deadline("后天下午三点半", now), "2031-01-02T15:30:00+08:00")
        for invalid in ("明天25点", "今天5:61", "2030-01-01", "未来某天"):
            with self.assertRaises(ValueError):
                parse_deadline(invalid, now)

    def test_wait_timeout_uses_same_pipeline_and_snapshot_is_explicit(self):
        gate = threading.Event()
        self.addCleanup(gate.set)

        def block(**kwargs):
            gate.wait(15)
            return self.worker(**kwargs)

        self.runner.side_effect = block
        self.start("invalid timeout", timeout_seconds=-1, fails=True)
        self.start("invalid wait", wait="false", fails=True)
        self.assertEqual(self.check()["pipelines"], [])
        result = self.start("slow", timeout_seconds=1)
        self.assertTrue(result["timed_out"])
        self.assertEqual(result["wait_reason"], "timeout")
        self.assertEqual(result["execution_mode"], "autonomous")
        pid = result["id"]
        self.assertIn(pid, result["resume_hint"])
        with patch.object(self.pm.research, "wait_one", wraps=self.pm.research.wait_one) as block_wait:
            snap = self.call("pipeline_status", {"pipeline_id": pid, "wait": False})
            self.assertFalse(snap["all_done"])
            block_wait.assert_not_called()
            gate.set()
            done = self.call("pipeline_status", {"pipeline_id": pid})
            block_wait.assert_called_once()
            self.assertEqual(done["status"], "completed")
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(len(self.check()["pipelines"]), 1)

    def test_single_wait_reacts_to_live_deadline_then_drains(self):
        gate = threading.Event()
        entered = threading.Event()
        self.addCleanup(gate.set)

        def block(**kwargs):
            entered.set()
            gate.wait(15)
            return self.worker(**kwargs)

        self.runner.side_effect = block
        with ThreadPoolExecutor(max_workers=1) as executor:
            pending = executor.submit(self.start, "deadline")
            try:
                self.assertTrue(entered.wait(8))
                self.assertFalse(pending.done())
                self.call("research_update", {**self.lead, "deadline": "2001-01-01T03:00:00+08:00"})
                result = pending.result(timeout=5)
                self.assertEqual(result["wait_reason"], "deadline")
                self.assertFalse(result["timed_out"])
                self.assertIn("drain=true", result["resume_hint"])
            finally:
                gate.set()
        drained = self.call("research_wait", {**self.lead, "pipeline_ids": [result["id"]], "drain": True})
        self.assertEqual(drained["events"][0]["status"], "completed")
        self.assertEqual(len(self.calls), 1)

    def test_wait_any_can_drain_and_wakes_on_deadline(self):
        gate = threading.Event()
        self.addCleanup(gate.set)
        def wait_worker(**kwargs):
            if "slow task" in kwargs["prompt"]:
                gate.wait(8)
            return self.worker(**kwargs)
        self.runner.side_effect = wait_worker
        slow = self.start("slow task", wait=False, node_order=self.nodes[:1])
        fast = self.start("fast task", wait=False, node_order=self.nodes[1:])
        wait = {**self.lead, "pipeline_ids": [slow["id"], fast["id"]], "timeout_seconds": 5}
        result = self.call("research_wait", wait)
        self.assertEqual([e["id"] for e in result["events"]], [fast["id"]])
        wait["pipeline_ids"] = [slow["id"]]
        deadline = datetime.now(BEIJING) + timedelta(seconds=0.3)
        self.call("research_update", {**self.lead, "deadline": deadline.isoformat()})
        result = self.call("research_wait", wait)
        self.assertEqual(result["events"], [])
        self.assertTrue(result["task"]["expired"])
        self.assertFalse(result["timed_out"])
        gate.set()
        result = self.call("research_wait", {**wait, "drain": True})
        self.assertEqual(result["events"][0]["status"], "completed")

    def test_wait_all_combines_deliveries_but_returns_at_an_explicit_checkpoint(self):
        gate = threading.Event()
        self.addCleanup(gate.set)
        def worker(**kwargs):
            if "slow-check" in kwargs["prompt"]:
                gate.wait(10)
            return self.worker(**kwargs)
        self.runner.side_effect = worker
        slow = self.start("slow-check", wait=False, node_order=self.nodes[:1])
        done = self.start(node_order=self.nodes[1:2])
        args = {**self.lead, "pipeline_ids": [slow["id"], done["id"], done["id"]], "wait_all": True}
        try:
            self.call("research_wait", {**args, "wait_all": "yes"}, fails=True)
            partial = self.call("research_wait", {**args, "timeout_seconds": 1})
            self.assertTrue(partial["timed_out"])
            self.assertEqual(partial["pending_ids"], [slow["id"]])
            self.assertEqual([e["id"] for e in partial["events"]], [done["id"]])
            handoff = self.call("pipeline_run", {**self.lead, "topic": "Decide", "node_order": self.nodes[2:],
                "stages": [{"task_type": "review", "checkpoint_after": True}, {"task_type": "audit"}]})
            event = self.call("research_wait", {**args, "pipeline_ids": [slow["id"], handoff["id"]]})
            self.assertEqual(event["events"][0]["status"], "awaiting_agent")
            self.assertEqual(event["pending_ids"], [slow["id"]])
        finally:
            gate.set()
        combined = self.call("research_wait", args)
        self.assertFalse(combined["timed_out"])
        self.assertEqual(combined["pending_ids"], [])
        self.assertEqual([e["id"] for e in combined["events"]], [slow["id"], done["id"]])

    def test_emergency_stop_rejects_further_work_and_wakes_waiters(self):
        pipe = self.checkpoint()
        self.pm.research.update({"task_id": self.lead["task_id"]}, "ui", emergency=True)
        self.assertEqual(self.check()["task"]["status"], "cancelled")
        self.assertEqual(self.pm.get_pipeline(pipe["id"])["status"], "cancelled")
        self.start(fails=True)
        self.call("pipeline_resume", {**self.lead, "pipeline_id": pipe["id"]}, fails=True)
        self.call("research_update", {**self.lead, "status": "lead"}, fails=True)

    def test_cross_project_concurrency_limit_and_task_isolation(self):
        self.pm.research.configure({"task_type": "review", "policy": {"max_parallel": 1}})
        other = self.open(workspace_dir=str(self.other))
        entered = threading.Event()
        release = threading.Event()
        def block(**kwargs):
            entered.set()
            release.wait(8)
            return self.worker(**kwargs)
        self.runner.side_effect = block
        with ThreadPoolExecutor(max_workers=2) as executor:
            a = executor.submit(self.start, "project A", node_order=self.nodes[:1])
            self.assertTrue(entered.wait(4))
            b = executor.submit(self.start, "project B", lead=other, node_order=self.nodes[1:])
            try:
                time.sleep(0.3)
                self.assertEqual(self.runner.call_count, 1)
            finally:
                release.set()
            self.assertNotEqual(a.result()["id"], b.result()["id"])
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(len(self.check()["pipelines"]), 1)
