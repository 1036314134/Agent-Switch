"""Streamable HTTP MCP server for Subagents and one-click Codex / Antigravity registration."""
from __future__ import annotations

import hmac
import ipaddress
import json
from pathlib import Path
import secrets
import tomllib
import uuid

import tomlkit

from . import __version__
from .codex_cli_shim import default_cli_seed_config, sync_shared_codex_assets
from .storage import atomic_write, decode_snapshot, file_snapshot
from .subagents import DEFAULT_TIMEOUT_SECONDS, TASK_CATEGORIES


CODEX_MCP_KEY = "agent_switch_subagents"
ANTIGRAVITY_MCP_KEY = "agent-switch-subagents"
MCP_PROTOCOL_VERSION = "2025-03-26"


def _mcp_tools(subagents=None) -> list[dict]:
    permission = {
        "type": "string",
        "enum": ["workspace_write", "full_access"],
        "description": (
            "workspace_write requires workspace_dir (Codex CLI uses workspace-write sandbox; Gemini CLI uses auto_edit). "
            "full_access executes commands and accesses files with the current user's permissions without interactive approval."
        ),
    }
    task_category_prop = {
        "type": "string",
        "enum": list(TASK_CATEGORIES),
        "description": (
            "Task category used by Agent Switch to filter out public sites whose domain policy forbids this kind of work: "
            "'coding' (programming, code review, debugging, tests), "
            "'research' (technical analysis, codebase/literature search), "
            "'writing' (prose writing, translation, polishing, documentation), "
            "'drawing' (plotting, diagrams, SVG/PPTX/matplotlib figure generation), "
            "'general' (other general tasks)."
        ),
    }
    exclude_domains_prop = {
        "type": "array",
        "items": {"type": "string"},
        "description": (
            "Optional list of public-site domains (e.g. ['api666.xyz', 'agentrouter.org']) that MUST NOT receive this task "
            "based on their custom domain restriction rules. Leave node_id omitted so Agent Switch still routes by priority "
            "among remaining compliant sites."
        ),
    }
    allowed_domains_prop = {
        "type": "array",
        "items": {"type": "string"},
        "description": "Optional allowlist of domains eligible for this task (priority routing still applies within those domains).",
    }
    domain_policy_block = (
        "\n\n" + subagents.mcp_domain_policy_prompt()
        if subagents is not None and hasattr(subagents, "mcp_domain_policy_prompt")
        else ""
    )
    return [
        {
            "name": "subagent_list_pool",
            "description": (
                "List enabled community/third-party LLM nodes and per-domain restriction policies configured in Agent Switch, "
                "ordered by user-configured site priority (smaller priority number = higher priority). "
                "OpenAI-compatible nodes support codex_cli (background exec) or codex_terminal (visible Codex terminal). "
                "Gemini nodes use gemini_cli. "
                "Routing is SUITABILITY-FIRST, THEN PRIORITY: check domain_policies first, pass task_category and "
                "exclude_domains when needed, and omit node_id/model unless the user explicitly requested a specific site."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {},
                "required": [],
            },
        },
        {
            "name": "subagent_spawn",
            "description": (
                "Delegate a subtask to an enabled Subagent node in Agent Switch (saving main-agent quota). "
                "All nodes execute via native local CLI with local monitoring. "
                "OpenAI nodes run `codex exec` (codex_cli) or launch a visible `codex` terminal with the task "
                "already supplied (codex_terminal). Both use an isolated CODEX_HOME. "
                "Gemini nodes run `gemini -o stream-json` (api_mode='gemini_cli') with an isolated GEMINI_CLI_HOME. "
                "The CLI connects directly using its native instructions: Codex CLI retries up to 5 times at stream "
                "or request breakpoints, and if a site still fails continuously, Agent Switch places it in cooldown "
                "and switches ONLY to the next healthy site that also satisfies this task's domain restrictions. "
                "Routing is SUITABILITY-FIRST, THEN SITE-PRIORITY: evaluate which domains suit this task, set `task_category` "
                "(and `exclude_domains` if a site's custom rules forbid the task), and leave `node_id` and `model` omitted "
                "by default so Agent Switch picks the highest-priority compliant site and its prioritized model. "
                "Supports two permission modes, 'workspace_write' and 'full_access' "
                "(capped by each node's max_permission_mode). "
                "Output isolation & audit firewall is ENABLED BY DEFAULT for all subagents: prompts automatically receive "
                "the two-zone <DERIVATION_LOG> + <DELIVERY_SUMMARY_JSON> contract, raw prose is quarantined to disk and "
                "excluded from default MCP responses. Tasks with workspace read access can audit Git changes against "
                "allowed_paths. Local verification commands and external quarantine directories require full_access "
                "for both the task and the node. "
                "Set wait=false to return run_id immediately. Agent Switch monitors the CLI's output or the visible "
                "terminal's local session records. Read progress and the isolated result later with subagent_status."
                + domain_policy_block
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "title": {"type": "string", "description": "Short task title shown in the Agent Switch monitor tree."},
                    "prompt": {"type": "string", "description": "Complete self-contained task instruction for the subagent."},
                    "task_category": task_category_prop,
                    "exclude_domains": exclude_domains_prop,
                    "allowed_domains": allowed_domains_prop,
                    "role": {"type": "string", "description": "Short role label such as Researcher, Reviewer, Analyst, Builder (default Worker)."},
                    "node_id": {"type": "string", "description": "LEAVE OMITTED by default so Agent Switch routes by user-configured site priority among compliant domains. Set ONLY when the user explicitly names a target site."},
                    "model": {"type": "string", "description": "LEAVE OMITTED by default to use the selected site's prioritized model. Site selection runs by suitability and priority first."},
                    "effort": {"type": "string", "description": "Optional reasoning/thinking effort (e.g. low, medium, high)."},
                    "tags": {"type": "array", "items": {"type": "string"}, "description": "Optional routing tags when node_id is omitted."},
                    "permission_mode": permission,
                    "workspace_dir": {"type": "string", "description": "Absolute path to the workspace. Required for workspace_write and optional for full_access."},
                    "parent_run_id": {"type": "string", "description": "Optional parent run_id to nest this subagent in the monitor tree."},
                    "wait": {"type": "boolean", "description": "If true, wait for completion and return the quarantined summary (default true). Set false for async fire-and-check."},
                    "timeout_seconds": {"type": "integer", "description": "Per-step execution/wait timeout in seconds (15-3600, default 600)."},
                    "allow_failover": {"type": "boolean", "description": "Switch to the next healthy compliant site in priority order if the chosen site still fails after native CLI retries (default true for background CLI modes)."},
                    "output_isolation": {"type": "boolean", "description": "Enable output isolation firewall & audit (defaults to Agent Switch setting, true by default)."},
                    "baseline_assumptions": {"type": "array", "items": {"type": "string"}, "description": "Baseline assumptions/invariants the subagent must preserve or explicitly report in assumption_changes."},
                    "allowed_paths": {"type": "array", "items": {"type": "string"}, "description": "Expected paths relative to workspace_dir for the Git change audit."},
                    "verification_commands": {"type": "array", "items": {"type": "string"}, "description": "Local commands to run after completion, with output saved on disk. Both permission_mode and the node's max_permission_mode must be full_access."},
                    "verify_timeout_seconds": {"type": "integer", "description": "Per-command timeout for verification_commands in seconds (5-300, default 120)."},
                    "quarantine_dir": {"type": "string", "description": "Optional destination for raw responses and verification logs. An external directory requires full_access for both the task and the node."},
                },
                "required": ["prompt", "task_category"],
            },
        },
        {
            "name": "subagent_spawn_batch",
            "description": (
                "Launch multiple independent non-overlapping Subagent tasks in parallel across compliant sites in the enabled CLI-direct pool. "
                "Each task is filtered against domain restriction policies before priority routing and failover. "
                "Output isolation is enabled by default. Text-only tasks skip Git audits. Local verification commands "
                "and external quarantine directories require full_access for both the task and its node. "
                "Set wait=false to dispatch asynchronously without spending main-agent quota while waiting; "
                "then poll via subagent_status(run_ids=[...])."
                + domain_policy_block
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "tasks": {
                        "type": "array",
                        "description": "Subtasks to dispatch. Each task specifies its own task_category, domain exclusions, workspace, permissions, and execution timeout.",
                        "items": {
                            "type": "object",
                            "properties": {
                                "title": {"type": "string"},
                                "prompt": {"type": "string"},
                                "task_category": task_category_prop,
                                "exclude_domains": exclude_domains_prop,
                                "allowed_domains": allowed_domains_prop,
                                "role": {"type": "string"},
                                "node_id": {"type": "string"},
                                "model": {"type": "string"},
                                "effort": {"type": "string"},
                                "tags": {"type": "array", "items": {"type": "string"}},
                                "permission_mode": permission,
                                "workspace_dir": {"type": "string"},
                                "timeout_seconds": {"type": "integer", "description": "Per-step execution timeout in seconds (15-3600, default 600)."},
                                "allow_failover": {"type": "boolean"},
                                "output_isolation": {"type": "boolean"},
                                "baseline_assumptions": {"type": "array", "items": {"type": "string"}},
                                "allowed_paths": {"type": "array", "items": {"type": "string"}},
                                "verification_commands": {"type": "array", "items": {"type": "string"}},
                                "verify_timeout_seconds": {"type": "integer"},
                                "quarantine_dir": {"type": "string"},
                            },
                            "required": ["prompt", "task_category"],
                        },
                    },
                    "parent_run_id": {"type": "string", "description": "Optional shared parent run_id."},
                    "wait": {"type": "boolean", "description": "Wait for all tasks in the batch to finish (default true). Set false for async dispatch."},
                    "timeout_seconds": {"type": "integer", "description": "Wait timeout in seconds (default 300)."},
                },
                "required": ["tasks"],
            },
        },
        {
            "name": "subagent_status",
            "description": (
                "Check live status and quarantined completion summary of one run (run_id), a batch (run_ids), or a task tree (root_id). "
                "Defaults to compact summary (omitting verbose step logs and stripping raw prose for isolated runs) so scheduled async polling "
                "consumes minimal tokens and prevents context pollution; returns all_done=true once every queried run finishes."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "run_id": {"type": "string", "description": "Specific run ID to inspect."},
                    "run_ids": {"type": "array", "items": {"type": "string"}, "description": "List of run IDs for lightweight batch status polling."},
                    "root_id": {"type": "string", "description": "Optional root_id to inspect an entire task tree."},
                    "include_steps": {"type": "boolean", "description": "Include full step timeline (default false to save tokens)."},
                    "include_results": {"type": "boolean", "description": "Include sanitized delivery_summary / audit results for completed runs (default true)."},
                    "allow_raw": {"type": "boolean", "description": "Include quarantined raw response text (default false). Use ONLY inside an isolated research subagent when verification failed or the user explicitly asks for derivation details."},
                },
                "required": [],
            },
        },
        {
            "name": "subagent_wait",
            "description": "Wait for one or more running/queued Subagent runs to finish and return their results.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "run_ids": {"type": "array", "items": {"type": "string"}, "description": "List of run IDs to wait for."},
                    "timeout_seconds": {"type": "integer", "description": "Maximum seconds to wait (default 300)."},
                },
                "required": ["run_ids"],
            },
        },
        {
            "name": "subagent_cancel",
            "description": "Cancel a queued or running Subagent task.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "run_id": {"type": "string", "description": "Run ID to cancel."},
                },
                "required": ["run_id"],
            },
        },
    ]


