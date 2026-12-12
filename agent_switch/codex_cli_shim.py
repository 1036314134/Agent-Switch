"""Isolated Codex CLI home initialization and reversible terminal command shim."""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import os
from pathlib import Path
import re
import shutil
import subprocess
import tomllib

from .codex_cli_runner import prepare_windows_elevated_sandbox
from .storage import atomic_write, decode_snapshot, file_snapshot


PROFILE_BEGIN = "# >>> agent-switch codex-cli >>>"
PROFILE_END = "# <<< agent-switch codex-cli <<<"
SHIM_FILES = ("codex.ps1", "codex.cmd", "codex")
SHARED_DIRS = ("skills", "rules", "plugins")


def sync_shared_codex_assets(app_home: Path, cli_home: Path) -> list[str]:
    """Share global skills, rules, AGENTS.md, and Windows sandbox into cli_home without sharing auth or config."""
    src_root = Path(app_home).expanduser().resolve()
    dst_root = Path(cli_home).expanduser().resolve()
    if src_root == dst_root:
        return []
    dst_root.mkdir(parents=True, exist_ok=True)
    linked: list[str] = []

    for name in SHARED_DIRS:
        src = src_root / name
        dst = dst_root / name
        if not src.is_dir() or dst.exists() or dst.is_symlink():
            continue
        try:
            if os.name == "nt":
                import _winapi
                _winapi.CreateJunction(str(src), str(dst))
            else:
                dst.symlink_to(src, target_is_directory=True)
            linked.append(name)
        except OSError:
            pass

    agents_src = src_root / "AGENTS.md"
    agents_dst = dst_root / "AGENTS.md"
    if agents_src.is_file() and not agents_dst.exists() and not agents_dst.is_symlink():
        try:
            os.link(agents_src, agents_dst)
            linked.append("AGENTS.md")
        except OSError:
            try:
                shutil.copy2(agents_src, agents_dst)
                linked.append("AGENTS.md")
            except OSError:
                pass

    if os.name == "nt" and not (dst_root / ".sandbox-bin").exists():
        if prepare_windows_elevated_sandbox(
            dst_root, ["codex.exe"], host_codex_home=src_root, allow_custom_launcher=True
        ):
            linked.append(".sandbox")

    return linked


def default_cli_seed_config(app_home: Path | None) -> str:
    """Build baseline config.toml content when initializing a fresh Codex CLI home."""
    lines = ['cli_auth_credentials_store = "file"']
    if app_home is not None:
        cfg_path = Path(app_home).expanduser().resolve() / "config.toml"
        if cfg_path.is_file():
            try:
                cfg = tomllib.loads(cfg_path.read_text(encoding="utf-8-sig"))
                win_cfg = cfg.get("windows")
                if isinstance(win_cfg, dict) and win_cfg.get("sandbox") == "elevated":
                    lines.extend(["", "[windows]", 'sandbox = "elevated"'])
            except (OSError, ValueError, UnicodeError):
                pass
    return "\n".join(lines) + "\n"


def _norm_win_dir(value: str) -> str:
    cleaned = value.strip().strip('"')
    if not cleaned:
        return ""
    if os.name == "nt":
        return os.path.normcase(cleaned.rstrip("\\/"))
    return cleaned.rstrip("/")


def _prepend_path_entry(raw_path: str, entry: str) -> str:
    sep = ";" if os.name == "nt" else ":"
    target = _norm_win_dir(entry)
    parts = [p for p in (raw_path or "").split(sep) if p.strip()]
    kept = [p for p in parts if _norm_win_dir(p) != target]
    return sep.join([entry, *kept])


def _remove_path_entry(raw_path: str, entry: str) -> str:
    sep = ";" if os.name == "nt" else ":"
    target = _norm_win_dir(entry)
    parts = [p for p in (raw_path or "").split(sep) if p.strip()]
    kept = [p for p in parts if _norm_win_dir(p) != target]
    return sep.join(kept)


def _path_contains(raw_path: str, entry: str) -> bool:
    sep = ";" if os.name == "nt" else ":"
    target = _norm_win_dir(entry)
    return any(_norm_win_dir(p) == target for p in (raw_path or "").split(sep) if p.strip())


def _windows_documents_dir() -> Path:
    if os.name == "nt":
        try:
            import winreg
            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders",
            ) as key:
                raw, _ = winreg.QueryValueEx(key, "Personal")
                if isinstance(raw, str) and raw.strip():
                    return Path(os.path.expandvars(raw)).expanduser().resolve()
        except OSError:
            pass
    return (Path.home() / "Documents").resolve()


