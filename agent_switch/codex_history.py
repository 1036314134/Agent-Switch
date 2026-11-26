"""Read request metadata from Codex rollouts, including compressed archives."""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
from contextlib import contextmanager
from copy import deepcopy
from pathlib import Path


MAX_LINE = 8 * 1024 * 1024
CURSOR_VERSION = 2
HEADER_TYPE = re.compile(rb'^\s*\{[^{}]{0,512}?"type"\s*:\s*"([^"]+)"')
EVENT_TYPE = re.compile(rb'\s*,\s*"payload"\s*:\s*\{\s*"type"\s*:\s*"([^"]+)"')
RELEVANT = {b"session_meta", b"turn_context", b"event_msg", b"token_usage_record"}
ROLLOUT_DATE = re.compile(r"rollout-(\d{4})-(\d{2})-(\d{2})T")
COUNTERS = {
    "input_tokens": ("input_tokens",),
    "cached_input_tokens": ("cached_input_tokens", "cache_read_input_tokens", "cache_read_tokens"),
    "output_tokens": ("output_tokens",),
    "reasoning_tokens": ("reasoning_output_tokens", "reasoning_tokens"),
    "cache_write_tokens": ("cache_write_input_tokens", "cache_write_tokens"),
}


def codex_session_files(home: Path) -> list[Path]:
    files = []
    for directory in ("sessions", "archived_sessions"):
        for path in (Path(home) / directory).rglob("*.jsonl*"):
            if not path.name.endswith((".jsonl", ".jsonl.zst")):
                continue
            try:
                modified = path.stat().st_mtime_ns
            except FileNotFoundError:  # Archiving can race directory enumeration.
                continue
            files.append((directory == "archived_sessions", path.suffix == ".zst", -modified, path))
    return [entry[-1] for entry in sorted(files)]


def _usage(value):
    if not isinstance(value, dict):
        return {}
    result = {}
    for field, aliases in COUNTERS.items():
        number = next((value[name] for name in aliases if name in value), None)
        result[field] = number if type(number) is int and number >= 0 else None
    return result if any(v is not None for v in result.values()) else {}


def _text(value):
    return value[:300] if isinstance(value, str) and value.strip() else None


def _digest(value):
    return hashlib.sha256(json.dumps(value, separators=(",", ":")).encode()).hexdigest()


def _old_paths(path):
    # The previous importer keyed an event by full path and the token_count byte offset.
    logical = path.with_suffix("") if path.suffix == ".zst" else path
    paths = [logical]
    root = next((p for p in logical.parents if p.name in ("sessions", "archived_sessions")), None)
    date = ROLLOUT_DATE.match(logical.name)
    if root and date:
        paths.extend((root.parent.joinpath("sessions", *date.groups(), logical.name),
                      root.parent / "archived_sessions" / logical.name))
    return [hashlib.sha256(str(p).encode()).hexdigest() for p in dict.fromkeys(paths)]


def _record(state, usage, timestamp, source, *, response_id=None, identity=None):
    context = state["context"]
    provider = state.get("provider")
    return dict(usage, source="codex_session", status="success", protocol="openai",
                event_key="codex:response:" + _digest(response_id) if response_id else "codex:usage:" + _digest(identity),
                timestamp=timestamp, timestamp_source="logged_timestamp" if timestamp else "first_import_time",
                provider_id=provider, role=state.get("role"), session_id=state.get("session"),
                request_model=context.get("model"), requested_effort=context.get("effort"),
                model_source=context.get("model_source"), effort_source=context.get("effort_source"),
                response_id=response_id, usage_source=source,
                excluded_from_totals=bool(provider and provider.startswith("agent_switch")))


def _update_context(state, payload, source):
    context = state["context"]
    info = payload.get("info") if isinstance(payload.get("info"), dict) else {}
    model = _text(payload.get("model")) or _text(info.get("model"))
    if model:
        context.update(model=model, model_source=source)
    effort = _text(payload.get("effort") or payload.get("reasoning_effort") or payload.get("model_reasoning_effort"))
    if effort:
        context.update(effort=effort, effort_source=source)
    provider = _text(payload.get("model_provider") or payload.get("model_provider_id"))
    if provider:
        state["provider"] = provider
    if payload.get("turn_id"):
        context["turn_id"] = _text(payload["turn_id"])


def _finish_exact(state, events, *, keep=False, old_keys=()):
    pending = state.get("exact")
    if pending and (not pending.get("published") or old_keys):
        event = dict(pending["event"])
        if old_keys:
            event.update(_legacy_event_key=old_keys[0], _legacy_event_keys=old_keys)
        events.append(event)
        pending["published"] = True
    if not keep:
        state.pop("exact", None)


def _skip_snapshot(stats, keys):
    stats["skipped"] += 1
    stats.setdefault("excluded_legacy_keys", []).extend(keys)


