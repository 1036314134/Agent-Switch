"""Antigravity account snapshots, desktop gateways, and isolated CLI providers."""
from __future__ import annotations

import base64
import copy
import csv
import ctypes
import hmac
from ctypes import wintypes
from datetime import datetime, timezone
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import uuid
from urllib.parse import urlsplit

from . import antigravity_config as desktop_config
from .aggregation import MODEL_ID, model_list
from .storage import atomic_write, decode_snapshot, find_legacy_antigravity_provider, find_provider


CREDENTIAL_TARGET = "gemini:antigravity"
_THIRD_PARTY_ENV = ("GEMINI_API_KEY", "GOOGLE_GEMINI_BASE_URL", "GOOGLE_API_KEY", "CLOUD_CODE_URL")
_EFFORTS = {"low", "medium", "high", "xhigh", "max"}


def _now():
    return datetime.now(timezone.utc).isoformat()


def session_identity(credential):
    """Recognize known keyring JSON envelopes without exposing their contents."""
    try:
        raw = base64.b64decode(credential["blob_b64"], validate=True)
        if raw.startswith(b"go-keyring-base64:"):
            raw = base64.b64decode(raw.split(b":", 1)[1], validate=True)
        try:
            value = json.loads(raw)
        except (ValueError, UnicodeError):
            value = json.loads(base64.b64decode(raw, validate=True))
        if not isinstance(value, dict):
            raise ValueError
        email = value.get("id_token_email")
        if not isinstance(email, str) or not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", email):
            raise ValueError
        token_keys = ("access_token", "refresh_token", "id_token", "accessToken", "refreshToken", "token", "oauth_token")
        if not any(value.get(key) for key in token_keys):
            raise ValueError
        return email
    except (ValueError, KeyError, TypeError, UnicodeError):
        raise ValueError("Antigravity 登录凭据格式尚不受支持；没有修改登录态。") from None


class WindowsCredentialStore:
    """Read/write exactly one Windows Generic Credential; never enumerate secrets."""
    target = CREDENTIAL_TARGET
    supported = os.name == "nt"

    def _api(self):
        if os.name != "nt":
            raise ValueError("官方账号快照目前支持 Windows 凭据管理器。")

        class Attribute(ctypes.Structure):
            _fields_ = [("Keyword", wintypes.LPWSTR), ("Flags", wintypes.DWORD),
                        ("ValueSize", wintypes.DWORD), ("Value", ctypes.POINTER(ctypes.c_ubyte))]

        class Credential(ctypes.Structure):
            _fields_ = [("Flags", wintypes.DWORD), ("Type", wintypes.DWORD),
                        ("TargetName", wintypes.LPWSTR), ("Comment", wintypes.LPWSTR),
                        ("LastWritten", wintypes.FILETIME), ("CredentialBlobSize", wintypes.DWORD),
                        ("CredentialBlob", ctypes.POINTER(ctypes.c_ubyte)), ("Persist", wintypes.DWORD),
                        ("AttributeCount", wintypes.DWORD), ("Attributes", ctypes.POINTER(Attribute)),
                        ("TargetAlias", wintypes.LPWSTR), ("UserName", wintypes.LPWSTR)]

        api = ctypes.WinDLL("advapi32", use_last_error=True)
        api.CredReadW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                  ctypes.POINTER(ctypes.POINTER(Credential))]
        api.CredReadW.restype = wintypes.BOOL
        api.CredWriteW.argtypes = [ctypes.POINTER(Credential), wintypes.DWORD]
        api.CredWriteW.restype = wintypes.BOOL
        api.CredFree.argtypes = [ctypes.c_void_p]
        return api, Credential, Attribute

    def read(self):
        api, credential_type, _ = self._api()
        result = ctypes.POINTER(credential_type)()
        if not api.CredReadW(self.target, 1, 0, ctypes.byref(result)):
            error = ctypes.get_last_error()
            if error == 1168:
                return None
            raise ValueError(f"无法读取 Antigravity 指定凭据（Windows 错误 {error}）。")
        try:
            current = result.contents
            if current.TargetName != self.target or current.Type != 1:
                raise ValueError("凭据条目不匹配；没有修改登录态。")
            attributes = []
            for index in range(current.AttributeCount):
                attr = current.Attributes[index]
                attributes.append({"keyword": attr.Keyword, "flags": attr.Flags,
                                   "value_b64": base64.b64encode(ctypes.string_at(attr.Value, attr.ValueSize)).decode("ascii")})
            return {"blob_b64": base64.b64encode(ctypes.string_at(current.CredentialBlob, current.CredentialBlobSize)).decode("ascii"),
                    "username": current.UserName or "", "persist": current.Persist,
                    "comment": current.Comment or "", "attributes": attributes}
        finally:
            api.CredFree(result)

    def write(self, value):
        session_identity(value)
        api, credential_type, attribute_type = self._api()
        blob = base64.b64decode(value["blob_b64"], validate=True)
        if not 1 <= len(blob) <= 2560:
            raise ValueError("该 Antigravity 凭据超出 Windows 通用凭据支持的长度。")
        buffer = (ctypes.c_ubyte * len(blob)).from_buffer_copy(blob)
        attributes = value.get("attributes", [])
        attr_array = (attribute_type * len(attributes))()
        keep_alive = [buffer]
        for index, attr in enumerate(attributes):
            content = base64.b64decode(attr["value_b64"], validate=True)
            attr_buffer = (ctypes.c_ubyte * len(content)).from_buffer_copy(content)
            keep_alive.append(attr_buffer)
            attr_array[index] = attribute_type(attr["keyword"], attr.get("flags", 0), len(content), attr_buffer)
        persist = value.get("persist", 2)
        if persist not in (1, 2, 3):
            raise ValueError("不支持的 Windows 凭据持久化类型。")
        credential = credential_type()
        credential.Type, credential.TargetName = 1, self.target
        credential.UserName, credential.Comment = value.get("username", "antigravity"), value.get("comment", "")
        credential.CredentialBlobSize, credential.CredentialBlob = len(blob), buffer
        credential.Persist = persist
        credential.AttributeCount, credential.Attributes = len(attributes), attr_array
        if not api.CredWriteW(ctypes.byref(credential), 0):
            raise ValueError(f"无法写入 Antigravity 指定凭据（Windows 错误 {ctypes.get_last_error()}）。")


