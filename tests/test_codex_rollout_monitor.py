import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from agent_switch.codex_rollout_monitor import CodexRolloutMonitor


def record(envelope, **payload):
    return (json.dumps({"type": envelope, "payload": payload}, ensure_ascii=False) + "\n").encode()


def event(tag, **fields):
    return record("event_msg", type=tag, **fields)


def message(role, text, phase=None):
    kind = "output_text" if role == "assistant" else "input_text"
    return record("response_item", type="message", role=role, phase=phase,
                  content=[{"type": kind, "text": text}])


class CodexRolloutMonitorTests(unittest.TestCase):
    def setUp(self):
        owned = Path(__file__).resolve().parents[1] / ".test-tmp"
        owned.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(dir=owned)
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.day = self.home / "sessions" / "2026" / "12" / "06"
        self.day.mkdir(parents=True)
        self.log = self.day / "rollout-main.jsonl"
        self.prompt = "inspect the workspace\n第二行"
        self.start = (record("session_meta", id="session-A", source="cli")
                      + event("task_started", turn_id="turn-A")
                      + message("user", "<environment_context>local context</environment_context>")
                      + record("turn_context", turn_id="turn-A")
                      + message("user", self.prompt)
                      + event("user_message", message=self.prompt))
        self.monitor = CodexRolloutMonitor(self.home, self.prompt.replace("\n", "\r\n"))

    def append(self, data):
        with self.log.open("ab") as stream:
            stream.write(data)

    def test_only_successful_reads_in_the_matching_turn_count(self):
        check = Mock()
        monitor = CodexRolloutMonitor(self.home, self.prompt, skill_check=check)
        self.append(event("exec_command_end", exit_code=0, stdout="unrelated") + self.start
                    + event("exec_command_end", exit_code=1, stdout="error")
                    + event("exec_command_end", exit_code=0, aggregated_output="private marker"))
        self.assertNotIn("private", repr(monitor.poll()))
        check.observe_read.assert_called_once_with("private marker")

    def test_reads_incrementally_and_completes_before_process_exit(self):
        self.append(self.start + event("agent_message", message="private progress", phase="commentary")
                    + record("response_item", type="function_call", name="shell_command", arguments="private command")
                    + record("response_item", type="function_call_output", output="private tool result"))
        before = self.monitor.poll()
        self.assertEqual(self.monitor.session_id, "session-A")
        self.assertEqual(self.monitor.status, "running")
        self.assertEqual(self.monitor.poll(), [])
        self.assertIn(("tool_call", "正在执行本地命令"), before)
        self.assertNotIn("private", repr(before))
        self.assertEqual(self.monitor.final_text, "")
        self.append(event("agent_message", message="private final", phase=None)
                    + message("assistant", "private final")
                    + event("task_complete", turn_id="turn-A", last_agent_message="private final")
                    + event("task_started", turn_id="turn-B")
                    + event("task_complete", turn_id="turn-B", last_agent_message="later reply"))
        self.assertNotIn("private", repr(self.monitor.poll()))
        self.assertEqual((self.monitor.status, self.monitor.final_text), ("completed", "private final"))
        self.assertEqual(self.monitor.poll(), [])

    def test_ignores_unrelated_session_foreign_turn_nested_session_and_archives(self):
        (self.day / "rollout-A.jsonl").write_bytes(
            record("session_meta", id="other") + event("user_message", message="other task")
            + event("user_message", message=self.prompt)
            + event("task_complete", last_agent_message="wrong"))
        (self.day / "rollout-B.jsonl").write_bytes(
            record("session_meta", id="nested", source={"subagent": "worker"})
            + event("user_message", message=self.prompt) + event("task_complete", last_agent_message="wrong"))
        archived = self.home / "archived_sessions"
        archived.mkdir()
        (archived / "rollout.jsonl").write_bytes(self.start + event("task_complete", last_agent_message="wrong"))
        self.append(self.start + event("task_complete", thread_id="other", last_agent_message="wrong")
                    + event("task_complete", turn_id="foreign", last_agent_message="wrong"))
        self.monitor.poll()
        self.assertEqual(self.monitor.status, "running")
        self.append(event("turn_complete", turn_id="turn-A", last_agent_message="correct"))
        self.monitor.poll()
        self.assertEqual(self.monitor.final_text, "correct")

    def test_partial_utf8_and_partial_record_are_never_published(self):
        self.append(self.start)
        line = event("task_complete", last_agent_message="中文答案")
        split = line.index("文".encode()) + 1
        self.append(line[:split])
        self.monitor.poll()
        self.assertEqual(self.monitor.status, "running")
        self.append(line[split:-1])
        self.assertEqual(self.monitor.poll(), [])
        self.assertEqual(self.monitor.final_text, "")
        self.append(b"\n")
        self.monitor.poll()
        self.assertEqual(self.monitor.final_text, "中文答案")

    def test_oversized_and_malformed_records_do_not_block_the_next_completion(self):
        self.append(self.start)
        self.monitor.poll()
        self.append(b"invalid-json\n" + record("response_item", type="function_call_output", output="x" * 7000)
                    + record("event_msg", type=["bad shape"]) + event("task_complete", last_agent_message="done"))
        with patch("agent_switch.codex_rollout_monitor.MAX_LINE", 400), \
             patch("agent_switch.codex_rollout_monitor.POLL_BYTES", 123):
            self.monitor.poll()
            self.assertTrue(self.monitor.more_pending)
            for _ in range(80):
                self.monitor.poll()
                if not self.monitor.more_pending:
                    break
        self.assertEqual(self.monitor.final_text, "done")

    def test_commentary_without_final_answer_is_not_delivered(self):
        self.append(self.start + message("assistant", "still working", "commentary")
                    + event("agent_message", message="still working")
                    + event("task_complete", last_agent_message="still working"))
        self.monitor.poll()
        self.assertEqual(self.monitor.status, "failed")
        self.assertEqual(self.monitor.final_text, "")

    def test_error_output_is_sanitized_and_transient_reconnect_does_not_end_task(self):
        self.append(self.start + event("stream_error", message="private reconnect detail")
                    + event("error", will_retry=True, message="private server text"))
        self.assertNotIn("private", repr(self.monitor.poll()))
        self.assertEqual(self.monitor.status, "running")
        self.append(event("error", message="unexpected status 403 Forbidden: private server body"))
        self.monitor.poll()
        self.assertEqual((self.monitor.status, self.monitor.http_status), ("failed", 403))
        self.assertNotIn("private", self.monitor.error)

    def test_stream_error_followed_by_empty_turn_surfaces_connection_interruption(self):
        self.append(self.start
                    + event("stream_error", message="status 502: upstream gateway reset")
                    + event("task_complete", turn_id="turn-A", last_agent_message=""))
        self.monitor.poll()
        self.assertEqual((self.monitor.status, self.monitor.http_status), ("failed", 502))
        self.assertIn("上游连接中断", self.monitor.error)

    def test_aborted_or_replaced_turn_cannot_deliver_later_result(self):
        for terminal, status in [(event("turn_aborted", turn_id="turn-A"), "cancelled"),
                                 (event("task_started", turn_id="turn-B"), "failed")]:
            with self.subTest(status=status):
                self.log.write_bytes(self.start + message("assistant", "old", "final_answer") + terminal
                                     + event("task_complete", turn_id="turn-B", last_agent_message="wrong"))
                monitor = CodexRolloutMonitor(self.home, self.prompt)
                monitor.poll()
                self.assertEqual((monitor.status, monitor.final_text), (status, ""))

    def test_exact_usage_not_counted_twice_and_legacy_snapshot_supported(self):
        self.append(self.start + event("token_count", info={"total_token_usage": {
            "input_tokens": 19, "cached_input_tokens": 2, "output_tokens": 7, "reasoning_output_tokens": 3}}))
        self.monitor.poll()
        self.assertEqual(self.monitor.usage["reasoning_tokens"], 3)
        usage = record("token_usage_record", response_id="response-A", usage={"input_tokens": 17, "output_tokens": 3})
        self.append(usage + usage + record("token_usage_record", response_id="response-B",
                                          usage={"input_tokens": 12, "output_tokens": 8})
                    + event("token_count", info={"total_token_usage": {"input_tokens": 999}}))
        self.monitor.poll()
        self.assertEqual((self.monitor.usage["input_tokens"], self.monitor.usage["output_tokens"]), (29, 11))

    def test_truncating_the_bound_rollout_fails_closed(self):
        self.append(self.start)
        self.monitor.poll()
        self.log.write_bytes(b"")
        self.monitor.poll()
        self.assertEqual(self.monitor.status, "failed")

    def test_idless_dispatch_never_completes_with_later_human_round(self):
        first = (record("session_meta", id="same") + event("task_started")
                 + event("user_message", message=self.prompt))
        next_user = event("user_message", message="human follow-up")
        for boundary in (event("task_started") + next_user,
                         event("task_started", turn_id="new") + next_user, next_user):
            with self.subTest(boundary=boundary):
                self.log.write_bytes(first + boundary + event("task_complete", last_agent_message="later reply"))
                monitor = CodexRolloutMonitor(self.home, self.prompt)
                monitor.poll()
                self.assertEqual((monitor.status, monitor.final_text), ("failed", ""))


if __name__ == "__main__":
    unittest.main()
