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
from .storage import find_item


EXTENSION_ORIGIN = 'chrome-extension://baldkahbppbjlhekglgnmcnlnffigalh'
PAIR_LIFETIME = 5 * 60
MAX_PAYLOAD_BYTES = 512 * 1024
WAF_COOKIES = frozenset(('acw_tc', 'cf_clearance', '__cf_bm'))
_ID = re.compile(r'[a-f0-9]{32}')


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
        return {'id': pair_id, 'site_id': site['id'], 'name': site['name'],
                'login_provider': site['login_provider'], 'source': 'chrome',
                'status': 'waiting_for_browser', 'ready': False,
                'message': '请在 Chrome 中打开连接页，软件将自动使用已登录的 ' + provider + ' 账号。'}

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

    def start(self, site_id):
        with self.store.lock:
            site = dict(find_item(self.store, 'sites', site_id))
        if not agentrouter._site_valid(site):
            raise ValueError('浏览器连接仅支持 AgentRouter 官网的 GitHub 或 Linux DO 账号。')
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
                         'expires': time.monotonic() + PAIR_LIFETIME}
                self.pairs[pair_id] = entry
                pending = self._pending(pair_id, entry)
                pending['url'] = (self.origin.rstrip('/') + '/browser-connect?id=' + pair_id
                                  + '&provider=' + site['login_provider'] + '#' + token)
                return pending

    def pending_logins(self):
        with self.lock:
            self._expire_locked()
            return [self._pending(pair_id, entry) for pair_id, entry in self.pairs.items()]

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
        state = _session(data.get('storage_state'), site['login_provider'])
        with self.store.lock:
            current = dict(find_item(self.store, 'sites', site['id']))
        if agentrouter._binding(current) != entry['binding']:
            with self.lock:
                if self.pairs.get(pair_id) is entry:
                    del self.pairs[pair_id]
            raise ValueError('账号配置已经变化，请重新连接浏览器。')
        with self.agentrouter.lock:
            if self.agentrouter.closed or self._busy_locked(current):
                raise ValueError('此账号已有登录或签到正在运行，请先完成或取消。')
            with self.lock:
                if self.closed or self.pairs.get(pair_id) is not entry:
                    raise ValueError('浏览器配对无效或已结束，请重新连接。')
                if time.monotonic() >= entry['expires']:
                    del self.pairs[pair_id]
                    raise ValueError('浏览器配对已过期，请重新连接。')
                # Consume before the helper call, including an unknown launch outcome.
                del self.pairs[pair_id]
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
