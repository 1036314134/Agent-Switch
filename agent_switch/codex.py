"""Codex file-backed account snapshots and guarded config transactions."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import time
import tomllib
import uuid

from .aggregation import build_group, model_catalog, provider_routes
from .codex_cli_shim import default_cli_seed_config, sync_shared_codex_assets
from .codex_config import MODEL_FIELDS, official_defaults, patch_config, route_config
from .storage import atomic_write, decode_snapshot, file_snapshot, find_item, now_iso


def _identity(auth):
    tokens = (auth.get('tokens') or {}) if isinstance(auth, dict) else {}
    if not isinstance(tokens, dict):
        tokens = {}
    email = subject = None
    raw = tokens.get('id_token', '')
    try:
        part = raw.split('.')[1]
        payload = json.loads(base64.urlsafe_b64decode(part + '=' * (-len(part) % 4)))
        email = payload.get('email') if isinstance(payload.get('email'), str) else None
        subject = payload.get('sub') if isinstance(payload.get('sub'), str) else None
    except (ValueError, IndexError, TypeError, AttributeError):
        pass
    return {'email': email, 'subject': subject, 'account_id': tokens.get('account_id')}


def _same_login(a, b):
    if not a.get('account_id') or a.get('account_id') != b.get('account_id'):
        return False
    if a.get('subject') and b.get('subject'):
        return a['subject'] == b['subject']
    if a.get('email') and b.get('email'):
        return a['email'].casefold() == b['email'].casefold()
    return True


def _official(auth):
    return (isinstance(auth, dict) and isinstance(auth.get('tokens'), dict)
            and isinstance(auth['tokens'].get('account_id'), str) and bool(auth['tokens']['account_id'])
            and any(isinstance(auth['tokens'].get(k), str) and auth['tokens'][k] for k in ('refresh_token', 'access_token')))


def _digest(snapshot):
    return hashlib.sha256(json.dumps(snapshot, sort_keys=True).encode()).hexdigest()


class CodexManager:
    def __init__(self, store, proxy_origin, home=None, *, slot='codex', label='Codex', shared_home=None):
        self.store = store
        self.proxy_origin = proxy_origin.rstrip('/')
        self.slot = slot
        self.label = label
        self.proxy_setting_key = 'codex_proxy_enabled' if slot == 'codex' else 'codex_cli_proxy_enabled'
        self.aggregation_setting_key = 'codex_aggregation' if slot == 'codex' else 'codex_cli_aggregation'
        self.backup_kind = 'codex' if slot == 'codex' else 'codex-cli'
        self.shared_home = Path(shared_home).expanduser().resolve() if shared_home else None
        self.home = Path(home or os.environ.get('CODEX_HOME', Path.home() / '.codex')).expanduser().resolve()
        self.config = self.home / 'config.toml'
        self.auth = self.home / 'auth.json'
        self.plans = {}
        self.logins = {}

    def _config_text(self):
        return self.config.read_bytes().decode('utf-8-sig') if self.config.exists() else ''

    def _snapshot(self):
        return {'config': file_snapshot(self.config), 'auth': file_snapshot(self.auth)}

    def _current(self, state, config, auth):
        selector = config.get('model_provider') or 'openai'
        table = config.get('model_providers', {}).get(selector, {})
        url = str(table.get('base_url') or config.get('openai_base_url') or '').rstrip('/')
        if selector == 'openai' and not url:
            if _official(auth):
                identity = _identity(auth)
                for row in state['codex_accounts']:
                    if _same_login(identity, row):
                        return {'kind': 'official', 'id': row['id']}
            return None
        token = table.get('experimental_bearer_token')
        # Old configurations authenticated the selected route through auth.json.
        if not token and table.get('requires_openai_auth') and not _official(auth):
            token = auth.get('OPENAI_API_KEY')
        if not isinstance(token, str) or not token or not url:
            return None
        active = state['active'].get(self.slot) or {}
        if (active.get('kind') == 'aggregation'
                and url == f'{self.proxy_origin}/aggregate/{active["id"]}/v1'):
            saved = self.store.get_secret('aggregate:' + active['id']) or {}
            if hmac.compare_digest(token.encode(), saved.get('proxy_key', '').encode()):
                return {'kind': 'aggregation', 'id': active['id']}
        matches = []
        for row in state['providers']:
            if row.get('client') != 'codex' or row.get('protocol') != 'openai':
                continue
            proxied = url == self.proxy_origin + '/proxy/' + row['id'] + '/v1'
            if not proxied and url != str(row.get('base_url', '')).rstrip('/'):
                continue
            secrets = self.store.get_secret('provider:' + row['id']) or {}
            key = secrets.get('proxy_key' if proxied else 'api_key')
            if isinstance(key, str) and hmac.compare_digest(key.encode(), token.encode()):
                matches.append(row['id'])
        if matches:
            previous = (state['active'].get(self.slot) or {}).get('id')
            return {'kind': 'provider', 'id': previous if previous in matches else matches[0]}
        return None

    def _provider_auth(self, live, state, preserve):
        if live is None or not preserve:
            return None
        legacy = live.get('OPENAI_API_KEY')
        if legacy and not _official(live):
            for row in state['providers']:
                if row.get('client') == 'codex' and row.get('protocol') == 'openai':
                    saved = self.store.get_secret('provider:' + row['id']) or {}
                    if legacy in (saved.get('proxy_key'), saved.get('api_key')):
                        return None
        return live

    @staticmethod
    def _preserve_login():
        # Follow the installed CC Switch preference when both tools share this Codex home.
        try:
            settings = json.loads((Path.home() / '.cc-switch' / 'settings.json').read_text(encoding='utf-8-sig'))
            return settings.get('preserveCodexOfficialAuthOnSwitch', False) is True
        except (ValueError, OSError, AttributeError):
            return True

    def status(self):
        try:
            config = tomllib.loads(self._config_text())
            profiles = config.get('profiles', {})
            profile = profiles.get(config.get('profile'), {}) if isinstance(profiles, dict) else {}
            if isinstance(profile, dict):
                config.update({k: profile[k] for k in ('model_provider', 'model', 'model_reasoning_effort',
                                                       'openai_base_url') if k in profile})
            auth = json.loads(self.auth.read_text(encoding='utf-8-sig')) if self.auth.exists() else {}
            if not isinstance(auth, dict):
                raise ValueError()
            with self.store.lock:
                active = self._current(self.store.read(), config, auth)
            selector = config.get('model_provider') or 'openai'
            route = config.get('model_providers', {}).get(selector, {})
            url = str(route.get('base_url') or config.get('openai_base_url') or '').rstrip('/')
        except (ValueError, OSError, TypeError, AttributeError):
            return {'home': str(self.home), 'active': None, 'connection': 'unknown',
                    'error': '现有配置或凭据格式无法读取；切换已禁用。', 'warnings': []}
        custom = selector != 'openai' or bool(url)
        connection = 'official' if not custom else 'unknown'
        if active and active['kind'] == 'aggregation':
            connection = 'aggregation'
        elif active and active['kind'] == 'provider' and url == self.proxy_origin + '/proxy/' + active['id'] + '/v1':
            connection = 'proxy'
        elif custom and url.startswith('https://'):
            connection = 'direct'
        mode = 'api' if custom else 'official' if _official(auth) else 'api' if auth.get('OPENAI_API_KEY') else 'unknown'
        return {'home': str(self.home), 'auth_mode': mode, 'model': config.get('model'),
                'effort': config.get('model_reasoning_effort'), 'provider': config.get('model_provider', 'openai'),
                'active': active, 'connection': connection, 'credential_store': config.get('cli_auth_credentials_store', 'file'),
                'has_auth': self.auth.exists(), 'email': _identity(auth)['email'],
                'warnings': ['切换仅作用于此 CODEX_HOME 的文件凭据；已打开客户端需重启，新会话生效。',
                             '项目配置、命令行和会话内设置可以覆盖默认模型与思考强度。']}

    def _save_auth(self, name, auth):
        name = str(name).strip()
        if not name or len(name) > 80:
            raise ValueError('请输入 1–80 字符的账号名称。')
        if not _official(auth):
            raise ValueError('未发现可保存的官方文件登录态。请使用“登录新账号”，或先通过 Codex 官方登录。')
        identity = _identity(auth)
        state = self.store.read()
        match = next((a for a in state['codex_accounts'] if a['name'] == name), None)
        if match and match.get('account_id') and not _same_login(match, identity):
            raise ValueError('此名称已属于另一账号，请换一个名称。')
        item = {'id': match['id'] if match else uuid.uuid4().hex, 'name': name, **identity, 'saved_at': now_iso()}
        self.store.put_secret('codex:' + item['id'], auth)
        def update(s):
            s['codex_accounts'] = [a for a in s['codex_accounts'] if a['id'] != item['id']] + [item]
        self.store.update(update)
        return {'account': item, 'message': '官方账号已加密保存。'}

    def save_account(self, name):
        if not self.auth.exists():
            raise ValueError('没有 auth.json 文件登录态。系统凭据库中的登录请通过独立登录重新保存。')
        config = tomllib.loads(self._config_text())
        if config.get('cli_auth_credentials_store') == 'keyring':
            raise ValueError('当前使用系统凭据库；文件可能过期。请使用“登录新账号”保存可验证的独立登录态。')
        with self.store.lock:
            result = self._save_auth(name, json.loads(self.auth.read_text(encoding='utf-8-sig')))
            if config.get('model_provider', 'openai') == 'openai' and not config.get('openai_base_url'):
                self.store.put_secret('codex:defaults:' + result['account']['id'], official_defaults(config))
            return result

    def _settings_for_switch(self, state):
        return {'proxy': state['settings'].get(self.proxy_setting_key) is True,
                'preserve': self._preserve_login()}

    def plan(self, kind, item_id, selection=None):
        with self.store.lock:
            snapshot = self._snapshot()
            raw_config = decode_snapshot(snapshot['config']) if snapshot['config'] else b''
            text = (raw_config.decode('utf-8-sig')
                    if snapshot['config'] or self.slot == 'codex'
                    else default_cli_seed_config(self.shared_home))
            config = tomllib.loads(text)
            live_auth = json.loads(decode_snapshot(snapshot['auth']).decode('utf-8-sig')) if snapshot['auth'] else None
            if live_auth is not None and not isinstance(live_auth, dict):
                raise ValueError('Codex auth.json 格式无效，请检查后重试。')
            state = self.store.read()
            settings = self._settings_for_switch(state)
            credential_store = config.get('cli_auth_credentials_store', 'file')
            if kind == 'official' and credential_store not in ('auto', 'file'):
                raise ValueError('此配置使用系统凭据库或临时登录。请在 Codex 中选择文件凭据后再切换。')
            route = None
            defaults = {}
            group = None
            catalog = None
            proxied = kind == 'aggregation' or (kind == 'provider' and settings['proxy'])
            if kind == 'official':
                item = find_item(self.store, 'codex_accounts', item_id)
                secret = self.store.get_secret('codex:' + item_id)
                if not _official(secret):
                    raise ValueError('已保存账号不是有效的官方登录态。')
                auth = live_auth if _official(live_auth) and _same_login(_identity(live_auth), _identity(secret)) else secret
                workspace = config.get('forced_chatgpt_workspace_id')
                if workspace and _identity(auth).get('account_id') != workspace:
                    raise ValueError('目标账号不匹配配置中限制的工作区。')
                if config.get('forced_login_method') not in (None, 'chatgpt'):
                    raise ValueError('当前 forced_login_method 与官方登录方式冲突。')
                on_official = config.get('model_provider', 'openai') == 'openai' and not config.get('openai_base_url')
                defaults = (self.store.get_secret('codex:defaults:' + item_id)
                            or self.store.get_secret('codex:official_defaults') or {})
                if on_official and auth is live_auth:
                    defaults = official_defaults(config)
            elif kind in ('provider', 'aggregation'):
                if kind == 'aggregation':
                    item_id = uuid.uuid4().hex
                    group = build_group(state, selection, item_id)
                provider_id = group['default_id'] if group else item_id
                item = find_item(self.store, 'providers', provider_id)
                if item.get('client') != 'codex' or item['protocol'] != 'openai':
                    raise ValueError('请选择属于 Codex 的 OpenAI Responses 服务商。')
                secret = self.store.get_secret('provider:' + provider_id) or {}
                key = secret.get('proxy_key' if proxied else 'api_key')
                if not key or not secret.get('api_key'):
                    raise ValueError('该服务商尚未保存有效的 API 密钥。')
                if not item.get('model') or not item.get('base_url'):
                    raise ValueError('请先为服务商填写模型 ID 和上游地址。')
                auth = self._provider_auth(live_auth, state, settings['preserve'] or proxied)
                login_on_disk = bool(_official(auth) or (auth and auth.get('OPENAI_API_KEY')))
                if credential_store != 'file':
                    login_on_disk = (settings['preserve'] or proxied) and credential_store != 'ephemeral'
                if auth is not None and config.get('forced_login_method') == 'api' and _official(auth):
                    raise ValueError('当前 forced_login_method 与保留的官方登录方式冲突。')
                if config.get('forced_login_method') == 'chatgpt' and not _official(auth):
                    raise ValueError('当前配置要求保留 ChatGPT 登录，目标缺少官方文件登录态。')
                defaults = {'model': item['model'], 'model_reasoning_effort': item.get('effort') or None}
                if proxied:
                    catalog = model_catalog(group['routes'] if group else provider_routes(item))
                    catalog_name = item_id if group else 'provider-' + _digest(catalog)
                    catalog_path = self.store.root / 'catalogs' / (catalog_name + '.json')
                    defaults['model_catalog_json'] = str(catalog_path)
                    if group or len(catalog['models']) > 1:
                        # Each selected model takes its reasoning default from the catalog.
                        defaults['model_reasoning_effort'] = None
                base_url = (self.proxy_origin + '/proxy/' + item_id + '/v1') if proxied else item['base_url']
                if group:
                    base_url = f'{self.proxy_origin}/aggregate/{item_id}/v1'
                    key = secrets.token_urlsafe(32)
                route = {'name': 'custom', 'base_url': base_url,
                         'wire_api': 'responses', 'experimental_bearer_token': key,
                         'requires_openai_auth': login_on_disk}
                if proxied:
                    route['supports_websockets'] = False
            else:
                raise ValueError('未知切换类型。')
            values = {k: defaults.get(k) for k in MODEL_FIELDS}
            values.update({k: None for k in ('openai_base_url', 'base_url', 'wire_api',
                                             'experimental_bearer_token', 'disable_response_storage')})
            values['model_provider'] = 'custom' if route else None
            patched = route_config(text, values, defaults, route, self.proxy_origin)
            if catalog:
                profile = config.get('profiles', {}).get(config.get('profile'), {})
                if any(key in profile for key in ('model_catalog_json', 'model')):
                    raise ValueError('当前 Codex profile 覆盖模型或模型目录，请先调整该 profile。')
            auth_action = 'keep' if auth is live_auth or auth == live_auth else 'write' if auth is not None else 'remove'
            plan_id = uuid.uuid4().hex
            self.plans = {pid: p for pid, p in self.plans.items() if time.monotonic() - p['created'] <= 300}
            self.plans[plan_id] = {'created': time.monotonic(), 'snapshot': snapshot,
                                   'expected': _digest(snapshot), 'config': patched, 'auth': auth, 'auth_action': auth_action,
                                   'kind': kind, 'id': item_id, 'settings': settings,
                                   'target_version': _digest({'item': item, 'secret': secret})}
            if catalog:
                self.plans[plan_id].update(catalog=catalog, catalog_path=catalog_path)
            if group:
                self.plans[plan_id].update(group=group, group_key=key)
            warnings = ['执行时先加密备份配置及凭据，可在设置中恢复。',
                        '已打开的客户端可能仍使用旧配置。切换后请重启需要使用新账号的客户端。']
            if proxied:
                warnings.append('本次使用本地代理，需要 Agent Switch 保持运行。')
            if catalog:
                warnings.append('模型列表在客户端启动时读取。桌面版请完全退出并重开，CLI 使用托管守护进程时需重启该进程。')
            if auth_action == 'remove':
                warnings.append('将清除 auth.json 中的旧登录文件，原文件包含在加密备份内。')
            fields = ('model_provider', 'model', 'model_reasoning_effort')
            return {'plan_id': plan_id, 'summary': f'启用 {self.label} 模型聚合' if group else f'切换 {self.label} 到 {item["name"]}', 'proxy_enabled': proxied,
                    'models': list(group['routes'].values()) if group else [],
                    'changes': [{'key': k, 'before': config.get(k), 'after': values[k]} for k in fields],
                    'files': [str(self.config)] + ([str(catalog_path)] if catalog else []) + ([str(self.auth)] if auth_action != 'keep' else []),
                    'warnings': warnings}

    def _restore_files(self, snapshot, *, restore_auth=True):
        for path, key in ((self.config, 'config'), (self.auth, 'auth')):
            if key == 'auth' and not restore_auth:
                continue
            data = decode_snapshot(snapshot.get(key))
            if data is not None:
                atomic_write(path, data)
            elif path.exists():
                path.unlink()  # Explicit runtime restore, encrypted backup retained.

    def activate(self, plan_id):
        with self.store.lock:
            plan = self.plans.get(plan_id)
            if not plan or time.monotonic() - plan['created'] > 300:
                raise ValueError('切换预览已过期，请重新预览。')
            if _digest(self._snapshot()) != plan['expected']:
                raise ValueError('Codex 配置在预览后发生了变化；未写入，请重新预览。')
            collection = 'codex_accounts' if plan['kind'] == 'official' else 'providers'
            state = self.store.read()
            group = plan.get('group')
            if group and build_group(state, group, plan['id']) != group:
                raise ValueError('聚合成员或模型已改变，请重新预览。')
            target_id = group['default_id'] if group else plan['id']
            item = find_item(self.store, collection, target_id)
            secret = self.store.get_secret(('codex:' if plan['kind'] == 'official' else 'provider:') + target_id)
            if (_digest({'item': item, 'secret': secret}) != plan['target_version']
                    or self._settings_for_switch(state) != plan['settings']):
                raise ValueError('目标账号、服务商或代理设置已改变，请重新预览。')
            snapshot = plan['snapshot']
            backup = self.store.backup(self.backup_kind, {'home': str(self.home), 'slot': self.slot, **snapshot, 'active': state['active'].get(self.slot)})
            if snapshot['auth']:
                outgoing = json.loads(decode_snapshot(snapshot['auth']).decode('utf-8-sig'))
                if _official(outgoing):
                    config = tomllib.loads(self._config_text())
                    on_official = config.get('model_provider', 'openai') == 'openai' and not config.get('openai_base_url')
                    for account in state['codex_accounts']:
                        saved = self.store.get_secret('codex:' + account['id'])
                        if _official(saved) and _same_login(_identity(outgoing), _identity(saved)):
                            self.store.put_secret('codex:' + account['id'], outgoing)
                            if on_official:
                                self.store.put_secret('codex:defaults:' + account['id'], official_defaults(config))
            if _digest(self._snapshot()) != plan['expected']:
                raise ValueError('Codex 文件在备份期间发生了变化，请重新预览。')
            try:
                if self.shared_home is not None:
                    sync_shared_codex_assets(self.shared_home, self.home)
                else:
                    self.home.mkdir(parents=True, exist_ok=True)
                if plan.get('catalog'):
                    # Catalogs are immutable so a backup restores its exact model list.
                    atomic_write(plan['catalog_path'], json.dumps(plan['catalog'], ensure_ascii=False).encode())
                if group:
                    self.store.put_secret('aggregate:' + plan['id'], {'proxy_key': plan['group_key']})
                if plan['auth_action'] == 'write':
                    atomic_write(self.auth, json.dumps(plan['auth'], indent=2).encode())
                elif plan['auth_action'] == 'remove':
                    self.auth.unlink(missing_ok=True)
                atomic_write(self.config, plan['config'].encode('utf-8'))
                def save_active(s):
                    s['active'][self.slot] = group or {'kind': plan['kind'], 'id': plan['id']}
                    if group:
                        s['settings'][self.aggregation_setting_key] = {k: group[k] for k in ('members', 'default_id')}
                self.store.update(save_active)
            except Exception:
                self._restore_files(snapshot, restore_auth=plan['auth_action'] != 'keep')
                raise
            self.plans.pop(plan_id, None)
            message = f'模型聚合已启用。请彻底重启 {self.label} 以加载模型列表。' if group else f'{self.label} 切换完成。请重启目标客户端或新建会话。'
            return {'backup_id': backup, 'restart_required': True, 'message': message}

    def restore_backup(self, payload):
        if Path(payload.get('home', '')).resolve() != self.home:
            raise ValueError('备份所属 CODEX_HOME 与当前不一致，未恢复。')
        with self.store.lock:
            if payload.get('config'):
                try:
                    config = tomllib.loads(decode_snapshot(payload['config']).decode('utf-8-sig'))
                    table = config.get('model_providers', {}).get(config.get('model_provider'), {})
                except (ValueError, AttributeError, TypeError):
                    table = {}
                if isinstance(table, dict):
                    self.store.check_backup_relay(table.get('base_url'), payload.get('active'), client='codex')
            current = self._snapshot()
            backup = self.store.backup(self.backup_kind, {'home': str(self.home), 'slot': self.slot, **current, 'active': self.store.read()['active'].get(self.slot)})
            try:
                self._restore_files(payload)
                self.store.update(lambda s: s['active'].__setitem__(self.slot, payload.get('active')))
            except Exception:
                self._restore_files(current)
                raise
            return {'backup_id': backup, 'message': '已恢复备份；请重启目标客户端。'}

    def login(self, name):
        name = str(name).strip()
        if not name or len(name) > 80:
            raise ValueError('请输入账号名称。')
        executable = shutil.which('codex.exe') or shutil.which('codex.cmd') or shutil.which('codex')
        if not executable:
            raise ValueError('未找到 Codex CLI。请先安装官方 CLI 并加入 PATH。')
        if len([x for x in self.logins.values() if x['process'].poll() is None]) >= 1:
            raise ValueError('已有官方登录等待完成，请先完成该登录。')
        login_id = uuid.uuid4().hex
        home = self.store.root / 'login' / login_id
        home.mkdir(parents=True, exist_ok=True)
        atomic_write(home / 'config.toml', b'cli_auth_credentials_store = "file"\n')
        env = os.environ.copy()
        env['CODEX_HOME'] = str(home)
        for key in ('OPENAI_API_KEY', 'OPENAI_BASE_URL', 'OPENAI_ORG_ID'):
            env.pop(key, None)
        # No key or OAuth result in command arguments or terminal logs.
        process = subprocess.Popen([executable, 'login'], env=env, stdin=subprocess.DEVNULL,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                   creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0)
        self.logins[login_id] = {'name': name, 'home': home, 'process': process, 'started': time.monotonic()}
        return {'id': login_id, 'message': '已启动官方浏览器登录。完成授权后点击“完成登录”；当前 Codex 登录不受影响。'}

    def finish_login(self, login_id):
        entry = self.logins.get(login_id)
        if not entry:
            raise ValueError('登录任务不存在。服务重启后请重新发起登录。')
        auth = entry['home'] / 'auth.json'
        if not auth.exists():
            if entry['process'].poll() is None:
                raise ValueError('官方登录尚未完成，请在浏览器完成授权。')
            raise ValueError('官方登录未生成凭据；请检查 CLI、网络及浏览器授权后重试。')
        result = self._save_auth(entry['name'], json.loads(auth.read_text(encoding='utf-8-sig')))
        # The encrypted account now owns this task-created intermediate credential.
        auth.unlink()
        self.logins.pop(login_id, None)
        return result
