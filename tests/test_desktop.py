"""Desktop boundaries and lifetime checks without importing GUI dependencies."""
from contextlib import ExitStack, redirect_stdout, redirect_stderr
import io
import json
from pathlib import Path
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch
import urllib.error

from agent_switch import desktop
from agent_switch import __main__ as launcher


ORIGIN = 'http://127.0.0.1:19876'


class FakeEvent:
    def __init__(self):
        self.callbacks = []

    def __iadd__(self, callback):
        self.callbacks.append(callback)
        return self

    def fire(self, *args):
        return [callback(*args) for callback in self.callbacks]


class FakeWindow:
    def __init__(self):
        self.url = ORIGIN + '/#token=TEST-SESSION-SECRET'
        self.events = SimpleNamespace(initialized=FakeEvent(), closing=FakeEvent(), before_show=FakeEvent(), loaded=FakeEvent())
        self.native = SimpleNamespace(webview=SimpleNamespace(NavigationStarting=FakeEvent()), InvokeRequired=False)
        self._js_api = None
        self.exposed = {}
        self.dialog_result = None
        self.dialog_calls = []
        self.show = MagicMock()
        self.restore = MagicMock()
        self.hide = MagicMock()
        self.destroy = MagicMock()
        self.evaluate_js = MagicMock()
        self.create_confirmation_dialog = MagicMock(return_value=True)

    def get_current_url(self):
        return self.url

    def create_file_dialog(self, *args, **kwargs):
        self.dialog_calls.append((args, kwargs))
        return self.dialog_result

    def expose(self, *functions):
        self.exposed.update({function.__name__: function for function in functions})


class FakeWebview:
    FileDialog = SimpleNamespace(OPEN=10, SAVE=20, FOLDER=30)

    def __init__(self, window):
        self.window = window
        self.settings = {}
        self.create_options = None
        self.start_options = None
        self.during_start = None
        self.renderer = 'edgechromium'

    def create_window(self, title, url, **kwargs):
        self.create_options = {'title': title, 'url': url, **kwargs}
        self.window.url = url
        self.window._js_api = kwargs.get('js_api')
        return self.window

    def start(self, **kwargs):
        self.start_options = kwargs
        if any(value is False for value in self.window.events.initialized.fire(self.renderer)):
            return
        self.window.events.before_show.fire()
        self.window.events.loaded.fire()
        if self.during_start:
            self.during_start()


class FakeStore:
    def __init__(self, root):
        self.root = root
        self.values = {}

    def get_secret(self, name):
        return self.values.get(name)

    def put_secret(self, name, value):
        self.values[name] = value


