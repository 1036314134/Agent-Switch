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

from .storage import atomic_write
from .telemetry import utc_now


BEIJING = timezone(timedelta(hours=8))
# Label, category, default permission for a short standalone assignment.
TYPES = {
    "literature": ("文献调研", "research", "workspace_read"),
    "theory": ("研究方案与理论推导", "research", "workspace_read"),
    "coding": ("代码实现", "coding", "workspace_write"),
    "experiment": ("实验运行", "coding", "workspace_write"),
    "audit": ("实验结果核验", "research", "workspace_read"),
    "writing": ("论文撰写与润色", "writing", "workspace_write"),
    "figures": ("论文制图", "drawing", "workspace_write"),
    "review": ("独立模拟审稿", "research", "workspace_read"),
    "final": ("排版与最终核验", "writing", "workspace_write"),
    "custom": ("其他科研任务", "general", "workspace_read"),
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


def task_type(module, explicit=None):
    name = explicit or MODULE_TYPES[module]
    if name not in TYPES:
        raise ValueError(f"未知科研任务类型 {name}。")
    if module != "custom_task" and name != MODULE_TYPES[module]:
        raise ValueError("内置模块的任务类型固定。临时派工请使用 custom_task。")
    return name


def route(step, order, policy, *, inherited=False):
    """Intersect boundaries. An empty intersection must never enable automatic routing."""
    selected = step.get("node_order") or []
    limits = policy.get("node_order") or []
    candidates = selected or order or limits
    allowed = [n for n in candidates if (not order or n in order) and (not limits or n in limits)]
    if candidates and not allowed:
        raise ValueError(f"「{step['title']}」选择了许可范围以外的节点，请检查任务类型、模板与本次指定范围。")
    if selected and order and not set(selected).issubset(order) and not inherited:
        raise ValueError(f"「{step['title']}」选择了流水线范围以外的节点，请调整节点顺序。")
    pins = {**(step.get("node_models") or {}), **(policy.get("node_models") or {})}
    if selected or limits:
        step["node_order"] = allowed
    step["node_models"] = {n: pins[n] for n in allowed if n in pins}
    if policy and PERMISSIONS.index(step["permission_mode"]) > PERMISSIONS.index(policy["permission_mode"]):
        raise ValueError(f"「{step['title']}」超出任务类型的权限上限。")


class ResearchTasks:
    def __init__(self, pipelines):
        self.pipelines = pipelines
        self.path = pipelines.store.root / "research-tasks.json"
        self.lock = threading.RLock()
        self.changed = threading.Condition()
        self.capacity = threading.Condition()
        self.occupied = {}
        self.generation = 0
        self.data = {"projects": {}, "tasks": {}, "policies": {}, "preferences": ""}
        if self.path.exists():
            self.data.update(json.loads(self.path.read_text(encoding="utf-8")))

    def signal(self):
        with self.changed:
            self.generation += 1
            self.changed.notify_all()

    def _commit(self, data):
        atomic_write(self.path, json.dumps(data, ensure_ascii=False, allow_nan=False).encode())
        self.data = data
        self.signal()
        self.pipelines.subagents._broadcast("research_updated", self.snapshot())

    def snapshot(self, workspace=None, *, history=False):
        with self.lock:
            projects = [deepcopy(p) for p in self.data["projects"].values()
                        if workspace is None or Path(p["workspace_dir"]) == workspace]
            ids = {p["id"] for p in projects}
            return {
                "projects": projects,
                "tasks": [_view(t, history) for t in reversed(list(self.data["tasks"].values()))
                          if t["project_id"] in ids],
                "types": [{"id": k, "name": v[0], "permission_mode": v[2]} for k, v in TYPES.items()],
                "policies": deepcopy(self.data["policies"]), "preferences": self.data["preferences"],
            }

    def configure(self, args):
        from .research_pipeline import normalize_node_models, normalize_node_order
        with self.lock:
            data = deepcopy(self.data)
            if "preferences" in args:
                data["preferences"] = _text(args, "preferences", 4000)
            name = args.get("task_type")
            if name is not None:
                if name not in TYPES:
                    raise ValueError("未知科研任务类型。")
                policy = args.get("policy")
                if policy is None:
                    data["policies"].pop(name, None)
                elif isinstance(policy, dict):
                    order = normalize_node_order(policy.get("node_order", []))
                    permission = policy.get("permission_mode", TYPES[name][2])
                    effort = policy.get("effort", "")
                    limit = policy.get("max_parallel", 0)
                    if permission not in PERMISSIONS or effort not in ("", "none", "low", "medium", "high", "xhigh", "max"):
                        raise ValueError("请检查任务权限或推理强度。")
                    if type(limit) is not int or not 0 <= limit <= 16:
                        raise ValueError("类型并发上限应为 0 至 16。")
                    data["policies"][name] = {
                        "node_order": order, "node_models": normalize_node_models(policy.get("node_models", {}), order),
                        "permission_mode": permission, "effort": effort, "max_parallel": limit,
                        "instructions": _text(policy, "instructions", 4000),
                    }
                else:
                    raise ValueError("任务策略需要对象。")
            self._commit(data)
            return {"research": self.snapshot(), "message": "科研偏好已保存。"}

    def policy(self, name):
        return self.data["policies"].get(name, {})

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
                    "preferences": data["preferences"], "next": "保留 lead_key，仅主 Agent 使用。按需派工，流水线完成后继续判断总目标。"}

    def status(self, args):
        with self.lock:
            if args.get("task_id"):
                task = self.get(args["task_id"])
                return {"task": _view(task, True), "project": deepcopy(task.get("project") or self.data["projects"][task["project_id"]]),
                        "pipelines": self.pipelines.summaries(task["id"]), "preferences": self.data["preferences"]}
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
                    raise ValueError("本地自动推进已停用，请由主 Agent 逐次交接。")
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
            if name not in TYPES or any(args.get(k) for k in ("stages", "template_id", "workflow", "start_mode")):
                raise ValueError("短任务请单独指定有效的 task_type，不可搭配模板、接手或自定义阶段。")
            label, category, permission = TYPES[name]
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
        end = time.monotonic() + timeout
        while True:
            with self.changed:
                before = self.generation
            task = self.get(args.get("task_id"))
            _check_owner(task, args, source)
            ready = []
            for pid in dict.fromkeys(ids):
                pipe = self.pipelines.get_pipeline(pid)
                if pipe["config"].get("task_id") != task["id"]:
                    raise ValueError("不能等待其他科研任务的流水线。")
                if pipe["status"] not in BUSY and not self.pipelines.worker_active(pid):
                    ready.append(pipe)
            left = end - time.monotonic()
            until = remaining(task)
            if (ready or task["status"] != "lead" or left <= 0 or self.pipelines._closing
                    or (until <= 0 and not args.get("drain"))):
                return ready, _view(task), left <= 0
            with self.changed:
                if self.generation == before:
                    self.changed.wait(min(left, until if until > 0 else left))
