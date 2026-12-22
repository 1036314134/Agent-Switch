"""Launch a visible native Codex session and supervise its dispatched turn."""
from __future__ import annotations

from contextlib import ExitStack
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import time

from .codex_cli_runner import (
    _clip, _kill_process_tree, _redact_secret, build_cli_env,
    build_direct_codex_config, find_codex_command, prepare_windows_elevated_sandbox,
    PROVIDER_KEY_ENV, prepare_worker_skills, unlink_staged_skills,
)
from .codex_rollout_monitor import CodexRolloutMonitor
from .terminal_readback import finish_visible_console


def find_codex_terminal_command(explicit=None) -> list[str]:
    """Honor the Windows terminal's PATH order, including the official npm shim."""
    if explicit or os.name != "nt":
        return find_codex_command(explicit)
    dirs = [Path(p.strip('"')) for p in os.get_exec_path() if Path(p.strip('"')).is_absolute()]
    node = next((directory / "node.exe" for directory in dirs if (directory / "node.exe").is_file()), None)
    for directory in dirs:
        binary = directory / "codex.exe"
        if binary.is_file():
            return [str(binary)]
        modules = directory.parent if directory.name == ".bin" else directory / "node_modules"
        launcher = modules / "@openai" / "codex" / "bin" / "codex.js"
        if node and (directory / "codex.cmd").is_file() and launcher.is_file():
            # Call node directly. No task content is ever interpreted by cmd or PowerShell.
            return [str(node), str(launcher)]
    return find_codex_command()


def _native_launcher(prefix: list[str]) -> bool:
    name = Path(prefix[0]).name.lower()
    return name == "codex.exe" or (name == "node.exe" and Path(prefix[-1]).name == "codex.js")


def _supports_no_daemon(prefix: list[str], home: Path, env: dict[str, str]) -> bool:
    """Newer desktop builds need --no-daemon; older standalone CLIs reject it."""
    if not _native_launcher(prefix):
        return False
    try:
        result = subprocess.run([*prefix, "--help"], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, cwd=home, env=env, timeout=8,
                                creationflags=subprocess.CREATE_NO_WINDOW)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError("无法读取本机 Codex CLI 的启动选项。") from exc
    if result.returncode:
        raise RuntimeError("本机 Codex CLI 无法显示启动选项。")
    return b"--no-daemon" in result.stdout


def _remove_task_input(path: Path, original: os.stat_result):
    try:
        if os.path.samestat(original, path.stat(follow_symlinks=False)):
            path.unlink()
    except FileNotFoundError:
        pass


def _terminal_args(prefix, workspace, permission, prompt, task_dir, cleanup, no_daemon=False):
    args = [*prefix, "--disable", "plugins", "--disable", "multi_agent",
            "--no-alt-screen", "-C", str(workspace)]
    if no_daemon:
        args.append("--no-daemon")
    if permission == "full_access":
        args.append("--dangerously-bypass-approvals-and-sandbox")
    elif permission == "workspace_read":
        args.extend(["-s", "read-only"])
    else:
        args.extend(["-s", "workspace-write"])
    args.append("--")
    # Both node and the longer native vendor path it spawns must fit CreateProcessW's
    # 32,767 UTF-16 code units. Bound the inline form well below the native limit.
    command_line = subprocess.list2cmdline([*args, prompt])
    if "\x00" in prompt or len(command_line.encode("utf-16-le")) > 24000 * 2:
        if permission == "workspace_write":
            # Windows workspace sandbox users cannot read files in the private runner home.
            try:
                with tempfile.NamedTemporaryFile(dir=workspace, prefix=".agent-switch-task-",
                                                 suffix=".txt", delete=False) as staged:
                    task_file = Path(staged.name)
                    cleanup.callback(_remove_task_input, task_file, os.fstat(staged.fileno()))
                    staged.write(prompt.encode("utf-8"))
            except OSError as exc:
                raise RuntimeError("任务超过终端参数长度，且工作区无法写入临时任务文件。") from exc
        else:
            task_file = task_dir / "initial-task.txt"
            task_file.write_bytes(prompt.encode("utf-8"))
        prompt = (f'Read the complete UTF-8 task from "{task_file}" and carry it out, including its output '
                  'requirements. This temporary input is not a workspace deliverable.')
    return [*args, prompt], prompt