class DesktopTests(unittest.TestCase):
    def setUp(self):
        temp_root = Path(__file__).resolve().parents[1] / '.test-tmp'
        temp_root.mkdir(exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=temp_root)
        self.root = Path(self.temp.name)
        self.store = FakeStore(self.root)
        self.app = SimpleNamespace(origin=ORIGIN, token='TEST-SESSION-SECRET', store=self.store,
                                   stop=threading.Event(), desktop_show=None)
        self.window = FakeWindow()
        self.webview = FakeWebview(self.window)
        self.host = desktop.DesktopHost(self.app, webview_module=self.webview, tray_module=SimpleNamespace())
        self.host.window = self.window
        self.host.icon_path = self.root / 'absent-test-icon.ico'

    def tearDown(self):
        self.temp.cleanup()

    def run_patches(self, tray_start=None):
        stack = ExitStack()
        stack.enter_context(patch.object(desktop, 'os', SimpleNamespace(name='nt', startfile=MagicMock())))
        stack.enter_context(patch.object(desktop, 'ctypes', SimpleNamespace(windll=SimpleNamespace(shell32=SimpleNamespace(
            SetCurrentProcessExplicitAppUserModelID=MagicMock())))))
        stack.enter_context(patch.object(desktop, 'webview2_available', return_value=True))
        stack.enter_context(patch.object(self.host, '_start_tray', side_effect=tray_start))
        return stack

    def test_document_allowlist_rejects_other_origins_schemes_and_endpoints(self):
        for url in (ORIGIN, ORIGIN + '/', ORIGIN + '/#token=x', ORIGIN + '/index.html#usage'):
            with self.subTest(url=url):
                self.assertTrue(desktop.local_document(url, ORIGIN))
        invalid = [None, {}, '', 'about:blank', 'file:///tmp/page.html', 'javascript:alert(1)',
                   'data:text/html,x', 'https://127.0.0.1:19876/', 'http://localhost:19876/',
                   'http://127.0.0.1:19877/', ORIGIN + '.evil.example/', ORIGIN + '/api/state',
                   ORIGIN + '/index.html?token=secret', 'http://user@127.0.0.1:19876/',
                   'http://127.0.0.1:19876@evil.example/', 'http://[invalid']
        for url in invalid:
            with self.subTest(url=url):
                self.assertFalse(desktop.local_document(url, ORIGIN))

    def test_native_navigation_cancels_external_destinations(self):
        for url, blocked in ((ORIGIN + '/', False), ('https://example.test', True),
                             (ORIGIN + '/api/state', True), ('file:///C:/secret', True)):
            args = SimpleNamespace(Uri=url, Cancel=False)
            self.host._navigation_starting(None, args)
            self.assertEqual(args.Cancel, blocked)

    def test_all_bridge_methods_reject_nonlocal_document(self):
        self.window.url = 'https://example.test/'
        methods = [lambda: self.host.bridge.desktop_info(), lambda: self.host.bridge.choose_path('codex_log'),
                   lambda: self.host.bridge.export_csv('a,b', 'usage.csv'), lambda: self.host.bridge.open_data_folder(),
                   lambda: self.host.bridge.open_checkin_site('site-id')]
        with patch.object(desktop, 'atomic_write') as write:
            for method in methods:
                with self.assertRaises(ValueError) as failure:
                    method()
                self.assertNotIn('TEST-SESSION-SECRET', str(failure.exception))
            write.assert_not_called()
        self.assertEqual(self.window.dialog_calls, [])
        self.host.window = None
        with self.assertRaises(ValueError):
            self.host.bridge.desktop_info()

    def test_desktop_info_contains_no_session_or_credentials(self):
        info = self.host.bridge.desktop_info()
        self.assertEqual(set(info), {'desktop', 'version', 'close_to_tray'})
        self.assertNotIn('TEST-SESSION-SECRET', json.dumps(info))
        self.host.tray_ready.set()
        self.assertTrue(self.host.bridge.desktop_info()['close_to_tray'])

    def test_open_checkin_site_uses_only_saved_https_destination(self):
        sites = [{'id': 'account', 'adapter': 'anyrouter', 'base_url': 'https://anyrouter.top'},
                 {'id': 'oauth', 'adapter': 'agentrouter', 'base_url': 'https://agentrouter.org'},
                 {'id': 'chatflows', 'adapter': 'chatflows', 'base_url': 'https://ai.chatflowsai.com'},
                 {'id': 'light', 'adapter': 'check_in', 'base_url': 'https://gogo.aiqingxiang.xyz'},
                 {'id': 'another', 'adapter': 'chatflows', 'base_url': 'https://another.test', 'page_path': '/account/daily'},
                 {'id': 'bad_path', 'adapter': 'check_in', 'base_url': 'https://another.test', 'page_path': '//other.test'},
                 {'id': 'invalid', 'adapter': 'newapi', 'base_url': 'file:///tmp/other'}]
        with patch.object(self.store, 'read', return_value={'sites': sites}, create=True), \
                patch.object(desktop.os, 'startfile', create=True) as open_url:
            self.assertTrue(self.host.bridge.open_checkin_site('account'))
            open_url.assert_called_once_with('https://anyrouter.top/profile')
            self.assertTrue(self.host.bridge.open_checkin_site('oauth'))
            self.assertEqual(open_url.call_args.args, ('https://agentrouter.org/login',))
            self.assertTrue(self.host.bridge.open_checkin_site('chatflows'))
            self.assertEqual(open_url.call_args.args, ('https://ai.chatflowsai.com/custom/daily-checkin',))
            self.assertTrue(self.host.bridge.open_checkin_site('light'))
            self.assertEqual(open_url.call_args.args, ('https://gogo.aiqingxiang.xyz/check-in',))
            self.assertTrue(self.host.bridge.open_checkin_site('another'))
            self.assertEqual(open_url.call_args.args, ('https://another.test/account/daily',))
            for invalid in ('invalid', 'bad_path', 'https://unknown.example/'):
                with self.assertRaises(ValueError):
                    self.host.bridge.open_checkin_site(invalid)
            self.assertEqual(open_url.call_count, 5)

    def test_path_dialog_is_bounded_cancellable_and_not_reentrant(self):
        self.assertIsNone(self.host.bridge.choose_path('codex_log'))
        self.window.dialog_result = (str(self.root / 'session.jsonl'),)
        self.assertEqual(self.host.bridge.choose_path('codex_log'), str(self.root / 'session.jsonl'))
        self.assertFalse(self.window.dialog_calls[-1][1]['allow_multiple'])
        with self.assertRaises(ValueError):
            self.host.bridge.choose_path('arbitrary_command')
        prior = len(self.window.dialog_calls)
        self.host.bridge._dialog_lock.acquire()
        try:
            self.assertIsNone(self.host.bridge.choose_path('codex_log'))
            self.assertFalse(self.host.bridge.export_csv('a,b', 'usage.csv'))
        finally:
            self.host.bridge._dialog_lock.release()
        self.assertEqual(len(self.window.dialog_calls), prior)

    def test_file_dialog_dispatches_to_sta_and_propagates_cancel_or_error(self):
        self.window.native.InvokeRequired = True
        self.window.native.Invoke = MagicMock(side_effect=lambda callback: callback())
        self.window.dialog_result = (str(self.root / 'chosen.jsonl'),)
        with patch.dict('sys.modules', {'System': SimpleNamespace(Action=lambda callback: callback)}):
            selected = self.host.bridge.choose_path('codex_log')
            self.assertEqual(selected, str(self.root / 'chosen.jsonl'))
            self.window.native.Invoke.assert_called_once()
            self.window.dialog_result = None
            self.assertIsNone(self.host.bridge.choose_path('codex_log'))
            with patch.object(self.window, 'create_file_dialog', side_effect=OSError('test dialog failure')):
                with self.assertRaises(OSError):
                    self.host.bridge.choose_path('codex_log')
        self.assertFalse(self.host.bridge._dialog_lock.locked())

    def test_subagent_workspace_dialog_selects_one_folder_or_cancels(self):
        self.assertIsNone(self.host.bridge.choose_path('subagent_workspace'))
        folder = str(self.root / '中文项目 demo')
        self.window.dialog_result = (folder,)
        self.assertEqual(self.host.bridge.choose_path('subagent_workspace'), folder)
        args, options = self.window.dialog_calls[-1]
        self.assertEqual(args, (self.webview.FileDialog.FOLDER,))
        self.assertFalse(options['allow_multiple'])
        self.assertEqual(options['file_types'], ())

    def test_csv_export_cancel_validation_and_utf8_bom(self):
        self.assertFalse(self.host.bridge.export_csv('a,b', 'usage.csv'))
        path = self.root / 'usage.csv'
        self.assertFalse(path.exists())
        self.window.dialog_result = (str(path),)
        self.assertTrue(self.host.bridge.export_csv('模型,token\nmodel,10', '../unsafe.csv'))
        self.assertEqual(self.window.dialog_calls[-1][1]['save_filename'], 'agent-switch-usage.csv')
        self.assertEqual(path.read_bytes(), '\ufeff模型,token\nmodel,10'.encode('utf-8'))
        self.window.dialog_result = str(path)
        self.assertTrue(self.host.bridge.export_csv('\ufeffa,b', 'usage.csv'))
        self.assertEqual(path.read_bytes(), '\ufeffa,b'.encode('utf-8'))
        self.window.dialog_result = (str(self.root / 'not-a-csv.exe'),)
        with self.assertRaises(ValueError):
            self.host.bridge.export_csv('a,b', 'usage.csv')
        self.assertFalse((self.root / 'not-a-csv.exe').exists())
        for invalid in (None, b'a,b', 'a' * (10 * 1024 * 1024 + 1)):
            with self.assertRaises(ValueError):
                self.host.bridge.export_csv(invalid, 'usage.csv')
        self.assertFalse(self.host.bridge._dialog_lock.locked())

    def test_close_to_tray_notifies_once_and_missing_tray_allows_close(self):
        self.host.tray = MagicMock()
        self.host.tray_ready.set()
        self.assertFalse(self.host.on_closing())
        self.assertFalse(self.host.on_closing())
        self.assertEqual(self.window.hide.call_count, 2)
        self.host.tray.notify.assert_called_once()
        self.assertFalse(self.app.stop.is_set())
        self.host.tray_ready.clear()
        self.assertTrue(self.host.on_closing())
        self.host.tray_ready.set()
        self.host.exiting = True
        self.assertTrue(self.host.on_closing())

    def test_explicit_quit_can_cancel_and_destroys_only_once(self):
        self.window.create_confirmation_dialog.return_value = False
        self.host.request_exit()
        self.assertFalse(self.host.exiting)
        self.window.destroy.assert_not_called()
        self.window.create_confirmation_dialog.return_value = True
        self.host.request_exit()
        self.assertTrue(self.host.exiting)
        self.window.destroy.assert_called_once()
        self.host.request_exit()
        self.window.destroy.assert_called_once()

    def test_tray_navigation_uses_only_known_pages(self):
        self.host.show('usage')
        self.assertIn('navigate("usage")', self.window.evaluate_js.call_args.args[0])
        with self.assertRaises(ValueError):
            self.host.show('usage");stealSecrets();//')
        self.assertEqual(self.window.evaluate_js.call_count, 1)

    def test_run_exposes_only_exact_methods_and_cleans_session(self):
        tray = MagicMock()
        def start_tray():
            self.host.tray = tray
            self.host.tray_ready.set()
        def running():
            self.assertTrue(callable(self.app.desktop_show))
            self.assertEqual(self.store.get_secret('desktop-session'), {'origin': ORIGIN, 'token': self.app.token})
        self.webview.during_start = running
        output = io.StringIO()
        with self.run_patches(start_tray), redirect_stdout(output), redirect_stderr(output):
            self.host.run()
        self.assertIsNone(self.window._js_api, 'Passing an object graph to js_api permits private nested-method dispatch')
        self.assertEqual(set(self.window.exposed), {'desktop_info', 'choose_path', 'export_csv', 'open_data_folder', 'open_checkin_site'})
        self.assertFalse(self.webview.start_options['debug'])
        self.assertTrue(self.webview.start_options['private_mode'])
        self.assertFalse(self.webview.settings['ALLOW_DOWNLOADS'])
        self.assertNotIn('TEST-SESSION-SECRET', output.getvalue())
        self.assertTrue(self.host.exiting)
        self.assertIsNone(self.app.desktop_show)
        self.assertFalse(self.host.tray_ready.is_set())
        tray.stop.assert_called_once()
        self.assertEqual(self.store.get_secret('desktop-session'), {'inactive': True})

    def test_tray_launch_hides_window_only_when_accessible(self):
        with self.run_patches(self.host.tray_ready.set):
            self.host.run(start_in_tray=True)
        self.assertTrue(self.webview.create_options['hidden'])

    def test_tray_start_failure_degrades_to_closeable_window(self):
        with self.run_patches(ImportError('test missing tray')):
            self.host.run(start_in_tray=True)
        self.assertFalse(self.window.hidden)
        self.assertIsNotNone(self.webview.start_options)
        self.assertTrue(self.host.on_closing())
        self.assertIsNone(self.app.desktop_show)
        self.assertEqual(self.store.get_secret('desktop-session'), {'inactive': True})

    def test_missing_pystray_package_keeps_window_usable(self):
        self.host.tray_module = None
        with self.run_patches(), patch.dict('sys.modules', {'pystray': None}):
            self.host.run()
        self.assertIsNone(self.host.tray_module)
        self.assertIsNotNone(self.webview.start_options)
        self.assertTrue(self.host.on_closing())

    def test_fake_tray_thread_sets_ready_and_clears_it_on_stop(self):
        stopped = threading.Event()
        class Tray:
            def __init__(self, name, image, title, menu):
                self.menu = menu
                self.visible = False
            def run(self, setup):
                setup(self)
                stopped.wait(2)
            def stop(self):
                stopped.set()
        menu = MagicMock(side_effect=lambda *items: items)
        menu.SEPARATOR = object()
        self.host.tray_module = SimpleNamespace(Menu=menu,
            MenuItem=lambda title, callback, **kw: SimpleNamespace(title=title, callback=callback), Icon=Tray)
        pil = SimpleNamespace(Image=SimpleNamespace(open=MagicMock(return_value=object())))
        try:
            with patch.dict('sys.modules', {'PIL': pil}):
                self.host._start_tray()
            self.assertTrue(self.host.tray_ready.is_set())
            self.assertTrue(self.host.tray.visible)
            usage = next(item for item in self.host.tray.menu if getattr(item, 'title', None) == '调用明细')
            usage.callback(self.host.tray, usage)
            self.assertIn('navigate("usage")', self.window.evaluate_js.call_args.args[0])
        finally:
            if self.host.tray:
                self.host.tray.stop()
            if self.host._tray_thread:
                self.host._tray_thread.join(2)
        self.assertFalse(self.host.tray_ready.is_set())
        self.assertFalse(self.host._tray_thread.is_alive())

    def test_native_hook_failure_stops_window_and_cleans_session(self):
        self.window.native = object()
        with self.run_patches(), self.assertRaises(ValueError):
            self.host.run()
        self.window.destroy.assert_called_once()
        self.assertIsNone(self.app.desktop_show)
        self.assertEqual(self.store.get_secret('desktop-session'), {'inactive': True})

    def test_prestart_secret_failure_still_cleans_up(self):
        tray = MagicMock()
        def start_tray():
            self.host.tray = tray
            self.host.tray_ready.set()
        original_put = self.store.put_secret
        def fail_active(name, value):
            if value.get('token'):
                raise OSError('test write failure')
            original_put(name, value)
        with self.run_patches(start_tray), patch.object(self.store, 'put_secret', side_effect=fail_active):
            with self.assertRaises(OSError):
                self.host.run()
        tray.stop.assert_called_once()
        self.assertIsNone(self.app.desktop_show)
        self.assertFalse(self.host.tray_ready.is_set())

    def test_tray_stop_exception_cannot_skip_session_invalidation(self):
        tray = MagicMock()
        tray.stop.side_effect = RuntimeError('test stop failure')
        def start_tray():
            self.host.tray = tray
            self.host.tray_ready.set()
        with self.run_patches(start_tray):
            self.host.run()
        self.assertFalse(self.host.tray_ready.is_set())
        self.assertIsNone(self.app.desktop_show)
        self.assertEqual(self.store.get_secret('desktop-session'), {'inactive': True})

    def test_preflight_failure_and_unexpected_renderer_fail_closed(self):
        with self.run_patches(), patch.object(desktop, 'webview2_available', return_value=False):
            with self.assertRaises(ValueError):
                self.host.run()
        self.assertIsNone(self.webview.create_options)
        self.webview.renderer = 'mshtml'
        with self.run_patches(), self.assertRaises(ValueError):
            self.host.run()
        self.assertEqual(self.window.events.loaded.callbacks, [self.host._on_loaded])
        self.window.evaluate_js.assert_not_called()
        self.assertIsNone(self.app.desktop_show)
        self.assertEqual(self.store.get_secret('desktop-session'), {'inactive': True})

    def test_optional_icon_error_does_not_disable_navigation_guard(self):
        self.host.icon_path = self.root / 'test-icon.ico'
        self.host.icon_path.write_bytes(b'not-a-real-icon')
        with patch.dict('sys.modules', {'System.Drawing': None}):
            self.host._before_show()
        self.assertFalse(self.host._hook_error)
        self.assertEqual(self.window.native.webview.NavigationStarting.callbacks, [self.host._navigation_starting])

    def test_focus_existing_is_loopback_only_and_disables_system_proxy(self):
        for origin in ('https://example.test', 'http://localhost:19876', 'http://127.0.0.1:19876@evil.test',
                       'http://127.0.0.1:19876/?token=x', 'http://[::1]:19876'):
            self.store.values['desktop-session'] = {'origin': origin, 'token': 'PRIVATE-TOKEN'}
            with patch.object(desktop.urllib.request, 'build_opener') as factory:
                self.assertFalse(desktop.focus_existing(self.store))
                factory.assert_not_called()
        self.store.values['desktop-session'] = {'origin': ORIGIN, 'token': 'PRIVATE-TOKEN'}
        response = MagicMock(status=200)
        response.__enter__.return_value = response
        opener = MagicMock()
        opener.open.return_value = response
        with patch.object(desktop.urllib.request, 'build_opener', return_value=opener) as factory:
            self.assertTrue(desktop.focus_existing(self.store))
        request = opener.open.call_args.args[0]
        self.assertEqual(request.full_url, ORIGIN + '/api/desktop/show')
        self.assertEqual(request.get_header('X-agent-switch-token'), 'PRIVATE-TOKEN')
        self.assertNotIn('PRIVATE-TOKEN', request.full_url)
        self.assertTrue(any(getattr(arg, 'proxies', None) == {} for arg in factory.call_args.args))
        with patch.object(desktop.urllib.request, 'build_opener', return_value=opener):
            opener.open.side_effect = urllib.error.URLError('PRIVATE-TOKEN')
            self.assertFalse(desktop.focus_existing(self.store))


