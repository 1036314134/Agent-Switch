"""One isolated CLI turn. Only the parent can contact the configured model provider."""
from __future__ import annotations

import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import re
import secrets
import threading
import urllib.parse

import zstandard

from .codex_cli_runner import CODEX_CLI_EFFORTS, run_codex_cli_direct
from .codex_terminal_runner import run_codex_terminal_direct
from .gemini_cli_runner import run_gemini_cli_direct


_MAX_BODY = 4 * 1024 * 1024


def _read_request(handler):
    length = int(handler.headers.get("Content-Length", "0"))
    if handler.headers.get("Transfer-Encoding") or not 0 < length <= _MAX_BODY:
        raise ValueError()
    raw = handler.rfile.read(length)
    if len(raw) != length:
        raise ValueError()
    coding = handler.headers.get("Content-Encoding", "identity").lower()
    if coding == "zstd":
        with zstandard.ZstdDecompressor(max_window_size=16384).stream_reader(io.BytesIO(raw)) as reader:
            raw = reader.read(_MAX_BODY + 1)
        if len(raw) > _MAX_BODY:
            raise ValueError()
    elif coding != "identity":
        raise ValueError()
    return json.loads(raw)


def _safe_headers(headers):
    # Never relay cookies, session IDs, terminal metadata, custom headers or the local bearer token.
    safe = {}
    origin = headers.get("originator")
    if origin in ("codex_cli_rs", "codex_exec", "codex_cli"):
        safe["originator"] = origin
    agent = headers.get("User-Agent", "")
    if re.fullmatch(r"(?:codex_cli_rs|codex_exec|codex_cli|GeminiCLI)/[0-9.]{1,32}", agent):
        safe["User-Agent"] = agent
    return safe


def _same_text(actual, expected):
    return isinstance(actual, str) and actual.replace("\r\n", "\n").strip() == expected.replace("\r\n", "\n").strip()


def _codex_declaration(item):
    tools = item.get("tools")
    return (item.get("role") == "developer" and item.keys() <= {"type", "id", "role", "tools"}
            and isinstance(item.get("id"), str) and bool(item["id"])
            and isinstance(tools, list) and all(
                isinstance(tool, dict) and tool.get("type") in ("namespace", "function", "custom")
                for tool in tools))


def _codex_payload(body, model, effort, prompt, limit):
    if body.get("model") != model or body.get("stream") is not True or body.get("previous_response_id"):
        raise ValueError()
    # The CLI normally adds developer instructions, local paths, and workspace context.
    # Only admit the exact final user question, never a continuation or a tool result.
    messages = body["input"]
    if not isinstance(messages, list) or not messages:
        raise ValueError()
    # Newer Codex clients prepend developer tool declarations. Validate and discard
    # only that prefix. A tool invocation or result must never count as an initial turn.
    seen_message = False
    for item in messages:
        if item.get("type") == "additional_tools":
            if seen_message or not _codex_declaration(item):
                raise ValueError()
            continue
        seen_message = True
        content = item.get("content")
        if (item.get("role") not in ("user", "developer", "system")
                or item.get("type", "message") != "message"
                or item.keys() & {"tool_calls", "function_call", "tool_call_id", "call_id"}
                or (isinstance(content, list) and any(p.get("type") != "input_text" for p in content))):
            raise ValueError()
    if not seen_message:
        raise ValueError()
    final = messages[-1]
    parts = final["content"]
    if (final["role"] != "user" or len(parts) != 1 or parts[0].get("type") != "input_text"
            or not _same_text(parts[0].get("text"), prompt)):
        raise ValueError()
    payload = {"model": model, "stream": True, "store": False, "max_output_tokens": limit,
               "input": [{"type": "message", "role": "user", "content": [{"type": "input_text", "text": prompt}]}]}
    reasoning = body.get("reasoning") or {}
    actual = reasoning.get("effort")
    if effort and actual != effort:
        raise ValueError()
    if actual in CODEX_CLI_EFFORTS:
        payload["reasoning"] = {"effort": actual}
        if reasoning.get("summary") in ("auto", "concise", "detailed"):
            payload["reasoning"]["summary"] = reasoning["summary"]
    return payload


def _gemini_payload(body, effort, prompt, limit):
    messages = body["contents"]
    if (not messages or messages[-1].get("role") != "user"
            or any("functionCall" in p or "functionResponse" in p for m in messages for p in m["parts"])
            or not _same_text(messages[-1]["parts"][-1].get("text"), prompt)):
        raise ValueError()
    config = {"maxOutputTokens": limit}
    if effort:
        config["thinkingConfig"] = {"thinkingLevel": effort.upper()}
    return {"contents": [{"role": "user", "parts": [{"text": prompt}]}], "generationConfig": config}


def _codex_reply(result, model):
    # The provider response has already been parsed. Never send an upstream tool event to a local CLI.
    response = {"id": "resp_" + secrets.token_hex(12), "object": "response", "model": result.get("model") or model}
    item = {"type": "message", "id": "msg_" + secrets.token_hex(12), "role": "assistant", "status": "completed",
            "content": [{"type": "output_text", "text": result["text"], "annotations": []}]}
    completed = dict(response, status="completed", output=[item])
    incoming, outgoing = result.get("input_tokens"), result.get("output_tokens")
    if incoming is not None and outgoing is not None:
        usage = {"input_tokens": incoming, "output_tokens": outgoing, "total_tokens": incoming + outgoing}
        if result.get("reasoning_tokens") is not None:
            usage["output_tokens_details"] = {"reasoning_tokens": result["reasoning_tokens"]}
        completed["usage"] = usage
    events = [
        {"type": "response.created", "response": dict(response, status="in_progress")},
        {"type": "response.output_item.added", "output_index": 0, "item": item},
        {"type": "response.output_item.done", "output_index": 0, "item": item},
        {"type": "response.completed", "response": completed},
    ]
    return "".join("event: " + e["type"] + "\ndata: " + json.dumps(e) + "\n\n" for e in events).encode()


