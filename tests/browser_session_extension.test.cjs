'use strict';

const assert = require('node:assert/strict');
const crypto = require('node:crypto');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');
const protocol = require('../browser-extension/agentrouter/protocol.js');
const { matchingMessage, currentStore, createMessageHandler } = require('../browser-extension/agentrouter/background.js');
const { createContentRunner, clearPairToken } = require('../browser-extension/agentrouter/content.js');

const ID = 'a'.repeat(32);
const TOKEN = 'b'.repeat(43);
const NOW = 1800000000;
const VERIFY_PATH = '/api/sites/browser-verify';
const IMPORT_PATH = '/api/sites/browser-import';
const url = (provider = 'github', port = 19876, token = TOKEN) =>
  'http://127.0.0.1:' + port + '/browser-connect?id=' + ID + '&provider=' + provider + '#' + token;
const message = (provider = 'github', token = TOKEN) => ({ type: protocol.MESSAGE_TYPE, id: ID, provider, token });
const sender = (provider = 'github', port = 19876, token = TOKEN) => ({
  id: protocol.EXTENSION_ID, frameId: 0, origin: 'http://127.0.0.1:' + port,
  url: url(provider, port, token), tab: { id: 42, url: url(provider, port, token), incognito: false },
});
const cookie = (domain = '.github.com', name = 'user_session', extra = {}) => ({
  domain, name, value: 'virtual-cookie', path: '/', session: true,
  httpOnly: true, secure: true, sameSite: 'lax', hostOnly: false, storeId: 'current', ...extra,
});
const response = (value = { success: true }, ok = true) => ({ ok, text: async () => JSON.stringify(value) });

function pairingDigest({ provider, state, nonce }, direction, token = TOKEN) {
  return crypto.createHmac('sha256', token).update(`browser-verify:${direction}:${provider}:${state}:${nonce}`).digest('hex');
}

function verificationReply(options) {
  const data = JSON.parse(options.body);
  return response({ proof: pairingDigest(data, 'server') });
}

function fixture({ provider = 'github', port = 19876, values, fetchImpl, verifyImpl = verificationReply } = {}) {
  const reads = [], requests = [], phases = [];
  const selected = values ?? [cookie(provider === 'github' ? '.github.com' : '.linux.do')];
  const browser = {
    runtime: { id: protocol.EXTENSION_ID },
    storage: { local: { get: async () => ({ servicePort: port }) } },
    cookies: {
      getAllCookieStores: async () => {
        phases.push('store');
        return [{ id: 'other-profile', tabIds: [7] }, { id: 'current', tabIds: [42] }];
      },
      getAll: async options => {
        phases.push('cookies');
        reads.push(options);
        return selected.filter(value => {
          const host = value.domain.replace(/^\./, '').toLowerCase();
          return host === options.domain || host.endsWith('.' + options.domain);
        });
      },
    },
  };
  const fetch = async (destination, options) => {
    requests.push({ destination, options });
    if (destination.endsWith(VERIFY_PATH)) {
      phases.push('verify');
      return verifyImpl(options);
    }
    phases.push('import');
    return fetchImpl ? fetchImpl(destination, options) : response();
  };
  return { browser, reads, requests, phases, fetch, handle: createMessageHandler(browser, fetch, { now: () => NOW }) };
}

function contentFixture({ href = url(), port = 19876, reply = protocol.safeResponse('accepted'), present = true } = {}) {
  const messages = [], replacements = [];
  const element = { textContent: '', attrs: {}, setAttribute(name, value) { this.attrs[name] = value; } };
  const window = { location: { href }, history: { state: { retained: true },
    replaceState(state, title, destination) {
      replacements.push({ state, title, destination });
      window.location.href = new URL(destination, window.location.href).href;
    } } };
  const document = { getElementById: id => present && id === 'bridge-status' ? element : null };
  const browser = { storage: { local: { get: async () => ({ servicePort: port }) } },
    runtime: { sendMessage: async value => { messages.push(value); return reply; } } };
  return { window, document, browser, messages, replacements, element,
    run: createContentRunner(window, document, browser) };
}

function bridgeError(code) {
  return error => error instanceof protocol.BridgeError && error.code === code;
}

function assertSafe(value) {
  assert.deepEqual(Object.keys(value).sort(), ['message', 'success']);
  assert.equal(typeof value.success, 'boolean');
  assert.equal(typeof value.message, 'string');
  assert.equal(value.message.includes(TOKEN), false);
  assert.equal(value.message.includes('virtual-cookie'), false);
}

