'use strict';

const { loadChromium, chromeExecutable, needsHuman } = require('./anyrouter_login.cjs');

const ORIGIN = 'https://agentrouter.org';
const PROVIDERS = new Set(['github', 'linuxdo']);
const HUMAN_TEXT = /人机验证|安全验证|验证码|验证您是真人|verify (?:that )?you are human|captcha|turnstile/i;
const MAX_STATE_BYTES = 512 * 1024;

function loginTimeout(mode) {
  // The parent gives interactive runs 15 minutes, including browser startup and shutdown.
  return mode === 'checkin' ? 60000 : 840000;
}

function result(status, code, attempted = false, extra = {}) {
  return { status, code, attempted, ...extra };
}

function userId(value) {
  if (typeof value === 'number' && Number.isSafeInteger(value) && value > 0) return String(value);
  return typeof value === 'string' && /^[1-9][0-9]{0,17}$/.test(value) ? value : null;
}

function providerHost(host, provider) {
  const root = provider === 'github' ? 'github.com' : 'linux.do';
  return host === root || host.endsWith('.' + root);
}

function permittedHost(host, provider, origin = ORIGIN) {
  return host === new URL(origin).hostname || providerHost(host, provider);
}

function providerOrigin(url, provider) {
  return url.protocol === 'https:' && !url.port && !url.username && !url.password
    && providerHost(url.hostname, provider);
}

function sanitizeState(value, provider, origin = ORIGIN, freshLogin = false) {
  if (!value || !Array.isArray(value.cookies) || !Array.isArray(value.origins)
      || Buffer.byteLength(JSON.stringify(value)) > MAX_STATE_BYTES) return null;
  const siteHost = new URL(origin).hostname;
  const now = Date.now() / 1000;
  const cookies = value.cookies.filter(cookie => {
    if (!cookie || typeof cookie.domain !== 'string' || typeof cookie.name !== 'string'
        || typeof cookie.value !== 'string') return false;
    if (typeof cookie.expires === 'number' && Number.isFinite(cookie.expires)
        && cookie.expires >= 0 && cookie.expires <= now) return false;
    const host = cookie.domain.replace(/^\./, '').toLowerCase();
    if (!permittedHost(host, provider, origin)) return false;
    // Keep WAF clearance while removing the site's authentication before daily OAuth login.
    return !freshLogin || host !== siteHost || ['acw_tc', 'cf_clearance', '__cf_bm'].includes(cookie.name);
  });
  const origins = value.origins.filter(entry => {
    if (!entry || typeof entry.origin !== 'string' || !Array.isArray(entry.localStorage)) return false;
    let url;
    try { url = new URL(entry.origin); } catch { return false; }
    if (url.origin !== entry.origin || (url.origin !== origin && !providerOrigin(url, provider))) return false;
    return !freshLogin || url.origin !== origin;
  });
  return { cookies, origins };
}

async function readJson(response) {
  try {
    const body = await response.body();
    if (body.length > 1024 * 1024) return null;
    const value = JSON.parse(body.toString('utf8'));
    return value && typeof value === 'object' && !Array.isArray(value) ? value : null;
  } catch { return null; }
}

async function siteJson(page, pathname, origin = ORIGIN, expectedId, credentials) {
  try {
    if ((credentials ? pathname !== '/api/user/login' : !['/api/status', '/api/user/self', '/api/user/logout'].includes(pathname))
        || new URL(page.url()).origin !== origin
        || (expectedId !== undefined && userId(expectedId) !== expectedId)) return null;
    // Use Chrome's network path, including the user's system proxy and site TLS session.
    const response = await page.evaluate(async ({ origin, pathname, expectedId, credentials }) => {
      if (location.origin !== origin) return null;
      const endpoint = origin + pathname;
      const request = credentials
        ? { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(credentials) }
        : { method: 'GET', headers: expectedId ? { 'New-API-User': expectedId } : {} };
      const response = await fetch(endpoint, { ...request, mode: 'same-origin', credentials: 'same-origin',
        redirect: 'error', cache: 'no-store', signal: AbortSignal.timeout(12000) });
      if (response.url !== endpoint || response.redirected) return null;
      const result = { url: response.url, status: response.status, value: null };
      const reader = response.body?.getReader();
      if (!reader) return result;
      const chunks = [];
      let size = 0;
      while (true) {
        const chunk = await reader.read();
        if (chunk.done) break;
        size += chunk.value.byteLength;
        if (size > 1024 * 1024) {
          await reader.cancel().catch(() => {});
          return result;
        }
        chunks.push(chunk.value);
      }
      const body = new Uint8Array(size);
      let offset = 0;
      for (const chunk of chunks) { body.set(chunk, offset); offset += chunk.byteLength; }
      try {
        const value = JSON.parse(new TextDecoder('utf-8', { fatal: true }).decode(body));
        if (value && typeof value === 'object' && !Array.isArray(value)) result.value = value;
      } catch {}
      return result;
    }, { origin, pathname, expectedId, credentials });
    return response?.url === origin + pathname ? response : null;
  } catch { return null; }
}

