'use strict';

const assert = require('node:assert/strict');
const os = require('node:os');
const path = require('node:path');
const test = require('node:test');

const origin = 'http://127.0.0.1:19876';
const web = path.join(__dirname, '../web');
let browser;

test.before(async () => {
  let chromium;
  try { ({ chromium } = require('playwright')); } catch {
    ({ chromium } = require(path.join(os.homedir(), '.cache', 'codex-runtimes', 'codex-primary-runtime',
      'dependencies', 'node', 'node_modules', 'playwright')));
  }
  browser = await chromium.launch({ channel: 'chrome', headless: true });
});
test.after(() => browser?.close());

function deferred() {
  let resolve;
  const promise = new Promise(done => { resolve = done; });
  return { promise, resolve };
}

async function dashboard(t, handlers = {}) {
  const page = await browser.newPage();
  t.after(() => page.close());
  page.setDefaultTimeout(5000);
  await page.route(origin + '/**', async route => {
    const pathname = new URL(route.request().url()).pathname;
    if (Object.hasOwn(handlers, pathname)) {
      await route.fulfill({ json: await handlers[pathname](route.request()) });
    } else if (['/', '/app.js', '/model-checks.js', '/model-batch.js', '/model-checks.css', '/style.css', '/appearance.css', '/filters.css', '/scenery.svg', '/courier.svg',
      '/codex.png', '/antigravity.svg'].includes(pathname)) {
      await route.fulfill({ path: path.join(web, pathname === '/' ? 'index.html' : pathname.slice(1)) });
    } else {
      await route.fulfill({ json: {} });
    }
  });
  await page.goto(origin + '/#token=fixture');
  await page.locator('#connection:not(.connecting):not(.error)').waitFor();
  return page;
}

test('model prices show effective rates, configured models, source details and exact custom overrides', async t => {
  const carbon = { input: 4, cached_input: .2, output: 20 };
  const config = {
    providers: [{ id: 'one', client: 'codex', name: 'One', model: 'gpt-6.3-astra', extra_models: ['gemini-4-neon1'] }],
    settings: { model_prices: { 'special': { input: 0, cached_input: .4, output: 3 } } },
    summary: { by_model: { 'gemini-4-carbon-high': { requests: 12 }, 'codex-auto-review': { requests: 5 } } },
    official_prices: {
      verified: '2026-12-15', aliases: { 'gemini-4-carbon-high': 'gemini-4-carbon' },
      models: {
        'gemini-4-carbon': { vendor: 'Google', short: carbon, source: 'https://example.test/carbon',
          previous_rates: { input: 2, cached_input: .1, output: 10 }, effective: '2026-12-01' },
        'gpt-6.3-astra': { vendor: 'OpenAI', source: 'https://example.test/astra',
          short: { input: 8, cached_input: .4, output: 40, write_30m: 10, write_12h: 20 } },
      },
      agentrouter: { 'gemini-4-neon1': { input: 1, cached_input: null, output: 1 } },
      agentrouter_source: 'https://example.test/groups',
      auto_review: { source: 'https://example.test/review', note: '未公布独立 API 单价' },
    },
  };
  const page = await dashboard(t, { '/api/state': () => config });
  await page.locator('#manage-appearance').click();
  const item = id => page.locator('#price-list [data-model="' + id + '"]');
  const alias = item('gemini-4-carbon-high');
  assert.match(await alias.locator('summary').textContent(), /折算\$4\.00\$0\.20\$20\.00/);
  assert.equal(await alias.locator('.price-details').isVisible(), false);
  await alias.locator('summary').click();
  assert.match(await alias.locator('.price-details').innerText(), /2026-12-01 之前.*\$2\.00/);
  assert.equal(await alias.locator('a').getAttribute('href'), 'https://example.test/carbon');
  assert.match(await item('special').locator('summary').textContent(), /自定义\$0\.00/);
  assert.match(await item('codex-auto-review').innerText(), /ChatGPT 登录免费/);
  assert.match(await item('gemini-4-neon1').innerText(), /分组参考.*\$1\.00.*—.*\$1\.00/s);
  assert.equal(await item('gpt-6.3-astra').isVisible(), true);
  assert.equal(await item('gemini-4-carbon').isVisible(), false);
  await page.locator('#price-search').fill('CARBON');
  assert.equal(await item('gemini-4-carbon').isVisible(), true);
  assert.equal(await item('gpt-6.3-astra').count(), 0);
  await page.getByRole('button', { name: '自定义 gemini-4-carbon-high 单价' }).click();
  assert.equal(await page.locator('#modal [name=model]').inputValue(), 'gemini-4-carbon-high');
});

test('appearance waits for saved client choices before allowing a theme change', async t => {
  const pending = deferred();
  let loaded = false;
  const page = await dashboard(t, {
    '/api/state': () => loaded ? pending.promise : {},
  });
  loaded = true;
  await page.reload();
  await page.locator('#manage-appearance').click();
  assert.equal(await page.locator('[data-choice=orange]').isDisabled(), true);
  assert.equal(await page.locator('#client-options input[name=codex]').isDisabled(), true);
  pending.resolve({ settings: { appearance: { theme: 'night', clients: { codex: false } } } });
  await page.locator('html[data-theme=night]').waitFor();
  assert.equal(await page.locator('[data-choice=orange]').isEnabled(), true);
  assert.equal(await page.locator('#client-options input[name=codex]').isChecked(), false);
});

async function assertMcpClients(page, expected) {
  await page.locator('nav [data-page=subagents]').click();
  await page.locator('#sa-mcp-tab').click();
  const titles = page.locator('#sa-mcp-clients h2');
  await titles.first().waitFor();
  assert.deepEqual(await titles.allTextContents(), expected);
}

test('appearance saves each theme and restores it on reload without resetting client choices', async t => {
  let appearance = { theme: 'sky', clients: { codex_cli: false, devin: true } };
  const page = await dashboard(t, {
    '/api/state': () => ({ settings: { appearance } }),
    '/api/settings/save': req => {
      appearance = req.postDataJSON().appearance;
      return { appearance };
    },
  });
  for (const theme of ['night', 'orange', 'sky']) {
    await page.locator('#manage-appearance').click();
    await page.locator(`#theme-options [data-choice=${theme}]`).click();
    await page.locator('#appearance-status').filter({ hasText: '已保存' }).waitFor();
    assert.equal(await page.locator('html').getAttribute('data-theme'), theme);
    assert.deepEqual(appearance, { theme, clients: { codex_cli: false, devin: true } });
    await page.reload();
    await page.locator('#connection:not(.connecting):not(.error)').waitFor();
    assert.equal(await page.locator('html').getAttribute('data-theme'), theme);
    assert.equal(await page.locator('#theme-options [aria-pressed=true]').getAttribute('data-choice'), theme);
    assert.equal(await page.locator('#overview-clients [data-client=codex_cli]').count(), 0);
    assert.equal(await page.locator('#overview-clients [data-client=devin]').count(), 0);
    assert.equal(await page.locator('nav [data-page=devin], #client-options input[name=devin]').count(), 0);
    assert.equal(await page.evaluate(() => window.AgentSwitchDesktop.navigate('devin')), false);
  }
  await assertMcpClients(page, ['Codex App', 'Antigravity App', 'Antigravity CLI']);
});

test('research pipeline stays under Subagent across all themes and overview shortcuts', async t => {
  let theme = 'sky';
  const page = await dashboard(t, {
    '/api/state': () => ({ settings: { appearance: { theme } } }),
    '/api/subagents/state': () => ({ pool: [], runs: [], research_pipelines: { pipelines: [] } }),
  });
  await page.setViewportSize({ width: 960, height: 640 });
  const parent = page.locator('nav > [data-page=subagents]');
  const checkPipeline = async () => {
    await page.locator('#sa-pipeline-pane').waitFor();
    assert.equal(await page.locator('#sa-pipeline-tab').getAttribute('aria-selected'), 'true');
    assert.equal(await page.locator('nav .active[aria-current=page]').getAttribute('data-page'), 'subagents');
  };
  for (theme of ['sky', 'night', 'orange']) {
    await page.reload();
    await page.locator(`html[data-theme=${theme}]`).waitFor();
    assert.equal(await page.locator('nav [data-page=pipeline]').count(), 0);
    await parent.click();
    await page.locator('#sa-monitor-pane').waitFor();
    await page.locator('#sa-pipeline-tab').click();
    await checkPipeline();
    await page.locator('nav [data-page=overview]').click();
    await page.locator('#overview-pipeline-link').click();
    await checkPipeline();
  }
});

test('appearance independently toggles App and CLI, ignores configured Devin and recovers all hidden clients', async t => {
  let appearance = { theme: 'sky', clients: {} };
  const mcp = { devin: { configured: true, state: 'connected' } };
  const page = await dashboard(t, {
    '/api/state': () => ({ settings: { appearance }, subagent_mcp: mcp }),
    '/api/settings/save': req => {
      appearance = req.postDataJSON().appearance;
      return { appearance };
    },
    '/api/subagents/state': () => ({ pool: [], runs: [], mcp }),
  });
  const cards = () => page.locator('#overview-clients [data-client]').evaluateAll(nodes => nodes.map(n => n.dataset.client));
  const toggle = async key => {
    await page.locator(`#client-options label:has(input[name=${key}])`).click();
    await page.locator('#appearance-status').filter({ hasText: '已保存' }).waitFor();
  };
  const keys = ['codex', 'codex_cli', 'antigravity', 'antigravity_cli', 'claude', 'dsh'];
  assert.deepEqual(await cards(), keys);
  await page.locator('nav [data-page=subagents]').click();
  const orchestrators = page.locator('#sa-roster-orchestrators .sa-orch-name');
  await orchestrators.first().waitFor({ state: 'attached' });
  assert.deepEqual(await orchestrators.allTextContents(), ['Codex', 'Antigravity']);
  await page.locator('nav [data-page=overview]').click();
  assert.equal(await page.locator('nav [data-page=devin], #client-options input[name=devin]').count(), 0);
  assert.equal(await page.evaluate(() => window.AgentSwitchDesktop.navigate('devin')), false);
  await page.locator('#manage-appearance').click();
  await toggle('codex');
  assert.deepEqual(await cards(), keys.slice(1));
  assert.equal(await page.evaluate(() => window.AgentSwitchDesktop.navigate('codex')), false);
  assert.equal(await page.locator('nav [data-page=codex]').isHidden(), true);
  assert.equal(await page.locator('nav [data-page=codex-cli]').isVisible(), true);
  await assertMcpClients(page, ['Codex CLI', 'Antigravity App', 'Antigravity CLI']);
  await page.locator('nav [data-page=settings]').click();
  for (const key of keys.slice(1)) await toggle(key);
  assert.deepEqual(appearance.clients, Object.fromEntries(keys.map(key => [key, false])));
  await page.reload();
  await page.locator('nav [data-page=subagents]').click();
  await page.locator('#sa-mcp-tab').click();
  await page.locator('#sa-mcp-clients').getByRole('button', { name: '管理客户端显示' }).click();
  await page.locator('#client-options').waitFor();
  await page.locator('nav [data-page=overview]').click();
  await page.locator('#overview-clients').getByRole('button', { name: '选择要显示的客户端' }).click();
  assert.equal(await page.locator('#nav-clients').isHidden(), true);
  await toggle('codex');
  assert.deepEqual(await cards(), ['codex']);
  assert.equal(await page.locator('nav [data-page=codex]').isVisible(), true);
  assert.equal(await page.locator('nav [data-page=codex-cli]').isHidden(), true);
});

for (const closeToTray of [true, false]) {
  test(`desktop help opens on hover and focus and closes on Escape (close_to_tray=${closeToTray})`, async t => {
    const page = await dashboard(t);
    await page.locator('nav [data-page=settings]').click();
    const panel = page.locator('#desktop-panel');
    assert.equal(await panel.isHidden(), true);
    await page.evaluate(close_to_tray => {
      window.pywebview = { api: { desktop_info: async () => ({ desktop: true, close_to_tray }) } };
      window.dispatchEvent(new Event('pywebviewready'));
    }, closeToTray);
    await panel.waitFor();
    assert.doesNotMatch(await panel.innerText(), /自动签到|宽带重拨|隐藏到托盘|关闭窗口会退出程序/);
    const help = panel.locator('.help-button').first();
    const tip = page.locator('#help-popover');
    const description = closeToTray ? /隐藏到系统托盘/ : /关闭窗口会退出程序/;
    assert.equal(await tip.isHidden(), true);
    await help.hover();
    await tip.waitFor();
    assert.equal(await tip.evaluate(node => node.hidden), false);
    assert.match(await tip.innerText(), description);
    await page.mouse.move(0, 0);
    await tip.waitFor({ state: 'hidden' });
    await help.focus();
    await tip.waitFor();
    assert.match(await tip.innerText(), description);
    await page.keyboard.press('Escape');
    await tip.waitFor({ state: 'hidden' });
    assert.equal(await tip.evaluate(node => node.hidden), true);
  });
}

test('appearance restores the previous theme and client visibility after a rejected save', async t => {
  const pending = deferred();
  const page = await dashboard(t, {
    '/api/state': () => ({ settings: { appearance: { theme: 'sky', clients: { codex: false } } } }),
    '/api/settings/save': () => pending.promise,
  });
  await page.locator('#manage-appearance').click();
  await page.locator('[data-choice=night]').click();
  assert.equal(await page.locator('html').getAttribute('data-theme'), 'night');
  assert.equal(await page.locator('#client-options input[name=codex]').isDisabled(), true);
  pending.resolve({ error: '测试保存失败' });
  await page.locator('#appearance-status').filter({ hasText: '保存失败' }).waitFor();
  assert.equal(await page.locator('html').getAttribute('data-theme'), 'sky');
  assert.equal(await page.locator('[data-choice=sky]').getAttribute('aria-pressed'), 'true');
  await page.locator('#client-options label:has(input[name=codex])').click();
  await page.locator('#toast-region .toast.error').filter({ hasText: '测试保存失败' }).nth(1).waitFor();
  assert.equal(await page.locator('#client-options input[name=codex]').isChecked(), false);
  assert.equal(await page.locator('nav [data-page=codex]').isHidden(), true);
  assert.equal(await page.locator('#overview-clients [data-client=codex]').count(), 0);
});

test('Antigravity CLI switches independently with automatic terminal setup and no manual toggle', async t => {
  const providers = ['a', 'b'].map((id, i) => ({
    id, name: 'AG ' + id, client: 'antigravity', base_url: 'https://relay.example',
    model: 'model-' + id, protocol: i ? 'gemini' : 'openai', has_key: true,
  }));
  const desktop = { gateway: { mode: 'provider', configured: true, provider_id: 'b' } };
  const cli = { mode: 'official', configured: true, installed: true, shim: { enabled: true, in_user_path: true } };
  const settings = { antigravity_proxy_enabled: false };
  const calls = [];
  const page = await dashboard(t, {
    '/api/state': () => ({ providers, antigravity: { desktop }, antigravity_cli: cli, settings }),
    '/api/antigravity-cli/switch': req => {
      const body = req.postDataJSON();
      calls.push(body);
      cli.mode = body.mode;
      cli.provider_id = body.provider_id;
      return { message: 'saved' };
    },
    '/api/antigravity-cli/launch': req => {
      calls.push(req.postDataJSON());
      return { message: 'launched' };
    },
    '/api/settings/save': req => {
      Object.assign(settings, req.postDataJSON());
      return { settings, message: 'saved' };
    },
  });
  await page.locator('nav [data-page=antigravity-cli]').click();
  const pane = page.locator('#page-antigravity-cli');
  const submit = page.locator('#modal button[type=submit]');
  assert.equal(await pane.locator('.provider-card').count(), 2);
  assert.equal(await pane.locator('#antigravity-cli-route').inputValue(), 'proxy');
  assert.deepEqual(await pane.locator('#antigravity-cli-controls button').allTextContents(), ['恢复官方连接']);
  assert.equal(await pane.locator('#antigravity-cli-warnings').textContent(), '');
  assert.match(await pane.locator('[data-row-id=b] .switch-row-badge').textContent(), /App 使用中/);
  await pane.locator('[data-row-id=a] .switch-enable').click();
  assert.match(await page.locator('#modal').innerText(), /新终端输入 agy.*App 连接保持不变/);
  await submit.click();
  await pane.locator('[data-row-id=a].is-active').waitFor();
  assert.deepEqual(calls, [{ mode: 'provider', provider_id: 'a' }]);
  assert.equal(await page.locator('#agy-providers .is-active').getAttribute('data-row-id'), 'b');
  assert.equal(await pane.getByRole('button', { name: /接管/ }).count(), 0);
  await pane.getByRole('button', { name: '启动 agy ↗' }).click();
  assert.equal(await page.locator('#modal [name=effort]').inputValue(), '');
  await page.locator('#modal [name=effort]').selectOption('medium');
  await submit.click();
  await page.locator('#modal').waitFor({ state: 'hidden' });
  assert.deepEqual(calls.at(-1), { executable: '', effort: 'medium' });
  await pane.getByRole('button', { name: '恢复官方连接' }).click();
  await submit.click();
  await pane.locator('.is-active').waitFor({ state: 'detached' });
  assert.deepEqual(calls.at(-1), { mode: 'official' });
  assert.equal(await page.locator('#agy-providers .is-active').getAttribute('data-row-id'), 'b');
  await pane.locator('#antigravity-cli-route').selectOption('direct');
  await page.waitForFunction(() => !document.querySelector('#antigravity-cli-route').disabled);
  assert.deepEqual(settings, { antigravity_proxy_enabled: false, antigravity_cli_proxy_enabled: false });
});

test('Antigravity CLI reports terminal setup issues while keeping direct launch available', async t => {
  const cli = { mode: 'official', installed: true, shim: { enabled: false, error: '未覆盖原有 agy.cmd' } };
  const page = await dashboard(t, { '/api/state': () => ({ antigravity_cli: cli }) });
  await page.locator('nav [data-page=antigravity-cli]').click();
  const pane = page.locator('#page-antigravity-cli');
  assert.match(await pane.locator('#antigravity-cli-warnings').innerText(), /未覆盖原有 agy.cmd/);
  assert.equal(await pane.getByRole('button', { name: /接管/ }).count(), 0);
  assert.ok(await pane.getByRole('button', { name: '启动 agy ↗' }).isEnabled());
});

test('Claude and DeepSeek Harness create, edit and switch providers before installation', async t => {
  const config = { providers: [], settings: {}, claude: { installed: false }, dsh: { installed: false } };
  const saved = [];
  const routes = client => req => {
    const body = req.postDataJSON();
    Object.assign(config[client], { mode: body.mode, provider_id: body.provider_id, configured: true });
    return { message: 'switched' };
  };
  const page = await dashboard(t, {
    '/api/state': () => config, '/api/claude/switch': routes('claude'), '/api/dsh/switch': routes('dsh'),
    '/api/providers/save': req => {
      const body = req.postDataJSON();
      saved.push(body);
      const { api_key, ...meta } = body;
      config.providers.push({ ...meta, id: body.client + '-1', has_key: true });
      return { message: 'saved' };
    },
  });
  for (const key of ['claude', 'dsh']) {
    await page.locator('nav [data-page=' + key + ']').click();
    const pane = page.locator('#page-' + key);
    await pane.locator('.empty .button').click();
    const modal = page.locator('#modal');
    assert.equal(await modal.locator('[name=aggregate_input]').count(), 0);
    const opts = await modal.locator('[name=protocol] option').evaluateAll(nodes => nodes.map(n => n.value));
    assert.deepEqual(opts, key === 'claude' ? ['anthropic', 'openai'] : ['openai', 'responses', 'anthropic']);
    if (key === 'claude') {
      await modal.locator('[name=auth_type]').selectOption('api_key');
      await modal.getByText('按模型系列指定 ID（可选）').click();
      await modal.locator('[name=alias_sonnet]').fill('sonnet-variant');
    } else {
      await modal.locator('[name=protocol]').selectOption('responses');
    }
    await modal.locator('[name=name]').fill(key + ' gateway');
    await modal.locator('[name=base_url]').fill('https://relay.example');
    await modal.locator('[name=api_key]').fill('temporary-fixture');
    await modal.locator('.provider-model-row input[type=text]').fill(key + '-model');
    await modal.locator('button[type=submit]').click();
    await pane.locator('.switch-enable').click();
    await modal.locator('button[type=submit]').click();
    await pane.locator('.provider-card.is-active').waitFor();
    assert.equal(await pane.locator('.provider-card').count(), 1);
    assert.equal(config[key].provider_id, key + '-1');
    await pane.locator('.switch-edit').click();
    assert.equal(await modal.locator('[name=api_key]').inputValue(), '');
    if (key === 'claude') assert.equal(await modal.locator('[name=alias_sonnet]').inputValue(), 'sonnet-variant');
    await modal.locator('#modal-close').click();
    await pane.getByRole('button', { name: '恢复官方连接' }).click();
    await modal.locator('button[type=submit]').click();
    await pane.locator('.provider-card.is-active').waitFor({ state: 'detached' });
    assert.equal(config[key].mode, 'official');
  }
  assert.deepEqual(saved[0].model_aliases, { sonnet: 'sonnet-variant' });
  assert.equal(saved[0].protocol, 'anthropic');
  assert.equal(saved[0].auth_type, 'api_key');
  assert.equal(saved[1].protocol, 'responses');
});

test('Claude OpenAI providers always use the local relay while Anthropic can stay direct', async t => {
  const config = { settings: { claude_proxy_enabled: false }, providers: [] };
  const page = await dashboard(t, {
    '/api/state': () => config,
    '/api/providers/save': req => {
      const { api_key, ...provider } = req.postDataJSON();
      config.providers = [{ ...provider, id: 'relay', has_key: true }];
      return {};
    },
    '/api/claude/switch': req => {
      config.claude = { ...req.postDataJSON(), configured: true, proxy_enabled: true };
      return { message: 'switched' };
    },
  });
  await page.locator('nav [data-page=claude]').click();
  const pane = page.locator('#page-claude');
  const modal = page.locator('#modal');
  const protocol = modal.locator('[name=protocol]');
  const auth = modal.locator('[name=auth_type]');
  const key = modal.locator('[name=api_key]');
  await pane.locator('.empty .button').click();
  await auth.selectOption('api_key');
  await protocol.selectOption('openai');
  assert.ok(await auth.isHidden());
  assert.ok(await auth.isDisabled());
  assert.match(await modal.innerText(), /Bearer Token.*本地转发/);
  assert.match(await modal.locator('[name=base_url]').getAttribute('placeholder'), /\/v1$/);
  await modal.locator('[name=name]').fill('OpenAI relay');
  await modal.locator('[name=base_url]').fill('https://relay.example/v1');
  await key.fill('temporary-fixture');
  await modal.locator('.provider-model-row input[type=text]').fill('relay-model');
  await modal.locator('button[type=submit]').click();
  await pane.locator('.switch-enable').click();
  assert.equal(config.providers[0].protocol, 'openai');
  assert.equal(config.providers[0].auth_type, 'auth_token');
  assert.match(await modal.innerText(), /本地转发.*OpenAI Chat Completions/);
  assert.doesNotMatch(await modal.innerText(), /直连/);
  await modal.locator('button[type=submit]').click();
  await pane.locator('.provider-card.is-active').waitFor();
  assert.match(await pane.locator('#claude-status').innerText(), /本地转发/);
  assert.equal(await pane.locator('#claude-route').inputValue(), 'direct');
  await pane.locator('.switch-edit').click();
  assert.equal(await protocol.inputValue(), 'openai');
  assert.ok(await auth.isHidden());
  assert.equal(await key.inputValue(), '');
  assert.equal(await key.evaluate(node => node.required), false);
  await protocol.selectOption('anthropic');
  assert.ok(await auth.isVisible());
  assert.equal(await key.evaluate(node => node.required), true);
});

