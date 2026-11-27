'use strict';

(function expose(root, factory) {
  if (typeof module === 'object' && module.exports) module.exports = { createProfileFlow: factory };
  else root.createAgentRouterProfileFlow = factory;
})(globalThis, function createProfileFlow(browser, submit, now) {
  const key = 'agentRouterProfilePair';
  const site = 'https://agentrouter.org';
  const storage = browser.storage.session;
  const pathOf = url => typeof url === 'string' ? url.split(/[?#]/, 1)[0] : '';
  const consolePath = url => [site + '/console', site + '/console/'].includes(pathOf(url));
  function safeIdentity(value) {
    if (typeof value?.user_id !== 'string' || !/^[1-9][0-9]{0,17}$/.test(value.user_id)
        || typeof value.username !== 'string' || !value.username.trim() || value.username.length > 160
        || /[\x00-\x1f\x7f]/.test(value.username)) return null;
    return { user_id: value.user_id, username: value.username };
  }
  let queue = Promise.resolve();
  function serial(action) {
    const result = queue.then(action);
    queue = result.catch(() => {});
    return result;
  }
  async function notify(pair, outcome, fields = {}) {
    try {
      await browser.tabs.sendMessage(pair.pairTab, { type: 'agentrouter-profile-result', id: pair.id, outcome, ...fields },
        { documentId: pair.pairDoc });
      return true;
    } catch { return false; }
  }
  async function fail(pair, reason) {
    await storage.remove(key);
    const ok = await submit(pair.origin, JSON.stringify({ id: pair.id, token: pair.token, browser_error: reason }));
    await notify(pair, ok ? reason : 'unknown');
  }
  async function current() {
    const entry = (await storage.get(key))[key];
    if (!entry || entry.expires > now()) return entry;
    await storage.remove(key);
    await notify(entry, 'expired');
    return null;
  }
  const save = entry => storage.set({ [key]: entry });
  async function finish(pair, identity) {
    await storage.remove(key);
    const ok = await submit(pair.origin, JSON.stringify({ id: pair.id, token: pair.token, browser_identity: identity }));
    await notify(pair, ok ? 'saved' : 'unknown');
    return { ok };
  }
  async function currentConsoleIdentity(pair) {
    try {
      if (!consolePath((await browser.tabs.get(pair.root)).url)) return { ready: false };
      const reply = await browser.tabs.sendMessage(pair.root, { type: 'agentrouter-read-existing-profile' }, { frameId: 0 });
      // A new document's content script may still be starting up. It also notifies us when ready.
      if (!reply?.ready || !consolePath((await browser.tabs.get(pair.root)).url)) return { ready: false };
      return { ready: true, identity: safeIdentity(reply.identity) };
    } catch { return { ready: false }; }
  }
  async function offerExisting(pair) {
    if (pair.chosen || pair.callbackDoc || pair.candidate) return;
    const result = await currentConsoleIdentity(pair);
    if (!result.ready || pair.expires <= now()) return;
    if (!result.identity) { await fail(pair, 'identity_unavailable'); return; }
    pair.candidate = result.identity;
    await save(pair);
    if (await notify(pair, 'confirm_existing', { username: result.identity.username })) {
      await browser.tabs.update(pair.pairTab, { active: true }).catch(() => {});
    } else await fail(pair, 'window_closed');
  }
  // Isolate this login to its own tab and any direct popup created by the official page.
  // Tabs may lose openerTabId after a cross-origin document changes browsing groups.
  browser.tabs?.onCreated?.addListener(tab => {
    if (!Number.isInteger(tab.openerTabId) || !Number.isInteger(tab.id) || tab.incognito) return;
    serial(async () => {
      const pair = await current();
      if (pair && tab.openerTabId === pair.root && pair.children.length < 8 && !pair.children.includes(tab.id)) {
        pair.children.push(tab.id);
        await save(pair);
      }
    }).catch(() => {});
  });
  browser.tabs?.onRemoved?.addListener(id => {
    serial(async () => {
      const pair = await current();
      if (pair && (id === pair.root || id === pair.callbackTab || id === pair.providerTab
          || (id === pair.pairTab && pair.candidate))) await fail(pair, 'window_closed');
    }).catch(() => {});
  });
  // Chrome tab navigation (including SPA updates) covers a signed-in page that redirects
  // directly to the console. Limit URL inspection to the paired tab and its direct popup.
  browser.tabs?.onUpdated?.addListener((id, change, tab) => {
    if (!Object.hasOwn(change, 'url') && change.status !== 'complete') return;
    serial(async () => {
      const pair = await current();
      if (!pair || (id !== pair.root && tab.openerTabId !== pair.root && !pair.children.includes(id))) return;
      const path = pathOf(change.url || tab.url);
      if (id === pair.root && !pair.chosen && (path === site + '/console' || path.startsWith(site + '/console/'))) {
        if (consolePath(path)) await offerExisting(pair);
        else if (!pair.candidate) await fail(pair, 'already_signed_in');
      } else if (pair.chosen && path === 'https://connect.linux.do/oauth2/authorize' && id !== pair.providerTab) {
        pair.providerTab = id;
        await save(pair);
      }
    }).catch(() => {});
  });

  function start(info, sender) {
    return serial(async () => {
      if (!storage || !sender.documentId) return 'profile_unsupported';
      if (!Number.isInteger(sender.tab.windowId)) return 'configuration';
      const prior = await current();
      if (prior) {
        if (info.id === prior.id || info.token === prior.token) return 'repeated';
        await storage.remove(key);
        await notify(prior, 'superseded');
      }
      const tab = await browser.tabs.create({ windowId: sender.tab.windowId,
        openerTabId: sender.tab.id, active: true, url: 'about:blank' });
      if (!Number.isInteger(tab?.id) || tab.incognito || tab.windowId !== sender.tab.windowId) return 'configuration';
      await save({ root: tab.id, window: tab.windowId, pairTab: sender.tab.id, pairDoc: sender.documentId,
        children: [], expires: now() + 900,
        id: info.id, origin: info.origin, token: info.token, chosen: false });
      try { await browser.tabs.update(tab.id, { url: site + '/login' }); }
      catch { await storage.remove(key); return 'configuration'; }
      return 'profile_opened';
    });
  }
  function message(data, sender) {
    return serial(async () => {
      const rejected = { ok: false };
      if (!storage || sender?.id !== browser.runtime.id || sender.frameId !== 0
          || !Number.isInteger(sender.tab?.id) || sender.tab.incognito || !sender.documentId) return rejected;
      const pair = await current();
      if (!pair) return rejected;
      const tab = sender.tab;
      if (data.step === 'confirm_existing') {
        if (!pair.candidate || sender.origin !== pair.origin || pathOf(sender.url) !== pair.origin + '/browser-connect'
            || sender.documentId !== pair.pairDoc || tab.id !== pair.pairTab || tab.windowId !== pair.window
            || data.id !== pair.id || data.token !== pair.token
            || Object.keys(data).some(k => !['type','step','id','token'].includes(k))) return rejected;
        const latest = await currentConsoleIdentity(pair);
        if (!latest.identity || latest.identity.user_id !== pair.candidate.user_id
            || latest.identity.username !== pair.candidate.username || pair.expires <= now()) {
          await fail(pair, 'identity_unavailable');
          return rejected;
        }
        return finish(pair, latest.identity);
      }
      if (sender.origin !== site) return rejected;
      const rootTab = tab.id === pair.root && tab.windowId === pair.window;
      if (!rootTab && tab.openerTabId !== pair.root && !pair.children.includes(tab.id)) return rejected;
      // Match only the origin and pathname. The official page consumes its own OAuth query.
      const route = pathOf(sender.url);
      if (data.step === 'console_ready' && rootTab && consolePath(route)) {
        await offerExisting(pair);
        return { ok: true };
      }
      if (route === site + '/login' && rootTab && (data.step === 'watch' || data.step === 'chosen')) {
        if (pair.candidate) return rejected;
        if (data.step === 'chosen') { pair.chosen = true; await save(pair); }
        return { ok: true };
      }
      if (data.step === 'callback' && route === site + '/oauth/linuxdo' && pair.chosen && !pair.callbackDoc) {
        pair.callbackDoc = sender.documentId;
        pair.callbackTab = tab.id;
        await save(pair);
        return { ok: true, seconds: Math.max(0, pair.expires - now()) };
      }
      if (sender.documentId !== pair.callbackDoc || tab.id !== pair.callbackTab) return rejected;
      if (data.step === 'failed' && ['login_failed', 'identity_unavailable'].includes(data.reason)) {
        await fail(pair, data.reason);
        return rejected;
      }
      // A sender can retain the document's original callback URL after history.pushState.
      if (data.step !== 'identity' || ![site + '/oauth/linuxdo', site + '/console/token'].includes(route)
          || pathOf((await browser.tabs.get(tab.id)).url) !== site + '/console/token') return rejected;
      const identity = safeIdentity(data.identity);
      return identity ? finish(pair, identity) : rejected;
    });
  }
  return { start, message };
});