test('manifest keeps the stable extension identity and narrow permissions', () => {
  const manifest = JSON.parse(fs.readFileSync(path.join(__dirname, '../browser-extension/agentrouter/manifest.json'), 'utf8'));
  const digest = crypto.createHash('sha256').update(Buffer.from(manifest.key, 'base64')).digest().subarray(0, 16);
  const actualId = [...digest.toString('hex')].map(value => String.fromCharCode(97 + parseInt(value, 16))).join('');
  assert.equal(actualId, protocol.EXTENSION_ID);
  assert.equal(manifest.manifest_version, 3);
  assert.deepEqual(manifest.permissions.sort(), ['cookies', 'storage']);
  assert.deepEqual(manifest.host_permissions.sort(), ['https://github.com/*', 'https://*.github.com/*',
    'https://linux.do/*', 'https://*.linux.do/*', 'https://agentrouter.org/*', 'http://127.0.0.1/*'].sort());
  assert.deepEqual(manifest.content_scripts[0].matches, ['http://127.0.0.1/*']);
  assert.equal(manifest.content_scripts[0].all_frames, false);
  assert.equal(manifest.incognito, 'not_allowed');
  assert.match(manifest.content_security_policy.extension_pages, /connect-src http:\/\/127\.0\.0\.1:\*/);
  assert.equal(manifest.externally_connectable, undefined);
  assert.equal(manifest.web_accessible_resources, undefined);
  for (const script of [...manifest.content_scripts[0].js, manifest.background.service_worker,
    manifest.options_ui.page, 'options.js', 'extension.css']) {
    assert.equal(fs.existsSync(path.join(__dirname, '../browser-extension/agentrouter', script)), true);
  }
});

test('pairing URL uses an exact loopback path, configured numeric port, provider, id and token', () => {
  assert.deepEqual(protocol.parseConnectUrl(url()), { origin: 'http://127.0.0.1:19876', id: ID, provider: 'github', token: TOKEN });
  assert.equal(protocol.parseConnectUrl(url('linuxdo', 21345), 21345).provider, 'linuxdo');
  assert.equal(protocol.parseConnectUrl(url('github', 21345)), null);
  const invalid = [url().replace('127.0.0.1', 'localhost'), url().replace('http:', 'https:'),
    url().replace('127.0.0.1', '127.0.0.1.evil.invalid'), url().replace('127.0.0.1', 'user@127.0.0.1'),
    url().replace('/browser-connect', '/browser-connect/'), url().replace('/browser-connect', '/'),
    url().replace(':19876', ''), url().replace(':19876', ':0'), url().replace(':19876', ':65536'),
    url('unknown'), url('constructor'), url().replace(ID, 'a'.repeat(31)),
    url().replace(TOKEN, 'b'.repeat(42)), url().replace(TOKEN, 'b'.repeat(44)),
    url().replace(TOKEN, 'b'.repeat(42) + '!'), url().replace('#', '&provider=linuxdo#'),
    url().replace('#', '&destination=https%3A%2F%2Fevil.invalid#'), url().replace('#', '&id=' + ID + '#'),
    url().replace('#', '#token=')];
  for (const value of invalid) assert.equal(protocol.parseConnectUrl(value), null, value.replace(TOKEN, '<token>'));
  for (const port of [null, true, -1, 0, 65536, 19876.5, '', '0019876', '19876x', 80]) assert.equal(protocol.servicePort(port), null);
});

test('background validates both current tab and document and ignores no forged destination', () => {
  assert.ok(matchingMessage(message(), sender(), 19876, protocol.EXTENSION_ID));
  const invalid = [
    [message(), { ...sender(), id: 'another-extension' }],
    [message(), { ...sender(), frameId: 1 }],
    [message(), { ...sender(), tab: { ...sender().tab, incognito: true } }],
    [message(), { ...sender(), tab: { ...sender().tab, id: -1 } }],
    [message(), { ...sender(), tab: { ...sender().tab, url: 'https://evil.invalid/' } }],
    [message(), { ...sender(), url: url('linuxdo') }],
    [message(), { ...sender(), url: url('github', 19876, 'c'.repeat(43)) }],
    [message(), { ...sender(), origin: 'https://evil.invalid' }],
    [message('linuxdo'), sender()],
    [{ ...message(), id: 'c'.repeat(32) }, sender()],
    [message('github', 'c'.repeat(43)), sender()],
    [{ ...message(), destination: 'https://evil.invalid/' }, sender()],
  ];
  for (const [msg, from] of invalid) assert.equal(matchingMessage(msg, from, 19876, protocol.EXTENSION_ID), null);
  assert.equal(currentStore([{ id: 'current', tabIds: [42] }], 42), 'current');
  assert.equal(currentStore([{ id: 'current', tabIds: [7] }], 42), null);
  assert.equal(currentStore([{ id: 'a', tabIds: [42] }, { id: 'b', tabIds: [42] }], 42), null);
});

test('cookie conversion preserves HttpOnly and exact expiration while dropping Chrome metadata', () => {
  const value = protocol.playwrightCookie(cookie('.GitHub.com', 'user_session'), 'github', NOW);
  assert.deepEqual(value, { name: 'user_session', value: 'virtual-cookie', domain: '.github.com',
    path: '/', expires: -1, httpOnly: true, secure: true, sameSite: 'Lax' });
  assert.equal(value.storeId, undefined);
  assert.equal(value.hostOnly, undefined);
  assert.equal(protocol.playwrightCookie(cookie('github.com', 'host_session', { hostOnly: true,
    sameSite: 'strict', session: false, expirationDate: NOW + 123.125 }), 'github', NOW).expires, NOW + 123.125);
  assert.equal(protocol.playwrightCookie(cookie('github.com', 'session', { sameSite: 'no_restriction' }), 'github', NOW).sameSite, 'None');
  assert.equal(protocol.playwrightCookie(cookie('github.com', 'session', { sameSite: 'unspecified' }), 'github', NOW).sameSite, 'Lax');
  assert.equal(protocol.playwrightCookie(cookie('.github.com', 'session', { hostOnly: true }), 'github', NOW).domain, 'github.com');
  for (const source of [cookie('.github.com', 'session', { sameSite: 'constructor' }),
    cookie('.github.com', 'session', { httpOnly: 'true' }), cookie('.github.com', 'session', { secure: 1 }),
    cookie('.github.com', 'session', { path: 'invalid' }), cookie('.github.com', 'session', { value: 'bad\rvalue' })]) {
    assert.equal(protocol.playwrightCookie(source, 'github', NOW), null);
  }
});

