"""Bounded, single-route probes. No client login, tools, model fallback or prompt logging."""
from __future__ import annotations

import hashlib
import http.client
import json
import re
import threading
import time
import urllib.error
import urllib.request

from . import __version__
from .aggregation import MODEL_ID, REASONING_LEVELS, model_list
from .claude_openai import to_openai
from .claude_relay import chat_events
from .model_cli_probe import run_cli_probe
from .proxy import StreamMetadata, _sse_frames, validate_upstream
from .subagents import (
    CLI_MODES_BY_PROTOCOL, COOLDOWN_HTTP_CODES, MAX_PROMPT_TEXT, _check_node_domain_compliance,
    _normalize_domain_policy, extract_node_domain,
)


_MAX_RESPONSE = 2 * 1024 * 1024
_TIMEOUT = 90
_EFFORTS = {
    "responses": (*REASONING_LEVELS, "max"),
    "chat": (*REASONING_LEVELS, "max"),
    "anthropic": ("low", "medium", "high", "xhigh", "max"),
    "gemini": ("minimal", "low", "medium", "high"),
}


class ProbeError(ValueError):
    """Only fixed, locally composed messages can cross the UI boundary."""

    def __init__(self, message, *, stage="local", http_status=None, reason=None):
        super().__init__(message)
        self.failure = {"stage": stage}
        if http_status is not None:
            self.failure["http_status"] = http_status
        if reason:
            self.failure["reason"] = reason


def _http_error(code):
    if 300 <= code < 400:
        detail = "已阻止上游重定向。"
    elif code == 401:
        detail = "请检查服务商密钥是否有效。"
    elif code == 403:
        detail = "服务商拒绝访问，请核对模型权限和站点规则。"
    elif code == 404:
        detail = "请核对接口地址、协议和模型名称。"
    elif code == 429:
        detail = "请检查调用频率和剩余额度，稍后再试。"
    elif 500 <= code < 600:
        detail = "服务商或其上游处理请求失败。"
    else:
        detail = "请检查线路、模型与推理参数。"
    return ProbeError(f"上游返回 HTTP {code}。{detail}", stage="http", http_status=code)


def _finish_error(reason):
    # Never persist arbitrary text from the provider, even in a field named finishReason.
    if reason in ("MAX_TOKENS", "length", "max_tokens", "max_output_tokens", "model_context_window_exceeded"):
        detail = "已达到输出或上下文上限，回答被截断"
    elif reason in ("SAFETY", "RECITATION", "PROHIBITED_CONTENT", "BLOCKLIST", "SPII", "content_filter"):
        detail = "上游报告内容限制，未完成回答"
    elif reason in ("MALFORMED_FUNCTION_CALL", "UNEXPECTED_TOOL_CALL", "tool_calls", "tool_use"):
        detail = "上游尝试调用工具，检测只接受文本回答"
    elif reason == "CONTINUATION":
        detail = "上游要求续写，检测未追加请求"
    elif reason in ("OTHER", "FINISH_REASON_UNSPECIFIED"):
        detail = "上游未给出明确的结束原因"
    else:
        return ProbeError("上游未正常完成回答，未报告可识别的结束原因。")
    return ProbeError(f"{detail}（{reason}）。", reason=reason)


def _request(route, key, model, effort, prompt, limit, *, cli_payload=None, cli_headers=None):
    base, protocol = route["base_url"], route["protocol"]
    headers = {"Content-Type": "application/json", "Accept-Encoding": "identity",
               "Accept": "application/json, text/event-stream", "User-Agent": "AgentSwitch/" + __version__}
    message = {"role": "user", "content": prompt}
    if protocol == "gemini":
        if not re.fullmatch(r"[A-Za-z0-9_.-]+", model):
            raise ProbeError("Gemini 模型名称无效。")
        url = re.sub(r"/v1(?:beta)?$", "", base) + f"/v1beta/models/{model}:generateContent"
        headers["x-goog-api-key"] = key
        config = {"maxOutputTokens": limit}
        if effort:
            config["thinkingConfig"] = {"thinkingLevel": effort.upper()}
        body = {"contents": [{"role": "user", "parts": [{"text": prompt}]}], "generationConfig": config}
    elif protocol == "anthropic":
        url = re.sub(r"/v1(?:beta)?$", "", base) + "/v1/messages"
        headers["anthropic-version"] = "2023-06-01"
        if route["auth_type"] == "auth_token":
            headers["Authorization"] = "Bearer " + key
        else:
            headers["x-api-key"] = key
        body = {"model": model, "messages": [message], "max_tokens": limit}
        if effort:
            body["output_config"] = {"effort": effort}
    else:
        base = base if base.endswith("/v1") else base + "/v1"
        headers["Authorization"] = "Bearer " + key
        if protocol == "responses":
            url = base + "/responses"
            body = {"model": model, "input": [message], "store": False, "stream": True,
                    "max_output_tokens": limit}
            if effort:
                body["reasoning"] = {"effort": effort}
        else:
            url = base + "/chat/completions"
            body = to_openai({"model": model, "messages": [message], "max_tokens": limit})
            if effort:
                body["reasoning_effort"] = effort
    if cli_payload is not None:
        body = cli_payload
        headers.update({k: v for k, v in cli_headers.items() if k in ("originator", "User-Agent")})
    return urllib.request.Request(url, data=json.dumps(body, ensure_ascii=False).encode(), headers=headers)


