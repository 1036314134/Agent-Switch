"""Public standard API text-token rates, in USD per million tokens."""

from datetime import datetime, timezone


VERIFIED = "2026-11-27"
OPENAI = "https://developers.openai.com/api/docs/pricing"
GOOGLE = "https://aistudio.google.com/docs/pricing"
ANYROUTER = "https://anyrouter.top/pricing"


def rates(input_rate, cached, output, write30=None, write12=None):
    return dict(input=input_rate, cached_input=cached, output=output,
                write_30m=write30, write_12h=write12)


def openai(model, inp, cached, out, *, long=True, writes=True):
    short = rates(inp, cached, out, inp * 1.25 if writes else None, inp * 2.5 if writes else None)
    extended = rates(inp * 2, cached * 2 if cached is not None else None, out * 1.5,
                     inp * 2.5 if writes else None, inp * 5 if writes else None) if long else None
    return dict(model=model, vendor="OpenAI", source=OPENAI, short=short, long=extended,
                threshold=272000 if long else None)


def gemini(model, short, *, long=None, threshold=None, next_rates=None, effective=None):
    return dict(model=model, vendor="Google", source=GOOGLE + "#" + model, short=short,
                long=long, threshold=threshold, next_rates=next_rates, effective=effective)


CATALOG = {item["model"]: item for item in (
    openai("gpt-6.2-astra", 8, .4, 40), openai("gpt-6.2-sol", 2, .1, 10),
    openai("gpt-6-astra", 10, 1, 50), openai("gpt-6.1-sol", 2, .1, 10),
    openai("gpt-6.1-terra", 1, .05, 5), openai("gpt-6-sol", 2, .2, 10),
    openai("gpt-6-luna", .1, .01, .5),
    openai("gpt-5.5", 5, .5, 30, writes=False),
    openai("gpt-5.4", 2.5, .25, 15, writes=False),
    openai("gpt-5.4-mini", .75, .075, 4.5, long=False, writes=False),
    openai("gpt-5.4-nano", .2, .02, 1.25, long=False, writes=False),
    openai("gpt-5.2", 1.75, .175, 14, long=False, writes=False),
    gemini("gemini-4-neon", rates(3, .15, 15)),
    gemini("gemini-4-carbon", rates(2, .1, 10), next_rates=rates(4, .2, 20), effective="2026-12-01"),
    gemini("gemini-3.1-pro-preview", rates(2, .2, 12), long=rates(4, .4, 18), threshold=200000),
)}

# Public default group, model ratio 1 (Neon) or 2 (Carbon), completion ratio 5.
# The public listing does not disclose a separate cached-token rate for either ID.
ANYROUTER_DEFAULT = {"gemini-4-neon": rates(2, None, 10), "gemini-4-carbon": rates(4, None, 20)}


def observed_model(event):
    return event.get("response_model") or (event.get("request_model")
            if event.get("source") in ("codex_session", "antigravity_session") else None)


def billable_input(event):
    """Gemini reports tool prompts separately. Stored input includes them once."""
    inp, tools = event.get("input_tokens"), event.get("tool_input_tokens")
    if not tools:
        return inp, ""
    if type(tools) is not int or type(inp) is not int or not 0 <= tools <= inp:
        return None, "工具输入 Token 与输入总量不一致。"
    if event.get("pricing_origin") == "anyrouter.top":
        return None, "AnyRouter 未公布工具输入 Token 的结算方式。"
    if event.get("tool_pricing") == "retrieval":
        return inp, "已按输入单价计入 URL 或文件检索的工具 Token。"
    if event.get("tool_pricing") == "search":
        return inp - tools, "已排除 Google Search 检索内容，搜索服务费另计。"
    return None, "工具输入 Token 的来源混合或未知，无法确定应计费的数量。"


def official_estimate(event, model):
    """Return the estimate and a reader-facing basis, using exact model IDs."""
    if event.get("status") != "success":
        return None, "调用未成功完成。"
    if not model:
        return None, "缺少可核对的返回模型或会话模型。"
    entry = CATALOG.get(model)
    if not entry:
        return None, "该模型 ID 未匹配公开价目表，可填写服务商或模型单价。"
    inp, cached, out = (event.get(k) for k in ("input_tokens", "cached_input_tokens", "output_tokens"))
    if any(type(n) is not int or n < 0 for n in (inp, cached, out)):
        return None, "缺少输入、缓存读取或输出 Token 数。"
    billed, tool_note = billable_input(event)
    if billed is None:
        return None, tool_note
    if entry["threshold"] and billed <= entry["threshold"] < inp:
        return None, "工具输入跨过长上下文阈值，无法确定对应的计费档。"
    tier = entry["short"]
    basis = entry["vendor"] + " 标准 API 等价估价"
    relay_rate = ANYROUTER_DEFAULT.get(model) if event.get("pricing_origin") == "anyrouter.top" else None
    if relay_rate:
        tier, basis = relay_rate, "AnyRouter 公开默认分组等价估价"
        if cached or event.get("cache_write_tokens"):
            return None, "AnyRouter 默认分组未公开该模型的缓存单价。"
    elif entry["threshold"] and inp > entry["threshold"]:
        tier = entry["long"]
        basis += "（长上下文）"
    elif entry.get("effective"):
        try:
            stamp = datetime.fromisoformat(event["timestamp"])
            if stamp.utcoffset() is None or event.get("timestamp_source") == "first_import_time":
                raise ValueError()
            if stamp.astimezone(timezone.utc).date().isoformat() >= entry["effective"]:
                tier = entry["next_rates"]
        except (KeyError, ValueError, TypeError, OverflowError):
            return None, "缺少可用于选择当期费率的调用时间。"
    writes = event.get("cache_write_tokens")
    if writes is None and tier["write_30m"] is not None:
        return None, "该模型区分普通输入和缓存写入，记录缺少缓存写入总数。"
    writes = 0 if writes is None else writes
    if type(writes) is not int or writes < 0 or cached + writes > billed:
        return None, "缓存读取和写入计数与输入总量不一致。"
    short, extended = event.get("cache_write_30m_tokens"), event.get("cache_write_12h_tokens")
    if writes:
        if (type(short) is not int or type(extended) is not int or min(short, extended) < 0
                or short + extended != writes or tier["write_30m"] is None):
            return None, "缺少可核对的 30 分钟、12 小时缓存写入计数或对应单价。"
    elif short or extended:
        return None, "缓存写入分项与总数不一致。"
    total = (billed - cached - writes) * tier["input"] + out * tier["output"]
    if cached:
        total += cached * tier["cached_input"]
    if writes:
        total += short * tier["write_30m"] + extended * tier["write_12h"]
    return round(total / 1_000_000, 12), basis + ("。" + tool_note if tool_note else "")
