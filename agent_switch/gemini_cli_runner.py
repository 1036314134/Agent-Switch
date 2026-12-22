"""Direct Gemini CLI runner with isolated GEMINI_CLI_HOME and local JSONL event monitoring.

Runs the native `gemini` CLI binary directly against the configured upstream
Gemini API endpoint without routing through Agent Switch's local HTTP proxy or
overriding native Gemini CLI system prompts. Agent Switch only supervises the
child process lifecycle and parses stdout `stream-json` JSONL events so the
desktop monitor, MCP status tools, and completion notifications reflect live
progress and finish state.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import tempfile
import threading
import time

from .codex_cli_runner import build_cli_env, prepare_worker_skills, unlink_staged_skills
from .subagent_isolation import write_quarantine_file
from .telemetry import count


MAX_STDERR_BYTES = 256 * 1024
MAX_EVENT_LOG_BYTES = 4 * 1024 * 1024
MAX_EVENT_LINE_BYTES = 1024 * 1024
# Pass only operating-system, locale and transport settings to the provider client.
_CLI_ENV = frozenset("""
    PATH PATHEXT SYSTEMROOT WINDIR COMSPEC SYSTEMDRIVE USERPROFILE HOMEDRIVE HOMEPATH
    APPDATA LOCALAPPDATA PROGRAMDATA PROGRAMFILES PROGRAMFILES(X86) PROGRAMW6432
    TEMP TMP TMPDIR HOME LANG LC_ALL LC_CTYPE USER USERNAME
    HTTP_PROXY HTTPS_PROXY ALL_PROXY NO_PROXY SSL_CERT_FILE SSL_CERT_DIR
