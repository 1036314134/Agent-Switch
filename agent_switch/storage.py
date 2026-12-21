"""Atomic metadata and Windows per-user encrypted secret storage."""
from __future__ import annotations

import base64
import copy
import ctypes
from ctypes import wintypes
import hashlib
import json
import os
from pathlib import Path
import re
import threading
from datetime import datetime, timezone
from urllib.parse import urlsplit
import uuid


PROVIDER_PROTOCOLS = {
    'codex': ('openai',),
    'antigravity': ('openai', 'gemini'),
    'claude': ('anthropic', 'openai'),
    'dsh': ('openai', 'responses', 'anthropic'),
}


def now_iso():
    return datetime.now(timezone.utc).isoformat()


def local_now():
    """Read the current system wall clock, including Windows zone changes while running."""
    if os.name != 'nt':
        return datetime.now()
    # Win32 SYSTEMTIME consists of eight WORDs, including the day of the week.
    fields = (wintypes.WORD * 8)()
    ctypes.windll.kernel32.GetLocalTime(ctypes.byref(fields))
    year, month, _, day, hour, minute, second, millis = fields
    return datetime(year, month, day, hour, minute, second, millis * 1000)


def atomic_write(path: Path, data: bytes):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + '.' + uuid.uuid4().hex + '.tmp')
    try:
        with open(temp, 'xb') as stream:
            os.chmod(temp, 0o600)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
    finally:
        if temp.exists():
            temp.unlink()  # Only this function's reproducible intermediate.


class SecretError(ValueError):
    pass


class DPAPI:
    """No plaintext fallback: ciphertext is tied to the current Windows user."""
    def _crypt(self, value: bytes, decrypt=False) -> bytes:
        if os.name != 'nt':
            raise SecretError('此版本的凭据保险箱需要 Windows DPAPI；不会明文保存密钥。')
        class Blob(ctypes.Structure):
            _fields_ = [('cbData', wintypes.DWORD), ('pbData', ctypes.POINTER(ctypes.c_byte))]
        raw = ctypes.create_string_buffer(value)
        incoming = Blob(len(value), ctypes.cast(raw, ctypes.POINTER(ctypes.c_byte)))
        outgoing = Blob()
        crypt = ctypes.WinDLL('crypt32', use_last_error=True)
        kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        kernel.LocalFree.argtypes = [ctypes.c_void_p]
        kernel.LocalFree.restype = ctypes.c_void_p
        if decrypt:
            fn = crypt.CryptUnprotectData
            fn.argtypes = [ctypes.POINTER(Blob), ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
                           ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(Blob)]
            ok = fn(ctypes.byref(incoming), None, None, None, None, 1, ctypes.byref(outgoing))
        else:
            fn = crypt.CryptProtectData
            fn.argtypes = [ctypes.POINTER(Blob), wintypes.LPCWSTR, ctypes.c_void_p, ctypes.c_void_p,
                           ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(Blob)]
            ok = fn(ctypes.byref(incoming), 'Agent Switch', None, None, None, 1, ctypes.byref(outgoing))
        if not ok:
            raise SecretError('无法使用当前 Windows 账户加解密凭据。请检查运行账户及备份来源。')
        try:
            return ctypes.string_at(outgoing.pbData, outgoing.cbData)
        finally:
            kernel.LocalFree(outgoing.pbData)

    def encrypt(self, value):
        return self._crypt(value)

    def decrypt(self, value):
        return self._crypt(value, True)


