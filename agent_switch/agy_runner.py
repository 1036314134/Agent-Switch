"""Run one Antigravity task per native agy process with an isolated Gemini directory."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import threading
import time

from .codex_cli_runner import (
    MAX_EVENT_LINE_BYTES, MAX_EVENT_LOG_BYTES, MAX_STDERR_BYTES,
    _detect_http_status, _kill_process_tree, build_cli_env, prepare_worker_skills, unlink_staged_skills,
)
from .subagent_isolation import write_quarantine_file
from .telemetry import count


_DENIED = re.compile(
    r"permission[_ -]?(?:denied|required)|(?:denied|blocked|disallowed|rejected).{0,80}(?:tool|permission|approval|policy)"
    r"|(?:tool|permission|approval|policy|command).{0,80}(?:denied|blocked|disallowed|rejected|not allowed)"
    r"|(?:requires?|needs?) (?:(?:your|user|explicit) )?(?:permission|approval)|permissions\.allow|soft.denied",
    re.I,
)


def _settings(permission_mode: str, *, copies: Path | None = None) -> dict:
    # A terminal sandbox may be unavailable on Windows. Enforce restrictions
    # in agy's native tool permissions independently of terminal isolation.
    denied = []
    permissions = {"deny": denied}
    if permission_mode != "full_access":
        denied.extend(["command(*)", "mcp(*)", "read_url(*)", "execute_url(*)"])
        if permission_mode == "workspace_read":
            denied.append("write_file(*)")
        if copies is not None:
            # Only the fresh receipt copies. The sibling skills/ tree can link
            # back to the user's installation. Never add either as a workspace.
            if not copies.is_dir() or copies.resolve(strict=True) != copies:
                raise ValueError("Antigravity 必需 Skill 的阅读副本目录无效。")
            permissions["allow"] = [f"read_file({copies})"]
    return {
        "permissions": permissions,
        "toolPermission": "request-review",
        "agentMode": "accept-edits" if permission_mode == "workspace_write" else "",
    }


def _usage(raw) -> dict | None:
    if not isinstance(raw, dict):
        return None
    values = {
        "input_tokens": count(raw.get("input_tokens")),
        "cached_input_tokens": count(raw.get("cache_read_tokens")),
        "output_tokens": count(raw.get("output_tokens")),
        "reasoning_tokens": count(raw.get("thinking_tokens")),
    }
    return values if any(value is not None for value in values.values()) else None


def _notify(callback, *args):
    if callback:
        try:
            callback(*args)
        except Exception:
            pass


def run_agy_direct(
    *,
    agy_command: list[str] | str,
    model: str,
    effort: str,
    prompt: str,
    permission_mode: str,
    workspace_dir: str | None,
    timeout_seconds: int,
    cancel_event: threading.Event,
    closing_check,
    node_name: str,
    quarantine_dir: Path | None = None,
    runtime_root: Path | None = None,
    cpu_only: bool = False,
    skill_dirs: list[Path] | None = None,
    required_skills: list[str] | None = None,
    skill_check=None,
    on_action=None,
    on_step=None,
    on_usage=None,
    on_side_effect=None,
) -> dict:
    """Use Antigravity's shared OS login without copying credentials or resuming a conversation."""
    if permission_mode not in ("workspace_read", "workspace_write", "full_access"):
        raise ValueError("Antigravity 仅支持工作区只读、工作区修改或完全访问。")
    if permission_mode == "workspace_write" and not workspace_dir:
        raise ValueError("使用工作区修改模式必须提供有效的 workspace_dir。")
    if workspace_dir and not Path(workspace_dir).is_dir():
        raise ValueError("工作目录不存在。")
    if cancel_event.is_set() or closing_check():
        return {"cancelled": True}
    cmd = [str(agy_command)] if isinstance(agy_command, (str, Path)) else list(agy_command or [])
    if not cmd or not cmd[0] or (os.name == "nt" and Path(cmd[0]).suffix.lower() != ".exe"):
        raise ValueError("未找到有效的 Antigravity CLI（agy）可执行文件。")
    if runtime_root is not None:
        runtime_root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="agy-", dir=runtime_root, ignore_cleanup_errors=True) as temp:
        root = Path(temp).resolve()
        cwd = Path(workspace_dir).resolve() if workspace_dir else root / "empty_workspace"
        if not workspace_dir:
            cwd.mkdir()
        if permission_mode != "full_access":
            # Project hooks and MCP servers can launch programs before tool rules apply.
            for parent in (cwd, *cwd.parents):
                for name in ("hooks.json", "mcp_config.json"):
                    if (parent / ".agents" / name).is_file():
                        raise ValueError(f"Antigravity 受限任务无法隔离项目的 .agents/{name}，已停止启动。")
                if (parent / ".git").exists():
                    break
        home = root / "gemini"
        settings = home / "antigravity-cli" / "settings.json"
        settings.parent.mkdir(parents=True)
        cmd.extend([f"--gemini_dir={home}", "--settings", str(settings),
                    "--input-format", "stream-json", "--output-format", "stream-json"])
        if model and model != "app-default":
            cmd.extend(["--model", model])
        if effort:
            cmd.extend(["--effort", effort])
        if permission_mode == "full_access":
            cmd.append("--dangerously-skip-permissions")
        elif permission_mode == "workspace_write":
            cmd.extend(["--mode", "accept-edits"])

        skills = home / "config" / "skills"
        try:
            staged, prompt = prepare_worker_skills(prompt, skill_dirs, required_skills, skills, skill_check)
            copies = skills.parent / "required_reading" if skill_check and skill_check.required else None
            settings.write_text(json.dumps(_settings(permission_mode, copies=copies)), encoding="utf-8")
            label = model if model and model != "app-default" else "默认模型"
            _notify(on_action, f"启动 Antigravity · {node_name} ({label})")
            _notify(on_step, "model_call", "启动 Antigravity CLI",
                    f"{node_name} · {label} · 独立会话" + (f" · Skill：{', '.join(staged)}" if staged else ""))
            if cancel_event.is_set() or closing_check():
                return {"cancelled": True}
            env = build_cli_env(cpu_only=cpu_only)
            env.update(NO_COLOR="1", PYTHONUTF8="1")
            try:
                proc = subprocess.Popen(
                    cmd, cwd=str(cwd), env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                    creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
                    start_new_session=os.name != "nt",
                )
            except OSError as exc:
                raise RuntimeError(f"无法启动 Antigravity CLI：{exc}") from None
            return _monitor(
                proc, prompt, permission_mode, timeout_seconds, cancel_event, closing_check,
                quarantine_dir, on_action, on_step, on_usage, on_side_effect, skill_check,
            )
        finally:
            unlink_staged_skills(skills)


