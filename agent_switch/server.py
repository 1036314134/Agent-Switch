"""Authenticated loopback dashboard and isolated upstream relay."""
from __future__ import annotations

import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
import mimetypes
from pathlib import Path
import re
import secrets
import subprocess
import os
import threading
from urllib.parse import parse_qs, urlencode, urlsplit
import uuid

from . import __version__
from .aggregation import MODEL_ID, aggregation_capabilities, model_list
from .antigravity import AntigravityManager
from .checkin import CheckinManager
from .browser_session import BridgeManager, EXTENSION_ORIGIN
from .client_config import CLAUDE_AUTH, CLAUDE_FAMILIES, ClaudeClient
from .codex import CodexManager
from .codex_cli_shim import CodexCliShimManager
from .dsh_config import DshClient
from .history_sync import HistorySync
from .mcp_server import SubagentMCP
from .model_checks import ModelChecks
from .model_probe import ProbeClient
from .network import json_request, validate_url
from .network_monitor import NetworkMonitor, validate_settings as validate_network_settings
from .network_recovery import list_broadband_entries
from .proxy import Proxy, drain_rejected_body, validate_upstream
from .site_balance import site_balance
from .storage import PROVIDER_PROTOCOLS, atomic_write, find_item, find_provider, local_now
from .subagents import SubagentManager
from .telemetry import Telemetry
from .pricing import price_catalog


