"""ChatFlowsAI's website check-in and balance queries."""
import json
import math
import os
from pathlib import Path
import subprocess

from .network import json_request
from .storage import now_iso


ORIGIN = 'https://ai.chatflowsai.com'
CHECKIN_PATH = '/api/checkin'
STATUS_PATH = CHECKIN_PATH + '/status'
UNIT = '站内额度'


def uses_current_chrome(site):
    return (site.get('adapter') == 'chatflows' and site.get('auth_mode') == 'chrome'
            and site.get('base_url') == ORIGIN)


def _chrome_action(mode):
    """Run the packaged UI helper without passing credentials or retaining page content."""
    checkin = mode == 'checkin'
    failed = 'error' if checkin else 'unavailable'
    unknown = {'status': 'unverified' if checkin else 'unavailable',
               'message': '未能从 Chrome 核实 ChatFlowsAI 的结果，请查看官网签到页面。'}
    powershell = Path(os.environ.get('SystemRoot', r'C:\Windows')) / 'System32/WindowsPowerShell/v1.0/powershell.exe'
    helper = Path(__file__).with_name('chatflows_chrome.ps1')
    try:
        proc = subprocess.run([str(powershell), '-NoLogo', '-NoProfile', '-NonInteractive', '-STA',
                               '-WindowStyle', 'Hidden', '-ExecutionPolicy', 'Bypass', '-File', str(helper), '-Mode', mode],
                              stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=100,
                              creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0)
    except OSError:
        return {'status': failed, 'message': '无法启动 ChatFlowsAI 签到组件，请检查本机 Windows PowerShell。'}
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
        return {'status': 'already', 'message': 'ChatFlowsAI 官网显示本轮已签到。'}
    if checkin and status == 'success':
        if 'reward' not in result:
            return {'status': 'success', 'message': 'ChatFlowsAI 官网已确认本轮签到。'}
        reward = _number(result.get('reward'))
        if reward is None or reward < 0:
            return unknown
        return {'status': 'success', 'message': 'ChatFlowsAI 官网已确认签到并发放奖励。',
                'reward': reward, 'reward_unit': UNIT}
    if not checkin and status == 'ok':
        amount = _number(result.get('amount'))
        if amount is None:
            return unknown
        return {'status': 'ok', 'amount': amount, 'unit': UNIT, 'checked_at': now_iso()}
    messages = {'LOGIN_REQUIRED': '请在当前 Chrome 中登录 ChatFlowsAI 并完成官网验证。',
                'CHROME_MISSING': '未能打开 Chrome，请确认此 Windows 桌面已安装 Chrome。',
                'BUSY': 'Chrome 正在查询此站点，请稍后再试。',
                'SESSION_LOCKED': '请解锁 Windows 桌面，再使用当前 Chrome 会话。',
                'NETWORK_ERROR': 'Chrome 未能加载 ChatFlowsAI，请检查网络或稍后再试。',
                'PAGE_CHANGED': '未能识别 Chrome 中的 ChatFlowsAI 签到页面，请打开官网核对。'}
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
        return {'status': 'manual_required', 'message': '请在 ChatFlowsAI 官网完成登录验证，并检查站点凭据。'}
    if error or type(response.get('code')) is not int or response['code'] != 0:
        return {'status': status, 'message': '未能从 ChatFlowsAI 确认签到结果，请查看官网。'
                if status == 'unverified' else '未能读取 ChatFlowsAI 站点状态，请稍后再试。'}
    return None


