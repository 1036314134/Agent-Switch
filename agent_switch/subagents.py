"""Local Subagent pool, concurrency scheduler, protocol runners, and live event stream."""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import http.client
import json
import os
from pathlib import Path
import queue
import re
import signal
import sqlite3
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

from .aggregation import MODEL_ID, model_list
from .codex_cli_runner import run_codex_cli_direct
from .network import validate_url
from .proxy import NoRedirect, _normalize_anyrouter_tool_limits, validate_upstream
from .subagent_isolation import (
    DEFAULT_VERIFY_TIMEOUT_SECONDS,
    FORMAT_REPAIR_PROMPT,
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
from .telemetry import count, utc_now


API_MODES = ("codex_cli", "responses", "chat", "gemini")
PERMISSION_MODES = ("workspace_write", "full_access")
PERMISSION_RANK = {"none": 0, "read_only": 1, "workspace_write": 2, "full_access": 3}
PERMISSION_LABELS = {
    "none": "纯文本推理",
    "read_only": "只读工作区",
    "workspace_write": "工作区修改",
    "full_access": "完全访问 (Full Access)",
}
ACTIVE_STATUSES = ("pending", "queued", "running", "waiting", "cancelling")
TERMINAL_STATUSES = ("completed", "failed", "cancelled")
SIDE_EFFECT_TOOLS = frozenset({"write_file", "edit_file", "delete_file", "run_command"})
MAX_SSE_SUBSCRIBERS = 32
IGNORED_DIRS = frozenset({
    ".git", ".hg", ".svn", ".venv", "venv", "node_modules", "__pycache__",
    ".pytest_cache", ".mypy_cache", "dist", "build", ".runtime", ".test-tmp",
    ".task-tmp", ".scratch",
})
RETRYABLE_HTTP_CODES = frozenset({408, 409, 429, 500, 502, 503, 504})
MAX_TOOL_OUTPUT = 24 * 1024
MAX_READ_FILE_BYTES = 16 * 1024 * 1024
MAX_WRITE_BYTES = 2 * 1024 * 1024
MAX_RESULT_TEXT = 128 * 1024
MAX_PROMPT_TEXT = 128 * 1024
MAX_TURNS_LIMIT = 30
DEFAULT_MAX_TURNS = 10
DEFAULT_TIMEOUT_SECONDS = 180
DEFAULT_TURN_RETRY_DELAYS = (2.0, 5.0)
DEFAULT_SUBAGENT_SETTINGS = {
    "retention_max_runs": 100,
    "retention_days": 7,
    "notify_on_complete": True,
    "default_permission_mode": "workspace_write",
    "output_isolation": True,
}

_FILE_LOCKS_GUARD = threading.Lock()
_FILE_LOCKS: dict[str, list] = {}


@contextmanager
def _acquire_file_lock(path: Path):
    """Reference-counted per-path file lock so entries are reclaimed when idle."""
    key = str(path.resolve()).lower()
    with _FILE_LOCKS_GUARD:
        entry = _FILE_LOCKS.get(key)
        if entry is None:
            entry = [threading.Lock(), 0]
            _FILE_LOCKS[key] = entry
        entry[1] += 1
        lock = entry[0]
    lock.acquire()
    try:
        yield
    finally:
        lock.release()
        with _FILE_LOCKS_GUARD:
            cur = _FILE_LOCKS.get(key)
            if cur is not None:
                cur[1] -= 1
                if cur[1] <= 0:
                    _FILE_LOCKS.pop(key, None)


class UpstreamCallError(RuntimeError):
    def __init__(self, message: str, *, http_status: int | None = None, retryable: bool = False):
        super().__init__(message)
        self.http_status = http_status
        self.retryable = retryable


class RunCancelled(RuntimeError):
    pass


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


def _default_api_mode(provider: dict) -> str:
    if provider.get("protocol") == "gemini":
        return "gemini"
    if provider.get("client") == "codex":
        return "codex_cli"
    return "chat"


def _default_concurrency(api_mode: str) -> int:
    return 1 if api_mode == "codex_cli" else 2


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
            raise ValueError("最高允许权限必须是 workspace_write 或 full_access。")
        return mode
    if "allow_tools" in data:
        if not isinstance(data["allow_tools"], bool):
            raise ValueError("工具权限设置必须是布尔值。")
        return _resolve_node_max_permission(data)
    return current


def _node_enabled(data: dict, default: bool, mode: str) -> bool:
    enabled = data.get("enabled", default)
    if not isinstance(enabled, bool):
        raise ValueError("启用开关必须是布尔值。")
    if mode not in PERMISSION_MODES:
        if data.get("enabled") is True:
            raise ValueError("此节点使用旧权限，请先选择 workspace_write 或 full_access 再启用。")
        return False
    return enabled


def _tool_definitions(permission_mode: str = "read_only") -> list[dict]:
    rank = PERMISSION_RANK.get(permission_mode, 0)
    if rank < 1:
        return []
    tools = [
        {
            "name": "list_dir",
            "description": "List files and subdirectories inside the workspace directory.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "Relative path inside the workspace (or absolute path in full_access). Defaults to '.'.",
                    }
                },
                "required": [],
            },
        },
        {
            "name": "read_file",
            "description": "Read a UTF-8 text file with 1-based line numbers.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Path to the file."},
                    "start_line": {"type": "integer", "description": "First 1-based line number (default 1)."},
                    "end_line": {"type": "integer", "description": "Last 1-based line number inclusive (default 200)."},
                },
                "required": ["path"],
            },
        },
        {
            "name": "search_text",
            "description": "Search for a text or regex pattern across text files.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Text or regular expression to search for."},
                    "path": {"type": "string", "description": "Subdirectory or file to search (default '.')."},
                    "max_results": {"type": "integer", "description": "Maximum matching lines to return (1-50, default 30)."},
                },
                "required": ["query"],
            },
        },
    ]
    if rank >= 2:
        tools.extend([
            {
                "name": "write_file",
                "description": "Create or overwrite (or append to) a UTF-8 text file. Parent directories are created automatically.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string", "description": "Path to the file to write."},
                        "content": {"type": "string", "description": "Full text content to write or append."},
                        "append": {"type": "boolean", "description": "If true, append to existing file instead of overwriting (default false)."},
                    },
                    "required": ["path", "content"],
                },
            },
            {
                "name": "edit_file",
                "description": "Replace an exact substring inside an existing UTF-8 text file.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string", "description": "Path to the file to edit."},
                        "target": {"type": "string", "description": "Exact existing text to find."},
                        "replacement": {"type": "string", "description": "Replacement text."},
                        "replace_all": {"type": "boolean", "description": "Replace all occurrences if true (default false, requires unique match)."},
                    },
                    "required": ["path", "target", "replacement"],
                },
            },
            {
                "name": "delete_file",
                "description": "Delete a single file inside the workspace (directories are not deleted by this tool).",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string", "description": "Path to the file to delete."},
                    },
                    "required": ["path"],
                },
            },
        ])
    if rank >= 3:
        tools.append({
            "name": "run_command",
            "description": "Execute a shell command directly without interactive approval (PowerShell on Windows, /bin/sh on POSIX).",
            "parameters": {
                "type": "object",
                "properties": {
                    "command": {"type": "string", "description": "Exact command string to run."},
                    "cwd": {"type": "string", "description": "Working directory (defaults to workspace_dir)."},
                    "timeout_seconds": {"type": "integer", "description": "Command timeout in seconds (5-300, default 60)."},
                },
                "required": ["command"],
            },
        })
    return tools


def _resolve_workspace_path(workspace: Path | None, raw_path: str | None, *, allow_outside: bool = False) -> Path:
    if workspace is None:
        if not allow_outside:
            raise ValueError("未指定工作目录。")
        root = Path.home().resolve()
    else:
        root = workspace.resolve()
    rel = "." if not raw_path or not str(raw_path).strip() else str(raw_path).strip()
    candidate = Path(rel).expanduser()
    target = (candidate if candidate.is_absolute() else root / candidate).resolve()
    if not allow_outside:
        try:
            if not target.is_relative_to(root):
                raise ValueError("路径超出工作区范围。")
        except AttributeError:  # pragma: no cover
            if str(root) not in str(target):
                raise ValueError("路径超出工作区范围。")
    return target


def _atomic_write_text(target: Path, text: str):
    data = text.encode("utf-8")
    if len(data) > MAX_WRITE_BYTES:
        raise ValueError("写入文件大小超过 2 MiB 上限。")
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.parent / f".{target.name}.{uuid.uuid4().hex[:8]}.tmp"
    try:
        tmp.write_bytes(data)
        os.replace(tmp, target)
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _kill_process_tree(proc: subprocess.Popen):
    """Terminate the spawned shell and its descendant processes cleanly."""
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except Exception:
            pass
    else:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass
    try:
        proc.kill()
    except OSError:
        pass
    try:
        proc.wait(timeout=3)
    except (subprocess.TimeoutExpired, OSError):
        pass


def _run_shell_command(command: str, cwd: Path, timeout_seconds: int,
                       cancel_event: threading.Event | None = None) -> tuple[int, str, bool]:
    cmd = (["powershell", "-NoProfile", "-NonInteractive", "-Command", command]
           if os.name == "nt" else ["/bin/sh", "-c", command])
    kwargs: dict = {
        "cwd": str(cwd),
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.STDOUT,
    }
    if os.name == "nt":
        kwargs["creationflags"] = (
            getattr(subprocess, "CREATE_NO_WINDOW", 0)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        )
    else:
        kwargs["start_new_session"] = True
    proc = subprocess.Popen(cmd, **kwargs)
    chunks: list[bytes] = []
    collected = 0
    cap = MAX_TOOL_OUTPUT * 2

    def reader():
        nonlocal collected
        assert proc.stdout is not None
        try:
            while True:
                buf = proc.stdout.read(4096)
                if not buf:
                    break
                if collected < cap:
                    take = buf[: cap - collected]
                    chunks.append(take)
                    collected += len(take)
        except (OSError, ValueError):
            pass
        finally:
            try:
                proc.stdout.close()
            except OSError:
                pass

    t = threading.Thread(target=reader, daemon=True)
    t.start()
    deadline = time.monotonic() + timeout_seconds
    timed_out = False
    try:
        while proc.poll() is None:
            if cancel_event and cancel_event.is_set():
                _kill_process_tree(proc)
                raise RunCancelled()
            if time.monotonic() >= deadline:
                timed_out = True
                _kill_process_tree(proc)
                break
            time.sleep(0.1)
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            _kill_process_tree(proc)
    finally:
        if proc.stdout is not None:
            try:
                proc.stdout.close()
            except OSError:
                pass
        t.join(timeout=2.0)
    rc = proc.returncode if proc.returncode is not None else -1
    raw = b"".join(chunks)
    text = raw.decode("utf-8", errors="replace")
    if len(text) > MAX_TOOL_OUTPUT:
        text = text[:MAX_TOOL_OUTPUT] + "\n... (output truncated)"
    return rc, text, timed_out