def _chunks(response, deadline):
    remaining = _MAX_RESPONSE
    while True:
        if time.monotonic() >= deadline:
            raise TimeoutError()
        chunk = response.read1(min(remaining + 1, 65536))
        if not chunk:
            return
        remaining -= len(chunk)
        if remaining < 0:
            raise ProbeError("探测响应过大，已停止读取。")
        yield chunk


def _answer(item, protocol):
    if protocol == "responses":
        if item.get("type") == "response.output_text.delta":
            return item["delta"]
        result = item.get("response", item)
        return result.get("output_text") or "".join(
            part["text"] for block in result.get("output", []) if block.get("type", "message") == "message"
            for part in block.get("content", []) if part.get("type") == "output_text")
    if protocol == "chat":
        choices = item.get("choices") or []
        if not choices:
            return ""
        choice = choices[0]
        if choice.get("finish_reason") not in (None, "stop"):
            raise _finish_error(choice["finish_reason"])
        return (choice.get("message") or choice.get("delta") or {}).get("content") or ""
    if protocol == "anthropic":
        delta = item.get("delta") or {}
        reason = item.get("stop_reason") or delta.get("stop_reason")
        if reason not in (None, "end_turn", "stop_sequence"):
            raise _finish_error(reason)
        if delta.get("type") == "text_delta":
            return delta["text"]
        return "".join(p["text"] for p in item.get("content", []) if p.get("type") == "text")
    candidates = item.get("candidates") or []
    if not candidates:
        return ""
    return "".join(p.get("text", "") for p in candidates[0]["content"]["parts"] if not p.get("thought"))


def _parse(response, protocol, deadline, key):
    streaming = response.headers.get("Content-Type", "").lower().startswith("text/event-stream")
    observed = StreamMetadata("openai" if protocol in ("chat", "responses") else protocol, streaming)
    observed.observe_model_header(response.headers)
    chunks = _chunks(response, deadline)
    events = chat_events(_sse_frames(chunks)) if streaming else [json.loads(b"".join(chunks))]
    pieces = []
    gemini_thoughts = False
    for event in events:
        observed.observe(event)
        if protocol == "gemini":
            if observed.values.get("error_code") == "upstream_prompt_blocked":
                raise ProbeError("上游报告输入或输出受到内容限制。", reason="content_filter")
            candidates = event.get("candidates") or []
            if candidates and candidates[0].get("finishReason") not in (None, "STOP"):
                raise _finish_error(candidates[0]["finishReason"])
            if "thoughtsTokenCount" in (event.get("usageMetadata") or {}):
                gemini_thoughts = True
            effort = (event.get("generationConfig") or {}).get("thinkingConfig", {}).get("thinkingLevel")
            if isinstance(effort, str):
                observed.values["response_effort"] = effort.lower()
        elif protocol == "anthropic":
            effort = (event.get("message") or event).get("output_config", {}).get("effort")
            if isinstance(effort, str):
                observed.values["response_effort"] = effort
        if observed.failed or observed.incomplete:
            if protocol == "responses" and observed.incomplete:
                reason = (event.get("response", event).get("incomplete_details") or {}).get("reason")
                if reason:
                    raise _finish_error(reason)
            raise ProbeError("上游报告失败或回答不完整，请检查输出上限和模型设置。")
        part = _answer(event, protocol)
        if part:
            # Responses may send both deltas and the entire answer at completion.
            if protocol == "responses" and event.get("type") != "response.output_text.delta":
                pieces.clear()
            pieces.append(part)
        if streaming and protocol != "chat" and observed.terminal:
            break
    if streaming and not observed.terminal:
        raise ProbeError("上游流式响应中断，未收到完成事件。")
    text = "".join(pieces).strip()
    if not text:
        raise ProbeError("上游没有返回可评分的文本。")
    values = observed.values
    if protocol == "gemini" and not gemini_thoughts:
        values.pop("reasoning_tokens", None)
    model, effort = values.get("response_model", ""), values.get("response_effort", "")
    if any(key in field for field in (text, model, effort)):
        raise ProbeError("上游响应包含敏感内容，已丢弃。")
    return {"text": text, "model": model if MODEL_ID.fullmatch(model) else "",
            "effort": effort if re.fullmatch(r"[A-Za-z0-9_-]{1,40}", effort) else "",
            **{k: values.get(k) for k in ("reasoning_tokens", "input_tokens", "output_tokens")}}


