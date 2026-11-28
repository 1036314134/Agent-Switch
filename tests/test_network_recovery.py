"""Public probes and Windows RAS transitions without changing a live connection."""
import ctypes
import io
import ssl
import threading
import unittest
import urllib.error
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

from agent_switch import network_recovery as recovery


class ProbeTests(unittest.TestCase):
    def test_expected_response_and_intercepted_page(self):
        for body, expected in [(b'Microsoft Connect Test', 'online'), (b'Microsoft Connect Test\r\n', 'online'),
                               (b'<html>Login required</html>', 'portal'),
                               (b'Microsoft Connect Test     login', 'portal')]:
            with self.subTest(body=body):
                response = io.BytesIO(body)
                response.status = 200
                opener = Mock()
                opener.open.return_value = response
                self.assertEqual(recovery._probe(opener, recovery._MICROSOFT), expected)
                self.assertTrue(response.closed)

    def test_redirect_and_http_errors_are_closed_and_not_treated_as_a_lost_link(self):
        for code, expected in [(302, 'portal'), (511, 'portal'), (503, 'unknown')]:
            with self.subTest(code=code):
                body = io.BytesIO(b'ignored')
                opener = Mock()
                opener.open.side_effect = urllib.error.HTTPError('http://test.invalid', code, '', {}, body)
                self.assertEqual(recovery._probe(opener, recovery._MICROSOFT), expected)
                self.assertTrue(body.closed)

    def test_tls_error_is_inconclusive_and_unreachable_is_offline(self):
        for error, expected in [(ssl.SSLError(), 'unknown'), (TimeoutError(), 'offline')]:
            with self.subTest(error=error):
                opener = Mock()
                opener.open.side_effect = urllib.error.URLError(error)
                self.assertEqual(recovery._probe(opener, recovery._APPLE), expected)

    def test_independent_probes_and_proxy_only_network(self):
        for values, proxy, verdict in [
            (['online'], None, 'online'),
            (['offline', 'online'], None, 'online'),
            (['portal', 'offline'], None, 'portal'),
            (['unknown', 'offline'], None, 'unknown'),
            (['offline', 'offline'], None, 'offline'),
            (['offline', 'offline', 'online'], 'http://proxy.invalid:1080', 'online'),
            (['portal', 'offline', 'offline'], 'http://proxy.invalid:1080', 'portal'),
            (['offline', 'offline'], 'http://user:example@proxy.invalid', 'offline'),
        ]:
            with self.subTest(values=values, proxy=proxy):
                with patch.object(recovery, '_probe', side_effect=values) as get, \
                        patch.object(recovery.urllib.request, 'getproxies', return_value={'https': proxy}):
                    self.assertEqual(recovery.probe_internet(), verdict)
                    self.assertEqual(get.call_count, len(values))


def phonebook(name='校园 宽带', book='campus.pbk', *, requires_eap=False):
    return recovery._Profile(name, book, requires_eap, bytes(16))


def connection(name='校园 宽带', book='campus.pbk', flags=0xC, guid=bytes(16)):
    return SimpleNamespace(name=name, book=book, flags=flags, handle=42, entry_guid=guid)


