"""Authenticated loopback relay with bounded, metadata-only stream inspection."""

from __future__ import annotations

import hmac
import http.client
import ipaddress
import itertools
import json
import re
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

from . import claude_relay
from .aggregation import MODEL_ID, PREFIX
from .claude_openai import to_anthropic, to_openai
from .storage import find_legacy_antigravity_provider
from .telemetry import count, utc_now


MAX_REQUEST = 32 * 1024 * 1024
MAX_METADATA = 8 * 1024 * 1024
GEMINI_HEADER_GRACE = 1.0
_SAFE_MEDIA_TYPES = {"application/json", "text/event-stream", "text/plain"}
_JSON_MEDIA_TYPE = re.compile(r"[a-z0-9!#$&^_.+-]+/[a-z0-9!#$&^_.+-]+\+json")


def _relay_headers(handler, code, content_type, request_id, model=None):
    content_type = content_type.strip().replace("\t", " ")
    media_type = content_type.partition(";")[0].strip().lower()
    if ((media_type not in _SAFE_MEDIA_TYPES and not _JSON_MEDIA_TYPE.fullmatch(media_type))
            or not content_type.isascii() or not content_type.isprintable() or "," in content_type):
        content_type = "application/octet-stream"
    handler.send_response(code)
    handler.send_header("Content-Type", content_type)
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("X-Content-Type-Options", "nosniff")
    handler.send_header("Content-Security-Policy", "default-src 'none'")
    handler.send_header("X-Agent-Switch-Request-Id", request_id)
    if model and model.isascii() and model.isprintable():
        handler.send_header("openai-model", model)
    handler.send_header("Connection", "close")
    handler.end_headers()
    handler.close_connection = True


class _GeminiHeaderWait:
    """Keep the desktop's header deadline independent of upstream time to first byte."""

    def __init__(self, handler, request_id):
        self.handler = handler
        self.request_id = request_id
        self.sent = False
        self.disconnected = False
        self.ready = threading.Event()
        self.thread = threading.Thread(target=self._wait, daemon=True)
        self.thread.start()

    def _wait(self):
        if self.ready.wait(GEMINI_HEADER_GRACE):
            return
        try:
            _relay_headers(self.handler, 200, "text/event-stream; charset=utf-8", self.request_id)
            self.sent = True
            while True:
                # The Gemini Go client skips empty SSE blocks, but rejects comment text.
                self.handler.wfile.write(b"\n\n")
                self.handler.wfile.flush()
                if self.ready.wait(10):
                    return
        except OSError:
            self.disconnected = True

    def finish(self):
        # The request thread takes sole ownership of the socket after this join.
        self.ready.set()
        self.thread.join()


def _gemini_error_body(code, message):
    status = {400: "INVALID_ARGUMENT", 401: "UNAUTHENTICATED", 403: "PERMISSION_DENIED",
              404: "NOT_FOUND", 429: "RESOURCE_EXHAUSTED", 500: "INTERNAL",
              504: "DEADLINE_EXCEEDED"}.get(code, "UNAVAILABLE")
    return json.dumps({"error": {"code": code, "status": status, "message": message}}).encode("ascii")


def drain_rejected_body(handler, max_bytes=64 * 1024, timeout=0.2):
    """Drain a small declared body before closing, avoiding Windows TCP resets.

    Authentication still precedes parsing. Untrusted chunked, oversized, or slow
    bodies are never drained without a bound. Callers mark consumed bytes using
    ``_agent_switch_body_read`` after a normal body read.
    """
    if handler.headers.get("Transfer-Encoding"):
        return False
    value = handler.headers.get("Content-Length", "0")
    if len(value) > 10 or not value.isdecimal():
        return False
    remaining = int(value) - getattr(handler, "_agent_switch_body_read", 0)
    if remaining <= 0:
        return True
    if remaining > max_bytes:
        return False
    original_timeout = handler.connection.gettimeout()
    try:
        handler.connection.settimeout(timeout)
        discarded = handler.rfile.read(remaining)
        handler._agent_switch_body_read = getattr(handler, "_agent_switch_body_read", 0) + len(discarded)
        return len(discarded) == remaining
    except (OSError, TimeoutError, ValueError):
        return False
    finally:
        handler.connection.settimeout(original_timeout)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def validate_upstream(url: str, allow_local=False):
    """Validate the configured endpoint; redirects are separately disabled on requests."""
    if not isinstance(url, str) or any(ord(c) < 33 for c in url) or "\\" in url:
        raise ValueError("服务商地址格式无效。")
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme not in (("https", "http") if allow_local else ("https",)):
        raise ValueError("服务商必须使用 HTTPS。")
    if not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError("服务商地址不能包含凭据、查询参数或片段。")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("服务商端口无效。") from exc
    path = urllib.parse.unquote(parsed.path)
    if ".." in path.split("/") or "\\" in path or "%" in path:
        raise ValueError("服务商路径无效。")
    if not allow_local:
        hostname = parsed.hostname.rstrip(".").lower()
        if hostname == "localhost" or hostname.endswith((".localhost", ".local", ".internal")):
            raise ValueError("服务商地址不能指向本机或局域网。")
        try:
            addresses = {item[4][0] for item in socket.getaddrinfo(hostname, port or 443, type=socket.SOCK_STREAM)}
        except socket.gaierror as exc:
            raise ValueError("无法解析服务商域名，请检查网络。") from exc
        for value in addresses:
            addr = ipaddress.ip_address(value)
            # Clash/Mihomo's documented fake-IP range is a transport route, not a LAN endpoint.
            fake_ip = isinstance(addr, ipaddress.IPv4Address) and addr in ipaddress.ip_network("198.18.0.0/15")
            if not addr.is_global and not fake_ip:
                raise ValueError("服务商域名解析到了本机、私网或保留地址。")
    return parsed


