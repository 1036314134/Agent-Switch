"""Browser pairing uses virtual cookies, an in-memory store and no live browser."""
import copy
import hmac
import json
import threading
import unittest
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

from agent_switch import agentrouter, browser_session


class MemoryStore:
    def __init__(self, sites):
        self.lock = threading.RLock()
        self.state = {'sites': copy.deepcopy(sites), 'checkins': []}
        self.secrets = {}
        self.writes = 0

    def read(self):
        with self.lock:
            return copy.deepcopy(self.state)

    def update(self, mutator):
        with self.lock:
            mutator(self.state)
            self.writes += 1
            return copy.deepcopy(self.state)


    def get_secret(self, key):
        with self.lock:
            return copy.deepcopy(self.secrets.get(key))

    def put_secret(self, key, value):
        with self.lock:
            self.secrets[key] = copy.deepcopy(value)


class OAuthManager:
    def __init__(self):
        self.lock = threading.RLock()
        self.running = set()
        self.running_accounts = set()
        self.logins = {}
        self.closed = False
        self.start_login = Mock(return_value={'id': 'f' * 32})


def cookie(domain, name='idp_fixture', *, value='virtual-provider-session', expires=-1, **extra):
    return {'name': name, 'value': value, 'domain': domain, 'path': '/', 'expires': expires,
            'httpOnly': True, 'secure': True, 'sameSite': 'Lax', **extra}


