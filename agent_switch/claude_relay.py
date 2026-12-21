"""Adapt Chat Completions to the Messages endpoints used by Claude Code."""

from __future__ import annotations

import http.client
import json
import uuid
from datetime import datetime, timezone

from .aggregation import MODEL_ID
from .claude_openai import chat_payload, stop_reason, tool_block, usage_to_anthropic
from .client_config import CLAUDE_FAMILIES


def upstream_model(provider, requested):
    if not isinstance(requested, str) or not MODEL_ID.fullmatch(requested):
        raise ValueError()
    aliases = provider.get("model_aliases", {})
    if requested in (provider["model"], *aliases.values(), *provider.get("extra_models", [])):
        return requested
    # Claude can still use a built-in family name for background requests.
    if requested in CLAUDE_FAMILIES or requested.startswith("claude-"):
        for family, model in aliases.items():
            if family in requested.split("-"):
                return model
        return provider["model"]
    return requested


def estimate_tokens(chat):
    # Chat Completions has no token-count endpoint. Never start a billable generation here.
    total = 0
    for message in chat["messages"]:
        content = message.get("content")
        if isinstance(content, list):
            total += 1000 * sum(part["type"] == "image_url" for part in content)
            message = {**message, "content": [part for part in content if part["type"] == "text"]}
        total += (len(json.dumps(message, ensure_ascii=False).encode()) + 2) // 3
    if chat.get("tools"):
        total += (len(json.dumps(chat["tools"], ensure_ascii=False).encode()) + 2) // 3
    return max(1, total)


def model_list(response, limit):
    if not isinstance(response.get("data"), list):
        raise ValueError()
    models = []
    for item in response["data"]:
        if not isinstance(item, dict) or not isinstance(item.get("id"), str) or not MODEL_ID.fullmatch(item["id"]):
            continue
        model = {"id": item["id"], "type": "model", "display_name": item["id"]}
        if type(item.get("created")) is int and 0 <= item["created"] < 253402300800:
            model["created_at"] = datetime.fromtimestamp(item["created"], timezone.utc).isoformat()
        models.append(model)
        if len(models) > limit:
            break
    data = models[:limit]
    return {"data": data, "first_id": data[0]["id"] if data else None,
            "last_id": data[-1]["id"] if data else None, "has_more": len(models) > limit}


def error_body(code, message):
    kind = {400: "invalid_request_error", 401: "authentication_error", 403: "permission_error",
            404: "not_found_error", 429: "rate_limit_error", 529: "overloaded_error"}.get(code, "api_error")
    return {"type": "error", "error": {"type": kind, "message": message}}


def _event(kind, **fields):
    payload = json.dumps({"type": kind, **fields}, separators=(",", ":"))
    return f"event: {kind}\ndata: {payload}\n\n".encode("ascii")


def chat_events(frames):
    for frame, inspectable, _ in frames:
        if not inspectable:
            raise ValueError()
        data = b"\n".join(line[5:].lstrip() for line in frame.splitlines() if line.startswith(b"data:"))
        if not data:
            continue
        if data.strip() == b"[DONE]":
            break
        yield json.loads(data)


def _add_calls(calls, delta, remaining):
    parts = delta.get("tool_calls") or []
    if not parts and delta.get("function_call"):
        parts = [{"index": 0, "function": delta["function_call"]}]
        if not calls:
            parts[0]["id"] = "call_" + uuid.uuid4().hex
    if not isinstance(parts, list):
        raise ValueError()
    for position, part in enumerate(parts):
        if not isinstance(part, dict) or part.get("type") not in (None, "function"):
            raise ValueError()
        index = part.get("index", position)
        if type(index) is not int or not 0 <= index < 128:
            raise ValueError()
        call = calls.setdefault(index, {"id": "", "function": {"name": "", "arguments": []}})
        function = part.get("function") or {}
        if not isinstance(function, dict):
            raise ValueError()
        for key, source in (("id", part), ("name", function), ("arguments", function)):
            fragment = source.get(key)
            if fragment in (None, ""):
                continue
            if not isinstance(fragment, str):
                raise ValueError()
            remaining -= len(fragment)
            if remaining < 0:
                raise ValueError()
            if key == "arguments":
                call["function"][key].append(fragment)
            else:
                target = call if key == "id" else call["function"]
                if target[key] and target[key] != fragment:
                    raise ValueError()
                target[key] = fragment
    return remaining


def _messages(events, observed, model):
    started = text_open = False
    calls, usage, reason = {}, {}, None
    remaining = 8 * 1024 * 1024
    for chunk in events:
        if not isinstance(chunk, dict):
            raise ValueError()
        observed.observe(chunk)
        if observed.failed:
            raise ValueError()
        chunk = chat_payload(chunk)
        if isinstance(chunk.get("usage"), dict):
            usage.update(chunk["usage"])
        choices = chunk.get("choices")
        if choices == [] or (choices is None and chunk.get("usage")):
            continue
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict) or reason:
            raise ValueError()
        choice = choices[0]
        delta = choice.get("delta", choice.get("message", {}))
        if not isinstance(delta, dict):
            raise ValueError()
        if not started:
            mid = chunk.get("id") or "msg_" + uuid.uuid4().hex
            if not isinstance(mid, str):
                raise ValueError()
            yield _event("message_start", message={"type": "message", "id": mid, "role": "assistant",
                         "model": model, "content": [], "stop_reason": None, "stop_sequence": None,
                         "usage": usage_to_anthropic(usage)})
            started = True
        text = delta.get("content") or delta.get("refusal")
        if text:
            if not isinstance(text, str):
                raise ValueError()
            if not text_open:
                yield _event("content_block_start", index=0, content_block={"type": "text", "text": ""})
                text_open = True
            yield _event("content_block_delta", index=0, delta={"type": "text_delta", "text": text})
        remaining = _add_calls(calls, delta, remaining)
        reason = choice.get("finish_reason")

    if not started or not reason:
        observed.incomplete = True
        raise ValueError()
    stop = stop_reason(reason, has_calls=bool(calls), has_text=text_open)
    if text_open:
        yield _event("content_block_stop", index=0)
    # Parallel calls can interleave. Validate all arguments before exposing any executable block.
    if stop == "tool_use":
        blocks = []
        for _, call in sorted(calls.items()):
            call["function"]["arguments"] = "".join(call["function"]["arguments"])
            blocks.append(tool_block(call))
        for index, block in enumerate(blocks, start=int(text_open)):
            arguments = json.dumps(block["input"], separators=(",", ":"))
            yield _event("content_block_start", index=index, content_block={**block, "input": {}})
            yield _event("content_block_delta", index=index,
                         delta={"type": "input_json_delta", "partial_json": arguments})
            yield _event("content_block_stop", index=index)
    yield _event("message_delta", delta={"stop_reason": stop, "stop_sequence": None},
                 usage=usage_to_anthropic(usage))
    yield _event("message_stop")


def stream_messages(events, observed, model):
    try:
        yield from _messages(events, observed, model)
    except (OSError, http.client.HTTPException):
        observed.incomplete = True
        observed.values["error_code"] = "transport_interrupted"
    except (ValueError, RecursionError, OverflowError):
        observed.failed = not observed.incomplete
        observed.values.setdefault("error_code", "upstream_incomplete" if observed.incomplete else "invalid_chat_response")
    else:
        return
    yield _event("error", error=error_body(502, "OpenAI 服务商返回的流式响应无效或已中断。")["error"])
