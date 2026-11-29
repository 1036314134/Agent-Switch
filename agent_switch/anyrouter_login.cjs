'use strict';

const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');

const ORIGIN = 'https://anyrouter.top';
const HUMAN_TEXT = /人机验证|安全验证|^验证码$|请完成验证码|请输入验证码|验证您是真人|verify (?:that )?you are human|captcha|turnstile/i;

function result(status, code, attempted = false, claim = 'unknown', balance = null, historicUsage = null) {
  return { status, code, attempted, claim, balance, historicUsage };
}

function loadChromium() {
  const bundled = path.join(os.homedir(), '.cache', 'codex-runtimes', 'codex-primary-runtime',
    'dependencies', 'node', 'node_modules', 'playwright');
  for (const location of ['playwright', bundled]) {
    try { return require(location).chromium; } catch {}
  }
  return null;
}

function chromeExecutable() {
  for (const dir of [process.env.ProgramFiles, process.env['ProgramFiles(x86)'], process.env.LOCALAPPDATA]) {
    if (!dir) continue;
    const file = path.join(dir, 'Google', 'Chrome', 'Application', 'chrome.exe');
    if (fs.existsSync(file)) return file;
  }
  return null;
}

async function restrictNetwork(context, page, origin, credentials = {}, hasFormValues = () => false, onLogin = () => {}) {
  const balanceOnly = credentials.mode === 'balance';
  function allowedForBalance(url, method) {
    if (method === 'POST') return url.origin === origin && url.pathname === '/api/user/login';
    if (!['GET', 'HEAD', 'OPTIONS'].includes(method)) return false;
    if (url.origin === origin && url.pathname.startsWith('/api/')) {
      return ['/api/status', '/api/notice', '/api/user/self'].includes(url.pathname);
    }
    return true;
  }

  function exposesCredentials(url) {
    if (url.username || url.password) return true;
    for (const part of url.pathname.split('/')) {
      let value;
      try { value = decodeURIComponent(part); } catch { return true; }
      if (value && (value === credentials.password || value === credentials.username)) return true;
    }
    for (const [name, value] of url.searchParams) {
      if (/^(?:username|password|passwd|authorization|token)$/i.test(name)) return true;
      if (value && (value === credentials.password || value === credentials.username)) return true;
    }
    return false;
  }

  // Chrome normally follows a 307/308 internally, without a second Playwright route callback.
  // Inspect redirects before Chrome forwards a form body, credential header or account request.
  const cdp = await context.newCDPSession(page);
  const { frameTree } = await cdp.send('Page.getFrameTree');
  cdp.on('Fetch.requestPaused', async event => {
    const { request, requestId, responseStatusCode = 0, responseHeaders = [] } = event;
    let blocked = false;
    try {
      const location = responseHeaders.find(h => h.name.toLowerCase() === 'location');
      if (location && responseStatusCode >= 300 && responseStatusCode < 400) {
        const url = new URL(request.url);
        const target = new URL(location.value, url);
        blocked = target.origin !== origin && (exposesCredentials(target) || exposesCredentials(url)
          || !['GET', 'HEAD'].includes(request.method) || url.pathname.startsWith('/api/user/')
          || (event.resourceType === 'Document' && event.frameId === frameTree.frame.id && hasFormValues())
          || Object.keys(request.headers).some(k => /^(?:authorization|new-api-user)$/i.test(k)));
        if (balanceOnly && (request.method === 'POST' || !allowedForBalance(target, request.method))) blocked = true;
      }
    } catch { blocked = true; }
    const command = blocked ? cdp.send('Fetch.failRequest', { requestId, errorReason: 'BlockedByClient' })
      : cdp.send('Fetch.continueRequest', { requestId });
    await command.catch(() => {}); // The page may have closed while the response was pending.
  });
  await cdp.send('Fetch.enable', {
    patterns: [{ urlPattern: balanceOnly ? '*' : origin + '/*', requestStage: 'Response' }],
  });
  const submitted = new Set();
  await context.route('**/*', route => {
    const request = route.request();
    const url = new URL(request.url());
    if (balanceOnly && !allowedForBalance(url, request.method())) return route.abort();
    if (url.origin !== origin) {
      if (exposesCredentials(url) || Object.keys(request.headers()).some(k => /^(?:authorization|new-api-user)$/i.test(k))) {
        return route.abort();
      }
      if ((request.isNavigationRequest() && hasFormValues()) || !['GET', 'HEAD', 'OPTIONS'].includes(request.method())) {
        // An embedded challenge may communicate with its own provider.
        const embeddedRead = request.headers()['sec-fetch-dest'] === 'iframe' && request.method() === 'GET';
        if (embeddedRead) return route.fallback();
        let frame;
        try { frame = request.frame(); } catch { return route.abort(); }
        if (!frame.parentFrame()) return route.abort();
        if (!['GET', 'HEAD', 'OPTIONS'].includes(request.method()) && !frame.url().startsWith(url.origin + '/')) return route.abort();
      }
      return route.fallback();
    }
    if (request.method() === 'POST' && ['/api/user/login', '/api/user/sign_in'].includes(url.pathname)) {
      if (submitted.has(url.pathname)) return route.abort();
      submitted.add(url.pathname);
      if (url.pathname === '/api/user/login') onLogin();
    }
    return route.fallback();
  });
}

