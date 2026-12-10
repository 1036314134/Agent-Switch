"""AnyRouter's official browser sign-in and per-account credit verification."""
from __future__ import annotations

from datetime import datetime
import hashlib
import json
import math
import os
from pathlib import Path
import shutil
import signal
import subprocess
import threading

from .storage import find_item, local_now, now_iso


ORIGIN = 'https://anyrouter.top'
HELPER = Path(__file__).with_name('anyrouter_login.cjs')
DAILY_CREDIT = 25
_active_processes = set()
_process_lock = threading.Lock()


def _result(status, message, **extra):
    return {'status': status, 'message': message, 'reward': None, **extra}


def _amount(value):
    return type(value) in (int, float) and abs(value) <= 2**53 and math.isfinite(value)


def _snapshot(record):
    balance, usage = record.get('balance'), record.get('historicUsage')
    if _amount(balance) and _amount(usage) and usage >= 0:
        # The original daily ledger recorded each USD amount to the nearest cent.
        return math.floor(balance * 100 + 0.5) / 100, math.floor(usage * 100 + 0.5) / 100
    return None


def _observed_at(text):
    if isinstance(text, str):
        try:
            stamp = datetime.fromisoformat(text)
            if stamp.tzinfo is not None:
                return stamp.astimezone()
        except (ValueError, OverflowError, OSError):
            pass
    return None


def _old_records(username, ledger_link):
    if ledger_link is None:
        return []
    try:
        binding = json.loads(Path(ledger_link).read_text(encoding='utf-8-sig'))
        if not isinstance(binding, dict) or not isinstance(binding.get('accounts'), list):
            raise ValueError('invalid ledger binding')
        if not all(isinstance(name, str) and name for name in binding['accounts']):
            raise ValueError('invalid ledger accounts')
        if username not in binding['accounts']:
            return []
        path = binding.get('path')
        if not isinstance(path, str) or not Path(path).is_absolute() or path.startswith(('\\\\', '//')):
            raise ValueError('invalid ledger path')
        ledger = json.loads(Path(path).read_text(encoding='utf-8-sig'))
    except FileNotFoundError:
        return []
    if not isinstance(ledger, dict):
        raise ValueError('invalid legacy ledger')
    records = []
    for day in ledger.values():
        accounts = day.get('accounts') if isinstance(day, dict) else None
        if not isinstance(accounts, dict):
            raise ValueError('invalid ledger entries')
        if username not in accounts:
            continue
        item = accounts[username]
        if not isinstance(item, dict) or item.get('username') != username:
            raise ValueError('invalid account entry')
        if item.get('login') == 'success':
            stamp = _observed_at(item.get('checkedAtUtc'))
            if not stamp:
                raise ValueError('invalid entry timestamp')
            records.append((stamp, item))
    return records


def _kill_process_tree(process):
    try:
        if os.name == 'nt':
            if process.poll() is not None:
                return
            taskkill = Path(os.environ.get('SystemRoot', r'C:\Windows')) / 'System32' / 'taskkill.exe'
            subprocess.run([str(taskkill), '/F', '/T', '/PID', str(process.pid)],
                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           creationflags=subprocess.CREATE_NO_WINDOW, timeout=5, check=True)
        else:
            os.killpg(process.pid, signal.SIGKILL)
    except (OSError, subprocess.SubprocessError):
        try:
            process.kill()
        except OSError:
            pass
    try:
        process.wait(timeout=3)
    except (OSError, subprocess.SubprocessError):
        pass


def close_active_processes():
    with _process_lock:
        for process in _active_processes:
            _kill_process_tree(process)
        _active_processes.clear()


def run_node(args, *, timeout, input_data=None, cwd=None, cancel_event=None):
    with _process_lock:
        if cancel_event is not None and cancel_event.is_set():
            return None
        process = subprocess.Popen(
            args, stdin=subprocess.PIPE if input_data is not None else None,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, cwd=cwd,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0,
            start_new_session=os.name != 'nt')
        _active_processes.add(process)
    with process:
        finished = False
        try:
            stdout, _ = process.communicate(input=input_data, timeout=timeout)
            finished = True
            if cancel_event is not None and cancel_event.is_set():
                return None
            return subprocess.CompletedProcess(args, process.returncode, stdout)
        except subprocess.TimeoutExpired:
            return None
        finally:
            with _process_lock:
                if process in _active_processes:
                    if not finished:
                        _kill_process_tree(process)
                    _active_processes.remove(process)


