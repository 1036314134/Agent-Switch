"""AgentRouter login integration with isolated storage and virtual browser helpers."""
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import patch

from agent_switch import agentrouter
from agent_switch.site_balance import site_balance
from agent_switch.checkin import CheckinManager, zoned_now
from agent_switch.storage import Store


class TestCipher:
    def encrypt(self, raw):
        return b'test-only:' + raw

    def decrypt(self, raw):
        return raw[len(b'test-only:'):]


def state(provider='github', session='site-fixture'):
    return {'cookies': [
        {'name': 'session', 'value': session, 'domain': 'agentrouter.org', 'path': '/',
         'expires': -1, 'httpOnly': True, 'secure': True, 'sameSite': 'Lax'},
        {'name': 'idp_fixture', 'value': 'provider-fixture',
         'domain': 'github.com' if provider == 'github' else 'connect.linux.do', 'path': '/',
         'expires': -1, 'httpOnly': True, 'secure': True, 'sameSite': 'Lax'}],
        'origins': [{'origin': agentrouter.ORIGIN,
                     'localStorage': [{'name': 'user', 'value': '{"id":10}'}]}]}


def observed(user_id='10', provider='github', **extra):
    return {'status': 'observed', 'code': 'ACCOUNT_OBSERVED', 'attempted': True,
            'claim': 'accepted', 'user_id': user_id, 'username': 'fixture-' + user_id,
            'balance': 37, 'historicUsage': 8, 'storage_state': state(provider), **extra}


class HelperProcess:
    def __init__(self, response, *, waiting=False, returncode=0):
        self.pid = 424242
        self.returncode = None
        self.expected_returncode = returncode
        self.response = json.dumps(response).encode() if isinstance(response, dict) else response
        self.release = threading.Event()
        self.started = threading.Event()
        self.calls = []
        self.stopped = False
        if not waiting:
            self.release.set()

    def communicate(self, input=None, timeout=None):
        self.calls.append((input, timeout))
        self.started.set()
        if not self.release.wait(2):
            raise subprocess.TimeoutExpired('virtual-helper', timeout)
        if self.returncode is None:
            self.returncode = self.expected_returncode
        return self.response, None

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        self.release.wait(2)
        if self.returncode is None:
            self.returncode = -15
        return self.returncode

    def terminate(self):
        self.stopped = True
        self.returncode = -15
        self.release.set()

    def kill(self):
        self.terminate()


class AgentRouterTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.store = Store(Path(temp.name) / 'store', cipher=TestCipher())
        self.checkins = CheckinManager(self.store)
        self.manager = self.checkins.agentrouter
        self.addCleanup(self.manager.close)
        self.instant = datetime(2026, 11, 26, 4, tzinfo=timezone.utc)
        self.enterContext(patch('agent_switch.checkin.zoned_now', side_effect=lambda name, instant=None:
                                zoned_now(name, instant or self.instant)))
        self.enterContext(patch('agent_switch.checkin.now_iso', side_effect=lambda: self.instant.isoformat()))
        self.enterContext(patch.object(agentrouter, 'now_iso', side_effect=lambda: self.instant.isoformat()))

    def site(self, provider='github', **extra):
        return self.checkins.save_site({'name': provider + ' fixture', 'adapter': 'agentrouter',
                                       'auth_mode': 'oauth', 'base_url': agentrouter.ORIGIN,
                                       'login_provider': provider, **extra})['site']

    def linked(self, provider='github', user_id='10', **extra):
        site = self.site(provider, **extra)
        self.store.put_secret('site:' + site['id'], {'provider': provider, 'user_id': user_id,
                                                    'storage_state': state(provider)})
        return self.checkins.save_site(site)['site']

    def baseline(self, site, *, balance=12, usage=8):
        record = {'id': 'baseline-' + site['user_id'], 'site_id': site['id'], 'site_name': site['name'],
                  'agentrouter_account': agentrouter._account(site['user_id']),
                  'agentrouter_user_id': site['user_id'], 'timestamp': (self.instant - timedelta(days=1)).isoformat(),
                  'day': '2026-11-25', 'status': 'unverified', 'reward': None, 'message': 'fixture baseline',
                  'balance': balance, 'historicUsage': usage}
        self.store.update(lambda s: s['checkins'].append(record))
        return record

    def test_balance_only_sends_unexpired_first_party_profile_cookies_and_requires_bound_id(self):
        site = self.linked("linuxdo")
        secret = self.store.get_secret("site:" + site["id"])
        cookie = {"name": "session", "value": "local-site", "domain": "agentrouter.org", "path": "/"}
        secret["storage_state"]["cookies"] = [
            cookie, {**cookie, "domain": "linux.do", "value": "third-party"},
            {**cookie, "path": "/other", "value": "wrong-path"},
            {**cookie, "value": "injected; separate=1"},
            {**cookie, "value": "expired", "expires": 1},
        ]
        self.store.put_secret("site:" + site["id"], secret)
        with patch("agent_switch.site_balance.json_request", side_effect=[
            {"success": True, "data": {"id": "10", "quota": 12500}},
            {"success": True, "data": {"display_in_currency": True, "quota_per_unit": 100}},
        ]) as fetch:
            result = site_balance(self.store, site["id"])
            self.assertEqual(result["amount"], 125)
            self.assertEqual(fetch.call_args_list[0].kwargs["headers"], {"Cookie": "session=local-site", "New-API-User": "10"})
        other = self.linked("github", "20")
        self.baseline(other, balance=1000)
        with patch("agent_switch.site_balance.json_request", return_value={"success": True, "data": {"id": 20, "quota": 77}}):
            result = site_balance(self.store, site["id"])
        self.assertEqual(result["status"], "manual_required")
        self.assertNotIn("amount", result)

    def helper(self, response, *, waiting=False):
        process = HelperProcess(response, waiting=waiting)
        self.enterContext(patch.object(self.manager, '_launch', return_value=(process, None)))
        self.enterContext(patch.object(self.manager, '_stop_process', side_effect=lambda process: process.terminate()))
        return process

    def finish_ready(self, login_id):
        self.manager.logins[login_id]['worker'].join(timeout=3)
        self.assertTrue(self.manager.pending_logins()[0]['ready'])
        return self.manager.finish_login(login_id)

    def test_two_oauth_cards_can_be_saved_before_login(self):
        cards = [self.site(provider) for provider in agentrouter.PROVIDERS]
        self.assertEqual([site['login_provider'] for site in cards], ['github', 'linuxdo'])
        self.assertEqual([site['checkin_path'] for site in cards], ['/api/oauth/github', '/api/oauth/linuxdo'])
        for site in cards:
            self.assertFalse(site['has_credential'])
            self.assertEqual(site['user_id'], '')
            self.assertIsNone(self.store.get_secret('site:' + site['id']))
        self.assertEqual([r['status'] for r in self.checkins.run(all_sites=True)['results']],
                         ['manual_required', 'manual_required'])

    def password_site(self, **extra):
        return self.checkins.save_site({'name': 'Password fixture', 'adapter': 'agentrouter',
                                       'auth_mode': 'password', 'username': 'fixture-10',
                                       'password': 'test only', **extra})['site']

    @staticmethod
    def password_observation(**extra):
        return observed(storage_state={'cookies': state()['cookies'][:1], 'origins': []}, **extra)

    def test_password_auth_is_official_only_and_never_exposes_login_secrets(self):
        for override in ({'base_url': 'https://agentrouter.org.example'}, {'password': ''},
                         {'username': '   '}, {'password': None}, {'username': None}):
            with self.subTest(override=override), self.assertRaises(ValueError):
                self.password_site(**override)
        site = self.password_site(user_id='987', checkin_path='/api/user/checkin')
        self.assertEqual((site['base_url'], site['checkin_path'], site['user_id']),
                         (agentrouter.ORIGIN, '/api/user/login', ''))
        self.assertTrue(site['has_credential'])
        self.assertNotIn('login_provider', site)
        with self.assertRaises(ValueError):
            self.manager.start_login(site['id'])
        with patch('agent_switch.site_balance.json_request') as fetch:
            self.assertEqual(site_balance(self.store, site['id'])['status'], 'manual_required')
            fetch.assert_not_called()
        with patch.object(self.manager, '_run_helper', return_value=self.password_observation()) as run:
            first, = self.checkins.run(site['id'])['results']
            self.assertEqual((first['status'], first['claim']), ('unverified', 'accepted'))
            run.assert_called_once_with({'mode': 'password', 'username': 'fixture-10', 'password': 'test only'})
            saved = self.store.read()['sites'][0]
            self.assertEqual(saved['user_id'], '10')
            self.assertEqual(self.checkins.run(all_sites=True)['results'][0]['id'], first['id'])
            self.instant += timedelta(days=1)
            run.return_value = self.password_observation(balance=54, historicUsage=16)
            second, = self.checkins.run(all_sites=True, start_if=lambda: True)['results']
            self.assertEqual((second['status'], second['reward']), ('success', 25))
            self.assertEqual(run.call_count, 2)
            self.assertEqual(run.call_args.args[0], {'mode': 'password', 'username': 'fixture-10',
                                                     'password': 'test only', 'expected_user_id': '10'})
        with patch('agent_switch.site_balance.json_request', side_effect=[
                {'success': True, 'data': {'id': 10, 'quota': 5400}},
                {'success': True, 'data': {'quota_per_unit': 100, 'quota_display_type': 'USD'}}]) as fetch:
            self.assertEqual(site_balance(self.store, site['id'])['amount'], 54)
            self.assertEqual([call.args for call in fetch.call_args_list],
                             [(agentrouter.ORIGIN + '/api/user/self',), (agentrouter.ORIGIN + '/api/status',)])
        for field in ('test only', 'fixture-10', 'site-fixture', 'storage_state'):
            self.assertNotIn(field, json.dumps(self.store.read()))

    def test_password_edits_invalidate_only_the_replaced_identity_or_session(self):
        site = self.password_site()
        key = 'site:' + site['id']
        with patch.object(self.manager, '_run_helper', return_value=self.password_observation()):
            self.checkins.run(site['id'])
        before = self.store.get_secret(key)
        renamed = self.checkins.save_site({**site, 'name': 'new name', 'username': '', 'password': ''})['site']
        self.assertEqual(self.store.get_secret(key), before)
        with self.assertRaises(ValueError):
            self.checkins.save_site({**renamed, 'username': 'other'})
        updated = self.checkins.save_site({**renamed, 'password': 'updated fixture'})['site']
        self.assertEqual(updated['user_id'], '10')
        self.assertNotIn('storage_state', self.store.get_secret(key))
        with patch.object(self.manager, '_run_helper') as run:
            record, = self.checkins.run(site['id'])['results']
            self.assertEqual(record['account_revision'], updated['account_revision'])
            run.assert_not_called()
        changed = self.checkins.save_site({**updated, 'username': 'other', 'password': 'other fixture'})['site']
        self.assertEqual(changed['user_id'], '')
        self.assertNotEqual(changed['account_revision'], updated['account_revision'])
        self.assertEqual(self.store.get_secret(key), {'username': 'other', 'password': 'other fixture'})
        oauth = self.checkins.save_site({**changed, 'auth_mode': 'oauth', 'login_provider': 'linuxdo'})['site']
        self.assertFalse(oauth['has_credential'])
        self.assertEqual(self.store.get_secret(key), {})
        with self.assertRaises(ValueError):
            self.checkins.save_site({**oauth, 'auth_mode': 'password'})

    def test_uncertain_first_password_attempt_is_scoped_to_one_card(self):
        cards = [self.password_site(username=name) for name in ('one', 'two')]
        with patch.object(self.manager, '_run_helper', return_value={
                'status': 'unverified', 'code': 'LOGIN_RESULT_UNKNOWN', 'attempted': True}) as run:
            first = self.checkins.run(all_sites=True)['results']
            self.assertEqual([r['site_id'] for r in first], [site['id'] for site in cards])
            self.assertTrue(all('agentrouter_account' not in r for r in first))
            self.assertEqual(first, self.checkins.run(all_sites=True)['results'])
            self.assertEqual(run.call_count, 2)

    def test_password_login_rejection_allows_correction_and_never_suggests_oauth(self):
        site = self.password_site()
        with patch.object(self.manager, '_run_helper', return_value={
                'status': 'manual_required', 'code': 'PASSWORD_REJECTED', 'attempted': False}) as run:
            first, = self.checkins.run(site['id'])['results']
            self.assertIn('密码', first['message'])
            self.assertNotIn('agentrouter_done_for_day', first)
            run.return_value = self.password_observation()
            self.assertEqual(self.checkins.run(site['id'])['results'][0]['claim'], 'accepted')

    def test_password_account_change_during_login_cannot_restore_old_credentials(self):
        site = self.password_site()
        def change(_payload):
            self.checkins.save_site({**site, 'username': 'other', 'password': 'other fixture'})
            return self.password_observation()
        with patch.object(self.manager, '_run_helper', side_effect=change):
            record, = self.checkins.run(site['id'])['results']
        self.assertEqual(record['status'], 'error')
        self.assertEqual(self.store.read()['sites'][0]['user_id'], '')
        self.assertEqual(self.store.get_secret('site:' + site['id']), {'username': 'other', 'password': 'other fixture'})

    def test_password_and_oauth_share_daily_account_verification(self):
        oauth = self.linked()
        self.baseline(oauth)
        password = self.password_site()
        with patch.object(self.manager, '_run_helper', return_value=self.password_observation()) as run:
            result, = self.checkins.run(password['id'])['results']
            duplicate, = self.checkins.run(oauth['id'])['results']
        run.assert_called_once()
        self.assertEqual(result['status'], 'success')
        self.assertEqual(duplicate['agentrouter_account'], result['agentrouter_account'])
        self.assertEqual(duplicate['reward'], 25)

    def test_origin_provider_and_authentication_are_fixed(self):
        for changed in ({'base_url': 'https://agentrouter.org.example'}, {'login_provider': 'other'},
                        {'auth_mode': 'cookie'}, {'adapter': 'newapi', 'auth_mode': 'oauth'}):
            with self.subTest(changed=changed), self.assertRaises(ValueError):
                self.site(**changed)
        site = self.linked()
        with patch.object(self.manager, '_run_helper') as run:
            result = self.manager.checkin({**site, 'base_url': 'https://example.invalid'},
                                         self.store.get_secret('site:' + site['id']), [], day='2026-11-26')
        self.assertEqual(result['status'], 'error')
        run.assert_not_called()

    def test_name_edit_preserves_session_and_provider_edit_invalidates_it(self):
        site = self.linked()
        before = self.store.get_secret('site:' + site['id'])
        renamed = self.checkins.save_site({**site, 'name': 'renamed'})['site']
        self.assertEqual(self.store.get_secret('site:' + site['id']), before)
        self.assertTrue(renamed['has_credential'])
        self.assertEqual(renamed['user_id'], '10')
        changed = self.checkins.save_site({**renamed, 'login_provider': 'linuxdo'})['site']
        self.assertFalse(changed['has_credential'])
        self.assertEqual(changed['user_id'], '')
        self.assertEqual(self.store.get_secret('site:' + site['id']), {})
        self.assertNotIn('login_username', changed)

    def test_verified_credit_includes_consumption_and_refreshes_encrypted_session(self):
        site = self.linked()
        self.store.update(lambda s: s['sites'][0].update(last_login_error={
            'code': 'SESSION_EXPIRED', 'message': 'fixture old failure', 'timestamp': self.instant.isoformat()}))
        self.baseline(site)
        response = observed(storage_state=state(session='refreshed-fixture'))
        with patch.object(self.manager, '_run_helper', return_value=response) as run:
            result = self.checkins.run(site['id'])['results'][0]
            repeated = self.checkins.run(site['id'])['results'][0]
        self.assertEqual((result['status'], result['reward'], result['reward_unit']),
                         ('success', 25, '站内美元额度'))
        self.assertEqual(result['agentrouter_user_id'], '10')
        self.assertEqual(result['id'], repeated['id'])
        run.assert_called_once()
        self.assertNotIn('last_login_error', self.store.read()['sites'][0])
        self.assertEqual(self.store.get_secret('site:' + site['id'])['storage_state']['cookies'][0]['value'],
                         'refreshed-fixture')
        self.assertNotIn('refreshed-fixture', json.dumps(self.store.read()))
        self.assertNotIn('storage_state', json.dumps(result))

    def test_first_observation_suppresses_repeat_and_becomes_next_day_baseline(self):
        site = self.linked()
        with patch.object(self.manager, '_run_helper', return_value=observed()) as run:
            first = self.checkins.run(site['id'])['results'][0]
            self.assertEqual(first['status'], 'unverified')
            self.assertEqual(first['claim'], 'accepted')
            self.assertIsNone(first['reward'])
            self.assertTrue(first['agentrouter_done_for_day'])
            self.assertEqual(self.checkins.run(site['id'])['results'][0]['id'], first['id'])
            self.instant += timedelta(days=1)
            run.return_value = observed(balance=54, historicUsage=16)
            second = self.checkins.run(site['id'])['results'][0]
        self.assertEqual((second['status'], second['reward']), ('success', 25))
        self.assertEqual(run.call_count, 2)

    def test_fractional_quota_units_preserve_component_precision(self):
        site = self.linked()
        self.baseline(site, balance=99.995, usage=0.005)
        with patch.object(self.manager, '_run_helper', return_value=observed(balance=124.994, historicUsage=0.006)):
            result = self.checkins.run(site['id'])['results'][0]
        self.assertEqual((result['status'], result['reward']), ('success', 25))
        self.assertEqual((result['balance'], result['historicUsage']), (124.994, 0.006))

    def test_near_daily_credit_at_native_quota_grain_is_unverified(self):
        site = self.linked()
        self.baseline(site, balance=0, usage=0)
        with patch.object(self.manager, '_run_helper', return_value=observed(balance=24.999998, historicUsage=0)):
            result = self.checkins.run(site['id'])['results'][0]
        self.assertEqual(result['status'], 'unverified')
        self.assertIsNone(result['reward'])
        self.assertIn('24.999998', result['message'])

    def test_batch_keeps_provider_sessions_and_accounts_separate(self):
        github = self.linked('github', '10')
        linuxdo = self.linked('linuxdo', '20')
        self.linked('github', '30', enabled=False)
        self.baseline(github)
        self.baseline(linuxdo)
        with patch.object(self.manager, '_run_helper', side_effect=lambda data:
                          observed(data['expected_user_id'], data['provider'])) as run:
            results = self.checkins.run(all_sites=True)['results']
        self.assertEqual([r['site_id'] for r in results], [github['id'], linuxdo['id']])
        self.assertEqual([r['agentrouter_user_id'] for r in results], ['10', '20'])
        self.assertEqual([r['reward'] for r in results], [25, 25])
        self.assertEqual([call.args[0]['provider'] for call in run.call_args_list], ['github', 'linuxdo'])
        self.assertEqual([call.args[0]['mode'] for call in run.call_args_list], ['checkin', 'interactive_checkin'])
        self.assertEqual([call.args[0]['storage_state']['cookies'][1]['domain'] for call in run.call_args_list],
                         ['github.com', 'connect.linux.do'])

    def test_scheduled_linuxdo_checkin_remains_in_background(self):
        self.linked('linuxdo', '20')
        with patch.object(self.manager, '_run_helper', return_value=observed('20', 'linuxdo')) as run:
            self.checkins.run(all_sites=True, start_if=lambda: True)
        self.assertEqual(run.call_args.args[0]['mode'], 'checkin')

    def test_same_site_account_replacement_does_not_inherit_completion(self):
        site = self.linked()
        self.baseline(site)
        with patch.object(self.manager, '_run_helper', return_value=observed()) as run:
            original = self.checkins.run(site['id'])['results'][0]
            changed = self.checkins.save_site({**site, 'login_provider': 'linuxdo'})['site']
            self.store.put_secret('site:' + site['id'], {'provider': 'linuxdo', 'user_id': '20',
                                                        'storage_state': state('linuxdo')})
            changed = self.checkins.save_site(changed)['site']
            run.return_value = observed('20', 'linuxdo')
            replacement = self.checkins.run(changed['id'])['results'][0]
        self.assertEqual(original['status'], 'success')
        self.assertEqual(replacement['status'], 'unverified')
        self.assertNotEqual(original['agentrouter_account'], replacement['agentrouter_account'])
        self.assertEqual(run.call_count, 2)

    def test_two_providers_linked_to_same_account_do_not_claim_twice(self):
        github = self.linked()
        alias = self.linked('linuxdo', '10')
        self.baseline(github)
        with patch.object(self.manager, '_run_helper', return_value=observed()) as run:
            results = self.checkins.run(all_sites=True)['results']
        self.assertEqual([row['site_id'] for row in results], [github['id'], alias['id']])
        self.assertEqual([row['reward'] for row in results], [25, 25])
        self.assertNotEqual(results[0]['id'], results[1]['id'])
        run.assert_called_once()

    def test_expired_session_before_submission_can_be_reauthenticated(self):
        site = self.linked()
        failure = {'status': 'manual_required', 'code': 'SESSION_EXPIRED', 'attempted': False}
        with patch.object(self.manager, '_run_helper', return_value=failure) as run:
            first = self.checkins.run(site['id'])['results'][0]
            self.assertEqual(first['status'], 'manual_required')
            self.assertNotIn('agentrouter_done_for_day', first)
            run.return_value = observed()
            self.checkins.run(site['id'])
        self.assertEqual(run.call_count, 2)

    def test_ambiguous_callback_never_repeats_for_account_today(self):
        site = self.linked()
        with patch.object(self.manager, '_run_helper', return_value={
                'status': 'unverified', 'code': 'LOGIN_RESULT_UNKNOWN', 'attempted': True}) as run:
            first = self.checkins.run(site['id'])['results'][0]
            repeated = self.checkins.run(site['id'])['results'][0]
        self.assertEqual(first['status'], 'unverified')
        self.assertTrue(first['agentrouter_done_for_day'])
        self.assertEqual(first['id'], repeated['id'])
        run.assert_called_once()

    def test_missing_false_or_unknown_claim_is_not_already_or_reward(self):
        for claim in (None, False, 'unknown'):
            with self.subTest(claim=claim):
                site = self.linked(user_id=str(10 + len(self.store.read()['sites'])))
                self.baseline(site)
                with patch.object(self.manager, '_run_helper', return_value=observed(site['user_id'], claim=claim)):
                    result = self.checkins.run(site['id'])['results'][0]
                self.assertEqual(result['status'], 'unverified')
                self.assertIsNone(result['reward'])

    def test_identity_mismatch_does_not_replace_session_or_reward(self):
        site = self.linked()
        before = self.store.get_secret('site:' + site['id'])
        with patch.object(self.manager, '_run_helper', return_value=observed('20')):
            result = self.checkins.run(site['id'])['results'][0]
        self.assertEqual(result['status'], 'unverified')
        self.assertTrue(result['agentrouter_done_for_day'])
        self.assertEqual(result['agentrouter_user_id'], '10')
        self.assertEqual(self.store.get_secret('site:' + site['id']), before)

    def test_invalid_profile_numbers_never_become_rewards(self):
        for bad in (float('nan'), float('inf'), True, -1):
            with self.subTest(bad=bad):
                site = self.linked(user_id=str(10 + len(self.store.read()['sites'])))
                self.baseline(site)
                with patch.object(self.manager, '_run_helper', return_value=observed(site['user_id'], historicUsage=bad)):
                    result = self.checkins.run(site['id'])['results'][0]
                self.assertEqual(result['status'], 'unverified')
                self.assertIsNone(result['reward'])
        json.dumps(self.store.read(), allow_nan=False)

    def test_unrelated_state_is_rejected_before_credentials_are_sent(self):
        site = self.linked()
        secret = self.store.get_secret('site:' + site['id'])
        secret['storage_state']['cookies'].append({'name': 'other', 'value': 'other-fixture',
                                                   'domain': 'unrelated.invalid'})
        self.store.put_secret('site:' + site['id'], secret)
        with patch.object(self.manager, '_run_helper') as run:
            result = self.checkins.run(site['id'])['results'][0]
        self.assertEqual(result['status'], 'error')
        self.assertNotIn('other-fixture', result['message'])
        run.assert_not_called()

    def test_invalid_returned_state_after_callback_suppresses_repeat(self):
        site = self.linked()
        broken = state()
        broken['origins'][0]['origin'] = 'https://unrelated.invalid'
        before = self.store.get_secret('site:' + site['id'])
        with patch.object(self.manager, '_run_helper', return_value=observed(storage_state=broken)) as run:
            first = self.checkins.run(site['id'])['results'][0]
            repeated = self.checkins.run(site['id'])['results'][0]
        self.assertEqual(first['status'], 'error')
        self.assertTrue(first['agentrouter_done_for_day'])
        self.assertEqual(first['id'], repeated['id'])
        self.assertEqual(self.store.get_secret('site:' + site['id']), before)
        run.assert_called_once()

    def test_daily_callback_cannot_restore_session_after_provider_edit(self):
        site = self.linked()

        def change_while_running(_):
            self.checkins.save_site({**site, 'login_provider': 'linuxdo'})
            return observed()

        with patch.object(self.manager, '_run_helper', side_effect=change_while_running):
            result = self.checkins.run(site['id'])['results'][0]
        self.assertEqual(result['status'], 'error')
        self.assertTrue(result['agentrouter_done_for_day'])
        self.assertEqual(self.store.read()['sites'][0]['login_provider'], 'linuxdo')
        self.assertFalse(self.store.read()['sites'][0]['has_credential'])
        self.assertEqual(self.store.get_secret('site:' + site['id']), {})

    def test_initial_login_automatically_saves_session_and_records_baseline(self):
        site = self.site()
        process = self.helper(observed(), waiting=True)
        login = self.manager.start_login(site['id'])
        self.assertTrue(process.started.wait(1))
        self.assertFalse(login['ready'])
        self.assertTrue(self.manager.finish_login(login['id'])['pending'])
        self.assertIsNone(self.store.get_secret('site:' + site['id']))
        process.release.set()
        pending = self.manager.logins[login['id']]
        pending['worker'].join(2)
        public_status = self.manager.pending_logins()[0]
        self.assertEqual(public_status['status'], 'saved')
        self.assertTrue(public_status['completed'])
        self.assertTrue(public_status['saved'])
        self.assertTrue(public_status['ready'])
        self.assertNotIn('完成登录', public_status['message'])
        self.assertEqual(self.store.get_secret('site:' + site['id'])['user_id'], '10')
        self.assertTrue(self.store.read()['sites'][0]['has_credential'])
        self.assertEqual(len(self.store.read()['checkins']), 1)
        public = json.dumps(self.manager.pending_logins())
        self.assertNotIn('site-fixture', public)
        self.assertNotIn('storage_state', public)
        finished = self.manager.finish_login(login['id'])
        self.assertTrue(finished['saved'])
        self.assertTrue(finished['completed'])
        self.assertEqual(self.manager.finish_login(login['id']), finished)
        self.assertEqual(len(self.store.read()['checkins']), 1)
        self.assertTrue(finished['site']['has_credential'])
        self.assertEqual(finished['site']['user_id'], '10')
        self.assertEqual(finished['result']['status'], 'unverified')
        self.assertEqual((finished['result']['balance'], finished['result']['historicUsage']), (37, 8))
        self.assertEqual(self.manager.pending_logins(), [])
        self.assertEqual(json.loads(process.calls[0][0]), {'mode': 'login', 'provider': 'github'})
        self.assertEqual(process.calls[0][1], 900)

    def test_terminal_helper_failure_is_reported_without_finish_or_session(self):
        site = self.site()
        self.helper({'status': 'manual_required', 'code': 'SESSION_EXPIRED', 'attempted': False})
        login = self.manager.start_login(site['id'])
        self.manager.logins[login['id']]['worker'].join(2)
        pending = self.manager.pending_logins()[0]
        self.assertEqual((pending['ready'], pending['saved'], pending['status']), (True, False, 'failed'))
        self.assertIsNone(self.store.get_secret('site:' + site['id']))
        self.assertEqual(self.store.read()['checkins'], [])
        result = self.manager.finish_login(login['id'])
        self.assertEqual(result['status'], 'failed')
        self.assertEqual(result['code'], 'SESSION_EXPIRED')
        self.assertEqual(pending['code'], result['code'])
        self.assertEqual(self.manager.finish_login(login['id']), result)
        persisted = self.store.read()['sites'][0]['last_login_error']
        self.assertEqual(persisted, {'code': 'SESSION_EXPIRED', 'message': result['message'],
                                     'timestamp': self.instant.isoformat()})
        self.assertEqual(result['site']['last_login_error'], persisted)
        self.assertEqual(self.manager.pending_logins(), [])

    def test_initial_failure_discards_raw_message_and_invalid_code(self):
        site = self.site()
        self.helper({'status': 'error', 'code': 'private_fixture_token=value',
                     'message': 'private_fixture_cookie=value', 'attempted': False})
        login = self.manager.start_login(site['id'], storage_state=state(), background=True)
        result = self.finish_ready(login['id'])
        self.assertEqual(result['code'], 'LOGIN_RESULT_UNKNOWN')
        self.assertEqual(result['site']['last_login_error']['code'], 'LOGIN_RESULT_UNKNOWN')
        public = json.dumps({'completion': result, 'metadata': self.store.read()})
        self.assertNotIn('private_fixture', public)
        self.assertIsNone(self.store.get_secret('site:' + site['id']))

    def test_initial_failure_preserves_safe_stage_code_and_guidance(self):
        cases = {'LOGIN_SETUP_FAILED': '登录环境准备失败',
                 'LOGIN_PAGE_UNAVAILABLE': '登录页面加载失败',
                 'LOGIN_BUTTON_UNAVAILABLE': '未能找到官网所选登录按钮',
                 'OAUTH_START_FAILED': '未能发起 AgentRouter 官网授权',
                 'OAUTH_CALLBACK_UNAVAILABLE': '未收到官网授权登录结果'}
        for code, message in cases.items():
            with self.subTest(code=code):
                site = self.site()
                self.helper({'status': 'error', 'code': code, 'attempted': False})
                login = self.manager.start_login(site['id'], storage_state=state(), background=True)
                result = self.finish_ready(login['id'])
                self.assertEqual(result['code'], code)
                self.assertIn(message, result['message'])
                self.assertEqual(result['site']['last_login_error']['message'], result['message'])

    def test_successful_retry_clears_persisted_login_failure(self):
        site = self.site()
        self.helper({'status': 'manual_required', 'code': 'SESSION_EXPIRED', 'attempted': False})
        failed = self.manager.start_login(site['id'], storage_state=state(), background=True)
        self.finish_ready(failed['id'])
        self.assertIn('last_login_error', self.store.read()['sites'][0])
        self.helper(observed())
        retried = self.manager.start_login(site['id'], storage_state=state(), background=True)
        result = self.finish_ready(retried['id'])
        self.assertTrue(result['saved'])
        self.assertEqual(result['code'], 'ACCOUNT_OBSERVED')
        self.assertNotIn('last_login_error', result['site'])
        self.assertNotIn('last_login_error', self.store.read()['sites'][0])
        self.assertTrue(self.store.read()['sites'][0]['has_credential'])

    def test_failure_after_provider_change_does_not_mark_new_account(self):
        site = self.site()
        process = self.helper({'status': 'manual_required', 'code': 'SESSION_EXPIRED',
                               'attempted': False}, waiting=True)
        login = self.manager.start_login(site['id'], storage_state=state(), background=True)
        self.checkins.save_site({**site, 'login_provider': 'linuxdo'})
        process.release.set()
        self.manager.logins[login['id']]['worker'].join(2)
        pending = self.manager.pending_logins()[0]
        self.assertEqual(pending['code'], 'ACCOUNT_CONFIGURATION_CHANGED')
        with self.assertRaises(ValueError):
            self.manager.finish_login(login['id'])
        current = self.store.read()['sites'][0]
        self.assertEqual(current['login_provider'], 'linuxdo')
        self.assertNotIn('last_login_error', current)
        self.assertFalse(current['has_credential'])

    def test_login_save_failure_does_not_expose_exception_details(self):
        site = self.site()
        self.helper(observed())
        with patch.object(self.manager, '_refresh', side_effect=ValueError('private_fixture_cookie=value')):
            login = self.manager.start_login(site['id'])
            self.manager.logins[login['id']]['worker'].join(2)
        pending = self.manager.pending_logins()[0]
        self.assertEqual(pending['code'], 'LOGIN_SAVE_FAILED')
        self.assertNotIn('private_fixture', json.dumps(pending))
        with self.assertRaisesRegex(ValueError, '未能保存 AgentRouter 登录结果'):
            self.manager.finish_login(login['id'])
        persisted = self.store.read()['sites'][0]['last_login_error']
        self.assertEqual(persisted['code'], 'LOGIN_SAVE_FAILED')
        self.assertNotIn('private_fixture', json.dumps(self.store.read()))

    def test_unacknowledged_completion_does_not_block_daily_or_next_login(self):
        site = self.site()
        process = self.helper(observed())
        login = self.manager.start_login(site['id'])
        self.manager.logins[login['id']]['worker'].join(2)
        with patch.object(self.manager, '_run_helper') as run:
            result = self.checkins.run(site['id'])['results'][0]
        self.assertEqual(result['agentrouter_user_id'], '10')
        run.assert_not_called()
        another = self.manager.start_login(site['id'])
        self.manager.logins[another['id']]['worker'].join(2)
        self.assertTrue(self.manager.finish_login(another['id'])['saved'])
        self.assertEqual(json.loads(process.calls[-1][0])['expected_user_id'], '10')

    def test_concurrent_finish_acknowledgements_do_not_repeat_persistence(self):
        site = self.site()
        self.helper(observed())
        with patch.object(self.manager, '_refresh', wraps=self.manager._refresh) as refresh:
            login = self.manager.start_login(site['id'])
            self.manager.logins[login['id']]['worker'].join(2)
            results = []
            threads = [threading.Thread(target=lambda: results.append(self.manager.finish_login(login['id'])))
                       for _ in range(4)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(2)
            self.assertFalse(any(thread.is_alive() for thread in threads))
            self.assertEqual(len(results), 4)
            self.assertTrue(all(result == results[0] for result in results))
            refresh.assert_called_once()
        self.assertEqual(len(self.store.read()['checkins']), 1)
        self.assertEqual(self.manager.pending_logins(), [])

    def test_cancel_completed_login_only_dismisses_result_without_recording_twice(self):
        site = self.site()
        process = self.helper(observed())
        login = self.manager.start_login(site['id'])
        self.manager.logins[login['id']]['worker'].join(2)
        secret = self.store.get_secret('site:' + site['id'])
        result = self.manager.cancel_login(login['id'])
        self.assertFalse(result['cancelled'])
        self.assertTrue(result['saved'])
        self.assertFalse(process.stopped)
        self.assertEqual(self.store.get_secret('site:' + site['id']), secret)
        self.assertEqual(len(self.store.read()['checkins']), 1)
        self.assertTrue(self.manager.finish_login(login['id'])['saved'])

    def test_imported_provider_state_uses_background_login_and_preserves_binding(self):
        for provider, user_id in (('github', '10'), ('linuxdo', '20')):
            with self.subTest(provider=provider):
                site = self.linked(provider, user_id)
                imported = state(provider, session='imported-fixture')
                process = self.helper(observed(user_id, provider))
                login = self.manager.start_login(site['id'], storage_state=imported, background=True)
                self.manager.logins[login['id']]['worker'].join(2)
                payload = json.loads(process.calls[0][0])
                self.assertEqual(payload['mode'], 'connect')
                self.assertEqual(payload['provider'], provider)
                self.assertEqual(payload['expected_user_id'], user_id)
                self.assertEqual(payload['storage_state'], imported)
                self.assertTrue(self.manager.finish_login(login['id'])['saved'])
                self.assertNotIn('imported-fixture', json.dumps(self.store.read()))

    def test_first_import_can_bind_new_account_without_expected_identity(self):
        site = self.site()
        process = self.helper(observed())
        login = self.manager.start_login(site['id'], storage_state=state(), background=True)
        self.manager.logins[login['id']]['worker'].join(2)
        payload = json.loads(process.calls[0][0])
        self.assertEqual(payload['mode'], 'connect')
        self.assertNotIn('expected_user_id', payload)
        self.assertEqual(payload['storage_state'], state())
        self.assertEqual(self.store.read()['sites'][0]['user_id'], '10')
        self.assertTrue(self.manager.finish_login(login['id'])['saved'])

    def test_imported_state_rejects_unrelated_domain_before_helper_starts(self):
        site = self.site()
        imported = state()
        imported['cookies'].append({'name': 'other', 'value': 'other-fixture', 'domain': 'unrelated.invalid'})
        with patch.object(self.manager, '_launch') as launch, self.assertRaises(ValueError):
            self.manager.start_login(site['id'], storage_state=imported, background=True)
        launch.assert_not_called()
        self.assertIsNone(self.store.get_secret('site:' + site['id']))

    def test_late_success_after_cancellation_cannot_save_session(self):
        site = self.site()
        process = HelperProcess(observed(), waiting=True)
        started, release = threading.Event(), threading.Event()

        def communicate(*args):
            started.set()
            release.wait(2)
            return observed()

        with patch.object(self.manager, '_launch', return_value=(process, None)), \
                patch.object(self.manager, '_communicate', side_effect=communicate), \
                patch.object(self.manager, '_stop_process', side_effect=lambda _: release.set()):
            login = self.manager.start_login(site['id'])
            self.assertTrue(started.wait(1))
            self.assertTrue(self.manager.cancel_login(login['id'])['cancelled'])
        self.assertIsNone(self.store.get_secret('site:' + site['id']))
        self.assertFalse(self.store.read()['sites'][0]['has_credential'])
        self.assertEqual(self.store.read()['checkins'], [])
        self.assertEqual(self.manager.pending_logins(), [])

    def test_late_success_after_shutdown_cannot_save_session(self):
        site = self.site()
        process = HelperProcess(observed(), waiting=True)
        started, release = threading.Event(), threading.Event()

        def communicate(*args):
            started.set()
            release.wait(2)
            return observed()

        with patch.object(self.manager, '_launch', return_value=(process, None)), \
                patch.object(self.manager, '_communicate', side_effect=communicate), \
                patch.object(self.manager, '_stop_process', side_effect=lambda _: release.set()):
            self.manager.start_login(site['id'])
            self.assertTrue(started.wait(1))
            self.manager.close()
        self.assertIsNone(self.store.get_secret('site:' + site['id']))
        self.assertFalse(self.store.read()['sites'][0]['has_credential'])
        self.assertEqual(self.store.read()['checkins'], [])
        self.assertEqual(self.manager.pending_logins(), [])

    def test_rename_during_login_uses_current_name_and_keeps_binding(self):
        site = self.site()
        process = self.helper(observed(), waiting=True)
        login = self.manager.start_login(site['id'])
        self.checkins.save_site({**site, 'name': 'updated name'})
        process.release.set()
        result = self.finish_ready(login['id'])
        self.assertEqual(result['site']['name'], 'updated name')
        self.assertEqual(result['result']['site_name'], 'updated name')

    def test_provider_change_while_manual_login_is_pending_rejects_old_capture(self):
        site = self.site()
        process = self.helper(observed(), waiting=True)
        login = self.manager.start_login(site['id'])
        self.checkins.save_site({**site, 'login_provider': 'linuxdo'})
        process.release.set()
        self.manager.logins[login['id']]['worker'].join(2)
        with self.assertRaises(ValueError):
            self.manager.finish_login(login['id'])
        self.assertEqual(self.store.get_secret('site:' + site['id']), {})
        self.assertFalse(self.store.read()['sites'][0]['has_credential'])
        self.assertEqual(self.manager.pending_logins(), [])

    def test_manual_relogin_pins_expected_account_identity(self):
        site = self.linked()
        before = self.store.get_secret('site:' + site['id'])
        process = self.helper(observed('20'))
        login = self.manager.start_login(site['id'])
        result = self.finish_ready(login['id'])
        self.assertEqual(json.loads(process.calls[0][0])['expected_user_id'], '10')
        self.assertEqual(result['result']['status'], 'unverified')
        self.assertEqual(result['result']['agentrouter_user_id'], '10')
        self.assertEqual(self.store.get_secret('site:' + site['id']), before)

    def test_invalid_manual_capture_retains_attempt_without_overwriting_session(self):
        site = self.linked()
        before = self.store.get_secret('site:' + site['id'])
        broken = state()
        broken['origins'][0]['origin'] = 'https://unrelated.invalid'
        self.helper(observed(storage_state=broken))
        login = self.manager.start_login(site['id'])
        self.manager.logins[login['id']]['worker'].join(2)
        with self.assertRaises(ValueError):
            self.manager.finish_login(login['id'])
        self.assertEqual(self.store.get_secret('site:' + site['id']), before)
        record = self.store.read()['checkins'][0]
        self.assertEqual(record['status'], 'error')
        self.assertTrue(record['agentrouter_done_for_day'])
        self.assertEqual((record['balance'], record['historicUsage']), (37, 8))
        with self.assertRaises(ValueError):
            self.manager.finish_login(login['id'])
        self.assertEqual(len(self.store.read()['checkins']), 1)
        with patch.object(self.manager, '_run_helper') as run:
            self.assertEqual(self.checkins.run(site['id'])['results'][0]['id'], record['id'])
        run.assert_not_called()

    def test_same_card_duplicate_login_and_checkin_are_blocked_while_pending(self):
        site = self.linked()
        process = self.helper(observed(), waiting=True)
        login = self.manager.start_login(site['id'])
        with self.assertRaises(ValueError):
            self.manager.start_login(site['id'])
        with patch.object(self.manager, '_run_helper') as run:
            result = self.checkins.run(site['id'])['results'][0]
        self.assertEqual(result['status'], 'manual_required')
        run.assert_not_called()
        process.release.set()
        self.finish_ready(login['id'])

    def test_cancel_initial_login_stops_helper_and_saves_no_session(self):
        site = self.site()
        process = self.helper(observed(), waiting=True)
        login = self.manager.start_login(site['id'])
        result = self.manager.cancel_login(login['id'])
        self.assertTrue(result['cancelled'])
        self.assertTrue(process.stopped)
        self.assertIsNone(self.store.get_secret('site:' + site['id']))
        self.assertEqual(self.manager.pending_logins(), [])

    def test_shutdown_marks_ambiguous_bound_login_and_rejects_new_helpers(self):
        site = self.linked()
        process = self.helper(observed(), waiting=True)
        self.manager.start_login(site['id'])
        self.manager.close()
        self.assertTrue(process.stopped)
        self.assertEqual(self.manager.pending_logins(), [])
        record = self.store.read()['checkins'][0]
        self.assertEqual(record['status'], 'unverified')
        self.assertTrue(record['agentrouter_done_for_day'])
        self.assertEqual(record['agentrouter_user_id'], '10')
        with self.assertRaises(ValueError):
            self.manager.start_login(site['id'])

    def test_shutdown_continues_after_concurrent_pending_removal(self):
        sites = [self.linked(), self.linked('linuxdo', '20')]
        processes = [HelperProcess(observed(), waiting=True), HelperProcess(observed('20', 'linuxdo'), waiting=True)]
        available = iter(processes)

        def launch():
            process = next(available)
            self.manager.processes.add(process)
            return process, None

        with patch.object(self.manager, '_launch', side_effect=launch), \
                patch.object(self.manager, '_stop_process', side_effect=lambda process: process.terminate()):
            logins = [self.manager.start_login(site['id']) for site in sites]
            first_worker = self.manager.logins[logins[0]['id']]['worker']
            original_cancel = self.manager.cancel_login

            def concurrently_removed(login_id):
                if login_id == logins[0]['id']:
                    self.manager.logins.pop(login_id)
                    raise ValueError('concurrently removed fixture')
                return original_cancel(login_id)

            with patch.object(self.manager, 'cancel_login', side_effect=concurrently_removed):
                self.manager.close()
            first_worker.join(2)
        self.assertTrue(all(process.stopped for process in processes))
        self.assertEqual(self.manager.pending_logins(), [])
        self.assertEqual(self.manager.processes, set())


class AgentRouterRunnerTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.manager = agentrouter.AgentRouterManager(Store(Path(temp.name), cipher=TestCipher()))
        self.addCleanup(self.manager.close)

    def test_fixed_helper_uses_stdin_and_suppresses_debug_output(self):
        process = HelperProcess({'status': 'manual_required', 'code': 'SESSION_EXPIRED', 'attempted': False})
        with patch.object(self.manager, '_node', return_value='node'), \
                patch.object(Path, 'is_file', return_value=True), \
                patch.dict(agentrouter.os.environ, {'DEBUG': '*', 'PWDEBUG': '1', 'NODE_DEBUG': 'http'}), \
                patch.object(subprocess, 'Popen', return_value=process) as launch:
            result = self.manager._run_helper({'mode': 'checkin', 'provider': 'github',
                                               'expected_user_id': '10', 'storage_state': state()})
        self.assertEqual(result['status'], 'manual_required')
        args, opts = launch.call_args
        self.assertEqual(args[0], ['node', str(agentrouter.HELPER)])
        self.assertIs(opts['stderr'], subprocess.DEVNULL)
        self.assertNotIn('DEBUG', opts['env'])
        self.assertNotIn('PWDEBUG', opts['env'])
        self.assertNotIn('NODE_DEBUG', opts['env'])
        self.assertEqual(process.calls[0][1], 180)
        self.assertEqual(json.loads(process.calls[0][0])['storage_state'], state())
        self.assertEqual(self.manager.processes, set())

    def test_uncertain_exit_or_invalid_json_discards_raw_output(self):
        for raw, code in ((b'fixture-sensitive-output', 0), (b'{"status":"observed"}', 1)):
            with self.subTest(code=code):
                process = HelperProcess(raw, returncode=code)
                with patch.object(self.manager, '_launch', return_value=(process, None)):
                    result = self.manager._run_helper({'mode': 'login', 'provider': 'github'})
                self.assertEqual(result, {'status': 'unverified', 'code': 'LOGIN_RESULT_UNKNOWN', 'attempted': True})

    def test_user_initiated_checkin_allows_time_for_consent(self):
        process = HelperProcess({'status': 'error', 'code': 'LOGIN_WINDOW_CLOSED', 'attempted': False})
        with patch.object(self.manager, '_launch', return_value=(process, None)):
            self.manager._run_helper({'mode': 'interactive_checkin', 'provider': 'linuxdo'})
        self.assertEqual(process.calls[0][1], 900)

    def test_timeout_stops_owned_helper_and_returns_unknown_attempt(self):
        process = HelperProcess(b'', waiting=True)
        process.release.set()
        with patch.object(self.manager, '_launch', return_value=(process, None)), \
                patch.object(process, 'communicate', side_effect=[subprocess.TimeoutExpired('virtual', 180), (b'', None)]), \
                patch.object(self.manager, '_stop_process') as stop:
            result = self.manager._run_helper({'mode': 'checkin', 'provider': 'github'})
        self.assertTrue(result['attempted'])
        self.assertEqual(result['status'], 'unverified')
        stop.assert_called_once_with(process)

    def test_windows_cancel_targets_only_the_live_owned_process_tree(self):
        process = HelperProcess(b'', waiting=True)
        process.release.set()
        with patch.object(agentrouter.os, 'name', 'nt'), \
                patch.object(subprocess, 'run') as kill:
            self.manager._stop_process(process)
        args, opts = kill.call_args
        self.assertEqual(args[0], ['taskkill.exe', '/PID', '424242', '/T', '/F'])
        self.assertIs(opts['stdout'], subprocess.DEVNULL)
        self.assertIs(opts['stderr'], subprocess.DEVNULL)
        self.assertNotIn('shell', opts)
        with patch.object(subprocess, 'run') as kill:
            self.manager._stop_process(process)
        kill.assert_not_called()


if __name__ == '__main__':
    unittest.main()
