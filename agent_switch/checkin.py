"""Site-specific, verifiable daily check-in with encrypted credentials."""
from __future__ import annotations

from contextlib import nullcontext
from datetime import datetime, timezone, timedelta
import hashlib
import json
import math
from pathlib import Path
import re
import shutil
import threading
import urllib.request
import uuid
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from . import chatflows
from . import anyrouter
from .agentrouter import AgentRouterManager, ORIGIN as AGENTROUTER_ORIGIN, PROVIDERS as AGENTROUTER_PROVIDERS
from .network import NoRedirect, json_request, validate_url
from .storage import SecretError, atomic_write, find_item, local_now, now_iso


def zoned_now(name, instant=None):
    value = instant or datetime.now(timezone.utc)
    try:
        return value.astimezone(ZoneInfo(name))
    except ZoneInfoNotFoundError:
        # Windows Python without tzdata still supports the built-in app defaults.
        if name in ('UTC', 'Asia/Shanghai'):
            return value.astimezone(timezone(timedelta(hours=8 if name == 'Asia/Shanghai' else 0)))
        if name == 'America/Los_Angeles':
            year = value.year
            march = datetime(year, 3, 8, 10, tzinfo=timezone.utc)
            start = march + timedelta(days=(6 - march.weekday()) % 7)
            november = datetime(year, 11, 1, 9, tzinfo=timezone.utc)
            end = november + timedelta(days=(6 - november.weekday()) % 7)
            return value.astimezone(timezone(timedelta(hours=-7 if start <= value < end else -8)))
        raise ValueError('此时区缺少本机时区数据。可使用 UTC、Asia/Shanghai 或 America/Los_Angeles。') from None


def newapi_password_session(base, secret, headers, opener=None):
    if opener is None:
        opener = urllib.request.build_opener(NoRedirect(), urllib.request.HTTPCookieProcessor())
    login = json_request(base + '/api/user/login', 'POST', headers,
                         {'username': secret['username'], 'password': secret['password']}, opener)
    if login.get('success') is not True:
        return opener, login
    account = login.get('data')
    if isinstance(account, dict) and account.get('username') == secret['username']:
        account_id = str(account.get('id'))
        if re.fullmatch(r'[1-9][0-9]{0,17}', account_id) and headers.get('New-API-User', account_id) == account_id:
            headers['New-API-User'] = account_id
            return opener, None
    return opener, {'_error': 'account_identity_mismatch'}