test('orange provider selection only changes the inspector, night trend reads local usage', async t => {
  const providers = ['alpha', 'beta'].map(id => ({
    id, name: id, base_url: 'https://' + id + '.example/v1', client: 'codex', protocol: 'openai', model: id + '-model',
  }));
  let theme = 'orange', switches = 0;
  const page = await dashboard(t, {
    '/api/state': () => ({ settings: { appearance: { theme, clients: {} } }, providers, codex: { active: 'alpha' } }),
    '/api/codex/switch': () => { ++switches; return {}; },
    '/api/usage/events': () => ({ events: [], trend: { unit: 'day', known_fields: 1, buckets: [
      { period: '2026-12-12', input_tokens: 15, output_tokens: 0, input_reports: 1, output_reports: 0, partial: 1, requests: 1 },
    ] } }),
  });
  await page.locator('#nav-clients .nav-trigger').click();
  await page.locator('nav [data-page=codex]').click();
  await page.locator('#codex-providers .provider-choice[data-provider=beta]').click();
  assert.equal(await page.locator('#codex-providers .provider-inspector .provider-card').getAttribute('data-row-id'), 'beta');
  assert.equal(await page.locator('#codex-providers .provider-choice.is-active').getAttribute('data-provider'), 'alpha');
  assert.equal(switches, 0);
  theme = 'night';
  await page.reload();
  const hit = page.locator('#night-trend rect[tabindex]');
  await hit.focus();
  assert.match(await page.locator('.night-readout').textContent(), /输入 15.*输出 未记录.*已知合计 15/);
});

test('one shared usage filter preserves drafts, page snapshots and the exported page', async t => {
  const requests = [];
  const page = await dashboard(t, {
    '/api/state': () => ({ summary: { filter_options: {
      models: ['alpha', 'beta', 'gamma'], providers: { first: 'id:Lab', second: 'Cloud' },
    } } }),
    '/api/usage/events': req => {
      const params = new URL(req.url()).searchParams;
      requests.push(params);
      const current = Number(params.get('page') || 1);
      return { page: current, pages: 2, through: 84, total: 2, summary: { requests: 2 },
        events: [{ id: current, request_model: current === 1 ? 'alpha' : 'beta',
          provider_name: 'id:Lab', source: 'proxy', status: 'success', request_id: 'row-' + current }] };
    },
  });
  const trigger = page.locator('#usage-filter-button');
  const modal = page.locator('#modal');
  const apply = () => modal.getByRole('button', { name: '应用筛选' }).click();
  await page.evaluate(() => window.AgentSwitchDesktop.navigate('usage'));
  await page.locator('#usage-events tbody tr').waitFor();
  assert.equal(await page.locator('#usage-time-controls button').count(), 1);
  await trigger.click();
  await modal.getByLabel('搜索模型').fill('ALP');
  assert.equal(await modal.locator('#usage-model input[type=checkbox]:visible').count(), 1);
  await modal.getByRole('checkbox', { name: 'alpha' }).check();
  await modal.getByLabel('搜索模型').fill('bet');
  await modal.getByRole('checkbox', { name: 'beta' }).check();
  await modal.getByLabel('搜索供应商').fill('lab');
  await modal.getByRole('checkbox', { name: 'id:Lab' }).check();
  await modal.getByRole('checkbox', { name: '本地转发' }).check();
  await modal.getByRole('checkbox', { name: '成功' }).check();
  assert.equal(requests.some(params => params.has('model')), false);
  await apply();
  await page.locator('#usage-events tbody tr').waitFor();
  const applied = requests.at(-1);
  assert.deepEqual(applied.getAll('model'), ['alpha', 'beta']);
  assert.equal(applied.get('provider'), 'name:id:Lab');
  assert.equal(applied.get('source'), 'proxy');
  assert.equal(applied.get('status'), 'success');
  assert.equal(await page.locator('#usage-filter-count').textContent(), '5');
  await trigger.click();
  await modal.getByRole('button', { name: '清空全部' }).click();
  await page.keyboard.press('Escape');
  assert.equal(await page.locator('#usage-filter-count').textContent(), '5');
  await page.locator('#usage-next').click();
  await page.locator('#usage-events tbody tr').filter({ hasText: 'beta' }).waitFor();
  const second = requests.at(-1);
  for (const key of ['model', 'provider', 'source', 'status', 'from', 'to', 'trend_zone']) {
    assert.deepEqual(second.getAll(key), applied.getAll(key));
  }
  assert.equal(second.get('through'), '84');
  const [csv] = await Promise.all([page.waitForEvent('download'), page.locator('#usage-export-button').click()]);
  const stream = await csv.createReadStream();
  let text = '';
  for await (const chunk of stream) text += chunk.toString('utf8');
  assert.match(text, /row-2/);
  assert.doesNotMatch(text, /row-1/);
  await trigger.click();
  await modal.getByRole('button', { name: '清空全部' }).click();
  await modal.getByRole('checkbox', { name: '本地转发' }).check();
  await apply();
  await page.locator('#usage-events tbody tr').waitFor();
  assert.equal(requests.at(-1).get('page'), '1');
  assert.equal(requests.at(-1).has('through'), false);
  await page.locator('#usage-period').selectOption('all');
  await page.locator('#usage-events tbody tr').waitFor();
  const overview = page.waitForRequest(req => new URL(req.url()).searchParams.get('size') === '5');
  await page.evaluate(() => window.AgentSwitchDesktop.navigate('overview'));
  const params = new URL((await overview).url()).searchParams;
  assert.equal(params.get('source'), 'proxy');
  assert.equal(params.has('from'), false);
  assert.equal(params.has('model'), false);
  assert.equal(await page.locator('#page-overview #usage-filter-button').count(), 1);
});

test('Network shortcut exposes redial state and manual diagnostics preserve edits without dialing', async t => {
  const monitor = {
    enabled: true, interval_seconds: 60, profile: '', profiles: ['校园宽带'], target: '校园宽带',
    state: 'offline', attempts: 2, message: '互联网尚未恢复，等待下次重拨。',
    next_check_at: new Date(Date.now() + 55000).toISOString(),
    retry_not_before: new Date(Date.now() + 115000).toISOString(),
  };
  const writes = [];
  const page = await dashboard(t, {
    '/api/state': () => ({ network_monitor: monitor }),
    '/api/network-monitor': () => monitor,
    '/api/network-monitor/probe': req => {
      writes.push(req.postDataJSON());
      return { result: 'portal', checked_at: new Date().toISOString() };
    },
    '/api/network-monitor/settings': req => {
      writes.push(req.postDataJSON());
      return { ...monitor, ...req.postDataJSON(), state: 'disabled', attempts: 0 };
    },
  });
  const shortcut = page.locator('#network-monitor-shortcut');
  assert.match(await shortcut.textContent(), /外网断开/);
  await shortcut.click();
  await page.locator('#network-monitor-controls:enabled').waitFor();
  assert.equal(await page.locator('#network-monitor-target').textContent(), '校园宽带');
  assert.match(await page.locator('#network-monitor-retry').textContent(), /2 次.*最早重试/);
  const form = page.locator('#network-monitor-form');
  await form.locator('[name=interval_seconds]').fill('37');
  await form.locator('[name=profile]').selectOption('校园宽带');
  await page.locator('#network-monitor-probe').click();
  await page.locator('#network-monitor-probe-result').getByText(/网页认证/).waitFor();
  assert.deepEqual(writes, [{}]);
  monitor.profiles.push('备用宽带');
  await page.locator('#network-monitor-reload').click();
  await form.locator('option[value=备用宽带]').waitFor({ state: 'attached' });
  assert.equal(await form.locator('[name=interval_seconds]').inputValue(), '37');
  assert.equal(await form.locator('[name=profile]').inputValue(), '校园宽带');
  await form.locator('[name=enabled]').uncheck();
  await form.locator('[type=submit]').click();
  await page.locator('#network-monitor-state').filter({ hasText: '已关闭' }).waitFor();
  assert.deepEqual(writes, [{}, { enabled: false, interval_seconds: 37, profile: '校园宽带' }]);
  assert.match(await shortcut.textContent(), /断网重连/);
  assert.equal(await page.locator('#network-monitor-message').isVisible(), false);
  Object.assign(monitor, { enabled: false, state: 'disabled', settings_error: true, message: '请重新选择宽带连接' });
  await page.locator('#network-monitor-reload').click();
  await page.locator('#network-monitor-message').filter({ hasText: '请重新选择宽带连接' }).waitFor();
});

test('Local service reconnection reads state without replaying a failed save or finalizing pending logins', async t => {
  const page = await dashboard(t, {
    '/api/network-monitor': () => ({ enabled: false, state: 'disabled', interval_seconds: 60 }),
  });
  const posts = [];
  page.on('request', req => { if (req.method() === 'POST') posts.push(new URL(req.url()).pathname); });
  await page.route(origin + '/api/network-monitor/settings', route => route.abort());
  let reads = 0;
  await page.route(origin + '/api/state', route => ++reads === 1 ? route.abort() :
    route.fulfill({ json: { pending_site_logins: [{ id: 'fixture', ready: true }] } }));
  await page.locator('#network-monitor-shortcut').click();
  await page.locator('#network-monitor-form [name=interval_seconds]').fill('77');
  await page.locator('#network-monitor-form [type=submit]').click();
  await page.locator('#network-monitor-controls:enabled').waitFor();
  await page.locator('#refresh-button').click();
  const notice = page.locator('#connection-error');
  await notice.filter({ hasText: '2 秒后自动重连' }).waitFor();
  await notice.waitFor({ state: 'hidden' });
  assert.equal(reads, 2);
  assert.deepEqual(posts, ['/api/network-monitor/settings']);
  assert.equal(await page.locator('#network-monitor-form [name=interval_seconds]').inputValue(), '77');
});

test('A rejected management session prompts for a fresh page without attempting to reconnect', async t => {
  const page = await dashboard(t);
  let reads = 0;
  await page.route(origin + '/api/state', route => {
    reads++;
    return route.fulfill({ status: 401, json: { error: '管理会话已失效' } });
  });
  await page.locator('#refresh-button').click();
  await page.locator('#connection-error').filter({ hasText: '管理会话已失效' }).waitFor();
  assert.equal(await page.locator('#connection-error button').count(), 0);
  await page.evaluate(() => window.dispatchEvent(new Event('online')));
  await page.locator('#network-monitor-shortcut').click();
  assert.equal(reads, 1);
});

test('manual dispatch and rerun pick a workspace, retain settings and expose the task ID', { timeout: 20000 }, async t => {
  const pool = [{ node_id: 'app:codex', name: 'Codex App', source_kind: 'app', source_client: 'codex',
    protocol: 'openai', api_mode: 'codex_app', model: 'test-model', enabled: true, healthy: true,
    max_permission_mode: 'workspace_write', domain: 'example.test', domain_policy: { require_workspace: true } }];
  const runs = [], sent = [];
  const page = await dashboard(t, {
    '/api/subagents/state': () => ({ pool, runs, available_skills: [{ name: 'review' }] }),
    '/api/subagents/spawn': req => {
      const body = req.postDataJSON();
      sent.push(body);
      const run = { ...body, id: 'manual-1', client_source: 'ui', status: 'completed',
        exclude_domains: [], isolation: { enabled: true, delivery_summary: { summary: '完成审查' },
          allowed_paths: [body.allowed_paths] } };
      runs.push(run);
      return { run, message: '已派发' };
    },
    '/api/subagents/run': () => ({ run: runs[0] }),
  });
  await page.evaluate(() => window.AgentSwitchDesktop.navigate('subagents'));
  await page.locator('#sa-dispatch-button').click();
  const modal = page.locator('#modal');
  const workspace = modal.locator('[name=workspace_dir]');
  const picker = modal.getByRole('button', { name: '选择文件夹…', includeHidden: true });
  const submit = modal.getByRole('button', { name: '立即派发' });
  assert.equal(await workspace.evaluate(el => el.required && !el.checkValidity()), true);
  assert.equal(await picker.isVisible(), false);
  await workspace.fill('D:\\old');
  await workspace.clear();
  await modal.locator('[name=permission_mode]').selectOption('workspace_read');
  await modal.locator('[name=node_id]').selectOption('app:codex');
  assert.equal(await submit.isDisabled(), true);
  await page.evaluate(() => {
    window.picks = [];
    window.pywebview = { api: {
      desktop_info: async () => ({ desktop: true, close_to_tray: true }),
      choose_path: async kind => { window.picks.push(kind); return window.picks.length === 1 ? 'D:\\中文项目 demo' : null; },
    } };
    window.dispatchEvent(new Event('pywebviewready'));
  });
  await modal.locator('[name=title]').fill('检查变更');
  await modal.locator('[name=prompt]').fill('审查代码');
  await modal.locator('[name=allowed_paths]').fill('tests/');
  await modal.getByRole('checkbox', { name: 'review' }).check();
  await picker.click();
  assert.equal(await workspace.inputValue(), 'D:\\中文项目 demo');
  assert.equal(await workspace.getAttribute('title'), await workspace.inputValue());
  assert.equal(await submit.isEnabled(), true);
  assert.equal(sent.length, 0);
  await submit.click();
  await modal.waitFor({ state: 'hidden' });
  assert.deepEqual(sent, [{ title: '检查变更', role: 'Researcher', node_id: 'app:codex', model: null, effort: null,
    task_category: 'coding', exclude_domains: '', skills: ['review'], permission_mode: 'workspace_read',
    workspace_dir: 'D:\\中文项目 demo', prompt: '审查代码', output_isolation: true,
    baseline_assumptions: '', allowed_paths: 'tests/', verification_commands: '' }]);
  const detail = page.locator('#sa-detail-content');
  await detail.getByText(/主 Agent 可查询/).waitFor();
  await page.evaluate(() => Object.defineProperty(navigator, 'clipboard', {
    value: { writeText: async value => { window.copiedId = value; } },
  }));
  await detail.getByRole('button', { name: '复制任务 ID' }).click();
  assert.equal(await page.evaluate(() => window.copiedId), 'manual-1');
  await page.evaluate(() => { navigator.clipboard.writeText = async () => { throw new Error('denied'); }; });
  await detail.getByRole('button', { name: '复制任务 ID' }).click();
  assert.equal(await detail.locator('.sa-run-id').textContent(), 'manual-1');
  await detail.getByRole('button', { name: '编辑重跑' }).click();
  await picker.click();
  assert.deepEqual(await page.evaluate(() => window.picks), ['subagent_workspace', 'subagent_workspace']);
  assert.equal(await workspace.inputValue(), 'D:\\中文项目 demo');
  assert.equal(await modal.locator('[name=allowed_paths]').inputValue(), 'tests/');
  assert.equal(await modal.getByRole('checkbox', { name: 'review' }).isChecked(), true);
  assert.equal(sent.length, 1);
});

test('App nodes require individual opt-in and retain editable model and effort settings', async t => {
  const pool = [
    { node_id: 'app:antigravity', name: 'Antigravity App', source_kind: 'app', source_client: 'antigravity',
      protocol: 'gemini', api_mode: 'antigravity_app', model: 'gemini-4-neon', model_override: 'gemini-4-neon',
      app_model: 'app-default', effort: 'high', effort_override: 'high', enabled: false, healthy: true,
      max_permission_mode: 'workspace_write', max_concurrency: 2, priority: 50, cooldown_seconds: 60, tags: [],
      active_runs: 0, queued_runs: 0, domain: 'antigravity.google' },
    { node_id: 'app:codex', name: 'Codex App', source_kind: 'app', source_client: 'codex',
      protocol: 'openai', api_mode: 'codex_app', model: 'abc', enabled: false, healthy: false,
      max_permission_mode: 'workspace_write', unavailable_reason: '请先在 Codex App 登录。' },
  ];
  const updates = [];
  const page = await dashboard(t, {
    '/api/subagents/state': () => ({ pool, runs: [] }),
    '/api/subagents/pool/update': req => {
      const body = req.postDataJSON();
      updates.push(body);
      Object.assign(pool[0], body, { model: body.model_override, effort_override: body.effort });
      return { pool, message: '已保存' };
    },
  });
  await page.evaluate(() => window.AgentSwitchDesktop.navigate('subagents'));
  await page.locator('#sa-pool-tab').click();
  const pane = page.locator('#sa-pool-list');
  assert.equal(await page.locator('#sa-pool-enable-gemini-button').count(), 0);
  assert.equal(await pane.getByRole('button', { name: /删除|移出调度池|解除冷却/ }).count(), 0);
  assert.equal(await pane.getByRole('checkbox', { name: /Codex App/ }).isDisabled(), true);
  await pane.locator('article').filter({ hasText: 'Antigravity App' }).getByRole('button', { name: '策略' }).click();
  const modal = page.locator('#modal');
  assert.equal(await modal.locator('input[name=model_override]').inputValue(), 'gemini-4-neon');
  assert.equal(await modal.locator('select[name=effort]').inputValue(), 'high');
  await modal.locator('input[name=enabled]').check();
  await modal.locator('input[name=model_override]').fill('gemini-4-hydrogen');
  await modal.locator('select[name=effort]').selectOption('medium');
  await modal.getByRole('button', { name: '保存策略' }).click();
  await modal.waitFor({ state: 'hidden' });
  assert.equal(updates.length, 1);
  assert.equal(updates[0].node_id, 'app:antigravity');
  assert.equal(updates[0].enabled, true);
  assert.equal(updates[0].effort, 'medium');
  assert.equal(updates[0].model_override, 'gemini-4-hydrogen');
  assert.ok(!('model_priority' in updates[0]));
  assert.ok(!('api_mode' in updates[0]));
  assert.match(await pane.innerText(), /gemini-4-hydrogen · medium/);
});

test('site presets allow an editable address, isolate credentials, and recognize the two status formats', async t => {
  const saved = [];
  const page = await dashboard(t, {
    '/api/state': () => ({ sites: [], providers: [], settings: {} }),
    '/api/sites/save': req => { saved.push(req.postDataJSON()); return {}; },
  });
  await page.evaluate(() => window.AgentSwitchDesktop.navigate('checkin'));
  const dialog = page.locator('#modal');
  const input = name => dialog.locator('[name=' + name + ']');
  const preset = name => dialog.locator('[data-preset=' + name + ']');
  await page.locator('#site-add-button').click();
  assert.equal(await input('auth_mode').inputValue(), 'bearer');
  assert.equal(await dialog.locator('option[value=chrome], option[value=cookie]').count(), 0);
  await preset('wududu').click();
  assert.equal(await input('auth_mode').inputValue(), 'bearer');
  await preset('chatflows').click();
  assert.equal(await input('base_url').isEditable(), true);
  assert.equal(await input('auth_mode').inputValue(), 'password');
  await input('auth_mode').selectOption('bearer');
  await input('credential').fill('fixture-only');
  await input('base_url').fill('https://example.test');
  assert.equal(await input('credential').inputValue(), '');
  assert.equal(await input('name').inputValue(), '');
  assert.equal(await input('status_path').inputValue(), '/api/checkin/status');
  assert.equal(await input('reset_time').inputValue(), '12:00');
  await input('name').fill('轻享 · 账号一');
  await input('base_url').fill('https://gogo.aiqingxiang.xyz/');
  assert.equal(await input('name').inputValue(), '轻享 · 账号一');
  assert.equal(await input('adapter').inputValue(), 'check_in');
  assert.equal(await preset('check_in').getAttribute('aria-pressed'), 'true');
  assert.equal(await input('auth_mode').inputValue(), 'password');
  assert.equal(await input('page_path').inputValue(), '/check-in');
  assert.equal(await input('reset_time').inputValue(), '00:00');
  await input('auth_mode').selectOption('bearer');
  assert.equal(await input('status_path').inputValue(), '/api/v1/check-in/status');
  assert.equal(await input('checkin_path').inputValue(), '/api/v1/check-in');
  await input('credential').fill('new-fixture');
  await dialog.getByRole('button', { name: '保存站点账号' }).click();
  await dialog.waitFor({ state: 'hidden' });
  assert.equal(saved[0].credential, 'new-fixture');
  assert.equal(saved[0].base_url, 'https://gogo.aiqingxiang.xyz');
  assert.equal(saved[0].adapter, 'check_in');
  assert.equal(saved[0].status_path, '/api/v1/check-in/status');
  assert.equal(saved[0].checkin_path, '/api/v1/check-in');
  await page.locator('#site-add-button').click();
  await input('base_url').fill('https://gogo.aiqingxiang.xyz');
  assert.equal(await input('adapter').inputValue(), 'check_in');
  assert.equal(await input('name').inputValue(), '轻享 AI');
  await preset('custom').click();
  await input('base_url').fill('https://example.test');
  await input('adapter').selectOption('sign_in');
  assert.equal(await input('auth_mode').inputValue(), 'bearer');
  assert.equal(await input('base_url').inputValue(), 'https://example.test');
  assert.equal(await input('checkin_path').inputValue(), '/api/user/sign_in');
  assert.equal(await input('status_path').isDisabled(), true);
  await preset('agentrouter').click();
  assert.equal(await input('base_url').isEditable(), false);
  assert.equal(await input('auth_mode').inputValue(), 'oauth');
  assert.equal(await input('login_provider').isVisible(), true);
  assert.equal(await input('auth_mode').locator('option[value=bearer][disabled][hidden]').count(), 1);
  await input('auth_mode').selectOption('password');
  for (const name of ['credential', 'login_provider', 'user_id', 'checkin_path']) {
    assert.equal(await input(name).isDisabled(), true);
  }
  assert.equal(await input('base_url').isEditable(), false);
  assert.equal(await dialog.getByLabel('邮箱或用户名').isVisible(), true);
  for (const name of ['username', 'password']) assert.equal(await input(name).getAttribute('required'), '');
  await input('username').fill('test-user');
  await input('password').fill('test-password');
  await dialog.getByRole('button', { name: '保存站点账号' }).click();
  await dialog.waitFor({ state: 'hidden' });
  assert.deepEqual(saved[1], { name: 'AgentRouter', adapter: 'agentrouter', auth_mode: 'password',
    base_url: 'https://agentrouter.org', timezone: 'Asia/Shanghai', username: 'test-user', password: 'test-password' });
});

