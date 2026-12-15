"""Exercise the shared usage filters against isolated telemetry in Windows WebView2."""
from datetime import datetime, timezone
import os
import time
import unittest


@unittest.skipUnless(os.name == "nt" and os.environ.get("AGENT_SWITCH_WEBVIEW_TESTS") == "1",
                     "requires the Windows desktop environment and AGENT_SWITCH_WEBVIEW_TESTS=1")
class UsageFiltersUiTest(unittest.TestCase):
    def test_multi_select_filters_share_totals_trends_and_rows(self):
        import webview
        from test_server import ServerTests

        backend = ServerTests()
        backend.setUp()
        self.addCleanup(backend.tearDown)
        stamp = datetime.now(timezone.utc).isoformat()

        def record(model, provider, source, status, tokens):
            backend.app.telemetry.record(dict(timestamp=stamp, request_model=model, provider_id=provider,
                                              provider_name=provider, source=source, status=status,
                                              input_tokens=tokens, output_tokens=0, request_id=f"test-{tokens}"))

        record("alpha", "one", "proxy", "success", 1)
        record("beta", "two", "codex_session", "error", 2)
        record("beta", "three", "proxy", "incomplete", 4)
        record("gamma", "one", "antigravity_session", "success", 8)
        record("gamma", "two", "proxy", "error", 16)
        record("alpha", "one", "antigravity_session", "incomplete", 32)
        window = webview.create_window("Usage filter test", backend.app.origin + "/#token=" + backend.app.token,
                                       hidden=True)
        js = window.evaluate_js
        errors = []

        def wait(expression):
            deadline = time.monotonic() + 10
            while not js(expression):
                if time.monotonic() > deadline:
                    self.fail(expression)
                time.sleep(.05)

        def result(count, tokens, page="usage"):
            wait(f"document.querySelectorAll('#{page}-events tbody tr').length === {count} && "
                 f"document.querySelectorAll('#{page}-stats .stat-value')[1]?.textContent === '{tokens}'")
            if page == "usage" and count:
                self.assertTrue(js(f"""[...document.querySelectorAll('#usage-trend .trend-point')].some(
                    point => point.getAttribute('aria-label').includes('输入 {tokens}　'))"""))

        def pick(menu, value):
            selector = f"#{menu} input[value={value}]"
            wait(f"document.querySelector('{selector}')?.checkVisibility()")
            js(f"document.querySelector('{selector}').click()")

        def open_filters():
            js("document.querySelector('#usage-filter-button').click()")
            wait("document.querySelector('#modal').open")

        def apply_filters():
            js("document.querySelector('.usage-filters button[type=submit]').click()")
            wait("!document.querySelector('#modal').open")

        def verify():
            try:
                self.assertTrue(window.events.loaded.wait(20))
                wait("typeof window.AgentSwitchDesktop?.navigate === 'function'")
                js("""window.checkedValues = id => [...document.querySelectorAll('#' + id + ' input:checked')]
                        .map(input => input.value).sort();
                      document.querySelector('nav [data-page=usage]').click()""")
                result(6, 63)
                self.assertEqual(js("document.querySelectorAll('#usage-time-controls button').length"), 1)
                open_filters()
                pick("usage-model", "alpha")
                pick("usage-model", "beta")
                self.assertEqual(js("checkedValues('usage-model')"), ["alpha", "beta"])
                result(6, 63)
                apply_filters()
                result(4, 39)
                open_filters()
                self.assertEqual(js("checkedValues('usage-model')"), ["alpha", "beta"])
                pick("usage-provider", "one")
                pick("usage-provider", "two")
                apply_filters()
                result(3, 35)
                open_filters()
                self.assertEqual(js("checkedValues('usage-provider')"), ["one", "two"])

                pick("usage-source", "proxy")
                pick("usage-source", "codex_session")
                pick("usage-status", "error")
                apply_filters()
                result(1, 2)
                open_filters()
                pick("usage-status", "success")
                apply_filters()
                js("""const period = document.querySelector('#usage-period');
                      period.value = 'all'; period.dispatchEvent(new Event('change'))""")
                result(2, 3)
                self.assertEqual(js("document.querySelector('#usage-period').value"), "all")
                js("document.querySelector('nav [data-page=overview]').click()")
                result(2, 3, "overview")
                open_filters()
                self.assertEqual(js("checkedValues('usage-source')"), ["codex_session", "proxy"])
                self.assertEqual(js("checkedValues('usage-status')"), ["error", "success"])
                js("document.querySelector('#modal-close').click()")
                js("document.querySelector('nav [data-page=usage]').click()")
                result(2, 3)

                record("delta", "one", "proxy", "success", 64)
                js("document.querySelector('#refresh-button').click()")
                wait("document.querySelector('#refresh-button').disabled === false")
                open_filters()
                wait("""document.querySelector('#usage-model input[value="delta"]') !== null""")
                result(2, 3)
                self.assertEqual(js("checkedValues('usage-model')"), ["alpha", "beta"])
                js("document.querySelector('#usage-model .usage-facet-clear').click()")
                self.assertEqual(js("checkedValues('usage-model')"), [])
                self.assertEqual(js("checkedValues('usage-provider')"), ["one", "two"])
                apply_filters()
                result(4, 83)
                js("""const search = document.querySelector('#usage-search'); search.value = 'no-such-call';
                      search.dispatchEvent(new Event('input', {bubbles: true}))""")
                wait("document.querySelector('#usage-events').textContent.includes('没有匹配的调用')")
                js("document.querySelector('#usage-events button').click()")
                result(7, 127)
                open_filters()
                for menu in ("usage-model", "usage-provider", "usage-source", "usage-status"):
                    self.assertEqual(js(f"checkedValues('{menu}')"), [])
            except BaseException as exc:
                errors.append(exc)
            finally:
                window.destroy()

        webview.start(verify, gui="edgechromium", private_mode=True, storage_path=str(backend.root / "webview"))
        if errors:
            raise errors[0]