async function logoutSite(context, origin = ORIGIN, expectedId, provider = 'github') {
  let page;
  const navigationGuard = route => {
    const request = route.request();
    if (request.isNavigationRequest() && new URL(request.url()).origin !== origin) return route.abort();
    return route.fallback();
  };
  try {
    if (!PROVIDERS.has(provider)) return false;
    const protectPage = await restrictOAuthNetwork(context, origin, provider, () => {});
    await context.route('**/*', navigationGuard);
    page = await context.newPage();
    await protectPage(page);
    await page.goto(origin + '/', { waitUntil: 'domcontentloaded', timeout: 25000 });
    if (new URL(page.url()).origin !== origin || await needsHuman(page)) return false;
    const response = await siteJson(page, '/api/user/logout', origin, expectedId);
    if (response?.status === 401) return true;
    return response?.status === 200 && response.value?.success === true;
  } catch { return false; }
  finally {
    if (page) await page.close().catch(() => {});
    await context.unroute('**/*', navigationGuard).catch(() => {});
  }
}

// Only fixed, public host and endpoint labels may leave the helper.
const diagnosticPaths = new Map([
  ['agentrouter.org', ['/login', '/api/status', '/api/oauth/state', '/api/oauth/github', '/api/oauth/linuxdo',
    '/oauth/github', '/oauth/linuxdo', '/api/user/self', '/api/user/logout']],
  ['github.com', ['/login', '/login/oauth/authorize']],
  ['connect.linux.do', ['/oauth2/authorize', '/discourse/sso_callback']],
  ['linux.do', ['/login', '/session/sso_provider']],
  ['challenges.cloudflare.com', []],
]);

function blockedRequest(category, url, method, resource, navigation) {
  const host = url?.protocol === 'https:' && !url.port && diagnosticPaths.has(url.hostname) ? url.hostname : 'other';
  const path = diagnosticPaths.get(host)?.includes(url.pathname) ? url.pathname : 'other';
  const type = String(resource).toLowerCase();
  method = String(method).toUpperCase();
  return { category, host, path, method: ['GET', 'HEAD', 'POST', 'PUT', 'PATCH', 'DELETE', 'OPTIONS'].includes(method) ? method : 'other',
    resource: ['document', 'xhr', 'fetch', 'ping', 'beacon', 'preflight', 'script', 'image', 'stylesheet'].includes(type) ? type : 'other',
    navigation };
}

function incidentalPing(method, resource, navigation) {
  return !navigation && method === 'POST' && ['ping', 'beacon'].includes(String(resource).toLowerCase());
}

