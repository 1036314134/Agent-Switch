"""Modular, customizable Research & Paper Automation Pipeline engine built on SubagentManager."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from functools import partial
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import threading
import time
import uuid

from . import method_paper, paper_assets, research_tasks, research_templates
from .research_git import ResearchGit
from .skill_bindings import normalize_skill_bindings
from .storage import atomic_write
from .subagent_isolation import safe_file_token
from .telemetry import utc_now


EXECUTION_MODES = ("autonomous", "stage_by_stage")
WRITING_MODES = ("serial", "parallel", "single_pass")
WRITING_MODE_LABELS = {
    "serial": "串行逐章精写（单写作节点友好，上下文前后承接最稳）",
    "parallel": "骨架先行 + 多站并发撰稿（需多个写作节点，速度更快）",
    "single_pass": "整稿单次连贯撰稿（适合短篇、单节补写或定向改写）",
}
REVIEW_MODES = ("dual_blind", "single")
FIGURE_MODES = ("three_stage", "single_stage")
FIGURE_TRACKS = ("data_eps", "concept_pptx")
PIPELINE_ACTIVE_STATUSES = ("pending", "running", "cancelling")
PIPELINE_TERMINAL_STATUSES = ("completed", "completed_with_warnings", "failed", "cancelled")
BEIJING_TZ = timezone(timedelta(hours=8))

DEFAULT_SECTIONS = [
    {
        "key": "problem_method",
        "title": "Problem Formulation & Proposed Method",
        "label": "问题形式化定义与核心方法（骨架章）",
        "guidance": "率先确立并严格锁定全文统一的数学符号、问题形式化定义、方法核心机制、模块真名与算法伪代码框。",
    },
    {
        "key": "intro_related",
        "title": "Introduction & Related Work",
        "label": "引言与相关工作",
        "guidance": "紧扣痛点动机、现有文献局限与本文贡献边界，所有术语和符号严格承接已定稿的方法骨架章。",
    },
    {
        "key": "theory_experiments",
        "title": "Theoretical Analysis & Experimental Evaluation",
        "label": "理论性质分析与实验评估",
        "guidance": "给出严密理论性质/复杂度推导，并严格依据工作区真实实验结果表撰写实验设置、主结果、消融与参数分析，严禁编造任何未实测数值。",
    },
    {
        "key": "abstract_conclusion",
        "title": "Abstract & Conclusion",
        "label": "摘要、结论与全文统稿衔接",
        "guidance": "统揽已定稿各章节，提炼精准紧凑的摘要与结论，检查章节过渡衔接并拼合完整手稿。",
    },
]

ATOMIC_MODULES: dict[str, dict] = {
    "lit_survey": {
        "id": "lit_survey",
        "code": "M1",
        "name": "文献调研与对比矩阵",
        "task_category": "research",
        "default_permission": "full_access",
        "preferred_protocol": "any",
        "auto_exclude_domains": ["agentrouter.org"],
        "recommended_skills": ["academic-research-suite"],
        "uses_code_workspace": False,
        "artifact_file": "01_literature_survey.md",
        "description": "检索高水平顶会/顶刊正式发表文献（优先目标会议自身论文，非必要不引 arXiv），提炼研究空白、方法对比矩阵与候选 BibTeX。",
    },
    "blueprint_spec": {
        "id": "blueprint_spec",
        "code": "M2",
        "name": "方案构思与全文蓝图",
        "task_category": "research",
        "default_permission": "workspace_read",
        "preferred_protocol": "openai",
        "auto_exclude_domains": ["agentrouter.org"],
        "recommended_skills": ["paper-workflow"],
        "uses_code_workspace": False,
        "artifact_file": "02_blueprint.md",
        "description": "围绕核心科学问题确立方法创新点、全局统一数学符号表（Notation Table）、章节篇幅预算、图表与实验清单。",
    },
    "code_experiment": {
        "id": "code_experiment",
        "code": "M3",
        "name": "代码实现与实验跑数",
        "task_category": "coding",
        "default_permission": "full_access",
        "preferred_protocol": "openai",
        "auto_exclude_domains": [],
        "recommended_skills": ["paper-workflow"],
        "uses_code_workspace": True,
        "artifact_file": "03_experiment_report.md",
        "description": "在内层代码仓库实现核心算法、复现对比基线、运行评测与消融实验（优先路由至 AgentRouter 等编程站点），汇总实测指标。",
    },
    "data_audit": {
        "id": "data_audit",
        "code": "M4",
        "name": "代码与数据独立审计",
        "task_category": "coding",
        "default_permission": "workspace_read",
        "preferred_protocol": "any",
        "auto_exclude_domains": [],
        "recommended_skills": [],
        "uses_code_workspace": True,
        "artifact_file": "04_data_audit.md",
        "description": "强制优先切换至另一公益站节点并以原生只读沙盒核查数据泄漏、随机种子、指标计算脚本与实验真值一致性；发现实质硬伤可自动打回返修。",
    },
    "section_writer": {
        "id": "section_writer",
        "code": "M5",
        "name": "分章节主笔撰稿",
        "task_category": "writing",
        "default_permission": "workspace_write",
        "preferred_protocol": "any",
        "auto_exclude_domains": ["agentrouter.org"],
        "recommended_skills": ["paper-workflow"],
        "uses_code_workspace": False,
        "artifact_file": "05_manuscript_draft.md",
        "description": "真正的论文主笔模块：支持「串行逐章精写」（单节点友好，默认）、「骨架先行+并发撰稿」或「单次整稿」，写完自动过本地术语红黑榜门禁。",
    },
    "figure_builder": {
        "id": "figure_builder",
        "code": "M6",
        "name": "双轨学术制图闭环",
        "task_category": "drawing",
        "default_permission": "full_access",
        "preferred_protocol": "gemini",
        "auto_exclude_domains": ["agentrouter.org"],
        "recommended_skills": ["paper-workflow", "scientific-visualization"],
        "uses_code_workspace": False,
        "artifact_file": "06_figures_manifest.md",
        "description": "支持实验统计图（纯矢量 .eps）与方法架构图（成对 .pptx + .eps），可执行「构图规范 → 脚本生图 → 视觉复检精修」三步跨模型接力。",
    },
    "cross_review": {
        "id": "cross_review",
        "code": "M7",
        "name": "跨模型双盲审稿挑刺",
        "task_category": "research",
        "default_permission": "workspace_read",
        "preferred_protocol": "any",
        "auto_exclude_domains": ["agentrouter.org"],
        "recommended_skills": ["academic-research-suite"],
        "uses_code_workspace": False,
        "artifact_file": "07_cross_review.md",
        "description": "以原生只读沙盒启动「数理推导与反例防御官」+「顶会叙事与一致性审稿官」双盲挑刺，按实质硬伤 / 审稿攻击面 / 保守建议三级附行号输出。",
    },
    "typeset_archive": {
        "id": "typeset_archive",
        "code": "M8",
        "name": "返修定稿与满页排版归档",
        "task_category": "writing",
        "default_permission": "full_access",
        "preferred_protocol": "any",
        "auto_exclude_domains": ["agentrouter.org"],
        "recommended_skills": ["paper-workflow"],
        "uses_code_workspace": False,
        "artifact_file": "08_final_delivery.md",
        "description": "逐条闭环修复双盲审稿硬伤，编译并核验版面饱满度（每段末行≥50%行宽、写满规定页数），按当日递增版本归档旧稿。",
    },
    "custom_task": {
        "id": "custom_task",
        "code": "M9",
        "name": "自定义扩展模块",
        "task_category": "general",
        "default_permission": "workspace_write",
        "preferred_protocol": "any",
        "auto_exclude_domains": ["agentrouter.org"],
        "recommended_skills": [],
        "uses_code_workspace": False,
        "artifact_file": "09_custom_output.md",
        "description": "自定义任务说明、分类、沙盒权限和节点顺序，可插入任意阶段。",
    },
}


class PipelineCancelled(RuntimeError):
    pass


class ChildFailure(RuntimeError):
    def __init__(self, message, run_id):
        super().__init__(message)
        self.run_id = run_id


class BatchFailure(RuntimeError):
    """Only local run IDs are persisted. The actual replies stay in the child run store."""

    def __init__(self, errors, results, checkpoint):
        super().__init__("；".join(str(exc) for exc in errors))
        self.checkpoint = {**checkpoint, "completed": {str(i): r["id"] for i, r in enumerate(results) if r}}
        self.run_ids = [*self.checkpoint["completed"].values(),
                        *(exc.run_id for exc in errors if isinstance(exc, ChildFailure))]


def _clip(text: str | None, limit: int = 300) -> str:
    if not isinstance(text, str):
        return ""
    s = text.strip()
    return s if len(s) <= limit else s[: limit - 1] + "…"


def pipeline_warning_summary(pipe: dict) -> list[dict]:
    """Keep gaps across autonomous transitions without copying failed workers' output."""
    summary = []
    for index, stage in enumerate(pipe.get("stages", [])):
        if stage.get("status") != "completed_with_warnings":
            continue
        results = stage.get("step_results") or []
        missing = [item["title"] for item in results if item["status"] == "failed"]
        # Parallel stage notes also include upstream errors. Use only the
        # local validation notes from successful deliveries.
        notes = [note for item in results if item["status"] == "completed_with_warnings"
                 for note in item.get("gate_notes") or [item["title"]]]
        if not results:
            notes = stage.get("gate_notes") or [stage["title"]]
        summary.append({"stage_index": index, "title": stage["title"], "missing": missing,
                        "warnings": [_clip(note, 180) for note in dict.fromkeys(notes)]})
    return summary


def _find_python_interpreter() -> list[str] | None:
    """Locate a real Python interpreter for external gate scripts (safe even inside PyInstaller frozen exe)."""
    if not getattr(sys, "frozen", False) and sys.executable and Path(sys.executable).is_file():
        return [sys.executable]
    for candidate in ("python", "python3"):
        found = shutil.which(candidate)
        if found and "WindowsApps" not in found:
            return [found]
    if os.name == "nt":
        py_launcher = shutil.which("py")
        if py_launcher:
            return [py_launcher, "-3"]
    return None


def _reject_linked_ancestors(target: Path, *, stop: Path | None = None):
    stop_resolved = stop.resolve(strict=False) if stop is not None else None
    chain: list[Path] = []
    cur = target
    while True:
        chain.append(cur)
        if stop_resolved is not None and os.path.normcase(str(cur)) == os.path.normcase(str(stop_resolved)):
            break
        if cur.parent == cur:
            break
        cur = cur.parent
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    for p in reversed(chain):
        if stop_resolved is not None and os.path.normcase(str(p)) == os.path.normcase(str(stop_resolved)):
            continue
        try:
            st = p.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(st.st_mode) or (getattr(st, "st_file_attributes", 0) & reparse_flag):
            raise ValueError("工作区流水线目录不能使用符号链接或目录联接。")


def _write_pipeline_file(target: Path, content: str, *, boundary: Path) -> str:
    resolved_boundary = boundary.resolve(strict=False)
    _reject_linked_ancestors(target.parent, stop=resolved_boundary)
    target.parent.mkdir(parents=True, exist_ok=True)
    _reject_linked_ancestors(target, stop=resolved_boundary)
    atomic_write(target, content.encode("utf-8"))
    return str(target)


def _read_text_safe(path_str: str | Path | None, max_chars: int = 16000) -> str:
    if not path_str:
        return ""
    p = Path(path_str)
    if not p.is_file() or p.is_symlink():
        return ""
    try:
        raw = p.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    return raw if len(raw) <= max_chars else (raw[:max_chars] + "\n...[已截断]...")


def _extract_tagged_json(text: str, tag_name: str) -> dict | None:
    pattern = re.compile(rf"<{re.escape(tag_name)}>\s*(\{{.*?\}})\s*</{re.escape(tag_name)}>", re.S)
    matches = list(pattern.finditer(text or ""))
    if not matches:
        return None
    try:
        obj = json.loads(matches[-1].group(1))
        return obj if isinstance(obj, dict) else None
    except ValueError:
        return None


def _validated_verdict(text: str, tag_name: str, allowed: tuple[str, ...]) -> dict | None:
    obj = _extract_tagged_json(text, tag_name)
    if obj is None:
        return None
    verdict = str(obj.get("verdict") or "").strip().lower()
    issues = obj.get("blocking_issues")
    if verdict not in allowed or not isinstance(issues, list):
        return None
    if not all(isinstance(issue, str) and issue.strip() for issue in issues):
        return None
    return {"verdict": verdict, "blocking_issues": [issue.strip() for issue in issues]}


def execution_mode(data: dict, *, stored: bool = False) -> str:
    # Never expand an existing method run's authority when loading a pre-upgrade record.
    legacy = stored and data.get("workflow") == method_paper.ID
    mode = data.get("execution_mode", "stage_by_stage" if legacy else "autonomous")
    if mode not in EXECUTION_MODES:
        raise ValueError("execution_mode 仅支持 autonomous 或 stage_by_stage。")
    return mode


def normalize_node_order(value) -> list[str]:
    """An omitted/empty list inherits routing. Invalid input must never broaden it."""
    if not isinstance(value, list):
        raise ValueError("节点顺序必须是节点 ID 数组。")
    order = []
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise ValueError("节点顺序不能包含空值或非字符串。")
        node_id = item.strip()
        if node_id in order:
            raise ValueError(f"节点顺序存在重复项「{node_id}」。")
        order.append(node_id)
    return order


def _route_fields(raw: dict) -> dict:
    if "node_choices" not in raw:
        return {"node_order": normalize_node_order(raw.get("node_order", []))}
    rows = research_tasks.normalize_node_choices(raw["node_choices"])
    order, _ = research_tasks.choice_route(rows)
    if "node_order" in raw and normalize_node_order(raw["node_order"]) != order:
        raise ValueError("节点顺序必须与所选模型首次出现的顺序一致。")
    return {"node_order": order, "node_choices": rows}


def _node_defaults(pool):
    return {node["node_id"]: node.get("model") or (node.get("available_models") or [""])[0]
            for node in pool}


def normalize_node_models(value, node_order: list[str]) -> dict[str, str]:
    if not isinstance(value, dict):
        raise ValueError("节点模型必须是节点 ID 到模型名称的映射。")
    models = {}
    for node_id, model in value.items():
        if node_id not in node_order:
            raise ValueError("指定模型的节点必须在本步骤的节点顺序中。")
        if not isinstance(model, str) or not model.strip() or len(model) > 200:
            raise ValueError("节点模型名称必须为 1 至 200 个字符。")
        models[node_id] = model.strip()
    return models


def _validate_routes(stages: list[dict], order: list[str], enabled: dict[str, dict] | None = None):
    for stage in stages:
        for step in stage["steps"]:
            subset = step.get("node_order") or []
            if order and not set(subset).issubset(order):
                raise ValueError(f"「{step['title']}」选择了流水线范围以外的节点，请调整节点顺序。")
            selected = subset or order
            if enabled is not None and selected and enabled.keys().isdisjoint(selected):
                raise ValueError(f"「{step['title']}」所选节点均未启用或不可用，请检查调度池或调整节点顺序。")
            choices = step.get("node_choices")
            if enabled is not None and choices and not any(
                research_tasks.available_choice(enabled.get(row["node_id"]), row["model"]) for row in choices
            ):
                raise ValueError(f"「{step['title']}」所选模型均不可用，请调整节点与模型。")


def _normalize_step(raw: dict, idx: int, default_writing_mode: str, types=None, *, template=False) -> dict:
    if not isinstance(raw, dict):
        raise ValueError("流水线步骤配置必须是对象。")
    types = types or research_tasks.TYPES
    mod_id = str(raw.get("module_id") or "").strip()
    assignment = raw.get("task_type")
    if mod_id in types:
        if assignment and assignment != mod_id:
            raise ValueError("步骤指定了两个不同的任务类型。")
        assignment, mod_id = mod_id, "custom_task"
    if not mod_id and assignment:
        mod_id = "custom_task"
    if mod_id not in ATOMIC_MODULES:
        raise ValueError(f"未知的科研模块类型「{mod_id}」。可选：{', '.join(ATOMIC_MODULES)}。")
    meta = ATOMIC_MODULES[mod_id]
    step_id = re.sub(r"[^A-Za-z0-9_-]+", "_", str(raw.get("step_id") or f"step_{idx + 1}_{mod_id}").strip())[:48] or f"step_{idx + 1}"
    title = _clip(str(raw.get("title") or meta["name"]).strip() or meta["name"], 100)
    pref_proto = str(raw.get("preferred_protocol") or meta["preferred_protocol"] or "any").strip().lower()
    if pref_proto not in ("any", "openai", "gemini"):
        raise ValueError("步骤偏好协议仅支持 any、openai 或 gemini。")
    w_mode = str(raw.get("writing_mode") or default_writing_mode).strip().lower()
    if w_mode not in WRITING_MODES:
        raise ValueError(f"写作模式仅支持 {', '.join(WRITING_MODES)}。")
    r_mode = str(raw.get("review_mode") or "dual_blind").strip().lower()
    if r_mode not in REVIEW_MODES:
        raise ValueError(f"审稿模式仅支持 {', '.join(REVIEW_MODES)}。")
    f_mode = str(raw.get("figure_mode") or "three_stage").strip().lower()
    if f_mode not in FIGURE_MODES:
        raise ValueError(f"制图模式仅支持 {', '.join(FIGURE_MODES)}。")
    f_track = str(raw.get("figure_track") or "data_eps").strip().lower()
    if f_track not in FIGURE_TRACKS:
        raise ValueError(f"制图轨道仅支持 {', '.join(FIGURE_TRACKS)}。")
    try:
        repair_rounds = max(0, min(3, int(raw.get("max_repair_rounds", 0))))
    except (TypeError, ValueError):
        raise ValueError("自动返修轮数必须是 0 至 3 的整数。") from None
    typed = mod_id == "custom_task" and assignment
    assignment = research_tasks.task_type(mod_id, assignment, types)
    name, category, permission = types[assignment]
    if typed:
        title = _clip(str(raw.get("title") or name).strip() or name, 100)
    perm = str(raw.get("permission_mode", permission if typed else meta["default_permission"])).strip()
    if perm not in research_tasks.PERMISSIONS:
        raise ValueError("请检查步骤权限，须为工作区只读、工作区修改或完全访问。")
    cat = str(raw.get("task_category") or (category if typed else meta["task_category"])).strip().lower()
    if typed and assignment != "custom" and cat != category:
        raise ValueError("步骤分类与所选任务类型不一致。")
    if cat not in ("coding", "research", "writing", "drawing", "general"):
        cat = meta["task_category"]
    custom_instructions = str(raw.get("custom_instructions") or "").strip()[:8000]
    bindings = normalize_skill_bindings(raw.get("skill_bindings"))
    routing = _route_fields(raw)
    return {
        "step_id": step_id,
        "module_id": mod_id,
        "task_type": assignment,
        "module_code": meta["code"],
        "module_name": name if typed else meta["name"],
        "title": title,
        "task_category": cat,
        "permission_mode": perm,
        "preferred_protocol": pref_proto,
        **routing,
        **({} if template else {"node_models": normalize_node_models(raw.get("node_models", {}), routing["node_order"])}),
        "writing_mode": w_mode,
        "review_mode": r_mode,
        "figure_mode": f_mode,
        "figure_track": f_track,
        "enable_banlist_gate": bool(raw.get("enable_banlist_gate", mod_id == "section_writer")),
        "enable_layout_gate": bool(raw.get("enable_layout_gate", mod_id == "typeset_archive")),
        "enable_version_archive": bool(raw.get("enable_version_archive", mod_id == "typeset_archive")),
        "max_repair_rounds": repair_rounds,
        "custom_instructions": custom_instructions,
        **({"skill_bindings": bindings} if bindings is not None else {}),
    }


def _completion_options(stage, steps, parallel):
    policy = stage.get("completion_policy", "all")
    if policy not in ("all", "any", "minimum", "collect"):
        raise ValueError("并行完成条件仅支持 all、any、minimum 或 collect。")
    if policy != "all" and (not parallel or any(
        s["permission_mode"] != "workspace_read"
        or s["module_id"] in ("code_experiment", "section_writer", "figure_builder", "typeset_archive")
        or (s["module_id"] == "data_audit" and s["max_repair_rounds"])
        for s in steps
    )):
        raise ValueError("仅全部为只读任务的并行阶段可以放宽完成条件。")
    options = {"completion_policy": policy} if parallel else {}
    if policy == "minimum":
        minimum = stage.get("min_success")
        if type(minimum) is not int or not 1 <= minimum <= len(steps):
            raise ValueError(f"最低成功数 min_success 必须为 1 至 {len(steps)} 的整数。")
        options["min_success"] = minimum
    return options


