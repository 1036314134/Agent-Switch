"""Metadata-only usage accounting; unknown facts are never filled from preferences."""

from __future__ import annotations

import hashlib
import json
import math
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from .usage_query import (
    MODEL_FIELDS,
    canonical_model_name,
    provider_filter_key,
    query_events,
    resolve_provider_account,
    same_codex_response,
    utc_microseconds,
)
from .pricing import ANYROUTER_DEFAULT, billable_input, observed_model, official_estimate, price_model


TOKEN_FIELDS = ("input_tokens", "cached_input_tokens", "output_tokens", "reasoning_tokens", "cache_write_tokens")
TOKEN_DETAILS = ("cache_write_30m_tokens", "cache_write_12h_tokens", "tool_input_tokens")
TEXT_FIELDS = (
    "timestamp", "source", "provider_id", "provider_name", "protocol", "role", "request_id",
    "response_id", "session_id", "request_model", "forwarded_model", "response_model", "requested_effort",
    "response_effort", "status", "usage_source", "model_source", "effort_source", "error_code",
    "price_model", "price_source", "input_token_semantics", "timestamp_source", "pricing_origin", "tool_pricing",
    "recovery_reason",
)


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def count(value):
    """Reject booleans, negatives, NaN and nonintegral counters."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not math.isfinite(value) or value < 0 or int(value) != value:
        return None
    return int(value)


def _text(value):
    return value[:300] if isinstance(value, str) else None


def _fill_usage_from_session(proxy, session):
    missing = {k: session[k] for k in (*TOKEN_FIELDS, *TOKEN_DETAILS) if proxy.get(k) is None and session.get(k) is not None}
    if missing:
        proxy.update(missing)
        proxy["usage_source"] = "proxy_and_codex_session"
    return bool(missing)


def estimate_cost(event: dict, prices: dict | None) -> float | None:
    """USD estimate. OpenAI output already includes reasoning; cache is not added twice."""
    if not prices or event.get("status") != "success":
        return None
    model = prices.get("model") or event.get("configured_model")
    observed_model = event.get("response_model")
    if not observed_model and event.get("source") in ("codex_session", "antigravity_session"):
        observed_model = event.get("request_model")
    if not observed_model or observed_model != model:
        return None
    inp, cached, out = (count(event.get(k)) for k in ("input_tokens", "cached_input_tokens", "output_tokens"))
    if event.get("tool_input_tokens"):
        inp = billable_input(event)[0]
    if inp is None or out is None or cached is None or cached > inp or count(event.get("cache_write_tokens")) not in (None, 0):
        return None
    total = 0.0
    for amount, key in ((inp - cached, "input"), (cached, "cached_input"), (out, "output")):
        if amount == 0:
            continue
        rate = prices.get(key)
        if isinstance(rate, bool) or not isinstance(rate, (int, float)) or not math.isfinite(rate) or rate < 0:
            return None
        total += amount * rate / 1_000_000
    return round(total, 12)


def _price_view(db):
    """Project previously unpriced events without modifying the historical ledger."""
    custom = {}
    for provider, payload in db.execute("SELECT provider_id,payload FROM prices"):
        rate = json.loads(payload)
        if any(rate.get(key) is not None for key in ("input", "cached_input", "output")):
            custom[provider] = rate

    def apply(event):
        if event.get("estimate_usd") is not None:
            if event.get("tool_input_tokens"):
                event["price_note"] = "按自定义美元单价估算。" + billable_input(event)[1]
            return event
        model = observed_model(event)
        override = custom.get(event.get("provider_id"))
        if not override or override.get("model") != model:
            override = custom.get("model:" + model) if model else None
        if override:
            cost = estimate_cost(event, override)
            basis = "自定义单价或对应 Token 使用量不完整。" if cost is None else "自定义模型或服务商单价"
            if event.get("tool_input_tokens"):
                basis += " " + billable_input(event)[1]
            source = "user_configured_usd_per_million"
        else:
            cost, basis = official_estimate(event, model)
            source = ("anyrouter_default_group_equivalent" if event.get("pricing_origin") == "anyrouter.top"
                      and model in ANYROUTER_DEFAULT else "official_standard_api")
        event["estimate_usd"] = cost
        event["price_note"] = basis
        if cost is not None:
            event.update(price_model=model if override else price_model(model), price_source=source)
        return event

    return apply


class Telemetry:
    def __init__(self, root: Path):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.path = self.root / "usage.sqlite3"
        self.lock = threading.RLock()
        self.import_lock = threading.Lock()
        self._summary_cache = None
        with self._connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS events (
                    id INTEGER PRIMARY KEY, event_key TEXT NOT NULL UNIQUE,
                    timestamp TEXT NOT NULL, response_id TEXT, source TEXT, payload TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS events_time ON events(timestamp DESC);
                CREATE INDEX IF NOT EXISTS events_response ON events(response_id);
                CREATE TABLE IF NOT EXISTS prices (provider_id TEXT PRIMARY KEY, payload TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS cursors (path TEXT PRIMARY KEY, payload TEXT NOT NULL);
            """)

    @contextmanager
    def _connect(self):
        db = sqlite3.connect(self.path, timeout=20)
        db.row_factory = sqlite3.Row
        db.create_function("utc_micros", 1, utc_microseconds, deterministic=True)
        try:
            with db:
                yield db
        finally:
            db.close()

    def set_prices(self, provider_id: str, prices: dict):
        allowed = {k: prices.get(k) for k in ("model", "input", "cached_input", "output")}
        if provider_id.startswith("model:") and not allowed.get("model"):
            allowed["model"] = provider_id[6:]
        for key in ("input", "cached_input", "output"):
            value = allowed[key]
            if value is not None and (isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0):
                raise ValueError("价格必须是非负有限数值。")
        with self.lock, self._connect() as db:
            prior_rate = db.execute("SELECT payload FROM prices WHERE provider_id=?", (provider_id,)).fetchone()
            if prior_rate and json.loads(prior_rate[0]) == allowed:
                return
            self._summary_cache = None
            db.execute("INSERT OR REPLACE INTO prices VALUES (?, ?)", (provider_id, json.dumps(allowed)))
            # Adding a missing rate makes existing unpriced observations useful. Previously
            # priced observations retain their original rate estimate.
            for row in db.execute("SELECT id,payload FROM events").fetchall():
                old = json.loads(row["payload"])
                if old.get("estimate_usd") is not None:
                    continue
                session_source = old.get("source") in ("codex_session", "antigravity_session")
                observed = old.get("response_model") or (old.get("request_model") if session_source else None)
                matches = (provider_id == "model:" + observed) if observed and provider_id.startswith("model:") else old.get("provider_id") == provider_id
                if not matches:
                    continue
                value = estimate_cost(old, allowed)
                if value is None:
                    continue
                old["estimate_usd"] = value
                old["price_model"] = observed
                old["price_source"] = ("api_equivalent_from_session_model" if session_source else
                                       "api_equivalent_from_returned_model" if provider_id.startswith("model:") else
                                       "user_configured_usd_per_million")
                db.execute("UPDATE events SET payload=? WHERE id=?", (json.dumps(old, ensure_ascii=False, separators=(",", ":")), row["id"]))

    def record(self, event: dict):
        """Store only an explicit metadata allowlist; prompts and headers cannot leak here."""
        with self.lock, self._connect() as db:
            return self._record(db, event)

    def _record(self, db, event):
        clean = {key: _text(event.get(key)) for key in TEXT_FIELDS}
        for key in ("response_model_source", "response_effort_source"):
            if event.get(key):
                clean[key] = _text(event[key])
        clean.update({key: count(event.get(key)) for key in TOKEN_FIELDS})
        clean.update({key: count(event[key]) for key in TOKEN_DETAILS if event.get(key) is not None})
        clean["timestamp"] = clean["timestamp"] or utc_now()
        clean["status"] = clean["status"] if clean["status"] in ("success", "error", "incomplete") else "incomplete"
        clean["source"] = clean["source"] or "proxy"
        clean["http_status"] = count(event.get("http_status"))
        clean["latency_ms"] = count(event.get("latency_ms"))
        budget = event.get("thinking_budget")
        clean["thinking_budget"] = budget if isinstance(budget, int) and not isinstance(budget, bool) and budget >= -1 else None
        clean["excluded_from_totals"] = bool(event.get("excluded_from_totals", False))
        event_key = str(event.get("event_key") or uuid.uuid4().hex)
        prior = db.execute("SELECT id,payload FROM events WHERE event_key = ?", (event_key,)).fetchone()
        # Pre-sync releases keyed imported records by absolute file path and line offset.
        # Keep the original row id (and any historical price) when enriching those records.
        legacy_keys = list(event.get("_legacy_event_keys") or ())
        if event.get("_legacy_event_key"):
            legacy_keys.append(event["_legacy_event_key"])
        for old_key in set(legacy_keys):
            legacy = db.execute("SELECT id,payload FROM events WHERE event_key=?", (old_key,)).fetchone()
            if not legacy or old_key == event_key:
                continue
            if prior is None:
                db.execute("UPDATE events SET event_key=? WHERE id=?", (event_key, legacy["id"]))
                prior = legacy
            else:
                # Keep previously imported copies inspectable without counting them twice.
                previous = json.loads(legacy["payload"])
                if not previous.get("excluded_from_totals"):
                    previous["excluded_from_totals"] = True
                    db.execute("UPDATE events SET payload=? WHERE id=?", (json.dumps(previous), legacy["id"]))
                    self._summary_cache = None
        if not event.get("timestamp") and prior:
            clean["timestamp"] = json.loads(prior["payload"])["timestamp"]
        if clean["response_id"]:
            # Modern Codex logs have an exact response id. A managed log can
            # contribute even when the original proxy database is unavailable.
            managed = clean["source"] == "codex_session" and clean["provider_id"] == "agent_switch"
            if managed:
                clean["excluded_from_totals"] = False
            matches = db.execute("SELECT id,payload FROM events WHERE response_id = ? AND event_key != ?", (clean["response_id"], event_key)).fetchall()
            for row in matches:
                old = json.loads(row["payload"])
                same_provider = old.get("provider_id") == clean["provider_id"]
                if same_codex_response(clean, old):
                    _fill_usage_from_session(clean, old)
                    if not old.get("excluded_from_totals"):
                        old["excluded_from_totals"] = True
                        db.execute("UPDATE events SET payload=? WHERE id=?", (json.dumps(old), row["id"]))
                        self._summary_cache = None
                elif same_codex_response(old, clean) and not old.get("excluded_from_totals"):
                    if _fill_usage_from_session(old, clean):
                        db.execute("UPDATE events SET payload=? WHERE id=?", (json.dumps(old), row["id"]))
                        self._summary_cache = None
                    clean["excluded_from_totals"] = True
                elif clean["source"] == old["source"] and same_provider and not old.get("excluded_from_totals"):
                    clean["excluded_from_totals"] = True
        prices = event.get("prices")
        if not isinstance(prices, dict):
            found = db.execute("SELECT payload FROM prices WHERE provider_id = ?", (clean["provider_id"],)).fetchone()
            prices = json.loads(found[0]) if found else None
        pricing_event = dict(clean, configured_model=event.get("configured_model"))
        clean["estimate_usd"] = estimate_cost(pricing_event, prices)
        observed_model = clean.get("response_model")
        session_source = clean["source"] in ("codex_session", "antigravity_session")
        if session_source and not observed_model:
            observed_model = clean.get("request_model")
        model_rate_used = False
        if clean["estimate_usd"] is None and observed_model:
            model_rate = db.execute("SELECT payload FROM prices WHERE provider_id=?", ("model:" + observed_model,)).fetchone()
            if model_rate:
                clean["estimate_usd"] = estimate_cost(pricing_event, json.loads(model_rate[0]))
                model_rate_used = True
        if clean["estimate_usd"] is not None:
            clean["price_model"] = observed_model
            clean["price_source"] = ("api_equivalent_from_session_model" if session_source else
                                     "api_equivalent_from_returned_model" if model_rate_used else
                                     "user_configured_usd_per_million")
        if prior:
            old = json.loads(prior["payload"])
            if (old.get("estimate_usd") is not None and old.get("price_model") == observed_model
                    and all(old.get(k) == clean.get(k) for k in (*TOKEN_FIELDS, *TOKEN_DETAILS, "tool_pricing"))):
                for key in ("estimate_usd", "price_model", "price_source"):
                    clean[key] = old.get(key)
        encoded = json.dumps(clean, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        if prior and prior["payload"] == encoded:
            return {"id": prior["id"], "changed": False}
        self._summary_cache = None
        db.execute("""INSERT INTO events(event_key,timestamp,response_id,source,payload) VALUES (?,?,?,?,?)
                      ON CONFLICT(event_key) DO UPDATE SET timestamp=excluded.timestamp,
                      response_id=excluded.response_id,source=excluded.source,payload=excluded.payload""",
                   (event_key, clean["timestamp"], clean["response_id"], clean["source"], encoded))
        row = db.execute("SELECT id FROM events WHERE event_key=?", (event_key,)).fetchone()
        return {"id": row["id"], "changed": True}

    def list_events(self, limit=100):
        limit = max(1, min(int(limit), 1000))
        with self._connect() as db:
            rows = db.execute("""SELECT id,payload FROM events INDEXED BY events_time
                                 ORDER BY utc_micros(timestamp) DESC,id DESC LIMIT ?""", (limit,)).fetchall()
            apply = _price_view(db)
            return self._with_proxy_responses(db, [apply(dict(json.loads(row["payload"]), id=row["id"])) for row in rows])

    def search_events(self, query_string, *, provider_map=None):
        with self._connect() as db:
            apply = _price_view(db)
            page = query_events(db, query_string, apply, provider_map=provider_map)
            for event in page["events"]:
                apply(event)
            self._with_proxy_responses(db, page["events"], page["through"])
            return page

    def latest_model_proxy_event(self, provider_id, models):
        if isinstance(models, str):
            models = [models]
        slots = ','.join('?' for _ in models)
        with self._connect() as db:
            row = db.execute(f"""SELECT payload FROM events WHERE source='proxy'
                AND json_extract(payload, '$.provider_id')=?
                AND json_extract(payload, '$.forwarded_model') IN ({slots})
                ORDER BY timestamp DESC, id DESC LIMIT 1""", (provider_id, *models)).fetchone()
        if row is None:
            return None
        event = json.loads(row["payload"])
        fields = ("timestamp", "status", "http_status", "error_code", "forwarded_model", "response_model")
        if event.get("recovery_reason"):
            fields += ("recovery_reason",)
        return {key: event.get(key) for key in fields}

    @staticmethod
    def _with_proxy_responses(db, events, through=None):
        """Correlate old and new session records without changing source rows or counted usage."""
        sessions = [event for event in events if event.get("source") == "codex_session" and event.get("response_id")]
        ids = {event["response_id"] for event in sessions}
        if not ids:
            return events
        matches = {}
        placeholders = ",".join("?" for _ in ids)
        sql = f"SELECT response_id,payload FROM events WHERE response_id IN ({placeholders}) AND source='proxy'"
        params = tuple(ids)
        if through is not None:
            sql += " AND id <= ?"
            params += (through,)
        for row in db.execute(sql, params):
            matches.setdefault(row["response_id"], []).append(json.loads(row["payload"]))
        for event in sessions:
            observed = [proxy for proxy in matches.get(event["response_id"], ()) if same_codex_response(proxy, event)]
            if len(observed) != 1:
                continue
            proxy = observed[0]
            for key in ("response_model", "response_effort"):
                if not event.get(key) and proxy.get(key):
                    event[key] = proxy[key]
                    event[key + "_source"] = "matched_proxy_response"
            for key in ("http_status", "latency_ms"):
                if event.get(key) is None and proxy.get(key) is not None:
                    event[key] = proxy[key]
        return events

    def summary(self, *, provider_map=None):
        def empty():
            return dict(requests=0, successes=0, errors=0, incomplete=0, input_tokens=0,
                        cached_input_tokens=0, output_tokens=0, reasoning_tokens=0, cache_write_tokens=0,
                        estimated_cost_usd=0.0, unpriced_requests=0, unknown_usage_requests=0)
        pmap = {
            str(k): str(v).strip()
            for k, v in (provider_map or {}).items()
            if k and isinstance(v, str) and v.strip()
        }
        cache_key = tuple(sorted(pmap.items()))
        with self.lock, self._connect() as db:
            if self._summary_cache is not None and self._summary_cache[0] == cache_key:
                return self._summary_cache[1]
            result = empty()
            result.update(by_source={}, by_model={}, excluded_records=0)
            models: set[str] = set()
            providers_by_low: dict[str, str] = {}
            apply = _price_view(db)
            for row in db.execute("SELECT payload FROM events ORDER BY id"):
                item = json.loads(row[0])
                for field in MODEL_FIELDS:
                    if item.get(field):
                        cm = canonical_model_name(item[field])
                        if cm:
                            models.add(cm)
                is_excluded = bool(item.get("excluded_from_totals"))
                pid = item.get("provider_id")
                pname = item.get("provider_name")
                if not (is_excluded and pid == "agent_switch"):
                    acct = resolve_provider_account(pid, pname, pmap)
                    if acct:
                        low = acct.lower()
                        if low not in providers_by_low or (pid in pmap and providers_by_low[low] != pmap[pid]):
                            providers_by_low[low] = acct
                if is_excluded:
                    result["excluded_records"] += 1
                    continue
                apply(item)
                source = result["by_source"].setdefault(item["source"], empty())
                model_name = observed_model(item)
                model = result["by_model"].setdefault(model_name or "unknown", empty())
                for group in (result, source, model):
                    group["requests"] += 1
                    group[{"success": "successes", "error": "errors", "incomplete": "incomplete"}[item["status"]]] += 1
                    for key in TOKEN_FIELDS:
                        group[key] += item.get(key) or 0
                    if item.get("input_tokens") is None or item.get("output_tokens") is None:
                        group["unknown_usage_requests"] += 1
                    cost = item.get("estimate_usd")
                    if cost is None:
                        group["unpriced_requests"] += 1
                    else:
                        group["estimated_cost_usd"] = round(group["estimated_cost_usd"] + cost, 12)
            providers = {label: label for label in providers_by_low.values()}
            result["filter_options"] = {"models": sorted(models), "providers": providers}
            self._summary_cache = (cache_key, result)
            return result

    def _cursor(self, path):
        with self._connect() as db:
            row = db.execute("SELECT payload FROM cursors WHERE path=?", (str(path),)).fetchone()
        return json.loads(row[0]) if row else {}

    def _save_cursor(self, path, value):
        with self._connect() as db:
            db.execute("INSERT OR REPLACE INTO cursors VALUES (?,?)", (str(path), json.dumps(value)))

    @staticmethod
    def _files(path, pattern):
        path = Path(path).expanduser().resolve()
        if not path.exists():
            raise ValueError("日志路径不存在。")
        if path.is_file():
            if path.suffix.lower() != ".jsonl":
                raise ValueError("请选择 JSONL 日志或日志目录。")
            return [path]
        return sorted(path.rglob(pattern))

    def import_codex(self, path: Path, *, stop=None):
        from .codex_history import iter_codex_batches

        path = Path(path).expanduser().resolve()
        if path.is_dir():
            files = sorted(file for file in path.rglob("*.jsonl*") if file.name.endswith((".jsonl", ".jsonl.zst")))
        elif path.is_file() and path.name.endswith((".jsonl", ".jsonl.zst")):
            files = [path]
        else:
            raise ValueError("请选择存在的 Codex 日志目录、JSONL 或 JSONL.ZST 文件。")
        result = dict(files=0, imported=0, skipped=0, malformed=0, pending=False)
        for file in files:
            if stop and stop.is_set():
                break
            with self.import_lock:
                result["files"] += 1
                for events, cursor, stats in iter_codex_batches(file, self._cursor(file)):
                    if stop and stop.is_set():
                        return result
                    with self.lock, self._connect() as db:
                        # Old versions also counted replayed snapshots embedded in forks.
                        for old_key in stats.get("excluded_legacy_keys", ()):
                            changed = db.execute("""UPDATE events
                                SET payload=json_set(payload, '$.excluded_from_totals', json('true'))
                                WHERE event_key=? AND NOT json_extract(payload, '$.excluded_from_totals')""",
                                                 (old_key,)).rowcount
                            if changed:
                                self._summary_cache = None
                        for event in events:
                            changed = self._record(db, event)["changed"]
                            result["imported" if changed else "skipped"] += 1
                        db.execute("INSERT OR REPLACE INTO cursors VALUES (?,?)", (str(file), json.dumps(cursor)))
                    result["skipped"] += stats["skipped"]
                    result["malformed"] += stats["malformed"]
                    result["pending"] |= stats["pending"] and not stats["more"]
        return result

    def import_antigravity(self, path: Path):
        """Import documented/exported planner counters; do not decode private conversation DBs."""
        result = dict(files=0, imported=0, skipped=0, malformed=0, pending=False)
        with self.import_lock:
            for file in self._files(path, "transcript_full.jsonl"):
                result["files"] += 1
                stat = file.stat()
                cur = self._cursor(file)
                if cur.get("size") == stat.st_size and cur.get("mtime") == stat.st_mtime_ns:
                    continue
                session = file.parent.parent.parent.name if file.parent.name == "logs" else file.stem
                key = hashlib.sha256(str(file).encode()).hexdigest()
                partial = False
                with file.open("rb") as stream:
                    for line in stream:
                        if len(line) > 8 * 1024 * 1024:
                            result["malformed"] += 1
                            continue
                        if not line.endswith(b"\n"):
                            partial = True
                            result["pending"] = True
                            break
                        try:
                            item = json.loads(line)
                        except (ValueError, UnicodeDecodeError):
                            result["malformed"] += 1
                            continue
                        if not isinstance(item, dict) or item.get("type") != "PLANNER_RESPONSE" or item.get("status") != "DONE":
                            continue
                        step = count(item.get("step_index"))
                        if step is None:
                            result["malformed"] += 1
                            continue
                        fresh, cached, writes = (count(item.get(k)) for k in ("input_tokens", "cache_read_tokens", "cache_write_tokens"))
                        total_input = fresh + (cached or 0) + (writes or 0) if fresh is not None else None
                        timestamp = item.get("timestamp") or item.get("start_time")
                        if not isinstance(timestamp, str):
                            timestamp = None
                        record = dict(event_key=f"agy:{key}:{step}", timestamp=timestamp, source="antigravity_session",
                                      session_id=session, input_tokens=total_input, cached_input_tokens=cached,
                                      cache_write_tokens=writes, output_tokens=count(item.get("output_tokens")),
                                      reasoning_tokens=count(item.get("reasoning_tokens")), response_model=item.get("model"),
                                      response_effort=item.get("reasoning_effort") or item.get("thinking_level"),
                                      status="success", usage_source="antigravity_export", model_source="exported_model",
                                      effort_source="exported_field", input_token_semantics="fresh_plus_cache",
                                      timestamp_source="exported_timestamp" if timestamp else "first_import_time")
                        changed = self.record(record)["changed"]
                        result["imported" if changed else "skipped"] += 1
                if not partial:
                    self._save_cursor(file, dict(size=stat.st_size, mtime=stat.st_mtime_ns))
        return result
