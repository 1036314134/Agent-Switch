"""Direct Codex CLI runner with isolated CODEX_HOME and local JSONL event monitoring.

Runs the native `codex exec` binary directly against the configured upstream
Responses endpoint without routing through Agent Switch's local HTTP proxy or
writing a custom `model_catalog_json` (preserving native Codex instructions).
Agent Switch only supervises the child process lifecycle and parses stdout
JSONL progress events so the desktop monitor, MCP status tools, and completion
notifications reflect live progress and finish state.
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
import tomllib
import urllib.parse
import urllib.request

import tomlkit

from .app_nodes import find_codex_app_command
from .storage import atomic_write
from .subagent_isolation import write_quarantine_file
from .telemetry import count


MAX_STDERR_BYTES = 256 * 1024
MAX_EVENT_LOG_BYTES = 4 * 1024 * 1024
MAX_EVENT_LINE_BYTES = 1024 * 1024
CODEX_NATIVE_MAX_RETRIES = 5
PROVIDER_KEY_ENV = "AGENT_SWITCH_CODEX_PROVIDER_KEY"
# Pass only operating-system, locale and transport settings to the provider client.
_CLI_ENV = frozenset("""
    PATH PATHEXT SYSTEMROOT WINDIR COMSPEC SYSTEMDRIVE USERPROFILE HOMEDRIVE HOMEPATH
    APPDATA LOCALAPPDATA PROGRAMDATA PROGRAMFILES PROGRAMFILES(X86) PROGRAMW6432
    TEMP TMP TMPDIR HOME LANG LC_ALL LC_CTYPE USER USERNAME
    HTTP_PROXY HTTPS_PROXY ALL_PROXY NO_PROXY SSL_CERT_FILE SSL_CERT_DIR
""".split())
CODEX_CLI_EFFORTS = frozenset({"none", "minimal", "low", "medium", "high", "xhigh"})
_HTTP_STATUS_RE = re.compile(r"\b(400|401|403|404|405|408|409|413|422|429|500|502|503|504)\b")
_RETRY_NOTICE_RE = re.compile(r"(?:reconnecting|retrying\s+sampling\s+request|\b[1-9]\d*/[1-9]\d*\b)", re.I)
_DISCONNECT_RE = re.compile(
    r"stream (?:disconnected|closed|ended|interrupted)|error sending request|connection (?:reset|closed|aborted)"
    r"|broken pipe|unexpected eof|timed out (?:waiting|reading)|timeout waiting for", re.I,
)
_SKILL_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
BLOCKED_SUBAGENT_SKILLS = frozenset({
    "chatgpt-app-delegate",
    "agent-switch-subagents",
    "research-iteration",
    "devin-cli",
    "upload-secrets",
    "hi-i-m-devin",
    "declarative-repo-setup",
})


def _parse_skill_frontmatter(skill_md: Path) -> tuple[str, str]:
    try:
        raw = skill_md.read_text(encoding="utf-8-sig", errors="replace")[:16384]
    except OSError:
        return "", ""
    lines = raw.splitlines()
    if not lines or lines[0].strip() != "---":
        return "", ""
    end_idx = next((i for i in range(1, min(len(lines), 80)) if lines[i].strip() == "---"), None)
    if end_idx is None:
        return "", ""
    name_val = ""
    desc_parts: list[str] = []
    in_desc = False
    for line in lines[1:end_idx]:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if in_desc:
            if line[:1] in (" ", "\t"):
                desc_parts.append(stripped)
                continue
            in_desc = False
        if ":" not in line or line[:1] in (" ", "\t"):
            continue
        key, _, rest = line.partition(":")
        key = key.strip().lower()
        val = rest.strip().strip('"').strip("'")
        if key == "name":
            name_val = val
        elif key == "description":
            if val in ("|", ">", "|-", ">-"):
                in_desc = True
            else:
                desc_parts.append(val)
                in_desc = True
    return name_val, re.sub(r"\s+", " ", " ".join(desc_parts)).strip()


def discover_host_skills(*skill_roots: Path | None) -> list[dict]:
    """Discover non-delegation host skills from official CLI skill directories."""
    seen: set[str] = set()
    items: list[dict] = []
    for root in skill_roots:
        if root is None:
            continue
        try:
            resolved_root = Path(root).expanduser().resolve()
        except OSError:
            continue
        if not resolved_root.is_dir():
            continue
        try:
            children = sorted(resolved_root.iterdir(), key=lambda p: p.name.lower())
        except OSError:
            continue
        for entry in children:
            folder_name = entry.name
            if folder_name.startswith(".") or not _SKILL_NAME_RE.fullmatch(folder_name):
                continue
            low = folder_name.lower()
            if low in BLOCKED_SUBAGENT_SKILLS or low in seen:
                continue
            skill_md = entry / "SKILL.md"
            if not entry.is_dir() or not skill_md.is_file():
                continue
            fm_name, fm_desc = _parse_skill_frontmatter(skill_md)
            seen.add(low)
            items.append({
                "name": folder_name,
                "title": fm_name or folder_name,
                "description": _clip(fm_desc, 220),
                "path": str(entry),
            })
    return items


def _usable_skill(src: Path) -> bool:
    return bool(_SKILL_NAME_RE.fullmatch(src.name) and src.name.lower() not in BLOCKED_SUBAGENT_SKILLS
                and (src / "SKILL.md").is_file())


def with_skill_guidance(prompt: str, names: list[str], required: list[str]) -> str:
    """Mention only selected native skills, without copying their paths or contents into the prompt."""
    missing = [name for name in required if name not in names]
    if missing:
        raise ValueError("当前客户端无法使用任务要求的本地技能 " + "、".join(missing) + "，请检查安装目录或更换节点。")
    optional = [name for name in names if name not in required]
    if not optional:
        return prompt
    return prompt + "\n\n请在本次任务和已授权范围内按需使用本地技能 " + "、".join(optional) + "。"


def stage_native_skills(skill_dirs: list[Path] | None, target_skills_root: Path) -> list[str]:
    """Mount selected host skills into an isolated CLI home's native skills/ folder without copying large assets."""
    if not skill_dirs:
        return []
    target_skills_root.mkdir(parents=True, exist_ok=True)
    staged: list[str] = []
    for raw_src in skill_dirs:
        src = Path(raw_src)
        name = src.name
        if not _usable_skill(src):
            continue
        dst = target_skills_root / name
        if dst.exists() or dst.is_symlink():
            continue
        mounted = False
        if os.name == "nt":
            try:
                import _winapi
                _winapi.CreateJunction(str(src.resolve()), str(dst))
                mounted = True
            except OSError:
                mounted = False
        else:
            try:
                dst.symlink_to(src.resolve(), target_is_directory=True)
                mounted = True
            except OSError:
                mounted = False
        if not mounted:
            shutil.copytree(
                src,
                dst,
                symlinks=False,
                ignore_dangling_symlinks=True,
                ignore=shutil.ignore_patterns("__pycache__", ".git", "node_modules", ".venv", ".pytest_cache"),
            )
        if (dst / "SKILL.md").is_file():
            staged.append(name)
    return staged