def normalize_pipeline_stages(raw_stages: list, default_writing_mode: str = "serial", *, workflow=None,
                              types=None, template_policy=None) -> list[dict]:
    if not isinstance(raw_stages, list) or not raw_stages:
        raise ValueError("流水线至少需要包含 1 个阶段（Stage）。")
    limit = max(20, len(types or {}))
    if len(raw_stages) > limit:
        raise ValueError(f"单条流水线最多支持 {limit} 个阶段。")
    out: list[dict] = []
    step_counter = 0
    for idx, st in enumerate(raw_stages):
        if not isinstance(st, dict):
            raise ValueError("阶段配置必须是对象。")
        raw_steps = st.get("steps")
        if not isinstance(raw_steps, list) or not raw_steps:
            # A single task can be given directly on the stage.
            if st.get("module_id") or st.get("task_type"):
                raw_steps = [st]
            else:
                raise ValueError(f"第 {idx + 1} 个阶段缺少步骤（steps）列表。")
        if len(raw_steps) > 6:
            raise ValueError("单个阶段内最多支持 6 个并行步骤。")
        steps = []
        for s_item in raw_steps:
            step = _normalize_step(s_item, step_counter, default_writing_mode, types, template=template_policy is not None)
            if workflow == method_paper.ID and idx == 5:
                step["task_type"] = "writing"
            if template_policy is not None:
                rule = template_policy(step["task_type"])
                if "custom_instructions" not in s_item:
                    step["custom_instructions"] = rule.get("instructions", "")
                if "permission_mode" not in s_item and step["module_id"] == "custom_task" and rule:
                    step["permission_mode"] = min(step["permission_mode"], rule["permission_mode"],
                                                  key=research_tasks.PERMISSIONS.index)
            # Some generic modules default to full access. Never infer it in a method-paper run.
            if (workflow == method_paper.ID and step["permission_mode"] == "full_access"
                    and s_item.get("permission_mode") != "full_access"):
                raise ValueError(f"「{step['title']}」必须明确指定阶段权限，不能默认使用完全访问。")
            steps.append(step)
            step_counter += 1
        stage_id = re.sub(r"[^A-Za-z0-9_-]+", "_", str(st.get("stage_id") or f"stage_{idx + 1}").strip())[:48] or f"stage_{idx + 1}"
        default_title = " + ".join(s["title"] for s in steps[:2]) + (" 等" if len(steps) > 2 else "")
        title = _clip(str(st.get("title") or default_title).strip() or default_title, 120)
        parallel = bool(st.get("parallel", len(steps) > 1)) and len(steps) > 1
        out.append({
            "stage_id": stage_id,
            "index": idx,
            "title": title,
            "parallel": parallel,
            **_completion_options(st, steps, parallel),
            "checkpoint_after": bool(st.get("checkpoint_after", False)),
            "steps": steps,
        })
    return out


def _normalize_sections(raw_sections) -> list[dict]:
    if not raw_sections:
        return [dict(s) for s in DEFAULT_SECTIONS]
    if isinstance(raw_sections, str):
        parts = [p.strip() for p in re.split(r"[\r\n,，;；]+", raw_sections) if p.strip()]
    elif isinstance(raw_sections, list):
        parts = []
        for item in raw_sections:
            if isinstance(item, dict) and item.get("title"):
                parts.append(item)
            elif isinstance(item, str) and item.strip():
                parts.append(item.strip())
    else:
        return [dict(s) for s in DEFAULT_SECTIONS]
    if not parts:
        return [dict(s) for s in DEFAULT_SECTIONS]
    out: list[dict] = []
    for idx, item in enumerate(parts[:12]):
        if isinstance(item, dict):
            key = re.sub(r"[^a-z0-9_]+", "_", str(item.get("key") or f"sec_{idx + 1}").lower()).strip("_") or f"sec_{idx + 1}"
            title = _clip(str(item.get("title") or f"Section {idx + 1}"), 100)
            label = _clip(str(item.get("label") or title), 100)
            guidance = _clip(str(item.get("guidance") or "严格遵循全文蓝图、符号表与实验真值撰写本节。"), 600)
            out.append({"key": key, "title": title, "label": label, "guidance": guidance})
        else:
            slug = re.sub(r"[^a-z0-9]+", "_", item.lower()).strip("_") or f"sec_{idx + 1}"
            out.append({
                "key": f"{idx + 1:02d}_{slug[:24]}",
                "title": _clip(item, 100),
                "label": _clip(item, 100),
                "guidance": "严格遵循全文统一数学符号表、术语红黑榜与真实实验数据撰写本章节，保证上下文逻辑连贯。",
            })
    return out


