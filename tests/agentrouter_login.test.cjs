'use strict';

const assert = require('node:assert/strict');
const http = require('node:http');
const os = require('node:os');
const path = require('node:path');
const test = require('node:test');
const { observeAccount, logoutSite, restrictOAuthNetwork, runLogin, sanitizeState, siteJson, userId } = require('../agent_switch/agentrouter_login.cjs');

function listen(handler) {
  const server = http.createServer(handler);
  return new Promise(resolve => server.listen(0, '127.0.0.1', () => resolve({
    origin: 'http://127.0.0.1:' + server.address().port,
    close: () => server.close(),
  })));
}

test('OAuth state contains only the selected account services and removes site auth for daily login', () => {
  const cookie = (domain, name) => ({ domain, name, value: 'virtual-session', path: '/', expires: -1,
    httpOnly: true, secure: true, sameSite: 'Lax' });
  const state = {
    cookies: [cookie('agentrouter.org', 'session'), cookie('agentrouter.org', 'acw_tc'),
      cookie('.github.com', 'user_session'), cookie('.linux.do', '_t'), cookie('unrelated.invalid', 'session')],
    origins: [{ origin: 'https://agentrouter.org', localStorage: [{ name: 'user', value: '{"id":7}' }] },
      { origin: 'https://github.com', localStorage: [] }, { origin: 'https://linux.do', localStorage: [] },
      { origin: 'https://unrelated.invalid', localStorage: [] }],
  };
  const github = sanitizeState(state, 'github', undefined, true);
  assert.deepEqual(github.cookies.map(item => item.name), ['acw_tc', 'user_session']);
  assert.deepEqual(github.origins.map(item => item.origin), ['https://github.com']);
  assert.deepEqual(sanitizeState(state, 'linuxdo').cookies.map(item => item.name), ['session', 'acw_tc', '_t']);
  for (const value of [0, -1, true, '0', '7.0', null, 2 ** 53]) assert.equal(userId(value), null);
  assert.equal(userId(7), '7');
});

test('explicitly expired cookies are removed without discarding valid provider sessions', () => {
  const now = Math.floor(Date.now() / 1000);
  const cookie = (domain, name, expires) => ({ domain, name, expires, value: 'virtual-session', path: '/',
    httpOnly: true, secure: true, sameSite: 'Lax' });
  const state = { cookies: [cookie('agentrouter.org', 'session', now - 60),
    cookie('github.com', 'expired-provider', now - 60), cookie('github.com', 'epoch-expired', 0),
    cookie('github.com', 'valid-provider', now + 3600), cookie('github.com', 'browser-session', -1),
    cookie('github.com', 'unspecified-expiry', undefined), cookie('agentrouter.org', 'acw_tc', now + 3600)], origins: [] };
  assert.deepEqual(sanitizeState(state, 'github').cookies.map(item => item.name),
    ['valid-provider', 'browser-session', 'unspecified-expiry', 'acw_tc']);
  assert.deepEqual(sanitizeState(state, 'github', undefined, true).cookies.map(item => item.name),
    ['valid-provider', 'browser-session', 'unspecified-expiry', 'acw_tc']);
});

test('browser API reads reject offsite pages, unrelated endpoints, and request failures', async () => {
  let calls = 0;
  const page = { url: () => 'https://unrelated.invalid/', evaluate: async () => { calls++; } };
  assert.equal(await siteJson(page, '/api/status'), null);
  page.url = () => 'https://agentrouter.org/';
  assert.equal(await siteJson(page, '/api/unrelated'), null);
  assert.equal(await siteJson(page, '/api/user/self', undefined, 'invalid-user'), null);
  assert.equal(calls, 0);
  page.evaluate = async () => { throw new Error('virtual timeout'); };
  assert.equal(await siteJson(page, '/api/status'), null);
  page.evaluate = async () => ({ url: 'https://unrelated.invalid/api/status', status: 200, value: { success: true } });
  assert.equal(await siteJson(page, '/api/status'), null);
});

