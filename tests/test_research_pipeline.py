"""Isolated tests for v2.0 Modular Research Pipeline, serial/parallel writing, gates, workspace_read, and reserve quota."""
from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
import urllib.request

from agent_switch.server import Application, make_server
from agent_switch.storage import Store
from tests.test_subagents import MemoryCipher, MockModelDirectory


PIPELINE_FAKE_CODEX = r'''
import json
import os
from pathlib import Path
import re
import sys

fixture = Path(__file__).parent
log_path = fixture / "codex_calls.jsonl"
args = sys.argv[1:]
prompt = sys.stdin.read()

out_file = None
sandbox_mode = None
for idx, val in enumerate(args):
    if val in ("-o", "--output-last-message") and idx + 1 < len(args):
        out_file = Path(args[idx + 1])
    if val in ("-s", "--sandbox") and idx + 1 < len(args):
        sandbox_mode = args[idx + 1]
    if val == "--dangerously-bypass-approvals-and-sandbox":
        sandbox_mode = "danger-full-access"

record = {"cli": "codex", "sandbox": sandbox_mode, "cwd": os.getcwd(), "prompt_head": prompt[:280]}
with log_path.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps(record, ensure_ascii=False) + "\n")

state_file = fixture / "audit_counter.txt"
count = int(state_file.read_text(encoding="utf-8")) if state_file.exists() else 0

if "AUDIT_VERDICT_JSON" in prompt:
    count += 1
    state_file.write_text(str(count), encoding="utf-8")
    if count == 1 and "TRIGGER_AUDIT_FAIL_ONCE" in prompt:
        reply = (
            "Found metric leakage.\n<AUDIT_VERDICT_JSON>\n"
            '{"verdict": "fail", "blocking_issues": ["metrics.py:12 test split leakage"]}\n'
            "</AUDIT_VERDICT_JSON>"
        )
    else:
        reply = (
            "All metrics verified.\n<AUDIT_VERDICT_JSON>\n"
            '{"verdict": "pass", "blocking_issues": []}\n'
            "</AUDIT_VERDICT_JSON>"
        )
elif "REVIEW_VERDICT_JSON" in prompt:
    reply = (
        " Thorough mathematical check.\n<REVIEW_VERDICT_JSON>\n"
        '{"verdict": "revise", "blocking_issues": ["Section 3 Theorem 1 needs boundary assumption"], '
        '"attack_surface": ["Scalability discussion"], "polish_notes": ["Tighten abstract"]}\n'
        "</REVIEW_VERDICT_JSON>"
    )
elif "红黑榜自动清零返修" in prompt or "扫描器命中详情" in prompt:
    m = re.search(r"文稿 `([^`]+)`", prompt)
    if m:
        p = Path(m.group(1))
        if p.is_file():
            p.write_text(p.read_text(encoding="utf-8").replace("FORBIDDEN_BUZZWORD", "standard estimator"), encoding="utf-8")
    reply = "Cleaned all banned terminology."
elif "M5 · 串行逐章精写模式" in prompt or "M5 · 骨架先行" in prompt or "M5 · 摘要与结论收口" in prompt:
    use_bad = "INJECT_BANNED_WORD" in prompt and not (fixture / "ban_injected.flag").exists()
    if use_bad:
        (fixture / "ban_injected.flag").write_text("1", encoding="utf-8")
    word = "FORBIDDEN_BUZZWORD" if use_bad else "consistent formulation"
    if "当前负责撰写章节：**Abstract & Conclusion" in prompt or "撰写 **Abstract & Conclusion" in prompt:
        reply = f"\\begin{{abstract}}\nConcise abstract with {word}.\n\\end{{abstract}}\n\n\\section{{Conclusion}}\nSolid conclusion."
    elif "当前负责撰写章节：**Introduction" in prompt or "撰写章节 **Introduction" in prompt:
        reply = "\\section{Introduction}\nMotivated by $\\mathcal{G}=(V,E)$, we address graph anomalies."
    elif "当前负责撰写章节：**Theoretical Analysis" in prompt or "撰写章节 **Theoretical Analysis" in prompt:
        reply = "\\section{Experiments}\nTable 1 reports F1 = 0.942 on real traces."
    else:
        reply = f"\\section{{Method}}\nLet $\\mathcal{{G}}=(V,E)$ denote our {word}."
elif "M8" in prompt:
    m = re.search(r"针对 `([^`]+)`", prompt)
    if m:
        p = Path(m.group(1))
        if p.is_file():
            p.write_text(p.read_text(encoding="utf-8") + "\n% Revised for M8\n", encoding="utf-8")
    reply = "Resolved all M7 review items and finalized layout."
else:
    reply = "Completed research module output with notation $\\mathcal{G}=(V,E)$ and F1=0.942."

sys.stdout.write(json.dumps({"type": "thread.started", "thread_id": "t-pipe"}) + "\n")
sys.stdout.write(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": reply}}, ensure_ascii=False) + "\n")
sys.stdout.write(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 40, "cached_input_tokens": 10, "output_tokens": 20}}) + "\n")
sys.stdout.flush()
if out_file:
    out_file.write_text(reply, encoding="utf-8")
sys.exit(0)
'''