def prepare_worker_skills(prompt, skill_dirs, required_skills, root, skill_check=None, *, app_home=None):
    if app_home is None:
        staged = stage_native_skills(skill_dirs, root)
    else:
        # The App's login home must remain untouched. Only its own skills are eligible.
        native_root = (Path(app_home) / "skills").resolve()
        staged = [src.name for src in skill_dirs or []
                  if src.parent.resolve() == native_root and _usable_skill(src)]
    if required_skills is not None:
        prompt = with_skill_guidance(prompt, staged, required_skills)
    if skill_check:
        # The native skills directory may contain junctions into the user's installation.
        copies = root.parent / "required_reading"
        for src in skill_dirs or []:
            if src.name in staged and src.name in skill_check.required:
                skill_check.copy_skill(src, copies / src.name)
        prompt = skill_check.prompt(prompt, copies, staged)
    return staged, prompt


def unlink_staged_skills(target_skills_root: Path):
    """Safely detach junction/symlink skill mounts before temporary directory cleanup."""
    if not target_skills_root.exists() and not target_skills_root.is_symlink():
        return
    try:
        entries = list(target_skills_root.iterdir())
    except OSError:
        return
    for entry in entries:
        try:
            if entry.is_symlink() or (hasattr(os.path, "isjunction") and os.path.isjunction(entry)):
                if os.name == "nt" and not entry.is_symlink():
                    os.rmdir(entry)
                else:
                    entry.unlink()
        except OSError:
            pass


def normalize_codex_cli_effort(effort: str | None) -> str:
    """Normalize reasoning effort to values accepted by Codex CLI."""
    val = str(effort or "").strip().lower()
    if not val:
        return ""
    if val in CODEX_CLI_EFFORTS:
        return val
    if val in ("max", "ultra"):
        return "xhigh"
    return ""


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


def find_codex_command(explicit: list[str] | str | None = None) -> list[str]:
    """Resolve the native Codex CLI command without invoking a shell."""
    if explicit:
        parts = [explicit] if isinstance(explicit, str) else list(explicit)
        if not parts or not parts[0] or (os.name == "nt" and Path(parts[0]).suffix.lower() != ".exe"):
            raise ValueError("Codex CLI 启动程序必须是本机可执行文件。")
        return parts

    if os.name == "nt":
        dirs = [Path(p.strip('"')) for p in os.get_exec_path() if Path(p.strip('"')).is_absolute()]
        native = next((d / "codex.exe" for d in dirs if (d / "codex.exe").is_file()), None)
        if native:
            return [str(native)]
        node = next((d / "node.exe" for d in dirs if (d / "node.exe").is_file()), None)
        if node:
            for directory in dirs:
                modules = directory.parent if directory.name == ".bin" else directory / "node_modules"
                entry = modules / "@openai" / "codex" / "bin" / "codex.js"
                if (directory / "codex.cmd").is_file() and entry.is_file():
                    return [str(node), str(entry)]
    else:
        found = shutil.which("codex")
        if found:
            return [found]

    raise ValueError("未找到本机 Codex CLI（codex）。请先安装官方 Codex CLI 并加入 PATH。")