async function needsHuman(page) {
  const widgets = page.locator('iframe[src*="challenges.cloudflare.com"], iframe[src*="captcha" i], iframe[title*="captcha" i]');
  if (await widgets.filter({ visible: true }).count()) return true;
  for (const frame of page.frames()) {
    if (frame.parentFrame()) {
      const container = await frame.frameElement().catch(() => null);
      if (!container) continue;
      const visible = await container.isVisible().catch(() => false);
      await container.dispose();
      if (!visible) continue;
    }
    if (await frame.getByText(HUMAN_TEXT).filter({ visible: true }).count().catch(() => 0)) return true;
  }
  return false;
}

function claimFromResponse(response) {
  const message = String(response?.message || '');
  if (/已经?签到成功|已经?成功签到|今日成功领取|签到成功|领取成功/.test(message) && response?.success === true) return 'accepted';
  if (/(?:今日|今天|本日)已(?:经)?(?:签到|领取)|已(?:经)?(?:签到|领取)(?:过|了|$)|(?:请勿|无需|不能)重复(?:签到|领取)|already\s+(?:been\s+)?(?:signed|checked|claimed)/i.test(message)) {
    return 'already';
  }
  return response?.success === true ? 'accepted' : 'unknown';
}

async function dismissNotice(page) {
  const close = page.getByRole('button', { name: /^(今日关闭|Hide Today|Close for today)$/i });
  if (!await close.isVisible()) return;
  // The official modal remains visible during its exit animation, then unmounts.
  // It may also close itself while Playwright is waiting for the button to settle.
  try { await close.click({ timeout: 3000 }); }
  catch (error) { if (await close.isVisible()) throw error; }
  await close.waitFor({ state: 'hidden' });
}

function observeResponse(page, origin, pathname, method, timeout) {
  return page.waitForResponse(response => {
    const url = new URL(response.url());
    return url.origin === origin && url.pathname === pathname && response.request().method() === method;
  }, { timeout }).then(response => response.json()).catch(() => null);
}

async function readBalanceProfile(context, origin, id) {
  // The login page can navigate during this GET. Its browser context retains the same session.
  const endpoint = origin + '/api/user/self';
  const response = await context.request.get(endpoint, {
    headers: { 'New-API-User': String(id) }, maxRedirects: 0, timeout: 12000,
  });
  try {
    if (!response.ok() || response.url() !== endpoint) return null;
    const { success, data } = await response.json();
    if (success !== true || !data) return null;
    return { id: data.id, username: data.username, quota: data.quota, used: data.used_quota };
  } finally { await response.dispose(); }
}