class Application:
    def __init__(self, store, origin, *, codex_home=None, codex_cli_home=None,
                 gemini_home=None, devin_home=None, claude_home=None, dsh_home=None,
                 allow_local_upstream=False, cli_shim=None):
        self.store = store
        store.migrate_provider_clients()
        store.finish_provider_deletions()
        store.finish_site_deletions()
        self.origin = origin
        self.token = secrets.token_urlsafe(32)
        self.telemetry = Telemetry(store.root)
        self.codex = CodexManager(store, origin, codex_home, slot='codex', label='Codex App')
        resolved_cli_home = codex_cli_home or (
            self.codex.home.parent / '.codex-cli' if codex_home is not None else Path.home() / '.codex-cli'
        )
        self.codex_cli = CodexManager(
            store, origin, resolved_cli_home, slot='codex_cli', label='Codex CLI', shared_home=self.codex.home
        )
        self.codex_cli_shim = cli_shim or CodexCliShimManager(
            store, self.codex_cli.home, app_home=self.codex.home,
            isolated=codex_home is not None or codex_cli_home is not None,
        )
        isolated = codex_home is not None or gemini_home is not None
        self.antigravity = AntigravityManager(store, origin, home=(
            Path(gemini_home).parent if gemini_home else self.codex.home.parent if isolated else None))
        self.claude = ClaudeClient(store, origin, claude_home or (store.root / ".claude" if isolated else None))
        self.dsh = DshClient(store, origin, dsh_home or (store.root / ".dsh" if isolated else None))
        self.stop = threading.Event()
        self.checkin = CheckinManager(store, allow_local_upstream, stop_event=self.stop)
        self.browser_sessions = BridgeManager(store, self.checkin.agentrouter, origin)
        self.proxy = Proxy(store, self.telemetry, allow_local_upstream)
        self.desktop_notify = None
        resolved_gemini_home = gemini_home or Path.home() / '.gemini'
        self.subagents = SubagentManager(
            store, self.telemetry, origin,
            allow_local_upstream=allow_local_upstream,
            on_notify=self._notify_desktop,
            codex_home=self.codex.home,
            gemini_home=resolved_gemini_home,
            desktop_accounts=codex_home is None and gemini_home is None,
        )
        self.model_checks = ModelChecks(store.root, ProbeClient(store, self.subagents), self.telemetry)
        self.mcp = SubagentMCP(store, self.subagents, origin, codex_home=self.codex.home,
                               codex_cli_home=self.codex_cli.home,
                               gemini_home=resolved_gemini_home,
                               devin_home=devin_home)
        self.allow_local = allow_local_upstream
        self.network_monitor = NetworkMonitor()
        self.network_settings_error = None
        self.history = HistorySync(
            self.telemetry, self.codex.home, gemini_home or Path.home() / '.gemini', self.stop,
            extra_codex_homes=(self.codex_cli.home,),
            extra_gemini_homes=(store.root / "antigravity" / "cli",),
        )
        self.scheduler_thread = None
        for provider in store.read()['providers']:
            self.telemetry.set_prices(provider['id'], {'model': provider.get('model'), **provider.get('prices', {})})
        for model, prices in store.read()['settings'].get('model_prices', {}).items():
            self.telemetry.set_prices('model:' + model, prices)

    def _provider_name_map(self, state=None):
        rows = (state if isinstance(state, dict) else self.store.read()).get('providers', ())
        return {
            p['id']: p['name']
            for p in rows
            if isinstance(p, dict) and p.get('id') and isinstance(p.get('name'), str) and p['name'].strip()
        }

    def state(self):
        # The desktop already polls this endpoint while visible, even when the pool is idle.
        self.subagents.refresh_codex_app_command()
        s = self.store.read()
        pmap = self._provider_name_map(s)
        summary = self.telemetry.summary(provider_map=pmap)
        model_ids = set(summary.get('by_model', ())) | set(s['settings'].get('model_prices', ()))
        for provider in s['providers']:
            model_ids.add(provider.get('model'))
            model_ids.update(provider.get('extra_models') or ())
        pending_logins = [
            {'id': key, 'name': value['name'], 'target': slot,
             'message': '完成官方浏览器授权后，点击完成登录。'}
            for slot, mgr in (('codex', self.codex), ('codex_cli', self.codex_cli))
            for key, value in list(mgr.logins.items())
        ]
        antigravity = self.antigravity.status()
        return {'version': __version__, **{k: s[k] for k in ('providers', 'codex_accounts', 'antigravity_accounts', 'sites', 'active', 'settings')},
                'codex': self.codex.status(),
                'codex_cli': {**self.codex_cli.status(), 'shim': self.codex_cli_shim.status()},
                'antigravity': antigravity, 'antigravity_cli': antigravity.get('cli', {}),
                'claude': self.claude.status(), 'dsh': self.dsh.status(),
                'network_monitor': self.network_monitor.status(),
                'subagent_mcp': self.mcp.integration_status(),
                'pipeline_highlight': self.subagents.pipelines.dashboard_highlight(),
                'summary': summary, 'events': self.telemetry.list_events(5),
                'usage_sync': self.history.snapshot(), 'official_prices': price_catalog(model_ids),
                'checkins': list(reversed(s['checkins'][-100:])), 'proxy_origin': self.origin,
                'data_dir': str(self.store.root), 'checkin_running': self.checkin.lock.locked(),
                'pending_site_logins': self.checkin.agentrouter.pending_logins() + self.browser_sessions.pending_logins(),
                'pending_logins': pending_logins}

    def save_provider(self, data):
        with self.store.lock:
            client = data.get('client')
            if not isinstance(client, str) or client not in PROVIDER_PROTOCOLS:
                raise ValueError('请选择服务商所属的客户端。')
            old = find_provider(self.store.read(), data['id'], client) if data.get('id') else {}
            name = str(data.get('name', '')).strip()
            if not name or len(name) > 80:
                raise ValueError('请输入 1–80 字符的服务商名称。')
            protocol = data.get('protocol', old.get('protocol', PROVIDER_PROTOCOLS[client][0]))
            if protocol not in PROVIDER_PROTOCOLS[client]:
                raise ValueError('请选择当前客户端支持的 API 协议。')
            url = validate_url(data.get('base_url', old.get('base_url', '')), self.allow_local)
            if protocol in ('openai', 'responses') and not url.endswith('/v1'):
                url += '/v1'
            if protocol == 'anthropic':
                url = url.removesuffix('/v1')
            if protocol == 'gemini':
                url = re.sub(r'/v1(?:beta)?$', '', url)
            if url.startswith(self.origin + '/') or url == self.origin:
                raise ValueError('上游不能指向 Agent Switch 自身。')
            model = str(data.get('model', old.get('model', ''))).strip()
            if not model or len(model) > 160 or not re.fullmatch(r'[A-Za-z0-9._:/-]+', model):
                raise ValueError('请填写合法的模型 ID（字母、数字、点、斜线、横线或下划线）。')
            extra_models = model_list(model, data.get('extra_models', old.get('extra_models', [])))[1:]
            if protocol == 'gemini' and any(not re.fullmatch(r'[A-Za-z0-9_.-]+', mid) for mid in [model, *extra_models]):
                raise ValueError('Gemini 原生接口的模型 ID 仅支持字母、数字、点、横线和下划线。')
            capabilities = aggregation_capabilities(data.get('aggregation_capabilities', old.get('aggregation_capabilities', {})))
            effort = str(data.get('effort', old.get('effort', ''))).strip()
            if effort and not re.fullmatch(r'[A-Za-z0-9_-]{1,40}', effort):
                raise ValueError('思考强度应为服务商支持的档位名。')
            prices = {}
            for key in ('input', 'cached_input', 'output'):
                value = data.get('prices', old.get('prices', {})).get(key)
                if value is None or value == '':
                    prices[key] = None
                else:
                    try:
                        number = float(value)
                    except (ValueError, TypeError):
                        raise ValueError('价格必须是非负数字或留空。') from None
                    if not math.isfinite(number) or number < 0 or number > 1000000:
                        raise ValueError('价格超出允许范围。')
                    prices[key] = number
            pid = old.get('id', uuid.uuid4().hex)
            secret_id = 'provider:' + pid
            secret = self.store.get_secret(secret_id) or {}
            key = str(data.get('api_key', '')).strip()
            changed_destination = old and (old.get('base_url') != url or old.get('protocol') != protocol)
            retain_legacy_route = old.get('legacy_proxy_id') and not changed_destination and (
                not key or key == secret.get('api_key'))
            if changed_destination:
                if not key:
                    raise ValueError('服务地址或协议已改变，请重新填写该站密钥，避免误发旧密钥。')
                secret = {'proxy_key': secret.get('proxy_key')}
            if key:
                if re.search(r'[\x00-\x20\x7f]', key) or len(key) > 8192:
                    raise ValueError('密钥格式无效。')
                secret['api_key'] = key
            if not secret.get('api_key'):
                raise ValueError('请输入该服务商的 API 密钥。')
            secret['proxy_key'] = secret.get('proxy_key') or secrets.token_urlsafe(32)
            item = {'id': pid, 'client': client, 'name': name, 'base_url': url, 'protocol': protocol, 'model': model,
                    'extra_models': extra_models, 'aggregation_capabilities': capabilities,
                    'effort': effort, 'prices': prices, 'has_key': True,
                    'antigravity_model': (str(data.get('antigravity_model', old.get('antigravity_model', '')))[:160]
                                          if client == 'antigravity' else '')}
            if client == 'claude':
                auth = 'auth_token' if protocol == 'openai' else data.get('auth_type', old.get('auth_type', 'auth_token'))
                aliases = data.get('model_aliases', old.get('model_aliases', {}))
                if not isinstance(auth, str) or auth not in CLAUDE_AUTH:
                    raise ValueError('请选择 Claude 的密钥类型。')
                if not isinstance(aliases, dict) or any(
                    name not in CLAUDE_FAMILIES or not isinstance(value, str) or (value and not MODEL_ID.fullmatch(value))
                    for name, value in aliases.items()
                ):
                    raise ValueError('请检查 Claude 的模型映射。')
                item.update(auth_type=auth, model_aliases={k: v for k, v in aliases.items() if v})
            if retain_legacy_route:
                item['legacy_proxy_id'] = old['legacy_proxy_id']
                if old.get('legacy_proxy_retired'):
                    item['legacy_proxy_retired'] = True
            else:
                secret.pop('legacy_proxy_key', None)
                secret.pop('legacy_proxy_id', None)
            secret_path = self.store._secret_path(secret_id)
            try:
                previous_ciphertext = secret_path.read_bytes()
            except FileNotFoundError:
                previous_ciphertext = None
            self.store.put_secret(secret_id, secret)
            try:
                self.store.update(lambda s: s.__setitem__('providers', [p for p in s['providers'] if p['id'] != pid] + [item]))
            except Exception:
                if previous_ciphertext is None:
                    secret_path.unlink(missing_ok=True)
                else:
                    atomic_write(secret_path, previous_ciphertext)
                raise
            self.telemetry.set_prices(pid, {'model': model, **prices})
            return {'provider': item, 'message': '服务商已保存；尚未发起任何模型调用。'}

    def delete_provider(self, pid, client):
        with self.store.lock:
            state = self.store.read()
            find_provider(state, pid, client)
            active = state['active'].get(client) or {}
            if client == 'codex':
                for slot, mgr, label in (('codex', self.codex, 'Codex App'), ('codex_cli', self.codex_cli, 'Codex CLI')):
                    slot_active = state['active'].get(slot) or {}
                    if slot_active.get('kind') == 'aggregation' and pid in slot_active.get('members', []):
                        raise ValueError(f'这家服务商正在 {label} 聚合中使用。请先调整成员并重新启用聚合，或恢复启用前的配置备份。')
                    status = mgr.status()
                    current = status.get('active') or {}
                    if ((current.get('kind') == 'provider' and current.get('id') == pid)
                            or (slot_active.get('id') == pid and not current and status.get('connection') in ('unknown', 'direct'))):
                        raise ValueError(f'{label} 当前使用这家服务商。请先切换到其他服务商、官方账号或恢复启用前的配置。')
            elif client == 'antigravity':
                cli_active = state['active'].get('antigravity_cli') or {}
                if cli_active.get('provider_id') == pid:
                    raise ValueError('Antigravity CLI 正在使用这家服务商。请先切换 CLI 的连接。')
                gateway = self.antigravity.status().get('desktop', {}).get('gateway', {})
                hidden_gateway = gateway.get('mode') == 'unknown' or gateway.get('environment_override') or gateway.get('admin_override')
                if (gateway.get('provider_id') == pid or
                        (active.get('provider_id') == pid and active.get('surface') == 'desktop' and hidden_gateway)):
                    raise ValueError('Antigravity 桌面配置正在使用这家服务商。请先切换服务商或恢复官方连接。')
                if active.get('provider_id') == pid and active.get('surface') == 'cli' and any(
                        p.lower() == 'agy.exe' for p in self.antigravity.process_checker()):
                    raise ValueError('Antigravity CLI 正在使用这家服务商。请先退出对应的 CLI。')
            elif active.get('provider_id') == pid:
                raise ValueError('当前客户端正在使用这家服务商。请先切换连接。')

            def remove(s):
                s['providers'] = [p for p in s['providers'] if p['id'] != pid]
                s.setdefault('pending_provider_deletions', []).append(pid)
                s['settings'].get('subagent_pool', {}).pop('provider:' + pid, None)
                self.subagents.remove_group_member(s, 'provider:' + pid)
                if client == 'codex':
                    for agg_key in ('codex_aggregation', 'codex_cli_aggregation'):
                        selection = s['settings'].get(agg_key, {})
                        if pid in selection.get('members', []):
                            selection['members'].remove(pid)
                            if not selection['members']:
                                s['settings'].pop(agg_key, None)
                            elif selection.get('default_id') == pid:
                                selection['default_id'] = selection['members'][0]
                    for slot in ('codex', 'codex_cli'):
                        slot_active = s['active'].get(slot) or {}
                        if slot_active.get('kind') == 'provider' and slot_active.get('id') == pid:
                            s['active'].pop(slot, None)
                elif active.get('provider_id') == pid:
                    s['active'].pop(client, None)
            self.store.update(remove)
            pending = self.store.finish_provider_deletions()
            message = ('已移除服务商。密钥文件正被占用，程序下次启动时会重试清理。' if pid in pending
                       else '服务商及本地保存的服务商密钥已删除。')
            return {'deleted': True, 'message': message}

    def save_settings(self, data):
        data = data.get('settings', data)
        if 'appearance' in data:
            prefs = data['appearance']
            if not isinstance(prefs, dict) or prefs.get('theme') not in ('sky', 'night', 'orange'):
                raise ValueError('请选择有效的界面主题。')
            visibility = prefs.get('clients')
            if not isinstance(visibility, dict) or len(visibility) > 64 or any(
                not re.fullmatch(r'[a-z][a-z0-9_-]{0,47}', key) or not isinstance(value, bool)
                for key, value in visibility.items()
            ):
                raise ValueError('客户端显示设置无效。')
            appearance = {'theme': prefs['theme'], 'clients': visibility}
            self.store.update(lambda s: s['settings'].update(appearance=appearance))
            return {'appearance': appearance, 'message': '界面偏好已保存。'}
        if 'list_sort' in data:
            option = data['list_sort']
            scope = option.get('scope') if isinstance(option, dict) else None
            if scope not in ('codex', 'codex_cli', 'antigravity', 'antigravity_cli', 'claude', 'dsh', 'pool', 'sites'):
                raise ValueError('请选择要排序的列表。')
            mode = option.get('mode')
            if mode not in ('default', 'name', 'name_desc', 'model') and not (scope == 'sites' and mode == 'adapter'):
                raise ValueError('请选择有效的排序方式。')
            self.store.update(lambda s: s['settings'].setdefault('list_sort', {}).__setitem__(scope, mode))
            return {'message': '排序方式已保存。'}
        changes = {}
        for slot in ('antigravity_cli', 'claude', 'dsh'):
            key = slot + '_proxy_enabled'
            if key in data:
                if not isinstance(data[key], bool):
                    raise ValueError('请选择有效的服务商连接方式。')
                changes[key] = data[key]
        if 'codex_proxy_enabled' in data:
            if not isinstance(data['codex_proxy_enabled'], bool):
                raise ValueError('请选择有效的 Codex App 服务商连接方式。')
            changes['codex_proxy_enabled'] = data['codex_proxy_enabled']
        if 'codex_cli_proxy_enabled' in data:
            if not isinstance(data['codex_cli_proxy_enabled'], bool):
                raise ValueError('请选择有效的 Codex CLI 服务商连接方式。')
            changes['codex_cli_proxy_enabled'] = data['codex_cli_proxy_enabled']
        if 'antigravity_proxy_enabled' in data:
            if not isinstance(data['antigravity_proxy_enabled'], bool):
                raise ValueError('请选择有效的 Antigravity 服务商连接方式。')
            changes['antigravity_proxy_enabled'] = data['antigravity_proxy_enabled']
        if 'checkin_enabled' in data:
            if not isinstance(data['checkin_enabled'], bool):
                raise ValueError('自动签到开关必须是布尔值。')
            changes['checkin_enabled'] = data['checkin_enabled']
        if 'checkin_time' in data:
            if not re.fullmatch(r'(?:[01]\d|2[0-3]):[0-5]\d', str(data['checkin_time'])):
                raise ValueError('签到时间必须为 HH:MM。')
            changes['checkin_time'] = data['checkin_time']
        settings = self.store.update(lambda s: s['settings'].update(changes))['settings']
        if changes.keys() == {'claude_proxy_enabled'}:
            return {'settings': settings, 'message': '连接方式已保存，下次启用 Anthropic 服务商时生效。OpenAI 服务商始终通过本地转发。'}
        if len(changes) == 1 and next(iter(changes)) in ('antigravity_cli_proxy_enabled', 'dsh_proxy_enabled'):
            return {'settings': settings, 'message': '连接方式已保存，下次启用服务商时生效。'}
        if changes.keys() == {'antigravity_proxy_enabled'}:
            return {'settings': settings, 'message': '连接方式已保存，下次应用或启动 Antigravity 桌面服务商时生效。'}
        if changes.keys() == {'codex_proxy_enabled'}:
            return {'settings': settings, 'message': '连接方式已保存，下次启用 Codex App 服务商时生效。'}
        if changes.keys() == {'codex_cli_proxy_enabled'}:
            return {'settings': settings, 'message': '连接方式已保存，下次启用 Codex CLI 服务商时生效。'}
        return {'settings': settings, 'message': '设置已保存。定时签到仅在本软件运行期间执行。'}

    def network_status(self):
        try:
            entries = list_broadband_entries()
        except OSError:
            entries = None
        with self.store.lock:
            status = self.network_monitor.status(entries=entries)
            if self.network_settings_error:
                status['message'] = self.network_settings_error
                status['settings_error'] = True
        if entries is None:
            status['profiles'] = []
            status['profiles_error'] = '无法读取 Windows 宽带连接，请检查系统拨号设置。'
        else:
            status['profiles'] = list(dict.fromkeys(entries[0]))
        return status

    def save_network_settings(self, data):
        settings = {'enabled': data.get('enabled'), 'interval_seconds': data.get('interval_seconds'),
                    'profile': data.get('profile', '')}
        validate_network_settings(**settings)
        with self.store.lock:
            if self.stop.is_set():
                raise ValueError('程序正在退出。')
            self.store.update(lambda s: s['settings'].update(network_monitor=settings))
            self.network_monitor.configure(**settings)
            self.network_settings_error = None
        return self.network_status()

    def _codex_target(self, data, *, force_cli=False):
        target = 'codex_cli' if force_cli else (data.get('target') or 'codex')
        if target == 'codex':
            return self.codex, False
        if target == 'codex_cli':
            return self.codex_cli, True
        raise ValueError('未知的 Codex 目标客户端。')

    def post(self, path, data):
        if path == '/api/model-checks/start':
            return self.model_checks.start(data)
        if path == '/api/model-checks/batch':
            return self.model_checks.start_batch(data)
        if path == '/api/model-checks/cancel':
            return self.model_checks.cancel(data.get('id'))
        if path == '/api/network-monitor/probe':
            return self.network_monitor.probe_once()
        if path == '/api/network-monitor/settings':
            return self.save_network_settings(data)
        if path == '/api/desktop/show':
            callback = getattr(self, 'desktop_show', None)
            if callback is None:
                raise ValueError('此实例没有桌面窗口。')
            callback()
            return {'shown': True}
        if path == '/api/prices/save':
            model = str(data.get('model', '')).strip()
            if not re.fullmatch(r'[A-Za-z0-9._:/-]{1,160}', model):
                raise ValueError('请输入合法的模型 ID。')
            prices = {'model': model}
            for key in ('input', 'cached_input', 'output'):
                value = data.get(key)
                prices[key] = None if value is None or value == '' else float(value)
            self.telemetry.set_prices('model:' + model, prices)
            self.store.update(lambda s: s['settings'].setdefault('model_prices', {}).__setitem__(model, prices))
            return {'prices': prices, 'message': '模型报价已保存，后续导入和调用按此报价估算。'}
        if path in ('/api/providers/save', '/api/providers/delete'):
            result = (self.save_provider(data) if path.endswith('/save')
                      else self.delete_provider(data.get('id'), data.get('client')))
            self.subagents.provider_changed()
            return result
        if path in ('/api/providers/models', '/api/model-checks/models'):
            checking = path == '/api/model-checks/models'
            with self.store.lock:
                if checking:
                    target, identity = data.get('target'), data.get('identity')
                    route = self.model_checks.client.checked_target(target, identity)
                    row = find_provider(self.store.read(), target.removeprefix('provider:'), route['target']['client'])
                else:
                    row = find_provider(self.store.read(), data.get('id'), data.get('client'))
                secret = self.store.get_secret('provider:' + row['id']) or {}
                if not secret.get('api_key'):
                    raise ValueError('请先保存服务商及其密钥。')
            validate_upstream(row['base_url'], self.allow_local)
            gemini = row['protocol'] == 'gemini'
            anthropic = row['protocol'] == 'anthropic'
            headers = {'x-goog-api-key': secret['api_key']} if gemini else {'Authorization': 'Bearer ' + secret['api_key']}
            if anthropic:
                if row.get('auth_type') != 'auth_token':
                    headers = {'x-api-key': secret['api_key']}
                headers['anthropic-version'] = '2023-06-01'
            endpoint = row['base_url'].rstrip('/') + ('/v1beta/models' if gemini else '/v1/models' if anthropic else '/models')
            url = endpoint
            models, tokens = set(), set()
            while True:
                reply = json_request(url, headers=headers)
                entries = reply.get('models' if gemini else 'data')
                if not isinstance(entries, list):
                    status = reply.get('_status')
                    raise ValueError(f'无法获取模型列表（HTTP {status}）。可手动填写模型 ID。' if status
                                     else '服务商未返回可识别的模型列表。可手动填写模型 ID。')
                for entry in entries:
                    if not isinstance(entry, dict):
                        continue
                    model = entry.get('name' if gemini else 'id')
                    if not isinstance(model, str):
                        continue
                    if gemini:
                        model = model.removeprefix('models/')
                        if not re.fullmatch(r'[A-Za-z0-9_.-]+', model):
                            continue
                    if MODEL_ID.fullmatch(model) and (not checking or secret['api_key'] not in model):
                        models.add(model)
                        if checking and len(models) > 4096:
                            raise ValueError('服务商返回的模型目录过大，请使用已保存的模型。')
                token = reply.get('nextPageToken') if gemini else None
                if not token:
                    break
                if not isinstance(token, str) or len(token) > 4096 or token in tokens or len(tokens) >= 10:
                    raise ValueError('模型目录分页异常；可手动填写模型 ID。')
                tokens.add(token)
                url = endpoint + '?' + urlencode({'pageToken': token})
            result = sorted(models)
            if checking and result:
                self.model_checks.client.cache_models(target, identity, result)
            return {'models': result}
        if path in ('/api/codex/save', '/api/codex-cli/save'):
            mgr, _ = self._codex_target(data, force_cli=path.startswith('/api/codex-cli/'))
            return mgr.save_account(data.get('name', ''))
        if path in ('/api/codex/plan', '/api/codex-cli/plan'):
            mgr, _ = self._codex_target(data, force_cli=path.startswith('/api/codex-cli/'))
            return mgr.plan(data.get('kind'), data.get('id'), data.get('selection'))
        if path in ('/api/codex/activate', '/api/codex-cli/activate'):
            mgr, is_cli = self._codex_target(data, force_cli=path.startswith('/api/codex-cli/'))
            result = mgr.activate(data.get('plan_id'))
            if is_cli and data.get('enable_shim', True) is not False and not self.codex_cli_shim.status()['enabled']:
                shim_res = self.codex_cli_shim.configure(True)
                result = {**result, 'shim': shim_res['shim'], 'message': result['message'] + ' 已同步启用终端 codex 独立目录接管。'}
            return result
        if path in ('/api/codex/switch', '/api/codex-cli/switch'):
            mgr, is_cli = self._codex_target(data, force_cli=path.startswith('/api/codex-cli/'))
            with self.store.lock:
                plan = mgr.plan(data.get('kind'), data.get('id'))
                result = mgr.activate(plan['plan_id'])
                if is_cli and data.get('enable_shim', True) is not False and not self.codex_cli_shim.status()['enabled']:
                    shim_res = self.codex_cli_shim.configure(True)
                    result = {**result, 'shim': shim_res['shim'], 'message': result['message'] + ' 已同步启用终端 codex 独立目录接管。'}
                return result
        if path in ('/api/codex/login', '/api/codex-cli/login'):
            mgr, _ = self._codex_target(data, force_cli=path.startswith('/api/codex-cli/'))
            return mgr.login(data.get('name', ''))
        if path in ('/api/codex/login-finish', '/api/codex-cli/login-finish'):
            login_id = data.get('id')
            if login_id in self.codex_cli.logins and login_id not in self.codex.logins:
                return self.codex_cli.finish_login(login_id)
            mgr, _ = self._codex_target(data, force_cli=path.startswith('/api/codex-cli/'))
            return mgr.finish_login(login_id)
        if path == '/api/codex-cli/shim':
            if not isinstance(data.get('enable'), bool):
                raise ValueError('终端 codex 接管开关必须是布尔值。')
            return self.codex_cli_shim.configure(data['enable'])
        if path == '/api/codex-cli/open-terminal':
            return self.codex_cli_shim.launch_terminal(data.get('cwd') or None)
        if path == '/api/antigravity/save':
            return self.antigravity.save_account(data.get('name', ''))
        if path == '/api/antigravity/last-request':
            provider = find_provider(self.store.read(), data.get('id'), 'antigravity')
            models = model_list(provider['model'], provider.get('extra_models', []))
            return {'event': self.telemetry.latest_model_proxy_event(provider['id'], models)}
        if path == '/api/antigravity/switch':
            return self.antigravity.switch_account(data.get('id'))
        if path == '/api/antigravity/configure':
            return self.antigravity.configure_desktop(data.get('mode'), **{k: data[k] for k in ('provider_id', 'executable') if k in data})
        if path == '/api/antigravity/launch':
            return self.antigravity.launch(**{k: data[k] for k in ('mode', 'account_id', 'provider_id', 'executable', 'surface') if k in data})
        if path in ('/api/antigravity-cli/switch', '/api/claude/switch', '/api/dsh/switch'):
            client = path.split('/')[2]
            manager = self.antigravity.cli if client == 'antigravity-cli' else self.claude if client == 'claude' else self.dsh
            return manager.switch(data.get('mode'), data.get('provider_id'))
        if path == '/api/antigravity-cli/launch':
            return self.antigravity.cli.launch(data.get('executable') or None, effort=data.get('effort'))
        if path == '/api/antigravity-cli/shim':
            return self.antigravity.cli.configure_shim(data.get('enable'))
        if path == '/api/sites/save':
            return self.checkin.save_site(data)
        if path == '/api/sites/delete':
            return self.checkin.delete_site(data.get('id'), browser_sessions=self.browser_sessions)
        if path == '/api/sites/balance':
            return site_balance(self.store, data.get('id'), self.allow_local, cancel_event=self.stop)
        if path in ('/api/sites/browser-login', '/api/sites/chrome-login'):
            self.browser_sessions.origin = self.origin
            pending = self.browser_sessions.start(data.get('id'), profile=path == '/api/sites/chrome-login')
            try:
                self._open_browser_connect(pending['url'])
            except (OSError, ValueError):
                self.browser_sessions.cancel(pending['id'])
                raise ValueError('无法打开已安装的 Chrome，请检查浏览器安装后重试。') from None
            return {key: value for key, value in pending.items() if key != 'url'}
        if path == '/api/sites/browser-login-cancel':
            return self.browser_sessions.cancel(data.get('id'))
        if path == '/api/sites/login':
            pending = self.checkin.agentrouter.start_login(data.get('id'))
            self.browser_sessions.clear_after_start(data.get('id'))
            return pending
        if path == '/api/sites/login-finish':
            return self.checkin.agentrouter.finish_login(data.get('id'))
        if path == '/api/sites/login-cancel':
            return self.checkin.agentrouter.cancel_login(data.get('id'))
        if path == '/api/checkin/run':
            return self.checkin.run(data.get('id'), data.get('all') is True)
        if path == '/api/settings/save':
            return self.save_settings(data)
        if path == '/api/usage/sync':
            return self.history.request()
        if path == '/api/usage/import':
            if data.get('source') == 'antigravity':
                path = Path(data.get('path') or self.history.gemini_home)
                return self.telemetry.import_antigravity(path)
            if data.get('source') not in (None, 'codex'):
                raise ValueError('未知日志来源。')
            if not data.get('path'):
                self.history.request()
                return {'message': '已请求同步本机默认会话目录。可在调用明细中查看进度。'}
            return self.telemetry.import_codex(Path(data['path']), stop=self.stop)
        if path == '/api/backups/restore':
            bid = data.get('id')
            item = find_item(self.store, 'backups', bid)
            payload = self.store.load_backup(bid)
            if item['kind'] == 'codex':
                return self.codex.restore_backup(payload)
            if item['kind'] == 'codex-cli':
                return self.codex_cli.restore_backup(payload)
            if item['kind'] == 'codex-cli-shim':
                return self.codex_cli_shim.restore_backup(payload)
            if item['kind'] == 'antigravity-credential':
                return self.antigravity.restore_backup(payload)
            if item['kind'] == 'antigravity-desktop-config':
                return self.antigravity.restore_desktop_backup(payload)
            if item['kind'] == 'antigravity-cli-shim':
                return self.antigravity.cli.configure_shim(payload.get('enabled'))
            if item['kind'] == 'antigravity-cli-config':
                return self.antigravity.cli.restore(payload)
            if item['kind'] == 'claude-config':
                return self.claude.restore(payload)
            if item['kind'] == 'dsh-config':
                return self.dsh.restore(payload)
            if item['kind'] in ('codex-mcp', 'codex-cli-mcp', 'antigravity-mcp', 'antigravity-cli-mcp', 'devin-mcp'):
                return self.mcp.restore_backup(item['kind'], payload)
            raise ValueError('该备份类型暂不支持自动恢复。')
        if path == '/api/subagents/pool/update':
            return self.subagents.update_pool_node(data)
        if path == '/api/subagents/pool/group':
            return self.subagents.save_provider_group(data)
        if path == '/api/subagents/pool/batch-enable':
            return self.subagents.batch_enable_pool_nodes(data)
        if path == '/api/subagents/domains/save':
            return self.subagents.save_domain_policy(data)
        if path == '/api/subagents/domains/delete':
            return self.subagents.delete_domain_policy(str(data.get('domain') or ''))
        if path == '/api/subagents/endpoints/save':
            return self.subagents.save_endpoint(data)
        if path == '/api/subagents/endpoints/delete':
            return self.subagents.delete_endpoint(data.get('id'))
        if path == '/api/subagents/pool/reset-cooldown':
            return self.subagents.clear_cooldown(str(data.get('node_id') or ''))
        if path == '/api/subagents/pool/models':
            return self.subagents.fetch_node_models(str(data.get('node_id') or ''))
        if path == '/api/subagents/spawn':
            run = self.subagents.spawn(
                title=data.get('title', ''),
                prompt=data.get('prompt', ''),
                role=data.get('role', 'Worker'),
                node_id=data.get('node_id') or None,
                model=data.get('model') or None,
                effort=data.get('effort'),
                tags=data.get('tags'),
                task_category=data.get('task_category') or None,
                exclude_domains=data.get('exclude_domains'),
                allowed_domains=data.get('allowed_domains'),
                skills=data.get('skills'),
                permission_mode=data.get('permission_mode'),
                workspace_dir=data.get('workspace_dir') or None,
                parent_id=data.get('parent_id') or None,
                client_source='ui',
                max_turns=data.get('max_turns') or 10,
                timeout_seconds=data.get('timeout_seconds') or 180,
                allow_failover=data.get('allow_failover'),
                output_isolation=data.get('output_isolation'),
                baseline_assumptions=data.get('baseline_assumptions'),
                allowed_paths=data.get('allowed_paths'),
                verification_commands=data.get('verification_commands'),
                verify_timeout_seconds=data.get('verify_timeout_seconds'),
                auto_repair_format=data.get('auto_repair_format', True),
            )
            return {'run': run, 'message': f'已派发任务「{run["title"]}」至 {run["provider_name"]}。'}
        if path == '/api/subagents/cancel':
            return {'run': self.subagents.cancel(str(data.get('id') or '')), 'message': '已请求中止该 Subagent 任务。'}
        if path == '/api/subagents/delete':
            return self.subagents.delete_run(str(data.get('id') or ''))
        if path == '/api/subagents/retry':
            if self.subagents.get_run(str(data.get('id') or ''), include_steps=False).get('pipeline_id'):
                raise ValueError('科研子任务由主 Agent 统一处理重试。')
            return self.subagents.retry_run(str(data.get('id') or ''))
        if path == '/api/subagents/settings/save':
            return self.subagents.save_settings(data)
        if path == '/api/subagents/clear-finished':
            return self.subagents.clear_finished_runs()
        if path == '/api/subagents/pipelines/template/save':
            return self.subagents.pipelines.save_template(data)
        if path == '/api/subagents/pipelines/template/delete':
            return self.subagents.pipelines.delete_template(str(data.get('id') or ''))
        if path in ('/api/subagents/pipelines/start', '/api/subagents/pipelines/resume'):
            raise ValueError('科研流水线仅由主 Agent 通过 MCP 启动和接续。')
        if path == '/api/subagents/research/settings':
            return self.subagents.pipelines.research.configure(data)
        if path == '/api/subagents/research/project':
            deleted = data.get('deleted')
            self.subagents.pipelines.research.set_project_deleted(str(data.get('project_id') or ''), deleted)
            return {'research_pipelines': self.subagents.pipelines.snapshot(),
                    'message': '已移至「已删除项目」。' if deleted else '项目已恢复。'}
        if path == '/api/subagents/research/stop':
            self.subagents.pipelines.research.update({'task_id': data.get('task_id')}, 'ui', emergency=True)
            return {'research_pipelines': self.subagents.pipelines.snapshot(), 'message': '已停止派工并请求中止关联流水线。'}
        if path == '/api/subagents/pipelines/cancel':
            pipe = self.subagents.pipelines.cancel_pipeline(str(data.get('id') or ''))
            return {'pipeline': pipe, 'research_pipelines': self.subagents.pipelines.snapshot(), 'message': '已请求中止该科研流水线。'}
        if path == '/api/subagents/pipelines/delete':
            res = self.subagents.pipelines.delete_pipeline(str(data.get('id') or ''))
            return {**res, 'research_pipelines': self.subagents.pipelines.snapshot()}
        if path == '/api/subagents/pipelines/clear-finished':
            res = self.subagents.pipelines.clear_finished_pipelines()
            return {**res, 'research_pipelines': self.subagents.pipelines.snapshot()}
        if path == '/api/subagents/mcp/configure':
            client = str(data.get('client') or '').strip()
            enable = bool(data.get('enable', True))
            if client in ('codex', 'codex_cli'):
                return self.mcp.configure_codex(enable, target=client)
            if client in ('antigravity', 'antigravity_cli'):
                return self.mcp.configure_antigravity(enable, cli=client == 'antigravity_cli')
            if client == 'devin':
                return self.mcp.configure_devin(enable)
            raise ValueError('请选择 Codex App、Codex CLI、Antigravity 或 Devin 客户端。')
        if path == '/api/subagents/mcp/rotate-key':
            return self.mcp.rotate_key()
        raise ValueError('未知操作。')

    @staticmethod
    def _due_checkin_dates(state, current):
        cfg = state['settings']
        if not cfg['checkin_enabled'] or current.strftime('%H:%M') < cfg['checkin_time']:
            return None
        day = current.date().isoformat()
        days = state.get('scheduler_attempt', [])
        if isinstance(days, str):
            # Older versions recorded one attempt as "Area/City:YYYY-MM-DD".
            days = [days.rsplit(':', 1)[-1]]
        if day in days:
            return None
        # Keep recent dates so changing Windows timezones cannot repeat yesterday's attempt.
        return [*days[-2:], day]

    def _run_due_checkins(self):
        current = local_now()
        if self._due_checkin_dates(self.store.read(), current) is None:
            return

        def claim():
            # Called with the check-in lock held, before any request is sent.
            with self.store.lock:
                days = self._due_checkin_dates(self.store.read(), current)
                if days is None:
                    return False
                self.store.update(lambda s: s.__setitem__('scheduler_attempt', days))
                return True

        self.checkin.run(all_sites=True, start_if=claim)

    def start_scheduler(self):
        with self.store.lock:
            settings = self.store.read()['settings'].get('network_monitor')
            if settings is not None:
                try:
                    self.network_monitor.configure(**settings)
                except (TypeError, ValueError):
                    self.network_settings_error = '已保存的宽带重拨设置无效。请重新选择连接和检测间隔并保存。'
        self.history.start()

        def loop():
            while not self.stop.wait(20):
                try:
                    self._run_due_checkins()
                except Exception:
                    continue
        self.scheduler_thread = threading.Thread(target=loop, daemon=True, name='checkin-scheduler')
        self.scheduler_thread.start()

    @staticmethod
    def _open_browser_connect(url):
        roots = [os.environ.get('PROGRAMFILES', ''), os.environ.get('PROGRAMFILES(X86)', ''),
                 os.environ.get('LOCALAPPDATA', '')]
        for root in roots:
            if not root:
                continue
            executable = Path(root) / 'Google' / 'Chrome' / 'Application' / 'chrome.exe'
            if executable.is_file():
                subprocess.Popen([str(executable), url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                 creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0)
                return
        raise ValueError('找不到已安装的 Chrome。')

    def _notify_desktop(self, title: str, message: str):
        callback = self.desktop_notify
        if callable(callback):
            try:
                callback(title, message)
            except Exception:
                pass

    def close(self):
        with self.store.lock:
            self.stop.set()
        self.model_checks.close()
        try:
            self.network_monitor.close()
            self.browser_sessions.close()
            self.subagents.close()
        finally:
            try:
                self.checkin.close()
            finally:
                self.history.close()
        if self.scheduler_thread and self.scheduler_thread is not threading.current_thread():
            self.scheduler_thread.join(timeout=5)


def handler_class(app):
    browser_session_paths = {'/api/sites/browser-import', '/api/sites/browser-verify'}

    class Handler(BaseHTTPRequestHandler):
        protocol_version = 'HTTP/1.1'
        server_version = 'AgentSwitch'

        def log_message(self, *args):
            pass  # Never log URLs, headers, bodies, OAuth or query strings.

        def _host_ok(self):
            return self.headers.get('Host') == urlsplit(app.origin).netloc

        def _authorized(self):
            supplied = self.headers.get('X-Agent-Switch-Token', '')
            return hmac.compare_digest(supplied.encode(), app.token.encode())

        def _origin_ok(self):
            return self.headers.get('Origin') in (None, app.origin)

        def _mcp_origin_ok(self):
            origins = self.headers.get_all('Origin')
            if not origins or origins == [app.origin]:
                return True
            if len(origins) != 1:
                return False
            desktop_origin = re.fullmatch(r'([a-zA-Z][a-zA-Z0-9+.-]*)://[^\s,]*', origins[0])
            return bool(desktop_origin and desktop_origin[1].lower() not in ('http', 'https'))

        def json(self, status, value):
            if status >= 400:
                drain_rejected_body(self)
            payload = json.dumps(value, ensure_ascii=False, allow_nan=False).encode()
            self.send_response(status)
            self.send_header('Content-Type', 'application/json; charset=utf-8')
            self.send_header('Content-Length', str(len(payload)))
            self.send_header('Cache-Control', 'no-store')
            self.send_header('X-Content-Type-Options', 'nosniff')
            if self.headers.get('Origin') == EXTENSION_ORIGIN and urlsplit(self.path).path in browser_session_paths:
                self.send_header('Access-Control-Allow-Origin', EXTENSION_ORIGIN)
                self.send_header('Vary', 'Origin')
            self.send_header('Connection', 'close')
            self.end_headers()
            self.close_connection = True
            self.wfile.write(payload)
            self.wfile.flush()

        def _route(self):
            path = urlsplit(self.path).path
            if path in browser_session_paths and self.command == 'POST':
                self._browser_session(path)
                return
            if not self._host_ok():
                self.json(403, {'error': '仅允许本机同源访问。'})
                return
            mcp_match = re.fullmatch(r'/mcp/([A-Za-z0-9_-]{16,128})/?', path)
            if mcp_match:
                if not self._mcp_origin_ok():
                    self.json(403, {'error': '不允许跨站网页访问 MCP 接口。'})
                    return
                app.mcp.handle_http(self, mcp_match.group(1))
                return
            if not self._origin_ok():
                self.json(403, {'error': '仅允许本机同源访问。'})
                return
            path = urlsplit(self.path).path
            match = re.fullmatch(r'/(proxy|aggregate)/([a-f0-9]{32})(/.*)', path)
            if match:
                suffix = match.group(3) + ('?' + urlsplit(self.path).query if urlsplit(self.path).query else '')
                app.proxy.handle(self, match.group(2), suffix, aggregate=match.group(1) == 'aggregate')
                return
            if path.startswith('/api/'):
                if not self._authorized():
                    self.json(401, {'error': '管理会话已失效，请使用启动时打开的管理页面。'})
                    return
                if self.command == 'GET':
                    if path == '/api/state':
                        self.json(200, app.state())
                    elif path == '/api/model-checks':
                        self.json(200, app.model_checks.snapshot())
                    elif path == '/api/model-checks/progress':
                        self.json(200, app.model_checks.progress())
                    elif path == '/api/model-checks/routes':
                        self.json(200, dict(app.model_checks.routes(), targets=app.model_checks.client.targets()))
                    elif path == '/api/network-monitor':
                        self.json(200, app.network_status())
                    elif path == '/api/usage/events':
                        self.json(200, app.telemetry.search_events(urlsplit(self.path).query, provider_map=app._provider_name_map()))
                    elif path == '/api/backups':
                        self.json(200, {'backups': list(reversed(app.store.read()['backups']))})
                    elif path == '/api/subagents/state':
                        self.json(200, {**app.subagents.snapshot(), 'mcp': app.mcp.integration_status()})
                    elif path == '/api/subagents/run':
                        rid = parse_qs(urlsplit(self.path).query).get('id', [''])[0]
                        self.json(200, {'run': app.subagents.get_run(rid, include_steps=True)})
                    elif path == '/api/subagents/research/task':
                        task_id = parse_qs(urlsplit(self.path).query).get('id', [''])[0]
                        self.json(200, app.subagents.pipelines.research.status({'task_id': task_id}))
                    elif path == '/api/subagents/pipeline':
                        pid = parse_qs(urlsplit(self.path).query).get('id', [''])[0]
                        self.json(200, {'pipeline': app.subagents.pipelines.get_pipeline(pid)})
                    elif path == '/api/subagents/stream':
                        self._subagent_stream()
                    else:
                        self.json(404, {'error': '接口不存在。'})
                    return
                if self.command == 'POST':
                    if self.headers.get('Transfer-Encoding'):
                        self.json(400, {'error': '管理请求不支持分块请求体。'})
                        return
                    try:
                        length = int(self.headers.get('Content-Length', '0'))
                    except ValueError:
                        length = -1
                    limit = 8 * 1024 * 1024 if path == '/api/model-checks/batch' else 1024 * 1024
                    if not 0 < length <= limit:
                        self.json(413, {'error': '请求体大小无效。'})
                        return
                    if self.headers.get_content_type() != 'application/json':
                        self.json(415, {'error': '请求必须使用 JSON。'})
                        return
                    raw = self.rfile.read(length)
                    self._agent_switch_body_read = len(raw)
                    if len(raw) != length:
                        raise ValueError('请求体未完整接收。')
                    data = json.loads(raw)
                    if not isinstance(data, dict):
                        raise ValueError('请求必须是 JSON 对象。')
                    self.json(200, app.post(path, data))
                    return
            if self.command == 'GET' and path in (
                '/', '/index.html', '/app.js', '/model-checks.js', '/model-batch.js', '/model-checks.css',
                '/style.css', '/appearance.css', '/filters.css',
                '/scenery.svg', '/courier.svg', '/codex.png', '/antigravity.svg', '/devin.svg',
                '/browser-connect', '/browser-connect.js',
            ):
                filename = 'index.html' if path == '/' else 'browser-connect.html' if path == '/browser-connect' else path[1:]
                file = Path(__file__).parent.parent / 'web' / filename
                content = file.read_bytes()
                self.send_response(200)
                content_type = mimetypes.guess_type(filename)[0] or 'application/octet-stream'
                if filename.endswith(('.html', '.js', '.css')):
                    content_type += '; charset=utf-8'
                self.send_header('Content-Type', content_type)
                self.send_header('Content-Length', str(len(content)))
                self.send_header('Cache-Control', 'no-store')
                self.send_header('Content-Security-Policy', "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'")
                self.send_header('Referrer-Policy', 'no-referrer')
                self.send_header('X-Content-Type-Options', 'nosniff')
                self.end_headers()
                self.wfile.write(content)
                return
            self.json(404, {'error': '路径不存在。'})

        def _browser_session(self, path):
            if not self._host_ok() or self.headers.get('Origin') != EXTENSION_ORIGIN:
                self.json(403, {'error': '仅允许本机 Chrome 连接组件提交会话。'})
                return
            if self.headers.get('Transfer-Encoding'):
                self.json(400, {'error': '浏览器接入请求不支持分块请求体。'})
                return
            try:
                length = int(self.headers.get('Content-Length', '0'))
            except ValueError:
                length = -1
            if not 0 < length <= 512 * 1024 + 4096:
                self.json(413, {'error': '浏览器会话超过允许大小。'})
                return
            if self.headers.get_content_type() != 'application/json':
                self.json(415, {'error': '请求必须使用 JSON。'})
                return
            raw = self.rfile.read(length)
            self._agent_switch_body_read = len(raw)
            if len(raw) != length:
                raise ValueError('请求体未完整接收。')
            data = json.loads(raw)
            if not isinstance(data, dict):
                raise ValueError('请求必须是 JSON 对象。')
            operation = app.browser_sessions.verify if path == '/api/sites/browser-verify' else app.browser_sessions.accept
            self.json(200, operation(data))

        def _dispatch(self):
            self.connection.settimeout(30)
            try:
                self._route()
            except (ValueError, json.JSONDecodeError) as exc:
                # Only our own validation messages are returned. JSON parsers include no body excerpts.
                self.json(400, {'error': str(exc) if type(exc) is ValueError else 'JSON 格式无效。'})
            except (BrokenPipeError, ConnectionResetError, TimeoutError):
                self.close_connection = True
            except Exception:
                self.json(500, {'error': '本地操作未完成。请检查配置、文件权限及兼容性；未输出敏感诊断信息。'})

        def _subagent_stream(self):
            import queue as _queue
            try:
                sub_q = app.subagents.subscribe()
            except ValueError as exc:
                self.json(429, {'error': str(exc)})
                return
            self.connection.settimeout(15)
            self.send_response(200)
            self.send_header('Content-Type', 'text/event-stream; charset=utf-8')
            self.send_header('Cache-Control', 'no-store')
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.send_header('Connection', 'close')
            self.end_headers()
            self.close_connection = True
            try:
                initial = json.dumps({'type': 'snapshot', 'data': {**app.subagents.snapshot(), 'mcp': app.mcp.integration_status()}}, ensure_ascii=False).encode('utf-8')
                self.wfile.write(b'data: ' + initial + b'\n\n')
                self.wfile.flush()
                idle_ticks = 0
                while not app.stop.is_set():
                    try:
                        event = sub_q.get(timeout=5)
                        idle_ticks = 0
                    except _queue.Empty:
                        idle_ticks += 1
                        if idle_ticks >= 3:
                            idle_ticks = 0
                            self.wfile.write(b': keepalive\n\n')
                            self.wfile.flush()
                        continue
                    if event is None:
                        break
                    payload = json.dumps(event, ensure_ascii=False).encode('utf-8')
                    self.wfile.write(b'data: ' + payload + b'\n\n')
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, TimeoutError, OSError):
                pass
            finally:
                app.subagents.unsubscribe(sub_q)

        do_GET = _dispatch
        do_POST = _dispatch
        do_DELETE = _dispatch

        def do_OPTIONS(self):
            headers = {name.strip().lower() for name in self.headers.get('Access-Control-Request-Headers', '').split(',') if name.strip()}
            if (self._host_ok() and urlsplit(self.path).path in browser_session_paths
                    and self.headers.get('Origin') == EXTENSION_ORIGIN
                    and self.headers.get('Access-Control-Request-Method') == 'POST'
                    and headers <= {'content-type'}):
                self.send_response(204)
                self.send_header('Access-Control-Allow-Origin', EXTENSION_ORIGIN)
                self.send_header('Access-Control-Allow-Methods', 'POST')
                self.send_header('Access-Control-Allow-Headers', 'Content-Type')
                self.send_header('Vary', 'Origin')
                self.send_header('Content-Length', '0')
                self.end_headers()
                return
            self.json(403, {'error': '不允许跨站请求。'})
    return Handler


def make_server(app, port):
    server = ThreadingHTTPServer(('127.0.0.1', port), handler_class(app))
    server.daemon_threads = True
    return server