""".split())
_HTTP_STATUS_RE = re.compile(r"\b(400|401|403|404|405|408|409|413|422|429|500|502|503|504)\b")
_SIDE_EFFECT_TOOL_TOKENS = ("write", "edit", "replace", "delete", "remove", "shell", "command", "patch", "exec")
_SESSION_ID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
_NETWORK_ERROR = re.compile(
    r"fetch failed|stream disconnected|connection (?:reset|closed|aborted|timed out)|"
    r"socket hang up|\b(?:ECONNRESET|ETIMEDOUT|EPIPE|UND_ERR_SOCKET)\b", re.I)
_NO_RESUME = re.compile(
    r"quota|rate.?limit|resource exhausted|too many requests|no available (?:accounts|channel)|"
    r"permission|access denied|unauthorized|forbidden|token limit|无可用渠道|限流|权限", re.I)
_READ_ONLY_ERRORS = frozenset({"read_file", "google_web_search"})
_NON_MUTATING_TOOLS = _READ_ONLY_ERRORS | {
    "read_many_files", "glob", "grep_search", "search_file_content", "list_directory", "update_topic",
}
_TOOL_DENIED = re.compile(r"permission|access denied|unauthorized|forbidden|not in workspace|权限|拒绝访问", re.I)


def _clip(text: str | None, limit: int = 300) -> str:
    if not isinstance(text, str):
        return ""
    text = text.strip()
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _redact_secret(text: str, api_key: str) -> str:
    if not text or not api_key:
        return text
    return text.replace(api_key, "[REDACTED]")


def _redact_event(value, api_key: str):
    if isinstance(value, str):
        return _redact_secret(value, api_key)
    if isinstance(value, list):
        return [_redact_event(entry, api_key) for entry in value]
    if isinstance(value, dict):
        return {_redact_secret(k, api_key): _redact_event(v, api_key) for k, v in value.items()}
    return value


def normalize_gemini_base_url(base_url: str) -> str:
    """Normalize Gemini API root URL for GOOGLE_GEMINI_BASE_URL."""
    cleaned = str(base_url or "").strip().rstrip("/")
    return re.sub(r"/v1(?:beta)?$", "", cleaned)


def find_gemini_command(explicit: list[str] | str | None = None) -> list[str]:
    """Resolve the native Gemini CLI command without invoking a shell."""
    if explicit:
        parts = [explicit] if isinstance(explicit, str) else list(explicit)
        if not parts or not parts[0] or (os.name == "nt" and Path(parts[0]).suffix.lower() != ".exe"):
            raise ValueError("Gemini CLI 启动程序必须是本机可执行文件。")
        return parts

    if os.name == "nt":
        dirs = [Path(p.strip('"')) for p in os.get_exec_path() if Path(p.strip('"')).is_absolute()]
        native = next((d / "gemini.exe" for d in dirs if (d / "gemini.exe").is_file()), None)
        if native:
            return [str(native)]
        node = next((d / "node.exe" for d in dirs if (d / "node.exe").is_file()), None)
        if node:
            for directory in dirs:
                modules = directory.parent if directory.name == ".bin" else directory / "node_modules"
                for rel in (
                    Path("@google") / "gemini-cli" / "bundle" / "gemini.js",
                    Path("@google") / "gemini-cli" / "dist" / "index.js",
                ):
                    entry = modules / rel
                    if (directory / "gemini.cmd").is_file() and entry.is_file():
                        return [str(node), str(entry)]
    else:
        found = shutil.which("gemini")
        if found:
            return [found]

    raise ValueError("未找到本机 Gemini CLI（gemini）。请先安装官方 @google/gemini-cli 并加入 PATH。")


def build_direct_gemini_settings() -> dict:
    """Build minimal isolated settings.json for direct Gemini CLI execution."""
    return {
        "security": {
            "auth": {
                "selectedType": "gemini-api-key",
                "enforcedType": "gemini-api-key",
            },
            "folderTrust": {
                "enabled": False,
            },
            "blockGitExtensions": True,
        },
        "general": {
            "maxAttempts": 1,
            "retryFetchErrors": False,
            "enableAutoUpdate": False,
            "enableAutoUpdateNotification": False,
        },
        "privacy": {
            "usageStatisticsEnabled": False,
        },
        "telemetry": {
            "enabled": False,
        },
        "hooksConfig": {
            "enabled": False,
        },
        "advanced": {
            "autoConfigureMemory": False,
        },
        "mcpServers": {},
    }


def _kill_process_tree(proc: subprocess.Popen):
    if proc.poll() is not None:
        return
    if os.name == "nt":
        try:
            subprocess.run(
                [str(Path(os.environ["SystemRoot"]) / "System32" / "taskkill.exe"), "/F", "/T", "/PID", str(proc.pid)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=10,
                creationflags=subprocess.CREATE_NO_WINDOW,
                check=True,
            )
            proc.wait(timeout=3)
            return
        except (OSError, subprocess.SubprocessError):
            pass
    else:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait(timeout=3)
            return
        except (OSError, subprocess.SubprocessError):
            pass
    try:
        proc.terminate()
        proc.wait(timeout=3)
    except (OSError, subprocess.SubprocessError):
        try:
            proc.kill()
        except OSError:
            pass


def _extract_error_message(obj: dict) -> str:
    err = obj.get("error")
    if isinstance(err, dict):
        msg = err.get("message") or err.get("detail") or err.get("type") or err.get("code")
        if isinstance(msg, str) and msg.strip():
            return msg.strip()
    elif isinstance(err, str) and err.strip():
        return err.strip()
    msg = obj.get("message")
    if isinstance(msg, str) and msg.strip():
        return msg.strip()
    return ""


def _detect_http_status(*texts: str) -> int | None:
    for text in texts:
        if not text:
            continue
        match = _HTTP_STATUS_RE.search(text)
        if match:
            try:
                return int(match.group(1))
            except ValueError:
                pass
    return None


def _extract_usage(stats_obj: dict | None) -> dict | None:
    if not isinstance(stats_obj, dict):
        return None
    in_tok = count(stats_obj.get("input_tokens"))
    cached_tok = count(stats_obj.get("cached"))
    out_tok = count(stats_obj.get("output_tokens"))
    reason_tok = count(stats_obj.get("reasoning_tokens", stats_obj.get("thoughts_tokens")))
    if all(v is None for v in (in_tok, cached_tok, out_tok, reason_tok)):
        return None
    return {
        "input_tokens": in_tok or 0,
        "cached_input_tokens": cached_tok or 0,
        "output_tokens": out_tok or 0,
        "reasoning_tokens": reason_tok or 0,
    }


def _is_side_effect_tool(tool_name: str) -> bool:
    lower = str(tool_name or "").lower()
    return any(tok in lower for tok in _SIDE_EFFECT_TOOL_TOKENS)


def _can_resume_transport(message: str) -> bool:
    # Unrelated stderr diagnostics may contain HTTP codes from earlier tools.
    if _NO_RESUME.search(message):
        return False
    code = _detect_http_status(message)
    return code in (408, 502, 503, 504) if code else bool(_NETWORK_ERROR.search(message))


def _session_has_tools(home: Path, sid: str | None, tools: dict[str, tuple[str, str]], prompt: str) -> bool:
    """Match this run's explicit UUID and finished tools to a native chat journal."""
    if not sid or not _SESSION_ID.fullmatch(sid) or not any(status == "success" for _, status in tools.values()):
        return False
    try:
        # The CLI locates a journal by its eight-character suffix, then by full UUID.
        files = list((home / "tmp").glob(f"*/chats/session-*-{sid[:8]}.json*"))
        if len(files) != 1:
            return False
        path = files[0]
        if (path.suffix not in (".json", ".jsonl") or path.resolve(strict=True) != path
                or not path.is_file() or path.stat().st_nlink != 1
                or path.stat().st_size > 64 * 1024 * 1024):
            return False
        saved = {}
        original = prompt.replace("\r\n", "\n").strip()
        has_prompt = False
        with path.open("rb") as stream:
            header = json.loads(stream.readline()) if path.suffix == ".jsonl" else json.load(stream)
            if header.get("sessionId") != sid or header.get("kind") == "subagent":
                return False
            if path.suffix == ".jsonl":
                messages = (json.loads(line) for line in stream if line.strip())
            else:
                messages = header.get("messages", [])
            for msg in messages:
                if msg.get("type") == "user":
                    content = msg.get("content", "")
                    if isinstance(content, list):
                        content = "".join(part.get("text", "") for part in content)
                    if original and content.replace("\r\n", "\n").strip() == original:
                        has_prompt = True
                # A tool can appear as scheduled and later as completed in JSONL.
                if msg.get("type") != "gemini":
                    continue
                for tool in msg.get("toolCalls", []):
                    responses = (part.get("functionResponse") or {} for part in tool.get("result") or [])
                    complete = any(
                        r.get("name") == tool["name"] and r.get("id") == tool["id"] and r.get("response")
                        for r in responses)
                    saved[tool["id"]] = (tool["name"], tool["status"]) if complete else None
        return has_prompt and saved == tools
    except (OSError, ValueError, RuntimeError, TypeError, KeyError, AttributeError):
        return False