def run_codex_terminal_direct(
    *, base_url: str, api_key: str, model: str, effort: str, prompt: str,
    permission_mode: str, workspace_dir: str | None, timeout_seconds: int,
    cancel_event: threading.Event, closing_check, node_name: str,
    quarantine_dir: Path | None = None, runtime_root: Path | None = None,
    cpu_only: bool = False,
    codex_command: list[str] | str | None = None, host_codex_home: Path | None = None,
    skill_dirs: list[Path] | None = None,
    required_skills: list[str] | None = None,
    skill_check=None,
    on_action=None, on_step=None, on_usage=None, on_side_effect=None,
    probe_mode: bool = False,
) -> dict:
    """Run an interactive CLI in a fresh Windows console, without shell or stdio redirection."""
    if os.name != "nt":
        raise ValueError("Codex 可见终端模式需要 Windows 桌面。")
    if permission_mode not in ("workspace_read", "workspace_write", "full_access"):
        raise ValueError("Codex 可见终端仅支持工作区只读、工作区修改或完全访问。")
    if workspace_dir and not Path(workspace_dir).is_dir():
        raise ValueError("Codex 可见终端的工作目录不存在。")
    if permission_mode == "workspace_write" and not workspace_dir:
        raise ValueError("使用工作区修改模式必须提供有效的 workspace_dir。")
    if cancel_event.is_set() or closing_check():
        return {"cancelled": True}

    prefix = find_codex_terminal_command(codex_command)
    if runtime_root is not None:
        runtime_root.mkdir(parents=True, exist_ok=True)
    with (
        tempfile.TemporaryDirectory(prefix="run-", dir=runtime_root, ignore_cleanup_errors=True) as run,
        ExitStack() as cleanup,
    ):
        task_dir = Path(run).resolve()
        home = task_dir / "codex_home"
        home.mkdir()
        skills_root = home / "skills"
        cleanup.callback(unlink_staged_skills, skills_root)
        staged_skills, prompt = prepare_worker_skills(prompt, skill_dirs, required_skills, skills_root, skill_check)
        workspace = Path(workspace_dir).resolve() if workspace_dir else task_dir / "empty_workspace"
        if not workspace_dir:
            workspace.mkdir()
        elevated_sb = (
            (permission_mode == "workspace_write" or
             (permission_mode == "workspace_read" and skill_check and skill_check.required))
            and prepare_windows_elevated_sandbox(home, prefix, host_codex_home=host_codex_home)
        )
        config = build_direct_codex_config(
            base_url, model, effort, workspace=workspace, windows_elevated_sandbox=elevated_sb,
            read_only=permission_mode == "workspace_read", probe_mode=probe_mode,
        )
        # This one-task CLI must use its own session store and must not launch an updater.
        config = "check_for_update_on_startup = false\n" + config
        config += "\n[features]\ndaemon_auto_start = false\ndaemon_updates = false\n"
        (home / "config.toml").write_text(config, encoding="utf-8")
        env = build_cli_env(cpu_only=cpu_only, probe_home=task_dir if probe_mode else None)
        env["CODEX_HOME"] = str(home)
        no_daemon = _supports_no_daemon(prefix, home, env)
        env[PROVIDER_KEY_ENV] = api_key
        args, initial = _terminal_args(prefix, workspace, permission_mode,
                                       _redact_secret(prompt, api_key), task_dir, cleanup, no_daemon)
        monitor = CodexRolloutMonitor(home, initial, skill_check=skill_check)
        if cancel_event.is_set() or closing_check():
            return {"cancelled": True}
        deadline = time.monotonic() + max(1, int(timeout_seconds))
        try:
            # With no STARTF_USESTDHANDLES, Windows supplies three real console handles even
            # when Agent Switch itself is running under pythonw or its GUI-only packaged exe.
            proc = subprocess.Popen(args, cwd=workspace, env=env,
                                    creationflags=subprocess.CREATE_NEW_CONSOLE, close_fds=True)
        except OSError as exc:
            raise RuntimeError(f"无法启动 Codex 可见终端：{_redact_secret(str(exc), api_key)}") from None
        try:
            if on_action:
                on_action("终端已启动，等待 Codex 会话；如有启动确认，请在终端中处理")
            if on_step:
                skills_note = f" · Skill：{', '.join(staged_skills)}" if staged_skills else ""
                on_step("model_call", "启动 Codex 可见终端",
                        f"节点：{node_name} · 模型：{model} · {Path(prefix[0]).name} · 独立会话{skills_note}")
            last_usage = None
            while True:
                if cancel_event.is_set() or closing_check():
                    return {"cancelled": True}
                # Poll the process first so its last buffered rollout records are read after exit.
                exit_code = proc.poll()
                for kind, title in monitor.poll():
                    title = _clip(_redact_secret(title, api_key), 180)
                    if kind == "tool_call" and on_side_effect:
                        on_side_effect()
                    if on_action:
                        on_action(title)
                    if on_step:
                        on_step(kind, title, "")
                if monitor.usage and monitor.usage != last_usage:
                    last_usage = dict(monitor.usage)
                    if on_usage:
                        on_usage(last_usage)
                if cancel_event.is_set() or closing_check():
                    return {"cancelled": True}
                if monitor.status == "completed":
                    text = _redact_secret(monitor.final_text, api_key)
                    if not text.strip():
                        return {"failed": True, "usage": last_usage, "error_message": "任务已结束，未记录最终回答。"}
                    if not probe_mode and _native_launcher(prefix) and proc.poll() is None:
                        finish_visible_console(proc)
                    return {"cancelled": False, "failed": False, "text": text, "usage": last_usage,
                            "thread_id": monitor.session_id, "http_status": None}
                if monitor.status == "cancelled":
                    return {"cancelled": True}
                if monitor.status == "failed":
                    error = _clip(_redact_secret(monitor.error, api_key), 300)
                    return {"failed": True, "error_message": error, "http_status": monitor.http_status,
                            "usage": last_usage}
                if exit_code is not None and not monitor.more_pending:
                    return {"failed": True, "usage": last_usage, "http_status": None,
                            "error_message": f"Codex 终端已关闭，未记录任务回合完成（退出码 {exit_code}）。"}
                if time.monotonic() >= deadline:
                    return {"failed": True, "usage": last_usage, "http_status": None,
                            "error_message": f"Codex 终端任务执行超时（{timeout_seconds} 秒）。"}
                if not monitor.more_pending:
                    cancel_event.wait(0.2)
        finally:
            # Finalization belongs to the dispatched turn, not to a later manually typed turn.
            if proc.poll() is None:
                _kill_process_tree(proc)
