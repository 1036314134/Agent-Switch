"""Exercise broadband settings in WebView2 without touching a network connection."""
import os
import threading
import time
import unittest
from unittest.mock import patch


@unittest.skipUnless(os.name == "nt" and os.environ.get("AGENT_SWITCH_WEBVIEW_TESTS") == "1",
                     "requires the Windows desktop environment and AGENT_SWITCH_WEBVIEW_TESTS=1")
class NetworkMonitorUiTest(unittest.TestCase):
    def test_edits_and_saved_status_survive_background_reads(self):
        import webview
        from test_server import ServerTests

        backend = ServerTests()
        backend.setUp()
        self.addCleanup(backend.tearDown)
        state = dict(enabled=False, interval_seconds=60, profile="", profiles=["校园宽带", "备用宽带"],
                     state="disabled", message="自动重拨已关闭", last_checked_at=None, last_attempt_at=None)
        hold_read = threading.Event()
        read_in_flight = threading.Event()
        resume = threading.Event()
        saves = []

        def status():
            snapshot = dict(state)
            if hold_read.is_set():
                read_in_flight.set()
                resume.wait(10)
            return snapshot

        def save(data):
            saves.append(data)
            state.update(data, state="checking" if data["enabled"] else "disabled", message="设置已保存")
            return dict(state)

        window = webview.create_window("宽带重拨测试", backend.app.origin + "/#token=" + backend.app.token, hidden=True)
        js = window.evaluate_js
        errors = []

        def wait(expression):
            deadline = time.monotonic() + 10
            while not js(expression):
                if time.monotonic() >= deadline:
                    self.fail(expression)
                time.sleep(.05)

        def verify():
            try:
                self.assertTrue(window.events.loaded.wait(20))
                wait("typeof window.AgentSwitchDesktop?.navigate === 'function'")
                js("""window.openSettings = () => document.querySelector('nav [data-page=settings]').click();
                      window.form = document.querySelector('#network-monitor-form');
                      window.fields = form.elements; window.openSettings()""")
                wait("!document.querySelector('#network-monitor-controls').disabled")
                self.assertEqual(js("fields.profile.options.length"), 3)
                self.assertEqual(js("fields.interval_seconds.value"), "60")
                js("""fields.enabled.click(); fields.profile.value = '校园宽带';
                      fields.interval_seconds.value = 8; form.requestSubmit()""")
                self.assertFalse(js("form.checkValidity()"))
                self.assertEqual(saves, [])
                state.update(state="portal", message="请完成网页认证", profiles=["校园宽带", "新增连接"])
                js("fields.interval_seconds.value = 27; openSettings()")
                wait("document.querySelector('#network-monitor-message').textContent === '请完成网页认证'")
                self.assertEqual(js("fields.interval_seconds.value"), "27")
                self.assertEqual(js("fields.profile.value"), "校园宽带")
                self.assertEqual(js("fields.profile.options[2].value"), "新增连接")

                hold_read.set()
                js("openSettings()")
                self.assertTrue(read_in_flight.wait(5))
                js("form.requestSubmit()")
                wait("document.querySelector('#network-monitor-state').textContent === '检测中'")
                self.assertEqual(saves, [dict(enabled=True, interval_seconds=27, profile="校园宽带")])
                hold_read.clear()
                resume.set()
                # The stale GET completes after the POST.
                time.sleep(.2)
                self.assertEqual(js("document.querySelector('#network-monitor-state').textContent"), "检测中")

                state.update(profiles=[], profiles_error="暂时无法读取连接", last_checked_at="2026-01-01T09:19:53Z")
                js("openSettings()")
                wait("document.querySelector('#network-monitor-profile-help').textContent === '暂时无法读取连接'")
                self.assertEqual(js("fields.profile.selectedOptions[0].text"), "校园宽带（当前不可用）")
                self.assertTrue(js("document.querySelector('#network-monitor-checked').textContent.endsWith(':53')"))
                js("fields.enabled.click(); form.requestSubmit()")
                wait("document.querySelector('#network-monitor-state').textContent === '已关闭'")
                self.assertFalse(saves[-1]["enabled"])
            except BaseException as error:
                errors.append(error)
            finally:
                resume.set()
                window.destroy()

        with patch.object(backend.app, "network_status", status), patch.object(backend.app, "save_network_settings", save):
            webview.start(verify, gui="edgechromium", private_mode=True, storage_path=str(backend.root / "webview"))
        if errors:
            raise errors[0]
