import json
import hashlib
import tempfile
import unittest
from pathlib import Path

from agent_switch.telemetry import Telemetry, estimate_cost
from agent_switch.pricing import CATALOG, official_estimate, price_catalog, price_model


class TelemetryTests(unittest.TestCase):
    def setUp(self):
        temporary_root = Path(__file__).resolve().parents[1] / ".test-tmp"
        temporary_root.mkdir(exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(dir=temporary_root)
        self.root = Path(self.tmp.name)
        self.telemetry = Telemetry(self.root)

    def tearDown(self):
        self.tmp.cleanup()

    def test_estimate_cache_and_reasoning_are_not_double_billed(self):
        event = dict(status="success", response_model="model-a", input_tokens=1000,
                     cached_input_tokens=400, output_tokens=200, reasoning_tokens=150)
        price = dict(model="model-a", input=2.0, cached_input=0.5, output=8.0)
        self.assertAlmostEqual(estimate_cost(event, price), .003)
        self.assertIsNone(estimate_cost(dict(event, response_model="model-b"), price))
        self.assertIsNone(estimate_cost(dict(event, response_model=None), price))
        self.assertIsNone(estimate_cost(dict(event, cached_input_tokens=None), price))
        self.assertIsNone(estimate_cost(dict(event, cached_input_tokens=1001), price))
        self.assertIsNone(estimate_cost(dict(event, status="error"), price))

    def test_allowlist_and_response_duplicate(self):
        event = dict(response_id="resp-1", provider_id="p", status="success", input_tokens=1,
                     output_tokens=2, prompt="SECRET PROMPT", authorization="SECRET KEY", response_model="m")
        self.telemetry.record(event)
        self.telemetry.record(dict(event, source="codex_session"))
        rows = self.telemetry.list_events()
        self.assertEqual(len(rows), 2)
        self.assertNotIn("SECRET", json.dumps(rows))
        self.assertEqual(self.telemetry.summary()["requests"], 1)
        self.assertEqual(self.telemetry.summary()["excluded_records"], 1)

    def test_custom_provider_correlates_real_model_in_either_import_order(self):
        proxy = dict(source="proxy", provider_id="p", response_model="served", response_effort="low",
                     http_status=200, status="success", input_tokens=3, protocol="openai")
        session = dict(source="codex_session", provider_id="custom", request_model="asked",
                       requested_effort="high", input_tokens=4, output_tokens=6, status="success")
        for i, order in enumerate(((proxy, session), (session, proxy))):
            for event in order:
                self.telemetry.record(dict(event, response_id=f"r-{i}", session_id="session"))
        unrelated = self.telemetry.record(dict(session, session_id="other", response_id="r-0"))
        standalone = self.telemetry.record(dict(session, session_id="session", response_id="separate"))
        rows = self.telemetry.search_events("source=codex_session")["events"]
        for entry in rows:
            if entry["id"] in (unrelated["id"], standalone["id"]):
                self.assertIsNone(entry["response_model"])
                self.assertFalse(entry["excluded_from_totals"])
            else:
                self.assertEqual((entry["response_model"], entry["response_effort"], entry["http_status"]),
                                 ("served", "low", 200))
                self.assertEqual(entry["request_model"], "asked")
                self.assertEqual(entry["response_model_source"], "matched_proxy_response")
                self.assertTrue(entry["excluded_from_totals"])
        summary = self.telemetry.summary()
        self.assertEqual((summary["requests"], summary["input_tokens"], summary["output_tokens"]), (4, 14, 24))
        matched = self.telemetry.search_events("model=served&provider=custom")
        self.assertEqual((matched["total"], matched["summary"]["requests"]), (2, 0))
        self.telemetry.record(dict(proxy, response_id="r-0", session_id="session", response_model="ambiguous"))
        self.assertEqual(self.telemetry.search_events("model=served&provider=custom")["total"], 1)
        multiple = self.telemetry.search_events("model=ambiguous&model=served&provider=custom")
        self.assertEqual([row["response_id"] for row in multiple["events"]], ["r-1"])
        pinned = self.telemetry.search_events(f'model=served&provider=custom&through={matched["through"]}')
        self.assertEqual([row["response_model"] for row in pinned["events"]], ["served", "served"])

    def test_saved_rates_and_unknown_timestamp_update(self):
        self.telemetry.set_prices("p", {"model": "m", "input": 1, "cached_input": 0, "output": 2})
        event = dict(event_key="same", provider_id="p", status="success", response_model="m",
                     input_tokens=100, cached_input_tokens=0, output_tokens=20)
        self.telemetry.record(event)
        before = self.telemetry.list_events()[0]
        self.assertAlmostEqual(before["estimate_usd"], .00014)
        self.assertFalse(self.telemetry.record(event)["changed"])
        self.assertEqual(self.telemetry.list_events()[0]["timestamp"], before["timestamp"])

    def test_official_session_estimate_is_explicit_api_equivalent(self):
        self.telemetry.set_prices("model:logged-model", {"input": 2, "cached_input": .5, "output": 8})
        self.telemetry.record(dict(source="codex_session", request_model="logged-model", requested_effort="high",
                                   input_tokens=1000, cached_input_tokens=400, output_tokens=200, status="success"))
        event = self.telemetry.list_events()[0]
        self.assertAlmostEqual(event["estimate_usd"], .003)
        self.assertEqual(event["price_source"], "api_equivalent_from_session_model")
        self.assertEqual(event["price_model"], "logged-model")
        self.assertIsNone(event["response_model"])
        self.telemetry.record(dict(source="proxy", request_model="logged-model", configured_model="logged-model",
                                   input_tokens=1000, cached_input_tokens=400, output_tokens=200, status="success"))
        self.assertIsNone(self.telemetry.list_events()[0]["estimate_usd"])

    def test_adding_price_fills_unpriced_history_without_rewriting_old_estimates(self):
        self.telemetry.record(dict(source="codex_session", request_model="m", input_tokens=1000,
                                   cached_input_tokens=0, output_tokens=100, status="success"))
        self.assertIsNone(self.telemetry.list_events()[0]["estimate_usd"])
        self.telemetry.set_prices("model:m", {"input": 2, "output": 8})
        self.assertEqual(self.telemetry.list_events()[0]["estimate_usd"], .0028)
        self.telemetry.set_prices("model:m", {"input": 20, "output": 80})
        self.assertEqual(self.telemetry.list_events()[0]["estimate_usd"], .0028)

    def test_official_tiers_cache_and_catalog_effective_dates(self):
        e = dict(input_tokens=272000, cached_input_tokens=4000, cache_write_tokens=7000,
                 cache_write_30m_tokens=3000, cache_write_12h_tokens=4000, output_tokens=25, status="success")
        self.assertAlmostEqual(official_estimate(e, "gpt-6-astra")[0],
                               (261000*10 + 4000 + 3000*12.5 + 4000*25 + 25*50)/1e6)
        self.assertAlmostEqual(official_estimate(dict(e, input_tokens=272001), "gpt-6-astra")[0],
                               (261001*20 + 4000*2 + 3000*25 + 4000*50 + 25*75)/1e6)
        self.assertIsNone(official_estimate(dict(e, cache_write_12h_tokens=None), "gpt-6-astra")[0])
        self.assertIsNone(official_estimate(e, "unlisted/gpt-6-astra")[0])
        g = dict(input_tokens=1000, output_tokens=100, cached_input_tokens=0, status="success")
        self.assertEqual(official_estimate(dict(g, timestamp="2026-11-30T12:00:00Z"), "gemini-4-carbon")[0], .003)
        self.assertEqual(official_estimate(dict(g, timestamp="2026-12-01T00:00:00Z"), "gemini-4-carbon")[0], .006)
        self.assertEqual(official_estimate(g, "gemini-4-neon")[0], .0045)
        self.assertEqual(official_estimate(dict(g, pricing_origin="anyrouter.top"), "gemini-4-neon")[0], .003)
        self.assertIsNone(official_estimate(dict(g, pricing_origin="anyrouter.top", cached_input_tokens=1), "gemini-4-neon")[0])
        self.telemetry.record(dict(g, pricing_origin="anyrouter.top", response_model="gemini-4-neon"))
        event = self.telemetry.list_events()[0]
        self.assertEqual((event["estimate_usd"], event["price_source"]), (.003, "anyrouter_default_group_equivalent"))

    def test_catalog_current_prices_and_historical_tiers_share_utc_cutoff(self):
        alias = "gemini-4-carbon-high"
        view = price_catalog([alias, "unlisted/gpt-6-astra", "gemini-4-neon1"], "2026-12-15")
        self.assertEqual(view["aliases"], {alias: "gemini-4-carbon"})
        for name in ("gemini-4-carbon", "gemini-4-argon"):
            row = view["models"][name]
            self.assertEqual(row["short"]["input"], 4)
            self.assertEqual(row["previous_rates"]["input"], 2)
            self.assertNotIn("next_rates", row)
            self.assertEqual(CATALOG[name]["short"]["input"], 2)
        event = dict(input_tokens=1000, cached_input_tokens=100, output_tokens=10, status="success")
        for stamp, expected in (("2026-12-01T07:59:59+08:00", .00191), ("2026-12-01T08:00:00+08:00", .00382)):
            self.assertAlmostEqual(official_estimate(dict(event, timestamp=stamp), alias)[0], expected)
        self.assertIsNone(official_estimate(dict(event, timestamp="2026-12-15T01:00:00Z",
                                                 timestamp_source="first_import_time"), alias)[0])
        flash = view["models"]["gemini-3.8-flash"]
        self.assertEqual(flash["short"]["input"], .75)
        self.assertEqual(price_catalog([], "2027-01-01")["models"]["gemini-3.8-flash"]["short"]["input"], 1.5)

    def test_public_price_limits_and_undisclosed_rates(self):
        event = dict(input_tokens=272000, cached_input_tokens=4000, output_tokens=25, status="success",
                     cache_write_tokens=7000, cache_write_30m_tokens=3000, cache_write_12h_tokens=4000)
        self.assertAlmostEqual(official_estimate(event, "gpt-6.3-astra")[0],
                               (261000*8 + 4000*.4 + 3000*10 + 4000*20 + 25*40)/1e6)
        self.assertAlmostEqual(official_estimate(dict(event, input_tokens=272001), "gpt-6.3-astra")[0],
                               (261001*16 + 4000*.8 + 3000*20 + 4000*40 + 25*60)/1e6)
        basic = dict(input_tokens=100, cached_input_tokens=0, output_tokens=50, status="success")
        self.assertEqual(official_estimate(basic, "gpt-5.5-pro")[0], .012)
        self.assertIsNone(official_estimate(dict(basic, cached_input_tokens=2), "gpt-5.5-pro")[0])
        self.assertIsNone(official_estimate(basic, "gemini-4-neon1")[0])
        self.assertIsNone(official_estimate(basic, "codex-auto-review")[0])
        self.assertIn("ChatGPT", official_estimate(basic, "codex-auto-review")[1])
        self.assertEqual(price_model("ccs-newapi-7/gpt-6.1-sol"), "gpt-6.1-sol")
        self.assertEqual(price_model("gemini-4-neon-xhigh"), "gemini-4-neon")
        for model in ("unlisted/gpt-6-astra", "gemini-4-neon1", "gemini-4-neon-internal", "gpt-6.3-astra-high"):
            self.assertEqual(price_model(model), model)

    def test_alias_rates_across_usage_views_and_exact_custom_override(self):
        alias = "gemini-4-hydrogen-tiered-high"
        self.telemetry.record(dict(source="antigravity_session", request_model=alias,
                                   input_tokens=1000, cached_input_tokens=100, output_tokens=25, status="success"))
        total = (900*1.5 + 100*.075 + 25*7.5) / 1e6
        self.assertAlmostEqual(self.telemetry.summary()["estimated_cost_usd"], total)
        page = self.telemetry.search_events("status=success")
        self.assertAlmostEqual(page["summary"]["estimated_cost_usd"], total)
        self.assertEqual(page["events"][0]["price_model"], "gemini-4-hydrogen")
        self.assertEqual(page["events"][0]["request_model"], alias)
        self.assertIn("折算", page["events"][0]["price_note"])
        self.telemetry.set_prices("model:" + alias, {"input": 0, "cached_input": 0, "output": 0})
        self.assertEqual(self.telemetry.list_events()[0]["estimate_usd"], 0)

    def test_historical_reference_estimate_matches_detail_filter_total_and_preserves_ledger(self):
        self.telemetry.record(dict(source="codex_session", request_model="gpt-6.2-astra", input_tokens=1000,
                                   cache_write_tokens=0, cached_input_tokens=200, output_tokens=100, status="success"))
        with self.telemetry._connect() as db:
            before = db.execute("SELECT payload FROM events").fetchone()[0]
        total = (800*8 + 200*.4 + 100*40) / 1e6
        self.assertEqual(self.telemetry.list_events()[0]["estimate_usd"], total)
        self.assertAlmostEqual(self.telemetry.summary()["estimated_cost_usd"], total)
        page = self.telemetry.search_events("status=success")
        self.assertAlmostEqual(page["summary"]["estimated_cost_usd"], total)
        self.assertEqual(page["events"][0]["price_source"], "official_standard_api")
        with self.telemetry._connect() as db:
            self.assertEqual(db.execute("SELECT payload FROM events").fetchone()[0], before)
        self.telemetry.set_prices("model:gpt-6.2-astra", {"input": 0, "cached_input": 0, "output": 0})
        self.assertEqual(self.telemetry.list_events()[0]["estimate_usd"], 0)

    def test_tool_inputs_price_only_identifiable_google_context(self):
        e = dict(status="success", response_model="gemini-4-neon", input_tokens=10336,
                 cached_input_tokens=0, tool_input_tokens=10309, output_tokens=76)
        prices = dict(model="gemini-4-neon", input=3, cached_input=.15, output=15)
        for rule, billed in (("retrieval", 10336), ("search", 27), ("unknown", None)):
            with self.subTest(rule=rule):
                event = dict(e, tool_pricing=rule)
                amount, note = official_estimate(event, e["response_model"])
                wanted = round((billed*3 + 76*15)/1e6, 12) if billed is not None else None
                self.assertEqual(amount, wanted)
                self.assertEqual(estimate_cost(event, prices), wanted)
                self.assertTrue(note)
        self.assertIsNone(official_estimate(dict(e, tool_pricing="retrieval", pricing_origin="anyrouter.top"), "gemini-4-neon")[0])
        self.telemetry.record(dict(e, tool_pricing="search"))
        self.assertEqual(self.telemetry.summary()["input_tokens"], 10336)
        self.assertEqual(self.telemetry.list_events()[0]["tool_input_tokens"], 10309)
        self.assertIn("Google Search", self.telemetry.list_events()[0]["price_note"])

    def write_log(self, rows, filename="session.jsonl", append=False):
        path = self.root / filename
        with path.open("a" if append else "w", encoding="utf-8") as stream:
            for row in rows:
                stream.write(json.dumps(row) + "\n")
        return path

    @staticmethod
    def token(inp, out, timestamp, cached=0, reasoning=0):
        return dict(timestamp=timestamp, type="event_msg", payload=dict(type="token_count", info=dict(
            total_token_usage=dict(input_tokens=inp, output_tokens=out, cached_input_tokens=cached,
                                   reasoning_output_tokens=reasoning))))

    def test_codex_cumulative_incremental_partial_lines_and_context(self):
        path = self.write_log([
            {"type": "session_meta", "payload": {"id": "s", "model_provider": "openai"}},
            {"type": "turn_context", "payload": {"model": "requested-m", "effort": "xhigh", "turn_id": "t1"}},
            self.token(0, 0, "2026-01-01T00:00:00Z"),
            self.token(100, 20, "2026-01-01T00:00:01Z", 40, 5),
            self.token(100, 20, "2026-01-01T00:00:02Z", 40, 5),
            self.token(150, 30, "2026-01-01T00:00:03Z", 50, 9),
        ])
        result = self.telemetry.import_codex(path)
        self.assertEqual(result["imported"], 2)
        self.assertEqual(self.telemetry.summary()["input_tokens"], 150)
        event = self.telemetry.list_events()[0]
        self.assertEqual(event["requested_effort"], "xhigh")
        self.assertIsNone(event["response_effort"])
        self.assertIsNone(event["response_model"])
        self.assertEqual(event["request_model"], "requested-m")
        self.assertEqual(self.telemetry.import_codex(path)["imported"], 0)
        third = json.dumps(self.token(170, 35, "2026-01-01T00:00:04Z", 50, 10))
        with path.open("a", encoding="utf-8") as stream:
            stream.write("bad json\n" + third[:-5])
        first = self.telemetry.import_codex(path)
        self.assertTrue(first["pending"])
        self.assertEqual(first["malformed"], 1)
        with path.open("a", encoding="utf-8") as stream:
            stream.write(third[-5:] + "\n")
        self.assertEqual(self.telemetry.import_codex(path)["imported"], 1)
        self.assertEqual(self.telemetry.summary()["input_tokens"], 170)

    def test_managed_proxy_imports_are_visible_but_not_double_counted(self):
        path = self.write_log([
            {"type": "session_meta", "payload": {"id": "s", "model_provider": "agent_switch", "source": {"subagent": {}}}},
            self.token(100, 20, "2026-01-01T00:00:01Z"),
        ])
        self.telemetry.import_codex(path)
        self.assertEqual(self.telemetry.list_events()[0]["role"], "subagent")
        self.assertEqual(self.telemetry.summary()["requests"], 0)

    def test_managed_response_precedes_proxy_and_counts_once(self):
        imported = dict(event_key="managed", source="codex_session", provider_id="agent_switch",
                        excluded_from_totals=True, status="success", response_id="resp-123", input_tokens=15)
        self.telemetry.record(imported)
        self.assertEqual(self.telemetry.summary()["requests"], 1)
        self.telemetry.record(dict(source="proxy", provider_id="provider-uuid", status="success",
                                   response_id="resp-123", input_tokens=15))
        self.telemetry.record(imported)
        self.assertEqual(self.telemetry.summary()["input_tokens"], 15)
        self.assertEqual(self.telemetry.summary()["by_source"]["proxy"]["requests"], 1)

    def test_upgrade_keeps_old_row_id_and_excludes_replayed_snapshot(self):
        usage = self.token(100, 5, "2026-01-01T00:00:01Z")
        duplicate = self.token(100, 5, "2026-01-01T00:00:02Z")
        path = self.write_log([usage, duplicate])
        prefix = "codex:" + hashlib.sha256(str(path).encode()).hexdigest() + ":"
        with path.open("rb") as stream:
            stream.readline()
            second_offset = stream.tell()
        for offset in (0, second_offset):
            self.telemetry.record(dict(event_key=prefix + str(offset), source="codex_session",
                                       status="success", input_tokens=100, output_tokens=5))
        self.assertEqual(self.telemetry.summary()["requests"], 2)
        self.telemetry.import_codex(path)
        self.assertEqual(self.telemetry.summary()["requests"], 1)
        self.assertEqual(self.telemetry.summary()["input_tokens"], 100)
        self.assertEqual({row["id"] for row in self.telemetry.list_events()}, {1, 2})
        self.assertEqual(self.telemetry.import_codex(path)["imported"], 0)

    def test_codex_cache_writes_are_preserved_and_remain_unpriced(self):
        first = self.token(1000, 200, "2026-01-01T00:00:01Z", 400, 100)
        first["payload"]["info"]["total_token_usage"]["cache_write_input_tokens"] = 200
        second = self.token(1500, 250, "2026-01-01T00:00:02Z", 500, 120)
        second["payload"]["info"]["total_token_usage"]["cache_write_input_tokens"] = 250
        path = self.write_log([
            {"type": "session_meta", "payload": {"id": "s", "model_provider": "openai"}},
            {"type": "turn_context", "payload": {"model": "m", "effort": "high"}},
            first, second,
        ])
        self.telemetry.set_prices("model:m", {"input": 2, "cached_input": .5, "output": 8})
        self.telemetry.import_codex(path)
        events = self.telemetry.list_events()
        self.assertEqual([event["cache_write_tokens"] for event in events], [50, 200])
        self.assertTrue(all(event["estimate_usd"] is None for event in events))
        self.assertEqual(self.telemetry.summary()["input_tokens"], 1500)
        self.assertEqual(self.telemetry.summary()["cache_write_tokens"], 250)

    def test_antigravity_done_steps_update_and_do_not_infer_model(self):
        rows = [
            dict(type="PLANNER_RESPONSE", status="RUNNING", step_index=0, input_tokens=2),
            dict(type="PLANNER_RESPONSE", status="DONE", step_index=1, input_tokens=80, cache_read_tokens=20, output_tokens=12,
                 timestamp="2026-01-01T00:00:01Z"),
        ]
        path = self.write_log(rows, "transcript_full.jsonl")
        self.assertEqual(self.telemetry.import_antigravity(path)["imported"], 1)
        self.assertEqual(self.telemetry.summary()["input_tokens"], 100)
        self.assertIsNone(self.telemetry.list_events()[0]["response_model"])
        self.assertEqual(self.telemetry.import_antigravity(path)["imported"], 0)
        rows[-1]["input_tokens"] = 100
        rows[-1]["model"] = "gemini-a"
        self.write_log(rows, "transcript_full.jsonl")
        self.telemetry.import_antigravity(path)
        self.assertEqual(self.telemetry.summary()["requests"], 1)
        self.assertEqual(self.telemetry.summary()["input_tokens"], 120)
        self.assertEqual(self.telemetry.list_events()[0]["response_model"], "gemini-a")

    def test_usage_filters_merge_model_efforts_and_same_account_providers(self):
        self.telemetry.record(dict(
            source="proxy", provider_id="uuid-codex-hty", provider_name="Anyrouter-Huangtianyu",
            request_model="ccs-newapi-2/gpt-6.1-sol", response_model="gpt-6.1-sol",
            requested_effort="high", status="success", input_tokens=10, output_tokens=5,
        ))
        self.telemetry.record(dict(
            source="proxy", provider_id="uuid-agy-hty", provider_name="Anyrouter-Huangtianyu",
            request_model="gemini-4-neon-high", response_model="gemini-4-neon-xhigh",
            status="success", input_tokens=20, output_tokens=8,
        ))
        self.telemetry.record(dict(
            source="antigravity_session", provider_id="uuid-agy-hty", provider_name="anyrouter-huangtianyu",
            request_model="gemini-4-neon-medium", status="success", input_tokens=30, output_tokens=12,
        ))
        self.telemetry.record(dict(
            source="codex_session", provider_id="agent_switch", excluded_from_totals=True,
            request_model="gpt-6.1-sol", status="success", input_tokens=10, output_tokens=5,
        ))
        pmap = {"uuid-codex-hty": "Anyrouter-Huangtianyu", "uuid-agy-hty": "Anyrouter-Huangtianyu"}
        summary = self.telemetry.summary(provider_map=pmap)
        self.assertEqual(summary["filter_options"]["models"], ["gemini-4-neon", "gpt-6.1-sol"])
        self.assertEqual(list(summary["filter_options"]["providers"].values()), ["Anyrouter-Huangtianyu"])
        self.assertNotIn("agent_switch", summary["filter_options"]["providers"])

        by_neon = self.telemetry.search_events("model=gemini-4-neon", provider_map=pmap)
        self.assertEqual(by_neon["total"], 2)
        self.assertEqual(by_neon["summary"]["input_tokens"], 50)

        by_hty = self.telemetry.search_events("provider=Anyrouter-Huangtianyu", provider_map=pmap)
        self.assertEqual(by_hty["total"], 3)
        self.assertEqual(by_hty["summary"]["input_tokens"], 60)


if __name__ == "__main__":
    unittest.main()
