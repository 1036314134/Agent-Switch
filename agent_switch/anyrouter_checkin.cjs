'use strict';

const { chromeExecutable, loadChromium, needsHuman, restrictNetwork } = require('./anyrouter_login.cjs');
const ORIGIN = 'https://anyrouter.top';
const CLAIM = '/api/user/checkin';

// Runs in Node or in the official page. Never follow a redirect carrying the account token.
async function requestJSON({ origin, path, method, token, userId, timeout = 10000 }) {
  if (typeof location !== 'undefined' && (location.href !== origin + '/api/status' ||
      document.contentType !== 'application/json')) return { diagnostic: '官网状态页已变更' };
  const allowed = method === 'GET'
    ? path === '/api/status' || path === '/api/user/self' || /^\/api\/user\/checkin\?month=\d{4}-(0[1-9]|1[0-2])$/.test(path)
    : method === 'POST' && path === '/api/user/checkin';
  if (!allowed) return { diagnostic: '请求路径或方法不受支持' };
  const headers = { Accept: 'application/json' };
  if (path !== '/api/status') {
    headers.Authorization = 'Bearer ' + token;
    if (userId) headers['New-API-User'] = userId;
  }
  try {
    const response = await fetch(origin + path, {
      method, headers, redirect: 'error', credentials: 'same-origin', cache: 'no-store', signal: AbortSignal.timeout(timeout),
    });
    const type = (response.headers.get('Content-Type') || '').split(';')[0].trim().toLowerCase();
    if (type !== 'application/json') {
      if (response.body) await response.body.cancel();
      return { status: response.status, html: type === 'text/html' };
    }
    const reader = response.body.getReader(), chunks = [];
    let size = 0;
    for (;;) {
      const { done, value } = await reader.read();
      if (done) break;
      size += value.length;
      if (size > 1024 * 1024) { await reader.cancel(); return { status: response.status }; }
      chunks.push(value);
    }
    const buffer = new Uint8Array(size);
    let offset = 0;
    for (const chunk of chunks) { buffer.set(chunk, offset); offset += chunk.length; }
    try { return { status: response.status, json: JSON.parse(new TextDecoder().decode(buffer)) }; }
    catch { return { status: response.status }; }
  } catch (error) {
    return { networkError: true, timedOut: error?.name === 'TimeoutError' || error?.name === 'AbortError' };
  }
}

function failure(response, stage) {
  const http = response?.status, body = response?.json;
  // Only match server text against known categories. Never persist its contents in account history.
  const description = [body?.message, body?.code, body?.error, body?.error?.message, body?.error?.code,
    body?.error?.type, body?.required_scope, body?.data?.required_scope].filter(s => typeof s === 'string')
    .map(s => s.slice(0, 512)).join(' ');
  let status = 'error', reason;
  if (http === 429 || /rate[_ -]?limit|too many requests|频繁|限流|频率过高/i.test(description)) {
    reason = '请求过于频繁，请稍后查询';
  } else if (http === 408 || http === 504 || response?.timedOut) {
    reason = '请求超时，请稍后查询';
  } else if (http >= 500) {
    reason = '官网服务暂时出错，请稍后查询';
  } else if (/wallet:write/i.test(description)) {
    status = 'manual_required';
    reason = '请在官网检查此个人访问令牌的 wallet:write 钱包写入权限';
  } else if (/insufficient[_ -](scope|permission)|missing[_ -](scope|permission)|权限不足|缺少权限/i.test(description)) {
    status = 'manual_required';
    reason = '个人访问令牌权限不足，请在官网检查授权范围';
  } else if (/captcha|turnstile|人机|验证码/i.test(description) || response?.html) {
    status = 'manual_required';
    reason = '请在官网检查登录或安全验证要求';
  } else if (http === 401 || /未登录|unauthori[sz]ed|invalid[_ -](token|credential)|access token/i.test(description)) {
    status = 'manual_required';
    reason = '请检查个人访问令牌是否有效';
  } else if (http === 403) {
    status = 'manual_required';
    reason = '官网拒绝访问，请检查账号权限';
  } else if (body?.success === false) {
    reason = '官网返回请求失败';
  } else {
    reason = Number.isInteger(http) ? '官网未返回所需数据' : '未收到响应，请稍后查询';
  }
  const details = [Number.isInteger(http) ? 'HTTP ' + http : '', response?.diagnostic || reason].filter(Boolean);
  const outcome = stage === '签到提交' && (!http || http === 408 || http >= 500) ? '未获确认' : '失败';
  return { status, message: `AnyRouter ${stage}${outcome}（${details.join('，')}）。` };
}

function dataOf(response) {
  return response?.status === 200 && response.json?.success === true && response.json.data;
}

function validId(value) {
  return (typeof value === 'string' || Number.isSafeInteger(value)) && /^[1-9][0-9]{0,17}$/.test(String(value));
}

