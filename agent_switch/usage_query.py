"""Read and filter historical usage using one consistent SQLite snapshot per page."""

import json
from datetime import date, datetime, timedelta, timezone
import re
from urllib.parse import parse_qs
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


MODEL_FIELDS = ("request_model", "forwarded_model", "response_model")
SEARCH_FIELDS = (
    *MODEL_FIELDS, "provider_name", "provider_id",
    "requested_effort", "response_effort", "session_id", "role", "request_id", "response_id",
)
EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
MICROSECOND = timedelta(microseconds=1)
HOUR_US = 3_600_000_000
_EFFORT_SUFFIX_RE = re.compile(
    r"(?:-(?:tiered))?-(?:none|minimal|low|medium|high|xhigh|max|ultra|thinking|nothinking)$",
    re.IGNORECASE,
)


def canonical_model_name(model):
    """Normalize model IDs for filtering by stripping route prefixes and trailing thinking-effort suffixes."""
    if not isinstance(model, str):
        return None
    cleaned = model.strip()
    if not cleaned:
        return None
    if "/" in cleaned:
        tail = cleaned.rsplit("/", 1)[-1].strip()
        if tail:
            cleaned = tail
    base = _EFFORT_SUFFIX_RE.sub("", cleaned)
    return base or cleaned


def resolve_provider_account(provider_id, provider_name, provider_map=None):
    """Resolve an event's unified provider/public-site account display name."""
    pid = provider_id.strip() if isinstance(provider_id, str) else ""
    pname = provider_name.strip() if isinstance(provider_name, str) else ""
    mapped = (provider_map.get(pid) or "").strip() if (pid and isinstance(provider_map, dict)) else ""
    resolved = mapped or pname or pid
    return resolved if resolved else None


def provider_filter_key(provider_id, name):
    """Keep name-only records distinct from provider IDs, including IDs with reserved prefixes."""
    if provider_id:
        return "id:" + provider_id if provider_id.startswith(("id:", "name:")) else provider_id
    return "name:" + name if name else None


def same_codex_response(proxy, session):
    if proxy.get("source") != "proxy" or session.get("source") != "codex_session":
        return False
    if not proxy.get("response_id") or proxy["response_id"] != session.get("response_id"):
        return False
    if (proxy.get("session_id") and session.get("session_id")
            and proxy["session_id"] != session["session_id"]):
        return False
    provider = session.get("provider_id")
    return (proxy.get("protocol") in (None, "openai") and bool(provider)
            and provider in ("agent_switch", "custom", proxy.get("provider_id")))


def utc_microseconds(value, *, require_offset=False):
    """Use integer instants so fractional timestamps don't round into the next day."""
    try:
        stamp = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    if stamp.tzinfo is None:
        if require_offset:
            return None
        # Historical unzoned timestamps use the same UTC convention as SQLite.
        stamp = stamp.replace(tzinfo=timezone.utc)
    return (stamp - EPOCH) // MICROSECOND


def _integer(value, minimum, maximum):
    if not (value.isascii() and value.isdecimal() and len(value) <= 19):
        raise ValueError("分页参数无效。")
    parsed = int(value)
    if not minimum <= parsed <= maximum:
        raise ValueError("分页参数超出范围。")
    return parsed


