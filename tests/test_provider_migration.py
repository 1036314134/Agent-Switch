"""Isolated ownership migration and scoped backup recovery for the original shared list."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import uuid

from agent_switch.storage import Store, atomic_write, find_legacy_antigravity_provider, find_provider
from test_core import TestCipher


def provider(number, protocol='openai', **fields):
    return {'id': f'{number:032x}', 'protocol': protocol,
            'model': 'gemini-4-neon' if protocol == 'gemini' else 'gpt-6.1-sol', **fields}


class ProviderMigrationTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.store = Store(Path(directory), cipher=TestCipher())

    def write_v1(self, rows, **fields):
        state = {**Store.defaults(), 'version': 1, 'providers': rows, **fields}
        original = json.dumps(state, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
        self.store.path.write_bytes(original)
        return original

    def put_backup(self, kind, active):
        bid = uuid.uuid4().hex
        self.store.put_secret('backup:' + bid, {'active': active, 'config': 'opaque-snapshot'})
        return {'id': bid, 'kind': kind, 'timestamp': 'v1'}

    def test_protocol_defaults_keep_identity_and_original_metadata(self):
        rows = [provider(n, 'gemini' if n < 3 else 'openai') for n in range(1, 8)]
        rows[3].update(prices={'input': 1.0}, extra_models=['other-model'],
                       aggregation_capabilities={'image_input': False, 'reasoning_levels': []})
        fields = {'active': {'antigravity': {'mode': 'provider', 'provider_id': rows[0]['id']}},
                  'settings': {'checkin_time': '02:00', 'timezone': 'Asia/Shanghai'},
                  'sites': [{'id': 'site'}], 'checkins': [{'result': 'success'}],
                  'unrelated_future_field': [42]}
        old = self.write_v1(rows, **fields)
        self.assertEqual(self.store.read()['version'], 1)
        self.assertEqual(list(self.store.root.glob('state.v1-*.json')), [])
        with patch.object(self.store, 'get_secret', side_effect=AssertionError('unneeded credential access')):
            self.store.migrate_provider_clients()
        state = json.loads(self.store.path.read_bytes())
        self.assertEqual(state['version'], 2)
        self.assertEqual(state['providers'], [{**row, 'client': 'antigravity' if i < 2 else 'codex'}
                                              for i, row in enumerate(rows)])
        for key, expected in fields.items():
            self.assertEqual(state[key], expected)
        backups = list(self.store.root.glob('state.v1-*.json'))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_bytes(), old)
        with patch('agent_switch.storage.atomic_write', side_effect=AssertionError('second write')):
            self.store.migrate_provider_clients()

    def test_backup_and_aggregation_evidence_only_splits_confirmed_shared_rows(self):
        dual, codex_only, ag_only, untouched, dual_caps = [provider(i) for i in range(1, 6)]
        dual_caps['aggregation_capabilities'] = {'image_input': True}
        rows = [dual, codex_only, ag_only, untouched, dual_caps]
        old_key = {'api_key': 'fixture-upstream', 'proxy_key': 'fixture-old-proxy'}
        for row in [dual, dual_caps]:
            self.store.put_secret('provider:' + row['id'], old_key)
        backups = [
            self.put_backup('codex', {'kind': 'aggregation', 'members': [dual['id'], codex_only['id']]}),
            self.put_backup('antigravity-credential', {'mode': 'provider', 'provider_id': ag_only['id']}),
            self.put_backup('antigravity-desktop-config', {'mode': 'provider', 'provider_id': dual_caps['id']}),
            self.put_backup('other', {'mode': 'provider', 'provider_id': untouched['id']}),
            {'id': uuid.uuid4().hex, 'kind': 'codex'},   # Existing metadata without backup file.
        ]
        self.write_v1(rows, backups=backups,
                      active={'antigravity': {'mode': 'provider', 'provider_id': dual['id']},
                              'codex': {'kind': 'provider', 'id': codex_only['id']}},
                      settings={'codex_aggregation': {'members': [dual['id'], codex_only['id']]}})
        self.store.migrate_provider_clients()
        state = self.store.read()
        self.assertEqual(state['active']['codex']['id'], codex_only['id'])
        self.assertEqual(state['settings']['codex_aggregation']['members'], [dual['id'], codex_only['id']])
        self.assertEqual(state['backups'], backups)
        self.assertEqual(len(state['providers']), 7)
        for row in [dual, dual_caps, codex_only, untouched]:
            self.assertEqual(find_provider(state, row['id'], 'codex')['model'], row['model'])
        self.assertEqual(find_provider(state, ag_only['id'], 'antigravity')['model'], ag_only['model'])
        self.assertIsNone(find_legacy_antigravity_provider(state, None))
        self.assertIsNone(find_legacy_antigravity_provider(state, ag_only['id']))
        with self.assertRaises(ValueError):
            find_provider(state, dual['id'], 'antigravity')
        with self.assertRaises(ValueError):
            find_provider(state, dual['id'], None)
        new_ag_id = state['active']['antigravity']['provider_id']
        self.assertEqual(find_legacy_antigravity_provider(state, dual['id'])['id'], new_ag_id)
        self.assertFalse(find_legacy_antigravity_provider(state, dual['id']).get('legacy_proxy_retired'))
        self.assertTrue(find_legacy_antigravity_provider(state, dual_caps['id'])['legacy_proxy_retired'])
        for row in (dual, dual_caps):
            clone = find_legacy_antigravity_provider(state, row['id'])
            secret = self.store.get_secret('provider:' + clone['id'])
            self.assertEqual(secret['api_key'], old_key['api_key'])
            self.assertEqual(secret['legacy_proxy_key'], old_key['proxy_key'])
            self.assertNotEqual(secret['proxy_key'], old_key['proxy_key'])
            self.assertEqual(self.store.get_secret('provider:' + row['id']), old_key)
            self.assertNotIn('legacy_proxy_key', clone)
        self.assertNotIn(b'fixture-', self.store.path.read_bytes())
        self.store.put_secret('provider:' + new_ag_id, {'api_key': 'replacement-credential'})
        self.assertEqual(self.store.get_secret('provider:' + dual['id']), old_key)

    def test_only_currently_proxied_antigravity_selection_accepts_old_chat(self):
        row, gemini = provider(1), provider(2, 'gemini')
        pid = row['id']
        self.store.put_secret('provider:' + pid, {'api_key': 'fixture-upstream', 'proxy_key': 'fixture-old'})
        history = self.put_backup('antigravity-desktop-config', {'mode': 'provider', 'provider_id': pid})
        same = {'mode': 'provider', 'provider_id': pid}
        for selection, retired in [
                ({**same, 'proxy_enabled': True}, False),
                (same, False),  # Before direct-connect support.
                ({**same, 'proxy_enabled': False}, True),
                ({'mode': 'official'}, True),
                ({'mode': 'provider', 'provider_id': gemini['id'], 'proxy_enabled': True}, True),
                (None, True)]:
            with self.subTest(selection=selection):
                active = {'codex': {'kind': 'provider', 'id': pid}}
                if selection:
                    active['antigravity'] = selection
                self.write_v1([row, gemini], active=active, backups=[history])
                self.store.migrate_provider_clients()
                state = self.store.read()
                clone = find_legacy_antigravity_provider(state, pid)
                self.assertEqual(bool(clone.get('legacy_proxy_retired')), retired)
                self.assertEqual(self.store.get_secret('provider:' + clone['id'])['legacy_proxy_key'], 'fixture-old')
                if selection and selection.get('provider_id') == pid:
                    self.assertEqual(state['active']['antigravity'], {**selection, 'provider_id': clone['id']})
                else:
                    self.assertEqual(state['active'].get('antigravity'), selection)

    def test_scoped_recovery_supports_old_urls_but_rejects_the_other_client(self):
        row = provider(1, antigravity_model='ag-model')
        pid = row['id']
        self.store.put_secret('provider:' + pid, {'api_key': 'upstream', 'proxy_key': 'legacy'})
        self.write_v1([row], settings={'codex_aggregation': {'members': [pid]}})
        self.store.migrate_provider_clients()
        clone = find_legacy_antigravity_provider(self.store.read(), pid)
        old_url = 'http://127.0.0.1:8787/proxy/' + pid
        new_url = 'http://127.0.0.1:8787/proxy/' + clone['id']
        group = 'http://127.0.0.1:8787/aggregate/' + 'a' * 32 + '/v1'
        self.store.check_backup_relay(old_url, client='antigravity')
        self.store.check_backup_relay(old_url, client='codex')
        self.store.check_backup_relay(new_url, client='antigravity')
        with self.assertRaises(ValueError):
            self.store.check_backup_relay(new_url, client='codex')
        with self.assertRaisesRegex(ValueError, 'Codex 聚合'):
            self.store.check_backup_relay(group, client='antigravity')
        self.store.check_backup_relay(group, {'id': 'a' * 32, 'members': [pid]}, client='codex')
        with self.assertRaises(ValueError):
            self.store.check_backup_relay(group, {'id': 'a' * 32, 'members': [clone['id']]}, client='codex')
        self.store.update(lambda s: s.update(providers=[clone]))
        self.store.check_backup_relay(old_url, client='antigravity')
        with self.assertRaises(ValueError):
            self.store.check_backup_relay(old_url, client='codex')
        self.store.update(lambda s: s.update(providers=[{**row, 'client': 'codex'}]))
        with self.assertRaises(ValueError):
            self.store.check_backup_relay(old_url, client='antigravity')

    def test_interrupted_publish_reuses_credential_and_skips_unrelated_orphan(self):
        row = provider(1, antigravity_model='ag-model')
        pid = row['id']
        secret = {'api_key': 'fixture-upstream', 'proxy_key': 'fixture-old-local'}
        self.store.put_secret('provider:' + pid, secret)
        old = self.write_v1([row], active={'codex': {'kind': 'provider', 'id': pid}})
        candidates = [uuid.uuid5(uuid.NAMESPACE_URL, f'agent-switch/provider-v1/antigravity/{pid}/{n}').hex
                      for n in range(2)]
        orphan = {'api_key': 'fixture-orphan'}
        self.store.put_secret('provider:' + candidates[0], orphan)

        def fail_metadata(path, data):
            if path == self.store.path:
                raise OSError('simulated interrupted publish')
            atomic_write(path, data)

        with patch('agent_switch.storage.atomic_write', side_effect=fail_metadata), self.assertRaises(OSError):
            self.store.migrate_provider_clients()
        self.assertEqual(self.store.path.read_bytes(), old)
        staged = self.store.get_secret('provider:' + candidates[1])
        self.assertEqual(staged['legacy_proxy_key'], secret['proxy_key'])
        self.assertEqual(self.store.get_secret('provider:' + candidates[0]), orphan)
        with patch.object(self.store, 'put_secret', side_effect=AssertionError('orphan must be reused')):
            self.store.migrate_provider_clients()
            self.store.migrate_provider_clients()
        self.assertEqual(self.store.get_secret('provider:' + candidates[1]), staged)
        self.assertEqual(self.store.get_secret('provider:' + pid), secret)
        self.assertEqual(find_legacy_antigravity_provider(self.store.read(), pid)['id'], candidates[1])
        snapshots = list(self.store.root.glob('state.v1-*.json'))
        self.assertEqual([p.read_bytes() for p in snapshots], [old])

    def test_missing_dual_credential_leaves_original_state_recoverable(self):
        row = provider(1, antigravity_model='other-gateway')
        old = self.write_v1([row], settings={'codex_aggregation': {'members': [row['id']]}})
        with self.assertRaisesRegex(ValueError, '凭据'):
            self.store.migrate_provider_clients()
        self.assertEqual(self.store.path.read_bytes(), old)
        self.assertEqual(self.store.read()['version'], 1)