PIPELINE_FAKE_GEMINI = r'''
import json
import os
from pathlib import Path
import sys

fixture = Path(__file__).parent
log_path = fixture / "gemini_calls.jsonl"
args = sys.argv[1:]
prompt = sys.stdin.read()

approval_mode = None
for idx, val in enumerate(args):
    if val == "--approval-mode" and idx + 1 < len(args):
        approval_mode = args[idx + 1]

with log_path.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps({"cli": "gemini", "approval_mode": approval_mode, "prompt_head": prompt[:240]}, ensure_ascii=False) + "\n")

if "REVIEW_VERDICT_JSON" in prompt:
    reply = (
        "Narrative consistency review.\n<REVIEW_VERDICT_JSON>\n"
        '{"verdict": "pass", "blocking_issues": [], "attack_surface": [], "polish_notes": ["Good flow"]}\n'
        "</REVIEW_VERDICT_JSON>"
    )
else:
    reply = "Gemini visual/design specification completed."

sys.stdout.write(json.dumps({"type": "init", "session_id": "g-pipe-1", "model": "gemini-4-neon"}) + "\n")
sys.stdout.write(json.dumps({"type": "message", "role": "assistant", "content": reply, "delta": True}, ensure_ascii=False) + "\n")
sys.stdout.write(json.dumps({"type": "result", "status": "success", "stats": {"input_tokens": 25, "cached": 5, "output_tokens": 12}}) + "\n")
sys.stdout.flush()
sys.exit(0)
'''


FAKE_BANLIST_SCRIPT = r'''
import json
from pathlib import Path
import sys

args = sys.argv[1:]
targets = [a for a in args if a not in ("scan", "--json", "--lang", "en", "zh", "both")]
hits = []
for t in targets:
    p = Path(t)
    if p.is_file():
        txt = p.read_text(encoding="utf-8", errors="replace")
        if "FORBIDDEN_BUZZWORD" in txt:
            hits.append({"file": str(p), "term": "FORBIDDEN_BUZZWORD", "replacement": "standard estimator"})
print(json.dumps({"total_hits": len(hits), "findings": hits}, ensure_ascii=False))
sys.exit(1 if hits else 0)
'''


class ResearchPipelineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.codex_home = self.root / "codex_home"
        self.gemini_home = self.root / "gemini_home"
        self.devin_home = self.root / "devin_home"
        self.paper_ws = self.root / "paper_workspace"
        self.code_ws = self.root / "code_repo"
        self.paper_ws.mkdir()
        self.code_ws.mkdir()

        self.cli_dir = self.root / "fake_clis"
        self.cli_dir.mkdir()
        self.fake_codex = self.cli_dir / "fake_codex.py"
        self.fake_codex.write_text(PIPELINE_FAKE_CODEX, encoding="utf-8")
        self.fake_gemini = self.cli_dir / "fake_gemini.py"
        self.fake_gemini.write_text(PIPELINE_FAKE_GEMINI, encoding="utf-8")
        self.fake_banlist = self.cli_dir / "fake_banlist.py"
        self.fake_banlist.write_text(FAKE_BANLIST_SCRIPT, encoding="utf-8")

        self.upstream = MockModelDirectory()
        self.store = Store(self.root / "data", cipher=MemoryCipher())
        self.app = Application(
            self.store,
            "http://127.0.0.1:0",
            codex_home=self.codex_home,
            gemini_home=self.gemini_home,
            devin_home=self.devin_home,
            allow_local_upstream=True,
        )
        self.app.subagents.codex_command = [sys.executable, str(self.fake_codex)]
        self.app.subagents.gemini_command = [sys.executable, str(self.fake_gemini)]
        self.server = make_server(self.app, 0)
        port = self.server.server_address[1]
        self.origin = f"http://127.0.0.1:{port}"
        self.app.origin = self.origin
        self.app.subagents.origin = self.origin
        self.app.mcp.origin = self.origin
        self.server_thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.server_thread.start()

    def tearDown(self):
        self.app.close()
        self.server.shutdown()
        self.server.server_close()
        self.upstream.close()
        self.tmp.cleanup()

    def _api(self, path: str, body: dict | None = None):
        headers = {"X-Agent-Switch-Token": self.app.token}
        data = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(body).encode("utf-8")
        req = urllib.request.Request(self.origin + path, data=data, headers=headers, method="GET" if body is None else "POST")
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status, json.loads(resp.read())

    def _mcp_tool(self, name: str, arguments: dict):
        if name in ("pipeline_run", "pipeline_resume", "research_update"):
            if not hasattr(self, "lead"):
                opened, err = self._mcp_tool("research_open", {"workspace_dir": str(self.paper_ws),
                    "code_workspace_dir": str(self.code_ws), "goal": "Synthetic paper"})
                self.assertFalse(err, opened)
                self.lead = {k: opened[k] for k in ("task_id", "lead_key")}
            arguments = {**self.lead, **arguments}
            if name in ("pipeline_run", "pipeline_resume"):
                arguments["detail"] = True
        payload = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments}}
        req = urllib.request.Request(
            self.app.mcp.endpoint_url(),
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json", "User-Agent": "Codex/1.0"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=30) as resp:
            rpc = json.loads(resp.read())
        text = rpc["result"]["content"][0]["text"]
        return json.loads(text), rpc["result"].get("isError", False)

    def test_workspace_read_native_flags_and_reserve_quota_protection(self):
        # Add two Codex providers and one Gemini provider
        p1 = self.app.save_provider({
            "client": "codex", "name": "SiteLowBal", "protocol": "openai",
            "base_url": "https://anyrouter.top/v1", "model": "gpt-6.1-sol", "api_key": "sk-1",
        })["provider"]
        p2 = self.app.save_provider({
            "client": "codex", "name": "SiteHealthyBal", "protocol": "openai",
            "base_url": "https://ai.chatflowsai.com/v1", "model": "gpt-6.1-sol", "api_key": "sk-2",
        })["provider"]
        g1 = self.app.save_provider({
            "client": "antigravity", "name": "GemSite", "protocol": "gemini",
            "base_url": "https://anyrouter.top", "model": "gemini-4-neon", "api_key": "gm-1",
        })["provider"]

        # Record a cached balance of $8.50 for SiteLowBal on check-in card, and set reserve_quota_usd=10
        self.store.update(lambda s: s.__setitem__("sites", [{
            "id": "s1", "name": "SiteLowBal", "base_url": "https://anyrouter.top",
            "adapter": "anyrouter", "auth_mode": "bearer", "enabled": True,
            "last_balance": {"amount": 8.5, "unit": "USD", "checked_at": "2026-12-11T00:00:00Z"},
        }]))
        self.app.subagents.update_pool_node({
            "node_id": "provider:" + p1["id"], "enabled": True, "priority": 10,
            "max_permission_mode": "full_access", "reserve_quota_usd": 10.0,
        })
        self.app.subagents.update_pool_node({
            "node_id": "provider:" + p2["id"], "enabled": True, "priority": 30,
            "max_permission_mode": "full_access", "reserve_quota_usd": 5.0,
        })

        # Batch-enable Gemini provider via API without sending upstream network requests
        code, batch_res = self._api("/api/subagents/pool/batch-enable", {"protocol": "gemini", "max_permission_mode": "full_access"})
        self.assertEqual(code, 200)
        self.assertEqual(batch_res["enabled_count"], 1)
        self.assertEqual(self.upstream.requests, [])

        # Auto-routing should skip SiteLowBal ($8.50 <= $10.00 reserve) and pick SiteHealthyBal
        r_codex = self.app.subagents.spawn(
            title="Read-only Codex check", prompt="inspect", task_category="research",
            permission_mode="workspace_read", preferred_protocol="openai", workspace_dir=str(self.paper_ws),
        )
        done_c = self.app.subagents.wait([r_codex["id"]], timeout_seconds=10)[0]
        self.assertEqual(done_c["status"], "completed")
        self.assertEqual(done_c["provider_name"], "SiteHealthyBal")

        r_gem = self.app.subagents.spawn(
            title="Read-only Gemini check", prompt="inspect", task_category="research",
            permission_mode="workspace_read", preferred_protocol="gemini", workspace_dir=str(self.paper_ws),
        )
        done_g = self.app.subagents.wait([r_gem["id"]], timeout_seconds=10)[0]
        self.assertEqual(done_g["status"], "completed")
        self.assertEqual(done_g["provider_name"], "GemSite")

        codex_calls = [json.loads(line) for line in (self.cli_dir / "codex_calls.jsonl").read_text(encoding="utf-8").splitlines()]
        gemini_calls = [json.loads(line) for line in (self.cli_dir / "gemini_calls.jsonl").read_text(encoding="utf-8").splitlines()]
        self.assertEqual(codex_calls[-1]["sandbox"], "read-only")
        self.assertEqual(gemini_calls[-1]["approval_mode"], "plan")

    def test_serial_writing_pipeline_with_single_node_banlist_gate_and_version_archive(self):
        # Configure ONLY ONE writing-capable node to prove serial mode succeeds without multiple Gemini/writing nodes
        self.app.subagents.save_endpoint({
            "name": "SoloWriterNode", "protocol": "openai", "api_mode": "codex_cli",
            "base_url": self.upstream.origin, "model": "gpt-6.1-sol", "api_key": "sk-solo",
            "max_permission_mode": "full_access", "max_concurrency": 1, "enabled": True,
        })
        # Pre-populate an older versioned draft to verify backup archiving in M8
        old_draft = self.paper_ws / "paper_main_20260101_v1.tex"
        old_draft.write_text("old draft", encoding="utf-8")

        custom_stages = [
            {"title": "全文蓝图", "steps": [{"module_id": "blueprint_spec"}]},
            {"title": "串行主笔撰稿", "steps": [{"module_id": "section_writer", "writing_mode": "serial", "enable_banlist_gate": True, "max_repair_rounds": 1}]},
            {"title": "双盲挑刺", "steps": [{"module_id": "cross_review", "review_mode": "dual_blind"}]},
            {"title": "返修与归档", "steps": [{"module_id": "typeset_archive", "enable_version_archive": True, "enable_layout_gate": False}]},
        ]
        res, is_err = self._mcp_tool("pipeline_run", {
            "title": "单节点串行成文测试",
            "stages": custom_stages,
            "topic": "Graph anomaly detection INJECT_BANNED_WORD",
            "workspace_dir": str(self.paper_ws),
            "writing_mode": "serial",
            "manuscript_format": "latex",
            "manuscript_filename": "paper_main.tex",
            "banlist_script": str(self.fake_banlist),
            "wait": True,
            "timeout_seconds": 60,
        })
        self.assertFalse(is_err)
        self.assertEqual(res["status"], "completed")
        self.assertEqual(res["completed_stages"], 4)

        manuscript = self.paper_ws / "paper_main.tex"
        self.assertTrue(manuscript.is_file())
        content = manuscript.read_text(encoding="utf-8")
        # Banlist gate caught FORBIDDEN_BUZZWORD and auto-repaired it!
        self.assertNotIn("FORBIDDEN_BUZZWORD", content)
        self.assertIn("standard estimator", content)
        self.assertIn("\\begin{abstract}", content)
        self.assertIn("\\section{Introduction}", content)
        self.assertIn("\\section{Method}", content)
        self.assertIn("\\section{Experiments}", content)
        self.assertIn("\\section{Conclusion}", content)
        # Old version moved to working/manuscript_backups/
        self.assertFalse(old_draft.exists())
        self.assertTrue((self.paper_ws / "working" / "manuscript_backups" / "paper_main_20260101_v1.tex").is_file())
        self.assertTrue(Path(res["artifacts"]["versioned_manuscript_path"]).is_file())

    def test_audit_auto_repair_checkpoint_and_stage_resume_plus_parallel_writing(self):
        # Two Codex nodes + one Gemini node
        self.app.subagents.save_endpoint({
            "name": "CodeNodeA", "protocol": "openai", "api_mode": "codex_cli",
            "base_url": self.upstream.origin, "model": "gpt-6.2-sol", "api_key": "sk-a",
            "priority": 10, "max_permission_mode": "full_access", "enabled": True,
        })
        self.app.subagents.save_endpoint({
            "name": "CodeNodeB", "protocol": "openai", "api_mode": "codex_cli",
            "base_url": self.upstream.origin, "model": "gpt-6.1-sol", "api_key": "sk-b",
            "priority": 20, "max_permission_mode": "full_access", "enabled": True,
        })
        self.app.subagents.save_endpoint({
            "name": "GemVisual", "protocol": "gemini", "api_mode": "gemini_cli",
            "base_url": self.upstream.origin, "model": "gemini-4-neon", "api_key": "gm-v",
            "priority": 25, "max_permission_mode": "full_access", "enabled": True,
        })

        # Save custom template with a checkpoint after Stage 2
        tpl_res, is_err = self._mcp_tool("pipeline_save_template", {
            "name": "带检查点与审计返修模板",
            "default_writing_mode": "parallel",
            "stages": [
                {"title": "代码实验", "checkpoint_after": False, "steps": [{"module_id": "code_experiment"}]},
                {"title": "异站只读审计", "checkpoint_after": True, "steps": [{"module_id": "data_audit", "max_repair_rounds": 1}]},
                {"title": "并发撰稿与三步制图", "parallel": True, "checkpoint_after": False, "steps": [
                    {"module_id": "section_writer", "writing_mode": "parallel", "enable_banlist_gate": False},
                    {"module_id": "figure_builder", "figure_mode": "three_stage"},
                ]},
            ],
        })
        self.assertFalse(is_err)
        tpl_id = tpl_res["template"]["id"]

        run1, is_err = self._mcp_tool("pipeline_run", {
            "template_id": tpl_id,
            "topic": "Streaming graph benchmark TRIGGER_AUDIT_FAIL_ONCE",
            "workspace_dir": str(self.paper_ws),
            "code_workspace_dir": str(self.code_ws),
            "writing_mode": "parallel",
            "wait": True,
            "timeout_seconds": 60,
        })
        self.assertFalse(is_err)
        # Paused cleanly at checkpoint after Stage 2 (audit failed once -> triggered M3 fix -> re-audited pass!)
        self.assertEqual(run1["status"], "awaiting_agent")
        self.assertFalse(run1["all_done"])
        self.assertEqual(run1["current_stage_idx"], 2)
        self.assertEqual(len(run1["stages"][1]["run_ids"]), 3)  # audit #1 + M3 fix #1 + audit #2

        # Resume from checkpoint with a steering note -> completes parallel M5 + 3-stage M6!
        resumed, is_err = self._mcp_tool("pipeline_resume", {
            "pipeline_id": run1["id"], "handoff_id": run1["handoff_id"],
            "steering_note": "Emphasize streaming throughput in Section 4.",
            "wait": True,
            "timeout_seconds": 60,
        })
        self.assertFalse(is_err)
        self.assertEqual(resumed["status"], "completed")
        self.assertEqual(resumed["completed_stages"], 3)
        self.assertTrue((self.paper_ws / "paper_main.tex").is_file())

    def test_template_crud_and_arbitrary_stage_rerun(self):
        self.app.subagents.save_endpoint({
            "name": "FastNode", "protocol": "openai", "api_mode": "codex_cli",
            "base_url": self.upstream.origin, "model": "gpt-6.1-sol", "api_key": "sk-fast",
            "max_permission_mode": "full_access", "enabled": True,
        })
        plist, is_err = self._mcp_tool("pipeline_list", {})
        self.assertFalse(is_err)
        self.assertEqual(plist["modules"], plist["research"]["types"])
        focused = {
            "figure_enhancement": ["figure_design", "figures", "figures"],
            "theory_enhancement": ["theory_extension", "review", "writing"],
            "experiment_enhancement": ["audit", "theory", "coding", "experiment", "audit"],
            "reference_update": ["literature", "literature", "writing", "final"],
            "section_rewrite": ["review", "writing", "polish"],
        }
        self.assertEqual([t["id"] for t in plist["templates"]], ["method_paper", *focused])
        figures = plist["templates"][1]
        for template in plist["templates"][1:]:
            self.assertTrue(template["description"])
            self.assertEqual([s["steps"][0]["task_type"] for s in template["stages"]], focused[template["id"]])
            self.assertTrue(all(s["steps"][0]["custom_instructions"] for s in template["stages"]))
        for item in plist["templates"]:
            self.assertFalse(item["node_order"])
            self.assertNotIn("node_choices", item)
            for stage in item["stages"]:
                for step in stage["steps"]:
                    self.assertFalse(step["node_order"])
                    self.assertNotIn("node_models", step)
                    self.assertNotIn("node_choices", step)
        method = plist["templates"][0]
        self.assertFalse(method["builtin"])
        self.assertEqual(method["execution_mode"], "autonomous")
        self.assertEqual([s["steps"][0]["task_type"] for s in method["stages"]],
                         [t["id"] for t in plist["research"]["types"]])
        self.assertNotIn("workflow", method)
        pm = self.app.subagents.pipelines
        saved = pm.save_template({**method, "name": "改名", "stages": method["stages"][:2], "execution_mode": "stage_by_stage"})
        self.assertEqual(saved["template"]["id"], "method_paper")
        self.assertEqual(len(pm.get_template("method_paper")["stages"]), 2)
        self.assertEqual(pm.get_template("method_paper")["execution_mode"], "stage_by_stage")
        self.assertEqual(pm.get_template("figure_enhancement"), figures)
        self.assertEqual([t["id"] for t in pm.delete_template("method_paper")["templates"]], list(focused))
        for tid in focused:
            pm.delete_template(tid)
        self.assertEqual(pm.list_templates(), [])
        with self.assertRaisesRegex(ValueError, "未找到"):
            pm.get_template("preset_full_paper")

        # Save & delete custom template via HTTP API
        code, saved = self._api("/api/subagents/pipelines/template/save", {
            "name": "单轮快速草稿流水线",
            "default_writing_mode": "single_pass",
            "stages": [
                {"title": "蓝图", "steps": [{"module_id": "blueprint_spec"}]},
                {"title": "单轮整稿", "steps": [{"module_id": "section_writer", "writing_mode": "single_pass", "enable_banlist_gate": False}]},
            ],
        })
        self.assertEqual(code, 200)
        cid = saved["template"]["id"]
        self.assertEqual(saved["template"]["execution_mode"], "autonomous")
        self.assertEqual([t["id"] for t in pm.list_templates()], [cid])
        pm.save_template(plist["method_paper_template"])
        self.assertEqual([t["id"] for t in pm.list_templates()], ["method_paper", cid])

        for endpoint in ("start", "resume"):
            with self.assertRaises(urllib.error.HTTPError) as exc:
                self._api("/api/subagents/pipelines/" + endpoint, {})
            self.assertEqual(exc.exception.code, 400)
        started, err = self._mcp_tool("pipeline_run", {
            "template_id": cid,
            "topic": "Single-pass compact draft test",
            "workspace_dir": str(self.paper_ws),
            "writing_mode": "single_pass",
            "manuscript_format": "markdown",
            "manuscript_filename": "draft.md",
        })
        self.assertFalse(err, started)
        pid = started["id"]
        done = self.app.subagents.pipelines.wait_pipeline(pid, timeout_seconds=30)
        self.assertEqual(done["status"], "completed")
        self.assertTrue((self.paper_ws / "draft.md").is_file())

        # Re-run from stage 1 (index 1, reusing stage 0 blueprint without re-running stage 0!)
        rerun_res, err = self._mcp_tool("pipeline_resume", {
            "pipeline_id": pid,
            "from_stage": 1,
            "steering_note": "Add complexity comparison table.",
        })
        self.assertFalse(err, rerun_res)
        done2 = self.app.subagents.pipelines.wait_pipeline(pid, timeout_seconds=30)
        self.assertEqual(done2["status"], "completed")
        self.assertEqual(len(done2["config"]["steering_notes"]), 1)

        code, result = self._api("/api/subagents/research/task?id=" + self.lead["task_id"])
        self.assertEqual(result["pipelines"][0]["id"], pid)
        _, err = self._mcp_tool("research_update", {"status": "completed", "summary": "verified"})
        self.assertFalse(err)
        # Clean up pipeline & custom template
        code, del_p = self._api("/api/subagents/pipelines/delete", {"id": pid})
        self.assertEqual(code, 200)
        self.assertTrue(del_p["deleted"])
        code, del_t = self._api("/api/subagents/pipelines/template/delete", {"id": cid})
        self.assertEqual(code, 200)
        self.assertTrue(del_t["deleted"])


if __name__ == "__main__":
    unittest.main()
