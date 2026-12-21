"""Isolated AgentRouter logins and per-account daily credit verification."""
from __future__ import annotations

from datetime import datetime
import copy
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import threading
import time
from urllib.parse import urlsplit
import uuid

from .storage import find_item, now_iso


ORIGIN = 'https://agentrouter.org'
PROVIDERS = ('github', 'linuxdo')
HELPER = Path(__file__).with_name('agentrouter_login.cjs')
DAILY_CREDIT = 25
MAX_STATE_BYTES = 512 * 1024
BLOCK_REASONS = {
    'account_headers': '携带账号请求头的跨站请求',
    'account_redirect': '账号接口的跨站重定向',
    'method_redirect': '表单或写入请求的跨站重定向',
    'external_redirect': '通往其他站点的重定向',
    'invalid_redirect': '无法识别目标的重定向',
    'external_navigation': '通往其他站点的页面跳转',
    'external_request': '发往其他站点的请求',
}
DIAGNOSTIC_FIELDS = {
    'category': tuple(BLOCK_REASONS),
    'host': ('agentrouter.org', 'github.com', 'linux.do', 'connect.linux.do', 'challenges.cloudflare.com', 'other'),
    'path': ('/login', '/api/status', '/api/oauth/state', '/api/oauth/github', '/api/oauth/linuxdo',
             '/oauth/github', '/oauth/linuxdo', '/api/user/self', '/api/user/logout', '/login/oauth/authorize',
             '/oauth2/authorize', '/discourse/sso_callback', '/session/sso_provider', 'other'),
    'method': ('GET', 'HEAD', 'POST', 'PUT', 'PATCH', 'DELETE', 'OPTIONS', 'other'),
    'resource': ('document', 'xhr', 'fetch', 'ping', 'beacon', 'preflight', 'script', 'image', 'stylesheet', 'other'),
}


def _result(status, message, **extra):
    return {'status': status, 'message': message, 'reward': None, **extra}


def _user_id(value):
    return isinstance(value, str) and re.fullmatch(r'[1-9][0-9]{0,17}', value) is not None


def _amount(value):
    return type(value) in (int, float) and abs(value) <= 2**53 and math.isfinite(value)


def _snapshot(record):
    balance, usage = record.get('balance'), record.get('historicUsage')
    if _amount(balance) and _amount(usage) and usage >= 0:
        return balance, usage
    return None


def _observed_at(value):
    if isinstance(value, str):
        try:
            stamp = datetime.fromisoformat(value)
            if stamp.tzinfo is not None:
                return stamp
        except (ValueError, OverflowError):
            pass
    return None


def _day(site, stamp=None):
    # The manager is imported by checkin; defer this import until both are loaded.
    from .checkin import zoned_now
    return zoned_now(site.get('timezone', 'Asia/Shanghai'), stamp).date().isoformat()


def _account(user_id):
    return hashlib.sha256((ORIGIN + '\n' + user_id).encode()).hexdigest()


def _binding(site):
    return tuple(site.get(key) for key in ('base_url', 'adapter', 'auth_mode', 'login_provider', 'user_id', 'account_revision'))


def _site_valid(site):
    return (site.get('base_url') == ORIGIN and site.get('adapter') == 'agentrouter'
            and site.get('auth_mode') == 'oauth' and site.get('login_provider') in PROVIDERS)


def _password_site(site):
    return (site.get('base_url') == ORIGIN and site.get('adapter') == 'agentrouter'
            and site.get('auth_mode') == 'password' and not site.get('login_provider'))