test('AgentRouter password cards show only matching results and never submit blank credentials on edit', async t => {
  const base = { adapter: 'agentrouter', auth_mode: 'password', base_url: 'https://agentrouter.org',
    timezone: 'UTC', account_revision: 'current', has_credential: true };
  const sites = [{ ...base, id: 'first', name: 'First' }, { ...base, id: 'bound', name: 'Bound', user_id: '11' },
    { ...base, id: 'oauth', name: 'OAuth', auth_mode: 'oauth', login_provider: 'github' }];
  const now = new Date().toISOString();
  const record = { timestamp: now, day: now.slice(0, 10), account_revision: 'current', status: 'success', reward: 30 };
  const checkins = [
    { ...record, site_id: 'first', status: 'error', message: 'Old failure', account_revision: 'old' },
    { ...record, site_id: 'first', agentrouter_user_id: '22' },
    { ...record, site_id: 'first', status: 'manual_required', reward: null, message: '请在官网完成验证。' },
    { ...record, site_id: 'bound', agentrouter_user_id: '22' },
    { ...record, site_id: 'bound', agentrouter_user_id: '11', reward: 7 },
  ];
  const saved = [];
  const page = await dashboard(t, {
    '/api/state': () => ({ sites, checkins }),
    '/api/sites/save': req => { saved.push(req.postDataJSON()); return {}; },
  });
  await page.evaluate(() => window.AgentSwitchDesktop.navigate('checkin'));
  const first = page.locator('[data-site-id=first]');
  const bound = page.locator('[data-site-id=bound]');
  assert.match(await first.innerText(), /需要手动处理/);
  assert.match(await first.innerText(), /请在官网完成验证/);
  assert.equal(await first.locator('.site-checkin-button').isEnabled(), true);
  assert.equal(await first.locator('.site-browser-login-button, .site-independent-login-button').count(), 0);
  assert.equal(await page.locator('[data-site-id=oauth] .site-browser-login-button').count(), 1);
  assert.match(await bound.locator('.site-reward').innerText(), /上次奖励 7/);
  await bound.locator('.site-manage').click();
  assert.match(await bound.innerText(), /账号密码/);
  assert.match(await bound.innerText(), /用户 11/);
  await bound.locator('.site-edit').click();
  const modal = page.locator('#modal');
  assert.equal(await modal.locator('[name=auth_mode]').inputValue(), 'password');
  await modal.locator('[name=name]').fill('Renamed');
  await modal.getByRole('button', { name: '保存站点账号' }).click();
  await modal.waitFor({ state: 'hidden' });
  assert.deepEqual(saved[0], { id: 'bound', name: 'Renamed', adapter: 'agentrouter', auth_mode: 'password',
    base_url: 'https://agentrouter.org', timezone: 'UTC' });
  await bound.locator('.site-edit').click();
  await modal.locator('[name=username]').fill('fixture@example.test');
  await modal.locator('[name=password]').fill('unused-password');
  await modal.locator('[name=auth_mode]').selectOption('oauth');
  for (const field of ['username', 'password']) assert.equal(await modal.locator('[name=' + field + ']').inputValue(), '');
  await modal.locator('[name=login_provider]').selectOption('linuxdo');
  await modal.getByRole('button', { name: '保存站点账号' }).click();
  await modal.waitFor({ state: 'hidden' });
  assert.deepEqual(saved[1], { id: 'bound', name: 'Bound', adapter: 'agentrouter', auth_mode: 'oauth',
    base_url: 'https://agentrouter.org', timezone: 'UTC', login_provider: 'linuxdo' });
});

test('retired site authentication requires replacement credentials', async t => {
  const sites = [
    { id: 'daily', name: 'Daily', adapter: 'chatflows', base_url: 'https://ai.chatflowsai.com', auth_mode: 'chrome' },
    { id: 'custom', name: 'Custom', adapter: 'newapi', base_url: 'https://example.test', auth_mode: 'cookie' },
  ];
  const page = await dashboard(t, { '/api/state': () => ({ sites }) });
  await page.evaluate(() => window.AgentSwitchDesktop.navigate('checkin'));
  const modal = page.locator('#modal');
  for (const [id, mode, fields] of [['daily', 'password', ['username', 'password']], ['custom', 'bearer', ['credential']]]) {
    await page.locator('[data-site-id=' + id + '] .site-checkin-button').click();
    assert.equal(await modal.locator('[name=auth_mode]').inputValue(), mode);
    for (const field of fields) {
      const input = modal.locator('[name=' + field + ']');
      assert.equal(await input.inputValue(), '');
      assert.equal(await input.getAttribute('required'), '');
    }
    await page.locator('#modal-close').click();
  }
});

test('site balances restore dated readings, query enabled accounts serially and never claim rewards', async t => {
  const checked_at = '2026-04-20T01:02:03Z';
  const sites = ['one', 'two', 'three', 'four'].map(id => ({
    id, name: id, base_url: 'https://example.test', adapter: 'newapi', auth_mode: 'bearer', enabled: id !== 'four',
  }));
  sites[0].last_balance = { amount: 41, unit: 'USD', checked_at };
  sites[1].last_balance = { amount: 3.5, unit: 'CNY', checked_at };
  const first = deferred(), calls = [], claims = [];
  const page = await dashboard(t, {
    '/api/state': () => ({ sites }),
    '/api/sites/balance': req => {
      const { id } = req.postDataJSON();
      calls.push(id);
      if (id === 'one') return first.promise;
      if (id === 'four') return { status: 'ok', amount: 16, unit: '站内额度', checked_at };
      return { status: 'manual_required', message: '请更新登录会话。' };
    },
    '/api/checkin/run': req => { claims.push(req.postDataJSON()); return {}; },
  });
  await page.evaluate(() => window.AgentSwitchDesktop.navigate('checkin'));
  const card = id => page.locator('[data-site-id="' + id + '"]');
  assert.match(await card('one').innerText(), /上次记录的余额/);
  assert.deepEqual(calls, []);
  await page.locator('#checkin-history-tab').click();
  await page.locator('#balance-all-button').click();
  await page.locator('#balance-progress').waitFor();
  await card('one').getByRole('button', { name: '查询中…' }).waitFor();
  assert.equal(await card('two').locator('.site-balance-button').isDisabled(), true);
  assert.deepEqual(calls, ['one']);
  first.resolve({ status: 'ok', amount: 0, unit: 'USD', checked_at });
  await page.locator('#balance-progress').waitFor({ state: 'hidden' });
  assert.deepEqual(calls, ['one', 'two', 'three']);
  assert.equal(await card('one').locator('.site-balance strong').textContent(), '0 USD');
  assert.match(await card('one').innerText(), /站点接口/);
  assert.match(await card('two').innerText(), /上次记录的余额[\s\S]*3.5 CNY[\s\S]*请更新登录会话/);
  assert.match(await card('three').innerText(), /请更新登录会话/);
  assert.match(await page.locator('#toast-region').innerText(), /实时 1 · 仅历史 1 · 失败 1/);
  await card('four').locator('.site-balance-button').click();
  await card('four').getByText('16 站内额度').waitFor();
  assert.deepEqual(calls, ['one', 'two', 'three', 'four']);
  assert.deepEqual(claims, []);
});

test('stopping a balance batch completes just the in-flight account', async t => {
  const sites = ['first', 'second'].map(id => ({ id, name: id, adapter: 'newapi', base_url: 'https://example.test' }));
  const reply = deferred(), calls = [];
  const page = await dashboard(t, {
    '/api/state': () => ({ sites }),
    '/api/sites/balance': req => { calls.push(req.postDataJSON().id); return reply.promise; },
  });
  await page.evaluate(() => window.AgentSwitchDesktop.navigate('checkin'));
  await page.locator('#balance-all-button').click();
  await page.getByRole('button', { name: '停止后续查询' }).click();
  reply.resolve({ status: 'ok', amount: 100, unit: 'USD', checked_at: '2026-03-01T01:02:03Z' });
  await page.locator('#balance-progress').waitFor({ state: 'hidden' });
  assert.deepEqual(calls, ['first']);
  assert.match(await page.locator('#toast-region').innerText(), /跳过 1/);
  assert.equal(await page.locator('#balance-all-button').isEnabled(), true);
});

test('display sorting is persistent per client and groups sites using matching hosts', async t => {
  const settings = { list_sort: {} };
  const providers = ['Zeta', 'Alpha10', 'Alpha2'].map((name, i) => ({
    id: 'p' + i, name, client: 'codex', protocol: 'openai', base_url: 'https://' + i + '.test/v1',
    has_key: true, model: ['gemini-pro', 'gpt-a', 'gpt-b'][i],
  }));
  const pool = providers.map(p => ({ ...p, node_id: 'provider:' + p.id, available_models: [p.model], enabled: true, tags: [] }));
  const sites = ['未知', '安', '白'].map((name, i) => ({
    id: i.toString(), name, base_url: 'https://' + (i - 1) + '.test', adapter: 'newapi', timezone: 'UTC',
  }));
  const page = await dashboard(t, {
    '/api/state': () => ({ settings, providers, sites }),
    '/api/subagents/state': () => ({ pool, runs: [] }),
    '/api/settings/save': req => {
      const { scope, mode } = req.postDataJSON().list_sort;
      settings.list_sort[scope] = mode;
      return {};
    },
  });
  const names = selector => page.locator(selector + ' article h3').allTextContents();
  const sort = async (key, mode) => {
    await page.locator('#sort-' + key).selectOption(mode);
    await page.locator('#sort-' + key + ':enabled').waitFor();
  };
  await page.evaluate(() => window.AgentSwitchDesktop.navigate('codex'));
  await sort('codex', 'name');
  assert.deepEqual(await names('#codex-providers'), ['Alpha2', 'Alpha10', 'Zeta']);
  assert.deepEqual(await names('#codex-cli-providers'), ['Zeta', 'Alpha10', 'Alpha2']);
  await page.evaluate(() => window.AgentSwitchDesktop.navigate('checkin'));
  await sort('sites', 'model');
  assert.deepEqual(await names('#checkin-sites'), ['安', '白', '未知']);
  await page.evaluate(() => window.AgentSwitchDesktop.navigate('subagents'));
  await page.locator('#sa-pool-tab').click();
  await sort('pool', 'model');
  assert.deepEqual(await names('#sa-pool-list'), ['Zeta', 'Alpha2', 'Alpha10']);
  await page.reload();
  await page.locator('#connection:not(.connecting):not(.error)').waitFor();
  assert.equal(await page.locator('#sort-codex').inputValue(), 'name');
  assert.deepEqual(settings.list_sort, { codex: 'name', sites: 'model', pool: 'model' });
});

test('merge and split cross-client routes without enabling either model', async t => {
  const pool = ['codex', 'antigravity'].map((client, i) => ({ name: 'Router ' + client, node_id: 'provider:' + i,
    source_kind: 'provider', source_client: client, protocol: i ? 'gemini' : 'openai', domain: 'relay.test',
    model: i ? 'gemini-pro' : 'gpt-mini', enabled: false, healthy: true, tags: [] }));
  const writes = [];
  const page = await dashboard(t, {
    '/api/subagents/state': () => ({ pool, runs: [] }),
    '/api/subagents/pool/group': req => {
      const body = req.postDataJSON();
      writes.push(body);
      return { provider_groups: body.split ? {} : { relay: { name: body.name, node_ids: body.node_ids } } };
    },
  });
  await page.evaluate(() => window.AgentSwitchDesktop.navigate('subagents'));
  await page.locator('#sa-pool-tab').click();
  await page.locator('#sa-pool-merge-button').click();
  const modal = page.locator('#modal');
  await modal.getByRole('checkbox', { name: /Router codex/ }).check();
  await modal.getByRole('checkbox', { name: /Router antigravity/ }).check();
  await modal.locator('[name=name]').fill('AnyRouter');
  await modal.getByRole('button', { name: '合并服务商' }).click();
  const group = page.locator('#sa-pool-list .provider-group');
  await group.getByText('AnyRouter').click();
  await group.getByText('Router antigravity').waitFor();
  assert.equal(await group.locator('input:checked').count(), 0);
  await group.getByText('管理合并').click();
  await modal.getByText('拆分服务商').click();
  await group.waitFor({ state: 'detached' });
  assert.equal(await page.locator('#sa-pool-list > article').count(), 2);
  assert.deepEqual(writes, [{ id: '', name: 'AnyRouter', node_ids: pool.map(n => n.node_id) }, { id: 'relay', split: true }]);
});

test('model changes queue per provider and use the preceding save result', { timeout: 12000 }, async t => {
  let provider = { id: 'fixture', name: 'Fixture', client: 'codex', protocol: 'openai',
    base_url: 'https://example.test/v1', has_key: true, model: 'base', extra_models: ['existing'] };
  const started = deferred(), release = deferred();
  t.after(release.resolve);
  const writes = [];
  const page = await dashboard(t, {
    '/api/state': () => ({ providers: [provider] }),
    '/api/providers/models': () => ({ models: ['base', 'existing', 'candidate'] }),
    '/api/providers/save': async request => {
      const update = request.postDataJSON();
      writes.push(update);
      if (writes.length === 1) {
        started.resolve();
        await release.promise;
      }
      provider = { ...provider, ...update };
      return { provider };
    },
  });
  await page.evaluate(() => window.AgentSwitchDesktop.navigate('codex'));
  const getModels = page.locator('#codex-providers .switch-models');
  await getModels.click();
  const list = page.locator('.sa-models-list');
  const candidate = list.locator('.sa-model-item').filter({ has: page.locator('code', { hasText: 'candidate' }) });
  await candidate.evaluate(row => {
    const [add, promote] = row.querySelectorAll('button');
    add.click();
    // Exercise a second click already dispatched on the previous row.
    promote.dispatchEvent(new MouseEvent('click', { bubbles: true }));
  });
  await started.promise;
  assert.equal(writes.length, 1);
  assert.equal(await list.locator('button:enabled').count(), 0);
  await page.locator('.sa-models-search').fill('candidate');
  assert.equal(await list.locator('button:enabled').count(), 0);
  await page.getByRole('button', { name: '关闭', exact: true }).click();
  await getModels.click();
  await page.locator('.sa-models-list[aria-busy=true]').waitFor();

  release.resolve();
  await candidate.locator('.tag.good').waitFor();
  await page.locator('.sa-models-list[aria-busy=false]').waitFor();
  assert.deepEqual(writes.map(({ model, extra_models }) => [model, extra_models]), [
    ['base', ['existing', 'candidate']],
    ['candidate', ['base', 'existing']],
  ]);
});

test('refresh discards a stale snapshot and coalesces overlapping requests', { timeout: 12000 }, async t => {
  const stale = deferred(), releaseStale = deferred();
  const correction = deferred(), releaseCorrection = deferred();
  t.after(releaseStale.resolve);
  t.after(releaseCorrection.resolve);
  const initial = { codex_proxy_enabled: false };
  const saved = { codex_proxy_enabled: true };
  let reads = 0;
  const page = await dashboard(t, {
    '/api/state': async () => {
      reads++;
      if (reads === 2) {
        stale.resolve();
        await releaseStale.promise;
        return { settings: initial };
      }
      if (reads === 3) {
        correction.resolve();
        await releaseCorrection.promise;
      }
      return { settings: reads === 1 ? initial : saved, version: 'fixture-' + reads };
    },
    '/api/settings/save': () => ({ settings: saved, message: 'Fixture route saved' }),
  });
  await page.evaluate(() => window.AgentSwitchDesktop.navigate('codex'));
  await page.locator('#refresh-button').click();
  await stale.promise;
  const route = page.locator('#codex-route');
  await route.selectOption('proxy');
  await page.getByText('Fixture route saved').waitFor();

  releaseStale.resolve();
  await correction.promise;
  assert.equal(await route.inputValue(), 'proxy');
  await page.evaluate(() => {
    document.dispatchEvent(new Event('visibilitychange'));
    document.dispatchEvent(new Event('visibilitychange'));
  });
  assert.equal(reads, 3);
  releaseCorrection.resolve();
  await page.locator('#sidebar-version').filter({ hasText: 'vfixture-4' }).waitFor();
  assert.equal(reads, 4);
  assert.equal(await route.inputValue(), 'proxy');
});

test('a save from a cancelled form leaves the replacement modal intact', { timeout: 12000 }, async t => {
  const started = deferred(), release = deferred();
  t.after(release.resolve);
  const models = [];
  const page = await dashboard(t, {
    '/api/prices/save': async request => {
      models.push(request.postDataJSON().model);
      if (models.length === 1) {
        started.resolve();
        await release.promise;
      }
      return {};
    },
  });
  await page.evaluate(() => window.AgentSwitchDesktop.navigate('settings'));
  const add = page.locator('#price-add-button');
  const modal = page.locator('#modal');
  const model = modal.locator('input[name=model]');
  const submit = modal.getByRole('button', { name: '保存模型价格' });
  await add.click();
  await model.fill('old-model');
  await submit.click();
  await started.promise;
  await modal.getByRole('button', { name: '取消' }).click();
  await add.click();
  await model.fill('new-model');

  release.resolve();
  await page.getByText('模型价格已保存。').waitFor();
  assert.equal(await modal.isVisible(), true);
  assert.equal(await model.inputValue(), 'new-model');
  await submit.click();
  await modal.waitFor({ state: 'hidden' });
  assert.deepEqual(models, ['old-model', 'new-model']);
});

test('research pipeline studio keeps stage handoffs and removes both Gemini shortcuts', { timeout: 15000 }, async t => {
  const savedTemplates = [];
  const basePool = [
    {
      node_id: 'provider:c1', source_kind: 'provider', source_client: 'codex', provider_id: 'c1',
      name: 'Anyrouter-Codex', base_url: 'https://anyrouter.top/v1', domain: 'anyrouter.top',
      protocol: 'openai', api_mode: 'codex_cli', model: 'gpt-6.1-sol', available_models: ['gpt-6.1-sol'],
      enabled: true, max_concurrency: 1, priority: 41, cooldown_seconds: 60, reserve_quota_usd: 10,
      known_balance_usd: 42.5, reserve_blocked: false, max_permission_mode: 'full_access',
      healthy: true, active_runs: 0, queued_runs: 0,
    },
    {
      node_id: 'provider:g1', source_kind: 'provider', source_client: 'antigravity', provider_id: 'g1',
      name: 'Test-Gemini', base_url: 'https://anyrouter.top', domain: 'anyrouter.top',
      protocol: 'gemini', api_mode: 'gemini_cli', model: 'gemini-4-neon', available_models: ['gemini-4-neon'],
      enabled: false, max_concurrency: 1, priority: 45, cooldown_seconds: 60, reserve_quota_usd: 0,
      max_permission_mode: 'full_access', healthy: true, active_runs: 0, queued_runs: 0,
    },
  ];
  const templates = [
    {
      id: 'paper', name: '已有实验 → 自动成文与排版流水线', builtin: false,
      default_writing_mode: 'serial',
      stages: [
        { stage_id: 's1', title: '提炼蓝图', parallel: false, checkpoint_after: false, steps: [{ step_id: 'm2', module_id: 'blueprint_spec', module_code: 'M2', title: '方案构思与全文蓝图' }] },
        { stage_id: 's2', title: '分章撰稿', parallel: false, checkpoint_after: false, steps: [{ step_id: 'm5', module_id: 'section_writer', module_code: 'M5', title: '分章节主笔撰稿', writing_mode: 'serial' }] },
      ],
    },
  ];
  const page = await dashboard(t, {
    '/api/subagents/state': () => ({
      pool: basePool, hidden_pool: [], domain_policies: [], available_skills: [], runs: [], counts: {},
      settings: { default_permission_mode: 'workspace_write', output_isolation: true, output_isolation_mode: 'all' },
      research_pipelines: {
        research: researchFixture().rp.research,
        templates,
        pipelines: [],
        pool_summary: { enabled_openai: 1, enabled_gemini: 0, unenabled_gemini: 1 },
      },
      mcp: {},
    }),
    '/api/subagents/pipelines/template/save': async req => {
      const body = req.postDataJSON();
      savedTemplates.push(body);
      templates.push({ ...body, id: 'custom_1', builtin: false });
      return { template: templates.at(-1), templates, message: '模板已保存。' };
    },
  });

  await page.evaluate(() => window.AgentSwitchDesktop.navigate('subagents'));
  await page.locator('#sa-pipeline-tab').click();
  await page.locator('[data-research-view=templates]').click();

  assert.equal(await page.locator('#sa-pipeline-enable-gemini-button, #sa-pool-enable-gemini-button').count(), 0);

  // Create a custom pipeline template
  await page.locator('#sa-pipeline-new-tpl-button').click();
  const modal = page.locator('#modal');
  const mode = modal.locator('[name=execution_mode]');
  const handoffs = modal.getByRole('checkbox', { name: '完成后交主 Agent' });
  assert.equal(await mode.inputValue(), 'autonomous');
  for (let i = 0; i < 3; i++) await modal.getByRole('button', { name: '＋ 添加新阶段' }).click();
  assert.equal(await handoffs.count(), 3);
  await handoffs.first().check();
  await mode.selectOption('stage_by_stage');
  assert.ok(await handoffs.evaluateAll(items => items.every(box => box.disabled && box.checked)));
  await mode.selectOption('autonomous');
  assert.deepEqual(await handoffs.evaluateAll(items => items.map(box => box.checked)), [true, false, false]);
  await modal.locator('input[name=name]').fill('精简串行成文模板');
  await modal.getByRole('button', { name: '保存流水线模板' }).click();
  await modal.waitFor({ state: 'hidden' });
  assert.equal(savedTemplates.length, 1);
  assert.equal(savedTemplates[0].default_writing_mode, 'serial');
  assert.equal(savedTemplates[0].execution_mode, 'autonomous');
  assert.deepEqual(savedTemplates[0].stages.map(s => s.checkpoint_after), [true, false, false, false]);
  const card = page.locator('#sa-pipeline-templates article').filter({ hasText: '精简串行成文模板' });
  assert.equal(await card.locator('.sa-template-flow li').filter({ hasText: '⏸' }).count(), 1);
  await card.getByRole('button', { name: '复制' }).click();
  await mode.selectOption('stage_by_stage');
  await modal.getByRole('button', { name: '保存流水线模板' }).click();
  await modal.waitFor({ state: 'hidden' });
  assert.equal(savedTemplates[1].execution_mode, 'stage_by_stage');
  assert.deepEqual(savedTemplates[1].stages.map(s => s.checkpoint_after), [true, false, false, false]);
  assert.equal(await card.last().locator('.sa-template-flow li').filter({ hasText: '⏸' }).count(), 3);

  assert.equal(await page.locator('#sa-pipeline-start-button').count(), 0);
});