async function restrictOAuthNetwork(context, origin, provider, onCallback, onBlocked = () => {}) {
  let submitted = false;
  const protectedPages = new WeakMap();

  function protectPage(page) {
    if (protectedPages.has(page)) return protectedPages.get(page);
    const protection = (async () => {
      const cdp = await context.newCDPSession(page);
      cdp.on('Fetch.requestPaused', async event => {
        const { request, requestId, responseStatusCode = 0, responseHeaders = [] } = event;
        let category;
        let destination;
        const navigation = event.resourceType === 'Document';
        try {
          const location = responseHeaders.find(header => header.name.toLowerCase() === 'location');
          if (location && responseStatusCode >= 300 && responseStatusCode < 400) {
            const source = new URL(request.url);
            destination = new URL(location.value, source);
            const accountHeaders = Object.keys(request.headers).some(name => /^(authorization|new-api-user)$/i.test(name));
            if (source.origin === origin) {
              if (destination.origin !== origin) {
                if (accountHeaders) category = 'account_headers';
                else if (source.pathname.startsWith('/api/oauth/') || source.pathname.startsWith('/api/user/')) category = 'account_redirect';
                else if (!['GET', 'HEAD'].includes(request.method)) category = 'method_redirect';
              }
            } else if (providerOrigin(source, provider) && destination.origin !== source.origin) {
              const preservesBody = [307, 308].includes(responseStatusCode) && !['GET', 'HEAD'].includes(request.method);
              const outsideServices = destination.origin !== origin && !providerOrigin(destination, provider);
              if (accountHeaders) category = 'account_headers';
              else if (preservesBody) category = 'method_redirect';
              else if (outsideServices && (navigation || !['GET', 'HEAD'].includes(request.method))) category = 'external_redirect';
            }
          }
        } catch { category = 'invalid_redirect'; }
        const blockedPing = ![307, 308].includes(responseStatusCode)
          && ['method_redirect', 'external_redirect'].includes(category)
          && incidentalPing(request.method, event.resourceType, navigation);
        if (category && !blockedPing) onBlocked(blockedRequest(category, destination, request.method, event.resourceType, navigation));
        await cdp.send(category ? 'Fetch.failRequest' : 'Fetch.continueRequest', category
          ? { requestId, errorReason: 'BlockedByClient' } : { requestId }).catch(() => {});
      });
      await cdp.send('Fetch.enable', { patterns: [{ urlPattern: '*', requestStage: 'Response' }] });
    })();
    protectedPages.set(page, protection);
    return protection;
  }

  context.on('page', page => protectPage(page).catch(() => {}));
  await context.route('**/*', route => {
    const request = route.request();
    let url;
    try { url = new URL(request.url()); } catch { return route.abort(); }
    if (url.origin !== origin) {
      const navigation = request.isNavigationRequest();
      const method = request.method();
      const resource = request.resourceType();
      if (Object.keys(request.headers()).some(name => /^(authorization|new-api-user)$/i.test(name))
          || /(?:^|,)\s*(authorization|new-api-user)\s*(?:,|$)/i
            .test(request.headers()['access-control-request-headers'] || '')) {
        onBlocked(blockedRequest('account_headers', url, method, resource, navigation));
        return route.abort();
      }
      if (!providerOrigin(url, provider)) {
        // Public assets and embedded challenge traffic may load without account headers.
        let embedded = false;
        try { embedded = !!request.frame().parentFrame(); } catch {}
        const challenge = embedded && url.hostname === 'challenges.cloudflare.com';
        if ((navigation || !['GET', 'HEAD', 'OPTIONS'].includes(method)) && !challenge) {
          if (!incidentalPing(method, resource, navigation)) {
            onBlocked(blockedRequest(navigation ? 'external_navigation' : 'external_request', url, method, resource, navigation));
          }
          return route.abort();
        }
      }
    }
    if (url.origin === origin && /^\/api\/oauth\/(github|linuxdo)$/.test(url.pathname)
        && url.searchParams.has('code')) {
      if (url.pathname !== '/api/oauth/' + provider || url.searchParams.get('mode') !== 'login'
          || request.method() !== 'GET' || submitted) return route.abort();
      submitted = true;
      onCallback();
    }
    return route.fallback();
  });
  for (const page of context.pages()) await protectPage(page);
  return protectPage;
}

async function providerBlocker(page, origin) {
  if (page.isClosed()) return false;
  let url;
  try { url = new URL(page.url()); } catch { return false; }
  if (url.origin === origin || url.protocol === 'about:') return false;
  if (await page.locator('input[type="password"]').filter({ visible: true }).count().catch(() => 0)) return 'SESSION_EXPIRED';
  const consent = { name: /authorize|授权|^允许(?:访问)?$|^同意$|^allow(?: access)?$/i };
  return await page.getByRole('button', consent).or(page.getByRole('link', consent))
    .filter({ visible: true }).count().catch(() => 0) ? 'PROVIDER_AUTHORIZATION_REQUIRED' : null;
}

