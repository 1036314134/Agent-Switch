"""Translate Claude Code Messages payloads to and from OpenAI Chat Completions."""

from __future__ import annotations

import json
import re
import uuid
from itertools import groupby

from .telemetry import count


def _object(value):
    if not isinstance(value, dict):
        raise ValueError()
    return value


def _string(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError()
    return value


def _blocks(value):
    if isinstance(value, str):
        return [{"type": "text", "text": value}]
    if not isinstance(value, list) or not all(isinstance(block, dict) for block in value):
        raise ValueError()
    return value


def _text(block):
    if block.get("type") != "text" or not isinstance(block.get("text"), str):
        raise ValueError()
    return block["text"]


def _image(block):
    source = _object(block.get("source"))
    if source.get("type") == "url":
        url = _string(source.get("url"))
        if not url.startswith(("https://", "http://")):
            raise ValueError()
    elif source.get("type") == "base64" and source.get("media_type") in (
            "image/jpeg", "image/png", "image/gif", "image/webp"):
        url = f"data:{source['media_type']};base64,{_string(source.get('data'))}"
    else:
        raise ValueError()
    return {"type": "image_url", "image_url": {"url": url}}


def _user_messages(blocks):
    # Chat expects a contiguous run of tool replies. Images from tools (e.g.
    # Read) belong in the following user message, as tool replies are text-only.
    parts = []
    for block in blocks:
        kind = block.get("type")
        if kind == "tool_result":
            texts = []
            for part in _blocks(block.get("content", "")):
                if part.get("type") == "image":
                    parts.append(_image(part))
                elif part.get("type") == "tool_reference":
                    texts.append(_string(part.get("tool_name")))
                else:
                    texts.append(_text(part))
            content = "\n".join(texts)
            if block.get("is_error"):
                content = "Error: " + content
            yield {"role": "tool", "tool_call_id": _string(block.get("tool_use_id")), "content": content}
        elif kind == "image":
            parts.append(_image(block))
        else:
            parts.append({"type": "text", "text": _text(block)})
    if parts:
        if all(part["type"] == "text" for part in parts):
            parts = "\n".join(part["text"] for part in parts)
        yield {"role": "user", "content": parts}


def _assistant_message(blocks):
    texts, calls = [], []
    for block in blocks:
        kind = block.get("type")
        if kind in ("thinking", "redacted_thinking"):
            continue
        if kind == "tool_use":
            arguments = json.dumps(_object(block.get("input")), ensure_ascii=False, allow_nan=False, separators=(",", ":"))
            calls.append({"id": _string(block.get("id")), "type": "function",
                          "function": {"name": _string(block.get("name")), "arguments": arguments}})
        else:
            texts.append(_text(block))
    result = {"role": "assistant", "content": "\n".join(texts) if texts else None}
    if calls:
        result["tool_calls"] = calls
    return result


def _add_tools(request, result):
    tools = request.get("tools", [])
    if not isinstance(tools, list):
        raise ValueError()
    if not tools:
        return
    result["tools"] = []
    for tool in tools:
        function = {"name": _string(_object(tool).get("name")), "parameters": _object(tool.get("input_schema"))}
        if isinstance(tool.get("description"), str):
            function["description"] = tool["description"]
        result["tools"].append({"type": "function", "function": function})
    if request.get("tool_choice") is not None:
        choice = _object(request["tool_choice"])
        kind = choice.get("type")
        if kind == "tool":
            result["tool_choice"] = {"type": "function", "function": {"name": _string(choice.get("name"))}}
        elif kind in ("auto", "any", "none"):
            result["tool_choice"] = "required" if kind == "any" else kind
        else:
            raise ValueError()
        if choice.get("disable_parallel_tool_use"):
            result["parallel_tool_calls"] = False


def to_openai(request: dict) -> dict:
    """Copy only Chat fields, omitting Anthropic metadata and cache directives."""
    model = _string(_object(request).get("model"))
    messages = []
    if request.get("system"):
        system = "\n".join(_text(part) for part in _blocks(request["system"]))
        messages.append({"role": "system", "content": system})
    if not isinstance(request.get("messages"), list) or not request["messages"]:
        raise ValueError()
    # Messages merges adjacent turns of the same role. In particular, separate
    # parallel tool calls must become one assistant message before their replies.
    turns = groupby(request["messages"], key=lambda message: _object(message).get("role"))
    for role, turn in turns:
        blocks = [block for message in turn for block in _blocks(message.get("content"))]
        if not blocks:
            raise ValueError()
        if role == "user":
            messages.extend(_user_messages(blocks))
        elif role == "assistant":
            assistant = _assistant_message(blocks)
            if assistant["content"] is not None or "tool_calls" in assistant:
                messages.append(assistant)
        else:
            raise ValueError()
    stream = request.get("stream", False)
    if not isinstance(stream, bool) or not messages or messages[-1]["role"] == "system":
        raise ValueError()
    result = {"model": model, "messages": messages, "stream": stream}
    if stream:
        result["stream_options"] = {"include_usage": True}
    # Newer OpenAI reasoning models reject max_tokens and sampling controls.
    # Other compatible gateways still commonly expect max_tokens.
    reasoning = re.match(r"(?:o[1-9]|gpt-[5-9])\b", model.rsplit("/", 1)[-1].lower())
    if "max_tokens" in request:
        limit = request["max_tokens"]
        if type(limit) is not int or limit <= 0:
            raise ValueError()
        result["max_completion_tokens" if reasoning else "max_tokens"] = limit
    if not reasoning:
        for key in ("temperature", "top_p"):
            if key in request:
                value = request[key]
                if type(value) not in (int, float) or not 0 <= value <= 1:
                    raise ValueError()
                result[key] = value
    if request.get("stop_sequences"):
        stops = request["stop_sequences"]
        if not isinstance(stops, list) or not all(isinstance(stop, str) for stop in stops):
            raise ValueError()
        result["stop"] = stops
    _add_tools(request, result)
    return result


def usage_to_anthropic(usage: dict) -> dict:
    """Chat counts cached tokens in prompt_tokens. Messages reports them separately."""
    usage = usage if isinstance(usage, dict) else {}
    details = usage.get("prompt_tokens_details")
    details = details if isinstance(details, dict) else {}
    total = count(usage.get("prompt_tokens")) or 0
    cached = min(total, count(details.get("cached_tokens")) or count(usage.get("prompt_cache_hit_tokens"))
                 or count(usage.get("cache_read_input_tokens")) or 0)
    written = min(total - cached, count(details.get("cache_write_tokens"))
                  or count(usage.get("cache_write_input_tokens")) or 0)
    return {"input_tokens": total - cached - written, "output_tokens": count(usage.get("completion_tokens")) or 0,
            "cache_read_input_tokens": cached, "cache_creation_input_tokens": written}


def stop_reason(reason, *, has_calls, has_text) -> str:
    if reason == "length":
        return "max_tokens"
    if reason == "content_filter":
        return "refusal"
    if has_calls and reason in ("tool_calls", "function_call", "stop"):
        return "tool_use"
    if not has_calls and has_text and reason in ("stop", None):
        return "end_turn"
    raise ValueError()


def tool_block(call: dict) -> dict:
    """Validate a complete function call before allowing Claude Code to execute it."""
    if _object(call).get("type", "function") != "function":
        raise ValueError()
    function = _object(call.get("function"))
    args = function.get("arguments")
    try:
        if isinstance(args, str):
            args = json.loads(args)
        # Python's decoder accepts NaN and Infinity, which are invalid JSON.
        json.dumps(_object(args), allow_nan=False)
    except (ValueError, TypeError, RecursionError):
        raise ValueError() from None
    return {"type": "tool_use", "id": _string(call.get("id")),
            "name": _string(function.get("name")), "input": args}


def chat_payload(response: dict) -> dict:
    """Some compatible gateways wrap both messages and stream events in data."""
    if "choices" not in _object(response) and isinstance(response.get("data"), dict):
        inner = response["data"]
        if inner.get("error"):
            raise ValueError()
        response = {**inner, **{k: v for k, v in response.items() if k != "data" and v is not None}}
    if response.get("error"):
        raise ValueError()
    return response


def to_anthropic(response: dict, model: str) -> dict:
    """Return one Claude message using the client-facing model ID."""
    response = chat_payload(response)
    choices = response.get("choices")
    if not isinstance(choices, list) or not choices:
        raise ValueError()
    choice = _object(choices[0])
    message = _object(choice.get("message"))
    content = []
    text = message.get("content") or message.get("refusal")
    if text:
        content.extend({"type": "text", "text": _text(part)} for part in _blocks(text))
    calls = message.get("tool_calls") or []
    if not calls and message.get("function_call"):
        calls = [{"id": "call_" + uuid.uuid4().hex, "function": message["function_call"]}]
    if not isinstance(calls, list):
        raise ValueError()
    reason = stop_reason(choice.get("finish_reason"), has_calls=bool(calls), has_text=bool(content))
    # A length limit or content filter can leave incomplete tool arguments.
    if reason == "tool_use":
        content.extend(tool_block(call) for call in calls)
    return {"id": _string(response.get("id") or "msg_" + uuid.uuid4().hex),
            "type": "message", "role": "assistant", "model": model, "content": content,
            "stop_reason": reason, "stop_sequence": None, "usage": usage_to_anthropic(response.get("usage"))}
