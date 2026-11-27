'use strict';

(function expose(root, factory) {
  const api = factory();
  if (typeof module === 'object' && module.exports) module.exports = api;
  else if (root.top === root) api.observe(root, root.chrome.runtime).catch(() => {});
})(globalThis, () => {
  const site = 'https://agentrouter.org';
  function idOf(value) {
    if (typeof value === 'number') return Number.isSafeInteger(value) && value > 0 ? String(value) : null;
    return typeof value === 'string' && /^[1-9][0-9]{0,17}$/.test(value) ? value : null;
  }
  function onConsole(window) {
    return window.location.origin === site && ['/console', '/console/'].includes(window.location.pathname);
  }
  async function readIdentity(window, existing = false) {
    if (window.location.origin !== site || !(existing ? onConsole(window) : window.location.pathname === '/console/token')) return null;
    // AgentRouter's frontend supplies its public account ID in the New-API-User header.
    const expected = idOf(JSON.parse(window.localStorage.getItem('user') || 'null')?.id);
    if (!expected) return null;
    const endpoint = site + '/api/user/self';
    const response = await window.fetch(endpoint, { credentials: 'same-origin', redirect: 'error',
      cache: 'no-store', referrerPolicy: 'no-referrer', headers: { 'New-API-User': expected },
      signal: AbortSignal.timeout(12000) });
    if (response.status !== 200 || response.redirected || response.url !== endpoint) return null;
    const result = await response.json();
    const profile = result?.data;
    if (result?.success !== true || idOf(profile?.id) !== expected || typeof profile.username !== 'string'
        || !profile.username.trim() || profile.username.length > 160 || /[\x00-\x1f\x7f]/.test(profile.username)
        || ((existing || Object.hasOwn(profile, 'linux_do_id')) && !idOf(profile.linux_do_id))) return null;
    return { user_id: expected, username: profile.username };
  }
  async function observe(window, runtime) {
    if (window.location.origin !== site) return;
    const send = (step, fields = {}) => runtime.sendMessage({ type: 'agentrouter-profile-login', step, ...fields });
    // The login page can route to the console without creating a new document.
    if (onConsole(window) || window.location.pathname === '/login') {
      runtime.onMessage.addListener((message, sender, respond) => {
        if (message?.type !== 'agentrouter-read-existing-profile' || sender?.id !== runtime.id || sender.tab) return false;
        if (!onConsole(window)) { respond({ ready: false }); return false; }
        readIdentity(window, true).then(identity => respond({ ready: true, identity: onConsole(window) ? identity : null }))
          .catch(() => respond({ ready: true, identity: null }));
        return true;
      });
      if (onConsole(window)) { await send('console_ready'); return; }
    }
    if (window.location.pathname === '/login') {
      if (!(await send('watch'))?.ok) return;
      window.document.addEventListener('click', event => {
        const button = event.target?.closest?.('button');
        if (event.isTrusted && window.location.pathname === '/login' && button &&
            /使用\s*Linux\s*DO\s*继续|continue with linux\s*do/i.test(button.textContent)) {
          send('chosen').catch(() => {});
        }
      }, true);
      return;
    }
    if (window.location.pathname !== '/oauth/linuxdo') return;
    const admitted = await send('callback');
    if (!admitted?.ok || !Number.isFinite(admitted.seconds)) return;
    const deadline = Date.now() + Math.min(admitted.seconds, 900) * 1000;
    // Stay in this callback document. Its frontend routes to /console/token only on login success.
    while (window.location.pathname === '/oauth/linuxdo' && Date.now() < deadline) {
      await new Promise(resolve => window.setTimeout(resolve, 150));
    }
    try {
      const identity = Date.now() < deadline ? await readIdentity(window) : null;
      if (identity && window.location.pathname === '/console/token') {
        await send('identity', { identity });
        return;
      }
    } catch { /* A missing official profile cannot be accepted as a successful login. */ }
    await send('failed', { reason: window.location.pathname === '/console/token' ? 'identity_unavailable' : 'login_failed' });
  }
  return { observe, readIdentity };
});
