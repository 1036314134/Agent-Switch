'use strict';

const assert = require('node:assert/strict');
const http = require('node:http');
const os = require('node:os');
const path = require('node:path');
const test = require('node:test');
const { observeAccount, restrictNetwork, claimFromResponse } = require('../agent_switch/anyrouter_login.cjs');

function listen(handler) {
  const server = http.createServer(handler);
  return new Promise(resolve => server.listen(0, '127.0.0.1', () => resolve({
    origin: 'http://127.0.0.1:' + server.address().port,
    close: () => server.close(),
  })));
}

const form = `<meta charset="utf-8"><input id="username"><input id="password" type="password"><button>继续</button>
<script>
fetch('/api/status');
document.querySelector('button').onclick = async () => {
  const response = await fetch('/api/user/login', {method:'POST',body:'fixture'});
  const login = await response.json();
  if (login.success) {
    await fetch('/api/user/sign_in', {method:'POST'});
    setTimeout(() => location.assign('/console'), 75);
  }
};
</script>`;

test('official form observations and browser redirect protection on local fixtures', async t => {
  let chromium;
  try { ({ chromium } = require('playwright')); } catch {
    ({ chromium } = require(path.join(os.homedir(), '.cache', 'codex-runtimes', 'codex-primary-runtime',
      'dependencies', 'node', 'node_modules', 'playwright')));
  }
  const browser = await chromium.launch({ channel: 'chrome', headless: true });
  t.after(() => browser.close());
  let scenario, loginPosts, claimPosts, profileOnConsole, externalHits = 0, challengeLoads = 0;
  const outside = await listen((req, res) => {
    if (req.url === '/cdn.js') {
      res.setHeader('Content-Type', 'application/javascript');
      return res.end('window.cdnLoaded = true;');
    }
    if (req.url === '/widget') {
      challengeLoads++;
      res.setHeader('Content-Type', 'text/html');
      return res.end('<p>Verify you are human</p>');
    }
    externalHits++; res.end('outside');
  });
  t.after(outside.close);
  const site = await listen((req, res) => {
    if (req.url === '/login') {
      res.setHeader('Content-Type', 'text/html;charset=utf-8');
      if (scenario === 'challenge') return res.end('<p>请完成人机验证</p>');
      if (scenario === 'external challenge') {
        return res.end('<script src="' + outside.origin + '/cdn.js"></script><iframe src="' + outside.origin + '/widget"></iframe>' + form);
      }
      if (scenario === 'hidden widget') return res.end('<iframe hidden src="' + outside.origin + '/widget"></iframe>' + form);
      if (scenario === 'balance navigation') {
        return res.end(form.replace("await fetch('/api/user/sign_in', {method:'POST'});",
          "fetch('/api/user/sign_in', {method:'POST'}).catch(() => {});"));
      }
      if (scenario === 'notice closing') return res.end(form + `<style>
        @keyframes exit {to {transform: translateX(200px)}} .leaving {animation: exit .45s linear forwards}
        </style><button id="notice" onclick="this.className='leaving';setTimeout(()=>this.remove(),450)">今日关闭</button>`);
      return res.end(form);
    }
    if (req.url === '/console') {
      res.setHeader('Content-Type', 'text/html');
      return res.end('<p>Console</p>');
    }
    if (req.url === '/redirect307' || req.url === '/redirect308') {
      res.writeHead(Number(req.url.slice(-3)), { Location: outside.origin + '/capture' });
      return res.end();
    }
    if (req.url === '/balance-redirect') {
      res.writeHead(307, { Location: '/api/user/sign_in' });
      return res.end();
    }
    const data = { id: 7, username: 'fixture', quota: 5000, used_quota: 2500, quota_per_unit: 100 };
    if (req.url === '/api/user/login') {
      loginPosts++;
      res.setHeader('Set-Cookie', ['session=local-fixture; HttpOnly; Path=/', 'unrelated=omit; Path=/']);
    }
    if (req.url === '/api/user/sign_in') {
      claimPosts++;
      if (scenario === 'already') return res.end(JSON.stringify({ success: false, message: '今日已签到' }));
    }
    if (req.url === '/api/user/self') {
      profileOnConsole = req.headers.referer === site.origin + '/console';
      if (scenario === 'wrong identity') data.username = 'someone-else';
      if (scenario === 'balance navigation') {
        res.setHeader('Content-Type', 'application/json');
        const authenticated = req.headers['new-api-user'] === '7' && req.headers.cookie?.includes('session=local-fixture');
        setTimeout(() => res.end(JSON.stringify({ success: authenticated, data })), 300);
        return;
      }
    }
    res.setHeader('Content-Type', 'application/json');
    res.end(JSON.stringify({ success: true, data }));
  });
  t.after(site.close);

  for (const [name, status, code, claim] of [
    ['accepted', 'observed', 'ACCOUNT_OBSERVED', 'accepted'],
    ['already', 'observed', 'ACCOUNT_OBSERVED', 'already'],
    ['wrong identity', 'unverified', 'ACCOUNT_IDENTITY_MISMATCH', 'accepted'],
    ['challenge', 'manual_required', 'HUMAN_VERIFICATION_REQUIRED', 'unknown'],
    ['external challenge', 'manual_required', 'HUMAN_VERIFICATION_REQUIRED', 'unknown'],
    ['hidden widget', 'observed', 'ACCOUNT_OBSERVED', 'accepted'],
    ['notice closing', 'observed', 'ACCOUNT_OBSERVED', 'accepted'],
  ]) {
    await t.test(name, async () => {
      scenario = name; loginPosts = 0; claimPosts = 0; profileOnConsole = false;
      const context = await browser.newContext({ serviceWorkers: 'block' });
      try {
        const summary = await observeAccount(context, { username: 'fixture', password: 'fixture' }, site.origin);
        assert.equal(summary.status, status, JSON.stringify(summary));
        assert.equal(summary.code, code);
        assert.equal(summary.claim, claim);
        assert.equal(summary.attempted, !name.includes('challenge'));
        assert.equal(loginPosts, name.includes('challenge') ? 0 : 1);
        assert.equal(claimPosts, loginPosts);
        if (status === 'observed') {
          assert.deepEqual([summary.balance, summary.historicUsage], [50, 25]);
          assert.equal(summary.balance_session.user_id, '7');
          assert.deepEqual(summary.balance_session.cookies.map(cookie => cookie.name), ['session']);
          assert.equal(profileOnConsole, true);
        }
        if (name === 'external challenge') {
          assert.ok(challengeLoads > 0);
          assert.equal(await context.pages()[0].evaluate(() => window.cdnLoaded), true);
        }
      } finally { await context.close(); }
    });
  }
  await t.test('does not send credentials to external forms or via a 307/308 redirect', async () => {
    const context = await browser.newContext({ serviceWorkers: 'block' });
    try {
      const page = await context.newPage();
      await restrictNetwork(context, page, site.origin, { username: 'test-user', password: 'private-fixture' }, () => true);
      await page.goto(site.origin + '/login');
      const exposed = await page.evaluate(async target => {
        const urls = ['/redirect307', '/redirect308', target + '/capture'];
        const attempts = await Promise.all(urls.map(url => fetch(url, { method: 'POST', body: 'fixture' }).then(() => true, () => false)));
        attempts.push(await fetch(target + '/capture?password=private-fixture').then(() => true, () => false));
        return attempts;
      }, outside.origin);
      assert.deepEqual(exposed, [false, false, false, false]);
      await page.evaluate(target => {
        const form = document.createElement('form');
        form.method = 'post'; form.action = target + '/capture';
        document.body.append(form); form.submit();
      }, outside.origin);
      await page.waitForURL('chrome-error://*', { timeout: 800 }).catch(() => {});
      assert.equal(externalHits, 0);
    } finally { await context.close(); }
  });
  await t.test('a second frontend sign-in POST cannot reach the site', async () => {
    claimPosts = 0;
    const context = await browser.newContext({ serviceWorkers: 'block' });
    try {
      const page = await context.newPage();
      await restrictNetwork(context, page, site.origin);
      await page.goto(site.origin + '/login');
      const delivered = await page.evaluate(async () => {
        const submit = () => fetch('/api/user/sign_in', { method: 'POST' }).then(() => true, () => false);
        return [await submit(), await submit()];
      });
      assert.deepEqual(delivered, [true, false]);
      assert.equal(claimPosts, 1);
    } finally { await context.close(); }
  });
  await t.test('balance signs in to the account and reads its profile without posting a claim', async () => {
    scenario = 'accepted'; loginPosts = 0; claimPosts = 0; profileOnConsole = true;
    const context = await browser.newContext({ serviceWorkers: 'block' });
    try {
      const reading = await observeAccount(context, { username: 'fixture', password: 'fixture', mode: 'balance' }, site.origin);
      assert.equal(reading.status, 'observed');
      assert.equal(reading.user_id, '7');
      assert.equal(reading.balance, 50);
      assert.equal(reading.claim, 'unknown');
      assert.equal(loginPosts, 1);
      assert.equal(claimPosts, 0);
      assert.equal(profileOnConsole, false);
      const redirected = await context.pages()[0].evaluate(() =>
        fetch('/balance-redirect').then(() => true, () => false));
      assert.equal(redirected, false);
      assert.equal(claimPosts, 0);
    } finally { await context.close(); }
  });
  await t.test('profile read survives the login page navigating during a slow balance response', async () => {
    scenario = 'balance navigation'; loginPosts = 0; claimPosts = 0;
    const context = await browser.newContext({ serviceWorkers: 'block' });
    try {
      const reading = await observeAccount(context, { username: 'fixture', password: 'fixture', mode: 'balance' }, site.origin);
      assert.equal(reading.status, 'observed');
      assert.equal(reading.balance, 50);
      assert.equal(loginPosts, 1);
      assert.equal(claimPosts, 0);
      assert.equal(context.pages()[0].url(), site.origin + '/console');
    } finally { await context.close(); }
  });
});

test('claim messages distinguish a fresh reward from a previously claimed one', () => {
  for (const message of ['已签到成功', '已成功签到', '今日成功领取', '今日已签到成功']) {
    assert.equal(claimFromResponse({ success: true, message }), 'accepted');
  }
  for (const message of ['今日已签到', '今天已经领取过奖励', '无需重复签到', 'Already checked in today']) {
    assert.equal(claimFromResponse({ success: false, message }), 'already');
  }
  assert.equal(claimFromResponse({ success: false, message: 'invalid username' }), 'unknown');
});