class Store:
    def __init__(self, root: Path, cipher=None):
        self.root = Path(root).expanduser().resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self.cipher = cipher or DPAPI()
        self.path = self.root / 'state.json'

    @staticmethod
    def defaults():
        return {'version': 2, 'providers': [], 'codex_accounts': [], 'antigravity_accounts': [],
                'sites': [], 'subagent_endpoints': [], 'active': {}, 'checkins': [], 'backups': [],
                'settings': {'checkin_enabled': False, 'checkin_time': '08:00'}}

    def read(self):
        with self.lock:
            if not self.path.exists():
                return self.defaults()
            try:
                state = json.loads(self.path.read_text(encoding='utf-8'))
                if (not isinstance(state, dict) or type(state.get('version')) is not int or state['version'] not in (1, 2)
                        or not isinstance(state.get('settings', {}), dict)):
                    raise ValueError()
                result = self.defaults()
                settings = {**result['settings'], **state.get('settings', {})}
                settings.pop('timezone', None)  # Old schedules selected a fixed timezone.
                result.update(state)
                result['settings'] = settings
                return result
            except (ValueError, OSError) as exc:
                raise ValueError('本地状态文件无法读取；已停止写入，请先恢复备份。') from exc

    def migrate_provider_clients(self):
        """Run once at startup under the application's data-directory instance lock."""
        from .provider_migration import assign_clients
        with self.lock:
            if self.read()['version'] != 1:
                return
            original = self.path.read_bytes()
            state = json.loads(original)
            backup = self.root / ('state.v1-' + hashlib.sha256(original).hexdigest()[:16] + '.json')
            if backup.exists():
                if backup.read_bytes() != original:
                    raise ValueError('迁移前的状态备份与原文件不符，已停止更新。')
            else:
                atomic_write(backup, original)
            assign_clients(self, state)
            atomic_write(self.path, json.dumps(state, ensure_ascii=False, indent=2, allow_nan=False).encode())

    def update(self, mutator):
        with self.lock:
            state = self.read()
            mutator(state)
            atomic_write(self.path, json.dumps(state, ensure_ascii=False, indent=2, allow_nan=False).encode())
            return copy.deepcopy(state)

    def _secret_path(self, key):
        return self.root / 'secrets' / (hashlib.sha256(key.encode()).hexdigest() + '.dpapi')

    def get_secret(self, key):
        with self.lock:
            path = self._secret_path(key)
            if not path.exists():
                return None
            try:
                return json.loads(self.cipher.decrypt(path.read_bytes()))
            except SecretError:
                raise
            except Exception as exc:
                raise SecretError('凭据文件损坏或无法解密；未覆盖原文件。') from exc

    def put_secret(self, key, value):
        with self.lock:
            encrypted = self.cipher.encrypt(json.dumps(value, ensure_ascii=False, allow_nan=False).encode())
            atomic_write(self._secret_path(key), encrypted)

    def _finish_secret_deletions(self, pending_key, collection, prefix):
        with self.lock:
            state = self.read()
            pending = state.get(pending_key, [])
            if not pending:
                return []
            active_ids = {item['id'] for item in state[collection]}
            remaining = []
            for item_id in pending:
                if item_id in active_ids:
                    continue
                try:
                    self._secret_path(prefix + item_id).unlink(missing_ok=True)
                except OSError:
                    remaining.append(item_id)
            if remaining != pending:
                def record(s):
                    if remaining:
                        s[pending_key] = remaining
                    else:
                        s.pop(pending_key, None)
                self.update(record)
            return remaining

    def finish_provider_deletions(self):
        """Finish unlinking keys after their provider rows have been removed atomically."""
        return self._finish_secret_deletions('pending_provider_deletions', 'providers', 'provider:')

    def finish_site_deletions(self):
        """Finish unlinking site credentials after their site rows have been removed atomically."""
        return self._finish_secret_deletions('pending_site_deletions', 'sites', 'site:')

    def backup(self, kind, payload):
        bid = uuid.uuid4().hex
        self.put_secret('backup:' + bid, payload)
        self.update(lambda s: s['backups'].append({'id': bid, 'kind': kind, 'timestamp': now_iso()}))
        return bid

    def load_backup(self, bid):
        if not re.fullmatch(r'[a-f0-9]{32}', str(bid)):
            raise ValueError('备份编号无效。')
        payload = self.get_secret('backup:' + bid)
        if payload is None:
            raise ValueError('备份不存在。')
        return payload

    def check_backup_relay(self, url, active=None, client=None):
        """A restored local endpoint needs the provider(s) referenced by the snapshot."""
        try:
            route = urlsplit(url or '')
            if route.scheme != 'http' or route.hostname not in ('127.0.0.1', 'localhost', '::1'):
                return
        except (ValueError, TypeError):
            return
        match = re.fullmatch(r'/(proxy|aggregate)/([a-f0-9]{32})(?:/v1)?/?', route.path)
        if not match:
            return
        if client is not None and client not in PROVIDER_PROTOCOLS:
            raise ValueError('请选择受支持的客户端。')
        if client not in (None, 'codex') and match[1] == 'aggregate':
            raise ValueError('该备份引用 Codex 聚合入口。请选择当前客户端的备份。')
        if match[1] == 'proxy':
            required = [match[2]]
        elif isinstance(active, dict) and active.get('id') == match[2]:
            required = active.get('members', [])
        else:
            return
        state = self.read()
        available = {p['id'] for p in state['providers'] if client is None or p.get('client') == client}
        if client == 'antigravity' and match[1] == 'proxy' and find_legacy_antigravity_provider(state, match[2]):
            return
        if any(pid not in available for pid in required):
            raise ValueError('该备份的本地代理依赖已删除的服务商。请选择其他备份，或重新配置服务商。')


def file_snapshot(path: Path):
    return base64.b64encode(path.read_bytes()).decode() if path.exists() else None


def decode_snapshot(value):
    return base64.b64decode(value, validate=True) if value is not None else None


def find_item(store, collection, item_id):
    for item in store.read()[collection]:
        if item.get('id') == item_id:
            return item
    raise ValueError('所选项目不存在，请刷新后重试。')


def find_provider(state, pid, client):
    if not isinstance(client, str) or client not in PROVIDER_PROTOCOLS:
        raise ValueError('请选择服务商所属的客户端。')
    for item in state['providers']:
        if item['id'] == pid and item.get('client') == client:
            return item
    raise ValueError('所选服务商不属于当前客户端或已删除，请刷新后重试。')


def find_legacy_antigravity_provider(state, pid):
    if not pid:
        return None
    return next((item for item in state['providers'] if item.get('client') == 'antigravity'
                 and item.get('legacy_proxy_id') == pid), None)