class CheckinManager:
    def __init__(self, store, allow_local=False, *, stop_event=None):
        self.store = store
        self.allow_local = allow_local
        self.lock = threading.Lock()
        self._stop = stop_event if stop_event is not None else threading.Event()
        self.agentrouter = AgentRouterManager(store)

    def close(self):
        self._stop.set()
        try:
            anyrouter.close_active_processes()
        finally:
            self.agentrouter.close()

    def save_site(self, data):
        with self.store.lock:
            return self._save_site(data)

    def _save_site(self, data):
        old = find_item(self.store, 'sites', data['id']) if data.get('id') else {}
        adapter = data.get('adapter', old.get('adapter', 'newapi'))
        if adapter not in ('newapi', 'wududu', 'sign_in', 'anyrouter', 'anyrouter-script', 'agentrouter', *chatflows.FORMATS):
            raise ValueError('不支持此签到适配器。')
        daily = adapter in chatflows.FORMATS
        default_mode = 'password' if daily else 'oauth' if adapter == 'agentrouter' else 'bearer'
        mode = data.get('auth_mode', old.get('auth_mode', default_mode))
        if mode not in ('bearer', 'password', 'script', 'oauth'):
            raise ValueError('不支持此签到认证方式。')
        if adapter == 'anyrouter-script' and old.get('adapter') != 'anyrouter-script':
            raise ValueError('添加 AnyRouter 账号时，请选择 AnyRouter 并填写该账号的登录信息。')
        if mode == 'script' and adapter != 'anyrouter-script':
            raise ValueError('此站点不支持脚本认证。')
        if (mode == 'oauth' and adapter != 'agentrouter') or (adapter == 'agentrouter' and mode not in ('oauth', 'password')):
            raise ValueError('AgentRouter 账号请使用账号密码、GitHub 或 Linux DO 登录。')
        name = str(data.get('name', '')).strip()
        if not name or len(name) > 80:
            raise ValueError('请输入签到账号名称。')
        default_origin = {'agentrouter': AGENTROUTER_ORIGIN, 'chatflows': chatflows.ORIGIN,
                          'check_in': chatflows.LIGHT_ORIGIN, 'anyrouter': anyrouter.ORIGIN,
                          'wududu': 'https://wududu.edu.kg'}.get(adapter, '')
        base_url = validate_url(data.get('base_url', old.get('base_url', default_origin)), self.allow_local)
        provider = data.get('login_provider', old.get('login_provider', 'github')) if mode == 'oauth' else None
        if adapter == 'agentrouter' and base_url != AGENTROUTER_ORIGIN:
            raise ValueError('AgentRouter 仅支持 https://agentrouter.org。')
        if mode == 'oauth' and provider not in AGENTROUTER_PROVIDERS:
            raise ValueError('请选择 GitHub 或 Linux DO 登录。')
        if daily and mode not in ('password', 'bearer'):
            raise ValueError('此类签到支持邮箱密码或登录令牌。')
        official_chatflows = adapter == 'chatflows' and base_url == chatflows.ORIGIN
        same_site = old.get('adapter') == adapter and old.get('base_url') == base_url
        if daily:
            config = {} if official_chatflows else {**(old if same_site else {}), **data}
            daily_settings = chatflows.settings({**config, 'adapter': adapter, 'base_url': base_url},
                                               allow_local=self.allow_local)
            path = daily_settings['checkin_path']
        elif adapter == 'anyrouter' and base_url == anyrouter.ORIGIN:
            path = '/api/user/checkin'
        elif adapter == 'agentrouter':
            path = '/api/oauth/' + provider if mode == 'oauth' else '/api/user/login'
        else:
            path = (data.get('checkin_path') or (old.get('checkin_path') if same_site else None)
                    or ('/api/user/sign_in' if adapter in ('anyrouter', 'sign_in') else '/api/user/checkin'))
        if not isinstance(path, str) or not re.fullmatch(r'/api/[A-Za-z0-9_./-]+', path) or '..' in path or '//' in path:
            raise ValueError('签到路径必须是站内 /api/ 路径。')
        tz = 'Asia/Shanghai' if official_chatflows else str(data.get('timezone') or old.get('timezone') or 'Asia/Shanghai')
        zoned_now(tz)
        sid = old.get('id', uuid.uuid4().hex)
        secret = self.store.get_secret('site:' + sid) or {}
        # Changing a destination must never silently send old credentials to a new host.
        sensitive_change = old and (old.get('base_url') != base_url or old.get('auth_mode') != mode
                                   or old.get('adapter') != adapter
                                   or (adapter == 'agentrouter' and old.get('login_provider') != provider))
        credential = str(data.get('credential', '')).strip()
        password = str(data.get('password', ''))
        if '\r' in credential or '\n' in credential:
            raise ValueError('凭据不能包含换行。')
        if sensitive_change:
            migrating = (adapter == old.get('adapter') == 'anyrouter' and base_url == old.get('base_url') == anyrouter.ORIGIN
                         and old.get('auth_mode') == 'password' and mode == 'bearer')
            if migrating and not credential:
                raise ValueError('请输入此 AnyRouter 账号的个人访问令牌。')
            # Keep the original encrypted login and its account binding for this same-origin migration.
            if not migrating:
                secret = {}
        if (adapter == 'anyrouter' and mode == 'password'
                and ((data.get('username') and data['username'] != secret.get('username'))
                     or (password and password != secret.get('password')))):
            secret.pop('balance_session', None)
        if adapter == 'agentrouter' and mode == 'password':
            username = data.get('username', '')
            if not isinstance(username, str) or not isinstance(data.get('password', ''), str):
                raise ValueError('请输入 AgentRouter 用户名或邮箱和密码。')
            username = username.strip()
            if username and username != secret.get('username'):
                if not password:
                    raise ValueError('更换 AgentRouter 登录账号时，请重新填写该账号的密码。')
                secret = {'username': username}
                sensitive_change = bool(old)
            if password and password != secret.get('password'):
                secret.pop('storage_state', None)
                sensitive_change = bool(old)
        if credential and mode == 'bearer':
            secret['credential'] = credential
        if password and mode == 'password':
            secret['password'] = password
        if data.get('username') and mode == 'password' and adapter != 'agentrouter':
            username = str(data['username'])
            if daily:
                username = username.strip()
                if not re.fullmatch(r'[^@\s]+@[^@\s]+', username):
                    raise ValueError('请输入本站登录邮箱。')
                if secret.get('username') != username and not password:
                    raise ValueError('更换登录邮箱时，请重新填写该账号的密码。')
            secret['username'] = username
        if mode == 'oauth':
            has_credential = (secret.get('provider') == provider and isinstance(secret.get('storage_state'), dict)
                              and isinstance(secret.get('user_id'), str) and secret['user_id'].isdigit())
        elif adapter == 'anyrouter-script':
            mode = 'script'
            script = Path(data.get('script_path') or old.get('script_path', '')).expanduser().resolve()
            if script.name != 'run.cjs' or not script.is_file():
                raise ValueError('请选择现有 AnyRouter 脚本中的 run.cjs 文件。')
            source = script.read_bytes()
            if b'anyrouter.top' not in source or b'verifiedCreditCount' not in source:
                raise ValueError('文件不是受支持的 AnyRouter 签到脚本。')
            secret = {'script_sha256': hashlib.sha256(source).hexdigest()}
        elif mode == 'password':
            if adapter not in ('anyrouter', 'agentrouter', 'sign_in', *chatflows.FORMATS) or not secret.get('username') or not secret.get('password'):
                raise ValueError('密码登录需要填写本站账号和密码。')
        elif not secret.get('credential'):
            raise ValueError('请输入站点登录凭据；模型 API key 通常不能用于签到。')
        item = {'id': sid, 'name': name, 'base_url': base_url, 'adapter': adapter, 'auth_mode': mode, 'updated_at': now_iso(),
                'user_id': '' if daily else str(data.get('user_id', old.get('user_id', ''))).strip(), 'checkin_path': path,
                'timezone': tz, 'enabled': data.get('enabled', old.get('enabled', True)) is True,
                'has_credential': has_credential if mode == 'oauth' else True}
        if daily:
            item.update(daily_settings)
            if not official_chatflows:
                secret['origin'] = base_url
        if sensitive_change:
            item['account_revision'] = uuid.uuid4().hex
        elif old.get('account_revision'):
            item['account_revision'] = old['account_revision']
        if adapter == 'agentrouter' and mode == 'password':
            item['user_id'] = secret.get('user_id', '')
        if mode == 'oauth':
            item['login_provider'] = provider
            item['user_id'] = secret['user_id'] if has_credential else ''
            if (not sensitive_change and provider == 'linuxdo' and old.get('chrome_profile_verified_at')
                    and old.get('user_id') and (not has_credential or old['user_id'] == item['user_id'])):
                item['user_id'] = old['user_id']
                item['chrome_profile_verified_at'] = old['chrome_profile_verified_at']
            if item['user_id'] and old.get('login_username'):
                item['login_username'] = old['login_username']
            if has_credential and not sensitive_change and old.get('oauth_session_verified_at'):
                item['oauth_session_verified_at'] = old['oauth_session_verified_at']
        if item['user_id'] and not item['user_id'].isdigit():
            raise ValueError('用户 ID 必须是数字。')
        if adapter == 'anyrouter-script':
            item['script_path'] = str(script)
        # A failed metadata write must never pair a new credential with the old destination.
        secret_path = self.store._secret_path('site:' + sid)
        before = secret_path.read_bytes() if secret_path.exists() else None
        if secret or sensitive_change:
            self.store.put_secret('site:' + sid, secret)
        try:
            self.store.update(lambda s: s.__setitem__('sites', [v for v in s['sites'] if v['id'] != sid] + [item]))
        except Exception:
            if secret or sensitive_change:
                if before is not None:
                    atomic_write(secret_path, before)
                else:
                    secret_path.unlink(missing_ok=True)
            raise
        return {'site': item}

    def delete_site(self, site_id, *, browser_sessions=None):
        if not self.lock.acquire(blocking=False):
            raise ValueError('已有签到任务运行中，请等待完成后再删除。')
        try:
            bridge_lock = browser_sessions.lock if browser_sessions is not None else nullcontext()
            with self.agentrouter.lock, bridge_lock, self.store.lock:
                site = find_item(self.store, 'sites', site_id)
                sid = site['id']
                busy_login = any(
                    item['site']['id'] == sid and (not item.get('completed') or item.get('finishing'))
                    for item in self.agentrouter.logins.values()
                )
                busy_bridge = browser_sessions is not None and sid in browser_sessions.starting
                if sid in self.agentrouter.running or busy_login or busy_bridge:
                    raise ValueError('此账号已有登录或签到正在运行，请先完成或取消。')
                if browser_sessions is not None:
                    for pair_id, entry in list(browser_sessions.pairs.items()):
                        if entry['site']['id'] == sid:
                            del browser_sessions.pairs[pair_id]
                for login_id, entry in list(self.agentrouter.logins.items()):
                    if entry['site']['id'] == sid:
                        del self.agentrouter.logins[login_id]
                for login_id, entry in list(self.agentrouter.finished_logins.items()):
                    if (entry.get('completion', {}).get('site') or {}).get('id') == sid:
                        del self.agentrouter.finished_logins[login_id]
                had_secret = self.store._secret_path('site:' + sid).exists()

                def remove(s):
                    s['sites'] = [v for v in s['sites'] if v['id'] != sid]
                    pending = s.setdefault('pending_site_deletions', [])
                    if sid not in pending:
                        pending.append(sid)

                self.store.update(remove)
                pending = self.store.finish_site_deletions()
                if sid in pending:
                    message = '已移除站点账号。凭据文件正被占用，程序下次启动时会重试清理。'
                elif had_secret:
                    message = '站点账号及本机保存的登录凭据已删除。'
                else:
                    message = '站点账号已删除。'
                return {'deleted': True, 'message': message}
        finally:
            self.lock.release()

    @staticmethod
    def _result(status, message, reward=None, **extra):
        return {'status': status, 'message': message, 'reward': reward, **extra}

    def _request_result(self, value):
        if value.get('_status') in (401, 403) or value.get('_error') == 'human_verification_or_invalid_response':
            return self._result('manual_required', '登录已失效或站点要求人机验证。请在站点完成登录后更新凭据。')
        if value.get('_error'):
            return self._result('error', '站点请求未完成（' + value['_error'] + '）。未自动重试提交。')
        message = str(value.get('message', ''))
        if re.search(r'已.*签到|already.*(?:sign|check)|今日.*领取', message, re.I):
            return self._result('already', '站点确认今日已签到。')
        if re.search(r'captcha|turnstile|人机|验证|登录|unauth', message, re.I):
            return self._result('manual_required', '站点要求登录或人工验证，请在网站完成后重试。')
        if value.get('success') is True:
            data = value.get('data') or {}
            reward = data.get('quota_awarded', data.get('quota')) if isinstance(data, dict) else None
            if not isinstance(reward, (int, float)) or isinstance(reward, bool) or not math.isfinite(reward) or reward < 0:
                reward = None
            return self._result('success', '站点已确认签到成功。奖励以站内原始额度为单位。', reward)
        return self._result('unverified', '站点未确认签到成功；请查看网页状态。')

    def _http_checkin(self, site, secret):
        validate_url(site['base_url'], self.allow_local)
        headers = {}
        if site.get('user_id'):
            headers['New-API-User'] = site['user_id']
        opener = urllib.request.build_opener(NoRedirect(), urllib.request.HTTPCookieProcessor())
        if site['auth_mode'] == 'password':
            opener, login = newapi_password_session(site['base_url'], secret, headers, opener)
            if login is not None:
                if login.get('_error') == 'account_identity_mismatch':
                    return self._result('error', '站点返回的账号身份不匹配，已停止。')
                result = self._request_result(login)
                if result['status'] == 'success':
                    result = self._result('unverified', '登录结果无法核实。')
                return result
        elif site['auth_mode'] == 'bearer':
            headers['Authorization'] = 'Bearer ' + secret['credential'].removeprefix('Bearer ')
        else:
            return self._result('manual_required', '请编辑站点并重新选择认证方式。')
        endpoint = site['base_url'] + site['checkin_path']
        if site['adapter'] not in ('anyrouter', 'sign_in'):
            status_url = endpoint + '?month=' + zoned_now(site['timezone']).strftime('%Y-%m')
            state = json_request(status_url, headers=headers, opener=opener)
            if state.get('_error'):
                # A missing GET route is tolerated; expired login and challenges are not.
                if state.get('_status') != 404 and state.get('_status') != 405:
                    return self._request_result(state)
            elif state.get('success') is False:
                return self._request_result(state)
            elif state.get('success') is True:
                data = state.get('data') or {}
                stats = (data.get('stats') or {}) if isinstance(data, dict) else {}
                if not isinstance(stats, dict):
                    return self._result('unverified', '站点签到状态格式无法识别，未提交签到。')
                if isinstance(data, dict) and (data.get('checked_in') is True or data.get('checked_in_today') is True or stats.get('checked_in_today') is True):
                    return self._result('already', '站点确认今日已签到。')
        # Never retry a POST after an uncertain network outcome.
        response = json_request(endpoint, 'POST', headers, {}, opener)
        return self._request_result(response)

    def _script_checkin(self, site, secret):
        script = Path(site['script_path'])
        if not script.is_file() or hashlib.sha256(script.read_bytes()).hexdigest() != secret.get('script_sha256'):
            return self._result('error', '外部脚本已变更或缺失，请重新选择并保存以确认版本。')
        node = shutil.which('node.exe') or shutil.which('node')
        if not node:
            return self._result('error', '未找到 Node.js；现有 AnyRouter 脚本需要此运行时。')
        result = anyrouter.run_node([node, str(script)], cwd=script.parent, timeout=600, cancel_event=self._stop)
        if result is None:
            return self._result('unverified', '脚本执行超时或已取消，请检查原签到账本；不自动重跑。')
        lines = result.stdout.decode('utf-8', errors='replace').splitlines()
        records = []
        for line in lines:
            try:
                item = json.loads(line)
                if isinstance(item, dict):
                    records.append(item)
            except ValueError:
                pass
        summary = next((x for x in reversed(records) if 'verifiedCreditCount' in x or x.get('status') == 'not_due'), {})
        if summary.get('status') == 'not_due':
            return self._result('unverified', '现有脚本尚未到本机 08:00 执行时间。')
        count = summary.get('verifiedCreditCount', 0)
        if not isinstance(count, int) or isinstance(count, bool) or not 0 <= count <= 10000:
            return self._result('unverified', '原脚本返回的到账计数格式无法识别。')
        if summary.get('status') == 'already_processed' and summary.get('dailyStatus') == 'complete':
            return self._result('already', f'现有账本确认今日 {count} 个账号已完成。', verified_accounts=count)
        if result.returncode == 0 and count > 0:
            reward = summary.get('verifiedTotalIncrease')
            if not isinstance(reward, (int, float)) or isinstance(reward, bool) or not math.isfinite(reward):
                reward = None
            return self._result('success', f'现有脚本核实 {count} 个账号额度到账。',
                                reward, verified_accounts=count, reward_unit='站内美元额度')
        return self._result('unverified', f'现有脚本核实 {count} 个账号到账；其余结果请查看原脚本报告。', verified_accounts=count)

    def run(self, site_id=None, all_sites=False, *, start_if=None):
        if not self.lock.acquire(blocking=False):
            if start_if is not None:
                return {'results': []}
            raise ValueError('已有签到任务运行中，请等待完成。')
        try:
            if self._stop.is_set() or (start_if is not None and not start_if()):
                return {'results': []}
            sites = [s for s in self.store.read()['sites'] if s.get('enabled', True)] if all_sites else [find_item(self.store, 'sites', site_id)]
            results = []
            for site in sites:
                if self._stop.is_set():
                    break
                with self.store.lock:
                    # URL and credential must come from the same version of a site.
                    current = self.store.read()
                    site = next((s for s in current['sites'] if s['id'] == site['id']), None)
                    if all_sites and (site is None or not site.get('enabled', True)):
                        continue
                    if site is None:
                        raise ValueError('所选站点已移除，请刷新后重试。')
                    history = current['checkins']
                    official_anyrouter = site['adapter'] == 'anyrouter' and site['base_url'].rstrip('/') == anyrouter.ORIGIN
                    agentrouter_login = site['adapter'] == 'agentrouter'
                    local_day = site['adapter'] == 'anyrouter-script'
                    stamp = local_now() if local_day else zoned_now(site['timezone'])
                    if site['adapter'] in chatflows.FORMATS:
                        reset = site.get('reset_time') or chatflows.FORMATS[site['adapter']]['reset_time']
                        hours, minutes = map(int, reset.split(':'))
                        stamp -= timedelta(hours=hours, minutes=minutes)
                    day = stamp.date().isoformat()
                    if not official_anyrouter and not agentrouter_login and site['adapter'] not in chatflows.FORMATS:
                        recent = next((r for r in reversed(history) if r['site_id'] == site['id']
                                       and r.get('account_revision') == site.get('account_revision')
                                       and r['day'] == day and r['status'] in ('success', 'already')), None)
                        if recent:
                            results.append({**recent, 'message': '本地记录今日已完成，已跳过。'})
                            continue
                    try:
                        secret = self.store.get_secret('site:' + site['id'])
                    except SecretError:
                        secret = None
                        result = self._result('error', '无法读取此账号的本机加密凭据，请在保存凭据的 Windows 账户中重新连接。')
                    else:
                        result = None
                if site['auth_mode'] in ('chrome', 'cookie'):
                    result = self._result('manual_required', '此认证方式已停用，请编辑站点并重新选择认证方式。')
                if result is None and not secret and not agentrouter_login:
                    result = self._result('manual_required', '尚未保存站点凭据。')
                if result is None:
                    try:
                        if official_anyrouter:
                            result = anyrouter.token_action(site, secret, day=day, cancel_event=self._stop)
                        elif agentrouter_login:
                            result = self.agentrouter.checkin(site, secret, history, day=day, interactive=start_if is None)
                            if result.pop('reused_record', False):
                                results.append(result)
                                continue
                        elif site['adapter'] == 'anyrouter-script':
                            result = self._script_checkin(site, secret)
                        elif site['adapter'] in chatflows.FORMATS:
                            result = chatflows.checkin(site, secret, allow_local=self.allow_local)
                        else:
                            result = self._http_checkin(site, secret)
                    except (OSError, KeyError, ValueError):
                        result = self._result('error', '签到配置或响应无法处理，请检查站点信息。')
                record = {'id': uuid.uuid4().hex, 'site_id': site['id'], 'site_name': site['name'],
                          'timestamp': now_iso(), 'day': day, **result}
                if site.get('account_revision'):
                    record['account_revision'] = site['account_revision']
                def save_record(state):
                    identity = record.get('anyrouter_user_id')
                    if official_anyrouter and not site.get('user_id') and isinstance(identity, str) and identity.isdigit():
                        current_site = next((item for item in state['sites'] if item['id'] == site['id']), None)
                        if current_site == site:
                            current_site['user_id'] = identity
                    state['checkins'] = (state['checkins'] + [record])[-2000:]
                self.store.update(save_record)
                results.append(record)
            return {'results': results}
        finally:
            self.lock.release()
