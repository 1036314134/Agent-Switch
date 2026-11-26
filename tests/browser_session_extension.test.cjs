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

function fixture({ provider = 'github', port = 19876, values, fetchImpl } = {}) {
  const reads = [], requests = [];
  const selected = values ?? [cookie(provider === 'github' ? '.github.com' : '.linux.do')];
  const browser = {
    runtime: { id: protocol.EXTENSION_ID },
    storage: { local: { get: async () => ({ servicePort: port }) } },
    cookies: {
      getAllCookieStores: async () => [{ id: 'other-profile', tabIds: [7] }, { id: 'current', tabIds: [42] }],
      getAll: async options => {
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
    return fetchImpl ? fetchImpl(destination, options) : response();
  };
  return { browser, reads, requests, handle: createMessageHandler(browser, fetch, { now: () => NOW }) };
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

test('valid import captures the sending tab cookie store and posts once only to the configured local endpoint', async () => {
  const state = fixture({ port: 21345 });
  const result = await state.handle(message(), sender('github', 21345));
  assert.deepEqual(result, protocol.safeResponse('accepted'));
  assert.deepEqual(state.reads, [{ domain: 'github.com', storeId: 'current' }, { domain: 'agentrouter.org', storeId: 'current' }]);
  assert.equal(state.requests.length, 1);
  const { destination, options } = state.requests[0];
  assert.equal(destination, 'http://127.0.0.1:21345/api/sites/browser-import');
  assert.equal(options.method, 'POST');
  assert.equal(options.mode, 'cors');
  assert.equal(options.credentials, 'omit');
  assert.equal(options.redirect, 'error');
  assert.equal(options.cache, 'no-store');
  assert.equal(options.referrerPolicy, 'no-referrer');
  assert.deepEqual(options.headers, { 'Content-Type': 'application/json' });
  assert.deepEqual(Object.keys(JSON.parse(options.body)).sort(), ['id', 'storage_state', 'token']);
  assert.equal(JSON.parse(options.body).id, ID);
  assert.equal(JSON.parse(options.body).token, TOKEN);
  assert.equal(JSON.parse(options.body).storage_state.cookies.length, 1);
  const second = await state.handle(message(), sender('github', 21345));
  assert.deepEqual(second, protocol.safeResponse('repeated'));
  assert.equal(state.requests.length, 1);
  assert.equal(state.reads.length, 2);
  assertSafe(result);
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
  assert.equal(state.requests.length, 0);
  assertSafe(result);
  const empty = fixture({ values: [] });
  assert.deepEqual(await empty.handle(message(), sender()), protocol.safeResponse('empty_github'));
  assert.equal(empty.requests.length, 0);
  const missingStore = fixture();
  missingStore.browser.cookies.getAllCookieStores = async () => [{ id: 'other', tabIds: [7] }];
  assert.deepEqual(await missingStore.handle(message(), sender()), protocol.safeResponse('cookie_read'));
  assert.equal(missingStore.requests.length, 0);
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
    assert.equal(state.requests.length, 1);
  }
  const state = fixture({ fetchImpl: async () => response({ success: true, message: TOKEN,
    storage_state: { cookies: [cookie()] }, login_id: ID }) });
  const result = await state.handle(message(), sender());
  assert.deepEqual(result, protocol.safeResponse('accepted'));
  assertSafe(result);
});

test('timeout aborts the pending request without resending the same pairing', async () => {
  const state = fixture();
  let attempts = 0;
  const handle = createMessageHandler(state.browser, async (destination, options) => {
    attempts++;
    return new Promise((resolve, reject) => options.signal.addEventListener('abort', () => reject(new Error('aborted')), { once: true }));
  }, { now: () => NOW, timeoutMs: 5 });
  assert.deepEqual(await handle(message(), sender()), protocol.safeResponse('unknown'));
  assert.deepEqual(await handle(message(), sender()), protocol.safeResponse('repeated'));
  assert.equal(attempts, 1);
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
  const context = vm.createContext({ chrome: state.browser, URL, TextEncoder, AbortController,
    setTimeout, clearTimeout, fetch: async (destination, options) => {
      state.requests.push({ destination, options });
      return response({ success: true, message: TOKEN });
    } });
  context.importScripts = name => vm.runInContext(fs.readFileSync(path.join(directory, name), 'utf8'), context);
  vm.runInContext(fs.readFileSync(path.join(directory, 'background.js'), 'utf8'), context);
  assert.equal(typeof listener, 'function');
  assert.equal(listener({ type: 'unrelated' }, sender(), () => assert.fail('unrelated message response')), false);
  const result = await new Promise(resolve => assert.equal(listener(message(), sender(), resolve), true));
  assert.deepEqual(JSON.parse(JSON.stringify(result)), protocol.safeResponse('accepted'));
  assert.equal(state.requests.length, 1);
  assertSafe(result);
});