class ResearchPipelineManager:
    """Orchestrates multi-stage, customizable research & paper generation pipelines."""

    def __init__(self, subagents):
        self.subagents = subagents
        self.store = subagents.store
        self._lock = threading.Lock()
        self._archive_lock = threading.Lock()
        self._cancel_events: dict[str, threading.Event] = {}
        self._done_events: dict[str, threading.Event] = {}
        self._active_pipelines: set[str] = set()
        self._active_child_runs: dict[str, set[str]] = {}
        self._child_progress: dict[str, float | None] = {}
        self._closing = False
        self._init_db()
        self.research = research_tasks.ResearchTasks(self)

    def _connect(self) -> sqlite3.Connection:
        return self.subagents._connect()

    def _init_db(self):
        with self._connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS pipelines (
                    id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    template_id TEXT,
                    template_name TEXT,
                    topic TEXT NOT NULL,
                    workspace_dir TEXT NOT NULL,
                    code_workspace_dir TEXT,
                    status TEXT NOT NULL,
                    current_stage_idx INTEGER NOT NULL DEFAULT 0,
                    current_action TEXT,
                    config_json TEXT NOT NULL,
                    stages_json TEXT NOT NULL,
                    artifacts_json TEXT NOT NULL,
                    child_run_ids_json TEXT NOT NULL,
                    error_message TEXT,
                    client_source TEXT NOT NULL DEFAULT 'ui',
                    created_at TEXT NOT NULL,
                    started_at TEXT,
                    finished_at TEXT
                );
                CREATE INDEX IF NOT EXISTS pipelines_created ON pipelines(created_at DESC);
            """)
            db.execute(
                """UPDATE pipelines SET status='failed', current_action='进程已重启，流水线中止（可从当前阶段断点续跑）',
                   error_message=COALESCE(error_message, '本地服务已重启，请由主 Agent 核对已完成的工作后接续。'),
                   finished_at=COALESCE(finished_at, ?)
                   WHERE status IN ('pending', 'running', 'cancelling')""",
                (utc_now(),),
            )

    # --- Modules & Templates ---

    def list_modules(self) -> list[dict]:
        return self.research.type_list()

    def _method_template(self, previous=None) -> dict:
        """Build the editable starter from the live catalog until the user saves it."""
        previous = previous or {}
        types = self.research.types()
        # The retired seven-stage roles do not correspond to the new task types.
        # Keep their settings for explicit legacy runs only.
        stages = [{"task_type": key} for key in types]
        stages = normalize_pipeline_stages(stages, types=types, template_policy=self.research.policy)
        return {
            "id": method_paper.ID, "name": previous.get("name") or "方法论文自主科研",
            "description": previous.get("description", ""), "builtin": False, "from_task_types": True,
            **_route_fields(previous), "execution_mode": execution_mode(previous),
            "default_writing_mode": "serial", "stages": stages,
        }

    def _template_stages(self, data, mode):
        """Unpinned steps inherit the models from their task policy at dispatch."""
        return normalize_pipeline_stages(data.get("stages") or [], mode, workflow=data.get("workflow"),
                                         types=self.research.types(), template_policy=self.research.policy)

    def _upgrade_method_stages(self, stages):
        """Only upgrade the former review → final sequence in an editable method template."""
        tasks = [[step["task_type"] for step in stage["steps"]] for stage in stages]
        if any("revision" in group for group in tasks) or len(stages) >= max(20, len(self.research.types())):
            return
        for i in range(1, len(stages)):
            if tasks[i - 1] != ["review"] or tasks[i] != ["final"]:
                continue
            if stages[i]["steps"][0]["permission_mode"] == "workspace_read":
                return
            revision = {"stage_id": "stage_revision", "step_id": "step_revision", "task_type": "revision"}
            stages.insert(i, self._template_stages({"stages": [revision]}, "serial")[0])
            for index, stage in enumerate(stages):
                stage["index"] = index
            return

    def _saved_templates(self, settings) -> dict[str, dict]:
        raw = settings.get("research_pipeline_templates")
        if isinstance(raw, dict):
            return dict(raw)
        # Only seed a new profile. Existing libraries, even empty ones, win.
        return research_templates.starter_templates(self.research.preset_id)

    def _custom_templates_map(self) -> dict[str, dict]:
        settings = self.store.read().get("settings", {})
        templates = self._saved_templates(settings)
        if not settings.get("method_paper_removed") and method_paper.ID not in templates:
            templates[method_paper.ID] = method_paper.template()
        return templates

    def list_templates(self) -> list[dict]:
        custom_map = self._custom_templates_map()
        customs: list[dict] = []
        for tid, raw in custom_map.items():
            if not isinstance(raw, dict):
                continue
            try:
                if raw.get("workflow") == method_paper.ID:
                    customs.append({**self._method_template(raw), "id": tid, "updated_at": raw.get("updated_at")})
                    continue
                stages = self._template_stages(raw, raw.get("default_writing_mode") or "serial")
                if tid == method_paper.ID and not raw.get("revision_configured"):
                    self._upgrade_method_stages(stages)
                routing = _route_fields(raw)
                options = method_paper.options(raw, stages)
                mode = execution_mode(raw)
            except ValueError:
                continue
            customs.append({
                **options,
                "id": tid,
                "name": _clip(str(raw.get("name") or "自定义流水线"), 80),
                "description": _clip(str(raw.get("description") or ""), 240),
                "builtin": False,
                **routing,
                "execution_mode": mode,
                "default_writing_mode": raw.get("default_writing_mode") if raw.get("default_writing_mode") in WRITING_MODES else "serial",
                "stages": stages,
                "updated_at": raw.get("updated_at"),
            })
        customs.sort(key=lambda x: str(x.get("updated_at") or ""), reverse=True)
        customs.sort(key=lambda x: x["id"] != method_paper.ID)
        return customs

    def get_template(self, template_id: str, *, legacy_method=False) -> dict:
        tid = str(template_id or "").strip()
        if legacy_method:
            # The fixed result protocol is still needed for explicit takeovers and legacy callers.
            raw = self._custom_templates_map().get(tid)
            if raw and raw.get("workflow") != method_paper.ID:
                raw = raw.get("legacy_method") or (method_paper.template() if tid == method_paper.ID else None)
            if not raw:
                raise ValueError("所选模板不支持旧版方法论文流程。")
            return {**raw, "id": tid, "stages": self._template_stages(raw, "serial")}
        for item in self.list_templates():
            if item["id"] == tid:
                return item
        raise ValueError(f"未找到流水线模板「{tid}」。")

    def _validate_template_choices(self, stages, routing):
        steps = [step for stage in stages for step in stage["steps"]]
        scope = routing.get("node_choices")
        if not scope and not any(step.get("node_choices") for step in steps):
            return
        pool = {n["node_id"]: n for n in self.subagents.list_pool() if n["enabled"]}
        defaults = _node_defaults(pool.values())
        for item in [routing, *steps]:
            for row in item.get("node_choices", []):
                nid = row["node_id"]
                if nid not in pool:
                    raise ValueError("所选模型的节点已停用或移出，请重新选择。")
                self.subagents._resolve_node_model(pool[nid], None, node_models={nid: row["model"]})
        for step in steps:
            if scope or step.get("node_choices"):
                # Validate a copy so inherited routes stay live until launch.
                research_tasks.route(dict(step), routing["node_order"], self.research.policy(step["task_type"]),
                                     template_choices=scope, defaults=defaults, strict=True)

    def save_template(self, data: dict) -> dict:
        if not isinstance(data, dict):
            raise ValueError("模板数据格式无效。")
        raw_id = str(data.get("id") or "").strip()
        if raw_id:
            tid = re.sub(r"[^A-Za-z0-9_-]+", "_", raw_id)[:48]
        else:
            tid = "custom_" + uuid.uuid4().hex[:10]
        name = str(data.get("name") or "").strip()
        if not name or len(name) > 80:
            raise ValueError("请输入 1–80 字符的流水线模板名称。")
        desc = str(data.get("description") or "").strip()[:240]
        w_mode = str(data.get("default_writing_mode") or "serial").strip().lower()
        if w_mode not in WRITING_MODES:
            raise ValueError(f"默认写作模式仅支持 {', '.join(WRITING_MODES)}。")
        stages = self._template_stages(data, w_mode)
        routing = _route_fields(data)
        order = routing["node_order"]
        _validate_routes(stages, order)
        self._validate_template_choices(stages, routing)
        opts = method_paper.options(data, stages)
        entry = {
            **opts,
            "id": tid,
            "name": name,
            "description": desc,
            "builtin": False,
            "execution_mode": execution_mode(data),
            "default_writing_mode": w_mode,
            **routing,
            "stages": stages,
            "updated_at": utc_now(),
        }

        def save(state):
            settings = state["settings"]
            templates = settings["research_pipeline_templates"] = self._saved_templates(settings)
            old = templates.get(tid, {})
            legacy = old if old.get("workflow") == method_paper.ID else old.get("legacy_method")
            if opts and old and not old.get("workflow"):
                templates[tid] = {**old, "legacy_method": entry}
            elif legacy and not opts:
                templates[tid] = {**entry, "legacy_method": legacy}
            else:
                templates[tid] = entry
            if tid == method_paper.ID and not opts:
                # A user saving without the revision stage has intentionally omitted it.
                templates[tid] = {**templates[tid], "revision_configured": True}

        with self.store.lock:
            self.store.update(save)
        self.subagents._broadcast("pipeline_templates_updated", {"template_id": tid})
        return {
            "template": entry,
            "templates": self.list_templates(),
            "message": f"已保存自定义科研流水线模板「{name}」（共 {len(stages)} 个阶段）。",
        }

    def delete_template(self, template_id: str) -> dict:
        tid = str(template_id or "").strip()
        if not tid:
            raise ValueError("缺少模板 ID。")

        def remove(state):
            settings = state["settings"]
            templates = settings["research_pipeline_templates"] = self._saved_templates(settings)
            templates.pop(tid, None)
            if tid == method_paper.ID:
                settings["method_paper_removed"] = True

        with self.store.lock:
            customs = self._custom_templates_map()
            if tid not in customs:
                raise ValueError("指定的自定义模板不存在。")
            name = customs[tid].get("name", tid)
            self.store.update(remove)
        self.subagents._broadcast("pipeline_templates_updated", {"template_id": tid, "deleted": True})
        return {
            "deleted": True,
            "template_id": tid,
            "templates": self.list_templates(),
            "message": f"已删除自定义流水线模板「{name}」。",
        }

    # --- Persistence Helpers ---

    @staticmethod
    def _row_to_pipeline(row: sqlite3.Row) -> dict:
        d = dict(row)
        for col, key, fallback in (
            ("config_json", "config", {}),
            ("stages_json", "stages", []),
            ("artifacts_json", "artifacts", {}),
            ("child_run_ids_json", "child_run_ids", []),
        ):
            raw = d.pop(col, None)
            try:
                parsed = json.loads(raw) if isinstance(raw, str) and raw.strip() else fallback
            except ValueError:
                parsed = fallback
            d[key] = parsed
        stages = d["stages"] if isinstance(d["stages"], list) else []
        done_stages = sum(1 for s in stages if isinstance(s, dict) and s.get("status") in ("completed", "completed_with_warnings", "skipped"))
        d["stage_count"] = len(stages)
        d["completed_stages"] = done_stages
        return d

    def get_pipeline(self, pipeline_id: str) -> dict:
        pid = str(pipeline_id or "").strip()
        with self._connect() as db:
            row = db.execute("SELECT * FROM pipelines WHERE id=?", (pid,)).fetchone()
        if not row:
            raise ValueError("指定的科研流水线记录不存在。")
        return self._row_to_pipeline(row)

    def list_pipelines(self, *, limit: int = 40) -> list[dict]:
        limit = max(1, min(200, int(limit)))
        with self._connect() as db:
            rows = db.execute("SELECT * FROM pipelines ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall()
        return [self._row_to_pipeline(r) for r in rows]

    def dashboard_highlight(self):
        """Only send stage states for one recent run, prioritizing ongoing work."""
        with self._connect() as db:
            row = db.execute("""SELECT title, status, current_action,
                (SELECT json_group_array(json_extract(value, '$.status'))
                 FROM json_each(CASE WHEN json_valid(p.stages_json) THEN p.stages_json ELSE '[]' END)
                 WHERE type='object') AS stages
                FROM pipelines p WHERE rowid = (
                    SELECT rowid FROM pipelines
                    ORDER BY status IN ('running','pending','awaiting_agent','waiting_confirm','cancelling') DESC,
                             created_at DESC, rowid DESC LIMIT 1
                )""").fetchone()
        return {**dict(row), 'stages': json.loads(row['stages'])} if row else None

    def summaries(self, task_id=None):
        # Keep the dashboard independent of the last-40 detailed pipeline cache.
        query = """SELECT id, title, status, current_action, current_stage_idx, created_at, finished_at,
                   error_message, client_source, json_extract(config_json, '$.task_id') AS task_id,
                   COALESCE(json_extract(config_json, '$.execution_mode'),
                            CASE WHEN json_extract(config_json, '$.workflow') = 'method_paper'
                                 THEN 'stage_by_stage' ELSE 'autonomous' END) AS execution_mode,
                   json_array_length(stages_json) AS stage_count,
                   json_extract(artifacts_json, '$.research.experiment_pending') AS experiment_pending
                   FROM pipelines WHERE json_valid(config_json) AND json_valid(stages_json)
                   AND json_valid(artifacts_json)"""
        if task_id:
            query += " AND json_extract(config_json, '$.task_id')=?"
        with self._connect() as db:
            rows = db.execute(query + " ORDER BY created_at DESC, rowid DESC", (task_id,) if task_id else ()).fetchall()
        return [dict(row) for row in rows]

    def snapshot(self) -> dict:
        pool = self.subagents.list_pool(include_hidden=False)
        enabled = [n for n in pool if n["enabled"]]
        return {
            "modules": self.list_modules(),
            "method_paper_template": self._method_template(),
            "templates": self.list_templates(),
            "pipelines": self.list_pipelines(limit=40),
            "research": self.research.snapshot(),
            "summaries": self.summaries(),
            "pool_summary": {
                "total_nodes": len(pool),
                "enabled_nodes": len(enabled),
                "enabled_openai": sum(1 for n in enabled if n["protocol"] == "openai"),
                "enabled_gemini": sum(1 for n in enabled if n["protocol"] == "gemini"),
                "unenabled_gemini": sum(1 for n in pool if not n["enabled"] and n["protocol"] == "gemini" and n.get("source_kind") != "app" and not n.get("permission_review_required")),
                "unenabled_openai": sum(1 for n in pool if not n["enabled"] and n["protocol"] == "openai" and n.get("source_kind") != "app" and not n.get("permission_review_required")),
            },
        }

    def _save_pipeline_state(self, pipeline_id: str, *, only_busy=False, **fields):
        if not fields:
            return
        serialized = {}
        for k, v in fields.items():
            if k in ("config_json", "stages_json", "artifacts_json", "child_run_ids_json") and not isinstance(v, str):
                serialized[k] = json.dumps(v, ensure_ascii=False)
            else:
                serialized[k] = v
        cols = ", ".join(f"{k}=?" for k in serialized)
        vals = list(serialized.values()) + [pipeline_id]
        guard = " AND status IN ('pending','running','cancelling')" if only_busy else ""
        with self._connect() as db:
            db.execute(f"UPDATE pipelines SET {cols} WHERE id=?{guard}", vals)
            row = db.execute("SELECT * FROM pipelines WHERE id=?", (pipeline_id,)).fetchone()
        if row:
            self.subagents._broadcast("pipeline_updated", self._row_to_pipeline(row))
            self.research.signal()

    def _validate_workspace_path(self, raw_path: str | None, *, required: bool, label: str) -> Path | None:
        text = str(raw_path or "").strip()
        if not text:
            if required:
                raise ValueError(f"请填写有效的{label}路径。")
            return None
        wp = Path(text).expanduser().resolve()
        if not wp.is_dir():
            raise ValueError(f"{label}不存在：{text}")
        if wp.is_relative_to(self.store.root) or self.store.root.is_relative_to(wp):
            raise ValueError(f"{label}不得与 Agent Switch 数据目录重叠。")
        _reject_linked_ancestors(wp)
        return wp

    def _pipeline_skills(self, recommended: list[str], instructions: str,
                         skill_bindings: list[dict] | None = None) -> tuple[list[str], list[str]]:
        """Only consider installed skill names from task settings, never project files or child output."""
        from .codex_cli_runner import BLOCKED_SUBAGENT_SKILLS

        # Explicit selections replace automatic suggestions, including when deliberately empty.
        if skill_bindings is not None:
            recommended = [item["name"] for item in skill_bindings]
        if not recommended and not instructions:
            return [], []
        avail = {item["name"].lower(): item["name"] for item in self.subagents.list_available_skills()}
        identifier = r"[a-zA-Z0-9][a-zA-Z0-9._-]*"
        quoted = rf"""[`'"“「]?\$?{identifier}[`'"”」]?"""
        names = rf"{quoted}(?:\s*(?:、|和|及)\s*{quoted})*"
        directive = rf"(?:调用|使用|启用)\s*(?:本地)?(?:技能\s*[：:]?\s*({names})|\s*({names})\s*技能)"
        mandatory = [item["name"].lower() for item in skill_bindings or [] if item["required"]]
        requested, excluded = mandatory.copy(), set()
        for phrase in re.split(r"[，。！？；;\n]", instructions):
            tokens = [n.rstrip(".").lower() for n in re.findall(identifier, phrase)]
            if re.search(r"(?:不(?:要|得|可|必|需要|应|许)?|无需|勿|避免)\s*(?:再)?(?:调用|使用|启用)|禁止|禁用|\b(?:avoid|never|not)\b", phrase, re.I):
                excluded.update(tokens)
                continue
            # Bare verbs such as “使用 CPU” are not declarations of missing skills.
            if re.search(r"调用|使用|启用|技能|\b(?:use|invoke|skills?)\b", phrase, re.I):
                requested.extend(k for k in tokens if k in avail)
            for before, after in re.findall(directive, phrase):
                requested.extend(n.rstrip(".").lower() for n in re.findall(identifier, before or after))
            # Treat $skill-name as an explicit request, not money, math or shell syntax.
            for match in re.finditer(r"(?<![a-zA-Z0-9_$\\])\$([a-zA-Z][a-zA-Z0-9._-]*)", phrase):
                raw = match[1].rstrip(".")
                if re.match(r"[:$\\/]|\s*=", phrase[match.end():]) or raw.upper() in os.environ:
                    continue
                if raw.lower() in avail or (raw.islower() and "_" not in raw and len(raw) > 1):
                    requested.append(raw.lower())
        required = []
        for key in dict.fromkeys(requested):
            if key in excluded:
                if key in mandatory:
                    raise ValueError(f"任务要求禁止使用必需技能「{key}」，请核对技能配置和任务说明。")
                continue
            if key in BLOCKED_SUBAGENT_SKILLS:
                raise ValueError(f"技能「{key}」禁止挂载到子代理。")
            if key not in avail:
                raise ValueError(f"本机未找到任务要求的技能「{key}」，请核对技能名称或安装目录。")
            required.append(avail[key])
        optional = [avail[s.lower()] for s in recommended if s.lower() in avail and s.lower() not in excluded]
        return list(dict.fromkeys(required + optional)), required

    # --- Start, Resume, Wait, Cancel, Delete ---

    def start_pipeline(self, data: dict, *, client_source: str = "internal") -> dict:
        if client_source == "ui":
            raise ValueError("科研流水线仅由主 Agent 发起。")
        if not isinstance(data, dict):
            raise ValueError("流水线启动参数无效。")
        if "stages" in data and (not isinstance(data["stages"], list) or not data["stages"]):
            raise ValueError("自定义流水线必须提供非空阶段列表。")
        if data.get("auto_continue"):
            raise ValueError("不支持 auto_continue，请在启动时使用 execution_mode 选择执行方式。")
        enabled_pool = [n for n in self.subagents.list_pool() if n["enabled"]]
        if not enabled_pool:
            raise ValueError("Subagent 调度池中尚无已启用的节点，请先勾选至少一个可用节点。")

        topic = str(data.get("topic") or data.get("prompt") or "").strip()
        if not topic:
            raise ValueError("请填写论文题目、研究目标或任务说明（topic）。")
        if len(topic) > 64 * 1024:
            raise ValueError("任务说明过长，请控制在 64 KB 以内。")

        ws_path = self._validate_workspace_path(data.get("workspace_dir"), required=True, label="论文外层工作目录")
        code_ws_path = self._validate_workspace_path(data.get("code_workspace_dir"), required=False, label="代码实验仓库目录")

        template_id = str(data.get("template_id") or "").strip() or None
        template_name = "自定义临时流水线"
        default_w_mode = "serial"
        tpl = {}
        legacy_method = data.get("workflow") == method_paper.ID or data.get("start_mode") == "existing"
        if isinstance(data.get("stages"), list) and data["stages"]:
            if template_id:
                tpl = self.get_template(template_id, legacy_method=legacy_method)
                template_name = tpl["name"]
                default_w_mode = tpl.get("default_writing_mode", "serial")
            raw_stages = data["stages"]
        else:
            tpl = self.get_template(template_id or method_paper.ID, legacy_method=legacy_method)
            template_id = tpl["id"]
            template_name = tpl["name"]
            default_w_mode = tpl.get("default_writing_mode", "serial")
            raw_stages = tpl["stages"]

        if tpl and "workflow" in data and data["workflow"] != tpl.get("workflow"):
            raise ValueError("运行模式与所选模板不一致。")
        definition = {**tpl, **data}
        mode = execution_mode(definition)
        stages_spec = normalize_pipeline_stages(raw_stages, default_w_mode, workflow=definition.get("workflow"),
                                                types=self.research.types())
        order = normalize_node_order(data.get("node_order", tpl.get("node_order", [])))
        template_order = tpl.get("node_order") or []
        if template_order:
            if not order or not set(order).issubset(template_order):
                raise ValueError("本次节点必须在模板允许的范围内。")
        if tpl and data.get("stages") and data.get("task_id"):
            raise ValueError("请使用保存的模板或单独提供临时阶段，不可覆盖模板步骤。")
        options = method_paper.options(definition, stages_spec)
        options.update(method_paper.launch_options(data, bool(options)))
        existing = options.get("start_mode") == "existing"
        defaults = _node_defaults(enabled_pool)
        for index, stage in enumerate(stages_spec):
            if existing and index in (1, 2) and not method_paper.can_experiment(options):
                continue
            for step in stage["steps"]:
                policy = self.research.policy(step["task_type"])
                # Preflight resolves a plan to concrete nodes. Do not mistake
                # those nodes for a user restriction at the next handoff.
                if (policy.get("route_plan_id") and not step.get("node_order")
                        and not step.get("node_choices") and not tpl.get("node_choices")):
                    step["inherit_plan_order"] = True
                research_tasks.route(step, order, policy, inherited=bool(tpl and data.get("task_id")),
                                     template_choices=tpl.get("node_choices"), defaults=defaults)
        required = stages_spec
        if existing:
            for stage, title in zip(stages_spec, method_paper.TAKEOVER_TITLES):
                stage["title"] = stage["steps"][0]["title"] = title
            if "experiments" not in options["takeover_scopes"]:
                required = stages_spec[:1] + stages_spec[3:]
                if method_paper.can_experiment(options):
                    # The assessment may choose experiments. Enforce routing boundaries now,
                    # but check availability only if those stages will actually run.
                    _validate_routes(stages_spec[1:3], order)
        _validate_routes(required, order, {n["node_id"]: n for n in enabled_pool})
        if options:
            method_paper.validate_command_nodes(required, order, enabled_pool)

        writing_mode = str(data.get("writing_mode") or default_w_mode or "serial").strip().lower()
        if writing_mode not in WRITING_MODES:
            raise ValueError(f"写作模式仅支持 {', '.join(WRITING_MODES)}。")
        # Only an explicit run-wide override replaces individual step modes.
        if "writing_mode" in data and data.get("writing_mode"):
            for st in stages_spec:
                for step in st["steps"]:
                    if step["module_id"] == "section_writer":
                        step["writing_mode"] = writing_mode

        manuscript_lang = str(data.get("language") or "en").strip().lower()
        if manuscript_lang not in ("en", "zh", "bilingual"):
            manuscript_lang = "en"
        filename = data.get("manuscript_filename")
        inferred_md = existing and str(filename).lower().endswith(".md")
        manuscript_format = str(data.get("manuscript_format") or ("markdown" if inferred_md else "latex")).strip().lower()
        if manuscript_format not in ("latex", "markdown"):
            if existing:
                raise ValueError("接手的主稿格式必须为 latex 或 markdown。")
            manuscript_format = "latex"
        ext = ".tex" if manuscript_format == "latex" else ".md"
        if existing:
            manuscript = paper_assets.existing_manuscript(ws_path, filename, ext)
            manuscript_file = manuscript.relative_to(ws_path).as_posix()
        else:
            manuscript_file = str(filename or f"paper_main{ext}").strip()
            manuscript_file = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", Path(manuscript_file).name) or f"paper_main{ext}"
            if not manuscript_file.endswith((".tex", ".md")):
                manuscript_file += ext
            if options and not manuscript_file.endswith(ext):
                raise ValueError("主稿文件名的扩展名必须与所选文稿格式一致。")

        try:
            page_limit = int(data["page_limit"]) if data.get("page_limit") not in (None, "", 0, "0") else None
            if page_limit is not None and not (1 <= page_limit <= 200):
                raise ValueError("目标页数需在 1 至 200 页之间。")
        except (TypeError, ValueError) as exc:
            if "目标页数" in str(exc):
                raise
            raise ValueError("目标页数必须是正整数。") from None

        try:
            step_timeout = max(30, min(3600, int(data.get("step_timeout_seconds") or 900)))
        except (TypeError, ValueError):
            step_timeout = 900

        sections = _normalize_sections(data.get("sections"))
        pipeline_id = uuid.uuid4().hex[:14]
        title = _clip(str(data.get("title") or "").strip() or f"{template_name} · {_clip(topic.splitlines()[0], 42)}", 140)
        pipeline_dir = ws_path / "working" / "pipelines" / safe_file_token(pipeline_id)
        if options.get("git_commit"):
            git = ResearchGit(ws_path, code_ws_path or ws_path, pipeline_dir)
            if existing and options["takeover_scopes"] not in (["figures"], ["auto"]):
                git.check_existing_source(manuscript)
        _write_pipeline_file(
            pipeline_dir / "00_request.json",
            json.dumps({"pipeline_id": pipeline_id, "title": title, "topic": topic, "created_at": utc_now()}, ensure_ascii=False, indent=2),
            boundary=ws_path,
        )

        config = {
            **options,
            "execution_mode": mode,
            "node_order": order,
            **({"node_choices": tpl["node_choices"]} if tpl.get("node_choices") else {}),
            "task_id": data.get("task_id"),
            "writing_mode": writing_mode,
            "language": manuscript_lang,
            "manuscript_format": manuscript_format,
            "manuscript_filename": manuscript_file,
            "venue": _clip(str(data.get("venue") or "").strip(), 80),
            "page_limit": page_limit,
            "figure_style": _clip(str(data.get("figure_style") or "").strip(), 120),
            "sections": sections,
            "step_timeout_seconds": step_timeout,
            "pipeline_dir": str(pipeline_dir),
            "banlist_script": None if options else str(data.get("banlist_script") or "").strip() or None,
            "layout_script": str(data.get("layout_script") or "").strip() or None,
            "steering_notes": [],
        }

        runtime_stages = []
        for st in stages_spec:
            runtime_stages.append({
                **st,
                "status": "pending",
                "started_at": None,
                "finished_at": None,
                "summary": "",
                "run_ids": [],
                "artifacts": [],
                "gate_notes": [],
            })

        artifacts = {
            "pipeline_dir": str(pipeline_dir),
            "manuscript_path": str(ws_path / manuscript_file),
            "stage_outputs": {},
            "last_code_node_id": None,
        }
        if options:
            artifacts["research"] = method_paper.initial_state()
        if existing:
            original, digest = paper_assets.preserve_original(manuscript, ws_path, pipeline_dir)
            artifacts["original_manuscript_path"] = original
            artifacts["research"].update(phase=runtime_stages[0]["title"], original_sha256=digest, paper_sha256=digest)
            if not method_paper.can_experiment(options):
                for stage in runtime_stages[1:3]:
                    stage.update(status="skipped", summary="本次接手范围不含实验。")
        now = utc_now()
        with self._connect() as db:
            db.execute(
                """INSERT INTO pipelines (
                    id, title, template_id, template_name, topic, workspace_dir, code_workspace_dir,
                    status, current_stage_idx, current_action, config_json, stages_json,
                    artifacts_json, child_run_ids_json, error_message, client_source, created_at, started_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    pipeline_id, title, template_id, template_name, topic,
                    str(ws_path), str(code_ws_path) if code_ws_path else None,
                    "running", 0, f"准备执行阶段 1/{len(runtime_stages)}：{runtime_stages[0]['title']}",
                    json.dumps(config, ensure_ascii=False),
                    json.dumps(runtime_stages, ensure_ascii=False),
                    json.dumps(artifacts, ensure_ascii=False),
                    "[]", None, client_source, now, now,
                ),
            )

        cancel_ev = threading.Event()
        done_ev = threading.Event()
        with self._lock:
            self._cancel_events[pipeline_id] = cancel_ev
            self._done_events[pipeline_id] = done_ev
            self._active_pipelines.add(pipeline_id)
            self._active_child_runs[pipeline_id] = set()

        pipe_obj = self.get_pipeline(pipeline_id)
        self.subagents._broadcast("pipeline_updated", pipe_obj)
        self.research.signal()
        worker = threading.Thread(
            target=self._run_pipeline_worker,
            args=(pipeline_id, 0, cancel_ev, done_ev),
            daemon=True,
            name=f"pipeline-{pipeline_id[:8]}",
        )
        worker.start()
        return pipe_obj

    def _validate_pending_stages(self, pipe, start_idx, *, reuse=()):
        """Recheck live policies and command permissions before a handoff or automatic transition."""
        config, stages = pipe["config"], pipe["stages"]
        enabled_pool = [n for n in self.subagents.list_pool() if n["enabled"]]
        order = config.get("node_order") or []
        defaults = _node_defaults(enabled_pool)
        pending = [stages[start_idx]] if config.get("start_mode") == "existing" else stages[start_idx:]
        if reuse:
            pending[0] = {**pending[0], "steps": [s for i, s in enumerate(pending[0]["steps"]) if i not in reuse]}
        for stage in pending:
            for step in stage["steps"]:
                if step.get("inherit_plan_order"):
                    step["node_order"] = []
                    step["node_models"] = {}
                elif pipe.get("template_id"):
                    step["node_models"] = {}
                research_tasks.route(step, order, self.research.policy(step.get("task_type")),
                                     template_choices=config.get("node_choices"), defaults=defaults)
        _validate_routes(pending, order, {n["node_id"]: n for n in enabled_pool})
        if config.get("workflow") == method_paper.ID:
            method_paper.options(config, stages)
            if not pipe["artifacts"]["research"].get("experiment_pending"):
                method_paper.validate_command_nodes([stages[start_idx]], order, enabled_pool)

    def resume_pipeline(
        self,
        pipeline_id: str,
        *,
        from_stage: int | None = None,
        retry_failed: bool = False,
        steering_note: str = "",
        writing_mode: str | None = None,
        client_source: str | None = None,
        handoff_id: str | None = None,
    ) -> dict:
        if client_source == "ui":
            raise ValueError("科研流水线仅由主 Agent 接续。")
        pid = str(pipeline_id or "").strip()
        with self._lock:
            if pid in self._active_pipelines:
                raise ValueError("该流水线正在运行中，请先等待或中止后再执行断点重跑。")
            previous_done = self._done_events.get(pid)
        pipe = self.get_pipeline(pid)
        stages = pipe["stages"]
        if not stages:
            raise ValueError("该流水线没有可执行的阶段。")

        config = dict(pipe["config"] or {})
        config["execution_mode"] = execution_mode(config, stored=True)
        is_method = config.get("workflow") == method_paper.ID
        if not isinstance(retry_failed, bool) or (retry_failed and (from_stage is not None or is_method)):
            raise ValueError("retry_failed 只能用于单独补跑并行阶段的缺失任务，不能与 from_stage 同用。")
        if is_method:
            if pipe["status"] not in ("awaiting_agent", "failed", "cancelled"):
                raise ValueError("方法论文仅可继续待派发或中断的任务。")
            state = pipe["artifacts"]["research"]
            if state.get("limit_reached"):
                raise ValueError("本次运行已达到轮数上限。请按需调整预算后另行启动。")
            if pipe["status"] == "awaiting_agent":
                if not handoff_id or handoff_id != state.get("handoff_id"):
                    raise ValueError("请使用最新的 handoff_id 继续派发，避免重复执行。")
            elif handoff_id:
                raise ValueError("当前没有待派发的交接任务。")
            start_idx = pipe["current_stage_idx"]
            if from_stage is not None and from_stage != start_idx:
                raise ValueError("方法论文只能从当前阶段继续，不能跳过实验或审稿。")
            state.pop("handoff_id", None)
        elif pipe["status"] == "awaiting_agent":
            if not handoff_id or handoff_id != pipe["artifacts"].get("handoff_id") or from_stage is not None:
                raise ValueError("请使用最新 handoff_id 接续当前阶段，不能跳过交接。")
            pipe["artifacts"].pop("handoff_id", None)
            start_idx = pipe["current_stage_idx"]
        elif handoff_id:
            raise ValueError("当前没有待派发的交接任务。")
        elif from_stage is None:
            if pipe["status"] == "waiting_confirm":
                start_idx = min(int(pipe["current_stage_idx"]), len(stages) - 1)
            else:
                # Default to first non-completed stage, or last stage if all completed
                first_incomplete = next(
                    (i for i, s in enumerate(stages) if s.get("status") not in ("completed", "completed_with_warnings")),
                    len(stages) - 1,
                )
                start_idx = first_incomplete
        else:
            try:
                start_idx = int(from_stage)
            except (TypeError, ValueError):
                raise ValueError("起始阶段编号（from_stage）必须是整数（从 0 开始）。") from None
            if not (0 <= start_idx < len(stages)):
                raise ValueError(f"起始阶段编号需在 0 至 {len(stages) - 1} 之间。")

        # A duplicate resume after a successful retry must not replay the last
        # parallel stage or a downstream write that has already finished.
        if (from_stage is None and pipe["status"] in ("completed", "completed_with_warnings")
                and any(stage.get("parallel") for stage in stages)):
            if not any(r["status"] == "failed" for r in stages[start_idx].get("step_results", [])):
                raise ValueError("流水线已结束，末阶段没有可补跑的失败任务。需要整段重跑时请指定 from_stage。")
            retry_failed = True
        if retry_failed:
            if pipe["status"] in research_tasks.HANDOFF:
                start_idx -= 1
            if (start_idx < 0 or pipe["status"] not in (*research_tasks.HANDOFF, "failed", "completed_with_warnings")
                    or not (stages[start_idx].get("child_batches")
                            or any(r["status"] == "failed" for r in stages[start_idx].get("step_results", [])))):
                raise ValueError("当前阶段没有可单独补跑的失败任务。")
            if config.get("task_id") and research_tasks.remaining(self.research.get(config["task_id"])) <= 0:
                raise ValueError("已到截止时间，不能补跑。")
        recover = from_stage is None and (pipe["status"] == "failed" or retry_failed)
        note = str(steering_note or "").strip()
        if note:
            notes = list(config.get("steering_notes") or [])
            notes.append({"at": utc_now(), "from_stage": start_idx, "note": _clip(note, 4000)})
            config["steering_notes"] = notes[-10:]
        if writing_mode:
            wm = str(writing_mode).strip().lower()
            if wm not in WRITING_MODES:
                raise ValueError(f"写作模式仅支持 {', '.join(WRITING_MODES)}。")
            config["writing_mode"] = wm
            for idx in range(start_idx, len(stages)):
                for step in stages[idx].get("steps", []):
                    if step.get("module_id") == "section_writer":
                        step["writing_mode"] = wm

        artifacts = dict(pipe.get("artifacts") or {})
        # A rerun must not feed its old review or experiment results into earlier stages.
        if not is_method:
            self._reset_linear_stages(stages, artifacts, start_idx, recover=recover)
        reuse = set()
        if recover and not is_method:
            stage = stages[start_idx]
            for key, batch in stage.get("child_batches", {}).items():
                if self._step_signature(pipe, start_idx, int(key), batch.get("anchor_path")) != batch["signature"]:
                    raise ValueError("分章或双盲审稿的输入已经改变，请核对后用 from_stage 明确重跑整个阶段。")
            for i, saved in enumerate(stage.get("step_results", [])):
                checkpoint = stage.get("saved_steps", {}).get(str(i))
                if not checkpoint:
                    continue
                if checkpoint["signature"] != self._step_signature(pipe, start_idx, i, saved.get("artifact_path")):
                    raise ValueError(f"「{stage['steps'][i]['title']}」的主稿、要求或结果已改变，"
                                     "请核对文件后用 from_stage 明确重跑整个阶段。")
                saved["reused"] = True
                reuse.add(i)
        self._validate_pending_stages(pipe, start_idx, reuse=reuse)

        cancel_ev = threading.Event()
        done_ev = threading.Event()
        with self._lock:
            # Another resume may have started or even finished during validation.
            if pid in self._active_pipelines or self._done_events.get(pid) is not previous_done:
                raise ValueError("该流水线已由另一请求继续执行，请刷新后查看。")
            self._cancel_events[pid] = cancel_ev
            self._done_events[pid] = done_ev
            self._active_pipelines.add(pid)
            self._active_child_runs[pid] = set()

        self._save_pipeline_state(
            pid,
            status="running",
            current_stage_idx=start_idx,
            current_action=f"从阶段 {start_idx + 1}/{len(stages)} 继续执行：{stages[start_idx]['title']}",
            config_json=config,
            artifacts_json=artifacts,
            stages_json=stages,
            error_message=None,
            finished_at=None,
            **({"client_source": client_source} if client_source else {}),
        )
        worker = threading.Thread(
            target=self._run_pipeline_worker,
            args=(pid, start_idx, cancel_ev, done_ev),
            daemon=True,
            name=f"pipeline-{pid[:8]}",
        )
        worker.start()
        return self.get_pipeline(pid)

    @staticmethod
    def _reset_linear_stages(stages, artifacts, start_idx, *, recover=False):
        if start_idx and "outputs_after" in stages[start_idx - 1]:
            artifacts["stage_outputs"] = dict(stages[start_idx - 1]["outputs_after"])
            artifacts["last_code_node_id"] = stages[start_idx - 1].get("code_node_after")
        else:
            earlier = {step["module_id"] for st in stages[:start_idx] for step in st["steps"]}
            artifacts["stage_outputs"] = {k: v for k, v in artifacts.get("stage_outputs", {}).items() if k in earlier}
            if "code_experiment" not in earlier:
                artifacts["last_code_node_id"] = None
        if any(step["module_id"] == "typeset_archive" for st in stages[start_idx:] for step in st["steps"]):
            artifacts.pop("versioned_manuscript_path", None)
        for idx in range(start_idx, len(stages)):
            if not recover or idx != start_idx:
                stages[idx].pop("step_results", None)
                stages[idx].pop("saved_steps", None)
                stages[idx].pop("child_batches", None)
            if stages[idx].get("started_at"):
                stages[idx]["attempt"] = stages[idx].get("attempt", 1) + 1
            stages[idx].pop("outputs_after", None)
            stages[idx].pop("code_node_after", None)
            stages[idx]["run_ids"] = []
            stages[idx]["artifacts"] = []
            stages[idx]["status"] = "pending"
            stages[idx]["started_at"] = None
            stages[idx]["finished_at"] = None
            stages[idx]["summary"] = ""
            stages[idx]["gate_notes"] = []

    def worker_active(self, pipeline_id: str) -> bool:
        with self._lock:
            return pipeline_id in self._active_pipelines

    def wait_pipeline(self, pipeline_id: str, *, timeout_seconds: int = 1800) -> dict:
        pid = str(pipeline_id or "").strip()
        with self._lock:
            ev = self._done_events.get(pid)
        if ev is not None:
            ev.wait(timeout=max(1, min(3600, int(timeout_seconds))))
        return self.get_pipeline(pid)

    def cancel_pipeline(self, pipeline_id: str) -> dict:
        pid = str(pipeline_id or "").strip()
        with self._lock:
            pipe = self.get_pipeline(pid)
            ev = self._cancel_events.get(pid)
            child_ids = list(self._active_child_runs.get(pid, ()))
            if ev is not None:
                ev.set()
            if pipe["status"] in research_tasks.HANDOFF or (ev is None and pipe["status"] in research_tasks.BUSY):
                self._save_pipeline_state(pid, status="cancelled", current_action="已中止", finished_at=utc_now())
            elif ev is not None and pipe["status"] in research_tasks.BUSY:
                self._save_pipeline_state(pid, only_busy=True, status="cancelling", current_action="正在中止当前阶段与子代理任务…")
        for rid in child_ids:
            try:
                self.subagents.cancel(rid)
            except Exception:
                pass
        return self.get_pipeline(pid)

    def delete_pipeline(self, pipeline_id: str) -> dict:
        pid = str(pipeline_id or "").strip()
        with self._lock:
            if pid in self._active_pipelines:
                raise ValueError("流水线正在运行中，请先中止后再删除。")
        pipe = self.get_pipeline(pid)
        if pipe["status"] in (*research_tasks.BUSY, *research_tasks.HANDOFF):
            raise ValueError("请先结束正在执行或等待交接的流水线。")
        if pipe["config"].get("task_id") and self.research.get(pipe["config"]["task_id"])["status"] not in research_tasks.TERMINAL:
            raise ValueError("科研任务尚未结束，保留本轮记录供主 Agent 接续。")
        with self._connect() as db:
            db.execute("DELETE FROM pipelines WHERE id=?", (pid,))
        with self._lock:
            self._done_events.pop(pid, None)
            self._cancel_events.pop(pid, None)
            self._active_child_runs.pop(pid, None)
        self.subagents._broadcast("pipeline_deleted", {"pipeline_id": pid})
        return {"deleted": True, "pipeline_id": pid, "message": f"已删除流水线记录「{pipe['title']}」。"}

    def clear_finished_pipelines(self) -> dict:
        with self._lock:
            active_ids = set(self._active_pipelines)
        with self._connect() as db:
            rows = db.execute(
                "SELECT id, json_extract(config_json, '$.task_id') FROM pipelines WHERE status IN ('completed', 'completed_with_warnings', 'failed', 'cancelled')"
            ).fetchall()
            to_del = [r[0] for r in rows if r[0] not in active_ids and
                      (not r[1] or self.research.get(r[1])["status"] in research_tasks.TERMINAL)]
            if to_del:
                placeholders = ",".join("?" for _ in to_del)
                db.execute(f"DELETE FROM pipelines WHERE id IN ({placeholders})", to_del)
        for pid in to_del:
            self.subagents._broadcast("pipeline_deleted", {"pipeline_id": pid})
        return {"cleared": len(to_del), "message": f"已清理 {len(to_del)} 条已结束的流水线记录。"}

    def close(self):
        with self._lock:
            self._closing = True
            evs = list(self._cancel_events.values())
            dones = list(self._done_events.values())
        for ev in evs:
            ev.set()
        self.research.signal()
        deadline = time.monotonic() + 10
        for d in dones:
            d.wait(max(0.0, deadline - time.monotonic()))

    # --- Execution Engine ---

    def _register_child_run(self, pipeline_id: str, run_id: str):
        with self._lock:
            self._active_child_runs.setdefault(pipeline_id, set()).add(run_id)
            self._child_progress.setdefault(run_id, None)
            # Parallel workers share one persisted list. Keep the entire update atomic.
            pipe = self.get_pipeline(pipeline_id)
            all_ids = list(pipe.get("child_run_ids") or [])
            if run_id not in all_ids:
                all_ids.append(run_id)
                self._save_pipeline_state(pipeline_id, child_run_ids_json=all_ids)

    def _unregister_child_run(self, pipeline_id: str, run_id: str):
        with self._lock:
            self._child_progress.pop(run_id, None)
            if pipeline_id in self._active_child_runs:
                self._active_child_runs[pipeline_id].discard(run_id)

    def note_child_progress(self, run_id: str):
        """Successful tool results can extend an active wait. Retries do not count."""
        with self._lock:
            if run_id in self._child_progress:
                self._child_progress[run_id] = time.monotonic()

    def _spawn_and_wait_one(self, pipeline_id, cancel_ev, *, task_type="custom", custom_instructions="",
                            skill_bindings=None, parallel_index=0, **options):
        with self.research.slot(task_type, cancel_ev) as policy:
            pipe = self.get_pipeline(pipeline_id)
            task_id = pipe["config"].get("task_id")
            if pipe.get("template_id"):
                # Drop legacy single-model pins. Explicit node/model pairs are checked below.
                options["node_models"] = {}
            else:
                custom_instructions = policy.get("instructions") or custom_instructions
            if parallel_index:
                # An inherited plan may have changed while this child waited for a slot.
                order = options.get("node_order") or policy.get("node_order")
                options["node_order"] = self._parallel_order(order, parallel_index)
            if policy or options.get("node_choices"):
                # Recheck the policy on later stages and queued children, including repairs.
                defaults = _node_defaults(self.subagents.list_pool()) if options.get("node_choices") else None
                research_tasks.route(options, [], policy, defaults=defaults)
                if policy.get("node_order") and not options.get("node_choices"):
                    options["node_choices"] = research_tasks.dispatch_choices(policy, options)
                options["effort"] = policy.get("effort") or None
            purpose = self.research.purpose(task_type)
            if purpose:
                options["prompt"] += "\n\n【任务用途】\n" + purpose
            if custom_instructions:
                options["prompt"] += "\n\n【本环节补充要求】\n" + custom_instructions
            if task_id:
                task = self.research.get(task_id)
                if task["status"] == "cancelled":
                    raise PipelineCancelled()
                if task["status"] != "lead":
                    raise ValueError("科研任务已暂停或结束，不能继续派工。")
                project = self.research.data["projects"][task["project_id"]]
                notes = [self.research.data["preferences"], project.get("conventions"), project.get("experiment_protocol"),
                         task.get("resources"), task.get("focus")]
                options["prompt"] += "\n\n你是本次科研子任务的执行者。仅完成指定范围，不再派发任务，不操作 Git。\n" + "\n".join(filter(None, notes))
            recommended = self.research.skills(task_type) + (options.get("skills") or [])
            # Inherited steps follow policy changes even while queued. Keep explicit overrides on the step.
            bindings = normalize_skill_bindings(policy.get("skill_bindings") if skill_bindings is None else skill_bindings)
            options["skills"], options["required_skills"] = self._pipeline_skills(
                recommended, purpose + "\n" + custom_instructions, bindings)
            if bindings:
                selected = {b["name"].lower(): b for b in bindings}
                active = [{**selected[name.lower()], "name": name, "required": name in options["required_skills"]}
                          for name in options["skills"] if name.lower() in selected]
                if active:
                    options["skill_bindings"] = active
            return self._run_child(pipeline_id, cancel_ev, task_id=task_id, **options)

    def _run_child(
        self,
        pipeline_id: str,
        cancel_ev: threading.Event,
        *,
        title: str,
        role: str,
        task_id: str | None = None,
        effort: str | None = None,
        prompt: str,
        task_category: str,
        permission_mode: str,
        workspace_dir: str,
        preferred_protocol: str = "any",
        node_order: list[str] | None = None,
        node_models: dict[str, str] | None = None,
        node_choices: list[dict] | None = None,
        requires_commands: bool = False,
        prefer_exclude_nodes: list[str] | None = None,
        exclude_domains: list[str] | None = None,
        skills: list[str] | None = None,
        required_skills: list[str] | None = None,
        skill_bindings: list[dict] | None = None,
        timeout_seconds: int = 900,
        parent_id: str | None = None,
        client_source: str = "ui",
    ) -> dict:
        if cancel_ev.is_set() or self._closing:
            raise PipelineCancelled()
        spawn = partial(
            self.subagents.spawn, title=title, prompt=prompt, role=role, effort=effort, pipeline_id=pipeline_id,
            node_order=node_order, node_models=node_models, node_choices=node_choices, preferred_protocol=preferred_protocol,
            prefer_exclude_nodes=prefer_exclude_nodes, task_category=task_category,
            exclude_domains=exclude_domains, permission_mode=permission_mode,
            workspace_dir=workspace_dir, parent_id=parent_id, client_source=client_source,
            timeout_seconds=timeout_seconds, output_isolation=False, requires_commands=requires_commands,
        )
        try:
            run = spawn(skills=skills, required_skills=required_skills,
                        **({"skill_bindings": skill_bindings} if skill_bindings else {}))
        except ValueError as exc:
            if required_skills or not skills or "Skill" not in str(exc):
                raise
            run = spawn(skills=[])
        rid = run["id"]
        self._register_child_run(pipeline_id, rid)
        try:
            started = time.monotonic()
            deadline = started + timeout_seconds + 60
            # Match the CLI's existing hard cap. The original wait also covers
            # queueing and cleanup. Only work in progress gets additional time.
            hard_limit = started + (timeout_seconds if timeout_seconds < 60 else min(timeout_seconds * 3, 3600))
            while True:
                if cancel_ev.is_set() or self._closing:
                    self.subagents.cancel(rid)
                    raise PipelineCancelled()
                now = time.monotonic()
                left = deadline - now
                if left <= 0:
                    with self._lock:
                        progress = self._child_progress.get(rid)
                    if progress is None:
                        break
                    left = min(hard_limit, progress + timeout_seconds) - now
                    if task_id:
                        left = min(left, research_tasks.remaining(self.research.get(task_id)))
                    if left <= 0:
                        break
                res = self.subagents.wait([rid], timeout_seconds=min(5, max(1, int(left))))[0]
                if res["status"] in ("completed", "failed", "cancelled"):
                    if res["status"] == "cancelled":
                        raise PipelineCancelled()
                    if res["status"] == "failed":
                        raise ChildFailure(f"子任务「{title}」在节点 {res.get('provider_name')} 执行失败："
                                           f"{res.get('error_message') or '未知错误'}", rid)
                    return self.subagents.get_run(rid, include_steps=False)
            final = self.subagents.cancel(rid)
            if final["status"] == "completed":
                return final
            raise ChildFailure(f"子任务「{title}」等待超时。", rid)
        finally:
            self._unregister_child_run(pipeline_id, rid)

    def _parallel_order(self, order: list[str] | None, index: int) -> list[str]:
        # A missing first choice must not send both reviewers to the same second choice.
        # Rotate without dropping any IDs so retries preserve the configured boundary.
        if not order or not index or len(order) == 1:
            return order or []
        available = {n["node_id"] for n in self.subagents.list_pool()
                     if n["enabled"] and n.get("healthy", True) and not n.get("reserve_blocked")}
        offsets = [i for i, nid in enumerate(order) if nid in available]
        offset = offsets[index % len(offsets)] if offsets else 0
        return order[offset:] + order[:offset]

    def _spawn_and_wait_parallel(
        self,
        pipeline_id: str,
        cancel_ev: threading.Event,
        specs: list[dict],
        *,
        task_type: str = "custom",
        custom_instructions: str = "",
        skill_bindings: list[dict] | None = None,
        node_order: list[str] | None = None,
        node_models: dict[str, str] | None = None,
        node_choices: list[dict] | None = None,
        timeout_seconds: int = 900,
        checkpoint: dict | None = None,
        max_workers: int = 4,
    ) -> list[dict]:
        if not specs:
            return []
        dispatch = partial(self._spawn_and_wait_one, pipeline_id, cancel_ev, timeout_seconds=timeout_seconds,
                           task_type=task_type, custom_instructions=custom_instructions, skill_bindings=skill_bindings,
                           node_models=node_models,
                           **({"node_choices": node_choices} if node_choices else {}))
        checkpoint = checkpoint or {}
        results: list[dict | None] = [None] * len(specs)
        for index, rid in checkpoint.get("completed", {}).items():
            run = self.subagents.get_run(rid, include_steps=False)
            if run["status"] != "completed" or not run.get("result_text"):
                raise ValueError("已完成的子任务记录缺失，请核对后用 from_stage 重跑。")
            results[int(index)] = run
        errors: list[Exception] = []
        with ThreadPoolExecutor(max_workers=min(max_workers, len(specs)), thread_name_prefix="pipe-par") as pool:
            fut_map = {
                pool.submit(dispatch, node_order=node_order, parallel_index=idx, **sp): idx
                for idx, sp in enumerate(specs) if results[idx] is None
            }
            for fut in as_completed(fut_map):
                idx = fut_map[fut]
                try:
                    run = fut.result()
                    if not (run.get("result_text") or "").strip():
                        raise ChildFailure(f"「{specs[idx]['title']}」未返回任务结果。", run["id"])
                    results[idx] = run
                except Exception as exc:
                    errors.append(exc)
        if cancel_ev.is_set() or self._closing or any(isinstance(e, PipelineCancelled) for e in errors):
            raise PipelineCancelled()
        if errors:
            raise BatchFailure(errors, results, checkpoint)
        return [r for r in results if r is not None]

    # --- Local Deterministic Quality Gates ---

    def _find_banlist_script(self, config: dict) -> Path | None:
        custom = config.get("banlist_script")
        if custom and Path(custom).is_file():
            return Path(custom)
        candidates = []
        if self.subagents.codex_home:
            candidates.append(self.subagents.codex_home / "skills" / "paper-workflow" / "01-writing" / "scripts" / "terminology_banlist.py")
            candidates.append(self.subagents.codex_home / "skills" / "group-paper-style" / "scripts" / "terminology_banlist.py")
        candidates.append(Path.home() / ".codex" / "skills" / "paper-workflow" / "01-writing" / "scripts" / "terminology_banlist.py")
        candidates.append(Path.home() / ".codex" / "skills" / "group-paper-style" / "scripts" / "terminology_banlist.py")
        return next((p for p in candidates if p.is_file()), None)

    def _run_banlist_gate(self, target_file: Path, config: dict) -> dict:
        script = self._find_banlist_script(config)
        py_cmd = _find_python_interpreter()
        if not script or not py_cmd or not target_file.is_file():
            return {"ran": False, "passed": True, "findings_text": ""}
        lang_flag = "zh" if config.get("language") == "zh" else ("en" if config.get("language") == "en" else "both")
        try:
            proc = subprocess.run(
                [*py_cmd, str(script), "scan", "--lang", lang_flag, "--json", str(target_file)],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=30,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
        except (OSError, subprocess.SubprocessError):
            return {"ran": False, "passed": True, "findings_text": ""}
        raw_out = (proc.stdout or "").strip()
        try:
            parsed = json.loads(raw_out)
            if isinstance(parsed, dict):
                counts = parsed.get("counts")
                if isinstance(counts, dict) and "strict" in counts:
                    passed = (proc.returncode == parsed.get("exit_code") == 0
                              and counts["strict"] == counts.get("incomplete") == 0
                              and type(counts.get("scanned")) is int and counts["scanned"] > 0)
                    return {"ran": True, "passed": passed, "findings_text": _clip(raw_out, 3000)}
                hits = parsed.get("findings") or parsed.get("matches") or parsed.get("violations") or []
                total = parsed.get("total_hits", parsed.get("count", len(hits) if isinstance(hits, list) else 0))
                passed = bool(total == 0 and proc.returncode == 0)
                return {"ran": True, "passed": passed, "findings_text": _clip(raw_out, 3000)}
            if isinstance(parsed, list):
                return {"ran": True, "passed": len(parsed) == 0 and proc.returncode == 0, "findings_text": _clip(raw_out, 3000)}
        except ValueError:
            pass
        has_hit = proc.returncode != 0 or ("hit" in raw_out.lower() and "0 hit" not in raw_out.lower())
        return {"ran": True, "passed": not has_hit, "findings_text": _clip(raw_out or proc.stderr, 3000)}

    def _find_layout_script(self, config: dict) -> Path | None:
        custom = config.get("layout_script")
        if custom:
            return Path(custom) if Path(custom).is_file() else None
        candidates = []
        if self.subagents.codex_home:
            candidates.append(self.subagents.codex_home / "skills" / "paper-workflow" / "04-typesetting" / "scripts" / "check_pdf_layout.py")
        candidates.append(Path.home() / ".codex" / "skills" / "paper-workflow" / "04-typesetting" / "scripts" / "check_pdf_layout.py")
        return next((p for p in candidates if p.is_file()), None)

    def _run_layout_gate(self, workspace_dir: Path, manuscript_path: Path, config: dict) -> dict:
        pdf_path = manuscript_path.with_suffix(".pdf")

        def unverified(reason: str) -> dict:
            return {"ran": False, "passed": False, "pdf_path": str(pdf_path), "findings_text": reason}

        try:
            if not manuscript_path.is_relative_to(workspace_dir) or not manuscript_path.is_file():
                return unverified(f"未找到工作区内的主稿 {manuscript_path.name}")
            _reject_linked_ancestors(manuscript_path, stop=workspace_dir)
            _reject_linked_ancestors(pdf_path, stop=workspace_dir)
            if not pdf_path.is_file():
                return unverified(f"未找到主稿对应的 {pdf_path.name}")
            if pdf_path.stat().st_mtime_ns < manuscript_path.stat().st_mtime_ns:
                return unverified(f"{pdf_path.name} 早于主稿，请重新编译")
        except (OSError, ValueError):
            return unverified("无法确认主稿及同名 PDF 的文件路径和修改时间")
        script = self._find_layout_script(config)
        py_cmd = _find_python_interpreter()
        if not script or not py_cmd:
            return unverified("未找到版面检查脚本或 Python 解释器")
        cmd = [*py_cmd, str(script), str(pdf_path), "--json"]
        if not config.get("layout_script"):
            cmd.append("--strict")
        if config.get("page_limit"):
            cmd.extend(["--expected-pages", str(config["page_limit"])])
        try:
            proc = subprocess.run(
                cmd,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                env={**os.environ, "PYTHONIOENCODING": "utf-8"},
                timeout=45,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
        except (OSError, subprocess.SubprocessError):
            return unverified("版面检查脚本运行失败或超时")
        if proc.returncode not in (0, 1):
            return unverified(f"版面检查脚本异常退出（退出码 {proc.returncode}）")
        try:
            parsed = json.loads(proc.stdout or "")
            if not isinstance(parsed, dict):
                raise ValueError
            if "pdf" in parsed and (not isinstance(parsed["pdf"], str) or Path(parsed["pdf"]) != pdf_path):
                return unverified("版面检查报告所指的 PDF 与主稿不符")
            # The installed checker reports the page quota and counts, not a pass flag.
            checks = [parsed[key] for key in ("passed", "ok") if key in parsed]
            if "page_quota_ok" in parsed:
                quota = parsed["page_quota_ok"]
                short = parsed.get("short_last_line_count")
                dashes = parsed.get("em_dash_count", 0)
                if not isinstance(quota, bool) or any(type(n) is not int or n < 0 for n in (short, dashes)):
                    raise ValueError
                checks.append(quota and short == 0 and dashes == 0)
            if not checks or not all(isinstance(check, bool) for check in checks):
                raise ValueError
            passed = all(checks)
            if "total_pages" in parsed:
                pages = parsed["total_pages"]
                if type(pages) is not int or pages < 1:
                    raise ValueError
                if config.get("page_limit") and pages != config["page_limit"]:
                    passed = False
        except ValueError:
            return unverified("版面检查脚本未返回有效的 JSON 检查结论")
        if passed and proc.returncode != 0:
            return unverified("版面检查报告与脚本退出状态不一致")
        return {"ran": True, "passed": passed, "pdf_path": str(pdf_path), "findings_text": _clip(proc.stdout, 3000)}

    def _archive_manuscript_version(self, workspace_dir: Path, manuscript_path: Path) -> str | None:
        """Archive older dated versions into working/manuscript_backups/ and copy/tag today's vN snapshot."""
        if not manuscript_path.is_file() or manuscript_path.is_symlink():
            return None
        today_str = datetime.now(BEIJING_TZ).strftime("%Y%m%d")
        stem = re.sub(r"_(?:20\d{6}_)?v\d+$", "", manuscript_path.stem)
        ext = manuscript_path.suffix
        backup_dir = workspace_dir / "working" / "manuscript_backups"
        _reject_linked_ancestors(backup_dir, stop=workspace_dir)
        backup_dir.mkdir(parents=True, exist_ok=True)

        version_re = re.compile(rf"^{re.escape(stem)}_(\d{{8}})_v(\d+){re.escape(ext)}$")
        max_today_v = 0
        for existing in [*backup_dir.iterdir(), *workspace_dir.iterdir()]:
            if not existing.is_file() or existing.is_symlink():
                continue
            m = version_re.match(existing.name)
            if not m:
                continue
            d_part, v_part = m.group(1), int(m.group(2))
            if d_part == today_str:
                max_today_v = max(max_today_v, v_part)
            if existing.parent == backup_dir or existing.samefile(manuscript_path):
                continue
            dest = backup_dir / existing.name
            # Keep a draft and its PDF together without replacing either older backup.
            while os.path.lexists(dest) or os.path.lexists(dest.with_suffix(".pdf")):
                dest = backup_dir / f"{existing.stem}_{uuid.uuid4().hex[:8]}{existing.suffix}"
            shutil.move(str(existing), str(dest))
            pdf_sibling = existing.with_suffix(".pdf")
            if pdf_sibling.is_file() and not pdf_sibling.is_symlink():
                shutil.move(str(pdf_sibling), str(dest.with_suffix(".pdf")))

        next_v = max_today_v + 1
        versioned_path = workspace_dir / f"{stem}_{today_str}_v{next_v}{ext}"
        while os.path.lexists(versioned_path) or os.path.lexists(versioned_path.with_suffix(".pdf")):
            next_v += 1
            versioned_path = workspace_dir / f"{stem}_{today_str}_v{next_v}{ext}"
        _reject_linked_ancestors(versioned_path, stop=workspace_dir)
        atomic_write(versioned_path, manuscript_path.read_bytes())
        return str(versioned_path)

    # --- Context & Module Execution ---

    def _build_shared_context(self, pipe: dict, artifacts: dict, *, previous=None, max_each: int = 8000) -> str:
        cfg = pipe["config"]
        manuscript = cfg.get("manuscript_filename")
        manuscript_format = cfg.get("manuscript_format", "latex")
        if cfg.get("task_id") and not cfg.get("workflow"):
            project = self.research.get(cfg["task_id"]).get("project", {})
            if project.get("manuscript_filename"):
                manuscript = project["manuscript_filename"]
                manuscript_format = "markdown" if manuscript.lower().endswith(".md") else "latex"
        parts = [
            f"【全局研究主题与目标】\n{pipe['topic']}",
            f"【工作区配置】\n- 论文外层目录：{pipe['workspace_dir']}\n"
            + (f"- 内层代码仓库：{pipe['code_workspace_dir']}\n" if pipe.get("code_workspace_dir") else "")
            + f"- 目标语种：{cfg.get('language', 'en')} · 格式：{manuscript_format} · 主稿文件名：{manuscript}"
            + (f" · 目标会议/期刊：{cfg['venue']}" if cfg.get("venue") else "")
            + (f" · 页数上限：{cfg['page_limit']} 页" if cfg.get("page_limit") else ""),
        ]
        notes = cfg.get("steering_notes") or []
        if notes:
            latest_notes = "\n".join(f"- [{n.get('at', '')}] {n.get('note', '')}" for n in notes[-3:])
            parts.append(f"【用户最新指导修正意见（最高优先级）】\n{latest_notes}")
        warnings = []
        for stage in pipeline_warning_summary(pipe):
            label = f"第 {stage['stage_index'] + 1} 阶段"
            if stage["missing"]:
                warnings.append(f"{label}未完成：" + "、".join(stage["missing"]))
            if stage["warnings"]:
                warnings.append(f"{label}复核提示：" + "；".join(stage["warnings"]))
        if warnings:
            parts.append("【前序阶段缺项与复核提示】仅依据实际交付的结果工作，不能把缺项视为通过。\n"
                         + "\n".join(warnings))
        stage_outs = artifacts.get("stage_outputs") or {}
        custom_paths = [path for key, path in stage_outs.items() if key.startswith("custom_task") and path]
        if custom_paths:
            parts.append("【前序自定义步骤的结果文件，按需核对】\n" + "\n".join(custom_paths))
            # Code and paper tasks can have separate workspaces. Include the last
            # completed stage's results, with one shared budget for parallel tasks.
            paths = [p for p in (previous or {}).get("artifacts", []) if p in custom_paths]
            for path in paths:
                _reject_linked_ancestors(Path(path), stop=Path(pipe["workspace_dir"]))
                content = _read_text_safe(path, max_chars=max_each // len(paths))
                if content:
                    parts.append(f"【上一阶段的结果，供核对（文件：{path}）】\n{content}")
        for mod_key, label in (
            ("lit_survey", "前期文献调研摘要（M1）"),
            ("blueprint_spec", "全文统一蓝图与数学符号表（M2，必须严格遵守其中的符号与术语约定）"),
            ("code_experiment", "真实代码实验与指标记录（M3，严禁编造此外的实验数字）"),
            ("data_audit", "代码与实验真值审计结论（M4）"),
            ("cross_review", "跨模型双盲审稿问题清单（M7）"),
        ):
            path = stage_outs.get(mod_key)
            content = _read_text_safe(path, max_chars=max_each)
            if content:
                parts.append(f"【{label}（文件：{path}）】\n{content}")
        return "\n\n".join(parts)

    def _execute_step(
        self,
        pipe: dict,
        stage_idx: int,
        step_index: int,
        artifacts: dict,
        cancel_ev: threading.Event,
        parent_anchor_id: str | None,
    ) -> dict:
        pid = pipe["id"]
        cfg = pipe["config"]
        stage = pipe["stages"][stage_idx]
        step = stage["steps"][step_index]
        order = step.get("node_order") or cfg.get("node_order") or []
        choices = step.get("node_choices")
        # A type policy already supplies its own candidates. For an unrestricted
        # template step, use each enabled node's full model list, including retries.
        if (pipe.get("template_id") and step["module_id"] == "custom_task"
                and not step.get("node_order") and not choices):
            choices = research_tasks.pool_choices(self.subagents.list_pool(), order)
            if not choices:
                raise ValueError(f"「{step['title']}」当前范围内没有可用模型。")
            order, _ = research_tasks.choice_route(choices)
        if stage.get("parallel") and not step.get("node_order"):
            inherited_before = sum(not s.get("node_order") for s in stage["steps"][:step_index])
            order = self._parallel_order(order, inherited_before)
        # The slot may wait while the plan changes. Resolve it again there,
        # keeping only the run-wide restriction and any explicit selections.
        if step.get("inherit_plan_order"):
            order = cfg.get("node_order") or []
        routing = {"node_order": order, "node_models": {} if step.get("inherit_plan_order") else step.get("node_models"),
                   "custom_instructions": step.get("custom_instructions", ""),
                   "skill_bindings": step.get("skill_bindings"),
                   "task_type": step.get("task_type", research_tasks.MODULE_TYPES[step["module_id"]])}
        if choices:
            routing["node_choices"] = choices
        dispatch = partial(self._spawn_and_wait_one, pid, cancel_ev, **routing)
        batch = {"position": step_index, **stage.get("child_batches", {}).get(str(step_index), {})}
        dispatch_parallel = partial(self._spawn_and_wait_parallel, pid, cancel_ev, **routing, checkpoint=batch)
        ws_dir = Path(pipe["workspace_dir"])
        code_ws_dir = Path(pipe["code_workspace_dir"]) if pipe.get("code_workspace_dir") else ws_dir
        pipeline_dir = Path(cfg["pipeline_dir"])
        mod_id = step["module_id"]
        meta = ATOMIC_MODULES[mod_id]
        # Preserve the first run's paths for existing consumers. Repeated modules and
        # reruns need fresh directories so files cannot mask the new agent's response.
        repeated = any(s["module_id"] == mod_id for st in pipe["stages"][:stage_idx] for s in st["steps"])
        repeated = repeated or any(s["module_id"] == mod_id for s in stage["steps"][:step_index])
        if repeated or stage.get("attempt", 1) > 1:
            pipeline_dir /= f"stage_{stage_idx + 1}_step_{step_index + 1}_run_{stage.get('attempt', 1)}"
            _reject_linked_ancestors(pipeline_dir, stop=ws_dir)
            pipeline_dir.mkdir(parents=True, exist_ok=True)
        timeout_sec = int(cfg.get("step_timeout_seconds") or 900)
        client_source = pipe.get("client_source") or "ui"
        previous = pipe["stages"][stage_idx - 1] if stage_idx else None
        shared_ctx = self._build_shared_context(pipe, artifacts, previous=previous)
        artifact_path = pipeline_dir / meta["artifact_file"]
        step_runs: list[str] = []
        gate_notes: list[str] = []
        warnings = False

        # --- M5: Section Writer (Serial / Parallel / Single-Pass + Terminology Banlist Gate) ---
        if mod_id == "section_writer":
            w_mode = step.get("writing_mode") or cfg.get("writing_mode") or "serial"
            sections = _normalize_sections(cfg.get("sections"))
            manuscript_path = Path(artifacts.get("manuscript_path") or (ws_dir / cfg["manuscript_filename"]))
            ext = manuscript_path.suffix or ".tex"
            sections_dir = pipeline_dir / "sections"
            existing_draft = _read_text_safe(manuscript_path, max_chars=18000)

            if w_mode == "single_pass":
                self._save_pipeline_state(pid, current_action=f"M5 整稿连贯撰写中 · {manuscript_path.name}")
                prompt = (
                    f"你是论文主笔撰稿专家（M5 · 单次连贯撰稿模式）。请严格遵循全局蓝图、数学符号表与真实实验数据，完成论文文稿的撰写或改写，直接将完整稿件写入 `{manuscript_path}`，并在回复中概述各节完成情况。\n\n"
                    f"硬性写作红线：\n"
                    f"1. 严禁编造任何实验数值、文献引用或未证明结论；\n"
                    f"2. 保持句间、段间与章节间严密逻辑过渡，优先采用直接肯定陈述，避免“不是…而是…”句式、破折号滥用和生造缩写标签；\n"
                    f"3. 若已有前序草稿或双盲审稿意见，请逐条落实修改。\n\n"
                    + (f"【当前已有文稿内容（供改写参考）】\n{existing_draft}\n\n" if existing_draft else "")
                    + shared_ctx
                )
                r = dispatch(
                    title=f"[M5] 连贯主笔撰稿 · {manuscript_path.name}",
                    role="Writer",
                    prompt=prompt,
                    task_category="writing",
                    permission_mode=step["permission_mode"],
                    workspace_dir=str(ws_dir),
                    preferred_protocol=step["preferred_protocol"],
                    exclude_domains=meta["auto_exclude_domains"],
                    skills=meta["recommended_skills"],
                    timeout_seconds=timeout_sec,
                    parent_id=parent_anchor_id,
                    client_source=client_source,
                )
                step_runs.append(r["id"])
                if not manuscript_path.is_file() and r.get("result_text"):
                    _write_pipeline_file(manuscript_path, r["result_text"], boundary=ws_dir)
                draft_text = _read_text_safe(manuscript_path, max_chars=200000) or r.get("result_text", "")
                _write_pipeline_file(artifact_path, draft_text, boundary=ws_dir)

            elif w_mode == "serial":
                # Serial chapter-by-chapter drafting: works with even a SINGLE writing node!
                written_map: dict[str, str] = {}
                rolling_digest: list[str] = []
                for s_idx, sec in enumerate(sections):
                    sec_file = sections_dir / f"{s_idx + 1:02d}_{sec['key']}{ext}"
                    self._save_pipeline_state(
                        pid,
                        current_action=f"M5 串行撰稿 ({s_idx + 1}/{len(sections)})：{sec['label']}",
                    )
                    prior_context = "\n\n".join(rolling_digest[-3:]) if rolling_digest else "（当前为第一顺位核心骨架章节，请确立并锁定符号与术语基准）"
                    sec_prompt = (
                        f"你是论文主笔撰稿专家（M5 · 串行逐章精写模式 · 第 {s_idx + 1}/{len(sections)} 步）。\n"
                        f"当前负责撰写章节：**{sec['title']}**（{sec['label']}）。\n"
                        f"本章职责：{sec['guidance']}\n"
                        f"输出要求：请将本章完整正文（{'LaTeX 源码，仅输出本章内容，不含 \\documentclass 外壳' if ext == '.tex' else 'Markdown 正文'}）写入文件 `{sec_file}`，同时在最终回复中直接给出本章正文。\n\n"
                        f"硬性红线：零杜撰数值与引用；全篇数学符号与方法模块名必须与蓝图及已写章节 100% 一致；避免 AI 腔调、破折号与“不是…而是…”反转句式。\n\n"
                        f"【已完稿前序章节衔接锚点】\n{prior_context}\n\n"
                        + shared_ctx
                    )
                    r = dispatch(
                        title=f"[M5 串行 {s_idx + 1}/{len(sections)}] {sec['label']}",
                        role="Writer",
                        prompt=sec_prompt,
                        task_category="writing",
                        permission_mode=step["permission_mode"],
                        workspace_dir=str(ws_dir),
                        preferred_protocol=step["preferred_protocol"],
                        exclude_domains=meta["auto_exclude_domains"],
                        skills=meta["recommended_skills"],
                        timeout_seconds=timeout_sec,
                        parent_id=parent_anchor_id,
                        client_source=client_source,
                    )
                    step_runs.append(r["id"])
                    sec_content = _read_text_safe(sec_file, max_chars=120000) or (r.get("result_text") or "").strip()
                    _write_pipeline_file(sec_file, sec_content, boundary=ws_dir)
                    written_map[sec["key"]] = sec_content
                    rolling_digest.append(f"### 已完成章节：{sec['title']}\n{_clip(sec_content, 3500)}")

                assembled = self._assemble_manuscript(sections, written_map, cfg)
                _write_pipeline_file(manuscript_path, assembled, boundary=ws_dir)
                _write_pipeline_file(artifact_path, assembled, boundary=ws_dir)

            else:
                # Parallel mode: Anchor skeleton first -> parallel middle chapters -> synthesis chapter
                written_map = {}
                anchor_sec = sections[0]
                anchor_file = sections_dir / f"01_{anchor_sec['key']}{ext}"
                self._save_pipeline_state(pid, current_action=f"M5 骨架先行：{anchor_sec['label']}")
                anchor_prompt = (
                    f"你是论文首席方法主笔（M5 · 骨架先行阶段）。请先撰写核心骨架章节 **{anchor_sec['title']}**（{anchor_sec['guidance']}），锁定全篇统一的数学符号、模块名与形式化表达。\n"
                    f"请将本章正文写入 `{anchor_file}`，并在最终回复中输出本章内容。\n\n" + shared_ctx
                )
                if batch.get("anchor_path"):
                    anchor_text = _read_text_safe(batch["anchor_path"], max_chars=120000)
                    step_runs.append(batch["anchor_id"])
                else:
                    r0 = dispatch(
                        title=f"[M5 骨架] {anchor_sec['label']}",
                        role="Writer",
                        prompt=anchor_prompt,
                        task_category="writing",
                        permission_mode=step["permission_mode"],
                        workspace_dir=str(ws_dir),
                        preferred_protocol=step["preferred_protocol"],
                        exclude_domains=meta["auto_exclude_domains"],
                        skills=meta["recommended_skills"],
                        timeout_seconds=timeout_sec,
                        parent_id=parent_anchor_id,
                        client_source=client_source,
                    )
                    step_runs.append(r0["id"])
                    anchor_text = _read_text_safe(anchor_file, max_chars=120000) or (r0.get("result_text") or "").strip()
                _write_pipeline_file(anchor_file, anchor_text, boundary=ws_dir)
                batch.update(anchor_id=step_runs[0], anchor_path=str(anchor_file),
                             signature=self._step_signature(pipe, stage_idx, step_index, str(anchor_file)))
                written_map[anchor_sec["key"]] = anchor_text

                middle_secs = sections[1:-1] if len(sections) > 2 else sections[1:]
                tail_sec = sections[-1] if len(sections) > 2 else None
                if middle_secs:
                    self._save_pipeline_state(pid, current_action=f"M5 多站并发撰稿（{len(middle_secs)} 章并行）…")
                    par_specs = []
                    for m_idx, msec in enumerate(middle_secs, start=2):
                        # Note: pass workspace_read so parallel writers don't serialize on workspace write lock;
                        # Agent Switch persists each returned chapter file deterministically on completion!
                        par_specs.append({
                            "title": f"[M5 并发] {msec['label']}",
                            "role": "Writer",
                            "prompt": (
                                f"你是论文分章主笔（M5 · 多站并发撰稿）。请严格依据已锁定的方法骨架章与全局蓝图，撰写章节 **{msec['title']}**（{msec['guidance']}）。\n"
                                f"请直接在最终回复中完整输出本章{' LaTeX 源码（不含 \\documentclass 外壳）' if ext == '.tex' else ' Markdown 正文'}，零废话、零杜撰数值。\n\n"
                                f"【已锁定的方法骨架章（符号与术语基准）】\n{_clip(anchor_text, 6000)}\n\n"
                                + shared_ctx
                            ),
                            "task_category": "writing",
                            "permission_mode": "workspace_read",
                            "workspace_dir": str(ws_dir),
                            "preferred_protocol": step["preferred_protocol"],
                            "exclude_domains": meta["auto_exclude_domains"],
                            "skills": meta["recommended_skills"],
                            "parent_id": parent_anchor_id,
                            "client_source": client_source,
                        })
                    par_runs = dispatch_parallel(par_specs, timeout_seconds=timeout_sec)
                    for offset, (msec, pr) in enumerate(zip(middle_secs, par_runs), start=2):
                        step_runs.append(pr["id"])
                        m_text = (pr.get("result_text") or "").strip()
                        m_file = sections_dir / f"{offset:02d}_{msec['key']}{ext}"
                        _write_pipeline_file(m_file, m_text, boundary=ws_dir)
                        written_map[msec["key"]] = m_text

                if tail_sec:
                    tail_file = sections_dir / f"{len(sections):02d}_{tail_sec['key']}{ext}"
                    self._save_pipeline_state(pid, current_action=f"M5 统稿收尾：{tail_sec['label']}")
                    body_preview = "\n\n".join(f"### {s['title']}\n{_clip(written_map.get(s['key'], ''), 2500)}" for s in sections[:-1])
                    tail_prompt = (
                        f"你是论文统稿主笔（M5 · 摘要与结论收口）。请统揽已完成各章，撰写 **{tail_sec['title']}**（{tail_sec['guidance']}），写入 `{tail_file}` 并在最终回复中完整输出。\n\n"
                        f"【已完成正文各章摘要】\n{body_preview}\n\n" + shared_ctx
                    )
                    rt = dispatch(
                        title=f"[M5 收口] {tail_sec['label']}",
                        role="Writer",
                        prompt=tail_prompt,
                        task_category="writing",
                        permission_mode=step["permission_mode"],
                        workspace_dir=str(ws_dir),
                        preferred_protocol=step["preferred_protocol"],
                        exclude_domains=meta["auto_exclude_domains"],
                        skills=meta["recommended_skills"],
                        timeout_seconds=timeout_sec,
                        parent_id=parent_anchor_id,
                        client_source=client_source,
                    )
                    step_runs.append(rt["id"])
                    t_text = _read_text_safe(tail_file, max_chars=80000) or (rt.get("result_text") or "").strip()
                    _write_pipeline_file(tail_file, t_text, boundary=ws_dir)
                    written_map[tail_sec["key"]] = t_text

                assembled = self._assemble_manuscript(sections, written_map, cfg)
                _write_pipeline_file(manuscript_path, assembled, boundary=ws_dir)
                _write_pipeline_file(artifact_path, assembled, boundary=ws_dir)

            # Terminology Banlist Gate + Auto-Repair Loop
            if step.get("enable_banlist_gate", True):
                gate = self._run_banlist_gate(manuscript_path, cfg)
                rounds = 0
                while gate.get("ran") and not gate.get("passed") and rounds < step.get("max_repair_rounds", 1):
                    rounds += 1
                    self._save_pipeline_state(pid, current_action=f"M5 术语红黑榜自动清零返修（第 {rounds} 轮）…")
                    fix_prompt = (
                        f"本地术语红黑榜扫描器在文稿 `{manuscript_path}` 中检测到禁用词命中。请在不改变学术原意与数学符号的前提下，精准替换所有命中项并直接更新 `{manuscript_path}`：\n\n"
                        f"【扫描器命中详情】\n{gate['findings_text']}\n"
                    )
                    rf = dispatch(
                        title=f"[M5 红黑榜返修 #{rounds}] {manuscript_path.name}",
                        role="Editor",
                        prompt=fix_prompt,
                        task_category="writing",
                        permission_mode="workspace_write",
                        workspace_dir=str(ws_dir),
                        preferred_protocol=step["preferred_protocol"],
                        exclude_domains=meta["auto_exclude_domains"],
                        skills=meta["recommended_skills"],
                        timeout_seconds=timeout_sec,
                        parent_id=parent_anchor_id,
                        client_source=client_source,
                    )
                    step_runs.append(rf["id"])
                    gate = self._run_banlist_gate(manuscript_path, cfg)
                if gate.get("ran"):
                    if gate["passed"]:
                        gate_notes.append("术语红黑榜扫描通过（0 禁用词命中）")
                    else:
                        warnings = True
                        gate_notes.append("术语红黑榜扫描仍存在待人工复核项")

            artifacts["stage_outputs"]["section_writer"] = str(manuscript_path)
            return {
                "artifact_path": str(manuscript_path),
                "run_ids": step_runs,
                "gate_notes": gate_notes,
                "warnings": warnings,
                "summary": f"已完成论文主笔撰稿（模式：{WRITING_MODE_LABELS.get(w_mode, w_mode).split('（')[0]}），输出至 {manuscript_path.name}。",
            }

        # --- M6: Dual-Track Figure Builder (3-Stage Draft -> Code -> Visual Refine) ---
        if mod_id == "figure_builder":
            fig_dir = ws_dir / "figures"
            _reject_linked_ancestors(fig_dir, stop=ws_dir)
            fig_dir.mkdir(parents=True, exist_ok=True)
            f_mode = step.get("figure_mode") or "three_stage"
            f_track = step.get("figure_track") or "data_eps"
            f_style = cfg.get("figure_style") or "顶会沉稳学术配色、四面全包裹坐标框配内向刻度、紧凑无大片留白"
            track_desc = (
                "实验数据统计图轨道（直出纯矢量 `.eps` + 供视觉复检的 `.png` 预览，严守真实实验数据比例）"
                if f_track == "data_eps"
                else "方法/架构/动机插图轨道（使用 python-pptx 或矢量脚本成对产出可编辑 `.pptx` + 纯矢量 `.eps` + `.png` 预览，以字定框消除右侧空白）"
            )
            if f_mode == "single_stage":
                self._save_pipeline_state(pid, current_action="M6 学术图表脚本生成与渲染…")
                p_fig = (
                    f"你是科研图表工程专家（M6）。请按「{track_desc}」及风格「{f_style}」，为当前论文规划并编写可复现绘图脚本，在 `{fig_dir}` 下生成最终图件，并将图件清单说明写入 `{artifact_path}`。\n\n"
                    + shared_ctx
                )
                r = dispatch(
                    title="[M6] 学术图表生成与渲染",
                    role="Artist",
                    prompt=p_fig,
                    task_category="drawing",
                    permission_mode=step["permission_mode"],
                    workspace_dir=str(ws_dir),
                    preferred_protocol=step["preferred_protocol"],
                    exclude_domains=meta["auto_exclude_domains"],
                    skills=meta["recommended_skills"],
                    timeout_seconds=timeout_sec,
                    parent_id=parent_anchor_id,
                    client_source=client_source,
                )
                step_runs.append(r["id"])
                if not artifact_path.is_file():
                    _write_pipeline_file(artifact_path, r.get("result_text") or "", boundary=ws_dir)
            else:
                design_file = pipeline_dir / "06_01_figure_design.md"
                script_note_file = pipeline_dir / "06_02_figure_code.md"
                self._save_pipeline_state(pid, current_action="M6 (1/3 Draft) 规划版式布局与视觉规范…")
                r1 = dispatch(
                    title="[M6 1/3 Draft] 图表版式与数据映射设计",
                    role="Designer",
                    prompt=(
                        f"你是学术视觉构图设计师（M6 Stage 1/3 Draft）。请针对当前论文蓝图与实验结果，制定精确的图表版式规范（含子图排布、色板色值、字号层级、坐标轴/模块框尺寸及对应数据来源）。\n"
                        f"- 制图轨道：{track_desc}\n- 指定风格：{f_style}\n"
                        f"请在最终回复中完整输出该设计规范。\n\n" + shared_ctx
                    ),
                    task_category="drawing",
                    permission_mode="workspace_read",
                    workspace_dir=str(ws_dir),
                    preferred_protocol="gemini",
                    exclude_domains=meta["auto_exclude_domains"],
                    skills=meta["recommended_skills"],
                    timeout_seconds=timeout_sec,
                    parent_id=parent_anchor_id,
                    client_source=client_source,
                )
                step_runs.append(r1["id"])
                design_text = (r1.get("result_text") or "").strip()
                _write_pipeline_file(design_file, design_text, boundary=ws_dir)

                self._save_pipeline_state(pid, current_action="M6 (2/3 Code) 编写可复现绘图脚本并渲染图件…")
                r2 = dispatch(
                    title="[M6 2/3 Code] 编写绘图脚本并渲染矢量图",
                    role="PlotCoder",
                    prompt=(
                        f"你是科学可视化代码工程师（M6 Stage 2/3 Code）。请严格按照下方《图表版式设计规范》，编写可复现 Python 脚本（保存在 `{pipeline_dir}` 下）并在本地运行，将最终图件输出至 `{fig_dir}`（同时生成 `.png` 预览供下一阶段视觉复检）。若脚本运行报错请当场修复直至渲染成功。\n\n"
                        f"【图表版式设计规范】\n{design_text}\n\n" + shared_ctx
                    ),
                    task_category="drawing",
                    permission_mode=step["permission_mode"],
                    workspace_dir=str(ws_dir),
                    preferred_protocol="openai",
                    exclude_domains=meta["auto_exclude_domains"],
                    skills=meta["recommended_skills"],
                    timeout_seconds=timeout_sec,
                    parent_id=parent_anchor_id,
                    client_source=client_source,
                )
                step_runs.append(r2["id"])
                _write_pipeline_file(script_note_file, r2.get("result_text") or "", boundary=ws_dir)

                self._save_pipeline_state(pid, current_action="M6 (3/3 Refine) 视觉复检与排版细节精修…")
                r3 = dispatch(
                    title="[M6 3/3 Refine] 视觉审图与脚本精修定稿",
                    role="VisualCritic",
                    prompt=(
                        f"你是顶会视觉审图与精修专家（M6 Stage 3/3 Refine）。请检查 `{fig_dir}` 下刚渲染生成的预览图与 `{pipeline_dir}` 下的绘图脚本，重点排查文字重叠遮挡、字号过小、框内右侧留白过大、图例挤压或配色对比度不足问题；若有瑕疵请直接修正脚本重新生成最终图件，并将最终图表清单与图注建议汇总写入 `{artifact_path}`。\n\n"
                        f"【Stage 1 设计规范】\n{_clip(design_text, 4000)}\n\n"
                        f"【Stage 2 生成记录】\n{_clip(r2.get('result_text', ''), 4000)}\n"
                    ),
                    task_category="drawing",
                    permission_mode=step["permission_mode"],
                    workspace_dir=str(ws_dir),
                    preferred_protocol="gemini",
                    exclude_domains=meta["auto_exclude_domains"],
                    skills=meta["recommended_skills"],
                    timeout_seconds=timeout_sec,
                    parent_id=parent_anchor_id,
                    client_source=client_source,
                )
                step_runs.append(r3["id"])
                if not artifact_path.is_file():
                    _write_pipeline_file(artifact_path, r3.get("result_text") or "", boundary=ws_dir)

            artifacts["stage_outputs"]["figure_builder"] = str(artifact_path)
            return {
                "artifact_path": str(artifact_path),
                "run_ids": step_runs,
                "gate_notes": [f"制图闭环已完成（目录：{fig_dir}）"],
                "warnings": False,
                "summary": f"已完成学术图表生成与精修（模式：{f_mode}，轨道：{f_track}）。",
            }

        # --- M7: Cross-Model Blind Peer Review & Defense ---
        if mod_id == "cross_review":
            manuscript_path = Path(artifacts.get("manuscript_path") or (ws_dir / cfg["manuscript_filename"]))
            draft_content = _read_text_safe(manuscript_path, max_chars=30000)
            r_mode = step.get("review_mode") or "dual_blind"
            verdict_schema_hint = (
                "\n请在评审报告末尾附带如下 JSON 总结块，供下游自动返修环节精确读取：\n"
                "<REVIEW_VERDICT_JSON>\n"
                '{"verdict": "pass 或 revise", "blocking_issues": ["实质硬伤（附章节/行号与证据）"], '
                '"attack_surface": ["审稿人潜在攻击点"], "polish_notes": ["保守表达建议"]}\n'
                "</REVIEW_VERDICT_JSON>"
            )
            prompt_defender = (
                f"你是顶会理论防御与实验挑刺审稿人（Reviewer A · Theory & Empirical Defender）。请以严苛审稿人视角对当前论文手稿 `{manuscript_path}` 与实验证据做只读审查：\n"
                f"1. 重点核查数学定义/定理推导漏洞、符号前后不一致、反例边界、实验对比公平性与数值矛盾；\n"
                f"2. 严格区分【实质硬伤（Blocking）】、【审稿人潜在攻击面】与【保守改进提示】，每条必须指明具体章节/段落/公式位置与依据，禁止空泛客套。"
                f"{verdict_schema_hint}\n\n"
                + (f"【当前论文手稿摘录】\n{draft_content}\n\n" if draft_content else "")
                + shared_ctx
            )
            if r_mode == "single":
                self._save_pipeline_state(pid, current_action="M7 审稿挑刺与硬伤核查中…")
                ra = dispatch(
                    title="[M7] 审稿挑刺与理论核查",
                    role="Reviewer",
                    prompt=prompt_defender,
                    task_category="research",
                    permission_mode="workspace_read",
                    workspace_dir=str(ws_dir),
                    preferred_protocol=step["preferred_protocol"],
                    exclude_domains=meta["auto_exclude_domains"],
                    skills=meta["recommended_skills"],
                    timeout_seconds=timeout_sec,
                    parent_id=parent_anchor_id,
                    client_source=client_source,
                )
                step_runs.append(ra["id"])
                combined_md = ra.get("result_text") or ""
                if not combined_md.strip():
                    raise ChildFailure("未返回审稿报告。", ra["id"])
                review_runs = [ra]
            else:
                self._save_pipeline_state(pid, current_action="M7 跨模型双盲审稿（数理挑刺官 + 顶会叙事审稿官）…")
                prompt_narrative = (
                    f"你是顶会资深领域主席/审稿人（Reviewer B · Narrative, Venue Fit & Consistency Reviewer）。请独立盲审论文手稿 `{manuscript_path}`：\n"
                    f"1. 重点检查核心故事线与贡献证据闭环、段落逻辑过渡、文献引用高水准度（是否误引非必要预印本）、图表与正文呼应及语言规范；\n"
                    f"2. 按【实质硬伤】、【审稿攻击面】、【润色建议】三级给出带具体位置与证据的修改清单。"
                    f"{verdict_schema_hint}\n\n"
                    + (f"【当前论文手稿摘录】\n{draft_content}\n\n" if draft_content else "")
                    + shared_ctx
                )
                # Check how many compliant enabled nodes exist; if >=2 run concurrently, else run sequentially
                compliant_count = sum(1 for n in self.subagents.list_pool() if n["enabled"]
                                      and (not order or n["node_id"] in order) and n.get("domain") != "agentrouter.org")
                common = {
                    "task_category": "research", "permission_mode": "workspace_read",
                    "workspace_dir": str(ws_dir), "exclude_domains": meta["auto_exclude_domains"],
                    "skills": meta["recommended_skills"], "parent_id": parent_anchor_id,
                    "client_source": client_source,
                }
                batch["signature"] = self._step_signature(pipe, stage_idx, step_index)
                ra, rb = dispatch_parallel([
                    {**common, "title": "[M7 盲审 A] 数理逻辑与实验挑刺官", "role": "Defender",
                     "prompt": prompt_defender, "preferred_protocol": "openai"},
                    {**common, "title": "[M7 盲审 B] 顶会叙事与规范审稿官", "role": "Reviewer",
                     "prompt": prompt_narrative, "preferred_protocol": "gemini"},
                ], timeout_seconds=timeout_sec, max_workers=2 if compliant_count >= 2 else 1)
                step_runs.extend([ra["id"], rb["id"]])
                combined_md = (
                    f"# 跨模型双盲审稿汇总报告\n\n"
                    f"## Reviewer A（{ra.get('provider_name')} · {ra.get('model')}）— 数理与实验挑刺\n\n{ra.get('result_text', '')}\n\n"
                    f"---\n\n"
                    f"## Reviewer B（{rb.get('provider_name')} · {rb.get('model')}）— 叙事与规范审校\n\n{rb.get('result_text', '')}\n"
                )
                review_runs = [ra, rb]

            _write_pipeline_file(artifact_path, combined_md, boundary=ws_dir)
            verdicts = [
                _validated_verdict(r.get("result_text") or "", "REVIEW_VERDICT_JSON", ("pass", "revise"))
                for r in review_runs
            ]
            invalid_runs = [r["id"] for r, verdict in zip(review_runs, verdicts) if verdict is None]
            blocking = list(dict.fromkeys(issue for verdict in verdicts if verdict for issue in verdict["blocking_issues"]))
            verdict_file = pipeline_dir / "07_review_verdict.json"
            _write_pipeline_file(
                verdict_file,
                json.dumps({
                    "blocking_count": None if invalid_runs else len(blocking),
                    "blocking_issues": blocking,
                    "invalid_run_ids": invalid_runs,
                }, ensure_ascii=False, indent=2),
                boundary=ws_dir,
            )
            artifacts["stage_outputs"]["cross_review"] = str(artifact_path)
            if invalid_runs:
                warnings = True
                gate_notes.append(f"{len(invalid_runs)} 份审稿报告缺少有效的 REVIEW_VERDICT_JSON 结论，请人工复核原报告。")
            if blocking:
                gate_notes.append(f"审稿发现 {len(blocking)} 项实质硬伤待精修闭环")
            elif not invalid_runs:
                gate_notes.append("审稿未发现阻断性硬伤")
            return {
                "artifact_path": str(artifact_path),
                "run_ids": step_runs,
                "gate_notes": gate_notes,
                "warnings": warnings,
                "summary": gate_notes[0] if invalid_runs else f"已完成审稿（共识别 {len(blocking)} 项优先修复问题）。",
            }

        # --- M4: Independent Read-Only Code & Data Audit (+ Optional Auto-Repair Loop with M3) ---
        if mod_id == "data_audit":
            prior_code_node = artifacts.get("last_code_node_id")
            avoid_nodes = [prior_code_node] if prior_code_node else None
            audit_schema = (
                "\n请在报告末尾输出机器可读审计结论块：\n"
                "<AUDIT_VERDICT_JSON>\n"
                '{"verdict": "pass 或 fail", "blocking_issues": ["具体代码/数据硬伤（附文件路径与行号）"]}\n'
                "</AUDIT_VERDICT_JSON>"
            )
            rounds = 0
            while True:
                self._save_pipeline_state(pid, current_action=f"M4 异站只读代码与实验真值审计{'（复审）' if rounds else ''}…")
                ra = dispatch(
                    title=f"[M4] 代码与实验真值只读审计{' #' + str(rounds + 1) if rounds else ''}",
                    role="Auditor",
                    prompt=(
                        f"你是独立代码与实验数据审计官（M4 · 原生只读沙盒）。请全面审查 `{code_ws_dir}` 中的实现与实验结果文件：\n"
                        f"1. 检查是否存在训练/测试集信息泄漏、评测指标计算错误、硬编码作弊常数或未保存的实验口径偏差；\n"
                        f"2. 核对实验汇总报告中的全部数值是否均能在真实产出文件（CSV/JSON/Log）中找到一一对应来源。"
                        f"{audit_schema}\n\n" + shared_ctx
                    ),
                    task_category="coding",
                    permission_mode="workspace_read",
                    workspace_dir=str(code_ws_dir),
                    preferred_protocol=step["preferred_protocol"],
                    prefer_exclude_nodes=avoid_nodes,
                    exclude_domains=meta["auto_exclude_domains"],
                    skills=meta["recommended_skills"],
                    timeout_seconds=timeout_sec,
                    parent_id=parent_anchor_id,
                    client_source=client_source,
                )
                step_runs.append(ra["id"])
                audit_md = ra.get("result_text") or ""
                if not audit_md.strip():
                    raise ChildFailure("未返回审计报告。", ra["id"])
                _write_pipeline_file(artifact_path, audit_md, boundary=ws_dir)
                verdict_obj = _validated_verdict(audit_md, "AUDIT_VERDICT_JSON", ("pass", "fail"))
                if verdict_obj is None:
                    warnings = True
                    gate_notes.append("审计报告缺少有效的 AUDIT_VERDICT_JSON 结论，请人工复核原报告。")
                    break
                blocking = verdict_obj["blocking_issues"]
                failed_audit = verdict_obj["verdict"] == "fail" or bool(blocking)
                if not failed_audit or rounds >= step.get("max_repair_rounds", 0):
                    if failed_audit:
                        warnings = True
                        gate_notes.append(f"数据审计保留 {len(blocking)} 项待人工裁决问题" if blocking else "数据审计未通过，请人工复核原报告。")
                    else:
                        gate_notes.append(f"异站只读审计通过（节点：{ra.get('provider_name')}）")
                    break
                rounds += 1
                self._save_pipeline_state(pid, current_action=f"M4→M3 自动触发代码返修（第 {rounds} 轮）…")
                rfix = dispatch(
                    title=f"[M3 自动返修 #{rounds}] 修复审计发现的代码/实验硬伤",
                    role="Experimenter",
                    prompt=(
                        f"独立审计官（M4）在代码与实验数据中发现了以下实质性硬伤，请立即在 `{code_ws_dir}` 中修复并重新验证，更新实验汇总 `{pipeline_dir / '03_experiment_report.md'}`：\n\n"
                        f"【审计报告】\n{audit_md}\n"
                    ),
                    task_category="coding",
                    permission_mode="full_access",
                    workspace_dir=str(code_ws_dir),
                    preferred_protocol="openai",
                    timeout_seconds=timeout_sec,
                    parent_id=parent_anchor_id,
                    client_source=client_source,
                )
                step_runs.append(rfix["id"])
                artifacts["last_code_node_id"] = rfix.get("node_id")
                avoid_nodes = [rfix["node_id"]] if rfix.get("node_id") else avoid_nodes

            artifacts["stage_outputs"]["data_audit"] = str(artifact_path)
            return {
                "artifact_path": str(artifact_path),
                "run_ids": step_runs,
                "gate_notes": gate_notes,
                "warnings": warnings,
                "summary": gate_notes[0] if warnings else f"已完成代码与实验数据独立审计（共执行 {rounds} 轮自动返修）。",
            }

        # --- M8: Revision, Typesetting Gate & Versioned Archiving ---
        if mod_id == "typeset_archive":
            manuscript_path = Path(artifacts.get("manuscript_path") or (ws_dir / cfg["manuscript_filename"]))
            self._save_pipeline_state(pid, current_action=f"M8 审稿意见闭环精修与排版收口 · {manuscript_path.name}")
            page_rule = f"严格写满 {cfg['page_limit']} 页且末页最后一行落底收尾；" if cfg.get("page_limit") else ""
            p_fin = (
                f"你是论文终稿精修与排版收口专家（M8）。请针对 `{manuscript_path}` 完成最终定稿：\n"
                f"1. 逐条核对并闭环解决双盲审稿报告（M7）中的全部实质硬伤与高价值改进项；\n"
                f"2. 版面与行文收口：{page_rule}确保每段最后一行占有效行宽 ≥50%，消除孤行与大块留白，若本机安装了 LaTeX 工具链且文稿为 `.tex` 请编译生成最新 `.pdf`；\n"
                f"3. 交付前确保零禁用词残留，并将本次精修逐条响应记录输出在最终回复中。\n\n"
                + shared_ctx
            )
            r = dispatch(
                title=f"[M8] 终稿返修与版面收口 · {manuscript_path.name}",
                role="Finalizer",
                prompt=p_fin,
                task_category="writing",
                permission_mode=step["permission_mode"],
                workspace_dir=str(ws_dir),
                preferred_protocol=step["preferred_protocol"],
                exclude_domains=meta["auto_exclude_domains"],
                skills=meta["recommended_skills"],
                timeout_seconds=timeout_sec,
                parent_id=parent_anchor_id,
                client_source=client_source,
            )
            step_runs.append(r["id"])
            _write_pipeline_file(artifact_path, r.get("result_text") or "", boundary=ws_dir)

            # Re-verify banlist & PDF layout gate
            ban_gate = self._run_banlist_gate(manuscript_path, cfg)
            if ban_gate.get("ran") and not ban_gate.get("passed"):
                warnings = True
                gate_notes.append("终稿术语红黑榜复检仍有命中项")
            elif ban_gate.get("ran"):
                gate_notes.append("终稿术语红黑榜复检通过")

            layout_note = ""
            if step.get("enable_layout_gate", True):
                l_gate = self._run_layout_gate(ws_dir, manuscript_path, cfg)
                rounds = 0
                while l_gate.get("ran") and not l_gate.get("passed") and rounds < step.get("max_repair_rounds", 1):
                    rounds += 1
                    self._save_pipeline_state(pid, current_action=f"M8 版面饱满度自动微调（第 {rounds} 轮）…")
                    rl = dispatch(
                        title=f"[M8 版面微调 #{rounds}] 修正页数与段落末行占宽",
                        role="Typesetter",
                        prompt=(
                            f"本地 PDF 版面检查器 `check_pdf_layout.py` 对 `{l_gate.get('pdf_path')}` 报告以下版面未达标项，请微调 `{manuscript_path}` 的措辞紧密度与排版并重新编译 PDF：\n\n"
                            f"{l_gate['findings_text']}\n"
                        ),
                        task_category="writing",
                        permission_mode="full_access",
                        workspace_dir=str(ws_dir),
                        preferred_protocol=step["preferred_protocol"],
                        exclude_domains=meta["auto_exclude_domains"],
                        skills=meta["recommended_skills"],
                        timeout_seconds=timeout_sec,
                        parent_id=parent_anchor_id,
                        client_source=client_source,
                    )
                    step_runs.append(rl["id"])
                    l_gate = self._run_layout_gate(ws_dir, manuscript_path, cfg)
                if not l_gate.get("ran"):
                    layout_note = f"PDF 版面待人工复核，{l_gate['findings_text']}。"
                elif not l_gate["passed"]:
                    layout_note = "PDF 版面检查仍有提示项待微调。"
                if layout_note:
                    warnings = True
                gate_notes.append(layout_note or "PDF 版面与末行饱满度检查通过")

            archived_to = None
            if step.get("enable_version_archive", True):
                with self._archive_lock:
                    archived_to = self._archive_manuscript_version(ws_dir, manuscript_path)
                if archived_to:
                    gate_notes.append(f"已按北京日期归档最新版：{Path(archived_to).name}")

            artifacts["stage_outputs"]["typeset_archive"] = str(artifact_path)
            if archived_to:
                artifacts["versioned_manuscript_path"] = archived_to
            return {
                "artifact_path": archived_to or str(manuscript_path),
                "run_ids": step_runs,
                "gate_notes": gate_notes,
                "warnings": warnings,
                "summary": (layout_note or "已完成终稿精修与排版收口。") + (f"已生成 {Path(archived_to).name}。" if archived_to else ""),
            }

        # --- M1 / M2 / M3 / M9 Standard Single-Module Execution ---
        target_ws = code_ws_dir if meta.get("uses_code_workspace") or step.get("task_type") in ("coding", "experiment") else ws_dir
        role_map = {
            "lit_survey": ("Researcher", "你是高水平学术文献调研专家（M1）。请围绕研究主题检索并梳理顶会/顶刊正式发表文献（优先目标会议自身论文，非必要不引 arXiv 预印本），构建研究空白对比矩阵与经过核验的候选 BibTeX，输出完整调研报告。"),
            "blueprint_spec": ("Architect", "你是论文总设计师（M2）。请结合研究目标与工作区现有资产，制定《全文蓝图与统一数学符号表》：包含 1) 精确科学问题与核心贡献列表；2) 全篇强制统一的数学符号表（Notation Table）与方法模块标准命名；3) 各章节篇幅与逻辑承接蓝图；4) 计划图表与实验对照表。"),
            "code_experiment": ("Experimenter", f"你是科研算法与实验工程师（M3）。请在代码工作区 `{target_ws}` 中完成核心算法实现、基线对齐或实验脚本运行，并将真实实验配置、运行命令、结果路径与实测指标对比表完整整理到 `{artifact_path}` 及最终回复中（严禁伪造任何未实测数据）。"),
        }
        if mod_id == "custom_task":
            task_name = self.research.types()[routing["task_type"]][0]
            names = dict.fromkeys([stage["title"], task_name, step["title"]])
            title = " · ".join(name for name in names if name != meta["name"]) or task_name
            role_label = "Worker"
            lead_prompt = f"请完成第 {stage_idx + 1} 阶段「{stage['title']}」中的「{task_name}」任务，并在最终回复中给出完整结果。"
            if step["title"] not in (meta["name"], stage["title"], task_name):
                lead_prompt += f"\n具体任务为「{step['title']}」。"
        else:
            title = f"[{meta['code']}] {step['title']}"
            role_label, lead_prompt = role_map[mod_id]
        self._save_pipeline_state(pid, current_action=f"{title} 执行中…")
        r = dispatch(
            title=title,
            role=role_label,
            prompt=f"{lead_prompt}\n\n{shared_ctx}",
            task_category=step["task_category"],
            permission_mode=step["permission_mode"],
            workspace_dir=str(target_ws),
            requires_commands=step.get("task_type") in ("coding", "experiment"),
            preferred_protocol=step["preferred_protocol"],
            exclude_domains=meta["auto_exclude_domains"],
            skills=meta["recommended_skills"],
            timeout_seconds=timeout_sec,
            parent_id=parent_anchor_id,
            client_source=client_source,
        )
        step_runs.append(r["id"])
        if mod_id != "code_experiment" or not artifact_path.is_file() or not artifact_path.stat().st_size:
            text = (r.get("result_text") or "").strip()
            if not text and mod_id != "code_experiment":
                raise ChildFailure(f"「{title}」未返回任务结果。", r["id"])
            _write_pipeline_file(artifact_path, text, boundary=ws_dir)
        output_key = f"custom_task_{stage_idx + 1}_{step_index + 1}" if mod_id == "custom_task" and repeated else mod_id
        artifacts["stage_outputs"][output_key] = str(artifact_path)
        if mod_id == "code_experiment":
            artifacts["last_code_node_id"] = r.get("node_id")
        return {
            "artifact_path": str(artifact_path),
            "run_ids": step_runs,
            "gate_notes": [],
            "warnings": False,
            "summary": f"已完成 {title}（节点：{r.get('provider_name')}）。",
        }

    @staticmethod
    def _assemble_manuscript(sections: list[dict], written_map: dict[str, str], cfg: dict) -> str:
        """Assemble drafted sections in canonical academic reading order (Abstract -> Intro/Related -> Method -> Experiments -> Conclusion)."""
        is_latex = cfg.get("manuscript_format") == "latex"
        by_key = dict(written_map)
        ordered_blocks: list[str] = []

        # If standard 4-block structure was used, place Abstract before Intro if abstract_conclusion contains \begin{abstract} or ## Abstract
        abs_conc = by_key.get("abstract_conclusion", "")
        abstract_head = ""
        conclusion_tail = abs_conc
        if abs_conc:
            if is_latex and "\\begin{abstract}" in abs_conc and "\\end{abstract}" in abs_conc:
                idx_end = abs_conc.index("\\end{abstract}") + len("\\end{abstract}")
                abstract_head = abs_conc[:idx_end].strip()
                conclusion_tail = abs_conc[idx_end:].strip()
            else:
                m = re.search(r"(?im)^(#+\s*(?:Conclusion|结论)\b.*)$", abs_conc, re.S)
                if m:
                    abstract_head = abs_conc[: m.start()].strip()
                    conclusion_tail = abs_conc[m.start() :].strip()

        if abstract_head:
            ordered_blocks.append(abstract_head)

        # Canonical order for standard keys, preserving custom section order otherwise
        key_order = [s["key"] for s in sections]
        if set(key_order) >= {"problem_method", "intro_related", "theory_experiments"}:
            body_keys = ["intro_related", "problem_method", "theory_experiments"] + [
                k for k in key_order if k not in ("problem_method", "intro_related", "theory_experiments", "abstract_conclusion")
            ]
        else:
            body_keys = [k for k in key_order if k != "abstract_conclusion"]

        for k in body_keys:
            txt = (by_key.get(k) or "").strip()
            if txt:
                ordered_blocks.append(txt)
        if conclusion_tail:
            ordered_blocks.append(conclusion_tail)

        body = "\n\n".join(ordered_blocks).strip()
        if is_latex and "\\documentclass" not in body:
            title_escaped = re.sub(r"([#$%&_{}])", r"\\\1", _clip(cfg.get("venue") or "Research Manuscript", 80))
            return (
                "\\documentclass[10pt,twocolumn]{article}\n"
                "\\usepackage[utf8]{inputenc}\n"
                "\\usepackage{amsmath,amssymb,amsfonts,amsthm}\n"
                "\\usepackage{graphicx}\n"
                "\\usepackage{booktabs}\n"
                "\\usepackage{algorithm,algorithmic}\n"
                "\\usepackage{hyperref}\n\n"
                f"\\title{{{title_escaped}}}\n"
                "\\author{Anonymous Authors}\n"
                "\\date{}\n\n"
                "\\begin{document}\n"
                "\\maketitle\n\n"
                f"{body}\n\n"
                "\\end{document}\n"
            )
        return body + "\n"

    @staticmethod
    def _research_json(path: Path, root: Path) -> dict:
        _reject_linked_ancestors(path, stop=root)
        if not path.is_file() or path.stat().st_size > 1024 * 1024:
            raise ValueError(f"未找到有效的实验凭据或超过 1 MiB：{path}")
        with path.open("rb") as stream:
            data = json.loads(stream.read(1024 * 1024 + 1).decode("utf-8-sig"))
        if not isinstance(data, dict):
            raise ValueError(f"实验凭据须为 JSON 对象：{path}")
        return data

    @staticmethod
    def _experiment_monitor(receipt, modified):
        # The supervisor nests probe data in "snapshot". Expose only short progress fields.
        snapshot = receipt.get("snapshot") or receipt
        if not isinstance(snapshot, dict) or snapshot.get("run_id", receipt["run_id"]) != receipt["run_id"]:
            raise ValueError("监督快照不属于本轮实验。")
        out = {"updated_at": datetime.fromtimestamp(modified, timezone.utc).isoformat()}
        for key in ("state", "stage", "detail", "progress", "summary"):
            value = snapshot.get(key)
            if isinstance(value, (str, int, float)):
                out[key] = str(value)[:240]
        counts = snapshot.get("counts")
        if isinstance(counts, dict):
            out["counts"] = {k[:48]: v for k, v in list(counts.items())[:10] if type(v) is int and v >= 0}
        return out

    def _await_experiment(self, pipe, code, cancel_ev):
        cfg, state = pipe["config"], pipe["artifacts"]["research"]
        folder = method_paper.experiment_dir(code, state)
        event = folder / "event.json"
        latest = folder / "latest.json"
        # Only read the external supervisor's receipts. Never run probe_argv from the workspace.
        while state["experiment_pending"] == "monitor":
            if cancel_ev.is_set() or self._closing:
                raise PipelineCancelled()
            _reject_linked_ancestors(folder, stop=code)
            if event.exists():
                evidence = self._research_json(event, code)
                if evidence.get("run_id") != state["run_id"] or not evidence.get("event_id"):
                    raise ValueError("监督事件缺少事件标识或与本轮运行标识不符。")
                if not evidence.get("acknowledged"):
                    if evidence.get("state") != "complete":
                        raise ValueError(f"实验监督报告 {evidence.get('state')}，请核对作业后恢复监督。")
                    state["event_id"] = evidence["event_id"]
                    state["monitor"] = self._experiment_monitor(evidence, event.stat().st_mtime)
                    break
            snapshot = self._research_json(latest, code)
            if snapshot.get("run_id") != state["run_id"]:
                raise ValueError("监督快照不属于本轮实验。")
            modified = latest.stat().st_mtime
            if time.time() - modified > cfg["monitor_minutes"] * 60 * 3 + 180:
                raise ValueError("实验监督快照已连续三个检查周期未更新，请核对监视器后续接。")
            monitor = self._experiment_monitor(snapshot, modified)
            if state.get("monitor") != monitor:
                state["monitor"] = monitor
                self._save_pipeline_state(pipe["id"], artifacts_json=pipe["artifacts"])
            # The supervisor performs the actual probe at monitor_minutes intervals.
            cancel_ev.wait(5)
        path = folder / "scores.json"
        scores = self._research_json(path, code)
        record = state["history"][-1]
        if cfg.get("start_mode") == "existing" and "checks" in state["protocol"]:
            method_paper.verify_observations(scores, state)
            state["evidence_digests"] = paper_assets.evidence_digests(code, scores.get("evidence"), path)
            state.pop("rank", None)
            record["summary"] += " 已收齐定向实验的实测值与证据文件，等待核验。"
        else:
            state.pop("evidence_digests", None)
            state["rank"] = method_paper.rank_scores(scores, state)
            record["rank"] = state["rank"]
            record["summary"] += f" 验证集综合排名第 {state['rank']}。"
        state.update(scores_path=str(path), scores_sha256=method_paper.scores_digest(scores))
        state.pop("experiment_pending")
        record["decision"] = "ready"
        record["scores_path"] = str(path)
        pipe["stages"][1]["artifacts"].append(str(path))

    def _verified_scores(self, state, code):
        path = Path(state["scores_path"])
        scores = self._research_json(path, code)
        if method_paper.scores_digest(scores) != state["scores_sha256"]:
            raise ValueError("本轮实验结果在验收后发生变化，请核对原始结果。")
        if "evidence_digests" in state:
            if paper_assets.evidence_digests(code, scores["evidence"], path) != state["evidence_digests"]:
                raise ValueError("定向实验的原始证据在验收后发生变化，请核对版本。")
        return scores

    def _check_experiments(self, state, code, idx, existing):
        # A later ablation must not silently overwrite evidence already used by the paper.
        for previous in state.get("accepted_experiments", []):
            self._verified_scores(previous, code)
        if idx >= 2 and (not existing or idx == 2 or "scores_path" in state):
            return self._verified_scores(state, code)
        return None

    @staticmethod
    def _check_existing_assets(pipe, idx, result=None):
        """Compare before and after each task, including retries and handoffs."""
        artifacts = pipe["artifacts"]
        state = artifacts["research"]
        ws = Path(pipe["workspace_dir"])
        manuscript = Path(artifacts["manuscript_path"])
        original = Path(artifacts["original_manuscript_path"])
        if paper_assets.manuscript_digest(ws, original) != state["original_sha256"]:
            raise ValueError("原稿备份发生变化，已暂停接手。")
        actions = state.get("actions", [])
        editing = idx in (3, 5) and (result is not None or state.get("writing_stage") == idx)
        digest = paper_assets.manuscript_digest(ws, manuscript)
        changed = digest != state["paper_sha256"]
        if changed and (not editing or actions == ["figures"]):
            raise ValueError("主稿在允许的修改范围外发生变化，请核对主稿及原稿备份。")
        prior = state.get("figure_digests", {})
        names = list(prior)
        if result is not None and idx in (0, 3, 5, 6):
            names = result.get("figures", names if idx == 5 else None)
        figures = paper_assets.asset_digests(ws, manuscript, names)
        if idx != 0 and figures != prior and (not editing or "figures" not in actions):
            raise ValueError("已登记的论文图文件或其内容发生变化，请核对接手范围。")
        if result is not None:
            files = result.get("files", [])
            if idx == 6 and files:
                raise ValueError("定稿核验不得修改已审源码或文稿，改动需先返修并复审。")
            if actions == ["figures"] and any(Path(name).suffix.lower() in (".md", ".tex", ".bib") for name in files):
                raise ValueError("仅提升图片时不得修改文稿或参考文献。")
            if idx in (3, 5, 6) and "figures" in actions and not figures:
                raise ValueError("图片提升任务需要至少一个有效图文件。")
            if idx == 5 and (changed or figures != prior or files):
                state["accepted"] = False
            state.update(paper_sha256=digest, figure_digests=figures)
            artifacts["figures"] = [str(ws / name) for name in figures]

    def _check_paper_files(self, pipe, result, idx):
        workspace = Path(pipe["workspace_dir"])
        manuscript = Path(pipe["artifacts"]["manuscript_path"])
        _reject_linked_ancestors(manuscript, stop=workspace)
        if not manuscript.is_file() or not _read_text_safe(manuscript, 512).strip():
            raise ValueError(f"未找到有效主稿：{manuscript}")
        figures = result.get("figures")
        if not isinstance(figures, list) or (not figures and pipe["config"].get("start_mode") != "existing"):
            raise ValueError("请提供论文实际使用的图文件清单 figures。")
        verified = []
        for name in figures:
            if not isinstance(name, str) or not name.strip() or Path(name).anchor or ".." in Path(name).parts:
                raise ValueError("图文件必须使用论文工作区内的相对路径。")
            target = workspace / name
            _reject_linked_ancestors(target, stop=workspace)
            if (target.suffix.lower() not in paper_assets.FIGURE_SUFFIXES
                    or target == manuscript.with_suffix(".pdf") or not target.is_file() or not target.stat().st_size):
                raise ValueError(f"未找到有效的论文图文件：{target}")
            verified.append(str(target))
        pipe["artifacts"]["figures"] = verified
        if idx == 6:
            gate = self._run_banlist_gate(manuscript, pipe["config"])
            if not gate.get("ran"):
                raise ValueError("未能执行定稿术语检查，请检查 paper-workflow 和本机 Python。")
            if not gate.get("passed"):
                raise ValueError("定稿术语检查未通过。" + gate.get("findings_text", "")[:300])
            if manuscript.suffix.lower() == ".tex":
                pdf = manuscript.with_suffix(".pdf")
                _reject_linked_ancestors(pdf, stop=workspace)
                inputs = [manuscript]
                if pipe["config"].get("start_mode") == "existing":
                    inputs.extend(Path(name) for name in verified)
                if not pdf.is_file() or not pdf.stat().st_size or pdf.stat().st_mtime_ns < max(p.stat().st_mtime_ns for p in inputs):
                    raise ValueError("定稿缺少与主稿一致的最新 PDF。")
                pipe["artifacts"]["pdf_path"] = str(pdf)

    def _method_task(self, pipe, idx, code, cancel_ev):
        cfg, artifacts = pipe["config"], pipe["artifacts"]
        state, stage = artifacts["research"], pipe["stages"][idx]
        step, ws = stage["steps"][0], Path(pipe["workspace_dir"])
        pid = pipe["id"]
        existing = cfg.get("start_mode") == "existing"
        if existing:
            self._check_existing_assets(pipe, idx)
        git = None
        if cfg["git_commit"] and step["permission_mode"] != "workspace_read":
            git = ResearchGit(ws, code, Path(cfg["pipeline_dir"]), baseline=state.get("git_baseline"))
            if existing and idx in (3, 5) and state["actions"] != ["figures"]:
                git.check_existing_source(Path(artifacts["manuscript_path"]))
            if "git_baseline" not in state:
                state["git_baseline"] = git.baseline()
                self._save_pipeline_state(pid, artifacts_json=artifacts)
        self._check_experiments(state, code, idx, existing)
        if not existing and idx >= 4 and state.get("writing_stage") != idx:
            manuscript = Path(artifacts["manuscript_path"])
            _reject_linked_ancestors(manuscript, stop=ws)
            if hashlib.sha256(manuscript.read_bytes()).hexdigest() != state["paper_sha256"]:
                raise ValueError("主稿在两次任务间被修改，请核对已审核版本。")
        if idx in (5, 6) or (existing and idx == 3):
            state["writing_stage"] = idx
            self._save_pipeline_state(pid, artifacts_json=artifacts)
        skills = ["paper-workflow"]
        if idx in (0, 4):
            skills.append("academic-research-suite")
        if idx in (3, 5, 6):
            skills.append("scientific-visualization")
        order = cfg["node_order"] if step.get("inherit_plan_order") else step["node_order"] or cfg["node_order"]
        avoid = []
        if not order and not step["node_order"] and idx in (2, 4):
            avoid = [state["history"][-1].get("node_id")]
        run = self._spawn_and_wait_one(
            pid, cancel_ev, title=f"科研 {idx + 1}/7 · {stage['title']}", role=stage["stage_id"],
            task_type=step.get("task_type", research_tasks.MODULE_TYPES[step["module_id"]]),
            custom_instructions=step.get("custom_instructions", ""),
            skill_bindings=step.get("skill_bindings"),
            prompt=method_paper.task_prompt(pipe, idx), task_category=step["task_category"],
            permission_mode=step["permission_mode"], workspace_dir=str(code if idx in (1, 2) else ws),
            preferred_protocol=step["preferred_protocol"], node_order=order, prefer_exclude_nodes=avoid,
            requires_commands=idx in (1, 3, 5, 6),
            exclude_domains=ATOMIC_MODULES[step["module_id"]]["auto_exclude_domains"],
            node_models={} if step.get("inherit_plan_order") else step["node_models"],
            skills=skills, timeout_seconds=cfg["step_timeout_seconds"],
            **({"node_choices": step["node_choices"]} if step.get("node_choices") else {}),
            client_source=pipe["client_source"],
        )
        if cancel_ev.is_set() or self._closing:
            raise PipelineCancelled()
        raw = run.get("result_text") or ""
        result = _extract_tagged_json(raw, "RESEARCH_RESULT")
        allowed = method_paper.decisions(idx, cfg, state)
        decision, summary, files = method_paper.decode_result(result, idx, allowed)
        if idx == 0 and existing:
            state["actions"] = method_paper.assess_existing(cfg, result)
            if "experiments" not in state["actions"]:
                for skipped in pipe["stages"][1:3]:
                    skipped.update(status="skipped", summary="本次提升复用已有成果，无需补实验。")
            else:
                state["protocol"] = result["protocol"]
        elif idx == 0:
            state["protocol"] = result["protocol"]
        scores = self._check_experiments(state, code, idx, existing)
        if idx == 2 and "evidence_digests" not in state:
            rank = method_paper.rank_scores(scores, state)
            if (type(result.get("rank")) is not int or result["rank"] != rank or state["rank"] != rank
                    or (decision == "first") != (rank == 1)):
                raise ValueError("评估结论与实际综合排名不一致。")
        if existing and decision == "supplement":
            protocol = result.get("protocol", state.get("protocol"))
            method_paper.validate_experiment(protocol)
            if "scores_path" in state:
                state.setdefault("accepted_experiments", []).append({
                    k: state[k] for k in ("scores_path", "scores_sha256", "evidence_digests") if k in state
                })
                for k in ("scores_path", "scores_sha256", "evidence_digests", "rank"):
                    state.pop(k, None)
            state["protocol"] = protocol
            if "experiments" not in state["actions"]:
                state["actions"].append("experiments")
            for experiment in pipe["stages"][1:3]:
                if experiment["status"] == "skipped":
                    experiment.update(status="pending", summary="")
        if existing:
            self._check_existing_assets(pipe, idx, result)
        if idx == 6 or (idx == 3 and not existing):
            self._check_paper_files(pipe, result, idx)
        if not existing and idx >= 3:
            manuscript = Path(artifacts["manuscript_path"])
            _reject_linked_ancestors(manuscript, stop=ws)
            digest = hashlib.sha256(manuscript.read_bytes()).hexdigest()
            if idx == 4 and digest != state["paper_sha256"]:
                raise ValueError("审稿期间主稿发生变化，请重新核对版本。")
            if idx == 5 and (files or digest != state["paper_sha256"]):
                state["accepted"] = False
            state["paper_sha256"] = digest
        round_no = method_paper.round_number(idx, state)
        sequence = len(state["history"]) + 1
        path = Path(cfg["pipeline_dir"]) / f"{sequence:03d}_{stage['stage_id']}_{uuid.uuid4().hex[:8]}.md"
        _write_pipeline_file(path, raw, boundary=ws)
        label = method_paper.TAKEOVER_TITLES[idx] if existing else method_paper.STAGES[idx][1]
        title = f"research: {label} · 第 {round_no} 轮 ({pid})"
        commits = git.commit(title, files) if git else []
        state.pop("git_baseline", None)
        state.pop("writing_stage", None)
        stage["run_ids"].append(run["id"])
        stage["artifacts"].append(str(path))
        state["history"].append({
            "stage": idx + 1, "round": round_no, "sequence": sequence, "decision": decision,
            "summary": summary, "path": str(path), "commits": commits, "run_id": run["id"],
            "node_id": run.get("node_id"), "model": run.get("model"),
        })
        if idx == 1:
            state["experiment_pending"] = decision
            if decision == "monitor":
                state["phase"] = f"实验第 {round_no} 轮 · 静默监督，每 {cfg['monitor_minutes']} 分钟检查"
            self._save_pipeline_state(pid, stages_json=pipe["stages"], artifacts_json=artifacts,
                                      current_action=state["phase"])

    def _requires_handoff(self, cfg):
        if execution_mode(cfg, stored=True) == "stage_by_stage":
            return True
        task_id = cfg.get("task_id")
        return bool(task_id and self.research.get(task_id)["status"] == "waiting_user")

    def _run_method_paper(self, pipe, idx, cancel_ev):
        # A single worker retains ownership until a real handoff, interruption or completion.
        while True:
            idx = self._run_method_stage(pipe, idx, cancel_ev)
            if idx is None:
                return
            self._validate_pending_stages(pipe, idx)

    def _run_method_stage(self, pipe, idx, cancel_ev) -> int | None:
        pid, cfg, stages = pipe["id"], pipe["config"], pipe["stages"]
        artifacts = pipe["artifacts"]
        state = artifacts["research"]
        ws = Path(pipe["workspace_dir"])
        code = Path(pipe["code_workspace_dir"] or ws)
        if cancel_ev.is_set() or self._closing:
            raise PipelineCancelled()
        stage = stages[idx]
        if state.get("active_stage") != idx:
            if idx in (1, 4):
                kind = "experiment" if idx == 1 else "review"
                count = state[f"{kind}_round"]
                state[f"{kind}_round"] += 1
                if idx == 1:
                    state["run_id"] = f"{pid}_exp_{count + 1}"
                    state.pop("event_id", None)
                    state.pop("monitor", None)
            state["active_stage"] = idx
        if not state.get("experiment_pending"):
            state["phase"] = stage["title"]
        stage.update(status="running", started_at=utc_now(), finished_at=None, summary="")
        self._save_pipeline_state(pid, current_stage_idx=idx, current_action=state["phase"],
                                  stages_json=stages, artifacts_json=artifacts)
        if not state.get("experiment_pending"):
            self._method_task(pipe, idx, code, cancel_ev)
        if idx == 1:
            self._await_experiment(pipe, code, cancel_ev)
        last = state["history"][-1]
        stage.update(status="completed", finished_at=utc_now(), summary=last["summary"])
        state.pop("active_stage", None)
        following = method_paper.next_stage(idx, last["decision"], state)
        done = following is None
        if not done:
            idx = following
            stages[idx].update(status="pending", summary="", started_at=None, finished_at=None)
        state["phase"] = "已定稿" if done else stages[idx]["title"]
        action = state["phase"]
        status = "completed" if done else "running"
        error = None
        if not done and idx in (1, 4):
            kind, label = ("experiment", "实验") if idx == 1 else ("review", "审稿")
            count = state[f"{kind}_round"]
            if count >= cfg[f"max_{kind}_rounds"]:
                state["limit_reached"] = True
                status = "failed"
                action = state["phase"] = f"已达到 {count} 轮{label}上限"
                error = f"{action}，保留已有成果，未定稿。调整预算后可另行启动。"
        if status == "running" and self._requires_handoff(cfg):
            state["handoff_id"] = uuid.uuid4().hex
            status = "awaiting_agent"
            action = f"等待主 Agent 派发第 {idx + 1} 阶段 · {state['phase']}"
        if cancel_ev.is_set() or self._closing:
            # Persist a completed task before honouring cancellation at the dispatch boundary.
            state.pop("handoff_id", None)
            self._save_pipeline_state(pid, current_stage_idx=idx, stages_json=stages, artifacts_json=artifacts)
            raise PipelineCancelled()
        _write_pipeline_file(
            Path(cfg["pipeline_dir"]) / "pipeline_manifest.json",
            json.dumps({"pipeline_id": pid, "updated_at": utc_now(), "artifacts": artifacts,
                        "stages": stages}, ensure_ascii=False, indent=2), boundary=ws,
        )
        self._save_pipeline_state(pid, status=status, current_action=action, current_stage_idx=idx,
                                  stages_json=stages, artifacts_json=artifacts, error_message=error,
                                  finished_at=utc_now() if done or error else None)
        if done:
            self._notify_complete(pipe)
        return idx if status == "running" else None

    def _notify_complete(self, pipe):
        if self.subagents.get_settings().get("notify_on_complete") and callable(self.subagents._on_notify):
            try:
                self.subagents._on_notify("科研流水线已完成", f"「{pipe['title']}」已完成全部 {len(pipe['stages'])} 个阶段。")
            except Exception:
                pass

    def _step_signature(self, pipe, idx, position, artifact=None):
        """Check a same-run checkpoint against the manuscript, dependencies and effective instructions."""
        cfg = pipe["config"]
        step = pipe["stages"][idx]["steps"][position]
        key = step["task_type"]
        policy = self.research.policy(key)
        task = self.research.get(cfg["task_id"]) if cfg.get("task_id") else {}
        project = task.get("project", {})
        # A routing change for the missing worker does not invalidate an already delivered report.
        instructions = step["custom_instructions"]
        if not pipe.get("template_id"):
            instructions = policy.get("instructions") or instructions
        signature = [
            pipe["topic"], key, step["title"], step["module_id"], step["permission_mode"],
            step["writing_mode"], step["review_mode"], self.research.purpose(key), instructions,
            self.research.skills(key), step.get("skill_bindings", policy.get("skill_bindings")),
            self.research.data["preferences"],
            project.get("conventions"), project.get("experiment_protocol"), task.get("resources"), task.get("focus"),
        ]
        paths = [project.get("manuscript_filename"), cfg["manuscript_filename"]]
        if idx:
            paths.extend(pipe["stages"][idx - 1].get("outputs_after", {}).values())
        root = Path(pipe["workspace_dir"])

        def fingerprint(name):
            path = root / name
            if not path.is_relative_to(root) or ".." in path.parts:
                raise ValueError("步骤校验文件超出工作区范围。")
            _reject_linked_ancestors(path, stop=root)
            checksum = None
            if path.is_file():
                with path.open("rb") as stream:
                    checksum = hashlib.file_digest(stream, "sha256").hexdigest()
            return [str(path), checksum]

        signature.extend(fingerprint(p) for p in dict.fromkeys(filter(None, paths)))
        return {"inputs": hashlib.sha256(json.dumps(signature, sort_keys=True).encode()).hexdigest(),
                "report": fingerprint(artifact) if artifact else None}

    def _run_parallel_stage(self, pipe, idx, artifacts, cancel_ev):
        """Independent siblings see only the previous stage, never a partial result from this one."""
        stage = pipe["stages"][idx]
        steps = stage["steps"]
        policy = stage.get("completion_policy", "all")
        minimum = len(steps) if policy == "all" else stage.get("min_success", 1)
        saved = stage.setdefault("saved_steps", {})
        previous = stage.get("step_results", [])
        results = stage["step_results"] = [
            previous[i] if str(i) in saved else {"title": s["title"], "status": "pending"}
            for i, s in enumerate(steps)
        ]
        base = {**artifacts, "stage_outputs": dict(artifacts["stage_outputs"])}

        def execute(i):
            local = {**base, "stage_outputs": dict(base["stage_outputs"])}
            read_only = steps[i]["permission_mode"] == "workspace_read"
            before = self._step_signature(pipe, idx, i)["inputs"] if read_only else None
            result = self._execute_step(pipe, idx, i, local, cancel_ev, None)
            changes = {k: v for k, v in local.items() if k != "stage_outputs" and v != base.get(k)}
            outputs = {k: v for k, v in local["stage_outputs"].items() if v != base["stage_outputs"].get(k)}
            # Failure to fingerprint a completed write must never cause it to be replayed as a failed step.
            try:
                signature = self._step_signature(pipe, idx, i, result.get("artifact_path"))
            except (OSError, ValueError, KeyError):
                signature = None
            if read_only and (not signature or signature["inputs"] != before):
                raise RuntimeError("任务执行期间主稿、前序结果或要求已改变，请重新核对。")
            return result, {"signature": signature, "outputs": outputs, "changes": changes}

        def record():
            # Merge in declared order even when workers finish in a different order.
            for i in range(len(steps)):
                checkpoint = saved.get(str(i))
                if checkpoint:
                    artifacts["stage_outputs"].update(checkpoint["outputs"])
                    artifacts.update(checkpoint["changes"])
            stage["run_ids"] = [rid for item in results for rid in item.get("run_ids", [])]
            stage["artifacts"] = [r["artifact_path"] for r in results if r.get("artifact_path")]
            stage["gate_notes"] = [note for item in results for note in item.get("gate_notes", [])]
            self._save_pipeline_state(pipe["id"], stages_json=pipe["stages"], artifacts_json=artifacts)

        if saved:
            record()
        with ThreadPoolExecutor(max_workers=min(4, len(steps)), thread_name_prefix="stage-par") as ex:
            futures = {ex.submit(execute, i): i for i in range(len(steps)) if str(i) not in saved}
            for future in as_completed(futures):
                i = futures[future]
                item = results[i]
                try:
                    result, saved[str(i)] = future.result()
                    stage.get("child_batches", {}).pop(str(i), None)
                    item.update(result, status="completed_with_warnings" if result.get("warnings") else "completed")
                except PipelineCancelled:
                    item.update(status="cancelled")
                except Exception as exc:
                    reason = _clip(str(exc) or type(exc).__name__, 400)
                    item.update(status="failed", error_message=reason,
                                gate_notes=[f"「{item['title']}」未完成：{reason}"])
                    if isinstance(exc, ChildFailure):
                        item["run_ids"] = [exc.run_id]
                    if isinstance(exc, BatchFailure):
                        stage.setdefault("child_batches", {})[str(i)] = exc.checkpoint
                        item["run_ids"] = exc.run_ids
                record()
        if cancel_ev.is_set() or self._closing or any(r["status"] == "cancelled" for r in results):
            raise PipelineCancelled()
        failed = [r for r in results if r["status"] == "failed"]
        count = len(saved)
        if count < minimum:
            reasons = "；".join(r["gate_notes"][0] for r in failed)
            raise RuntimeError(f"并行任务成功 {count}/{len(steps)}，至少需要 {minimum} 项。{reasons}")
        if failed:
            stage["gate_notes"].insert(0, f"并行任务成功 {count}/{len(steps)}，至少需要 {minimum} 项，缺少"
                                      + "、".join(f"「{r['title']}」" for r in failed))
        return results

    def _run_pipeline_worker(
        self,
        pipeline_id: str,
        start_stage_idx: int,
        cancel_ev: threading.Event,
        done_ev: threading.Event,
    ):
        try:
            pipe = self.get_pipeline(pipeline_id)
            if pipe["config"].get("workflow") == method_paper.ID:
                self._run_method_paper(pipe, start_stage_idx, cancel_ev)
                return
            stages = pipe["stages"]
            any_warnings = any(s.get("status") == "completed_with_warnings" for s in stages[:start_stage_idx])
            artifacts = dict(pipe["artifacts"] or {})
            artifacts.setdefault("stage_outputs", {})
            ws_dir = Path(pipe["workspace_dir"])
            pipeline_dir = Path(pipe["config"]["pipeline_dir"])

            for idx in range(start_stage_idx, len(stages)):
                if cancel_ev.is_set() or self._closing:
                    raise PipelineCancelled()
                pipe = self.get_pipeline(pipeline_id)
                stages = pipe["stages"]
                stage = stages[idx]
                stage["status"] = "running"
                stage["started_at"] = utc_now()
                self._save_pipeline_state(
                    pipeline_id,
                    status="running",
                    current_stage_idx=idx,
                    current_action=f"正在执行阶段 {idx + 1}/{len(stages)}：{stage['title']}",
                    stages_json=stages,
                )

                steps = stage.get("steps") or []
                stage_run_ids: list[str] = []
                stage_artifacts: list[str] = []
                stage_gates: list[str] = []
                stage_summaries: list[str] = []
                stage_warn = False

                if stage.get("parallel") and len(steps) > 1:
                    results = self._run_parallel_stage(pipe, idx, artifacts, cancel_ev)
                    stage_run_ids, stage_artifacts = stage["run_ids"], stage["artifacts"]
                    stage_gates = stage["gate_notes"]
                    if any(r["status"] == "failed" for r in results):
                        stage_summaries.append(stage_gates[0])
                    stage_summaries.extend(r["summary"] for r in results if r.get("summary"))
                    stage_warn = any(r["status"] != "completed" for r in results)
                else:
                    for s_i in range(len(steps)):
                        res = self._execute_step(pipe, idx, s_i, artifacts, cancel_ev, None)
                        stage_run_ids.extend(res["run_ids"])
                        if res.get("artifact_path"):
                            stage_artifacts.append(res["artifact_path"])
                        stage_gates.extend(res.get("gate_notes") or [])
                        stage_summaries.append(res["summary"])
                        stage_warn = stage_warn or bool(res.get("warnings"))

                any_warnings = any_warnings or stage_warn
                stage["status"] = "completed_with_warnings" if stage_warn else "completed"
                if not stage.get("parallel"):
                    stage.pop("child_batches", None)
                stage["finished_at"] = utc_now()
                stage["run_ids"] = stage_run_ids
                stage["artifacts"] = stage_artifacts
                stage["outputs_after"] = dict(artifacts["stage_outputs"])
                stage["code_node_after"] = artifacts.get("last_code_node_id")
                stage["gate_notes"] = stage_gates
                stage["summary"] = "；".join(stage_summaries)

                _write_pipeline_file(
                    pipeline_dir / "pipeline_manifest.json",
                    json.dumps(
                        {
                            "pipeline_id": pipeline_id,
                            "title": pipe["title"],
                            "updated_at": utc_now(),
                            "completed_stage_index": idx,
                            "artifacts": artifacts,
                            "stages": stages,
                        },
                        ensure_ascii=False,
                        indent=2,
                    ),
                    boundary=ws_dir,
                )

                # Old unbound records keep their stored status. New handoffs belong to the lead.
                if idx + 1 < len(stages) and (stage.get("checkpoint_after") or stage.get("completion_policy") == "collect"
                                             or self._requires_handoff(pipe["config"])):
                    managed = pipe["config"].get("task_id")
                    if managed:
                        artifacts["handoff_id"] = uuid.uuid4().hex
                    self._save_pipeline_state(
                        pipeline_id,
                        status="awaiting_agent" if managed else "waiting_confirm",
                        current_stage_idx=idx + 1,
                        current_action=f"已完成「{stage['title']}」，等待主 Agent 核对并派发（下一阶段 {idx + 2}：{stages[idx + 1]['title']}）",
                        stages_json=stages,
                        artifacts_json=artifacts,
                    )
                    return

                self._save_pipeline_state(
                    pipeline_id,
                    current_stage_idx=min(idx + 1, len(stages) - 1),
                    stages_json=stages,
                    artifacts_json=artifacts,
                )

            final_status = "completed_with_warnings" if any_warnings else "completed"
            final_msg = "整条科研流水线已完成（含门禁复核提示）" if any_warnings else "整条科研流水线已全部完成"
            self._save_pipeline_state(
                pipeline_id,
                status=final_status,
                current_stage_idx=len(stages) - 1,
                current_action=final_msg,
                stages_json=stages,
                artifacts_json=artifacts,
                finished_at=utc_now(),
            )
            self._notify_complete(pipe)

        except PipelineCancelled:
            pipe_now = self.get_pipeline(pipeline_id)
            stages_now = pipe_now["stages"]
            idx_now = pipe_now["current_stage_idx"]
            if 0 <= idx_now < len(stages_now) and stages_now[idx_now].get("status") == "running":
                stages_now[idx_now]["status"] = "cancelled"
                stages_now[idx_now]["finished_at"] = utc_now()
            self._save_pipeline_state(
                pipeline_id,
                status="cancelled",
                current_action="已中止",
                stages_json=stages_now,
                finished_at=utc_now(),
            )
        except Exception as exc:
            err = _clip(str(exc) or type(exc).__name__, 500)
            pipe_now = self.get_pipeline(pipeline_id)
            stages_now = pipe_now["stages"]
            idx_now = pipe_now["current_stage_idx"]
            if 0 <= idx_now < len(stages_now) and stages_now[idx_now].get("status") == "running":
                if isinstance(exc, BatchFailure):
                    key = str(exc.checkpoint["position"])
                    stages_now[idx_now].setdefault("child_batches", {})[key] = exc.checkpoint
                    stages_now[idx_now]["run_ids"] = exc.run_ids
                elif isinstance(exc, ChildFailure):
                    stages_now[idx_now]["run_ids"] = [exc.run_id]
                stages_now[idx_now]["status"] = "failed"
                stages_now[idx_now]["finished_at"] = utc_now()
                stages_now[idx_now]["summary"] = err
            self._save_pipeline_state(
                pipeline_id,
                status="failed",
                current_action=f"阶段 {idx_now + 1} 执行失败（修复配置后可从阶段 {idx_now + 1} 断点续跑）",
                stages_json=stages_now,
                error_message=err,
                finished_at=utc_now(),
            )
        finally:
            with self._lock:
                self._active_pipelines.discard(pipeline_id)
                self._cancel_events.pop(pipeline_id, None)
                self._active_child_runs.pop(pipeline_id, None)
                # A stop can arrive while the worker is publishing a handoff.
                if cancel_ev.is_set() and self.get_pipeline(pipeline_id)["status"] in research_tasks.HANDOFF:
                    self._save_pipeline_state(pipeline_id, status="cancelled", current_action="已中止", finished_at=utc_now())
            done_ev.set()
            self.research.signal()
