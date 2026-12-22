"""On-demand model checks. Only aggregate evidence is retained, never prompts or completions."""

from __future__ import annotations

import json
import random
import re
import secrets
import threading
import time
from datetime import datetime, timedelta, timezone

from . import model_capability, model_fingerprint
from .model_probe import ProbeError
from .storage import atomic_write, now_iso


INTERVAL = 1800
HISTORY_LIMIT = 100
REQUESTS_PER_ROUND = {'availability': 1, 'fingerprint': 3, 'capability': 6, 'both': 9}
SUITE = 1


def _same_model(expected, reported):
    if not expected or not reported:
        return None
    expected, reported = expected.lower(), reported.lower()
    # A dated snapshot of the exact requested alias is common on official APIs.
    return expected == reported or bool(re.fullmatch(re.escape(expected) + r'-\d{4}-\d{2}-\d{2}', reported))


def route_summary(events):
    """Compare what was sent with what was reported, not an aggregation alias with its mapping."""
    rows = []
    for event in events:
        if event.get('source') not in ('proxy', 'subagent') or event.get('status') != 'success':
            continue
        requested = event.get('request_model')
        sent = event.get('forwarded_model') or requested
        model = event.get('response_model')
        effort = event.get('requested_effort')
        reported = event.get('response_effort')
        different = []
        if _same_model(sent, model) is False:
            different.append('型号')
        if effort and reported and effort.lower() != reported.lower():
            different.append('强度')
        incomplete = not (sent and model) or bool(effort and not reported)
        rows.append(dict(timestamp=event.get('timestamp'), name=event.get('provider_name'),
                         requested=requested, sent=sent, model=model, effort=effort, reported=reported,
                         status='different' if different else 'unknown' if incomplete else 'match',
                         fields=different))
    return dict(total=len(rows), different=sum(r['status'] == 'different' for r in rows),
                unknown=sum(r['status'] == 'unknown' for r in rows),
                rows=sorted(rows, key=lambda r: r['status'] != 'different')[:12])


def _comparable(report, request):
    return (report.get('suite') == SUITE and report.get('capability', {}).get('total') == 6
            and report.get('state') == 'completed'
            and report.get('platform', 'api') == request['platform']
            and all(report[k] == request[k] for k in ('protocol', 'model', 'effort')))


def _comparison(anchor, result):
    old, new = anchor['capability'], result['capability']
    delta = new['correct'] - old['correct']
    return dict(id=anchor['id'], name=anchor['name'], timestamp=anchor['timestamp'],
                delta=delta, previous=old['correct'], same_route=anchor['identity'] == result['identity'],
                review=delta <= -2)