def running_clients():
    if os.name != "nt":
        return []
    try:
        result = subprocess.run(["tasklist", "/FO", "CSV", "/NH"], capture_output=True, text=True,
                                timeout=10, creationflags=subprocess.CREATE_NO_WINDOW)
        if result.returncode:
            raise ValueError("无法确认 Antigravity 是否已退出，请重试。")
        return sorted({row[0] for row in csv.reader(io.StringIO(result.stdout))
                       if row and row[0].lower() in {"antigravity.exe", "agy.exe"}})
    except (OSError, subprocess.TimeoutExpired):
        raise ValueError("无法确认 Antigravity 是否已退出，请重试。") from None


class AntigravityManager:
    def __init__(self, store, proxy_origin, *, credential_store=None, launcher=None,
                 process_checker=None, environment=None, home=None, version_reader=None):
        self.store = store
        self.proxy_origin = proxy_origin.rstrip("/")
        parsed = urlsplit(self.proxy_origin)
        if parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", "localhost", "::1"} or parsed.username or parsed.path:
            raise ValueError("Antigravity 代理必须使用本机 HTTP 服务地址。")
        self.credentials = credential_store or WindowsCredentialStore()
        self.launcher = launcher or subprocess.Popen
        self.process_checker = process_checker or running_clients
        self.environment = dict(os.environ if environment is None else environment)
        self.home = Path(home or Path.home())
        self.version_reader = version_reader or desktop_config.executable_version

    def _executable(self, surface, explicit=None):
        if explicit:
            if not isinstance(explicit, str):
                raise ValueError("请指定有效的 Antigravity 程序路径。")
            candidate = Path(explicit).expanduser()
            if not candidate.is_file() or (os.name == "nt" and candidate.suffix.lower() != ".exe"):
                raise ValueError("请指定已安装的 Antigravity 可执行文件（Windows 为 .exe）。")
            return str(candidate.resolve())
        local = Path(self.environment.get("LOCALAPPDATA", self.home / "AppData" / "Local"))
        if surface == "cli":
            candidates = [local / "agy" / "bin" / "agy.exe", self.home / ".local" / "bin" / "agy"]
            found = shutil.which("agy", path=self.environment.get("PATH", ""))
        else:
            candidates = [local / "Programs" / "antigravity" / "Antigravity.exe",
                          Path(self.environment.get("ProgramFiles", "C:/Program Files")) / "Antigravity" / "Antigravity.exe"]
            found = shutil.which("Antigravity.exe", path=self.environment.get("PATH", ""))
        return next((str(path) for path in candidates if path.is_file()), found)

    @staticmethod
    def _local_proxy_id(url):
        if not isinstance(url, str):
            return None
        parsed = urlsplit(url)
        if (parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", "localhost", "::1"}
                or parsed.username or parsed.password or parsed.query or parsed.fragment):
            return None
        match = re.fullmatch(r"/proxy/([A-Za-z0-9_-]{1,80})/?", parsed.path)
        return match[1] if match else None

    def _matches_legacy_key(self, provider, actual):
        saved = self.store.get_secret("provider:" + provider["id"]) or {}
        expected = saved.get("legacy_proxy_key")
        return bool(isinstance(expected, str) and expected and isinstance(actual, str)
                    and hmac.compare_digest(actual.encode(), expected.encode()))

    def _live_legacy_provider(self, state, route_id, key):
        provider = find_legacy_antigravity_provider(state, route_id)
        if provider and not provider.get("legacy_proxy_retired") and self._matches_legacy_key(provider, key):
            return provider
        return None

    def _restore_active_provider(self, active):
        if not isinstance(active, dict) or active.get("mode") != "provider":
            return active
        state = self.store.read()
        pid = active.get("provider_id")
        if any(p.get("client") == "antigravity" and p["id"] == pid for p in state["providers"]):
            return active
        clone = find_legacy_antigravity_provider(state, pid)
        return {**active, "provider_id": clone["id"]} if clone else None

    def _desktop_details(self, explicit=None):
        command = self._executable("desktop", explicit)
        version = self.version_reader(command) if command else None
        parts = desktop_config.version_tuple(version)
        supported = bool(parts and parts >= (2, 15, 0))
        path = desktop_config.config_path(self.home, version) if supported else None
        environment_override = any(key.startswith(desktop_config.GATEWAY_ENV_PREFIX) and value
                                   for key, value in self.environment.items())
        program_data = self.environment.get("PROGRAMDATA", self.environment.get("ProgramData", "C:/ProgramData"))
        admin_path = Path(program_data) / "Antigravity" / "admin_settings.json"
        admin_override, admin_error = False, None
        try:
            _, admin = desktop_config.read_config(admin_path)
            admin_gateway = admin.get("gateway") or {}
            admin_override = (admin_gateway.get("enabled") is not None or bool(admin.get("caCertPath"))
                              or any(admin_gateway.get(key) for key in ("url", "apiKey", "wireProtocol", "customHeaders"))
                              or any((admin.get("models") or {}).get(key) for key in desktop_config.MODEL_FIELDS))
        except ValueError:
            admin_error = "Antigravity 管理员配置无法读取；请检查文件后再切换桌面连接。"
        config, error = {}, admin_error
        if path:
            try:
                _, config = desktop_config.read_config(path)
            except ValueError as exc:
                error = str(exc)
        gateway = config.get("gateway") or {}
        enabled = desktop_config.gateway_enabled(config)
        provider_id, stale, proxy_enabled = None, False, None
        mode = "external" if enabled else "official"
        if enabled and isinstance(gateway.get("url"), str):
            try:
                state = self.store.read()
                rows = [p for p in state.get("providers", []) if p.get("client") == "antigravity"]
                route_id = self._local_proxy_id(gateway["url"])
                provider = None
                legacy_route = False
                if route_id:
                    provider = next((row for row in rows if row.get("id") == route_id), None)
                    if not provider:
                        provider = self._live_legacy_provider(state, route_id, gateway.get("apiKey"))
                        legacy_route = provider is not None
                    proxy_enabled = True if provider else None
                else:
                    model = (config.get("models") or {}).get("defaultModelId")
                    candidates = [row for row in rows if isinstance(row.get("base_url"), str)
                                  and re.sub(r"/v1(?:beta)?$", "", row["base_url"].rstrip("/")) == gateway["url"].rstrip("/")]
                    candidates.sort(key=lambda row: model not in [row.get("model"), *row.get("extra_models", [])])
                    for candidate in candidates:
                        try:
                            saved = self.store.get_secret("provider:" + candidate["id"]) or {}
                            if saved.get("api_key") == gateway.get("apiKey"):
                                provider, proxy_enabled = candidate, False
                                break
                        except ValueError:
                            continue
                if provider:
                    mode, provider_id = "provider", provider["id"]
                    try:
                        secret = self.store.get_secret("provider:" + provider_id) or {}
                        expected_url, expected_key, expected_protocol, desired_proxy = self._desktop_route(provider, secret)
                        if legacy_route and desired_proxy:
                            expected_url, expected_key = self.proxy_origin + "/proxy/" + route_id, secret["legacy_proxy_key"]
                        native_models = (config.get("models") or {}).get("list") or []
                        saved_models = model_list(provider["model"], provider.get("extra_models", []))
                        stale = (gateway["url"].rstrip("/") != expected_url or gateway.get("apiKey") != expected_key
                                 or gateway.get("wireProtocol") != expected_protocol or desired_proxy != proxy_enabled
                                 or (config.get("models") or {}).get("defaultModelId") != provider.get("model")
                                 or not isinstance(native_models, list)
                                 or [entry.get("modelId") for entry in native_models if isinstance(entry, dict)] != saved_models)
                    except ValueError:
                        stale = True
            except ValueError:
                error = "Antigravity Gateway 地址格式无效；请重新应用服务商配置。"
        if error:
            mode = "unknown"
        elif admin_override or environment_override:
            mode, provider_id = "external", None
        if not command:
            reason = "尚未找到 Antigravity 桌面应用；可选择已安装的 Antigravity.exe。"
        elif not supported:
            reason = "桌面第三方 API 需要 Antigravity 2.15.0 或更新版本；无法确认版本时请指定正确的程序路径。"
        elif admin_override:
            reason = "Antigravity 管理员设置覆盖桌面连接；请先调整管理员设置。"
        elif error:
            reason = error
        else:
            reason = "支持桌面原生 Gateway，可使用 OpenAI 兼容或 Gemini 原生 API。应用配置后需重新启动 Antigravity。"
        return {"installed": bool(command), "executable": command, "version": version,
                "official_supported": bool(command), "provider_supported": supported and not admin_override and not error,
                "config_supported": supported and not admin_override and not error,
                "config_path": str(path) if path else None, "reason": reason,
                "gateway": {"mode": mode, "provider_id": provider_id, "configured": enabled,
                            "environment_override": bool(environment_override), "admin_override": admin_override,
                            "proxy_enabled": proxy_enabled, "stale": stale, "error": error}}

    def status(self):
        error, email, available = None, None, False
        supported = bool(getattr(self.credentials, "supported", True))
        if supported:
            try:
                credential = self.credentials.read()
                available = credential is not None
                if credential:
                    email = session_identity(credential)
            except ValueError as exc:
                error = str(exc)
        cli = self._executable("cli")
        state = self.store.read()
        return {"platform": os.name,
                "credential": {"target": CREDENTIAL_TARGET, "supported": supported,
                               "available": available, "compatible": bool(email), "email": email,
                               "error": error, "reason": "仅识别 gemini:antigravity 的兼容 JSON 登录态；旧版 IDE 登录格式需单独适配。"},
                "cli": {"installed": bool(cli), "executable": cli, "official_supported": bool(cli),
                        "provider_supported": bool(cli), "reason": "支持 Google 登录及 Gemini 兼容 API；使用独立目录和进程环境。" if cli else
                        "尚未找到 agy CLI。官方 Windows 默认位置为 %LOCALAPPDATA%\\agy\\bin\\agy.exe，也可在启动时指定路径。"},
                "desktop": self._desktop_details(),
                "accounts": state.get("antigravity_accounts", []), "active": state.get("active", {}).get("antigravity")}

    def _assert_stopped(self):
        if self.process_checker():
            raise ValueError("请先退出 Antigravity 桌面和 agy CLI，再切换官方账号，避免旧会话覆盖登录态。")

    def save_account(self, name):
        name = str(name or "").strip()
        if not name or len(name) > 80:
            raise ValueError("账号名称需为 1 至 80 个字符。")
        with self.store.lock:
            credential = self.credentials.read()
            if not credential:
                raise ValueError("没有发现兼容的 Antigravity 官方登录态；请先在官方客户端登录。")
            email = session_identity(credential)
            accounts = self.store.read().get("antigravity_accounts", [])
            if any(row["name"] == name and row.get("email") != email for row in accounts):
                raise ValueError("该名称已用于另一个账号，请使用不同名称。")
            existing = next((row for row in accounts if row.get("email") == email), None)
            account = {"id": existing["id"] if existing else uuid.uuid4().hex,
                       "name": name, "email": email, "saved_at": _now()}
            self.store.put_secret("antigravity:" + account["id"], {"credential": credential})
            def update(state):
                rows = state.setdefault("antigravity_accounts", [])
                rows[:] = [row for row in rows if row["id"] != account["id"]] + [account]
            self.store.update(update)
            return {"account": account, "created": existing is None}

    def _verified_write(self, target, previous):
        try:
            self.credentials.write(target)
            actual = self.credentials.read()
            if not actual or actual["blob_b64"] != target["blob_b64"] or actual.get("username") != target.get("username"):
                raise ValueError("Antigravity 凭据写入后校验未通过。")
        except Exception:
            try:
                self.credentials.write(previous)
                restored = self.credentials.read()
                if not restored or restored["blob_b64"] != previous["blob_b64"]:
                    raise ValueError
            except Exception:
                raise ValueError("Antigravity 切换失败且自动恢复未通过；请使用加密备份恢复或在官方客户端重新登录。") from None
            raise ValueError("Antigravity 切换失败，原登录态已恢复。") from None

    def _account_switch_inputs(self, account_id):
        """Validate saved and live sessions before changing desktop configuration."""
        self._assert_stopped()
        state = self.store.read()
        account = next((row for row in state.get("antigravity_accounts", []) if row["id"] == account_id), None)
        if not account:
            raise ValueError("未找到保存的 Antigravity 账号。")
        secret = self.store.get_secret("antigravity:" + account_id)
        if not secret or "credential" not in secret:
            raise ValueError("该账号的本机加密凭据不可用，请重新保存。")
        target = secret["credential"]
        if session_identity(target) != account["email"]:
            raise ValueError("账号和保存的凭据不一致；没有修改登录态。")
        previous = self.credentials.read()
        if not previous:
            raise ValueError("当前官方登录态缺失，请先在官方客户端重新登录后再切换。")
        outgoing_email = session_identity(previous)
        return state, account, target, previous, outgoing_email

    def switch_account(self, account_id):
        with self.store.lock:
            state, account, target, previous, outgoing_email = self._account_switch_inputs(account_id)
            backup_id = self.store.backup("antigravity-credential", {"target": CREDENTIAL_TARGET,
                                          "credential": previous, "active": state.get("active", {}).get("antigravity")})
            outgoing = next((row for row in state.get("antigravity_accounts", []) if row.get("email") == outgoing_email), None)
            if outgoing and outgoing["id"] != account_id:
                self.store.put_secret("antigravity:" + outgoing["id"], {"credential": previous})
            # Switching to the live account must retain its newest rotating tokens.
            if outgoing_email == account["email"]:
                target = previous
                self.store.put_secret("antigravity:" + account_id, {"credential": previous})
            self._verified_write(target, previous)
            self.store.update(lambda value: value.setdefault("active", {}).update(
                {"antigravity": {"mode": "official", "account_id": account_id}}))
            return {"account": account, "backup_id": backup_id, "restart_required": True,
                    "message": "官方登录态已切换；重新启动 Antigravity 后生效。"}

    def restore_backup(self, payload):
        if payload.get("target") != CREDENTIAL_TARGET:
            raise ValueError("备份不属于 Antigravity 指定凭据条目。")
        with self.store.lock:
            self._assert_stopped()
            target = payload["credential"]
            session_identity(target)
            previous = self.credentials.read()
            if not previous:
                raise ValueError("当前凭据缺失，请先通过官方客户端登录后恢复。")
            session_identity(previous)
            backup_id = self.store.backup("antigravity-credential", {"target": CREDENTIAL_TARGET,
                                         "credential": previous, "active": self.store.read().get("active", {}).get("antigravity")})
            restored_active = self._restore_active_provider(payload.get("active"))
            self._verified_write(target, previous)
            self.store.update(lambda state: state.setdefault("active", {}).update({"antigravity": restored_active}))
            return {"restored": True, "backup_id": backup_id, "restart_required": True}

    def _assert_desktop_stopped(self):
        if any(str(client).lower() == "antigravity.exe" for client in self.process_checker()):
            raise ValueError("请先完全退出 Antigravity 桌面应用，再应用 API 配置；运行中的窗口不会重新读取连接设置。")

    @staticmethod
    def _defaults_key(path):
        return "antigravity-desktop-defaults:" + str(path.resolve()).casefold()

    def _desktop_provider(self, provider_id):
        if not isinstance(provider_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", provider_id):
            raise ValueError("供应商标识格式无效。")
        provider = next((row for row in self.store.read().get("providers", []) if row.get("id") == provider_id), None)
        if not provider or provider.get("client") != "antigravity" or provider.get("protocol") not in {"openai", "gemini"}:
            raise ValueError("请选择属于 Antigravity 的 OpenAI Chat Completions 或 Gemini 原生服务商。")
        model = provider.get("model")
        if not isinstance(model, str) or not MODEL_ID.fullmatch(model):
            raise ValueError("请先为服务商配置合法的 API 模型 ID。")
        models = model_list(model, provider.get("extra_models", []))
        if provider["protocol"] == "gemini" and any(not re.fullmatch(r"[A-Za-z0-9_.-]+", mid) for mid in models):
            raise ValueError("Gemini 原生协议的模型 ID 只能包含字母、数字、点、横线或下划线。")
        secret = self.store.get_secret("provider:" + provider_id)
        if not secret or not secret.get("api_key") or not secret.get("proxy_key"):
            raise ValueError("供应商密钥尚未配置，请先保存服务商。")
        return provider, secret

    def _desktop_route(self, provider, secret):
        proxied = self.store.read().get("settings", {}).get("antigravity_proxy_enabled", True) is not False
        protocol = "openai" if provider.get("protocol") == "openai" else "genai"
        if proxied:
            return self.proxy_origin + "/proxy/" + provider["id"], secret.get("proxy_key"), protocol, True
        url = re.sub(r"/v1(?:beta)?$", "", str(provider.get("base_url", "")).rstrip("/"))
        parsed = urlsplit(url)
        if (parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password
                or parsed.query or parsed.fragment or any(char.isspace() for char in url) or "\\" in url):
            raise ValueError("客户端直连需要已保存的 HTTPS 服务商地址。")
        return url, secret.get("api_key"), protocol, False

    @staticmethod
    def _restore_config_file(path, raw):
        if raw is None:
            if path.exists():
                path.unlink()  # Revert only the file created by this configuration transaction.
        else:
            atomic_write(path, raw)
        restored = path.read_bytes() if path.exists() else None
        if restored != raw:
            raise OSError("configuration restore verification failed")

    def _save_desktop_state(self, active, retire_legacy_ids):
        def update(state):
            state.setdefault("active", {})["antigravity"] = active
            for provider_id in retire_legacy_ids:
                provider = find_provider(state, provider_id, "antigravity")
                provider["legacy_proxy_retired"] = True
        self.store.update(update)

    def _commit_desktop(self, path, previous, raw, active, defaults=None, *, restore_defaults=False, retire_legacy_ids=()):
        defaults_key = self._defaults_key(path)
        old_defaults = self.store.get_secret(defaults_key)
        backup_id = self.store.backup("antigravity-desktop-config", {
            "path": str(path.resolve()), "config": base64.b64encode(previous).decode("ascii") if previous is not None else None,
            "defaults": old_defaults, "active": self.store.read().get("active", {}).get("antigravity")})
        if (path.read_bytes() if path.exists() else None) != previous:
            raise ValueError("Antigravity 配置在读取后发生变化；没有覆盖，请重新应用。")
        try:
            if raw is None:
                self._restore_config_file(path, None)
            else:
                atomic_write(path, raw)
                if path.read_bytes() != raw:
                    raise OSError("configuration verification failed")
            if defaults is not None or restore_defaults:
                self.store.put_secret(defaults_key, defaults)
            self._save_desktop_state(active, retire_legacy_ids)
        except (OSError, ValueError):
            try:
                self._restore_config_file(path, previous)
                self.store.put_secret(defaults_key, old_defaults)
            except (OSError, ValueError):
                raise ValueError(f"桌面配置应用失败，自动恢复也未完成；请从备份 {backup_id} 恢复。") from None
            raise ValueError(f"桌面配置应用失败，原配置已恢复；加密备份编号为 {backup_id}。") from None
        return backup_id

    def configure_desktop(self, mode, provider_id=None, executable=None):
        if not isinstance(mode, str) or mode not in {"official", "provider"}:
            raise ValueError("不支持的 Antigravity 桌面连接方式。")
        with self.store.lock:
            detail = self._desktop_details(executable)
            if not detail["config_supported"]:
                raise ValueError(detail["reason"])
            self._assert_desktop_stopped()
            path = Path(detail["config_path"])
            previous, current = desktop_config.read_config(path)
            defaults_key = self._defaults_key(path)
            saved_defaults = self.store.get_secret(defaults_key)
            if saved_defaults is not None and (not isinstance(saved_defaults, dict) or not isinstance(saved_defaults.get("models", {}), dict)):
                raise ValueError("已保存的官方模型设置无法读取；没有修改桌面配置。")
            baseline = None
            retire_legacy_ids = set()
            if desktop_config.gateway_enabled(current):
                gateway = current["gateway"]
                route_id = self._local_proxy_id(gateway.get("url"))
                outgoing = self._live_legacy_provider(self.store.read(), route_id, gateway.get("apiKey")) if route_id else None
                if outgoing:
                    retire_legacy_ids.add(outgoing["id"])
            if mode == "provider":
                provider, secret = self._desktop_provider(provider_id)
                if provider.get("legacy_proxy_id") and not provider.get("legacy_proxy_retired"):
                    retire_legacy_ids.add(provider["id"])
                if saved_defaults is None or not desktop_config.gateway_enabled(current) or detail["gateway"]["mode"] == "external":
                    baseline = {"models": desktop_config.model_defaults(current)}
                url, key, _, proxied = self._desktop_route(provider, secret)
                target = desktop_config.provider_config(current, url, key, provider["protocol"], provider["model"],
                                                        provider.get("extra_models", []))
                active = {"mode": mode, "surface": "desktop", "provider_id": provider_id, "account_id": None, "proxy_enabled": proxied}
            else:
                defaults = (saved_defaults or {}).get("models", {}) if desktop_config.gateway_enabled(current) else desktop_config.model_defaults(current)
                target = desktop_config.official_config(current, defaults)
                active = {"mode": mode, "surface": "desktop", "provider_id": None, "account_id": None}
            backup_id = None
            if target != current:
                backup_id = self._commit_desktop(path, previous, desktop_config.render_config(target, previous), active,
                                                 baseline, retire_legacy_ids=retire_legacy_ids)
            else:
                if baseline is not None:
                    self.store.put_secret(defaults_key, baseline)
                self._save_desktop_state(active, retire_legacy_ids)
            message = "已恢复官方 Google 连接；重新启动 Antigravity 后生效。"
            if mode == "provider":
                message = "桌面 API 服务商已配置；重新启动 Antigravity 后生效。"
                message += " Agent Switch 需保持运行以转发请求。" if proxied else " 客户端直接连接服务商；API 密钥已写入 Antigravity 本机配置。"
            if detail["gateway"]["environment_override"]:
                message += " 当前启动环境存在 Gateway 覆盖，请从 Agent Switch 启动客户端。"
            return {**active, "backup_id": backup_id, "config_path": str(path), "restart_required": True,
                    "message": message, "gateway": self._desktop_details(executable)["gateway"]}

    def restore_desktop_backup(self, payload):
        with self.store.lock:
            self._assert_desktop_stopped()
            paths = {self.home / ".gemini" / "config" / "config.json", self.home / ".antigravity" / "settings.json"}
            path = Path(payload.get("path", ""))
            if path.resolve() not in {candidate.resolve() for candidate in paths} or "config" not in payload:
                raise ValueError("备份不属于当前用户的 Antigravity 桌面配置。")
            try:
                target = decode_snapshot(payload["config"])
                config = desktop_config.parse_config(target) if target is not None else {}
            except (ValueError, UnicodeError, TypeError):
                raise ValueError("Antigravity 桌面备份格式无效；没有覆盖当前配置。") from None
            migrated_gateway = False
            if desktop_config.gateway_enabled(config):
                gateway = config["gateway"]
                self.store.check_backup_relay(gateway.get("url"), client="antigravity")
                route_id = self._local_proxy_id(gateway.get("url"))
                if route_id:
                    clone = find_legacy_antigravity_provider(self.store.read(), route_id)
                    if clone and not self._matches_legacy_key(clone, gateway.get("apiKey")):
                        raise ValueError("备份中的旧 Antigravity 代理密钥已失效，请重新启用该服务商。")
                    if clone and clone.get("legacy_proxy_retired"):
                        secret = self.store.get_secret("provider:" + clone["id"]) or {}
                        if not secret.get("proxy_key"):
                            raise ValueError("缺少 Antigravity 专属代理密钥，请重新启用该服务商。")
                        gateway.update(url=self.proxy_origin + "/proxy/" + clone["id"], apiKey=secret["proxy_key"])
                        target = desktop_config.render_config(config, target)
                        migrated_gateway = True
            try:
                previous = path.read_bytes() if path.exists() else None
            except OSError:
                raise ValueError("当前 Antigravity 桌面配置无法读取；没有覆盖原文件。") from None
            active = self._restore_active_provider(payload.get("active"))
            backup_id = self._commit_desktop(path, previous, target, active, payload.get("defaults"), restore_defaults=True)
            message = ("已恢复桌面配置，旧共享代理已替换为 Antigravity 专属代理。请重新启动客户端。"
                       if migrated_gateway else "Antigravity 桌面配置备份已恢复；重新启动客户端后生效。")
            return {"restored": True, "backup_id": backup_id, "restart_required": True,
                    "message": message}

    def launch(self, mode, account_id=None, provider_id=None, executable=None, surface="cli"):
        with self.store.lock:
            return self._launch(mode, account_id, provider_id, executable, surface)

    def _launch(self, mode, account_id, provider_id, executable, surface):
        if not isinstance(mode, str) or mode not in {"official", "provider"} or not isinstance(surface, str) or surface not in {"cli", "desktop"}:
            raise ValueError("不支持的 Antigravity 启动模式。")
        command = self._executable(surface, executable)
        if not command:
            raise ValueError("未找到 Antigravity 可执行文件；请安装相应官方客户端或指定其可执行文件路径。")
        env = self.environment.copy()
        for key in list(env):
            if key in _THIRD_PARTY_ENV or key.startswith(desktop_config.GATEWAY_ENV_PREFIX):
                env.pop(key, None)
        args = [command]
        desktop_result = None
        if surface == "desktop":
            if mode == "official" and account_id:
                self._account_switch_inputs(account_id)
            desktop_result = self.configure_desktop(mode, provider_id, command)
            if mode == "official" and account_id:
                self.switch_account(account_id)
            if mode == "provider":
                provider, secret = self._desktop_provider(provider_id)
                url, key, protocol, _ = self._desktop_route(provider, secret)
                env.update({"AGY_LLM_GATEWAY_URL": url,
                            "AGY_LLM_GATEWAY_API_KEY": key,
                            "AGY_LLM_GATEWAY_WIRE_PROTOCOL": protocol,
                            "AGY_LLM_GATEWAY_MODELS": ",".join(model_list(provider["model"], provider.get("extra_models", [])))})
        elif mode == "provider":
            provider = next((row for row in self.store.read().get("providers", []) if row["id"] == provider_id), None)
            if not provider or provider.get("client") != "antigravity" or provider.get("protocol") != "gemini":
                raise ValueError("Antigravity CLI 需要属于 Antigravity 的 Gemini 服务商。")
            if not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", provider_id or ""):
                raise ValueError("供应商标识格式无效。")
            secret = self.store.get_secret("provider:" + provider_id)
            if not secret or not secret.get("api_key") or not secret.get("proxy_key"):
                raise ValueError("供应商密钥尚未配置。")
            effort = provider.get("effort")
            if effort and effort not in _EFFORTS:
                raise ValueError("Antigravity 支持的思考强度为 low、medium、high、xhigh、max，且取决于所选模型。")
            private = self.store.root / "antigravity" / "profiles" / provider_id
            settings_path = private / "antigravity-cli" / "settings.json"
            settings = {}
            if settings_path.exists():
                try:
                    settings = json.loads(settings_path.read_text(encoding="utf-8"))
                except (ValueError, OSError):
                    raise ValueError("私有 Antigravity 配置无法读取；没有覆盖原文件。") from None
                if not isinstance(settings, dict):
                    raise ValueError("私有 Antigravity 配置格式无效。")
            settings["modelProvider"] = "gemini"
            if provider.get("antigravity_model"):
                settings["model"] = str(provider["antigravity_model"])
            else:
                settings.pop("model", None)
            settings_path.parent.mkdir(parents=True, exist_ok=True)
            temp = settings_path.with_suffix(".tmp")
            temp.write_text(json.dumps(settings, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(temp, settings_path)
            args.append("--gemini_dir=" + str(private))
            if effort:
                args.extend(["--effort", effort])
            env["GEMINI_API_KEY"] = secret["proxy_key"]
            env["GOOGLE_GEMINI_BASE_URL"] = self.proxy_origin + "/proxy/" + provider_id
        else:
            if surface == "cli":
                settings_path = self.home / ".gemini" / "antigravity-cli" / "settings.json"
                if settings_path.exists():
                    try:
                        settings = json.loads(settings_path.read_text(encoding="utf-8"))
                    except (ValueError, OSError):
                        raise ValueError("官方 Antigravity CLI 配置无法读取。") from None
                    if settings.get("modelProvider"):
                        raise ValueError("官方 CLI 的全局配置仍设置了 modelProvider，请先在客户端恢复官方认证；本软件没有覆盖该配置。")
            for shared in (self.home / ".gemini/config/config.json", self.home / ".antigravity/settings.json"):
                _, shared_config = desktop_config.read_config(shared)
                if desktop_config.gateway_enabled(shared_config):
                    raise ValueError("桌面 Gateway 配置仍已启用；请先恢复官方连接，再启动官方 CLI，避免共享配置改变请求路由。")
            if account_id:
                self.switch_account(account_id)
        flags = subprocess.CREATE_NEW_CONSOLE if os.name == "nt" and surface == "cli" else 0
        try:
            process = self.launcher(args, env=env, cwd=str(self.home), creationflags=flags)
        except OSError:
            message = "桌面连接配置已保存，但 Antigravity 启动失败；请检查程序路径后重试。" if desktop_result else "Antigravity 启动失败，请检查可执行文件和本机权限。"
            raise ValueError(message) from None
        active = {"mode": mode, "surface": surface, "provider_id": provider_id if mode == "provider" else None,
                  "account_id": account_id if mode == "official" else None}
        if surface == "desktop" and mode == "provider":
            active["proxy_enabled"] = desktop_result["proxy_enabled"]
        self.store.update(lambda state: state.setdefault("active", {}).update({"antigravity": active}))
        if surface == "desktop":
            message = "已启动 Antigravity 桌面应用，使用官方 Google 连接。"
            if mode == "provider":
                message = ("已启动 Antigravity 桌面应用，请保持 Agent Switch 运行。发送消息后可查看最近转发诊断。"
                           if desktop_result["proxy_enabled"] else "已启动 Antigravity 桌面应用，客户端将直连所选 API 服务商。")
        else:
            message = "已启动客户端。第三方 CLI 使用独立设置目录；实际请求通过本机代理记录。" if mode == "provider" else "已启动官方客户端，登录或令牌续期由客户端完成。"
        return {"pid": process.pid, **active, "executable": command, "restart_required": False,
                "backup_id": desktop_result["backup_id"] if desktop_result else None, "message": message}
