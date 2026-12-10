"""One-time browser session pairing kept only in process memory."""
from __future__ import annotations

import hmac
import json
import math
import re
import secrets
import threading
import time
import uuid

from . import agentrouter
from .storage import find_item, now_iso


EXTENSION_ORIGIN = 'chrome-extension://baldkahbppbjlhekglgnmcnlnffigalh'
PAIR_LIFETIME = 5 * 60
PROFILE_PAIR_LIFETIME = 15 * 60
PROFILE_ERRORS = {
    'window_closed': '已关闭 Chrome 登录标签页，未完成此次账号核对。请从卡片重新打开官网登录。',
    'login_failed': '官网未完成此次 Linux DO 登录，请检查官网提示后重新连接。',
    'already_signed_in': '当前 Chrome 已有 AgentRouter 登录，未核对到该账号的 Linux DO 身份。请确认官网账号后重新连接。',
    'identity_unavailable': '未能核对官网返回的账号身份，请确认已完成 Linux DO 授权后重新连接。',
}
MAX_PAYLOAD_BYTES = 512 * 1024
WAF_COOKIES = frozenset(('acw_tc', 'cf_clearance', '__cf_bm'))
_ID = re.compile(r'[a-f0-9]{32}')
_VERIFY_HEX = re.compile(r'[a-f0-9]{64}')


def _pair_id(value):
    return isinstance(value, str) and _ID.fullmatch(value) is not None


def _payload(data):
    if not isinstance(data, dict):
        raise ValueError('浏览器连接数据格式无效，请重新连接。')
    try:
        size = len(json.dumps(data, ensure_ascii=False, allow_nan=False).encode('utf-8'))
    except (TypeError, ValueError, OverflowError, UnicodeError, RecursionError):
        raise ValueError('浏览器连接数据格式无效，请重新连接。') from None
    if size > MAX_PAYLOAD_BYTES:
        raise ValueError('浏览器连接数据超过允许大小，请重新连接。')
    return data


def _session(value, provider):
    state = agentrouter._storage_state(value, provider)
    if state['origins']:
        raise ValueError('浏览器连接只接收 Cookie 会话，不接收网站本地存储。')
    root = 'github.com' if provider == 'github' else 'linux.do'
    cookies = []
    found_provider = False
    now = time.time()
    for item in state['cookies']:
        host = item['domain'].lstrip('.').lower()
        site_cookie = host == 'agentrouter.org' or host.endswith('.agentrouter.org')
        if site_cookie and (host != 'agentrouter.org' or item['name'] not in WAF_COOKIES):
            continue
        expires = item.get('expires', -1)
        if (type(expires) not in (int, float) or abs(expires) > 2**53 or not math.isfinite(expires)
                or (expires < 0 and expires != -1)):
            raise ValueError('浏览器 Cookie 的有效期格式无效，请重新连接。')
        if expires != -1 and expires <= now:
            continue
        path = item.get('path', '/')
        http_only, secure = item.get('httpOnly', False), item.get('secure', True)
        same_site = item.get('sameSite', 'Lax')
        if (not isinstance(path, str) or not path.startswith('/') or type(http_only) is not bool
                or type(secure) is not bool or same_site not in ('Strict', 'Lax', 'None')):
            raise ValueError('浏览器 Cookie 格式无效，请重新连接。')
        # Only Playwright's cookie fields cross into the isolated login helper.
        cookie = {key: item[key] for key in ('name', 'value', 'domain')}
        cookie.update(path=path, expires=expires, httpOnly=http_only, secure=secure, sameSite=same_site)
        cookies.append(cookie)
        if (host == root or host.endswith('.' + root)) and item['name'] and item['value']:
            found_provider = True
    if not found_provider:
        raise ValueError('没有找到所选登录方式的有效浏览器会话，请先在 Chrome 中登录对应账号。')
    return {'cookies': cookies, 'origins': []}


def _browser_identity(data):
    identity = data.get('browser_identity')
    if (set(data) != {'id', 'token', 'browser_identity'} or not isinstance(identity, dict)
            or set(identity) != {'user_id', 'username'} or not agentrouter._user_id(identity['user_id'])):
        raise ValueError('浏览器返回的官网账号信息无效，请重新连接。')
    name = identity['username']
    if not isinstance(name, str) or not name.strip() or len(name) > 160 or re.search(r'[\x00-\x1f\x7f]', name):
        raise ValueError('浏览器返回的官网账号名称无效，请重新连接。')
    return identity


