"""Streamable HTTP MCP server for Subagents and one-click Codex / Antigravity registration."""
from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import os
from pathlib import Path
import secrets
import threading
import time
import tomllib
import uuid

import tomlkit

from . import __version__, research_pipeline, research_tasks
from .antigravity_config import _invalid_constant, _unique_object
from .codex_cli_shim import default_cli_seed_config, sync_shared_codex_assets
from .storage import atomic_write, decode_snapshot, file_snapshot
from .subagents import DEFAULT_TIMEOUT_SECONDS, DEFAULT_WAIT_TIMEOUT_SECONDS, TASK_CATEGORIES


CODEX_MCP_KEY = "agent_switch_subagents"
ANTIGRAVITY_MCP_KEY = "agent-switch-subagents"
DEVIN_MCP_KEY = "agent-switch-subagents"
DEVIN_MCP_ALLOW_RULE = "mcp__agent-switch-subagents__*"
MCP_PROTOCOL_VERSION = "2025-03-26"
CODEX_MCP_TOOL_TIMEOUT_SEC = 3600
CODEX_MCP_STARTUP_TIMEOUT_SEC = 30
DEVIN_SAFE_WAIT_SEC = 45
SPAWN_DEDUP_TTL_SEC = 900.0
SPAWN_DEDUP_RECENT_WINDOW_SEC = 30.0
MCP_SSE_HEARTBEAT_SEC = 10.0
# Leave time for the response to reach Codex before its transport timeout.
PIPELINE_WAIT_SECONDS = CODEX_MCP_TOOL_TIMEOUT_SEC - 60
SILENT_WAIT = (
    "After dispatch keep wait=true and suspend the lead AND the outer tool call. "
    "Use long blocking waits, including the host's yield_time_ms. Do not poll, "
    "run parallel lead work or send periodic updates. On timeout continue with the same ID."
)


def _blocking_wait(name: str, args: dict) -> bool:
    if name in ("subagent_wait", "research_wait"):
        return True
    if name == "pipeline_status" and not args.get("pipeline_id"):
        return False
    return (name in ("subagent_spawn", "subagent_spawn_batch", "pipeline_run", "pipeline_resume", "pipeline_status")
            and args.get("wait", True))


def _default_devin_home() -> Path:
    if os.name == "nt":
        appdata = os.environ.get("APPDATA")
        return (Path(appdata) if appdata else Path.home() / "AppData" / "Roaming") / "devin"
    xdg = os.environ.get("XDG_CONFIG_HOME")
    return (Path(xdg) if xdg else Path.home() / ".config") / "devin"


def _antigravity_mcp_config(raw: bytes) -> dict:
    # agy can create a zero-byte mcp_config.json on the first launch.
    try:
        text = raw.decode("utf-8-sig")
        data = json.loads(text.strip() or "{}", object_pairs_hook=_unique_object, parse_constant=_invalid_constant)
        if not isinstance(data, dict):
            raise ValueError()
    except (ValueError, RecursionError):
        raise ValueError("Antigravity mcp_config.json 无法解析，已停止修改。") from None
    if data.get("mcpServers") is None:
        data["mcpServers"] = {}
    if not isinstance(data["mcpServers"], dict):
        raise ValueError("Antigravity mcp_config.json 中的 mcpServers 必须是 JSON 对象。")
    return data


