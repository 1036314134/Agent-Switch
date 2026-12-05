"""Local Subagent pool, concurrency scheduler, protocol runners, and live event stream."""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import http.client
import json
import os
from pathlib import Path
import queue
import re
import sqlite3
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

from .aggregation import MODEL_ID, model_list
from .network import validate_url
from .proxy import NoRedirect, _normalize_anyrouter_tool_limits, validate_upstream
from .telemetry import count, utc_now


API_MODES = ("responses", "chat", "gemini")
PERMISSION_MODES = ("none", "read_only")
ACTIVE_STATUSES = ("pending", "queued", "running", "waiting")
TERMINAL_STATUSES = ("completed", "failed", "cancelled")
IGNORED_DIRS = frozenset({
    ".git", ".hg", ".svn", ".venv", "venv", "node_modules", "__pycache__",
    ".pytest_cache", ".mypy_cache", "dist", "build", ".runtime", ".test-tmp",
    ".task-tmp", ".scratch",
})
RETRYABLE_HTTP_CODES = frozenset({408, 409, 429, 500, 502, 503, 504})
MAX_TOOL_OUTPUT = 24 * 1024
MAX_RESULT_TEXT = 128 * 1024
MAX_PROMPT_TEXT = 128 * 1024
MAX_TURNS_LIMIT = 20
DEFAULT_MAX_TURNS = 8
DEFAULT_TIMEOUT_SECONDS = 180


class UpstreamCallError(RuntimeError):
    def __init__(self, message: str, *, http_status: int | None = None, retryable: bool = False):
        super().__init__(message)
        self.http_status = http_status
        self.retryable = retryable


class RunCancelled(RuntimeError):
    pass


def _clip(text: str | None, limit: int = 300) -> str:
    if not isinstance(text, str):
        return ""
    text = text.strip()
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _clean_tags(value) -> list[str]:
    if isinstance(value, str):
        raw = [part.strip() for part in re.split(r"[,，\s]+", value) if part.strip()]
    elif isinstance(value, list):
        raw = [str(part).strip() for part in value if str(part).strip()]
    else:
        return []
    result = []
    for item in raw:
        item = item[:32]
        if item and item not in result:
            result.append(item)
        if len(result) >= 12:
            break
    return result


def _default_api_mode(provider: dict) -> str:
    if provider.get("protocol") == "gemini":
        return "gemini"
    if provider.get("client") == "codex":
        return "responses"
    return "chat"


def _normalize_endpoint_url(url: str, protocol: str, allow_local: bool) -> str:
    cleaned = validate_url(url, allow_local)
    if protocol == "openai" and not cleaned.endswith("/v1"):
        cleaned += "/v1"
    if protocol == "gemini":
        cleaned = re.sub(r"/v1(?:beta)?$", "", cleaned)
    return cleaned


def _tool_definitions() -> list[dict]:
    return [
        {
            "name": "list_dir",
            "description": "List files and subdirectories inside the workspace directory.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "Relative path inside the workspace. Defaults to '.'.",
                    }
                },
                "required": [],
            },
        },
        {
            "name": "read_file",
            "description": "Read a UTF-8 text file inside the workspace with 1-based line numbers.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Relative path to the file."},
                    "start_line": {"type": "integer", "description": "First 1-based line number (default 1)."},
                    "end_line": {"type": "integer", "description": "Last 1-based line number inclusive (default 200)."},
                },
                "required": ["path"],
            },
        },
        {
            "name": "search_text",
            "description": "Search for a text or regex pattern across text files in the workspace.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Text or regular expression to search for."},
                    "path": {"type": "string", "description": "Relative subdirectory or file (default '.')."},
                    "max_results": {"type": "integer", "description": "Maximum matching lines to return (1-50, default 30)."},
                },
                "required": ["query"],
            },
        },
    ]


def _resolve_workspace_path(workspace: Path, raw_path: str | None) -> Path:
    root = workspace.resolve()
    rel = "." if not raw_path or not str(raw_path).strip() else str(raw_path).strip()
    candidate = Path(rel)
    target = (candidate if candidate.is_absolute() else root / candidate).resolve()
    try:
        if not target.is_relative_to(root):
            raise ValueError("路径超出工作区范围。")
    except AttributeError:  # pragma: no cover
        if str(root) not in str(target):
            raise ValueError("路径超出工作区范围。")
    return target


def execute_readonly_tool(workspace: Path, name: str, arguments: dict) -> tuple[str, str]:
    """Execute one bounded read-only workspace tool. Returns (action_summary, output_text)."""
    args = arguments if isinstance(arguments, dict) else {}
    if name == "list_dir":
        rel = str(args.get("path") or ".").strip() or "."
        target = _resolve_workspace_path(workspace, rel)
        if not target.exists():
            return f"列目录 {rel}", f"Error: directory not found: {rel}"
        if not target.is_dir():
            return f"列目录 {rel}", f"Error: not a directory: {rel}"
        entries = []
        for entry in sorted(target.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower())):
            if entry.name in IGNORED_DIRS:
                continue
            if entry.is_dir():
                entries.append(entry.name + "/")
            else:
                try:
                    size = entry.stat().st_size
                except OSError:
                    size = 0
                entries.append(f"{entry.name} ({size} B)")
            if len(entries) >= 200:
                entries.append("... (truncated at 200 entries)")
                break
        return f"浏览目录 {rel}", "\n".join(entries) if entries else "(empty directory)"

    if name == "read_file":
        rel = str(args.get("path") or "").strip()
        if not rel:
            return "读取文件", "Error: 'path' is required."
        target = _resolve_workspace_path(workspace, rel)
        if not target.exists() or not target.is_file():
            return f"读取 {rel}", f"Error: file not found: {rel}"
        try:
            start = max(1, int(args.get("start_line") or 1))
            end = max(start, int(args.get("end_line") or (start + 199)))
        except (TypeError, ValueError):
            start, end = 1, 200
        end = min(end, start + 399)
        try:
            raw = target.read_bytes()
        except OSError as exc:
            return f"读取 {rel}", f"Error reading file: {exc}"
        if b"\x00" in raw[:4096]:
            return f"读取 {rel}", "Error: binary file cannot be read as text."
        lines = raw.decode("utf-8", errors="replace").splitlines()
        total = len(lines)
        snippet = [f"{idx}: {lines[idx - 1]}" for idx in range(start, min(end, total) + 1)]
        text = "\n".join(snippet)
        if len(text) > MAX_TOOL_OUTPUT:
            text = text[:MAX_TOOL_OUTPUT] + "\n... (output truncated)"
        header = f"File: {rel} (lines {start}-{min(end, total)} of {total})\n"
        return f"读取 {rel} (L{start}-{min(end, total)})", header + text

    if name == "search_text":
        query = str(args.get("query") or "").strip()
        if not query:
            return "搜索代码", "Error: 'query' is required."
        rel = str(args.get("path") or ".").strip() or "."
        target = _resolve_workspace_path(workspace, rel)
        if not target.exists():
            return f"搜索 {query}", f"Error: path not found: {rel}"
        try:
            limit = max(1, min(50, int(args.get("max_results") or 30)))
        except (TypeError, ValueError):
            limit = 30
        try:
            pattern = re.compile(query, re.IGNORECASE)
        except re.error:
            pattern = re.compile(re.escape(query), re.IGNORECASE)
        root = workspace.resolve()
        matches = []
        scanned = 0
        files = [target] if target.is_file() else []
        if target.is_dir():
            for current_root, dirs, filenames in os.walk(target):
                dirs[:] = [d for d in sorted(dirs) if d not in IGNORED_DIRS]
                for fname in sorted(filenames):
                    files.append(Path(current_root) / fname)
                    if len(files) >= 1500:
                        break
                if len(files) >= 1500:
                    break
        for fpath in files:
            scanned += 1
            try:
                if fpath.stat().st_size > 512 * 1024:
                    continue
                data = fpath.read_bytes()
            except OSError:
                continue
            if b"\x00" in data[:2048]:
                continue
            rel_name = fpath.resolve().relative_to(root).as_posix()
            for lineno, line in enumerate(data.decode("utf-8", errors="replace").splitlines(), 1):
                if pattern.search(line):
                    matches.append(f"{rel_name}:{lineno}: {line.strip()[:220]}")
                    if len(matches) >= limit:
                        break
            if len(matches) >= limit:
                break
        output = "\n".join(matches) if matches else f"No matches found for '{query}' (scanned {scanned} files)."
        if len(output) > MAX_TOOL_OUTPUT:
            output = output[:MAX_TOOL_OUTPUT] + "\n... (output truncated)"
        return f"搜索 “{_clip(query, 30)}”", output

    return f"调用工具 {name}", f"Error: unknown tool '{name}'."