async function verifyAccount(context, page, input, origin, account, unit, attempted, outcome) {
  const id = userId(account?.id);
  if (!id || (input.expected_user_id && id !== input.expected_user_id)) {
    return outcome('unverified', 'ACCOUNT_IDENTITY_MISMATCH', attempted);
  }
  const profileResponse = await siteJson(page, '/api/user/self', origin, id);
  const profile = profileResponse?.value;
  if (profileResponse?.status !== 200 || profile?.success !== true || !profile.data) {
    return outcome('unverified', 'PROFILE_UNAVAILABLE', attempted);
  }
  if (userId(profile.data.id) !== id) return outcome('unverified', 'ACCOUNT_IDENTITY_MISMATCH', attempted);
  const { quota, used_quota: used, username } = profile.data;
  if (typeof quota !== 'number' || typeof used !== 'number' || !Number.isSafeInteger(quota)
      || !Number.isSafeInteger(used) || used < 0 || typeof username !== 'string' || !username) {
    return outcome('unverified', 'PROFILE_UNAVAILABLE', attempted);
  }
  const password = input.mode === 'password';
  if (password) {
    const email = profile.data.email || account.email;
    const sameEmail = input.username.includes('@') && typeof email === 'string'
      && email.toLowerCase() === input.username.toLowerCase();
    if ((account.username && account.username !== username) || (input.username !== username && !sameEmail)) {
      return outcome('unverified', 'ACCOUNT_IDENTITY_MISMATCH', attempted);
    }
  }
  // Only retain first-party session cookies for read-only balance queries.
  const state = password ? { cookies: await context.cookies(origin + '/api/user/self'), origins: [] }
    : sanitizeState(await context.storageState(), input.provider, origin);
  if (!state?.cookies.some(cookie => cookie.name === 'session'
      && cookie.domain.replace(/^\./, '').toLowerCase() === new URL(origin).hostname)) {
    return outcome('unverified', 'SESSION_UNAVAILABLE', attempted);
  }
  return outcome('observed', 'ACCOUNT_OBSERVED', attempted, { user_id: id, username,
    claim: account.checked_in === true || profile.data.checked_in === true ? 'accepted' : 'unknown',
    balance: quota / unit, historicUsage: used / unit, storage_state: state });
}

async function passwordLogin(browser, input, origin) {
  const context = await browser.newContext({ locale: 'zh-CN', serviceWorkers: 'block' });
  let attempted = false;
  try {
    const page = await context.newPage();
    await page.goto(origin + '/login', { waitUntil: 'domcontentloaded', timeout: 35000 });
    if (new URL(page.url()).origin !== origin) return result('error', 'UNEXPECTED_ORIGIN');
    if (await needsHuman(page)) return result('manual_required', 'HUMAN_VERIFICATION_REQUIRED');
    const status = await siteJson(page, '/api/status', origin);
    const config = status?.value?.data;
    const unit = config?.quota_per_unit;
    if (status?.status !== 200 || status.value?.success !== true || !Number.isFinite(unit) || unit <= 0) {
      return result('error', 'SITE_CONFIGURATION_UNAVAILABLE');
    }
    if (config.password_login === false) return result('error', 'PASSWORD_UNAVAILABLE');
    if (config.turnstile_check === true) return result('manual_required', 'HUMAN_VERIFICATION_REQUIRED');

    // A single login can issue the daily credit. Never retry or POST a separate claim.
    attempted = true;
    const response = await siteJson(page, '/api/user/login', origin, undefined,
      { username: input.username, password: input.password });
    const login = response?.value;
    if (response?.status === 403 || HUMAN_TEXT.test(String(login?.message || ''))
        || login?.data?.require_2fa === true || login?.data?.requires_2fa === true) {
      return result('manual_required', 'HUMAN_VERIFICATION_REQUIRED');
    }
    if (response?.status === 401 || (response?.status === 200 && login?.success === false)) {
      return result('manual_required', 'PASSWORD_REJECTED');
    }
    if (response?.status !== 200 || login?.success !== true) {
      return result('unverified', 'LOGIN_RESULT_UNKNOWN', true);
    }
    return await verifyAccount(context, page, input, origin, login.data, unit, true, result);
  } catch {
    return result(attempted ? 'unverified' : 'error', attempted ? 'LOGIN_RESULT_UNKNOWN' : 'LOGIN_PAGE_UNAVAILABLE', attempted);
  } finally { await context.close().catch(() => {}); }
}