class ModelChecks:
    """One bounded series at a time. No scheduler survives application shutdown."""

    def __init__(self, root, client, telemetry):
        self.path = root / 'model-checks.json'
        self.client = client
        self.telemetry = telemetry
        self.lock = threading.Lock()
        self.active = None
        self.batch = None
        self.stopping = threading.Event()
        self.closed = False
        self.warning = ''
        try:
            self.history = json.loads(self.path.read_text(encoding='utf-8'))[:HISTORY_LIMIT] if self.path.exists() else []
            required = {'id', 'target', 'identity', 'name', 'state', 'model', 'protocol', 'effort', 'mode',
                        'timestamp', 'seed', 'routes', 'planned', 'done'}
            if not isinstance(self.history, list) or not all(
                    isinstance(r, dict) and required <= r.keys() and isinstance(r['routes'], list)
                    for r in self.history):
                raise ValueError
        except (OSError, ValueError, TypeError):
            self.history = []
            self.warning = '无法读取检测历史，已保留原文件。本次运行的结果仅在内存中显示。'

    def _batch_snapshot(self):
        # Rows and their reports are replaced, never edited after publication.
        return dict(self.batch, items=self.batch['items'][:]) if self.batch else None

    def progress(self):
        with self.lock:
            return dict(active=dict(self.active) if self.active else None, batch=self._batch_snapshot(),
                        latest=self.history[0]['id'] if self.history else None)

    def snapshot(self):
        targets = self.client.targets()
        routes = self.routes()
        with self.lock:
            return dict(targets=targets, routes=routes, history=self.history[:], batch=self._batch_snapshot(),
                        active=dict(self.active) if self.active else None, warning=self.warning)

    def routes(self):
        return route_summary(self.telemetry.list_events(200))

    @staticmethod
    def _request(target, data, mode, compare=False):
        if not target or target.get('disabled'):
            raise ValueError((target or {}).get('disabled') or '所选线路不可用，请刷新后重新选择。')
        model, effort = data.get('model'), data.get('effort', '')
        platform = next((p for p in target['platforms'] if p['id'] == data.get('platform')), None)
        if not platform:
            raise ValueError('请选择可用的检测平台。')
        if (not isinstance(mode, str) or mode not in REQUESTS_PER_ROUND or not isinstance(model, str) or not model
                or model not in target['models'] or effort not in ['', *platform['efforts']]):
            raise ValueError('请检查检测方式、模型和推理强度。')
        if compare and (mode not in ('capability', 'both') or effort not in ('medium', 'high', 'xhigh', 'max')
                        or 'low' not in platform['efforts']):
            raise ValueError('请选择支持低档对照的推理强度。')
        if data.get('identity') != target['identity']:
            raise ValueError('线路配置已变更，请刷新检测页面。')
        return dict(target=target['id'], identity=target['identity'], name=target['name'], model=model,
                    protocol=platform['protocol'], platform=platform['id'], effort=effort, mode=mode, compare=compare,
                    suite=SUITE, planned=REQUESTS_PER_ROUND[mode] + (6 if compare else 0))

    def start(self, data):
        target = next((t for t in self.client.targets() if t['id'] == data.get('target')), None)
        mode = data.get('mode')
        compare, repeat = data.get('compare', False), data.get('repeat', False)
        if mode == 'availability' and (compare or repeat or data.get('anchor')):
            raise ValueError('可用性检查只发送一道题，不支持对照或连续复测。')
        if type(compare) is not bool or type(repeat) is not bool:
            raise ValueError('请检查对照和连续复测设置。')
        request = self._request(target, data, mode, compare)
        rounds = 3 if repeat else 1
        if type(data.get('requests')) is not int or data['requests'] != request['planned'] * rounds:
            raise ValueError('请核对检测请求次数。')
        return self._launch([request] * rounds, batch=False, anchor_id=data.get('anchor'))

    def start_batch(self, data):
        items, mode = data.get('items'), data.get('mode')
        if not isinstance(items, list) or not items:
            raise ValueError('请至少勾选一个服务商和模型组合。')
        if set(data) - {'mode', 'items', 'requests'}:
            raise ValueError('批量检测不支持附加参数、对照或连续复测。')
        if not isinstance(mode, str) or mode not in REQUESTS_PER_ROUND:
            raise ValueError('请检查检测方式。')
        if type(data.get('requests')) is not int or data['requests'] != len(items) * REQUESTS_PER_ROUND[mode]:
            raise ValueError('请核对批量检测请求次数。')
        # Validate the entire selection against one snapshot before launching any work.
        # ProbeClient.ask checks the live provider and credential revision again for every question.
        targets = {t['id']: dict(t, models=set(t['models'])) for t in self.client.targets()}
        requests, seen = [], set()
        for index, item in enumerate(items, 1):
            if (not isinstance(item, dict) or not isinstance(item.get('target'), str)
                    or set(item) - {'target', 'identity', 'platform', 'model', 'effort'}):
                raise ValueError(f'第 {index} 项包含无效的检测参数。')
            try:
                request = self._request(targets.get(item['target']), item, mode)
            except ValueError as error:
                raise ValueError(f'第 {index} 项无法检测。{error}') from None
            pair = request['target'], request['model']
            if pair in seen:
                raise ValueError(f'第 {index} 项的服务商和模型组合重复。')
            seen.add(pair)
            requests.append(request)
        return self._launch(requests, batch=True)

    def _activate(self, request, index):
        self.active.update(target=request['target'], name=request['name'], model=request['model'],
                           platform=request['platform'], effort=request['effort'], mode=request['mode'],
                           done=0, planned=request['planned'], due=None, step='准备检测')
        if self.active.get('batch'):
            self.active.update(index=index)
            items = self.batch['items']
            items[index] = dict(items[index], state='running')
        else:
            self.active.update(round=index + 1)

    def _launch(self, requests, *, batch, anchor_id=None):
        with self.lock:
            if self.closed or self.active:
                raise ValueError('请等待当前检测结束。')
            anchor = None
            if anchor_id:
                anchor = next((r for r in self.history if r['id'] == anchor_id and _comparable(r, requests[0])), None)
                if not anchor or requests[0]['mode'] == 'fingerprint':
                    raise ValueError('对照记录已过期或检测条件不同，请重新选择。')
            job_id = secrets.token_hex(12)
            seed = anchor['seed'] if anchor else secrets.randbits(32)
            for request in requests:
                request['seed'] = seed
            previous = self.batch
            self.stopping.clear()
            self.active = dict(id=job_id, round=1, rounds=1 if batch else len(requests), cancelling=False)
            if batch:
                self.active['batch'] = True
                fields = ('target', 'identity', 'name', 'model', 'platform', 'effort', 'protocol')
                items = [dict({k: r[k] for k in fields}, state='queued') for r in requests]
                self.batch = dict(id=job_id, mode=requests[0]['mode'], state='running', items=items,
                                  planned=sum(r['planned'] for r in requests))
            self._activate(requests[0], 0)
            try:
                threading.Thread(target=self._run, args=(requests, anchor, batch),
                                 daemon=True, name='model-check').start()
            except Exception:
                self.active = None
                self.batch = previous
                raise
            return self._job_snapshot()

    def _job_snapshot(self):
        result = dict(active=dict(self.active))
        if self.active.get('batch'):
            result['batch'] = self._batch_snapshot()
        return result

    def cancel(self, job_id):
        with self.lock:
            if not self.active or self.active['id'] != job_id:
                raise ValueError('该检测已结束。')
            self.stopping.set()
            self.active.update(cancelling=True)
            return self._job_snapshot()

    def close(self):
        with self.lock:
            self.closed = True
            self.stopping.set()

    def _run(self, requests, anchor, batch):
        try:
            for index, request in enumerate(requests):
                if index and not batch:
                    due = datetime.now(timezone.utc) + timedelta(seconds=INTERVAL)
                    with self.lock:
                        self.active.update(step='等待复测', due=due.isoformat())
                    if self.stopping.wait(INTERVAL):
                        break
                if index:
                    with self.lock:
                        if self.stopping.is_set():
                            break
                        self._activate(request, index)
                report = dict(request, id=secrets.token_hex(12), timestamp=now_iso(), state='completed',
                              done=0, input_tokens=None, output_tokens=None, routes=[])
                if batch:
                    report['batch_id'] = self.batch['id']
                started = time.monotonic()
                try:
                    self._collect(report)
                    if anchor and _comparable(report, request):
                        report['comparison'] = _comparison(anchor, report)
                    if not batch and not anchor and _comparable(report, request):
                        anchor = report
                except ProbeError as error:
                    report.update(state='failed', message=str(error), failure=error.failure)
                except Exception:
                    report.update(state='failed', failure={'stage': 'internal'},
                                  message='未能完成检测，请检查线路配置和本地指纹库。')
                report['elapsed_ms'] = round((time.monotonic() - started) * 1000)
                with self.lock:
                    if self.stopping.is_set():
                        report.pop('failure', None)
                        report.update(state='cancelled', message='已停止，未再发送请求。')
                    if batch:
                        items = self.batch['items']
                        items[index] = dict(items[index], state=report['state'], report=report)
                    self.history = [report, *self.history[:HISTORY_LIMIT - 1]]
                    if not self.warning:
                        try:
                            atomic_write(self.path, json.dumps(self.history, ensure_ascii=False).encode('utf-8'))
                        except OSError:
                            self.warning = '检测记录写入失败，本次运行的结果仅在内存中显示。'
                if not batch and report['state'] != 'completed':
                    break
        finally:
            with self.lock:
                if batch:
                    self.batch['state'] = 'cancelled' if self.stopping.is_set() else 'completed'
                    items = self.batch['items']
                    for index, item in enumerate(items):
                        if item['state'] in ('queued', 'running'):
                            items[index] = dict(item, state='skipped')
                self.active = None

    def _collect(self, report):
        def ask(prompt, effort, limit, step):
            with self.lock:
                if self.stopping.is_set():
                    raise ValueError('已停止检测。')
                self.active['step'] = step
            response = self.client.ask(report['target'], report['model'], effort, prompt, limit,
                                       expected_identity=report['identity'], platform=report['platform'],
                                       cancel_event=self.stopping)
            report['done'] += 1
            with self.lock:
                self.active['done'] = report['done']
            for key in ('input_tokens', 'output_tokens'):
                if response.get(key) is not None:
                    report[key] = (report[key] or 0) + response[key]
            report['routes'].append(dict(step=step, model=response.get('model'), effort=effort,
                                         reported=response.get('effort'), reasoning=response.get('reasoning_tokens')))
            if _same_model(report['model'], response.get('model')) is False:
                report['model_difference'] = True
            if len({r['model'] for r in report['routes'] if r['model']}) > 1:
                report.pop('fingerprint', None)
                raise ProbeError('同一轮中上游返回了不同型号，已停止合并评分。请检查路由或模型别名。',
                                 stage='response', http_status=200, reason='mixed_models')
            if not response.get('text', '').strip():
                raise ProbeError('没有收到可评分的正文，请检查模型输出上限或推理档位。',
                                 stage='response', http_status=200)
            return response

        effort = report['effort']
        if report['mode'] == 'availability':
            task = next(t for t in model_capability.tasks(report['seed']) if t['id'] == 'path')
            reply = ask(task['prompt'], effort, 4096, task['label'])
            report['availability'] = dict(label=task['label'], correct=model_capability.grade(task, reply['text']))
            return
        if report['mode'] != 'capability':
            replies = [ask(prompt, effort, 4096, f'数字指纹 {i}')['text']
                       for i, prompt in enumerate(model_fingerprint.challenges(), 1)]
            report['fingerprint'] = model_fingerprint.analyze(replies, report['model'])
        if report['mode'] != 'fingerprint':
            tasks = model_capability.tasks(report['seed'])
            main, low = [], []
            for task in tasks:
                variants = [(effort, main)]
                if report['compare']:
                    variants.append(('low', low))
                    random.SystemRandom().shuffle(variants)
                for level, group in variants:
                    group.append(ask(task['prompt'], level, 4096, task['label'] + ' · ' + (level or '默认')))
            report['capability'] = model_capability.summarize(tasks, main, low)
