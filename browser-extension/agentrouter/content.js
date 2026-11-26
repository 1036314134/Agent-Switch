'use strict';

(function content(root) {
  const protocol = typeof module === 'object' && module.exports
    ? require('./protocol.js') : root.AgentRouterBridgeProtocol;

  function setStatus(element, message, state) {
    element.textContent = message;
    element.setAttribute('data-state', state);
  }

  function clearPairToken(window, initialUrl) {
    if (window.location.href !== initialUrl) return;
    const url = new URL(initialUrl);
    url.hash = '';
    try { window.history.replaceState(window.history.state, '', url.pathname + url.search); }
    catch { /* An unchanged URL does not cause another send in this document. */ }
  }

  function createContentRunner(window, document, browser) {
    let started = false;
    return async () => {
      const href = window.location.href;
      const element = document.getElementById('bridge-status');
      if (started || !protocol.isConnectPage(href) || !element) return false;
      started = true;
      try {
        let settings;
        try { settings = await browser.storage.local.get({ servicePort: protocol.DEFAULT_PORT }); }
        catch { setStatus(element, protocol.MESSAGES.configuration, 'error'); return true; }
        const info = protocol.parseConnectUrl(href, settings?.servicePort ?? protocol.DEFAULT_PORT);
        if (!info) { setStatus(element, protocol.MESSAGES.invalid_link, 'error'); return true; }
        const provider = info.provider === 'github' ? 'GitHub' : 'Linux DO';
        setStatus(element, '正在接入当前 Chrome 中的 ' + provider + ' 登录会话…', 'working');
        const response = await browser.runtime.sendMessage({ type: protocol.MESSAGE_TYPE,
          id: info.id, provider: info.provider, token: info.token });
        const safe = protocol.safeContentResponse(response);
        setStatus(element, safe.message, safe.success ? 'success' : 'error');
      } catch { setStatus(element, protocol.MESSAGES.unknown, 'error'); }
      finally { clearPairToken(window, href); }
      return true;
    };
  }

  if (typeof module === 'object' && module.exports) module.exports = { createContentRunner, clearPairToken };
  else if (protocol && root.chrome?.runtime && root.document) {
    createContentRunner(root.window, root.document, root.chrome)();
  }
})(globalThis);
