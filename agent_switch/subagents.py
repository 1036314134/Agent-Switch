"""Local Subagent pool, concurrency scheduler, CLI-direct runners, and live event stream."""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import http.client
import json
import math
import os
from pathlib import Path
import queue
import re
import sqlite3
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

from .aggregation import MODEL_ID, model_list
from .agy_runner import run_agy_direct
from .app_nodes import AGY_MODEL, app_profile, find_app_commands, find_codex_app_command
from .codex_cli_runner import BLOCKED_SUBAGENT_SKILLS, discover_host_skills, run_codex_cli_direct, with_skill_guidance
from .codex_terminal_runner import run_codex_terminal_direct
from .gemini_cli_runner import run_gemini_cli_direct
from .network import validate_url
from .proxy import NoRedirect, validate_upstream
from .research_pipeline import ResearchPipelineManager, normalize_node_models, normalize_node_order
from .research_tasks import available_choice, normalize_node_choices, remaining
from .skill_bindings import SkillReadCheck, available_modules, normalize_skill_bindings, resolve_bindings
from .subagent_isolation import (
    DEFAULT_VERIFY_TIMEOUT_SECONDS,
    QUARANTINE_POLICY_NOTICE,
    UNSTRUCTURED_NOTICE,
    capture_git_snapshot,
    cleanup_managed_quarantine,
    compile_prompt_with_contract,
    compute_scope_audit,
    extract_and_sanitize_message,
    run_verification_gate,
    safe_file_token,
    save_quarantine_contract,
    to_string_list,
    write_quarantine_file,
)
from .telemetry import utc_now


CLI_MODES_BY_PROTOCOL = {"openai": ("codex_cli", "codex_terminal"), "gemini": ("gemini_cli",)}
PERMISSION_MODES = ("workspace_read", "workspace_write", "full_access")
PERMISSION_RANK = {"none": 0, "read_only": 1, "workspace_read": 2, "workspace_write": 3, "full_access": 4}
PERMISSION_LABELS = {
    "none": "纯文本推理",
    "read_only": "只读工作区",
    "workspace_read": "工作区只读",
    "workspace_write": "工作区修改",
    "full_access": "完全访问 (Full Access)",
}
TASK_CATEGORIES = ("coding", "research", "writing", "drawing", "general")
TASK_CATEGORY_LABELS = {
    "coding": "编程与代码工程",
    "research": "技术分析与检索",
    "writing": "写作与翻译润色",
    "drawing": "画图与图表制作",
    "general": "其他常规任务",
}
TASK_CATEGORY_SHORT_LABELS = {
    "coding": "编程",
    "research": "检索分析",
    "writing": "写作润色",
    "drawing": "画图",
    "general": "常规",
}
ACTIVE_STATUSES = ("pending", "queued", "running", "waiting", "cancelling")
TERMINAL_STATUSES = ("completed", "failed", "cancelled")
MAX_SSE_SUBSCRIBERS = 32
RETRYABLE_HTTP_CODES = frozenset({408, 409, 429, 500, 502, 503, 504})
COOLDOWN_HTTP_CODES = frozenset({401, 403, 404, 408, 409, 429, 500, 502, 503, 504})
MODEL_FALLBACK_HTTP_CODES = frozenset({400, 404, 422, 503})
_ACCOUNT_LIMIT_RE = re.compile(r"concurrency limit|limit exceeded for account|账号.{0,12}限流|并发.{0,8}(?:限制|上限)", re.I)
_SITE_FAILURE_RE = re.compile(
    r"(?:stream disconnected|error sending request|rate limit|exceeded retry limit|timed? out"
    r"|执行超时|连接|中断|没有收到完成事件|没有返回最终回答|未记录最终回答|未收到最终回答)",
    re.I,
)
_TRANSPORT_FAILURE_RE = re.compile(
    r"(?:stream disconnected|error sending request|fetch failed|timed? out|执行超时|连接|中断)",
    re.I,
)
_MODEL_FALLBACK_RE = re.compile(
    r"(?:rate limit|model\b.*(?:not found|not supported|unavailable|invalid|does not exist)|no available channel|暂无可用渠道)",
    re.I,
)
MAX_RESULT_TEXT = 128 * 1024
MAX_PROMPT_TEXT = 128 * 1024
DEFAULT_TIMEOUT_SECONDS = 600
DEFAULT_WAIT_TIMEOUT_SECONDS = 1800
OUTPUT_ISOLATION_MODES = ("all", "coding_only", "off")
DEFAULT_SUBAGENT_SETTINGS = {
    "retention_max_runs": 100,
    "retention_days": 7,
    "notify_on_complete": True,
    "default_permission_mode": "workspace_write",
    "output_isolation": True,
    "output_isolation_mode": "all",
}


class UpstreamCallError(RuntimeError):
    def __init__(self, message: str, *, http_status: int | None = None, retryable: bool = False):
        super().__init__(message)
        self.http_status = http_status
        self.retryable = retryable


class RunCancelled(RuntimeError):
    pass


class NodeDisabled(ValueError):
    """A disabled pool member is distinct from a user cancelling the run."""


def _clip(text: str | None, limit: int = 300) -> str:
    if not isinstance(text, str):
        return ""
    text = text.strip()
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _clean_tags(value) -> list[str]:
    if isinstance(value, str):
        raw = [part.strip() for part in re.split(r"[,，\s]+", value) if part.strip()]
    elif isinstance(value, list):
        raw = [str(part).strip() for part in value if str(part).strip()]
    else:
        return []
    result = []
    for item in raw:
        item = item[:32]
        if item and item not in result:
            result.append(item)
        if len(result) >= 12:
            break
    return result


def extract_node_domain(url_or_domain: str | None) -> str:
    raw = str(url_or_domain or "").strip()
    if not raw:
        return ""
    parsed = urllib.parse.urlsplit(raw if "://" in raw else "https://" + raw)
    host = (parsed.hostname or "").strip().lower().strip(".")
    return host


def _clean_domain_list(value) -> list[str]:
    if isinstance(value, str):
        parts = [p.strip() for p in re.split(r"[,，;；\s]+", value) if p.strip()]
    elif isinstance(value, list):
        parts = [str(p).strip() for p in value if str(p).strip()]
    else:
        return []
    out: list[str] = []
    for item in parts:
        dom = extract_node_domain(item)
        if not dom or not re.fullmatch(r"[a-z0-9](?:[a-z0-9.:-]{0,251}[a-z0-9])?", dom):
            continue
        if dom not in out:
            out.append(dom)
        if len(out) >= 32:
            break
    return out


def _domain_matches(node_domain: str, target_domain: str) -> bool:
    nd = (node_domain or "").strip().lower()
    td = (target_domain or "").strip().lower()
    return bool(nd and td and (nd == td or nd.endswith("." + td)))


def _clean_keywords(value) -> list[str]:
    if isinstance(value, str):
        parts = [p.strip() for p in re.split(r"[\r\n,，;；]+", value) if p.strip()]
    elif isinstance(value, list):
        parts = [str(p).strip() for p in value if str(p).strip()]
    else:
        return []
    out: list[str] = []
    seen_lower: set[str] = set()
    for item in parts:
        cleaned = item[:64]
        low = cleaned.lower()
        if cleaned and low not in seen_lower:
            seen_lower.add(low)
            out.append(cleaned)
        if len(out) >= 32:
            break
    return out


def _domain_policy_summary(
    allowed_categories: list[str],
    require_workspace: bool,
    blocked_keywords: list[str],
    rules_text: str,
    *,
    disable_output_contract: bool = False,
    disallow_skills: bool = False,
) -> str:
    parts: list[str] = []
    if len(allowed_categories) < len(TASK_CATEGORIES):
        if len(allowed_categories) <= 2:
            parts.append("仅限：" + " / ".join(TASK_CATEGORY_SHORT_LABELS.get(c, c) for c in allowed_categories))
        else:
            denied = [c for c in TASK_CATEGORIES if c not in allowed_categories]
            parts.append("禁止：" + " / ".join(TASK_CATEGORY_SHORT_LABELS.get(c, c) for c in denied))
    if require_workspace:
        parts.append("需工作区")
    if disallow_skills:
        parts.append("禁挂Skill")
    if disable_output_contract:
        parts.append("原生直通")
    if blocked_keywords:
        parts.append(f"禁词 {len(blocked_keywords)} 项")
    if rules_text:
        parts.append("含站规说明" if parts else "已设站规说明")
    return " · ".join(parts) if parts else "无特殊限制"


def _normalize_domain_policy(domain: str, raw: dict | None) -> dict:
    cfg = raw if isinstance(raw, dict) else {}
    if isinstance(cfg.get("allowed_categories"), list):
        wanted = {str(x).strip().lower() for x in cfg["allowed_categories"] if str(x).strip()}
        cats = [c for c in TASK_CATEGORIES if c in wanted] or list(TASK_CATEGORIES)
    else:
        cats = list(TASK_CATEGORIES)
    req_ws = bool(cfg.get("require_workspace", False))
    disable_contract = bool(cfg.get("disable_output_contract", False))
    disallow_skills = bool(cfg.get("disallow_skills", False))
    keywords = _clean_keywords(cfg.get("blocked_keywords", []))
    rules_text = str(cfg.get("rules_text") or "").strip()[:2000]
    restricted = bool(
        len(cats) < len(TASK_CATEGORIES)
        or req_ws
        or disable_contract
        or disallow_skills
        or keywords
        or rules_text
    )
    return {
        "domain": domain,
        "allowed_categories": cats,
        "require_workspace": req_ws,
        "disable_output_contract": disable_contract,
        "disallow_skills": disallow_skills,
        "blocked_keywords": keywords,
        "rules_text": rules_text,
        "restricted": restricted,
        "summary": _domain_policy_summary(
            cats,
            req_ws,
            keywords,
            rules_text,
            disable_output_contract=disable_contract,
            disallow_skills=disallow_skills,
        ),
    }


def _normalize_account_token(name: str | None) -> str:
    return re.sub(r"[^a-z0-9\u4e00-\u9fff]+", "", str(name or "").strip().lower())


def _parse_reserve_quota(value, default: float = 0.0) -> float:
    if value is None or value == "":
        return float(default)
    if isinstance(value, bool):
        raise ValueError("保底保留额度必须是非负数字。")
    try:
        num = float(value)
    except (TypeError, ValueError):
        raise ValueError("保底保留额度必须是非负数字。") from None
    if not (0.0 <= num <= 100000.0):
        raise ValueError("保底保留额度需在 0 至 100000 美元之间（0 表示不启用保底限制）。")
    return round(num, 2)


def _lookup_known_balance_usd(state: dict, domain: str, node_name: str) -> float | None:
    """Resolve most recent cached USD balance for a node from check-in site cards or check-in history (zero network calls)."""
    norm_node = _normalize_account_token(node_name)
    sites = state.get("sites") if isinstance(state.get("sites"), list) else []
    matched_site_ids: set[str] = set()
    best_bal: tuple[str, float] | None = None
    for site in sites:
        if not isinstance(site, dict):
            continue
        site_dom = extract_node_domain(site.get("base_url"))
        norm_site = _normalize_account_token(site.get("name"))
        same_account = bool(norm_node and norm_site and norm_node == norm_site)
        same_dom_sub = bool(
            site_dom and domain and _domain_matches(domain, site_dom)
            and norm_node and norm_site and (norm_node in norm_site or norm_site in norm_node)
        )
        if not (same_account or same_dom_sub):
            continue
        sid = str(site.get("id") or "")
        if sid:
            matched_site_ids.add(sid)
        lb = site.get("last_balance")
        if isinstance(lb, dict) and str(lb.get("unit") or "USD").upper() == "USD":
            amt = lb.get("amount")
            if isinstance(amt, (int, float)) and not isinstance(amt, bool):
                stamp = str(lb.get("checked_at") or "")
                if best_bal is None or stamp >= best_bal[0]:
                    best_bal = (stamp, round(float(amt), 2))
    checkins = state.get("checkins") if isinstance(state.get("checkins"), list) else []
    for rec in reversed(checkins):
        if not isinstance(rec, dict):
            continue
        amt = rec.get("balance")
        if not isinstance(amt, (int, float)) or isinstance(amt, bool):
            continue
        sid = str(rec.get("site_id") or "")
        rec_name = _normalize_account_token(rec.get("site_name"))
        if (sid and sid in matched_site_ids) or (norm_node and rec_name and norm_node == rec_name):
            stamp = str(rec.get("balance_checked_at") or rec.get("timestamp") or "")
            if best_bal is None or stamp > best_bal[0]:
                best_bal = (stamp, round(float(amt), 2))
            break
    return best_bal[1] if best_bal is not None else None


def _check_node_domain_compliance(
    node: dict,
    *,
    task_category: str | None = None,
    has_workspace: bool = False,
    title: str = "",
    prompt: str = "",
    exclude_domains: list[str] | None = None,
    allowed_domains: list[str] | None = None,
    requested_skills: list[str] | None = None,
    codex_missing_skills: list[str] | None = None,
    enforce_reserve: bool = True,
) -> str | None:
    domain = node.get("domain") or extract_node_domain(node.get("base_url", ""))
    if enforce_reserve:
        reserve = float(node.get("reserve_quota_usd") or 0.0)
        known = node.get("known_balance_usd")
        if reserve > 0 and isinstance(known, (int, float)) and known <= reserve:
            return f"已知余额 (${known:.2f}) 低于或等于保底保留线 (${reserve:.2f})"
    if allowed_domains and not any(_domain_matches(domain, d) for d in allowed_domains):
        return f"不在指定允许域名（{', '.join(allowed_domains)}）范围内"
    if exclude_domains and any(_domain_matches(domain, d) for d in exclude_domains):
        return f"已按站点规则排除域名 {domain}"
    policy = node.get("domain_policy") or _normalize_domain_policy(domain, None)
    allowed_cats = policy.get("allowed_categories") or list(TASK_CATEGORIES)
    if len(allowed_cats) < len(TASK_CATEGORIES):
        allowed_desc = "、".join(TASK_CATEGORY_LABELS.get(c, c) for c in allowed_cats)
        if not task_category:
            return f"域名 {domain} 仅允许「{allowed_desc}」类任务，本次派发未声明 task_category"
        if task_category not in allowed_cats:
            cat_label = TASK_CATEGORY_LABELS.get(task_category, task_category)
            return f"域名 {domain} 不允许「{cat_label}」类任务（仅允许：{allowed_desc}）"
    if policy.get("require_workspace") and not has_workspace:
        return f"域名 {domain} 要求必须绑定本地工作区目录（workspace_dir）"
    if policy.get("disallow_skills") and requested_skills:
        return f"域名 {domain} 禁止挂载外部 Skill（本次请求挂载：{', '.join(requested_skills[:4])}）"
    if node.get("api_mode") == "codex_app" and codex_missing_skills:
        return "Codex App 的技能目录缺少 " + "、".join(codex_missing_skills)
    keywords = policy.get("blocked_keywords") or []
    if keywords:
        haystack = f"{title}\n{prompt}".lower()
        for kw in keywords:
            if kw.lower() in haystack:
                return f"命中域名 {domain} 的限制禁用词「{kw}」"
    return None


def _clean_skill_names(value) -> list[str]:
    if isinstance(value, str):
        parts = [p.strip() for p in re.split(r"[,，;；\s]+", value) if p.strip()]
    elif isinstance(value, list):
        parts = [str(p).strip() for p in value if str(p).strip()]
    else:
        return []
    out: list[str] = []
    seen_low: set[str] = set()
    for item in parts:
        cleaned = item[:64]
        low = cleaned.lower()
        if cleaned and low not in seen_low:
            seen_low.add(low)
            out.append(cleaned)
        if len(out) >= 8:
            break
    return out


def _resolve_ordered_models(source_models: list[str], cfg: dict) -> list[str]:
    """Order synced provider/endpoint models according to saved model_priority, dropping removed models and appending new ones."""
    raw_prio = cfg.get("model_priority")
    candidates: list[str] = []
    if isinstance(raw_prio, list):
        candidates.extend(str(m).strip() for m in raw_prio if isinstance(m, str) and str(m).strip())
    legacy_model = cfg.get("model")
    if isinstance(legacy_model, str) and legacy_model.strip():
        candidates.append(legacy_model.strip())
    source_set = set(source_models)
    ordered: list[str] = []
    for mid in candidates:
        if mid in source_set and mid not in ordered:
            ordered.append(mid)
    for mid in source_models:
        if mid not in ordered:
            ordered.append(mid)
    return ordered


def _can_try_next_model_on_site(http_status: int | None, err_text: str) -> bool:
    if http_status in (401, 402, 403) or _TRANSPORT_FAILURE_RE.search(err_text or ""):
        return False
    if _ACCOUNT_LIMIT_RE.search(err_text or ""):
        return False
    if http_status == 429 or re.search(r"\b429\b|rate limit", err_text or "", re.I):
        # An ambiguous throttle usually applies to every model on this account.
        return bool(re.search(r"\bmodel[- ](?:specific |level )?(?:rate limit|quota)|"
                              r"(?:rate limit|quota).{0,80}\bfor (?:the )?model\b|模型限流", err_text or "", re.I))
    if http_status in MODEL_FALLBACK_HTTP_CODES:
        return True
    return bool(_MODEL_FALLBACK_RE.search(err_text or ""))


def _cli_api_mode(protocol: str, mode, *, validate: bool = False) -> str:
    choices = CLI_MODES_BY_PROTOCOL[protocol]
    if isinstance(mode, str):
        mode = mode.strip()
    if mode in choices:
        return mode
    if validate and mode != "":
        raise ValueError(f"该协议的 CLI 直连模式支持 {'、'.join(choices)}。")
    # Older HTTP modes and unset rules retain the protocol's existing CLI default.
    return choices[0]


def _default_concurrency(_api_mode: str = "") -> int:
    return 1


def _can_run_commands(node: dict, permission_mode: str) -> bool:
    # agy denies command(*) in both workspace modes, regardless of the node's permission ceiling.
    return node["api_mode"] != "antigravity_app" or permission_mode == "full_access"