test('logout stops on request errors and responses from another endpoint and closes its page', async () => {
  for (const response of [null, { url: 'https://unrelated.invalid/api/user/logout', status: 401 },
    { url: 'https://agentrouter.org/login', status: 401 }]) {
    let closed = false;
    const page = { url: () => 'https://agentrouter.org/', goto: async () => {},
      frames: () => [], locator: () => ({ filter: () => ({ count: async () => 0 }) }),
      evaluate: async () => { if (response === null) throw new Error('virtual timeout'); return response; },
      close: async () => { closed = true; } };
    const context = { on: () => {}, route: async () => {}, unroute: async () => {}, pages: () => [],
      newPage: async () => page, newCDPSession: async () => ({ on: () => {}, send: async () => {} }),
      request: { get: async () => { throw new Error('direct API request must not run'); } } };
    assert.equal(await logoutSite(context, undefined, '7'), false);
    assert.equal(closed, true);
  }
});

function guardFixture() {
  const listeners = {};
  let intercept, inspectResponse, action;
  const context = {
    pages: () => [],
    on(name, fn) { listeners[name] = fn; },
    route: async (_, fn) => { intercept = fn; },
    newCDPSession: async () => ({
      on(_, fn) { inspectResponse = fn; },
      async send(name) { action = name; },
    }),
  };
  async function request(url, method, resource, navigation = false, headers = {}) {
    const req = { url: () => url, method: () => method, resourceType: () => resource,
      headers: () => headers, isNavigationRequest: () => navigation, frame: () => ({ parentFrame: () => null }) };
    return intercept({ request: () => req, abort: () => 'aborted', fallback: () => 'allowed' });
  }
  async function redirect(url, location, method, resourceType, status) {
    await inspectResponse({ request: { url, method, headers: {} }, requestId: 'fixture', resourceType,
      responseStatusCode: status, responseHeaders: [{ name: 'location', value: location }] });
    return action;
  }
  return { context, listeners, request, redirect };
}

test('OAuth guard aborts incidental pings and reports only actionable blocks using public labels', async () => {
  const { context, request, redirect } = guardFixture();
  const details = [];
  const site = 'https://agentrouter.org';
  const outside = 'https://fixture-secret.invalid/private-path?private-key=private-value';
  const protectPage = await restrictOAuthNetwork(context, site, 'linuxdo', () => {}, detail => details.push(detail));
  await protectPage({});
  assert.equal(await request(outside, 'POST', 'ping'), 'aborted');
  assert.equal(await redirect(site + '/collect', outside, 'POST', 'Ping', 303), 'Fetch.failRequest');
  assert.deepEqual(details, []);
  assert.equal(await request(outside, 'POST', 'fetch'), 'aborted');
  assert.deepEqual(details.pop(), { category: 'external_request', host: 'other', path: 'other',
    method: 'POST', resource: 'fetch', navigation: false });
  assert.equal(await request('https://connect.linux.do/oauth2/authorize?private-key=private-value',
    'OPTIONS', 'preflight', false, { 'access-control-request-headers': 'Authorization' }), 'aborted');
  assert.deepEqual(details.pop(), { category: 'account_headers', host: 'connect.linux.do', path: '/oauth2/authorize',
    method: 'OPTIONS', resource: 'preflight', navigation: false });
  assert.equal(await request(outside, 'POST', 'ping', false, { Authorization: 'fixture' }), 'aborted');
  assert.equal(details.pop().category, 'account_headers');
  assert.equal(await request(outside, 'GET', 'document', true), 'aborted');
  assert.equal(details.pop().category, 'external_navigation');
  assert.equal(await redirect('https://linux.do/authorize', outside, 'GET', 'Document', 302), 'Fetch.failRequest');
  assert.equal(details.pop().category, 'external_redirect');
  assert.equal(await redirect(site + '/api/oauth/state', outside, 'POST', 'Ping', 303), 'Fetch.failRequest');
  assert.equal(details.pop().category, 'account_redirect');
  assert.equal(await redirect('https://linux.do/authorize', outside, 'POST', 'Ping', 307), 'Fetch.failRequest');
  assert.equal(details.pop().category, 'method_redirect');
});