def _auth_headers(site, secret, status):
    mode = site.get('auth_mode')
    if site.get('base_url') != ORIGIN or mode not in ('bearer', 'password'):
        return None, {'status': status, 'message': '请检查 ChatFlowsAI 官方站点地址和认证方式。'}
    secret = secret or {}
    token = secret.get('credential')
    if mode == 'password':
        email, password = secret.get('username'), secret.get('password')
        if not email or not password:
            return None, {'status': 'manual_required', 'message': '请填写 ChatFlowsAI 注册邮箱和密码。'}
        login = json_request(ORIGIN + '/api/v1/auth/login', method='POST', data={'email': email, 'password': password})
        if login.get('_status') in (400, 401, 403, 422) or login.get('code') in (400, 401, 403, 422):
            return None, {'status': 'manual_required', 'message': '请检查邮箱和密码；若官网要求验证，请使用官网登录令牌。'}
        problem = _problem(login, status)
        if problem:
            return None, problem
        data = login.get('data')
        if not isinstance(data, dict) or data.get('requires_2fa') is True:
            return None, {'status': 'manual_required', 'message': '请在 ChatFlowsAI 官网完成登录验证后，使用登录令牌连接。'}
        token = data.get('access_token')
        user = data.get('user')
        if isinstance(user, dict) and user.get('email') and str(user['email']).casefold() != email.casefold():
            return None, {'status': 'manual_required', 'message': 'ChatFlowsAI 返回的登录账号与所填邮箱不符。'}
    token = token.strip() if isinstance(token, str) else ''
    if token.lower().startswith('bearer '):
        token = token[7:].strip()
    if not token or not token.isascii() or not token.isprintable() or ' ' in token:
        return None, {'status': 'manual_required', 'message': '请在 ChatFlowsAI 官网登录后，更新站点登录令牌。'}
    return {'Authorization': 'Bearer ' + token, 'Content-Type': 'application/json'}, None


def _number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        amount = float(value)
    except (ValueError, OverflowError):
        return None
    return amount if math.isfinite(amount) else None


def balance(site, secret):
    if uses_current_chrome(site):
        return _chrome_action('balance')
    headers, problem = _auth_headers(site, secret, 'unavailable')
    if problem:
        return problem
    response = json_request(ORIGIN + STATUS_PATH, headers=headers)
    problem = _problem(response, 'unavailable')
    if problem:
        return problem
    data = response.get('data')
    amount = _number(data.get('balance')) if isinstance(data, dict) else None
    if amount is None:
        return {'status': 'unavailable', 'message': 'ChatFlowsAI 未返回可识别的余额。'}
    return {'status': 'ok', 'amount': amount, 'unit': UNIT, 'checked_at': now_iso()}


def checkin(site, secret):
    # ChatFlowsAI resets at noon in Shanghai. Its status determines the active period.
    if uses_current_chrome(site):
        return _chrome_action('checkin')
    headers, problem = _auth_headers(site, secret, 'error')
    if problem:
        return problem
    response = json_request(ORIGIN + STATUS_PATH, headers=headers)
    problem = _problem(response, 'error')
    if problem:
        return problem
    data = response.get('data')
    available = data.get('can_checkin') if isinstance(data, dict) else None
    if available is False:
        return {'status': 'already', 'message': 'ChatFlowsAI 已确认本轮已签到。'}
    if available is not True:
        return {'status': 'unverified', 'message': 'ChatFlowsAI 未返回本轮签到状态，已跳过提交。'}

    # The official button submits an empty-body POST. An uncertain submission is never retried here.
    response = json_request(ORIGIN + CHECKIN_PATH, method='POST', headers=headers)
    if response.get('_status') == 409 or response.get('code') == 409:
        return {'status': 'already', 'message': 'ChatFlowsAI 已确认本轮已签到。'}
    problem = _problem(response, 'unverified')
    if problem:
        return problem
    data = response.get('data')
    reward = _number(data.get('amount')) if isinstance(data, dict) else None
    if reward is None or reward < 0:
        return {'status': 'unverified', 'message': 'ChatFlowsAI 未返回有效奖励，请查看官网确认本轮签到。'}
    return {'status': 'success', 'message': 'ChatFlowsAI 已确认签到并发放奖励。', 'reward': reward, 'reward_unit': UNIT}
