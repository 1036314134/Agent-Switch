"""Lead-owned research tasks spanning many short pipelines. No model calls or timers."""
from __future__ import annotations

from contextlib import contextmanager
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json
from pathlib import Path
import re
import secrets
import threading
import time
import uuid

from .skill_bindings import normalize_skill_bindings
from .storage import atomic_write
from .telemetry import utc_now


BEIJING = timezone(timedelta(hours=8))
# Label, category, default permission for a short standalone assignment.
TYPES = {
    "literature": ("文献调研", "research", "workspace_read"),
    "theory": ("研究方案规划", "research", "workspace_read"),
    "coding": ("代码实现", "coding", "workspace_write"),
    "experiment": ("实验运行", "coding", "workspace_write"),
    "audit": ("实验结果核验", "research", "workspace_read"),
    "writing": ("论文撰写与重写", "writing", "workspace_write"),
    "theory_extension": ("丰富理论", "general", "workspace_write"),
    "polish": ("论文语言润色", "writing", "workspace_write"),
    "figure_design": ("论文图设计", "drawing", "workspace_read"),
    "figures": ("论文图绘制", "drawing", "workspace_write"),
    "review": ("独立模拟审稿", "research", "workspace_read"),
    "revision": ("依据审稿意见返修", "writing", "workspace_write"),
    "final": ("排版与最终核验", "writing", "workspace_write"),
    "custom": ("其他科研任务", "general", "workspace_read"),
}
# Presentation groups are independent of the categories used by site restrictions.
TYPE_GROUPS = {
    "research": ("研究与理论", ("literature", "theory", "theory_extension")),
    "experiments": ("代码与实验", ("coding", "experiment", "audit")),
    "writing": ("论文写作", ("writing", "polish")),
    "figures": ("论文制图", ("figure_design", "figures")),
    "review": ("审核与交付", ("review", "revision", "final")),
}
ROUTE_FIELDS = ("node_order", "node_models", "node_choices")
TYPE_PURPOSES = {
    "literature": "围绕研究问题检索并核对原始论文，比较相关工作的假设、方法、数据和局限。列出可追溯的出处，指出哪些证据支持研究动机、哪些问题仍未解决。区分原文结论和自己的推断。",
    "theory": "根据研究目标和已有证据明确问题、假设与评价标准。比较可行方案及其代价，给出推荐方案、关键机制、对照实验和能否定假设的结果，列明实施所需的数据与资源。",
    "coding": "依据已确认的方案检查现有代码、数据接口和运行环境，在授权范围内实现所需功能。用小规模样例或针对性测试核验关键逻辑和边界条件，交付改动说明、复现命令和实际测试结果。",
    "experiment": "按获准的实验方案核对数据划分、参数、随机种子、资源和停止条件。执行指定实验，保存配置、日志与原始结果，汇总完成情况、异常和可复现的运行命令。严格遵守验证集和测试集的使用范围。",
    "audit": "从原始结果、日志和评估代码复核数据划分、指标定义、统计方式与对照条件，抽查关键数值并与表图和正文逐项核对。给出证据位置、差异及其影响，说明哪些结论可以成立、哪些仍缺证据。",
    "writing": "依据现有材料和已核实的结果撰写或重组指定章节。说明研究问题、方法为何有效及证据支持到什么程度，统一符号、术语和引用。保留作者的事实与结论边界，对缺少依据的内容明确标出待核实处。",
    "theory_extension": "检查方法中的定义、假设和推导，找出需要解释的关键机制。补全必要的中间步骤，说明结论的适用条件，并用边界情形或反例检验。将可证明的性质、直观解释和待验证猜想分开表述。",
    "polish": "保留原意、数据、引用和结论范围，逐段改善语法、措辞和句间衔接。统一术语与时态，删去重复和含混表达。遇到可能改变技术含义的歧义，单独列出供作者确认。",
    "figure_design": "阅读图所在章节，提炼读者应从图中看出的核心关系。根据已有方法或数据设计构图、阅读顺序、标注和视觉编码，给出可供绘制的分区草图说明、所需素材、尺寸和图注要点。",
    "figures": "根据设计方案、方法定义或核实过的原始数据绘制论文图。核对箭头、坐标、单位、图例和数值，在目标版面尺寸下检查遮挡与可读性。按要求交付可编辑源文件、导出图和必要的复现说明。",
    "review": "以独立审稿人的视角检查贡献、技术正确性、实验公平性、可复现性和论证完整性。对照原文指出主要优点和问题，按影响排序，给出具体位置、判断依据及可验证的修改建议。",
    "revision": "阅读上一阶段或用户提供的完整审稿意见，对照原稿和原始证据逐条核实。在授权范围内修订稿件，核对相关论述、图表和引用的一致性。逐条说明修改位置和依据，对未采纳或需要补充证据的意见说明原因。缺少意见时请报告，不自行编造意见或启动新实验。",
    "final": "依照目标投稿规范检查版式、页数、匿名要求、图表、公式、引用和附件。编译并逐页查看最终文件，修复授权范围内的问题，再次核对输出，列出交付文件和仍需作者确认的事项。",
    "custom": "根据本次委派明确目标、可用材料、操作边界和验收条件。在授权范围内完成指定工作，交付可核对的结果和依据。遇到缺失输入或需要额外授权的操作，说明影响并交回主代理决定。",
}
# Use paths relative to the skill, leaving personal style selection to paper-workflow.
PAPER_WORKFLOW_MODULES = {
    "literature": ("07-literature/MODULE.md",),
    "theory": ("00-planning/MODULE.md", "05-experiments/references/experiment-design.md"),
    "experiment": ("05-experiments/MODULE.md", "05-experiments/references/setup.md",
                   "05-experiments/references/finalize.md"),
    "audit": ("05-experiments/MODULE.md", "05-experiments/references/result-checks.md"),
    "writing": ("01-writing/MODULE.md", "01-writing/references/terminology-banlist.md"),
    "theory_extension": ("01-writing/MODULE.md", "01-writing/sections/03-problem-method-theory.md"),
    "polish": ("01-writing/MODULE.md", "01-writing/references/verification.md"),
    "figure_design": ("02-figures/MODULE.md", "02-figures/style-selection.md"),
    "figures": ("02-figures/MODULE.md", "02-figures/verification.md"),
    "review": ("06-review/MODULE.md", "06-review/judgment.md"),
    "revision": ("06-review/MODULE.md", "06-review/rebuttal.md", "01-writing/MODULE.md",
                 "01-writing/references/verification.md"),
    "final": ("04-typesetting/MODULE.md", "04-typesetting/references/venue-check.md"),
}
MODULE_TYPES = {
    "lit_survey": "literature", "blueprint_spec": "theory", "code_experiment": "experiment",
    "data_audit": "audit", "section_writer": "writing", "figure_builder": "figures",
    "cross_review": "review", "typeset_archive": "final", "custom_task": "custom",
}
PERMISSIONS = ("workspace_read", "workspace_write", "full_access")
TERMINAL = ("completed", "cancelled")
HANDOFF = ("waiting_confirm", "awaiting_agent")
BUSY = ("running", "pending", "cancelling")
PROJECT_FIELDS = ("name", "venue", "language", "manuscript_filename", "conventions", "kind", "experiment_protocol")