function methodFixture() {
  const pool = [{
    node_id: 'provider:c1', name: 'Core', source_kind: 'provider', protocol: 'openai',
    model: 'default', available_models: ['default', 'special'], enabled: true,
    max_permission_mode: 'workspace_write', healthy: true, max_concurrency: 1, priority: 1,
  }, {
    node_id: 'app:antigravity', name: 'Antigravity App', source_kind: 'app', protocol: 'gemini',
    model: 'native', api_mode: 'antigravity_app', enabled: true,
    max_permission_mode: 'full_access', healthy: true, max_concurrency: 1, priority: 1,
  }];
  const factory = {
    id: 'method_paper', workflow: 'method_paper', name: '方法论文自主科研', git_commit: true,
    max_experiment_rounds: 5, max_review_rounds: 3, monitor_minutes: 30, node_order: [],
    stages: ['plan', 'experiment', 'assess', 'draft', 'review', 'revise', 'final'].map((id, i) => ({
      title: id, stage_id: id, steps: [{
        step_id: id, module_id: ['lit_survey', 'code_experiment', 'data_audit', 'section_writer', 'cross_review', 'custom_task', 'typeset_archive'][i],
        permission_mode: [0, 2, 4].includes(i) ? 'workspace_read' : 'workspace_write',
      }],
    })),
  };
  const rp = { method_paper_template: factory, templates: [factory], pipelines: [] };
  return { pool, factory, rp };
}

test('method and custom templates share an editable policy catalog and responsive stage titles', { timeout: 26000 }, async t => {
  const { pool, rp } = researchFixture();
  const types = rp.research.types;
  types.unshift({ id: 'design', name: '论文图设计', permission_mode: 'workspace_read' });
  const starter = { id: 'method_paper', name: '方法论文自主科研', from_task_types: true, stages: [] };
  const figures = { id: 'images', name: '图片增强', description: '只处理图片',
    stages: ['对图片进行设计', '对图片进行绘制'].map((title, i) => ({
      title, steps: [{ module_id: 'custom_task', task_type: i ? 'figures' : 'design', title, custom_instructions: '仅此模板' }],
    })) };
  rp.method_paper_template = starter;
  rp.templates = [starter, figures];
  const writes = [];
  const page = await researchPage(t, { pool, rp }, {
    '/api/subagents/pipelines/template/save': req => {
      const body = req.postDataJSON();
      writes.push(body);
      rp.templates = [{ ...body, id: body.id || 'copy' }, ...rp.templates.filter(t => t.id !== body.id)];
      return { templates: rp.templates };
    },
    '/api/subagents/pipelines/template/delete': req => {
      rp.templates = rp.templates.filter(t => t.id !== req.postDataJSON().id);
      return { templates: rp.templates };
    },
  });
  await page.locator('[data-research-view=templates]').click();
  const cards = page.locator('#sa-pipeline-templates article');
  const modal = page.locator('#modal');
  const button = (scope, name) => scope.getByRole('button', { name, exact: true });
  const submit = async name => {
    await button(modal, name).click();
    await modal.waitFor({ state: 'hidden' });
  };
  assert.equal(await cards.locator('.sa-template-flow').count(), 2);
  assert.equal(await cards.locator('small, .muted, .sa-pipe-stage-meta').count(), 0);
  assert.deepEqual(await cards.first().locator('li strong').allTextContents(), types.map(t => t.name));
  assert.deepEqual(await cards.last().locator('li strong').allTextContents(), figures.stages.map(s => s.title));
  await button(cards.last(), '编辑模板').click();
  const titles = modal.locator('.sa-builder-stage-head input');
  for (const width of [1280, 725, 560, 420]) {
    await page.setViewportSize({ width, height: 820 });
    const widths = await titles.evaluateAll(items => items.map(item => item.clientWidth));
    assert.ok(widths[0] >= 200 && widths[0] === widths[1], JSON.stringify(widths));
    assert.ok(await modal.locator('.sa-builder-list').evaluate(e => e.scrollWidth <= e.clientWidth + 1));
  }
  await titles.nth(1).fill('对图片进行绘制和核对');
  await page.setViewportSize({ width: 1280, height: 820 });
  await submit('保存流水线模板');
  assert.equal(writes[0].stages[1].title, '对图片进行绘制和核对');
  assert.equal(writes[0].stages[0].steps[0].custom_instructions, '仅此模板');
  const card = cards.filter({ hasText: '方法论文自主科研' }).first();
  await button(card, '编辑模板').click();
  assert.equal(await titles.count(), types.length);
  assert.deepEqual(await modal.getByLabel('科研任务类型').first().locator('option').allTextContents(), types.map(t => t.name));
  await modal.getByLabel('科研任务类型').first().selectOption('polish');
  await button(modal, '移除阶段').last().click();
  await modal.locator('[name=execution_mode]').selectOption('stage_by_stage');
  await submit('保存流水线模板');
  assert.equal(writes[1].id, 'method_paper');
  assert.equal(writes[1].workflow, undefined);
  assert.equal(writes[1].stages.length, types.length - 1);
  assert.equal(writes[1].stages[0].steps[0].task_type, 'polish');
  await card.getByText(/逐阶段交接/).waitFor();
  assert.equal(await card.getByRole('button', { name: /启动/ }).count(), 0);
  await button(card, '删除').click();
  await submit('删除模板');
  assert.equal(await card.count(), 0);
  await page.locator('#sa-pipeline-new-method-button').click();
  assert.equal(await titles.count(), types.length);
  await submit('保存流水线模板');
  assert.equal(writes[2].id, 'method_paper');
  await button(card, '复制').click();
  await submit('保存流水线模板');
  assert.equal(writes[3].id, undefined);
  assert.deepEqual(writes[3].stages, writes[2].stages);
});

function researchFixture() {
  const { pool, factory, rp } = methodFixture();
  const types = ['文献调研','研究方案与理论推导','代码实现','实验运行','实验结果核验','论文撰写与重写','论文语言润色','论文制图','独立模拟审稿','排版与最终核验','其他科研任务'];
  const ids = ['literature','theory','coding','experiment','audit','writing','polish','figures','review','final','custom'];
  rp.research = {
    projects: [
      { id: 'a', name: '工业时序分类', workspace_dir: 'D:/Demo/paper', venue: 'TII', conventions: '双语 LaTeX 同步' },
      { id: 'b', name: '时序数据综述', workspace_dir: 'D:/Survey', venue: 'TKDE' },
      { id: 'c', name: '缺失值重建', workspace_dir: 'D:/Impute', venue: 'VLDB' },
    ],
    tasks: [
      { id: 'a2', project_id: 'a', status: 'lead', client: 'codex', goal: '复核工业应用结论与跨数据集实验', version: 'v7',
        issues: ['核验消融实验'], action: '正在修订双语稿的实验分析', resources: '仅 CPU', created_at: '2030-01-03T01:20:10Z',
        updated_at: '2030-01-03T02:20:10Z', deadline: '2099-01-04T05:00:00+08:00' },
      { id: 'b1', project_id: 'b', status: 'lead', client: 'antigravity', goal: '核对文献与实证研究', action: '独立核查综述引用' },
      { id: 'c1', project_id: 'c', status: 'waiting_user', client: 'devin', goal: '复现实验', action: '是否允许使用 GPU？' },
      { id: 'a1', project_id: 'a', status: 'completed', client: 'codex', goal: '历史任务', action: '已交付', created_at: '2030-01-01T01:20:10Z' },
    ],
    types: types.map((name, i) => ({ name, id: ids[i], permission_mode: ['coding','experiment','writing','polish','figures','final'].includes(ids[i]) ? 'workspace_write' : 'workspace_read' })),
    policies: { literature: { node_order: ['app:antigravity', 'provider:c1'], effort: 'high', max_parallel: 2, permission_mode: 'workspace_read' } },
  };
  const body = { ...factory, task_id: 'a2', start_mode: 'existing', takeover_scopes: ['text', 'figures'], language: 'bilingual',
    manuscript_filename: 'main.tex', venue: 'TII', git_commit: false };
  const stages = factory.stages.map((s, i) => ({ ...s, title: ['现稿评估', '实验复现', '实验核验', '原稿提升', '独立审稿', '返修', '终审'][i], status: i < 3 ? 'completed' : 'pending' }));
  rp.pipelines = [
    { id: 'pa', title: '实验结论交叉核验', config: body, workspace_dir: 'D:/Demo/paper', current_action: '等待主 Agent 核对核验结果',
      created_at: '2030-01-03T02:18:07Z', status: 'awaiting_agent', current_stage_idx: 3, completed_stages: 3, stages,
      artifacts: { original_manuscript_path: 'original/draft.md', research: { actions: ['text'], phase: '原稿提升', experiment_round: 1, review_round: 0,
        protocol: { method: 'A', benchmark: '公开数据集', metric: 'MAE', aggregation: 'mean', direction: 'min', baselines: ['B'] },
        rank: 2, history: [{ stage: 2, round: 1, decision: 'ready', summary: '首轮实验完成', model: 'special', node_id: 'provider:c1', rank: 2, commits: ['1234567890ab'] },
          { stage: 3, round: 1, decision: 'improve', summary: '优化计算方法', commits: [] }] } } },
    { id: 'pb', title: '迁移实验核验', status: 'running', current_stage_idx: 3, config: { ...body, task_id: 'b1', execution_mode: 'autonomous' }, stages, current_action: '核查实证数据与论文引用',
      artifacts: { research: { actions: ['experiments'], protocol: { objective: '验证泛化', checks: ['迁移误差', '训练耗时'] }, history: [{ stage: 3, decision: 'verified' }] } } },
    { id: 'pc', title: '独立审稿', status: 'completed', config: { task_id: 'a2' }, stages: [stages[0]], current_action: '审稿意见已交回', created_at: '2030-01-03T01:20:07Z' },
  ];
  return { pool, rp };
}

async function researchPage(t, state, handlers = {}) {
  const page = await dashboard(t, { '/api/subagents/state': () => ({
    pool: state.pool, runs: [], available_skills: state.skills || [], research_pipelines: state.rp,
  }), ...handlers });
  await page.evaluate(() => window.AgentSwitchDesktop.navigate('subagents'));
  await page.locator('#sa-pipeline-tab').click();
  return page;
}

test('research Skill picker saves required and optional skills, filters modules and restores recommendations', async t => {
  const state = researchFixture(), r = state.rp.research;
  const modules = Array.from({ length: 1200 }, (_, i) => 'tasks/' + i + '/MODULE.md');
  state.skills = [{ name: 'research-suite', modules }, { name: 'helper' }];
  r.types.find(t => t.id === 'review').recommended_skills = ['research-suite'];
  const page = await researchPage(t, state, {
    '/api/subagents/research/settings': req => {
      r.policies.review = req.postDataJSON().policy;
      return { research: r };
    },
  });
  await page.locator('[data-research-view=policies]').click();
  const modal = page.locator('#modal');
  const open = async () => {
    await page.getByRole('button', { name: '配置独立模拟审稿' }).click();
    await modal.locator('.rs-skill-toggle').click();
  };
  const save = async () => {
    await modal.getByRole('button', { name: '保存设置' }).click();
    await modal.waitFor({ state: 'hidden' });
  };
  await open();
  const mode = modal.getByLabel('research-suite 使用方式');
  assert.equal(await mode.inputValue(), 'optional');
  assert.match(await modal.locator('.rs-skill-toggle').innerText(), /自动推荐/);
  await mode.selectOption('required');
  await modal.getByLabel('helper 使用方式').selectOption('optional');
  await modal.getByRole('button', { name: 'research-suite 子模块' }).click();
  const rows = modal.locator('.rs-module-list label');
  assert.equal(await rows.count(), 60);
  await rows.first().click();
  const search = modal.getByRole('searchbox');
  await search.fill('1199');
  await search.press('Enter');
  assert.equal(await rows.count(), 1);
  await rows.first().click();
  await save();
  assert.deepEqual(r.policies.review.skill_bindings, [
    { name: 'research-suite', required: true, modules: [modules[0], modules[1199]] },
    { name: 'helper', required: false, modules: [] },
  ]);
  await open();
  assert.equal(await mode.inputValue(), 'required');
  await modal.getByRole('button', { name: 'research-suite 子模块' }).click();
  assert.equal(await rows.locator('input:checked').count(), 2);
  await modal.getByRole('button', { name: '清空 Skill' }).click();
  await save();
  assert.deepEqual(r.policies.review.skill_bindings, []);
  await open();
  await modal.getByRole('button', { name: '恢复自动推荐' }).click();
  assert.equal(await mode.inputValue(), 'optional');
  await save();
  assert.equal(r.policies.review.skill_bindings, null);
});

test('recommended Skill modules are selected in policies and inherited by template steps', async t => {
  const state = researchFixture(), r = state.rp.research;
  const file = '07-literature/MODULE.md';
  state.skills = [{ name: 'paper-workflow', modules: ['01-writing/MODULE.md', file] }];
  const type = r.types.find(t => t.id === 'literature');
  type.recommended_skills = ['paper-workflow'];
  type.recommended_skill_bindings = [{ name: 'paper-workflow', required: false, modules: [file] }];
  const page = await researchPage(t, state, {
    '/api/subagents/research/settings': req => {
      r.policies.literature = req.postDataJSON().policy;
      return { research: r };
    },
  });
  const modal = page.locator('#modal');
  const toggle = modal.locator('.rs-skill-toggle');
  const mode = modal.getByLabel('paper-workflow 使用方式');
  const modules = modal.getByRole('button', { name: 'paper-workflow 子模块' });
  const check = modal.getByRole('checkbox', { name: file });
  await page.locator('[data-research-view=policies]').click();
  await page.getByRole('button', { name: '配置文献调研' }).click();
  await toggle.click();
  assert.equal(await mode.inputValue(), 'optional');
  assert.equal(await modules.innerText(), '子模块 · 1');
  await modules.click();
  assert.ok(await check.isChecked());
  await check.uncheck();
  assert.equal(await modules.innerText(), '子模块 · 0');
  await modal.getByRole('button', { name: '恢复自动推荐' }).click();
  assert.equal(await modules.getAttribute('title'), file);
  await modal.getByRole('button', { name: '保存设置' }).click();
  await modal.waitFor({ state: 'hidden' });
  assert.equal(r.policies.literature.skill_bindings, null);

  await page.locator('[data-research-view=templates]').click();
  await page.locator('#sa-pipeline-new-tpl-button').click();
  assert.match(await toggle.innerText(), /跟随节点策略.*paper-workflow（可选）/);
  await toggle.click();
  assert.equal(await modules.getAttribute('title'), file);
  await modal.getByRole('button', { name: '清空 Skill' }).click();
  assert.equal(await mode.inputValue(), 'off');
  await modal.getByRole('button', { name: '恢复跟随节点策略' }).click();
  await modules.click();
  assert.ok(await check.isChecked());
});

test('template Skill settings inherit, override and reset without changing the task policy', async t => {
  const state = researchFixture(), r = state.rp.research;
  const file = 'submodule/' + 'very-long-'.repeat(10) + 'MODULE.md';
  state.skills = [{ name: 'paper-workflow', modules: [file] }];
  const original = [{ name: 'paper-workflow', required: true, modules: [file] }];
  r.policies.literature.skill_bindings = original;
  const page = await researchPage(t, state, {
    '/api/subagents/pipelines/template/save': req => {
      state.rp.templates = [{ ...req.postDataJSON(), id: 'saved' }];
      return { templates: state.rp.templates };
    },
  });
  await page.locator('[data-research-view=templates]').click();
  await page.locator('#sa-pipeline-new-tpl-button').click();
  const modal = page.locator('#modal');
  const save = async () => {
    await modal.getByRole('button', { name: '保存流水线模板' }).click();
    await modal.waitFor({ state: 'hidden' });
    return state.rp.templates[0].stages[0].steps[0];
  };
  const edit = page.getByRole('button', { name: '编辑模板' });
  const toggle = modal.locator('.rs-skill-toggle');
  const mode = modal.getByLabel('paper-workflow 使用方式');
  await modal.locator('[name=name]').fill('Skill 测试');
  assert.match(await toggle.innerText(), /跟随节点策略.*paper-workflow（必需）/);
  assert.equal((await save()).skill_bindings, undefined);
  await edit.click();
  await toggle.click();
  await modal.getByRole('button', { name: 'paper-workflow 子模块' }).click();
  const check = modal.getByRole('checkbox', { name: file });
  assert.ok(await check.isChecked());
  await page.setViewportSize({ width: 420, height: 750 });
  assert.ok(await modal.locator('.sa-builder-list').evaluate(e => e.scrollWidth <= e.clientWidth + 1));
  await check.uncheck();
  await mode.selectOption('optional');
  await page.setViewportSize({ width: 1280, height: 800 });
  assert.deepEqual((await save()).skill_bindings, [{ name: 'paper-workflow', required: false, modules: [] }]);
  await edit.click();
  await toggle.click();
  assert.equal(await mode.inputValue(), 'optional');
  await modal.getByRole('button', { name: '恢复跟随节点策略' }).click();
  assert.equal(await mode.inputValue(), 'required');
  assert.equal((await save()).skill_bindings, null);
  await edit.click();
  await toggle.click();
  await modal.getByRole('button', { name: '清空 Skill' }).click();
  assert.deepEqual((await save()).skill_bindings, []);
  await edit.click();
  await toggle.click();
  assert.equal(await mode.inputValue(), 'off');
  await modal.getByLabel('科研任务类型').selectOption('writing');
  assert.match(await toggle.innerText(), /跟随节点策略.*未选择/);
  await modal.getByLabel('科研任务类型').selectOption('literature');
  assert.equal(await mode.inputValue(), 'required');
  assert.equal((await save()).skill_bindings, undefined);
});

test('missing local Skills leave defaults usable and preserve previously saved requirements', async t => {
  const state = researchFixture(), r = state.rp.research;
  const saved = [{ name: 'missing', required: true, modules: ['chapter/MODULE.md'] }];
  r.policies.review = { skill_bindings: saved };
  r.types.find(t => t.id === 'review').recommended_skills = ['missing'];
  const page = await researchPage(t, state, {
    '/api/subagents/research/settings': req => {
      r.policies.review = req.postDataJSON().policy;
      return { research: r };
    },
  });
  await page.locator('[data-research-view=policies]').click();
  const modal = page.locator('#modal');
  await page.getByRole('button', { name: '配置代码实现' }).click();
  await modal.locator('.rs-skill-toggle').click();
  await modal.getByText(/本机未安装可用 Skill/).waitFor();
  await modal.getByText('取消', { exact: true }).click();
  await page.getByRole('button', { name: '配置独立模拟审稿' }).click();
  await modal.locator('.rs-skill-toggle').click();
  assert.match(await modal.locator('.rs-skill-toggle').innerText(), /缺少必需项/);
  await modal.getByText('未安装', { exact: true }).waitFor();
  await modal.getByRole('button', { name: 'missing 子模块' }).click();
  assert.ok(await modal.getByRole('checkbox', { name: 'chapter/MODULE.md' }).isChecked());
  await modal.getByRole('button', { name: '保存设置' }).click();
  await modal.waitFor({ state: 'hidden' });
  assert.deepEqual(r.policies.review.skill_bindings, saved);
  await page.getByRole('button', { name: '配置独立模拟审稿' }).click();
  await modal.locator('.rs-skill-toggle').click();
  await modal.getByRole('button', { name: '恢复自动推荐' }).click();
  assert.match(await modal.locator('.rs-skill-toggle').innerText(), /将跳过缺失的可选项/);
});

test('parallel review completion settings survive editing and reset for serial or writable work', { timeout: 21000 }, async t => {
  const state = researchFixture();
  state.rp.templates = [];
  const page = await researchPage(t, state, {
    '/api/subagents/pipelines/template/save': req => {
      state.rp.templates = [{ ...req.postDataJSON(), id: 'reviews' }];
      return { templates: state.rp.templates };
    },
  });
  await page.locator('[data-research-view=templates]').click();
  await page.locator('#sa-pipeline-new-tpl-button').click();
  const modal = page.locator('#modal');
  const first = modal.locator('.sa-builder-stage').first();
  const policy = first.getByRole('combobox', { name: '完成条件', exact: true });
  const count = first.getByLabel('最少成功数');
  const taskTypes = first.getByLabel('科研任务类型');
  const save = async () => {
    await modal.getByRole('button', { name: '保存流水线模板' }).click();
    await modal.waitFor({ state: 'hidden' });
    return state.rp.templates[0].stages[0];
  };
  const reopen = () => page.getByRole('button', { name: '编辑模板' }).click();
  await modal.locator('[name=name]').fill('三份审稿');
  await taskTypes.first().selectOption('review');
  assert.equal(await taskTypes.count(), 1);
  assert.equal(await policy.count(), 0);
  await first.getByRole('button', { name: '多份审稿说明' }).waitFor();
  for (let i = 0; i < 2; i++) await first.getByRole('button', { name: '＋ 同阶段任务' }).click();
  assert.deepEqual(await taskTypes.evaluateAll(items => items.map(t => t.value)), ['review','review','review']);
  assert.equal(await policy.inputValue(), 'all');
  await policy.selectOption('minimum');
  await count.selectOption('2');
  await modal.getByRole('button', { name: '＋ 添加新阶段' }).click();
  await page.setViewportSize({ width: 420, height: 810 });
  assert.ok(await first.evaluate(e => e.scrollWidth <= e.clientWidth + 1));
  const saved = await save();
  assert.equal(saved.completion_policy, 'minimum');
  assert.equal(saved.min_success, 2);
  await page.locator('.sa-template-flow').getByText('至少 2/3 成功').waitFor();
  await reopen();
  assert.equal(await count.inputValue(), '2');
  await count.selectOption('3');
  await first.getByRole('button', { name: '移除任务' }).last().click();
  assert.equal(await count.inputValue(), '2');
  await policy.selectOption('collect');
  assert.equal(await count.count(), 0);
  const handoff = first.getByLabel('完成后交主 Agent');
  assert.ok(await handoff.isDisabled() && await handoff.isChecked());
  const collect = await save();
  assert.equal(collect.completion_policy, 'collect');
  assert.equal(collect.min_success, undefined);
  assert.equal(collect.checkpoint_after, false);
  assert.equal(await page.locator('.sa-template-flow li b').count(), 1);
  await reopen();
  await policy.selectOption('any');
  assert.ok(await handoff.isEnabled() && !await handoff.isChecked());
  assert.equal((await save()).completion_policy, 'any');
  await reopen();
  await first.getByLabel('步骤权限').last().selectOption('workspace_write');
  assert.equal(await policy.inputValue(), 'all');
  assert.ok(await policy.isDisabled());
  await first.getByLabel('步骤权限').last().selectOption('workspace_read');
  await policy.selectOption('minimum');
  await first.getByLabel('同阶段并行').uncheck();
  assert.equal(await policy.count(), 0);
  const serial = await save();
  assert.equal(serial.parallel, false);
  assert.equal(serial.completion_policy, undefined);
  assert.equal(serial.min_success, undefined);
  await reopen();
  await first.getByLabel('同阶段并行').check();
  assert.equal(await policy.inputValue(), 'all');
  await policy.selectOption('minimum');
  await first.getByRole('button', { name: '移除任务' }).last().click();
  assert.equal(await policy.count(), 0);
  const only = await save();
  assert.equal(only.parallel, false);
  assert.equal(only.min_success, undefined);
});