class RuntimePreflightTests(unittest.TestCase):
    def test_preflight_only_reads_stable_runtime_and_net_registry(self):
        stable = r'Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}'
        net_path = r'SOFTWARE\Microsoft\NET Framework Setup\NDP\v4\Full'
        def run_case(release, version, machine=False):
            entries = {}
            if release is not None:
                entries[('machine', net_path, 'Release')] = release
            if version is not None:
                entries[('machine' if machine else 'user', ('SOFTWARE\\WOW6432Node\\' if machine else 'SOFTWARE\\') + stable, 'pv')] = version
            calls = []
            class Key:
                def __init__(self, hive, path):
                    self.hive, self.path = hive, path
                def __enter__(self):
                    return self
                def __exit__(self, *args):
                    return False
            def open_key(hive, path):
                calls.append((hive, path))
                if not any(k[:2] == (hive, path) for k in entries):
                    raise FileNotFoundError()
                return Key(hive, path)
            registry = SimpleNamespace(HKEY_CURRENT_USER='user', HKEY_LOCAL_MACHINE='machine', OpenKey=open_key,
                                       QueryValueEx=lambda key, name: (entries[(key.hive, key.path, name)], 1))
            with patch.object(desktop, 'os', SimpleNamespace(name='nt')), patch.dict('sys.modules', {'winreg': registry}):
                result = desktop.webview2_available()
            return result, calls
        for release, version, expected in ((394802, '130.0.1.2', True), (394801, '130.0.1.2', False),
                                            (528040, '0.0.0.0', False), (528040, 'invalid', False),
                                            (None, '130.0.1.2', False), (528040, None, False)):
            with self.subTest(release=release, version=version):
                self.assertEqual(run_case(release, version)[0], expected)
        self.assertTrue(run_case(528040, '130.0.1.2', machine=True)[0])


