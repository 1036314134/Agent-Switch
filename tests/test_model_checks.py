"""Isolation, cost controls and comparability for active and passive checks."""

from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

from agent_switch import model_capability
from agent_switch.model_checks import ModelChecks, route_summary
from agent_switch.model_probe import ProbeError


class ModelChecksTests(unittest.TestCase):
    def setUp(self):
        root = Path(__file__).resolve().parents[1] / '.test-tmp'
        root.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(dir=root)
        self.addCleanup(tmp.cleanup)
        self.client = Mock()
        self.target = dict(id='provider:x', name='test', protocol='responses', disabled='',
                           platforms=[dict(id=p, protocol='responses', efforts=['low', 'high'])
                                      for p in ('api', 'codex_cli')],
                           efforts=['low', 'high'], models=['test'], model='test', identity='route')
        self.client.targets.return_value = [self.target]
        self.client.identity.return_value = 'route'
        self.client.ask.return_value = dict(text='private model output', model='test', input_tokens=15, output_tokens=2)
        self.checks = ModelChecks(Path(tmp.name), self.client, Mock(list_events=lambda _: []))
        self.addCleanup(self.checks.close)
        self.data = dict(target=self.target['id'], identity='route', model='test', mode='capability', effort='high',
                         requests=6, platform='codex_cli')

    def finish(self):
        until = time.monotonic() + 5
        while self.checks.progress()['active'] and time.monotonic() < until:
            time.sleep(.01)
        self.assertIsNone(self.checks.progress()['active'])
        return self.checks.snapshot()['history'][0]

    def batch_data(self, *models, mode='availability', count=1):
        items = [dict(target=self.target['id'], identity=self.target['identity'], platform='codex_cli',
                      model=model, effort='high') for model in models]
        self.target['models'] = list(models)
        return dict(mode=mode, items=items, requests=count * len(items))

    def test_batch_validates_every_row_before_starting_any_request(self):
        data = self.batch_data('test', 'other')
        first, second = data['items']
        bad_rows = [None, [], {}, dict(second, target=[]), dict(second, model=['bad']),
                    dict(second, model='unknown'), dict(second, effort='off'), dict(second, identity='old'),
                    dict(second, platform='gemini_cli'), dict(second, target='node:endpoint:unknown'),
                    dict(second, url='https://invalid'), dict(second, compare=True), dict(second, mode='both'),
                    dict(first, platform='api', effort='low')]
        for bad in bad_rows:
            with self.subTest(row=bad), self.assertRaisesRegex(ValueError, '第 2 项'):
                self.checks.start_batch(dict(data, items=[first, bad]))
        for override in [dict(items=[]), dict(items='abc'), dict(mode=[]), dict(mode='anything'),
                         dict(items=[first], requests=True), dict(requests=2.0), dict(requests=3),
                         dict(repeat=True), dict(compare=True), dict(anchor='other')]:
            with self.subTest(override=override), self.assertRaises(ValueError):
                self.checks.start_batch(dict(data, **override))
        self.target['disabled'] = '本地策略限制'
        with self.assertRaisesRegex(ValueError, '本地策略限制'):
            self.checks.start_batch(data)
        self.assertEqual(self.checks.progress(), dict(active=None, latest=None, batch=None))
        self.client.ask.assert_not_called()

    def test_batch_preserves_selection_order_and_shares_questions_not_scores(self):
        data = self.batch_data('test', 'other', 'test', mode='capability', count=6)
        third = dict(self.target, id='provider:y', identity='route-y', name='second')
        self.client.targets.return_value.append(third)
        data['items'][2].update(target=third['id'], identity=third['identity'], effort='low', platform='api')
        self.client.ask.side_effect = ([dict(text='private')] * 6
                                       + [ProbeError('限流', stage='http', http_status=429)]
                                       + [dict(text='private')] * 6)
        started = self.checks.start_batch(data)
        self.finish()
        batch = self.checks.snapshot()['batch']
        self.assertEqual(batch, self.checks.progress()['batch'])
        self.assertEqual(batch['id'], started['active']['id'])
        self.assertEqual((batch['state'], batch['mode'], batch['planned']), ('completed', 'capability', 18))
        self.assertEqual([i['state'] for i in batch['items']], ['completed', 'failed', 'completed'])
        self.assertEqual([i['state'] for i in started['batch']['items']], ['running', 'queued', 'queued'])
        self.assertEqual([i['report'] for i in batch['items']], self.checks.history[::-1])
        self.assertEqual(batch['items'][1]['report']['failure'], dict(stage='http', http_status=429))
        self.assertTrue(all(r['batch_id'] == batch['id'] and 'comparison' not in r for r in self.checks.history))
        calls = self.client.ask.call_args_list
        self.assertEqual([c.args[:3] for c in calls], [('provider:x', 'test', 'high')] * 6
                         + [('provider:x', 'other', 'high')] + [('provider:y', 'test', 'low')] * 6)
        self.assertEqual([c.args[3] for c in calls[:6]], [c.args[3] for c in calls[7:]])
        self.assertTrue(all(c.kwargs['expected_identity'] == 'route-y' and c.kwargs['platform'] == 'api'
                            for c in calls[-6:]))
        self.assertNotIn('private', self.checks.path.read_text(encoding='utf-8'))
        self.assertNotIn('private', str(batch))
        self.client.ask.side_effect = None
        self.checks.start(self.data)
        self.finish()
        self.assertEqual(self.checks.progress()['batch'], batch)

    def test_batch_cancellation_keeps_finished_rows_and_skips_remaining_requests(self):
        ready, release = threading.Event(), threading.Event()

        def wait(_target, model, *args, **kwargs):
            if model == 'second':
                ready.set()
                release.wait(3)
            return dict(text='42')

        data = self.batch_data('test', 'second', 'third')
        self.client.ask.side_effect = wait
        started = self.checks.start_batch(data)
        try:
            self.assertTrue(ready.wait(2))
            progress = self.checks.progress()
            active = progress['active']
            self.assertTrue(active['batch'])
            self.assertEqual((active['id'], active['index'], active['model'], active['planned']),
                             (started['batch']['id'], 1, 'second', 1))
            self.assertEqual([i['state'] for i in progress['batch']['items']], ['completed', 'running', 'queued'])
            with self.assertRaisesRegex(ValueError, '当前检测'):
                self.checks.start(self.data)
            with self.assertRaisesRegex(ValueError, '当前检测'):
                self.checks.start_batch(data)
            with self.assertRaises(ValueError):
                self.checks.cancel('other')
            cancelling = self.checks.cancel(active['id'])
            self.assertTrue(cancelling['active']['cancelling'])
            self.assertEqual(cancelling['batch'], progress['batch'])
        finally:
            release.set()
        self.assertEqual(self.finish()['state'], 'cancelled')
        batch = self.checks.progress()['batch']
        self.assertEqual(batch['state'], 'cancelled')
        self.assertEqual([i['state'] for i in batch['items']], ['completed', 'cancelled', 'skipped'])
        self.assertNotIn('report', batch['items'][2])
        self.assertEqual(len(self.checks.history), 2)
        self.assertEqual(self.client.ask.call_count, 2)
        self.assertEqual(progress['batch']['items'][1]['state'], 'running')
        restarted = ModelChecks(self.checks.path.parent, self.client, self.checks.telemetry)
        self.assertEqual(restarted.history, self.checks.history)
        self.assertIsNone(restarted.progress()['batch'])
        self.assertIsNone(restarted.progress()['active'])

    def test_batch_fingerprint_and_both_enforce_full_budget_without_continuations(self):
        for mode, count in [('fingerprint', 3), ('both', 9)]:
            data = self.batch_data('test', 'other', mode=mode, count=count)
            with self.assertRaisesRegex(ValueError, '请求次数'):
                self.checks.start_batch(dict(data, requests=count))
            self.client.ask.reset_mock()
            self.client.ask.return_value = dict(text='42')
            started = self.checks.start_batch(data)
            self.finish()
            self.assertEqual(started['batch']['planned'], count * 2)
            self.assertEqual(self.client.ask.call_count, count * 2)
            for row in self.checks.progress()['batch']['items']:
                self.assertEqual(row['report']['done'], count)
                self.assertIn('fingerprint', row['report'])
                self.assertEqual('capability' in row['report'], mode == 'both')

    def test_batch_results_can_outlive_history_limit_and_failed_replacement(self):
        data = self.batch_data(*(f'test-{i}' for i in range(102)))
        self.client.ask.return_value = dict(text='42')
        with patch('agent_switch.model_checks.atomic_write', new=lambda *_: None):
            self.checks.start_batch(data)
            self.finish()
        batch = self.checks.progress()['batch']
        self.assertEqual(len(batch['items']), 102)
        self.assertTrue(all(i['report']['state'] == 'completed' for i in batch['items']))
        self.assertEqual(len(self.checks.history), 100)
        self.assertEqual(self.client.ask.call_count, 102)
        with patch('agent_switch.model_checks.threading.Thread.start', side_effect=RuntimeError('failed')):
            with self.assertRaises(RuntimeError):
                self.checks.start_batch(data)
        self.assertIsNone(self.checks.progress()['active'])
        self.assertEqual(self.checks.progress()['batch'], batch)
        self.checks.close()
        with self.assertRaises(ValueError):
            self.checks.start_batch(data)

    def test_route_comparison_uses_forwarded_and_keeps_missing_unknown(self):
        event = dict(source='proxy', status='success', request_model='alias', forwarded_model='xyz',
                     requested_effort='high', response_effort='high', response_model='xyz-2026-12-01')
        summary = route_summary([event, dict(event, response_model=''), dict(event, source='codex_session'),
                                 dict(event, response_effort='low'), dict(event, status='error'),
                                 dict(event, source='subagent', response_model='abc')])
        self.assertEqual((summary['total'], summary['different'], summary['unknown']), (4, 2, 1))
        self.assertEqual(summary['rows'][0]['fields'], ['强度'])

    def test_no_calls_for_bad_parameters_no_auto_repeat_on_restart(self):
        for overrides in (dict(target='url'), dict(identity='stale'), dict(requests=3), dict(model='wrong'),
                          dict(platform='gemini_cli'), dict(platform=None),
                          dict(mode='abc'), dict(effort='unknown'), dict(compare=True), dict(repeat='true'),
                          dict(compare=True, effort='low', requests=12), dict(anchor='missing'), dict(repeat=True)):
            with self.assertRaises(ValueError):
                self.checks.start({**self.data, **overrides})
        self.target['disabled'] = '冷却'
        with self.assertRaisesRegex(ValueError, '冷却'):
            self.checks.start(self.data)
        self.client.ask.assert_not_called()

    def test_old_reports_only_comparable_with_direct_api(self):
        active = self.checks.start(self.data)['active']
        self.assertEqual(active['platform'], 'codex_cli')
        first = self.finish()
        self.assertEqual(first.pop('platform'), 'codex_cli')
        self.assertEqual(self.client.ask.call_args.kwargs['platform'], 'codex_cli')
        self.assertIs(self.client.ask.call_args.kwargs['cancel_event'], self.checks.stopping)
        with self.assertRaisesRegex(ValueError, '条件不同'):
            self.checks.start(dict(self.data, anchor=first['id']))
        self.checks.start(dict(self.data, platform='api', anchor=first['id']))
        self.assertEqual(self.finish()['comparison']['id'], first['id'])

    def test_availability_never_expands_to_more_than_one_question(self):
        data = dict(self.data, mode='availability', requests=1)
        for override in (dict(repeat=True, requests=3), dict(compare=True), dict(anchor='previous'),
                         dict(requests=True), dict(requests=3)):
            with self.assertRaises(ValueError):
                self.checks.start(dict(data, **override))
        self.client.ask.assert_not_called()
        task = next(t for t in model_capability.tasks(41) if t['id'] == 'path')
        self.client.ask.return_value = dict(text=task['answer'], model='test', output_tokens=5)
        with patch('agent_switch.model_checks.secrets.randbits', return_value=41):
            self.checks.start(data)
            report = self.finish()
        self.client.ask.assert_called_once_with('provider:x', 'test', 'high', task['prompt'], 4096,
                                                expected_identity='route', platform='codex_cli',
                                                cancel_event=self.checks.stopping)
        self.assertEqual(report['availability'], {'correct': True, 'label': task['label']})
        self.assertEqual((report['state'], report['done'], report['planned']), ('completed', 1, 1))
        self.assertGreaterEqual(report['elapsed_ms'], 0)
        self.assertNotIn('capability', report)
        self.assertNotIn('fingerprint', report)
        with self.assertRaisesRegex(ValueError, '条件不同'):
            self.checks.start(dict(self.data, anchor=report['id']))

    def test_availability_distinguishes_answer_quality_model_and_failed_response(self):
        data = dict(self.data, mode='availability', requests=1)
        self.client.ask.side_effect = [
            dict(text='wrong private answer', model='another-model'),
            ProbeError('上游回答被截断。', stage='response', http_status=200, reason='MAX_TOKENS'),
            ProbeError('本机未收到请求。'),
            ValueError('unexpected private error'),
        ]
        self.checks.start(data)
        r = self.finish()
        self.assertEqual(r['state'], 'completed')
        self.assertFalse(r['availability']['correct'])
        self.assertTrue(r['model_difference'])
        for expected in [dict(stage='response', http_status=200, reason='MAX_TOKENS'),
                         dict(stage='local'), dict(stage='internal')]:
            self.checks.start(data)
            report = self.finish()
            self.assertEqual(report['failure'], expected)
            self.assertEqual(report['state'], 'failed')
            self.assertNotIn('availability', report)
        self.assertEqual(self.client.ask.call_count, 4)
        self.assertNotIn('private', self.checks.path.read_text(encoding='utf-8'))

    def test_both_and_low_comparison_only_store_aggregate(self):
        self.checks.start(dict(self.data, mode='both', compare=True, requests=15))
        r = self.finish()
        self.assertEqual(r['state'], 'completed')
        self.assertEqual(r['done'], 15)
        self.assertEqual(r['input_tokens'], 225)
        self.assertEqual(r['fingerprint']['status'], 'inconclusive')
        self.assertEqual(r['capability']['total'], 6)
        self.assertEqual(r['capability']['low_total'], 6)
        for index in range(3, 15, 2):
            a, b = self.client.ask.call_args_list[index:index + 2]
            self.assertEqual(a.args[3], b.args[3])
            self.assertEqual({a.args[2], b.args[2]}, {'low', 'high'})
            self.assertEqual(a.kwargs['expected_identity'], 'route')
        raw = self.checks.path.read_text(encoding='utf-8')
        self.assertNotIn('private model output', raw)
        self.assertNotIn('十进制整数', raw)
        other = ModelChecks(self.checks.path.parent, self.client, self.checks.telemetry)
        self.assertEqual(other.history, [r])
        self.assertIsNone(other.progress()['active'])

    @patch('agent_switch.model_checks.INTERVAL', 0)
    def test_bounded_monitor_uses_same_tasks_and_reports_decline(self):
        with patch('agent_switch.model_checks.secrets.randbits', return_value=7):
            self.client.ask.side_effect = ([dict(text=t['answer']) for t in model_capability.tasks(7)]
                                           + [dict(text='wrong')] * 18)
            self.checks.start(dict(self.data, repeat=True, requests=18))
            self.finish()
            last, second, first = self.checks.history
            self.assertEqual(self.client.ask.call_count, 18)
            for report in (second, last):
                self.assertTrue(report['comparison']['review'])
                self.assertEqual(report['comparison']['delta'], -6)
                self.assertEqual(report['comparison']['id'], first['id'])
            with self.assertRaises(ValueError):
                self.checks.start(dict(self.data, effort='low', anchor=first['id']))
            self.checks.start(dict(self.data, anchor=first['id']))
            self.assertEqual(self.finish()['comparison']['delta'], -6)

    def test_mixed_route_stops_early(self):
        self.client.ask.side_effect = [dict(text='1', model='x'), dict(text='1', model='y')]
        self.checks.start(dict(self.data, repeat=True, requests=18))
        r = self.finish()
        self.assertEqual(r['state'], 'failed')
        self.assertIn('不同型号', r['message'])
        self.assertNotIn('capability', r)
        self.assertEqual(self.client.ask.call_count, 2)

    def test_cancel_does_not_start_next_call(self):
        ready, release = threading.Event(), threading.Event()

        def wait(*args, **kwargs):
            ready.set()
            release.wait(3)
            return dict(text='123')
        self.client.ask.side_effect = wait
        job = self.checks.start(self.data)['active']
        try:
            self.assertTrue(ready.wait(2))
            with self.assertRaises(ValueError):
                self.checks.start(self.data)
            with self.assertRaises(ValueError):
                self.checks.cancel('stale')
            self.checks.cancel(job['id'])
        finally:
            release.set()
        self.assertEqual(self.finish()['state'], 'cancelled')
        self.assertEqual(self.client.ask.call_count, 1)

    def test_malformed_history_kept_intact(self):
        path = self.checks.path
        path.write_bytes(b'invalid')
        self.checks = ModelChecks(path.parent, self.client, self.checks.telemetry)
        self.checks.start(self.data)
        self.finish()
        self.assertEqual(path.read_bytes(), b'invalid')
        self.assertTrue(self.checks.snapshot()['warning'])