test('pipeline detail identifies each failed or reused step and the collection handoff', async t => {
  const state = researchFixture();
  Object.assign(state.rp.pipelines[0], {
    config: { task_id: 'a2' }, current_stage_idx: 1, artifacts: {}, completed_stages: 1,
    stages: [
      { title: '独立核对', parallel: true, completion_policy: 'collect', status: 'completed_with_warnings',
        steps: ['审稿','文献','核验'].map(title => ({ title, module_id: 'custom_task' })),
        summary: '并行任务成功 2/3，缺少文献', gate_notes: ['并行任务成功 2/3，缺少文献', '文献未完成，必读文件无法访问', '核对数据源'],
        step_results: [{ status: 'completed', reused: true },
          { status: 'failed', error_message: '必读文件无法访问' }, { status: 'completed_with_warnings' }] },
      { title: '汇总', status: 'pending', steps: [] },
    ],
  });
  const page = await researchPage(t, state);
  const stage = page.locator('#sa-pipeline-detail .sa-pipe-stage-card').first();
  await stage.getByText('完成后交主 Agent').waitFor();
  await stage.getByText('并行 · 收集结果').waitFor();
  const rows = stage.locator('.sa-step-results li');
  assert.match(await rows.first().innerText(), /已复用.*审稿/s);
  assert.match(await rows.nth(1).innerText(), /执行失败.*文献.*必读文件无法访问/s);
  assert.match(await rows.last().innerText(), /完成·含提示.*核验/s);
  const detail = await stage.innerText();
  assert.match(detail, /核对数据源/);
  assert.equal(detail.match(/必读文件无法访问/g).length, 1);
  assert.equal(detail.match(/缺少文献/g).length, 1);
});

test('unsatisfied parallel stage shows retained results without repeating the failure summary', async t => {
  const state = researchFixture();
  const error = '并行任务成功 1/2，至少需要 2 项。';
  Object.assign(state.rp.pipelines[0], {
    config: { task_id: 'a2' }, status: 'failed', current_stage_idx: 0, completed_stages: 0, error_message: error, artifacts: {},
    stages: [{ title: '并行核对', parallel: true, status: 'failed', summary: error,
      steps: ['审稿','文献'].map(title => ({ title, module_id: 'custom_task' })),
      saved_steps: { 0: {} }, step_results: [{ status: 'completed' }, { status: 'failed', error_message: '服务商限流' }] }],
  });
  const page = await researchPage(t, state);
  const detail = page.locator('#sa-pipeline-detail');
  const rows = detail.locator('.sa-step-results li');
  assert.match(await rows.first().innerText(), /已保留.*审稿/s);
  assert.match(await rows.last().innerText(), /执行失败.*文献.*服务商限流/s);
  assert.equal((await detail.innerText()).split(error).length, 2);
});

test('projects isolate pipelines, show handoffs, revision changes, prior work and targeted verification', async t => {
  const state = researchFixture();
  const page = await researchPage(t, state, {
    '/api/subagents/research/task': () => ({ task: { reports: [
      { version: 'v6', issues: ['核对动机图'] }, { version: 'v7', issues: ['核验消融实验'], artifacts: ['paper/main.tex'] },
    ] } }),
  });
  const detail = page.locator('#sa-pipeline-detail');
  await detail.getByText('待主 Agent 决策').waitFor();
  await detail.getByText('逐阶段交接', { exact: true }).waitFor();
  assert.equal(await detail.getByText('完成后交主 Agent').count(), 6);
  assert.equal(await page.locator('#sa-dispatch-button').isVisible(), false);
  await detail.getByText('original/draft.md').waitFor();
  await detail.getByText('Git 1234567890').waitFor();
  await detail.getByText('第 2 名 · 共 2 种方法').waitFor();
  await detail.locator('.sa-method-history').getByText('Core · special').waitFor();
  await detail.getByText('继续改进').waitFor();
  assert.equal(await page.locator('.sa-pipe-item').count(), 2);
  assert.equal(await page.locator('#sa-pipeline-pane').getByRole('button', { name: /启动|继续执行|确认检查点|重跑/ }).count(), 0);
  await page.getByRole('button', { name: '版本与审稿意见' }).click();
  await page.getByText('移出待办 · 核对动机图').waitFor();
  await page.getByText('paper/main.tex').waitFor();
  await page.keyboard.press('Escape');
  await page.getByLabel('切换科研任务').selectOption('a1');
  await page.locator('.rs-task').getByRole('heading', { name: '历史任务' }).waitFor();
  assert.equal(await page.locator('#rs-pipelines').isVisible(), false);
  await page.locator('.rs-project').filter({ hasText: '时序数据综述' }).click();
  await detail.getByText('自主执行', { exact: true }).waitFor();
  assert.equal(await detail.getByText('完成后交主 Agent').count(), 0);
  await detail.getByText('迁移误差、训练耗时').waitFor();
  await detail.getByText('实验已核验').waitFor();
  assert.equal(await detail.getByText('第 2 名 · 共 2 种方法').count(), 0);
  assert.equal(await page.locator('.sa-pipe-item').count(), 1);
  await page.locator('.rs-project').filter({ hasText: '缺失值重建' }).click();
  await page.getByText('请回到主会话处理授权。').waitFor();
});

test('autonomous custom pipelines show explicit handoffs and pending permission without a resume button', async t => {
  const state = researchFixture();
  state.rp.research.tasks[0].status = 'waiting_user';
  Object.assign(state.rp.pipelines[0], {
    config: { task_id: 'a2', execution_mode: 'autonomous' }, artifacts: {}, current_stage_idx: 1, completed_stages: 1,
    stages: ['复核', '修订', '审读'].map((title, i) => ({
      title, status: i ? 'pending' : 'completed', checkpoint_after: i === 0,
    })),
  });
  const page = await researchPage(t, state);
  const detail = page.locator('#sa-pipeline-detail');
  await detail.getByText('自主执行', { exact: true }).waitFor();
  assert.equal(await detail.getByText('完成后交主 Agent').count(), 1);
  await page.getByText('请回到主会话处理授权。').waitFor();
  assert.doesNotMatch(await detail.innerText(), /无需手动确认/);
  assert.equal(await detail.getByRole('button', { name: /启动|继续执行|确认检查点|重跑/ }).count(), 0);
});

test('built-in pipeline help explains silent waits, handoffs and reconnection without a local skill', async t => {
  const state = researchFixture();
  const page = await researchPage(t, state);
  await page.locator('#rs-guide').click();
  const help = page.locator('#modal .rs-guide');
  assert.match(await help.innerText(), /无需另装 Skill/);
  assert.match(await help.innerText(), /静默等待.*交接点.*逐阶段交接/);
  await help.getByRole('button', { name: '知道了' }).click();
  await page.locator('#sa-mcp-tab').click();
  assert.equal(await page.locator('#sa-mcp-guide p').first().isVisible(), false);
  await page.locator('#sa-mcp-guide summary').click();
  const guide = await page.locator('#sa-mcp-guide').innerText();
  assert.doesNotMatch(guide, /Devin/);
  assert.match(guide, /无需另装 Skill/);
  assert.match(guide, /pipeline_status\(wait=true\).*research_wait/);
  assert.match(guide, /断线后回到原会话接续/);
});

test('only finished projects can be removed and recovered from project progress', async t => {
  const state = researchFixture();
  state.rp.research.tasks[2].status = 'completed';
  const page = await researchPage(t, state, {
    '/api/subagents/research/project': req => {
      const data = req.postDataJSON();
      assert.equal(data.project_id, 'c');
      state.rp.research.projects[2].deleted_at = data.deleted ? '2030-01-05T01:20:10Z' : null;
      return { research_pipelines: state.rp };
    },
  });
  await page.getByLabel('切换科研任务').selectOption('a1');
  assert.equal(await page.getByText('删除项目').count(), 0);
  await page.locator('.rs-project').filter({ hasText: '缺失值重建' }).click();
  await page.locator('.rs-task').getByText('删除项目').click();
  await page.locator('#modal').getByRole('button', { name: '删除项目' }).click();
  await page.getByText('已删除项目 (1)').click();
  assert.equal(await page.locator('.rs-project').count(), 2);
  await page.locator('#modal').getByRole('button', { name: '恢复' }).click();
  await page.locator('.rs-task h3').getByText('复现实验').waitFor();
  assert.equal(await page.locator('.rs-project').count(), 3);
});

function policyCandidates(page, name) {
  return page.locator('.rs-policy').filter({ has: page.getByRole('button', { name: '配置' + name, exact: true }) })
    .locator('.rs-policy-candidates li');
}

test('policy list shows only four numbered one-line candidates while configuration keeps the full order', async t => {
  const state = researchFixture();
  const longName = 'Example provider with an unusually long name';
  const longModel = 'example-model-with-a-long-identifier';
  for (const [id, name, model] of [['c2', longName, longModel], ['c3', 'Fifth', 'model-five'], ['c4', 'Sixth', 'model-six']]) {
    state.pool.push({ ...state.pool[0], node_id: 'provider:' + id, name, model, available_models: [model] });
  }
  state.rp.research.policies.literature.node_choices = [
    { node_id: 'provider:c1', model: 'special' }, { node_id: 'app:antigravity', model: '' },
    { node_id: 'provider:c1', model: 'default' }, { node_id: 'provider:c2', model: '' },
    { node_id: 'provider:c3', model: 'model-five' }, { node_id: 'provider:c4', model: 'model-six' },
  ];
  const page = await researchPage(t, state);
  await page.evaluate(() => document.body.classList.add('is-desktop'));
  await page.locator('[data-research-view=policies]').click();
  const row = page.locator('.rs-policy').first();
  const items = policyCandidates(page, '文献调研');
  assert.deepEqual(await items.allInnerTexts(), ['1、Core · special', '2、Antigravity App · native',
    '3、Core · default', '4、' + longName + ' · ' + longModel]);
  assert.doesNotMatch(await row.innerHTML(), /Fifth|Sixth|model-five|model-six|→|\+\d/);
  assert.equal(await row.locator('.rs-policy-candidates[title],.rs-policy-candidates [title]').count(), 0);
  for (const width of [960, 1180]) {
    await page.setViewportSize({ width, height: 760 });
    assert.ok(await items.evaluateAll(lines => lines.every(line =>
      line.clientHeight <= Math.ceil(parseFloat(getComputedStyle(line).lineHeight)))));
    assert.ok(await row.evaluate(node => node.scrollWidth <= node.clientWidth));
  }
  await page.getByRole('button', { name: '配置文献调研' }).click();
  const models = page.locator('#modal .is-selected .sa-pipe-model');
  assert.deepEqual(await models.evaluateAll(nodes => nodes.map(n => n.value)), ['special', '', 'default', '', 'model-five', 'model-six']);
});

test('a disabled route cannot be added to a policy and remains visible only as an existing restriction', async t => {
  const state = researchFixture();
  state.pool[1].enabled = false;
  const page = await researchPage(t, state);
  const modal = page.locator('#modal');
  await page.locator('[data-research-view=policies]').click();
  await page.getByRole('button', { name: '配置独立模拟审稿' }).click();
  assert.equal(await modal.getByRole('checkbox', { name: 'Antigravity App' }).count(), 0);
  await page.keyboard.press('Escape');
  await page.getByRole('button', { name: '配置文献调研' }).click();
  await modal.getByText('移除失效项').waitFor();
  assert.equal(await modal.getByRole('checkbox', { name: 'Antigravity App' }).count(), 0);
  assert.equal(await modal.getByRole('checkbox', { name: 'Core' }).isChecked(), true);
});

test('copying a policy row chooses another model and preserves its own priority after reopening', async t => {
  const state = researchFixture(), writes = [];
  const page = await researchPage(t, state, {
    '/api/subagents/research/settings': req => {
      const body = req.postDataJSON();
      writes.push(body);
      state.rp.research.policies.review = body.policy;
      return { research: state.rp.research };
    },
  });
  const modal = page.locator('#modal');
  await page.locator('[data-research-view=policies]').click();
  const open = page.getByRole('button', { name: '配置独立模拟审稿' });
  await open.click();
  await modal.getByRole('checkbox', { name: 'Core' }).check();
  await modal.getByRole('button', { name: '复制 Core' }).click();
  await modal.getByRole('button', { name: '上移 Core' }).last().click();
  await modal.getByRole('button', { name: '保存设置' }).click();
  await modal.waitFor({ state: 'hidden' });
  assert.deepEqual(await policyCandidates(page, '独立模拟审稿').allTextContents(), ['1、Core · special', '2、Core · default']);
  assert.deepEqual(writes[0].policy.node_choices, [{ node_id: 'provider:c1', model: 'special' },
    { node_id: 'provider:c1', model: 'default' }]);
  await open.click();
  await modal.getByRole('checkbox', { name: 'Core' }).first().click();
  assert.equal(await modal.getByLabel('Core 的模型').inputValue(), 'default');
});

function planFixture() {
  const state = researchFixture(), research = state.rp.research;
  const groups = [
    ['research', '研究与理论', ['literature', 'theory', 'alias_math']],
    ['experiments', '代码与实验', ['coding', 'experiment', 'audit']],
    ['writing', '论文写作', ['writing', 'polish']],
    ['figures', '论文制图', ['alias_design', 'figures']],
    ['review', '审核与交付', ['review', 'final']],
  ];
  research.types.push({ id: 'alias_math', name: '丰富理论', permission_mode: 'workspace_write' },
    { id: 'alias_design', name: '论文图设计', permission_mode: 'workspace_read' });
  research.type_groups = groups.map(([id, name, ids]) => {
    for (const t of research.types) if (ids.includes(t.id)) t.group_id = id;
    return { id, name };
  });
  const choices = [{ node_id: 'provider:c1', model: 'special' }, { node_id: 'app:antigravity', model: '' },
    { node_id: 'provider:c1', model: 'default' }];
  research.route_plans = {
    plan_a: { id: 'plan_a', name: '调研与设计', node_choices: choices },
    plan_b: { id: 'plan_b', name: '实验与推导', node_choices: choices.slice().reverse() },
    plan_c: { id: 'plan_c', name: '写作与审校', node_order: ['provider:c1'], node_models: { 'provider:c1': 'special' } },
  };
  for (const [i, t] of research.types.entries()) {
    const plan = Object.values(research.route_plans)[i < 4 ? 0 : i < 8 ? 1 : 2];
    const { id, name, ...route } = plan;
    research.policies[t.id] = { ...research.policies[t.id], ...route, route_plan_id: id,
      instructions: t.name + '要求', permission_mode: t.permission_mode };
  }
  return state;
}

test('five display groups keep all 13 tasks, their sort controls and the template model defaults', async t => {
  const state = planFixture(), r = state.rp.research, writes = [];
  const page = await researchPage(t, state, {
    '/api/subagents/research/settings': req => {
      const body = req.postDataJSON();
      writes.push(body);
      r.types = body.type_order.map(id => r.types.find(t => t.id === id));
      return { research: r };
    },
  });
  await page.locator('[data-research-view=policies]').click();
  const groups = r.type_groups.map(g => g.name);
  assert.deepEqual(await page.locator('#rs-policies .rs-type-group').allTextContents(), groups);
  assert.equal(await page.locator('.rs-policy').count(), 13);
  assert.equal(await page.locator('.rs-policy-name strong').last().innerText(), '其他科研任务');
  assert.deepEqual(await page.locator('.rs-plan-count').allTextContents(),
    ['4 类任务 · 3 个候选', '4 类任务 · 3 个候选', '5 类任务 · 1 个候选']);
  assert.equal(await page.locator('.rs-plan-link').count(), 13);
  await page.getByRole('button', { name: '编辑类型 丰富理论' }).click();
  const modal = page.locator('#modal');
  assert.equal(await modal.getByLabel('任务分组', { exact: true }).inputValue(), 'research');
  await modal.getByText('取消', { exact: true }).click();
  await page.getByRole('button', { name: '调整任务顺序' }).click();
  await page.getByRole('button', { name: '调整顺序 文献调研' }).press('ArrowDown');
  await page.locator('.rs-policy-name').nth(1).getByText('文献调研').waitFor();
  await page.getByRole('button', { name: '完成排序' }).click();
  assert.equal(writes.length, 1);
  assert.equal(await page.locator('.rs-policy-name strong').nth(1).innerText(), '文献调研');
  await page.locator('[data-research-view=templates]').click();
  await page.locator('#sa-pipeline-new-tpl-button').click();
  const task = modal.getByLabel('科研任务类型').first();
  assert.deepEqual(await task.locator('optgroup').evaluateAll(els => els.map(e => e.label)), groups);
  assert.equal(await task.locator('option').count(), 13);
  assert.equal(await task.locator('option').last().innerText(), '其他科研任务');
  await task.selectOption('literature');
  const picker = modal.locator('.sa-builder-task .sa-pipe-nodes').first();
  const summary = picker.locator('.sa-node-preview');
  assert.match(await summary.innerText(), /默认全选 3 个模型 · 跟随「调研与设计」/);
  await picker.locator('summary').click();
  await picker.locator('.is-selected').first().waitFor();
  assert.deepEqual(await picker.locator('.is-selected .sa-choice-model').allTextContents(), ['special', 'native', 'default']);
  await picker.getByRole('checkbox', { name: 'Core · default' }).uncheck();
  assert.doesNotMatch(await summary.innerText(), /跟随/);
  await picker.getByRole('button', { name: '恢复全选' }).click();
  assert.match(await summary.innerText(), /跟随「调研与设计」/);
});

test('shared plan editing sends one ordered route and keeps each task setting independent', async t => {
  const state = planFixture(), r = state.rp.research, writes = [];
  const page = await researchPage(t, state, {
    '/api/subagents/research/settings': req => {
      const body = req.postDataJSON();
      writes.push(body);
      if (body.route_plan) Object.assign(r.route_plans[body.route_plan.id], body.route_plan);
      return { research: r };
    },
  });
  await page.locator('[data-research-view=policies]').click();
  const modal = page.locator('#modal'), submit = modal.locator('[type=submit]');
  const save = async () => { await submit.click(); await modal.waitFor({ state: 'hidden' }); };
  const open = page.getByRole('button', { name: '编辑方案 调研与设计' });
  const original = r.route_plans.plan_a.node_choices;
  await open.click();
  assert.equal(await modal.locator('.rs-batch-targets input:checked').count(), 4);
  assert.equal(await modal.locator('.rs-batch-targets .rs-type-group').count(), 5);
  await modal.getByRole('button', { name: '上移 Core' }).last().click();
  await save();
  assert.deepEqual(writes[0], { route_plan: { id: 'plan_a', name: '调研与设计', node_choices: [original[0], original[2], original[1]] } });
  await open.click();
  await modal.getByRole('checkbox', { name: '文献调研', exact: true }).uncheck();
  await modal.getByRole('checkbox', { name: '论文图设计', exact: true }).check();
  await save();
  assert.deepEqual(writes[1].route_plan.task_types, ['theory', 'coding', 'experiment', 'alias_design']);
  await page.getByRole('button', { name: '配置文献调研' }).click();
  const select = modal.locator('[name=route_plan_id]');
  assert.equal(await select.inputValue(), 'plan_a');
  assert.equal(await modal.locator('.rs-plan-preview li').count(), 3);
  await select.selectOption('plan_b');
  assert.equal(await modal.locator('.rs-plan-preview li').first().innerText(), '1、Core · default');
  assert.equal(await modal.locator('.rs-choice-picker').count(), 0);
  await modal.locator('[name=instructions]').fill('单独补充');
  await save();
  assert.deepEqual(writes[2], { task_type: 'literature', policy: {
    route_plan_id: 'plan_b', instructions: '单独补充', permission_mode: 'workspace_read', effort: 'high', max_parallel: 2,
  } });
  await page.getByRole('button', { name: '配置文献调研' }).click();
  await select.selectOption('');
  assert.equal(await modal.locator('.sa-priority-item.is-selected').count(), 3);
  await save();
  assert.equal(Object.hasOwn(writes[3].policy, 'route_plan_id'), false);
  assert.deepEqual(writes[3].policy.node_choices, original);
  assert.equal(writes[3].policy.instructions, '文献调研要求');
});