class RedialTests(unittest.TestCase):
    def setUp(self):
        self.ras = self.enterContext(patch.object(recovery, '_Ras')).return_value
        self.entry = phonebook()
        self.cancel = threading.Event()
        self.ras.entries.return_value = [self.entry]
        self.ras.connections.return_value = []
        self.params = recovery._DialParams(name=self.entry.name, user='fixture')
        self.ras.saved_parameters.return_value = self.params
        self.ras.dial.return_value = self.ras.hangup.return_value = True
        self.ras.status.return_value = SimpleNamespace(state=recovery._CONNECTED, substate=0)

    def run_redial(self):
        return recovery.reconnect_broadband(self.entry.name, cancel=self.cancel)

    def test_disconnected_dials_named_entry_without_hanging_up(self):
        self.assertTrue(self.run_redial())
        self.ras.hangup.assert_not_called()
        self.ras.dial.assert_called_once_with(self.entry, self.params, self.cancel)
        self.assertEqual(self.params.user, '')

    def test_connected_confirmed_offline_stale_session_reuses_exact_entry(self):
        self.ras.connections.side_effect = [[connection()], []]
        self.assertTrue(self.run_redial())
        self.ras.hangup.assert_called_once_with(42)
        self.assertLess(self.ras.mock_calls.index(call.saved_parameters(self.entry)),
                        self.ras.mock_calls.index(call.hangup(42)))
        self.ras.dial.assert_called_once()

    def test_do_not_disconnect_other_user_book_entry_or_multiple_sessions(self):
        for active in [[connection(flags=0x4)], [connection(book='other.pbk')],
                       [connection(name='elsewhere')], [connection(guid=b'1' * 16)],
                       [connection(), connection()]]:
            with self.subTest(active=active):
                self.ras.connections.return_value = active
                self.assertFalse(self.run_redial())
        self.ras.hangup.assert_not_called()
        self.ras.dial.assert_not_called()

    def test_ambiguous_missing_or_disabled_does_not_dial(self):
        for entries in [[], [self.entry, phonebook(book='other.pbk')]]:
            self.ras.entries.return_value = entries
            self.assertFalse(self.run_redial())
        self.ras.entries.return_value = [self.entry]
        self.cancel.set()
        self.assertFalse(self.run_redial())
        self.ras.dial.assert_not_called()

    def test_required_eap_never_drops_a_session_or_fetches_saved_password_handle(self):
        self.ras.entries.return_value = [phonebook(requires_eap=True)]
        with self.assertRaises(recovery.DialRequiresInteraction):
            self.run_redial()
        self.ras.saved_parameters.assert_not_called()
        self.ras.hangup.assert_not_called()

    def test_name_lists_preserve_ambiguity_across_phonebooks_and_sessions(self):
        self.ras.entries.return_value = [self.entry, phonebook(book='other.pbk')]
        self.ras.connections.return_value = [connection(), connection()]
        self.assertEqual(recovery.list_broadband_entries(), ([self.entry.name] * 2, [self.entry.name] * 2))

    def test_missing_saved_credentials_does_not_drop_session(self):
        self.ras.connections.return_value = [connection()]
        self.ras.saved_parameters.side_effect = OSError(691, 'fixture')
        with self.assertRaises(OSError):
            self.run_redial()
        self.ras.hangup.assert_not_called()

    def test_do_not_interrupt_negotiation_or_os_reconnect(self):
        self.ras.connections.return_value = [connection()]
        for state, substate in [(2, 0), (recovery._CONNECTED, 2)]:
            self.ras.status.return_value = SimpleNamespace(state=state, substate=substate)
            self.assertFalse(self.run_redial())
        self.ras.hangup.assert_not_called()

    def test_check_for_new_session_or_replaced_phonebook_after_hangup(self):
        self.ras.connections.side_effect = [[connection()], [connection(name='alternate')]]
        self.assertFalse(self.run_redial())
        self.ras.connections.side_effect = [[connection()]]
        self.ras.entries.side_effect = [[self.entry], [phonebook(book='replaced.pbk')]]
        self.assertFalse(self.run_redial())
        self.ras.dial.assert_not_called()

    def test_cancellation_during_hangup_keeps_dial_from_starting_and_wipes_parameters(self):
        self.ras.connections.side_effect = [[connection()], []]
        self.ras.hangup.side_effect = lambda handle: self.cancel.set() or True
        self.assertFalse(self.run_redial())
        self.ras.dial.assert_not_called()
        self.assertFalse(any(bytes(self.params)))


class NativeDialTests(unittest.TestCase):
    def setUp(self):
        self.ras = recovery._Ras.__new__(recovery._Ras)
        self.ras.api = Mock()
        self.ras.status = Mock()
        self.ras.hangup = Mock()
        self.cancel = threading.Event()
        self.code = 0

        def allocate(extensions, book, params, notifier_type, callback, output_handle):
            self.assertEqual(book, 'campus.pbk')
            self.assertIs(callback, recovery._dial_notifier)
            ctypes.cast(output_handle, ctypes.POINTER(ctypes.c_void_p))[0] = 5678
            return self.code
        self.ras.api.RasDialW.side_effect = allocate

    def dial(self):
        return self.ras.dial(phonebook(), recovery._DialParams(), self.cancel)

    def test_success_keeps_session_and_fails_if_authentication_rejected(self):
        self.ras.status.return_value = SimpleNamespace(state=recovery._CONNECTED, error=0)
        self.assertTrue(self.dial())
        self.ras.hangup.assert_not_called()
        self.ras.status.return_value = SimpleNamespace(state=5, error=691)
        with self.assertRaisesRegex(OSError, '认证失败'):
            self.dial()
        self.ras.hangup.assert_called_once_with(5678)

    def test_immediate_failure_releases_partial_handle(self):
        self.code = 651
        with self.assertRaisesRegex(OSError, '651'):
            self.dial()
        self.ras.hangup.assert_called_once_with(5678)

    def test_active_dial_cancellation_and_timeout_release_only_its_own_handle(self):
        def cancel_after_start(handle):
            self.cancel.set()
            return SimpleNamespace(state=5, error=0)
        self.ras.status.side_effect = cancel_after_start
        self.assertFalse(self.dial())
        self.ras.hangup.assert_called_once_with(5678)
        self.cancel.clear()
        self.ras.status.side_effect = None
        self.ras.status.return_value = SimpleNamespace(state=5, error=0)
        with patch.object(recovery.time, 'monotonic', side_effect=[0, 50]):
            with self.assertRaisesRegex(OSError, '超时'):
                self.dial()
        self.assertEqual(self.ras.hangup.call_args_list, [call(5678)] * 2)

    def test_wait_for_hangup_completion_and_bound_the_wait(self):
        self.ras.api.RasHangUpW.return_value = 0
        self.ras.status.side_effect = [object(), None]
        with patch.object(recovery.time, 'sleep'):
            self.assertTrue(recovery._Ras.hangup(self.ras, 5678))
        self.ras.status.side_effect = None
        self.ras.status.return_value = object()
        with patch.object(recovery.time, 'monotonic', side_effect=[0, 9]):
            self.assertFalse(recovery._Ras.hangup(self.ras, 5678))
