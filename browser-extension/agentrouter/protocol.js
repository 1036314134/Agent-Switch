'use strict';

(function exposeProtocol(root, factory) {
  const protocol = factory();
  if (typeof module === 'object' && module.exports) module.exports = protocol;
  else root.AgentRouterBridgeProtocol = protocol;
})(globalThis, () => {
  const DEFAULT_PORT = 19876;
  const EXTENSION_ID = 'baldkahbppbjlhekglgnmcnlnffigalh';
  const MESSAGE_TYPE = 'agentrouter-browser-import';
  const PROFILE_TYPE = 'agentrouter-profile-login';
  const PROFILE_STATUS = 'agentrouter-profile-result';
  const PROFILE_MESSAGES = Object.freeze({
    saved: 'Linux DO 登录已核验，Agent Switch 已保存账号。登录会话保存在当前 Chrome 中。',
    already_signed_in: '官网直接打开了已有账号的控制台。请核对当前账号；如需重新选择 Linux DO，可在官网手动退出后回 Agent Switch 重新连接。',
    window_closed: '登录标签页已关闭，此次连接已结束。',
    login_failed: '官网未完成此次 Linux DO 授权。请查看官网提示。',
    identity_unavailable: '官网授权已返回，但未能核实登录账号。请回 Agent Switch 查看状态。',
    unknown: '本机保存结果尚未确认，请回 Agent Switch 查看账号状态。',
    superseded: '此连接已由新的登录请求替代，请使用最近打开的官网标签页。',
    expired: '此连接已过期。请回 Agent Switch 重新发起登录。',
  });
  const MAX_COOKIES = 1024;
  const MAX_BYTES = 512 * 1024;
  const PROVIDER_ROOTS = Object.freeze({ github: 'github.com', linuxdo: 'linux.do' });
  const WAF_COOKIES = new Set(['acw_tc', 'cf_clearance', '__cf_bm']);
  const MESSAGES = Object.freeze({
    accepted: '浏览器会话已送至本机。请在打开的官网窗口完成授权或验证，成功后账号会自动保存。',
    profile_opened: '已在当前 Chrome 中打开 AgentRouter。已有会话会在此显示绑定账号供你确认；需要登录时，请在官网选择 Linux DO 完成授权。',
    profile_unsupported: '此登录方式需要 Chrome 106 或更高版本。',
    invalid_link: '连接页面无效或与组件设置不一致。请回 Agent Switch 重新点击「连接已有 Chrome」。',
    repeated: '这个连接页面已经处理过。请回 Agent Switch 查看账号状态，组件不会重复发送会话。',
    unknown: '这次浏览器接入的结果尚未确认。请回 Agent Switch 查看账号状态；请勿刷新或重复提交此链接，组件不会自动重发。',
    pair_verify: '无法验证本机服务的浏览器配对。请确认 Agent Switch 正在运行，并重新发起连接。',
    cookie_read: '无法读取当前 Chrome 的登录会话。请确认已允许此组件，并使用保存登录的 Chrome 窗口重新连接。',
    empty_github: '当前 Chrome 中没有可用的 GitHub 会话。请先在当前浏览器登录 GitHub，再回 Agent Switch 重新连接。',
    empty_linuxdo: '当前 Chrome 中没有可用的 Linux DO 会话。请先在当前浏览器登录 Linux DO，再回 Agent Switch 重新连接。',
    too_large: '当前浏览器会话超过允许大小，尚未发送。请回 Agent Switch 使用「打开登录窗口」。',
    configuration: '本机连接设置无法读取。请打开此组件的选项检查端口，然后回 Agent Switch 重新连接。',
  });

  class BridgeError extends Error {
    constructor(code) {
      super(code);
      this.name = 'BridgeError';
      this.code = code;
    }
  }

  function servicePort(value = DEFAULT_PORT) {
    if (typeof value === 'string' && !/^[1-9][0-9]{0,4}$/.test(value)) return null;
    if (typeof value !== 'string' && typeof value !== 'number') return null;
    const number = Number(value);
    return Number.isInteger(number) && number >= 1 && number <= 65535 && number !== 80 ? number : null;
  }

  function isConnectPage(value) {
    if (typeof value !== 'string') return false;
    try {
      const url = new URL(value);
      return url.protocol === 'http:' && url.hostname === '127.0.0.1'
        && !url.username && !url.password && url.pathname === '/browser-connect'
        && servicePort(url.port) !== null;
    } catch { return false; }
  }

  function parseConnectUrl(value, configuredPort = DEFAULT_PORT) {
    if (!isConnectPage(value)) return null;
    const url = new URL(value);
    const port = servicePort(configuredPort);
    if (port === null || Number(url.port) !== port) return null;
    const keys = [...url.searchParams.keys()];
    const profile = keys.length === 3 && url.searchParams.getAll('mode').length === 1
      && url.searchParams.get('mode') === 'profile' && url.searchParams.get('provider') === 'linuxdo';
    if ((!profile && keys.length !== 2) || url.searchParams.getAll('id').length !== 1
        || url.searchParams.getAll('provider').length !== 1) return null;
    const id = url.searchParams.get('id');
    const provider = url.searchParams.get('provider');
    const token = url.hash.slice(1);
    if (!/^[a-f0-9]{32}$/.test(id || '') || !Object.hasOwn(PROVIDER_ROOTS, provider)
        || !/^[A-Za-z0-9_-]{43}$/.test(token)) return null;
    return { origin: url.origin, id, provider, token, ...(profile ? { mode: 'profile' } : {}) };
  }

  function hex(bytes) {
    return Array.from(bytes, byte => byte.toString(16).padStart(2, '0')).join('');
  }

  async function browserVerification({ id: state, provider, token }) {
    const { crypto } = globalThis;
    const nonce = hex(crypto.getRandomValues(new Uint8Array(32)));
    const encoder = new TextEncoder();
    const key = await crypto.subtle.importKey('raw', encoder.encode(token),
      { name: 'HMAC', hash: 'SHA-256' }, false, ['sign']);
    const digest = async direction => hex(new Uint8Array(await crypto.subtle.sign('HMAC', key,
      encoder.encode(`browser-verify:${direction}:${provider}:${state}:${nonce}`))));
    // Distinct challenges keep a server from reflecting the request as its proof.
    const code = await digest('client');
    return { body: JSON.stringify({ provider, state, code, nonce }), proof: await digest('server') };
  }

  function providerDomain(domain, provider) {
    const root = Object.hasOwn(PROVIDER_ROOTS, provider) ? PROVIDER_ROOTS[provider] : null;
    return typeof domain === 'string' && Boolean(root) && (domain === root || domain.endsWith('.' + root));
  }

  function cookieDomain(domain) {
    if (typeof domain !== 'string') return null;
    const host = domain.replace(/^\./, '').toLowerCase();
    return /^(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+[a-z0-9](?:[a-z0-9-]*[a-z0-9])?$/.test(host)
      ? host : null;
  }

  function playwrightCookie(cookie, provider, now = Date.now() / 1000) {
    if (!cookie || typeof cookie !== 'object' || !Object.hasOwn(PROVIDER_ROOTS, provider)
        || cookie.partitionKey != null || cookie.partitioned === true) return null;
    const host = cookieDomain(cookie.domain);
    if (!host || !(providerDomain(host, provider)
        || (host === 'agentrouter.org' && WAF_COOKIES.has(cookie.name)))) return null;
    if (typeof cookie.name !== 'string' || !cookie.name || typeof cookie.value !== 'string'
        || /[\0\r\n]/.test(cookie.name + cookie.value) || typeof cookie.path !== 'string'
        || !cookie.path.startsWith('/') || /[\0\r\n]/.test(cookie.path)
        || typeof cookie.httpOnly !== 'boolean' || typeof cookie.secure !== 'boolean') return null;
    const expires = cookie.session === true ? -1 : cookie.expirationDate;
    if (!Number.isFinite(expires) || (expires !== -1 && expires <= now)
        || (expires < 0 && expires !== -1)) return null;
    const sites = { no_restriction: 'None', lax: 'Lax', strict: 'Strict', unspecified: 'Lax' };
    if (!Object.hasOwn(sites, cookie.sameSite)) return null;
    const sameSite = sites[cookie.sameSite];
    const domain = cookie.hostOnly === true ? host : cookie.domain.toLowerCase();
    return { name: cookie.name, value: cookie.value, domain, path: cookie.path,
      expires, httpOnly: cookie.httpOnly, secure: cookie.secure, sameSite };
  }

  function byteLength(value) {
    return new TextEncoder().encode(value).byteLength;
  }

  function storageState(cookies, provider, now = Date.now() / 1000) {
    if (!Array.isArray(cookies) || !Object.hasOwn(PROVIDER_ROOTS, provider)) throw new BridgeError('cookie_read');
    const selected = [];
    let foundProvider = false;
    for (const source of cookies) {
      const cookie = playwrightCookie(source, provider, now);
      if (!cookie) continue;
      selected.push(cookie);
      if (providerDomain(cookieDomain(cookie.domain), provider) && cookie.value) foundProvider = true;
      if (selected.length > MAX_COOKIES) throw new BridgeError('too_large');
    }
    if (!foundProvider) throw new BridgeError('empty_' + provider);
    const state = { cookies: selected, origins: [] };
    if (byteLength(JSON.stringify(state)) > MAX_BYTES) throw new BridgeError('too_large');
    return state;
  }

  function spacedJson(value) {
    if (Array.isArray(value)) return '[' + value.map(spacedJson).join(', ') + ']';
    if (value !== null && typeof value === 'object') return '{' + Object.entries(value)
      .map(([key, item]) => JSON.stringify(key) + ': ' + spacedJson(item)).join(', ') + '}';
    return JSON.stringify(value);
  }

  function importBody(info, state) {
    // Match the local service's JSON separators when enforcing its payload budget.
    const body = spacedJson({ id: info.id, token: info.token, storage_state: state });
    if (byteLength(body) > MAX_BYTES) throw new BridgeError('too_large');
    return body;
  }

  function safeResponse(code) {
    return { success: code === 'accepted' || code === 'profile_opened', message: MESSAGES[code] || MESSAGES.unknown };
  }

  function safeContentResponse(value) {
    return value && typeof value.success === 'boolean' && Object.values(MESSAGES).includes(value.message)
      && value.success === [MESSAGES.accepted, MESSAGES.profile_opened].includes(value.message)
      ? { success: value.success, message: value.message } : safeResponse('unknown');
  }

  return Object.freeze({ DEFAULT_PORT, EXTENSION_ID, MESSAGE_TYPE, PROFILE_TYPE, PROFILE_STATUS, PROFILE_MESSAGES, MAX_COOKIES, MAX_BYTES,
    PROVIDER_ROOTS, MESSAGES, BridgeError, servicePort, isConnectPage, parseConnectUrl, browserVerification,
    providerDomain, playwrightCookie, byteLength, storageState, importBody, safeResponse, safeContentResponse });
});
