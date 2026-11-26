import hashlib
import json
import tempfile
import unittest
from pathlib import Path

import zstandard

from agent_switch.codex_history import codex_session_files, iter_codex_batches


def line(kind, payload, **fields):
    return (json.dumps(dict(type=kind, payload=payload, **fields)) + "\n").encode()


def snapshot(total=None, last=None, **fields):
    return line("event_msg", dict(type="token_count", info=dict(total_token_usage=total, last_token_usage=last)), **fields)


def collect(path, cursor=None, **options):
    events, batches = [], []
    for batch, cursor, stats in iter_codex_batches(path, cursor or {}, **options):
        events.extend(batch)
        batches.append(stats)
    return events, cursor, batches


class CodexHistoryTests(unittest.TestCase):
    def setUp(self):
        root = Path(__file__).resolve().parents[1] / ".test-tmp"
        root.mkdir(exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(dir=root)
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        day = self.home.joinpath("sessions", "2026", "07", "14")
        day.mkdir(parents=True)
        self.path = day / "rollout-2026-07-14T08-10-01-thread.jsonl"
        self.archive = self.home / "archived_sessions" / (self.path.name + ".zst")
        self.archive.parent.mkdir()
        self.meta = line("session_meta", dict(id="thread", model_provider="provider", base_instructions="PRIVATE"))
        self.context = line("turn_context", dict(model="early-model", effort="low", turn_id="turn"))
        self.usage = dict(input_tokens=100, cached_input_tokens=30, output_tokens=10, reasoning_output_tokens=4)
        self.exact = line("token_usage_record", dict(thread_id="thread", response_id="resp-1", usage=self.usage))
        self.snap = snapshot(self.usage, self.usage, timestamp="2026-07-14T08:11:20Z")

    def test_context_and_counter_models_are_separate_from_response_metadata(self):
        data = self.meta + line("turn_context", dict(info={"model":"nested"}, effort="low"))
        data += line("token_usage_record", dict(response_id="r", usage=self.usage, response={
            "id":"r", "model":"served", "reasoning":{"effort":"high"}, "output":[{"text":"PRIVATE"}]}))
        data += line("event_msg", dict(type="token_count", info=dict(model_name="per-request", last_token_usage=self.usage)))
        data += line("token_usage_record", dict(response_id="s", usage=self.usage))
        self.path.write_bytes(data)
        events, cursor, _ = collect(self.path)
        self.assertEqual(len(events), 2)
        self.assertEqual((events[0]["request_model"], events[0]["requested_effort"]), ("per-request","low"))
        self.assertEqual((events[0]["response_model"], events[0]["response_effort"]), ("served","high"))
        self.assertEqual(events[0]["response_model_source"], "codex_response_metadata")
        self.assertNotIn("PRIVATE", json.dumps([events,cursor]))
        self.assertNotIn("response_model", events[1])

    def test_live_exact_then_partial_snapshot_upgrades_same_event_with_legacy_key(self):
        settings = line("event_msg", dict(type="thread_settings_applied",
                                         thread_settings=dict(model="new-model", reasoning_effort="high")))
        body = line("response_item", dict(content="PRIVATE"))
        prefix = self.meta + self.context + settings + self.exact + body
        self.path.write_bytes(prefix + self.snap[:19])
        events, cursor, batches = collect(self.path)
        self.assertEqual(len(events), 1)
        event = events[0]
        self.assertEqual((event["response_id"], event["request_model"], event["requested_effort"]),
                         ("resp-1", "new-model", "high"))
        self.assertNotIn("PRIVATE", json.dumps([cursor, events]))
        self.assertTrue(batches[-1]["pending"])
        self.assertFalse(batches[-1]["more"])
        self.assertEqual(collect(self.path, cursor)[0], [])
        with self.path.open("ab") as log:
            log.write(self.snap[19:] + self.snap)
        updates, cursor, batches = collect(self.path, cursor)
        self.assertEqual(len(updates), 1)
        self.assertEqual(updates[0]["event_key"], event["event_key"])
        path_hash = hashlib.sha256(str(self.path).encode()).hexdigest()
        self.assertEqual(updates[0]["_legacy_event_key"], f"codex:{path_hash}:{len(prefix)}")
        self.assertIn(f"codex:{path_hash}:{len(prefix) + len(self.snap)}", batches[-1]["excluded_legacy_keys"])

    def test_compressed_archive_matches_plain_identity_and_resumes_by_batch(self):
        data = self.meta + self.context + self.exact + self.snap + snapshot({"input_tokens": 129}, {"input_tokens": 29})
        self.path.write_bytes(data)
        self.archive.write_bytes(zstandard.compress(data))
        (self.home / "archived_sessions" / "unrelated.jsonl.bak").write_text("")
        self.assertEqual(codex_session_files(self.home), [self.path, self.archive])
        original, _, _ = collect(self.path)
        batches = iter_codex_batches(self.archive, {}, byte_budget=len(self.meta) + len(self.context))
        head, checkpoint, stats = next(batches)
        self.assertTrue(stats["more"])
        batches.close()
        tail, cursor, _ = collect(self.archive, checkpoint, byte_budget=32)
        self.assertEqual([e["event_key"] for e in head + tail], [e["event_key"] for e in original])
        self.assertIn(original[0]["_legacy_event_key"], tail[0]["_legacy_event_keys"])
        self.assertEqual(collect(self.archive, cursor)[2], [])

    def test_fork_ignores_parent_records_and_preserves_root_metadata(self):
        root = line("session_meta", dict(id="thread", model_provider="sub-provider", source={"subagent": {}},
                                        subagent_history_start_ordinal=25), ordinal=0)
        inherited = line("session_meta", dict(id="parent", model_provider="parent-provider"), ordinal=1)
        foreign = line("token_usage_record", dict(thread_id="parent", response_id="other", usage=self.usage), ordinal=22)
        self.path.write_bytes(root + inherited + snapshot(self.usage, self.usage, ordinal=9)
                              + foreign + self.snap + self.context + self.exact + self.snap)
        events, _, batches = collect(self.path)
        self.assertEqual(len(events), 1)
        self.assertEqual((events[0]["session_id"], events[0]["provider_id"], events[0]["role"]),
                         ("thread", "sub-provider", "subagent"))
        self.assertEqual(batches[0]["skipped"], 2)

    def test_legacy_counters_allow_identical_requests_and_handle_stale_snapshots(self):
        counter = lambda value: {"input_tokens": value}
        first = snapshot(last=counter(17), timestamp="2026-07-14T08:11:20Z")
        second = snapshot(last=counter(17), timestamp="2026-07-14T08:12:00Z")
        self.path.write_bytes(self.meta + self.context + first + first + second
                              + b"".join(snapshot(total=counter(v)) for v in (100, 90, 110, 0, 15)))
        events, _, batches = collect(self.path)
        self.assertEqual([e["input_tokens"] for e in events], [17, 17, 100, 10, 15])
        self.assertEqual(len({e["event_key"] for e in events}), 5)
        self.assertEqual(batches[0]["skipped"], 3)

    def test_in_place_replacement_with_longer_content_restarts_parser(self):
        self.path.write_bytes(self.meta + self.context + self.exact)
        _, cursor, _ = collect(self.path)
        other = line("token_usage_record", dict(thread_id="thread", response_id="resp-different",
                                                usage={"input_tokens": 201}))
        self.path.write_bytes(self.meta + other + line("response_item", {"content": "x" * 950}))
        events, _, _ = collect(self.path, cursor)
        self.assertEqual([e["response_id"] for e in events], ["resp-different"])

    def test_complete_final_record_without_newline_keeps_later_append_readable(self):
        self.path.write_bytes(self.meta + self.context + self.snap.rstrip(b"\n"))
        events, cursor, stats = collect(self.path)
        self.assertEqual(len(events), 1)
        self.assertFalse(stats[-1]["pending"])
        with self.path.open("ab") as log:
            log.write(b"\n" + self.exact)
        updates, _, stats = collect(self.path, cursor)
        self.assertEqual(updates[0]["response_id"], "resp-1")
        self.assertEqual(stats[-1]["malformed"], 0)


if __name__ == "__main__":
    unittest.main()
