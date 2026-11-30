import json
import subprocess
import unittest
from datetime import datetime
from unittest.mock import patch

from agent_switch import chatflows


class ChatFlowsTest(unittest.TestCase):
    def setUp(self):
        self.site = {'base_url': chatflows.ORIGIN, 'auth_mode': 'bearer'}
        self.secret = {'credential': 'Bearer example'}
        patcher = patch('agent_switch.chatflows.json_request')
        self.request = patcher.start()
        self.addCleanup(patcher.stop)

    def set_password_mode(self):
        self.site['auth_mode'] = 'password'
        self.secret = {'username': 'test@example.invalid', 'password': 'test-only'}

    def test_current_chrome_limits_command_and_keeps_only_confirmed_result(self):
        site = dict(self.site, adapter='chatflows', auth_mode='chrome')
        def response(raw):
            return subprocess.CompletedProcess([], 0, json.dumps(raw, ensure_ascii=False).encode('utf-8-sig'))
        with patch('agent_switch.chatflows.subprocess.run') as run:
            run.side_effect = [response({'status': 'success', 'reward': '4.5', 'message': 'private page text'}),
                               response({'status': 'success'}),
                               response({'status': 'already', 'code': 'ALREADY'}),
                               response({'status': 'ok', 'amount': 0, 'unit': 'private account label'})]
            claimed = chatflows.checkin(site, self.secret)
            self.assertEqual((claimed['status'], claimed['reward'], claimed['reward_unit']), ('success', 4.5, '站内额度'))
            self.assertNotIn('private', str(claimed))
            confirmed = chatflows.checkin(site, None)
            self.assertEqual(confirmed, {'status': 'success', 'message': 'ChatFlowsAI 官网已确认本轮签到。'})
            self.assertEqual(chatflows.checkin(site, None)['status'], 'already')
            reading = chatflows.balance(site, None)
            self.assertEqual((reading['status'], reading['amount'], reading['unit']), ('ok', 0, '站内额度'))
            self.assertIsNotNone(datetime.fromisoformat(reading['checked_at']).tzinfo)
            for call, mode in zip(run.call_args_list, ['checkin', 'checkin', 'checkin', 'balance']):
                cmd = call.args[0]
                self.assertTrue(cmd[0].endswith('powershell.exe'))
                self.assertTrue(cmd[cmd.index('-File')+1].endswith('chatflows_chrome.ps1'))
                self.assertEqual(cmd[-2:], ['-Mode', mode])
                self.assertNotIn('example', str(call))
                self.assertEqual(call.kwargs['stdin'], subprocess.DEVNULL)
                self.assertEqual(call.kwargs['stderr'], subprocess.DEVNULL)
                self.assertEqual(call.kwargs['timeout'], 100)
        self.request.assert_not_called()

    def test_chrome_wrong_origin_timeout_and_unexpected_helper_output(self):
        site = dict(self.site, adapter='chatflows', auth_mode='chrome')
        with patch('agent_switch.chatflows.subprocess.run') as run:
            self.assertEqual(chatflows.checkin(dict(site, base_url='https://example.invalid'), None)['status'], 'error')
            run.assert_not_called()
            for raw in (b'garbled', b'null', b'{"status":"success","reward":true}', b'x' * 8193,
                        b'{"status":"ok","amount":3,"message":"private"}'):
                run.return_value = subprocess.CompletedProcess([], 0, raw)
                result = chatflows.checkin(site, None)
                self.assertEqual(result['status'], 'unverified')
                self.assertNotIn('private', str(result))
            run.return_value = subprocess.CompletedProcess([], 0,
                b'{"status":"manual_required","code":"LOGIN_REQUIRED","message":"private account label"}')
            problem = chatflows.balance(site, None)
            self.assertEqual(problem['status'], 'manual_required')
            self.assertNotIn('private', str(problem))
            run.side_effect = subprocess.TimeoutExpired('fixture', 100)
            self.assertEqual(chatflows.checkin(site, None)['status'], 'unverified')
            self.assertEqual(chatflows.balance(site, None)['status'], 'unavailable')
        self.request.assert_not_called()

    def test_balance_uses_only_status_and_keeps_zero(self):
        self.request.return_value = {'code': 0, 'data': {'balance': '0.00', 'can_checkin': True}}
        result = chatflows.balance(self.site, self.secret)
        self.assertEqual(('ok', 0, '站内额度'), (result['status'], result['amount'], result['unit']))
        self.assertIsNotNone(datetime.fromisoformat(result['checked_at']).tzinfo)
        self.request.assert_called_once_with(chatflows.ORIGIN + '/api/checkin/status', headers={
            'Authorization': 'Bearer example', 'Content-Type': 'application/json'})

    def test_malformed_balance_is_unavailable(self):
        for bad in (None, True, [], 'NaN', 'Infinity', '12 credits'):
            with self.subTest(value=bad):
                self.request.return_value = {'code': 0, 'data': {'balance': bad}}
                self.assertEqual('unavailable', chatflows.balance(self.site, self.secret)['status'])

    def test_eligible_claim_uses_reported_reward_and_no_post_body(self):
        self.request.side_effect = [{'code': 0, 'data': {'can_checkin': True}},
                                    {'code': 0, 'data': {'amount': '37.50'}}]
        result = chatflows.checkin(self.site, self.secret)
        self.assertEqual(('success', 37.5, '站内额度'), (result['status'], result['reward'], result['reward_unit']))
        status, claim = self.request.call_args_list
        self.assertEqual(chatflows.ORIGIN + '/api/checkin/status', status.args[0])
        self.assertEqual(chatflows.ORIGIN + '/api/checkin', claim.args[0])
        self.assertEqual({'method': 'POST', 'headers': status.kwargs['headers']}, claim.kwargs)

    def test_already_and_uncertain_status_never_attempt_claim(self):
        cases = [
            ({'code': 0, 'data': {'can_checkin': False}}, 'already'),
            ({'code': 0, 'data': {'can_checkin': 1}}, 'unverified'),
            ({'code': 0, 'data': None}, 'unverified'),
            ({'code': False, 'data': {'can_checkin': True}}, 'error'),
            ({'_status': 401, '_error': 'http_error'}, 'manual_required'),
            ({'code': 401}, 'manual_required'),
            ({'_status': 307, '_error': 'redirect_blocked'}, 'manual_required'),
            ({'_error': 'human_verification_or_invalid_response'}, 'manual_required'),
            ({'_error': 'connection_failed'}, 'error'),
        ]
        for response, expected in cases:
            with self.subTest(response=response):
                self.request.reset_mock()
                self.request.return_value = response
                self.assertEqual(expected, chatflows.checkin(self.site, self.secret)['status'])
                self.assertEqual(1, self.request.call_count)

    def test_claim_conflict_or_missing_confirmation_never_replays_submission(self):
        cases = [
            ({'_status': 409, '_error': 'http_error'}, 'already'),
            ({'code': 409}, 'already'),
            ({'code': 0, 'data': {}}, 'unverified'),
            ({'code': 0, 'data': {'amount': -5}}, 'unverified'),
            ({'_error': 'connection_failed'}, 'unverified'),
        ]
        for response, expected in cases:
            with self.subTest(response=response):
                self.request.reset_mock()
                self.request.side_effect = [{'code': 0, 'data': {'can_checkin': True}}, response]
                self.assertEqual(expected, chatflows.checkin(self.site, self.secret)['status'])
                self.assertEqual(2, self.request.call_count)

    def test_wrong_origin_and_invalid_token_make_no_requests(self):
        for mode in ('bearer', 'password'):
            site = dict(self.site, base_url='https://example.invalid', auth_mode=mode)
            self.assertEqual('error', chatflows.checkin(site, self.secret)['status'])
            self.assertEqual('unavailable', chatflows.balance(site, self.secret)['status'])
        for token in ('', 'one\r\ntwo', 'abc xyz', None):
            self.assertEqual('manual_required', chatflows.checkin(self.site, {'credential': token})['status'])
        self.request.assert_not_called()

    def test_password_login_once_for_checkin_without_persisting_tokens(self):
        self.set_password_mode()
        saved_secret = self.secret.copy()
        self.request.side_effect = [
            {'code': 0, 'data': {'access_token': 'example', 'refresh_token': 'ignored',
                                 'user': {'email': 'TEST@example.invalid'}}},
            {'code': 0, 'data': {'can_checkin': True}},
            {'code': 0, 'data': {'amount': 50}},
        ]
        result = chatflows.checkin(self.site, self.secret)
        login, status, claim = self.request.call_args_list
        self.assertEqual(chatflows.ORIGIN + '/api/v1/auth/login', login.args[0])
        self.assertEqual({'method': 'POST', 'data': {'email': saved_secret['username'], 'password': saved_secret['password']}}, login.kwargs)
        self.assertEqual('Bearer example', status.kwargs['headers']['Authorization'])
        self.assertEqual(status.kwargs['headers'], claim.kwargs['headers'])
        self.assertEqual(saved_secret, self.secret)
        self.assertEqual(50, result['reward'])
        self.assertNotIn('example', str(result))

    def test_password_login_then_balance_does_not_claim(self):
        self.set_password_mode()
        self.request.side_effect = [{'code': 0, 'data': {'access_token': 'example'}},
                                    {'code': 0, 'data': {'can_checkin': True, 'balance': 19.25}}]
        self.assertEqual(19.25, chatflows.balance(self.site, self.secret)['amount'])
        self.assertEqual(2, self.request.call_count)
        self.assertEqual(chatflows.ORIGIN + '/api/checkin/status', self.request.call_args.args[0])
        self.assertNotIn('method', self.request.call_args.kwargs)

    def test_extra_login_challenge_and_account_mismatch_stop_before_checkin(self):
        self.set_password_mode()
        for response in ({'code': 0, 'data': {'requires_2fa': True, 'temp_token': 'ignored'}},
                         {'_status': 400, '_error': 'http_error'},
                         {'code': 0, 'data': {'access_token': 'wrong', 'user': {'email': 'other@example.invalid'}}}):
            with self.subTest(response=response):
                self.request.reset_mock()
                self.request.return_value = response
                self.assertEqual('manual_required', chatflows.checkin(self.site, self.secret)['status'])
                self.assertEqual(1, self.request.call_count)