test('selected provider and root-site WAF cookies are isolated from other accounts and hosts', () => {
  const values = [cookie('.github.com', 'github'), cookie('api.github.com', 'github-subdomain'),
    cookie('.linux.do', 'linuxdo'), cookie('connect.linux.do', 'linuxdo-subdomain'),
    cookie('agentrouter.org', 'acw_tc'), cookie('.agentrouter.org', 'cf_clearance'), cookie('agentrouter.org', '__cf_bm'),
    cookie('agentrouter.org', 'session'), cookie('agentrouter.org', 'user'),
    cookie('sub.agentrouter.org', 'cf_clearance'), cookie('github.com.evil.invalid', 'evil'),
    cookie('evilgithub.com', 'evil2'), cookie('github.com:443', 'evil3'), cookie('..github.com', 'evil4')];
  assert.deepEqual(protocol.storageState(values, 'github', NOW).cookies.map(value => value.name),
    ['github', 'github-subdomain', 'acw_tc', 'cf_clearance', '__cf_bm']);
  assert.deepEqual(protocol.storageState(values, 'linuxdo', NOW).cookies.map(value => value.name),
    ['linuxdo', 'linuxdo-subdomain', 'acw_tc', 'cf_clearance', '__cf_bm']);
  assert.deepEqual(protocol.storageState(values, 'github', NOW).origins, []);
  assert.equal(protocol.providerDomain('evilgithub.com', 'github'), false);
  assert.equal(protocol.providerDomain('github.com', 'constructor'), false);
});

test('expired, partitioned and missing provider sessions are excluded before sending', () => {
  const values = [cookie('.github.com', 'valid'), cookie('.github.com', 'expired', { session: false, expirationDate: NOW }),
    cookie('.github.com', 'past', { session: false, expirationDate: NOW - 1 }),
    cookie('.github.com', 'not-finite', { session: false, expirationDate: Infinity }),
    cookie('.github.com', 'partitioned', { partitionKey: { topLevelSite: 'https://agentrouter.org' } }),
    cookie('.github.com', 'partitioned-flag', { partitioned: true })];
  assert.deepEqual(protocol.storageState(values, 'github', NOW).cookies.map(value => value.name), ['valid']);
  assert.throws(() => protocol.storageState([cookie('agentrouter.org', 'cf_clearance')], 'github', NOW), bridgeError('empty_github'));
  assert.throws(() => protocol.storageState([cookie('.linux.do', 'empty', { value: '' })], 'linuxdo', NOW), bridgeError('empty_linuxdo'));
});

test('cookie count and UTF-8 size limits cover the complete local import body', () => {
  assert.equal(protocol.storageState(Array.from({ length: 1024 }, (_, i) => cookie('.github.com', 'cookie' + i)), 'github', NOW).cookies.length, 1024);
  assert.throws(() => protocol.storageState(Array.from({ length: 1025 }, (_, i) => cookie('.github.com', 'cookie' + i)), 'github', NOW), bridgeError('too_large'));
  assert.throws(() => protocol.storageState([cookie('.github.com', 'session', { value: '汉'.repeat(180000) })], 'github', NOW), bridgeError('too_large'));
  const info = protocol.parseConnectUrl(url());
  assert.throws(() => protocol.importBody(info, { cookies: [{ value: 'x'.repeat(protocol.MAX_BYTES) }], origins: [] }), bridgeError('too_large'));
  assert.equal(protocol.byteLength('汉'), 3);
});

test('import verifies the configured port before reading the sending tab cookie store', async () => {
  const state = fixture({ port: 21345 });
  const result = await state.handle(message(), sender('github', 21345));
  assert.deepEqual(result, protocol.safeResponse('accepted'));
  assert.deepEqual(state.reads, [{ domain: 'github.com', storeId: 'current' }, { domain: 'agentrouter.org', storeId: 'current' }]);
  assert.deepEqual(state.phases, ['verify', 'store', 'cookies', 'cookies', 'import']);
  assert.deepEqual(state.requests.map(request => request.destination), [VERIFY_PATH, IMPORT_PATH]
    .map(pathname => 'http://127.0.0.1:21345' + pathname));
  for (const { options } of state.requests) {
    assert.equal(options.method, 'POST');
    assert.equal(options.mode, 'cors');
    assert.equal(options.credentials, 'omit');
    assert.equal(options.redirect, 'error');
    assert.equal(options.cache, 'no-store');
    assert.equal(options.referrerPolicy, 'no-referrer');
    assert.deepEqual(options.headers, { 'Content-Type': 'application/json' });
  }
  const request = state.requests[0].options.body;
  const challenge = JSON.parse(request);
  assert.deepEqual(Object.keys(challenge).sort(), ['code', 'nonce', 'provider', 'state']);
  assert.equal(challenge.provider, 'github');
  assert.equal(challenge.state, ID);
  assert.match(challenge.nonce, /^[a-f0-9]{64}$/);
  assert.equal(challenge.code, pairingDigest(challenge, 'client'));
  assert.equal(request.includes(TOKEN), false);
  assert.equal(request.includes('virtual-cookie'), false);
  const { options } = state.requests[1];
  assert.deepEqual(Object.keys(JSON.parse(options.body)).sort(), ['id', 'storage_state', 'token']);
  assert.equal(JSON.parse(options.body).id, ID);
  assert.equal(JSON.parse(options.body).token, TOKEN);
  assert.equal(JSON.parse(options.body).storage_state.cookies.length, 1);
  const second = await state.handle(message(), sender('github', 21345));
  assert.deepEqual(second, protocol.safeResponse('repeated'));
  assert.equal(state.requests.length, 2);
  assert.equal(state.reads.length, 2);
  assertSafe(result);
});