class FakeThread:
    def __init__(self, **kwargs):
        self.alive = False
    def start(self):
        self.alive = True
    def is_alive(self):
        return self.alive
    def join(self, timeout=None):
        self.alive = False


class LauncherTests(unittest.TestCase):
    def setUp(self):
        self.store = SimpleNamespace(root=Path.cwd())
        self.guard = MagicMock()
        self.app = SimpleNamespace(origin=ORIGIN, token='PRIVATE-TOKEN', stop=threading.Event(),
                                   history=MagicMock(), start_scheduler=MagicMock(), antigravity=MagicMock())
        def close_app():
            self.app.stop.set()
            self.app.history.close()
        self.app.close = MagicMock(side_effect=close_app)
        self.server = MagicMock()
        self.host = MagicMock()
        self.errors = []

    def patched(self):
        stack = ExitStack()
        stack.enter_context(patch.object(launcher, 'Store', return_value=self.store))
        stack.enter_context(patch.object(launcher, 'InstanceGuard', return_value=self.guard))
        stack.enter_context(patch.object(launcher, 'Application', return_value=self.app))
        stack.enter_context(patch.object(launcher, 'make_server', return_value=self.server))
        stack.enter_context(patch.object(launcher, 'threading', SimpleNamespace(Thread=FakeThread)))
        stack.enter_context(patch.object(desktop, 'DesktopHost', return_value=self.host))
        stack.enter_context(patch.object(desktop, 'show_error', side_effect=self.errors.append))
        return stack

    def test_desktop_starts_with_automatic_agy_entry_but_headless_server_skips_it(self):
        with self.patched():
            self.assertEqual(launcher.main([]), 0)
            self.app.antigravity.cli.ensure_shim.assert_called_once_with()
            with patch('builtins.print'):
                self.assertEqual(launcher.main(['--headless']), 0)
            self.app.antigravity.cli.ensure_shim.assert_called_once_with()

    def test_main_desktop_failure_stops_server_and_releases_guard_without_secret(self):
        self.host.run.side_effect = RuntimeError('PRIVATE-TOKEN and INTERNAL-PATH')
        with self.patched():
            self.assertEqual(launcher.main([]), 1)
        self.assertTrue(self.app.stop.is_set())
        self.server.shutdown.assert_called_once()
        self.server.server_close.assert_called_once()
        self.guard.close.assert_called_once()
        self.assertNotIn('PRIVATE-TOKEN', ' '.join(self.errors))
        self.assertNotIn('INTERNAL-PATH', ' '.join(self.errors))

    def test_port_and_application_start_errors_release_acquired_guard(self):
        with self.patched(), patch.object(launcher, 'make_server', side_effect=OSError('PRIVATE-TOKEN')):
            self.assertEqual(launcher.main([]), 1)
        self.guard.close.assert_called_once()
        self.assertTrue(self.app.stop.is_set())
        self.guard.reset_mock()
        with self.patched(), patch.object(launcher, 'Application', side_effect=ValueError('PRIVATE-TOKEN')):
            self.assertEqual(launcher.main([]), 1)
        self.guard.close.assert_called_once()
        self.assertNotIn('PRIVATE-TOKEN', ' '.join(self.errors))

    def test_second_instance_focuses_existing_without_starting_service(self):
        self.guard.acquire.side_effect = ValueError('locked')
        with self.patched(), patch.object(desktop, 'focus_existing', return_value=True) as focus:
            self.assertEqual(launcher.main([]), 0)
        focus.assert_called_once_with(self.store)
        self.host.run.assert_not_called()
        self.server.serve_forever.assert_not_called()
        self.assertEqual(self.errors, [])

    def test_unwritable_data_directory_produces_redacted_error(self):
        with self.patched(), patch.object(launcher, 'Store', side_effect=OSError('PRIVATE-DIRECTORY-DETAIL')):
            self.assertEqual(launcher.main([]), 1)
        self.host.run.assert_not_called()
        self.assertTrue(self.errors)
        self.assertNotIn('PRIVATE-DIRECTORY-DETAIL', ' '.join(self.errors))

    def test_instance_lock_io_error_is_redacted_and_guard_closed(self):
        self.guard.acquire.side_effect = OSError('PRIVATE-LOCK-PATH')
        with self.patched():
            self.assertEqual(launcher.main([]), 1)
        self.guard.close.assert_called_once()
        self.host.run.assert_not_called()
        self.assertNotIn('PRIVATE-LOCK-PATH', ' '.join(self.errors))

    def test_shutdown_and_socket_close_errors_still_release_guard(self):
        for method in ('shutdown', 'server_close'):
            with self.subTest(method=method):
                self.guard.reset_mock()
                self.server.reset_mock(side_effect=True)
                getattr(self.server, method).side_effect = OSError('PRIVATE-CLEANUP-DETAIL')
                with self.patched():
                    self.assertEqual(launcher.main([]), 1)
                self.server.server_close.assert_called_once()
                self.guard.close.assert_called_once()
                self.assertNotIn('PRIVATE-CLEANUP-DETAIL', ' '.join(self.errors))

    def test_helper_cleanup_error_still_closes_socket_and_releases_guard(self):
        self.app.close.side_effect = OSError('PRIVATE-HELPER-DETAIL')
        with self.patched():
            self.assertEqual(launcher.main([]), 1)
        self.server.shutdown.assert_called_once()
        self.server.server_close.assert_called_once()
        self.guard.close.assert_called_once()
        self.assertNotIn('PRIVATE-HELPER-DETAIL', ' '.join(self.errors))


if __name__ == '__main__':
    unittest.main()