def _storage_state(value, provider):
    """Bound the encrypted payload and reject state belonging to unrelated sites."""
    if not isinstance(value, dict) or not isinstance(value.get('cookies'), list) or not isinstance(value.get('origins'), list):
        raise ValueError('AgentRouter 登录会话格式无法识别，请重新登录。')
    roots = ('agentrouter.org',)
    if provider in PROVIDERS:
        roots += ('github.com' if provider == 'github' else 'linux.do',)

    def allowed(host):
        return isinstance(host, str) and any(host == root or host.endswith('.' + root) for root in roots)

    if len(value['cookies']) > 1024 or len(value['origins']) > 32:
        raise ValueError('AgentRouter 登录会话超过允许大小，请重新登录。')
    for cookie in value['cookies']:
        if (not isinstance(cookie, dict) or not allowed(str(cookie.get('domain', '')).lstrip('.'))
                or not isinstance(cookie.get('name'), str) or not isinstance(cookie.get('value'), str)):
            raise ValueError('AgentRouter 登录会话包含不支持的站点，请重新登录。')
    for origin in value['origins']:
        if not isinstance(origin, dict) or not isinstance(origin.get('origin'), str) or not isinstance(origin.get('localStorage'), list):
            raise ValueError('AgentRouter 登录会话格式无法识别，请重新登录。')
        try:
            parsed = urlsplit(origin['origin'])
            valid = (parsed.scheme == 'https' and allowed(parsed.hostname) and parsed.port in (None, 443)
                     and not parsed.username and not parsed.password and not parsed.query and not parsed.fragment
                     and parsed.path in ('', '/'))
        except ValueError:
            valid = False
        if not valid or any(not isinstance(item, dict) or not isinstance(item.get('name'), str)
                            or not isinstance(item.get('value'), str) for item in origin['localStorage']):
            raise ValueError('AgentRouter 登录会话包含不支持的站点，请重新登录。')
    try:
        raw = json.dumps(value, ensure_ascii=False, allow_nan=False).encode()
    except (TypeError, ValueError):
        raise ValueError('AgentRouter 登录会话格式无法识别，请重新登录。') from None
    if len(raw) > MAX_STATE_BYTES:
        raise ValueError('AgentRouter 登录会话超过允许大小，请重新登录。')
    return json.loads(raw)


def _normalise(value):
    if not isinstance(value, dict):
        return {'status': 'unverified', 'code': 'LOGIN_RESULT_UNKNOWN', 'attempted': True}
    status = value.get('status')
    if status not in ('observed', 'manual_required', 'unverified', 'error'):
        return {'status': 'unverified', 'code': 'LOGIN_RESULT_UNKNOWN', 'attempted': True}
    code = value.get('code')
    if not isinstance(code, str) or not re.fullmatch(r'[A-Z_]{1,80}', code):
        code = 'LOGIN_RESULT_UNKNOWN'
    result = {'status': status, 'code': code,
              'attempted': value.get('attempted') is True or (status == 'unverified' and value.get('attempted') is not False)}
    detail = value.get('diagnostic')
    if (code == 'UNEXPECTED_ORIGIN' and status in ('error', 'unverified') and isinstance(detail, dict)
            and isinstance(detail.get('navigation'), bool)
            and all(detail.get(key) in allowed for key, allowed in DIAGNOSTIC_FIELDS.items())):
        result['diagnostic'] = {key: detail[key] for key in (*DIAGNOSTIC_FIELDS, 'navigation')}
    if status == 'observed':
        username = value.get('username')
        if (not _user_id(value.get('user_id')) or not isinstance(username, str) or not username
                or len(username) > 160 or re.search(r'[\x00-\x1f\x7f]', username)
                or _snapshot(value) is None):
            return {'status': 'unverified', 'code': 'ACCOUNT_IDENTITY_MISMATCH', 'attempted': result['attempted']}
        result.update({key: value.get(key) for key in ('user_id', 'username', 'balance', 'historicUsage', 'storage_state')})
        result['claim'] = value.get('claim') if value.get('claim') in ('accepted', 'already') else 'unknown'
    return result


def _reuse(record, site):
    if record.get('site_id') == site['id'] and record.get('account_revision') == site.get('account_revision'):
        return {**record, 'reused_record': True}
    fields = ('status', 'message', 'reward', 'reward_unit', 'agentrouter_account',
              'agentrouter_user_id', 'agentrouter_done_for_day', 'claim', 'balance', 'historicUsage')
    copied = {key: record[key] for key in fields if key in record}
    if 'balance' in copied:
        copied['balance_checked_at'] = record.get('balance_checked_at') or record.get('timestamp')
    return copied