async function observeAccount(context, credentials, origin = ORIGIN) {
  const page = await context.newPage();
  page.setDefaultTimeout(12000);
  let attempted = false;
  let formValuesEntered = false;
  let claim = 'unknown';
  let failureCode = 'LOGIN_PAGE_UNAVAILABLE';
  try {
    await restrictNetwork(context, page, origin, credentials, () => formValuesEntered, () => { attempted = true; });
    const statusResponse = observeResponse(page, origin, '/api/status', 'GET', 45000);
    await page.goto(origin + '/login', { waitUntil: 'domcontentloaded', timeout: 45000 });
    if (await needsHuman(page)) return result('manual_required', 'HUMAN_VERIFICATION_REQUIRED');
    if (new URL(page.url()).origin !== origin) return result('error', 'UNEXPECTED_ORIGIN');
    const status = await statusResponse;
    const unit = Number(status?.data?.quota_per_unit);
    if (await needsHuman(page)) return result('manual_required', 'HUMAN_VERIFICATION_REQUIRED');
    if (status?.success !== true || !Number.isFinite(unit) || unit <= 0) {
      return result('error', 'SITE_CONFIGURATION_UNAVAILABLE');
    }
    failureCode = 'LOGIN_FORM_UNAVAILABLE';
    await dismissNotice(page);
    const emailLogin = page.getByRole('button', { name: /使用\s*邮箱或用户名\s*登录|Use Email or Username/i });
    const username = page.locator('#username');
    await Promise.any([emailLogin, username].map(control => control.waitFor({ state: 'visible' })));
    if (await emailLogin.isVisible()) await emailLogin.click();
    await username.waitFor({ state: 'visible' });
    if (new URL(page.url()).origin !== origin) return result('error', 'UNEXPECTED_ORIGIN');
    if (await needsHuman(page)) return result('manual_required', 'HUMAN_VERIFICATION_REQUIRED');
    formValuesEntered = true;
    await username.fill(credentials.username);
    await page.locator('#password').fill(credentials.password);
    await dismissNotice(page);
    if (await needsHuman(page)) return result('manual_required', 'HUMAN_VERIFICATION_REQUIRED');
    const loginResponse = observeResponse(page, origin, '/api/user/login', 'POST', 30000);
    const signInResponse = credentials.mode === 'balance' ? null : observeResponse(page, origin, '/api/user/sign_in', 'POST', 45000);
    // The official page signs in after login. Observe that request, never send another.
    await page.getByRole('button', { name: /^(继续|Continue)$/i }).click();
    const login = await loginResponse;
    if (await needsHuman(page)) return result('manual_required', 'HUMAN_VERIFICATION_REQUIRED', attempted);
    if (!attempted) return result('error', 'LOGIN_NOT_SUBMITTED');
    if (login?.success === false) {
      if (HUMAN_TEXT.test(String(login.message || ''))) return result('manual_required', 'HUMAN_VERIFICATION_REQUIRED', true);
      return result('error', 'LOGIN_FAILED', true);
    }
    if (login?.success !== true || !login.data?.id) return result('unverified', 'LOGIN_RESULT_UNKNOWN', true);
    if (login.data.username !== credentials.username) return result('unverified', 'ACCOUNT_IDENTITY_MISMATCH', true);
    if (signInResponse) {
      const signIn = await signInResponse;
      if (HUMAN_TEXT.test(String(signIn?.message || ''))) return result('manual_required', 'HUMAN_VERIFICATION_REQUIRED', true);
      claim = claimFromResponse(signIn);
      // Login may replace the document just as the sign-in response arrives.
      await page.waitForURL(url => url.origin === origin && /^\/console(?:\/|$)/.test(url.pathname),
        { waitUntil: 'domcontentloaded', timeout: 4000 }).catch(() => {});
    }
    if (await needsHuman(page)) return result('manual_required', 'HUMAN_VERIFICATION_REQUIRED', true, claim);
    if (new URL(page.url()).origin !== origin) return result('unverified', 'UNEXPECTED_ORIGIN', true, claim);

    const profile = credentials.mode === 'balance'
      ? await readBalanceProfile(context, origin, login.data.id).catch(() => null)
      : await page.evaluate(async id => {
        const response = await fetch('/api/user/self', { credentials: 'same-origin', redirect: 'error',
          cache: 'no-store', signal: AbortSignal.timeout(12000), headers: { 'New-API-User': String(id) } });
        if (!response.ok) return null;
        const { success, data } = await response.json();
        if (success !== true || !data) return null;
        return { id: data.id, username: data.username, quota: data.quota, used: data.used_quota };
      }, login.data.id).catch(() => null);
    if (profile && (profile.username !== credentials.username
        || (credentials.mode === 'balance' && String(profile.id) !== String(login.data.id)))) {
      return result('unverified', 'ACCOUNT_IDENTITY_MISMATCH', true, claim);
    }
    if (!profile || !Number.isFinite(profile.quota) || !Number.isFinite(profile.used)) {
      return result('unverified', 'PROFILE_UNAVAILABLE', true, claim);
    }
    const observed = result('observed', 'ACCOUNT_OBSERVED', true, claim, profile.quota / unit, profile.used / unit);
    if (credentials.mode === 'balance') {
      observed.user_id = String(profile.id);
      observed.username = profile.username;
    }
    // Only keep the official site's session and clearance scoped to its profile endpoint.
    const cookies = (await context.cookies(origin + '/api/user/self').catch(() => [])).filter(cookie =>
      ['session', 'acw_tc', 'acw_sc__v2', 'cf_clearance', '__cf_bm'].includes(cookie.name)
      && cookie.domain.replace(/^\./, '') === new URL(origin).hostname);
    if (String(profile.id) === String(login.data.id) && cookies.some(cookie => cookie.name === 'session')) {
      observed.balance_session = { user_id: String(login.data.id), username: profile.username, cookies };
    }
    return observed;
  } catch {
    if (await needsHuman(page).catch(() => false)) return result('manual_required', 'HUMAN_VERIFICATION_REQUIRED', attempted);
    return attempted ? result('unverified', 'LOGIN_RESULT_UNKNOWN', true, claim) : result('error', failureCode);
  }
}