def _token_trend(db, where, values, zone, bounds):
    """Sum included events before pagination. Calendar days use the display timezone."""
    hourly = bounds and bounds[1] - bounds[0] <= 25 * HOUR_US

    def local(instant):
        value = EPOCH + instant * MICROSECOND
        try:
            return value.astimezone(zone)
        except OverflowError:  # Extreme ISO years can fall outside datetime in this zone.
            return value

    if hourly:
        first_local = local(bounds[0]).replace(minute=0, second=0, microsecond=0)
        origin = (first_local - EPOCH) // MICROSECOND

    def bucket(instant):
        if instant is None:
            return None
        return (instant - origin) // HOUR_US if hourly else local(instant).date().toordinal()

    db.create_function("token_bucket", 1, bucket, deterministic=True)
    stats = db.execute("""
        SELECT token_bucket(utc_micros(timestamp)) AS bucket,
               COUNT(*) AS requests, COUNT(input) AS input_reports, COUNT(output) AS output_reports,
               COALESCE(SUM(input), 0) AS input_tokens, COALESCE(SUM(output), 0) AS output_tokens,
               COUNT(*) FILTER (WHERE input IS NULL OR output IS NULL) AS partial
        FROM (SELECT timestamp, json_extract(payload, '$.input_tokens') AS input,
                     json_extract(payload, '$.output_tokens') AS output
              FROM events""" + where + """ AND NOT COALESCE(json_extract(payload, '$.excluded_from_totals'), 0))
        GROUP BY bucket""", values).fetchall()
    timed = {r["bucket"]: r for r in stats if r["bucket"] is not None}
    missing_time = sum(r["requests"] for r in stats if r["bucket"] is None)
    trend = {"unit": "hour" if hourly else "day", "buckets": [], "missing_time": missing_time,
             "known_fields": sum(r["input_reports"] + r["output_reports"] for r in timed.values()),
             "partial": sum(r["partial"] for r in timed.values())}
    if not timed:
        return trend
    low, high = (bucket(bounds[0]), bucket(bounds[1] - 1)) if bounds else (min(timed), max(timed))

    def period(key):
        if hourly:
            return key
        d = date.fromordinal(key)
        if trend["unit"] == "month":
            return (d.year - 1) * 12 + d.month - 1
        if trend["unit"] == "year":
            return (d.year - 1) // year_step
        return key

    year_step = 1
    if not hourly and high - low > 62:
        years = date.fromordinal(high).year - date.fromordinal(low).year
        trend["unit"] = "year" if years >= 5 else "month"
        year_step = max(1, (years + 60) // 60)
    low, high = period(low), period(high)
    for key in range(low, high + 1):
        if hourly:
            label = local(origin + key * HOUR_US).isoformat(timespec="minutes")
        elif trend["unit"] == "day":
            label = date.fromordinal(key).isoformat()
        elif trend["unit"] == "month":
            label = f"{key // 12 + 1:04}-{key % 12 + 1:02}"
        else:
            first_year = key * year_step + 1
            label = str(first_year) if year_step == 1 else f"{first_year}–{min(9999, first_year + year_step - 1)}"
        trend["buckets"].append({"period": label, "input_tokens": 0, "output_tokens": 0, "requests": 0,
                                 "input_reports": 0, "output_reports": 0, "partial": 0})
    for key, row in timed.items():
        point = trend["buckets"][period(key) - low]
        for field in ("input_tokens", "output_tokens", "requests", "input_reports", "output_reports", "partial"):
            point[field] += row[field]
    return trend


def query_events(db, query_string, price_view=None, provider_map=None):
    db.create_function("reference_cost", 1,
                       (lambda payload: price_view(json.loads(payload))["estimate_usd"]) if price_view else (lambda _: None),
                       deterministic=True)
    fields = parse_qs(query_string, keep_blank_values=True, max_num_fields=8192)
    filters = {key: [v for v in fields.pop(key, ()) if v] for key in ("source", "status", "model", "provider")}
    scalar_fields = {"q", "page", "size", "through", "from", "to", "trend_zone"}
    if fields.keys() - scalar_fields or any(len(v) != 1 for v in fields.values()):
        raise ValueError("查询参数无效。")
    params = {key: values[0] for key, values in fields.items()}
    query = params.get("q", "").strip()
    provider_raw_vals, provider_acct_lowers = [], []
    for provider in filters["provider"]:
        name_only = provider.startswith("name:")
        value = provider.removeprefix("name:" if name_only else "id:").strip()
        if not 1 <= len(value) <= 300:
            raise ValueError("筛选条件无效。")
        if not name_only:
            provider_raw_vals.append(value)
        provider_acct_lowers.append(value.lower())
    if (len(query) > 200 or any(len(v) > 300 for v in filters["model"])
            or set(filters["source"]) - {"proxy", "subagent", "codex_session", "antigravity_session"}
            or set(filters["status"]) - {"success", "error", "incomplete"}):
        raise ValueError("筛选条件无效。")
    page = _integer(params.get("page", "1"), 1, 2**31 - 1)
    size = _integer(params.get("size", "50"), 1, 200)
    zone = None
    if "trend_zone" in params:
        try:
            zone = ZoneInfo(params["trend_zone"])
        except (ValueError, ZoneInfoNotFoundError, OSError):
            raise ValueError("无法识别趋势图使用的时区。") from None
    date_filtered = "from" in params or "to" in params
    if date_filtered:
        start = utc_microseconds(params.get("from"), require_offset=True)
        end = utc_microseconds(params.get("to"), require_offset=True)
        if start is None or end is None or start >= end:
            raise ValueError("请提供带时区的起止时间，结束时间须晚于开始时间。")
    # Keep pages stable when a background import inserts old or new requests.
    db.execute("BEGIN")
    through = (_integer(params["through"], 0, 2**63 - 1) if "through" in params
               else db.execute("SELECT COALESCE(MAX(id), 0) FROM events").fetchone()[0])
    conditions = ["id <= :through"]
    values = {"through": through}
    if date_filtered:
        # The timestamp index can prune whole dates even when offsets differ. Keep
        # older compact ISO timestamps searchable by falling back to exact conversion.
        noncalendar = db.execute("SELECT 1 FROM events WHERE timestamp NOT GLOB '????-??-??*' LIMIT 1").fetchone()
        if not noncalendar:
            conditions.append("timestamp >= COALESCE(date(:from_time, '-2 days'), '') "
                              "AND timestamp < COALESCE(date(:to_time, '+2 days'), '~')")
            values.update(from_time=params["from"], to_time=params["to"])
        # BETWEEN evaluates the timestamp conversion once. Instants are integral microseconds.
        conditions.append("utc_micros(timestamp) BETWEEN :start AND :last")
        values.update(start=start, last=end - 1)
    # One bound JSON array per selection keeps the SQL size independent of the number of choices.
    for key, column in (("source", "source"), ("status", "json_extract(payload, '$.status')")):
        if filters[key]:
            conditions.append(f"{column} IN (SELECT value FROM json_each(:{key}))")
            values[key] = json.dumps(filters[key])
    if provider_acct_lowers:
        pmap = dict(provider_map) if isinstance(provider_map, dict) else {}
        db.create_function(
            "provider_acct_lower",
            2,
            lambda pid, pname: (acct.lower() if (acct := resolve_provider_account(pid, pname, pmap)) else None),
            deterministic=True,
        )
        provider_parts = [
            "provider_acct_lower(json_extract(payload, '$.provider_id'), json_extract(payload, '$.provider_name')) "
            "IN (SELECT value FROM json_each(:provider_accts))"
        ]
        values["provider_accts"] = json.dumps(list(dict.fromkeys(provider_acct_lowers)))
        if provider_raw_vals:
            provider_parts.append("json_extract(payload, '$.provider_id') IN (SELECT value FROM json_each(:provider_ids))")
            values["provider_ids"] = json.dumps(list(dict.fromkeys(provider_raw_vals)))
        conditions.append("(" + " OR ".join(provider_parts) + ")")
    if filters["model"]:
        # Match by canonical model name (ignoring trailing thinking-effort suffixes and route prefixes).
        db.create_function("canonical_model", 1, canonical_model_name, deterministic=True)
        db.create_function("same_codex_response", 2, lambda p, s: same_codex_response(json.loads(p), json.loads(s)),
                           deterministic=True)
        norm_models = list(dict.fromkeys(
            cm for m in filters["model"] if (cm := canonical_model_name(m))
        ))
        selected = "(SELECT value FROM json_each(:models))"
        direct = " OR ".join(f"canonical_model(json_extract(payload, '$.{field}')) IN {selected}" for field in MODEL_FIELDS)
        conditions.append(f"""({direct} OR (
            source = 'codex_session' AND response_id IS NOT NULL
            AND NULLIF(json_extract(payload, '$.response_model'), '') IS NULL
            AND canonical_model((SELECT MAX(json_extract(proxy.payload, '$.response_model')) FROM events AS proxy
                 WHERE proxy.response_id = events.response_id AND proxy.source = 'proxy'
                   AND proxy.id <= :through AND same_codex_response(proxy.payload, events.payload)
                 HAVING COUNT(*) = 1)) IN {selected}))""")
        values["models"] = json.dumps(norm_models)
    if query:
        conditions.append("(" + " OR ".join(
            f"instr(lower(json_extract(payload, '$.{field}')), lower(:term)) > 0"
            for field in SEARCH_FIELDS
        ) + ")")
        values["term"] = query
    where = " WHERE " + " AND ".join(conditions)
    summary = None
    if date_filtered or any(filters.values()) or query or "through" in params:
        # Excluded observations stay searchable and visible, just as in the full ledger.
        aggregate = db.execute("""
            SELECT COUNT(*) AS total, COUNT(*) FILTER (WHERE included) AS requests,
                   COUNT(*) FILTER (WHERE included AND status = 'success') AS successes,
                   COUNT(*) FILTER (WHERE included AND status = 'error') AS errors,
                   COALESCE(SUM(input_tokens) FILTER (WHERE included), 0) AS input_tokens,
                   COALESCE(SUM(cached_input_tokens) FILTER (WHERE included), 0) AS cached_input_tokens,
                   COALESCE(SUM(output_tokens) FILTER (WHERE included), 0) AS output_tokens,
                   COALESCE(SUM(reasoning_tokens) FILTER (WHERE included), 0) AS reasoning_tokens,
                   COALESCE(SUM(cost) FILTER (WHERE included), 0) AS estimated_cost_usd,
                   COUNT(*) FILTER (WHERE included AND cost IS NULL) AS unpriced_requests
            FROM (SELECT NOT COALESCE(json_extract(payload, '$.excluded_from_totals'), 0) AS included,
                         json_extract(payload, '$.status') AS status,
                         json_extract(payload, '$.input_tokens') AS input_tokens,
                         json_extract(payload, '$.cached_input_tokens') AS cached_input_tokens,
                         json_extract(payload, '$.output_tokens') AS output_tokens,
                         json_extract(payload, '$.reasoning_tokens') AS reasoning_tokens,
                         COALESCE(json_extract(payload, '$.estimate_usd'), reference_cost(payload)) AS cost
                  FROM events""" + where + ")", values).fetchone()
        summary = dict(aggregate)
        total = summary.pop("total")
    else:
        total = db.execute("SELECT COUNT(*) FROM events" + where, values).fetchone()[0]
    pages = max(1, (total + size - 1) // size)
    page = min(page, pages)
    values.update(size=size, offset=(page - 1) * size)
    rows = db.execute("SELECT id, payload FROM events" + where +
                      " ORDER BY utc_micros(timestamp) DESC, id DESC LIMIT :size OFFSET :offset", values)
    result = {"events": [dict(json.loads(row["payload"]), id=row["id"]) for row in rows],
            "page": page, "pages": pages, "size": size, "total": total, "through": through,
            "summary": summary}
    if zone is not None:
        result["trend"] = _token_trend(db, where, values, zone, (start, end) if date_filtered else None)
    return result
