"""Status-first daily rewards. Credentials and browser actions stay on the selected site."""
import json
import math
import os
from pathlib import Path
import re
import subprocess
from urllib.parse import urlsplit

from .network import json_request, validate_url
from .storage import now_iso


ORIGIN = 'https://ai.chatflowsai.com'
CHECKIN_PATH = '/api/checkin'
STATUS_PATH = CHECKIN_PATH + '/status'
UNIT = '站内额度'
LIGHT_ORIGIN = 'https://gogo.aiqingxiang.xyz'
FORMATS = {
    'chatflows': {'status_path': STATUS_PATH, 'checkin_path': CHECKIN_PATH,
                  'page_path': '/custom/daily-checkin', 'reset_time': '12:00'},
    'check_in': {'status_path': '/api/v1/check-in/status', 'checkin_path': '/api/v1/check-in',
                 'page_path': '/check-in', 'reset_time': '00:00'},
}


def settings(site, *, allow_local=False):
    base = validate_url(site.get('base_url'), allow_local)
    if (urlsplit(base).path or '@' in base
            or not re.fullmatch(r'https?://[a-zA-Z0-9.-]+(?::[0-9]+)?', base)):
        raise ValueError('请填写站点根地址，签到页面和接口路径请分别填写。')
    defaults = FORMATS[site.get('adapter', 'chatflows')]
    result = {key: site.get(key) or default for key, default in defaults.items()}
    for key in ('status_path', 'checkin_path', 'page_path'):
        path = result[key]
        if (not isinstance(path, str) or not re.fullmatch(r'/[a-zA-Z0-9_-][a-zA-Z0-9_./-]{0,240}', path)
                or '//' in path or '..' in path or '/./' in path
                or (key != 'page_path' and not path.startswith('/api/'))):
            raise ValueError('路径必须位于当前站点内，接口路径需以 /api/ 开头。')
    if not isinstance(result['reset_time'], str) or not re.fullmatch(r'(?:[01]\d|2[0-3]):[0-5]\d', result['reset_time']):
        raise ValueError('签到重置时间必须为 HH:MM。')
    return result


def uses_current_chrome(site):
    return (site.get('adapter') in FORMATS and site.get('auth_mode') == 'chrome'
            and (site.get('base_url') == ORIGIN or bool(site.get('page_path'))))


def _chrome_action(mode, site):
    """Run the packaged UI helper without passing credentials or retaining page content."""
    checkin = mode == 'checkin'
    name = 'ChatFlowsAI' if site['base_url'] == ORIGIN else '本站'
    paths = settings(site)
    failed = 'error' if checkin else 'unavailable'
    unknown = {'status': 'unverified' if checkin else 'unavailable',
               'message': '未能从 Chrome 核实签到结果，请查看官网签到页面。'}
    powershell = Path(os.environ.get('SystemRoot', r'C:\Windows')) / 'System32/WindowsPowerShell/v1.0/powershell.exe'
    helper = Path(__file__).with_name('chatflows_chrome.ps1')
    try:
        proc = subprocess.run([str(powershell), '-NoLogo', '-NoProfile', '-NonInteractive', '-STA',
                               '-WindowStyle', 'Hidden', '-ExecutionPolicy', 'Bypass', '-File', str(helper),
                               '-SiteOrigin', site['base_url'], '-PagePath', paths['page_path'],
                               '-Format', site['adapter'], '-Mode', mode],
                              stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=100,
                              creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0)
    except OSError:
        return {'status': failed, 'message': '无法启动浏览器签到组件，请检查本机 Windows PowerShell。'}
    except subprocess.TimeoutExpired:
        return unknown
    if proc.returncode or len(proc.stdout) > 8192:
        return unknown
    try:
        result = json.loads(proc.stdout.decode('utf-8-sig'))
    except (UnicodeError, ValueError, RecursionError):
        return unknown
    if not isinstance(result, dict):
        return unknown
    status = result.get('status')
    if checkin and status == 'already':
        return {'status': 'already', 'message': '官网显示本轮已签到。'}
    if checkin and status == 'success':
        if 'reward' not in result:
            return {'status': 'success', 'message': f'{name} 官网已确认本轮签到。'}
        reward = _number(result.get('reward'))
        if reward is None or reward < 0:
            return unknown
        return {'status': 'success', 'message': '官网已确认签到并发放奖励。',
                'reward': reward, 'reward_unit': UNIT}
    if not checkin and status == 'ok':
        amount = _number(result.get('amount'))
        if amount is None:
            return unknown
        return {'status': 'ok', 'amount': amount, 'unit': UNIT, 'checked_at': now_iso()}
    messages = {'LOGIN_REQUIRED': '请在当前 Chrome 中登录该站点并完成官网验证。',
                'CHROME_MISSING': '未能打开 Chrome，请确认此 Windows 桌面已安装 Chrome。',
                'BUSY': 'Chrome 正在查询此站点，请稍后再试。',
                'SESSION_LOCKED': '请解锁 Windows 桌面，再使用当前 Chrome 会话。',
                'NETWORK_ERROR': 'Chrome 未能加载站点，请检查网络或稍后再试。',
                'PAGE_CHANGED': '未能识别 Chrome 中的签到页面，请打开官网核对。'}
    code = result.get('code')
    if not isinstance(code, str) or code not in messages:
        return unknown
    if status == 'manual_required':
        failed = 'manual_required'
    elif checkin and status == 'unverified':
        failed = 'unverified'
    return {'status': failed, 'message': messages[code]}


