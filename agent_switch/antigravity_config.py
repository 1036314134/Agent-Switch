"""Native Antigravity desktop gateway configuration, without upstream credentials."""
from __future__ import annotations

import copy
import ctypes
import json
import os
from pathlib import Path
import re


GATEWAY_ENV_PREFIX = "AGY_LLM_GATEWAY_"
MODEL_FIELDS = ("defaultModelId", "list", "listSource")


def executable_version(executable):
    """Read PE version metadata without executing the desktop application."""
    if os.name != "nt" or not executable:
        return None
    try:
        api = ctypes.WinDLL("version", use_last_error=True)
        api.GetFileVersionInfoSizeW.argtypes = [ctypes.c_wchar_p, ctypes.POINTER(ctypes.c_uint32)]
        api.GetFileVersionInfoSizeW.restype = ctypes.c_uint32
        api.GetFileVersionInfoW.argtypes = [ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p]
        api.GetFileVersionInfoW.restype = ctypes.c_int
        api.VerQueryValueW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p,
                                      ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.c_uint32)]
        api.VerQueryValueW.restype = ctypes.c_int
        size = api.GetFileVersionInfoSizeW(str(executable), None)
        if not size:
            return None
        buffer = ctypes.create_string_buffer(size)
        if not api.GetFileVersionInfoW(str(executable), 0, size, buffer):
            return None
        value, length = ctypes.c_void_p(), ctypes.c_uint32()
        if not api.VerQueryValueW(buffer, "\\", ctypes.byref(value), ctypes.byref(length)) or length.value < 52:
            return None
        info = ctypes.cast(value, ctypes.POINTER(ctypes.c_uint32))
        if info[0] != 0xFEEF04BD:
            return None
        major, minor, patch = info[2] >> 16, info[2] & 0xFFFF, info[3] >> 16
        return f"{major}.{minor}.{patch}"
    except (OSError, ValueError, AttributeError):
        return None


def version_tuple(version):
    if not isinstance(version, str) or not re.fullmatch(r"\d+\.\d+\.\d+(?:\.\d+)?", version):
        return None
    return tuple(int(part) for part in version.split(".")[:3])


def config_path(home, version):
    parts = version_tuple(version)
    if parts is None or parts < (2, 15, 0):
        raise ValueError("桌面 API 配置需要 Antigravity 2.15.0 或更新版本；请指定已安装的程序路径以确认版本。")
    if parts >= (2, 30, 0):
        return Path(home) / ".gemini" / "config" / "config.json"
    return Path(home) / ".antigravity" / "settings.json"


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError()
        result[key] = value
    return result


def _invalid_constant(value):
    raise ValueError()


def _standard_json(text):
    """Remove HuJSON comments and trailing commas without touching string data."""
    chars = list(text)
    quoted, escaped, index = False, False, 0
    while index < len(chars):
        char = chars[index]
        if quoted:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                quoted = False
            index += 1
            continue
        if char == '"':
            quoted = True
        elif char == "/" and index + 1 < len(chars) and chars[index + 1] in {"/", "*"}:
            block = chars[index + 1] == "*"
            chars[index] = chars[index + 1] = " "
            index += 2
            if block:
                while index + 1 < len(chars) and not (chars[index] == "*" and chars[index + 1] == "/"):
                    if chars[index] not in "\r\n":
                        chars[index] = " "
                    index += 1
                if index + 1 >= len(chars):
                    raise ValueError()
                chars[index] = chars[index + 1] = " "
                index += 2
            else:
                while index < len(chars) and chars[index] not in "\r\n":
                    chars[index] = " "
                    index += 1
            continue
        index += 1
    quoted, escaped = False, False
    for index, char in enumerate(chars):
        if quoted:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                quoted = False
        elif char == '"':
            quoted = True
        elif char == ",":
            following = index + 1
            while following < len(chars) and chars[following].isspace():
                following += 1
            if following < len(chars) and chars[following] in "}]":
                chars[index] = " "
    return "".join(chars)


def parse_config(raw):
    config = json.loads(_standard_json(raw.decode("utf-8-sig")), object_pairs_hook=_unique_object,
                        parse_constant=_invalid_constant)
    if not isinstance(config, dict):
        raise ValueError()
    for key in ("gateway", "models"):
        if key in config and config[key] is not None and not isinstance(config[key], dict):
            raise ValueError()
    gateway = config.get("gateway") or {}
    if gateway.get("enabled") is not None and not isinstance(gateway["enabled"], bool):
        raise ValueError()
    return config


def gateway_enabled(config):
    gateway = config.get("gateway") or {}
    if gateway.get("enabled") is not None:
        return gateway["enabled"]
    return bool(gateway.get("url"))


def read_config(path):
    try:
        raw = Path(path).read_bytes() if Path(path).exists() else None
        return raw, parse_config(raw) if raw is not None else {}
    except (ValueError, UnicodeError, OSError):
        raise ValueError("Antigravity 桌面配置无法读取或格式不受支持；没有覆盖原文件。") from None


def render_config(config, previous=None):
    text = json.dumps(config, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
    if previous and b"\r\n" in previous:
        text = text.replace("\n", "\r\n")
    return text.encode("utf-8")


def model_defaults(config):
    """Capture only the fields this switcher owns in Google subscription mode."""
    if gateway_enabled(config):
        return {}
    return {key: copy.deepcopy((config.get("models") or {})[key]) for key in MODEL_FIELDS
            if key in (config.get("models") or {})}


def provider_config(config, url, key, protocol, model, extra_models=()):
    target = copy.deepcopy(config)
    # Old custom headers may contain another provider's authentication.
    target["gateway"] = {"enabled": True, "url": url, "apiKey": key,
                         "wireProtocol": "openai" if protocol == "openai" else "genai"}
    models = target.get("models") or {}
    target["models"] = models
    models.pop("listSource", None)
    models["defaultModelId"] = model
    models["list"] = [{"modelId": mid} for mid in (model, *extra_models)]
    return target


def official_config(config, defaults):
    target = copy.deepcopy(config)
    target.pop("gateway", None)
    models = target.get("models") or {}
    for key in MODEL_FIELDS:
        models.pop(key, None)
        if key in defaults:
            models[key] = copy.deepcopy(defaults[key])
    if models:
        target["models"] = models
    else:
        target.pop("models", None)
    return target
