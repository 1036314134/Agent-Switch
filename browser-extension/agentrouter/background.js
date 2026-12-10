'use strict';

(function background(root) {
  let protocol, createProfileFlow;
  if (typeof module === 'object' && module.exports) {
    protocol = require('./protocol.js');
    createProfileFlow = require('./profile-flow.js').createProfileFlow;
  }
  else {
    importScripts('protocol.js');
    importScripts('profile-flow.js');
    protocol = root.AgentRouterBridgeProtocol;
    createProfileFlow = root.createAgentRouterProfileFlow;
  }

  function matchingMessage(message, sender, port, extensionId) {
    if (!message || typeof message !== 'object' || message.type !== protocol.MESSAGE_TYPE
        || Object.keys(message).some(key => !['type', 'id', 'provider', 'token', 'mode'].includes(key))
        || sender?.id !== extensionId || !sender.tab || !Number.isInteger(sender.tab.id)
        || sender.tab.id < 0 || sender.frameId !== 0 || sender.tab.incognito === true) return null;
    const tab = protocol.parseConnectUrl(sender.tab.url, port);
    const document = protocol.parseConnectUrl(sender.url, port);
    if (!tab || !document || tab.origin !== document.origin || tab.id !== document.id
        || tab.provider !== document.provider || tab.token !== document.token || tab.mode !== document.mode
        || message.mode !== tab.mode
        || (sender.origin !== undefined && sender.origin !== tab.origin)
        || message.id !== tab.id || message.provider !== tab.provider || message.token !== tab.token) return null;
    return tab;
  }

  function currentStore(stores, tabId) {
    if (!Array.isArray(stores)) return null;
    const found = stores.filter(store => typeof store?.id === 'string' && store.id
      && Array.isArray(store.tabIds) && store.tabIds.includes(tabId));
    return found.length === 1 ? found[0].id : null;
  }

  function createMessageHandler(browser, fetchImpl = root.fetch.bind(root), options = {}) {
    const seen = new Set();
    const clock = options.now || (() => Date.now() / 1000);
    const timeoutMs = options.timeoutMs ?? 15000;
    const extensionId = browser.runtime.id;
    async function postLocal(origin, path, body) {
      const controller = new AbortController();
      const timer = setTimeout(() => controller.abort(), timeoutMs);
      try {
        const response = await fetchImpl(origin + path, {
          method: 'POST', headers: { 'Content-Type': 'application/json' }, body,
          mode: 'cors', credentials: 'omit', redirect: 'error', cache: 'no-store',
          referrerPolicy: 'no-referrer', signal: controller.signal,
        });
        if (!response?.ok) return null;
        const text = await response.text();
        return protocol.byteLength(text) <= 16 * 1024 ? JSON.parse(text) : null;
      } catch { return null; }
      finally { clearTimeout(timer); }
    }
    async function submit(origin, body) {
      return (await postLocal(origin, '/api/sites/browser-import', body))?.success === true;
    }
    async function verify(info) {
      try {
        const { body, proof } = await protocol.browserVerification(info);
        const reply = await postLocal(info.origin, '/api/sites/browser-verify', body);
        return reply?.proof === proof;
      } catch { return false; }
    }
    const profile = createProfileFlow(browser, submit, clock);
    return async (message, sender) => {
      let info;
      try {
        if (extensionId !== protocol.EXTENSION_ID) return protocol.safeResponse('invalid_link');
        if (message?.type === protocol.PROFILE_TYPE) return await profile.message(message, sender);
        let settings;
        try { settings = await browser.storage.local.get({ servicePort: protocol.DEFAULT_PORT }); }
        catch { return protocol.safeResponse('configuration'); }
        const port = protocol.servicePort(settings?.servicePort ?? protocol.DEFAULT_PORT);
        info = matchingMessage(message, sender, port, extensionId);
        if (!info) return protocol.safeResponse('invalid_link');
        if (seen.has(info.token) || seen.size >= 1024) return protocol.safeResponse('repeated');
        seen.add(info.token);
        if (info.mode === 'profile') return protocol.safeResponse(await profile.start(info, sender));
        if (!await verify(info)) return protocol.safeResponse('pair_verify');
        let allCookies;
        try {
          const stores = await browser.cookies.getAllCookieStores();
          const storeId = currentStore(stores, sender.tab.id);
          if (!storeId) return protocol.safeResponse('cookie_read');
          const groups = await Promise.all([
            browser.cookies.getAll({ domain: protocol.PROVIDER_ROOTS[info.provider], storeId }),
            browser.cookies.getAll({ domain: 'agentrouter.org', storeId }),
          ]);
          if (!groups.every(Array.isArray)) return protocol.safeResponse('cookie_read');
          allCookies = groups.flat();
        } catch { return protocol.safeResponse('cookie_read'); }
        const state = protocol.storageState(allCookies, info.provider, clock());
        const body = protocol.importBody(info, state);
        return protocol.safeResponse(await submit(info.origin, body) ? 'accepted' : 'unknown');
      } catch (error) {
        return protocol.safeResponse(error instanceof protocol.BridgeError ? error.code : 'cookie_read');
      }
    };
  }

  if (typeof module === 'object' && module.exports) module.exports = { matchingMessage, currentStore, createMessageHandler };
  else if (root.chrome?.runtime?.onMessage) {
    const handle = createMessageHandler(root.chrome);
    root.chrome.runtime.onMessage.addListener((message, sender, sendResponse) => {
      if (![protocol.MESSAGE_TYPE, protocol.PROFILE_TYPE].includes(message?.type)) return false;
      handle(message, sender).then(sendResponse).catch(() => sendResponse(protocol.safeResponse('unknown')));
      return true;
    });
  }
})(globalThis);
