"""Transactional edits for clients whose connection lives in native config files."""
from __future__ import annotations

import base64
from contextlib import nullcontext
import copy
import json
import os
from pathlib import Path
import re
import shutil

from .antigravity_config import _standard_json, _unique_object, _invalid_constant, render_config
from .storage import PROVIDER_PROTOCOLS, atomic_write, decode_snapshot, find_provider


def json_object(raw, label):
    if raw is None:
        return {}
    try:
        value = json.loads(_standard_json(raw.decode("utf-8-sig")), object_pairs_hook=_unique_object,
                           parse_constant=_invalid_constant)
        if not isinstance(value, dict):
            raise ValueError
        return value
    except (ValueError, RecursionError):
        raise ValueError(f"{label} 格式无效，请先检查原文件。") from None


def read_file(path):
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None
    except OSError:
        raise ValueError(f"无法读取 {path.name}，请检查文件权限。") from None


def write_file(path, raw):
    if raw is None:
        path.unlink(missing_ok=True)
    else:
        atomic_write(path, raw)
    if read_file(path) != raw:
        raise OSError("configuration verification failed")


class NativeClient:
    """Back up before replacing files and publish the active slot only after verification."""

    def __init__(self, store, origin, home, slot, label, filenames, *, owner=None):
        self.store = store
        self.origin = origin.rstrip("/")
        self.home = Path(home).expanduser().resolve()
        self.slot = slot
        self.owner = owner or slot
        self.label = label
        self.filenames = tuple(filenames)
        self.backup_kind = slot.replace("_", "-") + "-config"

    def paths(self):
        return self.filenames

    def writing(self, paths):
        return nullcontext()

    def _read(self, names):
        result = {}
        for name in names:
            path = self.home / name
            if name not in self.filenames or path.is_symlink() or not path.resolve().is_relative_to(self.home):
                raise ValueError(f"{self.label} 配置路径不属于当前目录，已停止写入。")
            result[name] = read_file(path)
        return result

    def _commit(self, previous, target, active, *, remember_official=False):
        old = self.store.read()["active"].get(self.slot)
        if previous == target and active == old:
            return None
        backup_id = self.store.backup(self.backup_kind, {
            "home": str(self.home), "active": old,
            "files": {k: base64.b64encode(v).decode("ascii") if v is not None else None
                      for k, v in previous.items()},
        })
        if remember_official:
            # Reuse the encrypted pre-switch snapshot. Keep native values out of state.json.
            active = {**active, "official_backup": backup_id}
        if self._read(previous) != previous:
            raise ValueError(f"{self.label} 配置刚被其他程序修改，请刷新后重试。")
        written = []
        try:
            for name, raw in target.items():
                if raw == previous[name]:
                    continue
                if read_file(self.home / name) != previous[name]:
                    raise ValueError("配置已改变。")
                written.append(name)
                write_file(self.home / name, raw)
            if self._read(target) != target:
                raise ValueError("配置已改变。")

            def publish(state):
                if active is None:
                    state["active"].pop(self.slot, None)
                else:
                    state["active"][self.slot] = active

            self.store.update(publish)
        except Exception:
            failed = False
            for name in reversed(written):
                try:
                    current = read_file(self.home / name)
                    if current == target[name]:
                        write_file(self.home / name, previous[name])
                    elif current != previous[name]:
                        failed = True  # Never overwrite a concurrent change during rollback.
                except (OSError, ValueError):
                    failed = True
            if failed:
                raise ValueError(f"{self.label} 切换失败，部分文件未能回退，请在设置中检查加密备份。") from None
            raise ValueError(f"{self.label} 切换失败，已回退本次写入。请检查文件是否被占用或修改。") from None
        return backup_id

    def _connection(self, mode, pid):
        if mode not in ("official", "provider"):
            raise ValueError("请选择官方连接或 API 服务商。")
        if mode == "official":
            return {"mode": mode}, None, None, None
        state = self.store.read()
        provider = find_provider(state, pid, self.owner)
        if (not isinstance(pid, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", pid)
                or provider.get("protocol") not in PROVIDER_PROTOCOLS[self.owner]):
            raise ValueError("服务商标识或协议无效，请重新保存。")
        secret = self.store.get_secret("provider:" + pid) or {}
        proxy = state.get("settings", {}).get(self.slot + "_proxy_enabled", True)
        if self.slot == "claude" and provider["protocol"] == "openai":
            # Claude Code speaks Messages. Only the local relay can translate to Chat Completions.
            proxy = True
        key = secret.get("proxy_key" if proxy else "api_key")
        if not key or not secret.get("api_key"):
            raise ValueError("服务商密钥不可用，请重新保存。")
        url = self.origin + "/proxy/" + pid if proxy else provider["base_url"]
        if proxy and self.slot == "dsh" and provider["protocol"] != "anthropic":
            url += "/v1"
        return {"mode": mode, "provider_id": pid, "proxy_enabled": proxy}, provider, url, key

    def switch(self, mode, provider_id=None):
        with self.store.lock:
            active, provider, url, key = self._connection(mode, provider_id)
            names = self.paths()
            previous = self._read(names)
            before = self.inspect(previous)
            remember = bool(provider and before == "official")
            prior = self.store.read()["active"].get(self.slot) or {}
            if provider and not remember and prior.get("official_backup"):
                active["official_backup"] = prior["official_backup"]
            target = self.project(previous, provider, url, key)
            with self.writing(names) if previous != target else nullcontext():
                backup_id = self._commit(previous, target, active, remember_official=remember)
            message = f"{self.label} 已切换到官方连接。" if not provider else f"{self.label} 已启用「{provider['name']}」。"
            if provider:
                message += ("请保持 Agent Switch 运行。" if active["proxy_enabled"]
                            else "直连密钥已写入客户端本机配置。")
            return {**active, "backup_id": backup_id, "message": message + self.effect}

    def _snapshot_files(self, payload):
        files = payload.get("files")
        if (payload.get("home") != str(self.home) or not isinstance(files, dict)
                or not files or not set(files).issubset(self.filenames)):
            raise ValueError(f"备份不属于当前 {self.label} 配置目录。")
        try:
            return {name: decode_snapshot(v) for name, v in files.items()}
        except (ValueError, TypeError):
            raise ValueError("配置备份内容无效。") from None

    def official_files(self):
        active = self.store.read()["active"].get(self.slot) or {}
        bid = active.get("official_backup")
        return self._snapshot_files(self.store.load_backup(bid)) if bid else {}

    def restore(self, payload):
        with self.store.lock:
            target = self._snapshot_files(payload)
            active = payload.get("active")
            if active and active.get("mode") == "provider":
                find_provider(self.store.read(), active.get("provider_id"), self.owner)
            self.inspect(target, restore=True)
            previous = self._read(target)
            with self.writing(target):
                backup_id = self._commit(previous, target, active)
            return {"restored": True, "backup_id": backup_id, "message": f"已恢复 {self.label} 配置。" + self.effect}

    def status(self):
        result = {"home": str(self.home), "config_path": str(self.home / self.filenames[0]),
                  "mode": "unknown", "stale": False}
        try:
            with self.store.lock:
                files = self._read(self.paths())
                mode = self.inspect(files)
                result.update(mode=mode, configured=any(v is not None for v in files.values()))
                active = self.store.read()["active"].get(self.slot) or {}
                if active.get("mode") == "provider":
                    result.update(provider_id=active.get("provider_id"), proxy_enabled=active.get("proxy_enabled"))
                    expected, provider, url, key = self._connection("provider", active.get("provider_id"))
                    unchanged = self.project(files, provider, url, key) == files
                    result.update(mode="provider" if unchanged else mode,
                                  stale=not unchanged or expected["proxy_enabled"] != active.get("proxy_enabled"))
        except (ValueError, OSError) as exc:
            result.update(mode="unknown", error=str(exc) if isinstance(exc, ValueError) else "无法检查本机配置。")
        return result


CLAUDE_AUTH = {"api_key": "ANTHROPIC_API_KEY", "auth_token": "ANTHROPIC_AUTH_TOKEN"}
CLAUDE_FAMILIES = ("haiku", "sonnet", "opus", "fable")
_CLAUDE_ROUTE = {
    *CLAUDE_AUTH.values(), "ANTHROPIC_BASE_URL", "ANTHROPIC_MODEL", "ANTHROPIC_DEFAULT_MODEL",
    "ANTHROPIC_SMALL_FAST_MODEL", "ANTHROPIC_CUSTOM_HEADERS", "CLAUDE_CODE_OAUTH_TOKEN",
    "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY",
    "CLAUDE_CODE_SUBAGENT_MODEL",
}
_CLAUDE_MODELS = {"ANTHROPIC_MODEL", "ANTHROPIC_DEFAULT_MODEL", "ANTHROPIC_SMALL_FAST_MODEL",
                  "CLAUDE_CODE_SUBAGENT_MODEL"}


def _claude_model_setting(name):
    return name in _CLAUDE_MODELS or re.fullmatch(r"ANTHROPIC_DEFAULT_[A-Z]+_MODEL(?:_.*)?", name)


class ClaudeClient(NativeClient):
    effect = "请新开 Claude Code 会话。"

    def __init__(self, store, origin, home=None):
        super().__init__(store, origin, home or os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude",
                         "claude", "Claude CLI", ("settings.json",))

    def status(self):
        command = shutil.which("claude") or next((str(p) for p in (
            Path.home() / ".local/bin/claude.exe", Path.home() / ".local/bin/claude") if p.is_file()), None)
        override = any(value and (k in _CLAUDE_ROUTE or _claude_model_setting(k)) for k, value in os.environ.items())
        return {**super().status(), "installed": bool(command), "executable": command, "environment_override": override}

    @staticmethod
    def _settings(files):
        doc = json_object(files["settings.json"], "Claude settings.json")
        if not isinstance(doc.get("env", {}), dict):
            raise ValueError("Claude settings.json 的 env 必须是对象。")
        return doc

    def inspect(self, files, restore=False):
        doc = self._settings(files)
        env = doc.get("env", {})
        if restore:
            self.store.check_backup_relay(env.get("ANTHROPIC_BASE_URL"), client="claude")
        return "external" if doc.get("apiKeyHelper") or any(
            env.get(k) for k in _CLAUDE_ROUTE - _CLAUDE_MODELS) else "official"

    def project(self, files, provider, url, key):
        doc = self._settings(files)
        if not provider and self.inspect(files) == "official":
            return files
        previous = copy.deepcopy(doc)
        env = doc.setdefault("env", {})
        for name in list(env):
            if name in _CLAUDE_ROUTE or _claude_model_setting(name):
                env.pop(name)
        doc.pop("apiKeyHelper", None)
        doc.pop("model", None)
        if provider:
            model = provider["model"]
            env["ANTHROPIC_BASE_URL"] = url
            env[CLAUDE_AUTH[provider.get("auth_type", "auth_token")]] = key
            doc["model"] = env["ANTHROPIC_MODEL"] = model
            for family in CLAUDE_FAMILIES:
                env[f"ANTHROPIC_DEFAULT_{family.upper()}_MODEL"] = provider.get("model_aliases", {}).get(family) or model
        elif saved := self.official_files():
            defaults = self._settings(saved)
            if "model" in defaults:
                doc["model"] = defaults["model"]
            env.update({k: v for k, v in defaults.get("env", {}).items() if _claude_model_setting(k)})
        if not env:
            doc.pop("env")
        raw = files["settings.json"]
        return files if previous == doc else {"settings.json": render_config(doc, raw)}