def _login(username, password, *, balance_only=False, cancel_event=None):
    payload = {'username': username, 'password': password}
    if balance_only:
        payload['mode'] = 'balance'
    return _run_helper(HELPER, payload, cancel_event=cancel_event)


def _run_helper(helper, payload, *, timeout=180, cancel_event=None):
    node = shutil.which('node')
    if not node:
        bundled = (Path.home() / '.cache' / 'codex-runtimes' / 'codex-primary-runtime'
                   / 'dependencies' / 'node' / 'bin' / 'node.exe')
        if not bundled.is_file():
            return {'status': 'error', 'code': 'NODE_UNAVAILABLE'}
        node = str(bundled)
    if not helper.is_file():
        return {'status': 'error', 'code': 'HELPER_UNAVAILABLE'}
    try:
        response = run_node([node, str(helper)], input_data=json.dumps(payload).encode(),
                            timeout=timeout, cancel_event=cancel_event)
    except OSError:
        return {'status': 'error', 'code': 'NODE_UNAVAILABLE'}
    if response is not None and response.returncode == 0 and len(response.stdout) <= 64 * 1024:
        try:
            result = json.loads(response.stdout)
            if isinstance(result, dict):
                return result
        except (ValueError, UnicodeError):
            pass
    return {'status': 'unverified', 'code': 'LOGIN_RESULT_UNKNOWN'}


def token_action(site, secret, *, day=None, cancel_event=None):
    if site.get('base_url') != ORIGIN or site.get('adapter') != 'anyrouter' or site.get('auth_mode') != 'bearer':
        return _result('manual_required', '请在站点卡片中设置 AnyRouter 官网个人访问令牌。')
    result = _run_helper(HELPER.with_name('anyrouter_checkin.cjs'),
                         {'mode': 'checkin' if day else 'balance', 'day': day,
                          'token': secret.get('credential'), 'userId': site.get('user_id'),
                          'username': secret.get('username')}, timeout=360, cancel_event=cancel_event)
    if not result.get('message') and result.get('status') != 'ok':
        messages = {'NODE_UNAVAILABLE': '未找到 Node.js，无法启动 AnyRouter 账号查询。',
                    'HELPER_UNAVAILABLE': '软件包中缺少 AnyRouter 签到组件。'}
        return _result('unverified' if day else 'unavailable',
                       messages.get(result.get('code'), '未能核实官网结果，请稍后再查询。'))
    if result.get('status') == 'ok':
        result['checked_at'] = now_iso()
    return result


def save_balance_session(store, site, secret, session):
    if (not isinstance(session, dict) or session.get('username') != secret['username']
            or not isinstance(session.get('user_id'), str) or not session['user_id'].isdigit()
            or not isinstance(session.get('cookies'), list)):
        return
    # In-flight requests must not attach a session to an edited or removed account.
    try:
        with store.lock:
            current = find_item(store, 'sites', site['id'])
            key = 'site:' + site['id']
            if (all(current.get(k) == site.get(k) for k in ('adapter', 'base_url', 'auth_mode', 'user_id'))
                    and store.get_secret(key) == secret):
                store.put_secret(key, {**secret, 'balance_session': session})
    except (OSError, ValueError):
        # Caching is optional; preserve the outcome of the successful query or claim.
        pass