test('OAuth callback cannot mask the first actionable blocked request', async () => {
  const site = 'https://agentrouter.org';
  for (const fatal of [true, false]) {
    const { context, listeners, request } = guardFixture();
    const callbackUrl = site + '/api/oauth/linuxdo?code=fixture&state=fixture&mode=login';
    const outside = 'https://other.invalid/private?secret=value';
    const button = { waitFor: async () => {}, click: async () => {
      assert.equal(await request(outside, 'POST', 'ping'), 'aborted');
      assert.equal(await request(callbackUrl, 'GET', 'fetch'), 'allowed');
      await listeners.response({ url: () => callbackUrl, request: () => ({ method: () => 'GET' }), status: () => 200,
        body: async () => Buffer.from(JSON.stringify({ success: true, data: { id: 7 } })) });
      if (fatal) {
        assert.equal(await request(outside, 'GET', 'document', true), 'aborted');
        assert.equal(await request(outside, 'POST', 'fetch'), 'aborted');
      }
    } };
    const page = { goto: async () => {}, url: () => site + '/login', setDefaultTimeout() {}, getByRole: () => button,
      frames: () => [], locator: () => ({ filter: () => ({ count: async () => 0 }) }),
      evaluate: async (_, { pathname }) => ({ url: site + pathname, status: 200, value: { success: true,
        data: pathname === '/api/status' ? { quota_per_unit: 100, linuxdo_oauth: true }
          : { id: 7, username: 'fixture', quota: 0, used_quota: 0 } } }) };
    context.addInitScript = async () => {};
    context.newPage = async () => page;
    context.storageState = async () => ({ cookies: [{ name: 'session', domain: 'agentrouter.org', value: 'fixture' }], origins: [] });
    const observed = await observeAccount(context, { mode: 'connect', provider: 'linuxdo' }, site, 1000);
    assert.equal(observed.attempted, true);
    if (fatal) {
      assert.equal(observed.code, 'UNEXPECTED_ORIGIN');
      assert.equal(observed.diagnostic.category, 'external_navigation');
      assert.equal(observed.storage_state, undefined);
    } else {
      assert.equal(observed.code, 'ACCOUNT_OBSERVED');
    }
  }
});

