"""On-demand account balances, isolated from daily claim execution."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
import time
from urllib.parse import urlsplit

from . import agentrouter, anyrouter, chatflows
from .checkin import newapi_password_session
from .network import json_request, validate_url
from .storage import SecretError, find_item, now_iso


def _failure(message, status='unavailable'):
    return {'status': status, 'message': message}


def _session_cookie(cookies, host, endpoint):
    """Only send valid cookies that belong to this specific site and path."""
    if not isinstance(cookies, list):
        return ''
    values = {}
    for cookie in cookies:
        if not isinstance(cookie, dict) or str(cookie.get('domain', '')).lstrip('.').lower() != host:
            continue
        name, value = cookie.get('name'), cookie.get('value')
        if name not in ('session', 'acw_tc', 'acw_sc__v2', 'cf_clearance', '__cf_bm'):
            continue
        path, expires = cookie.get('path', '/'), cookie.get('expires', -1)
        if not isinstance(path, str) or not path.startswith('/') or not (
                endpoint == path or endpoint.startswith(path.rstrip('/') + '/')):
            continue
        if not anyrouter._amount(expires) or (expires != -1 and expires <= time.time()):
            continue
        if isinstance(value, str) and re.fullmatch(r'[\x21\x23-\x2b\x2d-\x3a\x3c-\x5b\x5d-\x7e]+', value):
            values[name] = value
    return '; '.join(f'{name}={value}' for name, value in values.items()) if 'session' in values else ''


def _newapi_amount(quota, config):
    per_unit = config.get('quota_per_unit')
    if anyrouter._amount(per_unit) and per_unit >= 1:
        kind = config.get('quota_display_type')
        dollars = quota / per_unit
        if kind == 'USD' or (kind is None and config.get('display_in_currency') is True):
            return dollars, 'USD'
        if kind == 'CNY':
            rate = config.get('usd_exchange_rate')
            if anyrouter._amount(rate) and rate > 0:
                return dollars * rate, 'CNY'
    return quota, '站内额度'


def _live(site, secret, base):
    adapter, mode = site['adapter'], site['auth_mode']
    if adapter not in ('newapi', 'wududu', 'sign_in', 'anyrouter', 'agentrouter'):
        return _failure('此站点类型尚未提供余额查询接口。')
    expected_id = site.get('user_id') or ''
    username = ''
    headers = {'New-API-User': expected_id} if expected_id else {}
    opener = None
    if mode == 'password' and (adapter == 'sign_in' or adapter == 'anyrouter' and base != anyrouter.ORIGIN):
        username = secret.get('username')
        if not username or not secret.get('password'):
            return _failure('请填写此账号的登录用户名和密码。', 'manual_required')
        opener, error = newapi_password_session(base, secret, headers)
        if error is not None:
            if error.get('_error') == 'account_identity_mismatch':
                return _failure('站点返回的账号与此卡片不一致，请核对账号。', 'manual_required')
            return _failure('无法登录此站点，请核对账号、密码及网站验证要求。', 'manual_required')
        expected_id = headers['New-API-User']
    elif adapter == 'agentrouter' or mode == 'password':
        if adapter == 'agentrouter':
            if not (agentrouter._site_valid(site) or agentrouter._password_site(site)):
                return _failure('此 AgentRouter 卡片的站点或登录方式无效。')
            if not expected_id or secret.get('user_id') != expected_id or secret.get('provider') != site.get('login_provider'):
                if mode == 'password':
                    return _failure('请先完成一次 AgentRouter 登录签到，再查询该账号余额。', 'manual_required')
                return _failure('请先在此卡片完成官网授权，以读取该账号的余额。', 'manual_required')
            session = secret.get('storage_state') or {}
        else:
            if base != anyrouter.ORIGIN or adapter != 'anyrouter':
                return _failure('该站点的账号密码未绑定可复用的查询会话。', 'manual_required')
            session = secret.get('balance_session') or {}
            username = secret.get('username')
            if not username or not isinstance(session, dict) or session.get('username') != username:
                return _failure('此账号尚无查询会话，完成一次官网签到后即可刷新余额。', 'manual_required')
            if expected_id and session.get('user_id') != expected_id:
                return _failure('保存的会话与卡片的用户 ID 不一致，请核对账号。', 'manual_required')
            expected_id = session.get('user_id')
        if not agentrouter._user_id(expected_id):
            return _failure('查询会话缺少有效的账号 ID，请重新连接此账号。', 'manual_required')
        cookies = session.get('cookies') if isinstance(session, dict) else None
        credential = _session_cookie(cookies, urlsplit(base).hostname, '/api/user/self')
        if not credential:
            return _failure('官网查询会话缺失或已到期，请重新连接此账号。', 'manual_required')
        headers['Cookie'] = credential
    else:
        credential = secret.get('credential')
        if not isinstance(credential, str) or not credential or '\r' in credential or '\n' in credential:
            return _failure('请在站点卡片中更新登录凭据。', 'manual_required')
        if mode == 'bearer':
            headers['Authorization'] = 'Bearer ' + credential.removeprefix('Bearer ')
        else:
            return _failure('此账号的认证方式不支持余额查询。')
    if expected_id:
        if not agentrouter._user_id(expected_id):
            return _failure('请核对站点卡片中的用户 ID。', 'manual_required')
        headers['New-API-User'] = expected_id

    profile = json_request(base + '/api/user/self', headers=headers, opener=opener)
    if profile.get('success') is not True:
        if (profile.get('_status') in (401, 403) or profile.get('_error') == 'human_verification_or_invalid_response'
                or re.search(r'登录|验证|令牌|unauth|login|forbidden', str(profile.get('message', '')), re.I)):
            return _failure('站点要求登录或人工验证，请在官网核对后更新此账号的凭据。', 'manual_required')
        return _failure('未能取得账号余额，请检查网络及站点的 /api/user/self 接口。')
    data = profile.get('data')
    if not isinstance(data, dict) or not anyrouter._amount(data.get('quota')):
        return _failure('站点未返回可识别的剩余额度。')
    if ((expected_id and str(data.get('id')) != expected_id)
            or (username and data.get('username') != username)):
        return _failure('官网返回的账号与此卡片不一致，请核对账号。', 'manual_required')
    checked_at = now_iso()
    status = json_request(base + '/api/status')
    config = status.get('data') if status.get('success') is True else None
    amount, unit = _newapi_amount(data['quota'], config if isinstance(config, dict) else {})
    return {'status': 'ok', 'amount': amount, 'unit': unit, 'checked_at': checked_at}


def _previous(site, secret, history, ledger):
    if (agentrouter._site_valid(site) or agentrouter._password_site(site)) and agentrouter._user_id(site.get('user_id')):
        key, account = 'agentrouter_account', agentrouter._account(site['user_id'])
    elif (site['adapter'] == 'anyrouter' and site['auth_mode'] in ('bearer', 'password') and site['base_url'] == anyrouter.ORIGIN
          and isinstance(secret.get('username'), str) and secret['username']):
        key = 'anyrouter_account'
        account = hashlib.sha256((anyrouter.ORIGIN + '\n' + secret['username']).encode()).hexdigest()
    else:
        return None
    readings = []
    for record in history:
        if record.get(key) == account and anyrouter._amount(record.get('balance')):
            stamp = anyrouter._observed_at(record.get('balance_checked_at') or record.get('timestamp'))
            if stamp:
                readings.append((stamp, record['balance']))
    if key == 'anyrouter_account':
        try:
            for stamp, record in anyrouter._old_records(secret['username'], ledger):
                if anyrouter._amount(record.get('balance')):
                    readings.append((stamp, record['balance']))
        except (OSError, ValueError):
            pass
    if readings:
        stamp, amount = max(readings, key=lambda item: item[0])
        return {'status': 'historical', 'amount': amount, 'unit': 'USD', 'checked_at': stamp.isoformat()}
    return None


def _script_balance(site, secret):
    script = Path(site.get('script_path', ''))
    if not script.is_file() or hashlib.sha256(script.read_bytes()).hexdigest() != secret.get('script_sha256'):
        return _failure('原签到脚本已变更或缺失，请在站点配置中重新选择。')
    # Only consult a ledger belonging to this script directory, never another group's global binding.
    ledger = script.with_name('anyrouter-local-daily-log.json')
    if not ledger.is_file():
        return _failure('该脚本没有提供只读余额接口，脚本目录中也没有账号余额账本。可将账号单独添加为 AnyRouter 站点。')
    days = json.loads(ledger.read_text(encoding='utf-8-sig'))
    latest = {}
    for day in days.values() if isinstance(days, dict) else ():
        accounts = day.get('accounts') if isinstance(day, dict) else None
        if not isinstance(accounts, dict):
            continue
        for name, row in accounts.items():
            if (not isinstance(row, dict) or row.get('username') != name or row.get('login') != 'success'
                    or not anyrouter._amount(row.get('balance'))):
                continue
            stamp = anyrouter._observed_at(row.get('checkedAtUtc'))
            if stamp and (name not in latest or stamp > latest[name][0]):
                latest[name] = (stamp, row['balance'])
    if not latest:
        return _failure('原脚本账本尚无可核对的账号余额。')
    return {'status': 'historical', 'message': '显示原签到脚本账本中的最近读数。',
            'accounts': [{'name': name, 'amount': amount, 'unit': 'USD', 'checked_at': stamp.isoformat()}
                         for name, (stamp, amount) in sorted(latest.items())]}


def site_balance(store, site_id, allow_local=False, *, cancel_event=None):
    with store.lock:
        site = find_item(store, 'sites', site_id)
        history = store.read()['checkins']
        try:
            if site['auth_mode'] in ('chrome', 'cookie'):
                return _failure('此认证方式已停用，请编辑站点并重新选择认证方式。', 'manual_required')
            secret = store.get_secret('site:' + site['id']) or {}
            if not isinstance(secret, dict):
                raise SecretError()
        except SecretError:
            return _failure('无法读取此账号的本机加密凭据，请使用保存凭据的 Windows 账号。', 'manual_required')
    try:
        base = validate_url(site['base_url'], allow_local)
        if site['adapter'] == 'anyrouter-script':
            return _script_balance(site, secret)
        if site['adapter'] in chatflows.FORMATS:
            result = chatflows.balance(site, secret, allow_local=allow_local)
        elif site['adapter'] == 'anyrouter' and base == anyrouter.ORIGIN and site['auth_mode'] == 'bearer':
            result = anyrouter.token_action(site, secret, cancel_event=cancel_event)
        else:
            result = _live(site, secret, base)
        if (result['status'] != 'ok' and site['adapter'] == 'anyrouter'
                and site['auth_mode'] == 'password' and base == anyrouter.ORIGIN):
            result = anyrouter.browser_balance(store, site, secret, cancel_event=cancel_event)
        if result['status'] != 'ok':
            previous = _previous(site, secret, history, store.root / 'anyrouter-ledger.json')
            if previous:
                result = {**previous, 'message': result['message']}
        if result.get('status') in ('ok', 'historical') and anyrouter._amount(result.get('amount')):
            return _remember_balance(store, site, result)
        return result
    except (OSError, KeyError, TypeError, ValueError):
        return _failure('无法读取此账号的余额，请核对站点配置与本机记录。')


def _remember_balance(store, site, result):
    """Only attach a reading to the original account, never supersede a newer observation."""
    stamp = anyrouter._observed_at(result.get('checked_at'))
    if not stamp or not result.get('unit'):
        return result
    with store.lock:
        current = find_item(store, 'sites', site['id'])
        if any(current.get(k) != site.get(k) for k in (
                'updated_at', 'account_revision', 'adapter', 'base_url', 'auth_mode', 'user_id', 'login_provider')):
            return _failure('查询期间站点账号已更改，请刷新后重新查询。')
        previous = current.get('last_balance')
        recorded = anyrouter._observed_at(previous.get('checked_at')) if isinstance(previous, dict) else None
        if recorded and recorded >= stamp:
            return result
        cached = {k: result[k] for k in ('amount', 'unit', 'checked_at')}

        def save(state):
            row = next(item for item in state['sites'] if item['id'] == site['id'])
            row['last_balance'] = cached

        store.update(save)
        return result
