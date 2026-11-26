'use strict';

(function background(root) {
  let protocol;
  if (typeof module === 'object' && module.exports) protocol = require('./protocol.js');
  else {
    importScripts('protocol.js');
    protocol = root.AgentRouterBridgeProtocol;
  }

  function matchingMessage(message, sender, port, extensionId) {
    if (!message || typeof message !== 'object' || message.type !== protocol.MESSAGE_TYPE
        || Object.keys(message).some(key => !['type', 'id', 'provider', 'token'].includes(key))
        || sender?.id !== extensionId || !sender.tab || !Number.isInteger(sender.tab.id)
        || sender.tab.id < 0 || sender.frameId !== 0 || sender.tab.incognito === true) return null;
    const tab = protocol.parseConnectUrl(sender.tab.url, port);
    const document = protocol.parseConnectUrl(sender.url, port);
    if (!tab || !document || tab.origin !== document.origin || tab.id !== document.id
        || tab.provider !== document.provider || tab.token !== document.token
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
    return async (message, sender) => {
      let info;
      try {
        if (extensionId !== protocol.EXTENSION_ID) return protocol.safeResponse('invalid_link');
        let settings;
        try { settings = await browser.storage.local.get({ servicePort: protocol.DEFAULT_PORT }); }
        catch { return protocol.safeResponse('configuration'); }
        const port = protocol.servicePort(settings?.servicePort ?? protocol.DEFAULT_PORT);
        info = matchingMessage(message, sender, port, extensionId);
        if (!info) return protocol.safeResponse('invalid_link');
        if (seen.has(info.token) || seen.size >= 1024) return protocol.safeResponse('repeated');
        seen.add(info.token);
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
        const controller = new AbortController();
        const timer = setTimeout(() => controller.abort(), timeoutMs);
        try {
          // Never follow a redirect or resend an import after an uncertain outcome.
          const response = await fetchImpl(info.origin + '/api/sites/browser-import', {
            method: 'POST', headers: { 'Content-Type': 'application/json' }, body,
            mode: 'cors', credentials: 'omit', redirect: 'error', cache: 'no-store',
            referrerPolicy: 'no-referrer', signal: controller.signal,
          });
          if (!response?.ok) return protocol.safeResponse('unknown');
          const text = await response.text();
          if (protocol.byteLength(text) > 16 * 1024) return protocol.safeResponse('unknown');
          const value = JSON.parse(text);
          return value?.success === true ? protocol.safeResponse('accepted') : protocol.safeResponse('unknown');
        } catch { return protocol.safeResponse('unknown'); }
        finally { clearTimeout(timer); }
      } catch (error) {
        return protocol.safeResponse(error instanceof protocol.BridgeError ? error.code : 'cookie_read');
      }
    };
  }

  if (typeof module === 'object' && module.exports) module.exports = { matchingMessage, currentStore, createMessageHandler };
  else if (root.chrome?.runtime?.onMessage) {
    const handle = createMessageHandler(root.chrome);
    root.chrome.runtime.onMessage.addListener((message, sender, sendResponse) => {
      if (message?.type !== protocol.MESSAGE_TYPE) return false;
      handle(message, sender).then(sendResponse).catch(() => sendResponse(protocol.safeResponse('unknown')));
      return true;
    });
  }
})(globalThis);
