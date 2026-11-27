from datetime import datetime, timedelta
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from agent_switch import anyrouter


class AnyRouterBrowserTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.ledger = Path(temp.name) / 'daily.json'
        self.binding = Path(temp.name) / 'anyrouter-ledger.json'
        self.binding.write_text(json.dumps({'accounts': ['fixture-account'], 'path': str(self.ledger)}),
                                encoding='utf-8')
        self.site = {'id': 'card', 'base_url': anyrouter.ORIGIN}
        self.secret = {'username': 'fixture-account', 'password': 'fixture-only'}
        self.today = datetime(2026, 2, 18, 12).astimezone()
        self.day = self.enterContext(patch.object(anyrouter, 'local_now', return_value=self.today))
        self.login = self.enterContext(patch.object(anyrouter, '_login'))
        self.login.return_value = {'status': 'observed', 'claim': 'accepted', 'balance': 37, 'historicUsage': 8}

    def run_account(self, history=()):
        return anyrouter.browser_checkin(self.site, self.secret, history, ledger_link=self.binding)

    def old_record(self, checked_at, **overrides):
        item = {'username': 'fixture-account', 'checkedAtUtc': checked_at.isoformat(), 'login': 'success',
                'creditStatus': 'sign_in_success', 'balance': 16, 'historicUsage': 4,
                'netCreditChange': 25, 'verifiedIncrease': 25, **overrides}
        day = {checked_at.date().isoformat(): {'accounts': {'fixture-account': item}}}
        self.ledger.write_text(json.dumps(day), encoding='utf-8')

    def test_old_ledger_baseline_includes_consumption(self):
        self.old_record(self.today - timedelta(days=1))
        record = self.run_account()
        self.assertEqual((record['status'], record['reward']), ('success', 25))
        self.assertEqual(record['historicUsage'], 8)
        self.login.assert_called_once_with('fixture-account', 'fixture-only')

    def test_old_ledger_today_avoids_login_even_if_renamed_site(self):
        self.old_record(self.today)
        self.site['name'] = 'renamed card'
        record = self.run_account()
        self.assertEqual((record['status'], record['reward'], record['reward_unit']),
                         ('already', 25, '站内美元额度'))
        self.login.assert_not_called()

    def test_old_ledger_today_preserves_confirmed_signin_without_inventing_credit(self):
        self.old_record(self.today, verifiedIncrease=0, netCreditChange=0)
        record = self.run_account()
        self.assertEqual((record['status'], record['claim'], record['reward']), ('unverified', 'accepted', None))
        self.assertTrue(record['anyrouter_done_for_day'])
        self.login.assert_not_called()

    def test_first_observation_suppresses_repeat_and_supplies_tomorrow_baseline(self):
        initial = self.run_account()
        self.assertIsNone(initial['reward'])
        self.assertEqual(initial['status'], 'unverified')
        self.assertEqual(initial['claim'], 'accepted')
        history = [{**initial, 'timestamp': self.today.isoformat(), 'site_id': self.site['id']}]
        repeated = self.run_account(history)
        self.assertTrue(repeated['reused_record'])
        self.login.assert_called_once()
        self.day.return_value = self.today + timedelta(days=1)
        self.login.return_value.update(balance=54, historicUsage=16)
        self.assertEqual(self.run_account(history)['reward'], 25)

    def test_new_username_on_same_card_does_not_inherit_old_claim(self):
        self.old_record(self.today)
        previous = {**self.run_account(), 'timestamp': self.today.isoformat(), 'site_id': self.site['id']}
        self.secret['username'] = 'another-user'
        record = self.run_account([previous])
        self.assertEqual(record['status'], 'unverified')
        self.assertNotEqual(previous['anyrouter_account'], record['anyrouter_account'])
        self.login.assert_called_once_with('another-user', 'fixture-only')

    def test_unknown_or_zero_credit_never_becomes_reward(self):
        self.old_record(self.today - timedelta(days=1))
        self.login.return_value.update(claim='unknown')
        self.assertEqual(self.run_account()['status'], 'unverified')
        self.login.return_value.update(claim='accepted', balance=12, historicUsage=8)
        self.assertIsNone(self.run_account()['reward'])
        self.login.return_value.update(claim='already')
        self.assertEqual(self.run_account()['status'], 'already')

    def test_challenge_may_be_retried_but_ambiguous_submission_is_not_repeated(self):
        self.login.return_value = {'status': 'manual_required', 'code': 'HUMAN_VERIFICATION_REQUIRED'}
        challenge = self.run_account()
        self.assertEqual(challenge['status'], 'manual_required')
        self.login.return_value = {'status': 'unverified', 'code': 'LOGIN_RESULT_UNKNOWN'}
        unknown = self.run_account([{**challenge, 'timestamp': self.today.isoformat()}])
        repeat = self.run_account([{**unknown, 'timestamp': self.today.isoformat(), 'site_id': self.site['id']}])
        self.assertEqual((repeat['status'], repeat['reused_record']), ('unverified', True))
        self.assertEqual(self.login.call_count, 2)

    def test_only_credentials_for_official_origin_can_be_sent(self):
        self.site['base_url'] = 'https://anyrouter.top.example'
        self.assertEqual(self.run_account()['status'], 'error')
        self.login.assert_not_called()

    def test_an_alias_gets_its_own_row_without_repeating_login(self):
        self.old_record(self.today)
        original = {**self.run_account(), 'site_id': 'first-card', 'id': 'first-row',
                    'day': self.today.date().isoformat(), 'timestamp': self.today.isoformat()}
        alias = self.run_account([original])
        self.assertEqual(alias['status'], 'already')
        for field in ('site_id', 'day', 'id', 'timestamp', 'reused_record'):
            self.assertNotIn(field, alias)
        own_row = {**alias, 'site_id': self.site['id'], 'id': 'second-row', 'timestamp': self.today.isoformat()}
        self.assertEqual(self.run_account([own_row, original])['id'], 'second-row')
        self.login.assert_not_called()

    def test_unbound_account_ignores_damaged_ledger(self):
        self.ledger.write_text('{', encoding='utf-8')
        self.secret['username'] = 'not-in-binding'
        self.assertEqual(self.run_account()['status'], 'unverified')
        self.login.assert_called_once()

    def test_missing_binding_can_use_app_history_and_invalid_binding_stops(self):
        self.binding.unlink()
        self.assertEqual(self.run_account()['status'], 'unverified')
        self.binding.write_text('[]', encoding='utf-8')
        self.assertEqual(self.run_account()['status'], 'error')
        self.login.assert_called_once()