async function observeAccount(context, input, origin = ORIGIN, timeout = loginTimeout(input.mode)) {
  const interactive = input.mode !== 'checkin';
  const deadline = Date.now() + timeout;
  const remaining = (maximum = timeout) => Math.max(1, Math.min(maximum, deadline - Date.now()));
  let attempted = false;
  let firstBlock;
  let callback;
  let closed = false;
  let failureCode = 'LOGIN_SETUP_FAILED';
  function outcome(status, code, submitted = false, extra = {}) {
    if (firstBlock) return result(attempted ? 'unverified' : 'error', 'UNEXPECTED_ORIGIN', attempted, { diagnostic: firstBlock });
    return result(status, code, submitted, extra);
  }
  context.on('close', () => { closed = true; });
  context.on('response', async response => {
    let url;
    try { url = new URL(response.url()); } catch { return; }
    if (url.origin !== origin || url.pathname !== '/api/oauth/' + input.provider
        || url.searchParams.get('mode') !== 'login' || !url.searchParams.has('code')
        || response.request().method() !== 'GET' || callback !== undefined) return;
    callback = { value: await readJson(response), status: response.status() };
  });

  try {
    const protectPage = await restrictOAuthNetwork(context, origin, input.provider,
      () => { attempted = true; }, diagnostic => { firstBlock ??= diagnostic; });
    // The official buttons ignore window.open's return value. Keep their OAuth navigation
    // in the protected page: a new popup can follow its first redirect before CDP attaches.
    await context.addInitScript(siteOrigin => {
      if (location.origin === siteOrigin) window.open = url => {
        if (url) location.assign(String(url));
        return window;
      };
    }, origin);
    const page = await context.newPage();
    await protectPage(page);
    page.setDefaultTimeout(12000);
    failureCode = 'LOGIN_PAGE_UNAVAILABLE';
    await page.goto(origin + '/login', { waitUntil: 'domcontentloaded', timeout: remaining(25000) });
    const loginPage = new URL(page.url());
    if (loginPage.origin !== origin) {
      firstBlock ??= blockedRequest('external_navigation', loginPage, 'GET', 'document', true);
      return outcome('error', 'UNEXPECTED_ORIGIN');
    }
    const label = input.provider === 'github' ? /使用\s*GitHub\s*继续|Continue with GitHub/i
      : /使用\s*Linux\s*DO\s*继续|Continue with Linux\s*DO/i;
    const button = page.getByRole('button', { name: label });
    if (await needsHuman(page)) {
      if (!interactive) return outcome('manual_required', 'HUMAN_VERIFICATION_REQUIRED');
      // A visible login window gives the user time to complete the site's check.
      await button.waitFor({ state: 'visible', timeout: remaining() });
    }
    failureCode = 'SITE_CONFIGURATION_UNAVAILABLE';
    const statusResponse = await siteJson(page, '/api/status', origin);
    const status = statusResponse?.value;
    const unit = status?.data?.quota_per_unit;
    if (statusResponse?.status !== 200 || status?.success !== true || typeof unit !== 'number'
        || !Number.isFinite(unit) || unit <= 0) return outcome('error', 'SITE_CONFIGURATION_UNAVAILABLE');
    if (status.data[input.provider + '_oauth'] !== true) return outcome('error', 'OAUTH_UNAVAILABLE');

    failureCode = 'LOGIN_BUTTON_UNAVAILABLE';
    await button.waitFor({ state: 'visible', timeout: remaining(15000) });
    failureCode = 'OAUTH_START_FAILED';
    if (firstBlock) return outcome('error', 'UNEXPECTED_ORIGIN');
    await button.click({ timeout: remaining(12000) });
    failureCode = 'OAUTH_CALLBACK_UNAVAILABLE';

    while (callback === undefined && !closed && Date.now() < deadline) {
      if (firstBlock) return outcome('error', 'UNEXPECTED_ORIGIN');
      const pages = context.pages().filter(candidate => !candidate.isClosed());
      if (!pages.length) return outcome(attempted ? 'unverified' : 'error', 'LOGIN_WINDOW_CLOSED', attempted);
      if (!interactive) {
        for (const candidate of pages) {
          if (await needsHuman(candidate).catch(() => false)) {
            return outcome('manual_required', 'HUMAN_VERIFICATION_REQUIRED', attempted);
          }
          const blocker = await providerBlocker(candidate, origin);
          if (blocker) return outcome('manual_required', blocker, attempted);
        }
      }
      await new Promise(resolve => setTimeout(resolve, 250));
    }
    if (firstBlock) return outcome('error', 'UNEXPECTED_ORIGIN');
    if (!callback?.value) {
      if (!attempted) {
        if (closed || !context.pages().length) return outcome('error', 'LOGIN_WINDOW_CLOSED');
        for (const candidate of context.pages()) {
          const blocker = await providerBlocker(candidate, origin);
          if (blocker) return outcome('manual_required', blocker);
          if (await needsHuman(candidate).catch(() => false)) return outcome('manual_required', 'HUMAN_VERIFICATION_REQUIRED');
        }
      }
      return outcome(attempted ? 'unverified' : 'error', 'OAUTH_CALLBACK_UNAVAILABLE', attempted);
    }
    const login = callback.value;
    if (callback.status === 401 || callback.status === 403 || HUMAN_TEXT.test(String(login.message || ''))) {
      return outcome('manual_required', 'HUMAN_VERIFICATION_REQUIRED', attempted);
    }
    if (login.success !== true || login.message === 'bind') return outcome('error', 'LOGIN_FAILED', attempted);
    failureCode = 'PROFILE_UNAVAILABLE';
    return await verifyAccount(context, page, input, origin, login.data, unit, attempted, outcome);
  } catch {
    if (!closed) {
      for (const page of context.pages()) {
        if (await needsHuman(page).catch(() => false)) return outcome('manual_required', 'HUMAN_VERIFICATION_REQUIRED', attempted);
      }
    }
    return outcome(attempted ? 'unverified' : 'error', failureCode, attempted);
  }
}