def _text(data, key, size=2000, *, required=False):
    value = data.get(key, "")
    if not isinstance(value, str) or len(value) > size or (required and not value.strip()):
        raise ValueError(f"{key} 需要{'非空' if required else ''}文本，最多 {size} 字。")
    return value.strip()


def _strings(data, key):
    values = data.get(key, [])
    if not isinstance(values, list) or len(values) > 100:
        raise ValueError(f"{key} 需要至多 100 条文本。")
    return list(dict.fromkeys(_text({"item": i}, "item", 600, required=True) for i in values))


def parse_deadline(value, now=None):
    """Store a concrete instant once. Relative Chinese times use Beijing time."""
    if value in (None, ""):
        return None
    if not isinstance(value, str):
        raise ValueError("截止时间需要日期时间或“明早 5 点”。")
    now = (now or datetime.now(BEIJING)).astimezone(BEIJING)
    raw = re.sub(r"\s+", "", value.replace("北京时间", "")).replace("：", ":")
    match = re.fullmatch(
        r"(今天|明天|后天|今晚|明晚|今早|明早)(凌晨|早上|上午|中午|下午|晚上)?"
        r"(\d{1,2}|[一二三四五六七八九十两]{1,3})(?:(?:点|时)(半|\d{1,2}分?)?|:(\d{2}))", raw)
    if match:
        day, period, hour, minute, mm = match.groups()
        if not hour.isdigit():
            numbers = {k: i for i, k in enumerate("零一二三四五六七八九")}
            numbers["两"] = 2
            if "十" in hour:
                tens, _, ones = hour.partition("十")
                hour = 10 * numbers.get(tens or "一", -9) + numbers.get(ones or "零", -99)
            else:
                hour = numbers.get(hour, -1)
        hour = int(hour)
        if day.endswith("晚") or period in ("下午", "晚上", "中午"):
            if 1 <= hour <= 11:
                hour += 12
        minutes = 30 if minute == "半" else int((minute or mm or "0").rstrip("分"))
        offset = {"今": 0, "明": 1, "后": 2}[day[0]]
        try:
            result = (now + timedelta(days=offset)).replace(hour=hour, minute=minutes, second=0, microsecond=0)
        except ValueError:
            raise ValueError("请检查北京时间的小时和分钟。") from None
    else:
        try:
            if not re.search(r"[T ]\d{2}:\d{2}", value):
                raise ValueError
            result = datetime.fromisoformat(value.strip())
            if result.tzinfo is None:
                result = result.replace(tzinfo=BEIJING)
        except ValueError:
            raise ValueError("请使用带日期的时间（如 2030-01-01T05:00:00+08:00）或“明早5点”。") from None
    return result.astimezone(BEIJING).isoformat()


def remaining(task):
    if task.get("deadline"):
        return (datetime.fromisoformat(task["deadline"]) - datetime.now(timezone.utc)).total_seconds()
    return float("inf")


def _hash(key):
    return hashlib.sha256(key.encode()).hexdigest()


def _check_owner(task, args, source):
    key = args.get("lead_key")
    if (not isinstance(key, str) or not hmac.compare_digest(_hash(key), task["owner"])
            or task["client"] != source):
        raise ValueError("仅登记该任务的主 Agent 可操作。请使用原客户端与本次任务的 lead_key。")


def _view(task, history=False):
    result = {k: deepcopy(v) for k, v in task.items() if k not in ("owner", "reports")}
    result["expired"] = remaining(task) <= 0
    if history:
        result["reports"] = deepcopy(task["reports"])
    return result


def task_type(module, explicit=None, types=None):
    name = explicit or MODULE_TYPES[module]
    if not isinstance(name, str) or name not in (types or TYPES):
        raise ValueError(f"未知科研任务类型 {name}。")
    if module != "custom_task" and name != MODULE_TYPES[module]:
        raise ValueError("内置模块的任务类型固定。临时派工请使用 custom_task。")
    return name