class WindowsUserPathStore:
    """Read and update HKCU\\Environment\\Path without touching global CODEX_HOME."""
    supported = os.name == "nt"

    def read(self) -> tuple[str | None, int | None]:
        if os.name != "nt":
            return None, None
        import winreg
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment", 0, winreg.KEY_READ) as key:
                value, reg_type = winreg.QueryValueEx(key, "Path")
                return (str(value) if value is not None else "", int(reg_type))
        except FileNotFoundError:
            return None, None

    def write(self, value: str | None, reg_type: int | None = None) -> None:
        if os.name != "nt":
            return
        import winreg
        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, "Environment", 0, winreg.KEY_SET_VALUE) as key:
            if value is None:
                try:
                    winreg.DeleteValue(key, "Path")
                except FileNotFoundError:
                    pass
            else:
                kind = reg_type if reg_type in (winreg.REG_SZ, winreg.REG_EXPAND_SZ) else winreg.REG_EXPAND_SZ
                winreg.SetValueEx(key, "Path", 0, kind, value)
        self._broadcast_environment_change()

    @staticmethod
    def _broadcast_environment_change() -> None:
        try:
            user32 = ctypes.WinDLL("user32", use_last_error=True)
            user32.SendMessageTimeoutW.argtypes = [
                wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPCWSTR,
                wintypes.UINT, wintypes.UINT, ctypes.POINTER(wintypes.DWORD),
            ]
            result = wintypes.DWORD(0)
            # HWND_BROADCAST = 0xFFFF, WM_SETTINGCHANGE = 0x001A, SMTO_ABORTIFHUNG = 0x0002
            user32.SendMessageTimeoutW(0xFFFF, 0x001A, 0, "Environment", 0x0002, 1200, ctypes.byref(result))
        except Exception:
            pass


class InMemoryUserPathStore:
    """Isolated User Path store for tests and --codex-home development sessions."""
    supported = True

    def __init__(self, initial: str | None = ""):
        self.value = initial
        self.reg_type = 2

    def read(self) -> tuple[str | None, int | None]:
        return self.value, (self.reg_type if self.value is not None else None)

    def write(self, value: str | None, reg_type: int | None = None) -> None:
        self.value = value
        if reg_type is not None:
            self.reg_type = reg_type


def _build_ps1_shim(cli_home: Path) -> str:
    escaped_home = str(cli_home).replace("'", "''")
    return (
        "$shimDir = [IO.Path]::GetFullPath($PSScriptRoot).TrimEnd('\\')\n"
        "$target = $null\n"
        "foreach ($entry in ($env:PATH -split ';')) {\n"
        "    $trimmed = $entry.Trim().Trim('\"')\n"
        "    if (-not $trimmed) { continue }\n"
        "    try { $full = [IO.Path]::GetFullPath($trimmed).TrimEnd('\\') } catch { continue }\n"
        "    if ($full -ieq $shimDir) { continue }\n"
        "    foreach ($candidate in @('codex.ps1', 'codex.cmd', 'codex.exe')) {\n"
        "        $candidatePath = Join-Path $full $candidate\n"
        "        if (Test-Path -LiteralPath $candidatePath -PathType Leaf) {\n"
        "            $target = $candidatePath\n"
        "            break\n"
        "        }\n"
        "    }\n"
        "    if ($target) { break }\n"
        "}\n"
        "if (-not $target) {\n"
        "    [Console]::Error.WriteLine('Agent Switch: 未在 PATH 中找到官方 Codex CLI（codex）。')\n"
        "    exit 1\n"
        "}\n"
        "$hadHome = Test-Path Env:CODEX_HOME\n"
        "$prevHome = $env:CODEX_HOME\n"
        "try {\n"
        "    if ([string]::IsNullOrWhiteSpace($prevHome)) {\n"
        f"        $env:CODEX_HOME = '{escaped_home}'\n"
        "    }\n"
        "    if ($MyInvocation.ExpectingInput) {\n"
        "        $input | & $target @args\n"
        "    } else {\n"
        "        & $target @args\n"
        "    }\n"
        "    exit $LASTEXITCODE\n"
        "} finally {\n"
        "    if ($hadHome) {\n"
        "        $env:CODEX_HOME = $prevHome\n"
        "    } else {\n"
        "        Remove-Item Env:CODEX_HOME -ErrorAction SilentlyContinue\n"
        "    }\n"
        "}\n"
    )


