import json
import sqlite3
import unittest
from urllib.parse import urlencode

from agent_switch.usage_query import query_events, utc_microseconds


class TokenTrendTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.row_factory = sqlite3.Row
        self.db.create_function("utc_micros", 1, utc_microseconds)
        self.db.execute("CREATE TABLE events(id INTEGER PRIMARY KEY, timestamp TEXT, source TEXT, payload TEXT)")

    def add(self, timestamp, source="proxy", **fields):
        event = {"status": "success", "request_model": "fixture", **fields}
        self.db.execute("INSERT INTO events(timestamp,source,payload) VALUES(?,?,?)",
                        (timestamp, source, json.dumps(event)))

    def query(self, **args):
        self.db.commit()
        return query_events(self.db, urlencode({"trend_zone": "Asia/Shanghai", **args}))

    def test_full_filtered_snapshot_and_token_subsets(self):
        time = "2026-11-25T16:00:00Z"
        self.add(time, input_tokens=100, cached_input_tokens=80, output_tokens=30, reasoning_tokens=25)
        self.add(time, input_tokens=5)
        self.add(time, input_tokens=200, excluded_from_totals=True)
        self.add(time, source="codex_session", input_tokens=400)
        self.add(time, status="error", input_tokens=800)
        options = {"from": time, "to": "2026-11-25T19:00:00Z", "q": "fixture", "status": "success",
                   "source": "proxy", "size": 1}
        first = self.query(**options)
        self.add(time, input_tokens=1000)
        last = self.query(**options, through=first["through"], page=3)
        self.assertEqual(first["trend"], last["trend"])
        self.assertEqual(first["total"], 3)
        points = first["trend"]["buckets"]
        self.assertEqual([p["requests"] for p in points], [2, 0, 0])
        self.assertEqual(points[0]["period"], "2026-11-26T00:00+08:00")
        self.assertEqual((points[0]["input_tokens"], points[0]["output_tokens"], points[0]["partial"]), (105, 30, 1))
        self.assertEqual((points[0]["input_reports"], points[0]["output_reports"]), (2, 1))

    def test_local_calendar_months_and_empty_filters(self):
        self.add("2025-12-31T16:01:00Z", input_tokens=8)
        self.add("2026-04-01T00:01:00+08:00", output_tokens=7)
        self.add("no time", input_tokens=10)
        result = self.query()["trend"]
        self.assertEqual(result["unit"], "month")
        self.assertEqual(result["missing_time"], 1)
        self.assertEqual([p["period"] for p in result["buckets"]], ["2026-01", "2026-02", "2026-03", "2026-04"])
        self.assertEqual([p["input_tokens"] + p["output_tokens"] for p in result["buckets"]], [8, 0, 0, 7])
        self.assertEqual(self.query(q="not-in-fixture")["trend"]["buckets"], [])

    def test_dst_repeat_and_known_zero(self):
        self.add("2026-11-01T01:15:00-07:00", input_tokens=0, output_tokens=0)
        self.add("2026-11-01T01:15:00-08:00", input_tokens=4)
        trend = self.query(**{"from": "2026-11-01T01:00:00-07:00", "to": "2026-11-01T02:00:00-08:00",
                              "trend_zone": "America/Los_Angeles"})["trend"]
        self.assertEqual([p["period"] for p in trend["buckets"]], ["2026-11-01T01:00-07:00", "2026-11-01T01:00-08:00"])
        self.assertEqual([p["input_reports"] for p in trend["buckets"]], [1, 1])
        self.assertEqual(trend["known_fields"], 3)