def run_gemini_cli_direct(
    *,
    base_url: str,
    api_key: str,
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
    probe_mode: bool = False,
    gemini_command: list[str] | str | None = None,
    skill_dirs: list[Path] | None = None,
    required_skills: list[str] | None = None,
    skill_check=None,
    on_action=None,
    on_step=None,
    on_usage=None,
    on_side_effect=None,
    pipeline_recovery: bool = False,
    on_progress=None,
    can_resume=None,
) -> dict:
    """Execute a direct `gemini -o stream-json` subprocess and monitor its JSONL event stream."""
    if permission_mode not in ("workspace_read", "workspace_write", "full_access"):
        raise ValueError("Gemini CLI 直连仅支持工作区只读、工作区修改或完全访问。")
    if workspace_dir and not Path(workspace_dir).is_dir():
        raise ValueError("使用该模式提供的工作目录不存在。")
    if permission_mode == "workspace_write" and not workspace_dir:
        raise ValueError("使用工作区修改模式必须提供有效的 workspace_dir。")
    if cancel_event.is_set() or closing_check():
        return {"cancelled": True}
    cmd_prefix = find_gemini_command(gemini_command)
    normalized_url = normalize_gemini_base_url(base_url)

    def _emit_action(text: str):
        if on_action:
            try:
                on_action(_clip(_redact_secret(text, api_key), 180))
            except Exception:
                pass

    def _emit_step(kind: str, title: str, detail: str = ""):
        if on_step:
            try:
                on_step(kind, _clip(_redact_secret(title, api_key), 200), _clip(_redact_secret(detail, api_key), 2000))
            except Exception:
                pass

    def _mark_side_effect():
        if on_side_effect:
            try:
                on_side_effect()
            except Exception:
                pass

    if runtime_root is not None:
        runtime_root.mkdir(parents=True, exist_ok=True)
        tmp_root = Path(tempfile.mkdtemp(prefix="run-", dir=str(runtime_root)))
    else:
        tmp_root = Path(tempfile.mkdtemp(prefix="agent-switch-gemini-cli-"))
    gemini_home = tmp_root / "gemini_home"
    gemini_dot_dir = gemini_home / ".gemini"
    skills_root = gemini_dot_dir / "skills"
    system_settings_path = tmp_root / "system_settings.json"
    try:
        gemini_dot_dir.mkdir(parents=True, exist_ok=True)
        staged_skills, prompt = prepare_worker_skills(prompt, skill_dirs, required_skills, skills_root, skill_check)
        if not workspace_dir:
            work_cwd = tmp_root / "empty_workspace"
            work_cwd.mkdir(parents=True, exist_ok=True)
        else:
            work_cwd = Path(workspace_dir)

        settings = build_direct_gemini_settings()
        copies = None
        if skill_check and skill_check.required:
            # Plan mode checks read_file against the workspace. Include only the disposable
            # copies, never the user's skill tree or CLI home. The CLI flag splits on commas.
            copies = (gemini_dot_dir / "required_reading").resolve(strict=True)
            settings["context"] = {"includeDirectories": [str(copies)]}
        settings_json = json.dumps(settings, ensure_ascii=False, indent=2)
        (gemini_dot_dir / "settings.json").write_text(settings_json, encoding="utf-8")
        # gemini.js also checks $GEMINI_CLI_HOME/settings.json for advanced.autoConfigureMemory before relaunch.
        (gemini_home / "settings.json").write_text(
            json.dumps({"advanced": {"autoConfigureMemory": False}}, ensure_ascii=False),
            encoding="utf-8",
        )
        system_settings_path.write_text(settings_json, encoding="utf-8")

        if permission_mode == "full_access":
            approval_mode = "yolo"
        elif permission_mode == "workspace_read":
            approval_mode = "plan"
        else:
            approval_mode = "auto_edit"
        cmd = [
            *cmd_prefix,
            "-m", model,
            "-o", "stream-json",
            "--skip-trust",
            "--approval-mode", approval_mode,
            "-p", "",
        ]

        env = build_cli_env(cpu_only=cpu_only, probe_home=tmp_root if probe_mode else None)
        env["GEMINI_API_KEY"] = api_key
        env["GOOGLE_GEMINI_BASE_URL"] = normalized_url
        env["GEMINI_CLI_HOME"] = str(gemini_home)
        env["GEMINI_CLI_SYSTEM_SETTINGS_PATH"] = str(system_settings_path)
        env["NO_COLOR"] = "1"
        env["PYTHONUTF8"] = "1"

        creationflags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
        _emit_action(f"启动 Gemini CLI 直连 · {node_name} ({model})")
        effort_note = f" · 备注强度：{effort}" if effort else ""
        skills_note = f" · 原生挂载 Skill：{', '.join(staged_skills)}" if staged_skills else ""
        _emit_step(
            "model_call",
            "启动 Gemini CLI 直连",
            f"节点：{node_name} · 模型：{model}{effort_note}{skills_note} · 独立 GEMINI_CLI_HOME（关闭 CLI 内置重试与钩子，无自定义提示词覆盖）",
        )

        deadline = time.monotonic() + max(15, int(timeout_seconds))
        journal_home = gemini_dot_dir.resolve()
        resume_id = None
        previous_usage = {}
        mismatched = threading.Event()
        state = {
            "progress": False,
            "journal_safe": True,
            "tool_names": {},
            "done": {},
            "skill_reads": {},
            "usage": None,
            "events": bytearray(),
        }

        def _handle_event(obj: dict):
            ev_type = str(obj.get("type") or "")
            if ev_type == "init":
                sid = obj.get("session_id")
                if resume_id and sid != resume_id:
                    mismatched.set()
                    return
                if isinstance(sid, str) and sid:
                    state["session_id"] = _redact_secret(sid, api_key)
                _emit_action(f"Gemini CLI 已连接 · {node_name} ({model})")
                return

            if ev_type in ("tool_use", "tool_result") and not state["progress"]:
                state["progress"] = True
                if on_progress:
                    try:
                        on_progress()
                    except Exception:
                        pass

            if ev_type == "message":
                if obj.get("role") == "assistant":
                    content = obj.get("content")
                    if isinstance(content, str) and content:
                        safe = _redact_secret(content, api_key)
                        if obj.get("delta"):
                            state["current_turn_parts"].append(safe)
                        else:
                            state["current_turn_parts"] = [safe]
                        _emit_action(f"Gemini CLI 输出中 · {node_name}")
                return

            if ev_type == "tool_use":
                current = "".join(state["current_turn_parts"]).strip()
                if current:
                    state["pre_tool_text"] = current
                state["current_turn_parts"].clear()
                tool_name = str(obj.get("tool_name") or obj.get("name") or "tool")
                tool_id = str(obj.get("tool_id") or "")
                if not tool_id or tool_id in state["tool_names"]:
                    state["journal_safe"] = False
                if tool_id:
                    state["tool_names"][tool_id] = tool_name
                    params = obj.get("parameters")
                    if copies and tool_name == "read_file" and isinstance(params, dict):
                        file = params.get("file_path") or params.get("path")
                        if isinstance(file, str) and Path(file).is_relative_to(copies):
                            state["skill_reads"][tool_id] = Path(file).relative_to(copies).as_posix()
                if _is_side_effect_tool(tool_name) or (pipeline_recovery and tool_name not in _NON_MUTATING_TOOLS):
                    _mark_side_effect()
                _emit_action(f"CLI 调用工具：{tool_name}")
                return

            if ev_type == "tool_result":
                tool_id = str(obj.get("tool_id") or "")
                tool_name = state["tool_names"].get(tool_id) or str(obj.get("tool_name") or "tool")
                status = str(obj.get("status") or "success")
                out_raw = obj.get("output")
                if not out_raw and isinstance(obj.get("error"), dict):
                    out_raw = obj["error"].get("message")
                # An ignored file or unsuccessful search can precede an unrelated
                # network break. Preserve the error in history, never rerun that tool.
                read_error = (obj.get("status") == "error" and tool_name in _READ_ONLY_ERRORS
                              and not _TOOL_DENIED.search(str(obj.get("error") or "") + str(out_raw or "")))
                if tool_id in state["tool_names"] and (obj.get("status") == "success" or read_error):
                    state["done"][tool_id] = (tool_name, status)
                else:
                    state["journal_safe"] = False
                reading = False
                if copies and tool_name == "read_file":
                    relative = state["skill_reads"].pop(tool_id, None)
                    # Some Gemini versions return the contents only to the model. A
                    # successful tool status alone is not evidence of reading the end.
                    observed = obj.get("status") == "success" and skill_check.observe_read(obj.get("output"))
                    if observed or (relative and (status == "success" or obj.get("output"))):
                        reading = True
                        out_raw = obj["output"] = "Skill 文件：" + (relative or "已核对回执")
                out_preview = _clip(_redact_secret(str(out_raw or ""), api_key), 600)
                detail = f"status={status}" + (f"\n{out_preview}" if out_preview else "")
                _emit_step("tool_call", "CLI 读取必需 Skill" if reading else f"CLI 工具：{tool_name}", detail)
                _emit_action(f"Gemini CLI 处理中 · {node_name}")
                return

            if ev_type == "error":
                msg = _extract_error_message(obj)
                if msg:
                    state["last_error"] = _redact_secret(msg, api_key)
                _emit_action("Gemini CLI 返回异常")
                return

            if ev_type == "result":
                status = str(obj.get("status") or "").lower()
                state["result_status"] = status
                usage = _extract_usage(obj.get("stats"))
                if usage:
                    usage = {k: v + previous_usage.get(k, 0) for k, v in usage.items()}
                    state["usage"] = usage
                    if on_usage:
                        try:
                            on_usage(usage)
                        except Exception:
                            pass
                if status == "error":
                    msg = _extract_error_message(obj)
                    if msg:
                        state["last_error"] = _redact_secret(msg, api_key)
                    _emit_action("Gemini CLI 返回异常")
                else:
                    _emit_action("Gemini CLI 回答完成，正在汇总…")

        def _read_stdout():
            assert proc.stdout is not None
            try:
                while raw_line := proc.stdout.readline(MAX_EVENT_LINE_BYTES + 1):
                    if len(raw_line) > MAX_EVENT_LINE_BYTES:
                        state["journal_safe"] = False
                        while raw_line and not raw_line.endswith(b"\n"):
                            raw_line = proc.stdout.readline(MAX_EVENT_LINE_BYTES + 1)
                        continue
                    try:
                        parsed = json.loads(raw_line)
                        if not isinstance(parsed, dict):
                            continue
                        _handle_event(parsed)
                        if quarantine_dir is not None and len(state["events"]) < MAX_EVENT_LOG_BYTES:
                            safe_event = _redact_event(parsed, api_key)
                            safe_line = json.dumps(safe_event, ensure_ascii=False).encode("utf-8", errors="replace") + b"\n"
                            if len(safe_line) <= MAX_EVENT_LOG_BYTES - len(state["events"]):
                                state["events"].extend(safe_line)
                    except (ValueError, OverflowError, RecursionError):
                        continue
            except (OSError, ValueError):
                pass
            finally:
                try:
                    proc.stdout.close()
                except OSError:
                    pass

        def _read_stderr():
            assert proc.stderr is not None
            try:
                while True:
                    chunk = proc.stderr.read(4096)
                    if not chunk:
                        break
                    remaining = MAX_STDERR_BYTES + 1 - len(state["stderr"])
                    if remaining > 0:
                        state["stderr"].extend(chunk[:remaining])
            except OSError:
                pass
            finally:
                try:
                    proc.stderr.close()
                except OSError:
                    pass

        def _write_stdin():
            assert proc.stdin is not None
            try:
                with proc.stdin as stream:
                    stream.write(prompt.encode("utf-8"))
            except (OSError, ValueError):
                pass

        while True:
            if cancel_event.is_set() or closing_check():
                return {"cancelled": True}
            state.update(session_id=None, current_turn_parts=[], pre_tool_text="", last_error="",
                         result_status=None, stderr=bytearray())
            try:
                proc = subprocess.Popen(
                    cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                    cwd=str(work_cwd), env=env, creationflags=creationflags, start_new_session=os.name != "nt",
                )
            except OSError as exc:
                raise RuntimeError(f"无法启动本机 Gemini CLI：{_redact_secret(str(exc), api_key)}") from None
            workers = [threading.Thread(target=target, daemon=True) for target in (_read_stdout, _read_stderr, _write_stdin)]
            for worker in workers:
                worker.start()
            cancelled = timed_out = False
            try:
                while proc.poll() is None and not mismatched.is_set():
                    if cancel_event.is_set() or closing_check():
                        cancelled = True
                        break
                    if time.monotonic() > deadline:
                        timed_out = True
                        break
                    cancel_event.wait(timeout=0.2)
            finally:
                if proc.poll() is None:
                    _kill_process_tree(proc)
                for worker in workers:
                    worker.join(timeout=2)
            if cancelled or cancel_event.is_set() or closing_check():
                return {"cancelled": True}
            if len(state["stderr"]) > MAX_STDERR_BYTES:
                stderr_text = "Gemini CLI 标准错误输出超过大小限制。"
            else:
                stderr_text = _redact_secret(state["stderr"].decode("utf-8", errors="replace"), api_key).strip()
            raw_err = state["last_error"] or (stderr_text.splitlines()[-1] if stderr_text else "")
            if (not pipeline_recovery or resume_id or timed_out or state["result_status"] == "success"
                    or any(worker.is_alive() for worker in workers) or not _can_resume_transport(raw_err)
                    or not state["journal_safe"] or state["done"].keys() != state["tool_names"].keys()
                    or not _session_has_tools(journal_home, state["session_id"], state["done"], prompt)
                    or (can_resume is not None and not can_resume()) or time.monotonic() >= deadline):
                break
            # Reuse only the explicit native session. Never send the original task twice.
            resume_id = state["session_id"]
            cmd.extend(["--resume", resume_id])
            previous_usage = state["usage"] or {}
            prompt = ("上次连接中断。请根据本会话已有记录和工具结果，从中断处继续原任务。"
                      "保留原有权限和交付要求，先核对已完成的操作，切勿重复写入或启动作业。")
            _emit_step("retry", "Gemini CLI 原会话续接", "网络连接中断，沿用本次会话及剩余时间，仅尝试一次。")

        cli_events_path = None
        cli_stderr_path = None
        if quarantine_dir is not None:
            try:
                if state["events"]:
                    cli_events_path = write_quarantine_file(quarantine_dir, "gemini_events.jsonl", state["events"])
                if stderr_text:
                    cli_stderr_path = write_quarantine_file(quarantine_dir, "gemini_stderr.log", stderr_text + "\n")
            except OSError:
                pass

        if timed_out:
            return {
                "failed": True,
                "error_message": f"Gemini CLI 执行超时（超过 {timeout_seconds} 秒），已终止子进程。",
                "http_status": None,
                "usage": state["usage"],
                "cli_events_path": cli_events_path,
                "cli_stderr_path": cli_stderr_path,
            }
        if any(worker.is_alive() for worker in workers):
            return {
                "failed": True,
                "error_message": "Gemini CLI 输出管道未关闭。",
                "usage": state["usage"],
                "cli_events_path": cli_events_path,
                "cli_stderr_path": cli_stderr_path,
            }

        if resume_id and (mismatched.is_set() or state["session_id"] != resume_id):
            return {"failed": True, "error_message": "Gemini CLI 未确认原会话，已停止续接。", "usage": state["usage"]}
        rc = proc.returncode
        if rc != 0 or state["result_status"] != "success":
            http_status = _detect_http_status(state["last_error"], stderr_text)
            detail = _clip(_redact_secret(raw_err, api_key), 300) if raw_err else (
                "没有收到完成事件" if rc == 0 else f"退出码 {rc}"
            )
            prefix = f"Gemini CLI 返回失败（HTTP {http_status}）" if http_status else f"Gemini CLI 返回失败（exit={rc}）"
            return {
                "failed": True,
                "error_message": f"{prefix}：{detail}",
                "http_status": http_status,
                "usage": state["usage"],
            }

        final_text = "".join(state["current_turn_parts"]).strip() or state["pre_tool_text"].strip()
        if not final_text:
            return {"failed": True, "error_message": "Gemini CLI 没有返回最终回答。", "usage": state["usage"]}
        if len(final_text.encode("utf-8")) > MAX_EVENT_LINE_BYTES:
            return {"failed": True, "error_message": "Gemini CLI 最终回答超过大小限制。", "usage": state["usage"]}

        if cancel_event.is_set() or closing_check():
            return {"cancelled": True}
        return {
            "cancelled": False,
            "failed": False,
            "text": final_text,
            "http_status": 200,
            "usage": state["usage"],
            "session_id": state["session_id"],
            "cli_events_path": cli_events_path,
            "cli_stderr_path": cli_stderr_path,
        }
    finally:
        unlink_staged_skills(skills_root)
        for attempt in range(2):
            try:
                shutil.rmtree(tmp_root, ignore_errors=(attempt == 1))
                break
            except OSError:
                time.sleep(0.2)
