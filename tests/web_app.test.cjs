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
    } else if (['/', '/app.js', '/style.css', '/codex.png', '/antigravity.svg', '/devin.svg'].includes(pathname)) {
      await route.fulfill({ path: path.join(web, pathname === '/' ? 'index.html' : pathname.slice(1)) });
    } else {
      await route.fulfill({ json: {} });
    }
  });
  await page.goto(origin + '/#token=fixture');
  await page.locator('#connection:not(.connecting):not(.error)').waitFor();
  return page;
}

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
  assert.equal(await page.locator('#sa-pool-enable-gemini-button').isVisible(), false);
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

test('research pipeline studio supports serial/parallel writing modes, custom template builder, and Gemini batch enable', { timeout: 15000 }, async t => {
  const savedTemplates = [];
  const startedPayloads = [];
  const batchPayloads = [];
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
      name: 'Anyrouter-Gemini', base_url: 'https://anyrouter.top', domain: 'anyrouter.top',
      protocol: 'gemini', api_mode: 'gemini_cli', model: 'gemini-4-neon', available_models: ['gemini-4-neon'],
      enabled: false, max_concurrency: 1, priority: 45, cooldown_seconds: 60, reserve_quota_usd: 0,
      max_permission_mode: 'full_access', healthy: true, active_runs: 0, queued_runs: 0,
    },
  ];
  const templates = [
    {
      id: 'preset_exp_to_paper', name: '已有实验 → 自动成文与排版流水线', builtin: true,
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
        modules: [
          { id: 'blueprint_spec', code: 'M2', name: '方案构思与全文蓝图' },
          { id: 'section_writer', code: 'M5', name: '分章节主笔撰稿' },
          { id: 'cross_review', code: 'M7', name: '跨模型双盲审稿挑刺' },
        ],
        templates,
        pipelines: [],
        pool_summary: { enabled_openai: 1, enabled_gemini: 0, unenabled_gemini: 1 },
      },
      mcp: {},
    }),
    '/api/subagents/pool/batch-enable': async req => {
      batchPayloads.push(req.postDataJSON());
      basePool[1].enabled = true;
      return { enabled_count: 1, pool: basePool, message: '已批量启用 1 个节点。' };
    },
    '/api/subagents/pipelines/template/save': async req => {
      const body = req.postDataJSON();
      savedTemplates.push(body);
      templates.push({ ...body, id: 'custom_1', builtin: false });
      return { template: templates.at(-1), templates, message: '模板已保存。' };
    },
    '/api/subagents/pipelines/start': async req => {
      const body = req.postDataJSON();
      startedPayloads.push(body);
      const pipe = {
        id: 'pipe123', title: body.title || '测试流水线', status: 'running',
        current_stage_idx: 0, completed_stages: 0, stage_count: 2,
        current_action: 'M2 执行中', workspace_dir: body.workspace_dir, topic: body.topic,
        config: { writing_mode: body.writing_mode, language: body.language, manuscript_format: body.manuscript_format },
        stages: templates[0].stages, artifacts: {},
      };
      return { pipeline: pipe, research_pipelines: { modules: [], templates, pipelines: [pipe], pool_summary: { enabled_openai: 1, enabled_gemini: 1, unenabled_gemini: 0 } }, message: '已启动。' };
    },
  });

  await page.evaluate(() => window.AgentSwitchDesktop.navigate('subagents'));
  await page.locator('#sa-pipeline-tab').click();

  // Verify Gemini one-click batch enable button appears and works
  const gemBtn = page.locator('#sa-pipeline-enable-gemini-button');
  await gemBtn.waitFor({ state: 'visible' });
  await gemBtn.click();
  assert.equal(batchPayloads.length, 1);
  assert.equal(batchPayloads[0].protocol, 'gemini');

  // Create a custom pipeline template
  await page.locator('#sa-pipeline-new-tpl-button').click();
  const modal = page.locator('#modal');
  await modal.locator('input[name=name]').fill('精简串行成文模板');
  await modal.getByRole('button', { name: '保存流水线模板' }).click();
  await modal.waitFor({ state: 'hidden' });
  assert.equal(savedTemplates.length, 1);
  assert.equal(savedTemplates[0].default_writing_mode, 'serial');

  // Start pipeline and verify default serial writing mode & switching to parallel works
  await page.locator('#sa-pipeline-start-button').click();
  assert.equal(await modal.locator('select[name=writing_mode]').inputValue(), 'serial');
  await modal.locator('input[name=workspace_dir]').fill('E:\\Papers\\Demo');
  await modal.locator('textarea[name=topic]').fill('研究高效流式图异常检测方法');
  await modal.getByRole('button', { name: '启动流水线' }).click();
  await modal.waitFor({ state: 'hidden' });
  assert.equal(startedPayloads.length, 1);
  assert.equal(startedPayloads[0].writing_mode, 'serial');
  assert.equal(startedPayloads[0].workspace_dir, 'E:\\Papers\\Demo');
});