def _compact_run(run: dict, *, include_result: bool = True, allow_raw: bool = False) -> dict:
    iso = run.get("isolation") if isinstance(run.get("isolation"), dict) else {}
    isolated = bool(run.get("output_isolation", False) and iso.get("enabled"))
    out = {
        "run_id": run["id"],
        "parent_id": run.get("parent_id"),
        "root_id": run.get("root_id"),
        "role": run.get("role"),
        "title": run.get("title"),
        "status": run.get("status"),
        "current_action": run.get("current_action"),
        "provider_name": run.get("provider_name"),
        "model": run.get("model"),
        "api_mode": run.get("api_mode"),
        "effort": run.get("effort") or None,
        "task_category": run.get("task_category") or None,
        "permission_mode": run.get("permission_mode"),
        "output_isolation": isolated,
        "latency_ms": run.get("latency_ms"),
        "usage": {
            "input_tokens": run.get("input_tokens"),
            "cached_input_tokens": run.get("cached_input_tokens"),
            "output_tokens": run.get("output_tokens"),
            "reasoning_tokens": run.get("reasoning_tokens"),
        },
    }
    if run.get("failover_from"):
        out["failover_from"] = run["failover_from"]
    if run.get("error_message"):
        out["error"] = run["error_message"]

    if isolated:
        if run.get("format_status"):
            out["format_status"] = run["format_status"]
        if include_result and run.get("status") == "completed":
            out["delivery_summary"] = iso.get("delivery_summary")
            if iso.get("unstructured_notice"):
                out["unstructured_notice"] = iso["unstructured_notice"]
            if iso.get("scope_audit") is not None:
                out["scope_audit"] = iso["scope_audit"]
            if iso.get("verification_report") is not None:
                out["verification_report"] = iso["verification_report"]
            if iso.get("quarantine") is not None:
                out["quarantine"] = iso["quarantine"]
            if allow_raw and run.get("result_text") is not None:
                out["result"] = run["result_text"]
        else:
            q_info = iso.get("quarantine") if isinstance(iso.get("quarantine"), dict) else {}
            out["isolation"] = {
                "enabled": True,
                "contract_injected": bool(iso.get("contract_injected")),
                "quarantine_dir": q_info.get("dir"),
            }
    else:
        out["format_status"] = run.get("format_status") or "bypassed"
        if include_result and run.get("result_text") is not None:
            out["result"] = run["result_text"]

    if "steps" in run:
        out["steps"] = run["steps"]
    return out


