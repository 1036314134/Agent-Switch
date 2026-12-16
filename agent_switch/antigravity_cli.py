"""Keep agy's Gateway, model settings and terminal command independent of the App."""
from __future__ import annotations

import os
from pathlib import Path
import re
import subprocess

from . import antigravity_config as gateway
from .client_config import NativeClient, json_object, read_file, write_file
from .codex_cli_shim import (
    InMemoryUserPathStore, WindowsUserPathStore, _path_contains, _prepend_path_entry, _remove_path_entry,
)


CONFIG = "config/config.json"
SETTINGS = "antigravity-cli/settings.json"
EFFORTS = ("none", "low", "medium", "high", "xhigh", "max")
ROUTE_ENV = ("GEMINI_API_KEY", "GOOGLE_GEMINI_BASE_URL", "GOOGLE_API_KEY", "CLOUD_CODE_URL")


def clean_environment(environment):
    return {k: v for k, v in environment.items()
            if k.upper() not in ROUTE_ENV and not k.upper().startswith(gateway.GATEWAY_ENV_PREFIX)}


class AntigravityCli(NativeClient):
    effect = "下次启动独立 agy 时生效。"

    def __init__(self, app, isolated=False):
        self.app = app
        super().__init__(app.store, app.proxy_origin, app.store.root / "antigravity" / "cli",
                         "antigravity_cli", "Antigravity CLI", (CONFIG, SETTINGS), owner="antigravity")
        self.bin = app.store.root / "agy-bin"
        self.path_store = InMemoryUserPathStore() if isolated or os.name != "nt" else WindowsUserPathStore()
        self._shim_error = None

    def _check_admin(self):
        env = self.app.environment
        admin_path = Path(env.get("PROGRAMDATA", env.get("ProgramData", "C:/ProgramData"))) / "Antigravity/admin_settings.json"
        _, admin = gateway.read_config(admin_path)
        if (admin.get("gateway") or admin.get("caCertPath")
                or any((admin.get("models") or {}).get(k) for k in gateway.MODEL_FIELDS)):
            raise ValueError("管理员设置可能覆盖 agy 连接，请先检查 Antigravity 管理员配置。")

    def inspect(self, files, restore=False):
        if set(files) != set(self.filenames):
            raise ValueError("Antigravity CLI 备份不完整。")
        try:
            config = gateway.parse_config(files[CONFIG]) if files[CONFIG] is not None else {}
        except ValueError:
            raise ValueError("独立 agy 配置无效，请检查配置文件。") from None
        settings = json_object(files[SETTINGS], "agy settings.json")
        if restore:
            self.store.check_backup_relay((config.get("gateway") or {}).get("url"), client="antigravity")
        return "external" if gateway.gateway_enabled(config) or settings.get("modelProvider") else "official"

    def project(self, files, provider, url, key):
        self._check_admin()
        current = gateway.parse_config(files[CONFIG]) if files[CONFIG] else {}
        settings = json_object(files[SETTINGS], "agy settings.json")
        next_settings = dict(settings)
        next_settings.pop("modelProvider", None)
        if provider:
            target = gateway.provider_config(current, re.sub(r"/v1(?:beta)?$", "", url), key,
                                             provider["protocol"], provider["model"], provider.get("extra_models", ()))
            alias = provider.get("antigravity_model") if provider["protocol"] == "gemini" else None
            if alias:
                target["models"]["list"][0]["displayName"] = alias
            # agy caches the last /model choice in its CLI settings. A new provider
            # must use its own model list, even after switching from Google login.
            if target != current or settings.get("modelProvider"):
                next_settings.pop("model", None)
        else:
            defaults = current
            if gateway.gateway_enabled(current) or settings.get("modelProvider"):
                saved = self.official_files()
                defaults = gateway.parse_config(saved[CONFIG]) if saved.get(CONFIG) else {}
                prior = json_object(saved.get(SETTINGS), "agy settings.json")
                next_settings.pop("model", None)
                if "model" in prior:
                    next_settings["model"] = prior["model"]
            target = gateway.official_config(current, gateway.model_defaults(defaults))
        result = dict(files)
        if target != current or files[CONFIG] is None:
            result[CONFIG] = gateway.render_config(target, files[CONFIG])
        if next_settings != settings:
            result[SETTINGS] = gateway.render_config(next_settings, files[SETTINGS])
        return result

    def _script(self, command):
        # A dedicated directory can be removed from PATH without affecting Codex.
        # Only paths are embedded. The actual credentials stay in the native profile.
        if any(c in command + str(self.home) for c in '"\n\r%!'):
            raise ValueError("agy 程序路径或配置路径包含终端不支持的字符。")
        lines = [
            "@echo off", "rem Agent Switch: isolated agy", "setlocal EnableExtensions DisableDelayedExpansion",
            *(f'set "{key}="' for key in ROUTE_ENV),
            'for /f "tokens=1 delims==" %%K in (\'set AGY_LLM_GATEWAY_ 2^>nul\') do set "%%K="',
            f'"{command}" "--gemini_dir=%~dp0..\\antigravity\\cli" %*',
            'exit /b %ERRORLEVEL%', '',
        ]
        return "\r\n".join(lines).encode("mbcs" if os.name == "nt" else "utf-8")

    def shim_status(self):
        if self.bin.resolve() != self.bin or (self.bin / "agy.cmd").is_symlink():
            raise ValueError("agy 终端入口存在目录重定向，请先检查启动脚本目录。")
        user_path, _ = self.path_store.read()
        in_path = _path_contains(user_path or "", str(self.bin))
        command = self.app._executable("cli")
        script = read_file(self.bin / "agy.cmd")
        return {"enabled": bool(in_path and command and script == self._script(command)),
                "in_user_path": in_path, "shim_dir": str(self.bin)}

    def ensure_shim(self):
        """Set up the default terminal entry without making status polling a writer."""
        with self.store.lock:
            self._shim_error = None
            try:
                if not self.app._executable("cli"):
                    return None
                current = self.shim_status()
                if current["enabled"]:
                    return current
                return self.configure_shim(True)["shim"]
            except (OSError, ValueError) as exc:
                # An unavailable user PATH must not block the desktop or a direct CLI launch.
                self._shim_error = str(exc) if isinstance(exc, ValueError) else "无法更新 agy 终端入口，请检查用户 PATH 和目录权限。"
                return {"enabled": False, "error": self._shim_error}

    def switch(self, mode, provider_id=None):
        result = super().switch(mode, provider_id)
        shim = self.ensure_shim()
        if shim:
            result["shim"] = shim
            if not shim["enabled"]:
                result["message"] += "终端入口暂不可用，可从本页启动 agy。"
        return result

    def configure_shim(self, enable):
        if not isinstance(enable, bool):
            raise ValueError("请选择是否接管 agy 命令。")
        with self.store.lock:
            current = self.shim_status()
            command = self.app._executable("cli")
            if enable and not command:
                raise ValueError("未检测到 agy.exe，请先安装官方 CLI 或放入 tools 目录。")
            script = self.bin / "agy.cmd"
            old = read_file(script)
            if old is not None and not old.startswith(b"@echo off\r\nrem Agent Switch: isolated agy\r\n"):
                raise ValueError("终端目录已有其他 agy.cmd，未覆盖原文件。")
            if enable:
                self._check_admin()
                status = super().status()
                if status["mode"] not in ("official", "provider") or status["stale"]:
                    raise ValueError("请重新启用服务商或恢复官方连接，以更新 agy 终端入口。")
                if not (self.home / CONFIG).is_file():
                    super().switch("official")
            before, kind = self.path_store.read()
            changed = (_prepend_path_entry(before or "", str(self.bin)) if enable
                       else _remove_path_entry(before or "", str(self.bin)))
            backup = self.store.backup("antigravity-cli-shim", {"enabled": current["in_user_path"]})
            try:
                write_file(script, self._script(command) if enable else None)
                if changed != before:
                    self.path_store.write(changed, kind)
                if self.shim_status()["enabled"] != enable:
                    raise ValueError("agy 命令接管校验失败。")
            except (OSError, ValueError):
                write_file(script, old)
                if self.path_store.read()[0] == changed:
                    self.path_store.write(before, kind)
                raise ValueError("更新 agy 终端入口失败，已回退本次更改。") from None
            self._shim_error = None
            return {"backup_id": backup, "shim": self.shim_status(),
                    "message": "新终端输入 agy 将使用独立配置。" if enable else "已取消 agy 命令接管，请重新打开终端。"}

    def status(self):
        result = super().status()
        command = self.app._executable("cli")
        result.update(installed=bool(command), executable=command, official_supported=bool(command),
                      provider_supported=bool(command), reason="支持 Google 登录、OpenAI 和 Gemini 网关。" if command
                      else "未找到 agy，请检查 %LOCALAPPDATA%\\agy\\bin、PATH 或指定 agy.exe 路径。")
        try:
            result["shim"] = self.shim_status()
            if self._shim_error and command and not result["shim"]["enabled"]:
                result["shim"]["error"] = self._shim_error
            self._check_admin()
        except (ValueError, OSError) as exc:
            result["error"] = str(exc) if isinstance(exc, ValueError) else "无法读取 agy 终端配置。"
        return result

    def launch(self, executable=None, *, mode=None, provider_id=None, effort=None):
        with self.store.lock:
            if effort not in (None, "", *EFFORTS):
                raise ValueError("Antigravity CLI 思考强度可选 none、low、medium、high、xhigh 或 max。")
            command = self.app._executable("cli", executable)
            if not command:
                raise ValueError("未找到 Antigravity CLI，请先安装或指定 agy.exe。")
            if mode is not None:
                super().switch(mode, provider_id)
            self._check_admin()
            status = super().status()
            if status["mode"] not in ("official", "provider") or status["stale"]:
                raise ValueError("独立 agy 配置已改变，请重新启用服务商或恢复官方连接。")
            if not (self.home / CONFIG).exists():
                super().switch("official")
            self.ensure_shim()
            args = [command, "--gemini_dir=" + str(self.home)]
            # agy rejects unsupported model/effort pairs before sending a request.
            # The shared provider's dispatch preference is not a CLI capability.
            if effort:
                args.extend(["--effort", effort])
            try:
                proc = self.app.launcher(args, env=clean_environment(self.app.environment), cwd=str(self.app.home),
                                         creationflags=subprocess.CREATE_NEW_CONSOLE if os.name == "nt" else 0)
            except OSError:
                raise ValueError("Antigravity CLI 启动失败，请检查程序路径。") from None
            return {"pid": proc.pid, "mode": status["mode"], "provider_id": status.get("provider_id"),
                    "surface": "cli", "executable": command, "restart_required": False,
                    "message": "已用独立配置启动 Antigravity CLI。"}