def browser_balance(store, site, secret, *, cancel_event=None):
    username, password = secret.get('username'), secret.get('password')
    if site.get('base_url') != ORIGIN or site.get('adapter') != 'anyrouter' or site.get('auth_mode') != 'password':
        return {'status': 'unavailable', 'message': '此账号未配置 AnyRouter 官网登录。'}
    if not isinstance(username, str) or not username or not isinstance(password, str) or not password:
        return {'status': 'manual_required', 'message': '请填写此账号的 AnyRouter 用户名和密码。'}
    result = _login(username, password, balance_only=True, cancel_event=cancel_event)
    if result.get('status') == 'observed' and _amount(result.get('balance')):
        if (result.get('username') == username and isinstance(result.get('user_id'), str)
                and result['user_id'].isdigit() and (not site.get('user_id') or site['user_id'] == result['user_id'])):
            save_balance_session(store, site, secret, result.get('balance_session'))
            return {'status': 'ok', 'amount': result['balance'], 'unit': 'USD', 'checked_at': now_iso()}
        return {'status': 'manual_required', 'message': '官网返回的账号与此卡片不一致，请核对登录信息。'}
    if result.get('status') == 'manual_required':
        return {'status': 'manual_required', 'message': 'AnyRouter 官网要求人工验证，请打开站点完成验证。'}
    if result.get('code') == 'LOGIN_FAILED':
        return {'status': 'manual_required', 'message': 'AnyRouter 登录失败，请核对此账号的用户名和密码。'}
    if result.get('code') in ('NODE_UNAVAILABLE', 'PLAYWRIGHT_UNAVAILABLE', 'CHROME_UNAVAILABLE', 'HELPER_UNAVAILABLE'):
        return {'status': 'unavailable', 'message': '无法启动 AnyRouter 查询组件，请检查本机 Chrome、Node.js 和 Playwright。'}
    return {'status': 'unavailable', 'message': '未能从 AnyRouter 官网核实当前账号的余额。'}


def _reuse(record, site_id):
    if record.get('site_id') == site_id:
        return {**record, 'reused_record': True}
    # Each card keeps its own history even when two cards use the same account.
    fields = ('status', 'message', 'reward', 'reward_unit', 'anyrouter_account',
              'anyrouter_done_for_day', 'claim', 'balance', 'historicUsage')
    copied = {key: record[key] for key in fields if key in record}
    if 'balance' in copied:
        copied['balance_checked_at'] = record.get('balance_checked_at') or record.get('timestamp')
    return copied