def _monitor(proc, prompt, permission_mode, timeout_seconds, cancel_event, closing_check,
             quarantine_dir, on_action, on_step, on_usage, on_side_effect, skill_check):
    deadline = time.monotonic() + timeout_seconds
    result = {}
    session_id = None
    stderr = bytearray()
    events = bytearray()
    error = ""
    rejected = threading.Event()

    def handle(obj):
        nonlocal session_id, error
        event = obj.get("event")
        data = obj.get(event)
        if not isinstance(data, dict):
            return
        summary = {"event": event}
        if event == "init":
            session_id = obj.get("conversation_id")
            if permission_mode != "full_access" and data.get("permission_mode") == "always-proceed":
                error = "Antigravity 未启用所需的权限限制。"
                rejected.set()
            _notify(on_action, "Antigravity 已连接")
        elif event == "step_update":
            kind, state = data.get("step_type"), data.get("state")
            summary.update(step_type=kind, state=state)
            if kind == "tool":
                info = data.get("tool_info") or {}
                name = str(data.get("tool_name") or info.get("name") or "tool")[:120]
                summary["tool_name"] = name
                if name not in ("read_file", "view_file", "list_dir", "grep_search", "find_by_name", "view_file_outline"):
                    _notify(on_side_effect)
                if _DENIED.search(str(info.get("error") or "")):
                    error = f"Antigravity 工具权限被拒绝（{name}）。"
                if state == "DONE":
                    read = (skill_check and name in ("read_file", "view_file") and not info.get("error")
                            and skill_check.observe_read(info.get("output")))
                    title = "CLI 读取必需 Skill" if read else f"Antigravity 工具：{name}"
                    _notify(on_step, "tool_call", title, "失败" if info.get("error") else "完成")
                else:
                    _notify(on_action, f"Antigravity 调用工具：{name}")
            elif kind == "agent_response" and state == "DONE":
                _notify(on_action, "Antigravity 正在汇总结果")
        elif event == "result":
            if result or (session_id and data.get("conversation_id") not in (None, session_id)):
                error = "Antigravity 返回了重复或不属于本任务的结果。"
            result.update(data)
            summary.update(status=data.get("status"), usage=_usage(data.get("usage")))
            if summary["usage"]:
                _notify(on_usage, summary["usage"])
        else:
            return
        # Keep only event metadata. Tool arguments, output and auth diagnostics may contain private data.
        if quarantine_dir is not None:
            line = json.dumps(summary).encode() + b"\n"
            if len(line) <= MAX_EVENT_LOG_BYTES - len(events):
                events.extend(line)

    def read_output():
        nonlocal error
        try:
            with proc.stdout as stream:
                while line := stream.readline(MAX_EVENT_LINE_BYTES + 1):
                    if len(line) > MAX_EVENT_LINE_BYTES:
                        error = "Antigravity 返回的事件超过大小限制。"
                        rejected.set()
                        return
                    obj = json.loads(line)
                    if isinstance(obj, dict):
                        handle(obj)
        except (OSError, ValueError, OverflowError, TypeError, AttributeError, RecursionError):
            error = "Antigravity 返回了无效的流式事件。"
            rejected.set()

    def read_errors():
        try:
            with proc.stderr as stream:
                while chunk := stream.read(4096):
                    remaining = MAX_STDERR_BYTES + 1 - len(stderr)
                    if remaining > 0:
                        stderr.extend(chunk[:remaining])
        except OSError:
            pass

    def write_input():
        try:
            with proc.stdin as stream:
                message = {"event": "user", "message": {"content": prompt}}
                stream.write((json.dumps(message, ensure_ascii=False) + "\n").encode("utf-8"))
        except (OSError, ValueError):
            pass

    workers = []
    cancelled = timed_out = False
    try:
        for target in (read_output, read_errors, write_input):
            worker = threading.Thread(target=target, daemon=True)
            worker.start()
            workers.append(worker)
        while proc.poll() is None and not rejected.is_set():
            if cancel_event.is_set() or closing_check():
                cancelled = True
                break
            if time.monotonic() >= deadline:
                timed_out = True
                break
            cancel_event.wait(0.1)
    finally:
        if proc.poll() is None:
            _kill_process_tree(proc)
        for worker in workers:
            worker.join(timeout=2)

    if cancelled or cancel_event.is_set() or closing_check():
        return {"cancelled": True}
    log_path = None
    if quarantine_dir is not None and events:
        try:
            log_path = write_quarantine_file(quarantine_dir, "agy_events.jsonl", events)
        except OSError:
            pass
    diagnostics = stderr.decode("utf-8", errors="replace").strip()
    status = result.get("status")
    text = result.get("response")
    raw_error = str(result.get("error") or "")
    http_status = _detect_http_status(raw_error, diagnostics)
    if timed_out:
        error = f"Antigravity 执行超时（超过 {timeout_seconds} 秒），已终止子进程。"
    elif any(worker.is_alive() for worker in workers):
        error = "Antigravity 输出管道未关闭。"
    elif len(stderr) > MAX_STDERR_BYTES:
        error = "Antigravity 标准错误输出超过大小限制。"
    elif _DENIED.search(diagnostics):
        error = "Antigravity 工具权限被拒绝，任务未完整执行。"
    elif not error:
        if status in ("CANCELED", "INTERRUPTED"):
            return {"cancelled": True}
        if proc.returncode or status != "SUCCESS" or raw_error:
            reason = f"{raw_error}\n{diagnostics}"
            if re.search(r"authentication required|not authenticated|sign in|login required", reason, re.I):
                error = "Antigravity 未登录或登录已过期，请先用官方客户端登录。"
            elif re.search(r"invalid model selection|unknown model|unrecognized model", reason, re.I):
                error = "Antigravity 未识别所选模型或思考强度，请检查 agy models 列出的模型。"
            elif re.search(r"unknown flag|flag provided but not defined|unrecognized option", reason, re.I):
                error = "本机 Antigravity CLI 不支持所需的运行参数，请检查 agy 版本。"
            elif not result and not proc.returncode:
                error = "Antigravity 没有返回完成事件。"
            else:
                detail = f"HTTP {http_status}" if http_status else f"{status or 'ERROR'}，退出码 {proc.returncode}"
                error = f"Antigravity 执行失败（{detail}）。"
        elif not isinstance(text, str) or not text.strip():
            error = "Antigravity 没有返回最终回答。"
    return {
        "failed": bool(error), "error_message": error, "text": "" if error else text.strip(),
        "usage": _usage(result.get("usage")), "session_id": result.get("conversation_id") or session_id,
        "http_status": http_status if error else 200, "cli_events_path": log_path, "cli_stderr_path": None,
    }