def _isolation_spawn_kwargs(args: dict) -> dict:
    out_iso = args.get("output_isolation")
    if out_iso is None and "disableOutputContract" in args:
        out_iso = not bool(args.get("disableOutputContract"))
    return {
        "output_isolation": out_iso,
        "baseline_assumptions": args.get("baseline_assumptions") if "baseline_assumptions" in args else args.get("baselineAssumptions"),
        "allowed_paths": args.get("allowed_paths") if "allowed_paths" in args else args.get("allowedPaths"),
        "verification_commands": args.get("verification_commands") if "verification_commands" in args else args.get("verificationCommands"),
        "verify_timeout_seconds": args.get("verify_timeout_seconds") if "verify_timeout_seconds" in args else args.get("verifyTimeoutSeconds"),
        "auto_repair_format": args.get("auto_repair_format", args.get("autoRepairFormat", True)),
        "quarantine_dir": args.get("quarantine_dir") if "quarantine_dir" in args else args.get("quarantineDir"),
    }


class SubagentMCP:
    """Handles MCP JSON-RPC requests and client configuration for Codex & Antigravity."""

    def __init__(self, store, subagents, origin: str, *, codex_home: Path | None = None,
                 codex_cli_home: Path | None = None, gemini_home: Path | None = None):
        self.store = store
        self.subagents = subagents
        self.origin = origin
        self.codex_home = Path(codex_home) if codex_home else Path.home() / ".codex"
        self.codex_cli_home = Path(codex_cli_home) if codex_cli_home else Path.home() / ".codex-cli"
        self.gemini_home = Path(gemini_home) if gemini_home else Path.home() / ".gemini"

    def _mcp_key(self, *, rotate: bool = False) -> str:
        with self.store.lock:
            secret = self.store.get_secret("subagent:mcp") or {}
            if rotate or not secret.get("key"):
                secret["key"] = secrets.token_urlsafe(24)
                self.store.put_secret("subagent:mcp", secret)
            return str(secret["key"])

    def endpoint_url(self) -> str:
        return f"{self.origin}/mcp/{self._mcp_key()}"

    def rotate_key(self) -> dict:
        self._mcp_key(rotate=True)
        return {
            "status": self.integration_status(),
            "message": "已重置本地 MCP 密钥。如已接入 Codex 或 Antigravity，请重新点击对应客户端的「启用」更新配置。",
        }

    def _codex_config_path(self, target: str = "codex") -> Path:
        home = self.codex_cli_home if target == "codex_cli" else self.codex_home
        return home / "config.toml"

    def _antigravity_mcp_path(self) -> Path:
        return self.gemini_home / "config" / "mcp_config.json"

    def _read_codex_state(self, target: str = "codex") -> dict:
        path = self._codex_config_path(target)
        expected = self.endpoint_url()
        if not path.exists():
            return {"configured": False, "matches_origin": False, "path": str(path), "state": "not_configured"}
        try:
            data = tomllib.loads(path.read_text(encoding="utf-8-sig"))
        except (ValueError, OSError, UnicodeError):
            return {"configured": False, "matches_origin": False, "path": str(path), "state": "unreadable"}
        entry = (data.get("mcp_servers") or {}).get(CODEX_MCP_KEY)
        if not isinstance(entry, dict) or not entry.get("url"):
            return {"configured": False, "matches_origin": False, "path": str(path), "state": "not_configured"}
        matches = entry.get("url") == expected
        return {
            "configured": True,
            "matches_origin": matches,
            "path": str(path),
            "state": "connected" if matches else "needs_update",
        }

    def _read_antigravity_state(self) -> dict:
        path = self._antigravity_mcp_path()
        expected = self.endpoint_url()
        if not path.exists():
            return {"configured": False, "matches_origin": False, "path": str(path), "state": "not_configured"}
        try:
            data = json.loads(path.read_text(encoding="utf-8-sig"))
        except (ValueError, OSError, UnicodeError):
            return {"configured": False, "matches_origin": False, "path": str(path), "state": "unreadable"}
        entry = (data.get("mcpServers") or {}).get(ANTIGRAVITY_MCP_KEY)
        if not isinstance(entry, dict) or not entry.get("url"):
            return {"configured": False, "matches_origin": False, "path": str(path), "state": "not_configured"}
        matches = entry.get("url") == expected
        return {
            "configured": True,
            "matches_origin": matches,
            "path": str(path),
            "state": "connected" if matches else "needs_update",
        }

    def integration_status(self) -> dict:
        # Never expose raw MCP secret in ordinary status; return masked display URL for UI preview.
        masked = f"{self.origin}/mcp/<local-key>"
        return {
            "masked_url": masked,
            "codex": self._read_codex_state("codex"),
            "codex_cli": self._read_codex_state("codex_cli"),
            "antigravity": self._read_antigravity_state(),
        }

    def configure_codex(self, enable: bool, *, target: str = "codex") -> dict:
        if target not in ("codex", "codex_cli"):
            raise ValueError("未知的 Codex 目标客户端。")
        path = self._codex_config_path(target)
        backup_kind = "codex-cli-mcp" if target == "codex_cli" else "codex-mcp"
        label = "Codex CLI" if target == "codex_cli" else "Codex App"
        with self.store.lock:
            if target == "codex_cli" and enable:
                sync_shared_codex_assets(self.codex_home, self.codex_cli_home)
            original = (
                path.read_text(encoding="utf-8-sig")
                if path.exists()
                else (default_cli_seed_config(self.codex_home) if target == "codex_cli" and enable else "")
            )
            try:
                doc = tomlkit.parse(original)
            except Exception:
                raise ValueError(f"{label} config.toml 无法解析，已停止修改。") from None
            self.store.backup(backup_kind, {"path": str(path), "config_toml": file_snapshot(path)})
            if enable:
                if "mcp_servers" not in doc:
                    doc["mcp_servers"] = tomlkit.table(is_super_table=True)
                servers = doc["mcp_servers"]
                if not hasattr(servers, "__setitem__"):
                    raise ValueError(f"{label} config.toml 中的 mcp_servers 必须是 TOML 表。")
                table = tomlkit.table()
                table["url"] = self.endpoint_url()
                servers[CODEX_MCP_KEY] = table
            else:
                servers = doc.get("mcp_servers")
                if hasattr(servers, "pop"):
                    servers.pop(CODEX_MCP_KEY, None)
            rendered = doc.as_string()
            if "\r\n" in original:
                rendered = rendered.replace("\r\n", "\n").replace("\n", "\r\n")
            if tomllib.loads(rendered) != doc.unwrap():
                raise ValueError("Codex TOML 校验未通过，未覆盖原文件。")
            atomic_write(path, rendered.encode("utf-8"))
        return {
            "status": self.integration_status(),
            "message": (f"已将 Agent Switch Subagent MCP 写入 {label} 配置（已自动备份）。重启或重开会话后生效。"
                        if enable else f"已从 {label} 配置移除 Subagent MCP（已自动备份）。"),
        }

    def configure_antigravity(self, enable: bool) -> dict:
        path = self._antigravity_mcp_path()
        with self.store.lock:
            raw = path.read_bytes() if path.exists() else None
            if raw is not None:
                try:
                    data = json.loads(raw.decode("utf-8-sig"))
                    if not isinstance(data, dict):
                        raise ValueError()
                except (ValueError, UnicodeError):
                    raise ValueError("Antigravity mcp_config.json 无法解析，已停止修改。") from None
            else:
                data = {}
            self.store.backup("antigravity-mcp", {"path": str(path), "mcp_config_json": file_snapshot(path)})
            servers = data.get("mcpServers")
            if servers is None:
                servers = {}
                data["mcpServers"] = servers
            if not isinstance(servers, dict):
                raise ValueError("Antigravity mcp_config.json 中的 mcpServers 必须是 JSON 对象。")
            if enable:
                servers[ANTIGRAVITY_MCP_KEY] = {"url": self.endpoint_url()}
            else:
                servers.pop(ANTIGRAVITY_MCP_KEY, None)
            text = json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
            if raw and b"\r\n" in raw:
                text = text.replace("\n", "\r\n")
            atomic_write(path, text.encode("utf-8"))
        return {
            "status": self.integration_status(),
            "message": ("已将 Agent Switch Subagent MCP 写入 Antigravity 配置（已自动备份）。重新加载 MCP 后生效。"
                        if enable else "已从 Antigravity 配置移除 Subagent MCP（已自动备份）。"),
        }

    def restore_backup(self, kind: str, payload: dict) -> dict:
        with self.store.lock:
            if kind in ("codex-mcp", "codex-cli-mcp"):
                target = "codex_cli" if kind == "codex-cli-mcp" else "codex"
                path = self._codex_config_path(target)
                self.store.backup(kind, {"path": str(path), "config_toml": file_snapshot(path)})
                data = decode_snapshot(payload.get("config_toml"))
                if data is None:
                    path.unlink(missing_ok=True)
                else:
                    atomic_write(path, data)
                return {"status": self.integration_status(), "message": "已恢复 Codex MCP 备份。"}
            if kind == "antigravity-mcp":
                path = self._antigravity_mcp_path()
                self.store.backup("antigravity-mcp", {"path": str(path), "mcp_config_json": file_snapshot(path)})
                data = decode_snapshot(payload.get("mcp_config_json"))
                if data is None:
                    path.unlink(missing_ok=True)
                else:
                    atomic_write(path, data)
                return {"status": self.integration_status(), "message": "已恢复 Antigravity MCP 备份。"}
            raise ValueError("不支持的 MCP 备份类型。")

    # --- MCP Streamable HTTP Transport ---

    def _detect_client(self, handler) -> str:
        ua = (handler.headers.get("User-Agent") or "").lower()
        if "codex" in ua:
            return "codex"
        if "antigravity" in ua or "gemini" in ua:
            return "antigravity"
        return "mcp"

    def _dispatch_tool(self, name: str, args: dict, client_source: str) -> tuple[dict, bool]:
        args = args if isinstance(args, dict) else {}
        try:
            if name == "subagent_list_pool":
                nodes = [
                    {
                        "node_id": n["node_id"],
                        "name": n["name"],
                        "domain": n.get("domain") or "",
                        "domain_policy": n.get("domain_policy"),
                        "priority": n["priority"],
                        "protocol": n["protocol"],
                        "api_mode": n["api_mode"],
                        "model": n["model"],
                        "available_models": n["available_models"],
                        "effort": n.get("effort") or "",
                        "tags": n["tags"],
                        "max_concurrency": n["max_concurrency"],
                        "active_runs": n["active_runs"],
                        "queued_runs": n["queued_runs"],
                        "healthy": n["healthy"],
                        "cooldown_remaining": n["cooldown_remaining"],
                        "max_permission_mode": n["max_permission_mode"],
                        "allow_tools": n["allow_tools"],
                    }
                    for n in self.subagents.list_pool()
                    if n["enabled"]
                ]
                return {
                    "enabled_count": len(nodes),
                    "domain_policies": self.subagents.list_domain_policies(enabled_only=True),
                    "nodes": nodes,
                    "settings": self.subagents.get_settings(),
                }, False

            if name == "subagent_spawn":
                wait = args.get("wait", True)
                timeout_val = args.get("timeout_seconds") or DEFAULT_TIMEOUT_SECONDS
                run = self.subagents.spawn(
                    title=args.get("title") or "",
                    prompt=args.get("prompt") or "",
                    role=args.get("role") or "Worker",
                    node_id=args.get("node_id"),
                    model=args.get("model"),
                    effort=args.get("effort"),
                    tags=args.get("tags"),
                    task_category=args.get("task_category"),
                    exclude_domains=args.get("exclude_domains"),
                    allowed_domains=args.get("allowed_domains"),
                    permission_mode=args.get("permission_mode"),
                    workspace_dir=args.get("workspace_dir"),
                    parent_id=args.get("parent_run_id"),
                    client_source=client_source,
                    max_turns=args.get("max_turns") or 10,
                    timeout_seconds=timeout_val,
                    allow_failover=args.get("allow_failover"),
                    **_isolation_spawn_kwargs(args),
                )
                if wait:
                    final = self.subagents.wait([run["id"]], timeout_seconds=timeout_val)[0]
                    return _compact_run(final, include_result=True), final["status"] == "failed"
                return _compact_run(run, include_result=False), False

            if name == "subagent_spawn_batch":
                tasks = args.get("tasks")
                if not isinstance(tasks, list) or not 1 <= len(tasks) <= 16:
                    raise ValueError("tasks 必须包含 1 至 16 个子任务。")
                wait = args.get("wait", True)
                parent_id = args.get("parent_run_id")
                spawned = []
                for item in tasks:
                    if not isinstance(item, dict):
                        raise ValueError("每个任务必须是 JSON 对象。")
                    run = self.subagents.spawn(
                        title=item.get("title") or "",
                        prompt=item.get("prompt") or "",
                        role=item.get("role") or "Worker",
                        node_id=item.get("node_id"),
                        model=item.get("model"),
                        effort=item.get("effort"),
                        tags=item.get("tags"),
                        task_category=item.get("task_category"),
                        exclude_domains=item.get("exclude_domains"),
                        allowed_domains=item.get("allowed_domains"),
                        permission_mode=item.get("permission_mode"),
                        workspace_dir=item.get("workspace_dir"),
                        parent_id=parent_id,
                        client_source=client_source,
                        max_turns=item.get("max_turns") or 10,
                        timeout_seconds=item.get("timeout_seconds") or DEFAULT_TIMEOUT_SECONDS,
                        allow_failover=item.get("allow_failover"),
                        **_isolation_spawn_kwargs(item),
                    )
                    spawned.append(run)
                if wait:
                    results = self.subagents.wait(
                        [r["id"] for r in spawned],
                        timeout_seconds=args.get("timeout_seconds") or DEFAULT_TIMEOUT_SECONDS,
                        parent_run_id=parent_id,
                    )
                    return {"runs": [_compact_run(r, include_result=True) for r in results]}, False
                return {
                    "run_ids": [r["id"] for r in spawned],
                    "runs": [_compact_run(r, include_result=False) for r in spawned],
                }, False

            if name == "subagent_status":
                include_steps = bool(args.get("include_steps", False))
                include_results = bool(args.get("include_results", True))
                allow_raw = bool(args.get("allow_raw", False))
                if args.get("run_id"):
                    run = self.subagents.get_run(str(args["run_id"]), include_steps=include_steps)
                    done = run["status"] in ("completed", "failed", "cancelled")
                    out = _compact_run(run, include_result=include_results and done, allow_raw=allow_raw)
                    out["all_done"] = done
                    return out, False
                if isinstance(args.get("run_ids"), list) and args["run_ids"]:
                    runs = [self.subagents.get_run(str(rid), include_steps=include_steps) for rid in args["run_ids"][:32]]
                    active = sum(1 for r in runs if r["status"] in ("pending", "queued", "running", "waiting", "cancelling"))
                    completed = sum(1 for r in runs if r["status"] == "completed")
                    failed = sum(1 for r in runs if r["status"] == "failed")
                    cancelled = sum(1 for r in runs if r["status"] == "cancelled")
                    return {
                        "all_done": active == 0,
                        "active_count": active,
                        "completed_count": completed,
                        "failed_count": failed,
                        "cancelled_count": cancelled,
                        "runs": [_compact_run(r, include_result=include_results and r["status"] == "completed", allow_raw=allow_raw) for r in runs],
                    }, False
                if args.get("root_id"):
                    tree = self.subagents.list_runs(root_id=str(args["root_id"]))
                    runs = tree["runs"]
                    active = sum(1 for r in runs if r["status"] in ("pending", "queued", "running", "waiting", "cancelling"))
                    return {
                        "all_done": active == 0,
                        "active_count": active,
                        "counts": tree["counts"],
                        "runs": [_compact_run(r, include_result=include_results and r["status"] == "completed", allow_raw=allow_raw) for r in runs],
                    }, False
                recent = self.subagents.list_runs(limit=25)
                runs = recent["runs"]
                active = sum(1 for r in runs if r["status"] in ("pending", "queued", "running", "waiting", "cancelling"))
                return {
                    "all_done": active == 0,
                    "active_count": active,
                    "counts": recent["counts"],
                    "runs": [_compact_run(r, include_result=False) for r in runs],
                }, False

            if name == "subagent_wait":
                run_ids = args.get("run_ids")
                if not isinstance(run_ids, list) or not run_ids:
                    raise ValueError("请提供至少一个 run_id。")
                results = self.subagents.wait([str(rid) for rid in run_ids[:16]], timeout_seconds=args.get("timeout_seconds") or 300)
                return {"runs": [_compact_run(r, include_result=True) for r in results]}, False

            if name == "subagent_cancel":
                run = self.subagents.cancel(str(args.get("run_id") or ""))
                return _compact_run(run, include_result=False), False

            return {"error": f"Unknown tool: {name}"}, True
        except Exception as exc:
            return {"error": str(exc) or type(exc).__name__}, True

    def handle_http(self, handler, supplied_key: str):
        try:
            if not ipaddress.ip_address(handler.client_address[0]).is_loopback:
                handler.json(403, {"error": "仅允许本机访问 MCP 接口。"})
                return
        except ValueError:
            handler.json(403, {"error": "连接来源无效。"})
            return

        expected = self._mcp_key()
        if not isinstance(supplied_key, str) or not hmac.compare_digest(supplied_key.encode(), expected.encode()):
            handler.json(401, {"error": "MCP 密钥无效。请在 Agent Switch 中重新启用对应客户端配置。"})
            return

        if handler.command == "DELETE":
            handler.send_response(204)
            handler.send_header("Content-Length", "0")
            handler.send_header("Connection", "close")
            handler.end_headers()
            handler.close_connection = True
            return

        if handler.command == "GET":
            # Streamable HTTP spec allows returning 405 when server does not offer an unsolicited GET SSE stream.
            handler.send_response(405)
            handler.send_header("Allow", "POST, DELETE")
            handler.send_header("Content-Length", "0")
            handler.send_header("Connection", "close")
            handler.end_headers()
            handler.close_connection = True
            return

        if handler.command != "POST":
            handler.json(405, {"error": "仅支持 POST / DELETE。"})
            return

        if handler.headers.get("Transfer-Encoding"):
            handler.json(400, {"error": "MCP 请求不支持分块传输。"})
            return
        try:
            length = int(handler.headers.get("Content-Length", "0"))
        except ValueError:
            length = -1
        if not 0 < length <= 4 * 1024 * 1024:
            handler.json(413, {"error": "MCP 请求体大小无效。"})
            return
        raw = handler.rfile.read(length)
        handler._agent_switch_body_read = len(raw)
        try:
            msg = json.loads(raw)
        except (ValueError, UnicodeDecodeError):
            handler.json(400, {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Invalid JSON"}})
            return

        if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
            handler.json(400, {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid JSON-RPC request"}})
            return

        req_id = msg.get("id")
        method = str(msg.get("method") or "")
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
        session_id = handler.headers.get("Mcp-Session-Id") or uuid.uuid4().hex

        # JSON-RPC notifications have no id -> return 202 Accepted with empty body.
        if "id" not in msg or req_id is None and method.startswith("notifications/"):
            handler.send_response(202)
            handler.send_header("Mcp-Session-Id", session_id)
            handler.send_header("Content-Length", "0")
            handler.send_header("Connection", "close")
            handler.end_headers()
            handler.close_connection = True
            return

        def send_rpc(payload: dict):
            encoded = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
            handler.send_response(200)
            handler.send_header("Content-Type", "application/json; charset=utf-8")
            handler.send_header("Content-Length", str(len(encoded)))
            handler.send_header("Cache-Control", "no-store")
            handler.send_header("Mcp-Session-Id", session_id)
            handler.send_header("Connection", "close")
            handler.end_headers()
            handler.close_connection = True
            handler.wfile.write(encoded)
            handler.wfile.flush()

        if method == "initialize":
            client_proto = str(params.get("protocolVersion") or MCP_PROTOCOL_VERSION)
            send_rpc({
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": client_proto if client_proto in ("2024-11-05", "2025-03-26", "2025-06-18") else MCP_PROTOCOL_VERSION,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": "agent-switch-subagents", "version": __version__},
                },
            })
            return

        if method == "ping":
            send_rpc({"jsonrpc": "2.0", "id": req_id, "result": {}})
            return

        if method == "tools/list":
            send_rpc({"jsonrpc": "2.0", "id": req_id, "result": {"tools": _mcp_tools(self.subagents)}})
            return

        if method == "tools/call":
            tool_name = str(params.get("name") or "")
            tool_args = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
            # Allow long waits on subagent_spawn / subagent_wait without tripping the default 30s socket timeout.
            handler.connection.settimeout(660)
            data, is_error = self._dispatch_tool(tool_name, tool_args, self._detect_client(handler))
            send_rpc({
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps(data, ensure_ascii=False, indent=2)}],
                    "isError": is_error,
                },
            })
            return

        send_rpc({
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        })
