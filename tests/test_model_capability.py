from itertools import combinations, permutations
import math
import re
import unittest

from agent_switch.model_capability import grade, summarize, tasks


class CapabilityTasksTests(unittest.TestCase):
    def test_repeatable_local_questions(self):
        questions = tasks(123)
        self.assertEqual(questions, tasks(123))
        self.assertNotEqual(questions, tasks(124))
        self.assertEqual(len(questions), 6)
        self.assertEqual(len({q["id"] for q in questions}), 6)
        self.assertEqual([q["answer"] for q in questions], ["136254", "1605", "48", "14", "306", "94"])
        for q in questions:
            self.assertEqual(set(q), {"id", "label", "prompt", "answer"})
            self.assertTrue(grade(q, q["answer"]))

    def test_unique_order_and_counts_for_multiple_seeds(self):
        for seed in range(20):
            with self.subTest(seed=seed):
                by_id = {q["id"]: q for q in tasks(seed)}
                order = by_id["order"]
                c, d, a, _, e, _, f, _, _, b, _ = re.findall(r"(\d) 号", order["prompt"])
                solutions = ["".join(p) for p in permutations("123456")
                             if p.index(c) + 1 == p.index(d) and abs(p.index(a) - p.index(c)) == 2
                             and p.index(d) < p.index(e) < p.index(f) and p.index(f) == p.index(c) + 3
                             and p.index(a) < p.index(b)]
                self.assertEqual(solutions, [order["answer"]])

                # Shifting the k-th selection down by k-1 eliminates the gap constraint.
                subset = by_id["subsets"]
                _, n, _, target = map(int, re.findall(r"\d+", subset["prompt"]))
                count = sum(sum(nums) == target - 6 for nums in combinations(range(1, n - 2), 4))
                self.assertEqual(str(count), subset["answer"])

                multiples = by_id["multiples"]
                _, n, a, b, c = map(int, re.findall(r"\d+", multiples["prompt"]))
                count = sum(n // math.lcm(x, y) for x, y in combinations((a, b, c), 2))
                self.assertEqual(str(count - 3 * (n // math.lcm(a, b, c))), multiples["answer"])

    def test_requires_an_unambiguous_answer(self):
        task = {"answer": "42"}
        for text in ("42", "  ４２\n", "答案：**42**。", "Answer: `42`", "$42$"):
            self.assertTrue(grade(task, text))
        for text in ("", "142", "-42", "42 或 43", "先猜 42，再选 50", "print(42)", "6 * 7"):
            self.assertFalse(grade(task, text))

    def test_optimization_answers_against_dynamic_programming(self):
        for seed in range(10):
            with self.subTest(seed=seed):
                by_id = {q["id"]: q for q in tasks(seed)}
                path = by_id["path"]
                costs = {(-1, 0): (0, math.inf)}
                for r, line in enumerate(path["prompt"].splitlines()[1:-1]):
                    for c, price in enumerate(map(int, line.split())):
                        previous = [costs[pos] for pos in ((r - 1, c), (r, c - 1)) if pos in costs]
                        full, waived = map(min, zip(*previous))
                        costs[r, c] = full + price, min(full, waived + price)
                self.assertEqual(str(costs[3, 3][1]), path["answer"])

                packing = by_id["packing"]
                *pairs, capacity = map(int, re.findall(r"\d+", packing["prompt"]))
                best = {(0, 0): 0}
                for weight, value in zip(pairs[::2], pairs[1::2]):
                    for (count, used), total in list(best.items()):
                        if used + weight <= capacity and count < 3:
                            key = count + 1, used + weight
                            best[key] = max(best.get(key, 0), total + value)
                self.assertEqual(str(max(v for (n, _), v in best.items() if n == 3)), packing["answer"])


class CapabilitySummaryTests(unittest.TestCase):
    def setUp(self):
        self.questions = tasks(101)

    def rows(self, *counts):
        return [dict(text=q["answer"], reasoning_tokens=n) for q, n in zip(self.questions, counts)]

    def test_standalone_and_missing_calls(self):
        main = self.rows(100, 50, 1000, None)
        main[1]["text"] = "private response"
        main[2] = {}
        main.append({"text": "  ", "reasoning_tokens": 1200})
        result = summarize(self.questions, main, [])
        self.assertEqual((result["correct"], result["total"], result["main_median"]), (2, 3, 75))
        self.assertEqual((result["low_correct"], result["low_total"], result["pairs"]), (0, 0, 0))
        self.assertIsNone(result["low_median"])
        self.assertEqual(result["status"], "inconclusive")
        self.assertEqual([item["correct"] for item in result["items"]], [True, False, None, True, None, None])
        self.assertTrue(all(item["low_correct"] is None for item in result["items"]))
        self.assertNotIn("private response", str(result))
        self.assertNotIn("prompt", str(result))

    def test_only_same_question_usage_counts_towards_comparison(self):
        main = self.rows(10, 40, 60, 60, 80, 90)
        low = self.rows(900, 40, 60, 60, 80, None)
        main[0] = {}
        low[1]["text"] = "wrong"
        result = summarize(self.questions, main, low)
        self.assertEqual((result["correct"], result["total"]), (5, 5))
        self.assertEqual((result["low_correct"], result["low_total"]), (5, 6))
        self.assertEqual((result["pairs"], result["main_median"], result["low_median"]), (4, 60, 60))
        self.assertEqual(result["status"], "similar")
        self.assertIn("不能据此", result["detail"])

    def test_no_evidence_from_omitted_or_unreliable_usage(self):
        invalid = self.rows(None, -1, True, "30", None, None)
        result = summarize(self.questions, invalid, self.rows(1, 2, 3, 4, 5, 6))
        self.assertEqual((result["pairs"], result["main_median"], result["low_median"]), (0, None, None))
        self.assertEqual(result["status"], "inconclusive")
        self.assertEqual(result["correct"], 6)

    def test_only_consistent_differences_are_reported(self):
        for main, low, expected in (
            ([20] * 3, [20] * 3, "inconclusive"),
            ([0] * 6, [0] * 6, "inconclusive"),
            ([0, 20, 20, 20], [0, 20, 20, 20], "inconclusive"),
            ([20] * 6, [50] * 6, "inconclusive"),
            ([120] * 6, [100] * 6, "inconclusive"),
            ([200] * 6, [100] * 6, "different"),
            ([110] * 6, [100] * 6, "similar"),
            ([30, 30, 30, 100, 100, 100], [100, 100, 100, 30, 30, 30], "inconclusive"),
        ):
            with self.subTest(main=main, low=low):
                result = summarize(self.questions, self.rows(*main), self.rows(*low))
                self.assertEqual(result["status"], expected)