async function accountAction(input, request) {
  const profileResponse = await request('/api/user/self');
  const profile = dataOf(profileResponse);
  if (!validId(profile?.id) || typeof profile.username !== 'string' || !profile.username) return failure(profileResponse, '账号核对');
  const identity = String(profile.id);
  if ((input.userId && identity !== input.userId) || (input.username && profile.username !== input.username)) {
    return { status: 'manual_required', message: '个人访问令牌对应的 AnyRouter 账号与此卡片不符，请核对账号。' };
  }
  const bound = { anyrouter_user_id: identity };
  if (input.mode === 'balance') {
    if (!Number.isFinite(profile.quota)) return { ...bound, status: 'unavailable', message: '官网未返回该账号的余额。' };
    const config = dataOf(await request('/api/status'));
    if (Number.isFinite(config?.quota_per_unit) && config.quota_per_unit > 0 &&
        (config.quota_display_type === 'USD' || (config.quota_display_type == null && config.display_in_currency === true))) {
      return { ...bound, status: 'ok', amount: profile.quota / config.quota_per_unit, unit: 'USD' };
    }
    return { ...bound, status: 'ok', amount: profile.quota, unit: '站内额度' };
  }
  const statusPath = CLAIM + '?month=' + input.day.slice(0, 7);
  const before = await request(statusPath, 'GET', identity);
  const beforeStats = dataOf(before)?.stats;
  const checked = beforeStats?.checked_in_today;
  const recordedReward = stats => Array.isArray(stats?.records)
    ? stats.records.find(row => row?.checkin_date === input.day)?.quota_awarded : null;
  if (checked === true) {
    const reward = recordedReward(beforeStats);
    return { ...bound, status: 'already', message: 'AnyRouter 官网已确认该账号今天签过到。',
      reward: Number.isFinite(reward) && reward >= 0 ? reward : null, reward_unit: '站内原始额度' };
  }
  if (checked !== false) return { ...bound, ...failure(before, '签到状态查询') };
  const configResponse = await request('/api/status');
  const config = dataOf(configResponse);
  if (!config) return { ...bound, ...failure(configResponse, '站点设置查询') };
  if (config.checkin_enabled !== true) {
    return { ...bound, status: 'error', message: '未能确认 AnyRouter 官网已开放签到。' };
  }
  if (config.turnstile_check === true) {
    return { ...bound, status: 'manual_required', message: 'AnyRouter 已开启安全验证，请在官网个人设置中完成签到。' };
  }
  // Read back the day's record even when the submission response is lost. Never resubmit here.
  const submitted = await request(CLAIM, 'POST', identity);
  const award = dataOf(submitted)?.quota_awarded;
  const after = await request(statusPath, 'GET', identity);
  const stats = dataOf(after)?.stats;
  if (stats?.checked_in_today === true) {
    const credited = recordedReward(stats) ?? award;
    return { ...bound, status: Number.isFinite(award) && award >= 0 ? 'success' : 'already',
      message: 'AnyRouter 官网已确认该账号今日签到。',
      reward: Number.isFinite(credited) && credited >= 0 ? credited : null, reward_unit: '站内原始额度' };
  }
  const readback = stats?.checked_in_today === false ? '官网复查显示该账号今天尚未签到。'
    : failure(after, '提交后的记录查询').message;
  if (submitted?.status === 200 && submitted.json?.success === true) {
    return { ...bound, status: 'unverified', message: '官网已接受签到请求。' + readback + '请稍后查询。' };
  }
  const problem = failure(submitted, '签到提交');
  const explicitRejection = submitted?.status < 500 && submitted.status !== 408 &&
    (submitted.status >= 400 || submitted.json?.success === false);
  const outcome = problem.status === 'manual_required' || (explicitRejection && stats?.checked_in_today === false)
    ? problem.status : 'unverified';
  return { ...bound, status: outcome, message: problem.message + readback };
}

// Chrome renders JSON documents inside a PRE element. Keep account requests within this exact document.
function readStatusDocument(origin) {
  if (location.href !== origin + '/api/status' || document.contentType !== 'application/json') return false;
  try {
    const raw = document.querySelector('pre')?.textContent || document.body?.innerText;
    if (!raw || raw.length > 1024 * 1024) return false;
    const payload = JSON.parse(raw);
    if (payload?.success !== true || typeof payload.data?.checkin_enabled !== 'boolean') return false;
    const { checkin_enabled, turnstile_check, quota_per_unit, quota_display_type, display_in_currency } = payload.data;
    return { checkin_enabled, turnstile_check, quota_per_unit, quota_display_type, display_in_currency };
  } catch { return false; }
}

