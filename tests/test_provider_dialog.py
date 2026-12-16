"""Exercise the provider forms against an isolated store in Windows WebView2."""
import json
import os
import time
import unittest
from unittest.mock import patch


@unittest.skipUnless(os.name == "nt" and os.environ.get("AGENT_SWITCH_WEBVIEW_TESTS") == "1",
                     "requires the Windows desktop environment and AGENT_SWITCH_WEBVIEW_TESTS=1")
class ProviderDialogTest(unittest.TestCase):
    def test_separate_client_providers(self):
        import webview
        from test_server import ServerTests

        backend = ServerTests()
        backend.setUp()
        self.addCleanup(backend.tearDown)
        window = webview.create_window("Provider test", backend.app.origin + "/#token=" + backend.app.token,
                                       width=1180, height=780, hidden=True)
        js = window.evaluate_js
        errors = []
        operations = []
        post = backend.app.post

        def handle(path, body):
            if path in ("/api/antigravity/launch", "/api/antigravity/last-request", "/api/codex/switch", "/api/codex-cli/switch"):
                operations.append((path, body))
                return {"event": None}
            return post(path, body)

        def catalog(url, headers):
            self.assertEqual(url, "http://127.0.0.1:9876/v1/models")
            key = headers["Authorization"].split(" ")[1]
            self.assertIn(key, ("codex-key", "antigravity-key"))
            return {"data": [{"id": key + "-model"}]}

        def wait(expression):
            deadline = time.monotonic() + 12
            while not js(expression):
                if time.monotonic() >= deadline:
                    self.fail(expression)
                time.sleep(.05)

        def click(selector):
            js("document.querySelector(" + json.dumps(selector) + ").click()")

        def wait_count(selector, count):
            wait(f"document.querySelectorAll({json.dumps(selector)}).length === {count}")

        def save(fields):
            js(f"""(() => {{
                const form = document.querySelector('#modal form');
                for (const [name, value] of Object.entries({json.dumps(fields)})) {{
                    if (name === 'model') form.querySelector('.provider-model-row input').value = value;
                    else form.elements[name].value = value;
                }}
                form.requestSubmit();
            }})()""")
            wait("!document.querySelector('#modal').open")

        def verify_overview(theme):
            click("#manage-appearance")
            click(f'#theme-options [data-choice="{theme}"]')
            wait(f"document.documentElement.dataset.theme === '{theme}' && "
                 "document.querySelector('#appearance-status').textContent === '已保存'")
            click('nav [data-page="overview"]')
            names = ["Codex App", "Codex CLI", "Antigravity App", "Antigravity CLI", "Claude CLI", "DeepSeek Harness"]
            self.assertEqual(js("""[...document.querySelectorAll('#overview-clients .client-link')]
                                    .map(link => link.title)"""),
                             [f"管理 {name} · 0 个账号 · 1 个服务商" for name in names[:3]] +
                             ["管理 Antigravity CLI · 1 个服务商", "管理 Claude CLI · 0 个服务商", "管理 DeepSeek Harness · 0 个服务商"], theme)
            self.assertEqual(js("""[...document.querySelectorAll('#overview-clients .client-add')]
                                    .map(add => add.getAttribute('aria-label'))"""),
                             [f"添加 {name} 服务商" for name in names], theme)
            # The full-card link must not intercept the add button in any layout.
            blocked = js("""(() => {
                const selectors = ['#usage-period', '#usage-filter-button', '#refresh-button', '#network-monitor-shortcut'];
                const controls = selectors.map(selector => document.querySelector(selector));
                controls.push(...document.querySelectorAll('#overview-clients button'));
                return controls.filter(control => {
                    const r = control.getBoundingClientRect();
                    const hit = document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2);
                    if (!r.width || !r.height || !control.contains(hit)) return true;
                    const card = control.closest('.client-card');
                    if (!card) return false;
                    const bounds = card.getBoundingClientRect();
                    return r.left < bounds.left || r.right > bounds.right ||
                           r.top < bounds.top || r.bottom > bounds.bottom;
                }).map(control => control.id || control.title);
            })()""")
            self.assertEqual(blocked, [], theme)
            click('#overview-clients [data-client="codex_cli"] .client-add')
            self.assertEqual(js("document.querySelector('#modal-title').textContent"), "添加 Codex 服务商")
            click("#modal-close")
            if theme == "orange":
                click("#nav-clients .nav-trigger")
            wait("document.querySelector('nav [data-page=codex-cli]').checkVisibility()")
            click('nav [data-page="codex-cli"]')
            wait("document.querySelector('#codex-cli-providers .switch-edit').checkVisibility()")
            if theme == "orange":
                wait_count("#codex-cli-providers .provider-choice", 1)
                wait_count("#codex-cli-providers .provider-inspector .provider-card", 1)
            click('nav [data-page="overview"]')

        def verify():
            try:
                self.assertTrue(window.events.loaded.wait(20))
                wait("document.querySelector('#connection span').textContent === '本地已连接'")
                js("document.body.classList.add('is-desktop')")
                self.assertEqual(js("""[...document.querySelectorAll('#overview-clients .client-link h2')]
                                        .map(node => node.textContent)"""),
                                 ["Codex App", "Codex CLI", "Antigravity App", "Antigravity CLI", "Claude CLI", "DeepSeek Harness"])
                self.assertTrue(js("""(() => {
                    const card = document.querySelector('#overview-clients [data-client=codex_cli] svg path');
                    const nav = document.querySelector('nav [data-page=codex-cli] svg path');
                    return !!card && card.getAttribute('d') === nav?.getAttribute('d');
                })()"""))
                ids = {}
                for client, short, label in (("codex", "codex", "Codex App"), ("antigravity", "agy", "Antigravity")):
                    host = f"#{short}-providers"
                    wait(f"""(() => {{
                        const icons = [document.querySelector('#overview-clients [data-client="{client}"] .client-link img'),
                            document.querySelector('nav [data-page="{client}"] img'),
                            document.querySelector('#page-{client} .switch-product img')];
                        return icons.every(icon => icon?.naturalWidth > 0 && icon.currentSrc === icons[0].currentSrc);
                    }})()""")
                    title = "Antigravity App" if client == "antigravity" else label
                    click(f'#overview-clients [aria-label="添加 {title} 服务商"]')
                    dialog_client = "Codex" if client == "codex" else label
                    self.assertEqual(js("document.querySelector('#modal-title').textContent"), f"添加 {dialog_client} 服务商")
                    protocols = js("[...document.querySelector('#modal [name=protocol]').options].map(x=>x.value)")
                    self.assertEqual(protocols, ["openai"] if client == "codex" else ["openai", "gemini"])
                    save({"name": "Same relay", "base_url": "http://127.0.0.1:9876/v1", "model": "same",
                          "api_key": client + "-key"})
                    wait_count(host + " .provider-card", 1)
                    click(f'nav [data-page="{client}"]')
                    click(host + " .switch-edit")
                    self.assertEqual(js("document.querySelector('#modal [name=api_key]').value"), "")
                    js("[...document.querySelectorAll('#modal button')].find(b=>b.textContent.includes('获取模型')).click()")
                    wait_count("#modal select[multiple] option", 1)
                    self.assertEqual(js("document.querySelector('#modal select[multiple] option').value"),
                                     client + "-key-model")
                    js("document.querySelector('#modal select[multiple] option').selected=true")
                    js("[...document.querySelectorAll('#modal button')].find(b=>b.textContent==='添加所选模型').click()")
                    save({})
                    details = json.dumps(host + " .switch-row-details")
                    wait(f"document.querySelector({details})?.textContent.includes('{client}-key-model')")
                    self.assertTrue(js(f"document.querySelector({details}).hidden"))
                    click(host + " .switch-more")
                    self.assertEqual(js(f"""[...document.querySelector({details}).querySelectorAll('dt')]
                                          .find(node => node.textContent === '模型').nextElementSibling.textContent"""),
                                     f"same、{client}-key-model")
                    click(host + " .switch-more")
                    ids[client] = js("document.querySelector(" + json.dumps(host + " .provider-card") + ").dataset.rowId")
                    click('nav [data-page="overview"]')
                self.assertNotEqual(ids["codex"], ids["antigravity"])
                for theme in ("night", "orange", "sky"):
                    verify_overview(theme)

                click('nav [data-page="codex"]')
                click("#codex-providers .switch-enable")
                wait("!document.querySelector('#codex-providers .switch-enable').disabled")
                self.assertEqual(operations[-1], ("/api/codex/switch", {"kind": "provider", "id": ids["codex"]}))
                click("#codex-group-tab")
                click("#codex-aggregation-config")
                wait_count("#modal .aggregation-choice", 1)
                self.assertEqual(js("document.querySelector('#modal [name=default_id]').value"), ids["codex"])
                click("#modal-close")

                click('nav [data-page="codex-cli"]')
                wait("!document.querySelector('#page-codex-cli').hidden")
                wait_count("#codex-cli-providers .provider-card", 1)
                click("#codex-cli-providers .switch-enable")
                wait("!document.querySelector('#codex-cli-providers .switch-enable').disabled")
                self.assertEqual(operations[-1], ("/api/codex-cli/switch", {"kind": "provider", "id": ids["codex"]}))

                click('nav [data-page="antigravity"]')
                click("#page-antigravity [data-action=provider-add]")
                js("document.querySelector('#modal [name=protocol]').value='gemini'; document.querySelector('#modal [name=protocol]').dispatchEvent(new Event('change'))")
                self.assertFalse(js("document.querySelector('#modal [name=antigravity_model]').disabled"))
                save({"name": "Gemini CLI", "base_url": "http://127.0.0.1:9876", "model": "gemini-cli",
                      "api_key": "gemini-test-key"})
                wait_count("#agy-providers .provider-card", 2)
                wait_count("#codex-providers .provider-card", 1)
                click("#agy-providers .switch-more")
                click("#agy-providers .switch-actions button:nth-child(2)")
                wait("document.querySelector('#modal-title').textContent === '最近转发诊断'")
                self.assertEqual(operations[-1], ("/api/antigravity/last-request", {"id": ids["antigravity"]}))
                click("#modal-close")
                click("#agy-providers .switch-actions button")
                self.assertEqual(js("document.querySelector('#agy-launch-provider').value"), ids["antigravity"])
                self.assertEqual(js("document.querySelector('#agy-launch-provider').options.length"), 2)
                self.assertEqual(js("document.querySelector('#agy-launch-form [name=surface]').value"), "desktop")
                wait_count("#antigravity-cli-providers .provider-card", 2)
                self.assertIn("Gemini CLI", js("document.querySelector('#agy-launch-provider').textContent"))
                click("#agy-launch-form button[type=submit]")
                wait("!document.querySelector('#agy-launch-form button[type=submit]').disabled")
                self.assertEqual(operations[-1][0], "/api/antigravity/launch")
                self.assertEqual(operations[-1][1]["provider_id"], js("document.querySelector('#agy-launch-provider').value"))

                click("#agy-providers-tab")
                click("#agy-providers .switch-actions .danger")
                self.assertIn("Antigravity", js("document.querySelector('#modal-title').textContent"))
                click("#modal button[type=submit]")
                wait_count("#agy-providers .provider-card", 1)
                wait_count("#codex-providers .provider-card", 1)
                self.assertEqual(backend.store.get_secret("provider:" + ids["codex"])["api_key"], "codex-key")
                self.assertIsNone(backend.store.get_secret("provider:" + ids["antigravity"]))
                click('nav [data-page="codex"]')
                click("#codex-providers-tab")
                click("#codex-providers .switch-more")
                click("#codex-providers .switch-actions .danger")
                self.assertIn("Codex", js("document.querySelector('#modal-title').textContent"))
                click("#modal button[type=submit]")
                wait_count("#codex-providers .provider-card", 0)
                self.assertTrue(js("document.querySelector('#codex-aggregation-config').disabled"))
                wait_count("#agy-providers .provider-card", 1)
            except BaseException as exc:
                errors.append(exc)
            finally:
                window.destroy()

        with patch.object(backend.app, "post", side_effect=handle), patch("agent_switch.server.json_request", side_effect=catalog):
            webview.start(verify, gui="edgechromium", private_mode=True, storage_path=str(backend.root / "webview"))
        if errors:
            raise errors[0]
