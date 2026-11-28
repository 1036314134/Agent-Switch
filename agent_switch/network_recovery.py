"""Internet reachability checks and redialing saved Windows PPPoE connections."""
import ctypes
import http.client
import ntpath
import os
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass

from .network import NoRedirect


_MICROSOFT = ('http://www.msftconnecttest.com/connecttest.txt', b'Microsoft Connect Test')
_APPLE = ('https://captive.apple.com/hotspot-detect.html',
          b'<HTML><HEAD><TITLE>Success</TITLE></HEAD><BODY>Success</BODY></HTML>')


def _probe(opener, endpoint):
    url, expected = endpoint
    req = urllib.request.Request(url, headers={'Cache-Control': 'no-cache', 'User-Agent': 'AgentSwitch'})
    try:
        with opener.open(req, timeout=3) as response:
            if response.status != 200:
                return 'unknown'
            body = response.read(len(expected) + 3)
            if body in (expected, expected + b'\n', expected + b'\r\n'):
                return 'online'
            return 'portal' if url.startswith('http:') else 'unknown'
    except urllib.error.HTTPError as exc:
        with exc:
            return 'portal' if exc.code in (301, 302, 303, 307, 308, 511) else 'unknown'
    except (OSError, http.client.HTTPException) as exc:
        if isinstance(getattr(exc, 'reason', exc), ssl.SSLError):
            return 'unknown'
        return 'offline'


def probe_internet():
    """Accept either vendor's expected content; an intercepted HTTP page isn't internet."""
    direct = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    first = _probe(direct, _MICROSOFT)
    if first == 'online':
        return first
    second = _probe(direct, _APPLE)
    if second == 'online':
        return second
    # On a proxy-only network a working HTTPS tunnel independently proves reachability.
    proxy = urllib.request.getproxies().get('https')
    if proxy:
        try:
            parts = urllib.parse.urlsplit(proxy if '://' in proxy else 'http://' + proxy)
            if parts.scheme in ('http', 'https') and parts.hostname and parts.username is None:
                handler = urllib.request.ProxyHandler({'https': parts.geturl()})
                if _probe(urllib.request.build_opener(handler, NoRedirect()), _APPLE) == 'online':
                    return 'online'
        except ValueError:
            pass
    if 'portal' in (first, second):
        return 'portal'
    return 'offline' if first == second == 'offline' else 'unknown'


_DWORD = ctypes.c_uint32
_WCHAR = ctypes.c_wchar
_BUFFER_TOO_SMALL = 603
_INVALID_HANDLE = 6
_CONNECTED = 0x2000
_DISCONNECTED = _CONNECTED + 1

# A notifier enables asynchronous RasDialW. Windows may call it while a dial is
# being canceled, so keep it alive for the process's lifetime; poll status instead.
_dial_notifier_type = getattr(ctypes, 'WINFUNCTYPE', ctypes.CFUNCTYPE)(None, _DWORD, _DWORD, _DWORD)
_dial_notifier = _dial_notifier_type(lambda message, state, error: None)


# Win32 ras.h uses 4-byte structure packing, including on x64.
class _EntryName(ctypes.Structure):
    _pack_ = 4
    _fields_ = [('size', _DWORD), ('name', _WCHAR * 257), ('flags', _DWORD), ('book', _WCHAR * 261)]


class _Connection(ctypes.Structure):
    _pack_ = 4
    _fields_ = [('size', _DWORD), ('handle', ctypes.c_void_p), ('name', _WCHAR * 257),
                ('device_type', _WCHAR * 17), ('device_name', _WCHAR * 129),
                ('book', _WCHAR * 260), ('subentry', _DWORD), ('entry_guid', ctypes.c_byte * 16),
                ('flags', _DWORD), ('luid', _DWORD * 2), ('correlation_guid', ctypes.c_byte * 16)]


class _Status(ctypes.Structure):
    _pack_ = 4
    _fields_ = [('size', _DWORD), ('state', _DWORD), ('error', _DWORD), ('device_type', _WCHAR * 17),
                ('device_name', _WCHAR * 129), ('number', _WCHAR * 129),
                ('tunnel_endpoints', _DWORD * 10), ('substate', _DWORD)]


