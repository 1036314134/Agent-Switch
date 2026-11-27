"""Set AGENT_SWITCH_WEBVIEW_TESTS=1 to run the hidden Windows WebView2 regression."""
import json
import os
import time
import unittest
from unittest.mock import patch


@unittest.skipUnless(os.name == "nt" and os.environ.get("AGENT_SWITCH_WEBVIEW_TESTS") == "1",
                     "requires the Windows desktop environment and AGENT_SWITCH_WEBVIEW_TESTS=1")
class CheckinDialogTest(unittest.TestCase):
    def test_add_and_edit_sites_from_single_entry(self):
        import webview
        from agent_switch.checkin import zoned_now
        from agent_switch.storage import now_iso
        from test_server import ServerTests

        backend = ServerTests()
        backend.setUp()
        self.addCleanup(backend.tearDown)
        script = backend.root / "run.cjs"
        script.write_text("// anyrouter.top verifiedCreditCount\n", encoding="utf-8")
        window = webview.create_window("Check-in form test", backend.app.origin + "/#token=" + backend.app.token,
                                       hidden=True)
        js = window.evaluate_js
        errors = []
        pending_logins = []
        finish_attempts = {}
        completion_receipts = {}
        completion_errors = {}
        login_providers = []
        real_post = backend.app.post
        real_state = backend.app.state

        def state_with_login_fixtures():
            return {**real_state(), "pending_site_logins": list(pending_logins)}

        def complete_fixture_login(login):
            site = next(site for site in backend.store.read()["sites"] if site["id"] == login["site_id"])
            site = {**site, "has_credential": True, "user_id": "123", "login_username": "fixture-user"}
            site.pop("last_login_error", None)
            backend.store.put_secret("site:" + site["id"], {"provider": site["login_provider"],
                                     "user_id": "123", "storage_state": {"cookies": [], "origins": []}})
            record = {"id": "fixture-result-" + site["id"], "site_id": site["id"], "site_name": site["name"],
                      "day": zoned_now(site["timezone"]).date().isoformat(), "timestamp": now_iso(),
                      "agentrouter_user_id": "123", "claim": "accepted", "status": "unverified", "reward": None,
                      "message": "首次额度基线已保存。"}

            def store_login_fixture(state):
                state["sites"] = [site if item["id"] == site["id"] else item for item in state["sites"]]
                state["checkins"].extend([record, {**record, "id": "other-account-result", "agentrouter_user_id": "999",
                                                   "status": "success", "reward": 25, "message": "Old account fixture reward"}])

            backend.store.update(store_login_fixture)
            login.pop("source", None)
            login.update(ready=True, completed=True, saved=True, status="saved", message="登录会话已自动保存。")
            completion_receipts[login["id"]] = {"site": site, "result": record, "saved": True}

        def post_with_login_fixtures(path, data):
            if path in ("/api/sites/login", "/api/sites/browser-login", "/api/sites/chrome-login"):
                site = next(site for site in backend.store.read()["sites"] if site["id"] == data["id"])
                login = {"id": "fixture-" + site["id"], "site_id": site["id"], "name": site["name"],
                         "login_provider": site["login_provider"], "message": "正在接入登录会话。", "ready": False}
                if path in ("/api/sites/browser-login", "/api/sites/chrome-login"):
                    login["source"] = "chrome"
                if path == "/api/sites/chrome-login":
                    login["mode"] = "profile"
                pending_logins.append(login)
                login_providers.append(site["login_provider"])
                return login
            if path == "/api/sites/login-finish":
                login = next(login for login in pending_logins if login["id"] == data["id"])
                finish_attempts[login["id"]] = finish_attempts.get(login["id"], 0) + 1
                if not login["ready"]:
                    return {"pending": True, "message": "浏览器登录尚未完成。"}
                pending_logins.remove(login)
                if login["id"] in completion_errors:
                    raise ValueError(completion_errors[login["id"]])
                return completion_receipts[login["id"]]
            if path in ("/api/sites/login-cancel", "/api/sites/browser-login-cancel"):
                pending_logins[:] = [login for login in pending_logins if login["id"] != data["id"]]
                return {"cancelled": True, "message": "已取消此次连接。"}
            return real_post(path, data)

        def wait_for(expression):
            deadline = time.monotonic() + 10
            while not js(expression):
                if time.monotonic() >= deadline:
                    self.fail(expression)
                time.sleep(0.1)

        def save(fields):
            js(f"""(() => {{
                const form = document.querySelector('#modal form');
                for (const [name, value] of Object.entries({json.dumps(fields)})) {{
                    form.elements.namedItem(name).value = value;
                }}
                form.requestSubmit();
            }})()""")
            wait_for("!document.querySelector('#modal').open")

        def verify():
            try:
                self.assertTrue(window.events.loaded.wait(20))
                wait_for("document.querySelector('#connection span').textContent === '本地已连接'")
                js("window.formErrors = []; window.addEventListener('error', e => formErrors.push(e.message))")
                js("document.querySelector('#checkin-menu').click()")
                wait_for("!document.querySelector('#page-checkin').hidden")
                self.assertFalse(js("document.querySelector('#page-checkin').textContent.includes('快速添加')"))
                js("document.querySelector('#checkin-sites .empty button').click()")
                self.assertTrue(js("document.querySelector('#modal').open"))
                self.assertEqual(js("""(() => {
                    const {adapter, auth_mode} = document.querySelector('#modal form').elements;
                    return ['anyrouter', 'newapi', 'anyrouter-script', 'agentrouter', 'wududu'].map(value => {
                        adapter.value = value;
                        adapter.dispatchEvent(new Event('change', {bubbles: true}));
                        return auth_mode.value;
                    });
                })()"""), ["password", "cookie", "script", "oauth", "cookie"])
                js("document.querySelector('#modal-close').click()")

                cases = [
                    ("newapi", "cookie", {"base_url": "https://fixture.invalid", "credential": "test-cookie"}),
                    ("wududu", "cookie", {"base_url": "https://wududu.edu.kg", "credential": "test-cookie"}),
                    ("anyrouter", "password", {"base_url": "https://anyrouter.top", "username": "test-user", "password": "test-password"}),
                    ("anyrouter-script", "script", {"base_url": "https://anyrouter.top", "script_path": str(script)}),
                    ("agentrouter", "oauth", {"login_provider": "github"}),
                    ("agentrouter", "oauth", {"login_provider": "linuxdo"}),
                ]
                for adapter, auth, fields in cases:
                    js("document.querySelector('#site-add-button').click()")
                    self.assertTrue(js("document.querySelector('#modal').open"))
                    js(f"""(() => {{
                        const select = document.querySelector('#modal [name=adapter]');
                        select.value = {json.dumps(adapter)};
                        select.dispatchEvent(new Event('change', {{bubbles: true}}));
                    }})()""")
                    self.assertEqual(js("document.querySelector('#modal [name=auth_mode]').value"), auth)
                    if adapter == "agentrouter":
                        self.assertEqual(js("document.querySelector('#modal [name=base_url]').value"), "https://agentrouter.org")
                        self.assertTrue(js("document.querySelector('#modal [name=base_url]').readOnly"))
                        for field in ("credential", "username", "password", "user_id", "checkin_path"):
                            self.assertTrue(js(f"document.querySelector('#modal [name={field}]').closest('label').hidden"))
                            self.assertFalse(js(f"document.querySelector('#modal [name={field}]').required"))
                    name = adapter + (" " + fields["login_provider"] if adapter == "agentrouter" else "") + " fixture"
                    save(dict(fields, name=name))
                    wait_for(f"document.querySelector('#checkin-sites').textContent.includes('{name}')")
                sites = backend.store.read()["sites"]
                self.assertEqual([(s["adapter"], s["auth_mode"]) for s in sites],
                                 [(adapter, auth) for adapter, auth, _ in cases])

                js("document.querySelector('#checkin-sites .site-manage').click()")
                self.assertTrue(js("document.querySelector('#checkin-sites .site-edit').checkVisibility()"))
                js("document.querySelector('#checkin-sites .site-edit').click()")
                self.assertEqual(js("document.querySelector('#modal [name=credential]').value"), "")
                save({"name": "Edited fixture"})
                wait_for("document.querySelector('#checkin-sites').textContent.includes('Edited fixture')")
                self.assertEqual(len(backend.store.read()["sites"]), len(cases))
                self.assertEqual(backend.store.get_secret("site:" + sites[0]["id"])["credential"], "test-cookie")

                oauth_sites = [site for site in sites if site["adapter"] == "agentrouter"]
                self.assertEqual([site["login_provider"] for site in oauth_sites], ["github", "linuxdo"])
                for site in oauth_sites:
                    self.assertFalse(site["has_credential"])
                    selector = f'#checkin-sites [data-site-id="{site["id"]}"]'
                    self.assertTrue(js(f"document.querySelector('{selector}').textContent.includes('待接入会话')"))
                    self.assertTrue(js(f"document.querySelector('{selector} .site-checkin-button').disabled"))
                github, linuxdo = oauth_sites
                github_card = f'#checkin-sites [data-site-id="{github["id"]}"]'
                linuxdo_card = f'#checkin-sites [data-site-id="{linuxdo["id"]}"]'
                self.assertTrue(js(f"document.querySelector('{github_card}').textContent.includes('GitHub 登录')"))
                self.assertTrue(js(f"document.querySelector('{linuxdo_card}').textContent.includes('Linux DO 登录')"))
                self.assertTrue(js(f"!!document.querySelector('{github_card} .site-login-button')"))
                js(f"document.querySelector('{github_card} .site-browser-login-button').click()")
                wait_for(f"!!document.querySelector('{github_card} .site-login-cancel')")
                self.assertTrue(js(f"document.querySelector('{github_card}').textContent.includes('正在连接 Chrome')"))
                self.assertFalse(js(f"!!document.querySelector('{github_card} .site-login-finish')"))
                self.assertEqual(finish_attempts, {})
                fixture_login = next(login for login in pending_logins if login['site_id'] == github['id'])
                complete_fixture_login(fixture_login)
                # The hidden test window does not run the visible-document polling timer.
                js("setTimeout(() => document.querySelector('#refresh-button').click(), 100)")
                wait_for(f"document.querySelector('{github_card} .site-browser-login-button')?.textContent === '刷新 Chrome 会话'")
                self.assertEqual(finish_attempts[fixture_login['id']], 1)
                wait_for(f"document.querySelector('{github_card}').textContent.includes('首次额度基线已保存')")
                self.assertTrue(js(f"document.querySelector('{github_card} .site-result').textContent.includes('已签到 · 到账待核实')"))
                self.assertFalse(js(f"document.querySelector('{github_card}').textContent.includes('Old account fixture reward')"))
                self.assertFalse(js(f"document.querySelector('{github_card} .site-checkin-button').disabled"))
                saved_secret = backend.store.get_secret("site:" + github["id"])
                js(f"document.querySelector('{github_card} .site-manage').click()")
                js(f"document.querySelector('{github_card} .site-edit').click()")
                self.assertEqual(js("document.querySelector('#modal [name=login_provider]').value"), "github")
                save({"name": "Renamed GitHub fixture"})
                wait_for(f"document.querySelector('{github_card}').textContent.includes('Renamed GitHub fixture')")
                self.assertEqual(backend.store.get_secret("site:" + github["id"]), saved_secret)
                self.assertTrue(next(site for site in backend.store.read()["sites"] if site["id"] == github["id"])["has_credential"])
                js(f"document.querySelector('{linuxdo_card} .site-browser-login-button').click()")
                wait_for(f"!!document.querySelector('{linuxdo_card} .site-login-cancel')")
                js(f"document.querySelector('{linuxdo_card} .site-login-cancel').click()")
                wait_for(f"!!document.querySelector('{linuxdo_card} .site-browser-login-button')")
                self.assertTrue(js(f"document.querySelector('{linuxdo_card}').textContent.includes('待接入会话')"))
                js(f"document.querySelector('{linuxdo_card} .site-manage').click()")
                js(f"document.querySelector('{linuxdo_card} .site-independent-login-button').click()")
                wait_for(f"!!document.querySelector('{linuxdo_card} .site-login-cancel')")
                failed_login = next(login for login in pending_logins if login['site_id'] == linuxdo['id'])
                completion_errors[failed_login['id']] = "Linux DO 会话需要重新连接。"
                failure = {"message": completion_errors[failed_login['id']], "code": "SESSION_EXPIRED", "timestamp": now_iso()}
                backend.store.update(lambda state: next(site for site in state['sites'] if site['id'] == linuxdo['id']).update(last_login_error=failure))
                failed_login.update(ready=True, completed=True, saved=False, status="failed", code=failure['code'])
                js("setTimeout(() => document.querySelector('#refresh-button').click(), 100)")
                wait_for(f"!!document.querySelector('{linuxdo_card} .site-browser-login-button')")
                self.assertEqual(finish_attempts[failed_login['id']], 1)
                self.assertEqual(js("document.querySelector('#connection span').textContent"), "本地已连接")
                self.assertTrue(js("document.querySelector('#connection-error').hidden"))
                self.assertTrue(js("document.querySelector('#toast-region').textContent.includes('Linux DO 会话需要重新连接')"))
                self.assertTrue(js(f"document.querySelector('{linuxdo_card}').textContent.includes('登录未完成')"))
                self.assertTrue(js(f"document.querySelector('{linuxdo_card} .site-login-error').textContent.includes('Linux DO 会话需要重新连接')"))
                js("document.querySelector('#toast-region').replaceChildren()")
                js("setTimeout(() => document.querySelector('#refresh-button').click(), 100)")
                wait_for(f"document.querySelector('{linuxdo_card} .site-login-error')?.textContent.includes('Linux DO 会话需要重新连接')")
                js(f"document.querySelector('{linuxdo_card} .site-browser-login-button').click()")
                wait_for(f"!!document.querySelector('{linuxdo_card} .site-login-cancel')")
                retried_login = next(login for login in pending_logins if login['site_id'] == linuxdo['id'])
                completion_errors.pop(retried_login['id'])
                complete_fixture_login(retried_login)
                js("setTimeout(() => document.querySelector('#refresh-button').click(), 100)")
                wait_for(f"document.querySelector('{linuxdo_card} .site-browser-login-button')?.textContent === '刷新 Chrome 会话'")
                self.assertFalse(js(f"!!document.querySelector('{linuxdo_card} .site-login-error')"))
                self.assertNotIn('last_login_error', next(site for site in backend.store.read()['sites'] if site['id'] == linuxdo['id']))
                self.assertEqual(login_providers, ["github", "linuxdo", "linuxdo", "linuxdo"])
                self.assertEqual(pending_logins, [])
                self.assertFalse(js(f"!!document.querySelector('{github_card} .site-profile-login-button')"))
                js(f"document.querySelector('{linuxdo_card} .site-profile-login-button').click()")
                wait_for(f"!!document.querySelector('{linuxdo_card} .site-login-cancel')")
                self.assertEqual(pending_logins[0]["mode"], "profile")
                self.assertEqual(pending_logins[0]["site_id"], linuxdo["id"])
                js(f"document.querySelector('{linuxdo_card} .site-login-cancel').click()")
                wait_for(f"!!document.querySelector('{linuxdo_card} .site-profile-login-button')")
                js("document.querySelector('#checkin-history-tab').click()")
                self.assertFalse(js("document.querySelector('#checkin-history').hidden"))
                self.assertTrue(js("document.querySelector('#checkin-sites').hidden"))
                js("document.querySelector('#checkin-history-tab').dispatchEvent(new KeyboardEvent('keydown', {key:'Home'}))")
                self.assertFalse(js("document.querySelector('#checkin-sites').hidden"))

                # Include the narrow content widths produced by a sidebar and Windows display scaling.
                for width, desktop in ((280, False), (540, False), (540, True), (720, True), (960, True)):
                    js(f"""(() => {{
                        document.querySelector('#page-checkin').style.width = '{width}px';
                        document.body.classList.toggle('is-desktop', {json.dumps(desktop)});
                        document.querySelectorAll('.site-manage[aria-expanded=false]').forEach(button => button.click());
                    }})()""")
                    bounds = js("""(() => {
                        const page = document.querySelector('#page-checkin');
                        const errors = [];
                        if (page.scrollWidth > page.clientWidth + 1) errors.push('horizontal scroll');
                        for (const card of page.querySelectorAll('.site-card')) {
                            const box = card.getBoundingClientRect();
                            const controls = [...card.querySelectorAll('button')].filter(button => button.checkVisibility()).map(button => button.getBoundingClientRect());
                            controls.forEach((rect, i) => {
                                if (rect.left < box.left || rect.right > box.right + 1) errors.push('outside card');
                                if (controls.slice(i + 1).some(r => r.left < rect.right && r.right > rect.left && r.top < rect.bottom && r.bottom > rect.top)) errors.push('overlap');
                            });
                        }
                        return errors;
                    })()""")
                    self.assertEqual(bounds, [], (width, desktop))
                self.assertEqual(js("window.formErrors"), [])
            except BaseException as exc:
                errors.append(exc)
            finally:
                window.destroy()

        with patch.object(backend.app.checkin, "run") as checkin, \
                patch.object(backend.app, "state", side_effect=state_with_login_fixtures), \
                patch.object(backend.app, "post", side_effect=post_with_login_fixtures):
            webview.start(verify, gui="edgechromium", private_mode=True, storage_path=str(backend.root / "webview"))
            checkin.assert_not_called()
        if errors:
            raise errors[0]