def _completed(site, user_id, history, day, *, verified_only=False):
    found, rank = None, (-1, -1)
    account = _account(user_id) if user_id else None
    for record in reversed(history):
        if record.get('agentrouter_account') != account or not record.get('agentrouter_done_for_day'):
            continue
        # Before the first verified ID, an uncertain login belongs only to this card revision.
        if not account and (record.get('site_id') != site['id']
                            or record.get('account_revision') != site.get('account_revision')):
            continue
        stamp = _observed_at(record.get('timestamp'))
        if stamp is None or _day(site, stamp) != day:
            continue
        verified = record.get('status') in ('success', 'already')
        if verified_only and not verified:
            continue
        current = (verified, record.get('site_id') == site['id'])
        if current > rank:
            found, rank = record, current
    return _reuse(found, site) if found is not None else None


def _observation(site, user_id, value, history, day):
    meta = {'agentrouter_account': _account(user_id), 'agentrouter_user_id': user_id} if user_id else {}
    attempted = value.get('attempted') is True
    if attempted:
        meta['agentrouter_done_for_day'] = True
    if value.get('status') != 'observed':
        messages = {
            'NODE_UNAVAILABLE': '找不到可用的 Node.js，无法启动 AgentRouter 浏览器登录。',
            'HELPER_UNAVAILABLE': '安装包中缺少 AgentRouter 浏览器登录组件。',
            'PLAYWRIGHT_UNAVAILABLE': '找不到 Playwright，请检查本机浏览器运行环境。',
            'CHROME_UNAVAILABLE': '无法启动 Chrome，请确认本机已安装 Google Chrome。',
            'ACCOUNT_IDENTITY_MISMATCH': '官网返回的账号身份与此卡片不同，未保存新会话。',
            'UNEXPECTED_ORIGIN': '浏览器拦截了登录过程中的跨站请求，登录已停止。',
            'PROFILE_UNAVAILABLE': '未能读取该账号的余额和累计用量，本次到账未核实。',
            'SITE_CONFIGURATION_UNAVAILABLE': '未能读取 AgentRouter 的额度换算单位。',
            'LOGIN_CANCELLED': 'AgentRouter 登录已取消，本次签到结果未核实。',
            'OAUTH_UNAVAILABLE': 'AgentRouter 暂未启用此登录方式，请检查官网设置。',
            'LOGIN_FAILED': 'AgentRouter 官网登录未完成，请重新授权。',
            'PASSWORD_REJECTED': 'AgentRouter 登录失败，请核对用户名或邮箱和密码。',
            'PASSWORD_UNAVAILABLE': 'AgentRouter 暂未启用账号密码登录，请检查官网设置。',
            'LOGOUT_FAILED': 'AgentRouter 官网退出登录未完成，尚未重新登录，请稍后重试。',
            'LOGIN_WINDOW_CLOSED': 'AgentRouter 登录窗口已关闭，未保存登录会话。',
            'SESSION_UNAVAILABLE': '未能保存 AgentRouter 登录会话，请重新登录。',
            'LOGIN_SETUP_FAILED': '浏览器登录环境准备失败，请刷新 Chrome 会话后重试。',
            'LOGIN_PAGE_UNAVAILABLE': 'AgentRouter 登录页面加载失败，请检查网络后重试连接。',
            'LOGIN_BUTTON_UNAVAILABLE': '未能找到官网所选登录按钮，请确认官网支持此登录方式后重试。',
            'OAUTH_START_FAILED': '未能发起 AgentRouter 官网授权，请刷新 Chrome 会话后重试。',
            'OAUTH_CALLBACK_UNAVAILABLE': '未收到官网授权登录结果，请检查提供商会话或官网验证后刷新 Chrome 会话。',
        }
        status = value.get('status', 'unverified')
        message = messages.get(value.get('code'), '无法核实 AgentRouter 此次官网登录后的签到结果。')
        if value.get('code') == 'UNEXPECTED_ORIGIN' and 'diagnostic' in value:
            detail = value['diagnostic']
            meta['diagnostic'] = detail
            host = '其他站点' if detail['host'] == 'other' else detail['host']
            path = '' if detail['path'] == 'other' else detail['path']
            message = (f"浏览器拦截了{BLOCK_REASONS[detail['category']]}（{detail['method']}，"
                       f"{host}{path}，{detail['resource']}），登录已停止。")
        if status == 'manual_required' and _password_site(site):
            if value.get('code') != 'PASSWORD_REJECTED':
                message = 'AgentRouter 要求额外验证，请前往官网核对登录和签到状态。'
        elif status == 'manual_required':
            message = ('请在「单独登录」打开的官网窗口中同意提供商授权。'
                       if value.get('code') == 'PROVIDER_AUTHORIZATION_REQUIRED' else
                       '请点击「单独登录」，在官网窗口中完成登录或验证。')
        if attempted:
            message += ' 今日将跳过重复提交。'
        return _result(status, message, **meta)
    if value.get('user_id') != user_id:
        return _result('unverified', '官网返回的账号身份与此卡片不同，未保存新会话。', **meta)
    balance, usage = _snapshot(value)
    meta.update(balance=balance, historicUsage=usage)
    claim = value.get('claim')
    if claim in ('accepted', 'already'):
        meta['agentrouter_done_for_day'] = True
        meta['claim'] = claim
    if claim == 'already':
        return _result('already', 'AgentRouter 官网明确确认该账号今日已领取额度。', **meta)
    if claim != 'accepted':
        return _result('unverified', '已记录余额和累计用量，官网尚未明确确认本次签到到账。', **meta)
    baseline, latest = None, None
    for record in history:
        if record.get('agentrouter_account') != meta['agentrouter_account']:
            continue
        stamp, reading = _observed_at(record.get('timestamp')), _snapshot(record)
        if stamp is not None and reading is not None and _day(site, stamp) < day and (latest is None or stamp > latest):
            latest, baseline = stamp, reading
    if baseline is None:
        return _result('unverified', '官网已接受签到，已记录首次余额和累计用量，尚无历史基线可核实增额。', **meta)
    increase = math.fsum((balance, usage, -baseline[0], -baseline[1]))
    if math.isclose(increase, DAILY_CREDIT, rel_tol=0, abs_tol=1e-7):
        return _result('success', '官网已接受签到，按余额和累计用量核实到账 25 美元额度。',
                       reward=DAILY_CREDIT, reward_unit='站内美元额度', **meta)
    displayed = f'{increase:.6f}'.rstrip('0').rstrip('.')
    return _result('unverified', f'官网已接受签到，余额与累计用量的净变化为 {displayed} 美元，尚未核实每日 25 美元额度。', **meta)