test('new plans, batch linking and one-time copies use distinct requests and deletion requires confirmation', async t => {
  const state = planFixture(), r = state.rp.research, writes = [];
  delete r.policies.custom;
  const page = await researchPage(t, state, {
    '/api/subagents/research/settings': req => { writes.push(req.postDataJSON()); return { research: r }; },
  });
  await page.locator('[data-research-view=policies]').click();
  const modal = page.locator('#modal'), submit = modal.locator('[type=submit]');
  const save = async () => { await submit.click(); await modal.waitFor({ state: 'hidden' }); };
  await page.getByRole('button', { name: '＋ 新建方案' }).click();
  await modal.getByLabel('方案名称').fill('新方案');
  assert.equal(await submit.isDisabled(), true);
  await modal.getByLabel('顺序来源').selectOption('literature');
  await modal.getByText('勾选同顺序的任务').click();
  await save();
  assert.deepEqual(writes[0], { route_plan: { name: '新方案', node_choices: r.route_plans.plan_a.node_choices,
    task_types: ['literature', 'theory', 'coding', 'experiment'] } });
  for (const value of ['plan_b', 'literature']) {
    await page.getByRole('button', { name: '批量设置节点' }).click();
    await modal.getByRole('checkbox', { name: '论文图设计' }).check();
    await modal.getByLabel('顺序来源').selectOption(value);
    if (value === 'plan_b') assert.equal(await modal.locator('.rs-plan-preview li').count(), 3);
    else assert.match(await modal.locator('.rs-batch-feedback').innerText(), /解除所选任务的方案关联/);
    await save();
  }
  assert.deepEqual(writes[1], { task_types: ['alias_design'], route_plan_id: 'plan_b' });
  assert.deepEqual(writes[2], { task_types: ['alias_design'], node_choices: r.route_plans.plan_a.node_choices });
  await page.getByRole('button', { name: '编辑方案 调研与设计' }).click();
  await modal.getByRole('button', { name: '删除方案' }).click();
  assert.match(await modal.innerText(), /保留删除前/);
  assert.equal(writes.length, 3);
  await save();
  assert.deepEqual(writes[3], { remove_route_plan: 'plan_a' });
  await page.getByRole('button', { name: '配置其他科研任务' }).click();
  const planField = modal.locator('[name=route_plan_id]');
  const cap = modal.locator('[name=permission_mode]');
  await planField.selectOption('plan_b');
  assert.equal(await cap.inputValue(), '');
  await planField.selectOption('');
  assert.equal(await cap.inputValue(), 'workspace_read');
  await planField.selectOption('plan_b');
  await save();
  assert.equal(writes[4].policy.route_plan_id, 'plan_b');
  assert.equal(Object.hasOwn(writes[4].policy, 'permission_mode'), false);
});

test('batch editor copies an ordered model list to selected task types in one request', async t => {
  const state = researchFixture(), writes = [], research = state.rp.research;
  const modelRows = [{ node_id: 'provider:c1', model: 'special' }, { node_id: 'app:antigravity', model: '' },
    { node_id: 'provider:c1', model: 'default' }];
  research.types.push({ id: 'task_x', name: '校对摘要', permission_mode: 'workspace_read', builtin: false });
  research.policies.writing = { node_choices: modelRows, instructions: '重写', permission_mode: 'workspace_write' };
  research.policies.coding = { node_choices: modelRows, permission_mode: 'workspace_read', effort: 'high' };
  const page = await researchPage(t, state, {
    '/api/subagents/research/settings': req => {
      const body = req.postDataJSON();
      writes.push(body);
      for (const key of body.task_types) {
        research.policies[key] = { ...research.policies[key], node_choices: body.node_choices };
      }
      return { research };
    },
  });
  await page.locator('[data-research-view=policies]').click();
  const modal = page.locator('#modal');
  const open = page.getByRole('button', { name: '批量设置节点' });
  const target = name => modal.getByRole('checkbox', { name, exact: true });
  await open.click();
  assert.equal(await modal.locator('[type=submit]').isDisabled(), true);
  await modal.getByLabel('顺序来源').selectOption('writing');
  assert.deepEqual(await modal.getByLabel('Core 的模型').evaluateAll(els => els.map(e => e.value)), ['special', 'default']);
  assert.equal(await target('论文撰写与重写').isChecked(), false);
  await modal.getByText('勾选同顺序的任务').click();
  assert.equal(await target('论文撰写与重写').isChecked(), true);
  assert.equal(await target('代码实现').isChecked(), true);
  assert.equal(await target('文献调研').isChecked(), false);
  await target('论文撰写与重写').uncheck();
  await target('校对摘要').check();
  await modal.locator('.rs-batch-feedback').getByText('代码实现、校对摘要').waitFor();
  await modal.getByRole('button', { name: '上移 Core' }).last().click();
  await modal.getByRole('button', { name: '应用到 2 类任务' }).click();
  await modal.waitFor({ state: 'hidden' });
  assert.deepEqual(writes, [{ task_types: ['coding', 'task_x'], node_choices: [modelRows[0], modelRows[2], modelRows[1]] }]);
  for (const name of ['代码实现', '校对摘要']) {
    assert.deepEqual(await policyCandidates(page, name).allTextContents(),
      ['1、Core · special', '2、Core · default', '3、Antigravity App · native']);
  }
  assert.deepEqual(await policyCandidates(page, '论文撰写与重写').allTextContents(),
    ['1、Core · special', '2、Antigravity App · native', '3、Core · default']);
  await page.getByRole('button', { name: '配置代码实现' }).click();
  assert.equal(await modal.locator('[name=permission_mode]').inputValue(), 'workspace_read');
  assert.equal(await modal.locator('[name=effort]').inputValue(), 'high');
  await page.keyboard.press('Escape');
  await open.click();
  assert.equal(await modal.locator('[type=submit]').isDisabled(), true);
  await modal.getByLabel('顺序来源').selectOption('literature');
  await target('全选').check();
  assert.equal(await modal.locator('.rs-batch-targets :checked').count(), research.types.length);
  await target('全选').uncheck();
  assert.equal(await modal.locator('.rs-batch-targets :checked').count(), 0);
  await modal.getByRole('button', { name: '取消' }).click();
  assert.equal(writes.length, 1);
});

test('batch editor requires valid distinct choices or an explicit return to pool routing', async t => {
  const state = researchFixture(), writes = [];
  state.pool[1].enabled = false;
  const page = await researchPage(t, state, {
    '/api/subagents/research/settings': req => {
      writes.push(req.postDataJSON());
      return { research: state.rp.research };
    },
  });
  await page.locator('[data-research-view=policies]').click();
  const modal = page.locator('#modal'), submit = modal.locator('[type=submit]');
  const open = page.getByRole('button', { name: '批量设置节点' });
  await open.click();
  await modal.getByRole('checkbox', { name: '文献调研' }).check();
  assert.equal(await submit.isDisabled(), true);
  await modal.getByLabel('顺序来源').selectOption('literature');
  assert.equal(await modal.getByRole('checkbox', { name: 'Antigravity App' }).count(), 0);
  assert.equal(await submit.isDisabled(), true);
  await modal.getByRole('button', { name: '移除失效项' }).click();
  assert.equal(await submit.isEnabled(), true);
  await modal.getByRole('button', { name: '复制 Core' }).click();
  await modal.getByLabel('Core 的模型').last().selectOption('default');
  assert.equal(await submit.isDisabled(), true);
  await modal.getByLabel('Core 的模型').last().selectOption('special');
  assert.equal(await submit.isEnabled(), true);
  await modal.getByRole('checkbox', { name: 'Core' }).first().click();
  await modal.getByRole('checkbox', { name: 'Core' }).click();
  assert.equal(await submit.isDisabled(), true);
  await modal.getByLabel('顺序来源').selectOption('pool');
  await modal.getByText(/将清除所选任务/).waitFor();
  await submit.click();
  await modal.waitFor({ state: 'hidden' });
  assert.deepEqual(writes, [{ task_types: ['literature'], use_pool: true }]);
});

test('manually prepared batch survives a rejected save and preserves inherited permissions on later edits', async t => {
  const state = researchFixture(), writes = [], research = state.rp.research;
  const page = await researchPage(t, state, {
    '/api/subagents/research/settings': req => {
      const body = req.postDataJSON();
      writes.push(body);
      if (writes.length === 1) return { error: '候选模型已移除，请重新选择。' };
      for (const key of body.task_types || []) {
        research.policies[key] = { node_order: ['provider:c1'], node_models: { 'provider:c1': 'special' },
          inherit_permissions: true, permission_mode: 'workspace_write' };
      }
      return { research };
    },
  });
  await page.locator('[data-research-view=policies]').click();
  const modal = page.locator('#modal');
  await page.getByRole('button', { name: '批量设置节点' }).click();
  for (const name of ['论文撰写与重写', '论文语言润色', 'Core']) {
    await modal.getByRole('checkbox', { name, exact: true }).check();
  }
  await modal.getByRole('button', { name: '应用到 2 类任务' }).click();
  await modal.getByRole('alert').filter({ hasText: /候选模型已移除/ }).waitFor();
  assert.equal(await modal.locator('.rs-batch-targets :checked').count(), 2);
  assert.equal(await modal.getByRole('checkbox', { name: 'Core' }).isChecked(), true);
  await modal.getByLabel('Core 的模型').selectOption('special');
  assert.equal(await modal.getByRole('alert').count(), 0);
  await modal.getByRole('button', { name: '应用到 2 类任务' }).click();
  await modal.waitFor({ state: 'hidden' });
  assert.deepEqual(writes[1], { task_types: ['writing', 'polish'], node_choices: [{ node_id: 'provider:c1', model: 'special' }] });
  await page.getByRole('button', { name: '配置论文语言润色' }).click();
  assert.equal(await modal.locator('[name=permission_mode]').inputValue(), '');
  await modal.locator('[name=instructions]').fill('保持原义');
  await modal.getByRole('button', { name: '保存设置' }).click();
  await modal.waitFor({ state: 'hidden' });
  assert.equal(writes[2].task_type, 'polish');
  assert.equal(writes[2].policy.instructions, '保持原义');
  assert.ok(!('permission_mode' in writes[2].policy));
});

test('task types support drag and keyboard sorting and keep their order after a rejected change', async t => {
  const state = researchFixture(), research = state.rp.research, writes = [];
  research.types.unshift({ id: 'task_x', name: '摘要校对', permission_mode: 'workspace_read', builtin: false });
  research.policies.task_x = { permission_mode: 'workspace_read', instructions: '检查摘要' };
  const page = await researchPage(t, state, {
    '/api/subagents/research/settings': req => {
      const body = req.postDataJSON();
      writes.push(body);
      if (writes.length === 3) return { error: '请刷新后重试。' };
      research.types = body.type_order.map(id => research.types.find(type => type.id === id));
      return { research };
    },
  });
  await page.locator('[data-research-view=policies]').click();
  const rows = page.locator('.rs-policy');
  const grip = page.getByRole('button', { name: '调整顺序 摘要校对' });
  const order = research.types.map(type => type.id);
  assert.equal(await rows.first().locator('small').innerText(), '已配置');
  await grip.dragTo(rows.nth(2));
  await rows.nth(2).getByText('摘要校对').waitFor();
  assert.deepEqual(writes[0], { type_order: [order[1], order[2], order[0], ...order.slice(3)] });
  await grip.press('ArrowUp');
  await rows.nth(1).getByText('摘要校对').waitFor();
  assert.deepEqual(writes[1], { type_order: [order[1], order[0], ...order.slice(2)] });
  assert.equal(await grip.evaluate(node => node === document.activeElement), true);
  await grip.dragTo(rows.first());
  await page.getByText('请刷新后重试。').waitFor();
  assert.equal(await rows.nth(1).locator('strong').innerText(), '摘要校对');
  assert.equal(await page.locator('.rs-policy.dragging,.rs-policy.drop-before,.rs-policy.drop-after').count(), 0);
  await page.getByRole('button', { name: '批量设置节点' }).click();
  assert.equal(await page.locator('.rs-batch-targets strong').nth(1).innerText(), '摘要校对');
});

test('task types can be added, edited and copied with their own node rules', async t => {
  const state = researchFixture(), research = state.rp.research;
  const page = await researchPage(t, state, {
    '/api/subagents/research/settings': req => {
      const { type_definition: def } = req.postDataJSON();
      const id = def.id || 'task_' + research.types.length;
      if (def.id) Object.assign(research.types.find(t => t.id === def.id), def);
      else research.types.push({ id, permission_mode: 'workspace_read', ...def });
      if (def.copy_from) research.policies[id] = research.policies[def.copy_from];
      return { task_type: id, research };
    },
  });
  const modal = page.locator('#modal');
  await page.locator('[data-research-view=policies]').click();
  await page.getByText('＋ 新增任务类型').click();
  await modal.locator('[name=name]').fill('摘要校对');
  await modal.locator('[name=category]').selectOption('writing');
  await modal.locator('[name=purpose]').fill('保留原意');
  await modal.getByRole('button', { name: '保存类型' }).click();
  await modal.getByText('摘要校对 · 节点策略').waitFor();
  await page.keyboard.press('Escape');
  await page.getByRole('button', { name: '编辑类型 摘要校对' }).click();
  await modal.locator('[name=name]').fill('英文摘要校对');
  await modal.getByRole('button', { name: '保存类型' }).click();
  await page.getByRole('button', { name: '配置英文摘要校对' }).waitFor();
  await page.getByRole('button', { name: '复制类型 文献调研' }).click();
  await modal.getByRole('button', { name: '保存类型' }).click();
  await modal.getByText('文献调研（副本） · 节点策略').waitFor();
  assert.equal(await modal.getByRole('checkbox', { name: 'Core' }).isChecked(), true);
});

test('research policy persists order, model, permission, effort, capacity and instructions independent of templates', async t => {
  const state = researchFixture(), saved = [];
  const page = await researchPage(t, state, {
    '/api/subagents/research/settings': req => {
      const body = req.postDataJSON();
      saved.push(body);
      if (body.task_type) state.rp.research.policies[body.task_type] = body.policy;
      return { research: state.rp.research };
    },
  });
  await page.locator('[data-research-view=policies]').click();
  await page.getByRole('button', { name: '配置独立模拟审稿' }).click();
  const dialog = page.locator('#modal');
  await dialog.getByRole('checkbox', { name: 'Core' }).check();
  await dialog.getByRole('checkbox', { name: 'Antigravity App' }).check();
  await dialog.getByRole('button', { name: '上移 Antigravity App' }).click();
  await dialog.getByLabel('Core 的模型').selectOption('special');
  await dialog.locator('[name=effort]').selectOption('high');
  await dialog.locator('[name=max_parallel]').fill('2');
  await dialog.locator('[name=instructions]').fill('只读核验');
  await dialog.getByRole('button', { name: '保存设置' }).click();
  await dialog.waitFor({ state: 'hidden' });
  assert.deepEqual(saved[0], { task_type: 'review', policy: {
    node_order: ['app:antigravity','provider:c1'], node_models: { 'provider:c1': 'special' },
    effort: 'high', max_parallel: 2, permission_mode: 'workspace_read', instructions: '只读核验',
  } });
  assert.deepEqual(await policyCandidates(page, '独立模拟审稿').allTextContents(), ['1、Antigravity App · native', '2、Core · special']);
  await page.getByRole('button', { name: '协作偏好' }).click();
  await dialog.locator('[name=preferences]').fill('核对现有证据');
  await dialog.getByRole('button', { name: '保存设置' }).click();
  await dialog.waitFor({ state: 'hidden' });
  assert.deepEqual(saved[1], { preferences: '核对现有证据' });
  await page.getByRole('button', { name: '配置独立模拟审稿' }).click();
  await dialog.getByRole('button', { name: '恢复默认' }).click();
  await dialog.getByText(/取消这一类型的节点/).waitFor();
  await dialog.getByRole('button', { name: '恢复默认' }).click();
  await dialog.waitFor({ state: 'hidden' });
  assert.deepEqual(saved[2], { task_type: 'review', policy: null });
});

test('research monitoring distinguishes the supervisor snapshot and CPU policy from lead updates', async t => {
  const state = researchFixture();
  state.rp.research.tasks[0].cpu_only = true;
  const pipe = state.rp.pipelines[0];
  pipe.status = 'running';
  pipe.artifacts.research.experiment_pending = 'monitor';
  pipe.artifacts.research.monitor = {state: 'running', stage: '数据核验', counts: {完成: 7, 总计: 9}, updated_at: '2030-01-03T03:00:00Z'};
  const page = await researchPage(t, state);
  await page.locator('.rs-task').getByText('实验监督中').waitFor();
  await page.getByText('运行中 · 数据核验 · 完成 7 · 总计 9').waitFor();
  await page.getByText('项目约定与本次限制').click();
  await page.getByText(/隐藏 CUDA 和 ROCm/).waitFor();
});

test('older pipeline details load on demand and emergency stop requires an explicit click', async t => {
  const state = researchFixture(), stop = [];
  state.rp.summaries = [{ id: 'archived', task_id: 'a2', title: '旧核验', status: 'completed' }];
  const page = await researchPage(t, state, {
    '/api/subagents/pipeline': () => ({ pipeline: { ...state.rp.summaries[0], config: {task_id: 'a2'}, topic: '旧版数据核验摘要', stages: [] } }),
    '/api/subagents/research/stop': req => {
      stop.push(req.postDataJSON());
      state.rp.research.tasks[0].status = 'cancelled';
      return { research_pipelines: state.rp, message: 'ok' };
    },
  });
  await page.getByText('旧版数据核验摘要').waitFor();
  await page.locator('#rs-projects .rs-task button.danger').click();
  assert.equal(stop.length, 0);
  await page.locator('#modal button[type=submit]').click();
  await page.locator('#modal').waitFor({ state: 'hidden' });
  assert.deepEqual(stop, [{ task_id: 'a2' }]);
  await page.locator('.rs-task').getByText('已中止').waitFor();
  for (const width of [1280, 980, 820]) {
    await page.setViewportSize({width, height: 860});
    assert.equal(await page.locator('#sa-pipeline-pane').evaluate(e => e.scrollWidth <= e.clientWidth + 2), true);
  }
});

test('a long model picker in the last template stage scrolls with the form above the save bar', async t => {
  const state = researchFixture();
  state.pool = Array.from({ length: 18 }, (_, i) => ({
    ...state.pool[0], node_id: 'provider:node' + i, name: 'Provider-' + (100000000 + i),
    model: 'model-a', available_models: ['model-a', 'model-b'],
  }));
  state.rp.research.policies.writing = {
    node_choices: ['model-a', 'model-b'].flatMap(model => state.pool.map(n => ({ node_id: n.node_id, model }))),
  };
  const writes = [];
  const page = await researchPage(t, state, {
    '/api/subagents/pipelines/template/save': req => {
      writes.push(req.postDataJSON());
      return { templates: writes };
    },
  });
  await page.setViewportSize({ width: 1200, height: 746 });
  await page.evaluate(() => document.body.classList.add('is-desktop'));
  await page.locator('[data-research-view=templates]').click();
  await page.locator('#sa-pipeline-new-tpl-button').click();
  const modal = page.locator('#modal');
  await modal.locator('[name=name]').fill('两阶段写作');
  await modal.getByRole('button', { name: '＋ 添加新阶段' }).click();
  const stage = modal.locator('.sa-builder-stage').last();
  await stage.getByLabel('科研任务类型').selectOption('writing');
  await stage.locator('summary').click();
  const options = stage.locator('.sa-priority-list input[type=checkbox]');
  await options.first().waitFor();
  assert.equal(await options.count(), 36);
  assert.ok(await options.evaluateAll(inputs => inputs.every(el => el.checked)));
  const reachable = el => {
    const r = el.getBoundingClientRect();
    return document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2) === el;
  };
  assert.ok(await options.first().evaluate(reachable), 'opening the picker reveals the first checkbox');
  // Use a real wheel event over the form margin. Locator.click() would scroll a clipped option into view.
  const formGrid = modal.locator('.form-grid');
  const grid = await formGrid.boundingBox();
  await page.mouse.move(grid.x + 8, grid.y + grid.height / 2);
  await page.mouse.wheel(0, 2000);
  await page.waitForFunction(el => el.scrollTop + el.clientHeight >= el.scrollHeight - 1, await formGrid.elementHandle());
  assert.ok(await options.last().evaluate(reachable), 'the last checkbox is above the save bar');
  const last = await options.last().boundingBox();
  await page.mouse.click(last.x + last.width / 2, last.y + last.height / 2);
  assert.equal(await stage.getByRole('checkbox', { name: state.pool.at(-1).name + ' · model-b' }).isChecked(), false);
  await modal.getByRole('button', { name: '保存流水线模板' }).click();
  await modal.waitFor({ state: 'hidden' });
  assert.deepEqual(writes[0].stages[1].steps[0].node_order, state.pool.map(n => n.node_id));
  assert.deepEqual(writes[0].stages[1].steps[0].node_choices, state.rp.research.policies.writing.node_choices.slice(0, -1));
});

test('new template steps automatically check every available model and track the current policy', { timeout: 22000 }, async t => {
  const state = researchFixture();
  const a = { node_id: 'provider:c1', model: 'default' };
  const alt = { node_id: 'provider:c1', model: 'special' };
  const b = { node_id: 'app:antigravity', model: 'native' };
  state.pool.push({ ...state.pool[0], node_id: 'disabled', name: 'Disabled', enabled: false });
  const unavailable = [{ node_id: 'disabled', model: 'default' }, { ...a, model: 'removed' }];
  state.rp.research.policies.literature = { node_choices: [alt, b, a, ...unavailable] };
  state.rp.templates = [];
  const writes = [];
  const page = await researchPage(t, state, {
    '/api/subagents/pipelines/template/save': req => {
      writes.push(req.postDataJSON());
      state.rp.templates = [{ ...writes.at(-1), id: 'saved' }];
      return { templates: state.rp.templates };
    },
  });
  await page.locator('[data-research-view=templates]').click();
  await page.locator('#sa-pipeline-new-tpl-button').click();
  const modal = page.locator('#modal');
  const scope = modal.locator('.form-grid > .sa-pipe-nodes');
  const steps = modal.locator('.sa-builder-task .sa-pipe-nodes');
  const rows = box => box.locator('.is-selected .sa-choice-model').allTextContents();
  const expand = async box => {
    await box.locator('summary').click();
    await box.getByRole('checkbox').first().waitFor();
  };
  await modal.locator('[name=name]').fill('自动全选测试');
  await expand(scope);
  assert.deepEqual(await rows(scope), ['default', 'special', 'native']);
  assert.equal(await scope.locator('input:disabled:not(:checked)').count(), 2);
  await scope.locator('summary').click();
  await expand(steps.first());
  assert.deepEqual(await rows(steps.first()), ['special', 'native', 'default']);
  assert.equal(await steps.first().locator('input:disabled:not(:checked)').count(), 2);
  await steps.first().getByRole('button', { name: '清空选择' }).click();
  assert.deepEqual(await rows(steps.first()), []);
  await steps.first().getByRole('checkbox', { name: 'Core · default' }).check();
  assert.deepEqual(await rows(steps.first()), ['default']);
  await steps.first().getByRole('button', { name: '恢复全选' }).click();
  assert.deepEqual(await rows(steps.first()), ['special', 'native', 'default']);
  await modal.getByRole('button', { name: '＋ 同阶段任务' }).click();
  await expand(steps.nth(1));
  assert.deepEqual(await rows(steps.nth(1)), ['special', 'native', 'default']);
  await steps.nth(1).getByRole('checkbox', { name: 'Core · special' }).uncheck();
  await modal.getByRole('button', { name: '＋ 添加新阶段' }).click();
  await modal.getByLabel('科研任务类型').last().selectOption('review');
  await expand(steps.last());
  assert.deepEqual(await rows(steps.last()), ['default', 'special', 'native']);
  await modal.getByRole('button', { name: '保存流水线模板' }).click();
  await modal.waitFor({ state: 'hidden' });
  assert.equal(writes[0].node_choices, undefined);
  assert.equal(writes[0].stages[0].steps[0].node_choices, undefined);
  assert.deepEqual(writes[0].stages[0].steps[1].node_choices, [b, a]);
  state.rp.research.policies.literature.node_choices = [a, b];
  await page.reload();
  await page.evaluate(() => window.AgentSwitchDesktop.navigate('subagents'));
  await page.locator('#sa-pipeline-tab').click();
  await page.locator('[data-research-view=templates]').click();
  await page.getByRole('button', { name: '编辑模板' }).click();
  await expand(steps.first());
  assert.deepEqual(await rows(steps.first()), ['default', 'native']);
  await expand(steps.nth(1));
  assert.deepEqual(await rows(steps.nth(1)), ['native', 'default']);
});

