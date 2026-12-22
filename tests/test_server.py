"""Exercise the actual dashboard handler against isolated state and fake clients."""
import http.client
import hmac
from contextlib import contextmanager
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import socket
import tempfile
import threading
import time
import tomllib
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib.parse import urlencode, urlsplit

from agent_switch.server import Application, make_server
from agent_switch.browser_session import EXTENSION_ORIGIN
from agent_switch.network_monitor import NetworkMonitor
from agent_switch.storage import Store


@contextmanager
def responses_upstream(*, answer=None):
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            requests.append((self.path, self.headers['Authorization'], body['model']))
            self.send_response(200)
            self.send_header('Content-Type', 'text/event-stream')
            self.end_headers()
            event = {'type': 'response.completed'}
            if answer is not None:
                event['response'] = {'model': body['model'], 'output_text': answer,
                                     'usage': {'input_tokens': 20, 'output_tokens': 4}}
            self.wfile.write(b'data: ' + json.dumps(event).encode() + b'\n\n')

        def do_GET(self):
            if self.path != '/v1/models' or self.headers.get('Authorization') != 'Bearer test-key-0':
                self.send_error(401)
                return
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"data":[{"id":"extra"},{"id":"same-model"},{"id":"extra"},{"id":"bad id"}]}')

    with ThreadingHTTPServer(('127.0.0.1', 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f'http://127.0.0.1:{server.server_port}', requests
        finally:
            server.shutdown()
            thread.join()


class TestCipher:
    def encrypt(self, raw):
        return b"test-only:" + raw

    def decrypt(self, raw):
        return raw[len(b"test-only:"):]


class ServerTests(unittest.TestCase):
    def setUp(self):
        temporary_root = Path(__file__).resolve().parents[1] / ".test-tmp"
        temporary_root.mkdir(exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(dir=temporary_root)
        self.root = Path(self.tmp.name)
        self.store = Store(self.root / "store", cipher=TestCipher())
        with patch("agent_switch.server.AntigravityManager", return_value=SimpleNamespace(status=lambda: {"supported": False})):
            self.app = Application(self.store, "http://127.0.0.1:0", codex_home=self.root / "codex",
                                   gemini_home=self.root / "gemini", devin_home=self.root / "devin",
                                   allow_local_upstream=True)
        self.server = make_server(self.app, 0)
        self.app.origin = f"http://127.0.0.1:{self.server.server_port}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.app.close()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(2)
        self.tmp.cleanup()

    def call(self, path, data=None, *, headers=None, authorized=True, raw=None, method=None, half_close=False):
        client = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        hdrs = {"Content-Type": "application/json"}
        if authorized:
            hdrs["X-Agent-Switch-Token"] = self.app.token
        if headers:
            hdrs.update(headers)
        payload = raw if raw is not None else json.dumps(data) if data is not None else None
        try:
            client.request(method or ("POST" if payload is not None else "GET"), path, payload, hdrs)
            if half_close:
                client.sock.shutdown(socket.SHUT_WR)
            response = client.getresponse()
            return response.status, dict(response.getheaders()), response.read()
        finally:
            client.close()

    def test_appearance_is_persistent_and_does_not_change_client_settings(self):
        before = self.store.read()['settings']
        for theme in ('night', 'orange', 'sky'):
            appearance = {'theme': theme, 'clients': {'codex': False, 'codex_cli': True, 'devin': True}}
            status, _, body = self.call('/api/settings/save', {'appearance': appearance})
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body)['appearance'], appearance)
        for bad in [None, {}, {'theme': 'none', 'clients': {}}, {'theme': 'sky', 'clients': []},
                    {'theme': 'sky', 'clients': {'codex': 1}}, {'theme': 'sky', 'clients': {'../': True}}]:
            self.assertEqual(self.call('/api/settings/save', {'appearance': bad})[0], 400)
        self.assertEqual(self.store.read()['settings'], {**before, 'appearance': appearance})

    def test_dashboard_highlight_prefers_ongoing_work_and_only_exposes_stage_statuses(self):
        pipelines = self.app.subagents.pipelines
        self.assertIsNone(pipelines.dashboard_highlight())
        with pipelines._connect() as db:
            db.executemany("""INSERT INTO pipelines
                (id, title, topic, workspace_dir, status, config_json, stages_json, artifacts_json, child_run_ids_json, created_at)
                VALUES (?, ?, '', '', ?, '{}', ?, '{}', '[]', ?)""", [
                ('p1', 'Ongoing', 'running', '[{"status":"running","prompt":"private"}]', '2026-12-10'),
                ('p2', 'Later', 'completed', 'invalid', '2026-12-11'),
            ])
        self.assertEqual(pipelines.dashboard_highlight(), {
            'title': 'Ongoing', 'status': 'running', 'current_action': None, 'stages': ['running']})
        with pipelines._connect() as db:
            db.execute("UPDATE pipelines SET status = 'completed' WHERE id = 'p1'")
        self.assertEqual(pipelines.dashboard_highlight(), {
            'title': 'Later', 'status': 'completed', 'current_action': None, 'stages': []})

    def test_display_sort_settings_are_scoped_and_validated(self):
        for scope, mode in [('sites', 'adapter'), ('pool', 'model'), ('codex', 'name'), ('codex_cli', 'name_desc')]:
            self.assertEqual(self.call('/api/settings/save', {'list_sort': dict(scope=scope, mode=mode)})[0], 200)
        for bad in [False, {}, dict(scope='pool', mode='adapter'), dict(scope='others', mode='name')]:
            self.assertEqual(self.call('/api/settings/save', {'list_sort': bad})[0], 400)
        self.assertEqual(self.store.read()['settings']['list_sort'],
                         {'sites': 'adapter', 'pool': 'model', 'codex': 'name', 'codex_cli': 'name_desc'})

    def test_batch_order_is_one_authenticated_settings_request(self):
        path = "/api/subagents/research/settings"
        endpoint = self.app.subagents.save_endpoint({
            "name": "Fixture", "base_url": "http://127.0.0.1:8912", "protocol": "openai",
            "api_mode": "codex_cli", "api_key": "test", "model": "one", "extra_models": ["two"],
            "max_permission_mode": "workspace_write", "enabled": True,
        })["endpoint"]
        node = "endpoint:" + endpoint["id"]
        rows = [{"node_id": node, "model": model} for model in ("two", "one")]
        request = {"task_types": ["review", "writing"], "node_choices": rows}
        self.assertEqual(self.call(path, request, authorized=False)[0], 401)
        self.assertEqual(self.call(path, {**request, "task_types": ["review", "unknown"]})[0], 400)
        self.assertEqual(self.app.subagents.pipelines.research.snapshot()["policies"], {})
        status, _, raw = self.call(path, request)
        self.assertEqual(status, 200)
        rules = json.loads(raw)["research"]["policies"]
        self.assertEqual(set(rules), {"review", "writing"})
        for rule in rules.values():
            self.assertEqual(rule["node_choices"], rows)
        self.assertNotIn(b"api_key", raw)
        entry = {"name": "Shared", **request}
        self.assertEqual(self.call(path, {"route_plan": entry}, authorized=False)[0], 401)
        status, _, raw = self.call(path, {"route_plan": entry})
        self.assertEqual(status, 200)
        plan_id = json.loads(raw)["route_plan_id"]
        update = {"id": plan_id, "name": "Shared", "node_choices": rows[::-1]}
        status, _, raw = self.call(path, {"route_plan": update})
        self.assertEqual(status, 200)
        research = json.loads(raw)["research"]
        self.assertEqual(len(research["type_groups"]), 5)
        self.assertEqual(research["route_plans"][plan_id]["node_choices"], rows[::-1])
        for rule in research["policies"].values():
            self.assertEqual(rule["route_plan_id"], plan_id)
            self.assertEqual(rule["node_choices"], rows[::-1])
        self.assertNotIn(b"api_key", raw)

    def test_site_balance_route_is_authenticated_and_reads_just_the_stored_card(self):
        code, _, body = self.call('/api/sites/save', {'name': 'Local fixture', 'adapter': 'wududu',
                                  'base_url': 'https://example.test', 'credential': 'fixture-token'})
        self.assertEqual(code, 200, body)
        card_id = json.loads(body)['site']['id']
        with patch('agent_switch.site_balance.json_request', side_effect=[
            {'success': True, 'data': {'id': 11, 'quota': 350}},
            {'success': True, 'data': {'quota_per_unit': 100, 'quota_display_type': 'USD'}}]) as outbound:
            self.assertNotEqual(self.call('/api/sites/balance', {'id': card_id}, authorized=False)[0], 200)
            outbound.assert_not_called()
            code, _, body = self.call('/api/sites/balance', {'id': card_id, 'base_url': 'https://other.invalid'})
        self.assertEqual(code, 200, body)
        self.assertEqual((json.loads(body)['status'], json.loads(body)['amount']), ('ok', 3.5))
        self.assertEqual(outbound.call_args_list[0].args, ('https://example.test/api/user/self',))
        self.assertEqual(outbound.call_args_list[0].kwargs['headers'], {'Authorization': 'Bearer fixture-token'})

    def test_model_checks_only_list_providers_and_use_temporary_model_catalog(self):
        path = '/api/model-checks'
        for suffix in ('', '/progress', '/routes', '/start', '/batch', '/cancel', '/models'):
            self.assertEqual(self.call(path + suffix, {} if suffix in ('/start', '/batch', '/cancel', '/models') else None,
                                       authorized=False)[0], 401)
        with responses_upstream(answer='private-mock-answer') as (url, calls):
            status, _, body = self.call('/api/subagents/endpoints/save', dict(
                name='Public', base_url=url, api_key='mock-probe-key', model='gpt-5.5', protocol='openai'))
            self.assertEqual(status, 200, body)
            self.assertEqual(json.loads(self.call(path)[2])['targets'], [])
            status, _, body = self.call('/api/providers/save', dict(
                client='codex', name='Saved', base_url=url, api_key='test-key-0', model='gpt-5.5'))
            self.assertEqual(status, 200, body)
            status, _, body = self.call(path)
            self.assertEqual(status, 200, body)
            target, = json.loads(body)['targets']
            self.assertTrue(target['id'].startswith('provider:'))
            self.assertEqual(target['platform'], 'codex_cli')
            self.assertEqual(target['models'], ['gpt-5.5'])
            self.assertNotIn(b'test-key-0', body)
            self.assertFalse(calls)
            query = dict(target=target['id'], identity=target['identity'])
            self.assertEqual(self.call(path + '/models', dict(query, identity='stale'))[0], 400)
            self.assertEqual(json.loads(self.call(path + '/models', query)[2])['models'], ['extra', 'same-model'])
            refreshed, = json.loads(self.call(path + '/routes')[2])['targets']
            self.assertIn('extra', refreshed['models'])
            self.assertNotIn('extra', self.app.store.read()['providers'][0].get('extra_models', []))
            data = dict(query, model='extra', platform='api',
                        mode='both', effort='high', requests=9)
            status, _, body = self.call(path + '/start', data)
            self.assertEqual(status, 200, body)
            deadline = time.monotonic() + 8
            while json.loads(self.call(path + '/progress')[2])['active'] and time.monotonic() < deadline:
                time.sleep(.03)
            body = self.call(path)[2]
            self.assertNotIn(b'private-mock-answer', body)
            self.assertNotIn(b'test-key-0', body)
            report = json.loads(body)['history'][0]
            self.assertEqual(report['state'], 'completed', report)
            self.assertEqual(report['capability']['total'], 6)
            self.assertEqual(report['fingerprint']['status'], 'inconclusive')
            self.assertEqual(report['platform'], 'api')
            self.assertEqual(calls, [('/v1/responses', 'Bearer test-key-0', 'extra')] * 9)
            self.assertFalse(self.app.subagents.list_runs()['runs'])

    def test_model_check_batch_only_calls_selected_pairs_and_revalidates_each_provider(self):
        path = '/api/model-checks'

        def post(url, data):
            status, _, raw = self.call(url, data)
            self.assertEqual(status, 200, raw)
            return json.loads(raw)

        with responses_upstream(answer='private-a') as (a, first), responses_upstream(answer='private-b') as (b, second):
            for name, url in (('first', a), ('second', b)):
                post('/api/providers/save', dict(client='codex', name=name, base_url=url, api_key='key-' + name,
                                                 model='shared', extra_models=['next', 'unselected']))
            targets = {t['name']: t for t in json.loads(self.call(path)[2])['targets']}
            items = [dict(target=targets[name]['id'], identity=targets[name]['identity'],
                          platform='api', model=model, effort='high')
                     for name, model in [('first', 'shared'), ('first', 'next'), ('second', 'shared')]]
            data = dict(items=items, mode='availability', requests=3)
            self.assertEqual(self.call(path + '/batch', dict(data, requests=2))[0], 400)
            bad = [*items[:2], dict(items[2], identity='changed')]
            self.assertEqual(self.call(path + '/batch', dict(data, items=bad))[0], 400)
            self.assertFalse(first or second)
            client = self.app.model_checks.client
            ask = client.ask

            def change_after_first(*args, **kwargs):
                result = ask(*args, **kwargs)
                if args[:2] == (items[0]['target'], 'shared'):
                    def change(state):
                        row = next(p for p in state['providers'] if p['name'] == 'first')
                        row['base_url'] = a + '/changed'
                    self.store.update(change)
                return result

            with patch.object(client, 'ask', side_effect=change_after_first):
                started = post(path + '/batch', data)
                self.assertTrue(started['active']['batch'])
                deadline = time.monotonic() + 8
                while time.monotonic() < deadline:
                    progress = json.loads(self.call(path + '/progress')[2])
                    if not progress['active']:
                        break
                    time.sleep(.03)
            self.assertIsNone(progress['active'])
            snapshot = json.loads(self.call(path)[2])
            self.assertEqual(progress['batch'], snapshot['batch'])
            self.assertEqual(snapshot['batch']['id'], started['active']['id'])
            results = snapshot['batch']['items']
            self.assertEqual([r['state'] for r in results], ['completed', 'failed', 'completed'])
            self.assertEqual(results[1]['report']['failure']['stage'], 'local')
            self.assertIn('变更', results[1]['report']['message'])
            self.assertEqual(first, [('/v1/responses', 'Bearer key-first', 'shared')])
            self.assertEqual(second, [('/v1/responses', 'Bearer key-second', 'shared')])
            self.assertFalse(self.app.subagents.list_runs()['runs'])
            self.assertNotIn('private-', str(snapshot))
            self.assertNotIn('key-first', str(snapshot))

    def test_aggregation_model_picker_dispatch_and_restore(self):
        self.app.codex.proxy_origin = self.app.origin
        def post(path, data):
            code, _, body = self.call(path, data)
            self.assertEqual(code, 200, body)
            return json.loads(body)

        with responses_upstream() as (first, first_calls), responses_upstream() as (second, second_calls):
            members = []
            for index, url in enumerate((first, second)):
                row = post('/api/providers/save', {'client': 'codex', 'name': f'Upstream {index}', 'model': 'same-model',
                           'extra_models': ['extra'], 'base_url': url, 'api_key': f'test-key-{index}'})['provider']
                members.append(row['id'])
            self.assertEqual(post('/api/providers/models', {'client': 'codex', 'id': members[0]})['models'], ['extra', 'same-model'])
            self.assertEqual(self.call('/api/providers/models', {'client': 'codex', 'id': members[1]})[0], 400)
            plan = post('/api/codex/plan', {'kind': 'aggregation', 'selection': {'members': members, 'default_id': members[0]}})
            self.assertFalse(self.app.codex.config.exists())
            activation = post('/api/codex/activate', {'plan_id': plan['plan_id']})
            config = tomllib.loads(self.app.codex.config.read_text())
            catalog = json.loads(Path(config['model_catalog_json']).read_bytes())['models']
            route = config['model_providers']['custom']
            self.assertNotIn('test-key', str(config))
            self.assertEqual(self.app.codex.status()['connection'], 'aggregation')
            headers = {'Authorization': 'Bearer ' + route['experimental_bearer_token']}
            path = route['base_url'].removeprefix(self.app.origin)
            self.assertEqual(self.call(path + '/models', authorized=False)[0], 401)
            code, _, body = self.call(path + '/models', headers=headers, authorized=False)
            self.assertEqual(code, 200)
            self.assertEqual([m['id'] for m in json.loads(body)['data']], [m['slug'] for m in catalog])
            self.assertEqual(len(catalog), 4)
            def infer(model):
                return self.call(path + '/responses', {'model': model, 'input': 'fixture'}, headers=headers, authorized=False)[0]
            for model in (catalog[0]['slug'], catalog[2]['slug'], catalog[3]['slug'], 'plain-model'):
                self.assertEqual(infer(model), 200)
            self.assertEqual(infer('as-provider-unknown/model'), 404)
            self.assertEqual(first_calls, [('/v1/responses', 'Bearer test-key-0', m) for m in ('same-model', 'plain-model')])
            self.assertEqual(second_calls, [('/v1/responses', 'Bearer test-key-1', m) for m in ('same-model', 'extra')])
            events = self.app.telemetry.list_events(10)
            self.assertTrue(any(e['provider_id'] == members[1] and e['forwarded_model'] == 'extra'
                                and e['request_model'] == catalog[3]['slug'] for e in events))
            single = post('/api/codex/switch', {'kind': 'provider', 'id': members[1]})
            single_cfg = tomllib.loads(self.app.codex.config.read_text())
            self.assertNotIn('model_catalog_json', single_cfg)
            self.assertEqual(single_cfg['model'], 'same-model')
            self.assertEqual(single_cfg['model_providers']['custom']['base_url'], second + '/v1')
            self.assertEqual(infer(catalog[2]['slug']), 404)
            post('/api/settings/save', {'codex_proxy_enabled': True})
            post('/api/codex/switch', {'kind': 'provider', 'id': members[1]})
            proxied_cfg = tomllib.loads(self.app.codex.config.read_text())
            proxied_models = json.loads(Path(proxied_cfg['model_catalog_json']).read_bytes())['models']
            self.assertEqual([m['slug'] for m in proxied_models], ['same-model', 'extra'])
            post('/api/settings/save', {'codex_proxy_enabled': False})
            self.app.codex.restore_backup(self.store.load_backup(single['backup_id']))
            self.assertEqual(infer(catalog[2]['slug']), 200)
            post('/api/providers/save', {'client': 'codex', 'id': members[1], 'name': 'Moved', 'base_url': first, 'api_key': 'new-test-key'})
            self.assertEqual(infer(catalog[2]['slug']), 409)
            self.assertEqual(len(first_calls), 2)
            self.app.codex.restore_backup(self.store.load_backup(activation['backup_id']))
            self.assertFalse(self.app.codex.config.exists())

    def test_aggregation_rejects_changed_model_list_before_activation(self):
        provider = self.app.save_provider({'client': 'codex', 'name': 'Test', 'model': 'a', 'api_key': 'test', 'base_url': 'http://127.0.0.1:1313'})['provider']
        selection = {'members': [provider['id']], 'default_id': provider['id']}
        plan = self.app.codex.plan('aggregation', None, selection)
        self.app.save_provider({**provider, 'extra_models': ['b']})
        with self.assertRaisesRegex(ValueError, '重新预览'):
            self.app.codex.activate(plan['plan_id'])
        self.assertFalse(self.app.codex.config.exists())

    def test_gemini_model_discovery_keeps_same_origin_and_deduplicates_pages(self):
        data = {"client": "antigravity", "name": "Gemini", "protocol": "gemini", "base_url": "http://127.0.0.1:1313",
                "model": "gemini-a", "extra_models": ["gemini-b"], "api_key": "test-key"}
        provider = self.app.save_provider(data)['provider']
        pages = [{"models": [{"name": "models/gemini-a"}], "nextPageToken": "token/+?"},
                 {"models": [{"name": "models/gemini-a"}, {"name": "models/gemini-b"}, {"name": "bad/path"}]}]
        with patch("agent_switch.server.json_request", side_effect=pages) as fetch:
            code, _, raw = self.call('/api/providers/models', {'client': 'antigravity', 'id': provider['id']})
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(raw)['models'], ['gemini-a', 'gemini-b'])
        endpoint = data['base_url'] + '/v1beta/models'
        self.assertEqual([call.args[0] for call in fetch.call_args_list], [endpoint, endpoint + '?pageToken=token%2F%2B%3F'])
        self.assertTrue(all(call.kwargs['headers'] == {'x-goog-api-key': 'test-key'} for call in fetch.call_args_list))
        with self.assertRaisesRegex(ValueError, 'Gemini'):
            self.app.save_provider({**provider, "extra_models": ["wrong/path"]})

    def test_aggregation_capabilities_are_scoped_to_known_models(self):
        site = {'client': 'codex', 'name': 'Legacy', 'model': 'base', 'extra_models': ['other'], 'effort': 'low',
                'api_key': 'test', 'base_url': 'http://127.0.0.1:1313'}
        first = self.app.save_provider(site)['provider']
        self.store.update(lambda state: state['providers'][0].pop('aggregation_capabilities'))
        second = self.app.save_provider({**site, 'name': 'Multimodal', 'effort': 'high',
            'aggregation_capabilities': {'image_input': True, 'reasoning_levels': ['high', 'medium']}})['provider']
        with self.assertRaises(ValueError):
            self.app.save_provider({**second, 'aggregation_capabilities': {'reasoning_levels': ['typo']}})
        with self.assertRaises(ValueError):
            self.app.save_provider({**second, 'aggregation_capabilities': {'image_input': 'false'}})
        selection = {'members': [first['id'], second['id']], 'default_id': first['id']}
        plan = self.app.codex.plan('aggregation', None, selection)
        self.app.codex.activate(plan['plan_id'])
        config = tomllib.loads(self.app.codex.config.read_text(encoding='utf-8'))
        self.assertNotIn('model_reasoning_effort', config)
        models = json.loads(Path(config['model_catalog_json']).read_bytes())['models']
        declared = [(m['input_modalities'], [r['effort'] for r in m['supported_reasoning_levels']],
                     m.get('default_reasoning_level')) for m in models]
        self.assertEqual(declared, [(['text'], ['low'], 'low'), (['text'], [], None),
                                    (['text', 'image'], ['medium', 'high'], 'high'),
                                    (['text', 'image'], ['medium', 'high'], 'high')])
        self.assertEqual([m['supports_reasoning_summaries'] for m in models], [True, False, True, True])
        self.assertTrue(all(m['default_reasoning_summary'] == 'none' for m in models))

    def test_same_endpoint_providers_have_independent_credentials_models_and_lifecycle(self):
        shared = {'name': 'Same service', 'base_url': 'http://127.0.0.1:1414', 'model': 'same-model'}
        peers = {}
        for client in ('codex', 'antigravity'):
            peers[client] = self.app.save_provider({**shared, 'client': client, 'api_key': 'test-' + client})['provider']
        codex, ag = peers['codex'], peers['antigravity']
        self.assertNotEqual(codex['id'], ag['id'])
        credentials = {client: self.store.get_secret('provider:' + p['id']) for client, p in peers.items()}
        self.assertNotEqual(credentials['codex']['proxy_key'], credentials['antigravity']['proxy_key'])
        with patch('agent_switch.server.json_request') as discovery:
            for client, p in peers.items():
                wrong = 'antigravity' if client == 'codex' else 'codex'
                for endpoint in ('save', 'delete', 'models'):
                    with self.subTest(endpoint=endpoint, client=client):
                        self.assertEqual(self.call('/api/providers/' + endpoint, {**p, 'client': wrong})[0], 400)
            discovery.assert_not_called()
        self.assertEqual(self.call('/api/antigravity/last-request', {'id': codex['id']})[0], 400)
        self.assertEqual(self.call('/api/codex/plan', {'kind': 'provider', 'id': ag['id']})[0], 400)
        self.assertEqual(self.call('/api/providers/save', {**shared, 'api_key': 'test'})[0], 400)
        self.assertEqual(self.call('/api/providers/save', {**codex, 'protocol': 'gemini'})[0], 400)
        self.app.save_provider({**codex, 'model': 'new-model', 'api_key': 'rotated-test'})
        self.assertEqual(next(p for p in self.store.read()['providers'] if p['client'] == 'antigravity'), ag)
        self.assertEqual(self.app.delete_provider(codex['id'], 'codex')['deleted'], True)
        self.assertIsNone(self.store.get_secret('provider:' + codex['id']))
        self.assertEqual(self.store.get_secret('provider:' + ag['id']), credentials['antigravity'])
        self.assertEqual(self.store.read()['providers'], [ag])

    def test_legacy_chat_route_survives_cosmetic_edits_and_expires_on_key_rotation(self):
        p = self.app.save_provider({'client': 'antigravity', 'name': 'Legacy', 'base_url': 'http://127.0.0.1:1414',
                                    'model': 'demo', 'api_key': 'old-test'})['provider']
        self.store.update(lambda s: s['providers'][0].update(legacy_proxy_id='old-route', legacy_proxy_retired=True))
        sid = 'provider:' + p['id']
        current = self.store.get_secret(sid)
        self.store.put_secret(sid, {**current, 'legacy_proxy_key': 'old-proxy-test'})
        same = self.app.save_provider({**p, 'name': 'Renamed'})['provider']
        self.assertEqual(same['legacy_proxy_id'], 'old-route')
        self.assertTrue(same['legacy_proxy_retired'])
        self.assertEqual(self.store.get_secret(sid)['legacy_proxy_key'], 'old-proxy-test')
        rotated = self.app.save_provider({**same, 'api_key': 'new-test'})['provider']
        self.assertNotIn('legacy_proxy_id', rotated)
        self.assertNotIn('legacy_proxy_retired', rotated)
        self.assertNotIn('legacy_proxy_key', self.store.get_secret(sid))
        self.assertEqual(self.store.get_secret(sid)['proxy_key'], current['proxy_key'])

    def test_delete_codex_provider_removes_key_and_preserves_usage(self):
        def create(name):
            return self.app.save_provider({'client': 'codex', 'name': name, 'base_url': 'http://127.0.0.1:1414',
                                           'model': 'demo', 'api_key': 'test-' + name})['provider']['id']
        first, second = create('first'), create('second')
        self.store.update(lambda s: s['settings'].update(codex_aggregation={'members': [first, second], 'default_id': first}))
        self.app.telemetry.record({'provider_id': first, 'provider_name': 'first', 'model': 'demo',
                                   'request_id': 'history-test', 'source': 'proxy', 'status': 'success'})
        self.assertEqual(self.call('/api/providers/delete', {'client': 'codex', 'id': first}, authorized=False)[0], 401)
        self.assertEqual(self.call('/api/providers/delete', {'client': 'codex', 'id': first})[0], 200)
        state = self.store.read()
        self.assertEqual([p['id'] for p in state['providers']], [second])
        self.assertEqual(state['settings']['codex_aggregation'], {'members': [second], 'default_id': second})
        self.assertNotIn('pending_provider_deletions', state)
        self.assertIsNone(self.store.get_secret('provider:' + first))
        self.assertTrue(self.store.get_secret('provider:' + second))
        self.assertEqual(self.app.telemetry.list_events(1)[0]['provider_name'], 'first')
        self.assertEqual(self.call('/api/providers/save', {'client': 'codex', 'id': first, 'name': 'stale'})[0], 400)

    def test_delete_protects_both_clients_and_active_aggregate(self):
        pid = self.app.save_provider({'client': 'codex', 'name': 'saved', 'model': 'demo', 'api_key': 'saved-test',
                                     'base_url': 'http://127.0.0.1:1414'})['provider']['id']
        with patch.object(self.app.codex, 'status', return_value={'active': {'kind': 'provider', 'id': pid}}):
            self.assertEqual(self.call('/api/providers/delete', {'client': 'codex', 'id': pid})[0], 400)
        ag = self.app.save_provider({'client': 'antigravity', 'name': 'saved', 'model': 'demo',
                                     'api_key': 'saved-test', 'base_url': 'http://127.0.0.1:1414'})['provider']['id']
        with patch.object(self.app.antigravity, 'status', return_value={'desktop': {'gateway': {'mode': 'provider', 'provider_id': ag}}}):
            self.assertEqual(self.call('/api/providers/delete', {'client': 'antigravity', 'id': ag})[0], 400)
        plan = self.app.codex.plan('aggregation', None, {'members': [pid], 'default_id': pid})
        self.app.codex.activate(plan['plan_id'])
        self.assertEqual(self.call('/api/providers/delete', {'client': 'codex', 'id': pid})[0], 400)
        self.assertTrue(self.store.get_secret('provider:' + pid))
        one = self.app.codex.plan('provider', pid)
        backup = self.app.codex.activate(one['plan_id'])['backup_id']
        original = self.store.load_backup(backup)
        with patch.object(self.app.codex, 'status', return_value={'connection': 'official'}):
            self.app.delete_provider(pid, 'codex')
        with self.assertRaisesRegex(ValueError, '已删除'):
            self.app.codex.restore_backup(original)

    def test_interrupted_key_cleanup_is_retried(self):
        pid = self.app.save_provider({'client': 'codex', 'name': 'pending', 'model': 'demo', 'api_key': 'delete-me',
                                     'base_url': 'http://127.0.0.1:1414'})['provider']['id']
        key = self.store._secret_path('provider:' + pid)
        unlink = Path.unlink
        def deny_key(path, *args, **kwargs):
            if path == key:
                raise PermissionError()
            return unlink(path, *args, **kwargs)
        with patch.object(Path, 'unlink', deny_key):
            self.assertEqual(self.call('/api/providers/delete', {'client': 'codex', 'id': pid})[0], 200)
        self.assertEqual(self.store.read()['pending_provider_deletions'], [pid])
        self.assertFalse(self.store.read()['providers'])
        self.assertEqual(self.store.finish_provider_deletions(), [])
        self.assertFalse(key.exists())

    def test_delete_site_removes_credentials_revokes_pairs_and_preserves_history(self):
        first = self.app.checkin.save_site({'name': 'Stale site', 'adapter': 'newapi', 'auth_mode': 'bearer',
                                            'base_url': 'https://stale.example', 'credential': 'stale-token'})['site']
        second = self.app.checkin.save_site({'name': 'Active site', 'adapter': 'agentrouter', 'auth_mode': 'oauth',
                                             'login_provider': 'github', 'base_url': 'https://agentrouter.org'})['site']
        third = self.app.checkin.save_site({'name': 'Kept site', 'adapter': 'agentrouter', 'auth_mode': 'oauth',
                                            'login_provider': 'linuxdo', 'base_url': 'https://agentrouter.org'})['site']
        self.app.browser_sessions.origin = self.app.origin
        pair_second = self.app.browser_sessions.start(second['id'])
        pair_third = self.app.browser_sessions.start(third['id'])
        self.store.update(lambda s: s['checkins'].append({
            'id': 'hist-1', 'site_id': first['id'], 'site_name': first['name'],
            'day': '2026-12-01', 'timestamp': '2026-12-01T00:00:00+00:00', 'status': 'error', 'message': '404'
        }))
        self.assertEqual(self.call('/api/sites/delete', {'id': first['id']}, authorized=False)[0], 401)
        with self.app.checkin.lock:
            self.assertEqual(self.call('/api/sites/delete', {'id': first['id']})[0], 400)
        self.app.checkin.agentrouter.logins['active-login'] = {'site': second, 'completed': False}
        try:
            self.assertEqual(self.call('/api/sites/delete', {'id': second['id']})[0], 400)
        finally:
            self.app.checkin.agentrouter.logins.pop('active-login', None)
        self.assertIsNotNone(self.store.get_secret('site:' + first['id']))

        code, _, body = self.call('/api/sites/delete', {'id': first['id']})
        self.assertEqual(code, 200, body)
        self.assertTrue(json.loads(body)['deleted'])
        self.assertIsNone(self.store.get_secret('site:' + first['id']))
        self.assertNotIn('pending_site_deletions', self.store.read())
        self.assertEqual(len(self.store.read()['checkins']), 1)
        self.assertEqual(self.call('/api/sites/save', {'id': first['id'], 'name': 'Resurrected'})[0], 400)
        self.assertEqual(self.call('/api/sites/delete', {'id': first['id']})[0], 400)

        code, _, _ = self.call('/api/sites/delete', {'id': second['id']})
        self.assertEqual(code, 200)
        self.assertEqual([p['id'] for p in self.app.browser_sessions.pending_logins()], [pair_third['id']])
        self.assertNotIn(pair_second['id'], self.app.browser_sessions.pairs)
        self.assertEqual([s['id'] for s in self.store.read()['sites']], [third['id']])

    def test_interrupted_site_secret_cleanup_is_retried(self):
        site = self.app.checkin.save_site({'name': 'Pending site', 'adapter': 'newapi', 'auth_mode': 'bearer',
                                           'base_url': 'https://pending.example', 'credential': 'delete-me'})['site']
        sid = site['id']
        secret_file = self.store._secret_path('site:' + sid)
        unlink = Path.unlink
        def deny_secret(path, *args, **kwargs):
            if path == secret_file:
                raise PermissionError()
            return unlink(path, *args, **kwargs)
        with patch.object(Path, 'unlink', deny_secret):
            code, _, body = self.call('/api/sites/delete', {'id': sid})
            self.assertEqual(code, 200)
            self.assertIn('占用', json.loads(body)['message'])
        self.assertEqual(self.store.read()['pending_site_deletions'], [sid])
        self.assertFalse(self.store.read()['sites'])
        self.assertEqual(self.store.finish_site_deletions(), [])
        self.assertNotIn('pending_site_deletions', self.store.read())
        self.assertFalse(secret_file.exists())

    def test_management_requires_secret_and_same_host_origin(self):
        self.assertEqual(self.call("/api/state", authorized=False)[0], 401)
        for _ in range(10):
            self.assertEqual(self.call("/api/settings/save", data={"unused": "body"}, authorized=False)[0], 401)
        self.assertEqual(self.call("/api/state", headers={"Origin": "https://evil.example"})[0], 403)
        self.assertEqual(self.call("/api/state", headers={"Host": "evil.example"})[0], 403)
        status, _, body = self.call("/api/state", headers={"Origin": self.app.origin})
        self.assertEqual(status, 200)
        self.assertIn("providers", json.loads(body))

    def test_codex_connection_choice_and_switch_via_dashboard(self):
        provider = self.app.save_provider({"client": "codex", "name": "Fixture", "protocol": "openai",
                                           "base_url": "https://fixture.example/v1",
                                           "model": "fixture-model", "api_key": "fixture-key"})["provider"]
        code, _, _ = self.call("/api/settings/save", {"codex_proxy_enabled": "false"})
        self.assertEqual(code, 400)
        for relay in (False, True):
            with self.subTest(relay=relay):
                code, _, body = self.call("/api/settings/save", {"codex_proxy_enabled": relay})
                self.assertEqual(code, 200)
                self.assertIs(json.loads(body)["settings"]["codex_proxy_enabled"], relay)
                code, _, body = self.call("/api/codex/switch", {"kind": "provider", "id": provider["id"]})
                self.assertEqual(code, 200, body)
                self.assertNotIn(b"fixture-key", body)
                self.assertEqual(self.store.read()["active"]["codex"]["id"], provider["id"])
                text = self.app.codex.config.read_text(encoding="utf-8")
                self.assertIn("127.0.0.1" if relay else "fixture.example", text)

    def isolated_antigravity(self):
        from agent_switch.antigravity import AntigravityManager
        executable = self.root / "local/Programs/antigravity/Antigravity.exe"
        executable.parent.mkdir(parents=True, exist_ok=True)
        executable.write_bytes(b"test fixture, not a real application")
        self.app.antigravity = AntigravityManager(self.store, self.app.origin,
            credential_store=SimpleNamespace(supported=False), process_checker=lambda: [],
            launcher=lambda *args, **kwargs: SimpleNamespace(pid=4321),
            environment={"PATH": "", "LOCALAPPDATA": str(self.root / "local"), "PROGRAMDATA": str(self.root / "admin")},
            home=self.root, version_reader=lambda _: "2.35.2")
        return self.app.antigravity

    def test_antigravity_diagnosis_reads_only_the_selected_model_and_provider(self):
        provider = self.app.save_provider({"client": "antigravity", "name": "Fixture", "protocol": "gemini",
            "base_url": "https://fixture.example", "model": "gemini-4-neon", "api_key": "fixture-key"})["provider"]
        path = "/api/antigravity/last-request"
        payload = {"id": provider["id"]}
        self.assertEqual(self.call(path, payload, authorized=False)[0], 401)
        self.assertEqual(json.loads(self.call(path, payload)[2]), {"event": None})
        event = {"source": "proxy", "provider_id": provider["id"], "forwarded_model": provider["model"],
                 "http_status": 200, "status": "incomplete", "error_code": "upstream_empty_gemini_output"}
        self.app.telemetry.record(event)
        self.app.telemetry.record({**event, "forwarded_model": "other", "error_code": "other_model_error"})
        code, _, raw = self.call(path, payload)
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(raw)["event"]["error_code"], "upstream_empty_gemini_output")
        self.assertNotIn(b"fixture-key", raw)

    def test_antigravity_desktop_configuration_and_launch_via_dashboard(self):
        manager = self.isolated_antigravity()
        code, _, body = self.call("/api/providers/save", {"client": "antigravity", "name": "AnyRouter fixture", "protocol": "openai",
                              "base_url": "https://anyrouter.top", "model": "gemini-4-carbon", "api_key": "fixture-api-key"})
        self.assertEqual(code, 200, body)
        provider = json.loads(body)["provider"]
        code, _, _ = self.call("/api/antigravity/configure", {"mode": "provider", "provider_id": provider["id"]}, authorized=False)
        self.assertEqual(code, 401)
        path = self.root / ".gemini/config/config.json"
        self.assertFalse(path.exists())
        code, _, body = self.call("/api/antigravity/configure", {"mode": "provider", "provider_id": provider["id"]})
        self.assertEqual(code, 200, body)
        result = json.loads(body)
        self.assertTrue(result["restart_required"])
        config = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(config["gateway"]["url"], self.app.origin + "/proxy/" + provider["id"])
        self.assertNotIn("fixture-api-key", path.read_text(encoding="utf-8"))
        self.assertNotIn(config["gateway"]["apiKey"].encode(), body)
        code, _, body = self.call("/api/state")
        self.assertEqual(code, 200)
        self.assertNotIn(b"fixture-api-key", body)
        self.assertNotIn(config["gateway"]["apiKey"].encode(), body)
        self.assertEqual(json.loads(body)["antigravity"]["desktop"]["gateway"]["provider_id"], provider["id"])
        code, _, body = self.call("/api/antigravity/launch", {"mode": "provider", "surface": "desktop", "provider_id": provider["id"]})
        self.assertEqual(code, 200, body)
        self.assertEqual(json.loads(body)["pid"], 4321)
        code, _, body = self.call("/api/backups/restore", {"id": result["backup_id"]})
        self.assertEqual(code, 200, body)
        self.assertFalse(path.exists())

    def test_antigravity_connection_setting_and_official_restore_via_dashboard(self):
        self.isolated_antigravity()
        provider = self.app.save_provider({"client": "antigravity", "name": "Fixture", "protocol": "openai", "base_url": "https://fixture.example/v1",
                                          "model": "gemini-4-carbon", "api_key": "fixture-api-key"})["provider"]
        code, _, _ = self.call("/api/settings/save", {"antigravity_proxy_enabled": "false"})
        self.assertEqual(code, 400)
        code, _, body = self.call("/api/settings/save", {"antigravity_proxy_enabled": False})
        self.assertEqual(code, 200, body)
        self.assertIs(json.loads(body)["settings"]["antigravity_proxy_enabled"], False)
        code, _, body = self.call("/api/antigravity/configure", {"mode": "provider", "provider_id": provider["id"]})
        self.assertEqual(code, 200, body)
        self.assertNotIn(b"fixture-api-key", body)
        path = self.root / ".gemini/config/config.json"
        config = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(config["gateway"]["url"], "https://fixture.example")
        self.assertEqual(config["gateway"]["apiKey"], "fixture-api-key")
        code, _, body = self.call("/api/antigravity/configure", {"mode": "official"})
        self.assertEqual(code, 200, body)
        self.assertNotIn("gateway", json.loads(path.read_text(encoding="utf-8")))
        self.assertEqual(self.store.read()["active"]["antigravity"]["mode"], "official")

    def test_antigravity_missing_or_invalid_mode_is_a_client_error(self):
        self.isolated_antigravity()
        for data in ({}, {"mode": []}, {"mode": "unexpected"}):
            code, _, _ = self.call("/api/antigravity/configure", data)
            self.assertEqual(code, 400)
        self.assertFalse((self.root / ".gemini/config/config.json").exists())

    def test_agentrouter_login_routes_and_public_pending_state(self):
        status, _, body = self.call('/api/sites/save', {'name': 'AgentRouter GitHub fixture',
                                                      'adapter': 'agentrouter', 'auth_mode': 'oauth',
                                                      'login_provider': 'github', 'base_url': 'https://agentrouter.org'})
        self.assertEqual(status, 200)
        site = json.loads(body)['site']
        self.assertFalse(site['has_credential'])
        pending = {'id': 'login-fixture', 'site_id': site['id'], 'name': site['name'],
                   'login_provider': 'github', 'ready': False, 'status': 'running', 'message': 'fixture waiting'}
        with patch.object(self.app.checkin.agentrouter, 'start_login', return_value=pending) as start, \
                patch.object(self.app.checkin.agentrouter, 'pending_logins', return_value=[pending]), \
                patch.object(self.app.checkin.agentrouter, 'finish_login', return_value={'pending': True, 'message': 'fixture waiting'}) as finish, \
                patch.object(self.app.checkin.agentrouter, 'cancel_login', return_value={'cancelled': True}) as cancel:
            status, _, body = self.call('/api/sites/login', {'id': site['id']})
            self.assertEqual((status, json.loads(body)), (200, pending))
            start.assert_called_once_with(site['id'])
            public = json.loads(self.call('/api/state')[2])
            self.assertEqual(public['pending_site_logins'], [pending])
            self.assertNotIn('storage_state', json.dumps(public))
            self.assertEqual(self.call('/api/sites/login-finish', {'id': pending['id']})[0], 200)
            finish.assert_called_once_with(pending['id'])
            self.assertEqual(self.call('/api/sites/login-cancel', {'id': pending['id']})[0], 200)
            cancel.assert_called_once_with(pending['id'])

    def test_browser_connection_opens_chrome_without_public_pair_token(self):
        site = self.app.checkin.save_site({'name': 'Browser fixture', 'adapter': 'agentrouter',
                                          'auth_mode': 'oauth', 'login_provider': 'github',
                                          'base_url': 'https://agentrouter.org'})['site']
        with patch.object(self.app, '_open_browser_connect') as opened:
            code, _, body = self.call('/api/sites/browser-login', {'id': site['id']})
        self.assertEqual(code, 200, body)
        pending = json.loads(body)
        self.assertEqual(pending['source'], 'chrome')
        self.assertNotIn('url', pending)
        self.assertNotIn('token', pending)
        self.assertTrue(opened.call_args.args[0].startswith(self.app.origin + '/browser-connect?'))
        pair_token = opened.call_args.args[0].split('#')[1]
        public = self.call('/api/state')[2].decode()
        self.assertNotIn(pair_token, public)
        self.assertNotIn('storage_state', public)
        code, _, _ = self.call('/api/sites/browser-login-cancel', {'id': pending['id']})
        self.assertEqual(code, 200)
        self.assertEqual(self.app.browser_sessions.pending_logins(), [])

    def test_chrome_profile_login_binds_without_creating_a_session_or_checkin(self):
        site = self.app.checkin.save_site({'name': 'Browser fixture', 'adapter': 'agentrouter',
                                          'auth_mode': 'oauth', 'login_provider': 'linuxdo'})['site']
        manager = self.app.checkin.agentrouter
        with patch.object(self.app, '_open_browser_connect') as opened, patch.object(manager, '_launch') as launch:
            self.assertEqual(self.call('/api/sites/chrome-login', {'id': site['id']}, authorized=False)[0], 401)
            opened.assert_not_called()
            status, _, body = self.call('/api/sites/chrome-login', {'id': site['id']})
            self.assertEqual(status, 200, body)
            pending = json.loads(body)
            url, token = opened.call_args.args[0].split('#')
            self.assertIn('&mode=profile', url)
            self.assertEqual(pending['mode'], 'profile')
            self.assertNotIn(token, str(pending))
            data = {'id': pending['id'], 'token': token, 'browser_identity': {'user_id': '19', 'username': 'fixture'}}
            for origin in (self.app.origin, 'chrome-extension://aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'):
                self.assertEqual(self.call('/api/sites/browser-import', data, headers={'Origin': origin}, authorized=False)[0], 403)
            code, _, body = self.call('/api/sites/browser-import', data, headers={'Origin': EXTENSION_ORIGIN}, authorized=False)
            self.assertEqual((code, json.loads(body)), (200, {'success': True}))
            self.assertEqual(self.store.read()['checkins'], [])
            self.assertIsNone(self.store.get_secret('site:' + site['id']))
            updated = self.app.checkin.save_site({'id': site['id'], 'name': 'Renamed'})['site']
            self.assertEqual((updated['user_id'], updated['login_username']), ('19', 'fixture'))
            self.assertTrue(updated['chrome_profile_verified_at'])
            self.assertFalse(updated['has_credential'])
            manual = manager.checkin(updated, None, [], day='fixture', interactive=False)
            self.assertEqual(manual['status'], 'manual_required')
            self.assertEqual(manual['agentrouter_user_id'], updated['user_id'])
            self.assertIn('Chrome', manual['message'])
            changed = self.app.checkin.save_site({'id': site['id'], 'name': 'GitHub fixture',
                                                  'login_provider': 'github'})['site']
            self.assertNotIn('chrome_profile_verified_at', changed)
            self.assertEqual(changed['user_id'], '')
            launch.assert_not_called()

    def test_browser_import_uses_only_the_extension_and_one_time_pair(self):
        site = self.app.checkin.save_site({'name': 'Browser fixture', 'adapter': 'agentrouter',
                                          'auth_mode': 'oauth', 'login_provider': 'linuxdo',
                                          'base_url': 'https://agentrouter.org'})['site']
        self.app.browser_sessions.origin = self.app.origin
        pair = self.app.browser_sessions.start(site['id'])
        payload = {'id': pair['id'], 'token': pair['url'].split('#')[1],
                   'storage_state': {'cookies': [{'name': '_t', 'value': 'synthetic-only',
                     'domain': '.linux.do', 'path': '/', 'expires': -1, 'httpOnly': True,
                     'secure': True, 'sameSite': 'Lax'}], 'origins': []}}
        nonce = '1' * 64
        context = f"linuxdo:{pair['id']}:{nonce}"
        key = payload['token'].encode('ascii')
        verification = {'provider': 'linuxdo', 'state': pair['id'], 'nonce': nonce,
                        'code': hmac.digest(key, f'browser-verify:client:{context}'.encode('ascii'), 'sha256').hex()}
        verify_path = '/api/sites/browser-verify'
        for origin in (None, self.app.origin, 'https://unrelated.example',
                       'chrome-extension://aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'):
            headers = {'Origin': origin} if origin else {}
            self.assertEqual(self.call('/api/sites/browser-import', payload, headers=headers,
                                       authorized=False)[0], 403)
            self.assertEqual(self.call(verify_path, verification, headers=headers, authorized=False)[0], 403)
        extension_headers = {'Origin': EXTENSION_ORIGIN}
        self.assertEqual(self.call(verify_path, verification, authorized=False,
                                   headers={**extension_headers, 'Host': 'unrelated.example'})[0], 403)
        with patch.object(self.app.checkin.agentrouter, 'start_login', return_value={'id': 'f' * 32}) as login:
            status, headers, body = self.call(verify_path, verification, headers=extension_headers, authorized=False)
            self.assertEqual(status, 200, body)
            self.assertEqual(headers['Access-Control-Allow-Origin'], EXTENSION_ORIGIN)
            self.assertEqual(headers['Vary'], 'Origin')
            self.assertEqual(json.loads(body), {
                'proof': hmac.digest(key, f'browser-verify:server:{context}'.encode('ascii'), 'sha256').hex(),
            })
            login.assert_not_called()
            code, headers, body = self.call('/api/sites/browser-import', payload,
                                           headers={'Origin': EXTENSION_ORIGIN}, authorized=False)
        self.assertEqual(code, 200, body)
        self.assertEqual(headers['Access-Control-Allow-Origin'], EXTENSION_ORIGIN)
        self.assertTrue(json.loads(body)['success'])
        self.assertEqual(json.loads(body)['login_id'], 'f' * 32)
        self.assertNotIn(b'synthetic-only', body)
        self.assertNotIn(payload['token'].encode(), body)
        login.assert_called_once_with(site['id'], storage_state=payload['storage_state'], background=False)
        self.assertEqual(self.call('/api/sites/browser-import', payload,
                                   headers={'Origin': EXTENSION_ORIGIN}, authorized=False)[0], 400)
        self.assertEqual(self.call(verify_path, verification, headers=extension_headers, authorized=False)[0], 400)
        self.assertEqual(self.call('/api/state', headers={'Origin': EXTENSION_ORIGIN}, authorized=False)[0], 403)
        self.assertEqual(self.call('/api/sites/login', {'id': site['id']},
                                   headers={'Origin': EXTENSION_ORIGIN})[0], 403)

    def test_direct_login_success_revokes_only_that_cards_old_browser_pair(self):
        sites = [self.app.checkin.save_site({'name': provider + ' browser fixture', 'adapter': 'agentrouter',
                                            'auth_mode': 'oauth', 'login_provider': provider,
                                            'base_url': 'https://agentrouter.org'})['site']
                 for provider in ('github', 'linuxdo')]
        self.app.browser_sessions.origin = self.app.origin
        pairs = [self.app.browser_sessions.start(site['id']) for site in sites]
        pending = {'id': '0123456789abcdef0123456789abcdef', 'site_id': sites[0]['id'],
                   'name': sites[0]['name'], 'login_provider': 'github', 'ready': False,
                   'status': 'running', 'message': 'fixture waiting'}
        with patch.object(self.app.checkin.agentrouter, 'start_login', return_value=pending) as start:
            code, _, body = self.call('/api/sites/login', {'id': sites[0]['id']})
        self.assertEqual((code, json.loads(body)), (200, pending))
        start.assert_called_once_with(sites[0]['id'])
        self.assertEqual([pair['id'] for pair in self.app.browser_sessions.pending_logins()], [pairs[1]['id']])
        old_payload = {'id': pairs[0]['id'], 'token': pairs[0]['url'].split('#')[1],
                       'storage_state': {'cookies': [{'name': 'user_session', 'value': 'synthetic-only',
                         'domain': '.github.com', 'path': '/', 'expires': -1, 'httpOnly': True,
                         'secure': True, 'sameSite': 'Lax'}], 'origins': []}}
        with patch.object(self.app.checkin.agentrouter, 'start_login') as start:
            self.assertEqual(self.call('/api/sites/browser-import', old_payload,
                                       headers={'Origin': EXTENSION_ORIGIN}, authorized=False)[0], 400)
        start.assert_not_called()
        self.assertEqual([pair['id'] for pair in self.app.browser_sessions.pending_logins()], [pairs[1]['id']])

    def test_direct_login_failure_keeps_pending_browser_pair_available(self):
        site = self.app.checkin.save_site({'name': 'Browser fixture', 'adapter': 'agentrouter',
                                          'auth_mode': 'oauth', 'login_provider': 'github',
                                          'base_url': 'https://agentrouter.org'})['site']
        pair = self.app.browser_sessions.start(site['id'])
        with patch.object(self.app.checkin.agentrouter, 'start_login', side_effect=ValueError('fixture-only')):
            self.assertEqual(self.call('/api/sites/login', {'id': site['id']})[0], 400)
        self.assertEqual([pending['id'] for pending in self.app.browser_sessions.pending_logins()], [pair['id']])

    def test_browser_session_preflight_is_narrow(self):
        headers = {'Origin': EXTENSION_ORIGIN, 'Access-Control-Request-Method': 'POST',
                   'Access-Control-Request-Headers': 'content-type'}
        for path in ('/api/sites/browser-import', '/api/sites/browser-verify'):
            with self.subTest(path=path):
                code, returned, _ = self.call(path, headers=headers, authorized=False, method='OPTIONS')
                self.assertEqual(code, 204)
                self.assertEqual(returned['Access-Control-Allow-Origin'], EXTENSION_ORIGIN)
                for changes in ({'Access-Control-Request-Method': 'GET'},
                                {'Access-Control-Request-Headers': 'x-agent-switch-token'},
                                {'Origin': 'https://unrelated.example'}, {'Host': 'unrelated.example'}):
                    self.assertEqual(self.call(path, headers={**headers, **changes}, authorized=False,
                                               method='OPTIONS')[0], 403)
        self.assertEqual(self.call('/api/state', headers=headers, authorized=False, method='OPTIONS')[0], 403)

    def test_browser_connection_page_has_no_management_session(self):
        code, headers, body = self.call('/browser-connect', authorized=False)
        self.assertEqual(code, 200)
        self.assertIn(b'bridge-status', body)
        self.assertNotIn(self.app.token.encode(), body)
        self.assertIn("frame-ancestors 'none'", headers['Content-Security-Policy'])
        self.assertEqual(headers['Referrer-Policy'], 'no-referrer')
        self.assertEqual(self.call('/browser-connect.js', authorized=False)[0], 200)

    def test_failed_chrome_launch_revokes_browser_pair(self):
        site = self.app.checkin.save_site({'name': 'Browser fixture', 'adapter': 'agentrouter',
                                          'auth_mode': 'oauth', 'login_provider': 'github',
                                          'base_url': 'https://agentrouter.org'})['site']
        with patch.object(self.app, '_open_browser_connect', side_effect=OSError('fixture-only')):
            self.assertEqual(self.call('/api/sites/browser-login', {'id': site['id']})[0], 400)
        self.assertEqual(self.app.browser_sessions.pending_logins(), [])

    def test_local_schedule_keeps_legacy_time_and_attempt_without_repeating(self):
        self.store.update(lambda s: s.update(settings={"checkin_enabled": True, "checkin_time": "08:00",
                                                      "timezone": "America/Los_Angeles", "model_prices": {}},
                                            scheduler_attempt="America/Los_Angeles:2026-11-01"))
        status, _, body = self.call("/api/settings/save", data={"timezone": "UTC"})
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["settings"],
                         {"checkin_enabled": True, "checkin_time": "08:00", "model_prices": {}})
        times = [datetime(2026, 11, 1, 12), datetime(2026, 11, 2, 7, 59),
                 datetime(2026, 11, 2, 8), datetime(2026, 11, 1, 23)]
        with patch("agent_switch.server.local_now", side_effect=times), patch.object(
                self.app.checkin, "run", wraps=self.app.checkin.run) as run:
            for expected_calls in (0, 0, 1, 1):
                self.app._run_due_checkins()
                self.assertEqual(run.call_count, expected_calls)
            self.assertTrue(run.call_args.kwargs["all_sites"])

    def test_scheduler_continues_after_an_unexpected_checkin_failure(self):
        with (patch.object(self.app.history, "start"),
              patch.object(self.app.stop, "wait", side_effect=[False, False, True]),
              patch.object(self.app, "_run_due_checkins", side_effect=[RuntimeError("fixture"), None]) as run):
            self.app.start_scheduler()
            self.app.scheduler_thread.join(timeout=2)
        self.assertFalse(self.app.scheduler_thread.is_alive())
        self.assertEqual(run.call_count, 2)

    def test_close_still_cleans_anyrouter_if_another_manager_fails(self):
        with (patch.object(self.app.subagents, "close", side_effect=OSError("fixture shutdown failure")),
              patch("agent_switch.anyrouter.close_active_processes") as close):
            with self.assertRaisesRegex(OSError, "fixture shutdown failure"):
                self.app.close()
        close.assert_called_once()
        self.assertTrue(self.app.stop.is_set())

    def test_local_schedule_handles_spring_forward_and_repeated_autumn_hour(self):
        self.app.save_settings({"checkin_enabled": True, "checkin_time": "02:30"})
        with patch.object(self.app.checkin, "run", wraps=self.app.checkin.run) as run:
            with patch("agent_switch.server.local_now", side_effect=[datetime(2026, 3, 8, 1, 59),
                                                                     datetime(2026, 3, 8, 3)]):
                self.app._run_due_checkins()
                run.assert_not_called()
                self.app._run_due_checkins()
                run.assert_called_once()
            self.app.save_settings({"checkin_time": "01:30"})
            with patch("agent_switch.server.local_now", side_effect=[datetime(2026, 11, 1, 1, 30),
                                                                     datetime(2026, 11, 1, 1, 30, fold=1)]):
                self.app._run_due_checkins()
                self.app._run_due_checkins()
                self.assertEqual(run.call_count, 2)

    def test_broadband_manual_probe_requires_authorization_and_is_separate_from_monitoring(self):
        url = '/api/network-monitor/probe'
        with patch.object(self.app.network_monitor, '_probe', return_value='portal') as probe:
            self.assertEqual(self.call(url, {}, authorized=False)[0], 401)
            self.assertNotEqual(self.call(url)[0], 200)
            probe.assert_not_called()
            code, _, body = self.call(url, {})
            self.assertEqual(code, 200)
            self.assertEqual(json.loads(body)['result'], 'portal')
            self.assertTrue(json.loads(body)['checked_at'])
            probe.assert_called_once_with()
        with patch('agent_switch.server.list_broadband_entries') as entries:
            status = json.loads(self.call('/api/state')[2])['network_monitor']
            entries.assert_not_called()
        self.assertFalse(status['enabled'])
        self.assertIsNone(status['last_checked_at'])
        self.assertIsNone(status['last_attempt_at'])

    def test_broadband_settings_persist_and_reload(self):
        url = '/api/network-monitor'
        config = {'enabled': False, 'interval_seconds': 120, 'profile': '校园宽带'}
        with patch('agent_switch.server.list_broadband_entries', return_value=(['校园宽带'], [])) as entries:
            self.assertEqual(self.call(url, authorized=False)[0], 401)
            self.assertEqual(self.call(url + '/settings', config, authorized=False)[0], 401)
            entries.assert_not_called()
            status = json.loads(self.call(url)[2])
            self.assertEqual((status['enabled'], status['interval_seconds'], status['profiles']),
                             (False, 60, ['校园宽带']))
            code, _, body = self.call(url + '/settings', config)
            self.assertEqual(code, 200, body)
            self.assertEqual({k: json.loads(body)[k] for k in config}, config)
            self.assertEqual(self.call(url + '/settings', {**config, 'interval_seconds': 0})[0], 400)
        self.assertEqual(self.store.read()['settings']['network_monitor'], config)
        with patch.object(self.app.network_monitor, 'configure') as configure:
            self.app.start_scheduler()
            configure.assert_called_once_with(**config)

    def test_broadband_settings_remain_available_when_windows_dialup_is_unavailable(self):
        self.store.update(lambda s: s['settings'].update(network_monitor={'enabled': 'invalid'}))
        self.app.start_scheduler()
        with patch('agent_switch.server.list_broadband_entries', side_effect=OSError()):
            code, _, body = self.call('/api/network-monitor')
            self.assertEqual(code, 200)
            status = json.loads(body)
            self.assertFalse(status['enabled'])
            self.assertTrue(status['settings_error'])
            self.assertIn('重新', status['message'])
            self.assertEqual(status['profiles'], [])
            self.assertTrue(status['profiles_error'])

    def test_broadband_recovers_through_dashboard_and_rechecks_internet(self):
        target = '测试宽带'
        calls = []
        outcomes = iter(('offline', 'offline', 'online'))
        def reconnect(profile, *, cancel):
            self.assertFalse(cancel.is_set())
            calls.append(profile)
            return True
        self.app.network_monitor = NetworkMonitor(
            probe=lambda: next(outcomes), entries=lambda: ([target], []), reconnect=reconnect)
        config = {'enabled': True, 'interval_seconds': 60, 'profile': target}
        with patch('agent_switch.server.list_broadband_entries', return_value=([target], [])), \
                patch('agent_switch.network_monitor._CONFIRM_OFFLINE_SECONDS', .03), \
                patch('agent_switch.network_monitor._VERIFY_REDIAL_SECONDS', .03):
            self.assertEqual(self.call('/api/network-monitor/settings', config)[0], 200)
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline:
                status = json.loads(self.call('/api/network-monitor')[2])
                if status['state'] == 'online':
                    break
                time.sleep(.02)
            self.assertEqual(status['state'], 'online')
            self.assertIsNotNone(status['last_attempt_at'])
            self.assertEqual(calls, [target])
            code, _, body = self.call('/api/network-monitor/settings', {**config, 'enabled': False})
            self.assertEqual(code, 200)
            self.assertEqual(json.loads(body)['state'], 'disabled')

    def test_manual_run_winning_the_lock_leaves_automatic_attempt_due(self):
        self.app.save_settings({"checkin_enabled": True, "checkin_time": "08:00"})
        manager = self.app.checkin
        site = manager.save_site({"name": "fixture", "base_url": "http://127.0.0.1:9",
                                  "credential": "test-session"})["site"]
        real_run = manager.run
        manual_entered, finish_manual = threading.Event(), threading.Event()

        def pause_request(*_):
            manual_entered.set()
            self.assertTrue(finish_manual.wait(5))
            return {"status": "unverified", "message": "test", "reward": None}

        def let_manual_take_lock(**kwargs):
            manual.start()
            self.assertTrue(manual_entered.wait(5))
            return real_run(**kwargs)

        manual = threading.Thread(target=real_run, args=(site["id"],))
        with patch("agent_switch.server.local_now", return_value=datetime(2026, 11, 2, 8)), \
                patch.object(manager, "_http_checkin", side_effect=pause_request) as request:
            try:
                with patch.object(manager, "run", side_effect=let_manual_take_lock):
                    self.app._run_due_checkins()
                self.assertNotIn("scheduler_attempt", self.store.read())
            finally:
                finish_manual.set()
                manual.join(5)
            self.assertFalse(manual.is_alive())
            self.app._run_due_checkins()
            self.app._run_due_checkins()
            self.assertEqual(request.call_count, 2)  # One manual and one automatic request.
            self.assertEqual(self.store.read()["scheduler_attempt"], ["2026-11-02"])

    def test_startup_and_immediate_sync_read_default_client_histories(self):
        history = self.root / "codex" / "archived_sessions" / "history.jsonl"
        history.parent.mkdir(parents=True)
        def token(response):
            return json.dumps({"type": "token_usage_record", "payload": {"response_id": response,
                               "usage": {"input_tokens": 10, "output_tokens": 4}}}) + "\n"
        history.write_text(token("first"), encoding="utf-8")
        agy = self.root / "gemini/antigravity/brain/thread/.system_generated/logs/transcript_full.jsonl"
        agy.parent.mkdir(parents=True)
        agy.write_text(json.dumps({"type": "PLANNER_RESPONSE", "status": "DONE", "step_index": 0,
                                   "input_tokens": 8, "output_tokens": 3}) + "\n", encoding="utf-8")
        self.app.history.interval = 3600
        self.app.start_scheduler()

        def wait_for_calls(target):
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                state = json.loads(self.call("/api/state")[2])
                if state["summary"]["requests"] == target and state["usage_sync"]["phase"] == "idle":
                    return state
                time.sleep(.02)
            self.fail(f"Automatic history sync did not reach {target} requests")

        state = wait_for_calls(2)
        self.assertEqual(state["usage_sync"]["files"], 2)
        with history.open("a", encoding="utf-8") as stream:
            stream.write(token("second"))
        self.assertEqual(self.call("/api/usage/sync", data={})[0], 200)
        self.assertEqual(wait_for_calls(3)["summary"]["input_tokens"], 28)

    def test_usage_search_filter_and_page_across_all_history(self):
        # Put the matching calls beyond the old latest-200 window.
        with self.app.telemetry._connect() as db:
            for i in range(205):
                archive = i < 2
                source = "codex_session" if archive else "proxy"
                event = {"source": source, "status": "success", "response_model": "Old%_Model" if archive else "test",
                         "input_tokens": 20, "output_tokens": 3, "excluded_from_totals": i == 1}
                db.execute("INSERT INTO events(event_key,timestamp,source,payload) VALUES (?,?,?,?)",
                           (str(i), "2026-01-01T00:00:00Z", source, json.dumps(event)))
        base = "/api/usage/events"
        first = json.loads(self.call(base + "?size=200")[2])
        self.assertEqual((first["total"], first["pages"], len(first["events"])), (205, 2, 200))
        self.app.telemetry.record({"source": "proxy", "status": "error"})
        last = json.loads(self.call(base + f'?page=2&size=200&through={first["through"]}')[2])
        self.assertEqual(len(last["events"]), 5)
        self.assertEqual(last["total"], 205)
        self.assertEqual(last["summary"]["requests"], 204)
        self.assertFalse({row["id"] for row in first["events"]} & {row["id"] for row in last["events"]})
        result = json.loads(self.call(base + "?q=%25_model&source=codex_session&status=success")[2])
        self.assertEqual(result["total"], 2)
        self.assertEqual(result["summary"]["requests"], 1)
        self.assertEqual(result["summary"]["input_tokens"], 20)
        self.assertEqual(result["summary"]["unpriced_requests"], 1)
        self.assertEqual(json.loads(self.call(base + "?q=old&status=error")[2])["total"], 0)
        self.assertEqual(self.call(base, authorized=False)[0], 401)
        for invalid in ("size=201", "page=-1", "q=" + "x" * 201, "status=x", "q=a&q=b"):
            self.assertEqual(self.call(base + "?" + invalid)[0], 400)

    def test_usage_model_and_provider_filters_share_pagination_totals_and_trend(self):
        base = "/api/usage/events?"
        def query(**params):
            status, _, body = self.call(base + urlencode(params))
            self.assertEqual(status, 200, body)
            return json.loads(body)

        common = dict(source="proxy", timestamp="2026-01-01T00:00:00Z", status="success", input_tokens=3)
        model = "m%_+ /测试"
        canonical_model = "测试"
        legacy = "p"  # Name-only events share a display group with unnamed events for ID p.
        for fields in (dict(provider_id="p", provider_name="Old", request_model=model),
                       dict(provider_id="p", provider_name="Renamed", forwarded_model=model),
                       dict(provider_id="p", response_model=model, excluded_from_totals=True),
                       dict(provider_id="p", request_model=model + "-other"),
                       dict(provider_id="p2", provider_name="Renamed", response_model=model),
                       dict(provider_name=legacy, request_model="archived-only", excluded_from_totals=True)):
            self.app.telemetry.record({**common, **fields})
        first = query(model=model, provider="p", size=1, trend_zone="UTC")
        self.assertEqual((first["total"], first["pages"], first["summary"]["requests"]), (3, 3, 2))
        self.assertEqual(first["summary"]["input_tokens"], 6)
        self.assertEqual(first["trend"]["buckets"][0]["input_tokens"], 6)
        options = json.loads(self.call("/api/state")[2])["summary"]["filter_options"]
        self.assertEqual(set(options["models"]), {canonical_model, canonical_model + "-other", "archived-only"})
        self.assertEqual(options["providers"], {"Old": "Old", "Renamed": "Renamed", legacy: legacy})
        self.app.telemetry.record(dict(common, provider_id="p", response_model=model))
        last = query(model=model, provider="p", through=first["through"], page=3, size=1, trend_zone="UTC")
        self.assertEqual(last["events"][0]["provider_name"], "Old")
        self.assertEqual(last["trend"], first["trend"])
        self.assertEqual(query(model=canonical_model)["total"], 5)
        self.assertEqual(query(provider="p2")["total"], 1)
        self.assertEqual(query(provider="Renamed")["total"], 2)
        self.assertEqual(query(provider="name:" + legacy)["summary"]["requests"], 2)
        self.assertEqual(query(provider="name:" + legacy, model=model)["total"], 2)
        self.app.telemetry.record(dict(common, provider_id="name:p", response_model="rare"))
        self.assertEqual(query(provider="id:name:p")["events"][0]["response_model"], "rare")
        self.assertEqual(query(provider="name:p")["total"], 4)
        self.assertEqual(self.call(base + urlencode({"model": "x" * 301}))[0], 400)

    def test_usage_multiselect_unions_each_filter_and_intersects_dimensions(self):
        base = "/api/usage/events?"
        legacy = "old, +/站"
        common = dict(source="proxy", status="success", request_model="asked", provider_id="p1",
                      timestamp="2026-01-01T00:00:00Z", input_tokens=5)
        cases = [
            ("one", {"response_model": "served"}),
            ("two", {"source": "codex_session", "status": "error", "provider_id": None, "provider_name": legacy,
                     "request_model": "other", "forwarded_model": "served"}),
            ("excluded", {"excluded_from_totals": True}),
            ("wrong-model", {"request_model": "other"}),
            ("same-provider-name", {"provider_id": "p2", "provider_name": legacy}),
            ("wrong-provider", {"provider_id": "p3", "provider_name": "another account"}),
            ("wrong-source", {"source": "antigravity_session"}),
            ("wrong-status", {"status": "incomplete"}),
        ]
        for name, fields in cases:
            self.app.telemetry.record({**common, **fields, "request_id": name})

        filters = dict(model=["asked", "served", "asked"], provider=["p1", "name:" + legacy],
                       source=["proxy", "codex_session"], status=["success", "error"], trend_zone="UTC", size=2)
        def query(**params):
            status, _, body = self.call(base + urlencode(params, doseq=True))
            self.assertEqual(status, 200, body)
            return json.loads(body)

        first = query(**filters)
        self.app.telemetry.record(common)
        second = query(**filters, through=first["through"], page=2)
        self.assertEqual({e["request_id"] for e in first["events"] + second["events"]},
                         {"one", "two", "excluded", "same-provider-name"})
        self.assertEqual((first["total"], first["pages"], first["summary"]["requests"]), (4, 2, 3))
        self.assertEqual(first["summary"]["input_tokens"], 15)
        self.assertEqual(first["trend"]["buckets"][0]["input_tokens"], 15)
        self.assertEqual(second["summary"], first["summary"])
        self.assertEqual(second["trend"], first["trend"])
        self.assertEqual(query(model=[""] * 2, provider="", status="", source="")["total"], len(cases) + 1)
        self.assertEqual(query(model=["ignored-" + str(i) for i in range(100)] + ["served"])["total"], 2)
        for invalid in ("source=proxy&source=invalid", "provider=p1&provider=name:", "status=success&status=invalid",
                        "model=asked&model=" + "x" * 301, "through=1&through=2", "unknown=1"):
            with self.subTest(invalid=invalid):
                self.assertEqual(self.call(base + invalid)[0], 400)

    def test_usage_date_range_uses_instants_for_rows_order_and_totals(self):
        # One millisecond on the local calendar, including mixed historical encodings.
        start = "2026-11-26T00:00:00.250+08:00"
        end = "2026-11-25T16:00:00.251Z"
        events = [
            ("before", "2026-11-25T16:00:00.249999Z"),
            ("at-start", "2026-11-26T00:00:00.250+08:00"),
            ("middle", "2026-11-25T16:00:00.250401Z"),
            ("exclude-duplicate", "2026-11-25 16:00:00.250500"),
            ("latest", "2026-11-25T11:00:00.250999-05:00"),
            ("at-end", "2026-11-26T05:45:00.251+13:45"),
            ("no-time", "2026-11-25Tunknown"),
        ]
        for name, stamp in events:
            self.app.telemetry.record(dict(timestamp=stamp, request_id=name, response_model="test-model",
                                           source="codex_session", status="success", input_tokens=10,
                                           excluded_from_totals=(name == "exclude-duplicate")))
        self.app.telemetry.record(dict(timestamp=start, source="proxy", status="error"))
        base = "/api/usage/events?"
        filters = {"from": start, "to": end, "q": "test-model", "source": "codex_session", "status": "success", "size": 2}
        first = json.loads(self.call(base + urlencode(filters))[2])
        self.assertEqual(first["total"], 4)
        self.assertEqual(first["summary"]["requests"], 3)
        self.assertEqual(first["summary"]["input_tokens"], 30)
        self.assertEqual([e["request_id"] for e in first["events"]], ["latest", "exclude-duplicate"])
        self.app.telemetry.record(dict(timestamp=end, source="proxy", status="success"))
        self.app.telemetry.record(dict(timestamp=start, source="codex_session", status="success", response_model="test-model"))
        second = json.loads(self.call(base + urlencode(dict(filters, through=first["through"], page=2)))[2])
        self.assertEqual([e["request_id"] for e in second["events"]], ["middle", "at-start"])
        self.assertEqual(second["summary"], first["summary"])
        self.app.telemetry.record(dict(timestamp="20261126T000000.250+08:00", request_id="compact",
                                       source="codex_session", status="success", response_model="test-model"))
        compact = json.loads(self.call(base + urlencode(dict(filters, q="compact")))[2])
        self.assertEqual([e["request_id"] for e in compact["events"]], ["compact"])
        overview = json.loads(self.call("/api/state")[2])
        latest = json.loads(self.call(base + "size=5")[2])
        self.assertEqual([e["id"] for e in overview["events"]], [e["id"] for e in latest["events"]])
        none = json.loads(self.call(base + urlencode({"from": "1999-01-01T00:00:00Z", "to": "1999-01-02T00:00:00Z"}))[2])
        self.assertEqual((none["total"], none["events"], none["summary"]["requests"]), (0, [], 0))
        for invalid in ({"from": start}, {"to": end}, {"from": end, "to": start},
                        {"from": "", "to": ""}, {"from": "2026-11-25T00:00:00", "to": end}):
            self.assertEqual(self.call(base + urlencode(invalid))[0], 400)

    def test_bad_json_never_echoes_secret_or_traceback(self):
        status, _, body = self.call("/api/providers/save", raw='{"api_key":"DO-NOT-ECHO", broken}')
        self.assertEqual(status, 400)
        self.assertNotIn(b"DO-NOT-ECHO", body)
        self.assertNotIn(b"Traceback", body)
        self.assertIn("error", json.loads(body))
        status, _, body = self.call("/api/providers/save", data=["secret"])
        self.assertEqual(status, 400)

    def test_post_rejects_short_bodies_even_when_the_json_is_complete(self):
        mcp_path = urlsplit(self.app.mcp.endpoint_url()).path
        requests = (
            ("management", "/api/settings/save", b"{}", {}),
            ("browser import", "/api/sites/browser-import", b"{}", {"Origin": EXTENSION_ORIGIN}),
            ("browser verify", "/api/sites/browser-verify", b"{}", {"Origin": EXTENSION_ORIGIN}),
            ("MCP", mcp_path, b'{"jsonrpc":"2.0","id":1,"method":"ping"}', {}),
        )
        with (patch.object(self.app, "post", return_value={}) as post,
              patch.object(self.app.browser_sessions, "verify", return_value={}) as verify,
              patch.object(self.app.browser_sessions, "accept", return_value={}) as accept):
            for route, path, raw, headers in requests:
                with self.subTest(route=route):
                    status, _, body = self.call(path, raw=raw, half_close=True, headers={
                        **headers, "Content-Length": str(len(raw) + 8),
                    })
                    self.assertEqual(status, 400, body)
            post.assert_not_called()
            accept.assert_not_called()
            verify.assert_not_called()

    def test_mcp_accepts_local_origins_and_rejects_cross_site_web_origins(self):
        path = urlsplit(self.app.mcp.endpoint_url()).path
        request = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
        origins = (
            (None, 200),
            (self.app.origin, 200),
            ("vscode-file://vscode-app", 200),
            ("http://example.test", 403),
            ("HTTPS://example.test", 403),
            ("null", 403),
        )
        for origin, expected_status in origins:
            with self.subTest(origin=origin):
                headers = {} if origin is None else {"Origin": origin}
                status, _, body = self.call(path, data=request, headers=headers, authorized=False)
                self.assertEqual(status, expected_status, body)

    def test_price_catalog_resolves_session_and_configured_aliases(self):
        self.app.telemetry.record(dict(source="antigravity_session", status="success",
                                       request_model="gemini-4-neon-xhigh", input_tokens=10,
                                       cached_input_tokens=0, output_tokens=2))
        code, _, _ = self.call("/api/providers/save", data={
            "client": "codex", "name": "fixture", "base_url": "http://127.0.0.1:9",
            "model": "gpt-6.3-astra", "extra_models": ["gemini-4-carbon-medium"], "api_key": "fixture-key"})
        self.assertEqual(code, 200)
        result = json.loads(self.call("/api/state")[2])
        rates = result["official_prices"]
        self.assertEqual(rates["aliases"], {"gemini-4-neon-xhigh": "gemini-4-neon",
                                            "gemini-4-carbon-medium": "gemini-4-carbon"})
        self.assertEqual(rates["models"]["gpt-6.3-astra"]["short"]["input"], 8)
        self.assertEqual(result["summary"]["by_model"]["gemini-4-neon-xhigh"]["estimated_cost_usd"], .00006)

    def test_provider_save_is_local_and_public_state_hides_keys(self):
        # Port 9 has no fake inference service: creation must never probe it.
        status, _, body = self.call("/api/providers/save", data={"client": "codex", "name": "fixture", "base_url": "http://127.0.0.1:9",
                                   "model": "m", "api_key": "UPSTREAM-DO-NOT-ECHO", "protocol": "openai"})
        self.assertEqual(status, 200, body)
        provider = json.loads(body)["provider"]
        self.assertEqual(provider["base_url"], "http://127.0.0.1:9/v1")
        public = self.call("/api/state")[2]
        self.assertNotIn(b"UPSTREAM-DO-NOT-ECHO", public)
        secret = self.store.get_secret("provider:" + provider["id"])
        self.assertNotIn(secret["proxy_key"].encode(), public)
        # Editing the destination cannot silently reuse the old destination's key.
        status, _, _ = self.call("/api/providers/save", data={**provider, "base_url": "http://127.0.0.1:10"})
        self.assertEqual(status, 400)
        self.assertEqual(self.store.read()["providers"][0]["base_url"], provider["base_url"])

    def test_proxy_requires_its_own_key_even_with_management_token(self):
        provider = {"client": "codex", "name": "fixture", "base_url": "http://127.0.0.1:9", "model": "m", "api_key": "fixture-key", "protocol": "openai"}
        saved = json.loads(self.call("/api/providers/save", data=provider)[2])["provider"]
        status, _, body = self.call(f'/proxy/{saved["id"]}/v1/responses', data={"model": "m"})
        self.assertEqual(status, 401)
        self.assertIn("error", json.loads(body))

    def test_provider_save_restores_the_old_secret_when_metadata_write_fails(self):
        provider = self.app.save_provider({
            "client": "codex", "name": "fixture", "base_url": "https://first.example.test",
            "model": "m", "api_key": "first-key",
        })["provider"]
        secret_id = "provider:" + provider["id"]
        secret_path = self.store._secret_path(secret_id)
        original = secret_path.read_bytes()

        with patch.object(self.store, "update", side_effect=OSError("fixture metadata failure")):
            with self.assertRaises(OSError):
                self.app.save_provider({**provider, "base_url": "https://second.example.test", "api_key": "second-key"})

        self.assertEqual(secret_path.read_bytes(), original)
        self.assertEqual(self.store.get_secret(secret_id)["api_key"], "first-key")
        self.assertEqual(self.store.read()["providers"], [provider])

    def test_provider_save_removes_new_ciphertext_when_metadata_write_fails(self):
        with patch.object(self.store, "update", side_effect=OSError("fixture metadata failure")):
            with self.assertRaises(OSError):
                self.app.save_provider({
                    "client": "codex", "name": "fixture", "base_url": "https://example.test",
                    "model": "m", "api_key": "test-key",
                })
        self.assertEqual(list((self.store.root / "secrets").glob("*.dpapi")), [])
        self.assertEqual(self.store.read()["providers"], [])

    def test_static_assets_are_allowlisted_and_have_csp(self):
        status, headers, _ = self.call("/")
        self.assertEqual(status, 200)
        self.assertIn("frame-ancestors 'none'", headers["Content-Security-Policy"])
        status, headers, batch = self.call("/model-batch.js")
        self.assertEqual(status, 200)
        self.assertIn("frame-ancestors 'none'", headers["Content-Security-Policy"])
        self.assertIn(b"/api/model-checks/batch", batch)
        self.assertEqual(self.call("/../agent_switch/storage.py")[0], 404)
        self.assertEqual(self.call("/state.json")[0], 404)

    def test_unexpected_internal_error_is_redacted(self):
        with patch.object(self.app, "post", side_effect=RuntimeError("SECRET-INTERNAL-PATH")):
            status, _, body = self.call("/api/settings/save", data={})
        self.assertEqual(status, 500)
        self.assertNotIn(b"SECRET-INTERNAL-PATH", body)
        self.assertNotIn(b"Traceback", body)


if __name__ == "__main__":
    unittest.main()
