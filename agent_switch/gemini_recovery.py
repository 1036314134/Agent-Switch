"""One buffered Gemini fallback for a native tool stream that produced no answer."""

import http.client
import json
import urllib.error

from .proxy import StreamMetadata, _gemini_error_body, _gemini_sse_frames, gemini_json_events, gemini_stream_chunks


MAX_PENDING_BYTES = 256 * 1024
MAX_PENDING_FRAMES = 256


def _ratings_clear(ratings):
    if not isinstance(ratings, list):
        return False
    for rating in ratings:
        if not isinstance(rating, dict) or rating.get("blocked", False) is not False:
            return False
        if rating.keys() - {"category", "probability", "severity", "probabilityScore", "severityScore", "blocked"}:
            return False
        if any(not isinstance(rating[key], str) for key in ("category", "probability", "severity") if key in rating):
            return False
        for key in ("probabilityScore", "severityScore"):
            if key in rating and (type(rating[key]) not in (int, float) or not 0 <= rating[key] <= 1):
                return False
    return True


def _only_thoughts(candidate):
    if not isinstance(candidate, dict) or candidate.keys() - {"index", "content", "finishReason", "safetyRatings"}:
        return False
    if "index" in candidate and (type(candidate["index"]) is not int or candidate["index"] != 0):
        return False
    if not _ratings_clear(candidate.get("safetyRatings", [])):
        return False
    if candidate.get("finishReason", "") not in ("", "STOP", "FINISH_REASON_UNSPECIFIED"):
        return False
    content = candidate.get("content", {})
    if not isinstance(content, dict) or content.keys() - {"role", "parts"} or content.get("role", "model") != "model":
        return False
    parts = content.get("parts", [])
    if not isinstance(parts, list):
        return False
    for part in parts:
        if not isinstance(part, dict) or part.keys() - {"text", "thought", "thoughtSignature"}:
            return False
        text = part.get("text", "")
        if not isinstance(text, str) or not isinstance(part.get("thought", False), bool):
            return False
        if not isinstance(part.get("thoughtSignature", ""), str) or (text.strip() and not part.get("thought")):
            return False
    return True


def _can_discard(frame):
    lines = [line for line in frame.splitlines() if line and not line.startswith(b":")]
    if not lines:
        return True
    if any(not line.startswith(b"data:") for line in lines):
        return False
    try:
        obj = json.loads(b"\n".join(line[5:].lstrip(b" ") for line in lines), object_pairs_hook=_unique_fields)
    except (ValueError, UnicodeDecodeError, RecursionError):
        return False
    if not isinstance(obj, dict) or not obj or obj.keys() - {
        "candidates", "usageMetadata", "responseId", "modelVersion", "createTime", "promptFeedback",
    }:
        return False
    if "usageMetadata" in obj and not isinstance(obj["usageMetadata"], dict):
        return False
    feedback = obj.get("promptFeedback", {})
    if not isinstance(feedback, dict) or feedback.keys() - {"safetyRatings"}:
        return False
    if not _ratings_clear(feedback.get("safetyRatings", [])):
        return False
    if any(not isinstance(obj[key], str) for key in ("responseId", "modelVersion", "createTime") if key in obj):
        return False
    candidates = obj.get("candidates", [])
    return isinstance(candidates, list) and len(candidates) <= 1 and all(_only_thoughts(c) for c in candidates)


def _unique_fields(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("ambiguous JSON field")
    return obj


class _RetryWindow:
    def __init__(self):
        self.open = True

    def inspect(self, chunks):
        source = iter(chunks)

        def pending_reads():
            tail = b""
            try:
                while self.open:
                    chunk = next(source, None)
                    if chunk is None:
                        return
                    tail = (tail + chunk[-4:])[-4:]
                    yield chunk
            except (OSError, http.client.HTTPException, ValueError) as exc:
                # A torn, uninspected event may already contain a function call.
                if getattr(exc, "partial", b"") or (tail and not tail.endswith((b"\n\n", b"\r\r", b"\r\n\r\n"))):
                    self.open = False
                raise

        for frame, inspectable, _ in _gemini_sse_frames(pending_reads()):
            if self.open:
                self.open = inspectable and len(frame) <= MAX_PENDING_BYTES and _can_discard(frame)
            yield frame
        # The frame inspector has drained all bytes it read. Subsequent blocks
        # now go straight to the normal stream validator.
        yield from source


def _fallback_error(observed, code, reason):
    observed.failed = observed.terminal = True
    observed.values.update(http_status=code, error_code=reason)
    observed.gemini_stream_error = f"上游 Gemini 单次恢复请求失败（HTTP {code}）。"
    return b"data: " + _gemini_error_body(code, observed.gemini_stream_error) + b"\n\n"


def _generate_once(generate, observed):
    try:
        with generate() as response:
            code = response.status
            if not 200 <= code < 300:
                yield _fallback_error(observed, code if 400 <= code < 600 else 502, "upstream_http_error")
                return
            media_type = response.headers.get("Content-Type", "").partition(";")[0].strip().lower()
            if (media_type != "application/json" and not media_type.endswith("+json")
                    or response.headers.get("Content-Encoding", "identity").lower() not in ("", "identity")):
                yield _fallback_error(observed, 502, "upstream_non_gemini_response")
                return
            events = gemini_json_events(response)
        yield from gemini_stream_chunks(events, observed)
    except urllib.error.HTTPError as exc:
        exc.close()
        yield _fallback_error(observed, exc.code if 400 <= exc.code < 600 else 502, "upstream_http_error")
    except (OSError, http.client.HTTPException, ValueError, RuntimeError):
        yield _fallback_error(observed, 502, "upstream_recovery_failed")


def recover_gemini_stream(chunks, observed, generate):
    """Validate the stream, calling generate() once only for an unpublished empty attempt.

    The caller selects an eligible provider and binds its original model, headers
    and request bytes into generate(). The callback returns an open HTTP response.
    """
    window = _RetryWindow()
    pending = []
    size = 0
    stream = gemini_stream_chunks(window.inspect(chunks), observed)
    for frame in stream:
        if (window.open and not observed.gemini_output and not observed.failed and observed.gemini_stream_error
                and observed.values.get("error_code") in ("upstream_empty_gemini_output", "transport_interrupted")):
            pending.clear()
            stream.close()
            # None of this attempt's events escaped. Keep only the replacement's
            # model, counters, stop reason and signatures in the delivered response.
            reason = observed.values["error_code"]
            StreamMetadata.__init__(observed, "gemini", True)
            observed.values["recovery_reason"] = reason
            yield from _generate_once(generate, observed)
            return
        size += len(frame)
        if (window.open and not observed.gemini_output and not observed.terminal and not observed.incomplete
                and size <= MAX_PENDING_BYTES and len(pending) < MAX_PENDING_FRAMES):
            pending.append(frame)
            continue
        window.open = False
        yield from pending
        pending.clear()
        yield frame
        yield from stream
        return
    yield from pending