async function main() {
  let input = '';
  process.stdin.setEncoding('utf8');
  for await (const chunk of process.stdin) {
    input += chunk;
    if (input.length > 16384) return result('error', 'INVALID_INPUT');
  }
  let credentials;
  try { credentials = JSON.parse(input); } catch { return result('error', 'INVALID_INPUT'); }
  if (!credentials || typeof credentials.username !== 'string' || !credentials.username.length
      || typeof credentials.password !== 'string' || !credentials.password.length) return result('error', 'INVALID_INPUT');

  // A caller's Playwright debug configuration must not log values entered into login fields.
  delete process.env.DEBUG;
  delete process.env.PWDEBUG;
  const chromium = loadChromium();
  if (!chromium) return result('error', 'PLAYWRIGHT_UNAVAILABLE');
  const executablePath = chromeExecutable();
  if (!executablePath) return result('error', 'CHROME_UNAVAILABLE');
  const browser = await chromium.launch({ executablePath, headless: true }).catch(() => null);
  if (!browser) return result('error', 'CHROME_UNAVAILABLE');
  try {
    const context = await browser.newContext({ locale: 'zh-CN', serviceWorkers: 'block' });
    return await observeAccount(context, credentials);
  } finally {
    await browser.close().catch(() => {});
  }
}

if (require.main === module) {
  main().catch(() => result('error', 'SITE_REQUEST_FAILED')).then(value => console.log(JSON.stringify(value)));
}

module.exports = { observeAccount, restrictNetwork, claimFromResponse, loadChromium, chromeExecutable, needsHuman };