def _normalize_endpoint_url(url: str, protocol: str, allow_local: bool) -> str:
    cleaned = validate_url(url, allow_local)
    if protocol == "openai" and not cleaned.endswith("/v1"):
        cleaned += "/v1"
    if protocol == "gemini":
        cleaned = re.sub(r"/v1(?:beta)?$", "", cleaned)
    return cleaned


def _resolve_node_max_permission(cfg: dict, *, new_node: bool = False) -> str:
    mode = cfg.get("max_permission_mode")
    if cfg.get("allow_tools") is False:
        return "none"
    if mode in PERMISSION_RANK:
        return mode
    if new_node and "allow_tools" not in cfg:
        return "workspace_write"
    # A pre-tier rule granted, at most, workspace reads. Never upgrade it implicitly.
    return "read_only"


def _check_isolation_permission(mode: str, verification_commands: list[str], custom_quarantine: bool):
    if mode != "full_access" and (verification_commands or custom_quarantine):
        raise ValueError("本地验证命令和自定义隔离目录需要完全访问权限（full_access）。")


def _requested_node_permission(data: dict, current: str) -> str:
    if "max_permission_mode" in data:
        mode = str(data["max_permission_mode"] or "").strip()
        if mode not in PERMISSION_MODES:
            raise ValueError("最高允许权限必须是 workspace_read、workspace_write 或 full_access。")
        return mode
    if "allow_tools" in data:
        if not isinstance(data["allow_tools"], bool):
            raise ValueError("工具权限设置必须是布尔值。")
        return _resolve_node_permission_legacy(data)
    return current


def _resolve_node_permission_legacy(data: dict) -> str:
    return _resolve_node_max_permission(data)


def _node_enabled(data: dict, default: bool, mode: str) -> bool:
    enabled = data.get("enabled", default)
    if not isinstance(enabled, bool):
        raise ValueError("启用开关必须是布尔值。")
    if mode not in PERMISSION_MODES:
        if data.get("enabled") is True:
            raise ValueError("此节点使用旧权限，请先选择 workspace_read、workspace_write 或 full_access 再启用。")
        return False
    return enabled


def _extract_error_message(raw: bytes, fallback: str) -> str:
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            err = parsed.get("error")
            if isinstance(err, dict) and isinstance(err.get("message"), str) and err["message"].strip():
                return _clip(err["message"], 260)
            if isinstance(err, str) and err.strip():
                return _clip(err, 260)
            if isinstance(parsed.get("message"), str) and parsed["message"].strip():
                return _clip(parsed["message"], 260)
    except (ValueError, UnicodeDecodeError):
        pass
    text = raw.decode("utf-8", errors="replace").strip()
    return _clip(text, 220) if text else fallback


def _open_upstream(opener, request: urllib.request.Request, timeout: int):
    try:
        response = opener.open(request, timeout=timeout)
    except urllib.error.HTTPError as exc:
        raw = b""
        try:
            raw = exc.read(64 * 1024)
        except Exception:
            pass
        finally:
            try:
                exc.close()
            except Exception:
                pass
        code = int(getattr(exc, "code", 502) or 502)
        msg = _extract_error_message(raw, f"上游返回 HTTP {code}")
        raise UpstreamCallError(f"HTTP {code}: {msg}", http_status=code, retryable=code in RETRYABLE_HTTP_CODES) from None
    except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException) as exc:
        raise UpstreamCallError(f"上游连接失败: {type(exc).__name__}", http_status=None, retryable=True) from None

    with response:
        code = response.status
        if 300 <= code < 400:
            raise UpstreamCallError("已阻止上游重定向，密钥未转发。", http_status=502, retryable=False)
        try:
            content_type = response.headers.get("Content-Type", "application/json")
            media_type = content_type.partition(";")[0].strip().lower()
            raw = response.read(4 * 1024 * 1024)
        except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException) as exc:
            raise UpstreamCallError(f"上游读取超时或连接中断: {type(exc).__name__}", http_status=None, retryable=True) from None
        if code >= 400:
            msg = _extract_error_message(raw, f"上游返回 HTTP {code}")
            raise UpstreamCallError(f"HTTP {code}: {msg}", http_status=code, retryable=code in RETRYABLE_HTTP_CODES)
        return code, media_type, raw


