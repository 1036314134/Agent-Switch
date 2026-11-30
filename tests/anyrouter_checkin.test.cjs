'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const { accountAction, requestJSON, prepareStatus, readStatusDocument } = require('../agent_switch/anyrouter_checkin.cjs');
const http = require('node:http');
const vm = require('node:vm');

const account = { mode: 'checkin', username: 'test-user', userId: '', day: '2026-11-30' };
const ok = data => ({ status: 200, json: { success: true, data } });
const profile = ok({ id: 19, username: account.username, quota: 0 });
const status = checked => ok({ stats: { checked_in_today: checked,
  records: checked ? [{ checkin_date: account.day, quota_awarded: 41 }] : [] } });
const config = ok({ checkin_enabled: true, turnstile_check: false });
const monthly = '/api/user/checkin?month=2026-11';

async function inspect(input, responses) {
  const calls = [];
  const result = await accountAction(input, async (path, method = 'GET', userId) => {
    calls.push({ path, method, userId });
    assert.ok(calls.length <= responses.length, 'unexpected request');
    return responses[calls.length - 1];
  });
  return { calls, result };
}

test('official check-in binds the user, claims once and verifies the current record', async () => {
  const replies = [profile, status(false), config, ok({ quota_awarded: 41 }), status(true)];
  const { calls, result } = await inspect(account, replies);
  assert.deepEqual(calls.map(c => c.path), ['/api/user/self', monthly, '/api/status', '/api/user/checkin', monthly]);
  assert.deepEqual(calls.filter(c => c.method === 'POST'), [{ path: '/api/user/checkin', method: 'POST', userId: '19' }]);
  assert.equal(result.status, 'success');
  assert.equal(result.reward, 41);
  assert.equal(result.anyrouter_user_id, '19');
  const repeated = await inspect(account, [profile, status(true)]);
  assert.equal(repeated.result.status, 'already');
  assert.equal(repeated.result.reward, 41);
  assert.equal(repeated.result.reward_unit, '站内原始额度');
});

test('missing confirmation, duplicate, wrong identity and human verification never submit a second claim', async () => {
  const cases = [
    [[profile, status(true)], 'already', 0],
    [[ok({ id: 19, username: 'other' })], 'manual_required', 0],
    [[{ status: 401 }], 'manual_required', 0],
    [[profile, ok({ stats: {} })], 'error', 0],
    [[profile, status(false), ok({ checkin_enabled: true, turnstile_check: true })], 'manual_required', 0],
    [[profile, status(false), ok({ checkin_enabled: false })], 'error', 0],
    [[profile, status(false), config, { networkError: true }, status(true)], 'already', 1],
    [[profile, status(false), config, { networkError: true }, status(false)], 'unverified', 1],
    [[profile, status(false), config, { status: 403 }, status(false)], 'manual_required', 1],
  ];
  for (const [responses, expected, posted] of cases) {
    const { result, calls } = await inspect(account, responses);
    assert.equal(result.status, expected);
    assert.equal(calls.filter(c => c.method === 'POST').length, posted);
  }
});

test('checking a token balance does not submit check-in', async () => {
  const { calls, result } = await inspect({ ...account, mode: 'balance' },
    [profile, ok({ quota_per_unit: 100, quota_display_type: 'USD' })]);
  assert.deepEqual(calls.map(c => c.path), ['/api/user/self', '/api/status']);
  assert.equal(result.amount, 0);
  assert.equal(result.unit, 'USD');
});

test('uncredited claims show only classified submission and readback diagnostics, with no write retry', async () => {
  const hidden = 'private-account-details';
  const cases = [
    [{ status: 429, html: true }, 'error', /HTTP 429.*频繁/],
    [{ status: 200, json: { success: false, message: 'rate limited ' + hidden } }, 'error', /HTTP 200.*频繁/],
    [{ status: 503, json: { success: false, message: hidden } }, 'unverified', /未获确认.*HTTP 503.*官网服务/],
    [{ status: 504 }, 'unverified', /HTTP 504.*超时/],
    [{ networkError: true, timedOut: true }, 'unverified', /未获确认.*超时/],
    [{ networkError: true }, 'unverified', /未获确认.*未收到响应/],
    [{ status: 403, json: { error: { message: 'missing wallet:write ' + hidden } } },
      'manual_required', /HTTP 403.*wallet:write/],
    [{ status: 200, json: { success: false, message: 'insufficient_scope ' + hidden } },
      'manual_required', /HTTP 200.*权限不足/],
    [{ status: 200, json: { success: false, message: hidden } }, 'error', /HTTP 200.*官网返回请求失败/],
    [ok({ quota_awarded: 41 }), 'unverified', /官网已接受签到请求/],
  ];
  for (const [submission, outcome, message] of cases) {
    const { calls, result } = await inspect(account, [profile, status(false), config, submission, status(false)]);
    assert.equal(calls.filter(c => c.method === 'POST').length, 1);
    assert.equal(result.status, outcome);
    assert.match(result.message, message);
    assert.match(result.message, /尚未签到/);
    assert.ok(!result.message.includes(hidden));
  }
  const unread = await inspect(account, [profile, status(false), config, { status: 429 }, { status: 502 }]);
  assert.equal(unread.result.status, 'unverified');
  assert.match(unread.result.message, /HTTP 429.*记录查询.*HTTP 502/);
});

