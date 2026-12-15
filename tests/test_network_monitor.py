"""Network-monitor policy and lifecycle, with simulated Internet and broadband connections."""
import threading
import unittest
from datetime import datetime, timezone
from unittest.mock import Mock, patch

from agent_switch import network_monitor as monitor_module
from agent_switch.network_monitor import NetworkMonitor, validate_settings
from agent_switch.network_recovery import DialRequiresInteraction


class NetworkMonitorTests(unittest.TestCase):
    def setUp(self):
        self.probe = Mock(return_value='online')
        self.entries = Mock(return_value=(['校园宽带'], []))
        self.reconnect = Mock(return_value=True)
        self.clock = 100
        self.monitor = NetworkMonitor(probe=self.probe, entries=self.entries, reconnect=self.reconnect,
                                      monotonic=lambda: self.clock)
        self.addCleanup(self.monitor.close)

    def configure_for_manual_checks(self, profile=''):
        with patch.object(self.monitor, '_run'):
            self.monitor.configure(True, 60, profile)

    def check(self, outcome):
        self.probe.return_value = outcome
        return self.monitor._check(self.monitor._session, 60)

    def state(self):
        return self.monitor.status()['state']

    def test_disabled_by_default_and_invalid_input_keeps_settings(self):
        self.assertEqual(self.state(), 'disabled')
        for args in [(1, 60), (True, 14), (True, 3601), (True, True), (True, 60.5), (True, '60'),
                     (True, 60, None), (True, 60, 'a\nb'), (True, 60, 'a' * 257)]:
            with self.subTest(args=args), self.assertRaises(ValueError):
                self.monitor.configure(*args)
        validate_settings(False, 15)
        validate_settings(False, 3600, '校园 宽带')
        self.assertIsNone(self.monitor._thread)
        self.probe.assert_not_called()
        self.entries.assert_not_called()
        self.assertFalse(self.monitor.status()['enabled'])

    def test_confirmation_portal_and_inconclusive_results(self):
        self.configure_for_manual_checks()
        for result, state in [('offline', 'offline'), ('portal', 'portal'), ('offline', 'offline'),
                              ('unknown', 'unavailable'), ('offline', 'offline'), ('online', 'online')]:
            self.check(result)
            self.assertEqual(self.state(), state)
        self.reconnect.assert_not_called()
        self.assertIsNotNone(self.monitor.status()['last_checked_at'])
        self.assertIsNone(self.monitor.status()['last_attempt_at'])

    def test_manual_diagnostics_do_not_enable_or_advance_automatic_redial(self):
        initial = self.monitor.status()
        self.probe.return_value = 'offline'
        self.assertEqual(self.monitor.probe_once()['result'], 'offline')
        self.assertEqual(self.monitor.status(), initial)
        self.configure_for_manual_checks()
        self.check('offline')
        automatic = self.monitor.status()
        self.assertEqual(self.monitor.probe_once()['result'], 'offline')
        self.probe.side_effect = OSError('private details')
        result = self.monitor.probe_once()
        self.assertEqual(result['result'], 'unknown')
        self.assertNotIn('private', str(result))
        self.assertEqual(self.monitor.status(), automatic)
        self.assertEqual(self.monitor._session.offline_checks, 1)
        self.reconnect.assert_not_called()

    def test_long_poll_does_not_delay_retry_or_restart_backoff(self):
        self.configure_for_manual_checks()
        session = self.monitor._session
        self.probe.return_value = 'offline'
        self.reconnect.return_value = False
        self.assertEqual(self.monitor._check(session, 3600), 10)
        self.assertEqual(self.monitor._check(session, 3600), 60)
        status = self.monitor.status(entries=(['校园宽带'], []))
        self.assertEqual(status['target'], '校园宽带')
        self.assertEqual(status['attempts'], 1)
        self.assertTrue(status['retry_not_before'])
        self.clock += 43
        self.assertEqual(self.monitor._check(session, 3600), 17)
        self.reconnect.assert_called_once()
        self.clock += 17
        self.assertEqual(self.monitor._check(session, 3600), 120)
        self.assertEqual(self.monitor.status()['attempts'], 2)
        self.check('online')
        self.assertIsNone(self.monitor.status()['retry_not_before'])
        self.assertEqual(self.monitor.status()['attempts'], 0)

    def test_current_target_uses_remembered_connection_and_detects_conflicts(self):
        self.configure_for_manual_checks()
        self.entries.return_value = (['A', 'B'], ['B'])
        self.check('online')
        self.assertEqual(self.monitor.status(entries=(['A', 'B'], []))['target'], 'B')
        status = self.monitor.status(entries=(['A', 'B'], ['A', 'B']))
        self.assertIsNone(status['target'])
        self.assertIn('多个', status['target_error'])
        self.reconnect.assert_not_called()

    def test_interval_edit_cannot_skip_confirmation_and_disable_clears_schedule(self):
        self.probe.return_value = 'offline'
        self.monitor.configure(True, 3600)
        for _ in range(100):
            status = self.monitor.status()
            if status['next_check_at']:
                break
            threading.Event().wait(.01)
        next_time = datetime.fromisoformat(status['next_check_at'])
        self.assertGreater((next_time - datetime.now(timezone.utc)).total_seconds(), 8)
        self.monitor.configure(True, 15)
        self.assertEqual(self.monitor.status()['next_check_at'], status['next_check_at'])
        self.monitor.configure(False, 15)
        self.assertIsNone(self.monitor.status()['next_check_at'])
        self.reconnect.assert_not_called()

    def test_confirmed_outage_recovers_and_stops_redial_when_online(self):
        self.configure_for_manual_checks()
        self.assertEqual(self.check('offline'), 10)
        self.reconnect.assert_not_called()
        self.assertEqual(self.check('offline'), 5)
        self.assertEqual(self.state(), 'reconnecting')
        self.reconnect.assert_called_once_with('校园宽带', cancel=self.monitor._session.cancel)
        self.assertIsNotNone(self.monitor.status()['last_attempt_at'])
        self.check('online')
        self.check('online')
        self.assertEqual(self.state(), 'online')
        self.reconnect.assert_called_once()
        self.check('offline')
        self.check('offline')
        self.assertEqual(self.reconnect.call_count, 2)

    def test_backoff_grows_is_capped_and_resets_on_recovery(self):
        self.configure_for_manual_checks()
        self.reconnect.side_effect = OSError('private credential text')
        self.check('offline')
        for attempt_count, delay in enumerate([60, 120, 240, 480, 900, 900], start=1):
            self.check('offline')
            self.assertEqual(self.reconnect.call_count, attempt_count)
            self.assertNotIn('private', self.monitor.status()['message'])
            self.clock += delay - 1
            self.check('offline')
            self.assertEqual(self.reconnect.call_count, attempt_count)
            self.clock += 1
        self.check('online')
        self.check('offline')
        self.check('offline')
        self.clock += 60
        self.check('offline')
        self.assertEqual(self.reconnect.call_count, 8)

    def test_remembers_healthy_active_profile_until_disabled_or_selection_changed(self):
        self.configure_for_manual_checks()
        self.entries.return_value = (['A', 'B'], ['B'])
        self.check('online')
        self.entries.return_value = (['A', 'B'], [])
        self.monitor.configure(True, 90)  # A timing change preserves the active session.
        self.check('offline')
        self.check('offline')
        self.assertEqual(self.reconnect.call_args.args, ('B',))
        self.monitor.configure(False, 60)
        self.monitor.configure(True, 60)
        self.check('offline')
        self.check('offline')
        self.assertEqual(self.state(), 'unavailable')
        self.reconnect.assert_called_once()

    def test_new_active_connection_takes_precedence_over_remembered_entry(self):
        self.configure_for_manual_checks()
        self.entries.return_value = (['A', 'B'], ['A'])
        self.check('online')
        self.entries.return_value = (['A', 'B'], ['B'])
        self.check('offline')
        self.check('offline')
        self.assertEqual(self.reconnect.call_args.args, ('B',))

    def test_case_only_profile_rename_and_ambiguous_names(self):
        self.configure_for_manual_checks('Campus')
        self.entries.return_value = (['CAMPUS', 'Guest'], ['campus'])
        self.check('offline')
        self.check('offline')
        self.assertEqual(self.reconnect.call_args.args, ('CAMPUS',))
        for profile in ('', 'Campus'):
            self.monitor.configure(True, 60, profile)
            self.check('online')
            self.entries.return_value = (['Campus', 'CAMPUS'], [])
            self.check('offline')
            self.check('offline')
            self.assertEqual(self.state(), 'unavailable')
            self.assertIn('同名', self.monitor.status()['message'])
        self.reconnect.assert_called_once()

    def test_eap_status_explains_needed_action(self):
        self.configure_for_manual_checks()
        self.reconnect.side_effect = DialRequiresInteraction('private system details')
        self.check('offline')
        self.check('offline')
        self.assertEqual(self.state(), 'unavailable')
        self.assertIn('EAP', self.monitor.status()['message'])
        self.assertNotIn('private', self.monitor.status()['message'])

    def test_empty_duplicate_ambiguous_or_conflicting_entries_do_not_dial(self):
        self.configure_for_manual_checks()
        for profile, saved, active in [
            ('', [], []), ('', ['A', 'B'], []), ('', ['A', 'B'], ['A', 'B']),
            ('A', ['A', 'B'], ['B']), ('A', ['B'], []), ('A', ['A', 'A'], []),
        ]:
            with self.subTest(profile=profile, saved=saved, active=active):
                self.monitor.configure(True, 60, profile)
                self.entries.return_value = (saved, active)
                self.check('offline')
                self.check('offline')
                self.assertEqual(self.state(), 'unavailable')
        self.reconnect.assert_not_called()
        self.entries.return_value = (['A', 'B'], [])
        self.check('offline')
        self.assertEqual(self.reconnect.call_args.args, ('A',))

    def test_ras_service_unavailable_keeps_monitoring_internet(self):
        self.configure_for_manual_checks()
        self.entries.side_effect = OSError('private system details')
        self.check('online')
        self.assertEqual(self.state(), 'online')
        self.check('offline')
        self.check('offline')
        self.assertEqual(self.state(), 'unavailable')
        self.reconnect.assert_not_called()
        self.assertNotIn('private', self.monitor.status()['message'])

    def test_dial_status_distinguishes_authentication_and_other_windows_errors(self):
        self.configure_for_manual_checks()
        for code in (691, 651):
            with self.subTest(code=code):
                self.reconnect.side_effect = OSError(code, 'private text')
                self.check('online')
                self.check('offline')
                self.check('offline')
                message = self.monitor.status()['message']
                self.assertIn(str(code), message)
                self.assertEqual('账号和密码' in message, code == 691)
                self.assertNotIn('private', message)

    def test_disabling_during_probe_discards_late_result(self):
        entered, release = threading.Event(), threading.Event()

        def slow_probe():
            entered.set()
            release.wait(timeout=3)
            return 'offline'

        self.probe.side_effect = slow_probe
        self.monitor.configure(True, 60)
        self.assertTrue(entered.wait(timeout=2))
        self.monitor.configure(False, 60)
        release.set()
        self.monitor.close()
        self.assertEqual(self.state(), 'disabled')
        self.assertIsNone(self.monitor.status()['last_checked_at'])
        self.reconnect.assert_not_called()

    def test_changing_profile_cancels_running_dial_and_drops_its_result(self):
        dialing, exited = threading.Event(), threading.Event()

        def dial(_name, *, cancel):
            dialing.set()
            cancel.wait(timeout=3)
            exited.set()
            return True

        self.probe.return_value = 'offline'
        self.entries.return_value = (['A', 'B'], [])
        self.reconnect.side_effect = dial
        with patch.object(monitor_module, '_CONFIRM_OFFLINE_SECONDS', 0.01):
            self.monitor.configure(True, 60, 'A')
            self.assertTrue(dialing.wait(timeout=2))
            self.probe.return_value = 'online'
            self.monitor.configure(True, 60, 'B')
            self.assertTrue(exited.wait(timeout=2))
        status = self.monitor.status()
        self.assertEqual(status['profile'], 'B')
        self.assertIn(status['state'], ('checking', 'online'))
        self.assertIsNone(status['last_attempt_at'])
        self.assertEqual(self.reconnect.call_count, 1)

    def test_exit_waits_for_native_cleanup_even_after_disable(self):
        dialing, cleanup_started, release = threading.Event(), threading.Event(), threading.Event()

        def dial(_name, *, cancel):
            dialing.set()
            cancel.wait(timeout=3)
            cleanup_started.set()
            release.wait(timeout=3)
            return False

        self.probe.return_value = 'offline'
        self.reconnect.side_effect = dial
        with patch.object(monitor_module, '_CONFIRM_OFFLINE_SECONDS', 0.01):
            self.monitor.configure(True, 60)
            self.assertTrue(dialing.wait(timeout=2))
            self.monitor.configure(False, 60)
            self.assertTrue(cleanup_started.wait(timeout=2))
            worker = self.monitor._thread
            join = worker.join

            def finish_cleanup(timeout):
                self.assertGreaterEqual(timeout, 9)
                release.set()
                join(timeout)

            with patch.object(worker, 'join', side_effect=finish_cleanup):
                self.monitor.close()
            self.assertFalse(worker.is_alive())