def _parse(item, state, position, old_paths, logical_name, events, stats):
    payload = item.get("payload")
    if not isinstance(payload, dict):
        return
    kind = item.get("type")
    if kind == "session_meta":
        if "session" not in state:
            state["session"] = _text(payload.get("id") or payload.get("thread_id"))
            state["provider"] = _text(payload.get("model_provider"))
            source = payload.get("source")
            state["role"] = "subagent" if isinstance(source, dict) and "subagent" in source else "primary"
            state["history_boundary"] = max((v for v in (payload.get("subagent_history_start_ordinal"),
                                                         payload.get("forked_from_ordinal_exclusive"))
                                             if type(v) is int), default=0)
            history_base = payload.get("history_base")
            state["continuation"] = isinstance(history_base, dict) and history_base.get("thread_id") == state["session"]
        return  # Fork rollouts may embed the parent's session_meta after their own.
    ordinal = item.get("ordinal")
    if type(ordinal) is not int:
        ordinal = None
    inherited = type(ordinal) is int and ordinal < state.get("history_boundary", 0)
    if kind == "turn_context":
        if not inherited:
            _update_context(state, payload, "turn_context_request_only")
        return
    timestamp = _text(item.get("timestamp"))
    if kind == "token_usage_record":
        _finish_exact(state, events)
        thread = _text(payload.get("thread_id"))
        state["foreign_snapshot"] = bool(inherited or (thread and state.get("session") and thread != state["session"]))
        usage = _usage(payload.get("usage"))
        if not state["foreign_snapshot"] and any(usage.values()):
            response = _text(payload.get("response_id"))
            event = _record(state, usage, timestamp, "codex_response_usage", response_id=response,
                            identity=[thread or state.get("session") or logical_name, ordinal if type(ordinal) is int else position, "usage"])
            returned = payload.get("response") if isinstance(payload.get("response"), dict) else {}
            # Use response-specific fields only. A context model or effort describes the request.
            if not returned.get("id") or returned.get("id") == response:
                reasoning = returned.get("reasoning") if isinstance(returned.get("reasoning"), dict) else {}
                model = _text(payload.get("response_model")) or _text(returned.get("model"))
                effort = _text(payload.get("response_effort")) or _text(reasoning.get("effort"))
                if model:
                    event.update(response_model=model, response_model_source="codex_response_metadata")
                if effort:
                    event.update(response_effort=effort, response_effort_source="codex_response_metadata")
            state["exact"] = {"event": event}
        return
    if kind != "event_msg":
        return
    if payload.get("type") == "thread_settings_applied":
        settings = payload.get("thread_settings")
        if not inherited and isinstance(settings, dict):
            _update_context(state, settings, "thread_settings_request_only")
        return
    if payload.get("type") != "token_count":
        return
    info = payload.get("info")
    if not isinstance(info, dict):
        return
    total, last = _usage(info.get("total_token_usage")), _usage(info.get("last_token_usage"))
    if not total and not last:
        return
    keys = [f"codex:{digest}:{position}" for digest in old_paths]
    previous = state.get("total", {})
    if total:
        if any(total.values()):
            state["total"] = {k: max(v, previous.get(k) or 0) if v is not None else previous.get(k)
                              for k, v in total.items()}
        else:
            state["total"] = total  # An explicit zero snapshot starts a new cumulative baseline.
            state["snapshots"] = {}
    signature = _digest([total, last])
    limits = payload.get("rate_limits")
    lane = (_text(limits.get("limit_id")) if isinstance(limits, dict) else None) or ""
    lanes = state.setdefault("snapshots", {})
    duplicate = bool(total and (signature == state.get("last_snapshot") or signature == lanes.get(lane)))
    if total:
        lanes[lane] = signature
    else:
        last_id = [state["context"].get("turn_id"), timestamp, ordinal, signature]
        duplicate = last_id == state.get("last_only_id")
        state["last_only_id"] = last_id
    state["last_snapshot"] = signature
    foreign = state.pop("foreign_snapshot", False)
    if inherited or foreign:
        _skip_snapshot(stats, keys)
        return
    # Some Codex versions attach a per-usage model to token_count, independently of turn_context.
    session_model = _text(info.get("model") or info.get("model_name") or payload.get("model"))
    if session_model:
        state["context"].update(model=session_model, model_source="codex_usage_model")
        if state.get("exact"):
            state["exact"]["event"].update(request_model=session_model, model_source="codex_usage_model")
    if state.get("exact"):
        # Both modern entries describe the same model response. A compaction
        # sometimes follows its exact record with an all-zero legacy snapshot.
        _finish_exact(state, events, old_keys=keys)
        return
    if duplicate:
        _skip_snapshot(stats, keys)
        return
    if last:
        usage, source = last, "codex_last_usage"
    else:
        if not previous and state.get("continuation"):
            # The first cumulative-only snapshot on a continuation page includes
            # earlier pages; no individual request can be derived without a baseline.
            _skip_snapshot(stats, keys)
            return
        usage = {k: max(0, v - (previous.get(k) or 0)) if v is not None else None for k, v in total.items()}
        source = "codex_cumulative_delta"
    if not any(usage.values()):
        _skip_snapshot(stats, keys)
        return
    turn = state["context"].get("turn_id")
    identity = [turn or state.get("session") or logical_name, timestamp, signature]
    if not timestamp:
        identity.append(ordinal if type(ordinal) is int else position)
    event = _record(state, usage, timestamp, source, identity=identity)
    event.update(_legacy_event_key=keys[0], _legacy_event_keys=keys)
    events.append(event)