class AnyRouterRunnerTests(unittest.TestCase):
    def test_fixed_helper_accepts_credentials_from_stdin_only(self):
        with patch.object(anyrouter.shutil, 'which', return_value='node'), \
                patch.object(Path, 'is_file', return_value=True), \
                patch.object(subprocess, 'run', return_value=subprocess.CompletedProcess(
                    [], 0, stdout=b'{"status":"error","code":"LOGIN_FAILED"}')) as run:
            result = anyrouter._login('fixture-user', 'fixture-secret')
        self.assertEqual(result['code'], 'LOGIN_FAILED')
        args, opts = run.call_args
        self.assertEqual(args[0], ['node', str(anyrouter.HELPER)])
        self.assertEqual(json.loads(opts['input']), {'username': 'fixture-user', 'password': 'fixture-secret'})
        self.assertIs(opts['stderr'], subprocess.DEVNULL)

    def test_uncertain_exit_discards_helper_output(self):
        with patch.object(anyrouter.shutil, 'which', return_value='node'), \
                patch.object(Path, 'is_file', return_value=True), \
                patch.object(subprocess, 'run', return_value=subprocess.CompletedProcess(
                    [], 1, stdout=b'fixture-sensitive-output')):
            self.assertEqual(anyrouter._login('fixture-user', 'fixture-secret'),
                             {'status': 'unverified', 'code': 'LOGIN_RESULT_UNKNOWN'})