def _safe_string(value):
    return value[:300] if isinstance(value, str) else None


def _dict(value):
    return value if isinstance(value, dict) else {}


def _antigravity_chat_model(provider, requested, effort):
    # Desktop can send the base ID after stripping the selected model's effort suffix.
    default = provider["model"]
    models = [default, *provider.get("extra_models", [])]
    if requested in models:
        return requested
    variants = []
    for model in models:
        base, _, suffix = model.rpartition("-")
        if base == requested and suffix in {"low", "medium", "high", "xhigh", "max"}:
            if suffix == effort:
                return model
            variants.append(model)
    return variants[0] if variants else default


def _normalize_anyrouter_tool_limits(tools):
    # Antigravity emits these int64 schema fields as ProtoJSON strings. AnyRouter
    # accepts JSON numbers and can close the response without an event for strings.
    if not isinstance(tools, list):
        return False
    schemas = []
    for tool in tools:
        declarations = _dict(tool).get("functionDeclarations")
        if isinstance(declarations, list):
            schemas.extend(_dict(declaration).get("parameters") for declaration in declarations)
    changed = False
    while schemas:
        schema = schemas.pop()
        if not isinstance(schema, dict):
            continue
        for key in ("minLength", "maxLength", "minItems", "maxItems", "minProperties", "maxProperties"):
            value = schema.get(key)
            if isinstance(value, str) and re.fullmatch(r"[0-9]{1,16}", value) and int(value) < 2**53:
                schema[key] = int(value)
                changed = True
        schemas.extend(_dict(schema.get("properties")).values())
        schemas.append(schema.get("items"))
        if isinstance(schema.get("anyOf"), list):
            schemas.extend(schema["anyOf"])
    return changed


def gemini_json_events(response):
    """Adapt a buffered Gemini JSON response to the SSE requested by the desktop client."""
    raw = response.read(MAX_REQUEST + 1)
    if len(raw) > MAX_REQUEST:
        raise ValueError()
    chunks = json.loads(raw)
    if not isinstance(chunks, list):
        chunks = [chunks]
    if not chunks or not all(isinstance(chunk, dict) and
                             any(key in chunk for key in ("candidates", "promptFeedback", "usageMetadata", "error"))
                             for chunk in chunks):
        raise ValueError()
    return (b"data: " + json.dumps(chunk, ensure_ascii=True, separators=(",", ":")).encode("ascii") + b"\n\n"
            for chunk in chunks)