@contextmanager
def _open_stream(raw, compressed, offset):
    if not compressed:
        raw.seek(offset)
        yield raw
        return
    import zstandard
    try:
        with zstandard.ZstdDecompressor().stream_reader(raw) as decoder:
            if offset:
                decoder.seek(offset)
            with io.BufferedReader(decoder) as buffer:
                yield buffer
    except zstandard.ZstdError as exc:
        raise OSError("Codex 压缩日志无法解码。") from exc


def iter_codex_batches(path: Path, cursor: dict, *, byte_budget=8 * 1024 * 1024):
    """Yield (events, cursor, stats). Commit each tuple atomically before resuming."""
    path = Path(path).resolve()
    if byte_budget < 1:
        raise ValueError("byte_budget must be positive")
    logical_name = path.name.removesuffix(".zst")
    compressed = path.suffix == ".zst"
    with path.open("rb") as raw:
        stat = os.fstat(raw.fileno())
        same_file = (cursor.get("version") == CURSOR_VERSION and cursor.get("inode") == stat.st_ino)
        same_stamp = (cursor.get("size"), cursor.get("mtime")) == (stat.st_size, stat.st_mtime_ns)
        if same_file and same_stamp and cursor.get("at_end"):
            return
        # A changed compressed file is a replacement. Uncompressed live rollouts append.
        appended = not compressed and stat.st_size > cursor.get("size", 0)
        if same_file and appended and cursor.get("anchor"):
            length, digest = cursor["anchor"]
            raw.seek(cursor["offset"] - length)
            appended = hashlib.sha256(raw.read(length)).hexdigest() == digest
        state = deepcopy(cursor) if same_file and (same_stamp or appended) else {"context": {}, "offset": 0}
        state.update(version=CURSOR_VERSION, size=stat.st_size, mtime=stat.st_mtime_ns, inode=stat.st_ino)
        old_paths = _old_paths(path)
        with _open_stream(raw, compressed, state["offset"]) as stream:
            while True:
                start = state["offset"]
                events = []
                stats = dict(skipped=0, malformed=0, pending=False, more=False)
                last_consumed = b""
                while state["offset"] - start < byte_budget:
                    position = state["offset"]
                    line = stream.readline(MAX_LINE + 1)
                    if not line:
                        break
                    if len(line) > MAX_LINE or state.get("oversized_line"):
                        if not state.get("oversized_line"):
                            head = HEADER_TYPE.match(line[:640])
                            if head is None or head[1] in RELEVANT:
                                stats["malformed"] += 1
                        state["oversized_line"] = not line.endswith(b"\n")
                        state["offset"] += len(line)
                        last_consumed = line[-64:]
                        continue
                    item = None
                    if not line.endswith(b"\n"):
                        try:
                            item = json.loads(line)
                        except (ValueError, RecursionError):
                            stats["pending"] = True
                            break
                    state["offset"] += len(line)
                    last_consumed = line[-64:]
                    # Skip chat messages and tool results without decoding their bodies.
                    head = HEADER_TYPE.match(line[:640])
                    if (head and head[1] not in RELEVANT) or line.isspace():
                        continue
                    if head and head[1] == b"event_msg":
                        event_type = EVENT_TYPE.match(line, head.end())
                        if event_type and event_type[1] not in (b"token_count", b"thread_settings_applied"):
                            continue
                    try:
                        if item is None:
                            item = json.loads(line)
                        if not isinstance(item, dict):
                            raise ValueError()
                    except (ValueError, RecursionError):
                        stats["malformed"] += 1
                        continue
                    _parse(item, state, position, old_paths, logical_name, events, stats)
                stats["more"] = not stats["pending"] and bool(stream.peek(1))
                if not stats["more"]:
                    _finish_exact(state, events, keep=True)
                stats["pending"] = stats["pending"] or stats["more"]
                state["at_end"] = not stats["more"]
                if last_consumed and not compressed:
                    state["anchor"] = [len(last_consumed), hashlib.sha256(last_consumed).hexdigest()]
                yield events, deepcopy(state), stats
                if state["at_end"]:
                    return