class ProbeClient:
    def __init__(self, store, subagents):
        self.store = store
        self.pool = subagents
        self._catalogs = {}

    def _routes(self):
        state = self.store.read()
        nodes = {n["node_id"]: n for n in self.pool.list_pool(include_hidden=True) if n["source_kind"] == "provider"}
        policies = self.pool._domain_policy_map(state)
        for provider in state["providers"]:
            pid = "provider:" + provider["id"]
            domain = extract_node_domain(provider["base_url"])
            constraints = nodes.get(pid) or {
                "node_id": pid, "domain": domain, "domain_policy": _normalize_domain_policy(domain, policies.get(domain))}
            yield self._route(provider, constraints, pid)

    def _route(self, source, constraints, target_id):
        protocol = source["protocol"]
        if protocol == "openai":
            protocol = "responses" if source["client"] == "codex" else "chat"
        models = model_list(source["model"], source.get("extra_models", []))
        for alias in source.get("model_aliases", {}).values():
            if alias and alias not in models:
                models.append(alias)
        effort = source.get("effort", "")
        levels = list(_EFFORTS.get(protocol, ()))
        if effort and effort not in levels:
            levels.append(effort)
        disabled = ""
        if protocol not in _EFFORTS:
            disabled = "该协议暂不支持探测"
        elif not source.get("has_key"):
            disabled = "服务商未配置 API 密钥"
        elif constraints.get("reserve_blocked"):
            disabled = "余额已达保底保留线"
        elif constraints.get("cooldown_remaining"):
            disabled = "节点冷却中"
        elif _check_node_domain_compliance(constraints, task_category="general", title="模型检测"):
            disabled = "域名策略不允许模型检测"
        # OpenAI pool clients use Responses via Codex even when the native API speaks Chat.
        platforms = []
        if protocol == "responses" or (protocol == "chat" and source["client"] == "antigravity"):
            platforms.extend(dict(id=mode, protocol="responses", efforts=list(REASONING_LEVELS))
                             for mode in CLI_MODES_BY_PROTOCOL["openai"])
        elif protocol == "gemini":
            platforms.append(dict(id="gemini_cli", protocol="gemini", efforts=list(_EFFORTS["gemini"])))
        platforms.append(dict(id="api", protocol=protocol, efforts=levels))
        default = next((p for p in platforms if p["id"] == constraints.get("api_mode")), platforms[0])
        target = dict(id=target_id, kind="provider", name=source["name"], model=source["model"],
                      client=source["client"], models=models, effort=effort, disabled=disabled,
                      platform=default["id"], platforms=platforms,
                      protocol=default["protocol"], efforts=default["efforts"])
        route = {"target": target, "constraints": constraints, "base_url": source["base_url"].rstrip("/"),
                 "auth_type": source.get("auth_type", ""), "protocol": protocol}
        target["identity"] = self._identity(route)
        cached = self._catalogs.get(target_id)
        if cached and cached[0] == target["identity"]:
            target["configured_models"] = models
            target["models"] = list(dict.fromkeys([*models, *cached[1]]))
        return route

    def targets(self):
        with self.store.lock:
            return [route["target"] for route in self._routes()]

    def _resolve(self, target_id):
        for route in self._routes():
            if route["target"]["id"] == target_id:
                return route
        raise ProbeError("检测线路不存在或已停用，请刷新列表。")

    def _identity(self, route):
        # A saved credential replacement also invalidates a pending series. Avoid
        # reading or deriving a public identifier from the credential itself.
        target_id = route["target"]["id"]
        try:
            revision = self.store._secret_path(target_id).stat().st_mtime_ns
        except OSError:
            revision = None
        fields = (target_id, route["base_url"], route["protocol"], route["auth_type"], revision)
        return hashlib.sha256(json.dumps(fields).encode()).hexdigest()

    def identity(self, target_id):
        with self.store.lock:
            return self._resolve(target_id)["target"]["identity"]

    def checked_target(self, target_id, identity):
        with self.store.lock:
            route = self._resolve(target_id)
            target = route["target"]
            if target["identity"] != identity:
                raise ProbeError("检测线路已变更，请重新开始检测。")
            if target["disabled"]:
                raise ProbeError(target["disabled"])
            return route

    def cache_models(self, target_id, identity, models):
        with self.store.lock:
            self.checked_target(target_id, identity)
            self._catalogs[target_id] = (identity, tuple(models))

    def _claim(self, node):
        # Do not enqueue a synthetic subagent run. Yield to real work already queued.
        nid = node["node_id"]
        with self.pool._sched_cond:
            active = self.pool._active_slots.get(nid, 0)
            if self.pool._closing or self.pool._cooldowns.get(nid, 0) > time.monotonic():
                raise ProbeError("节点正在冷却或服务正在关闭。")
            if active >= node.get("max_concurrency", 1) or self.pool._queued_counts.get(nid, 0):
                raise ProbeError("节点繁忙，请稍后重试。")
            self.pool._active_slots[nid] = active + 1

    def ask(self, target_id, model, effort, prompt, max_tokens, *, platform, expected_identity, cancel_event=None):
        if (not isinstance(prompt, str) or not 0 < len(prompt) <= MAX_PROMPT_TEXT
                or type(max_tokens) is not int or not 1 <= max_tokens <= 16384):
            raise ProbeError("检测输入或输出上限无效。")
        stop = cancel_event or threading.Event()

        def validated_route():
            route = self.checked_target(target_id, expected_identity)
            target, node = route["target"], route["constraints"]
            choice = next((p for p in target["platforms"] if p["id"] == platform), None)
            if not choice:
                raise ProbeError("所选检测平台不可用。")
            if model not in target["models"] or not MODEL_ID.fullmatch(model):
                raise ProbeError("模型不在该线路已配置的列表中。")
            if effort != "" and effort not in choice["efforts"]:
                raise ProbeError("推理强度无效。")
            if _check_node_domain_compliance(node, task_category="general", title="模型检测", prompt=prompt):
                raise ProbeError("域名策略不允许该探测。")
            if stop.is_set() or self.pool._closing:
                raise ProbeError("已停止检测。")
            return dict(route, protocol=choice["protocol"])

        received = False

        def send(payload=None, headers=None):
            nonlocal received
            # The provider or its credential may have changed while the CLI was starting.
            with self.store.lock:
                route = validated_route()
                try:
                    key = self.store.get_secret(target_id)["api_key"]
                    if not isinstance(key, str) or not key or re.search(r"[\x00-\x20\x7f]", key):
                        raise ValueError()
                except Exception:
                    raise ProbeError("无法读取该线路的 API 密钥。") from None
            reply = self._send(route, key, model, effort, prompt, max_tokens, payload, headers)
            received = True
            return reply

        with self.store.lock:
            node = validated_route()["constraints"]
            self._claim(node)
        try:
            self.pool._broadcast("pool_updated", {"node_id": node["node_id"]})
            if platform == "api":
                return send()
            try:
                return run_cli_probe(pool=self.pool, platform=platform, model=model, effort=effort,
                                     prompt=prompt, limit=max_tokens, cancel_event=stop, send=send)
            except ProbeError:
                raise
            except ValueError as exc:
                if received:
                    raise ProbeError(str(exc), stage="client", http_status=200) from None
                raise ProbeError(str(exc)) from None
        finally:
            self.pool._release_slot(node["node_id"])

    def _send(self, route, key, model, effort, prompt, limit, payload, headers):
        node = route["constraints"]
        try:
            validate_upstream(route["base_url"], self.pool.allow_local)
        except (ValueError, OSError):
            raise ProbeError("上游地址无效或无法安全解析。") from None
        code = None
        try:
            request = _request(route, key, model, effort, prompt, limit, cli_payload=payload, cli_headers=headers)
            deadline = time.monotonic() + _TIMEOUT
            try:
                response = self.pool.opener.open(request, timeout=_TIMEOUT)
            except urllib.error.HTTPError as exc:
                response = exc
            with response:
                code = response.status
                if code != 200:
                    if code in COOLDOWN_HTTP_CODES:
                        self._cooldown(node)
                    raise _http_error(code)
                return _parse(response, route["protocol"], deadline, key)
        except ProbeError as exc:
            if code == 200:
                exc.failure.update(stage="response", http_status=code)
            raise
        except (OSError, http.client.HTTPException):
            self._cooldown(node)
            raise ProbeError("上游连接失败、超时或中断。", stage="network", http_status=code) from None
        except (ValueError, KeyError, TypeError, IndexError, AttributeError, RecursionError, OverflowError):
            if code is None:
                raise ProbeError("无法构造检测请求，请检查服务商配置。") from None
            raise ProbeError("上游返回了无法解析的响应。", stage="response", http_status=code) from None

    def _cooldown(self, node):
        with self.pool._sched_cond:
            self.pool._cooldowns[node["node_id"]] = time.monotonic() + node.get("cooldown_seconds", 60)