class SubagentManager:
    """Manages Subagent pool rules, concurrency scheduling, CLI-direct runs, and SSE updates."""

    def __init__(self, store, telemetry, origin: str, *, allow_local_upstream: bool = False,
                 on_notify=None, codex_command=None, gemini_command=None,
                 codex_home: Path | None = None, gemini_home: Path | None = None,
                 desktop_accounts: bool = False):
        self.store = store
        self.telemetry = telemetry
        self.origin = origin
        self.allow_local = allow_local_upstream
        self._on_notify = on_notify
        self.codex_command = codex_command
        self.gemini_command = gemini_command
        self.codex_home = Path(codex_home) if codex_home is not None else None
        self.gemini_home = Path(gemini_home) if gemini_home is not None else None
        self.app_commands = find_app_commands() if desktop_accounts else {}
        self._discover_codex = desktop_accounts and "codex" in self.app_commands
        self.db_path = Path(store.root) / "subagents.sqlite3"
        self.quarantine_root = Path(store.root) / "subagent_quarantine"
        self.opener = urllib.request.build_opener(NoRedirect())
        self._lock = threading.RLock()
        self._sched_cond = threading.Condition(self._lock)
        self._active_slots: dict[str, int] = {}
        self._queued_counts: dict[str, int] = {}
        self._workspace_locks: dict[str, str] = {}
        self._cooldowns: dict[str, float] = {}
        self._cancel_events: dict[str, threading.Event] = {}
        self._done_events: dict[str, threading.Event] = {}
        self._active_workers: set[str] = set()
        self._wait_pinned: dict[str, int] = {}
        self._wave_active: set[str] = set()
        self._wave_results: list[dict] = []
        self._subscribers: set[queue.Queue] = set()
        self._closing = False
        self._init_db()
        self._prune_finished_runs()
        self.pipelines = ResearchPipelineManager(self)

    @contextmanager
    def _connect(self):
        db = sqlite3.connect(self.db_path, timeout=20)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def _init_db(self):
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS runs (
                    id TEXT PRIMARY KEY,
                    parent_id TEXT,
                    root_id TEXT NOT NULL,
                    client_source TEXT NOT NULL,
                    role TEXT NOT NULL,
                    title TEXT NOT NULL,
                    prompt TEXT NOT NULL,
                    node_id TEXT,
                    provider_id TEXT,
                    provider_name TEXT,
                    protocol TEXT,
                    api_mode TEXT,
                    model TEXT,
                    effort TEXT,
                    permission_mode TEXT NOT NULL,
                    workspace_dir TEXT,
                    status TEXT NOT NULL,
                    current_action TEXT,
                    created_at TEXT NOT NULL,
                    started_at TEXT,
                    finished_at TEXT,
                    latency_ms INTEGER,
                    input_tokens INTEGER,
                    cached_input_tokens INTEGER,
                    output_tokens INTEGER,
                    reasoning_tokens INTEGER,
                    http_status INTEGER,
                    result_text TEXT,
                    error_message TEXT,
                    failover_from TEXT,
                    output_isolation INTEGER NOT NULL DEFAULT 1,
                    format_status TEXT,
                    isolation_json TEXT,
                    task_category TEXT,
                    routing_json TEXT
                );
                CREATE INDEX IF NOT EXISTS runs_created ON runs(created_at DESC);
                CREATE INDEX IF NOT EXISTS runs_root ON runs(root_id);
                CREATE TABLE IF NOT EXISTS steps (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_id TEXT NOT NULL,
                    seq INTEGER NOT NULL,
                    kind TEXT NOT NULL,
                    title TEXT NOT NULL,
                    detail TEXT,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS steps_run ON steps(run_id, seq);
            """)
            existing_cols = {row[1] for row in db.execute("PRAGMA table_info(runs)").fetchall()}
            if "output_isolation" not in existing_cols:
                db.execute("ALTER TABLE runs ADD COLUMN output_isolation INTEGER NOT NULL DEFAULT 1")
            if "format_status" not in existing_cols:
                db.execute("ALTER TABLE runs ADD COLUMN format_status TEXT")
            if "isolation_json" not in existing_cols:
                db.execute("ALTER TABLE runs ADD COLUMN isolation_json TEXT")
            if "task_category" not in existing_cols:
                db.execute("ALTER TABLE runs ADD COLUMN task_category TEXT")
            if "routing_json" not in existing_cols:
                db.execute("ALTER TABLE runs ADD COLUMN routing_json TEXT")
            # Mark orphaned in-flight runs from a previous process exit as interrupted.
            db.execute(
                """UPDATE runs SET status='failed', current_action='进程已重启，任务中止',
                   error_message=COALESCE(error_message, '本地服务已重启，该任务未完成。'),
                   finished_at=COALESCE(finished_at, ?)
                   WHERE status IN ('pending', 'queued', 'running', 'waiting', 'cancelling')""",
                (utc_now(),),
            )

    def subscribe(self) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=256)
        with self._lock:
            if len(self._subscribers) >= MAX_SSE_SUBSCRIBERS:
                raise ValueError("实时监控连接数已达上限，请关闭多余页面后重试。")
            self._subscribers.add(q)
        return q

    def unsubscribe(self, q: queue.Queue):
        with self._lock:
            self._subscribers.discard(q)

    def _broadcast(self, event_type: str, payload: dict):
        message = {"type": event_type, "data": payload, "timestamp": utc_now()}
        with self._lock:
            targets = list(self._subscribers)
        for q in targets:
            try:
                q.put_nowait(message)
            except queue.Full:
                try:
                    q.get_nowait()
                    q.put_nowait(message)
                except (queue.Empty, queue.Full):
                    pass

    # --- Pool & Standalone Endpoint Management ---

    def _pool_map(self, state: dict) -> dict:
        raw = state.get("settings", {}).get("subagent_pool")
        return raw if isinstance(raw, dict) else {}

    def _domain_policy_map(self, state: dict) -> dict:
        raw = state.get("settings", {}).get("subagent_domain_policies")
        return raw if isinstance(raw, dict) else {}

    def get_settings(self) -> dict:
        raw = self.store.read().get("settings", {}).get("subagent_settings")
        cfg = raw if isinstance(raw, dict) else {}
        try:
            max_runs = max(0, min(2000, int(cfg.get("retention_max_runs", DEFAULT_SUBAGENT_SETTINGS["retention_max_runs"]))))
        except (TypeError, ValueError):
            max_runs = DEFAULT_SUBAGENT_SETTINGS["retention_max_runs"]
        try:
            days = max(0, min(365, int(cfg.get("retention_days", DEFAULT_SUBAGENT_SETTINGS["retention_days"]))))
        except (TypeError, ValueError):
            days = DEFAULT_SUBAGENT_SETTINGS["retention_days"]
        default_perm = cfg.get("default_permission_mode", DEFAULT_SUBAGENT_SETTINGS["default_permission_mode"])
        if default_perm not in PERMISSION_MODES:
            default_perm = DEFAULT_SUBAGENT_SETTINGS["default_permission_mode"]
        raw_iso_mode = cfg.get("output_isolation_mode")
        if raw_iso_mode in OUTPUT_ISOLATION_MODES:
            iso_mode = raw_iso_mode
            iso_bool = iso_mode != "off"
        else:
            iso_bool = bool(cfg.get("output_isolation", DEFAULT_SUBAGENT_SETTINGS["output_isolation"]))
            iso_mode = "all" if iso_bool else "off"
        return {
            "retention_max_runs": max_runs,
            "retention_days": days,
            "notify_on_complete": bool(cfg.get("notify_on_complete", DEFAULT_SUBAGENT_SETTINGS["notify_on_complete"])),
            "default_permission_mode": default_perm,
            "output_isolation": iso_bool,
            "output_isolation_mode": iso_mode,
        }

    def save_settings(self, data: dict) -> dict:
        current = self.get_settings()
        try:
            max_runs = int(data.get("retention_max_runs", current["retention_max_runs"]))
            days = int(data.get("retention_days", current["retention_days"]))
        except (TypeError, ValueError):
            raise ValueError("保留条数和保留天数必须是整数。") from None
        if not 0 <= max_runs <= 2000:
            raise ValueError("保留条数需在 0 至 2000 之间（0 表示不限制）。")
        if not 0 <= days <= 365:
            raise ValueError("保留天数需在 0 至 365 之间（0 表示不按天数清理）。")
        notify = data.get("notify_on_complete", current["notify_on_complete"])
        if not isinstance(notify, bool):
            raise ValueError("桌面完成通知必须是布尔值。")
        default_perm = str(data.get("default_permission_mode", current["default_permission_mode"])).strip()
        if default_perm not in PERMISSION_MODES:
            raise ValueError("默认权限模式无效。")
        if "output_isolation_mode" in data and data["output_isolation_mode"] is not None:
            iso_mode = str(data["output_isolation_mode"]).strip()
            if iso_mode not in OUTPUT_ISOLATION_MODES:
                raise ValueError("输出隔离模式仅支持 all、coding_only 或 off。")
            output_isolation = iso_mode != "off"
        elif "output_isolation" in data:
            output_isolation = data["output_isolation"]
            if not isinstance(output_isolation, bool):
                raise ValueError("默认输出隔离设置必须是布尔值。")
            iso_mode = "all" if output_isolation else "off"
        else:
            iso_mode = current["output_isolation_mode"]
            output_isolation = current["output_isolation"]
        updated = {
            "retention_max_runs": max_runs,
            "retention_days": days,
            "notify_on_complete": notify,
            "default_permission_mode": default_perm,
            "output_isolation": output_isolation,
            "output_isolation_mode": iso_mode,
        }
        with self.store.lock:
            self.store.update(lambda s: s["settings"].__setitem__("subagent_settings", updated))
        pruned = self._prune_finished_runs()
        self._broadcast("pool_updated", {"settings": updated})
        msg = "Subagent 全局策略已保存。" + (f" 已自动清理 {pruned} 条过期历史记录。" if pruned else "")
        return {"settings": updated, "pruned": pruned, "message": msg}

    def refresh_codex_app_command(self) -> list[str]:
        """Follow Codex desktop updates without changing the user's node settings."""
        with self._lock:
            current = self.app_commands.get("codex", [])
            if not self._discover_codex:
                return current
            command = find_codex_app_command()
            if command == current:
                return current
            self.app_commands["codex"] = command
        self._broadcast("pool_updated", {"node_id": "app:codex"})
        return command

    def list_pool(self, *, include_hidden: bool = False) -> list[dict]:
        """Return desktop account workers, configured providers and independent endpoints."""
        state = self.store.read()
        rules = self._pool_map(state)
        domain_rules = self._domain_policy_map(state)
        now = time.monotonic()
        nodes = []

        for client, command in self.app_commands.items():
            home = self.codex_home if client == "codex" else self.gemini_home
            if not home:
                continue
            node_id = "app:" + client
            cfg = rules.get(node_id) if isinstance(rules.get(node_id), dict) else {}
            if client == "codex":
                command = self.refresh_codex_app_command()
            profile = app_profile(client, home, command)
            max_perm = _resolve_node_max_permission(cfg, new_node=not cfg)
            use_neon = client == "antigravity" and profile["app_model"] == "app-default" and not cfg
            override = cfg.get("model_override", "gemini-4-neon" if use_neon else "")
            effort_override = cfg.get("effort", "high" if use_neon else "")
            model = override or profile["app_model"]
            domain = profile["domain"]
            with self._lock:
                active = self._active_slots.get(node_id, 0)
                queued = self._queued_counts.get(node_id, 0)
                cooldown_rem = max(0, round(self._cooldowns.get(node_id, 0) - now))
            nodes.append({
                **profile,
                "node_id": node_id, "provider_id": node_id, "source_kind": "app", "source_client": client,
                "base_url": "https://" + domain, "domain_policy": _normalize_domain_policy(domain, domain_rules.get(domain)),
                "model": model, "model_priority": [model], "available_models": [model],
                "model_override": override, "effort_override": effort_override,
                "effort": effort_override or profile["app_effort"],
                "enabled": bool(cfg.get("enabled") and not profile["unavailable_reason"] and max_perm in PERMISSION_MODES),
                "configured_enabled": bool(cfg.get("enabled")), "hidden": False,
                "tags": _clean_tags(cfg.get("tags", [])), "max_concurrency": cfg.get("max_concurrency", 2),
                "priority": cfg.get("priority", 50), "cooldown_seconds": cfg.get("cooldown_seconds", 60),
                "reserve_quota_usd": 0.0, "known_balance_usd": None, "reserve_blocked": False,
                "max_permission_mode": max_perm, "permission_review_required": max_perm not in PERMISSION_MODES,
                "allow_tools": max_perm in PERMISSION_MODES, "active_runs": active, "queued_runs": queued,
                "cooldown_remaining": cooldown_rem, "healthy": not profile["unavailable_reason"] and cooldown_rem == 0,
            })

        for prov in state.get("providers", []):
            if (prov.get("client") not in ("codex", "antigravity")
                    or prov.get("protocol") not in ("openai", "gemini") or not prov.get("has_key")):
                continue
            node_id = "provider:" + prov["id"]
            cfg = rules.get(node_id) if isinstance(rules.get(node_id), dict) else {}
            hidden = bool(cfg.get("hidden", False))
            if hidden and not include_hidden:
                continue
            source_models = model_list(prov["model"], prov.get("extra_models", []))
            models = _resolve_ordered_models(source_models, cfg)
            selected_model = models[0]
            new_node = node_id not in rules or set(cfg) <= {"cached_models"}
            api_mode = _cli_api_mode(prov["protocol"], cfg.get("api_mode"))
            max_perm = _resolve_node_max_permission(cfg, new_node=new_node)
            domain = extract_node_domain(prov["base_url"])
            domain_policy = _normalize_domain_policy(domain, domain_rules.get(domain))
            try:
                reserve_usd = _parse_reserve_quota(cfg.get("reserve_quota_usd", 0.0))
            except ValueError:
                reserve_usd = 0.0
            known_bal = _lookup_known_balance_usd(state, domain, prov["name"])
            with self._lock:
                active = self._active_slots.get(node_id, 0)
                queued = self._queued_counts.get(node_id, 0)
                cooldown_rem = max(0, round(self._cooldowns.get(node_id, 0) - now))
            nodes.append({
                "node_id": node_id,
                "source_kind": "provider",
                "source_client": prov.get("client", ""),
                "provider_id": prov["id"],
                "name": prov["name"],
                "base_url": prov["base_url"],
                "domain": domain,
                "domain_policy": domain_policy,
                "protocol": prov["protocol"],
                "api_mode": api_mode,
                "model": selected_model,
                "available_models": models,
                "model_priority": models,
                "effort": cfg.get("effort", prov.get("effort", "")),
                "enabled": not hidden and max_perm in PERMISSION_MODES and bool(cfg.get("enabled", False)),
                "hidden": hidden,
                "tags": _clean_tags(cfg.get("tags", [])),
                "max_concurrency": max(1, min(16, int(cfg.get("max_concurrency") or _default_concurrency(api_mode)))),
                "priority": max(1, min(999, int(cfg.get("priority") or 50))),
                "cooldown_seconds": max(5, min(600, int(cfg.get("cooldown_seconds") or 60))),
                "reserve_quota_usd": reserve_usd,
                "known_balance_usd": known_bal,
                "reserve_blocked": bool(reserve_usd > 0 and known_bal is not None and known_bal <= reserve_usd),
                "max_permission_mode": max_perm,
                "permission_review_required": max_perm not in PERMISSION_MODES,
                "allow_tools": max_perm in PERMISSION_MODES,
                "active_runs": active,
                "queued_runs": queued,
                "cooldown_remaining": cooldown_rem,
                "healthy": cooldown_rem == 0,
            })

        for ep in state.get("subagent_endpoints", []):
            if not ep.get("has_key"):
                continue
            node_id = "endpoint:" + ep["id"]
            cfg = rules.get(node_id) if isinstance(rules.get(node_id), dict) else {}
            source_models = model_list(ep["model"], ep.get("extra_models", []))
            models = _resolve_ordered_models(source_models, cfg)
            selected_model = models[0]
            api_mode = _cli_api_mode(ep["protocol"], cfg.get("api_mode", ep.get("api_mode")))
            max_perm = _resolve_node_max_permission({**ep, **cfg})
            domain = extract_node_domain(ep["base_url"])
            domain_policy = _normalize_domain_policy(domain, domain_rules.get(domain))
            try:
                reserve_usd = _parse_reserve_quota(cfg.get("reserve_quota_usd", ep.get("reserve_quota_usd", 0.0)))
            except ValueError:
                reserve_usd = 0.0
            known_bal = _lookup_known_balance_usd(state, domain, ep["name"])
            with self._lock:
                active = self._active_slots.get(node_id, 0)
                queued = self._queued_counts.get(node_id, 0)
                cooldown_rem = max(0, round(self._cooldowns.get(node_id, 0) - now))
            nodes.append({
                "node_id": node_id,
                "source_kind": "endpoint",
                "source_client": "subagent",
                "provider_id": ep["id"],
                "name": ep["name"],
                "base_url": ep["base_url"],
                "domain": domain,
                "domain_policy": domain_policy,
                "protocol": ep["protocol"],
                "api_mode": api_mode,
                "model": selected_model,
                "available_models": models,
                "model_priority": models,
                "effort": cfg.get("effort", ep.get("effort", "")),
                "enabled": max_perm in PERMISSION_MODES and bool(cfg.get("enabled", True)),
                "hidden": False,
                "tags": _clean_tags(cfg.get("tags", ep.get("tags", []))),
                "max_concurrency": max(1, min(16, int(cfg.get("max_concurrency") or ep.get("max_concurrency") or _default_concurrency(api_mode)))),
                "priority": max(1, min(999, int(cfg.get("priority") or ep.get("priority") or 50))),
                "cooldown_seconds": max(5, min(600, int(cfg.get("cooldown_seconds") or 60))),
                "reserve_quota_usd": reserve_usd,
                "known_balance_usd": known_bal,
                "reserve_blocked": bool(reserve_usd > 0 and known_bal is not None and known_bal <= reserve_usd),
                "max_permission_mode": max_perm,
                "permission_review_required": max_perm not in PERMISSION_MODES,
                "allow_tools": max_perm in PERMISSION_MODES,
                "active_runs": active,
                "queued_runs": queued,
                "cooldown_remaining": cooldown_rem,
                "healthy": cooldown_rem == 0,
            })

        nodes.sort(key=lambda item: (item["hidden"], not item["enabled"], item["priority"], item["name"].lower()))
        return nodes

    def list_domain_policies(self, *, enabled_only: bool = False) -> list[dict]:
        """Aggregate domain restriction policies across pool nodes and saved rules."""
        state = self.store.read()
        saved_map = self._domain_policy_map(state)
        all_nodes = self.list_pool(include_hidden=not enabled_only)
        if enabled_only:
            all_nodes = [n for n in all_nodes if n["enabled"]]
        grouped: dict[str, list[dict]] = {}
        for node in all_nodes:
            dom = node.get("domain") or extract_node_domain(node.get("base_url", ""))
            if not dom:
                continue
            grouped.setdefault(dom, []).append(node)
        domains = set(grouped.keys())
        if not enabled_only:
            domains.update(k for k in saved_map if isinstance(k, str) and k.strip())
        out: list[dict] = []
        for dom in domains:
            dom_nodes = grouped.get(dom, [])
            enabled_nodes = [n for n in dom_nodes if n["enabled"]]
            best_prio = min((n["priority"] for n in (enabled_nodes or dom_nodes)), default=999)
            norm = _normalize_domain_policy(dom, saved_map.get(dom))
            out.append({
                **norm,
                "node_count": len(dom_nodes),
                "enabled_node_count": len(enabled_nodes),
                "node_names": [n["name"] for n in dom_nodes],
                "best_priority": best_prio,
                "has_saved_policy": dom in saved_map,
            })
        out.sort(key=lambda item: (item["enabled_node_count"] == 0, item["node_count"] == 0, item["best_priority"], item["domain"]))
        return out

    def save_domain_policy(self, data: dict) -> dict:
        domain = extract_node_domain(str(data.get("domain") or ""))
        if not domain or not re.fullmatch(r"[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?", domain):
            raise ValueError("请输入合法的公益站域名（例如 anyrouter.top 或 agentrouter.org）。")
        raw_cats = data.get("allowed_categories")
        if raw_cats is None:
            cats = list(TASK_CATEGORIES)
        else:
            if not isinstance(raw_cats, list):
                raise ValueError("允许的任务分类必须是列表。")
            wanted = {str(x).strip().lower() for x in raw_cats if str(x).strip()}
            invalid = wanted - set(TASK_CATEGORIES)
            if invalid:
                raise ValueError(f"不支持的任务分类：{', '.join(sorted(invalid))}。")
            cats = [c for c in TASK_CATEGORIES if c in wanted]
            if not cats:
                raise ValueError("请至少勾选一种允许的任务分类；如需彻底停用该站，请在链接池中取消勾选「允许调用」。")
        req_ws = data.get("require_workspace", False)
        if not isinstance(req_ws, bool):
            raise ValueError("工作区要求开关必须是布尔值。")
        disable_contract = data.get("disable_output_contract", False)
        if not isinstance(disable_contract, bool):
            raise ValueError("纯原生直通开关必须是布尔值。")
        disallow_skills = data.get("disallow_skills", False)
        if not isinstance(disallow_skills, bool):
            raise ValueError("禁止挂载外部 Skill 开关必须是布尔值。")
        keywords = _clean_keywords(data.get("blocked_keywords", []))
        rules_text = str(data.get("rules_text") or "").strip()
        if len(rules_text) > 2000:
            raise ValueError("站点限制说明请控制在 2000 字符以内。")
        unrestricted = (
            len(cats) == len(TASK_CATEGORIES)
            and not req_ws
            and not disable_contract
            and not disallow_skills
            and not keywords
            and not rules_text
        )
        entry = {
            "allowed_categories": cats,
            "require_workspace": req_ws,
            "disable_output_contract": disable_contract,
            "disallow_skills": disallow_skills,
            "blocked_keywords": keywords,
            "rules_text": rules_text,
        }
        with self.store.lock:
            def mutate(s):
                policies = s["settings"].setdefault("subagent_domain_policies", {})
                if unrestricted:
                    policies.pop(domain, None)
                else:
                    policies[domain] = entry

            self.store.update(mutate)
        self._broadcast("pool_updated", {"domain": domain})
        norm = _normalize_domain_policy(domain, None if unrestricted else entry)
        return {
            "policy": norm,
            "domain_policies": self.list_domain_policies(),
            "pool": self.list_pool(),
            "hidden_pool": self.list_hidden_pool(),
            "message": f"已保存域名「{domain}」的限制策略（{norm['summary']}）。",
        }

    def delete_domain_policy(self, domain_raw: str) -> dict:
        domain = extract_node_domain(str(domain_raw or ""))
        if not domain:
            raise ValueError("缺少公益站域名。")
        with self.store.lock:
            self.store.update(lambda s: s["settings"].get("subagent_domain_policies", {}).pop(domain, None))
        self._broadcast("pool_updated", {"domain": domain})
        return {
            "domain": domain,
            "domain_policies": self.list_domain_policies(),
            "pool": self.list_pool(),
            "hidden_pool": self.list_hidden_pool(),
            "message": f"已恢复域名「{domain}」为无特殊限制。",
        }

    def mcp_domain_policy_prompt(self) -> str:
        """Build dynamic domain suitability instructions injected into MCP tools/list."""
        enabled_domains = self.list_domain_policies(enabled_only=True)
        if not enabled_domains:
            return (
                "DOMAIN SUITABILITY: Always set `task_category` (coding | research | writing | drawing | general). "
                "If any site's domain policy forbids the task, pass `exclude_domains` while leaving `node_id` omitted."
            )
        lines = [
            "DOMAIN RESTRICTION POLICIES (MANDATORY — check task suitability BEFORE dispatching, then let Agent Switch route by site priority):",
            "1. Always classify the task with `task_category` ('coding', 'research', 'writing', 'drawing', or 'general').",
            "2. Check each enabled public-site domain below. Agent Switch automatically filters structured `allowed_categories`, `require_workspace`, and `blocked_keywords`. If a domain's custom `Rules` forbid your specific task, pass that domain in `exclude_domains` (keep `node_id` omitted so priority routing still applies among compliant sites):",
        ]
        for item in enabled_domains:
            dom = item["domain"]
            prio = item["best_priority"]
            if not item["restricted"]:
                lines.append(f"- {dom} (best priority {prio}): Unrestricted (all task categories allowed).")
                continue
            parts: list[str] = []
            if len(item["allowed_categories"]) < len(TASK_CATEGORIES):
                parts.append(f"Allowed categories ONLY: [{', '.join(item['allowed_categories'])}]")
            else:
                parts.append("Allowed categories: [all]")
            if item["require_workspace"]:
                parts.append("Requires workspace_dir=true")
            if item.get("disallow_skills"):
                parts.append("Disallows external skills (skills=[])")
            if item.get("disable_output_contract"):
                parts.append("Native prompt pass-through (no <DELIVERY_SUMMARY_JSON> wrapper injected)")
            if item["blocked_keywords"]:
                parts.append(f"Blocked keywords: {', '.join(item['blocked_keywords'][:10])}")
            if item["rules_text"]:
                compact_rules = re.sub(r"\s+", " ", item["rules_text"]).strip()
                parts.append(f"Site rules: {compact_rules}")
            lines.append(f"- {dom} (best priority {prio}): " + "; ".join(parts))
        return "\n".join(lines)

    def list_available_skills(self) -> list[dict]:
        """List non-delegation host skills available for selective native mounting into isolated CLI homes."""
        roots: list[Path | None] = []
        if self.codex_home is not None:
            roots.append(self.codex_home / "skills")
        else:
            roots.append(Path.home() / ".codex" / "skills")
        if self.gemini_home is not None:
            roots.extend([self.gemini_home / "skills", self.gemini_home / "config" / "skills"])
        return discover_host_skills(*roots)

    def _resolve_requested_skills(self, raw_skills, *, optional=()) -> tuple[list[str], list[Path]]:
        names = _clean_skill_names(raw_skills)
        if not names:
            return [], []
        available = self.list_available_skills()
        by_lower = {item["name"].lower(): item for item in available}
        resolved_names: list[str] = []
        resolved_paths: list[Path] = []
        for req in names:
            low = req.lower()
            if low in BLOCKED_SUBAGENT_SKILLS:
                raise ValueError(f"技能「{req}」属于主代理管理或系统内部工具，禁止挂载到子代理。")
            matched = by_lower.get(low)
            if not matched:
                if low in optional:
                    continue
                avail_names = ", ".join(item["name"] for item in available) or "无"
                raise ValueError(f"未找到本机可用 Skill「{req}」（当前可挂载：{avail_names}）。")
            resolved_names.append(matched["name"])
            resolved_paths.append(Path(matched["path"]))
        return resolved_names, resolved_paths

    def list_hidden_pool(self) -> list[dict]:
        """Return reused providers currently hidden from the Subagent pool."""
        return [item for item in self.list_pool(include_hidden=True) if item.get("hidden")]

    def provider_changed(self):
        self._broadcast("pool_updated", {"providers_changed": True})

    @staticmethod
    def remove_group_member(state, node_id):
        groups = state["settings"].get("provider_groups", {})
        for key, group in list(groups.items()):
            if node_id in group["node_ids"]:
                group["node_ids"].remove(node_id)
                if len(group["node_ids"]) < 2:
                    groups.pop(key)

    def save_provider_group(self, data: dict) -> dict:
        """Group provider cards only. Authorization, credentials and quotas stay on real nodes."""
        key = str(data.get("id") or "")
        name = str(data.get("name") or "").strip()
        members = data.get("node_ids")
        split = data.get("split") is True

        def mutate(state):
            groups = state["settings"].setdefault("provider_groups", {})
            if (key or split) and key not in groups:
                raise ValueError("合并的服务商已不存在，请刷新节点池。")
            if split:
                groups.pop(key)
                return
            if not name or len(name) > 80:
                raise ValueError("请填写不超过 80 个字的合并名称。")
            available = {"provider:" + p["id"] for p in state["providers"]
                         if p.get("has_key") and p.get("client") in ("codex", "antigravity")}
            available.update("endpoint:" + e["id"] for e in state["subagent_endpoints"] if e.get("has_key"))
            if (not isinstance(members, list) or len(members) < 2
                    or any(not isinstance(n, str) or n not in available for n in members)
                    or len(set(members)) != len(members)):
                raise ValueError("请至少选择两条不同的第三方服务商线路。")
            for other, group in groups.items():
                if other != key and set(group["node_ids"]).intersection(members):
                    raise ValueError("所选线路已经合并到其他服务商，请先拆分。")
            groups[key or uuid.uuid4().hex] = {"name": name, "node_ids": members}

        groups = self.store.update(mutate)["settings"]["provider_groups"]
        self._broadcast("pool_updated", {"provider_groups": groups})
        return {"provider_groups": groups, "message": "已拆分服务商。" if split else "已保存合并设置。"}

    def _find_node(self, node_id: str, *, include_hidden: bool = False) -> dict | None:
        return next((item for item in self.list_pool(include_hidden=include_hidden) if item["node_id"] == node_id), None)

    def _node_api_key(self, node: dict) -> str:
        if node["source_kind"] == "app":
            raise ValueError("App 节点由官方客户端管理登录，无法通过 API 密钥查询模型。")
        secret_key = ("provider:" if node["source_kind"] == "provider" else "subagent_endpoint:") + node["provider_id"]
        secret = self.store.get_secret(secret_key) or {}
        api_key = secret.get("api_key")
        if not api_key:
            raise ValueError(f"节点「{node['name']}」缺少 API 密钥。")
        return api_key

    def _require_execution_node(self, expected: dict, permission_mode: str) -> dict:
        live = self._find_node(expected["node_id"])
        if not live or not live["enabled"]:
            raise NodeDisabled(f"节点「{expected['name']}」已停用或移出调度池。")
        if PERMISSION_RANK[live["max_permission_mode"]] < PERMISSION_RANK[permission_mode]:
            raise ValueError(f"节点「{expected['name']}」已停用或权限已调低，已停止此任务。")
        if any(live[key] != expected[key] for key in ("base_url", "protocol", "api_mode")):
            raise ValueError(f"节点「{live['name']}」的地址、协议或接口模式已变更，已停止此任务。")
        return live

    def fetch_node_models(self, node_id: str) -> dict:
        """Explicit user-triggered model discovery for a single configured node (never called automatically)."""
        node_id = str(node_id or "").strip()
        if not node_id:
            raise ValueError("缺少节点标识。")
        with self.store.lock:
            node = self._find_node(node_id)
            if not node:
                raise ValueError("指定的节点不存在，请刷新后重试。")
            api_key = self._node_api_key(node)
        validate_upstream(node["base_url"], self.allow_local)
        gemini = node["protocol"] == "gemini"
        base = re.sub(r"/v1(?:beta)?$", "", node["base_url"].rstrip("/")) if gemini else node["base_url"].rstrip("/")
        endpoint = (base + "/v1beta/models") if gemini else (base + ("/models" if base.endswith("/v1") else "/v1/models"))
        headers = {
            "Accept": "application/json",
            "Accept-Encoding": "identity",
            "User-Agent": "AgentSwitch-Subagent/0.1",
        }
        if gemini:
            headers["x-goog-api-key"] = api_key
        else:
            headers["Authorization"] = "Bearer " + api_key

        url = endpoint
        discovered: set[str] = set()
        seen_tokens: set[str] = set()
        while True:
            req = urllib.request.Request(url, headers=headers, method="GET")
            try:
                _, _, raw = _open_upstream(self.opener, req, 20)
            except UpstreamCallError as exc:
                raise ValueError(f"获取模型列表失败：{exc}") from None
            try:
                reply = json.loads(raw)
            except (ValueError, UnicodeDecodeError):
                raise ValueError("该公益站未返回有效的模型列表 JSON。") from None
            if not isinstance(reply, dict):
                raise ValueError("该公益站返回的模型列表结构无效。")
            entries = reply.get("models" if gemini else "data")
            if not isinstance(entries, list):
                raise ValueError("该公益站未返回可识别的模型目录（缺少 data/models 列表）。")
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                mid = entry.get("name" if gemini else "id")
                if not isinstance(mid, str):
                    continue
                if gemini:
                    mid = mid.removeprefix("models/")
                    if not re.fullmatch(r"[A-Za-z0-9_.-]+", mid):
                        continue
                if MODEL_ID.fullmatch(mid):
                    discovered.add(mid)
            next_token = reply.get("nextPageToken") if gemini else None
            if not next_token:
                break
            if not isinstance(next_token, str) or len(next_token) > 4096 or next_token in seen_tokens or len(seen_tokens) >= 10:
                break
            seen_tokens.add(next_token)
            url = endpoint + "?" + urllib.parse.urlencode({"pageToken": next_token})

        models = sorted(discovered)
        return {
            "node_id": node_id,
            "name": node["name"],
            "protocol": node["protocol"],
            "current_model": node["model"],
            "models": models,
            "count": len(models),
            "pool": self.list_pool(),
            "hidden_pool": self.list_hidden_pool(),
            "message": f"已从「{node['name']}」获取到 {len(models)} 个可用模型。" if models else f"「{node['name']}」返回了空模型列表。",
        }

    def update_pool_node(self, data: dict) -> dict:
        node_id = str(data.get("node_id") or "").strip()
        if not node_id:
            raise ValueError("缺少节点标识。")
        with self.store.lock:
            node = self._find_node(node_id, include_hidden=True)
            if not node:
                raise ValueError("指定的节点不存在，请刷新后重试。")
            was_hidden = bool(node.get("hidden", False))
            if "hidden" in data:
                if not isinstance(data["hidden"], bool):
                    raise ValueError("移出调度池参数必须是布尔值。")
                hidden = data["hidden"]
                if hidden and node["source_kind"] != "provider":
                    raise ValueError("独立公益站节点请直接使用「删除」移除。")
            else:
                hidden = was_hidden

            if hidden:
                if data.get("enabled") is True:
                    raise ValueError("该供应商已从 Subagent 调度池移出，请先恢复后再启用。")
                enabled = False
            elif was_hidden and "enabled" not in data:
                enabled = False
            else:
                enabled = data.get("enabled", node["enabled"])
                if not isinstance(enabled, bool):
                    raise ValueError("启用开关必须是布尔值。")
            is_app = node["source_kind"] == "app"
            if is_app:
                api_mode = node["api_mode"]
                if data.get("api_mode", api_mode) != api_mode or "model_priority" in data or "model" in data:
                    raise ValueError("App 节点使用固定的官方后台工具，请通过模型覆盖选项设置模型。")
                if enabled and node["unavailable_reason"]:
                    raise ValueError(node["unavailable_reason"])
                override = str(data.get("model_override", node["model_override"]) or "").strip()
                pattern = AGY_MODEL if api_mode == "antigravity_app" else MODEL_ID
                if override and not pattern.fullmatch(override):
                    raise ValueError("App 模型 ID 格式无效。")
            else:
                api_mode = _cli_api_mode(node["protocol"], data.get("api_mode", node["api_mode"]), validate=True)
            allowed_models = list(node["available_models"])
            if "model_priority" in data:
                raw_prio = data["model_priority"]
                if not isinstance(raw_prio, list) or not raw_prio:
                    raise ValueError("模型优先顺序必须是非空列表。")
                cleaned_prio: list[str] = []
                for item_m in raw_prio:
                    mid = str(item_m or "").strip()
                    if not mid or not MODEL_ID.fullmatch(mid):
                        raise ValueError("模型 ID 格式无效。")
                    if mid not in allowed_models:
                        raise ValueError(f"模型「{mid}」不在该节点已同步的模型列表中，请先在服务商处添加。")
                    if mid not in cleaned_prio:
                        cleaned_prio.append(mid)
                ordered_models = cleaned_prio + [m for m in allowed_models if m not in cleaned_prio]
            elif "model" in data:
                req_model = str(data["model"] or "").strip()
                if not req_model or not MODEL_ID.fullmatch(req_model):
                    raise ValueError("模型 ID 格式无效。")
                if node["protocol"] == "gemini" and not re.fullmatch(r"[A-Za-z0-9_.-]+", req_model):
                    raise ValueError("Gemini 模型 ID 仅支持字母、数字、点、横线和下划线。")
                if req_model not in allowed_models:
                    raise ValueError(f"模型「{req_model}」不在该节点已同步的模型列表中，请先在服务商处添加。")
                ordered_models = [req_model, *[m for m in allowed_models if m != req_model]]
            else:
                ordered_models = allowed_models
            model = ordered_models[0]
            effort = str(data.get("effort", node.get("effort_override", node["effort"]))).strip()
            if effort and not re.fullmatch(r"[A-Za-z0-9_-]{1,40}", effort):
                raise ValueError("思考强度格式无效。")
            if is_app and api_mode == "antigravity_app" and effort:
                if effort not in ("none", "low", "medium", "high", "xhigh", "max"):
                    raise ValueError("Antigravity 思考强度请选 none、low、medium、high、xhigh、max 或留空。")
                if "orchestrator" in (override or node["app_model"]).lower():
                    raise ValueError("Orchestrator 模型自行管理思考强度，请清空单独设置的思考强度。")
            try:
                max_conc = int(data.get("max_concurrency", node["max_concurrency"]))
                priority = int(data.get("priority", node["priority"]))
                cooldown = int(data.get("cooldown_seconds", node["cooldown_seconds"]))
            except (TypeError, ValueError):
                raise ValueError("并发数、优先级和冷却时间必须是整数。") from None
            if not 1 <= max_conc <= 16:
                raise ValueError("单节点并发上限需在 1 至 16 之间。")
            if not 1 <= priority <= 999:
                raise ValueError("优先级需在 1 至 999 之间。")
            if not 5 <= cooldown <= 600:
                raise ValueError("熔断冷却时间需在 5 至 600 秒之间。")
            max_perm = _requested_node_permission(data, node["max_permission_mode"])
            enabled = _node_enabled(data, enabled, max_perm)
            reserve_usd = _parse_reserve_quota(data.get("reserve_quota_usd", node.get("reserve_quota_usd", 0.0)))
            tags = _clean_tags(data.get("tags", node["tags"]))
            entry = {
                "enabled": enabled,
                "api_mode": api_mode,
                "model": model,
                "model_priority": ordered_models,
                "effort": effort,
                "tags": tags,
                "max_concurrency": max_conc,
                "priority": priority,
                "cooldown_seconds": cooldown,
                "reserve_quota_usd": reserve_usd,
                "max_permission_mode": max_perm,
                "allow_tools": max_perm != "none",
            }
            if is_app:
                entry.pop("model")
                entry.pop("model_priority")
                entry["model_override"] = override
            if hidden:
                entry["hidden"] = True
            self.store.update(lambda s: s["settings"].setdefault("subagent_pool", {}).__setitem__(node_id, entry))
        updated = self._find_node(node_id, include_hidden=True)
        self._broadcast("pool_updated", {"node_id": node_id})
        if "hidden" in data and hidden and not was_hidden:
            msg = f"已将「{node['name']}」从 Subagent 调度池移出，不会影响 Codex / Antigravity 供应商配置。"
        elif "hidden" in data and not hidden and was_hidden:
            msg = f"已将「{node['name']}」恢复到 Subagent 调度池（默认未启用，如需调用请手动勾选）。"
        else:
            msg = "Subagent 节点策略已保存（CLI 直连 + 本地监听）；未发起任何上游请求。"
        return {
            "node": updated,
            "pool": self.list_pool(),
            "hidden_pool": self.list_hidden_pool(),
            "domain_policies": self.list_domain_policies(),
            "message": msg,
        }

    def save_endpoint(self, data: dict) -> dict:
        """Save a standalone Subagent-only endpoint without affecting Codex/Antigravity providers."""
        with self.store.lock:
            state = self.store.read()
            endpoints = list(state.get("subagent_endpoints", []))
            eid = str(data.get("id") or "").strip()
            old = next((item for item in endpoints if item["id"] == eid), {}) if eid else {}
            if eid and not old:
                raise ValueError("指定的独立节点不存在。")
            old_rule = self._pool_map(state).get("endpoint:" + eid) or {}
            name = str(data.get("name", old.get("name", ""))).strip()
            if not name or len(name) > 80:
                raise ValueError("请输入 1–80 字符的节点名称。")
            protocol = str(data.get("protocol", old.get("protocol", "openai"))).strip()
            if protocol not in ("openai", "gemini"):
                raise ValueError("协议仅支持 openai 或 gemini。")
            saved_mode = old_rule.get("api_mode", old.get("api_mode"))
            api_mode = _cli_api_mode(protocol, data.get("api_mode", saved_mode), validate="api_mode" in data)
            url = _normalize_endpoint_url(data.get("base_url", old.get("base_url", "")), protocol, self.allow_local)
            if url.startswith(self.origin + "/") or url == self.origin:
                raise ValueError("上游地址不能指向 Agent Switch 自身。")
            model = str(data.get("model", old.get("model", ""))).strip()
            if not model or not MODEL_ID.fullmatch(model):
                raise ValueError("请填写合法的模型 ID。")
            if protocol == "gemini" and not re.fullmatch(r"[A-Za-z0-9_.-]+", model):
                raise ValueError("Gemini 模型 ID 仅支持字母、数字、点、横线和下划线。")
            extra_models = model_list(model, data.get("extra_models", old.get("extra_models", [])))[1:]
            effort = str(data.get("effort", old.get("effort", ""))).strip()
            if effort and not re.fullmatch(r"[A-Za-z0-9_-]{1,40}", effort):
                raise ValueError("思考强度格式无效。")
            eid = old.get("id") or uuid.uuid4().hex
            secret = self.store.get_secret("subagent_endpoint:" + eid) or {}
            key = str(data.get("api_key", "")).strip()
            if old and (old.get("base_url") != url or old.get("protocol") != protocol) and not key:
                raise ValueError("地址或协议已变更，请重新填写该站 API 密钥。")
            if key:
                if re.search(r"[\x00-\x20\x7f]", key) or len(key) > 8192:
                    raise ValueError("API 密钥格式无效。")
                secret["api_key"] = key
            if not secret.get("api_key"):
                raise ValueError("请输入该节点的 API 密钥。")
            node_id = "endpoint:" + eid
            old_perm = _resolve_node_max_permission({**old, **old_rule}, new_node=not old)
            max_perm = _requested_node_permission(data, old_perm)
            previously_enabled = bool(old_rule.get("enabled", True)) and (not old or old_perm in PERMISSION_MODES)
            enabled = _node_enabled(data, previously_enabled, max_perm)
            max_concurrency = data.get("max_concurrency", old_rule.get("max_concurrency")) or _default_concurrency(api_mode)
            item = {
                "id": eid,
                "name": name,
                "base_url": url,
                "protocol": protocol,
                "api_mode": api_mode,
                "model": model,
                "extra_models": extra_models,
                "effort": effort,
                "has_key": True,
            }
            pool_models = _resolve_ordered_models(model_list(model, extra_models), old_rule)
            reserve_usd = _parse_reserve_quota(data.get("reserve_quota_usd", old_rule.get("reserve_quota_usd", 0.0)))
            pool_entry = {
                "enabled": enabled,
                "api_mode": api_mode,
                "model": pool_models[0],
                "model_priority": pool_models,
                "effort": effort,
                "tags": _clean_tags(data.get("tags", old_rule.get("tags", []))),
                "max_concurrency": max(1, min(16, int(max_concurrency))),
                "priority": max(1, min(999, int(data.get("priority", old_rule.get("priority")) or 50))),
                "cooldown_seconds": max(5, min(600, int(data.get("cooldown_seconds", old_rule.get("cooldown_seconds")) or 60))),
                "reserve_quota_usd": reserve_usd,
                "max_permission_mode": max_perm,
                "allow_tools": max_perm != "none",
            }

            def mutate(s):
                s["subagent_endpoints"] = [e for e in s.get("subagent_endpoints", []) if e["id"] != eid] + [item]
                s["settings"].setdefault("subagent_pool", {})[node_id] = pool_entry

            self.store.put_secret("subagent_endpoint:" + eid, secret)
            self.store.update(mutate)
        self._broadcast("pool_updated", {"node_id": node_id})
        return {
            "endpoint": item,
            "pool": self.list_pool(),
            "hidden_pool": self.list_hidden_pool(),
            "domain_policies": self.list_domain_policies(),
            "message": "独立公益站节点已保存（CLI 直连 + 本地监听）；未发起任何模型调用。",
        }

    def delete_endpoint(self, eid: str) -> dict:
        eid = str(eid or "").strip()
        with self.store.lock:
            state = self.store.read()
            if not any(e["id"] == eid for e in state.get("subagent_endpoints", [])):
                raise ValueError("指定的独立节点不存在。")
            node_id = "endpoint:" + eid

            def mutate(s):
                s["subagent_endpoints"] = [e for e in s.get("subagent_endpoints", []) if e["id"] != eid]
                s["settings"].get("subagent_pool", {}).pop(node_id, None)
                self.remove_group_member(s, node_id)

            self.store.update(mutate)
            try:
                self.store._secret_path("subagent_endpoint:" + eid).unlink(missing_ok=True)
            except OSError:
                pass
        self._broadcast("pool_updated", {"node_id": node_id})
        return {
            "deleted": True,
            "pool": self.list_pool(),
            "hidden_pool": self.list_hidden_pool(),
            "domain_policies": self.list_domain_policies(),
            "message": "独立节点及加密密钥已删除。",
        }

    def clear_cooldown(self, node_id: str) -> dict:
        with self._sched_cond:
            self._cooldowns.pop(node_id, None)
            self._sched_cond.notify_all()
        self._broadcast("pool_updated", {"node_id": node_id})
        return {"pool": self.list_pool(), "hidden_pool": self.list_hidden_pool(), "message": "节点冷却状态已重置。"}

    def batch_enable_pool_nodes(self, data: dict) -> dict:
        """Enable multiple unhidden pool nodes (e.g. all Gemini providers) without sending any upstream requests."""
        protocol = str(data.get("protocol") or "").strip().lower() or None
        if protocol and protocol not in ("openai", "gemini", "all"):
            raise ValueError("批量启用协议仅支持 openai、gemini 或 all。")
        if protocol == "all":
            protocol = None
        raw_ids = data.get("node_ids")
        wanted_ids = {str(x).strip() for x in raw_ids if str(x).strip()} if isinstance(raw_ids, list) else None
        req_perm = data.get("max_permission_mode")
        if req_perm is not None:
            req_perm = str(req_perm).strip()
            if req_perm not in PERMISSION_MODES:
                raise ValueError("权限模式仅支持 workspace_read、workspace_write 或 full_access。")
        enabled_names: list[str] = []
        with self.store.lock:
            pool = self.list_pool(include_hidden=False)
            updates: dict[str, dict] = {}
            for node in pool:
                # Signing into an App is not consent to use its account for background work.
                if node["source_kind"] == "app":
                    continue
                if wanted_ids is not None and node["node_id"] not in wanted_ids:
                    continue
                if protocol and node["protocol"] != protocol:
                    continue
                if node.get("permission_review_required") and not req_perm:
                    continue
                target_perm = req_perm or node["max_permission_mode"]
                if target_perm not in PERMISSION_MODES:
                    continue
                if node["enabled"] and node["max_permission_mode"] == target_perm:
                    continue
                updates[node["node_id"]] = {
                    "enabled": True,
                    "api_mode": node["api_mode"],
                    "model": node["model"],
                    "model_priority": list(node["available_models"]),
                    "effort": node["effort"],
                    "tags": list(node["tags"]),
                    "max_concurrency": node["max_concurrency"],
                    "priority": node["priority"],
                    "cooldown_seconds": node["cooldown_seconds"],
                    "reserve_quota_usd": node.get("reserve_quota_usd", 0.0),
                    "max_permission_mode": target_perm,
                    "allow_tools": True,
                }
                enabled_names.append(node["name"])
            if updates:
                def mutate(s):
                    pmap = s["settings"].setdefault("subagent_pool", {})
                    for nid, entry in updates.items():
                        pmap[nid] = entry
                self.store.update(mutate)
        if updates:
            self._broadcast("pool_updated", {"batch_enabled": len(enabled_names)})
        msg = (
            f"已批量启用 {len(enabled_names)} 个公益站节点（{', '.join(enabled_names[:5])}{' 等' if len(enabled_names) > 5 else ''}）。"
            if enabled_names else "符合条件的公益站节点均已处于启用状态。"
        )
        return {
            "enabled_count": len(enabled_names),
            "enabled_names": enabled_names,
            "pool": self.list_pool(),
            "hidden_pool": self.list_hidden_pool(),
            "domain_policies": self.list_domain_policies(),
            "message": msg,
        }

    # --- Run Persistence & Querying ---

    @staticmethod
    def _row_to_run(row: sqlite3.Row) -> dict:
        data = dict(row)
        data["output_isolation"] = bool(data.get("output_isolation", 1))
        raw_iso = data.pop("isolation_json", None)
        parsed_iso = None
        if isinstance(raw_iso, str) and raw_iso.strip():
            try:
                loaded = json.loads(raw_iso)
                if isinstance(loaded, dict):
                    parsed_iso = loaded
            except (ValueError, TypeError):
                parsed_iso = None
        data["isolation"] = parsed_iso
        raw_routing = data.pop("routing_json", None)
        routing_obj = {}
        if isinstance(raw_routing, str) and raw_routing.strip():
            try:
                loaded_r = json.loads(raw_routing)
                if isinstance(loaded_r, dict):
                    routing_obj = loaded_r
            except (ValueError, TypeError):
                routing_obj = {}
        cat = data.get("task_category") or None
        data["task_category"] = cat
        data["task_category_label"] = TASK_CATEGORY_LABELS.get(cat, cat) if cat else None
        data["exclude_domains"] = _clean_domain_list(routing_obj.get("exclude_domains", []))
        data["allowed_domains"] = _clean_domain_list(routing_obj.get("allowed_domains", []))
        data["skills"] = _clean_skill_names(routing_obj.get("skills", []))
        data["skill_bindings"] = routing_obj.get("skill_bindings", [])
        data["preferred_protocol"] = routing_obj.get("preferred_protocol")
        data["node_order"] = routing_obj.get("node_order", [])
        data["node_models"] = routing_obj.get("node_models", {})
        data["node_choices"] = routing_obj.get("node_choices")
        data["pipeline_id"] = routing_obj.get("pipeline_id")
        data["requires_commands"] = routing_obj.get("requires_commands", False)
        verdict = data.get("status") or "pending"
        if verdict == "completed" and isinstance(parsed_iso, dict):
            vr = parsed_iso.get("verification_report") if isinstance(parsed_iso.get("verification_report"), dict) else {}
            sa = parsed_iso.get("scope_audit") if isinstance(parsed_iso.get("scope_audit"), dict) else {}
            if vr.get("configured") and vr.get("all_passed") is False:
                verdict = "completed_with_warnings"
            elif sa.get("out_of_scope_files"):
                verdict = "completed_with_warnings"
            elif vr.get("configured") and vr.get("all_passed") is True:
                verdict = "verified"
        data["delivery_verdict"] = verdict
        return data

    def _add_step(self, run_id: str, kind: str, title: str, detail: str = ""):
        now = utc_now()
        with self._connect() as db:
            seq = (db.execute("SELECT COALESCE(MAX(seq), 0) FROM steps WHERE run_id=?", (run_id,)).fetchone()[0] or 0) + 1
            db.execute(
                "INSERT INTO steps (run_id, seq, kind, title, detail, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (run_id, seq, kind, _clip(title, 200), _clip(detail, 4000), now),
            )
        self._broadcast("step_added", {"run_id": run_id, "seq": seq, "kind": kind, "title": _clip(title, 200), "created_at": now})

    def _update_run(self, run_id: str, *, only_if_active: bool = False, **fields):
        if not fields:
            return
        cols = ", ".join(f"{k}=?" for k in fields)
        vals = list(fields.values()) + [run_id]
        where = "id=? AND status IN ('pending', 'queued', 'running', 'waiting', 'cancelling')" if only_if_active else "id=?"
        with self._connect() as db:
            cur = db.execute(f"UPDATE runs SET {cols} WHERE {where}", vals)
            if cur.rowcount == 0:
                return
            row = db.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
        if row:
            self._broadcast("run_updated", self._row_to_run(row))

    def get_run(self, run_id: str, *, include_steps: bool = True) -> dict:
        with self._connect() as db:
            row = db.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
            if not row:
                raise ValueError("指定的 Subagent 任务不存在。")
            result = self._row_to_run(row)
            if include_steps:
                steps = db.execute("SELECT seq, kind, title, detail, created_at FROM steps WHERE run_id=? ORDER BY seq ASC", (run_id,)).fetchall()
                result["steps"] = [dict(s) for s in steps]
            return result

    def list_runs(self, *, limit: int = 80, root_id: str | None = None) -> dict:
        limit = max(1, min(300, int(limit)))
        with self._connect() as db:
            if root_id:
                rows = db.execute("SELECT * FROM runs WHERE root_id=? ORDER BY created_at ASC", (root_id,)).fetchall()
            else:
                rows = db.execute("SELECT * FROM runs ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall()
        runs = [self._row_to_run(r) for r in rows]
        counts = {"running": 0, "waiting": 0, "queued": 0, "pending": 0, "completed": 0, "failed": 0, "cancelled": 0}
        for run in runs:
            st = run["status"]
            if st in counts:
                counts[st] += 1
        return {"runs": runs, "counts": counts}

    def _reclaim_done_events(self, removed_ids: list[str] | None = None):
        with self._lock:
            if removed_ids:
                for rid in removed_ids:
                    if rid not in self._wait_pinned and rid not in self._active_workers:
                        self._done_events.pop(rid, None)
            if len(self._done_events) > 200:
                stale = [
                    rid for rid, ev in self._done_events.items()
                    if ev.is_set() and rid not in self._wait_pinned and rid not in self._active_workers
                ]
                for rid in stale[: len(self._done_events) - 100]:
                    self._done_events.pop(rid, None)

    def delete_run(self, run_id: str) -> dict:
        run_id = str(run_id or "").strip()
        if not run_id:
            raise ValueError("缺少任务 ID。")
        with self._lock:
            if run_id in self._active_workers:
                raise ValueError("任务正在中止或运行中，请稍后再删除。")
        with self._connect() as db:
            row = db.execute("SELECT id, status, title FROM runs WHERE id=?", (run_id,)).fetchone()
            if not row:
                raise ValueError("指定的 Subagent 任务不存在。")
            if row["status"] in ACTIVE_STATUSES:
                raise ValueError("运行中的任务无法直接删除，请先中止该任务。")
            db.execute("DELETE FROM steps WHERE run_id=?", (run_id,))
            db.execute("DELETE FROM runs WHERE id=?", (run_id,))
        self._reclaim_done_events([run_id])
        cleanup_managed_quarantine(self.quarantine_root, [run_id])
        self._broadcast("run_deleted", {"run_id": run_id})
        return {"deleted": True, "run_id": run_id, "message": f"已删除任务记录「{row['title']}」。"}

    def retry_run(self, run_id: str) -> dict:
        orig = self.get_run(str(run_id or "").strip(), include_steps=False)
        node_id = None if orig.get("node_order") else orig.get("node_id")
        if node_id:
            found = self._find_node(node_id)
            if not found or not found.get("enabled"):
                node_id = None
            elif _check_node_domain_compliance(
                found,
                task_category=orig.get("task_category"),
                has_workspace=bool(orig.get("workspace_dir")),
                title=orig.get("title") or "",
                prompt=orig.get("prompt") or "",
                exclude_domains=orig.get("exclude_domains"),
                allowed_domains=orig.get("allowed_domains"),
                requested_skills=orig.get("skills"),
            ):
                node_id = None
        iso = orig.get("isolation") if isinstance(orig.get("isolation"), dict) else {}
        new_run = self.spawn(
            title=orig["title"],
            prompt=orig["prompt"],
            role=orig["role"],
            node_id=node_id,
            node_order=orig.get("node_order"),
            node_models=orig.get("node_models"),
            node_choices=orig.get("node_choices"),
            requires_commands=orig["requires_commands"],
            preferred_protocol=orig.get("preferred_protocol"),
            model=orig.get("model") if node_id else None,
            effort=orig.get("effort") if node_id else None,
            task_category=orig.get("task_category"),
            exclude_domains=orig.get("exclude_domains"),
            allowed_domains=orig.get("allowed_domains"),
            skills=orig.get("skills"),
            skill_bindings=orig.get("skill_bindings"),
            permission_mode=orig.get("permission_mode") or "none",
            workspace_dir=orig.get("workspace_dir"),
            parent_id=orig.get("parent_id"),
            client_source=orig.get("client_source") or "ui",
            output_isolation=orig.get("output_isolation", True),
            baseline_assumptions=iso.get("baseline_assumptions"),
            allowed_paths=iso.get("allowed_paths"),
            verification_commands=iso.get("verification_commands"),
            verify_timeout_seconds=iso.get("verify_timeout_seconds"),
        )
        return {"run": new_run, "message": f"已重新派发任务「{new_run['title']}」至 {new_run['provider_name']}。"}

    def _prune_finished_runs(self) -> int:
        cfg = self.get_settings()
        max_runs = cfg["retention_max_runs"]
        days = cfg["retention_days"]
        if max_runs == 0 and days == 0:
            return 0
        with self._lock:
            pinned = set(self._wait_pinned.keys()) | set(self._active_workers)
        to_delete: set[str] = set()
        with self._connect() as db:
            if days > 0:
                cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
                rows = db.execute(
                    """SELECT id FROM runs WHERE status IN ('completed', 'failed', 'cancelled')
                       AND COALESCE(finished_at, created_at) < ?""",
                    (cutoff,),
                ).fetchall()
                to_delete.update(r[0] for r in rows if r[0] not in pinned)
            if max_runs > 0:
                rows = db.execute(
                    """SELECT id FROM runs WHERE status IN ('completed', 'failed', 'cancelled')
                       ORDER BY COALESCE(finished_at, created_at) DESC""",
                ).fetchall()
                kept = [r[0] for r in rows if r[0] not in to_delete]
                if len(kept) > max_runs:
                    to_delete.update(rid for rid in kept[max_runs:] if rid not in pinned)
            if to_delete:
                ids = list(to_delete)
                placeholders = ",".join("?" for _ in ids)
                db.execute(f"DELETE FROM steps WHERE run_id IN ({placeholders})", ids)
                db.execute(f"DELETE FROM runs WHERE id IN ({placeholders})", ids)
        if to_delete:
            self._reclaim_done_events(list(to_delete))
            cleanup_managed_quarantine(self.quarantine_root, list(to_delete))
            self._broadcast("runs_cleared", {"count": len(to_delete), "auto": True})
        return len(to_delete)

    def clear_finished_runs(self) -> dict:
        with self._lock:
            pinned = set(self._wait_pinned.keys()) | set(self._active_workers)
        with self._connect() as db:
            ids = [
                r[0]
                for r in db.execute("SELECT id FROM runs WHERE status IN ('completed', 'failed', 'cancelled')").fetchall()
                if r[0] not in pinned
            ]
            if ids:
                placeholders = ",".join("?" for _ in ids)
                db.execute(f"DELETE FROM steps WHERE run_id IN ({placeholders})", ids)
                db.execute(f"DELETE FROM runs WHERE id IN ({placeholders})", ids)
        if ids:
            self._reclaim_done_events(ids)
            cleanup_managed_quarantine(self.quarantine_root, ids)
        self._broadcast("runs_cleared", {"count": len(ids)})
        return {"cleared": len(ids), "message": f"已清理 {len(ids)} 条已结束的任务记录。"}

    def snapshot(self) -> dict:
        all_nodes = self.list_pool(include_hidden=True)
        pool = [n for n in all_nodes if not n.get("hidden")]
        hidden_pool = [n for n in all_nodes if n.get("hidden")]
        runs_data = self.list_runs(limit=120)
        enabled_nodes = [n for n in pool if n["enabled"]]
        idle_nodes = sum(1 for n in enabled_nodes if n["active_runs"] == 0 and n["healthy"])
        return {
            "pool": pool,
            "hidden_pool": hidden_pool,
            "provider_groups": self.store.read()["settings"].get("provider_groups", {}),
            "domain_policies": self.list_domain_policies(),
            "available_skills": [{**s, "modules": available_modules(s["path"])} for s in self.list_available_skills()],
            "runs": runs_data["runs"],
            "settings": self.get_settings(),
            "research_pipelines": self.pipelines.snapshot(),
            "counts": {**runs_data["counts"], "enabled_nodes": len(enabled_nodes), "idle_nodes": idle_nodes},
        }

    # --- Node Selection & Concurrency Slot Control ---

    @staticmethod
    def _resolve_node_model(node: dict, requested_model: str | None, *, explicit_node: bool = False,
                            node_models: dict[str, str] | None = None) -> str:
        """Per-node pins are exact. A legacy model preference may use the site's default."""
        pinned = node_models.get(node["node_id"]) if node_models else None
        req = pinned or str(requested_model or "").strip()
        if req and (explicit_node or pinned) and node.get("source_kind") == "app":
            pattern = AGY_MODEL if node["api_mode"] == "antigravity_app" else MODEL_ID
            if not pattern.fullmatch(req):
                raise ValueError("App 模型 ID 格式无效。")
            return req
        available = node.get("available_models") or [node["model"]]
        if req and MODEL_ID.fullmatch(req) and req in available:
            return req
        if pinned:
            raise ValueError(f"节点「{node['name']}」的指定模型「{pinned}」不在该节点已同步的模型列表中。")
        return available[0]

    def _remaining_choices(self, choices, tried):
        """Return the first still eligible model per physical node in pair priority order."""
        nodes = {n["node_id"]: n for n in self.list_pool() if n["enabled"]}
        remaining = {}
        for choice in choices:
            nid, model = choice["node_id"], choice["model"]
            node = nodes.get(nid)
            if not node or nid in remaining or (nid, model or node["model"]) in tried:
                continue
            if not available_choice(node, model):
                continue
            remaining[nid] = model
        return list(remaining), {n: m for n, m in remaining.items() if m}

    def _select_node(self, *, node_id: str | None = None, tags: list[str] | None = None,
                     node_order: list[str] | None = None,
                     exclude: set[str] | None = None,
                     prefer_exclude_nodes: set[str] | list[str] | None = None,
                     preferred_protocol: str | None = None,
                     min_permission: str = "workspace_write",
                     requires_commands: bool = False,
                     api_mode: str | None = None,
                     task_category: str | None = None,
                     has_workspace: bool = False,
                     title: str = "",
                     prompt: str = "",
                     exclude_domains: list[str] | None = None,
                     allowed_domains: list[str] | None = None,
                     codex_missing_skills: list[str] | None = None,
                     requested_skills: list[str] | None = None) -> dict:
        exclude = exclude or set()
        req_rank = PERMISSION_RANK.get(min_permission, 0)
        pool = self.list_pool()
        if node_id:
            node = next((n for n in pool if n["node_id"] == node_id or n["name"] == node_id), None)
            if not node:
                hidden_match = next(
                    (n for n in self.list_hidden_pool() if n["node_id"] == node_id or n["name"] == node_id),
                    None,
                )
                if hidden_match:
                    raise ValueError(f"节点「{hidden_match['name']}」已从 Subagent 调度池移出，未启用。")
                raise ValueError(f"未找到节点「{node_id}」。")
            if node["permission_review_required"]:
                raise ValueError(f"节点「{node['name']}」的旧权限已停用，请重新选择最高允许权限后启用。")
            if not node["enabled"]:
                if node.get("unavailable_reason"):
                    raise ValueError(node["unavailable_reason"])
                raise ValueError(f"节点「{node['name']}」尚未在 Subagent 节点池中勾选启用。")
            if PERMISSION_RANK.get(node.get("max_permission_mode", "none"), 0) < req_rank:
                raise ValueError(
                    f"节点「{node['name']}」最高允许权限为 {PERMISSION_LABELS.get(node['max_permission_mode'], node['max_permission_mode'])}，"
                    f"不足以执行 {PERMISSION_LABELS.get(min_permission, min_permission)} 任务。请在「节点池 → 策略」中调整权限。"
                )
            if requires_commands and not _can_run_commands(node, min_permission):
                raise ValueError(f"节点「{node['name']}」在本任务权限下无法执行命令，请改选支持命令的节点。")
            violation = _check_node_domain_compliance(
                node,
                task_category=task_category,
                has_workspace=has_workspace,
                title=title,
                prompt=prompt,
                exclude_domains=exclude_domains,
                allowed_domains=allowed_domains,
                requested_skills=requested_skills,
                codex_missing_skills=codex_missing_skills,
                enforce_reserve=False,
            )
            if violation:
                raise ValueError(f"节点「{node['name']}」不满足域名限制策略：{violation}。")
            return node

        enabled_pool = [n for n in pool if n["enabled"] and n["node_id"] not in exclude
                        and (not node_order or n["node_id"] in node_order)]
        if not enabled_pool:
            if node_order:
                raise ValueError("所选节点均未启用或不可用，已停止派发。")
            raise ValueError("Subagent 节点池中没有已启用的可用节点。请先在「Subagent 调度 → 节点池」勾选至少一个链接。")
        candidates = [n for n in enabled_pool if PERMISSION_RANK.get(n.get("max_permission_mode", "none"), 0) >= req_rank]
        if not candidates:
            raise ValueError(
                f"没有已启用的节点满足「{PERMISSION_LABELS.get(min_permission, min_permission)}」权限要求。"
                "请在「Subagent 调度 → 节点池 → 策略」中调高对应节点的最高允许权限。"
            )
        if requires_commands:
            candidates = [n for n in candidates if _can_run_commands(n, min_permission)]
            if not candidates:
                raise ValueError("本任务需要执行命令，Antigravity App 在工作区权限下无法执行命令，请改选支持命令的节点。")
        compliant: list[dict] = []
        skipped_by_domain: dict[str, str] = {}
        for cand in candidates:
            violation = _check_node_domain_compliance(
                cand,
                task_category=task_category,
                has_workspace=has_workspace,
                title=title,
                prompt=prompt,
                exclude_domains=exclude_domains,
                allowed_domains=allowed_domains,
                requested_skills=requested_skills,
                codex_missing_skills=codex_missing_skills,
                enforce_reserve=True,
            )
            if violation:
                dom_key = cand.get("domain") or cand["name"]
                skipped_by_domain.setdefault(dom_key, violation)
            else:
                compliant.append(cand)
        if not compliant:
            reasons = "；".join(f"{dom}（{why}）" for dom, why in list(skipped_by_domain.items())[:5])
            cat_note = f"（任务分类：{TASK_CATEGORY_LABELS.get(task_category, task_category)}）" if task_category else ""
            raise ValueError(f"没有符合当前任务限制策略的可用节点{cat_note}。已跳过：{reasons}。")
        candidates = compliant
        if prefer_exclude_nodes:
            avoid = set(prefer_exclude_nodes)
            distinct = [n for n in candidates if n["node_id"] not in avoid and n["name"] not in avoid]
            if distinct:
                candidates = distinct
        if not node_order and preferred_protocol in ("openai", "gemini"):
            proto_matches = [n for n in candidates if n["protocol"] == preferred_protocol]
            if proto_matches:
                candidates = proto_matches
        if api_mode:
            mode_matches = [n for n in candidates if n["api_mode"] == api_mode]
            if mode_matches:
                candidates = mode_matches
        if tags and not node_order:
            wanted = {t.lower() for t in tags}
            tagged = [n for n in candidates if wanted & {t.lower() for t in n.get("tags", [])}]
            if tagged:
                candidates = tagged

        healthy = [n for n in candidates if n["healthy"]]
        chosen_pool = healthy or candidates
        return self._best_node(chosen_pool, node_order)

    @staticmethod
    def _best_node(candidates: list[dict], node_order: list[str] | None) -> dict:
        ranks = {nid: rank for rank, nid in enumerate(node_order or [])}
        return min(candidates, key=lambda n: (
            n["active_runs"] >= n["max_concurrency"],
            ranks.get(n["node_id"], n["priority"]),
            n["queued_runs"],
            n["active_runs"] / max(1, n["max_concurrency"]),
            n["name"].lower(),
        ))

    def _select_failover_node(self, *, exclude: set[str], tags: list[str] | None,
                              min_permission: str, api_mode: str, node_order: list[str] | None = None,
                              requires_commands: bool = False,
                              releasing_id: str | None = None,
                              compliance_kwargs: dict | None = None) -> tuple[dict | None, list[str]]:
        """Only a user-defined order authorizes switching between different CLI modes."""
        req_rank = PERMISSION_RANK.get(min_permission, 0)
        raw_candidates = [
            n for n in self.list_pool()
            if n["enabled"]
            and n["node_id"] not in exclude
            and (n["node_id"] in node_order if node_order else n["api_mode"] == api_mode)
            and PERMISSION_RANK.get(n.get("max_permission_mode", "none"), 0) >= req_rank
            and (not requires_commands or _can_run_commands(n, min_permission))
        ]
        if not raw_candidates:
            return None, []
        skipped_notes: list[str] = []
        if compliance_kwargs:
            candidates: list[dict] = []
            seen_dom: set[str] = set()
            for cand in raw_candidates:
                violation = _check_node_domain_compliance(cand, **compliance_kwargs)
                if violation:
                    dom_key = cand.get("domain") or cand["name"]
                    if dom_key not in seen_dom:
                        seen_dom.add(dom_key)
                        skipped_notes.append(f"{dom_key}（{violation}）")
                else:
                    candidates.append(cand)
        else:
            candidates = raw_candidates
        if not candidates:
            return None, skipped_notes
        if tags and not node_order:
            wanted = {t.lower() for t in tags}
            tagged = [n for n in candidates if wanted & {t.lower() for t in n.get("tags", [])}]
            if tagged:
                candidates = tagged
        healthy = [n for n in candidates if n["healthy"]]
        if not healthy:
            return None, skipped_notes
        for node in healthy:
            if node["node_id"] == releasing_id:
                # The current attempt releases this slot before the next one acquires it.
                node["active_runs"] = max(0, node["active_runs"] - 1)
        return self._best_node(healthy, node_order), skipped_notes

    @staticmethod
    def _workspace_lock_key(workspace_dir: str | None, task_category: str | None,
                            permission_mode: str | None = None) -> str | None:
        """Serialize writers by workspace regardless of category. Read-only jobs may run concurrently."""
        if not workspace_dir or permission_mode == "workspace_read":
            return None
        return os.path.normcase(str(Path(workspace_dir).resolve()))

    def _acquire_slot(
        self,
        run_id: str,
        node: dict,
        permission_mode: str,
        cancel_event: threading.Event,
        *,
        ws_key: str | None = None,
        deadline: float | None = None,
    ):
        node_id = node["node_id"]
        queue_reason = None
        try:
            while True:
                if cancel_event.is_set() or self._closing:
                    raise RunCancelled()
                if deadline is not None and time.monotonic() >= deadline:
                    raise TimeoutError("子任务等待节点时已用完执行时间，未重新派发。")
                # Do not acquire the store lock while holding the scheduler lock.
                live = self._require_execution_node(node, permission_mode)
                with self._sched_cond:
                    cooldown = self._cooldowns.get(node_id, 0.0) - time.monotonic()
                    active = self._active_slots.get(node_id, 0)
                    ws_holder = self._workspace_locks.get(ws_key) if ws_key else None
                    ws_busy = ws_holder is not None and ws_holder != run_id
                    if cooldown <= 0 and active < live["max_concurrency"] and not ws_busy:
                        self._active_slots[node_id] = active + 1
                        if ws_key:
                            self._workspace_locks[ws_key] = run_id
                        self._broadcast("pool_updated", {"node_id": node_id})
                        return
                    if cooldown > 0:
                        reason = "cooldown"
                    elif active >= live["max_concurrency"]:
                        reason = "capacity"
                    else:
                        reason = "workspace"
                    if reason == queue_reason:
                        self._sched_cond.wait(timeout=min(0.5, cooldown) if cooldown > 0 else 0.5)
                        continue
                    if queue_reason is None:
                        self._queued_counts[node_id] = self._queued_counts.get(node_id, 0) + 1
                    queue_reason = reason
                if reason == "cooldown":
                    action = f"节点熔断冷却中 · 等待 {node['name']} 恢复"
                    title = "等待冷却恢复"
                    detail = f"节点 {node['name']} 冷却剩余约 {max(1, int(cooldown))}s"
                elif reason == "capacity":
                    action = f"并发队列 · 等待 {node['name']} 空闲槽位"
                    title = "进入并发队列"
                    detail = f"节点 {node['name']} 已达并发上限 ({live['max_concurrency']})"
                else:
                    action = "同目录写保护排队 · 等待同一工作区前序子任务完成"
                    title = "进入并发队列（同工作区写保护）"
                    detail = "同一工作区已有修改类子任务正在运行，自动串行化执行以防并行覆写文件与污染 Git 审计。"
                self._update_run(run_id, only_if_active=True, status="queued", current_action=action)
                self._add_step(run_id, "status", title, detail)
                self._broadcast("pool_updated", {"node_id": node_id})
        finally:
            if queue_reason is not None:
                with self._sched_cond:
                    self._queued_counts[node_id] -= 1
                self._broadcast("pool_updated", {"node_id": node_id})

    def _release_slot(self, node_id: str, *, run_id: str | None = None, ws_key: str | None = None):
        with self._sched_cond:
            self._active_slots[node_id] = max(0, self._active_slots.get(node_id, 0) - 1)
            if ws_key and (run_id is None or self._workspace_locks.get(ws_key) == run_id):
                self._workspace_locks.pop(ws_key, None)
            self._sched_cond.notify_all()
        self._broadcast("pool_updated", {"node_id": node_id})

    # --- Spawn, Wait, Cancel ---

    def spawn(self, *, title: str, prompt: str, role: str = "Worker", node_id: str | None = None,
              node_order: list[str] | None = None,
              node_models: dict[str, str] | None = None,
              node_choices: list[dict] | None = None,
              requires_commands: bool = False,
              model: str | None = None, effort: str | None = None, tags: list[str] | None = None,
              preferred_protocol: str | None = None,
              prefer_exclude_nodes: list[str] | set[str] | None = None,
              task_category: str | None = None,
              exclude_domains: list[str] | str | None = None,
              allowed_domains: list[str] | str | None = None,
              skills: list[str] | str | None = None,
              required_skills: list[str] | None = None,
              skill_bindings: list[dict] | None = None,
              permission_mode: str | None = None, workspace_dir: str | None = None,
              parent_id: str | None = None, client_source: str = "ui", pipeline_id: str | None = None,
              max_turns: int | None = None, timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS,
              allow_failover: bool | None = None,
              output_isolation: bool | None = None,
              baseline_assumptions: list[str] | str | None = None,
              allowed_paths: list[str] | str | None = None,
              verification_commands: list[str] | str | None = None,
              verify_timeout_seconds: int | None = None,
              auto_repair_format: bool = False,
              quarantine_dir: str | None = None) -> dict:
        del max_turns, auto_repair_format  # CLI-direct runs manage turns natively without repair turns.
        title = _clip(str(title or "").strip(), 160)
        prompt = str(prompt or "").strip()
        if not prompt:
            raise ValueError("任务提示词（prompt）不能为空。")
        if len(prompt) > MAX_PROMPT_TEXT:
            raise ValueError("任务提示词过长，请精简至 128 KB 以内。")
        if not title:
            title = _clip(prompt.splitlines()[0], 60)
        role = _clip(str(role or "Worker").strip() or "Worker", 40)
        norm_category = str(task_category).strip().lower() if task_category and str(task_category).strip() else None
        if norm_category and norm_category not in TASK_CATEGORIES:
            raise ValueError(f"任务分类仅支持 {', '.join(TASK_CATEGORIES)}。")
        cleaned_exclude_domains = _clean_domain_list(exclude_domains)
        cleaned_allowed_domains = _clean_domain_list(allowed_domains)
        requested = normalize_skill_bindings(skill_bindings) or []
        optional = {b["name"].lower() for b in requested if not b["required"]}
        resolved_skill_names, resolved_skill_paths = self._resolve_requested_skills(skills, optional=optional)
        bindings = resolve_bindings(requested, resolved_skill_paths)
        if optional:
            skipped = optional - {b["name"].lower() for b in bindings}
            resolved_skill_paths = [p for p in resolved_skill_paths if p.name.lower() not in skipped]
            resolved_skill_names = [p.name for p in resolved_skill_paths]
        if bindings:
            required_skills = list(dict.fromkeys([*(required_skills or []),
                                                  *(b["name"] for b in bindings if b["required"])]))
        if required_skills and not set(required_skills).issubset(resolved_skill_names):
            raise ValueError("请检查必需的本地 Skill 是否可用，每次最多挂载 8 个。")
        settings = self.get_settings()
        if not permission_mode or not str(permission_mode).strip():
            permission_mode = settings["default_permission_mode"]
        permission_mode = str(permission_mode).strip()
        if permission_mode not in PERMISSION_MODES:
            raise ValueError("权限模式仅支持 workspace_read、workspace_write 或 full_access。")
        verify_cmds = to_string_list(verification_commands)[:16]
        requested_quarantine = str(quarantine_dir or "").strip()
        custom_quarantine = bool(requested_quarantine and Path(requested_quarantine) != self.quarantine_root)
        _check_isolation_permission(permission_mode, verify_cmds, custom_quarantine)
        resolved_workspace = None
        if workspace_dir and str(workspace_dir).strip():
            wp = Path(str(workspace_dir).strip()).expanduser().resolve()
            if not wp.is_dir():
                raise ValueError(f"工作目录不存在：{workspace_dir}")
            if wp.is_relative_to(self.store.root) or self.store.root.is_relative_to(wp):
                raise ValueError("工作目录不得与 Agent Switch 数据目录重叠。")
            resolved_workspace = str(wp)
        elif permission_mode == "workspace_write":
            raise ValueError(f"使用「{PERMISSION_LABELS[permission_mode]}」模式时，必须提供有效的 workspace_dir。")
        try:
            timeout_seconds = max(15, min(3600, int(timeout_seconds or DEFAULT_TIMEOUT_SECONDS)))
            verify_timeout = max(5, min(300, int(verify_timeout_seconds or DEFAULT_VERIFY_TIMEOUT_SECONDS)))
        except (TypeError, ValueError):
            raise ValueError("超时时间和验证超时必须是整数。") from None

        if output_isolation is not None:
            iso_enabled = bool(output_isolation)
        else:
            iso_mode = settings.get("output_isolation_mode", "all")
            if iso_mode == "off":
                iso_enabled = False
            elif iso_mode == "coding_only":
                iso_enabled = norm_category in (None, "coding")
            else:
                iso_enabled = True
        assumptions = to_string_list(baseline_assumptions)[:32]
        paths = to_string_list(allowed_paths)[:64]

        explicit_node = bool(node_id and str(node_id).strip())
        node_order = normalize_node_order([] if node_order is None else node_order)
        node_models = normalize_node_models({} if node_models is None else node_models, node_order)
        if not isinstance(requires_commands, bool):
            raise ValueError("requires_commands 必须为布尔值。")
        if node_order and explicit_node:
            raise ValueError("不能同时指定固定节点和节点顺序。")
        cleaned_tags = _clean_tags(tags or [])
        requested_model = str(model).strip() if model and str(model).strip() else None
        if (node_models or node_choices) and requested_model:
            raise ValueError("不能同时指定统一模型和各节点的模型。")
        live_order, live_pins = node_order, node_models
        if node_choices is not None:
            node_choices = normalize_node_choices(node_choices)
            if list(dict.fromkeys(c["node_id"] for c in node_choices)) != node_order:
                raise ValueError("候选模型必须符合本次节点顺序。")
            live_order, live_pins = self._remaining_choices(node_choices, set())
            if not live_order:
                raise ValueError("所选节点或模型均不可用，已停止派发。")
        requested_effort = str(effort).strip() if effort is not None and str(effort).strip() else None
        skill_notes = [f"{b['name']}/{m}" for b in bindings for m in b["modules"]]
        selection = with_skill_guidance(prompt, resolved_skill_names, required_skills or []) if pipeline_id else prompt
        compliance_kwargs = {
            "task_category": norm_category,
            "has_workspace": bool(resolved_workspace),
            "title": title,
            "prompt": "\n".join([selection, *skill_notes]),
            "exclude_domains": cleaned_exclude_domains,
            "allowed_domains": cleaned_allowed_domains,
            "requested_skills": resolved_skill_names,
        }
        if required_skills and self.codex_home:
            # The desktop account uses its existing login home. Other runners mount selected skills.
            app_root = (self.codex_home / "skills").resolve()
            compliance_kwargs["codex_missing_skills"] = [
                src.name for src in resolved_skill_paths if src.name in required_skills and src.parent != app_root
            ]
        norm_pref_proto = str(preferred_protocol).strip().lower() if preferred_protocol and str(preferred_protocol).strip() else None
        if norm_pref_proto == "any":
            norm_pref_proto = None
        if norm_pref_proto and norm_pref_proto not in ("openai", "gemini"):
            raise ValueError("偏好协议仅支持 openai、gemini 或 any。")
        chosen = self._select_node(
            node_id=str(node_id).strip() if explicit_node else None,
            node_order=live_order,
            tags=cleaned_tags,
            prefer_exclude_nodes=prefer_exclude_nodes,
            preferred_protocol=norm_pref_proto,
            min_permission=permission_mode,
            requires_commands=requires_commands,
            **compliance_kwargs,
        )
        chosen_model = self._resolve_node_model(chosen, requested_model, explicit_node=explicit_node,
                                                node_models=live_pins)
        chosen_effort = requested_effort if requested_effort else chosen.get("effort", "")
        effective_failover = (chosen["api_mode"] != "codex_terminal") if allow_failover is None else bool(allow_failover)

        run_id = uuid.uuid4().hex[:16]
        root_id = run_id
        if parent_id:
            parent_id = str(parent_id).strip()
            with self._connect() as db:
                prow = db.execute("SELECT root_id FROM runs WHERE id=?", (parent_id,)).fetchone()
                if prow:
                    root_id = prow["root_id"]
                else:
                    parent_id = None

        run_token = safe_file_token(run_id)
        if custom_quarantine:
            base_q = Path(requested_quarantine).expanduser().absolute()
            resolved_q_dir = base_q if base_q.name == run_token else (base_q / run_token)
        else:
            resolved_q_dir = self.quarantine_root / run_token

        initial_domain_passthrough = bool((chosen.get("domain_policy") or {}).get("disable_output_contract", False))
        initial_compiled_prompt, contract_injected = compile_prompt_with_contract(
            prompt,
            baseline_assumptions=assumptions,
            allowed_paths=paths,
            verification_commands=verify_cmds,
            enabled=bool(iso_enabled and not initial_domain_passthrough),
        )
        git_before = capture_git_snapshot(resolved_workspace) if iso_enabled and resolved_workspace else None
        if iso_enabled:
            try:
                save_quarantine_contract(resolved_q_dir, {
                    "run_id": run_id,
                    "title": title,
                    "cwd": resolved_workspace,
                    "baseline_assumptions": assumptions,
                    "allowed_paths": paths,
                    "verification_commands": verify_cmds,
                    "verify_timeout_seconds": verify_timeout,
                    "auto_repair_format": False,
                    "contract_injected": contract_injected,
                    "git_baseline_captured_at": git_before["captured_at"] if git_before else None,
                })
                write_quarantine_file(resolved_q_dir, "compiled_prompt.md", initial_compiled_prompt)
            except OSError:
                pass

        initial_iso = {
            "enabled": iso_enabled,
            "contract_injected": contract_injected,
            "baseline_assumptions": assumptions,
            "allowed_paths": paths,
            "verification_commands": verify_cmds,
            "verify_timeout_seconds": verify_timeout,
            "auto_repair_format": False,
            "quarantine": {"dir": str(resolved_q_dir)} if iso_enabled else None,
        }
        isolation_cfg = {
            "enabled": iso_enabled,
            "contract_injected": contract_injected,
            "baseline_assumptions": assumptions,
            "allowed_paths": paths,
            "verification_commands": verify_cmds,
            "verify_timeout_seconds": verify_timeout,
            "auto_repair_format": False,
            "quarantine_dir": resolved_q_dir,
            "custom_quarantine": custom_quarantine,
            "git_before": git_before,
        }

        routing_payload = {
            "pipeline_id": pipeline_id,
            "node_order": node_order,
            "node_models": node_models,
            "node_choices": node_choices,
            "requires_commands": requires_commands,
            "exclude_domains": cleaned_exclude_domains,
            "allowed_domains": cleaned_allowed_domains,
            "skills": resolved_skill_names,
            "skill_bindings": bindings,
            "preferred_protocol": norm_pref_proto,
        }
        now = utc_now()
        with self._connect() as db:
            db.execute(
                """INSERT INTO runs (
                    id, parent_id, root_id, client_source, role, title, prompt,
                    node_id, provider_id, provider_name, protocol, api_mode, model, effort,
                    permission_mode, workspace_dir, status, current_action, created_at,
                    output_isolation, format_status, isolation_json, task_category, routing_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (run_id, parent_id, root_id, client_source, role, title, prompt,
                 chosen["node_id"], chosen["provider_id"], chosen["name"], chosen["protocol"], chosen["api_mode"],
                 chosen_model, chosen_effort, permission_mode, resolved_workspace,
                 "pending", f"准备启动 CLI 直连 · {chosen['name']} ({chosen_model})", now,
                 1 if iso_enabled else 0, None if iso_enabled else "bypassed",
                 json.dumps(initial_iso, ensure_ascii=False),
                 norm_category, json.dumps(routing_payload, ensure_ascii=False)),
            )
        cancel_ev = threading.Event()
        done_ev = threading.Event()
        with self._lock:
            self._cancel_events[run_id] = cancel_ev
            self._done_events[run_id] = done_ev
            self._active_workers.add(run_id)
            if not pipeline_id:
                self._wave_active.add(run_id)

        run_obj = self.get_run(run_id, include_steps=False)
        self._broadcast("run_updated", run_obj)
        if not iso_enabled:
            iso_note = " · 输出隔离已关闭"
        elif initial_domain_passthrough:
            iso_note = " · 纯原生 Prompt 直通（本地归档防污染）"
        else:
            iso_note = " · 输出隔离已开启"
        cat_note = f" · 分类：{TASK_CATEGORY_LABELS.get(norm_category, norm_category)}" if norm_category else ""
        ex_note = f" · 排除域名：{', '.join(cleaned_exclude_domains)}" if cleaned_exclude_domains else ""
        sk_note = f" · 请求 Skill：{', '.join(resolved_skill_names)}" if resolved_skill_names else ""
        model_note = ""
        if requested_model and requested_model != chosen_model:
            model_note = f"（请求模型 {requested_model} 不在该站点可用列表，已适配为 {chosen_model}）"
        self._add_step(
            run_id, "status", "任务已创建",
            f"目标节点：{chosen['name']}（{chosen['api_mode']} · {chosen_model} · {PERMISSION_LABELS[permission_mode]}{cat_note}{ex_note}{sk_note}{iso_note}）{model_note}",
        )

        worker = threading.Thread(
            target=self._execute_run,
            args=(run_id, title, chosen, chosen_model, chosen_effort, prompt, permission_mode,
                  resolved_workspace, timeout_seconds, isolation_cfg, cancel_ev, done_ev),
            kwargs=dict(
                allow_failover=effective_failover,
                node_order=node_order,
                node_models=node_models,
                node_choices=node_choices,
                requires_commands=requires_commands,
                pipeline_id=pipeline_id,
                requested_model=requested_model,
                requested_effort=requested_effort,
                requested_tags=cleaned_tags,
                compliance_kwargs=compliance_kwargs,
                skill_dirs=resolved_skill_paths,
                required_skills=required_skills,
                skill_bindings=bindings,
                task_category=norm_category,
            ),
            daemon=True,
            name=f"subagent-{run_id[:8]}",
        )
        worker.start()
        return run_obj

    def active_run_ids(self, *, client_source: str | None = None) -> list[str]:
        with self._lock:
            active_ids = list(self._active_workers)
        if not active_ids:
            return []
        placeholders = ",".join("?" for _ in active_ids)
        with self._connect() as db:
            rows = db.execute(
                f"SELECT id, client_source, status FROM runs WHERE id IN ({placeholders}) ORDER BY created_at ASC",
                active_ids,
            ).fetchall()
        alive = [r for r in rows if r["status"] in ACTIVE_STATUSES]
        if client_source:
            return [r["id"] for r in alive if r["client_source"] == client_source]
        return [r["id"] for r in alive]

    def wait_all_active(
        self,
        *,
        client_source: str | None = None,
        timeout_seconds: int = DEFAULT_WAIT_TIMEOUT_SECONDS,
        parent_run_id: str | None = None,
    ) -> list[dict]:
        """Barrier wait: silently block until all active subagent runs finish, then return all results at once."""
        deadline = time.monotonic() + max(1, min(3600, int(timeout_seconds or DEFAULT_WAIT_TIMEOUT_SECONDS)))
        seen_order: list[str] = []
        seen_set: set[str] = set()
        while True:
            current_active = self.active_run_ids(client_source=client_source)
            new_ids = [rid for rid in current_active if rid not in seen_set]
            for rid in new_ids:
                seen_set.add(rid)
                seen_order.append(rid)
            if not current_active:
                break
            remaining = max(0.0, deadline - time.monotonic())
            if remaining <= 0:
                break
            self.wait(current_active, timeout_seconds=max(1, int(remaining + 0.999)), parent_run_id=parent_run_id)
            if time.monotonic() >= deadline:
                break
        if not seen_order:
            return []
        out: list[dict] = []
        for rid in seen_order:
            try:
                out.append(self.get_run(rid, include_steps=False))
            except ValueError:
                continue
        return out

    def wait(self, run_ids: list[str], *, timeout_seconds: int = 300, parent_run_id: str | None = None) -> list[dict]:
        deadline = time.monotonic() + max(1, min(3600, int(timeout_seconds or 300)))
        parent_prev_status = None
        parent_prev_action = None
        if parent_run_id:
            try:
                prow = self.get_run(parent_run_id, include_steps=False)
                if prow["status"] in ("pending", "queued", "running"):
                    parent_prev_status = prow["status"]
                    parent_prev_action = prow.get("current_action")
                    self._update_run(
                        parent_run_id, only_if_active=True,
                        status="waiting", current_action=f"等待 {len(run_ids)} 个子任务完成",
                    )
            except Exception:
                pass
        with self._lock:
            for rid in run_ids:
                self._wait_pinned[rid] = self._wait_pinned.get(rid, 0) + 1
        try:
            for rid in run_ids:
                with self._lock:
                    ev = self._done_events.get(rid)
                if ev:
                    remaining = max(0.0, deadline - time.monotonic())
                    ev.wait(timeout=remaining)
            return [self.get_run(rid, include_steps=False) for rid in run_ids]
        finally:
            with self._lock:
                for rid in run_ids:
                    left = self._wait_pinned.get(rid, 0) - 1
                    if left <= 0:
                        self._wait_pinned.pop(rid, None)
                    else:
                        self._wait_pinned[rid] = left
            self._reclaim_done_events()
            if parent_run_id and parent_prev_status is not None:
                try:
                    with self._connect() as db:
                        cur = db.execute(
                            "UPDATE runs SET status=?, current_action=? WHERE id=? AND status='waiting'",
                            (parent_prev_status, parent_prev_action or "继续执行", parent_run_id),
                        )
                        row = db.execute("SELECT * FROM runs WHERE id=?", (parent_run_id,)).fetchone() if cur.rowcount else None
                    if row:
                        self._broadcast("run_updated", self._row_to_run(row))
                except Exception:
                    pass

    def cancel(self, run_id: str) -> dict:
        with self._sched_cond:
            ev = self._cancel_events.get(run_id)
            if ev:
                ev.set()
            worker_alive = run_id in self._active_workers
            self._sched_cond.notify_all()
        run = self.get_run(run_id, include_steps=False)
        if run["status"] in ACTIVE_STATUSES:
            if worker_alive:
                self._update_run(run_id, only_if_active=True, status="cancelling", current_action="正在中止…")
                self._add_step(run_id, "status", "收到中止请求", "等待子进程停止并安全退出。")
            else:
                self._update_run(run_id, only_if_active=True, status="cancelled", current_action="已手动中止", finished_at=utc_now())
                self._add_step(run_id, "status", "任务已中止", "收到取消请求。")
        return self.get_run(run_id, include_steps=True)

    # --- Execution Loop (CLI Direct + Local Monitoring Only) ---

    def _record_telemetry(self, node: dict, model: str, effort: str, resp: dict | None,
                          latency_ms: int, status: str, http_status: int | None, error_code: str | None = None,
                          *, usage_source: str | None = None):
        event = {
            "timestamp": utc_now(),
            "source": "subagent",
            "provider_id": node["provider_id"],
            "provider_name": node["name"],
            "protocol": node["protocol"],
            "role": "subagent",
            "request_id": uuid.uuid4().hex,
            "request_model": model,
            "forwarded_model": model,
            "response_model": (resp or {}).get("response_model"),
            "response_id": (resp or {}).get("response_id"),
            "requested_effort": effort or None,
            "model_source": "subagent_runtime",
            "effort_source": "subagent_runtime" if effort else None,
            "status": status,
            "http_status": http_status,
            "latency_ms": latency_ms,
            "error_code": error_code,
            "input_tokens": (resp or {}).get("input_tokens"),
            "cached_input_tokens": (resp or {}).get("cached_input_tokens"),
            "output_tokens": (resp or {}).get("output_tokens"),
            "reasoning_tokens": (resp or {}).get("reasoning_tokens"),
            "usage_source": usage_source or ("subagent_response" if resp else None),
        }
        if urllib.parse.urlsplit(node["base_url"]).hostname == "anyrouter.top":
            event["pricing_origin"] = "anyrouter.top"
        try:
            self.telemetry.record(event)
        except Exception:
            pass

    def _run_on_node(self, run_id: str, node: dict, model: str, effort: str, prompt: str,
                     permission_mode: str, workspace_dir: str | None,
                     timeout_seconds: int, cancel_event: threading.Event,
                     acc_usage: dict, exec_state: dict, isolation_cfg: dict, *,
                     skill_dirs: list[Path] | None = None, model_pinned: bool = False) -> dict:
        with self.store.lock:
            node = self._require_execution_node(node, permission_mode)
            if skill_dirs and (node.get("domain_policy") or {}).get("disallow_skills"):
                raise ValueError(f"节点「{node['name']}」已禁止挂载外部 Skill，已停止此任务。")
            # A queued job may outlive a change to the provider's synced model list.
            if model_pinned and node["source_kind"] != "app" and model not in node["available_models"]:
                raise ValueError(f"节点「{node['name']}」的指定模型「{model}」已移除，已停止派发。")
            api_key = "" if node["source_kind"] == "app" else self._node_api_key(node)
        if node["source_kind"] != "app":
            validate_upstream(node["base_url"], self.allow_local)
        _check_isolation_permission(permission_mode, isolation_cfg["verification_commands"], isolation_cfg["custom_quarantine"])

        mode = node["api_mode"]
        cli_label = {"gemini_cli": "Gemini CLI", "codex_terminal": "Codex 可见终端", "codex_cli": "Codex Exec CLI",
                     "codex_app": "Codex App 后台任务", "antigravity_app": "Antigravity App 后台任务"}[mode]
        self._update_run(
            run_id, only_if_active=True, status="running",
            current_action=f"启动 {cli_label} 直连 · {node['name']} ({model})",
            node_id=node["node_id"], provider_id=node["provider_id"],
            provider_name=node["name"], protocol=node["protocol"],
            api_mode=node["api_mode"], model=model, effort=effort,
        )
        started = time.monotonic()

        def on_action(text: str):
            self._update_run(run_id, only_if_active=True, status="running", current_action=text)

        tool_result = False
        skill_read = False

        def on_step(kind: str, title: str, detail: str):
            nonlocal tool_result, skill_read
            if kind == "tool_call":
                if title == "CLI 读取必需 Skill":
                    skill_read = True
                else:
                    tool_result = True
            self._add_step(run_id, kind, title, detail)

        def on_usage(usage: dict):
            for key in ("input_tokens", "cached_input_tokens", "output_tokens", "reasoning_tokens"):
                val = usage.get(key)
                if val is not None:
                    acc_usage[key] = val
                    acc_usage["has_usage"] = True
            if acc_usage["has_usage"]:
                self._update_run(
                    run_id, only_if_active=True,
                    input_tokens=acc_usage["input_tokens"],
                    cached_input_tokens=acc_usage["cached_input_tokens"],
                    output_tokens=acc_usage["output_tokens"],
                    reasoning_tokens=acc_usage["reasoning_tokens"],
                )

        def on_side_effect():
            exec_state["side_effect"] = True

        def on_progress():
            exec_state["progress"] = True
            if mode in ("codex_cli", "codex_app"):
                self.pipelines.note_child_progress(run_id)

        def closing_or_revoked() -> bool:
            if self._closing:
                return True
            self._require_execution_node(node, permission_mode)
            return False

        common_kwargs = dict(
            model=model,
            effort=effort,
            prompt=prompt,
            permission_mode=permission_mode,
            workspace_dir=workspace_dir,
            timeout_seconds=timeout_seconds,
            cancel_event=cancel_event,
            closing_check=closing_or_revoked,
            node_name=node["name"],
            quarantine_dir=isolation_cfg["quarantine_dir"] if isolation_cfg.get("enabled") else None,
            runtime_root=Path(self.store.root) / f"{mode}_runs",
            skill_dirs=skill_dirs,
            on_action=on_action,
            on_step=on_step,
            on_usage=on_usage,
            on_side_effect=on_side_effect,
        )
        if exec_state.get("pipeline_id"):
            common_kwargs["required_skills"] = exec_state.get("required_skills") or []
            # Read again after waiting for a node. Scope device visibility to this process only.
            task_id = self.pipelines.get_pipeline(exec_state["pipeline_id"])["config"].get("task_id")
            if task_id:
                exec_state["task_id"] = task_id
                task = self.pipelines.research.get(task_id)
                if task["status"] == "cancelled":
                    raise RunCancelled()
                # The pipeline may finish a previously authorized handoff after cutoff.
                # Switching candidates and reconnecting are new attempts and must stop.
                if task["status"] != "lead" or (exec_state["retry"] and remaining(task) <= 0):
                    raise ValueError("任务已暂停、结束或到达截止时间，已停止派发。")
                if task.get("cpu_only"):
                    common_kwargs["cpu_only"] = True
                    common_kwargs["prompt"] += "\n本次任务仅允许 CPU。请勿启用显卡或提交 GPU 作业。"

            def can_resume():
                # Both runners enforce their original timeout. Codex can still have
                # time after the routing deadline if recent tools made progress.
                if cancel_event.is_set() or self._closing:
                    return False
                if task_id:
                    current = self.pipelines.research.get(task_id)
                    if current["status"] != "lead" or remaining(current) <= 0:
                        return False
                    if current.get("cpu_only") and not common_kwargs.get("cpu_only"):
                        return False
                live = self._require_execution_node(node, permission_mode)
                return (available_choice(live, model) and self._node_api_key(live) == api_key
                        and not _check_node_domain_compliance(live, **exec_state["compliance"]))

            if mode in ("codex_cli", "gemini_cli"):
                common_kwargs.update(pipeline_recovery=True, on_progress=on_progress, can_resume=can_resume)
            elif mode == "codex_app":
                common_kwargs["on_progress"] = on_progress
        if mode != "antigravity_app":
            common_kwargs.update(base_url=node["base_url"], api_key=api_key)
        bindings = exec_state.get("skill_bindings") or []
        # A retry on another node needs new copies and independent receipts.
        check = SkillReadCheck(bindings)
        if bindings:
            common_kwargs["skill_check"] = check
        if check.required:
            common_kwargs["required_skills"] = exec_state["required_skills"]
            on_step("status", "等待 Skill 阅读回执",
                    "\n".join(f"{name}/{m}" for name, modules in check.required.items() for m in modules))
        if mode == "antigravity_app":
            cli_result = run_agy_direct(**common_kwargs, agy_command=self.app_commands["antigravity"])
        elif mode == "codex_app":
            cli_result = run_codex_cli_direct(
                **common_kwargs, codex_command=self.refresh_codex_app_command(), host_codex_home=self.codex_home,
                use_app_login=True, app_windows_sandbox=node["app_windows_sandbox"],
                app_auth_store=node["app_auth_store"],
            )
        elif mode == "gemini_cli":
            cli_result = run_gemini_cli_direct(**common_kwargs, gemini_command=self.gemini_command)
        else:
            runner = run_codex_terminal_direct if mode == "codex_terminal" else run_codex_cli_direct
            cli_result = runner(**common_kwargs, codex_command=self.codex_command, host_codex_home=self.codex_home)
        usage_src = "codex_terminal_rollout" if mode == "codex_terminal" else f"{mode}_json"
        elapsed_ms = round((time.monotonic() - started) * 1000)

        if cli_result.get("cancelled"):
            raise RunCancelled()

        usage_obj = cli_result.get("usage")
        if isinstance(usage_obj, dict):
            on_usage(usage_obj)

        if check.required and not cli_result.get("failed"):
            try:
                cli_result["text"] = check.verify(cli_result.get("text") or "")
            except ValueError as exc:
                # Replay only an unread, read-only task on another allowed node.
                retry = (bool(exec_state.get("pipeline_id")) and permission_mode == "workspace_read"
                         and mode != "codex_terminal" and not exec_state["side_effect"]
                         and check.no_receipts(cli_result.get("text") or ""))
                self._record_telemetry(node, model, effort, usage_obj, elapsed_ms, "error", None,
                                       "skill_receipt_missing", usage_source=usage_src)
                raise UpstreamCallError(str(exc), http_status=None, retryable=retry) from None
            on_step("status", "Skill 阅读回执已核验", "\n".join(check.receipts))

        if cli_result.get("failed"):
            http_status = cli_result.get("http_status")
            err_text = cli_result.get("error_message") or f"{cli_label} 执行失败。"
            if exec_state.get("pipeline_id"):
                if "工具权限被拒绝" in err_text:
                    phase = "工具权限被拒绝"
                elif tool_result:
                    phase = "收到工具结果后中断"
                elif (skill_read or check.observed) and not exec_state["side_effect"]:
                    phase = "读取 Skill 后中断"
                elif exec_state.get("progress") or exec_state["side_effect"]:
                    phase = "工具调用期间中断"
                else:
                    phase = "未确认任务进展"
                on_step("status", phase, _clip(err_text, 350))
            may_have_written = (bool(exec_state.get("pipeline_id")) and exec_state["side_effect"]
                                and permission_mode in ("workspace_write", "full_access"))
            if may_have_written:
                err_text += " 任务可能已修改工作区，已停止自动切换节点。请先核对文件和在途作业。"
            self._record_telemetry(
                node, model, effort, usage_obj, elapsed_ms, "error", http_status,
                "upstream_http_error" if http_status else f"{mode}_failed",
                usage_source=usage_src if usage_obj else None,
            )
            raise UpstreamCallError(
                err_text,
                http_status=http_status,
                retryable=mode != "codex_terminal" and not may_have_written,
            )

        http_status = cli_result.get("http_status")
        self._record_telemetry(
            node, model, effort, usage_obj, elapsed_ms, "success", http_status,
            usage_source=usage_src if usage_obj else None,
        )
        final_text = cli_result.get("text") or ""
        iso_enabled = bool(isolation_cfg.get("enabled"))
        extraction = extract_and_sanitize_message(final_text) if iso_enabled else None
        format_status = ("sanitized_ok" if extraction["parsed_ok"] else "quarantined_unstructured") if iso_enabled else "bypassed"
        return {
            "text": final_text,
            "http_status": http_status,
            "usage": {k: acc_usage[k] for k in ("input_tokens", "cached_input_tokens", "output_tokens", "reasoning_tokens")} if acc_usage["has_usage"] else None,
            "extraction": extraction,
            "format_status": format_status,
            "cli_events_path": cli_result.get("cli_events_path"),
            "cli_stderr_path": cli_result.get("cli_stderr_path"),
        }

    def _on_run_finished(self, run_id: str, title: str, status: str):
        batch_to_notify = None
        with self._lock:
            # Pipeline children report once through their parent, not as standalone waves.
            standalone = run_id in self._wave_active
            self._wave_active.discard(run_id)
            if status in ("completed", "failed") and standalone:
                self._wave_results.append({"run_id": run_id, "title": title, "status": status})
            if not self._wave_active and self._wave_results:
                batch_to_notify = list(self._wave_results)
                self._wave_results.clear()
        try:
            self._prune_finished_runs()
        except Exception:
            pass
        if batch_to_notify and self._on_notify and not self._closing:
            try:
                if self.get_settings().get("notify_on_complete", True):
                    ok = sum(1 for item in batch_to_notify if item["status"] == "completed")
                    bad = sum(1 for item in batch_to_notify if item["status"] == "failed")
                    if len(batch_to_notify) == 1:
                        only = batch_to_notify[0]
                        verb = "已完成" if only["status"] == "completed" else "执行失败"
                        msg = f"子任务「{_clip(only['title'], 40)}」{verb}，可在 Agent Switch 或主 Agent 中查看结果。"
                    else:
                        msg = f"本批 {len(batch_to_notify)} 个子任务已全部结束（成功 {ok} / 失败 {bad}），可让主 Agent 接手后续工作。"
                    self._on_notify("Agent Switch · Subagent 完成通知", msg)
            except Exception:
                pass

    def _execute_run(self, run_id: str, title: str, node: dict, model: str, effort: str,
                     raw_prompt: str, permission_mode: str, workspace_dir: str | None,
                     timeout_seconds: int, isolation_cfg: dict,
                     cancel_event: threading.Event, done_event: threading.Event, *,
                     allow_failover: bool = True,
                     node_order: list[str] | None = None,
                     node_models: dict[str, str] | None = None,
                     node_choices: list[dict] | None = None,
                     requires_commands: bool = False,
                     pipeline_id: str | None = None,
                     requested_model: str | None = None,
                     requested_effort: str | None = None,
                     requested_tags: list[str] | None = None,
                     compliance_kwargs: dict | None = None,
                     skill_dirs: list[Path] | None = None,
                     required_skills: list[str] | None = None,
                     skill_bindings: list[dict] | None = None,
                     task_category: str | None = None):
        overall_start = time.monotonic()
        final_status = "failed"
        acc_usage = {
            "input_tokens": 0,
            "cached_input_tokens": 0,
            "output_tokens": 0,
            "reasoning_tokens": 0,
            "has_usage": False,
        }

        def reset_attempt_usage():
            acc_usage.update(
                input_tokens=0,
                cached_input_tokens=0,
                output_tokens=0,
                reasoning_tokens=0,
                has_usage=False,
            )

        def usage_fields() -> dict:
            if not acc_usage["has_usage"]:
                return {}
            return {
                "input_tokens": acc_usage["input_tokens"],
                "cached_input_tokens": acc_usage["cached_input_tokens"],
                "output_tokens": acc_usage["output_tokens"],
                "reasoning_tokens": acc_usage["reasoning_tokens"],
            }

        def mark_node_cooldown(target_node: dict, exc: UpstreamCallError):
            if (exc.http_status in COOLDOWN_HTTP_CODES or _SITE_FAILURE_RE.search(str(exc))
                    or _TRANSPORT_FAILURE_RE.search(str(exc))
                    or _ACCOUNT_LIMIT_RE.search(str(exc))):
                with self._sched_cond:
                    self._cooldowns[target_node["node_id"]] = time.monotonic() + target_node["cooldown_seconds"]
                self._broadcast("pool_updated", {"node_id": target_node["node_id"]})

        deadline = overall_start + timeout_seconds if pipeline_id else None
        exec_state = {"side_effect": False, "pipeline_id": pipeline_id, "required_skills": required_skills,
                      "skill_bindings": skill_bindings, "compliance": compliance_kwargs or {}}
        current_node = node
        current_model = model
        current_effort = effort
        origin_node_name = node["name"]
        failover_source: str | None = None
        blocked_nodes: set[str] = set()
        tried_pairs: set[tuple[str, str]] = set()
        ws_key = self._workspace_lock_key(workspace_dir, task_category, permission_mode)
        iso_enabled = bool(isolation_cfg.get("enabled"))
        node_contract_injected = bool(isolation_cfg.get("contract_injected"))
        snapshot_refreshed = False
        try:
            while True:
                acquired_node_id = current_node["node_id"]
                acquired = False
                previous_effect = exec_state["side_effect"]
                exec_state.update(progress=False, retry=bool(tried_pairs), side_effect=False)
                try:
                    self._acquire_slot(run_id, current_node, permission_mode, cancel_event,
                                       ws_key=ws_key, deadline=deadline)
                    acquired = True
                    budget = timeout_seconds
                    if deadline is not None:
                        budget = min(timeout_seconds, math.ceil(deadline - time.monotonic()))
                        if budget < 15:
                            raise TimeoutError("子任务剩余时间不足以启动新的 CLI，已停止派发。")
                    if not snapshot_refreshed and iso_enabled and workspace_dir:
                        isolation_cfg["git_before"] = capture_git_snapshot(workspace_dir)
                        snapshot_refreshed = True
                    reset_attempt_usage()
                    domain_no_contract = bool((current_node.get("domain_policy") or {}).get("disable_output_contract", False))
                    attempt_prompt, node_contract_injected = compile_prompt_with_contract(
                        raw_prompt,
                        baseline_assumptions=isolation_cfg.get("baseline_assumptions"),
                        allowed_paths=isolation_cfg.get("allowed_paths"),
                        verification_commands=isolation_cfg.get("verification_commands"),
                        enabled=bool(iso_enabled and not domain_no_contract),
                    )
                    isolation_cfg["contract_injected"] = node_contract_injected
                    if iso_enabled:
                        try:
                            write_quarantine_file(isolation_cfg["quarantine_dir"], "compiled_prompt.md", attempt_prompt)
                        except OSError:
                            pass
                    if failover_source and previous_effect:
                        attempt_prompt = (
                            "[System Note: A previous attempt on another upstream node was interrupted by an upstream "
                            "connection/service failure. Inspect existing workspace files before repeating completed work.]\n\n"
                            + attempt_prompt
                        )
                    self._update_run(
                        run_id, only_if_active=True, status="running", started_at=utc_now(),
                        model=current_model,
                        current_action=f"启动 CLI 直连 · {current_node['name']} ({current_model})",
                    )
                    result = self._run_on_node(
                        run_id, current_node, current_model, current_effort, attempt_prompt, permission_mode,
                        workspace_dir, budget, cancel_event, acc_usage, exec_state, isolation_cfg,
                        skill_dirs=skill_dirs, model_pinned=bool(node_choices or (node_models and acquired_node_id in node_models)),
                    )
                    break
                except (UpstreamCallError, NodeDisabled) as exc:
                    if isinstance(exc, NodeDisabled):
                        if not pipeline_id:
                            raise
                        if exec_state["side_effect"] and permission_mode != "workspace_read":
                            raise NodeDisabled(f"{exc} 任务可能已修改工作区，已停止切换。请先核对文件和在途作业。") from None
                        exc = UpstreamCallError(str(exc), retryable=current_node["api_mode"] != "codex_terminal")
                    # Only explicitly listed alternatives can retry a model-level failure on the same node.
                    tried_pairs.add((acquired_node_id, current_model))
                    next_order, next_pins = node_order, node_models
                    if node_choices:
                        next_order, next_pins = self._remaining_choices(node_choices, tried_pairs)
                    if not (node_choices and acquired_node_id in next_order
                            and _can_try_next_model_on_site(exc.http_status, str(exc))):
                        blocked_nodes.add(acquired_node_id)
                        mark_node_cooldown(current_node, exc)
                    if cancel_event.is_set() or self._closing:
                        raise RunCancelled() from None
                    if not allow_failover or not exc.retryable:
                        raise
                    if exec_state.get("task_id"):
                        task = self.pipelines.research.get(exec_state["task_id"])
                        if task["status"] == "cancelled":
                            raise RunCancelled() from None
                        if task["status"] != "lead" or remaining(task) <= 0:
                            self._add_step(run_id, "status", "停止切换候选", "任务已暂停、结束或到达截止时间。")
                            raise
                    if deadline is not None and deadline - time.monotonic() < 15:
                        self._add_step(run_id, "status", "停止切换候选", "本次任务已无足够的剩余时间。")
                        raise
                    if node_choices and not next_order:
                        raise
                    next_node, skipped_domains = self._select_failover_node(
                        exclude=blocked_nodes,
                        node_order=next_order,
                        releasing_id=acquired_node_id,
                        tags=requested_tags,
                        min_permission=permission_mode,
                        api_mode=current_node["api_mode"],
                        requires_commands=requires_commands,
                        compliance_kwargs=compliance_kwargs,
                    )
                    if next_node is None:
                        if skipped_domains:
                            self._add_step(
                                run_id,
                                "status",
                                "已按域名限制策略阻止跨站切换",
                                "其余可用站点不符合当前任务限制策略，停止自动切站以防违规调用：\n" + "\n".join(skipped_domains[:6]),
                            )
                        raise
                    prev_name = current_node["name"]
                    failover_source = failover_source or origin_node_name
                    next_model = self._resolve_node_model(next_node, requested_model, node_models=next_pins)
                    next_effort = requested_effort if requested_effort else next_node.get("effort", "")
                    self._add_step(
                        run_id,
                        "failover",
                        f"切换候选：{prev_name} · {current_model} → {next_node['name']} · {next_model}",
                        f"原因：{exc}\n新节点：{next_node['name']}（{next_node['api_mode']} · {next_model}）",
                    )
                    self._update_run(
                        run_id,
                        only_if_active=True,
                        status="running",
                        node_id=next_node["node_id"],
                        provider_id=next_node["provider_id"],
                        provider_name=next_node["name"],
                        protocol=next_node["protocol"],
                        api_mode=next_node["api_mode"],
                        model=next_model,
                        effort=next_effort,
                        failover_from=failover_source,
                        current_action=f"节点 {prev_name} 失败，切换至 {next_node['name']} ({next_model})",
                    )
                    current_node = next_node
                    current_model = next_model
                    current_effort = next_effort
                finally:
                    if acquired:
                        self._release_slot(acquired_node_id, run_id=run_id, ws_key=ws_key)

            if cancel_event.is_set() or self._closing:
                raise RunCancelled()

            self._require_execution_node(current_node, permission_mode)
            format_status = result.get("format_status") or ("sanitized_ok" if iso_enabled else "bypassed")
            isolation_payload = None
            step_output_preview = _clip(result["text"], 1200)

            if iso_enabled:
                q_dir: Path = isolation_cfg["quarantine_dir"]
                verify_cmds = isolation_cfg["verification_commands"]

                def check_node_permission():
                    self._require_execution_node(current_node, permission_mode)

                _check_isolation_permission(permission_mode, verify_cmds, isolation_cfg["custom_quarantine"])
                extraction = result.get("extraction") or extract_and_sanitize_message(result["text"])
                delivery_summary = extraction.get("delivery_summary")
                derivation_text = extraction.get("derivation_text") or ""
                native_excerpt = None
                if not extraction.get("parsed_ok") and not node_contract_injected:
                    format_status = "native_passthrough"
                    native_excerpt = _clip(result["text"], 2000)
                full_msg_path = None
                derivation_path = None
                try:
                    full_msg_path = write_quarantine_file(q_dir, "full_message.md", result["text"])
                    derivation_path = write_quarantine_file(q_dir, "derivation.md", derivation_text)
                except OSError:
                    pass

                claimed_files = (delivery_summary or {}).get("changed_files") or []
                scope_audit = None
                if workspace_dir:
                    scope_audit = compute_scope_audit(
                        workspace_dir, isolation_cfg.get("git_before"),
                        claimed_files, isolation_cfg.get("allowed_paths") or [],
                    )

                if verify_cmds:
                    self._update_run(run_id, only_if_active=True, status="running", current_action=f"独立本地验证 ({len(verify_cmds)} 条)…")
                    self._add_step(run_id, "verify", "执行独立本地验证", "\n".join(verify_cmds))
                    verification_report = run_verification_gate(
                        cwd=workspace_dir,
                        verification_commands=verify_cmds,
                        quarantine_dir=q_dir,
                        timeout_seconds=isolation_cfg.get("verify_timeout_seconds") or DEFAULT_VERIFY_TIMEOUT_SECONDS,
                        cancel_event=cancel_event,
                        before_command=check_node_permission,
                    )
                    if cancel_event.is_set() or self._closing:
                        raise RunCancelled()
                    verdict = "本地验证全部通过" if verification_report.get("all_passed") else "本地验证存在失败"
                    check_lines = [
                        f"[{'PASS' if c['passed'] else 'FAIL'}] {c['command']} (exit={c['exit_code']}, {c['duration_ms']}ms)"
                        for c in verification_report.get("checks") or []
                    ]
                    self._add_step(run_id, "verify", verdict, "\n".join(check_lines))
                else:
                    verification_report = {
                        "configured": False,
                        "all_passed": None,
                        "checks": [],
                        "quarantined_log_path": None,
                    }

                quarantine_info = {
                    "dir": str(q_dir),
                    "full_message_path": full_msg_path,
                    "derivation_path": derivation_path,
                    "verification_log_path": verification_report.get("quarantined_log_path"),
                    "cli_events_path": result.get("cli_events_path"),
                    "cli_stderr_path": result.get("cli_stderr_path"),
                    "full_message_chars": len(result["text"]),
                    "derivation_chars": len(derivation_text),
                    "policy": QUARANTINE_POLICY_NOTICE,
                }
                unstructured_msg = None if (extraction.get("parsed_ok") or not node_contract_injected) else UNSTRUCTURED_NOTICE
                isolation_payload = {
                    "enabled": True,
                    "contract_injected": bool(node_contract_injected),
                    "format_status": format_status,
                    "delivery_summary": delivery_summary,
                    "native_excerpt": native_excerpt,
                    "unstructured_notice": unstructured_msg,
                    "scope_audit": scope_audit,
                    "verification_report": verification_report,
                    "quarantine": quarantine_info,
                    "baseline_assumptions": isolation_cfg.get("baseline_assumptions") or [],
                    "allowed_paths": isolation_cfg.get("allowed_paths") or [],
                    "verification_commands": verify_cmds,
                    "verify_timeout_seconds": isolation_cfg.get("verify_timeout_seconds") or DEFAULT_VERIFY_TIMEOUT_SECONDS,
                    "auto_repair_format": False,
                }
                try:
                    save_quarantine_contract(q_dir, {
                        "format_status": format_status,
                        "contract_injected": bool(node_contract_injected),
                        "delivery_summary": delivery_summary,
                        "native_excerpt": native_excerpt,
                        "scope_audit": scope_audit,
                        "verification_report": verification_report,
                    })
                except OSError:
                    pass

                if delivery_summary and delivery_summary.get("summary"):
                    step_output_preview = delivery_summary["summary"]
                elif native_excerpt:
                    step_output_preview = _clip(native_excerpt, 400)
                else:
                    step_output_preview = "原始输出未包含 <DELIVERY_SUMMARY_JSON>，已完整隔离存盘。"
            else:
                isolation_payload = {
                    "enabled": False,
                    "contract_injected": False,
                    "format_status": "bypassed",
                }

            latency_ms = round((time.monotonic() - overall_start) * 1000)
            self._add_step(run_id, "output", "工作已完成", _clip(step_output_preview, 1200))
            self._update_run(
                run_id,
                only_if_active=True,
                status="completed",
                current_action="工作已完成",
                finished_at=utc_now(),
                latency_ms=latency_ms,
                http_status=result["http_status"],
                result_text=result["text"][:MAX_RESULT_TEXT],
                failover_from=failover_source,
                format_status=format_status,
                isolation_json=json.dumps(isolation_payload, ensure_ascii=False),
                **usage_fields(),
            )
            final_status = "completed"
        except RunCancelled:
            final_status = "cancelled"
            self._update_run(
                run_id, only_if_active=True, status="cancelled", current_action="已中止",
                finished_at=utc_now(), latency_ms=round((time.monotonic() - overall_start) * 1000),
                failover_from=failover_source,
                **usage_fields(),
            )
        except Exception as exc:
            final_status = "failed"
            err_msg = _clip(str(exc) or type(exc).__name__, 400)
            http_code = getattr(exc, "http_status", None)
            self._add_step(run_id, "error", "执行失败", err_msg)
            self._update_run(
                run_id,
                only_if_active=True,
                status="failed",
                current_action="执行失败",
                finished_at=utc_now(),
                latency_ms=round((time.monotonic() - overall_start) * 1000),
                http_status=http_code,
                error_message=err_msg,
                failover_from=failover_source,
                **usage_fields(),
            )
        finally:
            try:
                with self._lock:
                    self._active_workers.discard(run_id)
                self._on_run_finished(run_id, title, final_status)
            finally:
                with self._lock:
                    self._cancel_events.pop(run_id, None)
                done_event.set()
                self._reclaim_done_events()

    def close(self):
        try:
            self.pipelines.close()
        except Exception:
            pass
        with self._sched_cond:
            self._closing = True
            pending = [self._done_events[rid] for rid in self._active_workers]
            for ev in self._cancel_events.values():
                ev.set()
            self._sched_cond.notify_all()
            subscribers = list(self._subscribers)
        for q in subscribers:
            try:
                q.put_nowait(None)
            except queue.Full:
                pass
        # Daemon workers must get a chance to terminate their CLI trees before the app exits.
        deadline = time.monotonic() + 20
        for done in pending:
            if not done.wait(max(0, deadline - time.monotonic())):
                break