async function runLogin(browser, input, original, origin = ORIGIN, timeout = loginTimeout(input.mode)) {
  if (input.mode === 'password') return passwordLogin(browser, input, origin);
  const deadline = Date.now() + timeout;
  let state = original ? sanitizeState(original, input.provider, origin, true) : undefined;
  if (original?.cookies.some(cookie => cookie.name === 'session'
      && cookie.domain.replace(/^\./, '').toLowerCase() === new URL(origin).hostname)) {
    const previous = await browser.newContext({ locale: 'zh-CN', serviceWorkers: 'block', storageState: original });
    try {
      if (!await logoutSite(previous, origin, input.expected_user_id, input.provider)) return result('error', 'LOGOUT_FAILED');
      state = sanitizeState(await previous.storageState(), input.provider, origin, true);
    } finally { await previous.close().catch(() => {}); }
  }
  const context = await browser.newContext({ locale: 'zh-CN', serviceWorkers: 'block', storageState: state });
  try { return await observeAccount(context, input, origin, Math.max(1, deadline - Date.now())); }
  finally { await context.close().catch(() => {}); }
}

async function main() {
  let text = '';
  process.stdin.setEncoding('utf8');
  for await (const chunk of process.stdin) {
    text += chunk;
    if (Buffer.byteLength(text) > MAX_STATE_BYTES + 4096) return result('error', 'INVALID_INPUT');
  }
  let input;
  try { input = JSON.parse(text); } catch { return result('error', 'INVALID_INPUT'); }
  const password = input?.mode === 'password';
  const valid = password
    ? !input.provider && !input.storage_state && typeof input.username === 'string' && input.username.trim()
      && typeof input.password === 'string' && input.password
    : ['login', 'checkin', 'interactive_checkin', 'connect'].includes(input?.mode) && PROVIDERS.has(input.provider);
  if (!valid
      || (input.expected_user_id !== undefined && userId(input.expected_user_id) !== input.expected_user_id)) {
    return result('error', 'INVALID_INPUT');
  }
  if (['checkin', 'interactive_checkin'].includes(input.mode) && (!input.expected_user_id || !input.storage_state)) {
    return result('manual_required', 'SESSION_EXPIRED');
  }
  if (input.mode === 'connect' && !input.storage_state) return result('error', 'INVALID_INPUT');
  const original = input.storage_state ? sanitizeState(input.storage_state, input.provider, ORIGIN) : undefined;
  if (input.storage_state && !original) return result('error', 'INVALID_INPUT');
  delete process.env.DEBUG;
  delete process.env.PWDEBUG;
  const chromium = loadChromium();
  if (!chromium) return result('error', 'PLAYWRIGHT_UNAVAILABLE');
  const executablePath = chromeExecutable();
  if (!executablePath) return result('error', 'CHROME_UNAVAILABLE');
  const browser = await chromium.launch({ executablePath, headless: password || input.mode === 'checkin' }).catch(() => null);
  if (!browser) return result('error', 'CHROME_UNAVAILABLE');
  const terminate = () => browser.close().catch(() => {}).finally(() => process.exit(0));
  process.once('SIGTERM', terminate);
  process.once('SIGINT', terminate);
  try {
    return await runLogin(browser, input, original);
  } finally {
    await browser.close().catch(() => {});
    process.removeListener('SIGTERM', terminate);
    process.removeListener('SIGINT', terminate);
  }
}

if (require.main === module) {
  main().catch(() => result('error', 'LOGIN_RESULT_UNKNOWN')).then(value => process.stdout.write(JSON.stringify(value)));
}

module.exports = { observeAccount, logoutSite, restrictOAuthNetwork, runLogin, sanitizeState, siteJson, userId };