def execute_tool(workspace: Path | None, name: str, arguments: dict, *,
                 permission_mode: str = "read_only",
                 cancel_event: threading.Event | None = None) -> tuple[str, str]:
    """Execute one bounded approval-free tool according to permission_mode."""
    args = arguments if isinstance(arguments, dict) else {}
    rank = PERMISSION_RANK.get(permission_mode, 0)
    allow_outside = permission_mode == "full_access"
    if rank < 1:
        raise ValueError("当前任务未授予任何本地工具权限。")

    if name == "list_dir":
        rel = str(args.get("path") or ".").strip() or "."
        target = _resolve_workspace_path(workspace, rel, allow_outside=allow_outside)
        if not target.exists():
            return f"列目录 {rel}", f"Error: directory not found: {rel}"
        if not target.is_dir():
            return f"列目录 {rel}", f"Error: not a directory: {rel}"
        entries = []
        for entry in sorted(target.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower())):
            if entry.name in IGNORED_DIRS:
                continue
            if entry.is_dir():
                entries.append(entry.name + "/")
            else:
                try:
                    size = entry.stat().st_size
                except OSError:
                    size = 0
                entries.append(f"{entry.name} ({size} B)")
            if len(entries) >= 200:
                entries.append("... (truncated at 200 entries)")
                break
        return f"浏览目录 {rel}", "\n".join(entries) if entries else "(empty directory)"

    if name == "read_file":
        rel = str(args.get("path") or "").strip()
        if not rel:
            return "读取文件", "Error: 'path' is required."
        target = _resolve_workspace_path(workspace, rel, allow_outside=allow_outside)
        if not target.exists() or not target.is_file():
            return f"读取 {rel}", f"Error: file not found: {rel}"
        try:
            start = max(1, int(args.get("start_line") or 1))
            end = max(start, int(args.get("end_line") or (start + 199)))
        except (TypeError, ValueError):
            start, end = 1, 200
        end = min(end, start + 399)
        snippet: list[str] = []
        total = 0
        bytes_read = 0
        truncated_read = False
        try:
            with target.open("rb") as fh:
                head = fh.read(4096)
                if b"\x00" in head:
                    return f"读取 {rel}", "Error: binary file cannot be read as text."
                fh.seek(0)
                for lineno, raw_line in enumerate(fh, 1):
                    if cancel_event and cancel_event.is_set():
                        raise RunCancelled()
                    bytes_read += len(raw_line)
                    total = lineno
                    if start <= lineno <= end:
                        snippet.append(f"{lineno}: {raw_line.decode('utf-8', errors='replace').rstrip(chr(13) + chr(10))}")
                    if bytes_read >= MAX_READ_FILE_BYTES and lineno >= end:
                        truncated_read = True
                        break
                    if bytes_read >= MAX_READ_FILE_BYTES and lineno < start:
                        return f"读取 {rel}", "Error: file exceeds 16 MiB streaming read limit before requested start_line."
        except OSError as exc:
            return f"读取 {rel}", f"Error reading file: {exc}"
        text = "\n".join(snippet)
        if len(text) > MAX_TOOL_OUTPUT:
            text = text[:MAX_TOOL_OUTPUT] + "\n... (output truncated)"
        total_label = f"{total}+" if truncated_read else str(total)
        actual_end = min(end, total) if snippet else end
        header = f"File: {rel} (lines {start}-{actual_end} of {total_label})\n"
        return f"读取 {rel} (L{start}-{actual_end})", header + text

    if name == "search_text":
        query = str(args.get("query") or "").strip()
        if not query:
            return "搜索代码", "Error: 'query' is required."
        if len(query) > 256:
            return "搜索代码", "Error: search query exceeds 256-character limit."
        rel = str(args.get("path") or ".").strip() or "."
        target = _resolve_workspace_path(workspace, rel, allow_outside=allow_outside)
        if not target.exists():
            return f"搜索 {query}", f"Error: path not found: {rel}"
        try:
            limit = max(1, min(50, int(args.get("max_results") or 30)))
        except (TypeError, ValueError):
            limit = 30
        try:
            pattern = re.compile(query, re.IGNORECASE)
        except re.error:
            pattern = re.compile(re.escape(query), re.IGNORECASE)
        root = workspace.resolve() if workspace else target.resolve()
        matches = []
        scanned = 0
        search_deadline = time.monotonic() + 15.0
        timed_out = False
        files = [target] if target.is_file() else []
        if target.is_dir():
            for current_root, dirs, filenames in os.walk(target, followlinks=False):
                if cancel_event and cancel_event.is_set():
                    raise RunCancelled()
                kept_dirs = []
                for d in sorted(dirs):
                    if d in IGNORED_DIRS:
                        continue
                    dpath = Path(current_root) / d
                    if not allow_outside:
                        try:
                            if dpath.is_symlink() and not dpath.resolve().is_relative_to(root):
                                continue
                        except OSError:
                            continue
                    kept_dirs.append(d)
                dirs[:] = kept_dirs
                for fname in sorted(filenames):
                    files.append(Path(current_root) / fname)
                    if len(files) >= 1500:
                        break
                if len(files) >= 1500:
                    break
        for fpath in files:
            if cancel_event and cancel_event.is_set():
                raise RunCancelled()
            if time.monotonic() >= search_deadline:
                timed_out = True
                break
            try:
                resolved_f = fpath.resolve(strict=True)
                if not allow_outside and not resolved_f.is_relative_to(root):
                    continue
                scanned += 1
                if resolved_f.stat().st_size > 512 * 1024:
                    continue
                data = resolved_f.read_bytes()
            except (OSError, RuntimeError):
                continue
            if b"\x00" in data[:2048]:
                continue
            try:
                rel_name = resolved_f.relative_to(root).as_posix()
            except ValueError:
                rel_name = str(resolved_f)
            for lineno, line in enumerate(data.decode("utf-8", errors="replace").splitlines(), 1):
                if time.monotonic() >= search_deadline:
                    timed_out = True
                    break
                if pattern.search(line):
                    matches.append(f"{rel_name}:{lineno}: {line.strip()[:220]}")
                    if len(matches) >= limit:
                        break
            if len(matches) >= limit or timed_out:
                break
        if matches:
            output = "\n".join(matches)
            if timed_out:
                output += "\n... (search stopped at 15s time limit)"
        elif timed_out:
            output = f"Search timed out after 15s (scanned {scanned} files); use a simpler pattern or narrower path."
        else:
            output = f"No matches found for '{query}' (scanned {scanned} files)."
        if len(output) > MAX_TOOL_OUTPUT:
            output = output[:MAX_TOOL_OUTPUT] + "\n... (output truncated)"
        return f"搜索 “{_clip(query, 30)}”", output

    if name == "write_file":
        if rank < 2:
            raise ValueError("当前权限不允许写入文件（需要 workspace_write 或 full_access）。")
        rel = str(args.get("path") or "").strip()
        if not rel:
            return "写入文件", "Error: 'path' is required."
        if not isinstance(args.get("content"), str):
            return f"写入 {rel}", "Error: 'content' must be a string."
        target = _resolve_workspace_path(workspace, rel, allow_outside=allow_outside)
        append_mode = bool(args.get("append", False))
        content = args["content"]
        with _acquire_file_lock(target):
            if append_mode and target.exists():
                existing = target.read_text(encoding="utf-8", errors="replace")
                _atomic_write_text(target, existing + content)
            else:
                _atomic_write_text(target, content)
        byte_len = len(content.encode("utf-8"))
        action = f"追加写入 {rel}" if append_mode else f"写入 {rel}"
        return action, f"OK: {'appended' if append_mode else 'wrote'} {byte_len} bytes to {rel}."

    if name == "edit_file":
        if rank < 2:
            raise ValueError("当前权限不允许编辑文件（需要 workspace_write 或 full_access）。")
        rel = str(args.get("path") or "").strip()
        if not rel:
            return "编辑文件", "Error: 'path' is required."
        target_str = args.get("target")
        replacement = args.get("replacement")
        if not isinstance(target_str, str) or not target_str:
            return f"编辑 {rel}", "Error: non-empty 'target' string is required."
        if not isinstance(replacement, str):
            return f"编辑 {rel}", "Error: 'replacement' must be a string."
        replace_all = bool(args.get("replace_all", False))
        target = _resolve_workspace_path(workspace, rel, allow_outside=allow_outside)
        if not target.exists() or not target.is_file():
            return f"编辑 {rel}", f"Error: file not found: {rel}"
        with _acquire_file_lock(target):
            raw = target.read_bytes()
            if b"\x00" in raw[:4096]:
                return f"编辑 {rel}", "Error: binary file cannot be edited as text."
            original = raw.decode("utf-8", errors="replace")
            matches = original.count(target_str)
            if matches == 0:
                return f"编辑 {rel}", "Error: target text not found in file."
            if matches > 1 and not replace_all:
                return f"编辑 {rel}", f"Error: target matched {matches} places; provide more context or set replace_all=true."
            updated = original.replace(target_str, replacement) if replace_all else original.replace(target_str, replacement, 1)
            _atomic_write_text(target, updated)
        replaced_count = matches if replace_all else 1
        return f"编辑 {rel}", f"OK: replaced {replaced_count} occurrence(s) in {rel}."

    if name == "delete_file":
        if rank < 2:
            raise ValueError("当前权限不允许删除文件（需要 workspace_write 或 full_access）。")
        rel = str(args.get("path") or "").strip()
        if not rel:
            return "删除文件", "Error: 'path' is required."
        target = _resolve_workspace_path(workspace, rel, allow_outside=allow_outside)
        if workspace is not None and target == workspace.resolve():
            raise ValueError("不能删除工作区根目录。")
        if not target.exists():
            return f"删除 {rel}", f"Error: file not found: {rel}"
        if target.is_dir():
            return f"删除 {rel}", f"Error: '{rel}' is a directory; delete_file only removes files."
        with _acquire_file_lock(target):
            target.unlink()
        return f"删除 {rel}", f"OK: deleted {rel}."

    if name == "run_command":
        if rank < 3:
            raise ValueError("当前权限不允许执行命令（需要 full_access）。")
        command = str(args.get("command") or "").strip()
        if not command:
            return "执行命令", "Error: 'command' is required."
        raw_cwd = args.get("cwd")
        cwd = _resolve_workspace_path(workspace, str(raw_cwd) if raw_cwd else ".", allow_outside=True)
        if not cwd.exists() or not cwd.is_dir():
            return f"执行命令 {_clip(command, 36)}", f"Error: working directory not found: {cwd}"
        try:
            timeout_s = max(5, min(300, int(args.get("timeout_seconds") or 60)))
        except (TypeError, ValueError):
            timeout_s = 60
        try:
            rc, output, timed_out = _run_shell_command(command, cwd, timeout_s, cancel_event=cancel_event)
        except OSError as exc:
            return f"执行命令 {_clip(command, 36)}", f"Error starting command: {exc}"
        prefix = f"Command timed out after {timeout_s}s (exit code {rc})." if timed_out else f"Exit code: {rc}"
        return f"执行命令 {_clip(command, 36)}", f"{prefix}\n{output}".strip()

    return f"调用工具 {name}", f"Error: unknown tool '{name}'."


