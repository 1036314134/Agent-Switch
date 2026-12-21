"""Set AGENT_SWITCH_WEBVIEW_TESTS=1 to run the hidden Windows WebView2 regression."""
import json
import os
import threading
import time
import unittest
from datetime import timedelta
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
        balance_requests = []
        checkin_requests = []
        balance_replies = {}
        balance_ready = threading.Event()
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
            if path == "/api/sites/save" and data.get("adapter") == "agentrouter":
                self.assertTrue({"credential", "user_id", "checkin_path"}.isdisjoint(data))
                if data.get("auth_mode") == "oauth":
                    self.assertTrue({"username", "password"}.isdisjoint(data))
                else:
                    self.assertNotIn("login_provider", data)
            if path == "/api/checkin/run":
                checkin_requests.append(data)
                day = (zoned_now("Asia/Shanghai") - timedelta(hours=12)).date().isoformat()
                record = {"id": "chatflows-fixture", "site_id": data["id"], "status": "already", "day": day, "timestamp": now_iso()}
                backend.store.update(lambda state: state["checkins"].append(record))
                return {"results": [record]}
            if path == "/api/sites/balance":
                balance_requests.append(data["id"])
                if not balance_ready.wait(10):
                    raise ValueError("余额请求超时")
                return balance_replies[data["id"]]
            if path in ("/api/sites/login", "/api/sites/browser-login"):
                site = next(site for site in backend.store.read()["sites"] if site["id"] == data["id"])
                login = {"id": "fixture-" + site["id"], "site_id": site["id"], "name": site["name"],
                         "login_provider": site["login_provider"], "message": "正在接入登录会话。", "ready": False}
                if path == "/api/sites/browser-login":
                    login["source"] = "chrome"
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
                self.assertFalse(js("!!document.querySelector('#modal option[value=anyrouter-script], #modal [name=script_path]')"))
                self.assertEqual(js("""(() => {
                    const {adapter, auth_mode} = document.querySelector('#modal form').elements;
                    return ['anyrouter', 'newapi', 'chatflows', 'agentrouter', 'wududu'].map(value => {
                        adapter.value = value;
                        adapter.dispatchEvent(new Event('change', {bubbles: true}));
                        return auth_mode.value;
                    });
                })()"""), ["bearer", "bearer", "password", "oauth", "bearer"])
                self.assertFalse(js("!!document.querySelector('#modal option[value=chrome], #modal option[value=cookie]')"))
                js("document.querySelector('#modal-close').click()")

                cases = [
                    ("newapi", "bearer", {"base_url": "https://fixture.invalid", "credential": "fixture-token"}),
                    ("wududu", "bearer", {"base_url": "https://wududu.edu.kg", "credential": "fixture-token"}),
                    ("anyrouter", "bearer", {"user_id": "17", "credential": "fixture-account-access"}),
                    ("chatflows", "password", {"username": "test@example.invalid", "password": "test-password"}),
                    ("chatflows", "bearer", {"credential": "fixture-session"}),
                    ("agentrouter", "password", {"username": "fixture-user", "password": "test-password"}),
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
                    if adapter == "chatflows":
                        self.assertEqual(js("document.querySelector('#modal [name=auth_mode]').value"), "password")
                        self.assertEqual(js("document.querySelector('#modal [name=base_url]').value"), "https://ai.chatflowsai.com")
                        self.assertFalse(js("document.querySelector('#modal [name=base_url]').readOnly"))
                        for field in ("user_id", "checkin_path", "timezone", "credential"):
                            self.assertTrue(js(f"document.querySelector('#modal [name={field}]').disabled"))
                        self.assertTrue(js("document.querySelector('#modal .site-presets .help-button:not([hidden])').dataset.help.includes('注册邮箱')"))
                    if adapter in ("chatflows", "agentrouter"):
                        js(f"""(() => {{
                            const select = document.querySelector('#modal [name=auth_mode]');
                            select.value = {json.dumps(auth)};
                            select.dispatchEvent(new Event('change'));
                        }})()""")
                        if auth == "bearer":
                            self.assertTrue(js("document.querySelector('#modal .site-presets .help-button:not([hidden])').dataset.help.includes('auth_token')"))
                    self.assertEqual(js("document.querySelector('#modal [name=auth_mode]').value"), auth)
                    if adapter == "anyrouter":
                        self.assertEqual(js("document.querySelector('#modal [name=base_url]').value"), "https://anyrouter.top")
                        self.assertTrue(js("document.querySelector('#modal [name=credential]').required"))
                        self.assertTrue(js("document.querySelector('#modal [name=checkin_path]').disabled"))
                        self.assertEqual(js("document.querySelector('#modal [name=checkin_path]').value"), "/api/user/checkin")
                        self.assertTrue(js("document.querySelector('#modal [name=password]').disabled"))
                    if adapter == "agentrouter":
                        self.assertEqual(js("document.querySelector('#modal [name=base_url]').value"), "https://agentrouter.org")
                        self.assertTrue(js("document.querySelector('#modal [name=base_url]').readOnly"))
                        for field in ("credential", "user_id", "checkin_path"):
                            self.assertTrue(js(f"document.querySelector('#modal [name={field}]').closest('label').hidden"))
                            self.assertFalse(js(f"document.querySelector('#modal [name={field}]').required"))
                        for field in ("username", "password"):
                            self.assertEqual(js(f"document.querySelector('#modal [name={field}]').disabled"), auth == "oauth")
                            self.assertEqual(js(f"document.querySelector('#modal [name={field}]').required"), auth == "password")
                        self.assertEqual(js("document.querySelector('#modal [name=login_provider]').disabled"), auth == "password")
                    name = adapter + " " + fields.get("login_provider", auth) + " fixture"
                    save(dict(fields, name=name))
                    wait_for(f"document.querySelector('#checkin-sites').textContent.includes('{name}')")
                sites = backend.store.read()["sites"]
                self.assertEqual([(s["adapter"], s["auth_mode"]) for s in sites],
                                 [(adapter, auth) for adapter, auth, _ in cases])
                anyrouter = next(s for s in sites if s["adapter"] == "anyrouter")
                any_card = f'#checkin-sites [data-site-id="{anyrouter["id"]}"]'
                current_record = {"id": "any-new", "site_id": anyrouter["id"], "status": "already",
                                  "day": zoned_now(anyrouter["timezone"]).date().isoformat(), "timestamp": now_iso(),
                                  "anyrouter_user_id": "17"}
                backend.store.update(lambda state: state["checkins"].extend([
                    current_record, {**current_record, "id": "any-other", "status": "error", "anyrouter_user_id": "72"},
                    {**{k: v for k, v in current_record.items() if k != "anyrouter_user_id"},
                     "id": "any-old", "status": "success", "anyrouter_account": "legacy", "reward": 25}]))
                js("document.querySelector('#refresh-button').click()")
                wait_for(f"document.querySelector('{any_card} .site-result').textContent.includes('当日已签')")
                self.assertFalse(js(f"!!document.querySelector('{any_card} .site-reward')"))

                # Queries belong to a single account and must survive ordinary dashboard refreshes.
                self.assertEqual(balance_requests, [])
                target = sites[0]["id"]
                other = sites[1]["id"]
                target_card = f'#checkin-sites [data-site-id="{target}"]'
                other_card = f'#checkin-sites [data-site-id="{other}"]'
                balance_replies[target] = {"status": "ok", "amount": 0, "unit": "USD", "checked_at": now_iso()}
                js(f"document.querySelector('{target_card} .site-balance-button').click()")
                wait_for(f"document.querySelector('{target_card} .site-balance-button').disabled")
                js("document.querySelector('#refresh-button').click()")
                balance_ready.set()
                wait_for(f"document.querySelector('{target_card} .site-balance strong')?.textContent === '0 USD'")
                self.assertFalse(js(f"!!document.querySelector('{other_card} .site-balance')"))
                self.assertEqual(balance_requests, [target])
                balance_replies[other] = {"status": "manual_required", "message": "请更新会话。"}
                js(f"document.querySelector('{other_card} .site-balance-button').click()")
                wait_for(f"document.querySelector('{other_card} .site-balance')?.textContent === '请更新会话。'")
                balance_replies[other] = {"status": "historical", "message": "本次未取得实时余额。", "accounts": [
                    {"name": "账号 A", "amount": 12.125, "unit": "USD", "checked_at": "2024-01-02T12:00:00Z"},
                    {"name": "账号 B", "amount": 0, "unit": "USD", "checked_at": "2025-03-04T10:00:00Z"},
                ]}
                js(f"document.querySelector('{other_card} .site-balance-button').click()")
                wait_for(f"document.querySelector('{other_card} .site-balance')?.textContent.includes('上次记录')")
                readings = js(f"[...document.querySelectorAll('{other_card} .site-balance-reading')].map(row => row.textContent)")
                self.assertTrue("账号 A12.125 USD" in readings[0] and "2024" in readings[0])
                self.assertTrue("账号 B0 USD" in readings[1] and "2025" in readings[1])
                self.assertEqual(checkin_requests, [])
                backend.store.update(lambda state: next(site for site in state["sites"] if site["id"] == other).update(updated_at="new-fixture-revision"))
                js("document.querySelector('#refresh-button').click()")
                wait_for(f"!document.querySelector('{other_card} .site-balance')")

                for site in (s for s in sites if s["adapter"] == "chatflows"):
                    card = f'#checkin-sites [data-site-id="{site["id"]}"]'
                    js(f"document.querySelector('{card} .site-manage').click()")
                    js(f"document.querySelector('{card} .site-edit').click()")
                    self.assertEqual(js("document.querySelector('#modal [name=auth_mode]').value"), site["auth_mode"])
                    js("document.querySelector('#modal-close').click()")
                chatflows = next(site for site in sites if site["adapter"] == "chatflows" and site["auth_mode"] == "password")
                chatflows_card = f'#checkin-sites [data-site-id="{chatflows["id"]}"]'
                self.assertTrue(js(f"document.querySelector('{chatflows_card} .site-details').textContent.includes('账号密码')"))
                js(f"document.querySelector('{chatflows_card} .site-checkin-button').click()")
                wait_for("document.querySelector('#toast-region').textContent.includes('1 个已签到')")
                wait_for(f"document.querySelector('{chatflows_card} .site-result').textContent.includes('本轮已签到')")
                self.assertEqual(checkin_requests, [{"id": chatflows["id"]}])

                js("document.querySelector('#checkin-sites .site-manage').click()")
                self.assertTrue(js("document.querySelector('#checkin-sites .site-edit').checkVisibility()"))
                js("document.querySelector('#checkin-sites .site-edit').click()")
                self.assertFalse(js("!!document.querySelector('#modal option[value=anyrouter-script]')"))
                self.assertEqual(js("document.querySelector('#modal [name=credential]').value"), "")
                save({"name": "Edited fixture"})
                wait_for("document.querySelector('#checkin-sites').textContent.includes('Edited fixture')")
                self.assertEqual(len(backend.store.read()["sites"]), len(cases))
                self.assertEqual(backend.store.get_secret("site:" + sites[0]["id"])["credential"], "fixture-token")
                self.assertFalse(js(f"!!document.querySelector('{target_card} .site-balance')"))

                old_any = {**anyrouter, "id": "old-any", "auth_mode": "password", "name": "Old AnyRouter fixture",
                           "user_id": "", "checkin_path": "/api/user/sign_in"}
                backend.store.update(lambda state: state["sites"].append(old_any))
                js("document.querySelector('#refresh-button').click()")
                migrate = '#checkin-sites [data-site-id="old-any"] .site-checkin-button'
                wait_for(f"document.querySelector('{migrate}')?.textContent === '配置访问令牌'")
                js(f"document.querySelector('{migrate}').click()")
                self.assertEqual(js("document.querySelector('#modal [name=auth_mode]').value"), "bearer")
                self.assertTrue(js("document.querySelector('#modal [name=credential]').required"))
                self.assertFalse(js("document.querySelector('#modal [name=user_id]').required"))
                save({"credential": "fixture-migrated", "user_id": "23"})
                wait_for(f"document.querySelector('{migrate}')?.textContent === '签到'")
                migrated = next(s for s in backend.store.read()["sites"] if s["id"] == old_any["id"])
                self.assertEqual((migrated["auth_mode"], migrated["user_id"]), ("bearer", "23"))

                legacy = {"id": "legacy", "adapter": "anyrouter-script", "auth_mode": "script", "name": "Legacy script fixture",
                          "script_path": str(script), "base_url": "https://anyrouter.top", "enabled": True, "has_credential": True}
                backend.store.update(lambda state: state["sites"].append(legacy))
                js("document.querySelector('#refresh-button').click()")
                legacy_card = '#checkin-sites [data-site-id=legacy]'
                wait_for(f"!!document.querySelector('{legacy_card}')")
                js(f"document.querySelector('{legacy_card} .site-manage').click()")
                js(f"document.querySelector('{legacy_card} .site-edit').click()")
                self.assertEqual(js("document.querySelector('#modal [name=adapter]').value"), "anyrouter-script")
                self.assertTrue(js("document.querySelector('#modal [name=script_path]').checkVisibility()"))
                save({"name": "Edited legacy fixture"})
                wait_for(f"document.querySelector('{legacy_card}').textContent.includes('Edited legacy fixture')")
                js("document.querySelector('#site-add-button').click()")
                self.assertTrue(js("document.querySelector('#modal').open"))
                self.assertFalse(js("!!document.querySelector('#modal option[value=anyrouter-script], #modal option[value=script], #modal [name=script_path]')"))
                js("document.querySelector('#modal-close').click()")

                oauth_sites = [site for site in sites if site["auth_mode"] == "oauth"]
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
                self.assertFalse(js(f"document.querySelector('{linuxdo_card}').textContent.includes('在当前 Chrome 登录')"))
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
                js(f"document.querySelector('{target_card} .site-delete').click()")
                self.assertTrue(js("document.querySelector('#modal').open"))
                self.assertTrue(js("!!document.querySelector('#modal button.delete-confirm')"))
                js("document.querySelector('#modal form').requestSubmit()")
                wait_for("!document.querySelector('#modal').open")
                wait_for(f"!document.querySelector('{target_card}')")
                self.assertNotIn(target, [s["id"] for s in backend.store.read()["sites"]])
                self.assertIsNone(backend.store.get_secret("site:" + target))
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
