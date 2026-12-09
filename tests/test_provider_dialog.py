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
                                       hidden=True)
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

        def verify():
            try:
                self.assertTrue(window.events.loaded.wait(20))
                wait("document.querySelector('#connection span').textContent === '本地已连接'")
                ids = {}
                for client, short, label in (("codex", "codex", "Codex"), ("antigravity", "agy", "Antigravity")):
                    host = f"#{short}-providers"
                    wait(f"""(() => {{
                        const card = [...document.querySelectorAll('#overview-clients article')]
                            .find(item => item.querySelector('h2').textContent === '{label}');
                        const navIcon = '{client}' === 'codex'
                            ? document.querySelector('#codex-menu img')
                            : document.querySelector('nav [data-page="{client}"] img');
                        const icons = [card?.querySelector('img'), navIcon,
                            document.querySelector('#page-{client} .switch-product img')];
                        return icons.every(icon => icon?.naturalWidth > 0 && icon.currentSrc === icons[0].currentSrc);
                    }})()""")
                    click(f'#overview-clients [aria-label="添加 {label} 服务商"]')
                    self.assertEqual(js("document.querySelector('#modal-title').textContent"), f"添加 {label} 服务商")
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
                    wait("document.querySelector(" + json.dumps(host) + ").textContent.includes('2 个模型')")
                    ids[client] = js("document.querySelector(" + json.dumps(host + " .provider-card") + ").dataset.rowId")
                    click('nav [data-page="overview"]')
                self.assertNotEqual(ids["codex"], ids["antigravity"])
                self.assertEqual(js("[...document.querySelectorAll('#overview-clients .client-card-foot>span')].map(s=>s.textContent)"),
                                 ["0 个账号 · 1 个服务商"] * 2)
                for width in (250, 360, 510):
                    js(f"document.querySelectorAll('#overview-clients .client-card').forEach(card=>card.style.width='{width}px')")
                    self.assertTrue(js("""[...document.querySelectorAll('#overview-clients .client-card-foot')].every(foot => {
                        const actions = [...foot.querySelectorAll('button')].map(b => b.getBoundingClientRect());
                        const bounds = foot.closest('.client-card').getBoundingClientRect();
                        return actions.every(r => r.left >= bounds.left && r.right <= bounds.right) &&
                            (actions[0].right <= actions[1].left || actions[0].bottom <= actions[1].top);
                    })"""), width)
                js("document.querySelectorAll('#overview-clients .client-card').forEach(card=>card.style.width='')")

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
                js("const surface=document.querySelector('#agy-launch-form [name=surface]'); surface.value='cli'; surface.dispatchEvent(new Event('change', {bubbles:true}))")
                wait_count("#agy-launch-provider option", 1)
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
