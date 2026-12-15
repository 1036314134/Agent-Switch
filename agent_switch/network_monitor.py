"""Periodic Internet checks and opt-in Windows broadband redial."""
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import threading
import time

from .network_recovery import DialRequiresInteraction, list_broadband_entries, probe_internet, reconnect_broadband
from .storage import now_iso


DEFAULT_INTERVAL_SECONDS = 60
_CONFIRM_OFFLINE_SECONDS = 10
_VERIFY_REDIAL_SECONDS = 5
_FIRST_RETRY_SECONDS = 60
_MAX_RETRY_SECONDS = 900


def _after(seconds):
    return (datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat()


def validate_settings(enabled, interval_seconds, profile=''):
    if not isinstance(enabled, bool):
        raise ValueError('请选择是否启用断网重连。')
    if type(interval_seconds) is not int or not 15 <= interval_seconds <= 3600:
        raise ValueError('检测间隔须为 15 到 3600 秒的整数。')
    if not isinstance(profile, str) or len(profile) > 256 or any(ord(ch) < 32 for ch in profile):
        raise ValueError('宽带连接名称无效。')


def _matching_names(names, target):
    folded = target.casefold()
    return [name for name in names if name.casefold() == folded]


@dataclass
class _Session:
    profile: str
    cancel: threading.Event = field(default_factory=threading.Event)
    last_active: str = ''
    offline_checks: int = 0
    retry_after: float = 0
    retry_delay: int = _FIRST_RETRY_SECONDS

    def dial_target(self, saved, active):
        if len(active) > 1:
            return None, '当前有多个活动宽带连接，已暂停自动重拨。'
        if self.profile:
            if active and active[0].casefold() != self.profile.casefold():
                return None, '当前使用了其他宽带连接，已暂停自动重拨。'
            target = self.profile
        elif active:
            target = active[0]
        elif self.last_active and _matching_names(saved, self.last_active):
            target = self.last_active
        elif len({name.casefold() for name in saved}) == 1:
            target = saved[0]
        elif saved:
            return None, '有多个已保存的宽带连接，请在设置中选择要重拨的连接。'
        else:
            return None, '未找到已保存的 PPPoE 宽带连接。请先在 Windows 中配置宽带拨号。'
        matches = _matching_names(saved, target)
        if len(matches) > 1:
            return None, 'Windows 中有同名宽带连接。请将要重拨的连接改为唯一名称并在此重新选择。'
        if not matches:
            return None, '找不到指定的宽带连接，请在设置中重新选择。'
        return matches[0], ''


class NetworkMonitor:
    def __init__(self, *, probe=probe_internet, entries=list_broadband_entries,
                 reconnect=reconnect_broadband, monotonic=time.monotonic):
        self._probe = probe
        self._entries = entries
        self._reconnect = reconnect
        self._monotonic = monotonic
        self._condition = threading.Condition()
        self._thread = None
        self._session = None
        self._recovering = False
        self._closed = False
        self._status = dict(enabled=False, interval_seconds=DEFAULT_INTERVAL_SECONDS, profile='',
                            state='disabled', message='断网重连已关闭。', last_checked_at=None, last_attempt_at=None,
                            next_check_at=None, retry_not_before=None, attempts=0)

    def status(self, *, entries=None):
        with self._condition:
            status = dict(self._status)
            if entries is not None and self._session:
                status['target'], status['target_error'] = self._session.dial_target(*entries)
            return status

    def probe_once(self):
        """A user-requested diagnostic never advances the automatic redial policy."""
        with self._condition:
            if self._closed:
                raise ValueError('网络监测已停止。')
        try:
            result = self._probe()
        except Exception:
            result = 'unknown'
        return {'result': result, 'checked_at': now_iso()}

    def configure(self, enabled, interval_seconds, profile=''):
        validate_settings(enabled, interval_seconds, profile)
        with self._condition:
            if self._closed:
                raise RuntimeError('网络监测已停止。')
            if enabled != self._status['enabled'] or profile != self._status['profile']:
                if self._session:
                    self._session.cancel.set()
                self._session = _Session(profile) if enabled else None
                self._status.update(state='checking' if enabled else 'disabled',
                                    message='正在检测互联网连接。' if enabled else '断网重连已关闭。',
                                    last_checked_at=None, last_attempt_at=None,
                                    next_check_at=None, retry_not_before=None, attempts=0)
            self._status.update(enabled=enabled, interval_seconds=interval_seconds, profile=profile)
            if enabled and self._thread is None:
                self._thread = threading.Thread(target=self._run, name='network-monitor', daemon=True)
                self._thread.start()
            self._condition.notify_all()
            return dict(self._status)

    def close(self):
        with self._condition:
            self._closed = True
            if self._session:
                self._session.cancel.set()
            self._session = None
            self._status.update(enabled=False, state='disabled', message='网络监测已停止。',
                                next_check_at=None, retry_not_before=None, attempts=0)
            # RAS can take up to eight seconds to release a port after cancellation.
            wait_seconds = 10 if self._recovering else 1
            self._condition.notify_all()
        if self._thread:
            self._thread.join(timeout=wait_seconds)

    def _publish(self, session, state, message, **updates):
        with self._condition:
            if self._session is not session:
                return False
            self._status.update(state=state, message=message, **updates)
            return True

    def _run(self):
        while True:
            with self._condition:
                self._condition.wait_for(lambda: self._closed or self._session is not None)
                if self._closed:
                    return
                session = self._session
                interval = self._status['interval_seconds']
                self._status['next_check_at'] = None
            try:
                delay = self._check(session, interval)
            except Exception:
                # Keep future checks alive without exposing OS or network response details.
                session.offline_checks = 0
                self._publish(session, 'unavailable', '本次检测失败，将在下次检测时重试。', last_checked_at=now_iso())
                delay = interval
            with self._condition:
                if self._session is not session:
                    continue
                self._status['next_check_at'] = _after(delay)
                # Changing the routine interval must not skip the outage confirmation or dial verification.
                fixed_delay = session.offline_checks == 1 or self._status['state'] == 'reconnecting'
                self._condition.wait_for(lambda: session.cancel.is_set() or
                                         (not fixed_delay and self._status['interval_seconds'] != interval),
                                         timeout=delay)

    def _check(self, session, interval):
        if session.cancel.is_set():
            return interval
        outcome = self._probe()
        checked_at = now_iso()
        if session.cancel.is_set():
            return interval
        if outcome != 'offline':
            session.offline_checks = 0
        if outcome == 'online':
            session.retry_delay = _FIRST_RETRY_SECONDS
            session.retry_after = 0
            if not session.profile:
                try:
                    saved, active = self._entries()
                    if active:
                        matches = _matching_names(saved, active[0])
                        session.last_active = matches[0] if len(active) == len(matches) == 1 else ''
                    elif not _matching_names(saved, session.last_active):
                        session.last_active = ''
                except OSError:
                    pass  # Online status remains valid when Windows RAS is unavailable.
            self._publish(session, 'online', '互联网连接正常。', last_checked_at=checked_at,
                          retry_not_before=None, attempts=0)
        elif outcome == 'portal':
            self._publish(session, 'portal', '网络需要网页登录。请在浏览器中完成认证，软件会继续检测。',
                          last_checked_at=checked_at)
        elif outcome == 'offline':
            session.offline_checks += 1
            if session.offline_checks == 1:
                self._publish(session, 'offline', '未检测到互联网连接，10 秒后再次确认。', last_checked_at=checked_at)
                return _CONFIRM_OFFLINE_SECONDS
            remaining = session.retry_after - self._monotonic()
            if remaining > 0:
                self._publish(session, 'offline', '互联网尚未恢复，等待下次重拨。', last_checked_at=checked_at)
                return min(interval, remaining)
            return self._recover(session, interval, checked_at)
        else:
            self._publish(session, 'unavailable', '暂时无法确认互联网状态，将在下次检测时重试。', last_checked_at=checked_at)
        return interval

    def _recover(self, session, interval, checked_at):
        try:
            saved, active = self._entries()
        except OSError:
            self._publish(session, 'unavailable', '互联网连接中断，无法读取 Windows 宽带连接。', last_checked_at=checked_at)
            return interval
        target, message = session.dial_target(saved, active)
        if not target:
            self._publish(session, 'unavailable', message, last_checked_at=checked_at)
            return interval
        with self._condition:
            if self._session is not session:
                return interval
            self._status.update(state='reconnecting', message='正在重新拨号。',
                                last_checked_at=checked_at, last_attempt_at=now_iso(), retry_not_before=None,
                                attempts=self._status['attempts'] + 1)
            self._recovering = True
        try:
            accepted = self._reconnect(target, cancel=session.cancel)
        except DialRequiresInteraction:
            self._publish(session, 'unavailable', '此宽带连接要求 EAP 认证，请在 Windows 中手动拨号。')
            return interval
        except OSError as exc:
            accepted = False
            if exc.errno == 691:
                message = '宽带认证失败（错误 691）。请在 Windows 中检查已保存的宽带账号和密码。'
            elif isinstance(exc.errno, int):
                message = f'Windows 宽带拨号失败（错误 {exc.errno}），稍后将重试。'
            else:
                message = 'Windows 宽带拨号失败，稍后将重试。'
        else:
            message = '宽带连接状态已变化，本次未能重拨。稍后将重试。'
        finally:
            with self._condition:
                self._recovering = False
        delay = session.retry_delay
        session.retry_after = self._monotonic() + delay
        session.retry_delay = min(_MAX_RETRY_SECONDS, delay * 2)
        if accepted:
            self._publish(session, 'reconnecting', '已完成拨号请求，正在等待互联网连接恢复。',
                          retry_not_before=_after(delay))
            return _VERIFY_REDIAL_SECONDS
        self._publish(session, 'offline', message, retry_not_before=_after(delay))
        return min(interval, delay)
