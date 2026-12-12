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

test('research pipeline studio keeps custom writing modes and removes both Gemini shortcuts', { timeout: 15000 }, async t => {
  const savedTemplates = [];
  const startedPayloads = [];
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

  assert.equal(await page.locator('#sa-pipeline-enable-gemini-button, #sa-pool-enable-gemini-button').count(), 0);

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

test('method paper pipeline preserves stage contracts, edits models and rounds, resumes handoffs and allows recreation', { timeout: 26000 }, async t => {
  const { pool, factory, rp } = methodFixture();
  const writes = [], starts = [], resumes = [];
  const page = await dashboard(t, {
    '/api/subagents/state': () => ({ pool, runs: [], research_pipelines: rp }),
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
    '/api/subagents/pipelines/start': req => {
      const body = req.postDataJSON();
      starts.push(body);
      const pipeline = {
        id: 'demo', title: '实验进度', status: 'awaiting_agent', current_stage_idx: 1, config: body, stages: body.stages,
        artifacts: { research: { phase: '继续实验', experiment_round: 1, review_round: 0, handoff_id: 'handoff',
          protocol: { method: 'A', benchmark: 'data', metric: 'MAE', aggregation: 'mean', direction: 'min', baselines: ['B'] },
          rank: 2, history: [{ stage: 2, round: 1, decision: 'ready', summary: '首轮实验完成', model: 'special', node_id: 'provider:c1', rank: 2, commits: ['1234567890ab'] },
            { stage: 3, round: 1, decision: 'improve', summary: '优化计算方法', commits: [] }] } },
      };
      rp.pipelines = [pipeline];
      return { pipeline, research_pipelines: rp };
    },
    '/api/subagents/pipelines/resume': req => {
      resumes.push(req.postDataJSON());
      rp.pipelines[0].status = 'completed';
      return { research_pipelines: rp };
    },
  });
  await page.evaluate(() => window.AgentSwitchDesktop.navigate('subagents'));
  await page.locator('#sa-pipeline-tab').click();
  const card = page.locator('#sa-pipeline-templates article').first();
  const modal = page.locator('#modal');
  const button = (scope, name) => scope.getByRole('button', { name, exact: true });
  const submit = async name => {
    await button(modal, name).click();
    await modal.waitFor({ state: 'hidden' });
  };
  await card.getByText(/综合第一/).waitFor();
  assert.equal(await card.locator('.sa-method-flow li').count(), 7);
  await button(card, '编辑编排').click();
  assert.equal(await modal.locator('.sa-builder-stage').count(), 0);
  assert.equal(await modal.locator('[name=git_commit]').isChecked(), true);
  const stages = modal.locator('.sa-dispatch-iso .sa-pipe-nodes');
  const step = stages.nth(1);
  const execution = step.getByLabel('执行方式');
  assert.deepEqual(await stages.evaluateAll(cards => cards.map(c => !!c.querySelector('.sa-method-mode'))),
    [false, true, false, true, false, true, true]);
  await step.locator('summary').click();
  await step.getByRole('checkbox', { name: 'Antigravity App' }).waitFor();
  assert.equal(await step.getByRole('checkbox', { name: 'Antigravity App' }).isDisabled(), true);
  await step.getByRole('checkbox', { name: 'Core' }).check();
  await step.getByLabel('Core 的模型').selectOption('special');
  await step.locator('textarea').fill('复用现有基准');
  assert.equal(await execution.inputValue(), 'workspace_write');
  await execution.selectOption('full_access');
  assert.equal(await step.getByRole('checkbox', { name: 'Core' }).count(), 0);
  const agy = step.getByRole('checkbox', { name: 'Antigravity App' });
  await agy.waitFor();
  assert.equal(await agy.isChecked(), true);
  assert.equal(await agy.isDisabled(), true);
  await step.getByLabel('Antigravity App 的模型').fill('gemini-special');
  await execution.selectOption('workspace_write');
  assert.equal(await step.getByLabel('Core 的模型').inputValue(), 'special');
  assert.equal(await modal.locator('.sa-method-access').isVisible(), false);
  const draft = stages.nth(3);
  await draft.locator('summary').click();
  await draft.getByLabel('执行方式').selectOption('full_access');
  await draft.getByLabel('Antigravity App 的模型').fill('gemini-draft');
  assert.match(await modal.locator('.sa-method-access').innerText(), /第 4 阶段.*完全访问.*\n.*工作区外.*保存后/);
  await modal.locator('[name=max_experiment_rounds]').fill('7');
  await modal.locator('[name=monitor_minutes]').fill('45');
  await submit('保存流水线模板');
  assert.equal(writes[0].id, 'method_paper');
  assert.equal(writes[0].workflow, 'method_paper');
  assert.equal(writes[0].git_commit, true);
  assert.equal(writes[0].max_experiment_rounds, 7);
  assert.equal(writes[0].max_review_rounds, 3);
  assert.equal(writes[0].monitor_minutes, 45);
  assert.deepEqual(writes[0].stages.map(st => st.stage_id), factory.stages.map(st => st.stage_id));
  assert.deepEqual(writes[0].stages[1].steps[0].node_models, { 'provider:c1': 'special' });
  assert.equal(writes[0].stages[1].steps[0].permission_mode, 'workspace_write');
  assert.equal(writes[0].stages[3].steps[0].permission_mode, 'full_access');
  assert.deepEqual(writes[0].stages[3].steps[0].node_order, ['app:antigravity']);
  assert.deepEqual(writes[0].stages[3].steps[0].node_models, { 'app:antigravity': 'gemini-draft' });
  await card.getByText(/第 4 阶段由 Antigravity/).waitFor();
  assert.equal(writes[0].stages[1].steps[0].custom_instructions, '复用现有基准');
  await button(card, '▶ 以此启动').click();
  await modal.getByText(/选择正式仓库就会修改该仓库/).waitFor();
  await modal.getByText(/第 4 阶段由 Antigravity/).waitFor();
  const final = stages.nth(6);
  await final.locator('summary').click();
  await final.getByLabel('执行方式').selectOption('full_access');
  await modal.locator('.sa-dispatch-iso > summary').first().click();
  await modal.getByText(/第 4、7 阶段由 Antigravity/).waitFor();
  await modal.locator('.sa-dispatch-iso > summary').first().click();
  assert.equal(await modal.locator('[name=writing_mode]').isVisible(), false);
  assert.equal(await modal.locator('[name=monitor_minutes]').inputValue(), '45');
  await modal.locator('[name=workspace_dir]').fill('D:\\Papers\\Demo');
  await modal.locator('[name=topic]').fill('方法论文');
  await modal.locator('[name=git_commit]').uncheck();
  await modal.locator('[name=max_review_rounds]').fill('2');
  await step.locator('summary').click();
  await step.locator('textarea').fill('按验证集平均排名');
  await submit('启动流水线');
  assert.equal(starts[0].git_commit, false);
  assert.equal(starts[0].start_mode, 'new');
  assert.equal(starts[0].takeover_scopes, undefined);
  assert.equal(starts[0].review_feedback, undefined);
  assert.equal(starts[0].max_review_rounds, 2);
  assert.equal(starts[0].writing_mode, undefined);
  assert.equal(starts[0].stages[6].steps[0].permission_mode, 'full_access');
  assert.deepEqual(starts[0].stages[6].steps[0].node_order, ['app:antigravity']);
  assert.equal(writes[0].stages[6].steps[0].permission_mode, 'workspace_write');
  assert.equal(starts[0].stages[1].steps[0].custom_instructions, '按验证集平均排名');
  assert.equal(writes[0].stages[1].steps[0].custom_instructions, '复用现有基准');
  const detail = page.locator('#sa-pipeline-detail');
  await detail.getByText('等待主 Agent 派工').waitFor();
  await detail.getByText('Git 1234567890').waitFor();
  await detail.getByText('第 2 名 · 共 2 种方法').waitFor();
  await detail.locator('.sa-method-history').getByText('Core · special').waitFor();
  await detail.getByText('继续改进').waitFor();
  await button(detail, '继续执行').click();
  await modal.getByText(/第 4、7 阶段由 Antigravity/).waitFor();
  assert.equal(await modal.locator('[name=from_stage]').count(), 0);
  assert.equal(await modal.locator('[name=auto_continue]').inputValue(), '');
  await modal.locator('[name=auto_continue]').selectOption('yes');
  await submit('继续执行');
  assert.deepEqual(resumes[0], { id: 'demo', handoff_id: 'handoff', steering_note: '', auto_continue: true });
  assert.equal(await detail.getByRole('button', { name: /继续执行|重跑/ }).count(), 0);
  await button(card, '删除').click();
  await submit('删除模板');
  assert.equal(await card.count(), 0);
  await page.locator('#sa-pipeline-new-method-button').click();
  assert.equal(await modal.locator('[name=max_experiment_rounds]').inputValue(), '5');
  await submit('保存流水线模板');
  assert.equal(writes[1].id, 'method_paper');
  await button(card, '复制').click();
  await submit('保存流水线模板');
  assert.equal(writes[2].id, undefined);
  assert.equal(writes[2].workflow, 'method_paper');
});

test('method stages respect Antigravity permission caps and pipeline node selection', async t => {
  const { pool, factory, rp } = methodFixture();
  const stage = factory.stages[1].steps[0];
  stage.permission_mode = 'full_access';
  stage.node_order = ['app:antigravity'];
  pool[1].max_permission_mode = 'workspace_write';
  const starts = [];
  const page = await dashboard(t, {
    '/api/subagents/state': () => ({ pool, runs: [], research_pipelines: rp }),
    '/api/subagents/pipelines/start': req => {
      starts.push(req.postDataJSON());
      return {};
    },
  });
  await page.evaluate(() => window.AgentSwitchDesktop.navigate('subagents'));
  const open = async () => {
    await page.locator('#sa-pipeline-tab').click();
    await page.getByRole('button', { name: '▶ 以此启动' }).click();
  };
  await open();
  const modal = page.locator('#modal');
  const step = modal.locator('.sa-dispatch-iso .sa-pipe-nodes').nth(1);
  const mode = step.getByLabel('执行方式');
  await modal.locator('[name=workspace_dir]').fill('D:\\Papers\\Demo');
  await modal.locator('[name=topic]').fill('方法论文');
  await modal.getByRole('button', { name: '启动流水线' }).click();
  await modal.locator('.modal-error').getByText(/最高允许权限/).waitFor();
  assert.equal(starts.length, 0);
  await step.locator('summary').click();
  assert.equal(await mode.inputValue(), 'full_access');
  await mode.selectOption('workspace_write');
  assert.equal(await mode.isDisabled(), true);
  await modal.getByRole('button', { name: '启动流水线' }).click();
  await modal.waitFor({ state: 'hidden' });
  assert.deepEqual(starts[0].stages[1].steps[0].node_order, []);
  assert.equal(starts[0].stages[1].steps[0].permission_mode, 'workspace_write');

  pool[1].max_permission_mode = 'full_access';
  stage.node_order = [];
  stage.permission_mode = 'workspace_write';
  factory.node_order = ['provider:c1'];
  await page.reload();
  await page.evaluate(() => window.AgentSwitchDesktop.navigate('subagents'));
  await open();
  await step.locator('summary').click();
  assert.equal(await mode.isDisabled(), true);
  await step.getByText(/请先在「流水线节点」/).waitFor();
});

test('existing papers use the original draft, exclude unrequested experiments and keep review notes local to one run', async t => {
  const { pool, factory, rp } = methodFixture();
  Object.assign(factory.stages[1].steps[0], { permission_mode: 'full_access', node_order: ['app:antigravity'] });
  pool[1].max_permission_mode = 'workspace_write';
  const starts = [];
  const page = await dashboard(t, {
    '/api/subagents/state': () => ({ pool, runs: [], research_pipelines: rp }),
    '/api/subagents/pipelines/start': req => {
      const body = req.postDataJSON();
      starts.push(body);
      const pipeline = {
        id: 'takeover', title: '已有论文', status: 'awaiting_agent', current_stage_idx: 4, config: body,
        stages: body.stages.map((s, i) => ({ ...s, status: [1, 2].includes(i) ? 'skipped' : 'pending' })),
        artifacts: { original_manuscript_path: 'original/draft.md', research: {
          actions: body.takeover_scopes, handoff_id: 'handoff',
          history: [{ stage: 1, decision: 'assessed' }, { stage: 4, decision: 'updated' }],
        } },
      };
      rp.pipelines = [pipeline];
      return { pipeline, research_pipelines: rp };
    },
  });
  await page.evaluate(() => window.AgentSwitchDesktop.navigate('subagents'));
  await page.locator('#sa-pipeline-tab').click();
  const modal = page.locator('#modal');
  const scope = name => modal.getByRole('checkbox', { name, exact: true });
  const start = modal.getByRole('button', { name: '启动流水线' });
  const open = () => page.getByRole('button', { name: '▶ 以此启动' }).click();
  const existing = modal.getByRole('radio', { name: '接手已有论文' });
  const manuscript = modal.locator('[name=existing_manuscript]');
  await open();
  assert.equal(await modal.getByRole('radio', { name: '从零开始' }).isChecked(), true);
  await existing.check();
  assert.equal(await scope('智能接手').isChecked(), true);
  await modal.getByText(/可能补做实验/).waitFor();
  await modal.getByText(/现稿评估.*工作区只读/).waitFor();
  await modal.getByText(/原稿提升.*工作区修改/).waitFor();
  await modal.locator('[name=workspace_dir]').fill('D:\\Paper');
  await modal.locator('[name=topic]').fill('按意见修订摘要，保持数据不变');
  await modal.locator('[name=max_review_rounds]').fill('6');
  await start.click();
  assert.equal(await manuscript.evaluate(e => e.validity.valueMissing), true);
  await manuscript.fill('../draft.md');
  await start.click();
  await modal.locator('.modal-error').getByText(/相对路径/).waitFor();
  await manuscript.fill('manuscript/draft.md');
  await scope('图片提升').check();
  assert.equal(await scope('智能接手').isChecked(), false);
  await modal.getByText(/保留主稿内容/).waitFor();
  await scope('图片提升').uncheck();
  await start.click();
  await modal.locator('.modal-error').getByText(/至少选择一项/).waitFor();
  await scope('文字精修').check();
  await modal.getByText(/保留图文件/).waitFor();
  await scope('审稿返修').check();
  await modal.locator('[name=review_feedback]').fill('请精简摘要。');
  await scope('实验增强').check();
  await modal.getByText(/第 2 阶段由 Antigravity/).waitFor();
  await start.click();
  await modal.locator('.modal-error').getByText(/最高允许权限/).waitFor();
  assert.equal(starts.length, 0);
  await scope('实验增强').uncheck();
  assert.equal(await modal.locator('.sa-method-access').isVisible(), false);
  assert.equal(await modal.locator('[name=monitor_minutes]').isVisible(), false);
  assert.equal(await modal.getByText(/本次跳过/).count(), 2);
  await start.click();
  await modal.waitFor({ state: 'hidden' });
  assert.equal(starts[0].start_mode, 'existing');
  assert.deepEqual(starts[0].takeover_scopes, ['text', 'review']);
  assert.equal(starts[0].review_feedback, '请精简摘要。');
  assert.equal(starts[0].max_review_rounds, 6);
  assert.equal(starts[0].manuscript_filename, 'manuscript/draft.md');
  assert.equal(starts[0].manuscript_format, 'markdown');
  assert.equal(starts[0].stages.length, 7);
  assert.equal(starts[0].monitor_minutes, undefined);
  const detail = page.locator('#sa-pipeline-detail');
  await detail.getByText('original/draft.md').waitFor();
  await detail.getByText('现稿已评估').waitFor();
  await detail.getByText('原稿已改进').waitFor();
  assert.equal(await detail.locator('.sa-pipe-stage-card').getByText('已跳过').count(), 2);
  assert.equal(await detail.getByText('完全访问').count(), 0);
  await detail.getByRole('button', { name: '继续执行' }).click();
  assert.equal(await modal.locator('.sa-method-access').isVisible(), false);
  await modal.getByRole('button', { name: '取消' }).click();
  await open();
  assert.equal(await modal.getByRole('radio', { name: '从零开始' }).isChecked(), true);
  await existing.check();
  assert.equal(await manuscript.inputValue(), '');
  assert.equal(await modal.locator('[name=review_feedback]').inputValue(), '');
  await manuscript.fill('draft.md');
  await scope('审稿返修').check();
  await modal.locator('[name=review_feedback]').fill('仅属于旧稿的意见');
  await modal.getByRole('radio', { name: '从零开始' }).check();
  await modal.locator('[name=workspace_dir]').fill('D:\\Next');
  await modal.locator('[name=topic]').fill('新项目');
  await modal.locator('.sa-dispatch-iso .sa-pipe-nodes').nth(1).locator('summary').click();
  await modal.locator('.sa-dispatch-iso .sa-pipe-nodes').nth(1).getByLabel('执行方式').selectOption('workspace_write');
  await start.click();
  await modal.waitFor({ state: 'hidden' });
  assert.equal(starts[1].start_mode, 'new');
  assert.equal(starts[1].review_feedback, undefined);
  assert.equal(starts[1].takeover_scopes, undefined);
  assert.equal(starts[1].manuscript_filename, undefined);
});

test('automatic takeover defers optional experiment nodes and displays targeted verification without a leaderboard', async t => {
  const { pool, factory, rp } = methodFixture();
  factory.stages[1].steps[0].node_order = ['offline'];
  const starts = [];
  const page = await dashboard(t, {
    '/api/subagents/state': () => ({ pool, runs: [], research_pipelines: rp }),
    '/api/subagents/pipelines/start': req => {
      const body = req.postDataJSON();
      starts.push(body);
      const pipeline = {
        id: 'auto', title: '自动评估', status: 'running', current_stage_idx: 3, config: body, stages: body.stages,
        artifacts: { research: { actions: ['experiments'], protocol: { objective: '验证泛化', checks: ['迁移误差', '训练耗时'] },
          history: [{ stage: 3, decision: 'verified' }] } },
      };
      rp.pipelines = [pipeline];
      return { pipeline, research_pipelines: rp };
    },
  });
  await page.evaluate(() => window.AgentSwitchDesktop.navigate('subagents'));
  await page.locator('#sa-pipeline-tab').click();
  await page.getByRole('button', { name: '▶ 以此启动' }).click();
  const modal = page.locator('#modal');
  await modal.getByRole('radio', { name: '接手已有论文' }).check();
  await modal.locator('[name=existing_manuscript]').fill('tex\\main.tex');
  await modal.locator('[name=workspace_dir]').fill('D:\\Paper');
  await modal.locator('[name=topic]').fill('只补缺失证据');
  await modal.getByRole('checkbox', { name: '文字精修' }).check();
  await modal.getByRole('checkbox', { name: '图片提升' }).check();
  await modal.getByRole('checkbox', { name: '智能接手' }).check();
  assert.equal(await modal.locator('[name=takeover_scopes]:checked').count(), 1);
  await modal.getByRole('button', { name: '启动流水线' }).click();
  await modal.waitFor({ state: 'hidden' });
  assert.deepEqual(starts[0].takeover_scopes, ['auto']);
  assert.equal(starts[0].manuscript_format, 'latex');
  assert.equal(starts[0].manuscript_filename, 'tex\\main.tex');
  const detail = page.locator('#sa-pipeline-detail');
  await detail.getByText('迁移误差、训练耗时').waitFor();
  await detail.getByText('实验已核验').waitFor();
  assert.equal(await detail.getByText(/排名|undefined/).count(), 0);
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
    { id: 'plan', name: '提纲', builtin: false, default_writing_mode: 'serial',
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
  await page.locator('#sa-pipeline-templates button', { hasText: '复制' }).first().click();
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
  await step.getByLabel('Codex App 的模型').fill('app-model');
  await modal.getByRole('button', { name: '＋ 添加新阶段' }).click();
  await modal.getByRole('button', { name: '＋ 添加新阶段' }).click();
  await modal.locator('.sa-builder-step').last().locator('select').last().selectOption('parallel');
  await modal.getByRole('button', { name: '保存流水线模板' }).click();
  await modal.waitFor({ state: 'hidden' });
  assert.deepEqual(writes[0].node_order, ['app:antigravity', 'app:codex']);
  assert.deepEqual(writes[0].stages[0].steps[0].node_order, ['app:codex']);
  assert.deepEqual(writes[0].stages[0].steps[0].node_models, { 'app:codex': 'app-model' });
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
  await runStep.getByLabel('Antigravity App 的模型').fill('Gemini custom');
  await choose(runStep, 'Codex App');
  await submit.click();
  await modal.waitFor({ state: 'hidden' });
  assert.deepEqual(starts[0].node_order, ['app:codex', 'app:antigravity']);
  assert.deepEqual(starts[0].stages[0].steps[0].node_order, ['app:antigravity']);
  assert.deepEqual(starts[0].stages[0].steps[0].node_models, { 'app:antigravity': 'Gemini custom' });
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