def execute_readonly_tool(workspace: Path, name: str, arguments: dict) -> tuple[str, str]:
    """Backwards-compatible read-only tool entrypoint."""
    return execute_tool(workspace, name, arguments, permission_mode="read_only")


def _parse_json_or_sse(response) -> tuple[str, bytes]:
    content_type = response.headers.get("Content-Type", "application/json")
    media_type = content_type.partition(";")[0].strip().lower()
    raw = response.read(4 * 1024 * 1024)
    return media_type, raw


def _iter_sse_json(raw: bytes):
    event_lines = []
    for line in raw.splitlines():
        if not line.strip():
            if event_lines:
                payload = b"\n".join(event_lines).strip()
                event_lines.clear()
                if payload and payload != b"[DONE]":
                    try:
                        obj = json.loads(payload)
                        if isinstance(obj, dict):
                            yield obj
                    except (ValueError, UnicodeDecodeError):
                        pass
            continue
        if line.startswith(b"data:"):
            event_lines.append(line[5:].lstrip(b" "))
    if event_lines:
        payload = b"\n".join(event_lines).strip()
        if payload and payload != b"[DONE]":
            try:
                obj = json.loads(payload)
                if isinstance(obj, dict):
                    yield obj
            except (ValueError, UnicodeDecodeError):
                pass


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
            media_type, raw = _parse_json_or_sse(response)
        except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException) as exc:
            raise UpstreamCallError(f"上游读取超时或连接中断: {type(exc).__name__}", http_status=None, retryable=True) from None
        if code >= 400:
            msg = _extract_error_message(raw, f"上游返回 HTTP {code}")
            raise UpstreamCallError(f"HTTP {code}: {msg}", http_status=code, retryable=code in RETRYABLE_HTTP_CODES)
        return code, media_type, raw


def _call_openai_responses(opener, base_url: str, api_key: str, model: str, system_prompt: str,
                           input_items: list[dict], tools: list[dict], effort: str, timeout: int) -> dict:
    base = base_url.rstrip("/")
    target = base + ("/responses" if base.endswith("/v1") else "/v1/responses")
    payload = {
        "model": model,
        "input": input_items,
        "stream": True,
    }
    if system_prompt:
        payload["instructions"] = system_prompt
    if effort:
        payload["reasoning"] = {"effort": effort}
    if tools:
        payload["tools"] = [
            {"type": "function", "name": t["name"], "description": t["description"], "parameters": t["parameters"]}
            for t in tools
        ]
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "Accept": "text/event-stream, application/json",
        "Accept-Encoding": "identity",
        "Authorization": "Bearer " + api_key,
        "User-Agent": "AgentSwitch-Subagent/0.1",
    }
    req = urllib.request.Request(target, data=body, headers=headers, method="POST")
    code, media_type, raw = _open_upstream(opener, req, timeout)

    text_parts = []
    tool_calls = []
    seen_call_ids = set()
    reasoning_items = []
    seen_reasoning_ids = set()
    response_model = None
    response_id = None
    usage = {}

    def consume_output_items(items):
        if not isinstance(items, list):
            return
        for item in items:
            if not isinstance(item, dict):
                continue
            itype = item.get("type")
            if itype == "reasoning":
                rid = str(item.get("id") or "")
                if rid and rid in seen_reasoning_ids:
                    continue
                if rid:
                    seen_reasoning_ids.add(rid)
                reasoning_items.append(item)
            elif itype == "function_call":
                cid = str(item.get("call_id") or item.get("id") or uuid.uuid4().hex)
                if cid in seen_call_ids:
                    continue
                seen_call_ids.add(cid)
                raw_args = item.get("arguments", "{}")
                try:
                    parsed_args = json.loads(raw_args) if isinstance(raw_args, str) else (raw_args or {})
                except ValueError:
                    parsed_args = {}
                tool_calls.append({"id": cid, "name": str(item.get("name") or ""), "arguments": parsed_args,
                                   "raw_arguments": raw_args if isinstance(raw_args, str) else json.dumps(parsed_args, ensure_ascii=False)})
            elif itype == "message":
                for part in item.get("content") or []:
                    if isinstance(part, dict) and part.get("type") in ("output_text", "text") and isinstance(part.get("text"), str):
                        text_parts.append(part["text"])

    if media_type == "text/event-stream" or raw.lstrip().startswith((b"event:", b"data:")):
        delta_parts = []
        for evt in _iter_sse_json(raw):
            etype = evt.get("type")
            if etype == "response.output_text.delta" and isinstance(evt.get("delta"), str):
                delta_parts.append(evt["delta"])
            elif etype == "response.output_item.done" and isinstance(evt.get("item"), dict):
                item = evt["item"]
                if item.get("type") in ("function_call", "reasoning"):
                    consume_output_items([item])
            elif etype in ("response.completed", "response.incomplete") and isinstance(evt.get("response"), dict):
                resp = evt["response"]
                response_model = resp.get("model") or response_model
                response_id = resp.get("id") or response_id
                if isinstance(resp.get("usage"), dict):
                    usage = resp["usage"]
                consume_output_items(resp.get("output"))
            elif etype in ("response.failed", "error"):
                err = evt.get("error") or (evt.get("response") or {}).get("error") or {}
                msg = err.get("message") if isinstance(err, dict) else str(err)
                raise UpstreamCallError(_clip(msg or "Responses 流返回失败", 240), http_status=code, retryable=True)
        if not text_parts and delta_parts:
            text_parts = delta_parts
    else:
        try:
            obj = json.loads(raw)
        except (ValueError, UnicodeDecodeError):
            raise UpstreamCallError("上游未返回有效的 Responses JSON。", http_status=code, retryable=False) from None
        if not isinstance(obj, dict):
            raise UpstreamCallError("上游响应结构无效。", http_status=code, retryable=False)
        response_model = obj.get("model")
        response_id = obj.get("id")
        if isinstance(obj.get("usage"), dict):
            usage = obj["usage"]
        if isinstance(obj.get("output_text"), str) and obj["output_text"]:
            text_parts.append(obj["output_text"])
        consume_output_items(obj.get("output"))

    in_details = usage.get("input_tokens_details") if isinstance(usage.get("input_tokens_details"), dict) else {}
    out_details = usage.get("output_tokens_details") if isinstance(usage.get("output_tokens_details"), dict) else {}
    return {
        "text": "".join(text_parts).strip(),
        "tool_calls": tool_calls,
        "reasoning_items": reasoning_items,
        "http_status": code,
        "response_model": response_model,
        "response_id": response_id,
        "input_tokens": count(usage.get("input_tokens")),
        "cached_input_tokens": count(in_details.get("cached_tokens")),
        "output_tokens": count(usage.get("output_tokens")),
        "reasoning_tokens": count(out_details.get("reasoning_tokens")),
    }


def _call_openai_chat(opener, base_url: str, api_key: str, model: str, messages: list[dict],
                      tools: list[dict], effort: str, timeout: int) -> dict:
    base = base_url.rstrip("/")
    target = base + ("/chat/completions" if base.endswith("/v1") else "/v1/chat/completions")
    payload = {"model": model, "messages": messages, "stream": False}
    if effort:
        payload["reasoning_effort"] = effort
    if tools:
        payload["tools"] = [
            {"type": "function", "function": {"name": t["name"], "description": t["description"], "parameters": t["parameters"]}}
            for t in tools
        ]
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        "Accept-Encoding": "identity",
        "Authorization": "Bearer " + api_key,
        "User-Agent": "AgentSwitch-Subagent/0.1",
    }
    req = urllib.request.Request(target, data=body, headers=headers, method="POST")
    code, media_type, raw = _open_upstream(opener, req, timeout)

    text_parts = []
    tool_calls = []
    response_model = None
    response_id = None
    usage = {}

    if media_type == "text/event-stream" or raw.lstrip().startswith(b"data:"):
        acc_calls = {}
        for evt in _iter_sse_json(raw):
            response_model = evt.get("model") or response_model
            response_id = evt.get("id") or response_id
            if isinstance(evt.get("usage"), dict):
                usage = evt["usage"]
            for choice in evt.get("choices") or []:
                if not isinstance(choice, dict):
                    continue
                delta = choice.get("delta") if isinstance(choice.get("delta"), dict) else {}
                if isinstance(delta.get("content"), str):
                    text_parts.append(delta["content"])
                for tc in delta.get("tool_calls") or []:
                    if not isinstance(tc, dict):
                        continue
                    idx = tc.get("index", 0)
                    slot = acc_calls.setdefault(idx, {"id": "", "name": "", "raw_arguments": ""})
                    if tc.get("id"):
                        slot["id"] = str(tc["id"])
                    fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
                    if fn.get("name"):
                        slot["name"] += str(fn["name"])
                    if fn.get("arguments"):
                        slot["raw_arguments"] += str(fn["arguments"])
        for _, slot in sorted(acc_calls.items()):
            try:
                parsed_args = json.loads(slot["raw_arguments"] or "{}")
            except ValueError:
                parsed_args = {}
            tool_calls.append({
                "id": slot["id"] or uuid.uuid4().hex,
                "name": slot["name"],
                "arguments": parsed_args,
                "raw_arguments": slot["raw_arguments"] or "{}",
            })
    else:
        try:
            obj = json.loads(raw)
        except (ValueError, UnicodeDecodeError):
            raise UpstreamCallError("上游未返回有效的 Chat Completions JSON。", http_status=code, retryable=False) from None
        if not isinstance(obj, dict):
            raise UpstreamCallError("上游响应结构无效。", http_status=code, retryable=False)
        response_model = obj.get("model")
        response_id = obj.get("id")
        if isinstance(obj.get("usage"), dict):
            usage = obj["usage"]
        choices = obj.get("choices") or []
        if choices and isinstance(choices[0], dict):
            msg = choices[0].get("message") if isinstance(choices[0].get("message"), dict) else {}
            content = msg.get("content")
            if isinstance(content, str):
                text_parts.append(content)
            elif isinstance(content, list):
                for part in content:
                    if isinstance(part, dict) and isinstance(part.get("text"), str):
                        text_parts.append(part["text"])
            for tc in msg.get("tool_calls") or []:
                if not isinstance(tc, dict):
                    continue
                fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
                raw_args = fn.get("arguments", "{}")
                try:
                    parsed_args = json.loads(raw_args) if isinstance(raw_args, str) else (raw_args or {})
                except ValueError:
                    parsed_args = {}
                tool_calls.append({
                    "id": str(tc.get("id") or uuid.uuid4().hex),
                    "name": str(fn.get("name") or ""),
                    "arguments": parsed_args,
                    "raw_arguments": raw_args if isinstance(raw_args, str) else json.dumps(parsed_args, ensure_ascii=False),
                })

    prompt_details = usage.get("prompt_tokens_details") if isinstance(usage.get("prompt_tokens_details"), dict) else {}
    comp_details = usage.get("completion_tokens_details") if isinstance(usage.get("completion_tokens_details"), dict) else {}
    return {
        "text": "".join(text_parts).strip(),
        "tool_calls": tool_calls,
        "http_status": code,
        "response_model": response_model,
        "response_id": response_id,
        "input_tokens": count(usage.get("prompt_tokens")),
        "cached_input_tokens": count(prompt_details.get("cached_tokens")),
        "output_tokens": count(usage.get("completion_tokens")),
        "reasoning_tokens": count(comp_details.get("reasoning_tokens")),
    }