async function prepareStatus(page) {
  const deadline = Date.now() + 90000;
  const remaining = max => Math.max(1, Math.min(max, deadline - Date.now()));
  let diagnostic;
  for (let attempt = 0; attempt < 2 && Date.now() < deadline; attempt++) {
    try {
      diagnostic = '官网公开状态页加载失败';
      await page.goto(ORIGIN + '/api/status', { waitUntil: 'commit', timeout: remaining(25000) });
      diagnostic = '未能确认官网公开状态';
      const handle = await page.waitForFunction(readStatusDocument, ORIGIN, { timeout: remaining(30000) });
      try {
        const data = await handle.jsonValue();
        if (page.url() === ORIGIN + '/api/status' && typeof data?.checkin_enabled === 'boolean') {
          return { status: 200, json: { success: true, data } };
        }
      } finally { await handle.dispose(); }
    } catch {
      if (page.isClosed()) return { diagnostic: '浏览器窗口已关闭' };
    }
    if (page.url() !== 'about:blank' && new URL(page.url()).origin !== ORIGIN) return { status: 403, diagnostic: '公开状态页已离开官网' };
    const html = await page.evaluate(() => document.contentType === 'text/html').catch(() => false);
    if (html && await needsHuman(page).catch(() => false)) return { status: 403, diagnostic: '官网公开状态页要求人工验证' };
  }
  return { diagnostic };
}

async function run(input) {
  const token = typeof input?.token === 'string' ? input.token.trim().replace(/^Bearer\s+/i, '') : '';
  if (!/^[\x21-\x7e]{1,4096}$/.test(token) || !['checkin', 'balance'].includes(input?.mode) ||
      (input.userId && !validId(input.userId)) || (input.mode === 'checkin' && !/^\d{4}-\d\d-\d\d$/.test(input.day))) {
    return { status: 'manual_required', message: '请检查 AnyRouter 个人访问令牌和账号设置。' };
  }
  let browser, page, stage = '读取官网公开状态', writeAttempted = false;
  try {
    let claimAuthorized = false;
    let config = await requestJSON({ origin: ORIGIN, path: '/api/status', method: 'GET', timeout: 4500 });
    if (typeof dataOf(config)?.checkin_enabled !== 'boolean') {
      if (config.json || config.status === 401 || config.status === 403) return failure(config, stage);
      stage = '启动 Chrome';
      const chromium = loadChromium(), executablePath = chromeExecutable();
      if (!chromium || !executablePath) return failure({ diagnostic: '未找到 Chrome 或 Playwright' }, stage);
      browser = await chromium.launch({ executablePath, headless: true, timeout: 30000 });
      stage = '准备隔离的浏览器会话';
      const context = await browser.newContext({ locale: 'zh-CN', serviceWorkers: 'block' });
      page = await context.newPage();
      await restrictNetwork(context, page, ORIGIN);
      await context.route('**/*', route => {
        const req = route.request();
        if (!['GET', 'HEAD', 'OPTIONS'].includes(req.method())) {
          if (req.method() === 'POST' && req.url() === ORIGIN + CLAIM && claimAuthorized) claimAuthorized = false;
          else return route.abort();
        }
        return route.fallback();
      });
      stage = '读取官网公开状态';
      config = await prepareStatus(page);
      if (typeof dataOf(config)?.checkin_enabled !== 'boolean') return failure(config, stage);
    }
    const request = async (path, method = 'GET', userId = input.userId) => {
      if (path === '/api/status' && method === 'GET') return config;
      stage = path === '/api/user/self' ? '账号核对' : method === 'POST' ? '签到提交' : '签到状态查询';
      if (page && (page.url() !== ORIGIN + '/api/status' || !(await page.evaluate(readStatusDocument, ORIGIN)))) {
        return { diagnostic: '官网公开状态页已变更' };
      }
      const args = { origin: ORIGIN, path, method, token, userId, timeout: 35000 };
      const send = () => page ? page.evaluate(requestJSON, args).catch(() => ({ networkError: true })) : requestJSON(args);
      if (method === 'POST') {
        writeAttempted = true;
        claimAuthorized = true;
        try { return await send(); }
        finally { claimAuthorized = false; }
      }
      const response = await send();
      return response.networkError || response.status >= 500 ? send() : response;
    };
    return await accountAction(input, request);
  } catch {
    return { status: writeAttempted ? 'unverified' : 'error',
      message: `AnyRouter ${stage}失败。` + (writeAttempted ? '已尝试提交签到，请稍后查询今日记录。' : '请稍后重试。') };
  } finally {
    if (browser) await browser.close().catch(() => {});
  }
}

if (require.main === module) {
  delete process.env.DEBUG;
  delete process.env.PWDEBUG;
  (async () => {
    let raw = '';
    process.stdin.setEncoding('utf8');
    for await (const chunk of process.stdin) {
      raw += chunk;
      if (raw.length > 16384) throw new Error();
    }
    return run(JSON.parse(raw));
  })().catch(() => ({ status: 'error', message: '未能通过官网读取 AnyRouter 账号，请检查网络及本机 Chrome。' }))
    .then(result => console.log(JSON.stringify(result)));
}

module.exports = { accountAction, requestJSON, prepareStatus, readStatusDocument };