class BridgeManager:
    def __init__(self, store, manager, origin):
        self.store = store
        self.agentrouter = manager
        self.origin = origin.rstrip('/')
        self.lock = threading.RLock()
        self.pairs = {}
        self.starting = set()
        self.closed = False

    @staticmethod
    def _pending(pair_id, entry):
        site = entry['site']
        provider = 'GitHub' if site['login_provider'] == 'github' else 'Linux DO'
        profile = entry['mode'] == 'profile'
        return {'id': pair_id, 'site_id': site['id'], 'name': site['name'],
                'login_provider': site['login_provider'], 'source': 'chrome',
                **({'mode': 'profile'} if profile else {}),
                'status': 'waiting_for_browser', 'ready': False,
                'message': ('请在当前 Chrome 中通过 Linux DO 登录 AgentRouter，完成后将自动核对官网账号。'
                            if profile else '请在 Chrome 中打开连接页，软件将自动使用已登录的 ' + provider + ' 账号。')}

    def _expire_locked(self):
        now = time.monotonic()
        for pair_id, entry in list(self.pairs.items()):
            if now >= entry['expires']:
                del self.pairs[pair_id]

    def _busy_locked(self, site):
        account = site.get('user_id')
        return (site['id'] in self.agentrouter.running
                or (bool(account) and account in self.agentrouter.running_accounts)
                or any(item['site']['id'] == site['id']
                       or (bool(account) and item['site'].get('user_id') == account)
                       for item in self.agentrouter.logins.values() if not item.get('completed')))

    def start(self, site_id, *, profile=False):
        with self.store.lock:
            site = dict(find_item(self.store, 'sites', site_id))
        if not agentrouter._site_valid(site):
            raise ValueError('浏览器连接仅支持 AgentRouter 官网的 GitHub 或 Linux DO 账号。')
        if profile and site['login_provider'] != 'linuxdo':
            raise ValueError('当前 Chrome 内的官网登录仅支持 Linux DO 账号。')
        # Follow the OAuth manager's lock order without calling it under these locks.
        with self.agentrouter.lock:
            if self.agentrouter.closed:
                raise ValueError('应用正在退出，无法连接浏览器。')
            if self._busy_locked(site):
                raise ValueError('此账号已有登录或签到正在运行，请先完成或取消。')
            with self.lock:
                if self.closed:
                    raise ValueError('应用正在退出，无法连接浏览器。')
                self._expire_locked()
                if site_id in self.starting:
                    raise ValueError('此账号的自动登录正在启动，请稍候。')
                # A new connection replaces the previous one for this card.
                for old_id, entry in list(self.pairs.items()):
                    if entry['site']['id'] == site_id:
                        del self.pairs[old_id]
                pair_id, token = uuid.uuid4().hex, secrets.token_urlsafe(32)
                entry = {'site': site, 'binding': agentrouter._binding(site), 'token': token,
                         'mode': 'profile' if profile else 'session',
                         'expires': time.monotonic() + (PROFILE_PAIR_LIFETIME if profile else PAIR_LIFETIME)}
                self.pairs[pair_id] = entry
                pending = self._pending(pair_id, entry)
                pending['url'] = (self.origin.rstrip('/') + '/browser-connect?id=' + pair_id
                                  + '&provider=' + site['login_provider'] + ('&mode=profile' if profile else '') + '#' + token)
                return pending

    def pending_logins(self):
        with self.lock:
            self._expire_locked()
            return [self._pending(pair_id, entry) for pair_id, entry in self.pairs.items()]

    def verify(self, data: dict) -> dict:
        if not isinstance(data, dict) or set(data) != {'provider', 'state', 'code', 'nonce'}:
            raise ValueError('浏览器配对预检格式无效，请重新连接。')
        provider, state, code, nonce = (data[key] for key in ('provider', 'state', 'code', 'nonce'))
        if (provider not in ('github', 'linuxdo') or not _pair_id(state)
                or not all(isinstance(value, str) and _VERIFY_HEX.fullmatch(value) for value in (code, nonce))):
            raise ValueError('浏览器配对预检格式无效，请重新连接。')
        with self.lock:
            entry = self.pairs.get(state)
            if self.closed or entry is None or provider != entry['site']['login_provider']:
                raise ValueError('浏览器配对无效或已结束，请重新连接。')
            if time.monotonic() >= entry['expires']:
                raise ValueError('浏览器配对已过期，请重新连接。')
            key = entry['token'].encode('ascii')
            context = f':{provider}:{state}:{nonce}'.encode('ascii')
            # The request proves knowledge of the code without sending it to an unverified port.
            expected = hmac.digest(key, b'browser-verify:client' + context, 'sha256').hex()
            if not hmac.compare_digest(code, expected):
                raise ValueError('浏览器配对无效或已结束，请重新连接。')
            return {'proof': hmac.digest(key, b'browser-verify:server' + context, 'sha256').hex()}

    def accept(self, data):
        data = _payload(data)
        pair_id, token = data.get('id'), data.get('token')
        if not _pair_id(pair_id) or not isinstance(token, str) or not token.isascii() or len(token) > 128:
            raise ValueError('浏览器配对无效或已结束，请重新连接。')
        with self.lock:
            entry = self.pairs.get(pair_id)
            if self.closed or entry is None or not hmac.compare_digest(token, entry['token']):
                raise ValueError('浏览器配对无效或已结束，请重新连接。')
            if time.monotonic() >= entry['expires']:
                del self.pairs[pair_id]
                raise ValueError('浏览器配对已过期，请重新连接。')
            site = dict(entry['site'])
        identity = None
        error = None
        if entry['mode'] == 'profile':
            if 'browser_error' in data:
                error = data['browser_error']
                if set(data) != {'id', 'token', 'browser_error'} or not isinstance(error, str) or error not in PROFILE_ERRORS:
                    raise ValueError('浏览器返回的登录状态无效，请重新连接。')
            else:
                identity = _browser_identity(data)
        else:
            if 'browser_identity' in data or 'browser_error' in data:
                raise ValueError('此连接仅接受原先选择的浏览器接入方式。')
            state = _session(data.get('storage_state'), site['login_provider'])
        with self.agentrouter.lock, self.lock, self.store.lock:
            if self.closed or self.pairs.get(pair_id) is not entry:
                raise ValueError('浏览器配对无效或已结束，请重新连接。')
            if time.monotonic() >= entry['expires']:
                del self.pairs[pair_id]
                raise ValueError('浏览器配对已过期，请重新连接。')
            current = dict(find_item(self.store, 'sites', site['id']))
            if agentrouter._binding(current) != entry['binding']:
                del self.pairs[pair_id]
                raise ValueError('账号配置已经变化，请重新连接浏览器。')
            if error:
                del self.pairs[pair_id]
                # A delayed browser failure must not replace a more recent login outcome.
                observed_fields = ('chrome_profile_verified_at', 'oauth_session_verified_at', 'has_credential', 'last_login_error')
                if not self.agentrouter.closed and all(current.get(key) == site.get(key) for key in observed_fields):
                    self.agentrouter._save_login_error(current, 'CHROME_' + error.upper(), PROFILE_ERRORS[error], now_iso())
                return {'success': True}
            target = {**current, 'user_id': identity['user_id']} if identity else current
            if self.agentrouter.closed or self._busy_locked(target):
                raise ValueError('此账号已有登录或签到正在运行，请先完成或取消。')
            del self.pairs[pair_id]
            if identity:
                if (current.get('user_id') or current.get('has_credential')) and current.get('user_id') != identity['user_id']:
                    raise ValueError('Chrome 中登录的官网账号与此卡片不一致，请检查账号后重新连接。')
                updated = {**current, 'user_id': identity['user_id'], 'login_username': identity['username'],
                           'chrome_profile_verified_at': now_iso(),
                           'has_credential': current.get('has_credential') is True}
                updated.pop('last_login_error', None)
                self.store.update(lambda s: s.__setitem__('sites', [updated if item['id'] == site['id']
                                                                    else item for item in s['sites']]))
                return {'success': True}
            # Consume before the helper call, including an unknown launch outcome.
            self.starting.add(site['id'])
        try:
            pending = self.agentrouter.start_login(site['id'], storage_state=state,
                                                   background=bool(current.get('has_credential')))
            login_id = pending.get('id') if isinstance(pending, dict) else None
            if not _pair_id(login_id):
                raise ValueError('自动登录启动结果无法确认。')
            return {'success': True, 'message': '浏览器会话已接收，正在自动登录 AgentRouter。',
                    'login_id': login_id}
        except Exception:
            raise ValueError('浏览器会话已接收，但自动登录没有确认启动。请查看账号状态后重新连接。') from None
        finally:
            with self.lock:
                self.starting.discard(site['id'])

    def clear_after_start(self, site_id):
        with self.lock:
            for pair_id, entry in list(self.pairs.items()):
                if entry['site']['id'] == site_id:
                    del self.pairs[pair_id]

    def cancel(self, pair_id):
        with self.lock:
            entry = self.pairs.pop(pair_id, None) if _pair_id(pair_id) else None
        if entry is None:
            raise ValueError('所选浏览器配对已结束或不存在，请刷新后重试。')
        return {'cancelled': True, 'message': '已取消此次浏览器连接。'}

    def close(self):
        with self.lock:
            self.closed = True
            self.pairs.clear()