def _call_gemini_native(opener, base_url: str, api_key: str, model: str, system_prompt: str,
                        contents: list[dict], tools: list[dict], effort: str, timeout: int) -> dict:
    base = re.sub(r"/v1(?:beta)?$", "", base_url.rstrip("/"))
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", model):
        raise UpstreamCallError("Gemini 模型 ID 无效。", http_status=400, retryable=False)
    target = f"{base}/v1beta/models/{model}:generateContent"
    payload: dict = {"contents": contents}
    if system_prompt:
        payload["systemInstruction"] = {"parts": [{"text": system_prompt}]}
    if tools:
        payload["tools"] = [{"functionDeclarations": [
            {"name": t["name"], "description": t["description"], "parameters": t["parameters"]}
            for t in tools
        ]}]
        if urllib.parse.urlsplit(base_url).hostname == "anyrouter.top":
            _normalize_anyrouter_tool_limits(payload["tools"])
    if effort:
        if re.search(r"gemini-2\.5", model, re.IGNORECASE):
            budget_map = {"none": 0, "off": 0, "minimal": 512, "low": 1024, "medium": 4096, "high": 8192, "xhigh": 16384, "ultra": 24576}
            low_eff = effort.lower()
            if low_eff in budget_map:
                payload["generationConfig"] = {"thinkingConfig": {"thinkingBudget": budget_map[low_eff]}}
            elif low_eff.isdigit():
                payload["generationConfig"] = {"thinkingConfig": {"thinkingBudget": int(low_eff)}}
        else:
            payload["generationConfig"] = {"thinkingConfig": {"thinkingLevel": effort}}
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "Accept-Encoding": "identity",
        "x-goog-api-key": api_key,
        "User-Agent": "AgentSwitch-Subagent/0.1",
    }
    req = urllib.request.Request(target, data=body, headers=headers, method="POST")
    code, _, raw = _open_upstream(opener, req, timeout)
    try:
        obj = json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        raise UpstreamCallError("上游未返回有效的 Gemini JSON。", http_status=code, retryable=False) from None
    if not isinstance(obj, dict):
        raise UpstreamCallError("上游 Gemini 响应结构无效。", http_status=code, retryable=False)

    text_parts = []
    tool_calls = []
    model_parts = []
    candidates = obj.get("candidates") or []
    if candidates and isinstance(candidates[0], dict):
        content = candidates[0].get("content") if isinstance(candidates[0].get("content"), dict) else {}
        for part in content.get("parts") or []:
            if not isinstance(part, dict):
                continue
            model_parts.append(part)
            if isinstance(part.get("text"), str) and not part.get("thought"):
                text_parts.append(part["text"])
            fc = part.get("functionCall")
            if isinstance(fc, dict) and fc.get("name"):
                args = fc.get("args") if isinstance(fc.get("args"), dict) else {}
                tool_calls.append({
                    "id": uuid.uuid4().hex,
                    "name": str(fc["name"]),
                    "arguments": args,
                    "raw_arguments": json.dumps(args, ensure_ascii=False),
                })

    usage = obj.get("usageMetadata") if isinstance(obj.get("usageMetadata"), dict) else {}
    cand_tokens = count(usage.get("candidatesTokenCount"))
    thought_tokens = count(usage.get("thoughtsTokenCount"))
    out_tokens = None if cand_tokens is None and thought_tokens is None else (cand_tokens or 0) + (thought_tokens or 0)
    return {
        "text": "".join(text_parts).strip(),
        "tool_calls": tool_calls,
        "model_parts": model_parts,
        "http_status": code,
        "response_model": obj.get("modelVersion"),
        "response_id": obj.get("responseId"),
        "input_tokens": count(usage.get("promptTokenCount")),
        "cached_input_tokens": count(usage.get("cachedContentTokenCount")),
        "output_tokens": out_tokens,
        "reasoning_tokens": thought_tokens,
    }