def route(step, order, policy, *, inherited=False, template_choices=None, defaults=None, strict=False):
    """Intersect boundaries. An empty intersection must never enable automatic routing."""
    selected = step.get("node_order") or []
    limits = policy.get("node_order") or []
    candidates = selected or order or limits
    allowed = [n for n in candidates if (not order or n in order) and (not limits or n in limits)]
    if candidates and not allowed:
        raise ValueError(f"「{step['title']}」选择了许可范围以外的节点，请检查任务类型、模板与本次指定范围。")
    if selected and order and not set(selected).issubset(order) and not inherited:
        raise ValueError(f"「{step['title']}」选择了流水线范围以外的节点，请调整节点顺序。")
    explicit = step.get("node_choices")
    if explicit or template_choices:
        # Keep interleaved pairs intact. An empty model refers to this node's default,
        # not a wildcard that can bypass the task policy.
        def key(row):
            nid = row["node_id"]
            return nid, row["model"] or (defaults or {}).get(nid, "")

        scope = {key(row) for row in template_choices or []}
        permitted = {key(row) for row in policy_choices(policy)}
        source = explicit or template_choices
        rows = [row for row in source if row["node_id"] in allowed and (not scope or key(row) in scope)
                and (not permitted or key(row) in permitted)]
        # An old step can specify node priority without pinning models. Otherwise
        # keep the pair order unless a run or a parallel child reordered nodes.
        initial = [n for n in choice_route(source)[0] if n in allowed]
        if (selected and not explicit) or initial != allowed:
            rows = dispatch_choices({"node_choices": rows}, {"node_order": allowed})
        if not rows or (strict and explicit and len(rows) != len(explicit)):
            raise ValueError(f"「{step['title']}」的节点与模型不符合流水线范围或当前任务策略，请重新选择。")
        step["node_choices"] = rows
        step["node_order"], step["node_models"] = choice_route(rows)
    else:
        # Old node-only templates continue to follow the live policy's models.
        pins = (policy if limits else step).get("node_models") or {}
        if selected or limits:
            step["node_order"] = allowed
        step["node_models"] = {n: pins[n] for n in allowed if n in pins}
    if (policy and not policy.get("inherit_permissions")
            and PERMISSIONS.index(step["permission_mode"]) > PERMISSIONS.index(policy["permission_mode"])):
        raise ValueError(f"「{step['title']}」超出任务类型的权限上限。")


def normalize_node_choices(value):
    if not isinstance(value, list) or not value:
        raise ValueError("节点与模型的优先级列表不能为空。")
    rows, seen = [], set()
    for row in value:
        if (not isinstance(row, dict) or not isinstance(row.get("node_id"), str)
                or not row["node_id"].strip() or not isinstance(row.get("model", ""), str)):
            raise ValueError("请为每条候选指定节点及有效的模型名称。")
        node_id, model = row["node_id"].strip(), row.get("model", "").strip()
        if len(model) > 200 or (node_id, model) in seen:
            raise ValueError("请为同一节点选择不同的模型，模型名称最多 200 个字符。")
        if (node_id, "") in seen or not model and any(n == node_id for n, _ in seen):
            raise ValueError("同一节点有多条候选时，请分别指定具体模型。")
        seen.add((node_id, model))
        rows.append({"node_id": node_id, "model": model})
    return rows


def choice_route(rows):
    """Project an ordered list of alternatives onto the first model per node."""
    first = {}
    for row in rows:
        first.setdefault(row["node_id"], row["model"])
    return list(first), {nid: model for nid, model in first.items() if model}


def available_choice(node, model):
    """Check a saved choice against the pool without replacing a missing model."""
    return bool(node) and (not model or node.get("source_kind") == "app"
                           or model in (node.get("available_models") or [node.get("model")]))


def policy_choices(policy):
    """Read legacy single-model rules and ordered node/model pairs through one interface."""
    if policy.get("node_choices"):
        return policy["node_choices"]
    pins = policy.get("node_models", {})
    return [{"node_id": n, "model": pins.get(n, "")} for n in policy.get("node_order", [])]


def pool_choices(pool, order):
    """All synced models in pool priority order, within the current run's node boundary."""
    nodes = {n["node_id"]: n for n in pool if n["enabled"] and not n.get("unavailable_reason")}
    return [{"node_id": nid, "model": model}
            for nid in (order or nodes) if nid in nodes
            for model in (nodes[nid].get("available_models") or [nodes[nid].get("model") or ""])]


def dispatch_choices(policy, options):
    order = options["node_order"]
    choices = [c for c in policy_choices(policy) if c["node_id"] in order]
    # Preserve interleaving (A1, B, A2) unless the lead or parallel stage changed node priority.
    if list(dict.fromkeys(c["node_id"] for c in choices)) != order:
        choices.sort(key=lambda c: order.index(c["node_id"]))
    return choices