test('missing, forged, reflected, replayed and refused proofs prevent all cookie access', async () => {
  const genuine = fixture();
  assert.deepEqual(await genuine.handle(message(), sender()), protocol.safeResponse('accepted'));
  const previous = JSON.parse(genuine.requests[0].options.body);
  const forgeries = [
    () => response({ success: true }),
    () => response({ proof: '0'.repeat(64), error: TOKEN }),
    request => response({ proof: JSON.parse(request.body).code }),
    request => response({ proof: pairingDigest(JSON.parse(request.body), 'server', 'c'.repeat(43)) }),
    request => response({ proof: pairingDigest({ ...JSON.parse(request.body), provider: 'linuxdo' }, 'server') }),
    request => response({ proof: pairingDigest({ ...JSON.parse(request.body), state: 'c'.repeat(32) }, 'server') }),
    () => response({ proof: pairingDigest(previous, 'server') }),
    request => ({ ...verificationReply(request), ok: false }),
    () => ({ ok: true, text: async () => TOKEN }),
    () => { throw new Error(TOKEN + ' virtual-cookie'); },
  ];
  for (const verifyImpl of forgeries) {
    const state = fixture({ verifyImpl });
    const result = await state.handle(message(), sender());
    assert.deepEqual(result, protocol.safeResponse('pair_verify'));
    assertSafe(result);
    assert.deepEqual(state.phases, ['verify']);
    assert.equal(state.reads.length, 0);
    assert.notEqual(JSON.parse(state.requests[0].options.body).nonce, previous.nonce);
    assert.deepEqual(await state.handle(message(), sender()), protocol.safeResponse('repeated'));
    assert.equal(state.requests.length, 1);
  }
});

test('background rejects wrong sender, wrong port and forged message before any cookie read', async () => {
  for (const [msg, from] of [[message(), sender('github', 21345)], [message('linuxdo'), sender()],
    [{ ...message(), destination: 'https://evil.invalid/' }, sender()],
    [message(), { ...sender(), id: 'other' }], [message(), { ...sender(), url: 'https://evil.invalid/' }]]) {
    const state = fixture();
    assert.deepEqual(await state.handle(msg, from), protocol.safeResponse('invalid_link'));
    assert.equal(state.reads.length, 0);
    assert.equal(state.requests.length, 0);
  }
});

test('cookie capture failures and empty sessions do not send data or expose diagnostics', async () => {
  const state = fixture();
  state.browser.cookies.getAllCookieStores = async () => { throw new Error(TOKEN + ' virtual-cookie'); };
  const result = await state.handle(message(), sender());
  assert.deepEqual(result, protocol.safeResponse('cookie_read'));
  assert.deepEqual(state.phases, ['verify']);
  assertSafe(result);
  const empty = fixture({ values: [] });
  assert.deepEqual(await empty.handle(message(), sender()), protocol.safeResponse('empty_github'));
  assert.equal(empty.requests.length, 1);
  const missingStore = fixture();
  missingStore.browser.cookies.getAllCookieStores = async () => [{ id: 'other', tabIds: [7] }];
  assert.deepEqual(await missingStore.handle(message(), sender()), protocol.safeResponse('cookie_read'));
  assert.equal(missingStore.requests.length, 1);
});

test('network errors, refused responses and unreadable outcomes never retry or expose server content', async () => {
  for (const fetchImpl of [async () => { throw new Error(TOKEN + ' virtual-cookie'); },
    async () => response({ error: TOKEN }, false), async () => response({ success: false, message: TOKEN }),
    async () => ({ ok: true, text: async () => TOKEN }),
    async () => ({ ok: true, text: async () => 'x'.repeat(16 * 1024 + 1) })]) {
    const state = fixture({ fetchImpl });
    const result = await state.handle(message(), sender());
    assert.deepEqual(result, protocol.safeResponse('unknown'));
    assertSafe(result);
    assert.deepEqual(await state.handle(message(), sender()), protocol.safeResponse('repeated'));
    assert.equal(state.requests.length, 2);
  }
  const state = fixture({ fetchImpl: async () => response({ success: true, message: TOKEN,
    storage_state: { cookies: [cookie()] }, login_id: ID }) });
  const result = await state.handle(message(), sender());
  assert.deepEqual(result, protocol.safeResponse('accepted'));
  assertSafe(result);
});