def _parse_json_or_sse(response) -> tuple[str, bytes]:
    content_type = response.headers.get("Content-Type", "application/json")
    media_type = content_type.partition(";")[0].strip().lower()
    raw = response.read(4 * 1024 * 1024)
    return media_type, raw


def _iter_sse_json(raw: bytes):
    event_lines = []
    for line in raw.splitlines():
        if not line.strip():
            if event_lines:
                payload = b"\n".join(event_lines).strip()
                event_lines.clear()
                if payload and payload != b"[DONE]":
                    try:
                        obj = json.loads(payload)
                        if isinstance(obj, dict):
                            yield obj
                    except (ValueError, UnicodeDecodeError):
                        pass
            continue
        if line.startswith(b"data:"):
            event_lines.append(line[5:].lstrip(b" "))
    if event_lines:
        payload = b"\n".join(event_lines).strip()
        if payload and payload != b"[DONE]":
            try:
                obj = json.loads(payload)
                if isinstance(obj, dict):
                    yield obj
            except (ValueError, UnicodeDecodeError):
                pass


def _extract_error_message(raw: bytes, fallback: str) -> str:
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            err = parsed.get("error")
            if isinstance(err, dict) and isinstance(err.get("message"), str) and err["message"].strip():
                return _clip(err["message"], 260)
            if isinstance(err, str) and err.strip():
                return _clip(err, 260)
            if isinstance(parsed.get("message"), str) and parsed["message"].strip():
                return _clip(parsed["message"], 260)
    except (ValueError, UnicodeDecodeError):
        pass
    text = raw.decode("utf-8", errors="replace").strip()
    return _clip(text, 220) if text else fallback


def _open_upstream(opener, request: urllib.request.Request, timeout: int):
    try:
        response = opener.open(request, timeout=timeout)
    except urllib.error.HTTPError as exc:
        raw = b""
        try:
            raw = exc.read(64 * 1024)
        except Exception:
            pass
        finally:
            try:
                exc.close()
            except Exception:
                pass
        code = int(getattr(exc, "code", 502) or 502)
        msg = _extract_error_message(raw, f"上游返回 HTTP {code}")
        raise UpstreamCallError(f"HTTP {code}: {msg}", http_status=code, retryable=code in RETRYABLE_HTTP_CODES) from None
    except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException) as exc:
        raise UpstreamCallError(f"上游连接失败: {type(exc).__name__}", http_status=None, retryable=True) from None

    with response:
        code = response.status
        if 300 <= code < 400:
            raise UpstreamCallError("已阻止上游重定向，密钥未转发。", http_status=502, retryable=False)
        media_type, raw = _parse_json_or_sse(response)
        if code >= 400:
            msg = _extract_error_message(raw, f"上游返回 HTTP {code}")
            raise UpstreamCallError(f"HTTP {code}: {msg}", http_status=code, retryable=code in RETRYABLE_HTTP_CODES)
        return code, media_type, raw


def _call_openai_responses(opener, base_url: str, api_key: str, model: str, system_prompt: str,
                           input_items: list[dict], tools: list[dict], effort: str, timeout: int) -> dict:
    base = base_url.rstrip("/")
    target = base + ("/responses" if base.endswith("/v1") else "/v1/responses")
    payload = {
        "model": model,
        "input": input_items,
        "stream": True,
    }
    if system_prompt:
        payload["instructions"] = system_prompt
    if effort:
        payload["reasoning"] = {"effort": effort}
    if tools:
        payload["tools"] = [
            {"type": "function", "name": t["name"], "description": t["description"], "parameters": t["parameters"]}
            for t in tools
        ]
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "Accept": "text/event-stream, application/json",
        "Accept-Encoding": "identity",
        "Authorization": "Bearer " + api_key,
        "User-Agent": "AgentSwitch-Subagent/0.1",
    }
    req = urllib.request.Request(target, data=body, headers=headers, method="POST")
    code, media_type, raw = _open_upstream(opener, req, timeout)

    text_parts = []
    tool_calls = []
    seen_call_ids = set()
    response_model = None
    response_id = None
    usage = {}

    def consume_output_items(items):
        if not isinstance(items, list):
            return
        for item in items:
            if not isinstance(item, dict):
                continue
            itype = item.get("type")
            if itype == "function_call":
                cid = str(item.get("call_id") or item.get("id") or uuid.uuid4().hex)
                if cid in seen_call_ids:
                    continue
                seen_call_ids.add(cid)
                raw_args = item.get("arguments", "{}")
                try:
                    parsed_args = json.loads(raw_args) if isinstance(raw_args, str) else (raw_args or {})
                except ValueError:
                    parsed_args = {}
                tool_calls.append({"id": cid, "name": str(item.get("name") or ""), "arguments": parsed_args,
                                   "raw_arguments": raw_args if isinstance(raw_args, str) else json.dumps(parsed_args, ensure_ascii=False)})
            elif itype == "message":
                for part in item.get("content") or []:
                    if isinstance(part, dict) and part.get("type") in ("output_text", "text") and isinstance(part.get("text"), str):
                        text_parts.append(part["text"])

    if media_type == "text/event-stream" or raw.lstrip().startswith((b"event:", b"data:")):
        delta_parts = []
        for evt in _iter_sse_json(raw):
            etype = evt.get("type")
            if etype == "response.output_text.delta" and isinstance(evt.get("delta"), str):
                delta_parts.append(evt["delta"])
            elif etype == "response.output_item.done" and isinstance(evt.get("item"), dict):
                item = evt["item"]
                if item.get("type") == "function_call":
                    consume_output_items([item])
            elif etype in ("response.completed", "response.incomplete") and isinstance(evt.get("response"), dict):
                resp = evt["response"]
                response_model = resp.get("model") or response_model
                response_id = resp.get("id") or response_id
                if isinstance(resp.get("usage"), dict):
                    usage = resp["usage"]
                consume_output_items(resp.get("output"))
            elif etype in ("response.failed", "error"):
                err = evt.get("error") or (evt.get("response") or {}).get("error") or {}
                msg = err.get("message") if isinstance(err, dict) else str(err)
                raise UpstreamCallError(_clip(msg or "Responses 流返回失败", 240), http_status=code, retryable=True)
        if not text_parts and delta_parts:
            text_parts = delta_parts
    else:
        try:
            obj = json.loads(raw)
        except (ValueError, UnicodeDecodeError):
            raise UpstreamCallError("上游未返回有效的 Responses JSON。", http_status=code, retryable=False) from None
        if not isinstance(obj, dict):
            raise UpstreamCallError("上游响应结构无效。", http_status=code, retryable=False)
        response_model = obj.get("model")
        response_id = obj.get("id")
        if isinstance(obj.get("usage"), dict):
            usage = obj["usage"]
        if isinstance(obj.get("output_text"), str) and obj["output_text"]:
            text_parts.append(obj["output_text"])
        consume_output_items(obj.get("output"))

    in_details = usage.get("input_tokens_details") if isinstance(usage.get("input_tokens_details"), dict) else {}
    out_details = usage.get("output_tokens_details") if isinstance(usage.get("output_tokens_details"), dict) else {}
    return {
        "text": "".join(text_parts).strip(),
        "tool_calls": tool_calls,
        "http_status": code,
        "response_model": response_model,
        "response_id": response_id,
        "input_tokens": count(usage.get("input_tokens")),
        "cached_input_tokens": count(in_details.get("cached_tokens")),
        "output_tokens": count(usage.get("output_tokens")),
        "reasoning_tokens": count(out_details.get("reasoning_tokens")),
    }


