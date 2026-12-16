"""DeepSeek Harness profile patches and versioned credential references."""
from __future__ import annotations

from contextlib import contextmanager, ExitStack
import copy
import io
import os
from pathlib import Path
import re
import shutil
import warnings

from ruamel.yaml import YAML
from ruamel.yaml.error import YAMLError

from .client_config import NativeClient, read_file


PROFILES = ("web", "desktop", "headless", "acp")
PATCHES = tuple(f"profiles/{name}/cordis.patch.yml" for name in PROFILES)
CREDENTIALS = ".credentials.yaml"
APIS = {"openai": "openai-completions", "responses": "openai-responses", "anthropic": "anthropic-messages"}


def _yaml():
    codec = YAML(typ="rt", pure=True)
    codec.preserve_quotes = True
    codec.width = 2048
    return codec


def _load(raw, name):
    credentials = name == CREDENTIALS
    if not raw or not raw.strip():
        return {"version": 1, "refs": {}, "records": {}} if credentials else []
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error")
            # Round-trip comments retain their original line endings, unlike nodes.
            doc = _yaml().load(raw.decode("utf-8-sig").replace("\r\n", "\n"))
    except (YAMLError, ValueError, TypeError, RecursionError, Warning, IndexError, KeyError):
        # Parser exceptions may contain the offending line, including a credential.
        raise ValueError(f"DeepSeek Harness 的 {name} 不是有效的 YAML。") from None
    if credentials:
        if doc == {}:
            doc.update(version=1, refs={}, records={})
        if (not isinstance(doc, dict) or type(doc.get("version")) is not int or doc["version"] != 1
                or any(doc.get(k) is not None and not isinstance(doc[k], dict) for k in ("refs", "records"))):
            raise ValueError("DeepSeek Harness 凭据格式不受支持，请先用客户端完成迁移。")
        if any(not isinstance(k, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", k)
               or not isinstance(v, str) or not v for k, v in (doc.get("refs") or {}).items()):
            raise ValueError("DeepSeek Harness 凭据引用无效，请先在客户端检查已保存的密钥。")
    elif not isinstance(doc, list) or any(not isinstance(entry, dict) for entry in doc):
        raise ValueError(f"DeepSeek Harness 的 {name} 必须是 YAML 补丁列表。")
    return doc


def _dump(doc, raw, name):
    try:
        stream = io.StringIO()
        _yaml().dump(doc, stream)
        text = stream.getvalue()
        if raw and b"\r\n" in raw:
            text = text.replace("\n", "\r\n")
        data = text.encode("utf-8-sig" if raw and raw.startswith(b"\xef\xbb\xbf") else "utf-8")
        _load(data, name)
        return data
    except (YAMLError, ValueError, TypeError, RecursionError):
        raise ValueError(f"无法安全更新 {name}，原配置已保留。") from None


def _row(rows, name):
    matches = [item for item in rows if item.get("id") == name]
    if len(matches) > 1:
        raise ValueError(f"DeepSeek Harness 存在重复的 {name} 配置。")
    if matches and not isinstance(matches[0].get("config", {}), dict):
        raise ValueError(f"DeepSeek Harness 的 {name} 配置无效。")
    return matches[0] if matches else None


def _providers(rows):
    plugin = _row(rows, "llm-pi-ai")
    providers = (plugin or {}).get("config", {}).get("providers", {})
    if not isinstance(providers, dict):
        raise ValueError("DeepSeek Harness 的 providers 必须是映射。")
    return providers


def _identity(pid):
    return "agent-switch-" + pid, "AGENT_SWITCH_DSH_" + pid.upper() + "_API_KEY"


def _check_editable(*nodes):
    # A change to an anchored or merged mapping can also change an unrelated plugin.
    for node in nodes:
        if (getattr(getattr(node, "anchor", None), "value", None)
                or getattr(getattr(node, "tag", None), "value", None) or getattr(node, "merge", None)):
            raise ValueError("要更新的 DeepSeek Harness 配置使用 YAML 锚点、合并或标签，请先在客户端解除引用。")


class DshClient(NativeClient):
    effect = "新会话使用所选默认模型，已有会话请重新选择模型。"

    def __init__(self, store, origin, home=None):
        super().__init__(store, origin, home or os.environ.get("DSH_HOME") or Path.home() / ".dsh",
                         "dsh", "DeepSeek Harness", (*PATCHES, CREDENTIALS))

    def _included(self, name):
        path = self.home / name
        return name in PATCHES[:2] or path.exists() or path.with_name("cordis.yml").is_file()

    def paths(self):
        seen = set()
        paths = [CREDENTIALS]
        for name in PATCHES:
            path = self.home / name
            if self._included(name) and path.resolve() not in seen:
                paths.append(name)
                seen.add(path.resolve())
        return paths

    @contextmanager
    def writing(self, paths):
        # Coordinate with native writers. Never break a lock held by another program.
        with ExitStack() as stack:
            for name in sorted(paths):
                lock = self.home / (name + ".lock")
                try:
                    lock.mkdir(parents=True)
                except FileExistsError:
                    raise ValueError(f"DeepSeek Harness 正在更新 {name}，请稍后重试。") from None
                stack.callback(lock.rmdir)
            yield

    def status(self):
        command = shutil.which("dsh")
        return {**super().status(), "installed": bool(command), "executable": command,
                "profiles": [profile for profile, path in zip(PROFILES, PATCHES) if self._included(path)]}

    def inspect(self, files, restore=False):
        if CREDENTIALS not in files or PATCHES[0] not in files:
            raise ValueError("DeepSeek Harness 配置备份不完整。")
        _load(files[CREDENTIALS], CREDENTIALS)
        root = _load(read_file(self.home / "cordis.patch.yml"), "cordis.patch.yml")
        if not restore and any(_row(root, name) for name in ("llm-pi-ai", "agent-default-model", "credentials")):
            raise ValueError("DSH_HOME 下的 cordis.patch.yml 会覆盖配置，请先检查全局模型和凭据设置。")
        mode = "official"
        for name, raw in files.items():
            if name == CREDENTIALS:
                continue
            rows = _load(raw, name)
            default = (_row(rows, "agent-default-model") or {}).get("config", {})
            if default.get("provider") not in (None, "deepseek-official"):
                mode = "external"
            providers = _providers(rows)
            if restore:
                for route in providers.values():
                    if isinstance(route, dict):
                        self.store.check_backup_relay(route.get("baseURL"), client="dsh")
        return mode

    def project(self, files, provider, url, key):
        active = self.store.read()["active"].get("dsh") or {}
        prior_id = active.get("provider_id")
        old_name, old_ref = _identity(prior_id) if prior_id else (None, None)
        credentials = _load(files[CREDENTIALS], CREDENTIALS)
        _check_editable(credentials, credentials.get("refs"))
        original = copy.deepcopy(credentials)
        refs = credentials.get("refs") or {}
        if provider:
            ident, ref = _identity(provider["id"])
            if ref != old_ref and ref in refs:
                raise ValueError("DeepSeek Harness 已存在同名凭据，未覆盖该凭据。")
            route = {"displayName": provider["name"], "api": APIS[provider["protocol"]],
                     "baseURL": url, "apiKeyEnv": ref,
                     "models": [{"id": mid} for mid in [provider["model"], *provider.get("extra_models", [])]]}
            refs[ref] = key
            credentials["refs"] = refs
        else:
            ident = None
        saved = {} if provider else self.official_files()
        target = dict(files)
        for path, raw in files.items():
            if path == CREDENTIALS:
                continue
            rows = _load(raw, path)
            before = copy.deepcopy(rows)
            plugin = _row(rows, "llm-pi-ai")
            default = _row(rows, "agent-default-model")
            providers = _providers(rows)
            _check_editable(rows, plugin, (plugin or {}).get("config"), providers,
                            default, (default or {}).get("config"))
            if old_ref and any(k != old_name and isinstance(v, dict) and v.get("apiKeyEnv") == old_ref
                               for k, v in providers.items()):
                raise ValueError("其他 DeepSeek Harness 服务商仍引用当前凭据，请先修改其凭据引用。")
            if old_name and old_name in providers:
                old = providers[old_name]
                if not isinstance(old, dict) or old.get("apiKeyEnv") != old_ref:
                    raise ValueError("DeepSeek Harness 的托管服务商已被外部修改，请先检查其凭据引用。")
                if old_name != ident:
                    del providers[old_name]
            if provider:
                if ident != old_name and ident in providers:
                    raise ValueError("DeepSeek Harness 已存在同名服务商，未覆盖该配置。")
                if plugin is None:
                    plugin = {"id": "llm-pi-ai"}
                    rows.append(plugin)
                if plugin.get("disabled") or (default or {}).get("disabled"):
                    raise ValueError("当前 DeepSeek Harness 配置禁用了模型插件，请先在客户端启用。")
                plugin.setdefault("config", {}).setdefault("providers", {})[ident] = route
                if default is None:
                    default = {"id": "agent-default-model"}
                    rows.append(default)
                selection = default.setdefault("config", {})
                selection.update(provider=ident, model=provider["model"])
                selection.pop("reasoningEffort", None)
                if provider.get("effort"):
                    selection["reasoningEffort"] = provider["effort"]
                access = _row(rows, "credentials")
                if access and access.get("disabled"):
                    raise ValueError(f"{path} 禁用了凭据读取，请先在客户端启用。")
                if path == PATCHES[2] and access is None:
                    rows.append({"id": "credentials", "disabled": False})
            else:
                # Restore just the previous selection, retaining changes to other plugins.
                prior = _load(saved.get(path), path)
                if default and default.get("config", {}).get("provider") not in (None, "deepseek-official"):
                    defaults = (_row(prior, "agent-default-model") or {}).get("config", {})
                    for field in ("provider", "model", "reasoningEffort"):
                        default["config"].pop(field, None)
                        if field in defaults:
                            default["config"][field] = defaults[field]
                    if not default["config"]:
                        default.pop("config")
                    if set(default) == {"id"}:
                        rows.remove(default)
                if (old_name and plugin == {"id": "llm-pi-ai", "config": {"providers": {}}}
                        and not _row(prior, "llm-pi-ai")):
                    rows.remove(plugin)
                if path == PATCHES[2] and path in saved and not _row(prior, "credentials"):
                    access = _row(rows, "credentials")
                    if access == {"id": "credentials", "disabled": False}:
                        rows.remove(access)
            if rows != before:
                target[path] = _dump(rows, raw, path)
        if old_ref and old_name != ident:
            refs.pop(old_ref, None)
        if original != credentials:
            target[CREDENTIALS] = _dump(credentials, files[CREDENTIALS], CREDENTIALS)
        return target