def _problem(response, status):
    error = response.get('_error')
    if (response.get('_status') in (401, 403) or response.get('code') in (401, 403)
            or error in ('human_verification_or_invalid_response', 'redirect_blocked')):
        return {'status': 'manual_required', 'message': '请在官网完成登录验证，并检查站点凭据。'}
    if error or type(response.get('code')) is not int or response['code'] != 0:
        return {'status': status, 'message': '未能确认签到结果，请查看官网。'
                if status == 'unverified' else '未能读取签到状态，请检查签到方式和状态接口。'}
    return None


def _auth_headers(site, secret, status):
    mode = site.get('auth_mode')
    secret = secret or {}
    if site.get('base_url') != secret.get('origin', ORIGIN) or mode not in ('bearer', 'password'):
        return None, {'status': status, 'message': '站点地址或认证方式已改变，请重新保存登录凭据。'}
    token = secret.get('credential')
    if mode == 'password':
        email, password = secret.get('username'), secret.get('password')
        if not email or not password:
            return None, {'status': 'manual_required', 'message': '请填写本站注册邮箱和密码。'}
        login = json_request(site['base_url'] + '/api/v1/auth/login', method='POST', data={'email': email, 'password': password})
        if login.get('_status') in (400, 401, 403, 422) or login.get('code') in (400, 401, 403, 422):
            return None, {'status': 'manual_required', 'message': '请检查邮箱和密码；若官网要求验证，请使用官网登录令牌。'}
        problem = _problem(login, status)
        if problem:
            return None, problem
        data = login.get('data')
        if not isinstance(data, dict) or data.get('requires_2fa') is True:
            return None, {'status': 'manual_required', 'message': '请在官网完成登录验证后，使用登录令牌连接。'}
        token = data.get('access_token')
        user = data.get('user')
        if isinstance(user, dict) and user.get('email') and str(user['email']).casefold() != email.casefold():
            return None, {'status': 'manual_required', 'message': '站点返回的登录账号与所填邮箱不符。'}
    token = token.strip() if isinstance(token, str) else ''
    if token.lower().startswith('bearer '):
        token = token[7:].strip()
    if not token or not token.isascii() or not token.isprintable() or ' ' in token:
        return None, {'status': 'manual_required', 'message': '请在官网登录后，更新站点登录令牌。'}
    return {'Authorization': 'Bearer ' + token, 'Content-Type': 'application/json'}, None


def _number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        amount = float(value)
    except (ValueError, OverflowError):
        return None
    return amount if math.isfinite(amount) else None


def balance(site, secret, *, allow_local=False):
    if uses_current_chrome(site):
        return _chrome_action('balance', site)
    paths = settings(site, allow_local=allow_local)
    headers, problem = _auth_headers(site, secret, 'unavailable')
    if problem:
        return problem
    response = json_request(site['base_url'] + paths['status_path'], headers=headers)
    problem = _problem(response, 'unavailable')
    if problem:
        return problem
    data = response.get('data')
    amount = _number(data.get('balance')) if isinstance(data, dict) else None
    if amount is None:
        return {'status': 'unavailable', 'message': '站点未返回可识别的余额。'}
    return {'status': 'ok', 'amount': amount, 'unit': UNIT, 'checked_at': now_iso()}


def checkin(site, secret, *, allow_local=False):
    if uses_current_chrome(site):
        return _chrome_action('checkin', site)
    paths = settings(site, allow_local=allow_local)
    headers, problem = _auth_headers(site, secret, 'error')
    if problem:
        return problem
    response = json_request(site['base_url'] + paths['status_path'], headers=headers)
    problem = _problem(response, 'error')
    if problem:
        return problem
    data = response.get('data')
    data = data if isinstance(data, dict) else {}
    light = site.get('adapter') == 'check_in'
    if light and data.get('enabled') is not True:
        return {'status': 'unverified', 'message': '站点未确认签到功能已开启，已跳过领取。'}
    available = data.get('can_checkin')
    if light:
        signed = data.get('checked_in_today')
        available = not signed if isinstance(signed, bool) else None
    if available is False:
        return {'status': 'already', 'message': '站点已确认本轮已签到。'}
    if available is not True:
        return {'status': 'unverified', 'message': '未识别本轮签到状态，请检查所选签到方式。已跳过领取。'}

    # The official button submits an empty-body POST. An uncertain submission is never retried here.
    response = json_request(site['base_url'] + paths['checkin_path'], method='POST', headers=headers)
    if not light and (response.get('_status') == 409 or response.get('code') == 409):
        return {'status': 'already', 'message': '站点已确认本轮已签到。'}
    problem = _problem(response, 'unverified')
    if problem:
        return problem
    data = response.get('data')
    if light and isinstance(data, dict) and data.get('already_checked_in') is True:
        return {'status': 'already', 'message': '站点已确认今日已签到。'}
    reward = _number(data.get('reward_amount' if light else 'amount')) if isinstance(data, dict) else None
    if reward is None or reward < 0:
        return {'status': 'unverified', 'message': '站点未返回有效奖励，请查看官网确认本轮签到。'}
    return {'status': 'success', 'message': '站点已确认签到并发放奖励。', 'reward': reward, 'reward_unit': UNIT}