def _build_cmd_shim(cli_home: Path) -> str:
    home_str = str(cli_home).replace("%", "%%")
    return (
        "@ECHO off\r\n"
        "SETLOCAL EnableExtensions DisableDelayedExpansion\r\n"
        'SET "_AS_SHIM_DIR=%~dp0"\r\n'
        f'IF NOT DEFINED CODEX_HOME SET "CODEX_HOME={home_str}"\r\n'
        'SET "_AS_TARGET="\r\n'
        'FOR /F "usebackq delims=" %%I IN (`"%SystemRoot%\\System32\\where.exe" $PATH:codex 2^>NUL`) DO (\r\n'
        "  IF NOT DEFINED _AS_TARGET (\r\n"
        '    IF /I NOT "%%~dpI"=="%_AS_SHIM_DIR%" (\r\n'
        '      IF /I "%%~xI"==".cmd" SET "_AS_TARGET=%%~fI"\r\n'
        '      IF /I "%%~xI"==".exe" SET "_AS_TARGET=%%~fI"\r\n'
        "    )\r\n"
        "  )\r\n"
        ")\r\n"
        "IF NOT DEFINED _AS_TARGET (\r\n"
        "  ECHO Agent Switch: 未在 PATH 中找到官方 Codex CLI（codex）。 1>&2\r\n"
        "  EXIT /B 1\r\n"
        ")\r\n"
        'FOR %%I IN ("%_AS_TARGET%") DO SET "_AS_JS=%%~dpInode_modules\\@openai\\codex\\bin\\codex.js"\r\n'
        'SET "_AS_NODE="\r\n'
        'IF EXIST "%_AS_JS%" (\r\n'
        '  FOR /F "usebackq delims=" %%I IN (`"%SystemRoot%\\System32\\where.exe" $PATH:node.exe 2^>NUL`) DO (\r\n'
        '    IF NOT DEFINED _AS_NODE SET "_AS_NODE=%%~fI"\r\n'
        "  )\r\n"
        ")\r\n"
        "IF DEFINED _AS_NODE GOTO AS_NODE\r\n"
        'FOR %%I IN ("%_AS_TARGET%") DO IF /I "%%~xI"==".exe" GOTO AS_EXE\r\n'
        'CALL "%_AS_TARGET%" %*\r\n'
        "EXIT /B %ERRORLEVEL%\r\n"
        ":AS_NODE\r\n"
        '"%_AS_NODE%" "%_AS_JS%" %*\r\n'
        "EXIT /B %ERRORLEVEL%\r\n"
        ":AS_EXE\r\n"
        '"%_AS_TARGET%" %*\r\n'
        "EXIT /B %ERRORLEVEL%\r\n"
    )


def _build_sh_shim(cli_home: Path) -> str:
    escaped_home = str(cli_home).replace("'", "'\"'\"'")
    return (
        "#!/bin/sh\n"
        'SHIM_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd -P)\n'
        'if [ -z "${CODEX_HOME:-}" ]; then\n'
        f"  CODEX_HOME='{escaped_home}'\n"
        "  export CODEX_HOME\n"
        "fi\n"
        "IFS=:\n"
        "for dir in $PATH; do\n"
        '  [ -z "$dir" ] && continue\n'
        '  cand_dir=$(CDPATH= cd -- "$dir" 2>/dev/null && pwd -P) || continue\n'
        '  [ "$cand_dir" = "$SHIM_DIR" ] && continue\n'
        "  for name in codex.exe codex codex.cmd; do\n"
        '    if [ -f "$dir/$name" ]; then\n'
        '      exec "$dir/$name" "$@"\n'
        "    fi\n"
        "  done\n"
        "done\n"
        'echo "Agent Switch: 未在 PATH 中找到官方 Codex CLI（codex）。" >&2\n'
        "exit 1\n"
    )


def _profile_block(shim_dir: Path) -> str:
    escaped = str(shim_dir).rstrip("\\/").replace("'", "''")
    return (
        f"{PROFILE_BEGIN}\n"
        f"if (Test-Path -LiteralPath '{escaped}\\codex.ps1') {{\n"
        f"    $__asBin = '{escaped}'\n"
        "    if (-not (($env:Path -split ';') | Where-Object { $_.Trim().Trim('\"').TrimEnd('\\') -ieq $__asBin })) {\n"
        '        $env:Path = "$__asBin;$env:Path"\n'
        "    }\n"
        "    Remove-Variable __asBin -ErrorAction SilentlyContinue\n"
        "}\n"
        f"{PROFILE_END}\n"
    )