test('pipeline node order is scoped to the template, run and step', { timeout: 22000 }, async t => {
  const pool = [
    { node_id: 'app:codex', name: 'Codex App', source_kind: 'app', protocol: 'openai', enabled: true },
    { node_id: 'app:antigravity', name: 'Antigravity App', source_kind: 'app', protocol: 'gemini', enabled: true },
    { node_id: 'provider:a', name: 'Other', source_kind: 'provider', protocol: 'openai', enabled: true },
    { node_id: 'app:missing', name: 'Offline', source_kind: 'app', protocol: 'gemini', enabled: false, unavailable_reason: '未安装' },
  ].map(node => ({ max_permission_mode: 'workspace_write', model: 'test', healthy: true,
    max_concurrency: 1, priority: 1, active_runs: 0, queued_runs: 0, ...node }));
  const templates = [
    { id: 'preset_exp_to_paper', name: '预设', builtin: true, default_writing_mode: 'serial',
      stages: [{ title: '提纲', steps: [{ module_id: 'blueprint_spec', preferred_protocol: 'gemini' }] }] },
    { id: 'stale', name: '旧节点', node_order: ['provider:gone'], stages: [{ title: '提纲', steps: [{ module_id: 'blueprint_spec' }] }] },
  ];
  const writes = [], starts = [];
  const page = await dashboard(t, {
    '/api/subagents/state': () => ({ pool, runs: [], research_pipelines: { templates, pipelines: [] } }),
    '/api/subagents/pipelines/template/save': req => {
      const body = req.postDataJSON();
      writes.push(body);
      templates.push({ ...body, id: 'custom_1', builtin: false });
      return { templates };
    },
    '/api/subagents/pipelines/start': req => {
      const body = req.postDataJSON();
      starts.push(body);
      const pipeline = { id: 'run1', title: 'Demo', status: 'running', config: { node_order: body.node_order }, stages: body.stages };
      return { pipeline, research_pipelines: { templates, pipelines: [pipeline] } };
    },
  });
  await page.evaluate(() => window.AgentSwitchDesktop.navigate('subagents'));
  await page.locator('#sa-pipeline-tab').click();
  await page.locator('#sa-pipeline-templates button', { hasText: '基于此自定义' }).click();
  const modal = page.locator('#modal');
  const order = modal.locator('.sa-pipe-nodes').first();
  const choose = (scope, name) => scope.getByRole('checkbox', { name, exact: true }).click();
  assert.equal(await order.getByRole('checkbox', { name: 'Offline' }).isDisabled(), true);
  await choose(order, 'Codex App');
  await choose(order, 'Antigravity App');
  await order.getByRole('button', { name: '上移 Antigravity App' }).click();
  const step = modal.locator('.sa-builder-steps .sa-pipe-nodes').first();
  await step.locator('summary').click();
  await step.getByRole('checkbox').first().waitFor();
  assert.equal(await step.getByRole('checkbox').count(), 2);
  await choose(step, 'Codex App');
  await modal.getByRole('button', { name: '＋ 添加新阶段' }).click();
  await modal.getByRole('button', { name: '＋ 添加新阶段' }).click();
  await modal.locator('.sa-builder-step').last().locator('select').last().selectOption('parallel');
  await modal.getByRole('button', { name: '保存流水线模板' }).click();
  await modal.waitFor({ state: 'hidden' });
  assert.deepEqual(writes[0].node_order, ['app:antigravity', 'app:codex']);
  assert.deepEqual(writes[0].stages[0].steps[0].node_order, ['app:codex']);
  assert.equal(writes[0].stages[0].steps[0].preferred_protocol, 'gemini');

  await page.locator('#sa-pipeline-start-button').click();
  const template = modal.locator('select[name=template_id]');
  assert.equal(await order.getByRole('checkbox', { checked: true }).count(), 0);
  await choose(order, 'Other');
  await template.selectOption('stale');
  await order.getByRole('checkbox', { name: 'provider:gone', checked: true }).waitFor();
  await modal.locator('input[name=workspace_dir]').fill('E:\\Papers\\Demo');
  await modal.locator('textarea[name=topic]').fill('Demo');
  const submit = modal.getByRole('button', { name: '启动流水线' });
  await submit.click();
  await modal.locator('.modal-error').filter({ hasText: '均不可用' }).waitFor();
  assert.equal(starts.length, 0);
  await template.selectOption('custom_1');
  assert.equal(await modal.locator('select[name=writing_mode]').inputValue(), 'by_step');
  assert.deepEqual(await order.locator('.is-selected strong').allTextContents(), ['Antigravity App', 'Codex App']);
  await choose(order, 'Codex App');
  await submit.click();
  await modal.locator('.modal-error').filter({ hasText: '未勾选' }).waitFor();
  assert.equal(starts.length, 0);
  await choose(order, 'Codex App');
  await order.getByRole('button', { name: '下移 Antigravity App' }).click();
  const runStep = modal.locator('.sa-dispatch-iso .sa-pipe-nodes').first();
  await runStep.locator('summary').click();
  await choose(runStep, 'Antigravity App');
  await choose(runStep, 'Codex App');
  await submit.click();
  await modal.waitFor({ state: 'hidden' });
  assert.deepEqual(starts[0].node_order, ['app:codex', 'app:antigravity']);
  assert.deepEqual(starts[0].stages[0].steps[0].node_order, ['app:antigravity']);
  assert.equal(Object.hasOwn(starts[0], 'writing_mode'), false);
  await page.locator('#sa-pipeline-detail .sa-detail-facts').getByText('Codex App → Antigravity App').waitFor();
  await page.locator('#sa-pipeline-templates').getByText('节点优先顺序 · Antigravity App → Codex App').waitFor();
});

