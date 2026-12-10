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