def _uncertain(user_id, value, message):
    meta = {'agentrouter_account': _account(user_id), 'agentrouter_user_id': user_id} if user_id else {}
    if value is not None and (value.get('attempted') is True or value.get('claim') in ('accepted', 'already')):
        meta['agentrouter_done_for_day'] = True
        reading = _snapshot(value)
        if reading is not None and value.get('user_id') == user_id:
            meta.update(balance=reading[0], historicUsage=reading[1])
    return _result('error', message, **meta)


class AgentRouterManager:
    def __init__(self, store):
        self.store = store
        self.lock = threading.RLock()
        self.logins = {}
        self.finished_logins = {}
        self.running = set()
        self.running_accounts = set()
        self.processes = set()
        self.closed = False

    @staticmethod
    def _node():
        node = shutil.which('node')
        if node:
            return node
        bundled = (Path.home() / '.cache' / 'codex-runtimes' / 'codex-primary-runtime'
                   / 'dependencies' / 'node' / 'bin' / 'node.exe')
        return str(bundled) if bundled.is_file() else None

    def _launch(self):
        node = self._node()
        if not node:
            return None, {'status': 'error', 'code': 'NODE_UNAVAILABLE', 'attempted': False}
        if not HELPER.is_file():
            return None, {'status': 'error', 'code': 'HELPER_UNAVAILABLE', 'attempted': False}
        env = {key: value for key, value in os.environ.items() if key.upper() not in ('DEBUG', 'PWDEBUG', 'NODE_DEBUG')}
        with self.lock:
            if self.closed:
                return None, {'status': 'error', 'code': 'LOGIN_CANCELLED', 'attempted': False}
            try:
                process = subprocess.Popen([node, str(HELPER)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                           stderr=subprocess.DEVNULL, env=env,
                                           creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0)
            except OSError:
                return None, {'status': 'error', 'code': 'NODE_UNAVAILABLE', 'attempted': False}
            self.processes.add(process)
        return process, None

    @staticmethod
    def _stop_process(process):
        if process.poll() is not None:
            return
        try:
            if os.name == 'nt':
                subprocess.run(['taskkill.exe', '/PID', str(process.pid), '/T', '/F'],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10,
                               creationflags=subprocess.CREATE_NO_WINDOW)
            else:
                process.terminate()
            process.wait(timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            if process.poll() is None:
                process.kill()

    def _communicate(self, process, payload, timeout):
        try:
            body = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode()
            if len(body) > MAX_STATE_BYTES + 4096:
                self._stop_process(process)
                return {'status': 'error', 'code': 'INVALID_INPUT', 'attempted': False}
            raw, _ = process.communicate(input=body, timeout=timeout)
            if process.returncode == 0 and len(raw) <= MAX_STATE_BYTES + 8192:
                try:
                    return _normalise(json.loads(raw))
                except (ValueError, UnicodeError):
                    pass
        except subprocess.TimeoutExpired:
            self._stop_process(process)
            process.communicate()
        except (OSError, ValueError):
            self._stop_process(process)
        finally:
            with self.lock:
                self.processes.discard(process)
        return {'status': 'unverified', 'code': 'LOGIN_RESULT_UNKNOWN', 'attempted': True}

    def _run_helper(self, payload):
        process, failure = self._launch()
        if failure is not None:
            return failure
        return self._communicate(process, payload, 900 if payload['mode'] == 'interactive_checkin' else 180)

    @staticmethod
    def _pending(login_id, entry):
        ready = entry.get('completed') is True
        saved = entry.get('saved') is True
        status = entry['completion']['status'] if ready else 'saving' if entry.get('finishing') else 'running'
        message = entry['completion']['message'] if ready else (
            '正在自动保存官网登录会话。' if status == 'saving' else '正在连接官网登录，成功后会自动保存。')
        return {'id': login_id, 'site_id': entry['site']['id'], 'name': entry['site']['name'],
                'login_provider': entry['site']['login_provider'], 'ready': ready, 'completed': ready,
                'saved': saved, 'status': status, 'message': message,
                **({'code': entry['completion']['code']} if ready else {})}

    def pending_logins(self):
        with self.lock:
            return [self._pending(login_id, entry) for login_id, entry in self.logins.items()]

    def start_login(self, site_id, *, storage_state=None, background=False):
        with self.store.lock:
            site = find_item(self.store, 'sites', site_id)
            if not _site_valid(site):
                raise ValueError('此登录方式仅支持 AgentRouter 官网的 GitHub 或 Linux DO 账号。')
            secret = self.store.get_secret('site:' + site_id) or {}
            payload = {'mode': 'connect' if background else 'login', 'provider': site['login_provider']}
            if secret.get('provider') == site['login_provider'] and _user_id(secret.get('user_id')):
                if site.get('user_id') != secret['user_id']:
                    raise ValueError('AgentRouter 账号身份与保存的会话不匹配，请重新添加该账号。')
                if storage_state is None:
                    payload['storage_state'] = _storage_state(secret.get('storage_state'), site['login_provider'])
            if storage_state is not None:
                payload['storage_state'] = _storage_state(storage_state, site['login_provider'])
            if _user_id(site.get('user_id')):
                payload['expected_user_id'] = site['user_id']
        with self.lock:
            if self.closed:
                raise ValueError('应用正在退出，无法开始新的登录。')
            if (site_id in self.running or site.get('user_id') in self.running_accounts or any(
                    not item.get('completed') and (item['site']['id'] == site_id
                    or (site.get('user_id') and item['site'].get('user_id') == site['user_id']))
                    for item in self.logins.values())):
                raise ValueError('此账号已有登录或签到正在运行，请先完成或取消。')
            process, failure = self._launch()
            if failure is not None:
                raise ValueError(_observation(site, site.get('user_id') or '0', failure, (), _day(site))['message'])
            login_id = uuid.uuid4().hex
            entry = {'site': dict(site), 'process': process, 'result': None}
            self.logins[login_id] = entry

            def collect():
                result = self._communicate(process, payload, 900)
                with self.lock:
                    if self.logins.get(login_id) is entry and not self.closed:
                        entry.update(result=result, timestamp=now_iso())
                        self._complete_login(login_id, entry)

            entry['worker'] = threading.Thread(target=collect, daemon=True, name='agentrouter-login')
            entry['worker'].start()
            return self._pending(login_id, entry)

    def _refresh(self, site, user_id, value):
        if value.get('status') != 'observed' or value.get('user_id') != user_id:
            return None
        provider = site.get('login_provider')
        state = _storage_state(value.get('storage_state'), provider)
        with self.store.lock:
            current = find_item(self.store, 'sites', site['id'])
            if _binding(current) != _binding(site):
                raise ValueError('账号配置在登录期间发生变化，未保存此次会话，请重新登录。')
            updated = {**current, 'user_id': user_id, 'has_credential': True}
            key = 'site:' + site['id']
            previous = self.store.get_secret(key)
            if _password_site(site):
                secret = {**previous, 'user_id': user_id, 'storage_state': state}
            else:
                updated.update(login_username=value['username'], oauth_session_verified_at=now_iso())
                secret = {'provider': provider, 'user_id': user_id, 'storage_state': state}
            updated.pop('last_login_error', None)
            self.store.put_secret(key, secret)
            try:
                self.store.update(lambda s: s.__setitem__('sites', [updated if item['id'] == site['id'] else item for item in s['sites']]))
            except Exception:
                self.store.put_secret(key, previous or {})
                raise
            return updated

    def _save_login_error(self, site, code, message, timestamp, diagnostic=None):
        with self.store.lock:
            current = find_item(self.store, 'sites', site['id'])
            if _binding(current) != _binding(site):
                return None
            error = {'code': code, 'message': message, 'timestamp': timestamp}
            if diagnostic:
                error['diagnostic'] = diagnostic
            updated = {**current, 'last_login_error': error}
            self.store.update(lambda s: s.__setitem__('sites', [updated if item['id'] == site['id'] else item for item in s['sites']]))
            return updated

    def _record(self, site, result, timestamp=None):
        if result.pop('reused_record', False):
            return result
        timestamp = timestamp or now_iso()
        record = {'id': uuid.uuid4().hex, 'site_id': site['id'], 'site_name': site['name'],
                  'timestamp': timestamp, 'day': _day(site, _observed_at(timestamp)), **result}
        if site.get('account_revision'):
            record['account_revision'] = site['account_revision']
        self.store.update(lambda s: s.__setitem__('checkins', (s['checkins'] + [record])[-2000:]))
        return record

    def _complete_login(self, login_id, entry):
        # Called with the manager lock held, then the store lock: cancel and close
        # cannot invalidate an entry partway through its credential/history save.
        if self.logins.get(login_id) is not entry or entry.get('completed') or self.closed:
            return
        value = entry.get('result')
        if value is None:
            return
        value = _normalise(value)
        entry['finishing'] = True
        site = entry['site']
        expected = site.get('user_id')
        user_id = value.get('user_id') if value.get('status') == 'observed' else expected
        if value.get('status') == 'observed' and expected and user_id != expected:
            value = {'status': 'unverified', 'code': 'ACCOUNT_IDENTITY_MISMATCH', 'attempted': value.get('attempted') is True}
            user_id = expected
        saved = False
        code = value['code']
        configuration_changed = False
        completion = {'message': '未能保存 AgentRouter 登录结果，请重试。'}
        try:
            with self.store.lock:
                current = find_item(self.store, 'sites', site['id'])
                if _binding(current) != _binding(site):
                    configuration_changed = True
                    raise ValueError('账号配置在登录期间发生变化，未保存此次会话，请重新登录。')
                if not _user_id(user_id):
                    message = _observation(site, '0', value, (), _day(site))['message']
                    completion = {'site': current, 'message': message}
                else:
                    timestamp = entry['timestamp']
                    day = _day(site, _observed_at(timestamp))
                    history = self.store.read()['checkins']
                    updated = self._refresh(site, user_id, value)
                    saved = updated is not None
                    prior = _completed(site, user_id, history, day, verified_only=True) if saved else None
                    result = prior or _observation(site, user_id, value, history, day)
                    record = self._record(updated or current, result, timestamp)
                    message = ('登录已自动保存，后续签到会自动重新登录。 ' if saved else '') + record['message']
                    completion = {'site': updated or current, 'result': record, 'results': [record], 'message': message}
        except Exception:
            code = 'ACCOUNT_CONFIGURATION_CHANGED' if configuration_changed else 'LOGIN_SAVE_FAILED'
            message = ('账号配置在登录期间发生变化，未保存此次会话，请重新登录。' if configuration_changed
                       else '未能保存 AgentRouter 登录结果，请重试。')
            completion = {'message': message}
            if _user_id(user_id) and value.get('attempted') is True:
                # The callback may already have claimed credit even if its new session cannot be saved.
                try:
                    with self.store.lock:
                        record = self._record(site, _uncertain(user_id, value, message), entry['timestamp'])
                    completion.update(result=record, results=[record])
                except Exception:
                    message += ' 本次签到记录也未能保存，请先检查本地数据。'
                    completion['message'] = message
            entry['error'] = message
        finally:
            failed = not saved or bool(entry.get('error'))
            if failed:
                try:
                    diagnostic = value.get('diagnostic') if code == 'UNEXPECTED_ORIGIN' else None
                    updated = self._save_login_error(site, code, completion['message'], entry.get('timestamp') or now_iso(), diagnostic)
                    if updated is not None:
                        completion['site'] = updated
                except Exception:
                    pass  # The safe completion remains available if metadata cannot be saved.
            entry.update(completed=True, saved=saved, finishing=False, result=None,
                         completion={'completed': True, 'saved': saved, 'code': code,
                                     'status': 'failed' if failed else 'saved', **completion})

    def _remember_login(self, login_id, entry):
        stamp = time.monotonic()
        self.finished_logins = {key: item for key, item in self.finished_logins.items() if item['expires'] > stamp}
        self.finished_logins[login_id] = {'completion': entry['completion'], 'error': entry.get('error'), 'expires': stamp + 300}
        while len(self.finished_logins) > 64:
            del self.finished_logins[next(iter(self.finished_logins))]
        self.logins.pop(login_id, None)

    def finish_login(self, login_id):
        with self.lock:
            entry = self.logins.get(login_id)
            if entry is None:
                entry = self.finished_logins.get(login_id)
                if entry is None or entry['expires'] <= time.monotonic():
                    self.finished_logins.pop(login_id, None)
                    raise ValueError('所选登录已结束或不存在，请刷新后重试。')
            else:
                if not entry.get('completed'):
                    self._complete_login(login_id, entry)
                if not entry.get('completed'):
                    return {'pending': True, 'message': '正在等待官网登录，成功后会自动保存。'}
                self._remember_login(login_id, entry)
            if entry.get('error'):
                raise ValueError(entry['error'])
            return copy.deepcopy(entry['completion'])

    def cancel_login(self, login_id):
        with self.lock:
            entry = self.logins.get(login_id)
            if entry and entry.get('finishing'):
                return {'cancelled': False, 'message': '官网会话正在保存，请稍候。'}
            if entry and entry.get('completed'):
                self._remember_login(login_id, entry)
                return {'cancelled': False, 'completed': True, 'saved': entry.get('saved') is True,
                        'message': '登录已结束，已关闭结果提示。'}
            self.logins.pop(login_id, None)
        if entry is None:
            raise ValueError('所选登录已结束或不存在，请刷新后重试。')
        self._stop_process(entry['process'])
        entry['worker'].join(timeout=5)
        site = entry['site']
        user_id = site.get('user_id')
        if _user_id(user_id):
            with self.store.lock:
                history = self.store.read()['checkins']
                value = entry.get('result') or {'status': 'unverified', 'code': 'LOGIN_CANCELLED', 'attempted': True}
                prior = _completed(site, user_id, history, _day(site))
                if prior is None and value.get('attempted') is True:
                    self._record(site, _observation(site, user_id, value, history, _day(site)))
        return {'cancelled': True, 'message': '已取消 AgentRouter 登录。'}

    def checkin(self, site, secret, history, *, day, interactive=False):
        password = _password_site(site)
        if not password and not _site_valid(site):
            return _result('error', '请使用 https://agentrouter.org 的账号密码或第三方授权登录。')
        secret = secret if isinstance(secret, dict) else {}
        user_id = secret.get('user_id')
        if password:
            if (not all(isinstance(secret.get(k), str) and secret[k] for k in ('username', 'password'))
                    or (user_id and not _user_id(user_id)) or (site.get('user_id') or None) != user_id):
                return _result('manual_required', '请重新保存 AgentRouter 用户名或邮箱和密码。')
        elif not _user_id(user_id) or secret.get('provider') != site['login_provider'] or site.get('user_id') != user_id:
            if site.get('chrome_profile_verified_at') and not site.get('has_credential'):
                return _result('manual_required', '已在 Chrome 核对官网账号，登录会话保存在浏览器中。请在该 Chrome 中完成官网登录签到。',
                               agentrouter_user_id=site['user_id'])
            return _result('manual_required', '请先点击「连接已有 Chrome」或「单独登录」，完成此账号的官网授权。')
        previous = _completed(site, user_id, history, day)
        if previous is not None:
            return previous
        with self.lock:
            if self.closed:
                return _result('manual_required', '应用正在退出，已停止新的 AgentRouter 签到。')
            if any(not item.get('completed') and (item['site']['id'] == site['id']
                    or (user_id and item['site'].get('user_id') == user_id)) for item in self.logins.values()):
                return _result('manual_required', '此账号正在等待官网授权，请先完成或取消登录。')
            # A completed interactive login may have written history after run() read its snapshot.
            with self.store.lock:
                current = find_item(self.store, 'sites', site['id'])
                if _binding(current) != _binding(site):
                    return _result('manual_required', '账号配置已经变化，请刷新后重新签到。')
                live_history = self.store.read()['checkins']
                previous = _completed(site, user_id, live_history, day)
                if previous is not None:
                    return previous
                if live_history:
                    history = live_history
            self.running.add(site['id'])
            if user_id:
                self.running_accounts.add(user_id)
        bound_id = user_id
        value = None
        try:
            if password:
                payload = {'mode': 'password', 'username': secret['username'], 'password': secret['password']}
            else:
                state = _storage_state(secret.get('storage_state'), site['login_provider'])
                mode = 'interactive_checkin' if interactive and site['login_provider'] == 'linuxdo' else 'checkin'
                payload = {'mode': mode, 'provider': site['login_provider'], 'storage_state': state}
            if user_id:
                payload['expected_user_id'] = user_id
            value = _normalise(self._run_helper(payload))
            if password and not user_id and value.get('status') == 'observed':
                user_id = value['user_id']
            if value.get('status') == 'observed' and value.get('user_id') != user_id:
                value = {'status': 'unverified', 'code': 'ACCOUNT_IDENTITY_MISMATCH', 'attempted': value.get('attempted') is True}
            self._refresh(site, user_id, value)
            if password and not bound_id and user_id:
                previous = _completed(site, user_id, self.store.read()['checkins'], day, verified_only=True)
                if previous is not None:
                    return previous
            return _observation(site, user_id, value, history, day)
        except ValueError as exc:
            return _uncertain(user_id, value, str(exc))
        finally:
            with self.lock:
                self.running.discard(site['id'])
                self.running_accounts.discard(bound_id)

    def close(self):
        with self.lock:
            self.closed = True
            login_ids = list(self.logins)
            processes = list(self.processes)
        failure = None
        for login_id in login_ids:
            try:
                self.cancel_login(login_id)
            except ValueError:
                pass  # A concurrent finish/cancel can remove an entry after the snapshot.
            except OSError as exc:
                failure = exc
        for process in processes:
            try:
                self._stop_process(process)
            except OSError as exc:
                failure = exc
        if failure is not None:
            raise failure
