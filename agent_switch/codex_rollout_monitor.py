"""Follow the dispatched turn of a visible Codex session in its own CODEX_HOME."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path

from .codex_history import MAX_LINE


POLL_BYTES = 2 * 1024 * 1024
MAX_REPLY_BYTES = 1024 * 1024
_TERMINAL = {"failed", "cancelled", "completed"}
_HTTP_STATUS = re.compile(r"\b(?:http(?:/\d(?:\.\d)?)?|status(?:\s+code)?)\s*[:=]?\s*([45]\d\d)\b", re.I)
_PROGRESS = {
    "exec_command_begin": ("tool_call", "正在执行本地命令"),
    "exec_command_end": ("tool_call", "本地命令已返回"),
    "patch_apply_begin": ("tool_call", "正在修改工作区文件"),
    "patch_apply_end": ("tool_call", "文件修改操作已返回"),
    "mcp_tool_call_begin": ("tool_call", "正在调用工具"),
    "mcp_tool_call_end": ("tool_call", "工具已返回"),
    "exec_approval_request": ("approval", "正在等待命令执行确认"),
    "apply_patch_approval_request": ("approval", "正在等待文件修改确认"),
    "stream_error": ("progress", "CLI 正在恢复上游连接"),
}


@dataclass
class _Cursor:
    identity: tuple[int, int] | None = None
    offset: int = 0
    fragment: bytearray = field(default_factory=bytearray)
    oversized: bool = False
    session_id: str = ""
    turn_id: str = ""
    ignored: bool = False


def _text(content, kind: str) -> str:
    if not isinstance(content, list):
        return ""
    return "\n".join(part["text"] for part in content if isinstance(part, dict)
                     and part.get("type") == kind and isinstance(part.get("text"), str))


def _normalize(text: str) -> str:
    return text.replace("\r\n", "\n").strip()


class CodexRolloutMonitor:
    """Read only the matching primary session. Progress contains labels, never transcript text."""

    def __init__(self, codex_home: Path, initial_prompt: str, *, skill_check=None):
        self._skill_check = skill_check
        self._home = Path(codex_home).resolve()
        self._sessions = self._home / "sessions"
        self._prompt = _normalize(initial_prompt)
        if not self._prompt:
            raise ValueError("缺少交互式 Codex 的初始任务。")
        self._cursors: dict[Path, _Cursor] = {}
        self._path: Path | None = None
        self._answer = ""
        self._commentary = ""
        self._usage_responses: set[str] = set()
        self._response_totals: dict[str, int] = {}
        self._had_stream_error = False
        self._stream_http_status: int | None = None
        self.status = "waiting"
        self.session_id: str | None = None
        self.final_text = ""
        self.error = ""
        self.http_status: int | None = None
        self.usage: dict | None = None
        self.more_pending = False

    def poll(self) -> list[tuple[str, str]]:
        updates: list[tuple[str, str]] = []
        self.more_pending = False
        if self.status in _TERMINAL:
            return updates
        budget = POLL_BYTES
        paths = [self._path] if self._path else sorted(self._sessions.glob("*/*/*/rollout-*.jsonl"))
        for path in paths:
            if self._path and path != self._path:
                continue
            try:
                if not path.resolve(strict=True).is_relative_to(self._home):
                    continue
                cursor = self._cursors.setdefault(path, _Cursor())
                if cursor.ignored:
                    continue
                stat = path.stat()
                identity = (stat.st_dev, stat.st_ino)
                size = stat.st_size
                if size < cursor.offset or (cursor.identity and cursor.identity != identity):
                    if self._path == path:
                        self._fail("交互会话记录已替换或截断，无法确认该任务的结果。")
                        break
                    cursor = self._cursors[path] = _Cursor()
                cursor.identity = identity
                if size <= cursor.offset:
                    continue
                with path.open("rb") as stream:
                    stream.seek(cursor.offset)
                    while budget > 0 and cursor.offset < size:
                        segment = stream.readline(min(65536, budget, size - cursor.offset))
                        if not segment:
                            break
                        cursor.offset += len(segment)
                        budget -= len(segment)
                        if len(cursor.fragment) + len(segment) > MAX_LINE:
                            cursor.oversized = True
                            cursor.fragment.clear()
                        if not cursor.oversized:
                            cursor.fragment.extend(segment)
                        if not segment.endswith(b"\n"):
                            continue
                        if not cursor.oversized:
                            try:
                                record = json.loads(cursor.fragment)
                            except (ValueError, RecursionError):
                                record = None
                            if isinstance(record, dict):
                                self._record(path, cursor, record, updates)
                        cursor.fragment.clear()
                        cursor.oversized = False
                        if cursor.ignored or self.status in _TERMINAL:
                            break
                if self.status in _TERMINAL:
                    break
                if not budget:
                    self.more_pending = True
                    break
            except (FileNotFoundError, PermissionError):
                # Creation/cleanup and log writes can race a directory poll on Windows.
                continue
        return updates

    def _record(self, path, cursor, record, updates):
        envelope = record.get("type")
        p = record.get("payload")
        if not isinstance(p, dict):
            return
        tag = p.get("type")
        if envelope in ("event_msg", "response_item") and not isinstance(tag, str):
            return
        if envelope == "session_meta":
            if cursor.session_id:
                return
            sid = p.get("id") or p.get("thread_id")
            if isinstance(sid, str):
                cursor.session_id = sid
            if (isinstance(p.get("source"), dict) and "subagent" in p["source"]) or p.get("forked_from_id"):
                cursor.ignored = True
            return
        if not cursor.session_id or (p.get("thread_id") and p["thread_id"] != cursor.session_id):
            return
        turn = p.get("turn_id")
        start = envelope == "event_msg" and tag in ("task_started", "turn_started")
        if envelope == "turn_context" or start:
            if self._path == path and start and (not cursor.turn_id or turn != cursor.turn_id):
                self._fail("CLI 已开始新的回合，原任务没有可确认的完成记录。")
                return
            if isinstance(turn, str) and turn:
                if self._path == path and cursor.turn_id and turn != cursor.turn_id:
                    self._fail("CLI 已开始新的回合，原任务没有可确认的完成记录。")
                    return
                cursor.turn_id = turn
            return
        if self._path == path and envelope == "event_msg" and tag == "user_message":
            submitted = p.get("message")
            if isinstance(submitted, str) and _normalize(submitted) != self._prompt:
                self._fail("CLI 已收到另一项任务，原任务没有可确认的完成记录。")
                return
        if turn and cursor.turn_id and turn != cursor.turn_id:
            return
        if not self._path:
            if envelope == "event_msg" and tag == "user_message":
                submitted = p.get("message")
            elif envelope == "response_item" and tag == "message" and p.get("role") == "user":
                submitted = _text(p.get("content"), "input_text")
            else:
                return
            if not isinstance(submitted, str) or _normalize(submitted) != self._prompt:
                if envelope == "event_msg":
                    cursor.ignored = True
                return
            self._path = path
            self.session_id = cursor.session_id
            cursor.turn_id = cursor.turn_id or (turn if isinstance(turn, str) else "")
            self.status = "running"
            updates.append(("progress", "终端已收到本次任务"))
            return
        if envelope == "response_item":
            if tag == "message" and p.get("role") == "assistant":
                self._message(_text(p.get("content"), "output_text"), p.get("phase"), updates)
            elif tag in ("function_call", "custom_tool_call", "web_search_call"):
                self._answer = ""
                title = {"shell_command": "正在执行本地命令", "exec_command": "正在执行本地命令",
                         "apply_patch": "正在修改工作区文件"}.get(p.get("name") if isinstance(p.get("name"), str) else "")
                updates.append(("tool_call", title or "CLI 正在调用工具"))
            elif tag in ("function_call_output", "custom_tool_call_output"):
                updates.append(("tool_call", "CLI 已收到工具结果"))
        elif envelope == "token_usage_record":
            rid = p.get("response_id")
            if isinstance(rid, str) and rid not in self._usage_responses:
                counts = self._usage_counts(p.get("usage"))
                if counts:
                    self._usage_responses.add(rid)
                    for key, value in counts.items():
                        self._response_totals[key] = self._response_totals.get(key, 0) + value
                    self.usage = self._response_totals.copy()
        elif envelope == "event_msg":
            if tag == "agent_message":
                self._message(p.get("message"), p.get("phase"), updates)
            elif tag in _PROGRESS:
                if tag == "exec_command_end" and p.get("exit_code") == 0 and self._skill_check:
                    self._skill_check.observe_read(p.get("aggregated_output") or p.get("stdout"))
                if tag.endswith("_begin"):
                    self._answer = ""
                if tag == "stream_error":
                    self._had_stream_error = True
                    msg = p.get("message")
                    if not isinstance(msg, str) and isinstance(p.get("error"), dict):
                        msg = p["error"].get("message")
                    match = _HTTP_STATUS.search(msg) if isinstance(msg, str) else None
                    if match:
                        self._stream_http_status = int(match[1])
                updates.append(_PROGRESS[tag])
            elif tag == "token_count":
                info = p.get("info")
                if isinstance(info, dict) and not self._response_totals:
                    self.usage = self._usage_counts(info.get("total_token_usage")) or self.usage
            elif tag in ("task_complete", "turn_complete", "turn_completed"):
                last = p.get("last_agent_message")
                reply = last.strip() if isinstance(last, str) and last.strip() else self._answer
                if not reply or (reply == self._commentary and reply != self._answer):
                    if not reply and self._had_stream_error:
                        self.http_status = self._stream_http_status
                        suffix = f"（HTTP {self.http_status}）" if self.http_status else ""
                        self._fail(f"交互式 Codex 上游连接中断{suffix}，未收到最终回答。")
                    else:
                        self._fail("任务轮次已结束，但没有可确认的最终回答。")
                elif len(reply.encode("utf-8", errors="replace")) > MAX_REPLY_BYTES:
                    self._fail("交互式 Codex 最终回答超过大小限制。")
                else:
                    self.final_text = reply
                    self.status = "completed"
            elif tag == "turn_aborted":
                self.status = "cancelled"
                self.error = "交互式 Codex 任务已中断。"
            elif tag in ("error", "turn_failed"):
                if p.get("will_retry") is True:
                    updates.append(("progress", "CLI 正在恢复上游连接"))
                    return
                msg = p.get("message")
                if not isinstance(msg, str) and isinstance(p.get("error"), dict):
                    msg = p["error"].get("message")
                match = _HTTP_STATUS.search(msg) if isinstance(msg, str) else None
                self.http_status = int(match[1]) if match else None
                self._fail(f"交互式 Codex 请求失败（HTTP {self.http_status}）。" if match else "交互式 Codex 报告任务错误。")

    def _message(self, text, phase, updates):
        if not isinstance(text, str) or not text.strip():
            return
        text = text.strip()
        if phase in ("commentary", "analysis"):
            if self._commentary != text:
                updates.append(("progress", "已收到模型的中间进度"))
            self._commentary = text
            self._answer = ""
        elif phase == "final_answer" or (phase is None and text != self._commentary):
            if self._answer != text:
                updates.append(("progress", "已收到模型回复，等待回合结束"))
            self._answer = text

    @staticmethod
    def _usage_counts(total):
        if not isinstance(total, dict):
            return None
        fields = ("input_tokens", "cached_input_tokens", "output_tokens", "reasoning_tokens")
        values = {k: total.get(k) for k in fields}
        values["reasoning_tokens"] = total.get("reasoning_output_tokens", values["reasoning_tokens"])
        if any(type(n) is int for n in values.values()):
            return {k: max(n, 0) if type(n) is int else 0 for k, n in values.items()}
        return None

    def _fail(self, reason):
        self.status = "failed"
        self.error = reason