class _DialParams(ctypes.Structure):
    # RASDIALPARAMSW (Windows XP layout). RAS fills this buffer and consumes the
    # opaque saved-password handle itself; the application never decodes the fields.
    _pack_ = 4
    _fields_ = [('size', _DWORD), ('name', _WCHAR * 257), ('number', _WCHAR * 129),
                ('callback_number', _WCHAR * 129), ('user', _WCHAR * 257),
                ('password_handle', _WCHAR * 257), ('domain', _WCHAR * 16),
                ('subentry', _DWORD), ('callback_id', ctypes.c_size_t)]


class _EntryProperties(ctypes.Structure):
    # RASENTRYW (Windows 2000 layout); dwSize selects the supported API version.
    _pack_ = 4
    _fields_ = [('size', _DWORD), ('options_and_country', _DWORD * 3), ('area_code', _WCHAR * 11),
                ('number', _WCHAR * 129), ('alternate_offset', _DWORD), ('ip_addresses', ctypes.c_byte * 20),
                ('framing', _DWORD * 3), ('scripts', _WCHAR * (3 * 260)), ('device_type', _WCHAR * 17),
                ('device_name', _WCHAR * 129), ('x25_fields', _WCHAR * (33 + 201 + 201 + 201)),
                ('channels_and_reserved', _DWORD * 3), ('multilink_and_idle', _DWORD * 7),
                ('entry_type', _DWORD), ('encryption_and_auth', _DWORD * 2), ('guid', ctypes.c_byte * 16),
                ('dial_dll', _WCHAR * 260), ('vpn_strategy', _DWORD)]


@dataclass(frozen=True)
class _Profile:
    name: str
    book: str
    requires_eap: bool
    guid: bytes


class DialRequiresInteraction(OSError):
    """The configured authentication flow cannot be completed by unattended redial."""


def _check(code):
    if code:
        if code == 691:
            raise OSError(code, '宽带认证失败，请在 Windows 中检查保存的拨号账号和密码。')
        raise OSError(code, f'Windows 宽带连接错误 {code}。')