test('password login uses one fresh same-origin POST and verifies the returned profile', async t => {
  const chromium = require('../agent_switch/anyrouter_login.cjs').loadChromium();
  const browser = await chromium.launch({ channel: 'chrome', headless: true });
  t.after(() => browser.close());
  let scenario, posts, profiles, outsideHits = 0;
  const outside = await listen((_req, res) => { outsideHits++; res.end('{}'); });
  t.after(outside.close);
  const site = await listen(async (req, res) => {
    res.setHeader('Content-Type', 'application/json');
    if (req.url === '/login') {
      assert.equal(req.headers.cookie, undefined);
      res.setHeader('Content-Type', 'text/html; charset=utf-8');
      return res.end('<button>使用 邮箱或用户名 登录</button>');
    }
    if (req.url === '/api/status') {
      return res.end(JSON.stringify({ success: true, data: { quota_per_unit: 100, turnstile_check: scenario === 'challenge' } }));
    }
    if (req.method === 'POST') {
      posts++;
      assert.equal(req.url, '/api/user/login');
      let body = '';
      for await (const chunk of req) body += chunk;
      assert.deepEqual(JSON.parse(body), { username: scenario === 'email' ? 'USER@example.test' : 'fixture', password: 'virtual-only' });
      if (scenario === 'redirect') {
        res.writeHead(307, { Location: outside.origin + '/capture' });
        return res.end();
      }
      if (scenario === 'rejected') return res.end(JSON.stringify({ success: false, message: 'virtual-only' }));
      if (scenario === '2fa') return res.end(JSON.stringify({ success: true, data: { require_2fa: true } }));
      res.setHeader('Set-Cookie', 'session=virtual-session; Path=/; HttpOnly');
      return res.end(JSON.stringify({ success: true, data: { id: 7, username: 'fixture', checked_in: scenario !== 'unknown' } }));
    }
    if (req.url === '/api/user/self') {
      profiles++;
      assert.equal(req.headers['new-api-user'], '7');
      assert.equal(req.headers.cookie, 'session=virtual-session');
      return res.end(JSON.stringify({ success: true, data: { id: scenario === 'mismatch' ? 9 : 7,
        username: scenario === 'other' ? 'other' : 'fixture', email: 'user@example.test', quota: 2000, used_quota: 500 } }));
    }
    res.statusCode = 404;
    res.end('{}');
  });
  t.after(site.close);
  for (const [name, code, postCount, profileCount] of [
    ['username', 'ACCOUNT_OBSERVED', 1, 1], ['email', 'ACCOUNT_OBSERVED', 1, 1],
    ['unknown', 'ACCOUNT_OBSERVED', 1, 1], ['rejected', 'PASSWORD_REJECTED', 1, 0],
    ['redirect', 'LOGIN_RESULT_UNKNOWN', 1, 0], ['2fa', 'HUMAN_VERIFICATION_REQUIRED', 1, 0],
    ['challenge', 'HUMAN_VERIFICATION_REQUIRED', 0, 0], ['other', 'ACCOUNT_IDENTITY_MISMATCH', 1, 1],
    ['mismatch', 'ACCOUNT_IDENTITY_MISMATCH', 1, 1], ['bound', 'ACCOUNT_IDENTITY_MISMATCH', 1, 0],
  ]) {
    await t.test(name, async () => {
      scenario = name;
      posts = profiles = 0;
      const value = await runLogin(browser, { mode: 'password', password: 'virtual-only',
        username: name === 'email' ? 'USER@example.test' : 'fixture',
        expected_user_id: name === 'bound' ? '8' : undefined }, undefined, site.origin);
      assert.equal(value.code, code);
      assert.deepEqual([posts, profiles, outsideHits], [postCount, profileCount, 0]);
      assert.ok(!JSON.stringify(value).includes('virtual-only'));
      if (code === 'ACCOUNT_OBSERVED') {
        assert.deepEqual([value.user_id, value.balance, value.historicUsage], ['7', 20, 5]);
        assert.equal(value.claim, name === 'unknown' ? 'unknown' : 'accepted');
        assert.deepEqual(value.storage_state.origins, []);
      } else {
        assert.equal(value.storage_state, undefined);
        assert.equal(value.attempted, ['redirect', 'other', 'mismatch', 'bound'].includes(name));
      }
    });
  }
});