def browser_checkin(site, secret, history, *, ledger_link=None, save_session=None):
    if site.get('base_url', '').rstrip('/') != ORIGIN:
        return _result('error', 'AnyRouter 浏览器签到只支持 https://anyrouter.top。')
    username = secret.get('username')
    password = secret.get('password')
    if not isinstance(username, str) or not username or not isinstance(password, str) or not password:
        return _result('manual_required', '请在此站点账号中填写 AnyRouter 用户名和密码。')

    # Associate changes and completed claims with an account even after a card is edited.
    account = hashlib.sha256((ORIGIN + '\n' + username).encode()).hexdigest()
    today = local_now().date()
    baseline = None
    latest = None
    completed = None
    best = (-1, -1)
    for record in reversed(history):
        if record.get('anyrouter_account') != account:
            continue
        stamp = _observed_at(record.get('timestamp'))
        if not stamp:
            continue
        if stamp.date() == today and record.get('anyrouter_done_for_day'):
            rank = (record.get('status') in ('success', 'already'), record.get('site_id') == site['id'])
            if rank > best:
                best, completed = rank, record
        reading = _snapshot(record)
        if reading and stamp.date() < today and (latest is None or stamp > latest):
            latest, baseline = stamp, reading
    if completed is not None and completed.get('status') in ('success', 'already'):
        return _reuse(completed, site['id'])
    meta = {'anyrouter_account': account}
    try:
        old = _old_records(username, ledger_link)
    except (OSError, ValueError):
        if completed is not None:
            return _reuse(completed, site['id'])
        return _result('error', '本机绑定的 AnyRouter 每日账本或绑定配置无法读取，暂缓登录以免重复领取。')
    for stamp, item in sorted(old, key=lambda entry: entry[0], reverse=True):
        reading = _snapshot(item)
        if stamp.date() == today:
            if reading:
                meta.update(balance=reading[0], historicUsage=reading[1], balance_checked_at=stamp.isoformat())
            meta['anyrouter_done_for_day'] = True
            if item.get('verifiedIncrease') == DAILY_CREDIT and item.get('netCreditChange') == DAILY_CREDIT:
                return _result('already', '原每日账本已核实该账号今天到账 25 美元额度。',
                               reward=DAILY_CREDIT, reward_unit='站内美元额度', **meta)
            if item.get('creditStatus') == 'already_claimed':
                return _result('already', '原每日账本记录官网已确认该账号今天领过额度。', **meta)
            if item.get('creditStatus') == 'sign_in_success' and (completed is None or completed.get('claim') != 'accepted'):
                return _result('unverified', '原每日账本记录官网已接受签到，额度到账待核实。',
                               claim='accepted', **meta)
            if completed is not None:
                return _reuse(completed, site['id'])
            return _result('unverified', '原每日账本显示该账号今天已登录，额度到账未核实。', **meta)
        if reading and stamp.date() < today and (latest is None or stamp > latest):
            latest, baseline = stamp, reading
    if completed is not None:
        return _reuse(completed, site['id'])

    result = _login(username, password)
    status = result.get('status')
    if status == 'manual_required':
        if result.get('attempted') and result.get('claim') == 'accepted':
            return _result('unverified', '官网已接受签到，后续余额读取需要人工验证。', claim='accepted',
                           anyrouter_done_for_day=True, **meta)
        return _result('manual_required', 'AnyRouter 官网要求人工验证。请打开官网完成验证。', **meta)
    if status == 'error':
        messages = {
            'INVALID_INPUT': '用户名或密码格式无效，请检查该账号的配置。',
            'LOGIN_FAILED': 'AnyRouter 登录被拒绝，请检查此账号的用户名和密码。',
            'NODE_UNAVAILABLE': '找不到可用的 Node.js，无法启动 AnyRouter 浏览器签到。',
            'HELPER_UNAVAILABLE': '安装包中缺少 AnyRouter 浏览器签到组件。',
            'PLAYWRIGHT_UNAVAILABLE': '找不到 Playwright，请检查本机 AnyRouter 浏览器运行环境。',
            'CHROME_UNAVAILABLE': '无法启动 Chrome，请确认本机已安装 Google Chrome。',
            'UNEXPECTED_ORIGIN': '登录页面离开了 AnyRouter 官网，已停止。',
            'SITE_CONFIGURATION_UNAVAILABLE': '未能读取 AnyRouter 的额度换算单位。',
            'LOGIN_PAGE_UNAVAILABLE': '无法打开 AnyRouter 登录页，请检查网络后重试。',
            'LOGIN_FORM_UNAVAILABLE': '未能操作 AnyRouter 官方登录表单，请检查官网页面后重试。',
            'LOGIN_NOT_SUBMITTED': '官网表单未提交登录请求，请检查账号配置和官网提示。',
        }
        return _result('error', messages.get(result.get('code'), '无法完成 AnyRouter 网页登录。'), **meta)

    meta['anyrouter_done_for_day'] = True
    if result.get('claim') in ('accepted', 'already') and result.get('code') != 'ACCOUNT_IDENTITY_MISMATCH':
        meta['claim'] = result['claim']
    reading = _snapshot(result)
    if status != 'observed' or reading is None:
        messages = {
            'ACCOUNT_IDENTITY_MISMATCH': '官网返回的账号身份与预期不同，本次到账未核实。',
            'PROFILE_UNAVAILABLE': '未能读取该账号的余额和累计用量，本次到账未核实。',
            'UNEXPECTED_ORIGIN': '登录后离开了 AnyRouter 官网，本次到账未核实。',
        }
        message = messages.get(result.get('code'), '无法核实此次官网登录后的签到结果。')
        return _result('unverified', message + ' 今天将跳过重复登录。', **meta)
    balance, usage = reading
    if save_session and result.get('balance_session'):
        save_session(result['balance_session'])
    meta.update(balance=balance, historicUsage=usage)
    claim = result.get('claim')
    if claim == 'already':
        return _result('already', 'AnyRouter 官网确认该账号今天已领取额度。', **meta)
    if claim != 'accepted':
        return _result('unverified', '登录成功，已记录余额和累计用量，官网未确认签到结果。', **meta)
    if baseline is None:
        return _result('unverified', '官网已接受签到，已记录首次余额和累计用量，尚无历史基线可核实增额。', **meta)
    increase = round(balance + usage - baseline[0] - baseline[1], 2)
    if increase == DAILY_CREDIT:
        return _result('success', '官网已接受签到，按余额和累计用量核实到账 25 美元额度。',
                       reward=DAILY_CREDIT, reward_unit='站内美元额度', **meta)
    return _result('unverified', f'官网已接受签到，余额与累计用量的净变化为 {increase:g} 美元，尚未核实每日 25 美元额度。', **meta)