class _Ras:
    def __init__(self):
        if os.name != 'nt':
            raise OSError('宽带拨号仅支持 Windows。')
        self.api = ctypes.WinDLL('rasapi32', winmode=0x800)  # LOAD_LIBRARY_SEARCH_SYSTEM32
        pointer = ctypes.c_void_p
        string = ctypes.c_wchar_p
        signatures = {
            'RasEnumEntriesW': [string, string, pointer, pointer, pointer],
            'RasEnumConnectionsW': [pointer, pointer, pointer],
            'RasGetEntryPropertiesW': [string, string, pointer, pointer, pointer, pointer],
            'RasGetEntryDialParamsW': [string, pointer, pointer],
            'RasDialW': [pointer, string, pointer, _DWORD, _dial_notifier_type, pointer],
            'RasHangUpW': [pointer],
            'RasGetConnectStatusW': [pointer, pointer],
        }
        for name, args in signatures.items():
            fn = getattr(self.api, name)
            fn.argtypes = args
            fn.restype = _DWORD

    def _rows(self, fn, row_type, *prefix):
        capacity = ctypes.sizeof(row_type)
        while True:
            rows = (row_type * (capacity // ctypes.sizeof(row_type)))()
            rows[0].size = ctypes.sizeof(row_type)
            size, count = _DWORD(ctypes.sizeof(rows)), _DWORD()
            code = fn(*prefix, rows, ctypes.byref(size), ctypes.byref(count))
            if code == _BUFFER_TOO_SMALL and size.value > capacity:
                capacity = size.value
                continue
            _check(code)
            return rows[:count.value]

    def _properties(self, entry):
        size = _DWORD(ctypes.sizeof(_EntryProperties))
        while True:
            data = ctypes.create_string_buffer(size.value)
            properties = _EntryProperties.from_buffer(data)
            properties.size = ctypes.sizeof(_EntryProperties)
            code = self.api.RasGetEntryPropertiesW(entry.book or None, entry.name, data,
                                                   ctypes.byref(size), None, None)
            if code == _BUFFER_TOO_SMALL and size.value > len(data):
                continue
            if code in (2, 3, 623):  # Entry or phonebook removed since enumeration.
                return None
            _check(code)
            return properties

    def entries(self):
        profiles = []
        for entry in self._rows(self.api.RasEnumEntriesW, _EntryName, None, None):
            properties = self._properties(entry)
            if properties and properties.entry_type == 5 and properties.device_type.casefold() == 'pppoe':
                uses_eap = bool(properties.options_and_country[0] & 0x00020000)  # RASEO_RequireEAP
                profiles.append(_Profile(entry.name, entry.book, uses_eap, bytes(properties.guid)))
        return profiles

    def connections(self):
        return [row for row in self._rows(self.api.RasEnumConnectionsW, _Connection)
                if row.device_type.casefold() == 'pppoe']

    def status(self, handle):
        info = _Status(size=ctypes.sizeof(_Status))
        code = self.api.RasGetConnectStatusW(handle, ctypes.byref(info))
        if code == _INVALID_HANDLE:
            return None
        _check(code)
        return info

    def hangup(self, handle):
        code = self.api.RasHangUpW(handle)
        if code == _INVALID_HANDLE:
            return True
        _check(code)
        deadline = time.monotonic() + 8
        while self.status(handle) is not None:
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.1)
        return True

    def saved_parameters(self, entry):
        params = _DialParams(size=ctypes.sizeof(_DialParams), name=entry.name)
        saved = ctypes.c_int32()
        code = self.api.RasGetEntryDialParamsW(entry.book or None, ctypes.byref(params), ctypes.byref(saved))
        if code or not saved.value:
            ctypes.memset(ctypes.byref(params), 0, ctypes.sizeof(params))
            _check(code)
            raise OSError(691, '请先在 Windows 的宽带拨号连接中保存账号和密码。')
        return params

    def dial(self, entry, params, cancel):
        handle = ctypes.c_void_p()
        connected = False
        try:
            if cancel.is_set():
                return False
            code = self.api.RasDialW(None, entry.book or None, ctypes.byref(params), 0,
                                     _dial_notifier, ctypes.byref(handle))
            _check(code)
            deadline = time.monotonic() + 45
            while handle.value:
                status = self.status(handle.value)
                if status is None:
                    return False
                _check(status.error)
                if status.state == _CONNECTED:
                    connected = True
                    return True
                if status.state == _DISCONNECTED or cancel.wait(0.2):
                    return False
                if time.monotonic() >= deadline:
                    raise OSError('Windows 宽带拨号超时。')
            return False
        finally:
            # Keep a successful session alive. Release even partially allocated
            # RAS handles on failure/cancellation, including immediate dial errors.
            if handle.value and not connected:
                self.hangup(handle.value)


def list_broadband_entries():
    """Return (saved PPPoE names, active PPPoE names); excludes VPN and modem entries."""
    ras = _Ras()
    return (sorted((entry.name for entry in ras.entries()), key=str.casefold),
            sorted((conn.name for conn in ras.connections()), key=str.casefold))


def _same_entry(profile, connection):
    return (profile.name.casefold() == connection.name.casefold()
            and ntpath.normcase(profile.book) == ntpath.normcase(connection.book)
            and profile.guid == bytes(connection.entry_guid))


def reconnect_broadband(name, *, cancel=None):
    """Redial only this saved PPPoE entry, after the monitor has confirmed an outage."""
    cancel = cancel if cancel is not None else threading.Event()
    if not name or cancel.is_set():
        return False
    ras = _Ras()
    matches = [entry for entry in ras.entries() if entry.name.casefold() == name.casefold()]
    if len(matches) != 1:
        return False
    entry = matches[0]
    if entry.requires_eap:
        raise DialRequiresInteraction('此宽带连接要求 EAP 认证，请在 Windows 中手动拨号。')
    active = ras.connections()
    if active:
        # Never interrupt a different phonebook, another user, or a negotiation in progress.
        if len(active) != 1 or not _same_entry(entry, active[0]) or active[0].flags & 0xC == 0x4:
            return False
        handle = active[0].handle
        status = ras.status(handle)
        if not status or status.state != _CONNECTED or status.substate == 2 or cancel.is_set():
            return False
    # Verify saved credentials before interrupting a stale connection.
    params = ras.saved_parameters(entry)
    try:
        if cancel.is_set():
            return False
        if active and not ras.hangup(handle):
            return False
        # The user or Windows may have started another session during teardown.
        fresh = [row for row in ras.entries() if row.name.casefold() == name.casefold()]
        if fresh != [entry] or ras.connections() or cancel.is_set():
            return False
        return ras.dial(entry, params, cancel)
    finally:
        ctypes.memset(ctypes.byref(params), 0, ctypes.sizeof(params))