def build_cli_env(*, cpu_only: bool = False, probe_home: Path | None = None) -> dict[str, str]:
    """Build sanitized child environment with Windows system proxy fallback and loopback bypass."""
    env = {k: v for k, v in os.environ.items() if k.upper() in _CLI_ENV}
    if cpu_only:
        env.update(CUDA_VISIBLE_DEVICES="-1", HIP_VISIBLE_DEVICES="-1", ROCR_VISIBLE_DEVICES="-1")
    if probe_home is not None:
        # Only the parent contacts the provider. Keep CLI state, credentials and proxy settings isolated.
        root = probe_home.resolve()
        for name in list(env):
            if name.upper().endswith("_PROXY") or name.upper() in ("SSL_CERT_FILE", "SSL_CERT_DIR"):
                env.pop(name)
        for name in ("USERPROFILE", "HOME", "APPDATA", "LOCALAPPDATA", "TEMP", "TMP", "TMPDIR"):
            env[name] = str(root)
        if os.name == "nt":
            env.update(HOMEDRIVE=root.drive, HOMEPATH=str(root)[len(root.drive):])
        env.update(HTTP_PROXY="http://127.0.0.1:1", HTTPS_PROXY="http://127.0.0.1:1",
                   ALL_PROXY="http://127.0.0.1:1", NO_PROXY="127.0.0.1,localhost,::1")
        return env
    upper_keys = {k.upper() for k in env}
    if not (upper_keys & {"HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"}):
        try:
            sys_proxies = urllib.request.getproxies()
        except Exception:
            sys_proxies = {}
        for scheme, env_name in (("http", "HTTP_PROXY"), ("https", "HTTPS_PROXY")):
            raw_proxy = sys_proxies.get(scheme)
            if not isinstance(raw_proxy, str) or not raw_proxy.strip():
                continue
            candidate = raw_proxy.strip()
            if "://" not in candidate:
                candidate = "http://" + candidate
            try:
                parts = urllib.parse.urlsplit(candidate)
            except ValueError:
                continue
            if (parts.scheme in ("http", "https") and parts.hostname
                    and parts.username is None and parts.password is None
                    and not any(ch.isspace() for ch in candidate)):
                env[env_name] = parts.geturl()
                upper_keys.add(env_name)
    if (upper_keys & {"HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"}) and "NO_PROXY" not in upper_keys:
        env["NO_PROXY"] = "127.0.0.1,localhost,::1"
    return env


def _is_native_codex_launcher(prefix: list[str]) -> bool:
    if not prefix:
        return False
    first = Path(prefix[0]).name.lower()
    if first in ("codex", "codex.exe"):
        return True
    return first in ("node", "node.exe") and len(prefix) >= 2 and Path(prefix[-1]).name.lower() == "codex.js"


def prepare_windows_elevated_sandbox(
    codex_home: Path,
    cmd_prefix: list[str],
    *,
    host_codex_home: Path | None = None,
    allow_custom_launcher: bool = False,
) -> bool:
    """Mount host Windows Codex sandbox runner into an isolated CODEX_HOME without sharing auth or config."""
    if os.name != "nt":
        return False
    if not allow_custom_launcher and not _is_native_codex_launcher(cmd_prefix):
        return False
    src_home = Path(host_codex_home) if host_codex_home is not None else Path(
        os.environ.get("CODEX_HOME") or (Path.home() / ".codex")
    )
    created_dirs = []
    try:
        src_home = src_home.expanduser().resolve()
        if src_home == codex_home.resolve():
            return False
        host_cfg_path = src_home / "config.toml"
        if not host_cfg_path.is_file():
            return False
        host_cfg = tomllib.loads(host_cfg_path.read_text(encoding="utf-8-sig"))
        win_cfg = host_cfg.get("windows")
        if not isinstance(win_cfg, dict) or win_cfg.get("sandbox") != "elevated":
            return False
        src_bin = src_home / ".sandbox-bin"
        src_secrets = src_home / ".sandbox-secrets"
        src_marker = src_home / ".sandbox" / "setup_marker.json"
        if not (src_bin / "codex-command-runner.exe").is_file():
            return False
        if not (src_secrets / "sandbox_users.json").is_file() or not src_marker.is_file():
            return False

        import _winapi
        dst_bin = codex_home / ".sandbox-bin"
        dst_secrets = codex_home / ".sandbox-secrets"
        dst_sandbox = codex_home / ".sandbox"
        for source, target in ((src_bin, dst_bin), (src_secrets, dst_secrets)):
            if os.path.lexists(target):
                raise FileExistsError(target)
            _winapi.CreateJunction(str(source), str(target))
            created_dirs.append(target)
        try:
            dst_sandbox.mkdir()
        except FileExistsError:
            if not dst_sandbox.is_dir():
                raise
        else:
            created_dirs.append(dst_sandbox)

        icacls = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "icacls.exe"
        if icacls.is_file():
            for target, grant in ((codex_home, "CodexSandboxUsers:(OI)(CI)(RX)"),
                                  (dst_sandbox, "CodexSandboxUsers:(OI)(CI)(M)")):
                res = subprocess.run(
                    [str(icacls), str(target), "/grant", grant],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=8,
                    creationflags=subprocess.CREATE_NO_WINDOW,
                )
                if res.returncode != 0:
                    raise OSError(f"icacls exited with {res.returncode}")
        atomic_write(dst_sandbox / "setup_marker.json", src_marker.read_bytes())
        return True
    except Exception:
        for directory in reversed(created_dirs):
            try:
                os.rmdir(directory)
            except OSError:
                pass
        return False