class _LocalServer(ThreadingHTTPServer):
    # Wait for an already-authorized upstream call before releasing the pool slot.
    daemon_threads = False

    def handle_error(self, request, client_address):
        # A cancelled client may disconnect midway. Never print its request or traceback.
        pass


def run_cli_probe(*, pool, platform, model, effort, prompt, limit, cancel_event, send):
    """Run the selected CLI against an authenticated single-use loopback endpoint."""
    gemini = platform == "gemini_cli"
    if not gemini and (platform not in ("codex_cli", "codex_terminal") or (effort and effort not in CODEX_CLI_EFFORTS)):
        raise ValueError("该 CLI 不支持所选平台或推理强度。")
    if gemini and effort not in ("", "minimal", "low", "medium", "high"):
        raise ValueError("Gemini CLI 不支持所选推理强度。")
    if cancel_event.is_set() or pool._closing:
        raise ValueError("已停止检测。")
    key = secrets.token_urlsafe(32)
    consumed = False
    lock = threading.Lock()
    abort = threading.Event()
    tool_used = threading.Event()
    rejected = threading.Event()
    result = None
    error = None

    def stopping():
        return pool._closing or abort.is_set() or tool_used.is_set() or cancel_event.is_set()

    def on_step(kind, *_):
        if kind == "tool_call":
            tool_used.set()

    class Handler(BaseHTTPRequestHandler):
        timeout = 5

        def log_message(self, *args):
            pass

        def do_POST(self):
            nonlocal consumed, result, error
            if self.headers.get("Host") != address or self.headers.get("Origin"):
                rejected.set()
                self.send_error(403)
                return
            try:
                url = urllib.parse.urlsplit(self.path)
                if gemini:
                    query = urllib.parse.parse_qs(url.query)
                    supplied = self.headers.get("x-goog-api-key") or query.get("key", [""])[0]
                    if not hmac.compare_digest(supplied, key) or not re.fullmatch(
                            r"/v1(?:beta)?/models/" + re.escape(model) + r":(?:streamGenerateContent|generateContent)", url.path):
                        raise ValueError()
                    payload = _gemini_payload(_read_request(self), effort, prompt, limit)
                else:
                    if self.path != "/v1/responses" or not hmac.compare_digest(
                            self.headers.get("Authorization", ""), "Bearer " + key):
                        raise ValueError()
                    payload = _codex_payload(_read_request(self), model, effort, prompt, limit)
            except (ValueError, AttributeError, KeyError, TypeError, IndexError, RecursionError, zstandard.ZstdError):
                rejected.set()
                self.send_error(400)
                return
            with lock:
                if consumed or stopping():
                    self.send_error(400)
                    return
                consumed = True
            try:
                result = send(payload, _safe_headers(self.headers))
            except ValueError as exc:
                # The parent supplies sanitized failures with structured diagnostics.
                error = exc
            except Exception:
                error = ValueError("检测请求失败。")
            if not result or not result.get("text"):
                abort.set()
                self.send_error(400)
                return
            streaming = not gemini or url.path.endswith(":streamGenerateContent")
            if gemini:
                content = {"role": "model", "parts": [{"text": result["text"]}]}
                raw = json.dumps({"candidates": [{"content": content, "finishReason": "STOP"}]}).encode()
                data = b"data: " + raw + b"\n\n" if streaming else raw
            else:
                data = _codex_reply(result, model)
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream" if streaming else "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    try:
        with _LocalServer(("127.0.0.1", 0), Handler) as server:
            address = f"127.0.0.1:{server.server_port}"
            thread = threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True)
            thread.start()
            try:
                kwargs = dict(base_url="http://" + address + ("" if gemini else "/v1"), api_key=key,
                              model=model, effort=effort, prompt=prompt, node_name="模型检测",
                              permission_mode="workspace_read", workspace_dir=None, probe_mode=True, timeout_seconds=120,
                              cancel_event=cancel_event, closing_check=stopping, on_side_effect=tool_used.set,
                              on_step=on_step)
                if gemini:
                    outcome = run_gemini_cli_direct(gemini_command=pool.gemini_command, **kwargs)
                elif platform == "codex_terminal":
                    outcome = run_codex_terminal_direct(codex_command=pool.codex_command, **kwargs)
                else:
                    outcome = run_codex_cli_direct(codex_command=pool.codex_command, **kwargs)
            finally:
                abort.set()
                server.shutdown()
                thread.join()
    except Exception:
        if error is not None:
            raise error from None
        raise ValueError("CLI 启动失败，请检查客户端安装和可执行路径。") from None
    if error is not None:
        raise error from None
    if cancel_event.is_set() or pool._closing:
        raise ValueError("已停止检测。")
    if tool_used.is_set():
        raise ValueError("检测期间出现工具调用，已停止本次检测。")
    if not result:
        if consumed:
            raise ValueError("检测请求没有返回可用的结果。")
        if rejected.is_set():
            raise ValueError("CLI 请求未通过本地校验，未转发给服务商。请检查客户端版本、模型与推理强度。")
        raise ValueError("本机未收到 CLI 的检测请求，请检查客户端启动状态。")
    if outcome.get("failed") or outcome.get("cancelled") or not _same_text(outcome.get("text"), result["text"]):
        raise ValueError("CLI 未完成本题或最终回答不一致，已停止检测。")
    return result