def _strip_profile_block(text: str) -> str:
    pattern = re.compile(
        r"(?:\r?\n)?" + re.escape(PROFILE_BEGIN) + r".*?" + re.escape(PROFILE_END) + r"(?:\r?\n)?",
        re.DOTALL,
    )
    cleaned = pattern.sub("\n", text)
    return cleaned.strip("\r\n")


class CodexCliShimManager:
    """Manage reversible terminal `codex` command routing to the isolated CLI CODEX_HOME."""

    def __init__(self, store, cli_home: Path, *, app_home: Path | None = None,
                 path_store=None, profile_paths: list[Path] | None = None, isolated: bool = False):
        self.store = store
        self.cli_home = Path(cli_home).expanduser().resolve()
        self.app_home = Path(app_home).expanduser().resolve() if app_home else None
        self.shim_dir = (self.store.root / "bin").resolve()
        if any(ch in str(self.cli_home) for ch in ('"', "\r", "\n", "%", "!")) or any(
            ch in str(self.shim_dir) for ch in ('"', "\r", "\n", "%", "!")
        ):
            raise ValueError("Codex CLI 目录或数据目录包含不受支持的特殊字符。")
        if path_store is not None:
            self.path_store = path_store
        elif isolated or os.name != "nt":
            self.path_store = InMemoryUserPathStore("")
        else:
            self.path_store = WindowsUserPathStore()
        if profile_paths is not None:
            self.profile_paths = [Path(p).resolve() for p in profile_paths]
        elif isolated or os.name != "nt":
            ps_root = self.store.root / "profiles"
            self.profile_paths = [
                (ps_root / "WindowsPowerShell" / "Microsoft.PowerShell_profile.ps1").resolve(),
                (ps_root / "PowerShell" / "Microsoft.PowerShell_profile.ps1").resolve(),
            ]
        else:
            docs = _windows_documents_dir()
            self.profile_paths = [
                docs / "WindowsPowerShell" / "Microsoft.PowerShell_profile.ps1",
                docs / "PowerShell" / "Microsoft.PowerShell_profile.ps1",
            ]

    def _shims_present(self) -> bool:
        return all((self.shim_dir / name).is_file() for name in ("codex.ps1", "codex.cmd"))

    def status(self) -> dict:
        user_path, _ = self.path_store.read()
        in_path = _path_contains(user_path or "", str(self.shim_dir))
        shims_ok = self._shims_present()
        profile_ok = any(
            p.is_file() and PROFILE_BEGIN in p.read_text(encoding="utf-8-sig", errors="replace")
            for p in self.profile_paths
        )
        enabled = bool(shims_ok and (in_path or profile_ok))
        return {
            "enabled": enabled,
            "shim_dir": str(self.shim_dir),
            "cli_home": str(self.cli_home),
            "in_user_path": in_path,
            "profile_configured": profile_ok,
        }

    def _write_shims(self) -> None:
        self.shim_dir.mkdir(parents=True, exist_ok=True)
        atomic_write(self.shim_dir / "codex.ps1", ("\ufeff" + _build_ps1_shim(self.cli_home)).encode("utf-8"))
        atomic_write(self.shim_dir / "codex.cmd", _build_cmd_shim(self.cli_home).encode("utf-8"))
        sh_path = self.shim_dir / "codex"
        atomic_write(sh_path, _build_sh_shim(self.cli_home).encode("utf-8"))
        try:
            os.chmod(sh_path, 0o755)
        except OSError:
            pass

    def _remove_shims(self) -> None:
        for name in SHIM_FILES:
            try:
                (self.shim_dir / name).unlink(missing_ok=True)
            except OSError:
                pass

    def _update_profiles(self, enable: bool) -> None:
        block = _profile_block(self.shim_dir)
        for path in self.profile_paths:
            existing = path.read_text(encoding="utf-8-sig") if path.is_file() else None
            base = _strip_profile_block(existing) if existing is not None else ""
            if enable:
                updated = (base + ("\n\n" if base else "") + block)
                if "\r\n" in (existing or "") or (existing is None and os.name == "nt"):
                    updated = updated.replace("\r\n", "\n").replace("\n", "\r\n")
                atomic_write(path, ("\ufeff" + updated.lstrip("\ufeff")).encode("utf-8"))
            elif existing is not None:
                if not base.strip():
                    try:
                        path.unlink(missing_ok=True)
                    except OSError:
                        atomic_write(path, b"")
                else:
                    restored = base + ("\r\n" if "\r\n" in existing else "\n")
                    atomic_write(path, restored.encode("utf-8"))

    def _snapshot(self) -> dict:
        raw_path, reg_type = self.path_store.read()
        return {
            "shim_dir": str(self.shim_dir),
            "cli_home": str(self.cli_home),
            "user_path": raw_path,
            "user_path_type": reg_type,
            "shims_present": self._shims_present(),
            "profiles": [
                {"path": str(p), "content": file_snapshot(p)}
                for p in self.profile_paths
            ],
        }

    def configure(self, enable: bool) -> dict:
        with self.store.lock:
            current = self.status()
            if enable and self.app_home is not None:
                sync_shared_codex_assets(self.app_home, self.cli_home)
            if current["enabled"] == bool(enable) and (not enable or (current["in_user_path"] and current["profile_configured"])):
                if enable:
                    self._write_shims()
                return {
                    "shim": self.status(),
                    "message": (
                        "终端 codex 命令已指向独立 CLI 配置目录。"
                        if enable else "终端 codex 命令已恢复跟随默认 ~/.codex 目录。"
                    ),
                }
            snapshot = self._snapshot()
            backup_id = self.store.backup("codex-cli-shim", snapshot)
            raw_path, reg_type = snapshot["user_path"], snapshot["user_path_type"]
            if enable:
                self._write_shims()
                next_path = _prepend_path_entry(raw_path or "", str(self.shim_dir))
                self.path_store.write(next_path, reg_type)
                self._update_profiles(True)
                message = "已启用终端 codex 独立目录接管（已备份原环境）。新打开的终端直接输入 codex 即使用独立 CLI 配置，不影响 Codex App。"
            else:
                self._remove_shims()
                if raw_path is not None:
                    self.path_store.write(_remove_path_entry(raw_path, str(self.shim_dir)), reg_type)
                self._update_profiles(False)
                message = "已停用终端 codex 独立目录接管，终端直接输入 codex 将恢复使用默认 ~/.codex 配置。"
            return {"backup_id": backup_id, "shim": self.status(), "message": message}

    def restore_backup(self, payload: dict) -> dict:
        with self.store.lock:
            current = self._snapshot()
            backup_id = self.store.backup("codex-cli-shim", current)
            if payload.get("shims_present"):
                self._write_shims()
            else:
                self._remove_shims()
            self.path_store.write(payload.get("user_path"), payload.get("user_path_type"))
            allowed_profiles = {str(p) for p in self.profile_paths}
            for entry in payload.get("profiles") or []:
                target = str(entry.get("path") or "")
                if target not in allowed_profiles:
                    continue
                path = Path(target)
                data = decode_snapshot(entry.get("content"))
                if data is not None:
                    atomic_write(path, data)
                elif path.exists():
                    path.unlink()
            return {"backup_id": backup_id, "shim": self.status(), "message": "已恢复终端 codex 接管前的环境变量与启动配置。"}

    def launch_terminal(self, cwd: str | None = None) -> dict:
        if os.name != "nt":
            raise ValueError("打开独立终端目前仅支持 Windows。")
        if self.app_home is not None:
            sync_shared_codex_assets(self.app_home, self.cli_home)
        else:
            self.cli_home.mkdir(parents=True, exist_ok=True)
        work_dir = Path(cwd).expanduser().resolve() if cwd else Path.home()
        if not work_dir.is_dir():
            raise ValueError("指定的终端起始目录不存在。")
        ps = (
            shutil.which("pwsh.exe")
            or str(Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32/WindowsPowerShell/v1.0/powershell.exe")
        )
        escaped_home = str(self.cli_home).replace("'", "''")
        escaped_shim = str(self.shim_dir).replace("'", "''")
        init_cmd = (
            f"$env:CODEX_HOME = '{escaped_home}'; "
            f"if (Test-Path -LiteralPath '{escaped_shim}') {{ $env:Path = '{escaped_shim};' + $env:Path }}; "
            "Write-Host ('[Agent Switch] Codex CLI 独立目录已就绪: ' + $env:CODEX_HOME) -ForegroundColor Cyan; "
            "Write-Host '直接输入 codex 即可启动独立配置的 Codex CLI（不影响 Codex App）。' -ForegroundColor DarkGray"
        )
        creationflags = getattr(subprocess, "CREATE_NEW_CONSOLE", 0x00000010)
        subprocess.Popen([ps, "-NoLogo", "-NoExit", "-Command", init_cmd], cwd=str(work_dir), creationflags=creationflags)
        return {"launched": True, "cli_home": str(self.cli_home), "message": "已打开绑定独立配置的 PowerShell 终端，可直接输入 codex 启动。"}