def build_direct_codex_config(
    base_url: str,
    model: str,
    effort: str = "",
    *,
    workspace: Path | None = None,
    windows_elevated_sandbox: bool = False,
    read_only: bool = False,
    probe_mode: bool = False,
) -> str:
    """Build a minimal direct-connection config.toml with no model_catalog_json."""
    norm_effort = normalize_codex_cli_effort(effort)
    doc = tomlkit.document()
    doc["model_provider"] = "custom"
    doc["model"] = model
    doc["approval_policy"] = "never"
    doc["shell_environment_policy"] = {"exclude": [PROVIDER_KEY_ENV]}
    if workspace is not None:
        # Project-local Codex configs must not replace the selected provider or credential policy.
        cwd = workspace.resolve()
        repo = next((directory for directory in (cwd, *cwd.parents) if (directory / ".git").exists()), cwd)
        doc["projects"] = {str(directory): {"trust_level": "untrusted"} for directory in (cwd, repo)}
    if norm_effort:
        doc["model_reasoning_effort"] = norm_effort
    if windows_elevated_sandbox:
        doc["windows"] = {"sandbox": "elevated"}
        if not read_only:
            doc["sandbox_workspace_write"] = {"network_access": True}
    providers = tomlkit.table(is_super_table=True)
    custom = tomlkit.table()
    custom["name"] = "custom"
    custom["base_url"] = base_url
    custom["wire_api"] = "responses"
    custom["env_key"] = PROVIDER_KEY_ENV
    custom["request_max_retries"] = 0 if probe_mode else CODEX_NATIVE_MAX_RETRIES
    custom["stream_max_retries"] = 0 if probe_mode else CODEX_NATIVE_MAX_RETRIES
    custom["supports_websockets"] = False
    custom["requires_openai_auth"] = False
    providers["custom"] = custom
    doc["model_providers"] = providers
    return doc.as_string()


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


def _extract_item_text(item: dict) -> str:
    text = item.get("text")
    if isinstance(text, str) and text.strip():
        return text
    content = item.get("content")
    if isinstance(content, str) and content.strip():
        return content
    if isinstance(content, list):
        parts = []
        for entry in content:
            if isinstance(entry, dict):
                val = entry.get("text") or entry.get("output_text")
                if isinstance(val, str) and val:
                    parts.append(val)
            elif isinstance(entry, str) and entry:
                parts.append(entry)
        return "".join(parts)
    return ""


def _extract_error_message(obj: dict) -> str:
    err = obj.get("error")
    if isinstance(err, dict):
        msg = err.get("message") or err.get("detail") or err.get("code")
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


def _extract_usage(usage_obj: dict | None) -> dict | None:
    if not isinstance(usage_obj, dict):
        return None
    details_in = usage_obj.get("input_tokens_details") if isinstance(usage_obj.get("input_tokens_details"), dict) else {}
    details_out = usage_obj.get("output_tokens_details") if isinstance(usage_obj.get("output_tokens_details"), dict) else {}
    in_tok = count(usage_obj.get("input_tokens", usage_obj.get("prompt_tokens")))
    cached_tok = count(usage_obj.get("cached_input_tokens", details_in.get("cached_tokens")))
    out_tok = count(usage_obj.get("output_tokens", usage_obj.get("completion_tokens")))
    reason_tok = count(usage_obj.get("reasoning_tokens", details_out.get("reasoning_tokens")))
    if all(v is None for v in (in_tok, cached_tok, out_tok, reason_tok)):
        return None
    return {
        "input_tokens": in_tok or 0,
        "cached_input_tokens": cached_tok or 0,
        "output_tokens": out_tok or 0,
        "reasoning_tokens": reason_tok or 0,
    }


def _describe_file_changes(item: dict) -> str:
    changes = item.get("changes")
    if isinstance(changes, list) and changes:
        paths = []
        for change in changes[:10]:
            if isinstance(change, dict) and change.get("path"):
                kind = change.get("kind") or "edit"
                paths.append(f"{kind}:{change['path']}")
            elif isinstance(change, str):
                paths.append(change)
        if paths:
            suffix = f" 等 {len(changes)} 个文件" if len(changes) > len(paths) else ""
            return ", ".join(paths) + suffix
    path = item.get("path")
    if isinstance(path, str) and path:
        return path
    return "工作区文件已更新"


def _plain_skill_read(command: str, copies: set[str]) -> bool:
    """Recognize a single literal read of a staged copy. Pipelines and scripts stay unclassified."""
    if not copies:
        return False
    wrapper = re.fullmatch(r'"([^"]+)" -NoProfile -Command "([^"]+)"', command, re.I)
    if wrapper:
        shell = Path(wrapper[1])
        if shell.name.lower() not in ("powershell.exe", "pwsh.exe") or not shell.is_absolute():
            return False
        if shell != Path(shutil.which(shell.name) or ""):
            return False
        command = wrapper[2]
    flags = r"(?: +-(?:Raw|Encoding +UTF-?8))*"
    match = re.fullmatch(r"Get-Content" + flags + r" +(?:-LiteralPath +)?'([^'\r\n]+)'" + flags, command, re.I)
    # The Windows JSON renderer can double the separators inside a displayed command.
    return bool(match and match[1].replace("\\\\", "\\") in copies)


def _resumable_error(message: str, status: int | None, task_progress: bool) -> bool:
    if re.search(r"permission|denied|unauthorized|invalid (?:api|request)|quota|insufficient|concurrency limit|"
                 r"context (?:length|window)|no available (?:channel|accounts)|model not found", message, re.I):
        return False
    if status in (429, 500, 502, 503, 504):
        # A busy provider before substantive work is a routing problem.
        return task_progress
    return status == 408 or (status is None and bool(_DISCONNECT_RE.search(message)))


