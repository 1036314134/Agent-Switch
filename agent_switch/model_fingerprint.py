"""Offline candidate ranking using Agent Switch's own estimator on Dubias samples."""

from functools import lru_cache
import json
import math
from pathlib import Path
import re

from .usage_query import canonical_model_name


_DATA = Path(__file__).with_name("fingerprint_data") / "dubias.json"
_BANK = "Dubias c45b73c · Agent Switch v1"
_SEPARATORS = re.compile(r"[\s,，、;；]+")


@lru_cache(maxsize=1)
def _bank():
    return json.loads(_DATA.read_bytes())


def challenges() -> list[str]:
    return [item["prompt"] for item in _bank()["queries"]]


def _parse(text, expected):
    """Accept normal counting slips, but never join disjoint runs or salvage prose."""
    if not isinstance(text, str) or not 0 < len(text) <= 8192:
        return None
    text = text.strip()
    if text.startswith("```") and text.endswith("```"):
        text = text[3:-3].removeprefix("json").strip()
    if text.startswith("[") and text.endswith("]"):
        text = text[1:-1].strip()
    words = _SEPARATORS.split(text)
    if not 0.9 * expected <= len(words) <= 2 * expected:
        return None
    if any(len(word) > 3 or not word.isascii() or not word.isdecimal() for word in words):
        return None
    numbers = [n for n in map(int, words) if 1 <= n <= 355]
    if len(numbers) < 0.99 * len(words):
        return None
    numbers = numbers[:expected]
    # Reject counters, short cycles and very low-diversity replies.
    if len(set(numbers)) < len(numbers) / 4 or len(set(zip(numbers, numbers[1:]))) < len(numbers) * 0.8:
        return None
    if len({a - b for a, b in zip(numbers, numbers[1:])}) < 30:
        return None
    return numbers


def _histogram(values, size):
    counts = [0] * size
    for value in values:
        counts[value] += 1
    return [count / len(values) for count in counts]


def _features(numbers):
    """Frequency, positional preferences, final digits, jumps and repetition rate."""
    ids = [n - 1 for n in numbers]
    return [
        _histogram(ids, 355),
        _histogram(ids[:24], 355),
        _histogram(ids[:3], 355),
        _histogram([n % 10 for n in numbers], 10),
        _histogram([abs(a - b) // 10 for a, b in zip(ids, ids[1:])], 36),
        [len(set(ids)) / len(ids)],
    ]


def _mean(rows):
    return [sum(column) / len(rows) for column in zip(*rows)]


def _vector(features, center):
    # Center each block on the cross-model average and limit the influence of
    # common first choices. Apply the same transform during enrollment and use.
    vector = []
    for block, baseline, weight in zip(features, center, (3, 3, 2, 1, 1, 1), strict=True):
        residuals = [x - mean for x, mean in zip(block, baseline, strict=True)]
        scale = math.sqrt(weight) / max(math.hypot(*residuals), 1e-8)
        vector.extend(x * scale for x in residuals)
    norm = math.hypot(*vector)
    return [x / norm for x in vector]


def _identity(model):
    name = (canonical_model_name(model) or "").lower()
    name = re.sub(r"-(?:20\d\d-?\d\d-?\d\d)$", "", name)
    return re.sub(r"^(claude-[a-z]+-\d+)-(\d+)$", r"\1.\2", name)


def _rank(groups, bank):
    vector = _vector([_mean(rows) for rows in zip(*groups)], bank["center"])
    scores = [(math.fsum(x * y for x, y in zip(vector, ref, strict=True)), model)
              for model, ref in bank["models"].items()]
    return sorted(scores, reverse=True)


def _consistent(features, model, bank):
    # A pooled result must not conceal a strongly conflicting individual reply.
    ranks = [_rank([row], bank)[:5] for row in features]
    return (all(any(name == model for _, name in top) for top in ranks)
            and sum(top[0][1] == model for top in ranks) >= 2)


def _analyze(replies, claimed_model, counts):
    result = {"status": "inconclusive", "candidates": [], "valid": 0, "bank": _BANK,
              "detail": "需要三条完整、有效且互不重复的数字序列。"}
    if not isinstance(replies, (list, tuple)):
        return result
    sequences = [_parse(text, count) for text, count in zip(replies, counts)]
    result["valid"] = len({tuple(seq[:80]) for seq in sequences if seq})
    if len(replies) != 3 or result["valid"] != 3:
        return result

    bank = _bank()
    features = [_features(seq) for seq in sequences]
    ranking = _rank(features, bank)
    result["candidates"] = [{"model": model, "score": round(max(0.0, min(score, 1.0)), 4)}
                            for score, model in ranking[:5]]
    score, model = ranking[0]
    claim = _identity(claimed_model)
    if claim not in bank["models"]:
        result["detail"] = "参考库未收录声明模型，仅列出行为相似的候选。"
    elif min(bank["samples"][model], bank["samples"][claim]) < 6:
        result["detail"] = "参考样本不足，仅列出候选。"
    elif score < 0.40 or score - ranking[1][0] < 0.10:
        result["detail"] = "相似度偏低或多个候选接近，无法区分。"
    elif not _consistent(features, model, bank):
        result["detail"] = "三次回答的候选排名分歧较大，建议复测。"
    elif claim == model:
        result.update(status="match", detail="数字偏好与声明模型相似，无法据此验证身份或推理强度。")
    elif score >= 0.45 and score - next(s for s, name in ranking if name == claim) >= 0.25:
        result.update(status="different", detail="数字偏好更接近其他候选，建议用相同设置复测。")
    else:
        result["detail"] = "与声明模型的差异不足以支持判断。"
    return result


def analyze(replies: list[str], claimed_model: str) -> dict:
    """Compare three replies in challenge order. Scores are similarities, not probabilities."""
    return _analyze(replies, claimed_model, [q["count"] for q in _bank()["queries"]])