test('editing a normalized pipeline step applies the new module defaults and keeps its node order', { timeout: 12000 }, async t => {
  const modules = [
    { id: 'code_experiment', code: 'M3', name: '代码实验', default_permission: 'full_access' },
    { id: 'section_writer', code: 'M5', name: '撰稿', default_permission: 'workspace_write' },
  ];
  const step = { title: '代码实验', module_id: 'code_experiment', permission_mode: 'full_access', task_category: 'coding',
    enable_banlist_gate: false, node_order: ['provider:old'], custom_instructions: '检查数据来源' };
  const templates = [{ id: 'edited', name: '自定义模板', default_writing_mode: 'parallel', stages: [{ title: '代码实验', steps: [step] }] }];
  let saved;
  const page = await dashboard(t, {
    '/api/subagents/state': () => ({ pool: [], runs: [], research_pipelines: { modules, templates, pipelines: [] } }),
    '/api/subagents/pipelines/template/save': req => {
      saved = req.postDataJSON();
      return { templates };
    },
  });
  await page.evaluate(() => window.AgentSwitchDesktop.navigate('subagents'));
  await page.locator('#sa-pipeline-tab').click();
  await page.getByRole('button', { name: '编辑编排' }).click();
  const modal = page.locator('#modal');
  await modal.locator('.sa-builder-step select').first().selectOption('section_writer');
  await modal.locator('.sa-builder-steps summary').filter({ hasText: '工作区修改' }).waitFor();
  assert.equal(await modal.locator('.sa-builder-step select').last().inputValue(), 'parallel');
  await modal.getByRole('button', { name: '保存流水线模板' }).click();
  await modal.waitFor({ state: 'hidden' });
  const updated = saved.stages[0].steps[0];
  assert.equal(updated.module_id, 'section_writer');
  assert.equal(updated.custom_instructions, step.custom_instructions);
  assert.deepEqual(updated.node_order, ['provider:old']);
  for (const key of ['permission_mode', 'task_category', 'enable_banlist_gate']) {
    assert.equal(Object.hasOwn(updated, key), false);
  }
});