def _saved_turn(home: Path, tid: str | None, workspace: Path, prompt: str, config: str, completed: int) -> bool:
    """Require this isolated run's UUID, request and tool output. Never use the latest session."""
    if not tid or not re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", tid):
        return False
    try:
        config_path = home / "config.toml"
        if (home.resolve() != home.parent.resolve() / home.name or config_path.is_symlink()
                or config_path.read_text(encoding="utf-8") != config):
            return False
        sessions = home / "sessions"
        if sessions.resolve(strict=True) != home.resolve() / "sessions":
            return False
        path, = sessions.glob(f"????/??/??/rollout-*-{tid}.jsonl")
        if path.resolve(strict=True) != sessions.resolve() / path.relative_to(sessions):
            return False
        with path.open("rb") as stream:
            meta = json.loads(stream.readline(MAX_EVENT_LINE_BYTES))
            data = meta["payload"]
            if (meta["type"] != "session_meta" or data["id"] != tid or data["source"] != "exec"
                    or data["model_provider"] != "custom" or Path(data["cwd"]).resolve() != workspace.resolve()):
                return False
            request_seen = False
            outputs = 0
            pending = set()
            while line := stream.readline(MAX_EVENT_LINE_BYTES + 1):
                if len(line) > MAX_EVENT_LINE_BYTES:
                    return False
                item = json.loads(line)
                if item["type"] != "response_item":
                    continue
                payload = item["payload"]
                if payload.get("role") == "user" and any(
                    isinstance(part, dict) and part.get("text", "").strip() == prompt.strip()
                    for part in payload.get("content", [])
                ):
                    request_seen = True
                if payload["type"] in ("function_call", "custom_tool_call"):
                    if not request_seen or not payload.get("call_id"):
                        return False
                    pending.add(payload["call_id"])
                elif payload["type"] in ("function_call_output", "custom_tool_call_output"):
                    if payload.get("output") is None:
                        return False
                    pending.remove(payload["call_id"])
                    outputs += 1
            return request_seen and outputs >= completed > 0 and not pending
    except (OSError, KeyError, ValueError, AttributeError, TypeError, RecursionError, RuntimeError):
        return False


