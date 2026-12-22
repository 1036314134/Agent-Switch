"""Seeded short-answer checks and paired reasoning-usage comparisons."""

from itertools import combinations
from random import Random
import re
from statistics import median
from unicodedata import normalize


def tasks(seed: int) -> list[dict]:
    rng = Random(seed)
    questions = []

    def add(key, label, prompt, answer):
        questions.append(dict(id=key, label=label, prompt=prompt + "\n只输出一个十进制整数，不要解释。",
                              answer=str(answer)))

    a, b, c, d, e, f = rng.sample("123456", 6)
    add("order", "位置推理",
        f"编号 1 至 6 的六人站成一排。{c} 号紧挨在 {d} 号左边。{a} 号与 {c} 号之间恰有一人。"
        f"{e} 号在 {d} 号和 {f} 号之间。{f} 号在 {c} 号右边第 3 个位置。{b} 号在 {a} 号右边。"
        "将从左到右的编号依次拼成一个六位数，是多少？", a + b + c + d + e + f)

    x, y = rng.sample(range(1, 17), 2)
    code = (f"x, y = {x}, {y}\nfor i in range(1, 7):\n"
            "    x, y = (x + 2*y + i) % 17, (x + i*y) % 19\nprint(100*x + y)")
    for i in range(1, 7):
        x, y = (x + 2*y + i) % 17, (x + i*y) % 19
    add("trace", "代码跟踪", "下面的 Python 3 程序输出什么？\n" + code, 100*x + y)

    n = rng.randint(13, 17)
    target = 2 * (n + 1) + rng.randint(-4, 4)
    count = sum(sum(nums) == target and all(b - a > 1 for a, b in zip(nums, nums[1:]))
                for nums in combinations(range(1, n + 1), 4))
    add("subsets", "组合计数",
        f"从 1 到 {n}（含两端）选 4 个不同整数，任意两个都不相邻，且总和为 {target}。不计顺序，有多少种选法？",
        count)

    grid = [[rng.randint(1, 9) for _ in range(4)] for _ in range(4)]
    costs = []
    for down in combinations(range(6), 3):
        row = col = 0
        path = [grid[0][0]]
        for step in range(6):
            if step in down:
                row += 1
            else:
                col += 1
            path.append(grid[row][col])
        costs.append(sum(path) - max(path))
    add("path", "路径优化",
        "在下表中从左上角走到右下角，每步向右或向下走一格。经过的格子均按格内数字收费，"
        "包括起点和终点。任选一个经过的格子免单，最低总费用是多少？\n"
        + "\n".join(" ".join(map(str, row)) for row in grid), min(costs))

    limit = rng.randint(1800, 3800)
    divisors = rng.sample((3, 4, 5, 6, 7, 8, 9), 3)
    count = sum(sum(k % d == 0 for d in divisors) == 2 for k in range(1, limit + 1))
    add("multiples", "容斥计数",
        f"从 1 到 {limit}（含两端）的整数中，能被 {divisors} 中恰好两个数整除的有多少个？", count)

    weights = rng.sample(range(2, 12), 8)
    items = list(zip(weights, rng.sample(range(10, 36), 8)))
    capacity = sum(sorted(weights)[:3]) + rng.randint(5, 8)
    best = max(sum(v for _, v in group) for group in combinations(items, 3)
               if sum(w for w, _ in group) <= capacity)
    add("packing", "约束选择",
        f"八件物品的（重量，价值）分别为 {items}。恰好选三件，每件最多一次，总重量不能超过 {capacity}。"
        "最大总价值为多少？", best)
    return questions


def grade(task: dict, text: str) -> bool:
    # Accept common presentation wrappers, never extract a number from an explanation.
    value = normalize("NFKC", text).strip().removesuffix("。").strip()
    value = re.sub(r"^(?:答案[是为]?|answer)\s*:?\s*", "", value, flags=re.I)
    for wrapper in ("**", "`", "$"):
        if value.startswith(wrapper) and value.endswith(wrapper):
            value = value[len(wrapper):-len(wrapper)].strip()
    return value == task["answer"]


def _comparison(paired):
    # Require agreement on individual tasks as well as the group medians.
    if len(paired) < 4:
        return "inconclusive", "至少需要 4 道题在两档均有回答且报告推理用量，当前证据不足。"
    main, low = (median(group) for group in zip(*paired))
    if sum(a > 0 and b > 0 for a, b in paired) < 4:
        return "inconclusive", "两档均报告非零推理用量的题目不足 4 道，无法可靠比较。"
    close = sum(max(a, b) < 1.2 * min(a, b) for a, b in paired)
    higher = sum(a >= 1.5 * b and b > 0 for a, b in paired)
    if max(main, low) < 1.2 * min(main, low) and 3 * close >= 2 * len(paired):
        return "similar", "两档报告的推理用量相近。题目难度和上游统计都可能影响结果，不能据此判定降档。"
    if main >= 1.5 * low and 3 * higher >= 2 * len(paired):
        return "different", "目标档报告的推理用量较高。实际档位仍需其他证据验证。"
    return "inconclusive", "目标档的推理用量未稳定高于低档，暂无法判断档位是否生效。"


def summarize(tasks: list[dict], main: list[dict], low: list[dict]) -> dict:
    def result(rows, index, task):
        row = rows[index] if index < len(rows) else {}
        text = row.get("text")
        if not isinstance(text, str) or not text.strip():
            return None, None
        tokens = row.get("reasoning_tokens")
        return grade(task, text), tokens if type(tokens) is int and tokens >= 0 else None

    items, paired, standalone = [], [], []
    for i, task in enumerate(tasks):
        correct, a = result(main, i, task)
        low_correct, b = result(low, i, task)
        items.append(dict(label=task["label"], correct=correct, low_correct=low_correct))
        if a is not None:
            standalone.append(a)
            if b is not None:
                paired.append((a, b))

    if low:
        status, detail = _comparison(paired)
        main_tokens = [a for a, _ in paired]
    else:
        status, detail = "inconclusive", "本次仅测试目标档答题表现，未进行低档对照。"
        main_tokens = standalone
    return dict(correct=sum(item["correct"] is True for item in items),
                total=sum(item["correct"] is not None for item in items), items=items,
                low_correct=sum(item["low_correct"] is True for item in items),
                low_total=sum(item["low_correct"] is not None for item in items),
                pairs=len(paired), main_median=round(median(main_tokens)) if main_tokens else None,
                low_median=round(median(b for _, b in paired)) if paired else None,
                status=status, detail=detail)