test('timeout aborts verification or import without resending the same pairing', async () => {
  for (const stalled of [VERIFY_PATH, IMPORT_PATH]) {
    const state = fixture();
    let attempts = 0;
    const handle = createMessageHandler(state.browser, async (destination, options) => {
      attempts++;
      if (!destination.endsWith(stalled)) return verificationReply(options);
      return new Promise((resolve, reject) => options.signal.addEventListener('abort', () => reject(new Error('aborted')), { once: true }));
    }, { now: () => NOW, timeoutMs: 5 });
    const verifying = stalled === VERIFY_PATH;
    assert.deepEqual(await handle(message(), sender()), protocol.safeResponse(verifying ? 'pair_verify' : 'unknown'));
    assert.deepEqual(await handle(message(), sender()), protocol.safeResponse('repeated'));
    assert.equal(attempts, verifying ? 1 : 2);
    assert.equal(state.reads.length, verifying ? 0 : 2);
  }
});

test('content script sends one pairing, reports only safe status, and removes the token from page history', async () => {
  const state = contentFixture();
  assert.equal(await state.run(), true);
  assert.deepEqual(state.messages, [message()]);
  assert.equal(state.element.textContent, protocol.MESSAGES.accepted);
  assert.equal(state.element.attrs['data-state'], 'success');
  assert.equal(state.replacements.length, 1);
  assert.equal(state.replacements[0].destination.includes(TOKEN), false);
  assert.deepEqual(state.replacements[0].state, { retained: true });
  assert.equal(state.window.location.href.includes('#'), false);
  assert.equal(await state.run(), false);
  assert.equal(state.messages.length, 1);
});

test('content script ignores unrelated localhost pages, other origins and missing status elements', async () => {
  for (const [href, present] of [['http://127.0.0.1:19876/', true],
    ['http://127.0.0.1:21345/unrelated?id=' + ID + '#' + TOKEN, true],
    ['https://evil.invalid/browser-connect?id=' + ID + '&provider=github#' + TOKEN, true], [url(), false]]) {
    const state = contentFixture({ href, present });
    assert.equal(await state.run(), false);
    assert.equal(state.messages.length, 0);
    assert.equal(state.replacements.length, 0);
  }
});

test('wrong port, invalid pairing and malformed runtime reply show safe failure without secret text', async () => {
  const wrongPort = contentFixture({ href: url('github', 21345) });
  assert.equal(await wrongPort.run(), true);
  assert.equal(wrongPort.messages.length, 0);
  assert.equal(wrongPort.element.textContent, protocol.MESSAGES.invalid_link);
  const invalid = contentFixture({ href: url().replace(TOKEN, TOKEN.slice(1)) });
  await invalid.run();
  assert.equal(invalid.messages.length, 0);
  for (const reply of [undefined, { success: true, message: TOKEN }, { success: true, message: protocol.MESSAGES.unknown }]) {
    const state = contentFixture({ reply });
    // Explicit undefined otherwise receives contentFixture's safe default argument.
    state.browser.runtime.sendMessage = async value => { state.messages.push(value); return reply; };
    await state.run();
    assert.equal(state.element.textContent, protocol.MESSAGES.unknown);
    assert.equal(state.element.attrs['data-state'], 'error');
    assert.equal(state.element.textContent.includes(TOKEN), false);
  }
});

test('content script does not rewrite a tab that navigated while sending', () => {
  const state = contentFixture();
  const initial = state.window.location.href;
  state.window.location.href = 'https://github.com/';
  clearPairToken(state.window, initial);
  assert.equal(state.replacements.length, 0);
});

