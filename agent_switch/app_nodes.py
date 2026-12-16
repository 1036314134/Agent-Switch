"""Discover native desktop account workers without copying credentials."""
from __future__ import annotations

import os
from pathlib import Path
import re
import shutil
import sys
import tomllib

from .aggregation import MODEL_ID
from . import antigravity_config


APP_NAMES = {"codex": "Codex App", "antigravity": "Antigravity App"}
AGY_MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/ ()+-]{0,159}")


def find_codex_app_command() -> list[str]:
    """Prefer the desktop Codex binary over the separate, user-configured CLI shim."""
    local = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    codex_bin = local / "OpenAI" / "Codex" / "bin"
    versions = []
    for path in codex_bin.glob("*/codex.exe"):
        try:
            versions.append((path.stat().st_mtime_ns, path))
        except OSError:
            # The updater may remove one version while we inspect the others.
            continue
    binaries = [path for _, path in sorted(versions, reverse=True)]
    binaries.append(codex_bin / "codex.exe")
    if os.name != "nt" and (native := shutil.which("codex")):
        binaries.append(Path(native))
    return next(([str(p)] for p in binaries if p.is_file()), [])


def find_agy_command() -> list[str]:
    local = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    root = Path(sys.executable).parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parents[1]
    dist = root.parent if getattr(sys, "frozen", False) else root / "dist"
    agy = [root / "tools" / "agy.exe", local / "agy" / "bin" / "agy.exe",
           dist / "local-tools" / "antigravity" / "agy.exe"]
    found = shutil.which("agy.exe" if os.name == "nt" else "agy")
    if found:
        agy.append(Path(found))
    return next(([str(p)] for p in agy if p.is_file()), [])


def find_app_commands() -> dict[str, list[str]]:
    return {"codex": find_codex_app_command(), "antigravity": find_agy_command()}


def app_profile(client: str, home: Path, command: list[str]) -> dict:
    """Read only routing preferences. A third-party gateway must never silently use official quota."""
    codex = client == "codex"
    error = ""
    model = effort = ""
    sandbox, auth_store = "", "file"
    try:
        if codex:
            path = home / "config.toml"
            config = tomllib.loads(path.read_text("utf-8-sig")) if path.is_file() else {}
            profile = config.get("profiles", {}).get(config.get("profile"), {})
            config.update(profile)
            if (config.get("model_provider", "openai") != "openai" or config.get("openai_base_url")
                    or config.get("model_providers", {}).get("openai", {}).get("base_url")):
                error = "Codex App 已切换到第三方连接，请选用对应服务商节点。"
            elif not (home / "auth.json").is_file() and config.get("cli_auth_credentials_store", "file") == "file":
                error = "请先在 Codex App 登录。"
            model = config.get("model")
            effort = config.get("model_reasoning_effort")
            sandbox = config.get("windows", {}).get("sandbox", "")
            auth_store = config.get("cli_auth_credentials_store", "file")
        else:
            _, config = antigravity_config.read_config(home / "config" / "config.json")
            admin_path = Path(os.environ.get("PROGRAMDATA") or "C:/ProgramData") / "Antigravity" / "admin_settings.json"
            _, admin = antigravity_config.read_config(admin_path)
            if (antigravity_config.gateway_enabled(config) or antigravity_config.gateway_enabled(admin)
                    or os.environ.get("AGY_LLM_GATEWAY_URL")):
                error = "Antigravity App 正在使用网关，请选用对应服务商节点。"
            model = (config.get("models") or {}).get("defaultModelId")
            if isinstance(model, str) and model.startswith("MODEL_"):
                model = ""
    except (ValueError, TypeError, OSError, AttributeError):
        error = f"无法读取 {APP_NAMES[client]} 的模型设置，请检查客户端配置。"
    if not command or not Path(command[0]).is_file():
        error = "未找到 Codex App 自带的 codex 执行程序。" if codex else "未找到官方 Antigravity CLI（agy），安装后请重启 Agent Switch。"
    pattern = MODEL_ID if codex else AGY_MODEL
    return {
        "name": APP_NAMES[client],
        "protocol": "openai" if codex else "gemini",
        "api_mode": f"{client}_app",
        "domain": "chatgpt.com" if codex else "antigravity.google",
        "app_model": model if isinstance(model, str) and pattern.fullmatch(model) else "app-default",
        "app_effort": effort if isinstance(effort, str) and re.fullmatch(r"[a-z]{1,12}", effort) else "",
        "app_windows_sandbox": sandbox if sandbox in ("elevated", "unelevated") else "",
        "app_auth_store": auth_store if auth_store in ("keyring", "auto") else "file",
        "unavailable_reason": error,
    }