class BrowserSessionTests(unittest.TestCase):
    def setUp(self):
        self.github = {'id': '1' * 32, 'name': 'GitHub fixture', 'adapter': 'agentrouter',
                       'base_url': agentrouter.ORIGIN, 'auth_mode': 'oauth', 'login_provider': 'github',
                       'user_id': '10', 'has_credential': False}
        self.linuxdo = {**self.github, 'id': '2' * 32, 'name': 'Linux DO fixture',
                        'login_provider': 'linuxdo', 'user_id': '20'}
        self.store = MemoryStore([self.github, self.linuxdo])
        self.oauth = OAuthManager()
        self.bridge = browser_session.BridgeManager(self.store, self.oauth, 'http://127.0.0.1:19876')
        self.clock, self.wall = 1000.0, 1_790_000_000.0
        self.enterContext(patch.object(browser_session.time, 'monotonic', side_effect=lambda: self.clock))
        self.enterContext(patch.object(browser_session.time, 'time', side_effect=lambda: self.wall))
        self.addCleanup(self.bridge.close)

    def pair(self, provider='github'):
        return self.bridge.start(self.github['id'] if provider == 'github' else self.linuxdo['id'])

    def payload(self, pair, cookies=None, origins=None):
        if cookies is None:
            root = '.github.com' if pair['login_provider'] == 'github' else 'connect.linux.do'
            cookies = [cookie(root)]
        return {'id': pair['id'], 'token': urlsplit(pair['url']).fragment,
                'storage_state': {'cookies': cookies, 'origins': [] if origins is None else origins}}

    def verify_payload(self, pair, nonce='1' * 64):
        provider, state = pair['login_provider'], pair['id']
        token = urlsplit(pair['url']).fragment.encode('ascii')
        context = f'{provider}:{state}:{nonce}'
        code = hmac.new(token, f'browser-verify:client:{context}'.encode('ascii'), 'sha256').hexdigest()
        proof = hmac.new(token, f'browser-verify:server:{context}'.encode('ascii'), 'sha256').hexdigest()
        return {'provider': provider, 'state': state, 'code': code, 'nonce': nonce}, proof

    def change_site(self, site_id, **changes):
        self.store.update(lambda s: s.__setitem__('sites', [dict(item, **changes)
                          if item['id'] == site_id else item for item in s['sites']]))

    def test_pair_url_uses_fragment_and_public_pending_contains_no_credentials(self):
        self.assertEqual(browser_session.EXTENSION_ORIGIN,
                         'chrome-extension://baldkahbppbjlhekglgnmcnlnffigalh')
        pair = self.pair()
        parsed = urlsplit(pair['url'])
        self.assertRegex(pair['id'], r'^[a-f0-9]{32}$')
        self.assertGreaterEqual(len(parsed.fragment), 43)
        self.assertEqual(parsed.path, '/browser-connect')
        self.assertEqual(parse_qs(parsed.query), {'id': [pair['id']], 'provider': ['github']})
        pending = self.bridge.pending_logins()
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]['source'], 'chrome')
        self.assertEqual((pending[0]['status'], pending[0]['ready']), ('waiting_for_browser', False))
        public = json.dumps(pending)
        for forbidden in (parsed.fragment, 'storage_state', 'cookies', 'url', 'token'):
            self.assertNotIn(forbidden, public)
        self.assertEqual(self.store.writes, 0)
        self.assertNotIn(parsed.fragment, json.dumps(self.store.read()))
        self.oauth.start_login.assert_not_called()

    def test_origin_can_follow_application_random_port(self):
        self.bridge.origin = 'http://127.0.0.1:31415/'
        self.assertTrue(self.pair()['url'].startswith('http://127.0.0.1:31415/browser-connect?'))

    def test_verify_binds_the_proof_to_the_pair_and_nonce_without_consuming_it(self):
        for provider in ('github', 'linuxdo'):
            with self.subTest(provider=provider):
                pair = self.pair(provider)
                data, proof = self.verify_payload(pair)
                self.assertEqual(self.bridge.verify(data), {'proof': proof})
                self.assertNotEqual(proof, data['code'])
                different, next_proof = self.verify_payload(pair, nonce='2' * 64)
                self.assertEqual(self.bridge.verify(different), {'proof': next_proof})
                self.assertNotEqual(proof, next_proof)
                self.assertEqual([item['id'] for item in self.bridge.pending_logins()], [pair['id']])
                self.oauth.start_login.assert_not_called()
                self.assertTrue(self.bridge.accept(self.payload(pair))['success'])
                with self.assertRaises(ValueError):
                    self.bridge.verify(data)
                self.oauth.start_login.reset_mock()
        self.assertEqual(self.store.writes, 0)

    def test_verify_rejects_wrong_provider_state_code_or_nonce(self):
        pair = self.pair()
        data, server_proof = self.verify_payload(pair)
        wrong_provider, _ = self.verify_payload({**pair, 'login_provider': 'linuxdo'})
        cases = (None, {}, wrong_provider, {**data, 'state': 'b' * 32},
                 {**data, 'code': server_proof}, {**data, 'code': 'b' * 64},
                 {**data, 'code': urlsplit(pair['url']).fragment},
                 {**data, 'nonce': '2' * 64}, {**data, 'nonce': data['nonce'] + '\n'},
                 {**data, 'nonce': 2}, {**data, 'storage_state': {}})
        for invalid in cases:
            with self.assertRaises(ValueError):
                self.bridge.verify(invalid)
        self.assertEqual(self.bridge.verify(data), {'proof': server_proof})
        self.oauth.start_login.assert_not_called()

    def test_verify_rejects_replaced_cancelled_expired_and_closed_pairs(self):
        old = self.pair()
        current = self.pair()
        with self.assertRaises(ValueError):
            self.bridge.verify(self.verify_payload(old)[0])
        self.bridge.cancel(current['id'])
        with self.assertRaises(ValueError):
            self.bridge.verify(self.verify_payload(current)[0])
        expired = self.pair()
        self.clock += browser_session.PAIR_LIFETIME
        with self.assertRaisesRegex(ValueError, '过期'):
            self.bridge.verify(self.verify_payload(expired)[0])
        current = self.pair()
        self.bridge.close()
        with self.assertRaises(ValueError):
            self.bridge.verify(self.verify_payload(current)[0])
        self.oauth.start_login.assert_not_called()

    def test_profile_pair_rejects_mixed_protocols_and_only_saves_matching_identity(self):
        with self.assertRaises(ValueError):
            self.bridge.start(self.github['id'], profile=True)
        self.change_site(self.linuxdo['id'], has_credential=True, last_login_error={'code': 'OLD'})
        self.store.secrets['site:' + self.linuxdo['id']] = {'provider': 'linuxdo', 'user_id': '20'}
        original_secrets = copy.deepcopy(self.store.secrets)
        pair = self.bridge.start(self.linuxdo['id'], profile=True)
        def identity(pair):
            return {'id': pair['id'], 'token': urlsplit(pair['url']).fragment,
                    'browser_identity': {'user_id': '20', 'username': 'fixture'}}
        valid = identity(pair)
        for invalid in (self.payload(pair), {**valid, 'storage_state': {}},
                        {**valid, 'browser_identity': {**valid['browser_identity'], 'extra': 'fixture'}},
                        {**valid, 'browser_identity': {'user_id': '0', 'username': 'fixture'}},
                        {**valid, 'browser_identity': {'user_id': '20', 'username': 'line\nbreak'}}):
            with self.assertRaises(ValueError):
                self.bridge.accept(invalid)
        with self.assertRaisesRegex(ValueError, '不一致'):
            self.bridge.accept({**valid, 'browser_identity': {'user_id': '99', 'username': 'other'}})
        self.assertEqual(self.bridge.pending_logins(), [])
        legacy = self.pair('linuxdo')
        with self.assertRaises(ValueError):
            self.bridge.accept(identity(legacy))
        pair = self.bridge.start(self.linuxdo['id'], profile=True)
        self.clock += browser_session.PAIR_LIFETIME + 1
        self.assertEqual(self.bridge.accept(identity(pair)), {'success': True})
        with self.assertRaises(ValueError):
            self.bridge.accept(identity(pair))
        current = self.store.read()['sites'][1]
        self.assertTrue(current['has_credential'])
        self.assertEqual(current['user_id'], '20')
        self.assertEqual(current['login_username'], 'fixture')
        self.assertNotIn('last_login_error', current)
        self.assertTrue(current['chrome_profile_verified_at'])
        self.assertEqual(self.store.secrets, original_secrets)
        self.assertEqual(self.store.read()['checkins'], [])
        self.oauth.start_login.assert_not_called()

    def test_profile_binding_checks_observed_account_and_card_concurrency(self):
        self.change_site(self.linuxdo['id'], user_id='')
        pair = self.bridge.start(self.linuxdo['id'], profile=True)
        data = {'id': pair['id'], 'token': urlsplit(pair['url']).fragment,
                'browser_identity': {'user_id': '10', 'username': 'fixture'}}
        self.oauth.running_accounts.add('10')
        with self.assertRaisesRegex(ValueError, '正在运行'):
            self.bridge.accept(data)
        self.oauth.running_accounts.clear()
        self.change_site(self.linuxdo['id'], login_provider='github')
        with self.assertRaisesRegex(ValueError, '配置已经变化'):
            self.bridge.accept(data)
        self.assertEqual(self.bridge.pending_logins(), [])
        self.assertEqual(self.store.secrets, {})
        self.assertNotIn('chrome_profile_verified_at', self.store.read()['sites'][1])

    def test_profile_browser_errors_only_record_fixed_messages_and_never_replace_newer_login(self):
        manager = agentrouter.AgentRouterManager(self.store)
        bridge = browser_session.BridgeManager(self.store, manager, self.bridge.origin)
        self.addCleanup(manager.close)
        self.addCleanup(bridge.close)
        sid = self.linuxdo['id']
        def payload(error, *, profile=True):
            pair = bridge.start(sid, profile=profile)
            return {'id': pair['id'], 'token': urlsplit(pair['url']).fragment, 'browser_error': error}
        for error, message in browser_session.PROFILE_ERRORS.items():
            report = payload(error)
            self.assertEqual(bridge.accept(report), {'success': True})
            current = self.store.read()['sites'][1]
            self.assertEqual(current['last_login_error']['code'], 'CHROME_' + error.upper())
            self.assertEqual(current['last_login_error']['message'], message)
            self.assertTrue(current['last_login_error']['timestamp'])
            self.assertEqual({k: v for k, v in current.items() if k != 'last_login_error'}, self.linuxdo)
            with self.assertRaises(ValueError):
                bridge.accept(report)
        for reason, profile, extras in (('untrusted remote text', True, {}), ('login_failed', False, {}),
                                       ('login_failed', True, {'storage_state': {}}),
                                       ('window_closed', True, {'browser_identity': {}})):
            invalid = {**payload(reason, profile=profile), **extras}
            with self.assertRaises(ValueError):
                bridge.accept(invalid)
        for field in ('chrome_profile_verified_at', 'oauth_session_verified_at'):
            report = payload('window_closed')
            self.store.update(lambda s: s['sites'][1].pop('last_login_error', None))
            self.change_site(sid, **{field: 'newer confirmation'})
            self.assertEqual(bridge.accept(report), {'success': True})
            self.assertNotIn('last_login_error', self.store.read()['sites'][1])
        self.assertEqual(self.store.secrets, {})
        self.assertEqual(self.store.read()['checkins'], [])

    def test_only_official_agentrouter_oauth_cards_can_pair(self):
        for change in ({'base_url': 'https://agentrouter.org.invalid'}, {'adapter': 'newapi'},
                       {'auth_mode': 'cookie'}, {'login_provider': 'other'}):
            with self.subTest(change=change):
                self.store.state['sites'][0] = {**self.github, **change}
                with self.assertRaises(ValueError):
                    self.pair()
        self.assertEqual(self.bridge.pending_logins(), [])
        with self.assertRaises(ValueError):
            self.bridge.start('missing-site')
        self.oauth.start_login.assert_not_called()

    def test_new_pair_replaces_previous_pair_for_same_card(self):
        original = self.pair()
        current = self.pair()
        self.assertNotEqual(original['id'], current['id'])
        self.assertEqual([item['id'] for item in self.bridge.pending_logins()], [current['id']])
        with self.assertRaises(ValueError):
            self.bridge.accept(self.payload(original))
        self.oauth.start_login.assert_not_called()

    def test_active_site_or_account_login_blocks_pairing(self):
        situations = ('running-site', 'running-account', 'site-login', 'account-login', 'closed')
        for situation in situations:
            with self.subTest(situation=situation):
                self.oauth.running.clear()
                self.oauth.running_accounts.clear()
                self.oauth.logins.clear()
                self.oauth.closed = False
                if situation == 'running-site':
                    self.oauth.running.add(self.github['id'])
                elif situation == 'running-account':
                    self.oauth.running_accounts.add('10')
                elif situation == 'site-login':
                    self.oauth.logins['virtual'] = {'site': self.github}
                elif situation == 'account-login':
                    self.oauth.logins['virtual'] = {'site': {**self.github, 'id': '3' * 32}}
                else:
                    self.oauth.closed = True
                with self.assertRaises(ValueError):
                    self.pair()
        self.assertEqual(self.bridge.pending_logins(), [])

    def test_completed_login_allows_pair_and_import_without_ui_acknowledgement(self):
        for saved in (True, False):
            for same_card in (True, False):
                with self.subTest(saved=saved, same_card=same_card):
                    terminal_site = self.github if same_card else {**self.github, 'id': '3' * 32}
                    self.oauth.logins['virtual-terminal'] = {'site': terminal_site, 'completed': True,
                                                           'saved': saved}
                    self.oauth.start_login.reset_mock()
                    pair = self.pair()
                    receipt = self.bridge.accept(self.payload(pair))
                    self.assertTrue(receipt['success'])
                    self.oauth.start_login.assert_called_once()
                    self.assertEqual(self.bridge.pending_logins(), [])

    def test_valid_provider_cookies_and_site_clearance_start_visible_initial_oauth_once(self):
        for provider in ('github', 'linuxdo'):
            with self.subTest(provider=provider):
                pair = self.pair(provider)
                host = '.github.com' if provider == 'github' else 'connect.linux.do'
                selected = cookie(host)
                waf = cookie('.agentrouter.org', 'cf_clearance', value='virtual-clearance')
                credentials = [selected, waf, cookie('agentrouter.org', 'session', value='virtual-site-auth'),
                               cookie('auth.agentrouter.org', 'session', value='virtual-subdomain-auth'),
                               cookie('.agentrouter.org', 'unrelated', value='virtual-extra-site-cookie')]
                payload = self.payload(pair, credentials)
                original = copy.deepcopy(payload)
                response = self.bridge.accept(payload)
                self.assertEqual(response['success'], True)
                self.assertEqual(response['login_id'], 'f' * 32)
                self.oauth.start_login.assert_called_with(pair['site_id'],
                    storage_state={'cookies': [selected, waf], 'origins': []}, background=False)
                self.assertEqual(payload, original)
                for secret in ('virtual-provider-session', 'virtual-clearance', 'virtual-site-auth',
                               payload['token'], 'storage_state'):
                    self.assertNotIn(secret, json.dumps(response))
                with self.assertRaises(ValueError):
                    self.bridge.accept(payload)
                self.oauth.start_login.reset_mock()
        self.assertEqual(self.bridge.pending_logins(), [])
        self.assertEqual(self.store.writes, 0)

    def test_import_uses_current_credential_state_for_initial_login_or_refresh(self):
        for provider in ('github', 'linuxdo'):
            for saved in (False, True):
                with self.subTest(provider=provider, saved=saved):
                    site_id = self.github['id'] if provider == 'github' else self.linuxdo['id']
                    self.change_site(site_id, has_credential=not saved)
                    pair = self.pair(provider)
                    self.change_site(site_id, has_credential=saved)
                    payload = self.payload(pair)
                    receipt = self.bridge.accept(payload)
                    self.assertTrue(receipt['success'])
                    self.oauth.start_login.assert_called_once_with(site_id,
                        storage_state=payload['storage_state'], background=saved)
                    self.oauth.start_login.reset_mock()
                    self.assertEqual(self.bridge.pending_logins(), [])

    def test_initial_import_automatically_saves_success_without_ui_acknowledgement(self):
        for provider in ('github', 'linuxdo'):
            with self.subTest(provider=provider):
                site_id = self.github['id'] if provider == 'github' else self.linuxdo['id']
                user_id = '10' if provider == 'github' else '20'
                self.change_site(site_id, user_id='', has_credential=False)
                manager = agentrouter.AgentRouterManager(self.store)
                bridge = browser_session.BridgeManager(self.store, manager, self.bridge.origin)
                self.addCleanup(manager.close)
                self.addCleanup(bridge.close)
                pair = bridge.start(site_id)
                payload = self.payload(pair)
                saved_state = {'cookies': [cookie('agentrouter.org', 'session', value='virtual-site-auth'),
                                          *payload['storage_state']['cookies']], 'origins': []}
                observed = {'status': 'observed', 'code': 'ACCOUNT_OBSERVED', 'attempted': True,
                            'claim': 'accepted', 'user_id': user_id, 'username': 'fixture-' + user_id,
                            'balance': 37, 'historicUsage': 8, 'storage_state': saved_state}
                process = Mock(returncode=0)
                process.communicate.return_value = (json.dumps(observed).encode(), None)
                with patch.object(manager, '_launch', return_value=(process, None)):
                    receipt = bridge.accept(payload)
                    worker = manager.logins[receipt['login_id']]['worker']
                    worker.join(2)
                self.assertFalse(worker.is_alive())
                helper_input = json.loads(process.communicate.call_args.kwargs['input'])
                self.assertEqual(helper_input['mode'], 'login')
                self.assertEqual(helper_input['provider'], provider)
                self.assertEqual(helper_input['storage_state'], payload['storage_state'])
                self.assertNotIn('expected_user_id', helper_input)
                pending = manager.pending_logins()[0]
                self.assertEqual((pending['ready'], pending['saved'], pending['status']), (True, True, 'saved'))
                updated = next(site for site in self.store.read()['sites'] if site['id'] == site_id)
                self.assertTrue(updated['has_credential'])
                self.assertEqual(updated['user_id'], user_id)
                saved = self.store.get_secret('site:' + site_id)
                self.assertEqual(saved['provider'], provider)
                self.assertEqual(saved['user_id'], user_id)
                self.assertEqual(saved['storage_state'], saved_state)
                self.assertEqual(sum(record['site_id'] == site_id for record in self.store.read()['checkins']), 1)
                self.assertEqual(bridge.pending_logins(), [])
                for secret in ('virtual-provider-session', 'virtual-site-auth', 'storage_state', payload['token']):
                    self.assertNotIn(secret, json.dumps(receipt))
                    self.assertNotIn(secret, json.dumps(pending))

    def test_unrelated_or_other_provider_domains_are_rejected_without_leaking_values(self):
        pair = self.pair()
        for domain in ('connect.linux.do', 'github.com.invalid', 'notgithub.com', 'example.invalid'):
            with self.subTest(domain=domain), self.assertRaises(ValueError) as raised:
                self.bridge.accept(self.payload(pair, [cookie('.github.com'), cookie(domain, value='private-fixture')]))
            self.assertNotIn('private-fixture', str(raised.exception))
        self.oauth.start_login.assert_not_called()

    def test_local_storage_is_never_imported(self):
        pair = self.pair()
        for origins in ([{'origin': agentrouter.ORIGIN, 'localStorage': [{'name': 'user', 'value': 'private-fixture'}]}],
                        [{'origin': 'https://github.com', 'localStorage': []}]):
            with self.subTest(origins=origins), self.assertRaises(ValueError):
                self.bridge.accept(self.payload(pair, origins=origins))
        self.oauth.start_login.assert_not_called()

    def test_requires_an_unexpired_nonempty_provider_cookie(self):
        pair = self.pair()
        samples = ([], [cookie('agentrouter.org', 'session')], [cookie('agentrouter.org', 'cf_clearance')],
                   [cookie('github.com', expires=self.wall)], [cookie('github.com', value='')])
        for cookies in samples:
            with self.subTest(cookies=cookies), self.assertRaises(ValueError):
                self.bridge.accept(self.payload(pair, cookies))
        self.oauth.start_login.assert_not_called()

    def test_expired_rows_are_filtered_and_session_cookies_remain_valid(self):
        pair = self.pair()
        session, persistent = cookie('.github.com'), cookie('.github.com', 'future', expires=self.wall + 1)
        stale = cookie('.github.com', 'stale', expires=self.wall - 1)
        self.bridge.accept(self.payload(pair, [session, stale, persistent]))
        self.assertEqual(self.oauth.start_login.call_args.kwargs['storage_state']['cookies'], [session, persistent])

    def test_cookie_attributes_are_validated_and_extra_fields_not_forwarded(self):
        pair = self.pair()
        for extra in ({'expires': 'forever'}, {'expires': True}, {'expires': -2}, {'path': 'invalid'},
                      {'secure': 'yes'}, {'httpOnly': 1}, {'sameSite': 'unexpected'}):
            with self.subTest(extra=extra), self.assertRaises(ValueError):
                self.bridge.accept(self.payload(pair, [dict(cookie('.github.com'), **extra)]))
        self.oauth.start_login.assert_not_called()
        selected = cookie('.github.com', extra_private_field='private-fixture')
        self.bridge.accept(self.payload(pair, [selected]))
        received = self.oauth.start_login.call_args.kwargs['storage_state']['cookies'][0]
        self.assertNotIn('extra_private_field', received)
        self.assertNotIn('private-fixture', json.dumps(received))

    def test_malformed_or_oversized_payload_never_starts_oauth(self):
        pair = self.pair()
        data = self.payload(pair)
        cases = (None, [], {'id': pair['id'], 'token': data['token']},
                 {**data, 'storage_state': {'cookies': [], 'origins': 'invalid'}},
                 {**data, 'extra': float('nan')},
                 self.payload(pair, [cookie('.github.com', value='x' * browser_session.MAX_PAYLOAD_BYTES)]))
        for value in cases:
            with self.subTest(value_type=type(value).__name__), self.assertRaises(ValueError):
                self.bridge.accept(value)
        self.oauth.start_login.assert_not_called()

    def test_invalid_token_does_not_revoke_real_pair_and_is_compared_in_constant_time(self):
        pair = self.pair()
        data = self.payload(pair)
        real_compare = browser_session.hmac.compare_digest
        with patch.object(browser_session.hmac, 'compare_digest', wraps=real_compare) as compare:
            with self.assertRaises(ValueError):
                self.bridge.accept({**data, 'token': 'wrong-token'})
            compare.assert_called_once_with('wrong-token', data['token'])
        for invalid in ({**data, 'id': 'bad'}, {**data, 'token': 1}, {**data, 'token': '非ASCII'}):
            with self.assertRaises(ValueError):
                self.bridge.accept(invalid)
        self.assertEqual(len(self.bridge.pending_logins()), 1)
        self.bridge.accept(data)
        self.oauth.start_login.assert_called_once()

    def test_expired_pair_is_rejected_and_can_be_replaced(self):
        pair = self.pair()
        self.clock += browser_session.PAIR_LIFETIME
        with self.assertRaisesRegex(ValueError, '过期'):
            self.bridge.accept(self.payload(pair))
        self.assertEqual(self.bridge.pending_logins(), [])
        replacement = self.pair()
        self.assertNotEqual(replacement['id'], pair['id'])
        self.oauth.start_login.assert_not_called()

    def test_pending_read_expires_pairs_without_writing_store(self):
        self.pair()
        self.clock += browser_session.PAIR_LIFETIME + 1
        self.assertEqual(self.bridge.pending_logins(), [])
        self.assertEqual(self.store.writes, 0)

    def test_account_binding_change_rejects_captured_session(self):
        for change in ({'user_id': '99'}, {'login_provider': 'linuxdo'}, {'base_url': 'https://other.invalid'},
                       {'adapter': 'newapi'}, {'auth_mode': 'cookie'}):
            with self.subTest(change=change):
                self.store.state['sites'][0] = dict(self.github)
                pair = self.pair()
                self.change_site(self.github['id'], **change)
                with self.assertRaisesRegex(ValueError, '配置已经变化'):
                    self.bridge.accept(self.payload(pair))
                self.assertEqual(self.bridge.pending_logins(), [])
        self.oauth.start_login.assert_not_called()

    def test_renaming_card_does_not_change_account_binding(self):
        pair = self.pair()
        self.change_site(self.github['id'], name='Renamed fixture')
        self.bridge.accept(self.payload(pair))
        self.oauth.start_login.assert_called_once()

    def test_configuration_changed_while_validating_cookies_is_detected(self):
        pair = self.pair()
        original = browser_session._session
        def change_during_validation(value, provider):
            state = original(value, provider)
            self.change_site(self.github['id'], user_id='99')
            return state
        with patch.object(browser_session, '_session', side_effect=change_during_validation):
            with self.assertRaisesRegex(ValueError, '配置已经变化'):
                self.bridge.accept(self.payload(pair))
        self.oauth.start_login.assert_not_called()

    def test_helper_failure_or_unknown_result_does_not_restore_consumed_nonce(self):
        for failure in ('exception', 'unknown-result'):
            with self.subTest(failure=failure):
                pair = self.pair()
                data = self.payload(pair)
                self.oauth.start_login.reset_mock(side_effect=True, return_value=True)
                if failure == 'exception':
                    self.oauth.start_login.side_effect = OSError('virtual failure')
                else:
                    self.oauth.start_login.return_value = {'unexpected': 'private-fixture'}
                with self.assertRaises(ValueError):
                    self.bridge.accept(data)
                self.assertEqual(self.bridge.pending_logins(), [])
                with self.assertRaises(ValueError):
                    self.bridge.accept(data)
                self.oauth.start_login.assert_called_once()
                self.assertNotIn(self.github['id'], self.bridge.starting)
                self.assertNotEqual(self.pair()['id'], pair['id'])

    def test_cancel_and_clear_remove_only_selected_pair(self):
        github, linuxdo = self.pair(), self.pair('linuxdo')
        response = self.bridge.cancel(github['id'])
        self.assertEqual(response['cancelled'], True)
        self.assertEqual([p['id'] for p in self.bridge.pending_logins()], [linuxdo['id']])
        with self.assertRaises(ValueError):
            self.bridge.accept(self.payload(github))
        self.bridge.clear_after_start(self.linuxdo['id'])
        self.assertEqual(self.bridge.pending_logins(), [])
        with self.assertRaises(ValueError):
            self.bridge.cancel(github['id'])
        self.oauth.start_login.assert_not_called()

    def test_close_revokes_all_pending_pairs_and_disallows_new_pairs(self):
        pair = self.pair()
        self.pair('linuxdo')
        self.bridge.close()
        self.assertEqual(self.bridge.pending_logins(), [])
        with self.assertRaises(ValueError):
            self.bridge.start(self.github['id'])
        with self.assertRaises(ValueError):
            self.bridge.accept(self.payload(pair))
        self.oauth.start_login.assert_not_called()

    def test_helper_is_called_without_bridge_oauth_or_store_locks_held(self):
        pair = self.pair()
        def start_without_locks(*args, **kwargs):
            acquired = threading.Event()
            def probe():
                with self.bridge.lock, self.oauth.lock, self.store.lock:
                    acquired.set()
            worker = threading.Thread(target=probe, daemon=True)
            worker.start()
            self.assertTrue(acquired.wait(1), 'bridge held a lock while starting the OAuth helper')
            worker.join(timeout=1)
            return {'id': 'e' * 32}
        self.oauth.start_login.side_effect = start_without_locks
        result = self.bridge.accept(self.payload(pair))
        self.assertEqual(result['login_id'], 'e' * 32)

    def test_concurrent_submission_starts_only_one_helper_and_blocks_repair_during_start(self):
        pair = self.pair()
        data = self.payload(pair)
        entered, release = threading.Event(), threading.Event()
        replies, failures = [], []
        def blocked_start(*args, **kwargs):
            entered.set()
            if not release.wait(2):
                raise ValueError('virtual timeout')
            return {'id': 'e' * 32}
        self.oauth.start_login.side_effect = blocked_start
        def submit():
            try:
                replies.append(self.bridge.accept(data))
            except ValueError as exc:
                failures.append(str(exc))
        first = threading.Thread(target=submit, daemon=True)
        first.start()
        try:
            self.assertTrue(entered.wait(1))
            second = threading.Thread(target=submit, daemon=True)
            second.start()
            second.join(timeout=1)
            self.assertFalse(second.is_alive())
            with self.assertRaises(ValueError):
                self.pair()
            self.assertEqual(self.bridge.pending_logins(), [])
        finally:
            release.set()
            first.join(timeout=2)
        self.assertFalse(first.is_alive())
        self.assertEqual(len(replies), 1)
        self.assertEqual(len(failures), 1)
        self.oauth.start_login.assert_called_once()

    def test_cancel_during_validation_prevents_helper_start(self):
        pair = self.pair()
        original = browser_session._session
        def cancel_during_validation(value, provider):
            state = original(value, provider)
            self.bridge.cancel(pair['id'])
            return state
        with patch.object(browser_session, '_session', side_effect=cancel_during_validation):
            with self.assertRaises(ValueError):
                self.bridge.accept(self.payload(pair))
        self.oauth.start_login.assert_not_called()


if __name__ == '__main__':
    unittest.main()