def _call_openai_chat(opener, base_url: str, api_key: str, model: str, messages: list[dict],
                      tools: list[dict], effort: str, timeout: int) -> dict:
    base = base_url.rstrip("/")
    target = base + ("/chat/completions" if base.endswith("/v1") else "/v1/chat/completions")
    payload = {"model": model, "messages": messages, "stream": False}
    if effort:
        payload["reasoning_effort"] = effort
    if tools:
        payload["tools"] = [
            {"type": "function", "function": {"name": t["name"], "description": t["description"], "parameters": t["parameters"]}}
            for t in tools
        ]
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        "Accept-Encoding": "identity",
        "Authorization": "Bearer " + api_key,
        "User-Agent": "AgentSwitch-Subagent/0.1",
    }
    req = urllib.request.Request(target, data=body, headers=headers, method="POST")
    code, media_type, raw = _open_upstream(opener, req, timeout)

    text_parts = []
    tool_calls = []
    response_model = None
    response_id = None
    usage = {}

    if media_type == "text/event-stream" or raw.lstrip().startswith(b"data:"):
        acc_calls = {}
        for evt in _iter_sse_json(raw):
            response_model = evt.get("model") or response_model
            response_id = evt.get("id") or response_id
            if isinstance(evt.get("usage"), dict):
                usage = evt["usage"]
            for choice in evt.get("choices") or []:
                if not isinstance(choice, dict):
                    continue
                delta = choice.get("delta") if isinstance(choice.get("delta"), dict) else {}
                if isinstance(delta.get("content"), str):
                    text_parts.append(delta["content"])
                for tc in delta.get("tool_calls") or []:
                    if not isinstance(tc, dict):
                        continue
                    idx = tc.get("index", 0)
                    slot = acc_calls.setdefault(idx, {"id": "", "name": "", "raw_arguments": ""})
                    if tc.get("id"):
                        slot["id"] = str(tc["id"])
                    fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
                    if fn.get("name"):
                        slot["name"] += str(fn["name"])
                    if fn.get("arguments"):
                        slot["raw_arguments"] += str(fn["arguments"])
        for _, slot in sorted(acc_calls.items()):
            try:
                parsed_args = json.loads(slot["raw_arguments"] or "{}")
            except ValueError:
                parsed_args = {}
            tool_calls.append({
                "id": slot["id"] or uuid.uuid4().hex,
                "name": slot["name"],
                "arguments": parsed_args,
                "raw_arguments": slot["raw_arguments"] or "{}",
            })
    else:
        try:
            obj = json.loads(raw)
        except (ValueError, UnicodeDecodeError):
            raise UpstreamCallError("上游未返回有效的 Chat Completions JSON。", http_status=code, retryable=False) from None
        if not isinstance(obj, dict):
            raise UpstreamCallError("上游响应结构无效。", http_status=code, retryable=False)
        response_model = obj.get("model")
        response_id = obj.get("id")
        if isinstance(obj.get("usage"), dict):
            usage = obj["usage"]
        choices = obj.get("choices") or []
        if choices and isinstance(choices[0], dict):
            msg = choices[0].get("message") if isinstance(choices[0].get("message"), dict) else {}
            content = msg.get("content")
            if isinstance(content, str):
                text_parts.append(content)
            elif isinstance(content, list):
                for part in content:
                    if isinstance(part, dict) and isinstance(part.get("text"), str):
                        text_parts.append(part["text"])
            for tc in msg.get("tool_calls") or []:
                if not isinstance(tc, dict):
                    continue
                fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
                raw_args = fn.get("arguments", "{}")
                try:
                    parsed_args = json.loads(raw_args) if isinstance(raw_args, str) else (raw_args or {})
                except ValueError:
                    parsed_args = {}
                tool_calls.append({
                    "id": str(tc.get("id") or uuid.uuid4().hex),
                    "name": str(fn.get("name") or ""),
                    "arguments": parsed_args,
                    "raw_arguments": raw_args if isinstance(raw_args, str) else json.dumps(parsed_args, ensure_ascii=False),
                })

    prompt_details = usage.get("prompt_tokens_details") if isinstance(usage.get("prompt_tokens_details"), dict) else {}
    comp_details = usage.get("completion_tokens_details") if isinstance(usage.get("completion_tokens_details"), dict) else {}
    return {
        "text": "".join(text_parts).strip(),
        "tool_calls": tool_calls,
        "http_status": code,
        "response_model": response_model,
        "response_id": response_id,
        "input_tokens": count(usage.get("prompt_tokens")),
        "cached_input_tokens": count(prompt_details.get("cached_tokens")),
        "output_tokens": count(usage.get("completion_tokens")),
        "reasoning_tokens": count(comp_details.get("reasoning_tokens")),
    }


def _call_gemini_native(opener, base_url: str, api_key: str, model: str, system_prompt: str,
                        contents: list[dict], tools: list[dict], effort: str, timeout: int) -> dict:
    base = re.sub(r"/v1(?:beta)?$", "", base_url.rstrip("/"))
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", model):
        raise UpstreamCallError("Gemini 模型 ID 无效。", http_status=400, retryable=False)
    target = f"{base}/v1beta/models/{model}:generateContent"
    payload: dict = {"contents": contents}
    if system_prompt:
        payload["systemInstruction"] = {"parts": [{"text": system_prompt}]}
    if tools:
        payload["tools"] = [{"functionDeclarations": [
            {"name": t["name"], "description": t["description"], "parameters": t["parameters"]}
            for t in tools
        ]}]
        if urllib.parse.urlsplit(base_url).hostname == "anyrouter.top":
            _normalize_anyrouter_tool_limits(payload["tools"])
    if effort:
        payload["generationConfig"] = {"thinkingConfig": {"thinkingLevel": effort}}
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "Accept-Encoding": "identity",
        "x-goog-api-key": api_key,
        "User-Agent": "AgentSwitch-Subagent/0.1",
    }
    req = urllib.request.Request(target, data=body, headers=headers, method="POST")
    code, _, raw = _open_upstream(opener, req, timeout)
    try:
        obj = json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        raise UpstreamCallError("上游未返回有效的 Gemini JSON。", http_status=code, retryable=False) from None
    if not isinstance(obj, dict):
        raise UpstreamCallError("上游 Gemini 响应结构无效。", http_status=code, retryable=False)

    text_parts = []
    tool_calls = []
    model_parts = []
    candidates = obj.get("candidates") or []
    if candidates and isinstance(candidates[0], dict):
        content = candidates[0].get("content") if isinstance(candidates[0].get("content"), dict) else {}
        for part in content.get("parts") or []:
            if not isinstance(part, dict):
                continue
            model_parts.append(part)
            if isinstance(part.get("text"), str) and not part.get("thought"):
                text_parts.append(part["text"])
            fc = part.get("functionCall")
            if isinstance(fc, dict) and fc.get("name"):
                args = fc.get("args") if isinstance(fc.get("args"), dict) else {}
                tool_calls.append({
                    "id": uuid.uuid4().hex,
                    "name": str(fc["name"]),
                    "arguments": args,
                    "raw_arguments": json.dumps(args, ensure_ascii=False),
                })

    usage = obj.get("usageMetadata") if isinstance(obj.get("usageMetadata"), dict) else {}
    cand_tokens = count(usage.get("candidatesTokenCount"))
    thought_tokens = count(usage.get("thoughtsTokenCount"))
    out_tokens = None if cand_tokens is None and thought_tokens is None else (cand_tokens or 0) + (thought_tokens or 0)
    return {
        "text": "".join(text_parts).strip(),
        "tool_calls": tool_calls,
        "model_parts": model_parts,
        "http_status": code,
        "response_model": obj.get("modelVersion"),
        "response_id": obj.get("responseId"),
        "input_tokens": count(usage.get("promptTokenCount")),
        "cached_input_tokens": count(usage.get("cachedContentTokenCount")),
        "output_tokens": out_tokens,
        "reasoning_tokens": thought_tokens,
    }