class ResearchTasks:
    def __init__(self, pipelines):
        self.pipelines = pipelines
        self.path = pipelines.store.root / "research-tasks.json"
        self.lock = threading.RLock()
        self.changed = threading.Condition()
        self.capacity = threading.Condition()
        self.occupied = {}
        self.generation = 0
        self.data = {"projects": {}, "tasks": {}, "policies": {}, "preferences": "", "type_overrides": {},
                     "route_plans": {}}
        if self.path.exists():
            saved = json.loads(self.path.read_text(encoding="utf-8"))
            self.data.update(saved)
            # The former writing policy covered both tasks. Do not widen it on upgrade.
            if "type_overrides" not in saved and "writing" in self.data["policies"]:
                self.data["policies"].setdefault("polish", deepcopy(self.data["policies"]["writing"]))
            # Reuse earlier user-defined IDs so saved policies and template steps stay connected.
            if not saved.get("catalog_version"):
                for key, entry in self.data["type_overrides"].items():
                    for preset in ("theory_extension", "figure_design"):
                        if key not in TYPES and entry["name"] == TYPES[preset][0]:
                            entry["preset"] = preset
                    if not entry.get("purpose"):
                        entry.pop("purpose", None)
            if saved.get("catalog_version", 0) < 2:
                order = self.data.get("type_order", [])
                if "review" in order and "revision" not in order:
                    order.insert(order.index("review") + 1, "revision")
                # Start within the existing writing policy, without carrying over drafting instructions.
                policies = self.data["policies"]
                if "writing" in policies and "revision" not in policies:
                    revision = deepcopy(policies["writing"])
                    revision.pop("instructions", None)
                    if revision.get("permission_mode") != "workspace_read":
                        revision["permission_mode"] = "workspace_write"
                    policies["revision"] = revision
        self.data["catalog_version"] = 2
        self._sync_plans(self.data)

    def signal(self):
        with self.changed:
            self.generation += 1
            self.changed.notify_all()

    def _commit(self, data):
        self._sync_plans(data)
        atomic_write(self.path, json.dumps(data, ensure_ascii=False, allow_nan=False).encode())
        self.data = data
        self.signal()
        self.pipelines.subagents._broadcast("research_updated", self.snapshot())

    def types(self):
        types = TYPES.copy()
        for key, entry in self.data["type_overrides"].items():
            if "preset" in entry:
                types.pop(entry["preset"], None)
            types[key] = (entry["name"], entry["category"], entry["permission_mode"])
        # Keep new types visible even when the saved order predates them.
        ordered = {key: types[key] for key in self.data.get("type_order", []) if key in types}
        return ordered | types

    def preset_id(self, preset):
        return next((key for key, entry in self.data["type_overrides"].items()
                     if entry.get("preset") == preset), preset)

    def purpose(self, key):
        entry = self.data["type_overrides"].get(key, {})
        return entry.get("purpose", TYPE_PURPOSES.get(entry.get("preset", key), ""))

    def recommended_bindings(self, key, *extra_types):
        preset = self.data["type_overrides"].get(key, {}).get("preset", key)
        modules = list(dict.fromkeys(
            path for task in (preset, *extra_types) for path in PAPER_WORKFLOW_MODULES.get(task, ())
        ))
        return [{"name": "paper-workflow", "required": False, "modules": modules}] if modules else []

    def skills(self, key):
        return [item["name"] for item in self.recommended_bindings(key)]

    def group_id(self, key):
        entry = self.data["type_overrides"].get(key, {})
        if "group_id" in entry:
            return entry["group_id"]
        preset = entry.get("preset", key)
        return next((gid for gid, (_, keys) in TYPE_GROUPS.items() if preset in keys), "")

    def type_list(self):
        with self.lock:
            return [{"id": key, "name": name, "category": category, "permission_mode": permission,
                     "purpose": self.purpose(key), "builtin": key in TYPES, "group_id": self.group_id(key),
                     "recommended_skills": self.skills(key), "recommended_skill_bindings": self.recommended_bindings(key)}
                    for key, (name, category, permission) in self.types().items()]

    def _edit_type(self, data, entry):
        if not isinstance(entry, dict):
            raise ValueError("请提供任务类型设置。")
        types = self.types()
        key = _text(entry, "id", 60)
        source = _text(entry, "copy_from", 60)
        if (key and source) or (key or source) and (key or source) not in types:
            raise ValueError("请选择已有的科研任务类型。")
        name = _text(entry, "name", 60, required=True)
        if any(k != key and t[0].casefold() == name.casefold() for k, t in types.items()):
            raise ValueError("已有同名任务类型，请换一个名称。")
        if key or source:
            _, category, permission = types[key or source]
        else:
            category = entry.get("category", "general")
            permission = entry.get("permission_mode", "workspace_read")
            if category not in ("research", "coding", "writing", "drawing", "general") or permission not in PERMISSIONS[:2]:
                raise ValueError("请检查站点任务类别及默认工作区权限。")
        group = entry.get("group_id", self.group_id(source or key))
        if not isinstance(group, str) or group and group not in TYPE_GROUPS:
            raise ValueError("请选择有效的任务分组。")
        key = key or "task_" + uuid.uuid4().hex[:12]
        previous = data["type_overrides"].get(key, {})
        data["type_overrides"][key] = {
            **({"preset": previous["preset"]} if "preset" in previous else {}),
            "name": name, "category": category, "permission_mode": permission, "group_id": group,
            "purpose": _text(entry, "purpose", 600) if "purpose" in entry else self.purpose(source or key),
        }
        if source and source in data["policies"]:
            data["policies"][key] = deepcopy(data["policies"][source])
        return key

    def snapshot(self, workspace=None, *, history=False):
        with self.lock:
            projects = [deepcopy(p) for p in self.data["projects"].values()
                        if workspace is None or Path(p["workspace_dir"]) == workspace]
            ids = {p["id"] for p in projects}
            return {
                "projects": projects,
                "tasks": [_view(t, history) for t in reversed(list(self.data["tasks"].values()))
                          if t["project_id"] in ids],
                "types": self.type_list(),
                "type_groups": [{"id": gid, "name": label} for gid, (label, _) in TYPE_GROUPS.items()],
                "route_plans": deepcopy(self.data["route_plans"]),
                "policies": deepcopy(self.data["policies"]), "preferences": self.data["preferences"],
            }

    def _policy_routes(self, policy, old):
        from .research_pipeline import normalize_node_models, normalize_node_order
        if "node_choices" in policy:
            choices = normalize_node_choices(policy["node_choices"])
            order, pins = choice_route(choices)
            if policy.get("node_order", order) != order or policy.get("node_models", pins) != pins:
                raise ValueError("候选顺序或模型与配置的节点列表不一致。")
        else:
            order = normalize_node_order(policy.get("node_order", []))
            pins = normalize_node_models(policy.get("node_models", {}), order)
            choices = policy_choices({"node_order": order, "node_models": pins})
        prior = {(c["node_id"], c["model"]) for c in policy_choices(old)}
        agents = self.pipelines.subagents
        nodes = {n["node_id"]: n for n in agents.list_pool() if n["enabled"]} if order else {}
        for row in choices:
            node_id, model = row["node_id"], row["model"]
            if (node_id, model) in prior:
                continue  # Preserve stale restrictions until the user removes them.
            if node_id not in nodes:
                raise ValueError("候选节点已停用或移出，请刷新节点池后重新选择。")
            agents._resolve_node_model(nodes[node_id], None, node_models={node_id: model})
        result = {"node_order": order, "node_models": pins}
        if len(choices) > len(order):
            result["node_choices"] = choices
        return result

    @staticmethod
    def _plan(data, key):
        if not isinstance(key, str) or key not in data["route_plans"]:
            raise ValueError("模型方案不存在，请刷新后重新选择。")
        return data["route_plans"][key]

    def _sync_plans(self, data):
        # Keep the effective routing fields for older readers. The plan is the
        # authority and only the route is projected, never task-specific settings.
        for policy in data["policies"].values():
            if "route_plan_id" in policy:
                plan = self._plan(data, policy["route_plan_id"])
                for key in ROUTE_FIELDS:
                    if key in plan:
                        policy[key] = deepcopy(plan[key])
                    else:
                        policy.pop(key, None)

    def _validate_targets(self, names, *, allow_empty=False):
        types = self.types()
        if (not isinstance(names, list) or (not names and not allow_empty)
                or any(not isinstance(name, str) or name not in types for name in names)
                or len(set(names)) != len(names)):
            raise ValueError("请勾选有效且不重复的任务类型。")

    def _apply_routes(self, data, names, routes):
        types = self.types()
        policies = data["policies"]
        for name in names:
            policy = policies.get(name)
            if policy is None:
                if not routes.get("route_plan_id") and not routes.get("node_order"):
                    continue
                # Binding models must not introduce a new permission ceiling.
                policy = {"permission_mode": types[name][2], "inherit_permissions": True}
            policy.pop("route_plan_id", None)
            policy.pop("node_choices", None)
            policy.update(deepcopy(routes))
            policies[name] = policy
            if (not policy.get("route_plan_id") and not policy.get("node_order") and policy.get("inherit_permissions")
                    and policy.get("skill_bindings") is None
                    and not any(policy.get(k) for k in ("instructions", "effort", "max_parallel"))):
                policies.pop(name)

    def _save_plan(self, data, entry):
        if not isinstance(entry, dict) or set(entry) - {"id", "name", "node_choices", "task_types"}:
            raise ValueError("模型方案仅保存名称、模型顺序及关联的任务类型。")
        key = _text(entry, "id", 60)
        old = self._plan(data, key) if key else {}
        name = _text(entry, "name", 60, required=True)
        plans = data["route_plans"]
        if any(k != key and p["name"].casefold() == name.casefold() for k, p in plans.items()):
            raise ValueError("已有同名模型方案，请换一个名称。")
        key = key or "plan_" + uuid.uuid4().hex[:12]
        previous = [t for t, p in data["policies"].items() if p.get("route_plan_id") == key]
        targets = entry.get("task_types", previous)
        self._validate_targets(targets, allow_empty=True)
        # A stale restriction can be retained, but cannot be spread to another task.
        routes = self._policy_routes({"node_choices": entry.get("node_choices")},
                                     {} if set(targets) - set(previous) else old)
        plans[key] = {"id": key, "name": name, **routes}
        for task in set(previous) - set(targets):
            # Detaching preserves the last effective order, before this edit.
            data["policies"][task].pop("route_plan_id")
        self._apply_routes(data, targets, {"route_plan_id": key})
        self._commit(data)
        return {"research": self.snapshot(), "route_plan_id": key,
                "message": f"已保存「{name}」，同步 {len(targets)} 类任务。"}

    def _remove_plan(self, data, key):
        plan = self._plan(data, key)
        for policy in data["policies"].values():
            if policy.get("route_plan_id") == key:
                policy.pop("route_plan_id")
        del data["route_plans"][key]
        self._commit(data)
        return {"research": self.snapshot(), "message": f"已删除「{plan['name']}」，原任务保留各自的模型顺序。"}

    def _batch_routes(self, data, args):
        names = args.get("task_types")
        self._validate_targets(names)
        if set(args) == {"task_types", "node_choices"}:
            # Validate against the current pool once. Stale entries must not spread to new tasks.
            routes = self._policy_routes({"node_choices": args["node_choices"]}, {})
        elif set(args) == {"task_types", "route_plan_id"}:
            plan = self._plan(data, args["route_plan_id"])
            self._policy_routes(plan, {})
            routes = {"route_plan_id": plan["id"]}
        elif set(args) == {"task_types", "use_pool"} and args["use_pool"] is True:
            routes = {"node_order": [], "node_models": {}}
        else:
            raise ValueError("批量设置请指定模型方案、节点与模型顺序，或选择沿用节点池。")
        self._apply_routes(data, names, routes)
        self._commit(data)
        return {"research": self.snapshot(), "message": f"已更新 {len(names)} 类任务的节点与模型顺序。"}

    def configure(self, args):
        with self.lock:
            data = deepcopy(self.data)
            if "route_plan" in args or "remove_route_plan" in args:
                if len(args) != 1:
                    raise ValueError("请单独保存或删除模型方案。")
                if "route_plan" in args:
                    return self._save_plan(data, args["route_plan"])
                return self._remove_plan(data, args["remove_route_plan"])
            if "type_order" in args:
                order = args["type_order"]
                types = self.types()
                if (set(args) != {"type_order"} or not isinstance(order, list) or len(order) != len(types)
                        or not all(isinstance(key, str) for key in order) or set(order) != set(types)):
                    raise ValueError("任务类型顺序须包含全部当前类型且不可重复。请刷新后重试。")
                data["type_order"] = order.copy()
                self._commit(data)
                return {"research": self.snapshot(), "message": "任务类型顺序已保存。"}
            if "task_types" in args or "node_choices" in args or "use_pool" in args or "route_plan_id" in args:
                return self._batch_routes(data, args)
            if "type_definition" in args:
                key = self._edit_type(data, args["type_definition"])
                self._commit(data)
                return {"research": self.snapshot(), "task_type": key, "message": "任务类型已保存。"}
            if "preferences" in args:
                data["preferences"] = _text(args, "preferences", 4000)
            name = args.get("task_type")
            if name is not None:
                types = self.types()
                if not isinstance(name, str) or name not in types:
                    raise ValueError("未知科研任务类型。")
                policy = args.get("policy")
                if policy is None:
                    data["policies"].pop(name, None)
                elif isinstance(policy, dict):
                    old = data["policies"].get(name, {})
                    bindings = normalize_skill_bindings(policy.get("skill_bindings", old.get("skill_bindings")))
                    inline = any(field in policy for field in ROUTE_FIELDS)
                    plan_id = policy.get("route_plan_id", "" if inline else old.get("route_plan_id", ""))
                    if plan_id != "":
                        plan = self._plan(data, plan_id)
                        if inline and policy_choices(self._policy_routes(policy, old)) != policy_choices(plan):
                            raise ValueError("关联方案的任务不能另设模型顺序，请先改为独立设置。")
                        if old.get("route_plan_id") != plan_id:
                            self._policy_routes(plan, {})
                        routes = {"route_plan_id": plan_id}
                    else:
                        routes = self._policy_routes(policy if inline else old, old)
                    # Updating a skill selection must not reset models, permissions or other policy fields.
                    permission = policy.get("permission_mode", old.get("permission_mode", types[name][2]))
                    effort = policy.get("effort", old.get("effort", ""))
                    limit = policy.get("max_parallel", old.get("max_parallel", 0))
                    if permission not in PERMISSIONS or effort not in ("", "none", "low", "medium", "high", "xhigh", "max"):
                        raise ValueError("请检查任务权限或推理强度。")
                    if type(limit) is not int or not 0 <= limit <= 16:
                        raise ValueError("类型并发上限应为 0 至 16。")
                    data["policies"][name] = {
                        **routes,
                        "permission_mode": permission, "effort": effort, "max_parallel": limit,
                        "instructions": _text(policy, "instructions", 4000) if "instructions" in policy else old.get("instructions", ""),
                        **({"skill_bindings": bindings} if bindings is not None else {}),
                    }
                    inherit = old.get("inherit_permissions") or (not old and (plan_id or "skill_bindings" in policy))
                    if inherit and "permission_mode" not in policy:
                        data["policies"][name]["inherit_permissions"] = True
                else:
                    raise ValueError("任务策略需要对象。")
            self._commit(data)
            return {"research": self.snapshot(), "message": "科研偏好已保存。"}

    def policy(self, name):
        return self.data["policies"].get(name, {})

    def set_project_deleted(self, project_id, deleted):
        """Remove a finished project from the dashboard without discarding its history."""
        with self.lock:
            data = deepcopy(self.data)
            project = data["projects"].get(project_id)
            if not project or type(deleted) is not bool:
                raise ValueError("请指定有效的科研项目和操作。")
            if deleted:
                tasks = [t for t in data["tasks"].values() if t["project_id"] == project_id]
                if not tasks or any(t["status"] not in TERMINAL for t in tasks):
                    raise ValueError("请先结束此项目的所有科研任务。")
                ids = {t["id"] for t in tasks}
                if any(p["task_id"] in ids and p["status"] in (*BUSY, *HANDOFF)
                       for p in self.pipelines.summaries()):
                    raise ValueError("项目仍有运行中或待交接的流水线，请在结束后再删除。")
                project["deleted_at"] = utc_now()
            else:
                project.pop("deleted_at", None)
            self._commit(data)

    @contextmanager
    def slot(self, name, cancel):
        with self.capacity:
            while True:
                if cancel.is_set() or self.pipelines._closing:
                    from .research_pipeline import PipelineCancelled
                    raise PipelineCancelled()
                limit = self.policy(name).get("max_parallel", 0)
                if not limit or self.occupied.get(name, 0) < limit:
                    self.occupied[name] = self.occupied.get(name, 0) + 1
                    break
                self.capacity.wait(0.5)
        try:
            yield self.policy(name)
        finally:
            with self.capacity:
                self.occupied[name] -= 1
                self.capacity.notify_all()

    def get(self, task_id):
        task = self.data["tasks"].get(task_id)
        if not task:
            raise ValueError("没有该科研任务。请先用 research_open 登记项目与本次目标。")
        return task

    def _workspace(self, path):
        if not Path(str(path or "")).expanduser().is_absolute():
            raise ValueError("请提供工作区绝对路径。")
        return self.pipelines._validate_workspace_path(path, required=True, label="论文工作区")

    def _options(self, args, task):
        if "cpu_only" in args:
            if type(args["cpu_only"]) is not bool:
                raise ValueError("cpu_only 必须为布尔值。")
            task["cpu_only"] = args["cpu_only"]
        elif "resources" in args and re.fullmatch(r"(?:仅(?:使用|用|允许)?cpu|只(?:能)?(?:使用|用)cpu|cpuonly|cpu限定)",
                                                   re.sub(r"\s+", "", str(args["resources"]).lower())):
            task["cpu_only"] = True
        if "deadline" in args:
            task["deadline"] = parse_deadline(args["deadline"])
        for field in ("goal", "focus", "resources", "stop_condition", "action", "version", "summary"):
            if field in args:
                task[field] = _text(args, field, 4000, required=field == "goal")
        for field in ("issues", "artifacts"):
            if field in args:
                task[field] = _strings(args, field)

    def open(self, args, source):
        workspace = self._workspace(args.get("workspace_dir"))
        with self.lock:
            data = deepcopy(self.data)
            project = next((p for p in data["projects"].values() if Path(p["workspace_dir"]) == workspace), None)
            if not project:
                project = {"id": uuid.uuid4().hex[:16], "workspace_dir": str(workspace), "name": workspace.name}
                data["projects"][project["id"]] = project
            project.pop("deleted_at", None)
            for old in data["tasks"].values():
                if old["project_id"] == project["id"] and old["status"] not in TERMINAL:
                    raise ValueError(f"此项目已有进行中的任务 {old['id']}，请接续原任务或先中止，避免重复派工。")
            for field in PROJECT_FIELDS:
                if field in args:
                    project[field] = _text(args, field, 4000 if field in ("conventions", "experiment_protocol") else 300,
                                           required=field == "name")
            if project.get("manuscript_filename"):
                manuscript = Path(project["manuscript_filename"])
                if (manuscript.anchor or ".." in manuscript.parts or manuscript.suffix.lower() not in (".md", ".tex")
                        or not (workspace / manuscript).resolve().is_relative_to(workspace)):
                    raise ValueError("主稿需为论文目录内的 .md 或 .tex 相对路径。")
            if project.get("language") and project["language"] not in ("en", "zh", "bilingual"):
                raise ValueError("language 需要 en、zh 或 bilingual。")
            if "code_workspace_dir" in args:
                project["code_workspace_dir"] = str(self._workspace(args["code_workspace_dir"])) if args["code_workspace_dir"] else ""
            key = secrets.token_urlsafe(24)
            now = utc_now()
            if type(args.get("allow_git_commit", False)) is not bool:
                raise ValueError("本地提交授权必须为布尔值。")
            task = {
                "id": uuid.uuid4().hex[:16], "project_id": project["id"], "client": source, "owner": _hash(key),
                "project": deepcopy(project),
                "goal": _text(args, "goal", 4000, required=True), "status": "lead", "action": "主 Agent 评估现状",
                "created_at": now, "updated_at": now, "reports": [], "issues": [], "artifacts": [],
                "allow_git_commit": args.get("allow_git_commit", False), "cpu_only": False,
            }
            self._options(args, task)
            if remaining(task) <= 0:
                raise ValueError("截止时间已过，请核对日期和时区。")
            data["tasks"][task["id"]] = task
            self._commit(data)
            return {"task_id": task["id"], "lead_key": key, "task": _view(task), "project": deepcopy(project),
                    "preferences": data["preferences"],
                    "next": "仅主 Agent 保管 lead_key。将确定的步骤合并到一条流水线，派工后用 wait=true 静默等待。"
                            "外层工具也应长时间阻塞，避免短轮询、并行改稿和定时汇报。收到结果或中断后再判断下一步。"}

    def status(self, args):
        with self.lock:
            if args.get("task_id"):
                task = self.get(args["task_id"])
                return {"task": _view(task, True), "project": deepcopy(task.get("project") or self.data["projects"][task["project_id"]]),
                        "pipelines": self.pipelines.summaries(task["id"]), "preferences": self.data["preferences"],
                        "types": self.type_list()}
            return self.snapshot(self._workspace(args["workspace_dir"]) if args.get("workspace_dir") else None)

    def update(self, args, source, *, emergency=False):
        with self.lock:
            current = self.get(args.get("task_id"))
            if not emergency:
                _check_owner(current, args, source)
            if current["status"] in TERMINAL:
                raise ValueError("此科研任务已经结束。继续研究请登记新的任务。")
            data = deepcopy(self.data)
            task = data["tasks"][current["id"]]
            status = "cancelled" if emergency else args.get("status", task["status"])
            if status not in ("lead", "waiting_user", *TERMINAL):
                raise ValueError("未知科研任务状态。")
            active = [p for p in self.pipelines.summaries(task["id"]) if p["status"] in (*BUSY, *HANDOFF)]
            if status == "completed":
                if active:
                    raise ValueError("还有运行中或待主 Agent 交接的流水线，不能宣布完成。")
                _text(args, "summary", 4000, required=True)
            if status == "waiting_user":
                _text(args, "action", 4000, required=True)
            if not emergency:
                self._options(args, task)
            if status == "lead" and current["status"] == "waiting_user" and not args.get("action"):
                task["action"] = "主 Agent 继续处理"
            if status == "cancelled":
                task["action"] = "已中止，停止后续派工"
            if status == "completed":
                task["action"] = args.get("action") or "已完成交付"
            task["status"] = status
            task["updated_at"] = utc_now()
            if any(k in args for k in ("version", "summary", "issues", "artifacts")) or status in TERMINAL:
                report = {k: task[k] for k in ("updated_at", "version", "issues", "artifacts", "action", "status") if k in task}
                report["summary"] = _text(args, "summary", 4000)
                if args.get("pipeline_id"):
                    pipe = self.pipelines.get_pipeline(args["pipeline_id"])
                    if pipe["config"].get("task_id") != task["id"]:
                        raise ValueError("该流水线不属于本次科研任务。")
                    report["pipeline_id"] = pipe["id"]
                task["reports"].append(report)
            self._commit(data)
            if status == "cancelled":
                for p in active:
                    self.pipelines.cancel_pipeline(p["id"])
            return {"task": _view(task)}

    @contextmanager
    def dispatch(self, args, source, *, pipe=None, cancel=False):
        """Serialize authorization, cut-off and registration against stop/update, never the wait."""
        with self.lock:
            task = self.get(args.get("task_id"))
            _check_owner(task, args, source)
            if pipe and pipe["config"].get("task_id") != task["id"]:
                raise ValueError("该流水线不属于本次科研任务。")
            if not cancel:
                if task["status"] != "lead":
                    raise ValueError("任务已结束或正在等待用户授权，不能派工。")
                if remaining(task) <= 0 and not (pipe and pipe["status"] in HANDOFF
                                                and args.get("from_stage") is None):
                    raise ValueError("已到截止时间。仅可完成当前流水线的正常交接，不能新开或重跑。")
                if args.get("auto_continue"):
                    raise ValueError("不支持 auto_continue。请由主 Agent 用 execution_mode 选择单条流水线的执行模式。")
            yield task, self.data["projects"][task["project_id"]]

    def prepare(self, args, task, project):
        # Never copy lead credentials into run metadata, prompts or child processes.
        request = {k: v for k, v in args.items() if k != "lead_key"}
        for field in ("workspace_dir", "code_workspace_dir"):
            allowed = Path(project.get(field) or project["workspace_dir"])
            actual = self._workspace(args.get(field) or allowed)
            if not actual.is_relative_to(allowed):
                raise ValueError(f"{field} 必须位于本项目登记的目录内。")
            request[field] = str(actual)
        for field in ("venue", "language"):
            if project.get(field):
                request.setdefault(field, project[field])
        if args.get("start_mode") == "existing" and project.get("manuscript_filename"):
            request.setdefault("manuscript_filename", project["manuscript_filename"])
        if args.get("git_commit") and not task["allow_git_commit"]:
            raise ValueError("本次科研任务未授权自动提交。")
        if not task["allow_git_commit"]:
            request["git_commit"] = False
        if "permission_mode" in args and "task_type" not in args:
            raise ValueError("permission_mode 仅用于短任务。模板和自定义阶段请逐步指定权限。")
        if "task_type" in args:
            name = args["task_type"]
            types = self.types()
            if not isinstance(name, str) or name not in types or any(args.get(k) for k in ("stages", "template_id", "workflow", "start_mode")):
                raise ValueError("短任务请单独指定有效的 task_type，不可搭配模板、接手或自定义阶段。")
            label, category, permission = types[name]
            cap = self.policy(name).get("permission_mode", permission)
            permission = min(permission, cap, key=PERMISSIONS.index)
            if args.get("permission_mode", permission) not in PERMISSIONS:
                raise ValueError("无效的短任务权限。")
            request["stages"] = [{"module_id": "custom_task", "task_type": name,
                                  "title": args.get("title") or label, "task_category": category,
                                  "permission_mode": args.get("permission_mode") or permission}]
            topic = " ".join(str(args.get("topic") or "").split())
            brief = topic[:41] + "…" if len(topic) > 42 else topic
            request.setdefault("title", f"{label} · {brief}" if brief else label)
        return request

    def wait(self, args, source, timeout):
        ids = args.get("pipeline_ids")
        if not isinstance(ids, list) or not 1 <= len(ids) <= 100 or not all(isinstance(i, str) and i for i in ids):
            raise ValueError("请提供本任务内 1 至 100 个流水线 ID。")
        task = self.get(args.get("task_id"))
        _check_owner(task, args, source)
        wait_all = args.get("wait_all", False)
        if type(wait_all) is not bool:
            raise ValueError("wait_all 必须为布尔值。")
        return self._wait_for_pipelines(task["id"], ids, timeout, drain=args.get("drain", False),
                                       wait_all=wait_all)

    def wait_one(self, pipe, timeout, *, drain=False):
        """A pipeline snapshot may be read without an owner key. Never return task data here."""
        pid = pipe["id"]
        task_id = pipe["config"].get("task_id")
        if not task_id or task_id not in self.data["tasks"]:
            current = self.pipelines.wait_pipeline(pid, timeout_seconds=timeout)
            return current, "timeout" if current["status"] in BUSY else None
        ready, task, timed_out = self._wait_for_pipelines(task_id, [pid], timeout, drain=drain)
        if ready:
            return ready[0], None
        current = self.pipelines.get_pipeline(pid)
        if task["status"] != "lead":
            return current, task["status"]
        if task["expired"] and not drain:
            return current, "deadline"
        return current, "timeout" if timed_out else "interrupted"

    def _wait_for_pipelines(self, task_id, ids, timeout, *, drain, wait_all=False):
        end = time.monotonic() + timeout
        ids = list(dict.fromkeys(ids))
        while True:
            with self.changed:
                before = self.generation
            task = self.get(task_id)
            ready = []
            for pid in ids:
                pipe = self.pipelines.get_pipeline(pid)
                if pipe["config"].get("task_id") != task["id"]:
                    raise ValueError("不能等待其他科研任务的流水线。")
                if pipe["status"] not in BUSY and not self.pipelines.worker_active(pid):
                    ready.append(pipe)
            left = end - time.monotonic()
            until = remaining(task)
            # Only coalesce normal deliveries. A handoff or interruption needs a decision.
            deliver = bool(ready) and (not wait_all or len(ready) == len(ids) or any(
                p["status"] not in ("completed", "completed_with_warnings") for p in ready))
            if (deliver or task["status"] != "lead" or left <= 0 or self.pipelines._closing
                    or (until <= 0 and not drain)):
                return ready, _view(task), not deliver and left <= 0
            with self.changed:
                if self.generation == before:
                    self.changed.wait(min(left, until if until > 0 else left))