test('official OAuth window.open flow on local fixtures never contacts real providers', async t => {
  let chromium;
  try { ({ chromium } = require('playwright')); } catch {
    ({ chromium } = require(path.join(os.homedir(), '.cache', 'codex-runtimes', 'codex-primary-runtime',
      'dependencies', 'node', 'node_modules', 'playwright')));
  }
  const browser = await chromium.launch({ channel: 'chrome', headless: true });
  t.after(() => browser.close());
  let scenario, callbackGets = 0, outsideHits = 0;
  let oldSessionOnLogin = false, loginGets = 0, logoutGets = 0, directApiGets = 0, sameSiteRedirectHits = 0;
  const forbidDirectApi = context => {
    context.request.get = async () => { directApiGets++; throw new Error('direct API request must not run'); };
    return context;
  };
  const outsideCookies = [];
  const outside = await listen((req, res) => { outsideHits++; outsideCookies.push(req.headers.cookie); res.end('outside'); });
  t.after(outside.close);
  const site = await listen((req, res) => {
    res.setHeader('Content-Type', 'application/json');
    assert.ok(!(req.headers.cookie || '').includes('virtual-provider-session'));
    if (req.url === '/') {
      res.setHeader('Content-Type', 'text/html; charset=utf-8');
      return res.end('<!doctype html><title>Fixture home</title>');
    }
    if (req.url === '/capture') { sameSiteRedirectHits++; return res.end('{}'); }
    if (req.url === '/login') {
      loginGets++;
      assert.ok(!(req.headers.cookie || '').includes('virtual-provider-session'));
      oldSessionOnLogin = (req.headers.cookie || '').includes('old-site-session');
      res.setHeader('Content-Type', 'text/html; charset=utf-8');
      if (scenario === 'challenge') return res.end('<p>请完成人机验证</p>');
      return res.end(`<button id="github">使用 GitHub 继续</button><button id="linuxdo">使用 LinuxDO 继续</button>
<script>
for (const provider of ['github','linuxdo']) document.getElementById(provider).onclick = async () => {
  await fetch('/api/oauth/state?mode=login');
  window.open(provider === 'github' ? 'https://github.com/login/oauth/authorize?state=fixture'
    : 'https://connect.linux.do/oauth2/authorize?state=fixture');
};
</script>`);
    }
    if (req.url === '/api/user/logout') {
      logoutGets++;
      assert.ok(!(req.headers.cookie || '').includes('virtual-provider-session'));
      assert.ok((req.headers.cookie || '').includes('old-site-session'));
      assert.equal(req.headers['new-api-user'], '7');
      if (scenario === 'logout redirect') {
        res.writeHead(307, { Location: outside.origin + '/capture' });
        return res.end();
      }
      const failureStatus = { 'logout unauthorized': 401, 'logout forbidden': 403,
        'logout server failure': 503, 'logout business failure': 200 }[scenario];
      if (failureStatus) {
        res.statusCode = failureStatus;
        return res.end(JSON.stringify({ success: false }));
      }
      res.setHeader('Set-Cookie', 'session=; Max-Age=0; Path=/');
      return res.end(JSON.stringify({ success: true }));
    }
    if (req.url === '/api/status') {
      if (scenario === 'status oversized') return res.end(JSON.stringify({ success: true, padding: 'x'.repeat(1024 * 1024),
        data: { quota_per_unit: 100, github_oauth: true, linuxdo_oauth: true } }));
      if (scenario === 'status invalid JSON') return res.end('{invalid-json');
      if (scenario === 'status redirect') { res.writeHead(302, { Location: '/capture' }); return res.end(); }
      return res.end(JSON.stringify({ success: true,
        data: { quota_per_unit: 100, github_oauth: true, linuxdo_oauth: true } }));
    }
    if (req.url.startsWith('/api/oauth/state')) {
      res.setHeader('Set-Cookie', 'session=virtual-state-session; Path=/; HttpOnly; SameSite=Strict');
      return res.end(JSON.stringify({ success: true, data: 'fixture-state' }));
    }
    if (req.url.startsWith('/oauth/')) {
      const provider = req.url.split('/')[2].split('?')[0];
      res.setHeader('Content-Type', 'text/html');
      return res.end(`<script>
const endpoint='/api/oauth/${provider}?code=fixture-code&state=fixture-state&mode=login';
fetch(endpoint).then(r=>r.json()).then(r=>{localStorage.setItem('user',JSON.stringify(r.data));
  fetch(endpoint).catch(()=>{});});
</script>`);
    }
    if (/^\/api\/oauth\/(github|linuxdo)\?/.test(req.url)) {
      callbackGets++;
      if (scenario === 'redirect') {
        res.writeHead(307, { Location: outside.origin + '/capture?code=fixture-code' });
        return res.end();
      }
      res.setHeader('Set-Cookie', 'session=virtual-account-session; Path=/; HttpOnly; SameSite=Strict');
      return res.end(JSON.stringify({ success: true,
        data: { id: 7, username: 'virtual-user', checked_in: scenario !== 'unknown' } }));
    }
    if (req.url === '/api/user/self') {
      assert.equal(req.headers['new-api-user'], '7');
      assert.ok((req.headers.cookie || '').includes('virtual-account-session'));
      if (scenario === 'profile redirect') { res.writeHead(302, { Location: '/capture' }); return res.end(); }
      return res.end(JSON.stringify({ success: true, data: {
        id: scenario === 'wrong profile' ? 8 : 7, username: 'virtual-user', quota: 5000, used_quota: 2500,
      } }));
    }
    res.statusCode = 404; res.end('{}');
  });
  t.after(site.close);

  for (const [name, provider, status, code, claim] of [
    ['github popup', 'github', 'observed', 'ACCOUNT_OBSERVED', 'accepted'],
    ['linuxdo popup', 'linuxdo', 'observed', 'ACCOUNT_OBSERVED', 'accepted'],
    ['first existing session', 'github', 'observed', 'ACCOUNT_OBSERVED', 'accepted'],
    ['profile redirect', 'github', 'unverified', 'PROFILE_UNAVAILABLE', undefined],
    ['provider authorization', 'github', 'manual_required', 'PROVIDER_AUTHORIZATION_REQUIRED', undefined],
    ['linuxdo consent', 'linuxdo', 'manual_required', 'PROVIDER_AUTHORIZATION_REQUIRED', undefined],
    ['interactive consent', 'linuxdo', 'observed', 'ACCOUNT_OBSERVED', 'accepted'],
    ['unanswered consent', 'linuxdo', 'manual_required', 'PROVIDER_AUTHORIZATION_REQUIRED', undefined],
    ['unknown', 'github', 'observed', 'ACCOUNT_OBSERVED', 'unknown'],
    ['wrong profile', 'github', 'unverified', 'ACCOUNT_IDENTITY_MISMATCH', undefined],
    ['wrong account', 'linuxdo', 'unverified', 'ACCOUNT_IDENTITY_MISMATCH', undefined],
    ['provider expired', 'github', 'manual_required', 'SESSION_EXPIRED', undefined],
    ['challenge', 'linuxdo', 'manual_required', 'HUMAN_VERIFICATION_REQUIRED', undefined],
    ['redirect', 'github', 'unverified', 'UNEXPECTED_ORIGIN', undefined],
    ['provider initial 302', 'github', 'error', 'UNEXPECTED_ORIGIN', undefined],
    ['provider initial 307', 'linuxdo', 'error', 'UNEXPECTED_ORIGIN', undefined],
  ]) {
    await t.test(name, async () => {
      scenario = name; callbackGets = 0; oldSessionOnLogin = false;
      const oldState = { cookies: [{ name: 'session', value: 'old-site-session', domain: '127.0.0.1',
        path: '/', expires: -1, httpOnly: true, secure: false, sameSite: 'Strict' }],
        origins: [{ origin: site.origin, localStorage: [{ name: 'user', value: '{"id":7}' }] }] };
      const fresh = sanitizeState(oldState, provider, site.origin, true);
      const context = forbidDirectApi(await browser.newContext({ storageState: fresh, serviceWorkers: 'block' }));
      await context.route(/https:\/\/(github\.com|connect\.linux\.do)\//, route => {
        if (scenario.startsWith('provider initial')) return route.fulfill({ status: Number(scenario.slice(-3)),
          headers: { Location: outside.origin + '/capture?code=synthetic-code' } });
        if (scenario.endsWith('consent')) return route.fulfill({ contentType: 'text/html; charset=utf-8',
          body: '<a href="' + site.origin + '/oauth/linuxdo?code=fixture-code&state=fixture-state">允许</a>' });
        return route.fulfill({ contentType: 'text/html', body: scenario === 'provider expired' ? '<input type="password">'
          : scenario === 'provider authorization' ? '<button>Authorize AgentRouter</button>' : `<script>location.href=${JSON.stringify(site.origin + '/oauth/' + provider + '?code=fixture-code&state=fixture-state')};</script>` });
      });
      try {
        const mode = name === 'unanswered consent' ? 'interactive_checkin'
          : ['first existing session', 'interactive consent'].includes(name) ? 'connect' : 'checkin';
        const observing = observeAccount(context, { mode, provider,
          expected_user_id: name === 'first existing session' ? undefined : name === 'wrong account' ? '9' : '7' }, site.origin, 4000);
        if (name === 'interactive consent') {
          const page = context.pages()[0] || await context.waitForEvent('page');
          await page.getByRole('link', { name: '允许' }).click({ timeout: 4000 });
        }
        const observed = await observing;
        assert.equal(observed.status, status, observed.code);
        assert.equal(observed.code, code);
        assert.equal(observed.claim, claim);
        assert.equal(oldSessionOnLogin, false);
        assert.equal(callbackGets, ['challenge', 'provider expired', 'provider authorization', 'linuxdo consent', 'unanswered consent'].includes(name) || name.startsWith('provider initial') ? 0 : 1);
        if (name === 'unanswered consent') assert.equal(observed.attempted, false);
        if (status === 'observed') {
          assert.deepEqual([observed.user_id, observed.balance, observed.historicUsage], ['7', 50, 25]);
          assert.ok(observed.storage_state.cookies.every(item => item.domain === '127.0.0.1'));
        } else assert.equal(observed.storage_state, undefined);
        assert.equal(outsideHits, 0);
      } finally { await context.close(); }
    });
  }

  for (const outcome of ['status oversized', 'status invalid JSON', 'status redirect']) {
    await t.test('browser status read rejects ' + outcome, async () => {
      scenario = outcome;
      const context = forbidDirectApi(await browser.newContext({ serviceWorkers: 'block' }));
      try {
        const observed = await observeAccount(context, { mode: 'connect', provider: 'github' }, site.origin, 4000);
        assert.equal(observed.status, 'error');
        assert.equal(observed.code, 'SITE_CONFIGURATION_UNAVAILABLE');
        assert.equal(observed.attempted, false);
        assert.equal(directApiGets, 0);
        assert.equal(sameSiteRedirectHits, 0);
      } finally { await context.close(); }
    });
  }

  await t.test('daily logout invalidates the site session and does not follow a redirect', async () => {
    for (const outcome of ['logout successful', 'logout redirect']) {
      scenario = outcome;
      const context = forbidDirectApi(await browser.newContext({ storageState: { cookies: [{ name: 'session',
        value: 'old-site-session', domain: '127.0.0.1', path: '/', expires: -1, httpOnly: true,
        secure: false, sameSite: 'Lax' }], origins: [] }, serviceWorkers: 'block' }));
      try {
        assert.equal(await logoutSite(context, site.origin, '7'), outcome === 'logout successful');
        if (outcome === 'logout successful') assert.equal((await context.cookies()).length, 0);
        assert.equal(outsideHits, 0);
      } finally { await context.close(); }
    }
  });

  for (const provider of ['github', 'linuxdo']) {
    for (const outcome of ['expired site session', 'logout unauthorized', 'logout successful',
      'logout forbidden', 'logout server failure', 'logout redirect', 'logout business failure']) {
      await t.test(provider + ' daily login after ' + outcome, async () => {
        scenario = outcome; callbackGets = 0; oldSessionOnLogin = false; loginGets = 0; logoutGets = 0;
        const now = Math.floor(Date.now() / 1000);
        const input = { mode: 'checkin', provider, expected_user_id: '7' };
        const original = sanitizeState({ cookies: [{ name: 'session', value: 'old-site-session',
          domain: '127.0.0.1', path: '/', expires: outcome === 'expired site session' ? now - 60 : now + 3600,
          httpOnly: true, secure: false, sameSite: 'Lax' }, {
          name: provider === 'github' ? 'user_session' : '_t', value: 'virtual-provider-session',
          domain: provider === 'github' ? 'github.com' : 'connect.linux.do', path: '/', expires: now + 3600,
          httpOnly: true, secure: true, sameSite: 'Lax' }], origins: [{ origin: site.origin,
          localStorage: [{ name: 'user', value: '{"id":7}' }] }] }, provider, site.origin);
        const contexts = [];
        let providerGets = 0;
        const fixtureBrowser = { newContext: async options => {
          const context = forbidDirectApi(await browser.newContext(options));
          contexts.push(context);
          await context.route(/https:\/\/(github\.com|connect\.linux\.do)\//, async route => {
            providerGets++;
            const headers = await route.request().allHeaders();
            assert.ok((headers.cookie || '').includes('virtual-provider-session'));
            assert.ok(!(headers.cookie || '').includes('old-site-session'));
            return route.fulfill({ contentType: 'text/html', body: '<script>location.href='
              + JSON.stringify(site.origin + '/oauth/' + provider + '?code=fixture-code&state=fixture-state') + ';</script>' });
          });
          return context;
        } };
        try {
          const observed = await runLogin(fixtureBrowser, input, original, site.origin, 4000);
          const proceeds = ['expired site session', 'logout unauthorized', 'logout successful'].includes(outcome);
          assert.equal(observed.status, proceeds ? 'observed' : 'error', observed.code);
          assert.equal(observed.code, proceeds ? 'ACCOUNT_OBSERVED' : 'LOGOUT_FAILED');
          assert.equal(observed.attempted, proceeds);
          assert.equal(logoutGets, outcome === 'expired site session' ? 0 : 1);
          assert.equal(loginGets, proceeds ? 1 : 0);
          assert.equal(providerGets, proceeds ? 1 : 0);
          assert.equal(callbackGets, proceeds ? 1 : 0);
          assert.equal(oldSessionOnLogin, false);
          if (proceeds) {
            assert.equal(observed.user_id, '7');
            assert.equal(observed.claim, 'accepted');
            assert.ok(observed.storage_state.cookies.some(item => item.value === 'virtual-provider-session'));
            assert.ok(!observed.storage_state.cookies.some(item => item.value === 'old-site-session'));
          } else assert.equal(observed.storage_state, undefined);
          assert.equal(outsideHits, 0);
          assert.deepEqual(outsideCookies, []);
        } finally { await Promise.all(contexts.map(context => context.close().catch(() => {}))); }
      });
    }
  }

  assert.equal(directApiGets, 0, 'status, profile, and logout all use browser requests');
  assert.equal(sameSiteRedirectHits, 0, 'browser API requests reject even same-site redirects');

  await t.test('account headers and offsite form submissions are blocked', async () => {
    scenario = 'github popup';
    const context = await browser.newContext({ serviceWorkers: 'block' });
    try {
      await restrictOAuthNetwork(context, site.origin, 'github', () => {});
      const page = await context.newPage();
      await page.goto(site.origin + '/login');
      const delivered = await page.evaluate(async external => {
        const attempts = [
          { method: 'POST', body: 'virtual-only' },
          { headers: { 'New-API-User': '7' } },
          { headers: { Authorization: 'Bearer virtual-only' } },
        ];
        return Promise.all(attempts.map(options => fetch(external + '/capture', options).then(() => true, () => false)));
      }, outside.origin);
      assert.deepEqual(delivered, [false, false, false]);
      assert.equal(outsideHits, 0);
    } finally { await context.close(); }
  });

  await t.test('provider 307 and 308 redirects cannot forward entered form values', async () => {
    for (const redirectStatus of [307, 308]) {
      const context = await browser.newContext({ serviceWorkers: 'block' });
      await context.route('https://github.com/fixture/**', route => {
        if (route.request().url().endsWith('/form')) return route.fulfill({ contentType: 'text/html', body:
          '<form method="post" action="/fixture/redirect"><input name="password" value="synthetic-only"></form>' });
        return route.fulfill({ status: redirectStatus, headers: { Location: outside.origin + '/capture' } });
      });
      try {
        let blocked = false;
        await restrictOAuthNetwork(context, site.origin, 'github', () => {}, () => { blocked = true; });
        const page = await context.newPage();
        await page.goto('https://github.com/fixture/form');
        await page.evaluate(() => document.querySelector('form').submit());
        await page.waitForURL('chrome-error://*', { timeout: 1000 }).catch(() => {});
        assert.equal(blocked, true);
        assert.equal(outsideHits, 0);
      } finally { await context.close(); }
    }
  });
});