def run_codex_cli_direct(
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
    codex_command: list[str] | str | None = None,
    host_codex_home: Path | None = None,
    use_app_login: bool = False,
    app_windows_sandbox: str = "",
    app_auth_store: str = "file",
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
    """Execute a direct `codex exec` subprocess and monitor its JSONL event stream."""
    if permission_mode not in ("workspace_read", "workspace_write", "full_access"):
        raise ValueError("Codex CLI 直连仅支持工作区只读、工作区修改或完全访问。")
    if workspace_dir and not Path(workspace_dir).is_dir():
        raise ValueError("使用该模式提供的工作目录不存在。")
    if permission_mode == "workspace_write" and not workspace_dir:
        raise ValueError("使用工作区修改模式必须提供有效的 workspace_dir。")
    if cancel_event.is_set() or closing_check():
        return {"cancelled": True}
    if use_app_login and not codex_command:
        raise ValueError("未找到 Codex App 自带的 codex 执行程序。")
    cmd_prefix = find_codex_command(codex_command)
    if use_app_login and (not host_codex_home or not Path(host_codex_home).is_dir()):
        raise ValueError("未找到 Codex App 的登录目录。")
    norm_effort = effort if use_app_login else normalize_codex_cli_effort(effort)
    recover = pipeline_recovery and not use_app_login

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
        tmp_root = Path(tempfile.mkdtemp(prefix="agent-switch-codex-cli-"))
    codex_home = tmp_root / "codex_home"
    skills_root = codex_home / "skills"
    config_path = codex_home / "config.toml"
    try:
        if not workspace_dir:
            work_cwd = tmp_root / "empty_workspace"
            work_cwd.mkdir(parents=True, exist_ok=True)
        else:
            work_cwd = Path(workspace_dir)
        staged_skills, prompt = prepare_worker_skills(
            prompt, skill_dirs, required_skills, skills_root, skill_check,
            app_home=host_codex_home if use_app_login else None)
        if not use_app_login:
            codex_home.mkdir(parents=True, exist_ok=True)
            # On Windows a bare -s read-only can refuse even Get-Content. Reuse
            # the installed sandbox runner, keeping the CLI's read-only policy.
            elevated_sb = (
                (permission_mode == "workspace_write" or
                 (permission_mode == "workspace_read" and skill_check and skill_check.required))
                and prepare_windows_elevated_sandbox(codex_home, cmd_prefix, host_codex_home=host_codex_home)
            )
            config_text = build_direct_codex_config(
                base_url, model, norm_effort, workspace=work_cwd, windows_elevated_sandbox=elevated_sb,
                read_only=permission_mode == "workspace_read", probe_mode=probe_mode,
            )
            config_path.write_text(config_text, encoding="utf-8")
        last_msg_path = tmp_root / "last_message.md"
        copies = {str(codex_home / "required_reading" / name) for name in skill_check.receipts} if (
            (recover or on_progress) and skill_check and skill_check.required
        ) else set()

        cmd = [
            "exec",
            "--json",
            "--color", "never",
            *([] if recover else ["--ephemeral"]),
            "--skip-git-repo-check",
            "--disable", "plugins",
            "--disable", "multi_agent",
            "-o", str(last_msg_path),
            "-C", str(work_cwd),
        ]
        if not use_app_login or model != "app-default":
            cmd.extend(["-m", model])
        if use_app_login:
            # Native exec still authenticates through CODEX_HOME. Never modify the App's
            # config, mount junctions into it or load its MCP registration recursively.
            cmd.extend(["--ignore-user-config", "-c", 'approval_policy="never"'])
            if app_auth_store in {"keyring", "auto"}:
                cmd.extend(["-c", f"cli_auth_credentials_store={json.dumps(app_auth_store)}"])
            if permission_mode != "full_access" and app_windows_sandbox in {"elevated", "unelevated"}:
                cmd.extend(["-c", f"windows.sandbox={json.dumps(app_windows_sandbox)}"])
        if norm_effort:
            cmd.extend(["-c", f"model_reasoning_effort={json.dumps(norm_effort)}"])
        if permission_mode == "full_access":
            cmd.append("--dangerously-bypass-approvals-and-sandbox")
        elif permission_mode == "workspace_read":
            cmd.extend(["-s", "read-only"])
        else:
            cmd.extend(["-s", "workspace-write"])
        cmd.append("-")

        env = build_cli_env(cpu_only=cpu_only, probe_home=tmp_root if probe_mode else None)
        if not use_app_login:
            env[PROVIDER_KEY_ENV] = api_key
        env["CODEX_HOME"] = str(host_codex_home if use_app_login else codex_home)
        env["NO_COLOR"] = "1"
        env["PYTHONUTF8"] = "1"

        creationflags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
        _emit_action(f"启动 Codex CLI 直连 · {node_name} ({model})")
        effort_note = ""
        if norm_effort:
            effort_note = f" · 强度：{norm_effort}" + (f"（由 {effort} 兼容映射）" if effort and effort.strip().lower() != norm_effort else "")
        skills_note = f" · 原生 Skill：{', '.join(staged_skills)}" if staged_skills else ""
        _emit_step(
            "model_call",
            "启动 Codex CLI 直连",
            f"节点：{node_name} · 模型：{model}{effort_note}{skills_note} · " + (
                "复用 App 登录，使用原生临时会话" if use_app_login else
                f"原生重试上限：{CODEX_NATIVE_MAX_RETRIES} 次 · 独立 CODEX_HOME（禁用插件克隆与嵌套子代理，无自定义提示词覆盖）"
            ),
        )

        step_budget = max(15, int(timeout_seconds))
        started_mono = time.monotonic()
        hard_deadline = started_mono + (step_budget if step_budget < 60 else min(3600, step_budget * 3))
        deadline_box = [started_mono + step_budget]

        def _launch():
            nonlocal cmd_prefix
            for attempt in range(2):
                if cancel_event.is_set() or closing_check():
                    return None
                try:
                    return subprocess.Popen(
                        [*cmd_prefix, *cmd],
                        stdin=subprocess.PIPE,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        cwd=str(work_cwd),
                        env=env,
                        creationflags=creationflags,
                        start_new_session=os.name != "nt",
                    )
                except OSError as exc:
                    # Only retry a missing App binary before any child process has started.
                    if use_app_login and attempt == 0 and isinstance(exc, FileNotFoundError):
                        replacement = find_codex_app_command()
                        if replacement and replacement != cmd_prefix:
                            cmd_prefix = replacement
                            continue
                    raise RuntimeError(f"无法启动本机 Codex CLI：{_redact_secret(str(exc), api_key)}") from None

        def _refresh_deadline():
            deadline_box[0] = min(hard_deadline, time.monotonic() + step_budget)

        def _handle_event(obj: dict):
            ev_type = str(obj.get("type") or "")
            if ev_type == "thread.started":
                _refresh_deadline()
                tid = obj.get("thread_id")
                if isinstance(tid, str) and tid:
                    state["thread_id"] = _redact_secret(tid, api_key)
                _emit_action(f"Codex CLI 已连接 · {node_name}")
                return

            if ev_type == "turn.started":
                _refresh_deadline()
                state["turn_completed"] = False
                _emit_action(f"Codex CLI 推理中 · {node_name} ({model})")
                return

            if ev_type in ("item.started", "item.updated", "item.completed"):
                _refresh_deadline()
                item = obj.get("item") if isinstance(obj.get("item"), dict) else {}
                item_type = str(item.get("type") or "")
                tool = item_type in ("command_execution", "file_change", "patch_apply", "mcp_tool_call", "web_search", "tool_call")
                reading = item_type == "command_execution" and _plain_skill_read(str(item.get("command") or ""), copies)
                if tool and ev_type == "item.started":
                    state["pending"].add(str(item.get("id")))
                if tool and ev_type == "item.completed":
                    state["pending"].discard(str(item.get("id")))
                    state["tool_completed"] += 1
                    command = item_type == "command_execution"
                    ok = item.get("exit_code") == 0 if command else item.get("status") == "completed"
                    if (command and type(item.get("exit_code")) is not int) or (not command and not ok):
                        state["uncertain_tool"] = True
                    if ok and not reading:
                        state["task_progress"] = True
                        if on_progress:
                            try:
                                on_progress()
                            except Exception:
                                pass
                if item_type == "command_execution":
                    if not reading or not recover:
                        _mark_side_effect()
                    cmd_str = _redact_secret(str(item.get("command") or ""), api_key).strip()
                    if ev_type == "item.started":
                        _emit_action(f"CLI 执行命令：{_clip(cmd_str, 70)}")
                    elif ev_type == "item.completed":
                        exit_code = item.get("exit_code")
                        output = str(item.get("aggregated_output") or "")
                        read = exit_code == 0 and skill_check and skill_check.observe_read(output)
                        if read or (skill_check and "required_reading" in cmd_str):
                            _emit_step("tool_call", "CLI 读取必需 Skill", f"exit={exit_code}")
                            return
                        out_preview = _clip(_redact_secret(output, api_key), 600)
                        detail = f"$ {cmd_str}\nexit={exit_code}" + (f"\n{out_preview}" if out_preview else "")
                        _emit_step("tool_call", f"CLI 命令：{_clip(cmd_str, 70)}", detail)
                        _emit_action(f"Codex CLI 处理中 · {node_name}")
                elif item_type in ("file_change", "patch_apply"):
                    _mark_side_effect()
                    desc = _redact_secret(_describe_file_changes(item), api_key)
                    if ev_type == "item.completed":
                        _emit_step("tool_call", "CLI 文件修改", desc)
                    else:
                        _emit_action(f"CLI 修改文件：{_clip(desc, 60)}")
                elif item_type in ("mcp_tool_call", "web_search", "tool_call"):
                    if recover and item_type != "web_search":
                        _mark_side_effect()
                    tool_name = str(item.get("tool") or item.get("name") or item_type)
                    if ev_type == "item.started":
                        _emit_action(f"CLI 调用工具：{tool_name}")
                    elif ev_type == "item.completed":
                        detail = json.dumps(_redact_event(item, api_key), ensure_ascii=False)
                        _emit_step("tool_call", f"CLI 工具：{tool_name}", _clip(detail, 800))
                elif item_type == "reasoning":
                    _emit_action(f"Codex CLI 思考中 · {node_name}")
                elif item_type == "agent_message":
                    msg_text = _extract_item_text(item)
                    if msg_text:
                        state["last_agent_message"] = _redact_secret(msg_text, api_key)
                    if ev_type == "item.completed":
                        _emit_action("Codex CLI 已输出回答，收尾中…")
                elif item_type == "error" and item.get("severity") != "warning":
                    msg = _extract_error_message(item) or _extract_item_text(item)
                    if msg:
                        state["last_error"] = _redact_secret(msg, api_key)
                return

            if ev_type == "turn.completed":
                state["turn_completed"] = True
                usage = _extract_usage(obj.get("usage"))
                if usage:
                    state["usage"] = usage
                    if on_usage:
                        try:
                            on_usage(usage)
                        except Exception:
                            pass
                _emit_action("Codex CLI 回答完成，正在汇总…")
                return

            if ev_type in ("turn.failed", "error"):
                msg = _extract_error_message(obj)
                safe_msg = _redact_secret(msg, api_key) if msg else ""
                is_retrying = (
                    ev_type == "error"
                    and not state["turn_failed"]
                    and (obj.get("will_retry") is True or bool(_RETRY_NOTICE_RE.search(safe_msg)))
                )
                if is_retrying:
                    _refresh_deadline()
                    state["retry_steps"] += 1
                    _emit_action(f"Codex CLI 断点重连中 · {node_name}：{_clip(safe_msg, 90)}")
                    if state["retry_steps"] <= 10:
                        _emit_step("retry", f"Codex CLI 原生断点重试 #{state['retry_steps']}", safe_msg)
                    return
                if ev_type == "turn.failed":
                    state["turn_failed"] = True
                if safe_msg:
                    state["last_error"] = safe_msg
                _emit_action("Codex CLI 返回异常")

        def _read_stdout():
            assert proc.stdout is not None
            try:
                while raw_line := proc.stdout.readline(MAX_EVENT_LINE_BYTES + 1):
                    if len(raw_line) > MAX_EVENT_LINE_BYTES:
                        while raw_line and not raw_line.endswith(b"\n"):
                            raw_line = proc.stdout.readline(MAX_EVENT_LINE_BYTES + 1)
                        continue
                    try:
                        parsed = json.loads(raw_line)
                        if not isinstance(parsed, dict):
                            continue
                        if quarantine_dir is not None and len(state["events"]) < MAX_EVENT_LOG_BYTES:
                            safe_event = _redact_event(parsed, api_key)
                            safe_line = json.dumps(safe_event, ensure_ascii=False).encode("utf-8", errors="replace") + b"\n"
                            if len(safe_line) <= MAX_EVENT_LOG_BYTES - len(state["events"]):
                                state["events"].extend(safe_line)
                        _handle_event(parsed)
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

        resume_id = None
        events = bytearray()
        while True:
            state = {
                "thread_id": None, "last_agent_message": "", "last_error": "",
                "turn_failed": False, "usage": None, "events": events, "stderr": bytearray(),
                "turn_completed": False, "retry_steps": 0, "tool_completed": 0,
                "task_progress": False, "uncertain_tool": False, "pending": set(),
            }
            proc = _launch()
            if proc is None:
                return {"cancelled": True}
            workers = [threading.Thread(target=target, daemon=True) for target in (_read_stdout, _read_stderr, _write_stdin)]
            for worker in workers:
                worker.start()
            cancelled = timed_out = False
            try:
                while proc.poll() is None:
                    if cancel_event.is_set() or closing_check():
                        cancelled = True
                        break
                    if time.monotonic() > deadline_box[0]:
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
                stderr_text = "Codex CLI 标准错误输出超过大小限制。"
            else:
                stderr_text = _redact_secret(state["stderr"].decode("utf-8", errors="replace"), api_key).strip()

            if (not recover or resume_id or timed_out or state["turn_completed"] or not state["tool_completed"]
                    or state["pending"] or state["uncertain_tool"] or any(worker.is_alive() for worker in workers)):
                break
            error = state["last_error"] or (stderr_text.splitlines()[-1] if stderr_text else "")
            code = _detect_http_status(error)
            if (not _resumable_error(error, code, state["task_progress"])
                    or not _saved_turn(codex_home, state["thread_id"], work_cwd, prompt, config_text, state["tool_completed"])
                    or time.monotonic() >= deadline_box[0] or (can_resume and not can_resume())):
                break
            resume_id = state["thread_id"]
            last_msg_path = tmp_root / "resumed_message.md"
            cmd[cmd.index("-o") + 1] = str(last_msg_path)
            cmd[-1:] = ["resume", resume_id, "-"]
            prompt = ("刚才连接中断。请在原任务的权限和范围内，从已有工具结果继续，保留已完成的工作。"
                      "先核实文件和在途作业，不要重复执行已经完成或结果不明的写入和作业。"
                      "若无法安全确认，请停止并说明需要核对的内容。")
            reason = f"HTTP {code}" if code else "连接中断"
            _emit_step("retry", "Codex CLI 续接原会话", f"{reason}。已核对工具结果，沿用原节点、模型、工作区与权限。")

        cli_events_path = None
        cli_stderr_path = None
        if quarantine_dir is not None:
            try:
                if state["events"]:
                    cli_events_path = write_quarantine_file(quarantine_dir, "codex_events.jsonl", state["events"])
                if stderr_text:
                    cli_stderr_path = write_quarantine_file(quarantine_dir, "codex_stderr.log", stderr_text + "\n")
            except OSError:
                pass

        if timed_out:
            elapsed = max(step_budget, round(time.monotonic() - started_mono))
            return {
                "failed": True,
                "error_message": f"Codex CLI 执行超时（单步超过 {step_budget} 秒或总耗时达 {elapsed} 秒），已终止子进程。",
                "http_status": None,
                "usage": state["usage"],
                "cli_events_path": cli_events_path,
                "cli_stderr_path": cli_stderr_path,
            }
        if any(worker.is_alive() for worker in workers):
            return {
                "failed": True,
                "error_message": "Codex CLI 输出管道未关闭。",
                "usage": state["usage"],
                "cli_events_path": cli_events_path,
                "cli_stderr_path": cli_stderr_path,
            }

        rc = proc.returncode
        if resume_id and state["thread_id"] != resume_id:
            return {"failed": True, "error_message": "Codex CLI 未能确认原会话，已停止续接。", "usage": state["usage"]}
        if rc != 0 or state["turn_failed"] or not state["turn_completed"]:
            raw_err = state["last_error"] or (stderr_text.splitlines()[-1] if stderr_text else "")
            http_status = _detect_http_status(state["last_error"], stderr_text)
            detail = _clip(_redact_secret(raw_err, api_key), 300) if raw_err else (
                "没有收到完成事件" if rc == 0 else f"退出码 {rc}"
            )
            prefix = f"Codex CLI 返回失败（HTTP {http_status}）" if http_status else f"Codex CLI 返回失败（exit={rc}）"
            return {
                "failed": True,
                "error_message": f"{prefix}：{detail}",
                "http_status": http_status,
                "usage": state["usage"],
            }

        final_text = ""
        if last_msg_path.is_file():
            try:
                with last_msg_path.open("rb") as stream:
                    raw_final = stream.read(MAX_EVENT_LINE_BYTES + 1)
                if len(raw_final) > MAX_EVENT_LINE_BYTES:
                    return {"failed": True, "error_message": "Codex CLI 最终回答超过大小限制。", "usage": state["usage"]}
                final_text = _redact_secret(raw_final.decode("utf-8", errors="replace"), api_key).strip()
            except OSError:
                final_text = ""
        if not final_text:
            final_text = state["last_agent_message"].strip()
        if not final_text:
            return {"failed": True, "error_message": "Codex CLI 没有返回最终回答。", "usage": state["usage"]}

        if cancel_event.is_set() or closing_check():
            return {"cancelled": True}
        return {
            "cancelled": False,
            "failed": False,
            "text": final_text,
            "http_status": 200,
            "usage": state["usage"],
            "thread_id": state["thread_id"],
            "cli_events_path": cli_events_path,
            "cli_stderr_path": cli_stderr_path,
        }
    finally:
        unlink_staged_skills(skills_root)
        for rel in (".sandbox-bin", ".sandbox-secrets"):
            link = codex_home / rel
            try:
                if link.is_symlink() or (hasattr(os.path, "isjunction") and os.path.isjunction(link)):
                    os.rmdir(link)
            except OSError:
                pass
        for attempt in range(2):
            try:
                shutil.rmtree(tmp_root, ignore_errors=(attempt == 1))
                break
            except OSError:
                time.sleep(0.2)