test('extension stores only port preferences and has no page message or logging bridge', () => {
  const directory = path.join(__dirname, '../browser-extension/agentrouter');
  const scripts = ['protocol.js', 'background.js', 'content.js', 'options.js'].map(name => fs.readFileSync(path.join(directory, name), 'utf8'));
  const combined = scripts.join('\n');
  assert.doesNotMatch(combined, /console\.|localStorage|sessionStorage|postMessage|onMessageExternal/);
  assert.doesNotMatch(combined, /storage\.\w+\.set\([^\n]*(?:token|cookie|storage_state)/);
  assert.match(scripts[3], /storage\.local\.set\(\{ servicePort: port \}\)/);
});


test('classic MV3 service worker imports the shared protocol and responds through runtime messaging', async () => {
  const directory = path.join(__dirname, '../browser-extension/agentrouter');
  const state = fixture();
  let listener;
  state.browser.runtime.onMessage = { addListener(value) { listener = value; } };
  const context = vm.createContext({ chrome: state.browser, crypto: crypto.webcrypto, URL, TextEncoder, AbortController,
    setTimeout, clearTimeout, fetch: state.fetch });
  context.importScripts = name => vm.runInContext(fs.readFileSync(path.join(directory, name), 'utf8'), context);
  vm.runInContext(fs.readFileSync(path.join(directory, 'background.js'), 'utf8'), context);
  assert.equal(typeof listener, 'function');
  assert.equal(listener({ type: 'unrelated' }, sender(), () => assert.fail('unrelated message response')), false);
  const result = await new Promise(resolve => assert.equal(listener(message(), sender(), resolve), true));
  assert.deepEqual(JSON.parse(JSON.stringify(result)), protocol.safeResponse('accepted'));
  assert.equal(state.requests.length, 2);
  assertSafe(result);
});

function profileFixture() {
  const state = fixture({ provider: 'linuxdo' });
  const entries = new Map(), moves = [], notifications = [], events = {};
  let now = NOW;
  const session = {
    get: async key => ({ [key]: structuredClone(entries.get(key)) }),
    set: async value => Object.entries(value).forEach(([key, item]) => entries.set(key, structuredClone(item))),
    remove: async key => entries.delete(key),
  };
  state.browser.storage.session = session;
  state.browser.tabs = {
    create: async options => { moves.push(options); return { id: 55, windowId: 7 }; },
    update: async (id, options) => { moves.push({ id, ...options }); },
    get: async id => ({ id, url: 'https://agentrouter.org/console/token' }),
    sendMessage: async (...args) => { notifications.push(args); },
    ...Object.fromEntries(['onRemoved', 'onCreated', 'onUpdated'].map(name =>
      [name, { addListener(listener) { events[name] = listener; } }])),
  };
  const from = sender('linuxdo');
  from.documentId = 'pair-document';
  from.url = from.tab.url = from.url.replace('#', '&mode=profile#');
  from.tab.windowId = 7;
  const handle = createMessageHandler(state.browser, async (destination, options) => {
    state.requests.push({ destination, options }); return response();
  }, { now: () => now });
  const start = () => handle({ ...message('linuxdo'), mode: 'profile' }, from);
  const send = (step, route, fields = {}, meta = {}) => handle({ type: protocol.PROFILE_TYPE, step, ...fields }, {
    id: protocol.EXTENSION_ID, frameId: 0, origin: 'https://agentrouter.org', documentId: 'official-document',
    url: 'https://agentrouter.org' + route, tab: { id: 55, windowId: 7 }, ...meta,
  });
  return { ...state, handle, start, send, from, moves, entries, notifications, events, advance: () => { now += 901; } };
}

test('profile pairing explicitly selects the existing Chrome, without falling through to a cookie import', async () => {
  const state = profileFixture();
  assert.equal(protocol.parseConnectUrl(state.from.url).mode, 'profile');
  for (const href of [url().replace('#', '&mode=profile#'), state.from.url.replace('mode=profile', 'mode=other'),
    state.from.url.replace('mode=profile', 'mode=profile&mode=profile')]) assert.equal(protocol.parseConnectUrl(href), null);
  assert.deepEqual(await state.handle(message('linuxdo'), state.from), protocol.safeResponse('invalid_link'));
  assert.deepEqual(await state.start(), protocol.safeResponse('profile_opened'));
  assert.deepEqual(state.moves, [{ windowId: 7, openerTabId: 42, active: true, url: 'about:blank' },
    { id: 55, url: 'https://agentrouter.org/login' }]);
  const identity = { user_id: '67', username: 'fixture' };
  const popup = { tab: { id: 78, windowId: 8, openerTabId: 55 }, documentId: 'official-callback' };
  assert.equal((await state.send('callback', '/oauth/linuxdo', {}, popup)).ok, false);
  assert.equal((await state.send('chosen', '/login')).ok, true);
  assert.equal((await state.send('callback', '/oauth/linuxdo', {}, { tab: { id: 99, windowId: 7 } })).ok, false);
  assert.equal((await state.send('callback', '/oauth/linuxdo', {}, { ...popup, frameId: 1 })).ok, false);
  assert.equal((await state.send('callback', '/oauth/linuxdo', {}, popup)).ok, true);
  assert.equal((await state.send('identity', '/console/personal', { identity }, popup)).ok, false);
  assert.equal((await state.send('identity', '/console/token', { identity }, { ...popup, documentId: 'new-page' })).ok, false);
  assert.equal((await state.send('identity', '/console/token', { identity: { ...identity, user_id: '0' } }, popup)).ok, false);
  const get = state.browser.tabs.get;
  state.browser.tabs.get = async id => ({ id, url: 'https://agentrouter.org/console/personal' });
  assert.equal((await state.send('identity', '/oauth/linuxdo', { identity }, popup)).ok, false);
  state.browser.tabs.get = get;
  assert.equal((await state.send('identity', '/oauth/linuxdo', { identity: { ...identity, ignored: 'discard' } }, popup)).ok, true);
  assert.equal((await state.send('identity', '/console/token', { identity }, popup)).ok, false);
  assert.equal(state.reads.length, 0);
  assert.equal(state.entries.size, 0);
  assert.equal(state.requests.length, 1);
  const { destination, options } = state.requests[0];
  assert.equal(destination, 'http://127.0.0.1:19876/api/sites/browser-import');
  assert.equal(options.redirect, 'error');
  assert.equal(options.credentials, 'omit');
  assert.deepEqual(JSON.parse(options.body), { id: ID, token: TOKEN, browser_identity: identity });
  assert.deepEqual(state.notifications, [[42, { type: protocol.PROFILE_STATUS, id: ID, outcome: 'saved' },
    { documentId: 'pair-document' }]]);
});

test('expired profile pairs and official failed callbacks cannot submit an identity', async () => {
  for (const expired of [true, false]) {
    const state = profileFixture();
    await state.start();
    await state.send('chosen', '/login');
    await state.send('callback', '/oauth/linuxdo');
    if (expired) state.advance();
    else await state.send('failed', '/console/personal', { reason: 'login_failed' });
    assert.equal((await state.send('identity', '/console/token', { identity: { user_id: '1', username: 'x' } })).ok, false);
    assert.equal(state.entries.size, 0);
    assert.equal(state.requests.length, expired ? 0 : 1);
    if (!expired) assert.deepEqual(JSON.parse(state.requests[0].options.body),
      { id: ID, token: TOKEN, browser_error: 'login_failed' });
    assert.equal(state.reads.length, 0);
  }
});

test('a fresh local link supersedes its predecessor, and authenticated redirects or closed tabs finish safely', async () => {
  for (const outcome of ['already_signed_in', 'window_closed']) {
    const state = profileFixture();
    await state.start();
    const id = 'e'.repeat(32), token = 'Z'.repeat(43);
    const newer = { ...state.from, tab: { ...state.from.tab }, documentId: 'new-local' };
    newer.url = newer.tab.url = newer.url.replace(ID, id).replace(TOKEN, token);
    await state.handle({ type: protocol.MESSAGE_TYPE, provider: 'linuxdo', mode: 'profile', id, token }, newer);
    assert.equal(state.notifications[0][1].outcome, 'superseded');
    if (outcome === 'window_closed') state.events.onRemoved(55);
    else state.events.onUpdated(55, { url: 'https://agentrouter.org/console/personal' }, { id: 55, windowId: 7 });
    await state.send('watch', '/login'); // waits for queued tab events
    assert.deepEqual(JSON.parse(state.requests[0].options.body), { id, token, browser_error: outcome });
    assert.equal(state.notifications[1][1].outcome, outcome);
    assert.equal(state.entries.size, 0);
    assert.equal(state.reads.length, 0);
  }
});

test('local pairing tab shows only trusted terminal feedback for the matching profile request', async () => {
  const state = contentFixture({ href: url('linuxdo').replace('#', '&mode=profile#'),
    reply: protocol.safeResponse('profile_opened') });
  let listener;
  state.browser.runtime.onMessage = { addListener(fn) { listener = fn; }, removeListener() {} };
  state.window.setTimeout = () => {};
  await state.run();
  assert.equal(state.element.textContent, protocol.MESSAGES.profile_opened);
  const notice = { type: protocol.PROFILE_STATUS, id: ID, outcome: 'saved' };
  listener(notice, { id: protocol.EXTENSION_ID, tab: { id: 3 } });
  listener({ ...notice, id: 'different' }, { id: protocol.EXTENSION_ID });
  listener({ ...notice, outcome: 'unexpected' }, { id: protocol.EXTENSION_ID });
  assert.equal(state.element.textContent, protocol.MESSAGES.profile_opened);
  listener(notice, { id: protocol.EXTENSION_ID });
  assert.equal(state.element.textContent, protocol.PROFILE_MESSAGES.saved);
  assert.equal(state.element.attrs['data-state'], 'success');
  listener({ ...notice, outcome: 'unknown' }, { id: protocol.EXTENSION_ID });
  assert.equal(state.element.textContent, protocol.PROFILE_MESSAGES.saved);
});

test('successful callback verifies the official profile and sends only the two display fields', async () => {
  const { observe, readIdentity } = require('../browser-extension/agentrouter/profile-page.js');
  const endpoint = 'https://agentrouter.org/api/user/self';
  let id = 7, linked = '45', redirects = false;
  const location = { origin: 'https://agentrouter.org', pathname: '/oauth/linuxdo' };
  Object.defineProperties(location, { href: { get() { assert.fail('full OAuth URL read'); } },
    search: { get() { assert.fail('OAuth query read'); } } });
  const window = { location, localStorage: { getItem(key) { assert.equal(key, 'user'); return '{"id":7}'; } },
    fetch: async (url, options) => {
      assert.equal(url, endpoint); assert.equal(options.credentials, 'same-origin');
      assert.equal(options.redirect, 'error'); assert.deepEqual(options.headers, { 'New-API-User': '7' });
      return { status: 200, redirected: redirects, url: endpoint, json: async () => ({ success: true,
        data: { id, username: 'fixture', linux_do_id: linked, unrelated: 'unexported' } }) };
    },
    setTimeout(fn) { location.pathname = '/console/token'; fn(); } };
  const sent = [];
  await observe(window, { sendMessage: async data => { sent.push(data); return { ok: true, seconds: 30 }; } });
  assert.deepEqual(sent.map(item => item.step), ['callback', 'identity']);
  assert.deepEqual(sent[1].identity, { user_id: '7', username: 'fixture' });
  id = 8; assert.equal(await readIdentity(window), null);
  id = 7; linked = ''; assert.equal(await readIdentity(window), null);
  linked = '45'; redirects = true; assert.equal(await readIdentity(window), null);
  location.pathname = '/console/personal'; assert.equal(await readIdentity(window), null);
});

test('existing console sessions require an authoritative positive Linux DO link and matching account ID', async () => {
  const { readIdentity } = require('../browser-extension/agentrouter/profile-page.js');
  const endpoint = 'https://agentrouter.org/api/user/self';
  const location = { origin: 'https://agentrouter.org', pathname: '/console' };
  let fields = { id: 9, username: 'fixture', linux_do_id: '88' };
  const window = { location, localStorage: { getItem: () => '{"id":9}' },
    fetch: async (url, options) => {
      assert.equal(url, endpoint); assert.equal(options.credentials, 'same-origin');
      assert.deepEqual(options.headers, { 'New-API-User': '9' });
      return { url, status: 200, redirected: false, json: async () => ({ success: true, data: fields }) };
    } };
  assert.deepEqual(await readIdentity(window, true), { user_id: '9', username: 'fixture' });
  fields = { id: 9, username: 'fixture', github_id: '7' };
  assert.equal(await readIdentity(window, true), null, 'missing Linux DO field');
  for (const link of [0, '0', '', null, false]) {
    fields.linux_do_id = link;
    assert.equal(await readIdentity(window, true), null, 'unlinked Linux DO');
  }
  fields.linux_do_id = '88'; fields.id = 10;
  assert.equal(await readIdentity(window, true), null, 'different identity returned by the official API');
  fields.id = 9; location.pathname = '/console/token';
  assert.equal(await readIdentity(window, true), null, 'existing-account policy uses only the root console');
  delete fields.linux_do_id;
  assert.deepEqual(await readIdentity(window, false), { user_id: '9', username: 'fixture' }, 'fresh callback policy retained');
});

test('existing identity stays pending until the originating local document confirms and the account is reverified', async () => {
  const identity = { user_id: '7', username: 'linked-account' };
  for (const variant of ['match', 'switched', 'unlinked', 'left-console', 'expired']) {
    const state = profileFixture();
    const notifications = [], reads = [];
    let live = identity, current = 'https://agentrouter.org/console';
    state.browser.tabs.get = async id => ({ id, url: current });
    state.browser.tabs.sendMessage = async (id, message, target) => {
      if (id === 55) {
        assert.deepEqual(message, { type: 'agentrouter-read-existing-profile' });
        assert.deepEqual(target, { frameId: 0 }); reads.push(id);
        return { ready: true, identity: live };
      }
      notifications.push(message); assert.equal(id, 42); assert.deepEqual(target, { documentId: 'pair-document' });
    };
    await state.start();
    await state.send('console_ready', '/console');
    assert.deepEqual(notifications[0], { type: protocol.PROFILE_STATUS, id: ID,
      outcome: 'confirm_existing', username: identity.username });
    assert.equal(state.requests.length, 0); assert.deepEqual(reads, [55]);
    assert.deepEqual(state.moves.at(-1), { id: 42, active: true });
    const confirm = { type: protocol.PROFILE_TYPE, step: 'confirm_existing', id: ID, token: TOKEN };
    assert.equal((await state.handle(confirm, { ...state.from, documentId: 'replacement' })).ok, false);
    assert.equal((await state.handle({ ...confirm, token: 'different' }, state.from)).ok, false);
    assert.equal((await state.handle({ ...confirm, identity }, state.from)).ok, false);
    assert.deepEqual(reads, [55]); assert.equal(state.requests.length, 0);
    if (variant === 'switched') live = { user_id: '8', username: 'other' };
    if (variant === 'unlinked') live = null;
    if (variant === 'left-console') current = 'https://agentrouter.org/console/personal';
    if (variant === 'expired') state.advance();
    assert.equal((await state.handle(confirm, state.from)).ok, variant === 'match');
    const rows = state.requests.map(row => JSON.parse(row.options.body));
    if (variant === 'match') {
      assert.deepEqual(rows, [{ id: ID, token: TOKEN, browser_identity: identity }]); assert.deepEqual(reads, [55, 55]);
    } else assert.ok(rows.every(row => !Object.hasOwn(row, 'browser_identity')));
    assert.equal((await state.handle(confirm, state.from)).ok, false);
    assert.equal(state.entries.size, 0); assert.equal(state.reads.length, 0);
  }
});

test('the local user confirms the displayed username with a trusted click without specifying any account fields', async () => {
  const state = contentFixture({ href: url('linuxdo').replace('#', '&mode=profile#'), reply: protocol.safeResponse('profile_opened') });
  let listener, click;
  const button = { addEventListener(name, handler) { assert.equal(name, 'click'); click = handler; }, remove() {} };
  state.document.createElement = tag => { assert.equal(tag, 'button'); return button; };
  state.element.after = node => { assert.equal(node, button); };
  state.browser.runtime.onMessage = { addListener(fn) { listener = fn; }, removeListener() {} };
  state.window.setTimeout = () => {};
  await state.run();
  const msg = { type: protocol.PROFILE_STATUS, id: ID, outcome: 'confirm_existing', username: 'user<literal>' };
  listener(msg, { id: protocol.EXTENSION_ID });
  assert.match(state.element.textContent, /user<literal>/); assert.equal(state.messages.length, 1);
  assert.equal(button.textContent, '确认连接此账号');
  await click({ isTrusted: false }); assert.equal(state.messages.length, 1);
  await click({ isTrusted: true });
  assert.deepEqual(state.messages[1], { type: protocol.PROFILE_TYPE, step: 'confirm_existing', id: ID, token: TOKEN });
  await click({ isTrusted: true }); assert.equal(state.messages.length, 2);
});