test('templates independently check, interleave and reopen individual models without editing policy', async t => {
  const state = researchFixture();
  const a = { node_id: 'provider:c1', model: 'default' };
  const alt = { node_id: 'provider:c1', model: 'special' };
  const b = { node_id: 'app:antigravity', model: 'native' };
  state.rp.research.policies.literature = { node_choices: [a, alt, b] };
  const writes = [];
  const page = await researchPage(t, state, {
    '/api/subagents/pipelines/template/save': req => {
      writes.push(req.postDataJSON());
      state.rp.templates = [{ ...writes.at(-1), id: 'saved' }];
      return { templates: state.rp.templates };
    },
  });
  await page.locator('[data-research-view=templates]').click();
  await page.locator('#sa-pipeline-new-tpl-button').click();
  const modal = page.locator('#modal');
  const scope = modal.locator('.form-grid > .sa-pipe-nodes');
  const step = modal.locator('.sa-builder-task .sa-pipe-nodes');
  const check = (box, name) => box.getByRole('checkbox', { name, exact: true }).click();
  const save = async () => {
    await modal.getByRole('button', { name: '保存流水线模板' }).click();
    await modal.waitFor({ state: 'hidden' });
  };
  await modal.locator('[name=name]').fill('优先级');
  await scope.locator('summary').click();
  await scope.getByRole('button', { name: '上移 Antigravity App' }).click();
  await scope.locator('summary').click();
  await step.locator('summary').click();
  await step.locator('.is-selected').first().waitFor();
  assert.deepEqual(await step.locator('.is-selected .sa-choice-model').allTextContents(), ['default', 'native', 'special']);
  await step.getByRole('button', { name: '上移 Core · special' }).click();
  await step.getByRole('button', { name: '上移 Core · special' }).click();
  await step.getByRole('button', { name: '下移 Core · default' }).click();
  assert.match(await step.locator('summary').innerText(), /Core · special → Antigravity App · native → Core · default/);
  await save();
  assert.deepEqual(writes[0].node_choices, [a, b, alt]);
  assert.deepEqual(writes[0].stages[0].steps[0].node_choices, [alt, b, a]);
  assert.deepEqual(writes[0].stages[0].steps[0].node_order, [a.node_id, b.node_id]);
  await page.getByRole('button', { name: '编辑模板' }).click();
  await step.locator('summary').click();
  await step.locator('.is-selected').first().waitFor();
  assert.deepEqual(await step.locator('.is-selected .sa-choice-model').allTextContents(), ['special', 'native', 'default']);
  await check(step, 'Core · default');
  await check(step, 'Antigravity App');
  await save();
  assert.deepEqual(writes[1].stages[0].steps[0].node_choices, [alt]);
  await page.getByRole('button', { name: '编辑模板' }).click();
  await step.locator('summary').click();
  await check(step, 'Core · special');
  await save();
  assert.deepEqual(writes[2].stages[0].steps[0].node_order, []);
  assert.equal(writes[2].stages[0].steps[0].node_choices, undefined);
  await page.getByRole('button', { name: '编辑模板' }).click();
  await scope.locator('summary').click();
  await scope.getByRole('button', { name: '清空选择' }).click();
  assert.match(await scope.locator('summary').innerText(), /按任务类型选择/);
  assert.match(await step.locator('summary').innerText(), /Core · default → Core · special → Antigravity App · native/);
  await save();
  assert.deepEqual(writes[3].node_order, []);
  assert.equal(writes[3].node_choices, undefined);
  assert.deepEqual(state.rp.research.policies.literature.node_choices, [a, alt, b]);
});

test('pipeline node order is scoped to the template and step', { timeout: 22000 }, async t => {
  const pool = [
    { node_id: 'app:codex', name: 'Codex App', source_kind: 'app', protocol: 'openai', enabled: true },
    { node_id: 'app:antigravity', name: 'Antigravity App', source_kind: 'app', protocol: 'gemini', enabled: true },
    { node_id: 'provider:a', name: 'Other', source_kind: 'provider', protocol: 'openai', enabled: true },
    { node_id: 'app:missing', name: 'Offline', source_kind: 'app', protocol: 'gemini', enabled: false, unavailable_reason: '未安装' },
  ].map(node => ({ max_permission_mode: 'workspace_write', model: 'test', healthy: true,
    max_concurrency: 1, priority: 1, active_runs: 0, queued_runs: 0, ...node }));
  const templates = [
    { id: 'plan', name: '提纲', builtin: false, default_writing_mode: 'serial',
      stages: [{ title: '提纲', steps: [{ module_id: 'blueprint_spec', task_type: 'theory', preferred_protocol: 'gemini' }] }] },
    { id: 'stale', name: '旧节点', node_order: ['provider:gone'], stages: [{ title: '提纲', steps: [{ module_id: 'blueprint_spec' }] }] },
  ];
  const writes = [];
  const page = await dashboard(t, {
    '/api/subagents/state': () => ({ pool, runs: [], research_pipelines: { templates, research: researchFixture().rp.research, pipelines: [] } }),
    '/api/subagents/pipelines/template/save': req => {
      const body = req.postDataJSON();
      writes.push(body);
      templates.push({ ...body, id: 'custom_1', builtin: false });
      return { templates };
    },
  });
  await page.evaluate(() => window.AgentSwitchDesktop.navigate('subagents'));
  await page.locator('#sa-pipeline-tab').click();
  await page.locator('[data-research-view=templates]').click();
  await page.locator('#sa-pipeline-templates button', { hasText: '复制' }).first().click();
  const modal = page.locator('#modal');
  const order = modal.locator('.sa-pipe-nodes').first();
  await order.locator('summary').click();
  const choose = (scope, name) => scope.getByRole('checkbox', { name, exact: true }).click();
  assert.equal(await order.getByRole('checkbox', { name: 'Offline' }).isDisabled(), true);
  assert.equal(await order.getByRole('checkbox', { name: 'Offline' }).isChecked(), false);
  assert.equal(await order.getByRole('checkbox', { checked: true }).count(), 3);
  await choose(order, 'Other');
  await order.getByRole('button', { name: '上移 Antigravity App' }).click();
  const step = modal.locator('.sa-builder-steps .sa-pipe-nodes').first();
  await step.locator('summary').click();
  await step.getByRole('checkbox').first().waitFor();
  assert.equal(await step.getByRole('checkbox').count(), 2);
  assert.equal(await step.getByRole('checkbox', { checked: true }).count(), 2);
  await choose(step, 'Antigravity App');
  assert.equal(await step.locator('.sa-pipe-model').count(), 0);
  await modal.getByRole('button', { name: '＋ 添加新阶段' }).click();
  await modal.getByRole('button', { name: '＋ 添加新阶段' }).click();
  await modal.getByLabel('科研任务类型').last().selectOption('writing');
  await modal.getByRole('button', { name: '保存流水线模板' }).click();
  await modal.waitFor({ state: 'hidden' });
  assert.deepEqual(writes[0].node_order, ['app:antigravity', 'app:codex']);
  assert.deepEqual(writes[0].stages[0].steps[0].node_order, ['app:codex']);
  assert.equal(writes[0].stages[0].steps[0].node_models, undefined);
  assert.equal(writes[0].stages[0].steps[0].preferred_protocol, 'gemini');

  assert.equal(await page.locator('#sa-pipeline-templates .sa-pipe-stage-meta').count(), 0);
});

test('changing a template task copies policy notes once and inherits unpinned model choices', async t => {
  const state = researchFixture();
  const { research } = state.rp;
  research.types.unshift({ id: 'custom_fig', name: '论文图设计', permission_mode: 'workspace_read' });
  research.policies.custom_fig = { instructions: '先核对原图\n保留标注', node_choices: [
    { node_id: 'provider:c1', model: 'special' }, { node_id: 'app:antigravity', model: 'native' },
    { node_id: 'provider:c1', model: 'default' },
  ] };
  const step = { title: '代码实验', module_id: 'code_experiment', task_type: 'experiment',
    permission_mode: 'full_access', task_category: 'coding', enable_banlist_gate: false,
    node_order: ['provider:old'], node_models: { 'provider:old': 'obsolete' }, custom_instructions: '仅旧步骤' };
  state.rp.templates = [{ id: 'edited', name: '图片增强', stages: [{ title: '绘图前检查', steps: [step] }] }];
  const writes = [];
  const page = await researchPage(t, state, {
    '/api/subagents/pipelines/template/save': req => {
      writes.push(req.postDataJSON());
      state.rp.templates = [writes.at(-1)];
      return { templates: state.rp.templates };
    },
  });
  const open = async () => {
    await page.locator('[data-research-view=templates]').click();
    await page.getByRole('button', { name: '编辑模板' }).click();
  };
  await open();
  const modal = page.locator('#modal');
  const task = modal.getByLabel('科研任务类型');
  const text = modal.locator('textarea');
  const save = async () => {
    await modal.getByRole('button', { name: '保存流水线模板' }).click();
    await modal.waitFor({ state: 'hidden' });
  };
  await task.selectOption('custom_fig');
  assert.equal(await modal.getByLabel('步骤权限').inputValue(), 'workspace_read');
  assert.equal(await text.inputValue(), '先核对原图\n保留标注');
  await text.fill('模板的独立说明');
  await modal.getByRole('button', { name: '重新复制策略要求' }).click();
  assert.equal(await text.inputValue(), '先核对原图\n保留标注');
  const summary = modal.locator('.sa-builder-task summary');
  assert.match(await summary.innerText(), /Core · special → Antigravity App · native → Core · default/);
  await summary.click();
  await modal.getByRole('checkbox', { name: 'Core · special' }).waitFor();
  assert.ok(await modal.getByRole('checkbox', { name: 'Core · default' }).isChecked());
  assert.equal(await modal.getByRole('checkbox', { checked: true }).count(), 3);
  assert.equal(await modal.locator('.sa-pipe-model').count(), 0);
  await text.fill('只按模板绘制');
  await save();
  const updated = writes[0].stages[0].steps[0];
  assert.equal(updated.module_id, 'custom_task');
  assert.equal(updated.task_type, 'custom_fig');
  assert.equal(updated.custom_instructions, '只按模板绘制');
  assert.equal(writes[0].stages[0].title, '绘图前检查');
  assert.deepEqual(updated.node_order, []);
  for (const key of ['node_models', 'task_category', 'enable_banlist_gate']) assert.equal(Object.hasOwn(updated, key), false);
  research.policies.custom_fig = { instructions: '新策略要求', node_order: ['provider:c1'] };
  await page.reload();
  await page.evaluate(() => window.AgentSwitchDesktop.navigate('subagents'));
  await page.locator('#sa-pipeline-tab').click();
  await open();
  assert.doesNotMatch(await summary.innerText(), /special/);
  assert.match(await summary.innerText(), /Core · default/);
  await modal.getByRole('button', { name: /附加要求/ }).click();
  assert.equal(await text.inputValue(), '只按模板绘制');
  await text.fill('');
  await save();
  await open();
  assert.equal(await text.inputValue(), '');
  await task.selectOption('literature');
  await task.selectOption('custom_fig');
  assert.equal(await text.inputValue(), '新策略要求');
});

async function openSingleCheck(page) {
  await page.locator('nav [data-page=model-checks]').click();
  await page.locator('#mc-single-tab').click();
  await page.locator('#mc-fields:enabled').waitFor();
}

function batchFixtures() {
  const codex = {id:'codex_cli', protocol:'responses', efforts:['low','high']};
  const gemini = {id:'gemini_cli', protocol:'gemini', efforts:['low','medium']};
  const a = {id:'provider:a', identity:'version-a', name:'Alpha', client:'codex', model:'common',
    models:['common','alpha-only','common'], platform:'codex_terminal', protocol:'responses', effort:'high',
    platforms:[codex, {...codex,id:'codex_terminal'}, {...codex,id:'api'}], efforts:codex.efforts};
  const b = {id:'provider:b', identity:'version-b', name:'Beta', client:'antigravity', model:'common',
    models:['common','beta-only'], platform:'gemini_cli', protocol:'gemini', effort:'medium',
    platforms:[gemini, {...gemini,id:'api'}], efforts:gemini.efforts};
  const blocked = {...a, id:'provider:c', identity:'version-c', name:'Gamma', models:['common'], disabled:'节点冷却中'};
  const targets = [a, b, blocked, a, {...a, id:'node:endpoint:x', name:'独立节点'}];
  return {targets, routes:{rows:[], total:0, different:0, unknown:0}, history:[], active:null, batch:null};
}

function batchChoice(page, target, model) {
  return page.locator('#mb-rows tr[data-target="provider:' + target + '"][data-model="' + model + '"] input[type=checkbox]');
}

test('model checks batch lists unique client models, respects compatibility, and revalidates selections after refresh', async t => {
  const data = batchFixtures();
  const page = await dashboard(t, {
    '/api/model-checks': () => data,
    '/api/model-checks/routes': () => ({...data.routes, targets:data.targets}),
    '/api/model-checks/models': () => { throw new Error('unexpected catalog request'); },
    '/api/model-checks/batch': () => { throw new Error('unexpected batch'); },
  });
  await page.locator('nav [data-page=model-checks]').click();
  const a = batchChoice(page,'a','common'), b = batchChoice(page,'b','common');
  const blocked = batchChoice(page,'c','common');
  await a.waitFor();
  assert.equal(await page.locator('#mc-fields').isVisible(), false);
  assert.equal(await page.locator('#mb-mode').inputValue(), 'availability');
  assert.equal(await page.locator('#mb-effort').inputValue(), '');
  assert.equal(await page.locator('#mb-rows tr[data-target]').count(), 5);
  assert.equal(await page.locator('#mb-rows input:checked').count(), 0);
  assert.equal(await page.locator('#mb-start').isDisabled(), true);
  assert.equal(await blocked.isDisabled(), true);
  const platform = page.locator('#mb-platform');
  const initial = await platform.inputValue();
  await platform.selectOption('codex_cli');
  assert.ok(await a.isEnabled());
  assert.ok(await b.isDisabled());
  await platform.selectOption(initial);
  await page.locator('#mb-effort').selectOption('high');
  assert.ok(await b.isDisabled());
  await page.locator('#mb-effort').selectOption('');
  await page.locator('#mb-search').fill('common');
  await page.locator('#mb-all').click();
  assert.ok(await a.isChecked());
  assert.ok(await b.isChecked());
  assert.equal(await blocked.isChecked(), false);
  await page.locator('#mb-search').fill('');
  assert.equal(await page.locator('#mb-rows input:checked').count(), 2);
  data.targets = [data.targets[0], {...data.targets[1], identity:'rotated-key', models:['common','new-model']}];
  await page.locator('#mc-refresh').click();
  await batchChoice(page,'b','new-model').waitFor();
  assert.ok(await a.isChecked());
  assert.equal(await b.isChecked(), false);
  await page.locator('#mb-clear').click();
  assert.equal(await page.locator('#mb-rows input:checked').count(), 0);
  assert.ok(await page.locator('#mb-start').isDisabled());
});

test('model checks batch includes hidden selections in every budget, submits once after confirmation and can cancel', async t => {
  const data = batchFixtures();
  const starts = [], cancels = [];
  const items = [
    {target:'provider:a', identity:'version-a', model:'alpha-only', platform:'codex_terminal', effort:''},
    {target:'provider:b', identity:'version-b', model:'beta-only', platform:'gemini_cli', effort:''},
  ];
  const rows = items.map((item, i) => ({...item, name:data.targets[i].name, protocol:data.targets[i].protocol}));
  const page = await dashboard(t, {
    '/api/model-checks': () => data,
    '/api/model-checks/batch': req => {
      starts.push(req.postDataJSON());
      data.active = {...rows[0], id:'job', mode:'both', batch:true, index:0, planned:9, cancelling:false,
        round:1, rounds:1, done:0, step:'准备检测'};
      data.batch = {id:'job', mode:'both', planned:18, state:'running',
        items:[{...rows[0], state:'running'}, {...rows[1], state:'queued'}]};
      return {active:data.active, batch:data.batch};
    },
    '/api/model-checks/progress': () => {
      if (data.active?.cancelling) {
        data.active = null;
        data.batch = {...data.batch, state:'cancelled', items:[{...rows[0],state:'cancelled'}, {...rows[1],state:'skipped'}]};
      }
      return {active:data.active, batch:data.batch, latest:null};
    },
    '/api/model-checks/cancel': req => {
      cancels.push(req.postDataJSON());
      data.active.cancelling = true;
      return {active:data.active};
    },
  });
  await page.locator('nav [data-page=model-checks]').click();
  await batchChoice(page,'a','alpha-only').check();
  await page.locator('#mb-search').fill('beta-only');
  await page.locator('#mb-all').click();
  const dialog = page.getByRole('dialog');
  for (const [mode, count] of [['availability',2], ['fingerprint',6], ['capability',12], ['both',18]]) {
    await page.locator('#mb-mode').selectOption(mode);
    await page.locator('#mb-start').click();
    const text = await dialog.innerText();
    assert.match(text, new RegExp(count + '\\s*次'));
    for (const name of ['Alpha','alpha-only','Beta','beta-only']) assert.ok(text.includes(name), name);
    assert.doesNotMatch(text, /Gamma|独立节点/);
    assert.equal(starts.length, 0);
    if (mode !== 'both') await dialog.getByRole('button', {name:'取消',exact:true}).click();
  }
  await dialog.getByRole('button', {name:'确认并测试'}).click();
  await page.locator('#mb-cancel').waitFor();
  assert.deepEqual(starts, [{mode:'both', items, requests:18}]);
  assert.ok(await page.locator('#mb-start').isDisabled());
  await page.waitForResponse(origin + '/api/model-checks/progress');
  const stopped = page.waitForResponse(response => response.url() === origin + '/api/model-checks/progress'
    && data.batch.state === 'cancelled');
  await page.locator('#mb-cancel').click();
  await stopped;
  await page.locator('#mb-cancel').waitFor({state:'hidden'});
  assert.deepEqual(cancels, [{id:'job'}]);
  assert.equal(starts.length, 1);
  assert.equal(await page.locator('#mb-filter').inputValue(), 'batch');
  assert.match(await page.locator('#mb-rows').innerText(), /已停止/);
  assert.match(await page.locator('#mb-rows').innerText(), /未执行/);
});

test('model checks batch keeps the default platform and shows failed rows even if a site becomes unavailable', async t => {
  const data = batchFixtures(), provider = data.targets[0];
  const item = {target:provider.id, identity:provider.identity, name:provider.name, platform:provider.platform,
    effort:'', model:'common', protocol:provider.protocol};
  const page = await dashboard(t, {
    '/api/model-checks': () => data,
    '/api/model-checks/batch': () => {
      data.active = {...item, id:'job', batch:true, planned:1, done:0, step:'准备检测'};
      data.batch = {id:'job', mode:'availability', planned:1, state:'running', items:[{...item, state:'running'}]};
      return {active:data.active, batch:data.batch};
    },
    '/api/model-checks/progress': () => {
      const report = {...item, id:'r1', batch_id:'job', mode:'availability', timestamp:'2026-12-22T09:01:02Z',
        state:'failed', routes:[], done:0, planned:1, failure:{stage:'http',http_status:429}};
      data.active = null;
      data.batch = {...data.batch, state:'completed', items:[{...item, state:'failed', report}]};
      provider.disabled = '节点冷却中';
      data.history = [report];
      return {active:null, batch:data.batch, latest:report.id};
    },
  });
  await page.locator('nav [data-page=model-checks]').click();
  await batchChoice(page,'a','common').check();
  await page.locator('#mb-start').click();
  await page.getByRole('dialog').getByRole('button', {name:'确认并测试'}).click();
  await page.locator('#mb-summary').waitFor();
  assert.equal(await page.locator('#mb-platform').inputValue(), 'default');
  assert.equal(await page.locator('#mb-rows tr').count(), 1);
  assert.match(await page.locator('#mb-rows').innerText(), /HTTP 429/);
  assert.ok(await batchChoice(page,'a','common').isDisabled());
  assert.ok(await page.locator('#mb-start').isDisabled());
  await page.locator('#mb-filter').selectOption('');
  assert.ok(await batchChoice(page,'b','common').isEnabled());
});

test('model checks batch fetches one catalog only on demand and selects filtered models across pages without testing', async t => {
  const data = batchFixtures(), reads = [];
  const models = Array.from({length:205}, (_, i) => 'catalog-' + String(i).padStart(3, '0'));
  const page = await dashboard(t, {
    '/api/model-checks': () => data,
    '/api/model-checks/models': req => {
      reads.push(req.postDataJSON());
      const provider = data.targets[0];
      provider.configured_models = ['common','alpha-only'];
      provider.models = [...provider.configured_models, ...models];
      return {models:[...models, 'common', models[0]]};
    },
    '/api/providers/save': () => { throw new Error('unexpected provider change'); },
    '/api/model-checks/batch': () => { throw new Error('unexpected batch'); },
  });
  await page.locator('nav [data-page=model-checks]').click();
  await batchChoice(page,'a','common').waitFor();
  assert.ok(await page.locator('#mb-fetch').isDisabled());
  await page.locator('#mb-site').selectOption('provider:a');
  assert.deepEqual(reads, []);
  await page.locator('#mb-fetch').click();
  await page.locator('#mb-pages').waitFor();
  assert.deepEqual(reads, [{target:'provider:a',identity:'version-a'}]);
  await page.locator('#mb-filter').selectOption('untested');
  await page.locator('#mb-search').fill('catalog-');
  await page.locator('#mb-all').check();
  await page.locator('#mb-next').click();
  assert.ok(await page.locator('#mb-rows input:checked').count() > 0);
  assert.equal(await page.locator('#mb-rows input:not(:checked)').count(), 0);
  await page.locator('#mb-clear').click();
  assert.ok(await page.locator('#mb-start').isDisabled());
  await page.locator('#mb-site').selectOption('provider:b');
  assert.equal(await page.locator('#mb-rows tr[data-model]').count(), 0);
  assert.equal(reads.length, 1);
});