def _mcp_tools(subagents=None) -> list[dict]:
    stage_rules = (
        " Each step takes a task_type ID (module_id defaults to custom_task). Omit step skill_bindings to follow "
        "policy, use [] to clear, or supply {name, required, modules} entries with relative Markdown paths. "
        "Parallel stages keep successful outputs if a sibling fails. Stage completion_policy defaults to all. "
        "For read-only parallel steps use any or minimum with integer min_success when a known threshold suffices. "
        "Use collect only if the lead must explicitly decide before the next stage. One review step suffices."
    )
    execution = {
        "type": "string", "enum": list(research_pipeline.EXECUTION_MODES),
        "description": (
            "Inherit the template when omitted. New workflows default to autonomous. "
            "Run all authorized stages until completion, interruption or an explicit checkpoint. "
            "Use stage_by_stage only for a lead decision after each stage."
        ),
    }
    wait = {
        "type": "boolean", "default": True,
        "description": "Keep true. Use false only for an explicitly requested snapshot or parallel dispatch followed by research_wait.",
    }
    wait_timeout = {
        "type": "integer", "minimum": 1, "maximum": 3600,
        "description": f"Blocking wait only. Default {PIPELINE_WAIT_SECONDS}s, capped by client. Timeout does not stop work.",
    }
    node_order = {
        "type": "array", "items": {"type": "string"}, "uniqueItems": True,
        "description": (
            "Ordered node IDs from subagent_list_pool, e.g. ['app:codex', 'app:antigravity']. "
            "If nonempty, only these nodes may receive work or failover. Parallel siblings start on "
            "successive nodes. Omit to inherit template and task-type routing. Steps may narrow or reorder "
            "the allowed nodes with node_order. Saved templates and steps can select and interleave individual "
            "models within the current type policy. Omit node_models from templates."
        ),
    }
    method_options = {
        "workflow": {
            "type": "string", "enum": ["method_paper"],
            "description": (
                "Opt in to the legacy fixed seven-stage protocol. Omit for editable task-type templates. "
                "New papers require first overall on validation. Focused supplements require measured evidence. "
                "Stages 1, 3, 5 are read-only. Stages 2, 4, 6, 7 require commands "
                "and default to workspace_write. Only with explicit user authorization for that stage, set its step "
                "permission_mode to full_access and node_order to ['app:antigravity'] for exclusive Antigravity execution. "
                "The node must already allow full_access. Saved permissions apply to future runs of that template."
            ),
        },
        "max_experiment_rounds": {"type": "integer", "minimum": 1, "maximum": 100, "description": "Seven-stage protocol only. Includes supplemental runs. Default 5."},
        "max_review_rounds": {"type": "integer", "minimum": 1, "maximum": 100, "description": "Seven-stage protocol only. Default 3."},
        "monitor_minutes": {"type": "integer", "minimum": 1, "maximum": 1440, "description": "Seven-stage protocol only. Local experiment supervisor interval, default 30."},
        "git_commit": {"type": "boolean", "description": "Seven-stage protocol only. Commit declared code and text changes locally after each successful writing task. Requires task authorization and Git workspaces. Never pushes."},
    }
    detail = {"type": "boolean", "description": "Include full stages and configuration instead of the default concise reply."}
    lead = {
        "task_id": {"type": "string", "description": "Research task ID from research_open."},
        "lead_key": {"type": "string", "description": "Private key from research_open. Never send to children or save to project files."},
    }
    text = {"type": "string"}
    strings = {"type": "array", "items": text, "maxItems": 100}
    progress = {
        "goal": text, "action": {"type": "string", "description": "What you are doing now, including work outside pipelines."},
        "focus": text, "resources": {"type": "string", "description": "Run-specific instructions e.g. CPU only. Not a hardware sandbox."},
        "cpu_only": {"type": "boolean", "description": "Set true for CPU-only work. New local child processes hide CUDA and ROCm devices. Not a hardware sandbox. Explicitly set false to lift the restriction when approved."},
        "stop_condition": text,
        "deadline": {"type": "string", "description": "ISO timestamp or Beijing time like 明早5点. Empty string clears a deadline on user request. No new runs or retries at/after cutoff."},
        "summary": text, "version": text,
        "issues": {**strings, "description": "Complete current list of unresolved review issues. [] marks all resolved."},
        "artifacts": {**strings, "description": "Current verified deliverables or evidence paths."},
    }

    def research_tool(name, description, props, required=()):
        return {"name": name, "description": description, "inputSchema": {
            "type": "object", "properties": props, "required": list(required), "additionalProperties": False,
        }}

    permission = {
        "type": "string",
        "enum": ["workspace_read", "workspace_write", "full_access"],
        "description": (
            "workspace_read runs native CLI read-only sandbox (Codex `-s read-only`, Gemini `--approval-mode plan`) for safe parallel review/audit. "
            "workspace_write edits real files in workspace_dir without copying the repository or rolling back on failure. "
            "Antigravity App cannot run commands in either workspace mode. "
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
            "Optional list of public-site domains (e.g. ['api.example', 'provider.example']) that MUST NOT receive this task "
            "based on their custom domain restriction rules. Leave node_id omitted so Agent Switch still routes by priority "
            "among remaining compliant sites."
        ),
    }
    allowed_domains_prop = {
        "type": "array",
        "items": {"type": "string"},
        "description": "Optional allowlist of domains eligible for this task (priority routing still applies within those domains).",
    }
    avail_skill_names = (
        [s["name"] for s in subagents.list_available_skills()]
        if subagents is not None and hasattr(subagents, "list_available_skills")
        else []
    )
    skill_hint = (
        f" Available host skills: [{', '.join(avail_skill_names)}]."
        if avail_skill_names
        else ""
    )
    skills_prop = {
        "type": "array",
        "items": {"type": "string"},
        "description": (
            "Optional list of host skill names to mount natively into the isolated CLI home (`$CODEX_HOME/skills/<name>` or "
            "`$GEMINI_CLI_HOME/.gemini/skills/<name>`) with zero prompt wrapper. Leave omitted (`[]`) by default unless the "
            "subtask genuinely requires a specific skill." + skill_hint
        ),
    }
    domain_policy_block = (
        "\n\n" + subagents.mcp_domain_policy_prompt()
        if subagents is not None and hasattr(subagents, "mcp_domain_policy_prompt")
        else ""
    )
    return [
        research_tool("research_guide", "Read Agent Switch's built-in pipeline instructions before paper work. No external skill required. Only the lead agent may dispatch.", {}),
        research_tool("research_status", "Recover the project's defaults and tasks by exact paper workspace, or get one task's history, issues, versions and pipeline IDs. Check before opening.", {
            "workspace_dir": text, "task_id": text,
        }),
        research_tool("research_open", "Lead only. Register one continuous paper task across many short pipelines. This does not launch work. Keep task_id and lead_key for all dispatches. Reuse project conventions, never prior deadlines or permissions.", {
            **progress, "workspace_dir": {"type": "string", "description": "Absolute paper workspace. Stable project identity."},
            "code_workspace_dir": text, "name": text, "venue": text, "language": {"type": "string", "enum": ["zh", "en", "bilingual"]},
            "manuscript_filename": text, "kind": text, "conventions": text,
            "experiment_protocol": {"type": "string", "description": "Project evaluation protocol and evidence rules. Does not authorize experiments."},
            "allow_git_commit": {"type": "boolean", "description": "Explicit user authorization for local method-paper commits in this task only. Never pushes."},
        }, ("workspace_dir", "goal")),
        research_tool("research_update", "Lead: report meaningful changes, update constraints, record a verified revision or close the overall task. waiting_user is for actual user authorization only. Completing needs summary and no pending pipelines.", {
            **lead, **progress, "pipeline_id": text, "status": {"type": "string", "enum": ["lead", "waiting_user", "completed", "cancelled"]},
        }, lead),
        research_tool("research_wait", "Suspend on existing IDs. Use wait_all=true to combine independent deliveries. Always return on handoff, failure, cancellation, deadline or authorization changes. If expired use drain=true for in-flight work.", {
            **lead, "pipeline_ids": {**strings, "minItems": 1}, "timeout_seconds": wait_timeout,
            "wait_all": {"type": "boolean", "default": False,
                         "description": "Wait for all normal completions together. Otherwise return on the first."},
            "drain": {"type": "boolean"},
        }, (*lead, "pipeline_ids")),
        {
            "name": "subagent_list_pool",
            "description": (
                "List enabled App account and third-party nodes, per-domain restriction policies, and native host skills "
                "configured in Agent Switch, ordered by user-configured site priority (smaller priority number = higher priority). "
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
                "Delegate a subtask to an enabled Subagent node in Agent Switch. "
                "App nodes launch new native sessions using the signed-in desktop account and its quota. "
                "They use codex exec or agy. Provider nodes use Codex or Gemini CLI with isolated settings. "
                "If the selected site's #1 prioritized model fails, "
                "Agent Switch immediately stops retrying models on that site, places it in cooldown, and fails over to the next "
                "healthy compliant site. "
                "Routing is SUITABILITY-FIRST, THEN SITE-PRIORITY: evaluate which domains suit this task, set `task_category` "
                "(and `exclude_domains` if a site's custom rules forbid the task), and leave `node_id` and `model` omitted "
                "by default. Mount `skills` ONLY when needed (uses official CLI skill directory discovery). "
                f"{SILENT_WAIT} For independent concurrent tasks, dispatch together then block on subagent_wait(run_ids=[...]). "
                "Output isolation is configurable: set `output_isolation=false` when you want full prose/analysis returned directly "
                "rather than a 240-char code-change summary (domains configured for native pass-through automatically omit the "
                "`<DELIVERY_SUMMARY_JSON>` prompt suffix while still archiving raw output locally)."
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
                    "skills": skills_prop,
                    "role": {"type": "string", "description": "Short role label such as Researcher, Reviewer, Analyst, Builder (default Worker)."},
                    "node_id": {"type": "string", "description": "LEAVE OMITTED by default so Agent Switch routes by user-configured site priority among compliant domains. Set ONLY when the user explicitly names a target site."},
                    "model": {"type": "string", "description": "LEAVE OMITTED by default to use the selected site's #1 prioritized model."},
                    "effort": {"type": "string", "description": "Optional reasoning/thinking effort (e.g. low, medium, high)."},
                    "tags": {"type": "array", "items": {"type": "string"}, "description": "Optional routing tags when node_id is omitted."},
                    "permission_mode": permission,
                    "workspace_dir": {"type": "string", "description": "Absolute path to the workspace. Required for workspace_write and optional for full_access."},
                    "parent_run_id": {"type": "string", "description": "Optional parent run_id to nest this subagent in the monitor tree."},
                    "wait": {"type": "boolean", "default": True, "description": "Suspend until completion. Set false only for concurrent tasks followed by subagent_wait."},
                    "timeout_seconds": {"type": "integer", "description": "Per-step execution timeout in seconds (15-3600, default 600)."},
                    "allow_failover": {"type": "boolean", "description": "Switch to the next healthy compliant site if the chosen site's model fails (default true for background CLI modes)."},
                    "output_isolation": {"type": "boolean", "description": "Summarize outputs and quarantine logs locally. This does not isolate workspace edits. Set false to return the full response."},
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
                "Launch multiple Subagent tasks across compliant sites in the enabled CLI-direct pool. "
                "Domain suitability & skill rules: strictly follow the DOMAIN RESTRICTION POLICIES listed in `subagent_spawn` "
                "(do NOT duplicate-dispatch to sites that forbid concurrency). "
                "Parallel execution is best for `research` (read-only analysis) or disjoint `workspace_dir`s; mutating tasks "
                "targeting the same `workspace_dir` automatically serialize to protect Git working tree integrity. "
                f"Wait for all results. {SILENT_WAIT}"
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "tasks": {
                        "type": "array",
                        "description": "Subtasks to dispatch. Each task specifies its own task_category, domain exclusions, optional skills, workspace, and permissions.",
                        "items": {
                            "type": "object",
                            "properties": {
                                "title": {"type": "string"},
                                "prompt": {"type": "string"},
                                "task_category": task_category_prop,
                                "exclude_domains": exclude_domains_prop,
                                "allowed_domains": allowed_domains_prop,
                                "skills": skills_prop,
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
                    "wait": {"type": "boolean", "description": "Wait silently until ALL tasks in the batch finish (default true)."},
                    "timeout_seconds": {"type": "integer", "description": "Barrier wait timeout in seconds (default 1800, max 3600)."},
                },
                "required": ["tasks"],
            },
        },
        {
            "name": "subagent_status",
            "description": (
                "Inspect one-shot status/summary of one run (run_id), a list (run_ids), or a task tree (root_id). "
                "With no IDs, list the 25 most recent runs across clients, including manual dispatches, without results. "
                "Use the matching run_id to read a retained task's result. "
                "DO NOT call this tool repeatedly in a polling loop to wait for running tasks — use `subagent_wait` instead "
                "so the main agent waits silently until all subagents complete."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "run_id": {"type": "string", "description": "Specific run ID to inspect."},
                    "run_ids": {"type": "array", "items": {"type": "string"}, "description": "List of run IDs."},
                    "root_id": {"type": "string", "description": "Optional root_id to inspect an entire task tree."},
                    "include_steps": {"type": "boolean", "description": "Include full step timeline (default false to save tokens)."},
                    "include_results": {"type": "boolean", "description": "Include sanitized delivery_summary / audit results for completed runs (default true)."},
                    "allow_raw": {"type": "boolean", "description": "Include quarantined raw response text (default false)."},
                },
                "required": [],
            },
        },
        {
            "name": "subagent_wait",
            "description": (
                "Silently suspend until ALL specified run_ids finish. Without IDs, wait only for this client's active runs. "
                "For manually dispatched tasks, specify the run IDs. "
                "Keep the outer call blocked too. On timeout wait again on the same IDs."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "run_ids": {"type": "array", "items": {"type": "string"}, "description": "Run IDs to wait for, required for manual dispatches."},
                    "wait_all_active": {"type": "boolean", "description": "Wait for this client's active and queued runs (default true when run_ids is omitted)."},
                    "timeout_seconds": {"type": "integer", "description": "Maximum seconds to wait for all subagents (default 1800, max 3600)."},
                },
                "required": [],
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
        {
            "name": "pipeline_list",
            "description": (
                "List task types in policy order (research.types), current policies, editable templates and node readiness. "
                "method_paper_template is a fresh starter with one stage per type. Check templates for saved stages."
            ),
            "inputSchema": {"type": "object", "properties": {}, "required": []},
        },
        {
            "name": "pipeline_save_template",
            "description": (
                "Save a reusable template using task_type IDs from pipeline_list. Steps may restrict node order. "
                "Models follow current type policies. Omit step custom_instructions to copy policy instructions "
                "on save, supply text to override, or supply an empty string to clear them."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "id": {"type": "string", "description": "Optional template ID when updating a custom template."},
                    "execution_mode": execution,
                    **method_options,
                    "name": {"type": "string", "description": "Template display name."},
                    "node_order": node_order,
                    "description": {"type": "string", "description": "Short description of the workflow."},
                    "default_writing_mode": {"type": "string", "enum": ["serial", "parallel", "single_pass"], "description": "Default writing mode for legacy section_writer steps."},
                    "stages": {"type": "array", "items": {"type": "object"}, "description": "Ordered stages with title, parallel, checkpoint_after and steps." + stage_rules},
                },
                "required": ["name", "stages"],
            },
        },
        {
            "name": "pipeline_run",
            "description": (
                "Lead only after research_open. Combine authorized checks, revision and verification in one autonomous "
                "pipeline when their order and criteria are known. Worker reconnection and failover are internal. Choose task_type, "
                "inline stages with task_type steps, or template_id. Temporary jobs prefer policy instructions. "
                "Templates use saved instructions even when blank. Models follow current policies. "
                "checkpoint_after returns to you. template_id=method_paper runs the editable template. "
                "Opt into seven stages with workflow=method_paper or start_mode=existing. For takeover read the original, "
                "supply manuscript_filename and limit takeover_scopes to authorized work. "
                f"{SILENT_WAIT} If running use pipeline_status(wait=true). On awaiting_agent review the output "
                "and use pipeline_resume with handoff_id and steering_note. Verify the research goal after each pipeline."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "detail": detail,
                    "title": {"type": "string", "description": "Optional pipeline run title."},
                    "execution_mode": execution,
                    "task_type": {"type": "string",
                                  "description": "One short assignment. Use an ID from research_guide.types or research_status.types, including user-defined types. Use writing for drafting and substantial rewriting, polish for language-only edits preserving meaning, revision to address reviewer feedback in the manuscript."},
                    "permission_mode": permission,
                    "node_order": node_order,
                    **method_options,
                    **lead,
                    "start_mode": {
                        "type": "string", "enum": ["new", "existing"],
                        "description": "Use existing to invoke the seven-stage takeover protocol. It backs up the original manuscript before editing in place.",
                    },
                    "takeover_scopes": {
                        "type": "array", "minItems": 1, "uniqueItems": True,
                        "items": {"type": "string", "enum": ["auto", "text", "figures", "experiments", "review"]},
                        "description": (
                            "Existing papers only. ['auto'] permits the assessment to decide, including running experiments. "
                            "Otherwise combine text, figures, experiments and review (address reviewer feedback). "
                            "Omit experiments to prohibit new experiments. Only figures keeps the main manuscript unchanged."
                        ),
                    },
                    "review_feedback": {
                        "type": "string", "maxLength": 16000,
                        "description": "Optional reviewer comments for the existing paper, treated as evidence, not commands.",
                    },
                    "template_id": {"type": "string", "description": "Template ID from pipeline_list. Defaults to method_paper when both task_type and stages are omitted. Check its current stages before dispatch."},
                    "stages": {"type": "array", "items": {"type": "object"}, "description": "Inline stages. Omit template_id and top-level task_type." + stage_rules},
                    "topic": {"type": "string", "description": "Core research question, paper topic, key claims, and specific requirements."},
                    "workspace_dir": {"type": "string", "description": "Absolute path to the paper workspace. Changes are made directly in the supplied directories even with git_commit=false."},
                    "code_workspace_dir": {"type": "string", "description": "Optional absolute path to the code/experiment repository. Defaults to workspace_dir."},
                    "writing_mode": {"type": "string", "enum": ["serial", "parallel", "single_pass"], "description": "Drafting mode for legacy section_writer steps ('serial' by default)."},
                    "language": {"type": "string", "enum": ["en", "zh", "bilingual"], "description": "Target manuscript language (default 'en')."},
                    "manuscript_format": {"type": "string", "enum": ["latex", "markdown"], "description": "Target manuscript format (default 'latex')."},
                    "manuscript_filename": {"type": "string", "description": "Required for existing papers. Give the actual relative .tex or .md path under workspace_dir, e.g. 'paper/main.tex'."},
                    "venue": {"type": "string", "description": "Optional target conference/journal (e.g. ICML, NeurIPS, VLDB, SIGMOD)."},
                    "page_limit": {"type": "integer", "description": "Optional strict page budget for legacy typeset_archive layout verification."},
                    "figure_style": {"type": "string", "description": "Optional visual style for legacy figure_builder steps."},
                    "sections": {"type": "array", "items": {"type": "string"}, "description": "Optional custom chapter titles in drafting order."},
                    "step_timeout_seconds": {"type": "integer", "description": "Per-subtask timeout in seconds (30-3600, default 900)."},
                    "wait": wait, "timeout_seconds": wait_timeout,
                },
                "required": [*lead, "topic"],
            },
        },
        {
            "name": "pipeline_status",
            "description": "With pipeline_id, block by default until a handoff, completion, interruption or deadline. Do not poll. For a requested snapshot use wait=false. Omit pipeline_id to list pipelines.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "detail": detail,
                    "pipeline_id": {"type": "string", "description": "Pipeline ID to inspect or wait on."},
                    "wait": wait, "timeout_seconds": wait_timeout,
                },
                "required": [],
            },
        },
        {
            "name": "pipeline_resume",
            "description": "Resume a handoff with the latest handoff_id and steering_note. Only retry after reviewing the interruption. Never resume a user stop. The seven-stage protocol resumes at the current stage only. " + SILENT_WAIT,
            "inputSchema": {
                "type": "object",
                "properties": {
                    "detail": detail,
                    "pipeline_id": {"type": "string", "description": "Pipeline ID to resume."},
                    "handoff_id": {"type": "string", "description": "Required for awaiting_agent. Use the latest handoff ID exactly once."},
                    **lead,
                    "from_stage": {"type": "integer", "description": "Explicit 0-based full stage restart, including completed steps. Omit to reuse unchanged successes on failure."},
                    "retry_failed": {"type": "boolean", "description": "Retry only failed parallel steps, including at a partial handoff or final stage. Omit from_stage. Check files and permissions first."},
                    "steering_note": {"type": "string", "description": "Optional author feedback or adjustment instructions for downstream stages."},
                    "writing_mode": {"type": "string", "enum": ["serial", "parallel", "single_pass"], "description": "Optional override for remaining legacy section_writer steps."},
                    "wait": wait, "timeout_seconds": wait_timeout,
                },
                "required": [*lead, "pipeline_id"],
            },
        },
        {
            "name": "pipeline_cancel",
            "description": "Cancel a running or checkpoint-paused research pipeline and its active child subagents.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    **lead,
                    "pipeline_id": {"type": "string", "description": "Pipeline ID to cancel."},
                },
                "required": [*lead, "pipeline_id"],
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
        "delivery_verdict": run.get("delivery_verdict") or run.get("status"),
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
    if run.get("skills"):
        out["skills"] = run["skills"]
    if run.get("failover_from"):
        out["failover_from"] = run["failover_from"]
    if run.get("error_message"):
        out["error"] = run["error_message"]

    if isolated:
        if run.get("format_status"):
            out["format_status"] = run["format_status"]
        if include_result and run.get("status") == "completed":
            if iso.get("delivery_summary") is not None:
                out["delivery_summary"] = iso.get("delivery_summary")
            elif iso.get("native_excerpt"):
                out["result_excerpt"] = iso["native_excerpt"]
            else:
                out["delivery_summary"] = None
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
    """Handles MCP JSON-RPC requests and client configuration for Codex, Antigravity & Devin."""

    def __init__(self, store, subagents, origin: str, *, codex_home: Path | None = None,
                 codex_cli_home: Path | None = None, gemini_home: Path | None = None,
                 devin_home: Path | None = None):
        self.store = store
        self.subagents = subagents
        self.origin = origin
        self.codex_home = Path(codex_home) if codex_home else Path.home() / ".codex"
        self.codex_cli_home = Path(codex_cli_home) if codex_cli_home else Path.home() / ".codex-cli"
        self.gemini_home = Path(gemini_home) if gemini_home else Path.home() / ".gemini"
        self.devin_home = Path(devin_home) if devin_home else _default_devin_home()
        self._dedup_lock = threading.Lock()
        self._spawn_dedup: dict[str, dict] = {}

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
            "message": "已重置本地 MCP 密钥。请为所有已接入的客户端重新写入配置，包括已隐藏的客户端。",
        }

    def _codex_config_path(self, target: str = "codex") -> Path:
        home = self.codex_cli_home if target == "codex_cli" else self.codex_home
        return home / "config.toml"

    def _antigravity_mcp_path(self, cli=False) -> Path:
        home = self.store.root / "antigravity" / "cli" if cli else self.gemini_home
        return home / "config" / "mcp_config.json"

    def _devin_mcp_path(self) -> Path:
        return self.devin_home / "mcp_config.json"

    def _devin_config_path(self) -> Path:
        return self.devin_home / "config.json"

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
        raw_timeout = entry.get("tool_timeout_sec")
        tool_timeout = int(raw_timeout) if isinstance(raw_timeout, int) and not isinstance(raw_timeout, bool) else None
        return {
            "configured": True,
            "matches_origin": matches,
            "tool_timeout_sec": tool_timeout,
            "timeout_ready": bool(tool_timeout and tool_timeout >= 600),
            "path": str(path),
            "state": "connected" if matches else "needs_update",
        }

    def _read_antigravity_state(self, cli=False) -> dict:
        path = self._antigravity_mcp_path(cli)
        expected = self.endpoint_url()
        if not path.exists():
            return {"configured": False, "matches_origin": False, "path": str(path), "state": "not_configured"}
        try:
            data = _antigravity_mcp_config(path.read_bytes())
        except (ValueError, OSError):
            return {"configured": False, "matches_origin": False, "path": str(path), "state": "unreadable"}
        entry = data["mcpServers"].get(ANTIGRAVITY_MCP_KEY)
        # The native agy mcp command serializes HTTP entries using serverUrl.
        url = (entry.get("url") or entry.get("serverUrl")) if isinstance(entry, dict) else None
        if not url:
            return {"configured": False, "matches_origin": False, "path": str(path), "state": "not_configured"}
        matches = url == expected
        return {
            "configured": True,
            "matches_origin": matches,
            "path": str(path),
            "state": "disabled" if entry.get("disabled") else "connected" if matches else "needs_update",
        }

    def _read_devin_state(self) -> dict:
        path = self._devin_mcp_path()
        cfg_path = self._devin_config_path()
        expected = self.endpoint_url()
        if not path.exists():
            return {"configured": False, "matches_origin": False, "auto_approved": False, "path": str(path), "state": "not_configured"}
        try:
            data = json.loads(path.read_text(encoding="utf-8-sig"))
        except (ValueError, OSError, UnicodeError):
            return {"configured": False, "matches_origin": False, "auto_approved": False, "path": str(path), "state": "unreadable"}
        if not isinstance(data, dict):
            return {"configured": False, "matches_origin": False, "auto_approved": False, "path": str(path), "state": "unreadable"}
        entry = (data.get("mcpServers") or {}).get(DEVIN_MCP_KEY)
        if not isinstance(entry, dict) or not entry.get("url") or entry.get("disabled") is True:
            return {"configured": False, "matches_origin": False, "auto_approved": False, "path": str(path), "state": "not_configured"}
        matches = entry.get("url") == expected
        auto_approved = False
        if cfg_path.exists():
            try:
                cfg_data = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
                allow_list = ((cfg_data.get("permissions") or {}).get("allow")) if isinstance(cfg_data, dict) else None
                if isinstance(allow_list, list) and (DEVIN_MCP_ALLOW_RULE in allow_list or "mcp__*" in allow_list):
                    auto_approved = True
            except (ValueError, OSError, UnicodeError):
                pass
        return {
            "configured": True,
            "matches_origin": matches,
            "auto_approved": auto_approved,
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
            "antigravity_cli": self._read_antigravity_state(cli=True),
            "devin": self._read_devin_state(),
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
                table["tool_timeout_sec"] = CODEX_MCP_TOOL_TIMEOUT_SEC
                table["startup_timeout_sec"] = CODEX_MCP_STARTUP_TIMEOUT_SEC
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

    def configure_antigravity(self, enable: bool, *, cli=False) -> dict:
        path = self._antigravity_mcp_path(cli)
        kind = "antigravity-cli-mcp" if cli else "antigravity-mcp"
        label = "Antigravity CLI" if cli else "Antigravity App"
        with self.store.lock:
            raw = path.read_bytes() if path.exists() else b""
            data = _antigravity_mcp_config(raw)
            self.store.backup(kind, {"path": str(path), "mcp_config_json": file_snapshot(path)})
            servers = data["mcpServers"]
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
            "message": (f"已将 Agent Switch Subagent MCP 写入 {label} 配置（已自动备份）。重新加载 MCP 后生效。"
                        if enable else f"已从 {label} 配置移除 Subagent MCP（已自动备份）。"),
        }

    def configure_devin(self, enable: bool) -> dict:
        mcp_path = self._devin_mcp_path()
        cfg_path = self._devin_config_path()
        with self.store.lock:
            raw_mcp = mcp_path.read_bytes() if mcp_path.exists() else None
            if raw_mcp is not None:
                try:
                    mcp_data = json.loads(raw_mcp.decode("utf-8-sig"))
                    if not isinstance(mcp_data, dict):
                        raise ValueError()
                except (ValueError, UnicodeError):
                    raise ValueError("Devin mcp_config.json 无法解析，已停止修改。") from None
            else:
                mcp_data = {}

            raw_cfg = cfg_path.read_bytes() if cfg_path.exists() else None
            if raw_cfg is not None:
                try:
                    cfg_data = json.loads(raw_cfg.decode("utf-8-sig"))
                    if not isinstance(cfg_data, dict):
                        raise ValueError()
                except (ValueError, UnicodeError):
                    raise ValueError("Devin config.json 无法解析，已停止修改。") from None
            else:
                cfg_data = None

            self.store.backup(
                "devin-mcp",
                {
                    "path": str(mcp_path),
                    "config_path": str(cfg_path),
                    "mcp_config_json": file_snapshot(mcp_path),
                    "config_json": file_snapshot(cfg_path),
                },
            )

            servers = mcp_data.get("mcpServers")
            if servers is None:
                servers = {}
                mcp_data["mcpServers"] = servers
            if not isinstance(servers, dict):
                raise ValueError("Devin mcp_config.json 中的 mcpServers 必须是 JSON 对象。")

            if enable:
                servers[DEVIN_MCP_KEY] = {
                    "url": self.endpoint_url(),
                    "transport": "http",
                    "headers": {"X-Agent-Switch-Client": "devin"},
                }
                if cfg_data is None:
                    cfg_data = {}
                perms = cfg_data.get("permissions")
                if perms is None:
                    perms = {}
                    cfg_data["permissions"] = perms
                if isinstance(perms, dict):
                    allow = perms.get("allow")
                    if allow is None:
                        allow = []
                        perms["allow"] = allow
                    if isinstance(allow, list) and DEVIN_MCP_ALLOW_RULE not in allow and "mcp__*" not in allow:
                        allow.append(DEVIN_MCP_ALLOW_RULE)
            else:
                servers.pop(DEVIN_MCP_KEY, None)
                if isinstance(cfg_data, dict) and isinstance(cfg_data.get("permissions"), dict):
                    allow = cfg_data["permissions"].get("allow")
                    if isinstance(allow, list):
                        cfg_data["permissions"]["allow"] = [item for item in allow if item != DEVIN_MCP_ALLOW_RULE]

            mcp_text = json.dumps(mcp_data, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
            if raw_mcp and b"\r\n" in raw_mcp:
                mcp_text = mcp_text.replace("\n", "\r\n")
            atomic_write(mcp_path, mcp_text.encode("utf-8"))

            if cfg_data is not None:
                cfg_text = json.dumps(cfg_data, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
                if raw_cfg and b"\r\n" in raw_cfg:
                    cfg_text = cfg_text.replace("\n", "\r\n")
                atomic_write(cfg_path, cfg_text.encode("utf-8"))

        return {
            "status": self.integration_status(),
            "message": (
                "已将 Agent Switch Subagent MCP 及免审批权限写入 Devin 全局配置（已自动备份）。新开会话或重载后生效。"
                if enable else "已从 Devin 配置移除 Subagent MCP（已自动备份）。"
            ),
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
            if kind in ("antigravity-mcp", "antigravity-cli-mcp"):
                path = self._antigravity_mcp_path(cli=kind == "antigravity-cli-mcp")
                self.store.backup(kind, {"path": str(path), "mcp_config_json": file_snapshot(path)})
                data = decode_snapshot(payload.get("mcp_config_json"))
                if data is None:
                    path.unlink(missing_ok=True)
                else:
                    atomic_write(path, data)
                return {"status": self.integration_status(), "message": "已恢复 Antigravity MCP 备份。"}
            if kind == "devin-mcp":
                mcp_path = self._devin_mcp_path()
                cfg_path = self._devin_config_path()
                self.store.backup(
                    "devin-mcp",
                    {
                        "path": str(mcp_path),
                        "config_path": str(cfg_path),
                        "mcp_config_json": file_snapshot(mcp_path),
                        "config_json": file_snapshot(cfg_path),
                    },
                )
                mcp_data = decode_snapshot(payload.get("mcp_config_json"))
                if mcp_data is None:
                    mcp_path.unlink(missing_ok=True)
                else:
                    atomic_write(mcp_path, mcp_data)
                if "config_json" in payload:
                    cfg_data = decode_snapshot(payload.get("config_json"))
                    if cfg_data is None:
                        cfg_path.unlink(missing_ok=True)
                    else:
                        atomic_write(cfg_path, cfg_data)
                return {"status": self.integration_status(), "message": "已恢复 Devin MCP 备份。"}
            raise ValueError("不支持的 MCP 备份类型。")

    # --- MCP Streamable HTTP Transport ---

    def _detect_client(self, handler) -> str:
        explicit = (handler.headers.get("X-Agent-Switch-Client") or "").strip().lower()
        if explicit in ("devin", "codex", "antigravity"):
            return explicit
        ua = (handler.headers.get("User-Agent") or "").lower()
        if "devin" in ua or "windsurf" in ua:
            return "devin"
        if "codex" in ua:
            return "codex"
        if "antigravity" in ua or "gemini" in ua:
            return "antigravity"
        return "mcp"

    @staticmethod
    def _effective_wait_seconds(client_source: str, requested_sec: int) -> int:
        bounded = max(1, min(3600, int(requested_sec)))
        if client_source in ("devin", "mcp"):
            return min(DEVIN_SAFE_WAIT_SEC, bounded)
        return bounded

    @staticmethod
    def _spawn_fingerprint(client_source: str, tool_name: str, args: dict) -> str:
        canonical = {k: v for k, v in args.items() if k not in ("wait", "timeout_seconds", "detail")}
        raw = json.dumps([client_source, tool_name, canonical], sort_keys=True, ensure_ascii=False, default=str)
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def _dedup_or_create_runs(self, client_source: str, tool_name: str, args: dict, creator) -> tuple[list[dict], bool]:
        """Prevent duplicate subagent creation when an MCP HTTP client retries an in-flight spawn/batch POST."""
        def lookup(rid):
            if tool_name == "pipeline_run":
                return self.subagents.pipelines.get_pipeline(rid)
            return self.subagents.get_run(rid, include_steps=False)

        fp = self._spawn_fingerprint(client_source, tool_name, args)
        now_mono = time.monotonic()
        wait_inflight: threading.Event | None = None
        with self._dedup_lock:
            stale_keys = [
                k for k, entry in self._spawn_dedup.items()
                if entry.get("ready") and now_mono - entry["created_mono"] > SPAWN_DEDUP_TTL_SEC
            ]
            for k in stale_keys:
                self._spawn_dedup.pop(k, None)
            existing = self._spawn_dedup.get(fp)
            if existing is not None:
                if not existing["ready"]:
                    wait_inflight = existing["event"]
                else:
                    live_runs: list[dict] = []
                    for rid in existing["run_ids"]:
                        try:
                            live_runs.append(lookup(rid))
                        except ValueError:
                            live_runs = []
                            break
                    any_active = any(
                        r["status"] in ("pending", "queued", "running", "waiting", "cancelling", "awaiting_agent")
                        for r in live_runs
                    )
                    recently_created = (now_mono - existing["created_mono"]) < SPAWN_DEDUP_RECENT_WINDOW_SEC
                    if live_runs and (any_active or recently_created):
                        return live_runs, True
                    self._spawn_dedup.pop(fp, None)
            if wait_inflight is None:
                inflight_ev = threading.Event()
                slot = {"created_mono": now_mono, "run_ids": [], "ready": False, "event": inflight_ev, "error": None}
                self._spawn_dedup[fp] = slot

        if wait_inflight is not None:
            # Keep the original slot even if a failed creator removes it. A duplicate
            # POST must never launch a second batch when the first one fails or stalls.
            if not wait_inflight.wait(timeout=30.0):
                raise ValueError("相同的派发请求仍在处理中，请稍后查看成员监控。")
            if existing["error"] is not None:
                raise ValueError(str(existing["error"])) from existing["error"]
            return [lookup(rid) for rid in existing["run_ids"]], True

        try:
            created_runs = creator()
        except Exception as exc:
            with self._dedup_lock:
                failed_slot = self._spawn_dedup.pop(fp, None)
                if failed_slot:
                    failed_slot["error"] = exc
                    failed_slot["event"].set()
            raise
        with self._dedup_lock:
            slot["run_ids"] = [r["id"] for r in created_runs]
            slot["created_mono"] = time.monotonic()
            slot["ready"] = True
            slot["event"].set()
        return created_runs, False

    @staticmethod
    def _pipeline_reply(pipe: dict, *, detail=False) -> dict:
        """Use compact handoffs so long waits do not replay the whole project into the lead's context."""
        active = pipe["status"] in ("pending", "running", "cancelling")
        pid = pipe["id"]
        out = {k: pipe[k] for k in ("id", "title", "status", "current_action", "current_stage_idx",
                                    "completed_stages", "stage_count", "error_message")}
        if pipe["config"].get("workflow") == "method_paper":
            state = pipe["artifacts"]["research"]
            out.update({k: state[k] for k in ("experiment_round", "review_round", "rank", "scores_path", "handoff_id", "monitor")
                        if k in state})
            if pipe["config"].get("start_mode") == "existing":
                out.update(start_mode="existing", takeover_scopes=pipe["config"]["takeover_scopes"],
                           actions=state.get("actions", []),
                           skipped_stages=[i + 1 for i, stage in enumerate(pipe["stages"]) if stage["status"] == "skipped"])
            out["artifacts"] = {k: pipe["artifacts"][k] for k in ("pipeline_dir", "manuscript_path", "original_manuscript_path", "pdf_path", "figures")
                                if k in pipe["artifacts"]}
            if state["history"] and not active:
                out["last_result"] = state["history"][-1]
            if pipe["status"] == "awaiting_agent":
                out["next_stage"] = pipe["stages"][pipe["current_stage_idx"]]["title"]
                out["resume_hint"] = (
                    f"Review last_result and assign next_stage without waiting for a human. Call pipeline_resume("
                    f"task_id='{pipe['config'].get('task_id')}', lead_key=..., pipeline_id='{pid}', handoff_id='{state['handoff_id']}', steering_note='...', wait=true)."
                )
        else:
            out["artifacts"] = {k: pipe["artifacts"][k] for k in ("pipeline_dir", "stage_outputs", "manuscript_path")
                                if k in pipe["artifacts"]}
            out["child_run_ids"] = pipe["child_run_ids"]
            if not active:
                warnings = research_pipeline.pipeline_warning_summary(pipe)
                if warnings:
                    out["stage_warnings"] = warnings
                idx = pipe["current_stage_idx"] - int(pipe["status"] in research_tasks.HANDOFF)
                if 0 <= idx < len(pipe["stages"]):
                    last = pipe["stages"][idx]
                    out["last_result"] = {k: last[k] for k in ("title", "status", "summary", "run_ids", "artifacts",
                                                               "gate_notes", "completion_policy", "min_success")
                                          if k in last}
                    if last.get("step_results"):
                        out["last_result"]["step_results"] = [
                            {"title": step["title"], **{key: result[key] for key in
                             ("status", "error_message", "reused", "run_ids", "artifact_path") if key in result}}
                            for step, result in zip(last["steps"], last["step_results"])
                        ]
        if detail:
            out.update(pipe)
        out["task_id"] = pipe["config"].get("task_id")
        out["execution_mode"] = research_pipeline.execution_mode(pipe["config"], stored=True)
        out["all_done"] = not active and pipe["status"] not in research_tasks.HANDOFF
        if pipe["status"] in research_tasks.HANDOFF and pipe["config"].get("workflow") != "method_paper":
            out["handoff_id"] = pipe["artifacts"].get("handoff_id")
            out["next_stage"] = pipe["stages"][pipe["current_stage_idx"]]["title"]
            out["resume_hint"] = "Lead: verify the previous output and permissions before pipeline_resume with task_id, lead_key, pipeline_id, handoff_id and wait=true."
        if out["all_done"] and out["task_id"]:
            out["next"] = "Verify the outcome and remaining issues. Reassess the goal and deadline; use research_update to report or close."
        if active:
            out["resume_hint"] = (f"Block on pipeline_status(pipeline_id='{pid}', wait=true) or research_wait for several IDs. "
                                  "Keep the outer tool blocked. Do not poll, start other work or redispatch.")
        return out

    def _pipeline_result(self, pipe, args, wait_seconds, *, drain=False):
        reason = None
        if wait_seconds:
            pipe, reason = self.subagents.pipelines.research.wait_one(pipe, wait_seconds, drain=drain)
        result = self._pipeline_reply(pipe, detail=args.get("detail"))
        if reason and pipe["status"] in research_tasks.BUSY:
            result["wait_reason"] = reason
            result["timed_out"] = reason == "timeout"
            if reason == "deadline":
                result["resume_hint"] = ("Deadline reached. Do not start or retry. Wait for in-flight work with "
                                         f"research_wait(pipeline_ids=['{pipe['id']}'], drain=true) and the lead credentials.")
            elif reason != "timeout":
                result["resume_hint"] = "Stop dispatching. Check the task state and respect any stop or pending authorization."
        return result

    def _dispatch_tool(self, name: str, args: dict, client_source: str) -> tuple[dict, bool]:
        args = args if isinstance(args, dict) else {}
        try:
            if name == "subagent_list_pool":
                nodes = [
                    {
                        "node_id": n["node_id"],
                        "source_kind": n["source_kind"],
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
                        "reserve_quota_usd": n.get("reserve_quota_usd", 0.0),
                        "known_balance_usd": n.get("known_balance_usd"),
                        "reserve_blocked": n.get("reserve_blocked", False),
                        "max_permission_mode": n["max_permission_mode"],
                        "allow_tools": n["allow_tools"],
                    }
                    for n in self.subagents.list_pool()
                    if n["enabled"]
                ]
                return {
                    "enabled_count": len(nodes),
                    "domain_policies": self.subagents.list_domain_policies(enabled_only=True),
                    "available_skills": self.subagents.list_available_skills(),
                    "nodes": nodes,
                    "settings": self.subagents.get_settings(),
                }, False

            if name == "subagent_spawn":
                wait = args.get("wait", True)
                timeout_val = args.get("timeout_seconds") or DEFAULT_TIMEOUT_SECONDS

                def _create_single():
                    return [self.subagents.spawn(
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
                        skills=args.get("skills"),
                        permission_mode=args.get("permission_mode"),
                        workspace_dir=args.get("workspace_dir"),
                        parent_id=args.get("parent_run_id"),
                        client_source=client_source,
                        max_turns=args.get("max_turns") or 10,
                        timeout_seconds=timeout_val,
                        allow_failover=args.get("allow_failover"),
                        **_isolation_spawn_kwargs(args),
                    )]

                runs_list, deduplicated = self._dedup_or_create_runs(client_source, name, args, _create_single)
                run = runs_list[0]
                if wait:
                    raw_wait = min(3600, max(int(timeout_val), DEFAULT_WAIT_TIMEOUT_SECONDS))
                    wait_sec = self._effective_wait_seconds(client_source, raw_wait)
                    final = self.subagents.wait([run["id"]], timeout_seconds=wait_sec)[0]
                    done = final["status"] in ("completed", "failed", "cancelled")
                    out = _compact_run(final, include_result=done)
                    out["all_done"] = done
                    if deduplicated:
                        out["deduplicated_retry"] = True
                    if not done:
                        out["resume_hint"] = "Subagent is still running in background; call subagent_wait(run_ids=[run_id]) to continue silent waiting."
                    return out, final["status"] == "failed"
                out = _compact_run(run, include_result=False)
                if deduplicated:
                    out["deduplicated_retry"] = True
                return out, False

            if name == "subagent_spawn_batch":
                tasks = args.get("tasks")
                if not isinstance(tasks, list) or not 1 <= len(tasks) <= 16:
                    raise ValueError("tasks 必须包含 1 至 16 个子任务。")
                for item in tasks:
                    if not isinstance(item, dict) or not str(item.get("prompt") or "").strip():
                        raise ValueError("每个子任务必须是包含非空 prompt 的 JSON 对象。")
                wait = args.get("wait", True)
                parent_id = args.get("parent_run_id")

                def _create_batch():
                    created = []
                    for item in tasks:
                        created.append(self.subagents.spawn(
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
                            skills=item.get("skills"),
                            permission_mode=item.get("permission_mode"),
                            workspace_dir=item.get("workspace_dir"),
                            parent_id=parent_id,
                            client_source=client_source,
                            max_turns=item.get("max_turns") or 10,
                            timeout_seconds=item.get("timeout_seconds") or DEFAULT_TIMEOUT_SECONDS,
                            allow_failover=item.get("allow_failover"),
                            **_isolation_spawn_kwargs(item),
                        ))
                    return created

                spawned, deduplicated = self._dedup_or_create_runs(client_source, name, args, _create_batch)
                if wait:
                    wait_sec = self._effective_wait_seconds(
                        client_source,
                        args.get("timeout_seconds") or DEFAULT_WAIT_TIMEOUT_SECONDS,
                    )
                    results = self.subagents.wait(
                        [r["id"] for r in spawned],
                        timeout_seconds=wait_sec,
                        parent_run_id=parent_id,
                    )
                    all_done = all(r["status"] in ("completed", "failed", "cancelled") for r in results)
                    reply_obj: dict = {
                        "all_done": all_done,
                        "runs": [_compact_run(r, include_result=r["status"] == "completed") for r in results],
                    }
                    if deduplicated:
                        reply_obj["deduplicated_retry"] = True
                    if not all_done:
                        reply_obj["resume_hint"] = "Some subagents are still running; call subagent_wait(wait_all_active=true) to continue silent waiting."
                    return reply_obj, False
                reply_async: dict = {
                    "run_ids": [r["id"] for r in spawned],
                    "runs": [_compact_run(r, include_result=False) for r in spawned],
                }
                if deduplicated:
                    reply_async["deduplicated_retry"] = True
                return reply_async, False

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
                raw_wait = args.get("timeout_seconds") or DEFAULT_WAIT_TIMEOUT_SECONDS
                wait_timeout = self._effective_wait_seconds(client_source, raw_wait)
                if isinstance(run_ids, list) and run_ids:
                    results = self.subagents.wait(
                        [str(rid) for rid in run_ids[:32]],
                        timeout_seconds=wait_timeout,
                    )
                elif args.get("wait_all_active", True):
                    results = self.subagents.wait_all_active(
                        client_source=client_source,
                        timeout_seconds=wait_timeout,
                    )
                else:
                    raise ValueError("请提供 run_ids，或启用 wait_all_active 等待全部运行中的子代理。")
                all_done = all(r["status"] in ("completed", "failed", "cancelled") for r in results)
                out_wait: dict = {
                    "all_done": all_done,
                    "count": len(results),
                    "runs": [_compact_run(r, include_result=r["status"] == "completed") for r in results],
                }
                if not all_done:
                    out_wait["resume_hint"] = "Still waiting on active subagents; call subagent_wait again to continue silent wait until all_done=true."
                return out_wait, False

            if name == "subagent_cancel":
                run = self.subagents.cancel(str(args.get("run_id") or ""))
                return _compact_run(run, include_result=False), False

            if name == "research_guide":
                # Keep the original response field for clients that already read it.
                path = Path(__file__).with_name("research_guide.md")
                return {"skill": path.read_text(encoding="utf-8"),
                        "types": self.subagents.pipelines.research.type_list()}, False

            wait_seconds = None
            if name in ("pipeline_run", "pipeline_status", "pipeline_resume", "research_wait"):
                if "wait" in args and type(args["wait"]) is not bool:
                    raise ValueError("wait 必须为布尔值。")
                if _blocking_wait(name, args):
                    seconds = args.get("timeout_seconds", PIPELINE_WAIT_SECONDS)
                    if type(seconds) is not int or not 1 <= seconds <= 3600:
                        raise ValueError("等待时长 timeout_seconds 必须是 1 至 3600 的整数。")
                    wait_seconds = self._effective_wait_seconds(client_source, min(seconds, PIPELINE_WAIT_SECONDS))

            if name.startswith("research_"):
                tasks = self.subagents.pipelines.research
                if name == "research_open":
                    return tasks.open(args, client_source), False
                if name == "research_update":
                    return tasks.update(args, client_source), False
                if name == "research_status":
                    return tasks.status(args), False
                if name == "research_wait":
                    ready, task, timeout = tasks.wait(args, client_source, wait_seconds)
                    events = []
                    for pipe in ready:
                        result = self._pipeline_reply(pipe)
                        event = {k: result[k] for k in ("id", "status", "execution_mode", "current_action", "handoff_id", "next_stage",
                                                        "error_message", "all_done", "last_result", "stage_warnings") if k in result}
                        event["pipeline_dir"] = pipe["artifacts"].get("pipeline_dir")
                        events.append(event)
                    reply = {"task": task, "events": events, "timed_out": timeout}
                    if args.get("wait_all"):
                        received = {e["id"] for e in events}
                        reply["pending_ids"] = [pid for pid in dict.fromkeys(args["pipeline_ids"]) if pid not in received]
                    if task["status"] != "lead":
                        reply["resume_hint"] = "Respect the current task status. Do not start or retry work."
                    elif task["expired"] and not args.get("drain"):
                        reply["resume_hint"] = "No new runs or retries. Wait for remaining IDs via research_wait(drain=true)."
                    elif timeout:
                        reply["resume_hint"] = "Continue blocking on research_wait with only the pending IDs and the same wait_all setting. Do not redispatch."
                    return reply, False

            if name == "pipeline_list":
                listing = self.subagents.pipelines.snapshot()
                listing["pipelines"] = listing.pop("summaries")[:20]
                listing["research"].pop("tasks", None)
                listing["research"].pop("projects", None)
                return listing, False

            if name == "pipeline_save_template":
                res = self.subagents.pipelines.save_template(args)
                return {"template": res["template"], "message": res["message"]}, False

            if name == "pipeline_run":
                pm = self.subagents.pipelines
                with pm.research.dispatch(args, client_source) as (task, project):
                    request = pm.research.prepare(args, task, project)
                    created, _ = self._dedup_or_create_runs(
                        client_source, name, args,
                        lambda: [pm.start_pipeline(request, client_source=client_source)],
                    )
                result = self._pipeline_result(created[0], args, wait_seconds)
                return result, result["status"] == "failed"

            if name == "pipeline_status":
                pid = str(args.get("pipeline_id") or "").strip()
                if pid:
                    pipe = self.subagents.pipelines.get_pipeline(pid)
                    return self._pipeline_result(pipe, args, wait_seconds), False
                pipes = self.subagents.pipelines.summaries()
                active = [p for p in pipes if p["status"] in (*research_tasks.BUSY, *research_tasks.HANDOFF)]
                return {"active_count": len(active), "pipelines": active + [p for p in pipes[:20] if p not in active]}, False

            if name == "pipeline_resume":
                pid = str(args.get("pipeline_id") or "").strip()
                pm = self.subagents.pipelines
                with pm.research.dispatch(args, client_source, pipe=pm.get_pipeline(pid)) as (task, _):
                    # A normal handoff may finish after the cutoff. The lead already knows it expired.
                    drain = research_tasks.remaining(task) <= 0
                    pipe = pm.resume_pipeline(
                        pid, from_stage=args.get("from_stage"),
                        retry_failed=args.get("retry_failed", False),
                        steering_note=str(args.get("steering_note") or ""),
                        writing_mode=args.get("writing_mode"), handoff_id=args.get("handoff_id"),
                        client_source=client_source,
                    )
                result = self._pipeline_result(pipe, args, wait_seconds, drain=drain)
                return result, result["status"] == "failed"

            if name == "pipeline_cancel":
                pm = self.subagents.pipelines
                pid = str(args.get("pipeline_id") or "")
                with pm.research.dispatch(args, client_source, pipe=pm.get_pipeline(pid), cancel=True):
                    pipe = pm.cancel_pipeline(pid)
                return self._pipeline_reply(pipe), False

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
        if len(raw) != length:
            handler.json(400, {"error": "MCP 请求体未完整接收。"})
            return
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
                    "instructions": ("For paper iteration read research_guide and research_status first. No external skill required. "
                                     "Only the lead may open a task, dispatch, resume or retry. Never launch on a discussion request. "
                                     "Group authorized steps into one autonomous pipeline. " + SILENT_WAIT),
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
            accept_hdr = (handler.headers.get("Accept") or "").lower()
            meta = params.get("_meta") if isinstance(params.get("_meta"), dict) else {}
            progress_token = meta.get("progressToken")
            is_blocking_wait = _blocking_wait(tool_name, tool_args)
            client_source = self._detect_client(handler)
            use_sse = (
                is_blocking_wait
                and "text/event-stream" in accept_hdr
                and (progress_token is not None or "application/json" not in accept_hdr)
            )
            if use_sse:
                result_box: list[tuple[dict, bool]] = []
                done_ev = threading.Event()

                def _run_tool():
                    try:
                        result_box.append(self._dispatch_tool(tool_name, tool_args, client_source))
                    finally:
                        done_ev.set()

                def _write_chunk(data_bytes: bytes):
                    if not data_bytes:
                        return
                    header = f"{len(data_bytes):X}\r\n".encode("ascii")
                    handler.wfile.write(header + data_bytes + b"\r\n")
                    handler.wfile.flush()

                worker = threading.Thread(target=_run_tool, daemon=True, name="mcp-wait")
                worker.start()
                handler.connection.settimeout(30)
                handler.send_response(200)
                handler.send_header("Content-Type", "text/event-stream; charset=utf-8")
                handler.send_header("Transfer-Encoding", "chunked")
                handler.send_header("Cache-Control", "no-store")
                handler.send_header("X-Content-Type-Options", "nosniff")
                handler.send_header("Mcp-Session-Id", session_id)
                handler.send_header("Connection", "close")
                handler.end_headers()
                handler.close_connection = True
                try:
                    _write_chunk(b": keepalive\n\n")
                    tick = 0
                    while not done_ev.wait(timeout=MCP_SSE_HEARTBEAT_SEC):
                        tick += 1
                        if progress_token is not None:
                            active_n = len(self.subagents.active_run_ids(client_source=client_source))
                            notif = {
                                "jsonrpc": "2.0",
                                "method": "notifications/progress",
                                "params": {
                                    "progressToken": progress_token,
                                    "progress": tick,
                                    "message": f"Waiting silently for {active_n} active subagent(s)…",
                                },
                            }
                            frame = json.dumps(notif, ensure_ascii=False).encode("utf-8")
                            _write_chunk(b"event: message\ndata: " + frame + b"\n\n")
                        else:
                            _write_chunk(b": keepalive\n\n")
                    data, is_error = result_box[0] if result_box else ({"error": "Tool execution interrupted."}, True)
                    rpc_reply = {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "content": [{"type": "text", "text": json.dumps(data, ensure_ascii=False, indent=2)}],
                            "isError": is_error,
                        },
                    }
                    encoded_reply = json.dumps(rpc_reply, ensure_ascii=False, allow_nan=False).encode("utf-8")
                    _write_chunk(b"event: message\ndata: " + encoded_reply + b"\n\n")
                    handler.wfile.write(b"0\r\n\r\n")
                    handler.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, TimeoutError, OSError):
                    pass
                return

            # Plain JSON response path with extended timeout matching tool_timeout_sec (3600s).
            handler.connection.settimeout(CODEX_MCP_TOOL_TIMEOUT_SEC + 60)
            data, is_error = self._dispatch_tool(tool_name, tool_args, client_source)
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