test('bootstrap accepts the official JSON document including false Turnstile and rejects lookalikes', () => {
  const origin = 'https://anyrouter.top';
  function read(href, contentType, payload) {
    return vm.runInNewContext('(' + readStatusDocument.toString() + ')(origin)', {
      origin, location: { href }, document: { contentType, querySelector: () => ({ textContent: JSON.stringify(payload) }) },
    });
  }
  const url = origin + '/api/status', mime = 'application/json', payload = config.json;
  assert.equal(read(url, mime, payload).turnstile_check, false);
  assert.equal(read(url, mime, ok({ checkin_enabled: false }).json).checkin_enabled, false);
  assert.equal(read(url.replace('anyrouter.top', 'example.org'), mime, payload), false);
  assert.equal(read(url + '?next=elsewhere', mime, payload), false);
  assert.equal(read(url, 'text/html', payload), false);
  assert.equal(read(url, mime, { ...payload, success: false }), false);
  assert.equal(read(url, mime, ok({ checkin_enabled: 'true' }).json), false);
});

test('public status bootstrap retries a read once and stops on a visible human verification form', async () => {
  async function prepare(faults, human = false) {
    let visits = 0;
    const page = {
      async goto(url) {
        assert.equal(url, 'https://anyrouter.top/api/status');
        if (faults[visits++] === 'navigation') throw new Error('sensitive request details');
      },
      async waitForFunction() {
        if (faults[visits - 1] === 'status') throw new Error('sensitive request details');
        return { jsonValue: async () => config.json.data, dispose: async () => {} };
      },
      evaluate: async () => human,
      locator: () => ({ filter: () => ({ count: async () => human ? 1 : 0 }) }),
      frames: () => [], url: () => 'https://anyrouter.top/api/status', isClosed: () => false,
    };
    return { response: await prepareStatus(page), visits };
  }
  for (const stage of ['navigation', 'status']) {
    assert.deepEqual(await prepare([stage, 'ok']), { visits: 2, response: config });
  }
  assert.deepEqual(await prepare(['navigation', 'navigation']), { visits: 2, response: { diagnostic: '官网公开状态页加载失败' } });
  assert.deepEqual(await prepare(['status', 'status']), { visits: 2, response: { diagnostic: '未能确认官网公开状态' } });
  assert.deepEqual(await prepare(['status'], true), {
    visits: 1, response: { status: 403, diagnostic: '官网公开状态页要求人工验证' },
  });
});

test('JSON transport sends a bodyless claim and refuses credential-bearing redirects', async () => {
  const received = [];
  const server = http.createServer((req, res) => {
    received.push([req.url, req.method, req.headers.authorization, req.headers['new-api-user']]);
    if (req.url === '/api/user/self') { res.writeHead(307, { Location: '/unrelated' }); res.end(); return; }
    res.writeHead(200, { 'Content-Type': 'application/json' }); res.end('{"success":true}');
  });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  try {
    const args = { origin: 'http://127.0.0.1:' + server.address().port, token: 'fixture-token', userId: '19' };
    assert.equal((await requestJSON({ ...args, path: '/api/user/self', method: 'GET' })).networkError, true);
    assert.ok((await requestJSON({ ...args, path: '/api/user/checkin?month=2026-11&next=x', method: 'GET' })).diagnostic);
    assert.ok((await requestJSON({ ...args, path: '/api/user/self', method: 'POST' })).diagnostic);
    assert.equal((await requestJSON({ ...args, path: '/api/user/checkin', method: 'POST' })).json.success, true);
    await requestJSON({ ...args, path: '/api/status', method: 'GET' });
    assert.deepEqual(received, [
      ['/api/user/self', 'GET', 'Bearer fixture-token', '19'],
      ['/api/user/checkin', 'POST', 'Bearer fixture-token', '19'],
      ['/api/status', 'GET', undefined, undefined],
    ]);
  } finally {
    await new Promise(resolve => server.close(resolve));
  }
});