test('model checks batch restores completed reports, filters passed and failed rows, and opens evidence without a retest', async t => {
  const data = batchFixtures();
  const provider = data.targets[0];
  const item = {target:provider.id, identity:provider.identity, platform:provider.platform, effort:'',
    name:provider.name, protocol:provider.protocol};
  const record = {...item, id:'success', batch_id:'previous', state:'completed', model:'common', mode:'availability',
    timestamp:'2026-12-22T09:01:02Z', done:1, planned:1, elapsed_ms:2345, routes:[{step:'路径优化',model:'common'}],
    availability:{label:'路径优化',correct:true}};
  const failure = {...record, id:'failure', state:'failed', model:'alpha-only', routes:[], done:0, availability:undefined,
    failure:{stage:'http',http_status:429}, message:'上游返回 HTTP 429。请稍后再试。'};
  data.history = [failure, record];
  data.batch = {id:'previous', mode:'availability', state:'completed', planned:2,
    items:[record, failure].map(report => ({...item, model:report.model, state:report.state, report}))};
  const page = await dashboard(t, {
    '/api/model-checks': () => data,
    '/api/model-checks/batch': () => { throw new Error('unexpected retest'); },
  });
  await page.locator('nav [data-page=model-checks]').click();
  await batchChoice(page,'a','common').waitFor();
  await page.locator('#mb-filter').selectOption('passed');
  assert.equal(await page.locator('#mb-rows tr[data-target]').count(), 1);
  assert.match(await page.locator('#mb-rows').innerText(), /本次可用/);
  await page.locator('#mb-filter').selectOption('failed');
  assert.equal(await page.locator('#mb-rows tr[data-target]').count(), 1);
  assert.match(await page.locator('#mb-rows').innerText(), /alpha-only/);
  await page.locator('#mb-rows tr[data-model="alpha-only"] button').click();
  await page.getByText('上游返回 HTTP 429。请稍后再试。', {exact:true}).waitFor();
});

test('model checks use client providers and the configured CLI, reserve the full budget and require confirmation', async t => {
  const record = { id: 'prev', target: 'provider:x', identity: 'provider-x', state: 'completed',
    suite: 1, name: '服务商 A', model: 'gpt-5.5', effort: 'high', mode: 'both', protocol: 'responses', platform: 'codex_terminal',
    timestamp: '2026-12-21T15:00:00Z', planned: 15, done: 15, input_tokens: 2600, output_tokens: 12000,
    routes: [{model: 'gpt-5.5', effort: 'high', reported: 'medium', step: '数字指纹 1', reasoning: 48}],
    fingerprint: { status: 'inconclusive', candidates: [{model: 'gpt-5.5', score: .37}, {model: 'gpt-5.4', score: .33}],
      detail: '相似度偏低或多个候选接近，无法区分。', valid: 3, bank: 'Dubias · Agent Switch v1' },
    capability: { correct: 4, total: 6, low_total: 6, low_correct: 3, items: [], main_median: 653, low_median: 618,
      pairs: 6, status: 'similar', detail: '高低档推理用量相近，请结合多轮对照判断。' } };
  const config = { model: 'gpt-5.5', models: ['gpt-5.5', 'gpt-5.4'], efforts: ['low', 'high'], effort: 'high',
    protocol: 'responses', disabled: '', platform: 'codex_terminal', client: 'codex',
    platforms: ['api', 'codex_cli', 'codex_terminal'].map(id => ({id, protocol: 'responses', efforts: ['low', 'high']})) };
  const targets = [{ ...config, name: '服务商 B', kind: 'provider', id: 'provider:b', identity: 'b' },
    { ...config, name: '服务商 A', kind: 'provider', id: 'provider:x', identity: 'provider-x' }];
  const provider = { id:'x', name:'服务商 A', client:'codex', model:'gpt-5.5', protocol:'openai',
    base_url:'https://example.test/v1', has_key:true };
  const legacy = {...record, id:'legacy', platform:undefined};
  const pool = [{ node_id: 'endpoint:x', name: '独立公益站 A', source_kind: 'endpoint', enabled: true,
    healthy: true, api_mode: 'codex_cli', model: 'gpt-5.5', protocol: 'openai', max_concurrency: 1 }];
  const routes = {total: 30, unknown: 4, different: 1, rows: [
    {status:'different', name:'独立公益站 A', fields:['型号'], requested:'gpt-5.5', sent:'gpt-5.5', model:'gpt-5.4'}]};
  const submitted = [];
  const active = { id: 'one', target: targets[1].id, name: '服务商 A', model: 'gpt-5.5', platform: 'codex_terminal',
    round: 1, rounds: 3, done: 0, planned: 15, step: '准备检测' };
  let stopped = false;
  const page = await dashboard(t, {
    '/api/state': () => ({ providers: [provider] }),
    '/api/subagents/state': () => ({ pool, runs: [] }),
    '/api/model-checks': () => ({ targets: [...targets, targets[1], {id:'node:endpoint:x'}],
      history: [legacy, record, {...record, id:'other', protocol:'chat'}], routes }),
    '/api/model-checks/start': req => { submitted.push(req.postDataJSON()); return { active }; },
    '/api/model-checks/progress': () => ({active: stopped ? null : active, latest:'prev'}),
    '/api/model-checks/cancel': req => { stopped = req.postDataJSON().id === 'one'; return {active: null}; },
  });
  await page.locator('nav [data-page=subagents]').click();
  await page.locator('#sa-pool-tab').click();
  await page.locator('#sa-pool-list').getByText('独立公益站 A', {exact:true}).waitFor();
  assert.equal(await page.locator('#sa-pool-list').getByRole('button', {name:'模型检测'}).count(), 0);
  await page.evaluate(() => window.AgentSwitchDesktop.navigate('codex'));
  await page.locator('#codex-providers .switch-more').click();
  await page.locator('#codex-providers').getByRole('button', {name:'模型检测'}).click();
  await page.locator('#mc-fields:enabled').waitFor();
  assert.equal(await page.locator('#mc-target').inputValue(), 'provider:x');
  assert.deepEqual(await page.locator('#mc-target option').allTextContents(), ['Codex · 服务商 B', 'Codex · 服务商 A']);
  assert.equal(await page.locator('#mc-platform').inputValue(), 'codex_terminal');
  assert.deepEqual(await page.locator('#mc-platform option').allTextContents(),
    ['Codex Exec CLI', 'Codex CLI（可见终端） · 默认', 'API 直连']);
  assert.match(await page.locator('#mc-platform-hint').textContent(), /失败后不会切换/);
  assert.equal(await page.locator('#mc-mode').inputValue(), 'availability');
  assert.match(await page.locator('#mc-plan').textContent(), /1 次请求/);
  assert.match(await page.locator('#mc-report').textContent(), /尚无本配置的单题结果/);
  await page.locator('#mc-mode').selectOption('fingerprint');
  assert.match(await page.locator('#mc-report').textContent(), /可见终端/);
  assert.match(await page.locator('#mc-plan').textContent(), /3 次请求/);
  assert.match(await page.locator('#mc-report').textContent(), /证据不足/);
  assert.equal(await page.locator('#mc-report meter').count(), 2);
  assert.doesNotMatch(await page.locator('#mc-report').textContent(), /\[object/);
  await page.locator('#mc-route-summary').click();
  assert.match(await page.locator('#mc-routes').innerText(), /型号有差异/);
  await page.locator('#mc-route-summary').click();
  await page.locator('#mc-mode').selectOption('both');
  assert.equal(await page.locator('#mc-anchor option').count(), 2);
  await page.locator('#mc-platform').selectOption('api');
  assert.equal(await page.locator('#mc-anchor').inputValue(), 'legacy');
  assert.match(await page.locator('#mc-report').textContent(), /API 直连/);
  await page.locator('#mc-platform').selectOption('codex_cli');
  assert.equal(await page.locator('#mc-anchor').inputValue(), '');
  await page.locator('#mc-platform').selectOption('codex_terminal');
  await page.locator('#mc-compare').check();
  await page.locator('#mc-repeat').check();
  assert.equal(await page.locator('#mc-anchor').inputValue(), 'prev');
  assert.match(await page.locator('#mc-plan').textContent(), /45 次请求/);
  await page.locator('#mc-start').click();
  assert.equal(submitted.length, 0);
  assert.match(await page.getByRole('dialog').innerText(), /可见终端.*Open restricted.*Use existing model.*仍可能触发风控.*不会改用 API 直连/s);
  await page.getByRole('dialog').getByText('确认并开始').click();
  await page.locator('#mc-progress button').waitFor();
  assert.deepEqual(submitted, [{target:'provider:x', identity:'provider-x', platform:'codex_terminal', model:'gpt-5.5', effort:'high',
    mode:'both', compare:true, repeat:true, requests:45, anchor:'prev'}]);
  await page.locator('#mc-progress button').click();
  await page.locator('#mc-fields:enabled').waitFor();
  assert.ok(stopped);
  await page.locator('#mc-effort').selectOption('low');
  assert.equal(await page.locator('#mc-compare').isChecked(), false);
  assert.equal(await page.locator('#mc-anchor').inputValue(), '');
});

test('model checks run a single availability task only after consent and clear other mode settings', async t => {
  const api = {id:'api', protocol:'chat', efforts:['high', 'low']};
  const t1 = { name:'服务商 A', client:'claude', id:'provider:a', identity:'a', model:'m', models:['m'],
    platform:'api', platforms:[api], effort:'high', protocol:'chat' };
  const previous = { id:'history', target:t1.id, identity:t1.identity, name:t1.name, protocol:'chat', model:'m', effort:'high',
    suite:1, mode:'capability', capability:{correct:5, total:6, items:[]}, timestamp:'2026-12-20T09:01:02Z', routes:[], state:'completed' };
  const calls = [];
  const page = await dashboard(t, {
    '/api/model-checks': () => ({targets:[t1], history:[previous], routes:{rows:[], total:0, different:0, unknown:0}}),
    '/api/model-checks/start': req => { calls.push(req.postDataJSON()); return {active:null}; },
  });
  await openSingleCheck(page);
  await page.locator('#mc-mode').selectOption('both');
  await page.locator('#mc-compare').check();
  await page.locator('#mc-repeat').check();
  assert.equal(await page.locator('#mc-anchor').inputValue(), previous.id);
  await page.locator('#mc-mode').selectOption('availability');
  assert.match(await page.locator('#mc-plan').textContent(), /1 次请求.*额度/);
  assert.match(await page.locator('#mc-limit').textContent(), /路径优化.*风控/);
  for (const id of ['mc-anchor','mc-compare','mc-repeat']) {
    assert.equal(await page.locator('#'+id).isDisabled(), true);
    assert.equal(await page.locator('#'+id).isVisible(), false);
  }
  assert.equal(await page.locator('#mc-anchor').inputValue(), '');
  assert.equal(await page.locator('#mc-repeat').isChecked(), false);
  assert.equal(await page.locator('#mc-compare').isChecked(), false);
  await page.locator('#mc-start').click();
  assert.equal(calls.length, 0);
  assert.match(await page.getByRole('dialog').innerText(), /1 次请求.*路径优化.*不自动复测.*风控/s);
  await page.getByRole('dialog').getByText('确认并开始').click();
  await page.locator('#modal').waitFor({state:'hidden'});
  assert.deepEqual(calls, [{target:'provider:a',identity:'a',model:'m',effort:'high',platform:'api',
    mode:'availability',compare:false,repeat:false,requests:1,anchor:''}]);
});

test('model checks summarize only current, non-cancelled availability results and separate answer, route and failure evidence', async t => {
  const api = {id:'api', protocol:'responses', efforts:['low','high']};
  const cli = {...api, id:'codex_cli'};
  const provider = { name:'服务商 A', client:'codex', id:'provider:a', identity:'key-a', model:'m1',
    models:['m1','m2','untested'], platform:cli.id, platforms:[cli,api], effort:'high', protocol:api.protocol };
  const second = {...provider, name:'服务商 B', id:'provider:b', identity:'key-b', disabled:'余额已达保底保留线'};
  const base = { target:provider.id, identity:provider.identity, name:provider.name, protocol:api.protocol, model:'m1', effort:'high',
    mode:'availability', platform:cli.id, availability:{label:'路径优化', correct:true}, timestamp:'2026-12-20T09:01:02Z',
    routes:[{model:'m1',step:'路径优化'}], done:1, planned:1, elapsed_ms:3210, state:'completed' };
  const rows = [
    {...base, state:'cancelled', availability:undefined},
    {...base, identity:'old-key', model:'old-secret'},
    {...base, platform:'api', protocol:'chat', model:'old-protocol'},
    {...base, target:'provider:removed', model:'removed'},
    base,
    {...base, state:'failed', failure:{stage:'http',http_status:404}, availability:undefined},
    {...base, effort:'low', routes:[{model:'other'}], model_difference:true},
    {...base, platform:'api', routes:[{}]},
    {...base, target:second.id, identity:second.identity, name:second.name, availability:{label:'路径优化',correct:false}},
    ...['local','network','http','response','client','internal',null].map((stage,i) => ({
      ...base, model:'error-'+i, state:'failed', availability:undefined, routes:[], done:0, elapsed_ms:123,
      failure:stage ? {stage, http_status:stage === 'http' ? 403 : ['response','client'].includes(stage) ? 200 : undefined} : undefined,
      message:'安全提示 '+i,
    })),
  ];
  const page = await dashboard(t, {
    '/api/model-checks': () => ({targets:[provider,second], history:rows.map((r,i)=>({...r,id:String(i)})),
      routes:{rows:[], total:0, different:0, unknown:0}}),
    '/api/model-checks/start': () => { throw new Error('unexpected probe'); },
  });
  await openSingleCheck(page);
  assert.match(await page.locator('#mc-target').textContent(), /本地受限/);
  assert.match(await page.locator('#mc-badge').innerText(), /已停止/);
  const list = page.locator('#mc-recent-list');
  assert.equal(await list.locator('button').count(), 11);
  assert.doesNotMatch(await list.innerText(), /old-secret|old-protocol|removed|untested|已停止|404/);
  assert.match(await list.innerText(), /本次可用.*型号不符.*型号未报告.*未通过.*当前本地受限/s);
  await list.getByText('本次可用').click();
  assert.match(await page.locator('#mc-report').innerText(), /3.2 秒.*路径优化.*答对/s);
  await list.getByText(/未通过/).click();
  assert.match(await page.locator('#mc-report').innerText(), /格式不符.*不能据此判断站点不可用/);
  assert.equal(await page.locator('#mc-target').inputValue(), provider.id);
  const labels = ['本题未发出','连接异常','HTTP 403 请求被拒','响应不完整','客户端未完成','检测异常','未完成'];
  for (const [i,label] of labels.entries()) {
    await list.getByText('error-'+i, {exact:true}).click();
    assert.equal(await page.locator('#mc-badge').innerText(), label);
    assert.match(await page.locator('#mc-report').innerText(), new RegExp('123 毫秒.*安全提示 '+i,'s'));
    if (i === 3 || i === 4) assert.match(await page.locator('#mc-report').innerText(), /HTTP 200/);
  }
  await page.locator('#mc-same-model').check();
  assert.equal(await list.locator('button').count(), 4);
  await page.locator('#mc-model').selectOption('untested');
  assert.equal(await list.locator('button').count(), 0);
  assert.match(await list.innerText(), /暂无单题实测/);
});

test('model checks restore an active mode on re-entry and mark only the failed task as unsent', async t => {
  const api = {id:'api', protocol:'chat', efforts:[]};
  const target = {name:'Example', client:'claude', id:'provider:x', identity:'x', model:'test', models:['test'],
    platform:'api', platforms:[api], protocol:'chat', effort:''};
  const active = { id:'job', target:target.id, name:target.name, platform:'api', model:'test', mode:'both',
    round:1, rounds:1, planned:9, done:2, step:'指纹 3' };
  const record = {...active, id:'prev', state:'failed', identity:'x', protocol:'chat', effort:'',
    failure:{stage:'local'}, routes:[{step:'指纹 1',model:'test'},{step:'指纹 2',model:'test'}]};
  const page = await dashboard(t, {
    '/api/model-checks': () => ({active, targets:[target], history:[record], routes:{rows:[],total:0,different:0,unknown:0}}),
    '/api/model-checks/progress': () => ({active,latest:'prev'}),
  });
  await page.locator('nav [data-page=model-checks]').click();
  await page.locator('#mc-progress button').waitFor();
  assert.equal(await page.locator('#mc-mode').inputValue(), 'both');
  assert.match(await page.locator('#mc-report').innerText(), /本题在本地停止.*已应答 2\/9/s);
});

test('model checks refresh local providers, isolate pending model fetches and never change saved defaults', async t => {
  const routes = {total:0, different:0, unknown:0, rows:[]};
  const common = { model:'base', models:['base', 'other'], efforts:['high', 'low'], effort:'high', disabled:'' };
  const gemini = { ...common, name:'Gemini A', id:'provider:a', identity:'a', client:'antigravity',
    protocol:'gemini', platform:'gemini_cli', platforms:[{id:'gemini_cli', protocol:'gemini', efforts:common.efforts}] };
  const chat = { ...common, name:'Chat B', id:'provider:b', identity:'b', client:'antigravity',
    protocol:'responses', platform:'codex_cli', platforms:[
      {id:'codex_cli', protocol:'responses', efforts:common.efforts}, {id:'api', protocol:'chat', efforts:['high']}] };
  let targets = [gemini, chat];
  const seen = [], starts = [], waiting = deferred(), requested = deferred();
  t.after(waiting.resolve);
  const page = await dashboard(t, {
    '/api/model-checks': () => ({targets, routes, history:[]}),
    '/api/model-checks/routes': () => ({...routes, targets}),
    '/api/model-checks/models': async req => {
      seen.push(req.postDataJSON());
      if (seen.length === 1) { requested.resolve(); return waiting.promise; }
      if (seen.length === 2) return {models:['new', 'base', 'new']};
      return {error:'获取目录失败'};
    },
    '/api/providers/save': () => { throw new Error('unexpected provider save'); },
    '/api/model-checks/start': req => { starts.push(req.postDataJSON()); return {active:null}; },
  });
  await openSingleCheck(page);
  assert.match(await page.locator('#mc-platform').textContent(), /Gemini CLI/);
  assert.deepEqual(seen, []);
  await page.locator('#mc-fetch').click();
  await requested.promise;
  assert.equal(await page.locator('#mc-start').isDisabled(), true);
  await page.locator('#mc-target').selectOption(chat.id);
  assert.equal(await page.locator('#mc-platform').inputValue(), 'codex_cli');
  assert.equal(await page.locator('#mc-protocol').textContent(), 'Responses');
  await page.locator('#mc-fetch').click();
  await page.locator('#mc-model option[value=new]').waitFor({state:'attached'});
  await page.locator('#mc-model').selectOption('new');
  const delayed = page.waitForResponse(origin + '/api/model-checks/models');
  waiting.resolve({models:['stale']});
  await delayed;
  await page.locator('#mc-mode').selectOption('capability');
  await page.locator('#mc-compare').check();
  await page.locator('#mc-platform').selectOption('api');
  assert.equal(await page.locator('#mc-protocol').textContent(), 'Chat Completions');
  assert.equal(await page.locator('#mc-compare').isChecked(), false);
  assert.equal(await page.locator('#mc-compare').isDisabled(), true);
  assert.deepEqual(await page.locator('#mc-model option').allTextContents(), ['base', 'other', 'new']);
  targets = [chat, {...gemini, name:'Updated'}];
  await page.locator('#refresh-button').click();
  await page.locator('#mc-target option', {hasText:'Updated'}).waitFor({state:'attached'});
  assert.equal(await page.locator('#mc-target').inputValue(), chat.id);
  assert.equal(await page.locator('#mc-model').inputValue(), 'new');
  assert.equal(await page.locator('#mc-platform').inputValue(), 'api');
  assert.deepEqual(seen, [{target:gemini.id,identity:'a'}, {target:chat.id,identity:'b'}]);
  await page.locator('#mc-fetch').click();
  await page.locator('#mc-fetch-status', {hasText:'获取目录失败'}).waitFor();
  assert.equal(await page.locator('#mc-model').inputValue(), 'new');
  await page.locator('#mc-start').click();
  await page.getByRole('dialog').getByText('确认并开始').click();
  await page.locator('#modal').waitFor({state:'hidden'});
  assert.deepEqual(starts, [{target:chat.id, identity:'b', platform:'api', model:'new', effort:'high',
    mode:'capability', compare:false, repeat:false, requests:6, anchor:''}]);
  await page.locator('#mc-target').selectOption(gemini.id);
  assert.deepEqual(await page.locator('#mc-model option').allTextContents(), gemini.models);
});

test('model checks without configured targets cannot issue requests', async t => {
  const page = await dashboard(t, { '/api/model-checks': () => ({
    targets: [], history: [], routes: {total:0, different:0, unknown:0, rows:[]}
  }) });
  await openSingleCheck(page);
  assert.equal(await page.locator('#mc-start').isDisabled(), true);
  assert.equal(await page.locator('#mc-fetch').isDisabled(), true);
  assert.match(await page.locator('#mc-plan').textContent(), /暂无客户端服务商/);
});

test('model checks do not silently fall back to a direct request when the CLI option disappears', async t => {
  const routes = {total:0, different:0, unknown:0, rows:[]};
  const cli = { id:'codex_cli', protocol:'responses', efforts:['low'] };
  const direct = { ...cli, id:'api' };
  const provider = { name:'服务商', client:'codex', id:'provider:x', identity:'original', model:'base',
    models:['base'], platform:cli.id, platforms:[cli, direct], efforts:cli.efforts, protocol:cli.protocol };
  const page = await dashboard(t, {
    '/api/model-checks': () => ({targets:[provider], routes, history:[]}),
    '/api/model-checks/routes': () => ({ ...routes, targets:[{...provider, platform:'api', platforms:[direct]}] }),
  });
  await openSingleCheck(page);
  assert.equal(await page.locator('#mc-platform').inputValue(), cli.id);
  await page.locator('#refresh-button').click();
  await page.locator('#mc-platform option[value=codex_cli]').waitFor({state:'detached'});
  assert.equal(await page.locator('#mc-platform').inputValue(), '');
  assert.equal(await page.locator('#mc-start').isDisabled(), true);
  await page.locator('#mc-platform').selectOption('api');
  assert.equal(await page.locator('#mc-start').isEnabled(), true);
});