def _codex_session_id(headers, body):
    # Record only a UUID, never an arbitrary incoming header or request payload.
    for value in (*[headers.get(k) for k in ("session_id", "x-session-id", "session-id", "thread-id")],
                  _dict(body.get("metadata")).get("session_id")):
        if isinstance(value, str) and re.fullmatch(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", value):
            return value.lower()
    return None


def gemini_tool_pricing(tools):
    # Only the native tool names determine this category. Do not store URLs, queries, or schemas.
    if not isinstance(tools, list) or not tools:
        return "unknown"
    kinds = set()
    for item in tools:
        if not isinstance(item, dict) or not item:
            return "unknown"
        kinds.update(key.replace("_", "").lower() for key in item)
    if kinds <= {"urlcontext", "filesearch"}:
        return "retrieval"
    if kinds <= {"googlesearch", "googlesearchretrieval"}:
        return "search"
    return "unknown"


class StreamMetadata:
    """Keep only counters and routing facts; payload text is discarded after each event."""
    def __init__(self, protocol, streaming):
        self.protocol = protocol
        self.streaming = streaming
        self.values = {}
        self.buffer = bytearray()
        self.event_lines = []
        self.event_bytes = 0
        self.dropping = False
        self.terminal = False
        self.failed = False
        self.incomplete = False
        self.gemini_output = False
        self.gemini_stream_error = None
        self.gemini_prompt_tokens = None
        self.metadata_truncated = False

    def _set(self, key, value):
        if value is not None:
            self.values[key] = value

    def observe_model_header(self, headers):
        if self.protocol != "openai" or not headers:
            return
        for name, value in headers.items():
            if name.lower() != "openai-model":
                continue
            if isinstance(value, list):
                value = next((v for v in value if isinstance(v, str) and v.strip()), None)
            if isinstance(value, str) and value.strip():
                self.values.update(response_model=value.strip()[:300], response_model_source="upstream_header")
            return

    def observe(self, obj):
        if not isinstance(obj, dict):
            return
        event_type = obj.get("type")
        if event_type in ("error", "response.failed") or obj.get("error"):
            self.failed = True
            self.terminal = True
            self.values["error_code"] = "upstream_reported_error"
        if event_type == "response.incomplete":
            self.incomplete = True
            self.terminal = True
        value = _dict(obj.get("response")) or obj
        if self.protocol == "anthropic":
            if event_type == "message_start":
                value = _dict(obj.get("message"))
            elif event_type == "message_stop":
                self.terminal = True
        inner = _dict(value.get("data"))
        if not isinstance(value.get("choices"), list) and isinstance(inner.get("choices"), list):
            value = {**inner, **{k: v for k, v in value.items() if k not in ("choices", "data") and v is not None}}
        self._set("response_id", _safe_string(value.get("id") or value.get("responseId") or obj.get("response_id")))
        self.observe_model_header(_dict(obj.get("headers")))
        self.observe_model_header(_dict(value.get("headers")))
        model = _safe_string(value.get("model") or value.get("modelVersion"))
        if model and self.values.get("response_model_source") != "upstream_header":
            self.values.update(response_model=model, response_model_source="upstream_response")
        reasoning = _dict(value.get("reasoning"))
        effort = _safe_string(reasoning.get("effort") or value.get("reasoning_effort"))
        if effort:
            self.values.update(response_effort=effort, response_effort_source="upstream_response")
        if value.get("status") == "failed":
            self.failed = self.terminal = True
            self.values["error_code"] = "upstream_reported_error"
        elif value.get("status") == "incomplete":
            self.incomplete = self.terminal = True
        elif value.get("status") == "completed" or event_type in ("response.completed", "response.done"):
            self.terminal = True
        usage = _dict(value.get("usage"))
        if usage:
            self._set("input_tokens", count(usage.get("input_tokens", usage.get("prompt_tokens"))))
            self._set("output_tokens", count(usage.get("output_tokens", usage.get("completion_tokens"))))
            details_in = _dict(usage.get("input_tokens_details")) or _dict(usage.get("prompt_tokens_details"))
            details_out = _dict(usage.get("output_tokens_details")) or _dict(usage.get("completion_tokens_details"))
            cached = [count(v) for v in (usage.get("cache_read_input_tokens"), details_in.get("cached_tokens"),
                                          usage.get("prompt_cache_hit_tokens"))]
            self._set("cached_input_tokens", next((v for v in cached if v), 0 if 0 in cached else None))
            self._set("cache_write_tokens", count(usage.get("cache_write_input_tokens", usage.get("cache_write_tokens",
                                                  usage.get("cache_creation_input_tokens", details_in.get("cache_write_tokens"))))))
            # Messages separates uncached input, cache reads and cache creation.
            # message_delta can carry just the cumulative output count.
            if self.protocol == "anthropic" and count(usage.get("input_tokens")) is not None:
                self.values["input_tokens"] += (self.values.get("cached_input_tokens", 0)
                                                + self.values.get("cache_write_tokens", 0))
            self._set("reasoning_tokens", count(details_out.get("reasoning_tokens")))
            writes = _dict(details_in.get("cache_write_tokens_details"))
            self._set("cache_write_30m_tokens", count(writes.get("ttl_30m_tokens")))
            self._set("cache_write_12h_tokens", count(writes.get("ttl_12h_tokens")))
            self.values["usage_source"] = "upstream_usage"
        gemini_usage = _dict(value.get("usageMetadata"))
        if gemini_usage:
            prompt = count(gemini_usage.get("promptTokenCount"))
            if prompt is not None:
                self.gemini_prompt_tokens = prompt
            self._set("tool_input_tokens", count(gemini_usage.get("toolUsePromptTokenCount")))
            if self.gemini_prompt_tokens is not None:
                self.values["input_tokens"] = self.gemini_prompt_tokens + self.values.get("tool_input_tokens", 0)
            if "cachedContentTokenCount" in gemini_usage or "cached_input_tokens" not in self.values:
                self._set("cached_input_tokens", count(gemini_usage.get("cachedContentTokenCount", 0)))
            candidates = count(gemini_usage.get("candidatesTokenCount"))
            thoughts = count(gemini_usage.get("thoughtsTokenCount", 0))
            if candidates is not None and thoughts is not None:
                self._set("output_tokens", candidates + thoughts)
            self._set("reasoning_tokens", thoughts)
            self.values["usage_source"] = "gemini_usage_metadata"
        choices = value.get("choices")
        if isinstance(choices, list) and any(isinstance(c, dict) and c.get("finish_reason") is not None for c in choices):
            self.terminal = True
        candidates = value.get("candidates")
        if self.protocol == "gemini" and isinstance(candidates, list):
            for candidate in candidates:
                parts = _dict(_dict(candidate).get("content")).get("parts")
                if isinstance(parts, list) and any(isinstance(part, dict) and not part.get("thought") and
                    ((isinstance(part.get("text"), str) and part["text"].strip()) or
                     any(part.get(key) for key in ("functionCall", "inlineData", "fileData",
                                                   "executableCode", "codeExecutionResult"))) for part in parts):
                    self.gemini_output = True
                reason = _dict(candidate).get("finishReason")
                if self.streaming and isinstance(reason, str):
                    if reason in ("MAX_TOKENS", "CONTINUATION"):
                        self.incomplete = True
                        self.values["error_code"] = ("upstream_output_limit" if reason == "MAX_TOKENS"
                                                     else "upstream_continuation")
                    elif reason not in ("STOP", "FINISH_REASON_UNSPECIFIED", ""):
                        self.failed = True
                        self.values["error_code"] = ("upstream_malformed_function_call" if reason == "MALFORMED_FUNCTION_CALL"
                                                     else "upstream_generation_stopped")
                ratings = _dict(candidate).get("safetyRatings")
                if isinstance(ratings, list) and any(_dict(rating).get("blocked") is True for rating in ratings):
                    self.failed = self.terminal = True
                    self.values["error_code"] = "upstream_prompt_blocked"
        if isinstance(candidates, list) and any(isinstance(c, dict) and c.get("finishReason")
                                                and c["finishReason"] != "FINISH_REASON_UNSPECIFIED" for c in candidates):
            self.terminal = True
        if _dict(value.get("promptFeedback")).get("blockReason"):
            self.failed = self.terminal = True
            self.values["error_code"] = "upstream_prompt_blocked"
        if not self.streaming and (usage or gemini_usage or isinstance(choices, list) or isinstance(candidates, list)):
            self.terminal = True

    def _event(self):
        if not self.dropping and self.event_lines:
            raw = b"\n".join(self.event_lines)
            if raw.strip() == b"[DONE]":
                self.terminal = True
            else:
                try:
                    self.observe(json.loads(raw))
                except (ValueError, UnicodeDecodeError):
                    pass
        self.event_lines.clear()
        self.event_bytes = 0
        self.dropping = False

    def feed(self, data):
        if not self.streaming:
            if not self.dropping:
                if len(self.buffer) + len(data) <= MAX_METADATA:
                    self.buffer.extend(data)
                else:
                    self.buffer.clear()
                    self.dropping = True
            return
        self.buffer.extend(data)
        while True:
            index = self.buffer.find(b"\n")
            if index < 0:
                if len(self.buffer) > MAX_METADATA:
                    self.buffer.clear()
                    self.dropping = True
                    self.metadata_truncated = True
                break
            line = bytes(self.buffer[:index]).rstrip(b"\r")
            del self.buffer[:index + 1]
            if not line:
                self._event()
            elif line.startswith(b"data:") and not self.dropping:
                content = line[5:].lstrip(b" ")
                self.event_bytes += len(content)
                if self.event_bytes > MAX_METADATA:
                    self.event_lines.clear()
                    self.dropping = True
                    self.metadata_truncated = True
                else:
                    self.event_lines.append(content)

    def finish(self):
        if self.streaming:
            # A complete data line without its final blank separator is valid at EOF.
            if self.buffer.startswith(b"data:") and not self.dropping:
                self.event_lines.append(bytes(self.buffer[5:]).strip())
            self._event()
        elif not self.dropping:
            try:
                value = json.loads(self.buffer)
                if isinstance(value, list):
                    for item in value:
                        self.observe(item)
                else:
                    self.observe(value)
            except (ValueError, UnicodeDecodeError):
                pass
        self.buffer.clear()


_SSE_EVENT_END = re.compile(rb"(?:\r\n|\n|\r(?!\n))(?:\r\n|\n|\r(?!\n))")


def _sse_frames(chunks):
    """Yield whole framed events, passing oversized events through in bounded pieces."""
    pending = bytearray()
    offset = 0
    oversized = False
    for chunk in itertools.chain(chunks, (None,)):
        if chunk is not None:
            pending.extend(chunk)
        start = 0
        while match := _SSE_EVENT_END.search(pending, offset):
            end = match.end()
            if chunk is not None and end == len(pending) and pending[-1] == 13:
                break  # A split CRLF may still have its final LF in the next read.
            yield bytes(pending[start:end]), not oversized and end - start <= MAX_METADATA, True
            start = offset = end
            oversized = False
        del pending[:start]
        # The longest event separator is CRLF CRLF. Keep its possible prefix for the next read.
        offset = max(0, len(pending) - 3)
        if len(pending) > MAX_METADATA:
            yield bytes(pending[:offset]), False, False
            del pending[:offset]
            offset = 0
            oversized = True
        if chunk is None and pending:
            yield bytes(pending), not oversized, False


def _claude_chat_response(response, media_type, chunks, observed, request, query):
    """Read upstream usage before translating. Some gateways return JSON even for stream=True."""
    if observed.streaming:
        if not request.get("stream"):
            raise ValueError()
        events = claude_relay.chat_events(_sse_frames(chunks))
    else:
        if media_type != "application/json" and not media_type.endswith("+json"):
            raise ValueError()
        raw = response.read(MAX_REQUEST + 1)
        if len(raw) > MAX_REQUEST:
            raise ValueError()
        reply = json.loads(raw)
        if not isinstance(reply, dict) or reply.get("error"):
            raise ValueError()
        if not request.get("stream"):
            observed.observe(reply)
            result = (to_anthropic(reply, request["model"]) if request else
                      claude_relay.model_list(reply, int(query.get("limit", ["1000"])[0])))
            return "application/json; charset=utf-8", (json.dumps(result, allow_nan=False).encode(),)
        events = (reply,)
    return "text/event-stream; charset=utf-8", claude_relay.stream_messages(events, observed, request["model"])


def _gemini_stream_failure(observed, code):
    messages = {
        "upstream_empty_gemini_output": "上游未返回可显示的 Gemini 内容或工具调用。",
        "upstream_incomplete": "Gemini 响应在结束标记之前中断，此次回复未完成。",
        "transport_interrupted": "读取 Gemini 响应时连接中断，此次回复未完成。",
        "upstream_non_gemini_response": "上游没有返回有效的 Gemini 流式响应。",
    }
    observed.gemini_stream_error = messages[code]
    observed.incomplete = True
    observed.values["error_code"] = code
    failure = {"error": {"code": 502, "status": "UNAVAILABLE", "message": messages[code]}}
    prefix = b"\n\n" if observed.metadata_truncated else b""
    return prefix + b"data: " + json.dumps(failure).encode("ascii") + b"\n\n"


def gemini_stream_chunks(chunks, observed):
    """Validate each Gemini SSE event before exposing its terminal marker to the desktop."""
    try:
        for frame, inspectable, delimited in _sse_frames(chunks):
            if not inspectable:
                observed.metadata_truncated = True
                yield frame
                continue
            fields = [line for line in frame.splitlines() if line]
            lines = [line[5:].lstrip(b" ") for line in fields if line.startswith(b"data:")]
            if not delimited and not lines:
                break
            if fields and all(line.startswith(b":") for line in fields):
                # The desktop Gemini SDK can try to decode a standalone SSE comment as JSON.
                yield b"\n\n"
                continue
            if lines:
                raw = b"\n".join(lines)
                if raw.strip() == b"[DONE]":
                    if not observed.terminal and not observed.metadata_truncated:
                        yield _gemini_stream_failure(observed, "upstream_incomplete")
                        return
                    # Some compatible providers append this OpenAI sentinel after Gemini STOP.
                    # A native Gemini SDK expects a JSON object in every data field.
                    continue
                else:
                    try:
                        obj = json.loads(raw)
                    except (ValueError, UnicodeDecodeError, RecursionError):
                        obj = None
                    if not isinstance(obj, dict) or not any(key in obj for key in
                                                            ("candidates", "promptFeedback", "usageMetadata", "error",
                                                             "modelVersion", "responseId", "createTime", "modelStatus")):
                        if not observed.terminal:
                            code = "upstream_non_gemini_response" if delimited else "upstream_incomplete"
                            yield _gemini_stream_failure(observed, code)
                        return
                    observed.observe(obj)
                    if (observed.terminal and not observed.gemini_output and not observed.failed
                            and not observed.incomplete and not observed.metadata_truncated):
                        yield _gemini_stream_failure(observed, "upstream_empty_gemini_output")
                        return
                    if not delimited:
                        # A complete final data line at EOF is accepted by the Gemini client.
                        frame = frame.rstrip(b"\r\n") + b"\n\n"
            yield frame
    except (OSError, http.client.HTTPException, ValueError):
        if not observed.terminal:
            yield _gemini_stream_failure(observed, "transport_interrupted")
        return
    if not observed.terminal:
        if observed.metadata_truncated:
            # The missing marker may have been inside a large inline media event.
            observed.incomplete = True
            observed.values["error_code"] = "upstream_completion_unverified"
        else:
            code = "upstream_incomplete" if observed.gemini_output else "upstream_empty_gemini_output"
            yield _gemini_stream_failure(observed, code)


def _active_codex_group(state, group_id):
    active_map = state.get("active", {})
    for slot in ("codex", "codex_cli"):
        candidate = active_map.get(slot) or {}
        if candidate.get("kind") == "aggregation" and candidate.get("id") == group_id:
            return candidate
    return None


class Proxy:
    def __init__(self, store, telemetry, allow_local_upstream=False):
        self.store = store
        self.telemetry = telemetry
        self.allow_local_upstream = allow_local_upstream
        self.opener = urllib.request.build_opener(NoRedirect())

    @staticmethod
    def _error(handler, code, message, *, messages=False):
        drain_rejected_body(handler)
        error = (claude_relay.error_body(code, message) if messages else
                 {"error": {"message": message, "type": "agent_switch_error"}})
        data = json.dumps(error, ensure_ascii=False).encode()
        handler.send_response(code)
        handler.send_header("Content-Type", "application/json; charset=utf-8")
        handler.send_header("Content-Length", str(len(data)))
        handler.send_header("Cache-Control", "no-store")
        handler.send_header("X-Content-Type-Options", "nosniff")
        handler.send_header("Content-Security-Policy", "default-src 'none'")
        handler.send_header("Connection", "close")
        handler.end_headers()
        handler.wfile.write(data)
        handler.wfile.flush()
        handler.close_connection = True

    def handle(self, handler, provider_id, suffix, *, aggregate=False):
        started = time.monotonic()
        try:
            if not ipaddress.ip_address(handler.client_address[0]).is_loopback:
                self._error(handler, 403, "仅允许本机连接。")
                return
        except ValueError:
            self._error(handler, 403, "连接来源无效。")
            return
        proxy_key_field = "proxy_key"
        with self.store.lock:
            state = self.store.read()
            group_id = provider_id
            if aggregate:
                group = _active_codex_group(state, group_id)
                if not group:
                    self._error(handler, 404, "该聚合配置已停用，请重新加载 Codex。")
                    return
                secret = self.store.get_secret('aggregate:' + group_id)
                protocol = "openai"
                client = "codex"
            else:
                provider = next((p for p in state.get("providers", []) if p.get("id") == provider_id), None)
                # Old shared URLs used the original provider ID for both clients. Only the
                # Antigravity-only chat endpoint accepts the old token of a migrated clone.
                if handler.command == "POST" and suffix == "/v1/chat/completions" and (not provider or provider.get("client") == "codex"):
                    legacy = find_legacy_antigravity_provider(state, provider_id)
                    if legacy and not legacy.get("legacy_proxy_retired") and legacy.get("protocol") == "openai":
                        provider, provider_id = legacy, legacy["id"]
                        proxy_key_field = "legacy_proxy_key"
                secret = self.store.get_secret("provider:" + provider_id) if provider else None
                protocol = provider.get("protocol", "openai") if provider else None
                client = provider.get("client") if provider else None
        if not secret or not secret.get(proxy_key_field) or (not aggregate and not secret.get("api_key")):
            self._error(handler, 404, "服务商不存在或尚未设置密钥。")
            return
        parsed_suffix = urllib.parse.urlsplit(suffix)
        query = urllib.parse.parse_qs(parsed_suffix.query, keep_blank_values=True)
        claude_chat = client == "claude" and protocol == "openai"
        messages_api = protocol == "anthropic" or claude_chat
        auth = handler.headers.get("Authorization", "")
        supplied = auth[7:] if auth.startswith("Bearer ") else ""
        if messages_api:
            supplied = handler.headers.get("x-api-key", "") or supplied
        elif protocol == "gemini":
            supplied = supplied or handler.headers.get("x-goog-api-key", "") or query.get("key", [""])[0]
        if not isinstance(supplied, str) or not hmac.compare_digest(supplied.encode(), str(secret[proxy_key_field]).encode()):
            self._error(handler, 401, "本地代理密钥无效。")
            return
        permitted = ("alt", "key") if protocol == "gemini" else ("beta", "limit") if messages_api else ()
        if parsed_suffix.scheme or parsed_suffix.netloc or parsed_suffix.fragment or any(k not in permitted for k in query):
            self._error(handler, 400, "请求路径或参数不受支持。")
            return
        path = parsed_suffix.path
        method = handler.command
        model_match = re.fullmatch(r"/(v1beta|v1)/models/([A-Za-z0-9_.-]+):(generateContent|streamGenerateContent|countTokens)", path)
        if (client == "codex" and protocol == "openai") or (client == "dsh" and protocol == "responses"):
            allowed = ((method == 'POST' and path in ('/v1/responses', '/v1/responses/compact'))
                       or (method == 'GET' and path == '/v1/models')) and not query
        elif client in ("antigravity", "dsh") and protocol == "openai":
            allowed = ((method == "POST" and path == "/v1/chat/completions")
                       or (method == "GET" and path == "/v1/models")) and not query
        elif client == "antigravity" and protocol == "gemini":
            allowed = (method == "POST" and bool(model_match)) or (method == "GET" and path in ("/v1beta/models", "/v1/models"))
        elif client in ("claude", "dsh") and messages_api:
            allowed = ((method == "POST" and path in ("/v1/messages", "/v1/messages/count_tokens")
                        and (not query or query == {"beta": ["true"]}))
                       or (method == "GET" and path == "/v1/models" and (not query or (
                           list(query) == ["limit"] and len(query["limit"]) == 1
                           and re.fullmatch(r"[1-9][0-9]{0,2}|1000", query["limit"][0])))))
        else:
            allowed = False
        if not allowed:
            self._error(handler, 404, "此服务商不支持该接口。")
            return
        if "alt" in query and query["alt"] != ["sse"]:
            self._error(handler, 400, "只支持 alt=sse。")
            return
        if aggregate and method == 'GET':
            members = {p['id'] for p in state['providers'] if p.get('client') == 'codex' and p.get('protocol') == 'openai'}
            if not set(group['members']).issubset(members):
                self._error(handler, 409, "聚合成员已改变，请重新启用聚合。")
                return
            handler.json(200, {'object': 'list', 'data': [
                {'id': slug, 'object': 'model', 'owned_by': route['name']}
                for slug, route in group['routes'].items()]})
            return
        body = None
        request_json = {}
        if method == "POST":
            if handler.headers.get("Transfer-Encoding"):
                self._error(handler, 411, "请求必须提供 Content-Length。")
                return
            try:
                length = int(handler.headers.get("Content-Length", "-1"))
            except ValueError:
                length = -1
            if length <= 0 or length > MAX_REQUEST:
                self._error(handler, 413 if length > MAX_REQUEST else 411, "JSON 请求大小无效，最大为 32 MiB。")
                return
            body = handler.rfile.read(length)
            handler._agent_switch_body_read = len(body)
            if len(body) != length:
                self._error(handler, 400, "请求体不完整。")
                return
            try:
                request_json = json.loads(body)
                if not isinstance(request_json, dict):
                    raise ValueError()
            except (ValueError, RecursionError):
                self._error(handler, 400, "请求必须为 JSON 对象。")
                return
        requested_model = request_json.get("model")
        forwarded_model = requested_model
        if aggregate:
            if not isinstance(requested_model, str):
                self._error(handler, 400, "聚合请求必须包含模型 ID。")
                return
            route = group['routes'].get(requested_model)
            if route:
                provider_id = route['provider_id']
                forwarded_model = route['model']
            elif MODEL_ID.fullmatch(requested_model) and not requested_model.startswith(PREFIX):
                provider_id = group['default_id']
            else:
                self._error(handler, 404, "所选聚合模型已移除或无效，请重新加载模型列表。")
                return
            with self.store.lock:
                state = self.store.read()
                active = _active_codex_group(state, group_id) or {}
                provider = next((p for p in state['providers'] if p['id'] == provider_id), None)
                if (active.get('id') != group_id or not provider or provider.get('client') != 'codex' or provider['protocol'] != 'openai'
                        or provider['base_url'] != group['endpoints'][provider_id]):
                    self._error(handler, 409, "服务商地址或聚合配置已改变，请重新启用聚合。")
                    return
                secret = self.store.get_secret('provider:' + provider_id) or {}
            if not secret.get('api_key'):
                self._error(handler, 404, "此聚合服务商缺少 API 密钥。")
                return
        elif client == "antigravity" and path == "/v1/chat/completions" and isinstance(requested_model, str):
            forwarded_model = _antigravity_chat_model(provider, requested_model, request_json.get("reasoning_effort"))
        if claude_chat and method == "POST":
            try:
                forwarded_model = claude_relay.upstream_model(provider, requested_model)
                chat = to_openai({**request_json, "model": forwarded_model})
                if path == "/v1/messages/count_tokens":
                    tokens = claude_relay.estimate_tokens(chat)
                    _relay_headers(handler, 200, "application/json", uuid.uuid4().hex)
                    handler.wfile.write(json.dumps({"input_tokens": tokens}).encode())
                    return
                body = json.dumps(chat, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()
                path = "/v1/chat/completions"
            except (ValueError, RecursionError, OverflowError):
                self._error(handler, 400, "无法将此消息或工具转换为 OpenAI Chat Completions 请求。", messages=True)
                return
        elif forwarded_model != requested_model:
            request_json["model"] = forwarded_model
            body = json.dumps(request_json, ensure_ascii=False).encode()
        if model_match:
            requested_model = model_match.group(2)
            # agy CLI can send its own model alias. Keep declared API model IDs intact.
            if requested_model not in provider.get("extra_models", []):
                forwarded_model = provider.get("model") or requested_model
            else:
                forwarded_model = requested_model
            if not re.fullmatch(r"[A-Za-z0-9_.-]+", forwarded_model):
                self._error(handler, 400, "服务商模型 ID 无效。")
                return
            path = f"/{model_match.group(1)}/models/{forwarded_model}:{model_match.group(3)}"
        event = dict(timestamp=utc_now(), source="proxy", provider_id=provider_id,
                     provider_name=provider.get("name"), protocol=protocol, request_id=uuid.uuid4().hex,
                     role="subagent" if handler.headers.get("x-openai-subagent") else "agent",
                     request_model=_safe_string(requested_model), forwarded_model=_safe_string(forwarded_model),
                     configured_model=provider.get("model"), prices=provider.get("prices"), status="incomplete")
        is_anyrouter = urllib.parse.urlsplit(provider["base_url"]).hostname == "anyrouter.top"
        if is_anyrouter:
            event["pricing_origin"] = "anyrouter.top"
            if model_match and _normalize_anyrouter_tool_limits(request_json.get("tools")):
                body = json.dumps(request_json, separators=(",", ":")).encode()
        if protocol == "gemini" and request_json.get("tools"):
            event["tool_pricing"] = gemini_tool_pricing(request_json["tools"])
        thinking = _dict(_dict(request_json.get("generationConfig")).get("thinkingConfig"))
        event["requested_effort"] = _safe_string(_dict(request_json.get("reasoning")).get("effort") or request_json.get("reasoning_effort")
                                                  or _dict(request_json.get("output_config")).get("effort") or thinking.get("thinkingLevel"))
        event["thinking_budget"] = thinking.get("thinkingBudget")
        event["effort_source"] = "request_json"
        event["model_source"] = "request_json"
        if protocol == "openai":
            event["session_id"] = _codex_session_id(handler.headers, request_json)
        inference = method == "POST" and not path.endswith((":countTokens", "/count_tokens"))
        try:
            base = provider["base_url"].rstrip("/")
            validate_upstream(base, self.allow_local_upstream)
            if protocol in ("openai", "responses"):
                target = base + (path[3:] if base.endswith("/v1") else path)
            else:
                base = re.sub(r"/v1(?:beta)?$", "", base)
                target = base + path
            if query.get("alt"):
                target += "?alt=sse"
            elif protocol == "anthropic" and query:
                target += "?" + urllib.parse.urlencode(query, doseq=True)
        except (ValueError, KeyError):
            self._error(handler, 400, "上游地址无效或网络解析不安全，请检查服务商设置。")
            return
        headers = {"Content-Type": "application/json", "Accept": "text/event-stream, application/json", "Accept-Encoding": "identity", "User-Agent": "AgentSwitch/0.1"}
        if protocol == "gemini":
            headers["x-goog-api-key"] = secret["api_key"]
        elif protocol == "anthropic":
            if provider.get("auth_type") == "auth_token":
                headers["Authorization"] = "Bearer " + secret["api_key"]
            else:
                headers["x-api-key"] = secret["api_key"]
            headers["anthropic-version"] = handler.headers.get("anthropic-version", "2023-06-01")[:32]
            if handler.headers.get("anthropic-beta"):
                headers["anthropic-beta"] = handler.headers["anthropic-beta"][:2048]
        else:
            headers["Authorization"] = "Bearer " + secret["api_key"]
        # No incoming cookies, identity headers, Google OAuth or arbitrary headers cross this boundary.
        if not claude_chat and protocol in ("openai", "responses") and handler.headers.get("OpenAI-Beta"):
            headers["OpenAI-Beta"] = handler.headers["OpenAI-Beta"][:300]
        request = urllib.request.Request(target, data=body, headers=headers, method=method)
        response_started = False
        observed = None
        gemini_sse = protocol == "gemini" and path.endswith(":streamGenerateContent") and query.get("alt") == ["sse"]
        waiting = _GeminiHeaderWait(handler, event["request_id"]) if gemini_sse else None

        def reject(code, message):
            if waiting:
                waiting.finish()
                if waiting.disconnected:
                    return
                data = _gemini_error_body(code, message)
                if waiting.sent:
                    data = b"data: " + data + b"\n\n"
                else:
                    _relay_headers(handler, code, "application/json; charset=utf-8", event["request_id"])
                handler.wfile.write(data)
                handler.wfile.flush()
                return
            self._error(handler, code, message, messages=claude_chat)

        try:
            try:
                response = self.opener.open(request, timeout=300)
            except urllib.error.HTTPError as exc:
                response = exc
            with response:
                code = response.status
                event["http_status"] = code
                if 300 <= code < 400:
                    event["status"], event["error_code"] = "error", "upstream_redirect_blocked"
                    reject(502, "已阻止上游重定向，密钥未转发到其他地址。")
                    return
                content_type = response.headers.get("Content-Type", "application/json")
                if response.headers.get("Content-Encoding", "identity").lower() not in ("", "identity"):
                    event["status"], event["error_code"] = "error", "upstream_encoding_unsupported"
                    reject(502, "上游未遵守 identity 编码请求，无法安全透传。")
                    return
                media_type = content_type.partition(";")[0].strip().lower()
                streaming = media_type == "text/event-stream"
                validated_gemini = gemini_sse and 200 <= code < 300
                chunks = iter(lambda: response.read1(64 * 1024), b"")
                if validated_gemini and not streaming:
                    try:
                        if media_type != "application/json" and not media_type.endswith("+json"):
                            raise ValueError()
                        chunks = gemini_json_events(response)
                    except (ValueError, RecursionError):
                        event.update(status="error", error_code="upstream_non_gemini_response")
                        reject(502, "上游没有返回 Gemini 模型响应。请核对服务商的 API 地址、协议和令牌分组。")
                        return
                    streaming, content_type = True, "text/event-stream; charset=utf-8"
                observed = StreamMetadata(protocol, streaming)
                observed.observe_model_header(response.headers)
                if claude_chat:
                    if code >= 400:
                        event.update(status="error", error_code="upstream_http_error")
                        reject(code, f"OpenAI 服务商返回 HTTP {code}。请检查地址、模型、密钥和可用额度。")
                        return
                    try:
                        content_type, chunks = _claude_chat_response(
                            response, media_type, chunks, observed, request_json, query)
                    except (ValueError, RecursionError, OverflowError):
                        event.update(status="error", error_code="invalid_chat_response")
                        reject(502, "服务商没有返回有效的 OpenAI Chat Completions 响应。请检查协议和模型。")
                        return
                if validated_gemini:
                    tools = request_json.get("tools")
                    has_functions = isinstance(tools, list) and any(
                        isinstance(_dict(tool).get("functionDeclarations"), list) and tool["functionDeclarations"]
                        for tool in tools)
                    candidates = _dict(request_json.get("generationConfig")).get("candidateCount", 1)
                    if is_anyrouter and has_functions and candidates == 1:
                        from .gemini_recovery import recover_gemini_stream

                        def generate():
                            if waiting.disconnected:
                                raise ConnectionAbortedError("Desktop disconnected")
                            url = base + path.removesuffix(":streamGenerateContent") + ":generateContent"
                            retry = urllib.request.Request(url, data=body, method="POST",
                                                           headers={**headers, "Accept": "application/json"})
                            return self.opener.open(retry, timeout=300)

                        chunks = recover_gemini_stream(chunks, observed, generate)
                    else:
                        chunks = gemini_stream_chunks(chunks, observed)
                    first = next(chunks)
                    if observed.gemini_stream_error:
                        event.update(observed.values, status="error" if observed.failed else "incomplete")
                        reject(observed.values.get("http_status", 502), observed.gemini_stream_error)
                        return
                    chunks = itertools.chain((first,), chunks)
                if waiting:
                    waiting.finish()
                    if waiting.disconnected:
                        event.update(status="incomplete", error_code="client_disconnected")
                        return
                    if waiting.sent and code >= 400:
                        event.update(status="error", error_code="upstream_http_error")
                        reject(code, f"上游服务商返回 HTTP {code}。")
                        return
                if not waiting or not waiting.sent:
                    _relay_headers(handler, code, content_type, event["request_id"], observed.values.get("response_model"))
                response_started = True
                for data in chunks:
                    if not validated_gemini and not claude_chat:
                        observed.feed(data)
                    try:
                        handler.wfile.write(data)
                        handler.wfile.flush()
                    except OSError:
                        event.update(observed.values)
                        event.update(status="incomplete", error_code="client_disconnected" if validated_gemini else "transport_interrupted")
                        return
                if not validated_gemini and not claude_chat:
                    observed.finish()
                event.update(observed.values)
                if code >= 400 or observed.failed:
                    event["status"] = "error"
                    event.setdefault("error_code", "upstream_http_error")
                elif observed.incomplete or (inference and not observed.terminal):
                    event["status"] = "incomplete"
                    event.setdefault("error_code", "upstream_incomplete")
                else:
                    event["status"] = "success"
                if event.get("response_effort"):
                    event["effort_source"] = "request_json_and_upstream_metadata"
        except (urllib.error.URLError, TimeoutError, OSError, ValueError, ConnectionError, http.client.HTTPException):
            if observed:
                event.update(observed.values)
            event["status"] = "incomplete" if response_started else "error"
            event["error_code"] = "transport_interrupted" if response_started else "upstream_connection_failed"
            if not response_started:
                try:
                    reject(502, "连接上游失败，请检查服务商和网络设置。")
                except OSError:
                    pass
        finally:
            if waiting:
                waiting.finish()
            event["latency_ms"] = round((time.monotonic() - started) * 1000)
            if inference:
                self.telemetry.record(event)
