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
        let finished = false, confirmButton;
        if (info.mode === 'profile') {
          const showResult = (message, sender, respond) => {
            if (sender?.id !== protocol.EXTENSION_ID || sender.tab || message?.type !== protocol.PROFILE_STATUS
                || message.id !== info.id || finished) return;
            if (message.outcome === 'confirm_existing') {
              const name = message.username;
              if (confirmButton || typeof name !== 'string' || !name.trim() || name.length > 160 || /[\x00-\x1f\x7f]/.test(name)) return;
              setStatus(element, '官网已核验当前账号「' + name + '」已绑定 Linux DO。请确认是否连接此账号。', 'working');
              confirmButton = document.createElement('button');
              confirmButton.type = 'button';
              confirmButton.className = 'button primary';
              confirmButton.textContent = '确认连接此账号';
              confirmButton.addEventListener('click', async event => {
                if (!event.isTrusted || finished || confirmButton.disabled) return;
                confirmButton.disabled = true;
                try {
                  const reply = await browser.runtime.sendMessage({ type: protocol.PROFILE_TYPE, step: 'confirm_existing',
                    id: info.id, token: info.token });
                  if (reply?.ok || finished) return;
                } catch { /* Preserve uncertain outcomes without resubmission. */ }
                if (!finished) {
                  finished = true;
                  confirmButton.remove();
                  setStatus(element, protocol.PROFILE_MESSAGES.unknown, 'error');
                }
              });
              element.after(confirmButton);
              respond?.({ received: true });
              return;
            }
            if (!Object.hasOwn(protocol.PROFILE_MESSAGES, message.outcome)) return;
            finished = true;
            confirmButton?.remove();
            setStatus(element, protocol.PROFILE_MESSAGES[message.outcome], message.outcome === 'saved' ? 'success' : 'error');
            respond?.({ received: true });
          };
          browser.runtime.onMessage.addListener(showResult);
          window.setTimeout(() => {
            if (!finished) {
              finished = true;
              confirmButton?.remove();
              setStatus(element, protocol.PROFILE_MESSAGES.expired, 'error');
            }
            browser.runtime.onMessage.removeListener(showResult);
          }, 900000);
        }
        setStatus(element, info.mode === 'profile' ? '正在此 Chrome 中打开 Linux DO 官网登录…'
          : '正在接入当前 Chrome 中的 ' + provider + ' 登录会话…', 'working');
        const response = await browser.runtime.sendMessage({ type: protocol.MESSAGE_TYPE,
          id: info.id, provider: info.provider, token: info.token, ...(info.mode ? { mode: info.mode } : {}) });
        const safe = protocol.safeContentResponse(response);
        if (!finished && !confirmButton) setStatus(element, safe.message, safe.success ? 'success' : 'error');
        if (!safe.success) finished = true;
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