class SubagentManager:
    """Manages Subagent pool rules, concurrency scheduling, run trees, and SSE updates."""

    def __init__(self, store, telemetry, origin: str, *, allow_local_upstream: bool = False):
        self.store = store
        self.telemetry = telemetry
        self.origin = origin
        self.allow_local = allow_local_upstream
        self.db_path = Path(store.root) / "subagents.sqlite3"
        self.opener = urllib.request.build_opener(NoRedirect())
        self._lock = threading.RLock()
        self._sched_cond = threading.Condition(self._lock)
        self._active_slots: dict[str, int] = {}
        self._queued_counts: dict[str, int] = {}
        self._cooldowns: dict[str, float] = {}
        self._cancel_events: dict[str, threading.Event] = {}
        self._done_events: dict[str, threading.Event] = {}
        self._subscribers: set[queue.Queue] = set()
        self._closing = False
        self._init_db()

    @contextmanager
    def _connect(self):
        db = sqlite3.connect(self.db_path, timeout=20)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def _init_db(self):
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS runs (
                    id TEXT PRIMARY KEY,
                    parent_id TEXT,
                    root_id TEXT NOT NULL,
                    client_source TEXT NOT NULL,
                    role TEXT NOT NULL,
                    title TEXT NOT NULL,
                    prompt TEXT NOT NULL,
                    node_id TEXT,
                    provider_id TEXT,
                    provider_name TEXT,
                    protocol TEXT,
                    api_mode TEXT,
                    model TEXT,
                    effort TEXT,
                    permission_mode TEXT NOT NULL,
                    workspace_dir TEXT,
                    status TEXT NOT NULL,
                    current_action TEXT,
                    created_at TEXT NOT NULL,
                    started_at TEXT,
                    finished_at TEXT,
                    latency_ms INTEGER,
                    input_tokens INTEGER,
                    cached_input_tokens INTEGER,
                    output_tokens INTEGER,
                    reasoning_tokens INTEGER,
                    http_status INTEGER,
                    result_text TEXT,
                    error_message TEXT,
                    failover_from TEXT
                );
                CREATE INDEX IF NOT EXISTS runs_created ON runs(created_at DESC);
                CREATE INDEX IF NOT EXISTS runs_root ON runs(root_id);
                CREATE TABLE IF NOT EXISTS steps (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_id TEXT NOT NULL,
                    seq INTEGER NOT NULL,
                    kind TEXT NOT NULL,
                    title TEXT NOT NULL,
                    detail TEXT,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS steps_run ON steps(run_id, seq);
            """)
            # Mark orphaned in-flight runs from a previous process exit as interrupted.
            db.execute(
                """UPDATE runs SET status='failed', current_action='进程已重启，任务中止',
                   error_message=COALESCE(error_message, '本地服务已重启，该任务未完成。'),
                   finished_at=COALESCE(finished_at, ?)
                   WHERE status IN ('pending', 'queued', 'running', 'waiting')""",
                (utc_now(),),
            )

    def subscribe(self) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=256)
        with self._lock:
            self._subscribers.add(q)
        return q

    def unsubscribe(self, q: queue.Queue):
        with self._lock:
            self._subscribers.discard(q)

    def _broadcast(self, event_type: str, payload: dict):
        message = {"type": event_type, "data": payload, "timestamp": utc_now()}
        with self._lock:
            targets = list(self._subscribers)
        for q in targets:
            try:
                q.put_nowait(message)
            except queue.Full:
                try:
                    q.get_nowait()
                    q.put_nowait(message)
                except (queue.Empty, queue.Full):
                    pass

    # --- Pool & Standalone Endpoint Management ---

    def _pool_map(self, state: dict) -> dict:
        raw = state.get("settings", {}).get("subagent_pool")
        return raw if isinstance(raw, dict) else {}

    def list_pool(self) -> list[dict]:
        """Return all candidate nodes (existing Codex/Antigravity providers + standalone endpoints)."""
        state = self.store.read()
        rules = self._pool_map(state)
        now = time.monotonic()
        nodes = []

        for prov in state.get("providers", []):
            if prov.get("protocol") not in ("openai", "gemini") or not prov.get("has_key"):
                continue
            node_id = "provider:" + prov["id"]
            cfg = rules.get(node_id) if isinstance(rules.get(node_id), dict) else {}
            models = model_list(prov["model"], prov.get("extra_models", []))
            selected_model = cfg.get("model") if cfg.get("model") in models or (isinstance(cfg.get("model"), str) and MODEL_ID.fullmatch(cfg["model"])) else prov["model"]
            api_mode = cfg.get("api_mode") if cfg.get("api_mode") in API_MODES else _default_api_mode(prov)
            if prov.get("protocol") == "gemini":
                api_mode = "gemini"
            elif api_mode == "gemini":
                api_mode = _default_api_mode(prov)
            with self._lock:
                active = self._active_slots.get(node_id, 0)
                queued = self._queued_counts.get(node_id, 0)
                cooldown_rem = max(0, round(self._cooldowns.get(node_id, 0) - now))
            nodes.append({
                "node_id": node_id,
                "source_kind": "provider",
                "source_client": prov.get("client", ""),
                "provider_id": prov["id"],
                "name": prov["name"],
                "base_url": prov["base_url"],
                "protocol": prov["protocol"],
                "api_mode": api_mode,
                "model": selected_model,
                "available_models": models,
                "effort": cfg.get("effort", prov.get("effort", "")),
                "enabled": bool(cfg.get("enabled", False)),
                "tags": _clean_tags(cfg.get("tags", [])),
                "max_concurrency": max(1, min(16, int(cfg.get("max_concurrency") or 2))),
                "priority": max(1, min(999, int(cfg.get("priority") or 50))),
                "cooldown_seconds": max(5, min(600, int(cfg.get("cooldown_seconds") or 60))),
                "allow_tools": bool(cfg.get("allow_tools", True)),
                "active_runs": active,
                "queued_runs": queued,
                "cooldown_remaining": cooldown_rem,
                "healthy": cooldown_rem == 0,
            })

        for ep in state.get("subagent_endpoints", []):
            if not ep.get("has_key"):
                continue
            node_id = "endpoint:" + ep["id"]
            cfg = rules.get(node_id) if isinstance(rules.get(node_id), dict) else {}
            models = model_list(ep["model"], ep.get("extra_models", []))
            selected_model = cfg.get("model") if isinstance(cfg.get("model"), str) and MODEL_ID.fullmatch(cfg["model"]) else ep["model"]
            api_mode = cfg.get("api_mode") if cfg.get("api_mode") in API_MODES else ep.get("api_mode", "chat")
            if ep.get("protocol") == "gemini":
                api_mode = "gemini"
            with self._lock:
                active = self._active_slots.get(node_id, 0)
                queued = self._queued_counts.get(node_id, 0)
                cooldown_rem = max(0, round(self._cooldowns.get(node_id, 0) - now))
            nodes.append({
                "node_id": node_id,
                "source_kind": "endpoint",
                "source_client": "subagent",
                "provider_id": ep["id"],
                "name": ep["name"],
                "base_url": ep["base_url"],
                "protocol": ep["protocol"],
                "api_mode": api_mode,
                "model": selected_model,
                "available_models": models,
                "effort": cfg.get("effort", ep.get("effort", "")),
                "enabled": bool(cfg.get("enabled", True)),
                "tags": _clean_tags(cfg.get("tags", ep.get("tags", []))),
                "max_concurrency": max(1, min(16, int(cfg.get("max_concurrency") or ep.get("max_concurrency") or 2))),
                "priority": max(1, min(999, int(cfg.get("priority") or ep.get("priority") or 50))),
                "cooldown_seconds": max(5, min(600, int(cfg.get("cooldown_seconds") or 60))),
                "allow_tools": bool(cfg.get("allow_tools", True)),
                "active_runs": active,
                "queued_runs": queued,
                "cooldown_remaining": cooldown_rem,
                "healthy": cooldown_rem == 0,
            })

        nodes.sort(key=lambda item: (not item["enabled"], item["priority"], item["name"].lower()))
        return nodes

    def _find_node(self, node_id: str) -> dict | None:
        return next((item for item in self.list_pool() if item["node_id"] == node_id), None)

    def _node_api_key(self, node: dict) -> str:
        secret_key = ("provider:" if node["source_kind"] == "provider" else "subagent_endpoint:") + node["provider_id"]
        secret = self.store.get_secret(secret_key) or {}
        api_key = secret.get("api_key")
        if not api_key:
            raise ValueError(f"节点「{node['name']}」缺少 API 密钥。")
        return api_key

    def update_pool_node(self, data: dict) -> dict:
        node_id = str(data.get("node_id") or "").strip()
        if not node_id:
            raise ValueError("缺少节点标识。")
        with self.store.lock:
            node = self._find_node(node_id)
            if not node:
                raise ValueError("指定的节点不存在，请刷新后重试。")
            enabled = data.get("enabled", node["enabled"])
            if not isinstance(enabled, bool):
                raise ValueError("启用开关必须是布尔值。")
            api_mode = str(data.get("api_mode", node["api_mode"])).strip()
            if node["protocol"] == "gemini":
                api_mode = "gemini"
            elif api_mode not in ("responses", "chat"):
                raise ValueError("OpenAI 协议节点的接口模式仅支持 responses 或 chat。")
            model = str(data.get("model", node["model"])).strip()
            if not model or not MODEL_ID.fullmatch(model):
                raise ValueError("模型 ID 格式无效。")
            if node["protocol"] == "gemini" and not re.fullmatch(r"[A-Za-z0-9_.-]+", model):
                raise ValueError("Gemini 模型 ID 仅支持字母、数字、点、横线和下划线。")
            effort = str(data.get("effort", node["effort"])).strip()
            if effort and not re.fullmatch(r"[A-Za-z0-9_-]{1,40}", effort):
                raise ValueError("思考强度格式无效。")
            try:
                max_conc = int(data.get("max_concurrency", node["max_concurrency"]))
                priority = int(data.get("priority", node["priority"]))
                cooldown = int(data.get("cooldown_seconds", node["cooldown_seconds"]))
            except (TypeError, ValueError):
                raise ValueError("并发数、优先级和冷却时间必须是整数。") from None
            if not 1 <= max_conc <= 16:
                raise ValueError("单节点并发上限需在 1 至 16 之间。")
            if not 1 <= priority <= 999:
                raise ValueError("优先级需在 1 至 999 之间。")
            if not 5 <= cooldown <= 600:
                raise ValueError("熔断冷却时间需在 5 至 600 秒之间。")
            allow_tools = data.get("allow_tools", node["allow_tools"])
            if not isinstance(allow_tools, bool):
                raise ValueError("工具权限设置必须是布尔值。")
            tags = _clean_tags(data.get("tags", node["tags"]))
            entry = {
                "enabled": enabled,
                "api_mode": api_mode,
                "model": model,
                "effort": effort,
                "tags": tags,
                "max_concurrency": max_conc,
                "priority": priority,
                "cooldown_seconds": cooldown,
                "allow_tools": allow_tools,
            }
            self.store.update(lambda s: s["settings"].setdefault("subagent_pool", {}).__setitem__(node_id, entry))
        updated = self._find_node(node_id)
        self._broadcast("pool_updated", {"node_id": node_id})
        return {"node": updated, "pool": self.list_pool(), "message": "Subagent 节点配置已保存；未发起任何上游请求。"}

    def save_endpoint(self, data: dict) -> dict:
        """Save a standalone Subagent-only endpoint without affecting Codex/Antigravity providers."""
        with self.store.lock:
            state = self.store.read()
            endpoints = list(state.get("subagent_endpoints", []))
            eid = str(data.get("id") or "").strip()
            old = next((item for item in endpoints if item["id"] == eid), {}) if eid else {}
            if eid and not old:
                raise ValueError("指定的独立节点不存在。")
            name = str(data.get("name", old.get("name", ""))).strip()
            if not name or len(name) > 80:
                raise ValueError("请输入 1–80 字符的节点名称。")
            protocol = str(data.get("protocol", old.get("protocol", "openai"))).strip()
            if protocol not in ("openai", "gemini"):
                raise ValueError("协议仅支持 openai 或 gemini。")
            api_mode = str(data.get("api_mode", old.get("api_mode", "gemini" if protocol == "gemini" else "chat"))).strip()
            if protocol == "gemini":
                api_mode = "gemini"
            elif api_mode not in ("chat", "responses"):
                raise ValueError("OpenAI 节点接口模式仅支持 chat 或 responses。")
            url = _normalize_endpoint_url(data.get("base_url", old.get("base_url", "")), protocol, self.allow_local)
            if url.startswith(self.origin + "/") or url == self.origin:
                raise ValueError("上游地址不能指向 Agent Switch 自身。")
            model = str(data.get("model", old.get("model", ""))).strip()
            if not model or not MODEL_ID.fullmatch(model):
                raise ValueError("请填写合法的模型 ID。")
            if protocol == "gemini" and not re.fullmatch(r"[A-Za-z0-9_.-]+", model):
                raise ValueError("Gemini 模型 ID 仅支持字母、数字、点、横线和下划线。")
            extra_models = model_list(model, data.get("extra_models", old.get("extra_models", [])))[1:]
            effort = str(data.get("effort", old.get("effort", ""))).strip()
            if effort and not re.fullmatch(r"[A-Za-z0-9_-]{1,40}", effort):
                raise ValueError("思考强度格式无效。")
            eid = old.get("id") or uuid.uuid4().hex
            secret = self.store.get_secret("subagent_endpoint:" + eid) or {}
            key = str(data.get("api_key", "")).strip()
            if old and (old.get("base_url") != url or old.get("protocol") != protocol) and not key:
                raise ValueError("地址或协议已变更，请重新填写该站 API 密钥。")
            if key:
                if re.search(r"[\x00-\x20\x7f]", key) or len(key) > 8192:
                    raise ValueError("API 密钥格式无效。")
                secret["api_key"] = key
            if not secret.get("api_key"):
                raise ValueError("请输入该节点的 API 密钥。")
            self.store.put_secret("subagent_endpoint:" + eid, secret)
            item = {
                "id": eid,
                "name": name,
                "base_url": url,
                "protocol": protocol,
                "api_mode": api_mode,
                "model": model,
                "extra_models": extra_models,
                "effort": effort,
                "has_key": True,
            }
            node_id = "endpoint:" + eid
            pool_entry = {
                "enabled": bool(data.get("enabled", True)),
                "api_mode": api_mode,
                "model": model,
                "effort": effort,
                "tags": _clean_tags(data.get("tags", [])),
                "max_concurrency": max(1, min(16, int(data.get("max_concurrency") or 2))),
                "priority": max(1, min(999, int(data.get("priority") or 50))),
                "cooldown_seconds": max(5, min(600, int(data.get("cooldown_seconds") or 60))),
                "allow_tools": bool(data.get("allow_tools", True)),
            }

            def mutate(s):
                s["subagent_endpoints"] = [e for e in s.get("subagent_endpoints", []) if e["id"] != eid] + [item]
                s["settings"].setdefault("subagent_pool", {})[node_id] = pool_entry

            self.store.update(mutate)
        self._broadcast("pool_updated", {"node_id": node_id})
        return {"endpoint": item, "pool": self.list_pool(), "message": "独立公益站节点已保存；未发起任何模型调用。"}

    def delete_endpoint(self, eid: str) -> dict:
        eid = str(eid or "").strip()
        with self.store.lock:
            state = self.store.read()
            if not any(e["id"] == eid for e in state.get("subagent_endpoints", [])):
                raise ValueError("指定的独立节点不存在。")
            node_id = "endpoint:" + eid

            def mutate(s):
                s["subagent_endpoints"] = [e for e in s.get("subagent_endpoints", []) if e["id"] != eid]
                s["settings"].get("subagent_pool", {}).pop(node_id, None)

            self.store.update(mutate)
            try:
                self.store._secret_path("subagent_endpoint:" + eid).unlink(missing_ok=True)
            except OSError:
                pass
        self._broadcast("pool_updated", {"node_id": node_id})
        return {"deleted": True, "pool": self.list_pool(), "message": "独立节点及加密密钥已删除。"}

    def clear_cooldown(self, node_id: str) -> dict:
        with self._lock:
            self._cooldowns.pop(node_id, None)
        self._broadcast("pool_updated", {"node_id": node_id})
        return {"pool": self.list_pool(), "message": "节点冷却状态已重置。"}

    # --- Run Persistence & Querying ---

    @staticmethod
    def _row_to_run(row: sqlite3.Row) -> dict:
        return dict(row)

    def _add_step(self, run_id: str, kind: str, title: str, detail: str = ""):
        now = utc_now()
        with self._connect() as db:
            seq = (db.execute("SELECT COALESCE(MAX(seq), 0) FROM steps WHERE run_id=?", (run_id,)).fetchone()[0] or 0) + 1
            db.execute(
                "INSERT INTO steps (run_id, seq, kind, title, detail, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (run_id, seq, kind, _clip(title, 200), _clip(detail, 4000), now),
            )
        self._broadcast("step_added", {"run_id": run_id, "seq": seq, "kind": kind, "title": _clip(title, 200), "created_at": now})

    def _update_run(self, run_id: str, **fields):
        if not fields:
            return
        cols = ", ".join(f"{k}=?" for k in fields)
        vals = list(fields.values()) + [run_id]
        with self._connect() as db:
            db.execute(f"UPDATE runs SET {cols} WHERE id=?", vals)
            row = db.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
        if row:
            self._broadcast("run_updated", self._row_to_run(row))

    def get_run(self, run_id: str, *, include_steps: bool = True) -> dict:
        with self._connect() as db:
            row = db.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
            if not row:
                raise ValueError("指定的 Subagent 任务不存在。")
            result = self._row_to_run(row)
            if include_steps:
                steps = db.execute("SELECT seq, kind, title, detail, created_at FROM steps WHERE run_id=? ORDER BY seq ASC", (run_id,)).fetchall()
                result["steps"] = [dict(s) for s in steps]
            return result

    def list_runs(self, *, limit: int = 80, root_id: str | None = None) -> dict:
        limit = max(1, min(300, int(limit)))
        with self._connect() as db:
            if root_id:
                rows = db.execute("SELECT * FROM runs WHERE root_id=? ORDER BY created_at ASC", (root_id,)).fetchall()
            else:
                rows = db.execute("SELECT * FROM runs ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall()
        runs = [self._row_to_run(r) for r in rows]
        counts = {"running": 0, "waiting": 0, "queued": 0, "pending": 0, "completed": 0, "failed": 0, "cancelled": 0}
        for run in runs:
            st = run["status"]
            if st in counts:
                counts[st] += 1
        return {"runs": runs, "counts": counts}

    def clear_finished_runs(self) -> dict:
        with self._connect() as db:
            ids = [r[0] for r in db.execute("SELECT id FROM runs WHERE status IN ('completed', 'failed', 'cancelled')").fetchall()]
            if ids:
                placeholders = ",".join("?" for _ in ids)
                db.execute(f"DELETE FROM steps WHERE run_id IN ({placeholders})", ids)
                db.execute(f"DELETE FROM runs WHERE id IN ({placeholders})", ids)
        self._broadcast("runs_cleared", {"count": len(ids)})
        return {"cleared": len(ids), "message": f"已清理 {len(ids)} 条已结束的任务记录。"}

    def snapshot(self) -> dict:
        pool = self.list_pool()
        runs_data = self.list_runs(limit=120)
        enabled_nodes = [n for n in pool if n["enabled"]]
        idle_nodes = sum(1 for n in enabled_nodes if n["active_runs"] == 0 and n["healthy"])
        return {
            "pool": pool,
            "runs": runs_data["runs"],
            "counts": {**runs_data["counts"], "enabled_nodes": len(enabled_nodes), "idle_nodes": idle_nodes},
        }

    # --- Node Selection & Concurrency Slot Control ---

    def _select_node(self, *, node_id: str | None = None, tags: list[str] | None = None,
                     model: str | None = None, exclude: set[str] | None = None) -> dict:
        exclude = exclude or set()
        pool = self.list_pool()
        if node_id:
            node = next((n for n in pool if n["node_id"] == node_id or n["name"] == node_id), None)
            if not node:
                raise ValueError(f"未找到节点「{node_id}」。")
            if not node["enabled"]:
                raise ValueError(f"节点「{node['name']}」尚未在 Subagent 链接池中勾选启用。")
            return node

        candidates = [n for n in pool if n["enabled"] and n["node_id"] not in exclude]
        if not candidates:
            raise ValueError("Subagent 链接池中没有已启用的可用节点。请先在「Subagent 调度 → 公益站链接池」勾选至少一个链接。")
        if model:
            exact = [n for n in candidates if n["model"] == model or model in n.get("available_models", [])]
            if exact:
                candidates = exact
        if tags:
            wanted = {t.lower() for t in tags}
            tagged = [n for n in candidates if wanted & {t.lower() for t in n.get("tags", [])}]
            if tagged:
                candidates = tagged

        healthy = [n for n in candidates if n["healthy"]]
        chosen_pool = healthy or candidates
        chosen_pool.sort(key=lambda n: (
            n["active_runs"] >= n["max_concurrency"],
            n["queued_runs"],
            n["active_runs"] / max(1, n["max_concurrency"]),
            n["priority"],
        ))
        return chosen_pool[0]

    def _acquire_slot(self, run_id: str, node: dict, cancel_event: threading.Event):
        node_id = node["node_id"]
        max_conc = node["max_concurrency"]
        queued_marked = False
        with self._sched_cond:
            while True:
                if cancel_event.is_set() or self._closing:
                    if queued_marked:
                        self._queued_counts[node_id] = max(0, self._queued_counts.get(node_id, 0) - 1)
                    raise RunCancelled()
                active = self._active_slots.get(node_id, 0)
                if active < max_conc:
                    if queued_marked:
                        self._queued_counts[node_id] = max(0, self._queued_counts.get(node_id, 0) - 1)
                    self._active_slots[node_id] = active + 1
                    self._broadcast("pool_updated", {"node_id": node_id})
                    return
                if not queued_marked:
                    queued_marked = True
                    self._queued_counts[node_id] = self._queued_counts.get(node_id, 0) + 1
                    self._sched_cond.release()
                    try:
                        self._update_run(run_id, status="queued", current_action=f"并发队列 · 等待 {node['name']} 空闲槽位")
                        self._add_step(run_id, "status", "进入并发队列", f"节点 {node['name']} 已达并发上限 ({max_conc})")
                        self._broadcast("pool_updated", {"node_id": node_id})
                    finally:
                        self._sched_cond.acquire()
                self._sched_cond.wait(timeout=0.5)

    def _release_slot(self, node_id: str):
        with self._sched_cond:
            self._active_slots[node_id] = max(0, self._active_slots.get(node_id, 0) - 1)
            self._sched_cond.notify_all()
        self._broadcast("pool_updated", {"node_id": node_id})

    # --- Spawn, Wait, Cancel ---

    def spawn(self, *, title: str, prompt: str, role: str = "Worker", node_id: str | None = None,
              model: str | None = None, effort: str | None = None, tags: list[str] | None = None,
              permission_mode: str = "none", workspace_dir: str | None = None,
              parent_id: str | None = None, client_source: str = "ui",
              max_turns: int = DEFAULT_MAX_TURNS, timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS,
              allow_failover: bool | None = None) -> dict:
        title = _clip(str(title or "").strip(), 160)
        prompt = str(prompt or "").strip()
        if not prompt:
            raise ValueError("任务提示词（prompt）不能为空。")
        if len(prompt) > MAX_PROMPT_TEXT:
            raise ValueError("任务提示词过长，请精简至 128 KB 以内。")
        if not title:
            title = _clip(prompt.splitlines()[0], 60)
        role = _clip(str(role or "Worker").strip() or "Worker", 40)
        permission_mode = str(permission_mode or "none").strip()
        if permission_mode not in PERMISSION_MODES:
            raise ValueError("权限模式仅支持 none 或 read_only。")
        resolved_workspace = None
        if workspace_dir and str(workspace_dir).strip():
            wp = Path(str(workspace_dir).strip()).expanduser().resolve()
            if not wp.is_dir():
                raise ValueError(f"工作目录不存在：{workspace_dir}")
            resolved_workspace = str(wp)
        elif permission_mode == "read_only":
            raise ValueError("使用只读工作区工具（read_only）时，必须提供有效的 workspace_dir。")
        try:
            max_turns = max(1, min(MAX_TURNS_LIMIT, int(max_turns or DEFAULT_MAX_TURNS)))
            timeout_seconds = max(15, min(600, int(timeout_seconds or DEFAULT_TIMEOUT_SECONDS)))
        except (TypeError, ValueError):
            raise ValueError("轮次上限和超时时间必须是整数。") from None

        explicit_node = bool(node_id and str(node_id).strip())
        chosen = self._select_node(node_id=str(node_id).strip() if explicit_node else None,
                                   tags=_clean_tags(tags or []), model=str(model).strip() if model else None)
        chosen_model = str(model).strip() if model and MODEL_ID.fullmatch(str(model).strip()) else chosen["model"]
        chosen_effort = str(effort).strip() if effort is not None and str(effort).strip() else chosen.get("effort", "")
        if allow_failover is None:
            allow_failover = not explicit_node

        run_id = uuid.uuid4().hex[:16]
        root_id = run_id
        if parent_id:
            parent_id = str(parent_id).strip()
            with self._connect() as db:
                prow = db.execute("SELECT root_id FROM runs WHERE id=?", (parent_id,)).fetchone()
                if prow:
                    root_id = prow["root_id"]
                else:
                    parent_id = None

        now = utc_now()
        with self._connect() as db:
            db.execute(
                """INSERT INTO runs (
                    id, parent_id, root_id, client_source, role, title, prompt,
                    node_id, provider_id, provider_name, protocol, api_mode, model, effort,
                    permission_mode, workspace_dir, status, current_action, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (run_id, parent_id, root_id, client_source, role, title, prompt,
                 chosen["node_id"], chosen["provider_id"], chosen["name"], chosen["protocol"], chosen["api_mode"],
                 chosen_model, chosen_effort, permission_mode, resolved_workspace,
                 "pending", f"准备调用 {chosen['name']} · {chosen_model}", now),
            )
        cancel_ev = threading.Event()
        done_ev = threading.Event()
        with self._lock:
            self._cancel_events[run_id] = cancel_ev
            self._done_events[run_id] = done_ev

        run_obj = self.get_run(run_id, include_steps=False)
        self._broadcast("run_updated", run_obj)
        self._add_step(run_id, "status", "任务已创建", f"目标节点：{chosen['name']}（{chosen['api_mode']} · {chosen_model}）")

        worker = threading.Thread(
            target=self._execute_run,
            args=(run_id, chosen, chosen_model, chosen_effort, prompt, permission_mode,
                  resolved_workspace, max_turns, timeout_seconds, bool(allow_failover), _clean_tags(tags or []),
                  cancel_ev, done_ev),
            daemon=True,
            name=f"subagent-{run_id[:8]}",
        )
        worker.start()
        return run_obj

    def wait(self, run_ids: list[str], *, timeout_seconds: int = 300, parent_run_id: str | None = None) -> list[dict]:
        deadline = time.monotonic() + max(1, min(900, int(timeout_seconds or 300)))
        if parent_run_id:
            try:
                self._update_run(parent_run_id, status="waiting", current_action=f"等待 {len(run_ids)} 个子任务完成")
            except Exception:
                pass
        for rid in run_ids:
            with self._lock:
                ev = self._done_events.get(rid)
            if ev:
                remaining = max(0.0, deadline - time.monotonic())
                ev.wait(timeout=remaining)
        return [self.get_run(rid, include_steps=False) for rid in run_ids]

    def cancel(self, run_id: str) -> dict:
        with self._sched_cond:
            ev = self._cancel_events.get(run_id)
            if ev:
                ev.set()
            self._sched_cond.notify_all()
        run = self.get_run(run_id, include_steps=False)
        if run["status"] in ACTIVE_STATUSES:
            self._update_run(run_id, status="cancelled", current_action="已手动中止", finished_at=utc_now())
            self._add_step(run_id, "status", "任务已中止", "收到取消请求。")
        return self.get_run(run_id, include_steps=True)

    # --- Execution Loop ---

    def _record_telemetry(self, node: dict, model: str, effort: str, resp: dict | None,
                          latency_ms: int, status: str, http_status: int | None, error_code: str | None = None):
        event = {
            "timestamp": utc_now(),
            "source": "subagent",
            "provider_id": node["provider_id"],
            "provider_name": node["name"],
            "protocol": node["protocol"],
            "role": "subagent",
            "request_id": uuid.uuid4().hex,
            "request_model": model,
            "forwarded_model": model,
            "response_model": (resp or {}).get("response_model"),
            "response_id": (resp or {}).get("response_id"),
            "requested_effort": effort or None,
            "model_source": "subagent_runtime",
            "effort_source": "subagent_runtime" if effort else None,
            "status": status,
            "http_status": http_status,
            "latency_ms": latency_ms,
            "error_code": error_code,
            "input_tokens": (resp or {}).get("input_tokens"),
            "cached_input_tokens": (resp or {}).get("cached_input_tokens"),
            "output_tokens": (resp or {}).get("output_tokens"),
            "reasoning_tokens": (resp or {}).get("reasoning_tokens"),
            "usage_source": "subagent_response" if resp else None,
        }
        if urllib.parse.urlsplit(node["base_url"]).hostname == "anyrouter.top":
            event["pricing_origin"] = "anyrouter.top"
        try:
            self.telemetry.record(event)
        except Exception:
            pass

    def _run_on_node(self, run_id: str, node: dict, model: str, effort: str, prompt: str,
                     permission_mode: str, workspace_dir: str | None, max_turns: int,
                     timeout_seconds: int, cancel_event: threading.Event) -> dict:
        validate_upstream(node["base_url"], self.allow_local)
        api_key = self._node_api_key(node)
        use_tools = permission_mode == "read_only" and bool(workspace_dir) and node.get("allow_tools", True)
        tools = _tool_definitions() if use_tools else []
        workspace = Path(workspace_dir) if workspace_dir else None

        system_prompt = (
            "You are a focused Subagent delegated by a primary orchestrator to save quota and work efficiently. "
            "Follow the user prompt accurately and return a concise, structured, directly usable result."
        )
        if use_tools:
            system_prompt += (
                f" You have read-only tools confined to workspace '{workspace_dir}'. "
                "Inspect only the necessary files and then provide your final answer."
            )

        api_mode = node["api_mode"]
        responses_input = [{"role": "user", "content": prompt}]
        chat_messages = [{"role": "system", "content": system_prompt}, {"role": "user", "content": prompt}]
        gemini_contents = [{"role": "user", "parts": [{"text": prompt}]}]

        totals = {"input_tokens": 0, "cached_input_tokens": 0, "output_tokens": 0, "reasoning_tokens": 0}
        has_usage = False
        last_http = None
        final_text = ""

        for turn in range(1, max_turns + 1):
            if cancel_event.is_set() or self._closing:
                raise RunCancelled()
            action = f"第 {turn} 轮推理 · {node['name']}" if turn > 1 else f"请求 {node['name']} ({model})"
            self._update_run(run_id, status="running", current_action=action,
                             node_id=node["node_id"], provider_id=node["provider_id"],
                             provider_name=node["name"], protocol=node["protocol"],
                             api_mode=api_mode, model=model, effort=effort)
            self._add_step(run_id, "model_call", f"模型推理 #{turn}", f"{node['name']} · {api_mode} · {model}")

            turn_started = time.monotonic()
            try:
                if api_mode == "responses":
                    resp = _call_openai_responses(
                        self.opener, node["base_url"], api_key, model, system_prompt,
                        responses_input, tools, effort, timeout_seconds,
                    )
                elif api_mode == "chat":
                    resp = _call_openai_chat(
                        self.opener, node["base_url"], api_key, model,
                        chat_messages, tools, effort, timeout_seconds,
                    )
                else:
                    resp = _call_gemini_native(
                        self.opener, node["base_url"], api_key, model, system_prompt,
                        gemini_contents, tools, effort, timeout_seconds,
                    )
            except UpstreamCallError as exc:
                self._record_telemetry(node, model, effort, None, round((time.monotonic() - turn_started) * 1000),
                                       "error", exc.http_status, "upstream_http_error" if exc.http_status else "upstream_connection_failed")
                raise

            turn_ms = round((time.monotonic() - turn_started) * 1000)
            last_http = resp.get("http_status")
            self._record_telemetry(node, model, effort, resp, turn_ms, "success", last_http)
            for key in totals:
                val = resp.get(key)
                if val is not None:
                    totals[key] += val
                    has_usage = True

            tool_calls = resp.get("tool_calls") or []
            if not tool_calls or not use_tools or workspace is None:
                final_text = resp.get("text") or ""
                if not final_text and tool_calls:
                    final_text = "(模型请求了工具调用，但当前节点禁用了工具。)"
                break

            # Append assistant tool calls to protocol-specific conversation state.
            if api_mode == "responses":
                if resp.get("text"):
                    responses_input.append({"role": "assistant", "content": resp["text"]})
                for tc in tool_calls:
                    responses_input.append({
                        "type": "function_call",
                        "call_id": tc["id"],
                        "name": tc["name"],
                        "arguments": tc["raw_arguments"],
                    })
            elif api_mode == "chat":
                chat_messages.append({
                    "role": "assistant",
                    "content": resp.get("text") or None,
                    "tool_calls": [
                        {"id": tc["id"], "type": "function",
                         "function": {"name": tc["name"], "arguments": tc["raw_arguments"]}}
                        for tc in tool_calls
                    ],
                })
            else:
                gemini_contents.append({"role": "model", "parts": resp.get("model_parts") or [
                    {"functionCall": {"name": tc["name"], "args": tc["arguments"]}} for tc in tool_calls
                ]})

            gemini_fn_responses = []
            for tc in tool_calls:
                if cancel_event.is_set() or self._closing:
                    raise RunCancelled()
                try:
                    summary, output = execute_readonly_tool(workspace, tc["name"], tc["arguments"])
                except ValueError as exc:
                    summary, output = f"工具受限 {tc['name']}", f"Error: {exc}"
                self._update_run(run_id, status="running", current_action=summary)
                self._add_step(run_id, "tool_call", summary, _clip(output, 1200))
                if api_mode == "responses":
                    responses_input.append({
                        "type": "function_call_output",
                        "call_id": tc["id"],
                        "output": output,
                    })
                elif api_mode == "chat":
                    chat_messages.append({"role": "tool", "tool_call_id": tc["id"], "content": output})
                else:
                    gemini_fn_responses.append({
                        "functionResponse": {"name": tc["name"], "response": {"output": output}}
                    })
            if api_mode == "gemini" and gemini_fn_responses:
                gemini_contents.append({"role": "user", "parts": gemini_fn_responses})
        else:
            if not final_text:
                final_text = "(已达到最大推理轮次上限，请查看步骤记录或增大轮次。)"

        return {
            "text": final_text[:MAX_RESULT_TEXT],
            "http_status": last_http,
            "usage": totals if has_usage else None,
        }

    def _execute_run(self, run_id: str, initial_node: dict, initial_model: str, effort: str,
                     prompt: str, permission_mode: str, workspace_dir: str | None,
                     max_turns: int, timeout_seconds: int, allow_failover: bool, tags: list[str],
                     cancel_event: threading.Event, done_event: threading.Event):
        overall_start = time.monotonic()
        tried: set[str] = set()
        node = initial_node
        model = initial_model
        failover_from = None
        try:
            for attempt in range(3):
                acquired_node_id = node["node_id"]
                tried.add(acquired_node_id)
                self._acquire_slot(run_id, node, cancel_event)
                try:
                    if attempt == 0:
                        self._update_run(run_id, status="running", started_at=utc_now(),
                                         current_action=f"请求 {node['name']} ({model})")
                    result = self._run_on_node(
                        run_id, node, model, effort, prompt, permission_mode,
                        workspace_dir, max_turns, timeout_seconds, cancel_event,
                    )
                except UpstreamCallError as exc:
                    if exc.retryable:
                        with self._lock:
                            self._cooldowns[acquired_node_id] = time.monotonic() + node["cooldown_seconds"]
                        self._broadcast("pool_updated", {"node_id": acquired_node_id})
                    if exc.retryable and allow_failover and attempt < 2:
                        try:
                            next_node = self._select_node(tags=tags, exclude=tried)
                        except ValueError:
                            next_node = None
                        if next_node:
                            failover_from = failover_from or node["name"]
                            self._add_step(
                                run_id, "failover",
                                f"节点异常，切换至 {next_node['name']}",
                                f"{node['name']} 返回 {exc}；已冷却 {node['cooldown_seconds']}s 并切换备用节点。",
                            )
                            self._update_run(run_id, failover_from=failover_from,
                                             current_action=f"已切换至 {next_node['name']}")
                            node = next_node
                            model = next_node["model"]
                            continue
                    raise
                finally:
                    self._release_slot(acquired_node_id)

                latency_ms = round((time.monotonic() - overall_start) * 1000)
                usage = result["usage"] or {}
                self._add_step(run_id, "output", "工作已完成", _clip(result["text"], 1200))
                self._update_run(
                    run_id,
                    status="completed",
                    current_action="工作已完成",
                    finished_at=utc_now(),
                    latency_ms=latency_ms,
                    http_status=result["http_status"],
                    input_tokens=usage.get("input_tokens"),
                    cached_input_tokens=usage.get("cached_input_tokens"),
                    output_tokens=usage.get("output_tokens"),
                    reasoning_tokens=usage.get("reasoning_tokens"),
                    result_text=result["text"],
                    failover_from=failover_from,
                )
                return
        except RunCancelled:
            self._update_run(run_id, status="cancelled", current_action="已中止",
                             finished_at=utc_now(), latency_ms=round((time.monotonic() - overall_start) * 1000))
        except Exception as exc:
            err_msg = _clip(str(exc) or type(exc).__name__, 400)
            http_code = getattr(exc, "http_status", None)
            self._add_step(run_id, "error", "执行失败", err_msg)
            self._update_run(
                run_id,
                status="failed",
                current_action="执行失败",
                finished_at=utc_now(),
                latency_ms=round((time.monotonic() - overall_start) * 1000),
                http_status=http_code,
                error_message=err_msg,
                failover_from=failover_from,
            )
        finally:
            done_event.set()
            with self._lock:
                self._cancel_events.pop(run_id, None)

    def close(self):
        with self._sched_cond:
            self._closing = True
            for ev in self._cancel_events.values():
                ev.set()
            self._sched_cond.notify_all()
            subscribers = list(self._subscribers)
        for q in subscribers:
            try:
                q.put_nowait(None)
            except queue.Full:
                pass