class SubagentManager:
    """Manages Subagent pool rules, concurrency scheduling, run trees, and SSE updates."""

    def __init__(self, store, telemetry, origin: str, *, allow_local_upstream: bool = False,
                 on_notify=None, codex_command=None):
        self.store = store
        self.telemetry = telemetry
        self.origin = origin
        self.allow_local = allow_local_upstream
        self._on_notify = on_notify
        self.codex_command = codex_command
        self.turn_retry_delays = DEFAULT_TURN_RETRY_DELAYS
        self.db_path = Path(store.root) / "subagents.sqlite3"
        self.quarantine_root = Path(store.root) / "subagent_quarantine"
        self.opener = urllib.request.build_opener(NoRedirect())
        self._lock = threading.RLock()
        self._sched_cond = threading.Condition(self._lock)
        self._active_slots: dict[str, int] = {}
        self._queued_counts: dict[str, int] = {}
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
                    isolation_json TEXT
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
        return {
            "retention_max_runs": max_runs,
            "retention_days": days,
            "notify_on_complete": bool(cfg.get("notify_on_complete", DEFAULT_SUBAGENT_SETTINGS["notify_on_complete"])),
            "default_permission_mode": default_perm,
            "output_isolation": bool(cfg.get("output_isolation", DEFAULT_SUBAGENT_SETTINGS["output_isolation"])),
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
        output_isolation = data.get("output_isolation", current["output_isolation"])
        if not isinstance(output_isolation, bool):
            raise ValueError("默认输出隔离设置必须是布尔值。")
        updated = {
            "retention_max_runs": max_runs,
            "retention_days": days,
            "notify_on_complete": notify,
            "default_permission_mode": default_perm,
            "output_isolation": output_isolation,
        }
        with self.store.lock:
            self.store.update(lambda s: s["settings"].__setitem__("subagent_settings", updated))
        pruned = self._prune_finished_runs()
        self._broadcast("pool_updated", {"settings": updated})
        msg = "Subagent 全局策略已保存。" + (f" 已自动清理 {pruned} 条过期历史记录。" if pruned else "")
        return {"settings": updated, "pruned": pruned, "message": msg}

    def list_pool(self, *, include_hidden: bool = False) -> list[dict]:
        """Return candidate nodes (existing Codex/Antigravity providers + standalone endpoints)."""
        state = self.store.read()
        rules = self._pool_map(state)
        now = time.monotonic()
        nodes = []

        for prov in state.get("providers", []):
            if prov.get("protocol") not in ("openai", "gemini") or not prov.get("has_key"):
                continue
            node_id = "provider:" + prov["id"]
            cfg = rules.get(node_id) if isinstance(rules.get(node_id), dict) else {}
            hidden = bool(cfg.get("hidden", False))
            if hidden and not include_hidden:
                continue
            cached = [m for m in (cfg.get("cached_models") or []) if isinstance(m, str) and MODEL_ID.fullmatch(m)]
            models = model_list(prov["model"], list(prov.get("extra_models", [])) + cached)
            selected_model = cfg.get("model") if cfg.get("model") in models or (isinstance(cfg.get("model"), str) and MODEL_ID.fullmatch(cfg["model"])) else prov["model"]
            new_node = node_id not in rules or set(cfg) == {"cached_models"}
            default_api = _default_api_mode(prov)
            if not new_node and default_api == "codex_cli":
                default_api = "responses"
            api_mode = cfg.get("api_mode") if cfg.get("api_mode") in API_MODES else default_api
            if prov.get("protocol") == "gemini":
                api_mode = "gemini"
            elif api_mode == "gemini":
                api_mode = default_api
            max_perm = _resolve_node_max_permission(cfg, new_node=new_node)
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
                "protocol": prov["protocol"],
                "api_mode": api_mode,
                "model": selected_model,
                "available_models": models,
                "effort": cfg.get("effort", prov.get("effort", "")),
                "enabled": not hidden and max_perm in PERMISSION_MODES and bool(cfg.get("enabled", False)),
                "hidden": hidden,
                "tags": _clean_tags(cfg.get("tags", [])),
                "max_concurrency": max(1, min(16, int(cfg.get("max_concurrency") or _default_concurrency(api_mode)))),
                "priority": max(1, min(999, int(cfg.get("priority") or 50))),
                "cooldown_seconds": max(5, min(600, int(cfg.get("cooldown_seconds") or 60))),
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
            cached = [m for m in (cfg.get("cached_models") or []) if isinstance(m, str) and MODEL_ID.fullmatch(m)]
            models = model_list(ep["model"], list(ep.get("extra_models", [])) + cached)
            selected_model = cfg.get("model") if isinstance(cfg.get("model"), str) and MODEL_ID.fullmatch(cfg["model"]) else ep["model"]
            api_mode = cfg.get("api_mode") if cfg.get("api_mode") in API_MODES else ep.get("api_mode", "chat")
            if ep.get("protocol") == "gemini":
                api_mode = "gemini"
            max_perm = _resolve_node_max_permission({**ep, **cfg})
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
                "protocol": ep["protocol"],
                "api_mode": api_mode,
                "model": selected_model,
                "available_models": models,
                "effort": cfg.get("effort", ep.get("effort", "")),
                "enabled": max_perm in PERMISSION_MODES and bool(cfg.get("enabled", True)),
                "hidden": False,
                "tags": _clean_tags(cfg.get("tags", ep.get("tags", []))),
                "max_concurrency": max(1, min(16, int(cfg.get("max_concurrency") or ep.get("max_concurrency") or _default_concurrency(api_mode)))),
                "priority": max(1, min(999, int(cfg.get("priority") or ep.get("priority") or 50))),
                "cooldown_seconds": max(5, min(600, int(cfg.get("cooldown_seconds") or 60))),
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

    def list_hidden_pool(self) -> list[dict]:
        """Return reused providers currently hidden from the Subagent pool."""
        return [item for item in self.list_pool(include_hidden=True) if item.get("hidden")]

    def _find_node(self, node_id: str, *, include_hidden: bool = False) -> dict | None:
        return next((item for item in self.list_pool(include_hidden=include_hidden) if item["node_id"] == node_id), None)

    def _node_api_key(self, node: dict) -> str:
        secret_key = ("provider:" if node["source_kind"] == "provider" else "subagent_endpoint:") + node["provider_id"]
        secret = self.store.get_secret(secret_key) or {}
        api_key = secret.get("api_key")
        if not api_key:
            raise ValueError(f"节点「{node['name']}」缺少 API 密钥。")
        return api_key

    def _require_execution_node(self, expected: dict, permission_mode: str) -> dict:
        live = self._find_node(expected["node_id"])
        if not live or not live["enabled"] or PERMISSION_RANK[live["max_permission_mode"]] < PERMISSION_RANK[permission_mode]:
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
        if models:
            with self.store.lock:
                def cache_models(s):
                    pool_cfg = s["settings"].setdefault("subagent_pool", {})
                    cur = dict(pool_cfg.get(node_id) or {})
                    cur["cached_models"] = models[:200]
                    pool_cfg[node_id] = cur
                self.store.update(cache_models)
            self._broadcast("pool_updated", {"node_id": node_id})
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
            api_mode = str(data.get("api_mode", node["api_mode"])).strip()
            if node["protocol"] == "gemini":
                api_mode = "gemini"
            elif api_mode not in ("codex_cli", "responses", "chat"):
                raise ValueError("OpenAI 协议节点的接口模式仅支持 codex_cli、responses 或 chat。")
            model = str(data.get("model", node["model"])).strip()
            if not model or not MODEL_ID.fullmatch(model):
                raise ValueError("模型 ID 格式无效。")
            if node["protocol"] == "gemini" and not re.fullmatch(r"[A-Za-z0-9_.-]+", model):
                raise ValueError("Gemini 模型 ID 仅支持字母、数字、点、横线和下划线。")
            effort = str(data.get("effort", node["effort"])).strip()
            if effort and not re.fullmatch(r"[A-Za-z0-9_-]{1,40}", effort):
                raise ValueError("思考强度格式无效。")
            old_rule = self._pool_map(self.store.read()).get(node_id) or {}
            default_concurrency = node["max_concurrency"]
            if node["api_mode"] != api_mode and "max_concurrency" not in old_rule:
                default_concurrency = _default_concurrency(api_mode)
            try:
                max_conc = int(data.get("max_concurrency", default_concurrency))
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
            tags = _clean_tags(data.get("tags", node["tags"]))
            old_cached = old_rule.get("cached_models")
            entry = {
                "enabled": enabled,
                "api_mode": api_mode,
                "model": model,
                "effort": effort,
                "tags": tags,
                "max_concurrency": max_conc,
                "priority": priority,
                "cooldown_seconds": cooldown,
                "max_permission_mode": max_perm,
                "allow_tools": max_perm != "none",
            }
            if hidden:
                entry["hidden"] = True
            if isinstance(old_cached, list) and old_cached:
                entry["cached_models"] = old_cached[:200]
            self.store.update(lambda s: s["settings"].setdefault("subagent_pool", {}).__setitem__(node_id, entry))
        updated = self._find_node(node_id, include_hidden=True)
        self._broadcast("pool_updated", {"node_id": node_id})
        if "hidden" in data and hidden and not was_hidden:
            msg = f"已将「{node['name']}」从 Subagent 调度池移出，不会影响 Codex / Antigravity 供应商配置。"
        elif "hidden" in data and not hidden and was_hidden:
            msg = f"已将「{node['name']}」恢复到 Subagent 调度池（默认未启用，如需调用请手动勾选）。"
        else:
            msg = "Subagent 节点配置已保存；未发起任何上游请求。"
        return {"node": updated, "pool": self.list_pool(), "hidden_pool": self.list_hidden_pool(), "message": msg}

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
            previous_mode = old_rule.get("api_mode", old.get("api_mode", "chat" if old else "codex_cli"))
            api_mode = str(data.get("api_mode", previous_mode)).strip()
            if protocol == "gemini":
                api_mode = "gemini"
            elif api_mode not in ("codex_cli", "chat", "responses"):
                raise ValueError("OpenAI 节点接口模式仅支持 codex_cli、chat 或 responses。")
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
            pool_entry = {
                "enabled": enabled,
                "api_mode": api_mode,
                "model": model,
                "effort": effort,
                "tags": _clean_tags(data.get("tags", old_rule.get("tags", []))),
                "max_concurrency": max(1, min(16, int(max_concurrency))),
                "priority": max(1, min(999, int(data.get("priority", old_rule.get("priority")) or 50))),
                "cooldown_seconds": max(5, min(600, int(data.get("cooldown_seconds", old_rule.get("cooldown_seconds")) or 60))),
                "max_permission_mode": max_perm,
                "allow_tools": max_perm != "none",
            }

            def mutate(s):
                s["subagent_endpoints"] = [e for e in s.get("subagent_endpoints", []) if e["id"] != eid] + [item]
                s["settings"].setdefault("subagent_pool", {})[node_id] = pool_entry

            self.store.put_secret("subagent_endpoint:" + eid, secret)
            self.store.update(mutate)
        self._broadcast("pool_updated", {"node_id": node_id})
        return {"endpoint": item, "pool": self.list_pool(), "hidden_pool": self.list_hidden_pool(), "message": "独立公益站节点已保存；未发起任何模型调用。"}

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

            self.store.update(mutate)
            try:
                self.store._secret_path("subagent_endpoint:" + eid).unlink(missing_ok=True)
            except OSError:
                pass
        self._broadcast("pool_updated", {"node_id": node_id})
        return {"deleted": True, "pool": self.list_pool(), "hidden_pool": self.list_hidden_pool(), "message": "独立节点及加密密钥已删除。"}

    def clear_cooldown(self, node_id: str) -> dict:
        with self._sched_cond:
            self._cooldowns.pop(node_id, None)
            self._sched_cond.notify_all()
        self._broadcast("pool_updated", {"node_id": node_id})
        return {"pool": self.list_pool(), "hidden_pool": self.list_hidden_pool(), "message": "节点冷却状态已重置。"}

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
        node_id = orig.get("node_id")
        if node_id:
            found = self._find_node(node_id)
            if not found or not found.get("enabled"):
                node_id = None
        iso = orig.get("isolation") if isinstance(orig.get("isolation"), dict) else {}
        new_run = self.spawn(
            title=orig["title"],
            prompt=orig["prompt"],
            role=orig["role"],
            node_id=node_id,
            model=orig.get("model") if node_id else None,
            effort=orig.get("effort"),
            permission_mode=orig.get("permission_mode") or "none",
            workspace_dir=orig.get("workspace_dir"),
            parent_id=orig.get("parent_id"),
            client_source=orig.get("client_source") or "ui",
            allow_failover=True,
            output_isolation=orig.get("output_isolation", True),
            baseline_assumptions=iso.get("baseline_assumptions"),
            allowed_paths=iso.get("allowed_paths"),
            verification_commands=iso.get("verification_commands"),
            verify_timeout_seconds=iso.get("verify_timeout_seconds"),
            auto_repair_format=iso.get("auto_repair_format", True),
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
            "runs": runs_data["runs"],
            "settings": self.get_settings(),
            "counts": {**runs_data["counts"], "enabled_nodes": len(enabled_nodes), "idle_nodes": idle_nodes},
        }

    # --- Node Selection & Concurrency Slot Control ---

    def _select_node(self, *, node_id: str | None = None, tags: list[str] | None = None,
                     model: str | None = None, exclude: set[str] | None = None,
                     min_permission: str = "workspace_write") -> dict:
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
                raise ValueError(f"节点「{node['name']}」尚未在 Subagent 链接池中勾选启用。")
            if PERMISSION_RANK.get(node.get("max_permission_mode", "none"), 0) < req_rank:
                raise ValueError(
                    f"节点「{node['name']}」最高允许权限为 {PERMISSION_LABELS.get(node['max_permission_mode'], node['max_permission_mode'])}，"
                    f"不足以执行 {PERMISSION_LABELS.get(min_permission, min_permission)} 任务。请在「公益站链接池 → 策略」中调整权限。"
                )
            return node

        enabled_pool = [n for n in pool if n["enabled"] and n["node_id"] not in exclude]
        if not enabled_pool:
            raise ValueError("Subagent 链接池中没有已启用的可用节点。请先在「Subagent 调度 → 公益站链接池」勾选至少一个链接。")
        candidates = [n for n in enabled_pool if PERMISSION_RANK.get(n.get("max_permission_mode", "none"), 0) >= req_rank]
        if not candidates:
            raise ValueError(
                f"没有已启用的节点满足「{PERMISSION_LABELS.get(min_permission, min_permission)}」权限要求。"
                "请在「Subagent 调度 → 公益站链接池 → 策略」中调高对应节点的最高允许权限。"
            )
        if model:
            exact = [n for n in candidates if n["model"] == model or model in n.get("available_models", [])]
            if exact:
                candidates = exact
        if tags:
            wanted = {t.lower() for t in tags}
            tagged = [n for n in candidates if wanted & {t.lower() for t in n.get("tags", [])}]
            if tagged:
                candidates = tagged

        healthy = [n for n in candidates if n["healthy"]]
        chosen_pool = healthy or candidates
        chosen_pool.sort(key=lambda n: (
            n["active_runs"] >= n["max_concurrency"],
            n["queued_runs"],
            n["active_runs"] / max(1, n["max_concurrency"]),
            n["priority"],
        ))
        return chosen_pool[0]

    def _acquire_slot(self, run_id: str, node: dict, permission_mode: str, cancel_event: threading.Event):
        node_id = node["node_id"]
        queue_reason = None
        try:
            while True:
                if cancel_event.is_set() or self._closing:
                    raise RunCancelled()
                # Do not acquire the store lock while holding the scheduler lock.
                live = self._require_execution_node(node, permission_mode)
                with self._sched_cond:
                    cooldown = self._cooldowns.get(node_id, 0.0) - time.monotonic()
                    active = self._active_slots.get(node_id, 0)
                    if cooldown <= 0 and active < live["max_concurrency"]:
                        self._active_slots[node_id] = active + 1
                        self._broadcast("pool_updated", {"node_id": node_id})
                        return
                    reason = "cooldown" if cooldown > 0 else "capacity"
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
                else:
                    action = f"并发队列 · 等待 {node['name']} 空闲槽位"
                    title = "进入并发队列"
                    detail = f"节点 {node['name']} 已达并发上限 ({live['max_concurrency']})"
                self._update_run(run_id, only_if_active=True, status="queued", current_action=action)
                self._add_step(run_id, "status", title, detail)
                self._broadcast("pool_updated", {"node_id": node_id})
        finally:
            if queue_reason is not None:
                with self._sched_cond:
                    self._queued_counts[node_id] -= 1
                self._broadcast("pool_updated", {"node_id": node_id})

    def _release_slot(self, node_id: str):
        with self._sched_cond:
            self._active_slots[node_id] = max(0, self._active_slots.get(node_id, 0) - 1)
            self._sched_cond.notify_all()
        self._broadcast("pool_updated", {"node_id": node_id})

    # --- Spawn, Wait, Cancel ---

    def spawn(self, *, title: str, prompt: str, role: str = "Worker", node_id: str | None = None,
              model: str | None = None, effort: str | None = None, tags: list[str] | None = None,
              permission_mode: str | None = None, workspace_dir: str | None = None,
              parent_id: str | None = None, client_source: str = "ui",
              max_turns: int = DEFAULT_MAX_TURNS, timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS,
              allow_failover: bool | None = None,
              output_isolation: bool | None = None,
              baseline_assumptions: list[str] | str | None = None,
              allowed_paths: list[str] | str | None = None,
              verification_commands: list[str] | str | None = None,
              verify_timeout_seconds: int | None = None,
              auto_repair_format: bool = True,
              quarantine_dir: str | None = None) -> dict:
        title = _clip(str(title or "").strip(), 160)
        prompt = str(prompt or "").strip()
        if not prompt:
            raise ValueError("任务提示词（prompt）不能为空。")
        if len(prompt) > MAX_PROMPT_TEXT:
            raise ValueError("任务提示词过长，请精简至 128 KB 以内。")
        if not title:
            title = _clip(prompt.splitlines()[0], 60)
        role = _clip(str(role or "Worker").strip() or "Worker", 40)
        settings = self.get_settings()
        if not permission_mode or not str(permission_mode).strip():
            permission_mode = settings["default_permission_mode"]
        permission_mode = str(permission_mode).strip()
        if permission_mode not in PERMISSION_MODES:
            raise ValueError("权限模式仅支持 workspace_write 或 full_access。")
        verify_cmds = to_string_list(verification_commands)[:16]
        requested_quarantine = str(quarantine_dir or "").strip()
        custom_quarantine = bool(requested_quarantine and Path(requested_quarantine) != self.quarantine_root)
        _check_isolation_permission(permission_mode, verify_cmds, custom_quarantine)
        resolved_workspace = None
        if workspace_dir and str(workspace_dir).strip():
            wp = Path(str(workspace_dir).strip()).expanduser().resolve()
            if not wp.is_dir():
                raise ValueError(f"工作目录不存在：{workspace_dir}")
            resolved_workspace = str(wp)
        elif permission_mode == "workspace_write":
            raise ValueError(f"使用「{PERMISSION_LABELS[permission_mode]}」模式时，必须提供有效的 workspace_dir。")
        try:
            max_turns = max(1, min(MAX_TURNS_LIMIT, int(max_turns or DEFAULT_MAX_TURNS)))
            timeout_seconds = max(15, min(1800, int(timeout_seconds or DEFAULT_TIMEOUT_SECONDS)))
            verify_timeout = max(5, min(300, int(verify_timeout_seconds or DEFAULT_VERIFY_TIMEOUT_SECONDS)))
        except (TypeError, ValueError):
            raise ValueError("轮次上限、超时时间和验证超时必须是整数。") from None

        iso_enabled = settings["output_isolation"] if output_isolation is None else bool(output_isolation)
        assumptions = to_string_list(baseline_assumptions)[:32]
        paths = to_string_list(allowed_paths)[:64]
        auto_repair = bool(auto_repair_format)

        explicit_node = bool(node_id and str(node_id).strip())
        chosen = self._select_node(node_id=str(node_id).strip() if explicit_node else None,
                                   tags=_clean_tags(tags or []), model=str(model).strip() if model else None,
                                   min_permission=permission_mode)
        chosen_model = str(model).strip() if model and MODEL_ID.fullmatch(str(model).strip()) else chosen["model"]
        chosen_effort = str(effort).strip() if effort is not None and str(effort).strip() else chosen.get("effort", "")
        if chosen["api_mode"] == "codex_cli":
            # The native session handles the conversation on its selected endpoint.
            allow_failover = False
            auto_repair = False
        elif allow_failover is None:
            allow_failover = True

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
            base_q = Path(requested_quarantine).expanduser().resolve()
            resolved_q_dir = base_q if base_q.name == run_token else (base_q / run_token)
        else:
            resolved_q_dir = self.quarantine_root / run_token

        compiled_prompt, contract_injected = compile_prompt_with_contract(
            prompt,
            baseline_assumptions=assumptions,
            allowed_paths=paths,
            verification_commands=verify_cmds,
            enabled=iso_enabled,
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
                    "auto_repair_format": auto_repair,
                    "contract_injected": contract_injected,
                    "git_baseline_captured_at": git_before["captured_at"] if git_before else None,
                })
                write_quarantine_file(resolved_q_dir, "compiled_prompt.md", compiled_prompt)
            except OSError:
                pass

        initial_iso = {
            "enabled": iso_enabled,
            "contract_injected": contract_injected,
            "baseline_assumptions": assumptions,
            "allowed_paths": paths,
            "verification_commands": verify_cmds,
            "verify_timeout_seconds": verify_timeout,
            "auto_repair_format": auto_repair,
            "quarantine": {"dir": str(resolved_q_dir)} if iso_enabled else None,
        }
        isolation_cfg = {
            "enabled": iso_enabled,
            "contract_injected": contract_injected,
            "baseline_assumptions": assumptions,
            "allowed_paths": paths,
            "verification_commands": verify_cmds,
            "verify_timeout_seconds": verify_timeout,
            "auto_repair_format": auto_repair,
            "quarantine_dir": resolved_q_dir,
            "custom_quarantine": custom_quarantine,
            "git_before": git_before,
        }

        now = utc_now()
        with self._connect() as db:
            db.execute(
                """INSERT INTO runs (
                    id, parent_id, root_id, client_source, role, title, prompt,
                    node_id, provider_id, provider_name, protocol, api_mode, model, effort,
                    permission_mode, workspace_dir, status, current_action, created_at,
                    output_isolation, format_status, isolation_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (run_id, parent_id, root_id, client_source, role, title, prompt,
                 chosen["node_id"], chosen["provider_id"], chosen["name"], chosen["protocol"], chosen["api_mode"],
                 chosen_model, chosen_effort, permission_mode, resolved_workspace,
                 "pending", f"准备调用 {chosen['name']} · {chosen_model}", now,
                 1 if iso_enabled else 0, None if iso_enabled else "bypassed",
                 json.dumps(initial_iso, ensure_ascii=False)),
            )
        cancel_ev = threading.Event()
        done_ev = threading.Event()
        with self._lock:
            self._cancel_events[run_id] = cancel_ev
            self._done_events[run_id] = done_ev
            self._active_workers.add(run_id)
            self._wave_active.add(run_id)

        run_obj = self.get_run(run_id, include_steps=False)
        self._broadcast("run_updated", run_obj)
        iso_note = " · 输出隔离已开启" if iso_enabled else " · 输出隔离已关闭"
        self._add_step(
            run_id, "status", "任务已创建",
            f"目标节点：{chosen['name']}（{chosen['api_mode']} · {chosen_model} · {PERMISSION_LABELS[permission_mode]}{iso_note}）",
        )

        worker = threading.Thread(
            target=self._execute_run,
            args=(run_id, title, chosen, chosen_model, chosen_effort, compiled_prompt, permission_mode,
                  resolved_workspace, max_turns, timeout_seconds, bool(allow_failover), _clean_tags(tags or []),
                  isolation_cfg, cancel_ev, done_ev),
            daemon=True,
            name=f"subagent-{run_id[:8]}",
        )
        worker.start()
        return run_obj

    def wait(self, run_ids: list[str], *, timeout_seconds: int = 300, parent_run_id: str | None = None) -> list[dict]:
        deadline = time.monotonic() + max(1, min(1800, int(timeout_seconds or 300)))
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
                self._add_step(run_id, "status", "收到中止请求", "等待工作线程停止并安全退出。")
            else:
                self._update_run(run_id, only_if_active=True, status="cancelled", current_action="已手动中止", finished_at=utc_now())
                self._add_step(run_id, "status", "任务已中止", "收到取消请求。")
        return self.get_run(run_id, include_steps=True)

    # --- Execution Loop ---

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

    def _call_upstream_once(self, api_mode: str, node: dict, api_key: str, model: str,
                            system_prompt: str, responses_input: list[dict], chat_messages: list[dict],
                            gemini_contents: list[dict], tools: list[dict], effort: str, timeout_seconds: int) -> dict:
        if api_mode == "responses":
            return _call_openai_responses(
                self.opener, node["base_url"], api_key, model, system_prompt,
                responses_input, tools, effort, timeout_seconds,
            )
        if api_mode == "chat":
            return _call_openai_chat(
                self.opener, node["base_url"], api_key, model,
                chat_messages, tools, effort, timeout_seconds,
            )
        return _call_gemini_native(
            self.opener, node["base_url"], api_key, model, system_prompt,
            gemini_contents, tools, effort, timeout_seconds,
        )

    def _run_on_codex_cli(self, run_id: str, node: dict, api_key: str, model: str, effort: str, prompt: str,
                          effective_mode: str, workspace_dir: str | None, timeout_seconds: int,
                          cancel_event: threading.Event, acc_usage: dict, exec_state: dict,
                          isolation_cfg: dict) -> dict:
        self._update_run(
            run_id, only_if_active=True, status="running",
            current_action=f"启动 Codex CLI 直连 · {node['name']} ({model})",
            node_id=node["node_id"], provider_id=node["provider_id"],
            provider_name=node["name"], protocol=node["protocol"],
            api_mode="codex_cli", model=model, effort=effort,
        )
        started = time.monotonic()

        def on_action(text: str):
            self._update_run(run_id, only_if_active=True, status="running", current_action=text)

        def on_step(kind: str, title: str, detail: str):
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

        def check_cli_state():
            if self._closing:
                return True
            self._require_execution_node(node, effective_mode)
            return False

        q_dir = isolation_cfg.get("quarantine_dir") if isolation_cfg.get("enabled") else None
        cli_result = run_codex_cli_direct(
            base_url=_normalize_endpoint_url(node["base_url"], "openai", self.allow_local),
            api_key=api_key,
            model=model,
            effort=effort,
            prompt=prompt,
            permission_mode=effective_mode,
            workspace_dir=workspace_dir,
            timeout_seconds=timeout_seconds,
            cancel_event=cancel_event,
            closing_check=check_cli_state,
            node_name=node["name"],
            quarantine_dir=q_dir,
            runtime_root=Path(self.store.root) / "codex_cli_runs",
            codex_command=self.codex_command,
            on_action=on_action,
            on_step=on_step,
            on_usage=on_usage,
            on_side_effect=on_side_effect,
        )
        elapsed_ms = round((time.monotonic() - started) * 1000)

        if cli_result.get("cancelled"):
            raise RunCancelled()

        usage_obj = cli_result.get("usage")
        if isinstance(usage_obj, dict):
            on_usage(usage_obj)

        if cli_result.get("failed"):
            http_status = cli_result.get("http_status")
            self._record_telemetry(
                node, model, effort, usage_obj, elapsed_ms, "error", http_status,
                "upstream_http_error" if http_status else "codex_cli_failed",
                usage_source="codex_cli_json" if usage_obj else None,
            )
            if http_status in RETRYABLE_HTTP_CODES:
                with self._sched_cond:
                    self._cooldowns[node["node_id"]] = time.monotonic() + node["cooldown_seconds"]
                self._broadcast("pool_updated", {"node_id": node["node_id"]})
            raise UpstreamCallError(
                cli_result.get("error_message") or "Codex CLI 执行失败。",
                http_status=http_status,
                retryable=False,
            )

        self._record_telemetry(
            node, model, effort, usage_obj, elapsed_ms, "success", cli_result.get("http_status") or 200,
            usage_source="codex_cli_json" if usage_obj else None,
        )
        final_text = cli_result.get("text") or ""
        iso_enabled = bool(isolation_cfg.get("enabled"))
        extraction = extract_and_sanitize_message(final_text) if iso_enabled else None
        format_status = ("sanitized_ok" if extraction["parsed_ok"] else "quarantined_unstructured") if iso_enabled else "bypassed"
        return {
            "text": final_text[:MAX_RESULT_TEXT],
            "http_status": cli_result.get("http_status") or 200,
            "usage": {k: acc_usage[k] for k in ("input_tokens", "cached_input_tokens", "output_tokens", "reasoning_tokens")} if acc_usage["has_usage"] else None,
            "extraction": extraction,
            "format_status": format_status,
            "cli_events_path": cli_result.get("cli_events_path"),
            "cli_stderr_path": cli_result.get("cli_stderr_path"),
        }

    def _run_on_node(self, run_id: str, node: dict, model: str, effort: str, prompt: str,
                     permission_mode: str, workspace_dir: str | None, max_turns: int,
                     timeout_seconds: int, cancel_event: threading.Event,
                     acc_usage: dict, exec_state: dict, isolation_cfg: dict) -> dict:
        with self.store.lock:
            node = self._require_execution_node(node, permission_mode)
            api_key = self._node_api_key(node)
        validate_upstream(node["base_url"], self.allow_local)
        _check_isolation_permission(permission_mode, isolation_cfg["verification_commands"], isolation_cfg["custom_quarantine"])
        if node["api_mode"] == "codex_cli":
            return self._run_on_codex_cli(
                run_id, node, api_key, model, effort, prompt, permission_mode,
                workspace_dir, timeout_seconds, cancel_event, acc_usage, exec_state, isolation_cfg,
            )
        tools = _tool_definitions(permission_mode)
        workspace = Path(workspace_dir) if workspace_dir else None

        system_prompt = (
            "You are a focused Subagent delegated by a primary orchestrator to save quota and work efficiently. "
            "Follow the user prompt accurately and return a concise, structured, directly usable result. "
            "All granted tools run directly without interactive user approval—never stop to ask for confirmation or approval; "
            "execute the task directly and report what you did."
        )
        if permission_mode == "workspace_write":
            system_prompt += (
                f" You have workspace read/write tools (list_dir, read_file, search_text, write_file, edit_file, delete_file) "
                f"confined to '{workspace_dir}'. Apply changes carefully and verify what you modified."
            )
        else:
            ws_note = f" Default working directory is '{workspace_dir}'." if workspace_dir else ""
            system_prompt += (
                " You have full_access tools including file read/write/edit/delete and direct shell execution (run_command)."
                + ws_note + " Execute commands directly without asking for approval and summarize verified results."
            )

        api_mode = node["api_mode"]
        responses_input = [{"role": "user", "content": prompt}]
        chat_messages = [{"role": "system", "content": system_prompt}, {"role": "user", "content": prompt}]
        gemini_contents = [{"role": "user", "parts": [{"text": prompt}]}]

        last_http = None
        final_text = ""
        retry_delays = tuple(self.turn_retry_delays or ())

        for turn in range(1, max_turns + 1):
            if cancel_event.is_set() or self._closing:
                raise RunCancelled()
            action = f"第 {turn} 轮推理 · {node['name']}" if turn > 1 else f"请求 {node['name']} ({model})"
            self._update_run(run_id, only_if_active=True, status="running", current_action=action,
                             node_id=node["node_id"], provider_id=node["provider_id"],
                             provider_name=node["name"], protocol=node["protocol"],
                             api_mode=api_mode, model=model, effort=effort)
            self._add_step(run_id, "model_call", f"模型推理 #{turn}", f"{node['name']} · {api_mode} · {model}")

            resp = None
            for retry_idx in range(len(retry_delays) + 1):
                if cancel_event.is_set() or self._closing:
                    raise RunCancelled()
                self._require_execution_node(node, permission_mode)
                turn_started = time.monotonic()
                try:
                    resp = self._call_upstream_once(
                        api_mode, node, api_key, model, system_prompt,
                        responses_input, chat_messages, gemini_contents,
                        tools, effort, timeout_seconds,
                    )
                    break
                except UpstreamCallError as exc:
                    self._record_telemetry(
                        node, model, effort, None, round((time.monotonic() - turn_started) * 1000),
                        "error", exc.http_status,
                        "upstream_http_error" if exc.http_status else "upstream_connection_failed",
                    )
                    if cancel_event.is_set() or self._closing:
                        raise RunCancelled()
                    if exc.retryable and retry_idx < len(retry_delays):
                        delay = float(retry_delays[retry_idx])
                        attempt_no = retry_idx + 1
                        self._update_run(run_id, only_if_active=True, status="running",
                                         current_action=f"上游波动，{delay:g}s 后重试 #{attempt_no}")
                        self._add_step(
                            run_id, "retry",
                            f"第 {turn} 轮瞬态异常，{delay:g}s 后原地重试 ({attempt_no}/{len(retry_delays)})",
                            str(exc),
                        )
                        if cancel_event.wait(timeout=delay) or self._closing:
                            raise RunCancelled()
                        continue
                    raise

            assert resp is not None
            turn_ms = round((time.monotonic() - turn_started) * 1000)
            last_http = resp.get("http_status")
            self._record_telemetry(node, model, effort, resp, turn_ms, "success", last_http)
            for key in ("input_tokens", "cached_input_tokens", "output_tokens", "reasoning_tokens"):
                val = resp.get(key)
                if val is not None:
                    acc_usage[key] += val
                    acc_usage["has_usage"] = True
            if acc_usage["has_usage"]:
                self._update_run(
                    run_id,
                    only_if_active=True,
                    http_status=last_http,
                    input_tokens=acc_usage["input_tokens"],
                    cached_input_tokens=acc_usage["cached_input_tokens"],
                    output_tokens=acc_usage["output_tokens"],
                    reasoning_tokens=acc_usage["reasoning_tokens"],
                )
            if cancel_event.is_set() or self._closing:
                raise RunCancelled()

            tool_calls = resp.get("tool_calls") or []
            if not tool_calls:
                final_text = resp.get("text") or ""
                break

            # Append assistant tool calls (preserving Responses reasoning items when present).
            if api_mode == "responses":
                for r_item in resp.get("reasoning_items") or []:
                    responses_input.append(r_item)
                if resp.get("text"):
                    responses_input.append({"role": "assistant", "content": resp["text"]})
                for tc in tool_calls:
                    responses_input.append({
                        "type": "function_call",
                        "call_id": tc["id"],
                        "name": tc["name"],
                        "arguments": tc["raw_arguments"],
                    })
            elif api_mode == "chat":
                chat_messages.append({
                    "role": "assistant",
                    "content": resp.get("text") or None,
                    "tool_calls": [
                        {"id": tc["id"], "type": "function",
                         "function": {"name": tc["name"], "arguments": tc["raw_arguments"]}}
                        for tc in tool_calls
                    ],
                })
            else:
                gemini_contents.append({"role": "model", "parts": resp.get("model_parts") or [
                    {"functionCall": {"name": tc["name"], "args": tc["arguments"]}} for tc in tool_calls
                ]})

            gemini_fn_responses = []
            for tc in tool_calls:
                if cancel_event.is_set() or self._closing:
                    raise RunCancelled()
                self._require_execution_node(node, permission_mode)
                if tc["name"] in SIDE_EFFECT_TOOLS:
                    exec_state["side_effect"] = True
                try:
                    summary, output = execute_tool(
                        workspace, tc["name"], tc["arguments"],
                        permission_mode=permission_mode, cancel_event=cancel_event,
                    )
                except ValueError as exc:
                    summary, output = f"工具受限 {tc['name']}", f"Error: {exc}"
                if cancel_event.is_set() or self._closing:
                    raise RunCancelled()
                self._update_run(run_id, only_if_active=True, status="running", current_action=summary)
                self._add_step(run_id, "tool_call", summary, _clip(output, 1200))
                if api_mode == "responses":
                    responses_input.append({
                        "type": "function_call_output",
                        "call_id": tc["id"],
                        "output": output,
                    })
                elif api_mode == "chat":
                    chat_messages.append({"role": "tool", "tool_call_id": tc["id"], "content": output})
                else:
                    gemini_fn_responses.append({
                        "functionResponse": {"name": tc["name"], "response": {"output": output}}
                    })
            if api_mode == "gemini" and gemini_fn_responses:
                gemini_contents.append({"role": "user", "parts": gemini_fn_responses})
        else:
            if not final_text:
                final_text = "(已达到最大推理轮次上限，请查看步骤记录或增大轮次。)"

        iso_enabled = bool(isolation_cfg.get("enabled"))
        extraction = None
        format_status = "bypassed"
        if iso_enabled:
            extraction = extract_and_sanitize_message(final_text)
            format_status = "sanitized_ok" if extraction["parsed_ok"] else "quarantined_unstructured"
            if (
                not extraction["parsed_ok"]
                and isolation_cfg.get("auto_repair_format", True)
                and final_text.strip()
                and not (cancel_event.is_set() or self._closing)
            ):
                self._update_run(run_id, only_if_active=True, status="running", current_action="摘要格式补修（无工具）…")
                self._add_step(
                    run_id, "isolation", "触发 1 次摘要格式补修",
                    "模型未输出 <DELIVERY_SUMMARY_JSON>，在当前子代理会话补发纯格式整理请求（禁用工具，不消耗主 Agent 额度）。",
                )
                if api_mode == "responses":
                    responses_input.append({"role": "assistant", "content": final_text})
                    responses_input.append({"role": "user", "content": FORMAT_REPAIR_PROMPT})
                elif api_mode == "chat":
                    chat_messages.append({"role": "assistant", "content": final_text})
                    chat_messages.append({"role": "user", "content": FORMAT_REPAIR_PROMPT})
                else:
                    gemini_contents.append({"role": "model", "parts": [{"text": final_text}]})
                    gemini_contents.append({"role": "user", "parts": [{"text": FORMAT_REPAIR_PROMPT}]})

                repair_effort = "low" if effort else ""
                repair_resp = None
                repair_started = time.monotonic()
                self._require_execution_node(node, permission_mode)
                try:
                    repair_resp = self._call_upstream_once(
                        api_mode, node, api_key, model, system_prompt,
                        responses_input, chat_messages, gemini_contents,
                        [], repair_effort, min(timeout_seconds, 60),
                    )
                except UpstreamCallError:
                    if repair_effort != effort and not (cancel_event.is_set() or self._closing):
                        self._require_execution_node(node, permission_mode)
                        try:
                            repair_started = time.monotonic()
                            repair_resp = self._call_upstream_once(
                                api_mode, node, api_key, model, system_prompt,
                                responses_input, chat_messages, gemini_contents,
                                [], effort, min(timeout_seconds, 60),
                            )
                        except UpstreamCallError:
                            repair_resp = None
                if repair_resp is not None:
                    repair_ms = round((time.monotonic() - repair_started) * 1000)
                    last_http = repair_resp.get("http_status") or last_http
                    self._record_telemetry(node, model, repair_effort or effort, repair_resp, repair_ms, "success", last_http)
                    for key in ("input_tokens", "cached_input_tokens", "output_tokens", "reasoning_tokens"):
                        val = repair_resp.get(key)
                        if val is not None:
                            acc_usage[key] += val
                            acc_usage["has_usage"] = True
                    if acc_usage["has_usage"]:
                        self._update_run(
                            run_id, only_if_active=True, http_status=last_http,
                            input_tokens=acc_usage["input_tokens"],
                            cached_input_tokens=acc_usage["cached_input_tokens"],
                            output_tokens=acc_usage["output_tokens"],
                            reasoning_tokens=acc_usage["reasoning_tokens"],
                        )
                    repair_ext = extract_and_sanitize_message(repair_resp.get("text"))
                    if repair_ext["parsed_ok"]:
                        extraction = {
                            "parsed_ok": True,
                            "delivery_summary": repair_ext["delivery_summary"],
                            "derivation_text": extraction["derivation_text"],
                        }
                        format_status = "repaired_via_subagent"
                        self._add_step(run_id, "isolation", "格式补修成功", "已提取并清洗结构化交付摘要。")
                    else:
                        self._add_step(run_id, "isolation", "格式补修未返回有效 JSON", "原始回复已隔离存盘，不会透传给主 Agent。")

        return {
            "text": final_text[:MAX_RESULT_TEXT],
            "http_status": last_http,
            "usage": {k: acc_usage[k] for k in ("input_tokens", "cached_input_tokens", "output_tokens", "reasoning_tokens")} if acc_usage["has_usage"] else None,
            "extraction": extraction,
            "format_status": format_status,
        }

    def _on_run_finished(self, run_id: str, title: str, status: str):
        batch_to_notify = None
        with self._lock:
            self._wave_active.discard(run_id)
            if status in ("completed", "failed"):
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

    def _execute_run(self, run_id: str, title: str, initial_node: dict, initial_model: str, effort: str,
                     prompt: str, permission_mode: str, workspace_dir: str | None,
                     max_turns: int, timeout_seconds: int, allow_failover: bool, tags: list[str],
                     isolation_cfg: dict, cancel_event: threading.Event, done_event: threading.Event):
        overall_start = time.monotonic()
        tried: set[str] = set()
        node = initial_node
        model = initial_model
        failover_from = None
        final_status = "failed"
        acc_usage = {
            "input_tokens": 0,
            "cached_input_tokens": 0,
            "output_tokens": 0,
            "reasoning_tokens": 0,
            "has_usage": False,
        }

        def usage_fields() -> dict:
            if not acc_usage["has_usage"]:
                return {}
            return {
                "input_tokens": acc_usage["input_tokens"],
                "cached_input_tokens": acc_usage["cached_input_tokens"],
                "output_tokens": acc_usage["output_tokens"],
                "reasoning_tokens": acc_usage["reasoning_tokens"],
            }

        exec_state = {"side_effect": False}
        try:
            for attempt in range(3):
                acquired_node_id = node["node_id"]
                tried.add(acquired_node_id)
                self._acquire_slot(run_id, node, permission_mode, cancel_event)
                try:
                    if attempt == 0:
                        self._update_run(run_id, only_if_active=True, status="running", started_at=utc_now(),
                                         current_action=f"请求 {node['name']} ({model})")
                    result = self._run_on_node(
                        run_id, node, model, effort, prompt, permission_mode,
                        workspace_dir, max_turns, timeout_seconds, cancel_event, acc_usage, exec_state, isolation_cfg,
                    )
                except UpstreamCallError as exc:
                    if exc.retryable:
                        with self._sched_cond:
                            self._cooldowns[acquired_node_id] = time.monotonic() + node["cooldown_seconds"]
                        self._broadcast("pool_updated", {"node_id": acquired_node_id})
                    if exc.retryable and allow_failover and attempt < 2:
                        if exec_state["side_effect"]:
                            self._add_step(
                                run_id, "status",
                                "已产生写入/命令副作用，跳过重放式故障转移",
                                f"{node['name']} 返回 {exc}；为防止重复写入或重复执行命令，已停止切换节点重跑。",
                            )
                            raise
                        try:
                            next_node = self._select_node(tags=tags, exclude=tried, min_permission=permission_mode)
                        except ValueError:
                            next_node = None
                        if next_node:
                            failover_from = failover_from or node["name"]
                            self._add_step(
                                run_id, "failover",
                                f"节点异常，切换至 {next_node['name']}",
                                f"{node['name']} 返回 {exc}；已冷却 {node['cooldown_seconds']}s 并切换备用节点。",
                            )
                            self._update_run(run_id, only_if_active=True, failover_from=failover_from,
                                             current_action=f"已切换至 {next_node['name']}")
                            node = next_node
                            model = next_node["model"]
                            continue
                    raise
                finally:
                    self._release_slot(acquired_node_id)

                if cancel_event.is_set() or self._closing:
                    raise RunCancelled()

                self._require_execution_node(node, permission_mode)
                iso_enabled = bool(isolation_cfg.get("enabled"))
                format_status = result.get("format_status") or ("sanitized_ok" if iso_enabled else "bypassed")
                isolation_payload = None
                step_output_preview = _clip(result["text"], 1200)

                if iso_enabled:
                    q_dir: Path = isolation_cfg["quarantine_dir"]
                    verify_cmds = isolation_cfg["verification_commands"]

                    def check_node_permission():
                        self._require_execution_node(node, permission_mode)

                    _check_isolation_permission(permission_mode, verify_cmds, isolation_cfg["custom_quarantine"])
                    extraction = result.get("extraction") or extract_and_sanitize_message(result["text"])
                    delivery_summary = extraction.get("delivery_summary")
                    derivation_text = extraction.get("derivation_text") or ""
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
                    isolation_payload = {
                        "enabled": True,
                        "contract_injected": bool(isolation_cfg.get("contract_injected")),
                        "format_status": format_status,
                        "delivery_summary": delivery_summary,
                        "unstructured_notice": None if extraction.get("parsed_ok") else UNSTRUCTURED_NOTICE,
                        "scope_audit": scope_audit,
                        "verification_report": verification_report,
                        "quarantine": quarantine_info,
                        "baseline_assumptions": isolation_cfg.get("baseline_assumptions") or [],
                        "allowed_paths": isolation_cfg.get("allowed_paths") or [],
                        "verification_commands": verify_cmds,
                        "verify_timeout_seconds": isolation_cfg.get("verify_timeout_seconds") or DEFAULT_VERIFY_TIMEOUT_SECONDS,
                        "auto_repair_format": isolation_cfg.get("auto_repair_format", True),
                    }
                    try:
                        save_quarantine_contract(q_dir, {
                            "format_status": format_status,
                            "delivery_summary": delivery_summary,
                            "scope_audit": scope_audit,
                            "verification_report": verification_report,
                        })
                    except OSError:
                        pass

                    if delivery_summary and delivery_summary.get("summary"):
                        step_output_preview = delivery_summary["summary"]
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
                    result_text=result["text"],
                    failover_from=failover_from,
                    format_status=format_status,
                    isolation_json=json.dumps(isolation_payload, ensure_ascii=False),
                    **usage_fields(),
                )
                final_status = "completed"
                return
        except RunCancelled:
            final_status = "cancelled"
            self._update_run(
                run_id, only_if_active=True, status="cancelled", current_action="已中止",
                finished_at=utc_now(), latency_ms=round((time.monotonic() - overall_start) * 1000),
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
                failover_from=failover_from,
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
        with self._sched_cond:
            self._closing = True
            for ev in self._cancel_events.values():
                ev.set()
            self._sched_cond.notify_all()
            subscribers = list(self._subscribers)
        for q in subscribers:
            try:
                q.put_nowait(None)
            except queue.Full:
                pass
