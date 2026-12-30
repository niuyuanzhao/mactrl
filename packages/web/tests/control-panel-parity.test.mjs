// Control panel parity with the legacy service panel: legacy routes/bodies, zero work before
// activation, polling only while open and visible, server errors surfaced, and the code-server
// takeover keyed on the legacy owner === false reply. Every critical invariant has a negative control.
import assert from 'node:assert/strict';
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import test, { afterEach } from 'node:test';
import { pathToFileURL } from 'node:url';
import { classifyApiResult, createApiClient } from '../shared/api.js';
import {
  createFakeDocument, createFakeTimers, createFakeWindow, findAll, jsonResponse, tick,
} from './helpers/fake-dom.mjs';
import { createPanelKit, formatCompactTokens, proxyBase, replyText } from '../control-panel/panel.js';
import {
  createCatalogIndex, effortSummary, formatCountdown, formatEffortTable, parseEffortTable, sameSavedRoute, splitCandidate,
  swapCandidate,
} from '../control-panel/models-catalog.js';
import { createModelsPage } from '../control-panel/models.js';
import { createPoliciesPage } from '../control-panel/policies.js';
import { createServiceFrames } from '../control-panel/services.js';
import { createCodeLayer } from '../control-panel/code-layer.js';
import { createHostsPage, formatKB, formatUptime } from '../control-panel/hosts.js';
import { createClaudePage } from '../control-panel/claude-settings.js';
import { createPerfPage } from '../control-panel/perf.js';
import { mountControlPanel } from '../views/control-panel-view.js';

const cpInstalledTimers = [];
afterEach(() => { for (const t of cpInstalledTimers.splice(0)) t.uninstall(); });
const cpSettle = async (n = 12) => { for (let i = 0; i < n; i++) await tick(); };
const cpByClass = (root, cls) => findAll(root, (n) => n.classList?.contains?.(cls));
const cpStatus = (root, cls) => findAll(root, (n) => n.classList?.contains?.('st') && n.classList.contains(cls));
const cpButton = (root, text) => findAll(root, (n) => n.tagName === 'BUTTON' && n.textContent === text)[0] ?? null;
const cpButtonStarting = (root, text) => findAll(root, (n) => n.tagName === 'BUTTON' && n.textContent.startsWith(text))[0] ?? null;

function cpDocument(options) {
  const doc = createFakeDocument(options);
  const { createElement } = doc;
  doc.createElement = (tag) => {
    const node = createElement(tag);
    node.after = (sibling) => node.parentNode?.insertBefore(sibling, node.nextSibling);
    return node;
  };
  return doc;
}

function cpHarness(routes = {}, { origin = 'http://host.example:18850' } = {}) {
  const doc = cpDocument();
  const win = createFakeWindow({ document: doc, origin });
  doc.defaultView = win;
  const timers = createFakeTimers();
  // Countdowns compare against Date.now(), so the fake clock is installed for the test's duration.
  cpInstalledTimers.push(timers.install());
  const calls = [];
  const fetchImpl = async (url, init = {}) => {
    const method = init.method || 'GET';
    const body = typeof init.body === 'string' ? JSON.parse(init.body) : undefined;
    const call = { method, url: String(url), body, init };
    calls.push(call);
    const path = String(url).split('?')[0];
    const handler = routes[`${method} ${path}`];
    if (!handler) return jsonResponse({ error: 'not_found' }, 404);
    const out = typeof handler === 'function' ? await handler(call) : handler;
    if (out instanceof Response) return out;
    return jsonResponse(out.body ?? {}, out.status ?? 200);
  };
  const api = createApiClient({ fetchImpl });
  const notices = [];
  const kit = createPanelKit({
    document: doc, window: win, api,
    setTimer: timers.setTimeout, clearTimer: timers.clearTimeout,
    setRepeat: timers.setInterval, clearRepeat: timers.clearInterval,
    notify: (m) => notices.push(m),
  });
  return { doc, win, timers, calls, api, kit, notices, routes };
}

const cpRoutesDoc = () => ({
  routes: [
    {
      route: 'general-fast', cooling: 1, models: [
        {
          model: 'chan-a-model-x-high', order: 1, channel: 'chan-a', cooldown: 90, channel_blocked: false, cpa: [],
          ctx: { upstream: 'chan-a/model-x', budget: 0, refs: {}, presets: [200000, 272000], stats: {} },
          efforts: { low: 'low', max: 'high' },
        },
        {
          model: 'chan-b-model-y', order: 2, channel: 'chan-b', cooldown: 0, channel_blocked: true,
          cpa: [{ scope: 'credential', remaining_seconds: 30, label: 'acct-1' }], ctx: null,
        },
      ],
    },
    { route: 'reasoning', cooling: 0, models: [{ model: 'chan-b-model-y', order: 1, channel: 'chan-b', cooldown: 0, cpa: [] }] },
  ],
  channel_breakers: { 'chan-b': { latched: false, remaining_seconds: 60, reason: 'errors' } },
  cpa_available: true,
  context_files: { overrides: { sha256: 'sha-1' } },
});

const cpCatalog = () => ({
  tiers: ['low', 'medium', 'high', 'xhigh', 'max'],
  efforts: [
    { id: 'none', budget: 0 }, { id: 'low', budget: 1024 }, { id: 'medium', budget: 8192 },
    { id: 'high', budget: 24576 }, { id: 'xhigh', budget: 32768 }, { id: 'max', budget: 65536 },
  ],
  models: [
    { id: 'chan-a/model-x', prefix: 'chan-a', provider: 'p-a', image: true, caps: { thinking: true, levels: ['low', 'medium', 'high'] } },
    { id: 'chan-a/model-z', prefix: 'chan-a', provider: 'p-a', image: false, caps: { thinking: false } },
    { id: 'chan-b/model-y', prefix: 'chan-b', provider: 'p-b', image: false, caps: { thinking: true, levels: null, min: 1024, max: 32768 } },
  ],
  raw_routes: {
    'general-fast': [
      { upstream: 'chan-a/model-x(high)', provider: 'p-a', image: null, efforts: { low: 'low', medium: 'medium', high: 'high', xhigh: 'high', max: 'high' } },
      { upstream: 'chan-b/model-y', provider: 'p-b', image: false, efforts: { low: 1024, medium: 8192, high: 24576, xhigh: 32768, max: 32768 } },
    ],
  },
});

// ── Kit ──────────────────────────────────────────────────────────────────

test('proxyBase derives sub-port URLs from the page location, never a loopback literal', () => {
  const remote = { protocol: 'https:', hostname: 'host.example', port: '8853' };
  assert.equal(proxyBase(remote, 1), 'https://host.example:8854/');
  assert.equal(proxyBase({ protocol: 'http:', hostname: 'a.example', port: '' }, 6), 'http://a.example:86/');
  // Negative control: another hostname yields another URL (no fixed host baked in).
  assert.notEqual(proxyBase({ ...remote, hostname: 'b.example' }, 1), proxyBase(remote, 1));
  assert.equal(formatCompactTokens(1048576), '1.05M');
  assert.equal(formatCompactTokens(272000), '272K');
  assert.equal(replyText({ data: { error: 'stale', detail: 'changed on disk' } }), 'changed on disk');
  assert.equal(replyText({ data: { error: 'stale' } }), 'stale');
});

test('observe publishes under its own token and does not clear a replacement started by publish', async () => {
  const { kit } = cpHarness();
  const second = Promise.withResolvers();
  let next;
  await kit.observe('same', () => 'first', (result, { current }) => {
    assert.equal(result, 'first');
    assert.equal(current(), true);
    next = kit.observe('same', () => second.promise);
    assert.equal(current(), false);
  }, { onError: assert.fail });
  second.resolve('second');
  assert.equal(await next, 'second');
  kit.dispose();
});

test('askInline resolves true only on Confirm and restores the button', async () => {
  const h = cpHarness();
  const host = h.kit.el('div');
  const btn = h.kit.button('Restart');
  host.appendChild(btn);
  h.doc.body.appendChild(host);
  const yes = h.kit.askInline(btn, 'Sure?');
  assert.equal(btn.style.display, 'none');
  cpButton(host, '确定').click();
  assert.equal(await yes, true);
  assert.equal(btn.style.display, '');
  const no = h.kit.askInline(btn, 'Sure?');
  cpButton(host, '取消').click();
  assert.equal(await no, false);
  assert.equal(cpByClass(host, 'svc-ask').length, 0);
});

// ── Catalog helpers ──────────────────────────────────────────────────────

test('kit.clipped: the tooltip always starts with the full text, then non-empty detail lines', () => {
  const h = cpHarness();
  const a = h.kit.clipped('span', 'rt-nm', 'a-very-long-route-name');
  assert.equal(a.className, 'rt-nm');
  assert.equal(a.textContent, 'a-very-long-route-name');
  assert.equal(a.title, 'a-very-long-route-name');
  assert.equal(h.kit.clipped('span', 'x', 'shown', '', null, 'detail').title, 'shown\ndetail');
  const b = h.kit.el('span', 'ctsum', 'later text');
  assert.equal(h.kit.clipTitle(b, b.textContent, 'more'), b);
  assert.equal(b.title, 'later text\nmore');
});

test('countdowns stay short: m:ss under an hour, then hours+minutes, then days+hours', () => {
  assert.equal(formatCountdown(90), '1:30');
  assert.equal(formatCountdown(3599), '59:59');
  assert.equal(formatCountdown(3600), '1h00m');
  assert.equal(formatCountdown(68394), '18h59m');
  assert.equal(formatCountdown(454693), '5d6h');
  assert.equal(formatCountdown(-5), '0:00');
});

test('catalog index derives choices and clamping only from the server catalog', () => {
  const ix = createCatalogIndex(cpCatalog());
  assert.equal(ix.clampedTo('chan-a/model-x', 'max'), 'high');
  assert.equal(ix.clampedTo('chan-a/model-x', 'medium'), null);
  assert.equal(ix.clampedTo('chan-a/model-x', 'mystery'), null);
  assert.deepEqual(ix.cellValues('chan-a/model-z'), []);
  assert.deepEqual(ix.cellValues('chan-b/model-y').map((v) => v.id), ['1024', '8192', '24576', '32768']);
  // Unknown caps allow every level instead of none.
  assert.equal(ix.effortsFor('chan-c/unknown').length, cpCatalog().efforts.length);
  assert.equal(ix.known('chan-c/unknown'), false);
  assert.equal(createCatalogIndex(null).known('anything'), true);
  assert.deepEqual(splitCandidate('chan-a/model-x(high)'), { base: 'chan-a/model-x', effort: 'high' });
  const table = { low: 'low', max: 1024 };
  assert.equal(formatEffortTable(table), '{low: low, max: 1024}');
  assert.deepEqual(parseEffortTable(formatEffortTable(table)), table);
  assert.equal(effortSummary({ low: 'low', medium: 'low' }), '强度 low');
  assert.equal(effortSummary({ max: 'high', low: 'low' }), '强度 low..high');
  const swapped = swapCandidate([{ upstream: 'a', efforts: { low: 'low' } }], 0, { id: 'b', provider: 'p', image: false }, { thinking: false });
  assert.equal(swapped[0].efforts, undefined);
  assert.ok(sameSavedRoute([{ upstream: 'u', provider: 'p', efforts: table }], [{ upstream: 'u', provider: 'p', efforts: '{low: low, max: 1024}' }]));
  // Negative control: a different provider is a different route.
  assert.equal(sameSavedRoute([{ upstream: 'u', provider: 'q', efforts: table }], [{ upstream: 'u', provider: 'p', efforts: '{low: low, max: 1024}' }]), false);
});

// ── Models page ──────────────────────────────────────────────────────────

function cpModelsHarness(extra = {}) {
  const h = cpHarness({
    'GET /api/ucp/routes': { body: cpRoutesDoc() },
    'GET /api/cpa/overrides': { body: { declaration: { overrides: {} }, declaration_sha256: 'd1', status: { declaration_sha256: 'd1', overrides: {} }, channels: {} } },
    'GET /api/ucp/catalog': { body: cpCatalog() },
    'POST /api/ucp/clear': ({ body }) => ({ body: { ok: true, cleared: body.names ?? [body.name].filter(Boolean), released_channels: [], still_channel_blocked: [] } }),
    ...extra,
  });
  const page = createModelsPage(h.kit);
  h.doc.body.appendChild(page.root);
  return { ...h, page };
}

test('models page: zero requests and timers before open, then live routes with separate cooldown kinds', async () => {
  const h = cpModelsHarness();
  assert.equal(h.calls.length, 0);
  assert.equal(h.timers.pendingCount, 0);
  h.page.open();
  await cpSettle();
  assert.deepEqual(h.calls.map((c) => `${c.method} ${c.url}`).sort(), ['GET /api/cpa/overrides', 'GET /api/ucp/routes']);
  const cards = cpByClass(h.page.root, 'svc-rt').filter((c) => c.dataset.route);
  assert.deepEqual(cards.map((c) => c.dataset.route), ['general-fast', 'reasoning']);
  assert.equal(cpByClass(cards[0], 'nm')[0].textContent, 'chan-a-model-x-high');
  assert.deepEqual(cards.map((c) => cpByClass(c, 'rt-nm')[0].title), ['general-fast', 'reasoning']);
  // UCP model cooldown, UCP channel pause and CPA credential cooldown are three distinct marks.
  // The UCP cooldown is the status capsule itself in the top-right slot (one mark, with countdown);
  // channel and CPA chips sit inside .r2-meta, then the skip toggle and the clear button on the right.
  const ucpChip = cpStatus(cards[0], 'cool')[0];
  assert.match(ucpChip.textContent, /^UCP 1:30$/);
  assert.ok(ucpChip.classList.contains('ucp-cool'));
  assert.ok(cpByClass(cards[0], 'r1')[0].children.includes(ucpChip), 'the capsule is the r1 status slot');
  assert.equal(cpByClass(cards[0], 'ucp-cool').length, 1, 'no second UCP cooldown mark below');
  assert.ok(!cpByClass(cards[0], 'r2-meta')[0].children.some((n) => n.classList.contains('ucp-cool')));
  const chip = cpByClass(cards[0], 'channel-blocked')[0];
  assert.equal(chip.textContent, '渠道暂停 1:00');
  assert.equal(chip.title, 'chan-b · errors');
  assert.equal(cpByClass(cards[0], 'r1')[1].children[2].title, '模型本身未冷却，但所属渠道已被 UCP 暂停或锁定');
  // The capsule colour already says "cooling": the chip carries only its source and countdown.
  assert.match(cpByClass(cards[0], 'cpa-cool')[0].textContent, /^CPA 凭据 0:30$/);
  assert.match(cpByClass(cards[0], 'cpa-cool')[0].title, /^CPA 整凭据冷却 · acct-1/);
  for (const r2 of cpByClass(cards[0], 'r2')) {
    assert.equal(r2.children.length, 3);
    assert.ok(r2.children[0].classList.contains('r2-meta'));
    assert.ok(r2.children[1].classList.contains('btn-off'));
    assert.equal(r2.children[1].textContent, '停用');
    assert.ok(r2.children[2].classList.contains('btn-clr'));
  }
  assert.ok(cpByClass(cards[0], 'r2-meta')[1].children.includes(chip));
  assert.ok(cpByClass(cards[0], 'r2-meta')[1].children.includes(cpByClass(cards[0], 'cpa-cool')[0]));
  // The countdown runs only while a cooldown is visible, and close() stops it.
  assert.equal(h.timers.pendingCount, 1);
  h.timers.advance(1000);
  assert.match(ucpChip.textContent, /^UCP 1:29$/);
  assert.equal(chip.textContent, '渠道暂停 0:59');
  h.doc.visibilityState = 'hidden';
  h.page.onVisibility(false);
  assert.equal(h.timers.pendingCount, 0);
  // A refresh while the page is hidden repaints without restarting the countdown.
  h.page.refresh();
  await cpSettle();
  assert.equal(h.timers.pendingCount, 0);
  h.doc.visibilityState = 'visible';
  h.page.onVisibility(true);
  assert.equal(h.timers.pendingCount, 1);
  h.page.close();
  assert.equal(h.timers.pendingCount, 0);
});

test('models page: countdown stops by itself once every cooldown expired and channel chip drops 0:00', async () => {
  const h = cpModelsHarness();
  h.page.open();
  await cpSettle();
  const chip = cpByClass(h.page.root, 'channel-blocked')[0];
  assert.equal(chip.textContent, '渠道暂停 1:00');
  assert.ok(chip.dataset.until);
  h.timers.advance(91000);
  assert.equal(chip.textContent, '渠道暂停');
  assert.equal(chip.getAttribute('data-until'), null);
  const status = cpByClass(h.page.root, 'r1').map((r) => r.children[2]);
  assert.ok(status.every((s) => !s.classList.contains('cool')));
  assert.equal(cpByClass(h.page.root, 'ucp-cool').length, 0);
  assert.equal(cpByClass(h.page.root, 'cpa-cool').length, 0);
  assert.equal(h.timers.pendingCount, 0);
});

test('models page: combined UCP and CPA cooldowns keep UCP chip left of CPA chip and clear button on the right through staggered expiry', async () => {
  const doc = cpRoutesDoc();
  doc.routes = [{
    route: 'reasoning', cooling: 1, models: [{
      model: 'dual-cool', order: 1, channel: 'chan-a', cooldown: 60, channel_blocked: false,
      cpa: [{ scope: 'model', remaining_seconds: 20, label: 'acct-1' }],
      ctx: { upstream: 'chan-a/dual', budget: 1000000, refs: {}, presets: [], stats: {} },
    }],
  }];
  const h = cpModelsHarness({ 'GET /api/ucp/routes': { body: doc } });
  h.page.open();
  await cpSettle();
  const r2 = cpByClass(h.page.root, 'r2')[0];
  const meta = r2.children[0];
  const clr = r2.children[r2.children.length - 1];
  assert.ok(clr.classList.contains('btn-clr'));
  // The CPA chip has the second line to itself; the UCP capsule is the status slot above it.
  assert.deepEqual(meta.children.filter((n) => /cooldown-chip/.test(n.className)).map((n) => n.className),
    ['cooldown-chip cpa-cool']);
  const status = cpByClass(h.page.root, 'r1')[0].children[2];
  assert.equal(status.textContent, 'UCP 1:00');
  assert.ok(status.classList.contains('ucp-cool'));
  // CPA expires first at 20s: UCP cooldown remains active and keeps counting in the capsule.
  h.timers.advance(21000);
  assert.equal(cpByClass(h.page.root, 'cpa-cool').length, 0);
  assert.equal(cpByClass(h.page.root, 'ucp-cool').length, 1);
  assert.equal(status.textContent, 'UCP 0:39');
  assert.ok(status.classList.contains('cool'));
  // UCP expires at 60s: the capsule turns back into the plain 可用 status.
  h.timers.advance(40000);
  assert.equal(cpByClass(h.page.root, 'ucp-cool').length, 0);
  assert.equal(status.textContent, '可用');
  assert.ok(status.classList.contains('ok'));
  assert.equal(status.getAttribute('data-until'), null);
  assert.equal(h.timers.pendingCount, 0);
  h.page.close();
});

test('models page: clears post the legacy scopes and bodies', async () => {
  const h = cpModelsHarness();
  h.page.open();
  await cpSettle();
  const card = cpByClass(h.page.root, 'svc-rt').find((c) => c.dataset.route === 'general-fast');
  cpButton(card, '清除').click();
  await cpSettle();
  cpButton(cpByClass(h.page.root, 'svc-rt').find((c) => c.dataset.route === 'general-fast'), '清除本路由').click();
  await cpSettle();
  cpButton(h.page.root, '清除全部 UCP 冷却（含渠道暂停与锁定）').click();
  await cpSettle();
  const release = cpButton(h.page.root, '解除 chan-b 渠道暂停');
  release.click();
  await cpSettle();
  assert.equal(h.calls.filter((c) => c.method === 'POST').length, 3, 'channel release waits for confirmation');
  assert.match(cpByClass(h.page.root, 'svc-ask')[0].textContent, /解除 chan-b 渠道暂停？此操作作用于整个 UCP 渠道。/);
  cpButton(h.page.root, '确定').click();
  await cpSettle();
  const posts = h.calls.filter((c) => c.method === 'POST').map((c) => [c.url, c.body]);
  assert.deepEqual(posts, [
    ['/api/ucp/clear', { scope: 'model', name: 'chan-a-model-x-high' }],
    ['/api/ucp/clear', { scope: 'models', names: ['chan-a-model-x-high', 'chan-b-model-y'] }],
    ['/api/ucp/clear', { scope: 'all' }],
    ['/api/ucp/clear', { scope: 'channel', name: 'chan-b' }],
  ]);
});

test('models page: skip and resume one candidate in one route through POST /api/ucp/routes/enabled', async () => {
  const doc = cpRoutesDoc();
  doc.routes[0].models[1].enabled = false;
  const posts = [];
  const h = cpModelsHarness({
    'GET /api/ucp/routes': { body: doc },
    'POST /api/ucp/routes/enabled': ({ body }) => {
      posts.push(body);
      return { body: { ok: true, ...body, matched: 1, live: body.model !== 'chan-b-model-y' } };
    },
  });
  h.page.open();
  await cpSettle();
  const card = () => cpByClass(h.page.root, 'svc-rt').find((c) => c.dataset.route === 'general-fast');
  const rows = cpByClass(card(), 'r1');
  // A skipped row says so in its status slot, shows no cooldown capsule and offers 启用.
  const offStatus = rows[1].children[2];
  assert.equal(offStatus.textContent, '已停用');
  assert.ok(offStatus.classList.contains('off'));
  assert.ok(card().querySelectorAll('li')[1].classList.contains('off'));
  assert.equal(cpByClass(card(), 'channel-blocked').length, 0, 'a skipped row hides channel state');
  assert.match(cpByClass(card(), 'rt-cool')[0].textContent, /1 个已停用$/);
  // Disabling the only enabled candidate asks first; cancelling posts nothing.
  cpButton(card(), '停用').click();
  await cpSettle();
  assert.match(cpByClass(card(), 'svc-ask')[0].textContent, /最后一个启用的候选/);
  cpButton(card(), '取消').click();
  await cpSettle();
  assert.equal(posts.length, 0);
  cpButton(card(), '停用').click();
  cpButton(card(), '确定').click();
  await cpSettle();
  assert.deepEqual(posts[0], { route: 'general-fast', model: 'chan-a-model-x-high', enabled: false });
  // Resuming does not ask; a reply that UCP has not loaded yet is said on the card.
  cpButton(card(), '启用').click();
  await cpSettle();
  assert.deepEqual(posts[1], { route: 'general-fast', model: 'chan-b-model-y', enabled: true });
  assert.match(cpByClass(card(), 'rt-clear-notice')[0].textContent, /UCP 还没有加载 general-fast/);
  // The other route holding the same model is untouched by the toggle.
  const other = cpByClass(h.page.root, 'svc-rt').find((c) => c.dataset.route === 'reasoning');
  assert.equal(cpByClass(other, 'r1')[0].children[2].textContent !== '已停用', true);
  h.page.close();
});

test('models page: a skipped candidate stays skipped through the route editor save', async () => {
  const catalog = cpCatalog();
  catalog.raw_routes['general-fast'][1].enabled = false;
  let saved = null;
  const h = cpModelsHarness({
    'GET /api/ucp/catalog': { body: catalog },
    'POST /api/ucp/routes/save': ({ body }) => {
      saved = body;
      return { body: { ok: true, route: body.route, count: body.models.length } };
    },
  });
  h.page.open();
  await cpSettle();
  cpButton(cpByClass(h.page.root, 'svc-rt').find((c) => c.dataset.route === 'general-fast'), '编辑').click();
  await cpSettle();
  assert.ok(cpByClass(h.page.root, 'edit-ctx-tag').some((n) => n.textContent === '已停用'));
  cpButton(h.page.root, '保存').click();
  await cpSettle();
  assert.equal(saved.models[0].enabled, undefined);
  assert.equal(saved.models[1].enabled, false);
  // Negative control: the saved-route comparison tells a skip apart from a plain candidate.
  assert.equal(sameSavedRoute(catalog.raw_routes['general-fast'],
    saved.models.map((m) => ({ ...m, enabled: undefined }))), false);
  h.page.close();
});

test('models page: locked channel chip, route summary and release all show the same state', async () => {
  const body = cpRoutesDoc();
  body.routes = [{ route: 'foreign-route', cooling: 0, models: [{ model: 'foreign-model', order: 1,
    channel: 'foreign-channel', channel_blocked: true, cooldown: 0, cpa: [] }] }];
  body.channel_breakers = { 'foreign-channel': { latched: true, reason: 'operator', remaining_seconds: 999 } };
  const h = cpModelsHarness({ 'GET /api/ucp/routes': { body } });
  h.page.open();
  await cpSettle();
  const chip = cpByClass(h.page.root, 'channel-blocked')[0];
  assert.equal(chip.textContent, '渠道锁定');
  assert.equal(chip.title, 'foreign-channel · operator · 需手动解除');
  assert.equal(cpByClass(h.page.root, 'rt-ok')[0].textContent, '有渠道锁定');
  assert.equal(h.timers.pendingCount, 0, 'a locked breaker never starts a countdown');
  const release = cpButton(h.page.root, '解除 foreign-channel 渠道锁定');
  release.click();
  assert.match(cpByClass(h.page.root, 'svc-ask')[0].textContent, /解除 foreign-channel 渠道锁定？此操作作用于整个 UCP 渠道。/);
  cpButton(h.page.root, '取消').click();
  await cpSettle();
  assert.ok(!h.calls.some((c) => c.method === 'POST'));
  release.click();
  cpButton(h.page.root, '确定').click();
  await cpSettle();
  assert.deepEqual(h.calls.find((c) => c.method === 'POST').body, { scope: 'channel', name: 'foreign-channel' });
  h.page.close();
});

test('models page: a clear rejected for changed candidates says so', async () => {
  const h = cpModelsHarness({ 'POST /api/ucp/clear': { status: 400, body: { error: 'unknown_candidate', unknown: ['x'] } } });
  h.page.open();
  await cpSettle();
  const btn = cpButton(h.page.root, '清除');
  btn.click();
  await cpSettle();
  assert.equal(btn.textContent, '有候选已变更');
  assert.equal(btn.disabled, false);
});

test('models page: route editor saves the legacy body and keeps the draft on a server rejection', async () => {
  let reject = true;
  const h = cpModelsHarness({
    'POST /api/ucp/routes/save': () => (reject
      ? { status: 400, body: { error: 'bad_request', detail: 'efforts: max missing' } }
      : { body: { ok: true, route: 'general-fast', count: 2 } }),
  });
  h.page.open();
  await cpSettle();
  cpButton(h.page.root, '编辑').click();
  await cpSettle();
  assert.ok(h.calls.some((c) => c.url === '/api/ucp/catalog'));
  assert.equal(h.page.state.editing, 'general-fast');
  // Move the first candidate down: order is the attempt order.
  cpButton(h.page.root, '↓').click();
  const save = cpButton(h.page.root, '保存');
  save.click();
  await cpSettle();
  const first = h.calls.find((c) => c.url === '/api/ucp/routes/save');
  assert.equal(first.body.route, 'general-fast');
  assert.deepEqual(first.body.models.map((m) => m.upstream), ['chan-b/model-y', 'chan-a/model-x(high)']);
  assert.equal(first.body.models[1].efforts, '{low: low, medium: medium, high: high, xhigh: high, max: high}');
  assert.equal(first.body.models[1].image, true, 'a missing image flag takes the catalog default');
  assert.match(save.textContent, /^失败：efforts: max missing/);
  assert.equal(h.page.state.editing, 'general-fast', 'the draft survives a rejected save');
  assert.equal(h.page.state.draft[0].upstream, 'chan-b/model-y');
  h.timers.advance(4000);
  reject = false;
  cpButton(h.page.root, '保存').click();
  await cpSettle();
  assert.equal(h.page.state.editing, null);
  assert.equal(h.page.state.routeSaved.route, 'general-fast');
  assert.equal(h.page.state.routeSaved.live, false);
  // The follow-up asks the catalog until UCP reports the saved text.
  const before = h.calls.filter((c) => c.url === '/api/ucp/catalog').length;
  h.timers.advance(400);
  await cpSettle();
  const catalogReads = () => h.calls.filter((c) => c.url === '/api/ucp/catalog').length;
  assert.equal(catalogReads(), before + 1);
  assert.equal(h.page.state.routeSaved.live, false, 'old candidate order is not live');
  const saved = h.page.state.routeSaved.models;
  const raw = saved.map((m) => ({ ...m, efforts: parseEffortTable(m.efforts) }));
  for (const mismatch of [{ efforts: { low: 'high' } }, { input_budget: 88000 }, { enabled: false }, {}]) {
    h.routes['GET /api/ucp/catalog'] = { body: { raw_routes: { 'general-fast': [{ ...raw[0], ...mismatch }, raw[1]] } } };
    h.timers.advance(1000);
    await cpSettle();
    assert.equal(h.page.state.routeSaved.live, Object.keys(mismatch).length === 0);
  }
  const matched = catalogReads();
  h.timers.advance(20000);
  await cpSettle();
  assert.equal(catalogReads(), matched, 'matching readback stops the follow loop');
  h.page.close();
  h.timers.advance(20000);
  await cpSettle();
  assert.equal(catalogReads(), matched);
});

test('models page: restart asks first, posts {svc:"ucp"} and shows the server failure', async () => {
  const h = cpModelsHarness({ 'POST /api/svc/restart': { status: 502, body: { error: 'restart_failed', detail: 'deployment_blocked' } } });
  h.page.open();
  await cpSettle();
  const rb = cpButton(h.page.root, '重启 UCP');
  rb.click();
  await cpSettle();
  assert.equal(h.calls.filter((c) => c.url === '/api/svc/restart').length, 0);
  cpButton(h.page.root, '确定').click();
  await cpSettle();
  const call = h.calls.find((c) => c.url === '/api/svc/restart');
  assert.deepEqual(call.body, { svc: 'ucp' });
  assert.equal(rb.textContent, '失败：deployment_blocked');
});

test('models page: context window override posts the legacy body and omits an empty note', async () => {
  const h = cpModelsHarness({ 'POST /api/ucp/context/override': { body: { ok: true, sha256: 'sha-2' } } });
  h.page.open();
  await cpSettle();
  const chip = cpByClass(h.page.root, 'cw')[0];
  assert.equal(chip.textContent, '透传');
  chip.click();
  cpButton(h.page.root, '272K').click();
  await cpSettle();
  const call = h.calls.find((c) => c.url === '/api/ucp/context/override');
  assert.deepEqual(call.body, { upstream: 'chan-a/model-x', value: 272000, source: '手动输入' });
  assert.equal(h.page.state.ctxSaved, 'sha-2');
});

test('models page: per-route effective window chip, route-scoped override save, and edit round-trip', async () => {
  const routesBody = {
    routes: [
      {
        route: 'offload-classifier',
        cooling: 0,
        models: [
          {
            model: 'claude-haiku-5-5',
            order: 1,
            provider: 'anthropic',
            channel: 'claude',
            cooldown: 0,
            efforts: { low: 'low', medium: 'low', high: 'low', xhigh: 'low', max: 'low' },
            ctx: {
              upstream: 'claude/claude-haiku-5-5',
              budget: 1000000,
              override: { input_budget: 1000000, at: '2026-11-22', source: 'CPA' },
              route_budget: null,
              effective_budget: 90000,
              effective_source: 'low_tier_cap',
              low_tier_threshold: 100000,
              low_tier_cap: 90000,
              classifier_default: 500000,
              refs: {},
              stats: {},
            },
          },
        ],
      },
    ],
    total: 1,
    channel_breakers: {},
    cpa_available: true,
  };
  const catalogBody = {
    models: [{ id: 'claude/claude-haiku-5-5', provider: 'anthropic', image: true, caps: { thinking: true, levels: ['low', 'high'] } }],
    efforts: [{ id: 'low' }, { id: 'high' }],
    tiers: ['low', 'medium', 'high', 'xhigh', 'max'],
    raw_routes: {
      'offload-classifier': [
        {
          upstream: 'claude/claude-haiku-5-5',
          provider: 'anthropic',
          image: true,
          efforts: { low: 'low', medium: 'low', high: 'low', xhigh: 'low', max: 'low' },
          input_budget: 88000,
        },
      ],
    },
  };
  const h = cpModelsHarness({
    'GET /api/ucp/routes': { body: routesBody },
    'GET /api/ucp/catalog': { body: catalogBody },
    'POST /api/ucp/context/override': { body: { ok: true, route: 'offload-classifier', upstream: 'claude/claude-haiku-5-5', value: 90000, sha256: 'r-sha' } },
    'POST /api/ucp/routes/save': { body: { ok: true, route: 'offload-classifier', count: 1 } },
  });
  h.page.open();
  await cpSettle();
  const chip = cpByClass(h.page.root, 'cw')[0];
  assert.equal(chip.textContent, '90K ✎');
  assert.ok(chip.classList.contains('auto'), 'auto low-tier cap chip uses .auto styling');
  chip.click();
  // Switch scope to per-route and click the auto-added 90K preset.
  cpButton(h.page.root, '仅本路由 (offload-classifier)').click();
  cpButton(h.page.root, '90K').click();
  await cpSettle();
  const ctxCall = h.calls.find((c) => c.url === '/api/ucp/context/override');
  assert.deepEqual(ctxCall.body, { route: 'offload-classifier', upstream: 'claude/claude-haiku-5-5', value: 90000 });
  // Route editor preserves existing input_budget when saving candidate edits.
  cpButton(h.page.root, '编辑').click();
  await cpSettle();
  assert.equal(cpByClass(h.page.root, 'edit-ctx-tag')[0].textContent, '窗口 88K');
  cpButton(h.page.root, '保存').click();
  await cpSettle();
  const saveCall = h.calls.find((c) => c.url === '/api/ucp/routes/save');
  assert.equal(saveCall.body.models[0].input_budget, 88000);
});

test('models page: CPA override card toggles and deletes through POST /api/cpa/overrides', async () => {
  const overrides = {
    declaration: { overrides: { 'chan-a/reserve': { enabled: true, upstream_model: 'up-1', channel: 'chan-a', accounts: { plan_type: ['pro'] }, headers: {}, note: '', source: 'workspace' } } },
    declaration_sha256: 'd1',
    status: { declaration_sha256: 'd1', overrides: { 'chan-a/reserve': { state: 'active', rendered: 2, cpa_lists: true, accounts: [] } } },
    channels: { 'chan-a': { prefix: 'chan-a', headers: [] } },
  };
  const h = cpModelsHarness({
    'GET /api/cpa/overrides': { body: overrides },
    'POST /api/cpa/overrides': { body: { ok: true, sha256: 'd2' } },
  });
  h.page.open();
  await cpSettle();
  assert.equal(cpByClass(h.page.root, 'ovr').length, 0);
  assert.match(cpByClass(h.page.root, 'cpa-override-status')[0].textContent, /^生效 · 2 个账号 · CPA 已列出/);
  cpButton(h.page.root, '停用').click();
  await cpSettle();
  const toggle = h.calls.find((c) => c.method === 'POST' && c.url === '/api/cpa/overrides');
  assert.deepEqual(toggle.body, {
    name: 'chan-a/reserve',
    entry: { upstream_model: 'up-1', plan_type: ['pro'], headers: {}, enabled: false, note: '', source: 'workspace' },
  });
  cpButton(h.page.root, '删除').click();
  await cpSettle();
  cpButton(h.page.root, '确定').click();
  await cpSettle();
  const del = h.calls.filter((c) => c.method === 'POST' && c.url === '/api/cpa/overrides')[1];
  assert.deepEqual(del.body, { name: 'chan-a/reserve', delete: true });

  // The declaration can be written before CPA renders it; only status SHA ends follow-up.
  overrides.declaration_sha256 = 'd2';
  const reads = () => h.calls.filter((c) => c.method === 'GET' && c.url === '/api/cpa/overrides').length;
  const before = reads();
  h.timers.advance(1499);
  await cpSettle();
  assert.equal(reads(), before);
  h.timers.advance(1);
  await cpSettle();
  assert.equal(reads(), before + 1);
  assert.match(h.page.root.textContent, /已保存，等待 LaunchAgent 渲染/);
  for (let i = 1; i < 15; i++) { h.timers.advance(3000); await cpSettle(); }
  assert.equal(reads(), before + 15);
  h.timers.advance(3000);
  await cpSettle();
  assert.equal(reads(), before + 15, 'non-matching status cannot cause an unbounded follow');
  h.page.dispose();
  assert.equal(h.timers.pendingCount, 0);
});

test('models page: a failed routes request shows the server reason, not a blank page', async () => {
  const h = cpModelsHarness({ 'GET /api/ucp/routes': { status: 503, body: { error: 'upstream_unreachable' } } });
  h.page.open();
  await cpSettle();
  assert.equal(cpByClass(h.page.root, 'err')[0].textContent, 'UCP 未启动或不可达（upstream_unreachable）');
});

// ── Policies page ────────────────────────────────────────────────────────

const cpAgyPath = '/api/ucp/agy-safety-policy';
const cpAgyVerdicts = ['introspectionVerdicts', 'sybillVerdicts', 'embeddingVerdicts'];

function cpAgyDoc() {
  const defaults = { version: 1, enabled: true, latch_breaker: false, log_path: '/cpa-logs/main.log',
    window_seconds: 600, trip_threshold: 3, breaker_ttl_s: 3600, poll_interval_s: 2, verdicts: [...cpAgyVerdicts] };
  return {
    ok: true, sha256: 'abababab01', defaults, allowed_verdicts: cpAgyVerdicts,
    policy: { ...defaults, latch_breaker: true, trip_threshold: 4 },
    live: {
      available: true, channel: 'watched-channel', file: { sha256: 'abababab01' }, config: { trip_threshold: 5 },
      runtime: { running: true, log_readable: true, log_path: '/runtime/sentinel.log', window_hits: 2, total_hits: 18,
        trips: 1, by_verdict: { introspectionVerdicts: 2, sybillVerdicts: 0 }, last_hit_at: 1720000000,
        last_trip_at: 1710000000, candidate: 'candidate-x' },
    },
    channel_breakers: {
      'other-channel': { latched: true, reason: 'not the guarded channel' },
      'watched-channel': { latched: true, reason: 'safety_signals_violative', remaining_seconds: 500 },
    },
  };
}

function cpPolicyRoutes(overrides = {}) {
  return {
    'GET /api/ucp/subagent-policy': {
      body: {
        ok: true, sha256: 'aaaaaaaa11', available_routes: ['general-fast', 'reasoning'],
        policy: { enabled: true, mode: 'follow_main', route_by_main: { reasoning: 'reasoning' }, tier_order: ['general-fast', 'reasoning'] },
        live_status: { file: { sha256: 'aaaaaaaa11' }, request_classes: { main: 3, subagent: 1 }, tracker: {} },
      },
    },
    [`GET ${cpAgyPath}`]: { body: cpAgyDoc() },
    'GET /api/ucp/decision-policy': { body: { ok: true, sha256: 'bbbbbbbb22', policy: { enabled: false, priority_order: ['x'] }, live_status: null } },
    'GET /api/searxng-rag/policy': { body: { ok: true, sha256: 'cccccccc33', policy: { grounding: {}, rerank: { enabled: true } }, live_status: null } },
    'GET /api/ucp/compaction': {
      body: { ok: true, sha256: 'dddddddd44', available: false, config: { proactive: { enabled: true, trigger_tokens: 900000 } }, file: {} },
    },
    ...overrides,
  };
}

test('policies page: legacy GETs on open, tiers from the policy, toggles post partial patches', async () => {
  const h = cpHarness(cpPolicyRoutes({ 'POST /api/ucp/subagent-policy': { body: { ok: true, sha256: 'eeeeeeee55' } } }));
  const page = createPoliciesPage(h.kit);
  assert.equal(h.calls.length, 0);
  page.open();
  await cpSettle();
  const gets = h.calls.filter((c) => c.method === 'GET');
  assert.deepEqual(gets.map((c) => c.url).sort(), ['/api/searxng-rag/policy', cpAgyPath, '/api/ucp/compaction', '/api/ucp/decision-policy', '/api/ucp/subagent-policy']);
  assert.ok(gets.every((c) => c.init.cache === 'no-store'));
  const labels = cpByClass(page.root, 'pol-k').map((n) => n.textContent);
  assert.ok(labels.includes('主会话 reasoning'));
  assert.ok(labels.includes('主会话 general-fast'));
  // Negative control: tiers the policy does not declare are not invented.
  assert.equal(labels.includes('主会话 high-reasoning'), false);
  assert.match(cpByClass(page.root, 'pol-sha')[0].textContent, /^UCP 已热加载 · aaaaaaaa$/);
  cpButton(page.root, '仅封顶不越级 (cap_only)').click();
  await cpSettle();
  const post = h.calls.find((c) => c.method === 'POST');
  assert.deepEqual([post.url, post.body], ['/api/ucp/subagent-policy', { mode: 'cap_only' }]);
  assert.equal(h.calls.filter((c) => c.method === 'GET').length, 10, 'a successful write reloads every card');
});

test('policies page starts five reads in parallel and a failed read affects only its card', async () => {
  const gates = new Map();
  const routes = cpPolicyRoutes();
  const h = cpHarness(Object.fromEntries(Object.entries(routes).map(([route, response]) => [route, () => {
    const gate = Promise.withResolvers();
    gates.set(route, () => gate.resolve(route === `GET ${cpAgyPath}`
      ? { status: 503, body: { detail: 'sentinel unavailable' } } : response));
    return gate.promise;
  }])));
  const page = createPoliciesPage(h.kit);
  page.open();
  await cpSettle();
  assert.deepEqual([...gates.keys()], Object.keys(routes), 'all reads start before any reply finishes');
  for (const reply of gates.values()) reply();
  await cpSettle();
  assert.equal(cpByClass(page.root, 'policy-card').length, 5);
  assert.deepEqual(cpByClass(page.root, 'err').map(({ textContent }) => textContent), ['sentinel unavailable']);
  assert.ok(cpButton(page.root, '850K'), 'another card remains interactive after the sentinel failure');
  page.dispose();
});

test('policies page: a 409 conflict shows the server reason and never re-posts or overwrites', async () => {
  const h = cpHarness(cpPolicyRoutes({ 'POST /api/ucp/decision-policy': { status: 409, body: { error: 'stale', detail: 'changed on disk' } } }));
  const page = createPoliciesPage(h.kit);
  page.open();
  await cpSettle();
  const card = cpByClass(page.root, 'policy-card').find((c) => cpByClass(c, 'rt-nm')[0].textContent.startsWith('UCP Decision-1'));
  const save = cpButton(card, '保存并热生效');
  save.click();
  await cpSettle();
  assert.equal(h.calls.filter((c) => c.method === 'POST').length, 1);
  assert.equal(save.textContent, '失败：changed on disk');
  assert.equal(save.disabled, true);
  h.timers.advance(3500);
  assert.equal(save.textContent, '保存并热生效');
  assert.equal(save.disabled, false);
  assert.equal(h.calls.filter((c) => c.method === 'GET').length, 5, 'a rejected write does not reload over the draft');
});

test('policies page: invalid raw JSON is reported and never sent; compaction presets post trigger_tokens', async () => {
  const h = cpHarness(cpPolicyRoutes({ 'POST /api/ucp/compaction': { body: { ok: true, sha256: 'ffffffff66' } } }));
  const page = createPoliciesPage(h.kit);
  page.open();
  await cpSettle();
  const card = cpByClass(page.root, 'policy-card')[0];
  cpButton(card, '高级 JSON').click();
  cpByClass(card, 'pol-raw')[0].value = '{broken';
  cpButton(card, '保存并热生效').click();
  await cpSettle();
  assert.equal(h.calls.filter((c) => c.method === 'POST').length, 0);
  assert.match(h.notices[0], /^JSON 语法错误：/);
  cpButton(page.root, '850K').click();
  await cpSettle();
  const post = h.calls.find((c) => c.method === 'POST');
  assert.deepEqual([post.url, post.body], ['/api/ucp/compaction', { trigger_tokens: 850000 }]);
});

test('sentinel card: live telemetry, SHA, candidate and guarded-channel-only breaker banner', async () => {
  const body = cpAgyDoc();
  const h = cpHarness(cpPolicyRoutes({ [`GET ${cpAgyPath}`]: { body } }));
  const page = createPoliciesPage(h.kit);
  const card = () => cpByClass(page.root, 'agy-safety-policy-card')[0];
  const banner = () => cpByClass(card(), 'agy-breaker-pill')[0]?.textContent;
  page.open();
  await cpSettle();
  assert.equal(cpByClass(card(), 'rt-nm')[0].textContent, 'Antigravity 违规信号哨兵 (agy-safety-policy.json)');
  assert.equal(cpByClass(card(), 'rt-nm')[0].title, 'Antigravity 违规信号哨兵 (agy-safety-policy.json)');
  assert.equal(cpByClass(card(), 'pol-sha')[0].textContent, 'UCP 已热加载 · abababab');
  assert.equal(banner(), '⚠ watched-channel 渠道已锁定（需手动解除）· safety_signals_violative');
  assert.match(card().textContent, /哨兵线程：运行中 · 日志：可读 \(\/runtime\/sentinel\.log\)/);
  assert.match(card().textContent, /窗口命中 2 \/ 5 · 累计命中 18 · 触发熔断 1 次（introspectionVerdicts 2）/);
  assert.match(card().textContent, /最近命中 .+ · 最近熔断 /);
  assert.match(card().textContent, /候选：candidate-x/);
  assert.doesNotMatch(card().textContent, /not the guarded channel/);

  body.channel_breakers['watched-channel'] = { latched: false, remaining_seconds: 125, reason: 'temporary' };
  page.refresh();
  await cpSettle();
  assert.equal(banner(), '⚠ watched-channel 渠道暂停中（剩余 2:05）· temporary');
  delete body.channel_breakers['watched-channel'].reason;
  page.refresh();
  await cpSettle();
  assert.equal(banner(), '⚠ watched-channel 渠道暂停中（剩余 2:05）');
  delete body.channel_breakers['watched-channel'];
  page.refresh();
  await cpSettle();
  assert.equal(banner(), undefined, 'no breaker for live.channel must not display another channel');
  // Server-declared channel wins and still works when the gateway view is down or carries no channel.
  body.channel = 'server-channel';
  body.channel_breakers['server-channel'] = { latched: true, reason: 'safety_signals_violative' };
  body.live = { available: false, file: { sha256: 'abababab01' } };
  page.refresh();
  await cpSettle();
  assert.equal(banner(), '⚠ server-channel 渠道已锁定（需手动解除）· safety_signals_violative');
  delete body.channel;
  delete body.channel_breakers['server-channel'];
  body.live = { available: false, file: { sha256: 'abababab01', error: 'invalid', serving_last_good: true } };
  page.refresh();
  await cpSettle();
  assert.match(card().textContent, /无法获取 UCP 哨兵实时状态；当前仅显示磁盘配置，仍可保存并等待热加载。/);
  assert.match(card().textContent, /无法读取 agy-safety-policy.json（invalid），UCP 正在使用上一份有效配置/);
  assert.match(card().textContent, /磁盘 abababab · UCP abababab/);
  page.close();
});

test('sentinel card: inline channel breaker release button clears guarded channel and reloads', async () => {
  const body = cpAgyDoc();
  const h = cpHarness(cpPolicyRoutes({
    [`GET ${cpAgyPath}`]: { body },
    'POST /api/ucp/clear': (req) => {
      assert.deepEqual(req.body, { scope: 'channel', name: 'watched-channel' });
      delete body.channel_breakers['watched-channel'];
      return { body: { ok: true, cleared: [], released_channels: ['watched-channel'] } };
    },
  }));
  const page = createPoliciesPage(h.kit);
  h.doc.body.appendChild(page.root);
  const card = () => cpByClass(page.root, 'agy-safety-policy-card')[0];
  page.open();
  await cpSettle();
  const releaseBtn = cpByClass(card(), 'btn-channel-clear')[0];
  assert.ok(releaseBtn, 'sentinel card must expose inline release button while channel is locked');
  assert.equal(releaseBtn.textContent, '解除 watched-channel 渠道锁定');
  releaseBtn.click();
  await cpSettle();
  cpButton(card(), '取消').click();
  await cpSettle();
  assert.equal(h.calls.filter((c) => c.method === 'POST').length, 0);
  releaseBtn.click();
  await cpSettle();
  const askConfirm = cpButton(card(), '确定');
  assert.ok(askConfirm, 'clicking release must ask inline confirmation');
  askConfirm.click();
  await cpSettle();
  assert.equal(h.calls.filter((c) => c.method === 'POST' && c.url === '/api/ucp/clear').length, 1);
  assert.equal(cpByClass(card(), 'agy-breaker-pill').length, 0);
  assert.equal(cpByClass(card(), 'btn-channel-clear').length, 0);
  page.close();
});

test('sentinel card: dirty form, numeric and verdict checks, restore defaults and partial save', async () => {
  const body = cpAgyDoc();
  const h = cpHarness(cpPolicyRoutes({
    [`GET ${cpAgyPath}`]: { body },
    [`POST ${cpAgyPath}`]: ({ body: patch }) => {
      body.policy = { ...body.policy, ...patch };
      body.sha256 = 'cdcdcdcd02';
      return { body: { ok: true, sha256: body.sha256 } };
    },
  }));
  const page = createPoliciesPage(h.kit);
  page.open();
  await cpSettle();
  const card = cpByClass(page.root, 'agy-safety-policy-card')[0];
  const field = (name) => findAll(card, (n) => n.name === name)[0];
  const checks = findAll(card, (n) => n.name === 'verdicts');
  const save = cpButton(card, '保存并热生效');
  const reset = cpButton(card, '重置');
  assert.equal(save.disabled, true);
  assert.equal(reset.disabled, true);
  assert.deepEqual(checks.map((n) => [n.value, n.checked]), cpAgyVerdicts.map((v) => [v, true]));
  assert.deepEqual(['trip_threshold', 'window_seconds', 'breaker_ttl_s', 'poll_interval_s']
    .map((name) => [field(name).min, field(name).max, field(name).step]),
  [['1', '100', '1'], ['30', '86400', '1'], ['60', '604800', '1'], ['0.5', '60', '0.5']]);
  cpButton(card, '已开启').click();
  assert.equal(cpButton(card, '已停用').getAttribute('aria-pressed'), 'false');
  assert.equal(save.disabled, false);
  reset.click();
  assert.equal(save.disabled, true);
  assert.equal(cpButton(card, '已开启').getAttribute('aria-pressed'), 'true');
  assert.ok(!h.calls.some((c) => c.method === 'POST'));

  cpButton(card, '恢复默认值').click();
  assert.equal(field('trip_threshold').value, '3');
  assert.equal(cpButton(card, '已关闭（按 TTL 自动恢复）').getAttribute('aria-pressed'), 'false');
  field('trip_threshold').value = '0';
  field('trip_threshold').dispatchEvent({ type: 'input' });
  save.click();
  assert.equal(h.notices.at(-1), '触发阈值 须为 1–100 之间的整数');
  field('trip_threshold').value = '3';
  for (const check of checks) { check.checked = false; check.dispatchEvent({ type: 'change' }); }
  save.click();
  assert.equal(h.notices.at(-1), '至少勾选一项监控判定类型 (verdicts)');
  assert.ok(!h.calls.some((c) => c.method === 'POST'));

  checks[2].checked = true;
  checks[2].dispatchEvent({ type: 'change' });
  field('log_path').value = '/updated/sentinel.log';
  field('log_path').dispatchEvent({ type: 'input' });
  cpButton(card, '已开启').click();
  assert.equal(cpByClass(card, 'warn').some((n) => !n.hidden && n.textContent === '有未保存修改'), true);
  save.click();
  await cpSettle();
  assert.deepEqual(h.calls.filter((c) => c.method === 'POST').map(({ url, body: patch }) => [url, patch]), [[cpAgyPath,
    { enabled: false, trip_threshold: 3, latch_breaker: false, verdicts: ['embeddingVerdicts'], log_path: '/updated/sentinel.log' }]]);
  assert.match(cpByClass(page.root, 'agy-safety-policy-card')[0].textContent, /配置已保存，UCP 尚未热加载新版本。请稍后刷新状态。/);
  page.close();
});

test('sentinel card: advanced JSON takes precedence and endpoint errors remain card-local', async () => {
  const body = cpAgyDoc();
  const routes = cpPolicyRoutes({ [`GET ${cpAgyPath}`]: { body }, [`POST ${cpAgyPath}`]: { body: { ok: true } } });
  const h = cpHarness(routes);
  const page = createPoliciesPage(h.kit);
  page.open();
  await cpSettle();
  const card = cpByClass(page.root, 'agy-safety-policy-card')[0];
  cpButton(card, '已开启').click();
  cpButton(card, '高级 JSON').click();
  const raw = cpByClass(card, 'pol-raw')[0];
  assert.equal(raw.hidden, false);
  const save = cpButton(card, '保存并热生效');
  assert.equal(save.disabled, true, 'the untouched JSON is independent of the form draft');
  raw.value = '{broken';
  raw.dispatchEvent({ type: 'input' });
  save.click();
  assert.match(h.notices.at(-1), /^JSON 语法错误：/);
  raw.value = '{"poll_interval_s":3}';
  raw.dispatchEvent({ type: 'input' });
  save.click();
  await cpSettle();
  assert.deepEqual(h.calls.filter((c) => c.method === 'POST').map((c) => c.body), [{ poll_interval_s: 3 }]);
  routes[`GET ${cpAgyPath}`] = { status: 503, body: { error: 'unavailable', detail: '无法读取 agy-safety-policy.json' } };
  page.refresh();
  await cpSettle();
  assert.equal(cpByClass(cpByClass(page.root, 'agy-safety-policy-card')[0], 'err')[0].textContent,
    '无法读取 agy-safety-policy.json');
  assert.ok(cpButton(page.root, '850K'), 'other cards render despite the unconfigured sentinel');
  page.close();
});

test('search RAG editor uses the provided provider schema for its existing managed control', async () => {
  const h = cpHarness(cpPolicyRoutes({
    'GET /api/searxng-rag/policy': { body: {
      policy: { rerank: { order: ['vendor'], schema_model_list: ['model-a'] } },
      rerank_model_fields: { vendor: 'schema_model_list' },
      live_status: { reranker: { order: ['vendor'], vendor: { has_key: true, models: ['model-a'] } } },
    } },
    'POST /api/searxng-rag/policy': { body: { ok: true } },
  }));
  const page = createPoliciesPage(h.kit);
  page.open();
  await cpSettle();
  const card = cpByClass(page.root, 'policy-card').find((n) => cpByClass(n, 'rt-nm')[0].textContent.startsWith('SearXNG'));
  assert.match(card.textContent, /Rerank Vendor · 已纳入顺序/);
  const input = cpByClass(card, 'pol-in').find((n) => n.value === 'model-a');
  input.value = 'model-b';
  cpButton(card, '保存并热生效').click();
  await cpSettle();
  assert.deepEqual(h.calls.find((c) => c.method === 'POST').body.rerank.schema_model_list, ['model-b']);
  page.close();
});

// ── Service frames and code layer ────────────────────────────────────────

test('service frames: iframe created on first visit, runtime proxy URLs, unload on leave', () => {
  const h = cpHarness({}, { origin: 'https://host.example:8853' });
  const host = h.kit.el('div');
  const frames = createServiceFrames(h.kit, { host });
  assert.equal(host.children.length, 0, 'no iframe before a service tab opens');
  frames.show('bifrost');
  assert.equal(host.children.length, 1);
  assert.equal(frames.frame.getAttribute('src'), 'https://host.example:8854/');
  frames.show('cpa');
  assert.match(frames.frame.getAttribute('src'), /^https:\/\/host\.example:8855\/management\.html\?_=\d+$/);
  frames.show('a2a');
  assert.equal(frames.frame.getAttribute('src'), 'https://host.example:8860/');
  frames.show('gw');
  assert.equal(frames.frame.getAttribute('src'), 'https://host.example:8861/');
  frames.show('gwlogin');
  assert.equal(frames.frame.getAttribute('src'), 'https://host.example:8865/');
  frames.hide();
  assert.equal(frames.frame.getAttribute('src'), null);
  assert.equal(frames.frame.hidden, true);
  assert.equal(findAll(host, (n) => String(n.getAttribute?.('src') ?? '').includes('127.0.0.1')).length, 0);
  frames.dispose();
  assert.equal(h.win.listenerCount('message'), 0);
});

test('service frames: reload keeps the address on acknowledgement and falls back to the last reported path', () => {
  const h = cpHarness({}, { origin: 'http://host.example:18850' });
  const host = h.kit.el('div');
  const frames = createServiceFrames(h.kit, { host });
  frames.show('bifrost');
  const posted = [];
  const child = { postMessage: (m, o) => posted.push([m, o]) };
  frames.frame.contentWindow = child;
  const origin = 'http://host.example:18851';
  h.win.dispatch('message', { source: child, origin, data: { ws: 'svc-href', href: '/logs?period=30d' } });
  // Negative control: a message from another window is ignored.
  h.win.dispatch('message', { source: {}, origin, data: { ws: 'svc-href', href: '/evil' } });
  frames.reload();
  assert.deepEqual(posted, [['ws-svc-reload', origin]]);
  h.win.dispatch('message', { source: child, origin, data: 'ws-svc-reloading' });
  h.timers.advance(350);
  assert.equal(frames.frame.contentWindow, child, 'an acknowledged reload keeps the iframe');
  frames.reload();
  h.timers.advance(350);
  assert.notEqual(frames.frame.contentWindow, child);
  assert.equal(frames.frame.getAttribute('src'), `${origin}/logs?period=30d`);
  assert.equal(h.notices.length, 0);
});

test('service frames: the refresh hook status lives with its page and only the frame may report it', () => {
  const h = cpHarness({}, { origin: 'http://host.example:18850' });
  const host = h.kit.el('div');
  const seen = [];
  const frames = createServiceFrames(h.kit, { host, onRefreshState: (id, state) => seen.push([id, state]) });
  frames.show('bifrost');
  const child = { postMessage() {} };
  frames.frame.contentWindow = child;
  const origin = 'http://host.example:18851';
  const say = (data, extra = {}) => h.win.dispatch('message', { source: child, origin, data, ...extra });
  assert.equal(frames.refreshState('bifrost'), null);
  say({ ws: 'svc-refresh', state: 'ready' });
  assert.equal(frames.refreshState('bifrost'), 'ready');
  // Negative controls: another window, another origin, an unknown state.
  say({ ws: 'svc-refresh', state: 'unsupported' }, { source: {} });
  say({ ws: 'svc-refresh', state: 'unsupported' }, { origin: 'http://evil.example' });
  say({ ws: 'svc-refresh', state: 'bogus' });
  assert.equal(frames.refreshState('bifrost'), 'ready');
  say({ ws: 'svc-refresh', state: 'unsupported' });
  assert.equal(frames.refreshState('bifrost'), 'unsupported');
  // A fallback reload opens a new page: the old report is gone until the new page speaks.
  frames.reload();
  h.timers.advance(350);
  assert.equal(frames.refreshState('bifrost'), null);
  frames.frame.contentWindow = child;
  say({ ws: 'svc-refresh', state: 'ready' });
  frames.show('cpa');
  assert.equal(frames.refreshState('bifrost'), null, 'switching tabs unloads the Bifrost page');
  frames.show('bifrost');
  frames.frame.contentWindow = child;
  say({ ws: 'svc-refresh', state: 'ready' });
  frames.hide();
  assert.equal(frames.refreshState('bifrost'), null);
  assert.deepEqual(seen, [['bifrost', 'ready'], ['bifrost', 'unsupported'], ['bifrost', null], ['bifrost', 'ready'],
    ['bifrost', null], ['bifrost', 'ready'], ['bifrost', null]]);
  frames.dispose();
});

test('mountControlPanel: the reload button shows the Bifrost auto-refresh status and warns when it is broken', () => {
  const h = cpShellHarness();
  h.panel.activate();
  const reload = cpByClass(h.container, 'cp-reload')[0];
  const child = { postMessage() {} };
  h.panel.frames.frame.contentWindow = child;
  const say = (state) => h.win.dispatch('message', { source: child, origin: 'https://host.example:8854',
    data: { ws: 'svc-refresh', state } });
  assert.equal(reload.title, '重新载入当前页');
  say('ready');
  assert.match(reload.title, /选择 1 小时时间窗时，每 30 秒自动刷新/);
  assert.equal(reload.getAttribute('aria-label'), reload.title);
  assert.equal(reload.classList.contains('warn'), false);
  say('unsupported');
  assert.match(reload.title, /自动刷新未生效/);
  assert.equal(reload.classList.contains('warn'), true);
  cpButton(h.container, '模型').click();
  assert.equal(reload.title, '重新载入当前页', 'other tabs show the plain title');
  assert.equal(reload.classList.contains('warn'), false);
  h.panel.dispose();
});

test('code layer: takeover follows the legacy {owner: bool} reply (owner === false reclaims)', async () => {
  const replies = [];
  const h = cpHarness({ 'GET /api/code/owner': () => ({ body: replies.shift() }) }, { origin: 'http://host.example:18850' });
  const host = h.kit.el('div');
  h.doc.body.appendChild(host);
  const code = createCodeLayer(h.kit, { host });
  assert.equal(code.frame, null, 'no iframe before the layer opens');
  code.open();
  const first = code.frame;
  assert.equal(first.getAttribute('src'), 'http://host.example:18856/');
  assert.equal(first.getAttribute('allow'), 'clipboard-read; clipboard-write');
  const child = { postMessage() {} };
  first.contentWindow = child;
  // Untrusted origin messages from the frame window must be ignored (neither overwrite inst nor close).
  h.win.dispatch('message', { source: child, origin: 'http://host.example:18856', data: { ws: 'code-inst', inst: 'inst-1' } });
  h.win.dispatch('message', { source: child, origin: 'https://evil.invalid', data: { ws: 'code-inst', inst: 'spoof' } });
  h.win.dispatch('message', { source: child, origin: 'https://evil.invalid', data: 'ws-code-close' });
  assert.equal(code.root.hidden, false, 'untrusted origin close must not hide code layer');
  // Still the owner (extra fields alongside are ignored).
  replies.push({ owner: true, displaced: false });
  code.close();
  code.open();
  await cpSettle();
  assert.equal(h.calls.at(-1).url, '/api/code/owner?now=1&inst=inst-1');
  assert.equal(code.frame, first, 'an owner keeps its instance');
  // A reply without an explicit owner:false never reclaims (negative control).
  replies.push({ displaced: true });
  code.close();
  code.open();
  await cpSettle();
  assert.equal(code.frame, first, 'only owner === false reclaims');
  // Displaced: owner === false, and the layer reclaims.
  replies.push({ owner: false });
  code.close();
  code.open();
  await cpSettle();
  assert.notEqual(code.frame, first);
  assert.equal(code.state, 'live');
});

test('code layer: eviction shows the take-over bar; late messages from a removed iframe are ignored', () => {
  const h = cpHarness();
  const host = h.kit.el('div');
  const code = createCodeLayer(h.kit, { host });
  code.open();
  const old = code.frame;
  const child = { postMessage() {} };
  old.contentWindow = child;
  h.win.dispatch('message', { source: child, data: 'ws-code-evicted' });
  assert.equal(code.state, 'evicted');
  const gone = cpByClass(code.root, 'cp-codegone')[0];
  assert.equal(gone.hidden, false);
  h.win.dispatch('message', { source: child, data: 'ws-code-evicted' });
  assert.equal(code.state, 'evicted');
  cpButton(code.root, '在此处接管').click();
  assert.equal(code.state, 'live');
  assert.equal(gone.hidden, true);
  h.doc.dispatch('keydown', { key: 'Escape' });
  assert.equal(code.isOpen, false);
  code.dispose();
  assert.equal(h.win.listenerCount('message'), 0);
});

test('code layer on desktop never suspends the workspace and preserves the iframe', () => {
  const h = cpHarness();
  const host = h.kit.el('div');
  const code = createCodeLayer(h.kit, {
    host,
    onSuspendUnderlying: () => assert.fail('desktop suspended the workspace'),
    onResumeUnderlying: () => assert.fail('desktop resumed the workspace'),
  });
  code.open();
  const frame = code.frame;
  code.close();
  assert.equal(code.isOpen, false);
  assert.equal(code.frame, frame);
  assert.ok(frame.getAttribute('src'));
  code.dispose();
});

test('touch code layer invalidates a pending handover after reopening, even if closed again', async () => {
  const h = cpHarness();
  h.win.matchMedia = () => ({ matches: true });
  const transitions = [];
  const code = createCodeLayer(h.kit, {
    host: h.kit.el('div'),
    onSuspendUnderlying: () => transitions.push('suspend'),
    onResumeUnderlying: () => transitions.push('resume'),
  });
  code.open();
  const frame = code.frame;
  const src = frame.getAttribute('src');
  frame.contentWindow = { postMessage() {} }; // Leave both handovers pending until their own deadlines.
  code.close();
  h.timers.advance(80);
  code.open();
  assert.equal(code.frame, frame);
  assert.equal(code.isOpen, true);
  code.close();
  h.timers.advance(920); // First close settles; the second one still owns the iframe.
  await cpSettle();
  assert.equal(code.frame.getAttribute('src'), src, 'the older close cannot unload the latest frame');
  assert.ok(code.frame === frame);
  assert.deepEqual(transitions, ['suspend', 'resume', 'suspend', 'resume']);
  h.timers.advance(80);
  await cpSettle();
  assert.equal(code.frame.getAttribute('src'), null);
  assert.equal(code.state, 'none');
  code.dispose();
});

// ── Shell: mountControlPanel ─────────────────────────────────────────────

function cpShellHarness({
  onClose, coarse = false, onSuspendUnderlying, onResumeUnderlying, pageLoaders, routes = {}, origin = 'https://host.example:8853',
} = {}) {
  const h = cpHarness({
    'GET /api/ucp/routes': { body: cpRoutesDoc() },
    'GET /api/cpa/overrides': { body: null },
    'GET /api/hosts': { body: { hosts: [] } },
    'GET /api/hosts/stats': { body: { hosts: [] } },
    'GET /api/vpnbox/status': { body: { tunnels: [] } },
    'GET /api/colab/status': { body: {} },
    ...routes,
  }, { origin });
  if (coarse) h.win.matchMedia = () => ({ matches: true });
  const container = h.doc.createElement('section');
  h.doc.body.appendChild(container);
  const panel = mountControlPanel({
    container, api: h.api, document: h.doc, window: h.win,
    setTimer: h.timers.setTimeout, clearTimer: h.timers.clearTimeout,
    setRepeat: h.timers.setInterval, clearRepeat: h.timers.clearInterval,
    onClose, onSuspendUnderlying, onResumeUnderlying, pageLoaders,
  });
  return { ...h, container, panel };
}

test('mountControlPanel forwards synchronous, idempotent touch suspend and resume', async () => {
  const order = [];
  const h = cpShellHarness({
    coarse: true,
    onSuspendUnderlying: () => order.push('suspend'),
    onResumeUnderlying: () => order.push('resume'),
  });
  h.panel.activate();
  const code = h.panel.code;
  // Code (VS Code) is a peer overlay opened via #codebtn, NOT a tab inside #svc.
  assert.equal(findAll(h.panel.root, (n) => n.tagName === 'BUTTON' && n.textContent === '代码').length, 0);
  code.open();
  assert.deepEqual(order, ['suspend']);
  code.open();
  assert.deepEqual(order, ['suspend']);
  const frame = code.frame;
  const child = { postMessage: (msg) => { if (msg === 'ws-code-handover') order.push('handover'); } };
  frame.contentWindow = child;
  code.close();
  assert.equal(code.isOpen, false);
  assert.deepEqual(order, ['suspend', 'resume', 'handover']);
  code.close();
  assert.equal(code.frame, frame, 'the editor is retained pending handover');
  h.win.dispatch('message', { source: child, data: 'ws-code-handed' });
  await cpSettle();
  assert.equal(code.frame.getAttribute('src'), null);
  code.open();
  code.frame.contentWindow = child;
  h.panel.dispose();
  assert.deepEqual(order, ['suspend', 'resume', 'handover', 'suspend', 'resume', 'handover']);
  assert.equal(h.win.listenerCount('message'), 0, 'disposal cancels the pending handover listener');
  assert.equal(h.timers.pendingCount, 0);
});

const cpStylesheets = (doc) => doc.head.children.filter((n) => n.tagName === 'LINK');

test('mountControlPanel: CSS once, zero requests and timers until activate, lazy service iframe', async () => {
  const h = cpShellHarness();
  assert.deepEqual(cpStylesheets(h.doc).map((l) => l.getAttribute('href')), ['/static/control-panel/control-panel.css']);
  const second = mountControlPanel({ container: h.doc.createElement('div'), api: h.api, document: h.doc, window: h.win });
  assert.equal(cpStylesheets(h.doc).length, 1);
  second.dispose();
  assert.equal(h.calls.length, 0);
  assert.equal(h.timers.pendingCount, 0);
  assert.equal(findAll(h.container, (n) => n.tagName === 'IFRAME').length, 0);
  // Negative control: the tab bar renders (DOM work at mount is allowed), only work is deferred.
  assert.ok(cpButton(h.container, '模型'));
  h.panel.activate();
  await cpSettle();
  assert.equal(h.calls.length, 0, 'the default Bifrost tab is an iframe, not a request');
  const frame = h.panel.frames.frame;
  assert.equal(frame.getAttribute('src'), 'https://host.example:8854/');
  cpButton(h.container, '模型').click();
  await cpSettle();
  assert.deepEqual(h.calls.map((c) => c.url).sort(), ['/api/cpa/overrides', '/api/ucp/routes']);
  assert.equal(frame.getAttribute('src'), null, 'leaving a service tab unloads its UI');
  assert.equal(h.timers.pendingCount, 1, 'the cooldown countdown runs while visible');
  h.panel.deactivate();
  await cpSettle();
  assert.equal(h.timers.pendingCount, 0);
  h.panel.dispose();
  assert.equal(h.win.listenerCount('message'), 0);
  assert.equal(h.doc.listenerCount('visibilitychange'), 0);
  assert.equal(h.doc.listenerCount('keydown'), 0);
});

test('mountControlPanel: current lazy load and mount failures show a notice, but stale failures do not', async () => {
  const first = Promise.withResolvers();
  let loads = 0;
  const h = cpShellHarness({ pageLoaders: { models: () => {
    if (++loads === 1) return first.promise;
    if (loads === 2) throw new Error('Module load failed');
    return () => { throw new Error('Page mount failed'); };
  } } });
  try {
    const notice = h.container.querySelector('.cp-notice');
    h.panel.activate();
    cpButton(h.container, '模型').click();
    await cpSettle();
    cpButton(h.container, 'Bifrost').click();
    first.reject(new Error('Stale failure'));
    await cpSettle();
    assert.equal(notice.hidden, true);

    for (const message of ['Module load failed', 'Page mount failed']) {
      cpButton(h.container, '模型').click();
      await cpSettle();
      assert.equal(notice.hidden, false);
      assert.equal(notice.textContent, message);
      cpButton(h.container, 'Bifrost').click();
    }
  } finally {
    h.panel.dispose();
  }
});

test('mountControlPanel: host sampling polls only while the hosts tab is open and the page visible', async () => {
  const h = cpShellHarness();
  h.panel.activate();
  cpButton(h.container, '主机').click();
  await cpSettle();
  const statsCalls = () => h.calls.filter((c) => c.url === '/api/hosts/stats').length;
  assert.equal(statsCalls(), 1);
  h.timers.advance(3000);
  await cpSettle();
  assert.equal(statsCalls(), 2);
  h.doc.visibilityState = 'hidden';
  h.doc.dispatch('visibilitychange');
  h.timers.advance(9000);
  await cpSettle();
  assert.equal(statsCalls(), 2, 'a hidden page samples nothing');
  h.doc.visibilityState = 'visible';
  h.doc.dispatch('visibilitychange');
  await cpSettle();
  assert.equal(statsCalls(), 3);
  cpButton(h.container, '模型').click();
  h.timers.advance(9000);
  await cpSettle();
  assert.equal(statsCalls(), 3, 'switching tabs stops sampling');
  h.panel.dispose();
});

const BRIDGES_PATH = '/api/web-bridges';
const BRIDGE_LOGIN = `${BRIDGES_PATH}/gw/login`;
const BRIDGE_CANCEL = `${BRIDGE_LOGIN}/cancel`;

function cpBridgeReply(login, accounts = []) {
  return { body: { bridges: [{ id: 'a2a', login_supported: false }, {
    id: 'gw', label: 'Gemini Web', reachable: true, error: null, accounts, login_supported: true, login,
  }] } };
}

test('Gemini Web tab shows account badges and polls only when the tab and document are visible', async () => {
  const h = cpShellHarness({ origin: 'https://host.example:8850', routes: {
    [`GET ${BRIDGES_PATH}`]: cpBridgeReply({ state: 'idle' }, [
      { id: 'fake-1', label: 'Ready account', state: 'ready', needs_login: false },
      { id: 'fake-2', label: 'Expired account', state: 'ready', needs_login: true, detail: 'Session has expired' },
      { id: 'fake-3', label: 'Cooling account', state: 'cooldown', needs_login: false },
    ]),
  } });
  const count = () => h.calls.filter((c) => c.url === BRIDGES_PATH).length;
  h.panel.show('gw');
  assert.equal(count(), 0);
  h.panel.activate();
  await cpSettle();
  const tabs = cpByClass(h.container, 'cp-tabstrip')[0].children;
  assert.equal(tabs.findIndex((tab) => tab.dataset.v === 'gw'), tabs.findIndex((tab) => tab.dataset.v === 'a2a') + 1);
  assert.equal(h.panel.frames.frame.getAttribute('src'), 'https://host.example:8858/');
  const strip = cpByClass(h.container, 'cp-web-bridge')[0];
  assert.equal(strip.hidden, false);
  assert.deepEqual(strip.parentNode.children, [strip, h.panel.frames.frame]);
  const badges = cpByClass(strip, 'cp-bridge-badge');
  assert.deepEqual(badges.map((node) => node.textContent), ['Ready account · 就绪', 'Expired account · 需重新登录', 'Cooling account · 冷却中']);
  assert.deepEqual(badges.map((node) => ['ok', 'warn', 'half'].find((c) => node.classList.contains(c))), ['ok', 'warn', 'half']);
  assert.match(badges[1].title, /Session has expired/);
  assert.equal(cpButton(strip, '用 Camoufox 重新登录').disabled, false);
  assert.equal(count(), 1);

  let finish;
  h.routes[`GET ${BRIDGES_PATH}`] = () => new Promise((resolve) => { finish = resolve; });
  h.timers.advance(15_000);
  await cpSettle();
  assert.equal(count(), 2);
  const pending = h.calls.at(-1).init.signal;
  h.doc.visibilityState = 'hidden';
  h.doc.dispatch('visibilitychange');
  assert.equal(pending.aborted, true);
  finish(cpBridgeReply({ state: 'running', phase: 'waiting_login', url_hint: 'gwlogin' }));
  h.timers.advance(60_000);
  await cpSettle();
  assert.equal(count(), 2);
  assert.equal(h.panel.frames.frame.getAttribute('src'), 'https://host.example:8858/', 'aborted response cannot switch iframe');

  h.routes[`GET ${BRIDGES_PATH}`] = { status: 503, body: { error: 'bridge_unavailable', detail: 'Probe failed' } };
  const last = h.calls.length;
  h.doc.visibilityState = 'visible';
  h.doc.dispatch('visibilitychange');
  await cpSettle();
  assert.equal(count(), 3);
  assert.match(cpByClass(strip, 'cp-bridge-badge')[0].textContent, /Probe failed/);
  assert.equal(h.calls[last].init.signal.aborted, false);
  assert.equal(cpButton(strip, '用 Camoufox 重新登录').disabled, false, 'actions survive a failed refresh');
  h.panel.show('a2a');
  assert.equal(strip.hidden, true);
  h.timers.advance(60_000);
  await cpSettle();
  assert.equal(count(), 3);
  h.panel.dispose();
  assert.equal(h.timers.pendingCount, 0);
});

test('Gemini Web status allows a slow probe and reopens from its cached controls without the helper frame', async () => {
  let finish = null;
  let reply = cpBridgeReply({ state: 'running', phase: 'waiting_login', url_hint: 'gwlogin', message: 'cached' });
  const h = cpShellHarness({ origin: 'http://host.example:18850', routes: {
    [`GET ${BRIDGES_PATH}`]: () => (finish ? new Promise((resolve) => { finish = resolve; }) : reply),
  } });
  h.panel.activate();
  cpButton(h.container, 'Gemini Web').click();
  await cpSettle();
  assert.equal(h.panel.frames.frame.getAttribute('src'), 'http://host.example:18862/');
  cpButton(h.container, 'AI Studio').click();
  finish = () => {};
  cpButton(h.container, 'Gemini Web').click();
  await cpSettle();
  const pending = h.calls.at(-1).init.signal;
  const strip = cpByClass(h.container, 'cp-web-bridge')[0];
  assert.equal(h.panel.frames.frame.getAttribute('src'), 'http://host.example:18858/', 'cached helper hints never route the iframe');
  assert.equal(cpButton(strip, '取消登录').hidden, false);
  assert.equal(cpByClass(strip, 'cp-bridge-hint')[0].hidden, true);
  h.timers.advance(15_000);
  await cpSettle();
  assert.equal(pending.aborted, false, 'the backend probe budget exceeds the old default timeout');
  h.timers.advance(5_000);
  await cpSettle();
  assert.equal(pending.aborted, true);
  h.panel.dispose();
});

test('Gemini Web starts login, follows only a valid helper hint, and offers cancel retry', async () => {
  let login = { state: 'idle' };
  let failCancel = true;
  const h = cpShellHarness({ origin: 'http://host.example:18850', routes: {
    [`GET ${BRIDGES_PATH}`]: () => cpBridgeReply(login),
    [`POST ${BRIDGE_LOGIN}`]: () => {
      login = { state: 'running', phase: 'starting', message: '正在打开 Camoufox' };
      return { status: 202, body: { login } };
    },
    [`POST ${BRIDGE_CANCEL}`]: () => {
      login = { state: 'failed', message: failCancel ? '清理失败，可以重试' : '已取消', cleanup_pending: failCancel };
      return { status: failCancel ? 503 : 200, body: { login, ...(failCancel ? { error: 'login_cancel_failed' } : {}) } };
    },
  } });
  h.panel.activate();
  cpButton(h.container, 'Gemini Web').click();
  await cpSettle();
  const start = cpButton(h.container, '用 Camoufox 重新登录');
  const cancel = cpButton(h.container, '取消登录');
  const status = cpByClass(h.container, 'cp-bridge-job')[0];
  const hint = cpByClass(h.container, 'cp-bridge-hint')[0];
  const frame = h.panel.frames.frame;
  const expectGw = () => assert.equal(frame.getAttribute('src'), 'http://host.example:18858/');
  const advance = async (ms = 2_000) => { h.timers.advance(ms); await cpSettle(); };

  start.click();
  start.click();
  await cpSettle();
  assert.equal(h.calls.filter((c) => c.method === 'POST' && c.url === BRIDGE_LOGIN).length, 1);
  assert.equal(start.hidden, true);
  assert.equal(cancel.hidden, false);
  assert.match(status.textContent, /正在启动登录助手.*正在打开 Camoufox/);
  expectGw();

  login = { state: 'running', phase: 'helper_ready', message: '助手正在等候', url_hint: 'untrusted' };
  await advance();
  expectGw();
  assert.equal(hint.hidden, true);
  login = { ...login, url_hint: 'gwlogin' };
  await advance();
  assert.equal(frame.getAttribute('src'), 'http://host.example:18862/');
  assert.match(status.textContent, /登录助手已就绪.*助手正在等候/);
  assert.match(hint.textContent, /「账号」→「添加账号」→「浏览器登录」/);
  assert.equal(hint.hidden, false);
  login = { ...login, phase: 'waiting_login', message: '在助手中登录' };
  await advance();
  assert.equal(h.panel.frames.frame, frame);
  assert.equal(frame.getAttribute('src'), 'http://host.example:18862/');
  assert.match(status.textContent, /等待登录.*在助手中登录/);
  login = { state: 'running', phase: 'importing', message: '正在读取新会话' };
  await advance();
  expectGw();
  assert.equal(hint.hidden, true);
  assert.match(status.textContent, /正在导入会话.*正在读取新会话/);

  cancel.click();
  await cpSettle();
  assert.equal(cancel.hidden, false, 'failed cleanup keeps retry available even after the job ends');
  assert.equal(start.hidden, true);
  assert.match(status.textContent, /清理未完成.*清理失败，可以重试/);
  cpButton(h.container, 'AI Studio').click();
  cpButton(h.container, 'Gemini Web').click();
  await cpSettle();
  assert.equal(cancel.hidden, false, 'a new view gets the typed cleanup state from GET');
  assert.equal(start.hidden, true);
  assert.match(status.textContent, /清理未完成/);
  assert.equal(status.classList.contains('warn'), true);
  expectGw();
  failCancel = false;
  cancel.click();
  await cpSettle();
  assert.equal(h.calls.filter((c) => c.method === 'POST' && c.url === BRIDGE_CANCEL).length, 2);
  assert.equal(cancel.hidden, true);
  assert.equal(start.hidden, false);
  assert.match(status.textContent, /已取消/);
  h.panel.dispose();
});

test('mountControlPanel: overlay close buttons and Escape call onClose; Escape closes the code layer first', () => {
  let closed = 0;
  const h = cpShellHarness({ onClose: () => { closed++; } });
  assert.ok(h.panel.root.classList.contains('cp-overlay'));
  h.panel.activate();
  const bar = cpByClass(h.container, 'cp-tabs')[0];
  const strip = cpByClass(h.container, 'cp-tabstrip')[0];
  assert.ok(bar && strip && strip.parentNode === bar, 'middle tab strip sits inside pinned cp-tabs bar');
  assert.equal(bar.children[0].classList.contains('svcx'), true, 'left close button pinned first');
  assert.equal(bar.children[1], strip, 'scrollable tab strip fills the middle');
  assert.equal(bar.children[bar.children.length - 2].classList.contains('cp-reload'), true, 'reload button pinned on right');
  assert.equal(bar.children[bar.children.length - 1].classList.contains('svcx'), true, 'right close button pinned last');
  const tabs = findAll(strip, (n) => n.getAttribute?.('role') === 'tab').map((n) => n.textContent);
  assert.deepEqual(tabs, ['Bifrost', 'CPAMC', 'AI Studio', 'Gemini Web', '模型', 'UCP 性能', '策略', '主机', 'Claude', '记忆', '应用']);
  h.panel.code.open();
  assert.equal(h.panel.code.isOpen, true);
  h.doc.dispatch('keydown', { key: 'Escape' });
  assert.equal(h.panel.code.isOpen, false);
  assert.equal(closed, 0, 'one Escape closes only the topmost layer');
  h.doc.dispatch('keydown', { key: 'Escape' });
  assert.equal(closed, 1);
  cpByClass(h.container, 'svcx')[0].click();
  assert.equal(closed, 2);
  h.panel.dispose();
  // Negative control: without onClose there is no overlay and no close button.
  const plain = cpShellHarness();
  assert.equal(plain.panel.root.classList.contains('cp-overlay'), false);
  assert.equal(cpByClass(plain.container, 'svcx').length, 0);
  plain.panel.dispose();
});

// ── Hosts page ───────────────────────────────────────────────────────────

// Hosts page parity: legacy svc.js host monitoring (polling, cards, list editor, VPN, Colab, CCU trend).

const HOSTS_SRC = new URL('../control-panel/hosts.js', import.meta.url);
const HOSTS_CLOUD_SRC = new URL('../control-panel/hosts-cloud.js', import.meta.url);
const HOSTS_NOW = Math.floor(Date.now() / 1000);

// A call matches its route with or without a query string ('/api/hosts' never matches '/api/hosts/stats').
const hostsRouteIs = (call, route) => call.path === route || call.path.startsWith(`${route}?`);

// Recording API double: every call stays pending until the test replies; an abort settles it as
// the real client does (kind 'network') unless autoAbort is false (a reply racing the abort).
function hostsFakeApi({ autoAbort = true } = {}) {
  const calls = [];
  function record(method, path, body, opts = {}) {
    let settle;
    const promise = new Promise((resolve) => { settle = resolve; });
    const call = {
      method, path, opts, signal: opts.signal ?? null, settled: false,
      body: body === undefined ? undefined : JSON.parse(JSON.stringify(body)),
    };
    call.reply = (data, status = 200) => {
      if (call.settled) return;
      call.settled = true;
      settle(classifyApiResult({ status }, data));
    };
    call.fail = () => {
      if (call.settled) return;
      call.settled = true;
      settle(classifyApiResult(null));
    };
    if (autoAbort) {
      call.signal?.addEventListener('abort', () => {
        if (call.settled) return;
        call.settled = true;
        settle({ ...classifyApiResult(null), error: 'Request aborted.' });
      }, { once: true });
    }
    calls.push(call);
    return promise;
  }
  return {
    calls,
    api: {
      getJson: (path, opts) => record('GET', path, undefined, opts),
      postJson: (path, body, opts) => record('POST', path, body, opts),
    },
    count: (route) => calls.filter((c) => hostsRouteIs(c, route)).length,
    last: (route) => [...calls].reverse().find((c) => hostsRouteIs(c, route)),
  };
}

function hostsSetup({ hidden = false, autoAbort = true, factory = createHostsPage, api = null } = {}) {
  const doc = cpDocument({ visibilityState: hidden ? 'hidden' : 'visible' });
  const win = createFakeWindow({ document: doc });
  const timers = createFakeTimers();
  const fake = hostsFakeApi({ autoAbort });
  const kit = createPanelKit({
    document: doc, window: win, api: api ?? fake.api,
    setTimer: timers.setTimeout, clearTimer: timers.clearTimeout,
    setRepeat: timers.setInterval, clearRepeat: timers.clearInterval,
  });
  const page = factory(kit);
  doc.body.appendChild(page.root);
  return { doc, timers, fake, kit, page, root: page.root };
}

async function hostsFlush(n = 4) {
  for (let i = 0; i < n; i++) await tick();
}

const hostsList = () => ({
  hosts: [
    { alias: 'local', label: 'This Mac', local: true, resolved: true, hostname: '', port: 0 },
    { alias: 'gpu1', label: 'GPU box', local: false, resolved: true, hostname: 'gpu1.example', port: 22 },
    { alias: 'stray', label: '', local: false, resolved: false, hostname: 'stray', port: 22 },
  ],
});

const hostsStats = (cpu = 12.5) => ({
  t: 1,
  hosts: [
    {
      alias: 'local', label: 'This Mac', state: 'ok', cpu, load: [1, 0.5, 0.25], ncpu: 8,
      mem: { used_kb: 8388608, total_kb: 16777216 }, disk: { used_kb: 15728640, total_kb: 16777216 },
      uptime: 90000, gpus: [{ name: 'Apple GPU', util: 30, mem_used_bytes: 1073741824 }], ms: 260,
    },
    {
      alias: 'gpu1', label: 'GPU box', state: 'ok', cpu: 50, mem: { used_kb: 1024, total_kb: 2048 },
      swap: { used_kb: 0, total_kb: 1024 },
      gpus: [{ name: 'NVIDIA GeForce RTX 3090', util: 98, mem_used_mib: 9830, mem_total_mib: 24576, temp: 75 }],
      ms: 900,
    },
    { alias: 'stray', label: '', state: 'refused', detail: 'ssh: connect to host stray port 22: Connection refused', ms: 40 },
  ],
});

const hostsVpn = (state = 'up') => ({
  t: HOSTS_NOW,
  tunnels: [{
    name: 'work', state, started_at: HOSTS_NOW - 3600, expire_at: HOSTS_NOW + 7200, remaining_s: 7200, detail: null,
  }],
});

const hostsSessions = () => [
  { name: 'train', endpoint: 'ep-abcdef0123456789', hardware: 'T4', shape: 'Standard', variant: 'GPU', orphan: false, slot: 1 },
  { name: '?', endpoint: 'gpu-orphan-endpoint-xyz', hardware: 'A100', shape: 'High-RAM', variant: 'GPU', orphan: true, slot: 2 },
];

const hostsColab = ({ range = '24h', points, sessions = hostsSessions() } = {}) => {
  const trend1 = {
    range, slot: 1, spent: { '1h': 0.5, '24h': 3, '7d': 9, '30d': 20.25 },
    points: points ?? [[HOSTS_NOW - 7200, 12, 0], [HOSTS_NOW - 3600, 11, 1], [HOSTS_NOW, 10, 1.25]],
  };
  const trend2 = { range, slot: 2, spent: {}, points: [] };
  return {
    state: 'running', balance: 10.5, rate_hr: 1.25, assignments_count: sessions.length, detail: null, sessions,
    accounts: [
      { slot: 1, state: 'running', balance: 6, rate_hr: 1.25, detail: null, errors: [], trend: trend1,
        sessions: sessions.filter((s) => s.slot === 1) },
      { slot: 2, state: 'running', balance: 4.5, rate_hr: 0, detail: null, errors: [], trend: trend2,
        sessions: sessions.filter((s) => s.slot === 2) },
    ],
    trend: { range, points: [], accounts: [trend1, trend2], spent: {} },
  };
};

// Answer every pending call of the current sampling round.
async function hostsAnswerRound(fake, { stats = hostsStats(), vpn = hostsVpn(), colab = hostsColab() } = {}) {
  const pending = fake.calls.filter((c) => !c.settled);
  // Round requests share one signal; a range-switch request has its own and is left alone.
  const rounds = new Set(fake.calls.filter((c) => c.path === '/api/hosts/stats').map((c) => c.signal));
  for (const c of pending) {
    if (c.path === '/api/hosts/stats') c.reply(stats);
    else if (c.path === '/api/vpnbox/status') c.reply(vpn);
    else if (c.path.startsWith('/api/colab/status') && rounds.has(c.signal)) c.reply(colab);
  }
  await hostsFlush();
}

async function hostsOpenWithData(setup, answers) {
  setup.page.open();
  setup.fake.last('/api/hosts').reply(hostsList());
  await hostsAnswerRound(setup.fake, answers);
}

const hostsCards = (root) => findAll(root, (n) => n.tagName === 'SECTION' && n.classList.contains('hcard')
  && !n.dataset.vpn && !n.dataset.colab);
const hostsButton = (root, text) => findAll(root, (n) => n.tagName === 'BUTTON' && n.textContent === text)[0];
const hostsCpuText = (root) => hostsCards(root)[0].querySelector('.hcpu .hv').textContent;

// Copy hosts.js + hosts-cloud.js into a scratch dir with one guard mutated, and import the copy.
async function hostsMutant(needle, replacement) {
  const dir = mkdtempSync(join(tmpdir(), 'hosts-mutant-'));
  try {
    const src = readFileSync(HOSTS_SRC, 'utf8');
    assert.equal(src.split(needle).length, 2, `mutation needle must occur exactly once: ${needle}`);
    writeFileSync(join(dir, 'hosts.js'), src.replace(needle, replacement));
    writeFileSync(join(dir, 'hosts-cloud.js'), readFileSync(HOSTS_CLOUD_SRC, 'utf8'));
    return (await import(pathToFileURL(join(dir, 'hosts.js')).href)).createHostsPage;
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
}

test('hosts: creation is inert (root class, no requests, no timers before open)', () => {
  const s = hostsSetup();
  assert.equal(s.root.className, 'cp-pane cp-hosts');
  assert.equal(s.fake.calls.length, 0);
  assert.equal(s.timers.pendingCount, 0);
  assert.equal(s.kit.pendingTimers, 0);
  assert.equal(s.root.children.length, 0);
  // Negative control: the counters do see the page's traffic once it is opened.
  s.page.open();
  assert.ok(s.fake.calls.length > 0);
  s.page.close();
});

test('hosts: open paints a skeleton frame, then one parallel round with the exact legacy routes', async () => {
  const s = hostsSetup();
  s.page.open();
  // Skeleton before any reply: header plus the footer editor button.
  assert.equal(s.root.querySelector('.svc-hd').textContent, '正在采样…');
  assert.ok(hostsButton(s.root, '编辑列表'));
  assert.deepEqual(s.fake.calls.map((c) => `${c.method} ${c.path}`), [
    'GET /api/hosts',
    'GET /api/hosts/stats',
    'GET /api/vpnbox/status',
    'GET /api/colab/status?range=24h',
  ]);
  const [, stats, vpn, colab] = s.fake.calls;
  assert.ok(stats.signal && stats.signal === vpn.signal && vpn.signal === colab.signal, 'one round, one controller');
  assert.equal(stats.opts.timeoutMs, 120000);

  s.fake.last('/api/hosts').reply(hostsList());
  await hostsFlush();
  const skeleton = hostsCards(s.root);
  assert.equal(skeleton.length, 3);
  assert.ok(skeleton.every((c) => c.querySelector('.st').className === 'st wait'));
  assert.match(s.root.querySelector('.err').textContent, /^stray 在 ~\/\.ssh\/config 中没有 Host 块/);

  await hostsAnswerRound(s.fake);
  const order = s.root.children.map((n) => n.className + (n.dataset.vpn ? ':vpn' : '') + (n.dataset.colab ? ':colab' : ''));
  assert.deepEqual(order, ['svc-hd', 'err', 'svc-rt hcard:vpn', 'svc-rt hcard:colab',
    'svc-rt hcard', 'svc-rt hcard', 'svc-rt hcard', 'svc-ft']);
  assert.equal(s.root.querySelector('.svc-hd').textContent, '3 台，1 台未采集到数据');
  const [local, gpu1, stray] = hostsCards(s.root);
  assert.equal(local.querySelector('.rt-nm').textContent, 'This Mac');
  // A clipped card name is readable from its tooltip: the shown text first, the alias only when different.
  assert.ok(local.querySelector('.rt-nm').title.startsWith('This Mac'));
  for (const card of hostsCards(s.root)) {
    const nm = card.querySelector('.rt-nm');
    assert.equal(nm.title.split('\n')[0], nm.textContent);
  }
  assert.equal(local.querySelector('.st').textContent, '正常');
  assert.equal(local.querySelector('.hms').textContent, '260ms');
  assert.equal(hostsCpuText(s.root), '12.5%');
  assert.equal(local.querySelector('.hload').textContent, '负载 1.00 / 0.50 / 0.25  共 8 核');
  const metrics = local.querySelectorAll('.hm').map((r) => `${r.querySelector('.hk').textContent}=${r.querySelector('.hv').textContent}`);
  assert.deepEqual(metrics, ['CPU=12.5%', '内存=8.0G / 16.0G', '磁盘=15.0G / 16.0G', 'GPU=30%', '显存=1.0G']);
  const diskFill = local.querySelectorAll('.hbar')[1].firstChild;
  assert.equal(diskFill.className, 'hot');
  assert.equal(diskFill.style.width, '93.8%');
  assert.equal(local.querySelector('.hgpu .hbar'), null, 'Apple GPU has no total: no bar');
  assert.equal(local.querySelectorAll('.hload')[1].textContent, '已运行 1天');
  assert.equal(gpu1.querySelector('.hgnm').textContent, 'GeForce RTX 3090');
  assert.equal(gpu1.querySelector('.hgnm').title, 'NVIDIA GeForce RTX 3090');
  assert.equal(gpu1.querySelector('.hgt').textContent, '75°C');
  assert.equal(gpu1.querySelector('.hgpu .hm .hv').textContent, '98%');
  assert.equal(gpu1.querySelectorAll('.hgpu .hv')[1].textContent, '9.6G / 24.0G');
  assert.ok(gpu1.querySelectorAll('.hk').some((k) => k.textContent === '交换'));
  assert.equal(stray.querySelector('.st').className, 'st half');
  assert.equal(stray.querySelector('.st').textContent, '端口不可达');
  assert.equal(stray.querySelector('.hfail').textContent, 'ssh: connect to host stray port 22: Connection refused');
  const vpnCard = s.root.querySelector('[data-vpn]');
  assert.equal(vpnCard.querySelector('.rt-nm').textContent, 'VPN · work');
  assert.equal(vpnCard.querySelector('.st').textContent, '已连接');
  assert.equal(vpnCard.querySelector('.hk').textContent, '认证');
  assert.equal(vpnCard.querySelector('.hv').textContent, '2小时0分');
  const colabCard = s.root.querySelector('[data-colab]');
  assert.equal(colabCard.querySelector('.hms').textContent, '1.25/h');
  assert.equal(colabCard.querySelector('.hload').textContent, '总余额 10.50 CCU');
  assert.deepEqual(colabCard.querySelectorAll('.cinm').map((n) => n.textContent),
    ['slot 1 · [train] T4', 'slot 2 · [未命名] A100 · High-RAM']);
  for (const n of [...colabCard.querySelectorAll('.cinm'), vpnCard.querySelector('.rt-nm'), colabCard.querySelector('.rt-nm')]) {
    assert.equal(n.title.split('\n')[0], n.textContent, 'tooltip starts with the clipped text');
  }
  s.page.close();
});

test('hosts: rounds repeat 3000 ms after each one ends and patch cards in place', async () => {
  const s = hostsSetup();
  await hostsOpenWithData(s);
  const firstCard = hostsCards(s.root)[0];
  const spark = firstCard.querySelector('.hspark polyline');
  assert.equal(spark.getAttribute('points'), '', 'one sample draws no line');
  assert.equal(s.timers.pendingCount, 1);
  s.timers.advance(2999);
  assert.equal(s.fake.count('/api/hosts/stats'), 1);
  s.timers.advance(1);
  assert.equal(s.fake.count('/api/hosts/stats'), 2);
  assert.equal(s.fake.last('/api/colab/status').path, '/api/colab/status?range=24h');
  assert.equal(s.timers.pendingCount, 0, 'no timer while a round is in flight');
  await hostsAnswerRound(s.fake, { stats: hostsStats(40) });
  assert.equal(hostsCards(s.root)[0], firstCard, 'same shape: patched, not rebuilt');
  const patchedName = firstCard.querySelector('.rt-nm');
  assert.equal(patchedName.title.split('\n')[0], patchedName.textContent, 'the patch keeps the full-text tooltip');
  assert.equal(hostsCpuText(s.root), '40.0%');
  assert.equal(spark.getAttribute('points'), '0.0,19.3 1.2,13.2');
  // Negative control: a shape change (ok -> timeout) does rebuild, so the identity check is meaningful.
  s.timers.advance(3000);
  const changed = hostsStats();
  changed.hosts[0] = { alias: 'local', label: 'This Mac', state: 'timeout', ms: 12000 };
  await hostsAnswerRound(s.fake, { stats: changed });
  assert.notEqual(hostsCards(s.root)[0], firstCard);
  assert.equal(hostsCards(s.root)[0].querySelector('.hfail').textContent, '超时');
  s.page.close();
});

test('hosts: close() stops the loop, aborts the round and drops a late reply', async () => {
  const s = hostsSetup({ autoAbort: false });
  await hostsOpenWithData(s);
  s.timers.advance(3000);
  const inflight = s.fake.last('/api/hosts/stats');
  s.page.close();
  assert.equal(inflight.signal.aborted, true);
  assert.equal(s.timers.pendingCount, 0);
  assert.equal(s.kit.pendingTimers, 0);
  await hostsAnswerRound(s.fake, { stats: hostsStats(77) });
  assert.equal(hostsCpuText(s.root), '12.5%', 'late reply after close is not painted');
  s.timers.advance(30000);
  assert.equal(s.fake.count('/api/hosts/stats'), 2, 'no further rounds after close');

  // Negative control: the same late reply while open is painted.
  const c = hostsSetup({ autoAbort: false });
  await hostsOpenWithData(c);
  c.timers.advance(3000);
  await hostsAnswerRound(c.fake, { stats: hostsStats(77) });
  assert.equal(hostsCpuText(c.root), '77.0%');
  c.page.close();
});

test('hosts: hidden document stops sampling; visible restarts it only while open', async () => {
  const s = hostsSetup();
  await hostsOpenWithData(s);
  s.page.onVisibility(false);
  assert.equal(s.timers.pendingCount, 0);
  s.timers.advance(30000);
  assert.equal(s.fake.count('/api/hosts/stats'), 1);
  s.page.onVisibility(true);
  assert.equal(s.fake.count('/api/hosts/stats'), 2, 'visible again: a round starts at once');
  await hostsAnswerRound(s.fake);
  s.page.close();
  s.page.onVisibility(true);
  assert.equal(s.fake.count('/api/hosts/stats'), 2, 'closed page ignores visibility');
  assert.equal(s.timers.pendingCount, 0);

  // Opening while the document is hidden paints the frame and reads the list, but samples nothing.
  const h = hostsSetup({ hidden: true });
  h.page.open();
  assert.deepEqual(h.fake.calls.map((c) => c.path), ['/api/hosts']);
  assert.equal(h.root.querySelector('.svc-hd').textContent, '正在采样…');
  assert.equal(h.timers.pendingCount, 0);
  h.doc.visibilityState = 'visible';
  h.page.onVisibility(true);
  assert.equal(h.fake.count('/api/hosts/stats'), 1);
  h.page.close();
});

test('hosts: a restart during an in-flight round resumes exactly one loop', async () => {
  const s = hostsSetup({ autoAbort: false });
  s.page.open();
  s.fake.last('/api/hosts').reply(hostsList());
  await hostsFlush();
  s.page.close();
  s.page.open(); // the new loop's first tick bounces off the busy lock
  assert.equal(s.fake.count('/api/hosts/stats'), 1);
  s.fake.calls.filter((c) => c.path === '/api/hosts' && !c.settled).forEach((c) => c.reply(hostsList()));
  await hostsAnswerRound(s.fake); // the stale round ends: the loop must resume here
  assert.equal(s.fake.count('/api/hosts/stats'), 2);
  await hostsAnswerRound(s.fake);
  assert.equal(s.timers.pendingCount, 1, 'one loop, one pending timer');
  s.timers.advance(3000);
  assert.equal(s.fake.count('/api/hosts/stats'), 3);
  s.page.close();
});

test('hosts: mutation check - reopening without waking the observer misses the fresh round', async () => {
  const factory = await hostsMutant('if (!editing) observer.wake();', 'if (!editing && !reading) observer.wake();');
  const s = hostsSetup({ autoAbort: false, factory });
  s.page.open();
  s.fake.last('/api/hosts').reply(hostsList());
  await hostsFlush();
  s.page.close();
  s.page.open();
  await hostsAnswerRound(s.fake);
  assert.equal(s.fake.count('/api/hosts/stats'), 1, 'mutant misses the immediate fresh round');
  s.page.close();
});

test('hosts: auxiliary failures never break the host view; stats failures surface the server text', async () => {
  const s = hostsSetup();
  s.page.open();
  s.fake.last('/api/hosts').reply(hostsList());
  s.fake.last('/api/vpnbox/status').reply({ error: 'boom' }, 500);
  s.fake.last('/api/colab/status').fail();
  s.fake.last('/api/hosts/stats').reply(hostsStats());
  await hostsFlush();
  assert.equal(hostsCards(s.root).length, 3);
  assert.equal(s.root.querySelector('[data-vpn]'), null);
  assert.equal(s.root.querySelector('[data-colab]'), null);
  s.timers.advance(3000);
  await hostsAnswerRound(s.fake);
  assert.ok(s.root.querySelector('[data-vpn]'));
  assert.ok(s.root.querySelector('[data-colab]'));
  // A failed VPN reply hides the VPN card; a failed Colab reply keeps the last Colab card.
  s.timers.advance(3000);
  s.fake.last('/api/vpnbox/status').reply(null, 401);
  s.fake.last('/api/colab/status').reply({ error: 'x' }, 502);
  s.fake.last('/api/hosts/stats').reply(hostsStats());
  await hostsFlush();
  assert.equal(s.root.querySelector('[data-vpn]'), null);
  assert.ok(s.root.querySelector('[data-colab]'));
  // A stats failure with cards on screen keeps them.
  s.timers.advance(3000);
  s.fake.last('/api/hosts/stats').reply({ error: 'boom', detail: 'sampler crashed' }, 500);
  await hostsAnswerRound(s.fake);
  assert.equal(hostsCards(s.root).length, 3);
  assert.equal(s.root.querySelector('.err')?.textContent.startsWith('采样失败'), false);
  s.page.close();

  const f = hostsSetup();
  f.page.open();
  f.fake.last('/api/hosts/stats').reply({ error: 'boom', detail: 'sampler crashed' }, 500);
  await hostsAnswerRound(f.fake);
  assert.equal(f.root.children.length, 1);
  assert.equal(f.root.firstChild.className, 'err');
  assert.equal(f.root.firstChild.textContent, '采样失败：sampler crashed');
  assert.equal(f.timers.pendingCount, 1, 'the loop keeps going after a failed round');
  f.timers.advance(3000);
  f.fake.last('/api/hosts/stats').fail();
  await hostsAnswerRound(f.fake);
  assert.equal(f.root.firstChild.textContent, '采样失败：Network request failed.');
  f.timers.advance(3000);
  await hostsAnswerRound(f.fake);
  assert.equal(hostsCards(f.root).length, 3, 'a good round rebuilds the cards after an error');
  f.page.close();
});

test('hosts: a 401 round stays silent and keeps the loop', async () => {
  const s = hostsSetup();
  s.page.open();
  s.fake.last('/api/hosts/stats').reply(null, 401);
  await hostsAnswerRound(s.fake);
  assert.equal(s.root.querySelector('.err'), null);
  assert.equal(s.root.querySelector('.svc-hd').textContent, '正在采样…');
  assert.equal(s.timers.pendingCount, 1);
  s.page.close();
});

test('hosts: no repaint while an inline confirmation is open', async () => {
  const s = hostsSetup();
  await hostsOpenWithData(s);
  hostsButton(s.root, '强制重新登录').click();
  assert.ok(s.root.querySelector('.svc-ask'));
  s.timers.advance(3000);
  await hostsAnswerRound(s.fake, { stats: hostsStats(99) });
  assert.equal(hostsCpuText(s.root), '12.5%');
  assert.ok(s.root.querySelector('.svc-ask'), 'the confirmation bar survives the round');
  s.root.querySelector('.svc-ask').children[1].click(); // Cancel
  await hostsFlush();
  assert.equal(s.root.querySelector('.svc-ask'), null);
  assert.equal(s.fake.count('/api/vpnbox/relogin'), 0);
  s.timers.advance(3000);
  await hostsAnswerRound(s.fake, { stats: hostsStats(99) });
  assert.equal(hostsCpuText(s.root), '99.0%');
  s.page.close();
});

test('hosts: mutation check - without the .svc-ask guard the round repaints under the confirmation', async () => {
  const factory = await hostsMutant("if (!root.querySelector('.svc-ask')) paint();", 'paint();');
  const s = hostsSetup({ factory });
  await hostsOpenWithData(s);
  hostsButton(s.root, '强制重新登录').click();
  s.timers.advance(3000);
  await hostsAnswerRound(s.fake, { stats: hostsStats(99) });
  assert.equal(hostsCpuText(s.root), '99.0%', 'mutant repaints: the guard test above would fail');
  s.page.close();
});

test('hosts: list editor pauses sampling, saves the exact draft and surfaces the server reason', async () => {
  const s = hostsSetup();
  await hostsOpenWithData(s);
  s.timers.advance(3000);
  const inflight = s.fake.last('/api/hosts/stats');
  hostsButton(s.root, '编辑列表').click();
  assert.equal(inflight.signal.aborted, true, 'the in-flight round is aborted');
  assert.equal(s.timers.pendingCount, 0);
  await hostsFlush();
  assert.equal(s.timers.pendingCount, 0, 'the aborted round does not reschedule while editing');
  assert.match(s.root.querySelector('.svc-hd').textContent, /^编辑监控列表/);
  let rowsEls = s.root.querySelectorAll('.r1h');
  assert.equal(rowsEls.length, 3);
  assert.equal(rowsEls[0].children[2].disabled, true, 'first row cannot move up');
  const alias2 = rowsEls[1].children[0];
  assert.equal(alias2.value, 'gpu1');
  assert.equal(alias2.getAttribute('placeholder'), '别名');
  alias2.value = '  gpu2 ';
  alias2.dispatch('input');
  rowsEls[1].children[1].value = 'Box 2';
  rowsEls[1].children[1].dispatch('input');
  rowsEls[1].children[2].click(); // move up
  rowsEls = s.root.querySelectorAll('.r1h');
  assert.equal(rowsEls[0].children[0].value, 'gpu2');
  rowsEls[2].children[3].click(); // remove "stray"
  hostsButton(s.root, '+ 添加主机').click();
  rowsEls = s.root.querySelectorAll('.r1h');
  assert.equal(rowsEls.length, 3);
  rowsEls[2].children[0].value = 'new1';
  rowsEls[2].children[0].dispatch('input');

  const save = hostsButton(s.root, '保存');
  save.click();
  assert.equal(save.disabled, true);
  assert.equal(save.textContent, '保存中…');
  const post = s.fake.last('/api/hosts/save');
  const expected = { hosts: [{ alias: 'gpu2', label: 'Box 2' }, { alias: 'local', label: 'This Mac' }, { alias: 'new1', label: '' }] };
  assert.equal(post.method, 'POST');
  assert.deepEqual(post.body, expected);
  // Negative control: a mutated copy of the expected body is rejected by the same assertion.
  assert.throws(() => assert.deepEqual(post.body, { hosts: [...expected.hosts].reverse() }));
  post.reply({ error: 'bad_request', detail: 'hosts[2].alias is duplicated' }, 400);
  await hostsFlush();
  assert.equal(save.disabled, false);
  assert.equal(save.textContent, '失败：hosts[2].alias is duplicated');
  assert.equal(save.title, 'hosts[2].alias is duplicated');
  s.timers.advance(4000);
  assert.equal(save.textContent, '保存');
  assert.equal(s.fake.count('/api/hosts/stats'), 2, 'still paused after a failed save');

  save.click();
  s.fake.last('/api/hosts/save').reply({ ok: true, count: 3 });
  await hostsFlush();
  assert.equal(save.textContent, '已保存');
  const reread = s.fake.last('/api/hosts');
  assert.equal(reread.settled, false, 'the list is re-read from the server');
  reread.reply({ hosts: expected.hosts.map((h) => ({ ...h, local: h.alias === 'local', resolved: true })) });
  await hostsFlush();
  assert.equal(s.root.querySelector('.r1h'), null, 'editor closed');
  assert.equal(s.root.querySelector('.svc-hd').textContent, '正在采样…', 'rows cleared after a save');
  assert.deepEqual(hostsCards(s.root).map((c) => c.querySelector('.rt-nm').textContent), ['Box 2', 'This Mac', 'new1']);
  assert.equal(s.fake.count('/api/hosts/stats'), 3, 'sampling resumes after the save');
  s.page.close();
});

test('hosts: editor cancel resumes sampling; refresh keeps the draft', async () => {
  const s = hostsSetup();
  await hostsOpenWithData(s);
  hostsButton(s.root, '编辑列表').click();
  const input = s.root.querySelector('.r1h .hin');
  input.value = 'changed';
  input.dispatch('input');
  s.page.refresh();
  s.fake.last('/api/hosts').reply(hostsList());
  await hostsFlush();
  assert.equal(s.root.querySelector('.r1h .hin').value, 'changed', 'refresh does not drop the draft');
  hostsButton(s.root, '取消').click();
  assert.equal(s.root.querySelector('.r1h'), null);
  assert.equal(s.fake.count('/api/hosts/stats'), 2, 'cancel starts a round at once');
  s.page.close();
});

test('hosts: VPN relogin confirms inline, posts the exact body and surfaces the server reason', async () => {
  const s = hostsSetup();
  await hostsOpenWithData(s);
  let btn = hostsButton(s.root, '强制重新登录');
  btn.click();
  assert.match(s.root.querySelector('.svc-ask').textContent, /^确定强制重新登录？/);
  s.root.querySelector('.svc-ask .warn').click();
  await hostsFlush();
  assert.equal(btn.disabled, true);
  assert.equal(btn.textContent, '发起中…');
  const post = s.fake.last('/api/vpnbox/relogin');
  assert.equal(post.method, 'POST');
  assert.deepEqual(post.body, { name: 'work' });
  post.reply({ error: 'ctrl_error', detail: 'err profile locked' }, 502);
  await hostsFlush();
  assert.equal(btn.textContent, '失败');
  assert.equal(btn.title, 'err profile locked');
  s.timers.advance(2500);
  assert.equal(btn.disabled, false, 'the button returns to the live state');
  assert.equal(btn.textContent, '强制重新登录');

  btn.click();
  s.root.querySelector('.svc-ask .warn').click();
  await hostsFlush();
  s.fake.last('/api/vpnbox/relogin').reply({ error: 'busy', detail: 'a dial was just requested' }, 409);
  await hostsFlush();
  assert.equal(btn.textContent, '正在拨号');
  assert.equal(btn.title, 'a dial was just requested');
  s.timers.advance(2500);

  btn = hostsButton(s.root, '强制重新登录');
  btn.click();
  s.root.querySelector('.svc-ask .warn').click();
  await hostsFlush();
  s.fake.last('/api/vpnbox/relogin').reply({ ok: true, state: 'dialing', via: 'ctrl' });
  await hostsFlush();
  const card = s.root.querySelector('[data-vpn]');
  assert.equal(card.querySelector('.st').textContent, '拨号中');
  assert.equal(card.querySelector('.st').className, 'st wait');
  assert.equal(card.querySelector('button').textContent, '取消并重拨');
  assert.equal(card.querySelector('button').disabled, false);
  assert.equal(s.fake.count('/api/vpnbox/relogin'), 3);
  s.page.close();
});

test('hosts: Colab release posts slot+session / slot+endpoint and surfaces the server reason', async () => {
  const s = hostsSetup();
  await hostsOpenWithData(s);
  const named = hostsButton(s.root.querySelectorAll('.cinst')[0], '释放');
  named.click();
  assert.match(s.root.querySelector('.svc-ask').textContent, /确定释放实例 slot 1 \/ train？/);
  s.root.querySelector('.svc-ask .warn').click();
  await hostsFlush();
  assert.equal(named.textContent, '释放中…');
  assert.equal(named.disabled, true);
  const post = s.fake.last('/api/colab/stop');
  assert.deepEqual(post.body, { slot: 1, session: 'train' });
  post.reply({ error: 'stop_failed', detail: 'the runtime is still active', colab: hostsColab() }, 502);
  await hostsFlush();
  assert.equal(named.textContent, '失败');
  assert.equal(named.title, 'the runtime is still active');
  s.timers.advance(2500);
  assert.equal(named.textContent, '释放');
  assert.equal(named.disabled, false);

  const orphan = hostsButton(s.root.querySelectorAll('.cinst')[1], '释放');
  orphan.click();
  assert.match(s.root.querySelector('.svc-ask').textContent, /slot 2 \/ gpu-orphan-endpo？/);
  s.root.querySelector('.svc-ask .warn').click();
  await hostsFlush();
  assert.deepEqual(s.fake.last('/api/colab/stop').body, { slot: 2, endpoint: 'gpu-orphan-endpoint-xyz' });
  s.fake.last('/api/colab/stop').reply({ ok: true, colab: hostsColab({ sessions: hostsSessions().slice(0, 1) }) });
  await hostsFlush();
  assert.deepEqual(s.root.querySelectorAll('.cinm').map((n) => n.textContent), ['slot 1 · [train] T4']);
  s.page.close();
});

test('hosts: a Colab release drops the in-flight round and keeps the loop alive', async () => {
  const s = hostsSetup({ autoAbort: false });
  await hostsOpenWithData(s);
  s.timers.advance(3000); // round 2 in flight (started by the timer)
  hostsButton(s.root.querySelectorAll('.cinst')[0], '释放').click();
  s.root.querySelector('.svc-ask .warn').click();
  await hostsFlush();
  await hostsAnswerRound(s.fake, { stats: hostsStats(66) });
  assert.equal(hostsCpuText(s.root), '12.5%', 'the round started before the release is discarded');
  assert.equal(s.fake.count('/api/hosts/stats'), 3, 'the loop resumes with a fresh round');
  await hostsAnswerRound(s.fake, { stats: hostsStats(66) });
  assert.equal(hostsCpuText(s.root), '66.0%', 'the fresh round paints');
  assert.equal(s.timers.pendingCount, 1);
  s.page.close();
});

test('hosts: mutation check - invalidation without a trailing wake delays the fresh Colab sample', async () => {
  const factory = await hostsMutant('if (reading && on && !editing) observer.wake();', '');
  const s = hostsSetup({ autoAbort: false, factory });
  await hostsOpenWithData(s);
  s.timers.advance(3000);
  hostsButton(s.root.querySelectorAll('.cinst')[0], '释放').click();
  s.root.querySelector('.svc-ask .warn').click();
  await hostsFlush();
  await hostsAnswerRound(s.fake, { stats: hostsStats(66) });
  assert.equal(s.fake.count('/api/hosts/stats'), 2, 'mutant waits for the next interval instead of resampling immediately');
  assert.equal(s.timers.pendingCount, 1);
  s.page.close();
});

test('hosts: CCU range switch uses its own request, aborts a superseded switch, and steers later rounds', async () => {
  const s = hostsSetup();
  await hostsOpenWithData(s);
  const tabs = () => s.root.querySelector('[data-colab] .ctrend .cttabs').children;
  assert.deepEqual(tabs().map((b) => `${b.textContent}:${b.className}`), ['24h:on', '7d:', '30d:']);
  tabs()[0].click();
  assert.equal(s.fake.count('/api/colab/status'), 1, 'the active window does nothing');
  tabs()[1].click();
  const first = s.fake.last('/api/colab/status');
  assert.equal(first.path, '/api/colab/status?range=7d');
  assert.notEqual(first.signal, s.fake.last('/api/hosts/stats').signal);
  tabs()[2].click();
  assert.equal(first.signal.aborted, true);
  const second = s.fake.last('/api/colab/status');
  assert.equal(second.path, '/api/colab/status?range=30d');
  second.reply(hostsColab({ range: '30d', points: [[HOSTS_NOW - 86400 * 3, 20, 0], [HOSTS_NOW, 10, 1.25]] }));
  await hostsFlush();
  assert.deepEqual(tabs().map((b) => b.className), ['', '', 'on']);
  assert.match(s.root.querySelector('[data-colab] .cchart').nextSibling.textContent, /^\d+\/\d+ .* 20\.0 → 10\.0 CCU$/);
  s.timers.advance(3000);
  assert.equal(s.fake.last('/api/hosts/stats').signal, s.fake.last('/api/colab/status').signal);
  assert.equal(s.fake.last('/api/colab/status').path, '/api/colab/status?range=30d');
  await hostsAnswerRound(s.fake, { colab: hostsColab({ range: '30d' }) });
  tabs()[1].click();
  const pending = s.fake.last('/api/colab/status');
  s.page.close();
  assert.equal(pending.signal.aborted, true, 'close aborts the range switch');
});

test('hosts: CCU trend renders SVG paths, spent summary and a hover readout', async () => {
  const s = hostsSetup();
  await hostsOpenWithData(s);
  const blocks = s.root.querySelectorAll('[data-colab] .ctrend');
  assert.equal(blocks.length, 2);
  assert.equal(blocks[0].firstChild.textContent, 'slot 1 · CCU 历史');
  const sum = blocks[0].querySelector('.ctsum');
  assert.equal(sum.textContent, '已用 1h 0.5 · 24h 3.0 · 7d 9.0');
  // The tooltip starts with the (possibly clipped) summary itself, then the 30-day detail.
  assert.equal(sum.title, '已用 1h 0.5 · 24h 3.0 · 7d 9.0\n30天累计消耗 20.25 CCU');
  assert.equal(blocks[1].querySelector('.ctsum').textContent, '已用 1h — · 24h — · 7d —');
  assert.equal(blocks[1].lastChild.textContent, '暂无历史点');
  const chart = blocks[0].querySelector('.cchart');
  assert.equal(chart.getAttribute('viewBox'), '0 0 280 56');
  const [area, grid, line, cross, dot] = chart.children;
  assert.match(grid.getAttribute('stroke'), /^var\(--cp-chart-grid,/);
  assert.match(line.getAttribute('stroke'), /^var\(--cp-ok,/);
  assert.match(cross.getAttribute('stroke'), /^var\(--cp-chart-cross,/);
  assert.match(line.getAttribute('d'), /^M4\.00 [\d.]+ L140\.00 [\d.]+ L276\.00 [\d.]+$/);
  assert.match(area.getAttribute('d'), / Z$/);
  const cap = chart.nextSibling;
  assert.match(cap.textContent, / 12\.0 → 10\.0 CCU$/);
  chart.dispatch('mousemove', { clientX: 600 });
  assert.match(cap.textContent, / · 10\.00 CCU \(1\.25\/h\)$/);
  assert.equal(dot.getAttribute('visibility'), 'visible');
  assert.equal(dot.getAttribute('cx'), '276.00');
  chart.dispatch('mouseleave');
  assert.match(cap.textContent, / 12\.0 → 10\.0 CCU$/);
  assert.equal(dot.getAttribute('visibility'), 'hidden');
  // Hover survives an unchanged round (the chart is not redrawn).
  chart.dispatch('mousemove', { clientX: 0 });
  s.timers.advance(3000);
  await hostsAnswerRound(s.fake);
  assert.equal(s.root.querySelector('[data-colab] .cchart'), chart);
  assert.match(cap.textContent, / · 12\.00 CCU$/);
  s.timers.advance(3000);
  await hostsAnswerRound(s.fake, { colab: hostsColab({ points: [[HOSTS_NOW, 10, 0]] }) });
  assert.equal(s.root.querySelector('[data-colab] .ctrend').lastChild.textContent, '采样点累积中…');
  s.page.close();
});

test('hosts: a late /api/hosts reply after close is dropped', async () => {
  const s = hostsSetup({ autoAbort: false });
  s.page.open();
  const read = s.fake.last('/api/hosts');
  s.page.close();
  assert.equal(read.signal.aborted, true);
  read.reply(hostsList());
  await hostsFlush();
  assert.equal(hostsCards(s.root).length, 0);
  // Negative control: the same reply while open paints the skeleton cards.
  const c = hostsSetup({ autoAbort: false });
  c.page.open();
  c.fake.last('/api/hosts').reply(hostsList());
  await hostsFlush();
  assert.equal(hostsCards(c.root).length, 3);
  c.page.close();
});

test('hosts: wire parity through the real api client (methods, URLs, JSON bodies)', async () => {
  const seen = [];
  const fetchImpl = async (url, init) => {
    seen.push({ url: String(url), method: init.method, body: init.body ?? null, type: init.headers.get('Content-Type') });
    if (url === '/api/hosts') return jsonResponse(hostsList());
    if (url === '/api/hosts/stats') return jsonResponse(hostsStats());
    if (url === '/api/vpnbox/status') return jsonResponse(hostsVpn('down'));
    if (String(url).startsWith('/api/colab/status')) return jsonResponse(hostsColab());
    if (url === '/api/hosts/save') return jsonResponse({ error: 'write_failed', detail: 'disk full' }, 500);
    return jsonResponse({ error: 'unexpected' }, 404);
  };
  const s = hostsSetup({ api: createApiClient({ fetchImpl }) });
  s.page.open();
  await hostsFlush(8);
  assert.deepEqual(seen.map((r) => `${r.method} ${r.url}`), [
    'GET /api/hosts', 'GET /api/hosts/stats', 'GET /api/vpnbox/status', 'GET /api/colab/status?range=24h',
  ]);
  assert.ok(seen.every((r) => r.body === null));
  assert.equal(s.root.querySelector('[data-vpn] button').textContent, '重新拨号');
  hostsButton(s.root, '编辑列表').click();
  const save = hostsButton(s.root, '保存');
  save.click();
  await hostsFlush(8);
  const post = seen.at(-1);
  assert.equal(`${post.method} ${post.url}`, 'POST /api/hosts/save');
  assert.equal(post.type, 'application/json');
  assert.equal(post.body, JSON.stringify({ hosts: [
    { alias: 'local', label: 'This Mac' }, { alias: 'gpu1', label: 'GPU box' }, { alias: 'stray', label: '' },
  ] }));
  assert.equal(save.textContent, '失败：disk full');
  s.page.close();
});

test('hosts: formatKB and formatUptime match the legacy units', () => {
  assert.equal(formatKB(512), '512K');
  assert.equal(formatKB(2048), '2M');
  assert.equal(formatKB(1572864), '1.5G');
  assert.equal(formatKB(1073741824 * 1.5), '1.5T');
  assert.equal(formatKB(-1), '—');
  assert.equal(formatKB(undefined), '—');
  assert.equal(formatUptime(0), '—');
  assert.equal(formatUptime(59), '0分钟');
  assert.equal(formatUptime(3600 * 5 + 59), '5小时');
  assert.equal(formatUptime(90000), '1天');
});

// ── Claude and perf pages ────────────────────────────────────────────────

// ── local helpers (prefixed to avoid collisions when merged) ──

async function claudePerfFlush(rounds = 6) {
  for (let i = 0; i < rounds; i++) await tick();
}

/** Recording fake api: every call stays pending until the test replies, so ordering and late replies are explicit. */
function claudePerfFakeApi() {
  const calls = [];
  function record(method, path, body, opts = {}) {
    let resolve;
    const promise = new Promise((r) => { resolve = r; });
    const call = {
      method, path, opts,
      body: body === undefined ? undefined : JSON.parse(JSON.stringify(body)),
      reply(data, status = 200) { resolve(classifyApiResult({ status }, data)); },
      fail() { resolve(classifyApiResult(null)); },
    };
    calls.push(call);
    return promise;
  }
  return {
    calls,
    getJson: (path, opts) => record('GET', path, undefined, opts),
    postJson: (path, body, opts) => record('POST', path, body, opts),
    last() { return calls[calls.length - 1]; },
    paths() { return calls.map((c) => `${c.method} ${c.path}`); },
  };
}

function claudePerfKit(api = claudePerfFakeApi()) {
  const doc = cpDocument();
  const win = createFakeWindow({ document: doc });
  const timers = createFakeTimers();
  const kit = createPanelKit({
    document: doc, window: win, api,
    setTimer: timers.setTimeout, clearTimer: timers.clearTimeout,
    setRepeat: timers.setInterval, clearRepeat: timers.clearInterval,
  });
  return { doc, win, timers, api, kit };
}

function claudePerfButtons(root, text) {
  return findAll(root, (n) => n.tagName === 'BUTTON' && n.textContent === text);
}

function claudePerfButton(root, text) {
  const found = claudePerfButtons(root, text);
  assert.ok(found.length > 0, `button "${text}" not found`);
  return found[0];
}

function claudePerfTexts(root, cls) {
  return root.querySelectorAll(`.${cls}`).map((n) => n.textContent);
}

const CP_HASH_A = 'a'.repeat(64);
const CP_HASH_B = 'b'.repeat(64);

function claudeFixtureState(hash = CP_HASH_A, over = {}) {
  return {
    hash, mtime: 1, exists: true, parse_error: null, specs_ok: true,
    hooks: [
      { id: 'notify:Stop', owner: 'notify', title: 'Notifications', event: 'Stop', label: 'Stop alert',
        why: 'Alerts when a turn ends', risk_off: 'no alert when done', confirm_off: true, on: true,
        stale: false, foreign: 0, command: 'notify-cmd --stop', timeout: 5 },
      { id: 'notify:Idle', owner: 'notify', title: 'Notifications', event: 'Idle', label: 'Idle alert',
        why: 'Alerts when idle', risk_off: '', confirm_off: true, on: false, stale: true, foreign: 2,
        command: 'notify-cmd --idle', timeout: 5 },
      { id: 'guard:Pre', owner: 'guard', title: 'Guard', event: 'Pre', label: 'Pre guard', why: 'w',
        risk_off: '', confirm_off: false, on: true, stale: false, foreign: 0, command: 'guard', timeout: 1 },
    ],
    env: [
      { key: 'ANTHROPIC_AUTH_TOKEN', value: null, secret: true, len: 40, editable: true, tier: false },
      { key: 'ANTHROPIC_BASE_URL', value: 'http://gw.example.invalid', secret: false, len: 25, editable: true, tier: false },
      { key: 'ANTHROPIC_DEFAULT_OPUS_MODEL', value: 'reasoning', secret: false, len: 9, editable: true, tier: true },
      { key: 'FOREIGN_FLAG', value: '1', secret: false, len: 1, editable: false, tier: false },
    ],
    models: {
      tiers: [
        { key: 'ANTHROPIC_DEFAULT_HAIKU_MODEL', tier: 'HAIKU', value: 'gone[1M]', route: 'gone', ok: false, ctx: '[1M]' },
        { key: 'ANTHROPIC_DEFAULT_OPUS_MODEL', tier: 'OPUS', value: 'reasoning', route: 'reasoning', ok: true, ctx: '' },
      ],
      routes: ['reasoning', 'fast'], unbound: ['fast'],
      ctx_options: [{ id: '', label: 'Default', note: 'no beta' }, { id: '[1M]', label: '1M', note: 'beta' }],
      error: null,
    },
    other_keys: ['model', 'permissions'],
    ...over,
  };
}

function claudeFixtureMcp(extra = {}) {
  return {
    servers: [
      { name: 'docs', type: 'http', scope: 'user', project: null, where: 'https://docs.example.invalid/mcp',
        owner: 'manual', why: '', has_secrets: false },
      { name: 'managed', type: 'stdio', scope: 'user', project: null, where: 'managed-mcp', owner: 'repo',
        why: 'Declared by the platform', has_secrets: true },
      { name: 'proj', type: 'sse', scope: 'local', project: '/work/p', where: 'https://p.example.invalid/sse',
        owner: 'manual', why: '', has_secrets: false },
    ],
    error: null, repo_managed: ['managed'], ...extra,
  };
}

/** Open the Claude page and answer settings -> mcp (health stays pending unless asked). */
async function claudeOpened({ state = claudeFixtureState(), mcp = claudeFixtureMcp(), health } = {}) {
  const env = claudePerfKit();
  const page = createClaudePage(env.kit);
  env.doc.body.appendChild(page.root);
  page.open();
  env.api.calls[0].reply(state);
  await claudePerfFlush();
  env.api.calls[1].reply(mcp);
  await claudePerfFlush();
  if (health) {
    env.api.calls[2].reply({ health, error: null });
    await claudePerfFlush();
  }
  return { ...env, page };
}

// Confirm the inline two-step bar the kit inserted next to `btn`.
async function claudePerfConfirm(btn, accept = true) {
  const bar = btn.parentNode.querySelector('.svc-ask');
  assert.ok(bar, 'inline confirmation bar missing');
  const buttons = bar.children.filter((n) => n.tagName === 'BUTTON');
  (accept ? buttons.find((b) => b.classList.contains('warn')) : buttons.find((b) => !b.classList.contains('warn'))).click();
  await claudePerfFlush();
}

// ── Claude page ──

test('claude page: built synchronously with no request and no timer before open()', () => {
  const env = claudePerfKit();
  const page = createClaudePage(env.kit);
  assert.equal(page.root.className, 'cp-pane cp-claude');
  assert.equal(env.api.calls.length, 0);
  assert.equal(env.kit.pendingTimers, 0);
  assert.equal(env.timers.pendingCount, 0);
  for (const name of ['open', 'close', 'refresh', 'onVisibility', 'dispose']) assert.equal(typeof page[name], 'function');
  page.onVisibility(false);
  page.onVisibility(true);
  assert.equal(env.api.calls.length, 0, 'visibility never starts a poll on this page');
});

test('claude page: open reads settings, then MCP, then health, and paints server-provided content', async () => {
  const { api, page, timers } = await claudeOpened();
  assert.deepEqual(api.paths(), ['GET /api/claude/settings', 'GET /api/claude/mcp', 'GET /api/claude/mcp/health']);
  assert.equal(api.calls[2].opts.timeoutMs, 120000, 'slow health probe gets a generous timeout');
  const root = page.root;
  assert.deepEqual(claudePerfTexts(root, 'rt-nm'), [
    'Notifications', 'Guard', '档位 → UCP 路由（核对）',
    'env（注入每个会话的环境变量）', 'MCP 服务器',
  ]);
  assert.deepEqual(claudePerfTexts(root, 'cnm'), ['Stop alert', 'Idle alert', 'Pre guard']);
  assert.deepEqual(root.querySelectorAll('.cp-state').map((toggle) => [
    toggle.getAttribute('aria-label'), toggle.getAttribute('aria-pressed'), toggle.textContent,
  ]), [
    ['Stop alert', 'true', '已开启'], ['Idle alert', 'false', '已停用'], ['Pre guard', 'true', '已开启'],
  ]);
  assert.ok(claudePerfTexts(root, 'ctag').includes('旧版'));
  assert.ok(claudePerfTexts(root, 'ctag').includes('+2 其他'));
  // env: tier key moved to the tier card; secret masked by length only.
  const keys = claudePerfTexts(root, 'cek');
  assert.ok(keys.includes('ANTHROPIC_BASE_URL'));
  assert.ok(!keys.includes('ANTHROPIC_DEFAULT_OPUS_MODEL'), 'tier keys are not listed in the env card');
  assert.ok(claudePerfTexts(root, 'cwhy').includes('（四个档位键在上方卡片中修改。）'));
  assert.ok(claudePerfTexts(root, 'mask').includes('••••••••(40 个字符）'));
  // tier card: missing route is red with the explanation.
  assert.ok(claudePerfTexts(root, 'cbad').some((t) => t.startsWith('路由 gone 不在 routes.yaml 中')));
  assert.ok(root.querySelectorAll('.cev').some((n) => n.classList.contains('bad') && n.textContent.startsWith('gone[1M]')));
  assert.ok(claudePerfTexts(root, 'cwhy').some((t) => t.endsWith('（可能供其他客户端使用）：fast')));
  // MCP: health not known yet.
  assert.deepEqual(claudePerfTexts(root, 'cdot'), ['检查中…', '检查中…', '检查中…']);
  assert.ok(claudePerfTexts(root, 'cother')[0].endsWith('model、permissions'));
  // health arrives: connected / upstream words verbatim.
  api.calls[2].reply({ health: { docs: { ok: true, text: '✔ Connected' }, managed: { ok: false, text: '✘ Failed to connect' } }, error: null });
  await claudePerfFlush();
  assert.deepEqual(claudePerfTexts(root, 'cdot'), ['● 已连接', '● 无法连接', '● 无法连接']);
  assert.ok(claudePerfTexts(root, 'cbad').includes('✘ Failed to connect'));
  const del = claudePerfButtons(root, '删除');
  assert.deepEqual(del.map((b) => b.disabled), [false, true, true], 'repo-managed and project-scope rows cannot be deleted');
  assert.equal(api.calls.length, 3);
  timers.advance(60_000);
  assert.equal(api.calls.length, 3, 'no polling');
});

test('claude page: hook toggle sends the CAS base and a 409 repaints server state without resending', async () => {
  const { api, page } = await claudeOpened({ health: {} });
  const root = page.root;
  const sw = root.querySelectorAll('.cp-state')[0];
  sw.click();
  await claudePerfFlush();
  assert.equal(api.calls.length, 3, 'confirm_off asks before writing');
  await claudePerfConfirm(sw, false);
  assert.equal(api.calls.length, 3, 'Cancel never writes');
  sw.click();
  await claudePerfFlush();
  await claudePerfConfirm(sw, true);
  const post = api.last();
  assert.equal(post.method, 'POST');
  assert.equal(post.path, '/api/claude/settings/save');
  assert.deepEqual(post.body, { base: CP_HASH_A, hook: { id: 'notify:Stop', on: false } });
  assert.deepEqual(Object.keys(post.body), ['base', 'hook']);
  assert.equal(sw.disabled, true);
  assert.equal(sw.textContent, '保存中');
  assert.equal(sw.getAttribute('aria-pressed'), 'true', 'state remains authoritative during the write');
  const newer = claudeFixtureState(CP_HASH_B);
  newer.hooks[0].on = false;
  post.reply({ error: 'stale', detail: 'settings.json changed after this page loaded', state: newer }, 409);
  await claudePerfFlush();
  assert.equal(api.calls.length, 4, '409 with state: no resend and no reload');
  assert.ok(claudePerfTexts(root, 'err').includes('settings.json changed after this page loaded'));
  const updated = root.querySelectorAll('.cp-state')[0];
  assert.equal(updated.getAttribute('aria-pressed'), 'false', 'painted from the returned state');
  assert.equal(updated.textContent, '已停用');
  // The next write carries the hash of the state the server returned.
  updated.click();
  await claudePerfFlush();
  const next = api.last();
  assert.deepEqual(next.body, { base: CP_HASH_B, hook: { id: 'notify:Stop', on: true } });
  // Negative control: the CAS check this test relies on rejects a stale base.
  const casOk = (body, hash) => body.base === hash;
  assert.equal(casOk(next.body, CP_HASH_B), true);
  assert.equal(casOk({ ...next.body, base: CP_HASH_A }, CP_HASH_B), false);
});

test('claude page: a failed write without state rereads settings; network failure re-enables and reports', async () => {
  const { api, page } = await claudeOpened({ health: {} });
  const root = page.root;
  const guard = root.querySelectorAll('.cp-state')[2];   // confirm_off false: writes immediately
  guard.click();
  await claudePerfFlush();
  assert.deepEqual(api.last().body, { base: CP_HASH_A, hook: { id: 'guard:Pre', on: false } });
  api.last().reply({ error: 'write_failed', detail: 'disk full' }, 500);
  await claudePerfFlush();
  assert.equal(api.last().path, '/api/claude/settings', 'no state in the reply: reread once');
  api.last().reply(claudeFixtureState());
  await claudePerfFlush();
  api.last().reply(claudeFixtureMcp());
  await claudePerfFlush();
  const sw = root.querySelectorAll('.cp-state')[2];
  sw.click();
  await claudePerfFlush();
  api.last().fail();
  await claudePerfFlush();
  const restored = root.querySelectorAll('.cp-state')[2];
  assert.equal(restored.disabled, false);
  assert.equal(restored.textContent, '已开启');
  assert.equal(restored.getAttribute('aria-pressed'), 'true');
  assert.deepEqual(claudePerfTexts(root, 'err'), ['无法发送写入请求']);
});

test('claude page: env edit, secret placeholder, delete and add send exact env operations', async () => {
  const { api, page, timers } = await claudeOpened({ health: {} });
  const root = page.root;
  const pencils = claudePerfButtons(root, '✎');
  assert.deepEqual(pencils.map((b) => b.disabled), [false, false, true], 'non-allowlisted key is read-only');
  pencils[1].click();
  let inp = root.querySelector('input.hin');
  assert.equal(inp.value, 'http://gw.example.invalid');
  timers.advance(0);
  assert.equal(inp.focused, 1);
  inp.value = 'http://other.example.invalid';
  claudePerfButton(root, '保存').click();
  await claudePerfFlush();
  assert.deepEqual(api.last().body, { base: CP_HASH_A, env: { set: { ANTHROPIC_BASE_URL: 'http://other.example.invalid' } } });
  api.last().reply({ error: 'bad_request', detail: 'env[ANTHROPIC_BASE_URL] exceeds 512 characters', state: claudeFixtureState() }, 400);
  await claudePerfFlush();
  assert.ok(claudePerfTexts(root, 'err').includes('env[ANTHROPIC_BASE_URL] exceeds 512 characters'));
  assert.equal(root.querySelector('input.hin') === null, true, 'editor closes after the write');

  claudePerfButtons(root, '✎')[0].click();
  inp = root.querySelector('input.hin');
  assert.equal(inp.value, '');
  assert.equal(inp.placeholder, '输入新值（当前值 40 个字符，不显示）');
  claudePerfButton(root, '取消').click();

  const rm = claudePerfButtons(root, '✕')[1];
  rm.click();
  await claudePerfFlush();
  await claudePerfConfirm(rm, true);
  assert.deepEqual(api.last().body, { base: CP_HASH_A, env: { unset: ['ANTHROPIC_BASE_URL'] } });
  api.last().reply({ ok: true, state: claudeFixtureState() });
  await claudePerfFlush();

  claudePerfButton(root, '+ 添加 env').click();
  const [ki, vi] = root.querySelectorAll('input.hin');
  ki.value = '  CLAUDE_CODE_FLAG  ';
  vi.value = ' 1 ';
  claudePerfButton(root, '添加').click();
  await claudePerfFlush();
  assert.deepEqual(api.last().body, { base: CP_HASH_A, env: { set: { CLAUDE_CODE_FLAG: ' 1 ' } } });
});

test('claude page: tier editor picks from server routes and composes the context suffix', async () => {
  const { api, page } = await claudeOpened({ health: {} });
  const root = page.root;
  claudePerfButtons(root, '编辑')[0].click();   // HAIKU, ctx [1M]
  const rows = root.querySelectorAll('.cpickrow');
  assert.deepEqual(rows.map((r) => r.querySelector('.cpicklb').textContent), ['路由', '上下文']);
  const routeButtons = rows[0].querySelectorAll('button');
  assert.deepEqual(routeButtons.map((b) => b.textContent), ['reasoning', 'fast']);
  routeButtons[1].click();
  await claudePerfFlush();
  assert.deepEqual(api.last().body, { base: CP_HASH_A, env: { set: { ANTHROPIC_DEFAULT_HAIKU_MODEL: 'fast[1M]' } } });
  api.last().reply({ ok: true, state: claudeFixtureState() });
  await claudePerfFlush();
  claudePerfButtons(root, '编辑')[0].click();
  const ctx = root.querySelectorAll('.cpickrow')[1].querySelectorAll('button');
  assert.equal(ctx[1].classList.contains('cur'), true);
  assert.equal(ctx[0].title, 'no beta', 'option notes come from the server');
  ctx[0].click();
  await claudePerfFlush();
  assert.deepEqual(api.last().body, { base: CP_HASH_A, env: { set: { ANTHROPIC_DEFAULT_HAIKU_MODEL: 'gone' } } });
});

test('claude page: an unparsable file disables every settings write', async () => {
  const state = claudeFixtureState(CP_HASH_A, { parse_error: 'Expecting value: line 1', hooks: [] });
  state.hooks = claudeFixtureState().hooks;
  const { page } = await claudeOpened({ state, health: {} });
  const root = page.root;
  assert.ok(claudePerfTexts(root, 'err')[0].startsWith('此文件当前无法解析（Expecting value: line 1）。'));
  const toggles = root.querySelectorAll('.cp-state');
  assert.deepEqual(toggles.map((b) => b.disabled), [true, true, true]);
  assert.deepEqual(toggles.map((b) => b.textContent), ['已开启', '已停用', '已开启']);
  assert.ok(claudePerfButtons(root, '✎').every((b) => b.disabled));
  assert.ok(claudePerfButtons(root, '编辑').every((b) => b.disabled));
  assert.equal(claudePerfButton(root, '+ 添加 env').disabled, true);
  assert.equal(claudePerfButton(root, '+ 添加 MCP（URL 型）').disabled, false, 'MCP is a separate file');
});

test('claude page: MCP add and remove go through /api/claude/mcp and surface CLI errors', async () => {
  const { api, page } = await claudeOpened({ health: {} });
  const root = page.root;
  claudePerfButton(root, '+ 添加 MCP（URL 型）').click();
  const [ni, ui] = root.querySelectorAll('input.hin');
  ni.value = ' search ';
  ui.value = ' https://search.example.invalid/mcp ';
  const sse = root.querySelector('.svc-pick').querySelectorAll('button')[1];
  sse.click();
  assert.equal(sse.classList.contains('cur'), true);
  claudePerfButton(root, '添加').click();
  await claudePerfFlush();
  assert.equal(api.last().path, '/api/claude/mcp');
  assert.deepEqual(api.last().body, { add: { name: 'search', url: 'https://search.example.invalid/mcp', transport: 'sse' } });
  assert.equal(api.last().opts.timeoutMs, 120000);
  const fresh = claudeFixtureMcp();
  api.last().reply({ error: 'cli_failed', detail: 'claude: invalid URL', servers: fresh.servers }, 400);
  await claudePerfFlush();
  assert.ok(claudePerfTexts(root, 'err').includes('claude: invalid URL'));
  const count = api.calls.length;

  const del = claudePerfButtons(root, '删除')[0];
  del.click();
  await claudePerfFlush();
  await claudePerfConfirm(del, true);
  assert.deepEqual(api.last().body, { remove: { name: 'docs' } });
  api.last().reply({ error: 'cli_failed' }, 502);
  await claudePerfFlush();
  assert.ok(claudePerfTexts(root, 'err').includes('HTTP 502'));
  assert.equal(api.last().path, '/api/claude/mcp', 'no servers in the reply: reread the list');
  assert.equal(api.calls.length, count + 2);
});

test('claude page: Refresh rereads with a forced health probe; refresh() keeps the editor, open() resets it', async () => {
  const { api, page } = await claudeOpened({ health: { docs: { ok: true, text: '✔ Connected' } } });
  const root = page.root;
  claudePerfButton(root, '刷新').click();
  api.last().reply(claudeFixtureState());
  await claudePerfFlush();
  api.last().reply(claudeFixtureMcp());
  await claudePerfFlush();
  assert.equal(api.last().path, '/api/claude/mcp/health?force=1');
  assert.equal(claudePerfTexts(root, 'cdot')[0], '检查中…', 'Refresh clears the cached health view');

  claudePerfButton(root, '+ 添加 env').click();
  page.refresh();
  assert.equal(api.last().path, '/api/claude/settings');
  api.last().reply(claudeFixtureState());
  await claudePerfFlush();
  assert.ok(root.querySelector('input.hin'), 'refresh() keeps the open editor');

  // Opening again (same tab clicked, no close in between) still resets the editing state.
  page.open();
  api.last().reply(claudeFixtureState());
  await claudePerfFlush();
  assert.equal(root.querySelector('input.hin') === null, true, 'open() starts from a clean editing state');
});

test('claude page: a health reply from a superseded read chain is dropped', async () => {
  const { api, page } = await claudeOpened();
  const oldHealth = api.calls[2];
  page.refresh();
  assert.equal(oldHealth.opts.signal.aborted, true);
  api.last().reply(claudeFixtureState());
  await claudePerfFlush();
  api.last().reply(claudeFixtureMcp());
  await claudePerfFlush();
  const newHealth = api.last();
  assert.equal(newHealth.path, '/api/claude/mcp/health');
  oldHealth.reply({ health: { docs: { ok: true, text: '✔ Connected' } }, error: null });
  await claudePerfFlush();
  assert.equal(claudePerfTexts(page.root, 'cdot')[0], '检查中…', 'stale health never paints');
  // Negative control: the current chain's reply does paint.
  newHealth.reply({ health: { docs: { ok: true, text: '✔ Connected' } }, error: null });
  await claudePerfFlush();
  assert.equal(claudePerfTexts(page.root, 'cdot')[0], '● 已连接');
});

test('claude page: close() aborts the read chain and drops late replies (with negative control)', async () => {
  // Negative control: without close() the same reply paints.
  const ctrl = claudePerfKit();
  const ctrlPage = createClaudePage(ctrl.kit);
  ctrlPage.open();
  ctrl.api.calls[0].reply(claudeFixtureState());
  await claudePerfFlush();
  assert.ok(ctrlPage.root.querySelector('.svc-hd'));

  const env = claudePerfKit();
  const page = createClaudePage(env.kit);
  page.open();
  const first = env.api.calls[0];
  page.close();
  assert.equal(first.opts.signal.aborted, true);
  first.reply(claudeFixtureState());
  await claudePerfFlush();
  assert.equal(page.root.querySelector('.svc-hd') === null, true);
  assert.equal(env.api.calls.length, 1, 'no MCP leg after close');

  // A late health reply after close leaves the page untouched.
  const opened = await claudeOpened();
  const health = opened.api.calls[2];
  opened.page.close();
  assert.equal(health.opts.signal.aborted, true);
  health.reply({ health: { docs: { ok: true, text: '✔ Connected' } }, error: null });
  await claudePerfFlush();
  assert.equal(claudePerfTexts(opened.page.root, 'cdot')[0], '检查中…');

  // A write that completes after close does not repaint or reread.
  const w = await claudeOpened({ health: {} });
  w.page.root.querySelectorAll('.cp-state')[2].click();
  await claudePerfFlush();
  const save = w.api.last();
  w.page.close();
  save.reply({ error: 'write_failed', detail: 'late' }, 500);
  await claudePerfFlush();
  assert.equal(w.api.last() === save, true, 'no reread after close');
  assert.ok(!claudePerfTexts(w.page.root, 'err').includes('late'));
});

test('claude page: read failures surface; 401 stays silent', async () => {
  for (const [reply, expected] of [
    [(c) => c.fail(), '工作台服务不可达'],
    [(c) => c.reply({ error: 'boom' }, 500), 'HTTP 500'],
    [(c) => c.reply(null, 200), '响应不是 JSON'],
  ]) {
    const env = claudePerfKit();
    const page = createClaudePage(env.kit);
    page.open();
    reply(env.api.calls[0]);
    await claudePerfFlush();
    assert.deepEqual(claudePerfTexts(page.root, 'err'), [expected]);
  }
  const env = claudePerfKit();
  const page = createClaudePage(env.kit);
  page.open();
  env.api.calls[0].reply(null, 401);
  await claudePerfFlush();
  assert.equal(page.root.children.length, 0);
  assert.equal(env.api.calls.length, 1);

  // MCP leg fails on its own: settings still painted, MCP card shows the reason, add disabled.
  const m = claudePerfKit();
  const mp = createClaudePage(m.kit);
  mp.open();
  m.api.calls[0].reply(claudeFixtureState());
  await claudePerfFlush();
  m.api.calls[1].fail();
  await claudePerfFlush();
  assert.ok(claudePerfTexts(mp.root, 'cbad').includes('MCP 接口不可达'));
  assert.equal(claudePerfButton(mp.root, '+ 添加 MCP（URL 型）').disabled, true);
});

test('claude page: wire bytes through the real API client', async () => {
  const seen = [];
  const replies = [claudeFixtureState(), claudeFixtureMcp(), { health: {}, error: null },
    { ok: true, state: claudeFixtureState(CP_HASH_B) }];
  const fetchImpl = async (url, init) => {
    seen.push({ url: String(url), method: init.method, body: init.body, type: init.headers.get('Content-Type') });
    return jsonResponse(replies.shift());
  };
  const env = claudePerfKit(createApiClient({ fetchImpl }));
  const page = createClaudePage(env.kit);
  page.open();
  await claudePerfFlush(20);
  page.root.querySelectorAll('.cp-state')[2].click();
  await claudePerfFlush(20);
  assert.deepEqual(seen.map((s) => `${s.method} ${s.url}`), [
    'GET /api/claude/settings', 'GET /api/claude/mcp', 'GET /api/claude/mcp/health', 'POST /api/claude/settings/save',
  ]);
  assert.equal(seen[3].body, `{"base":"${CP_HASH_A}","hook":{"id":"guard:Pre","on":false}}`);
  assert.equal(seen[3].type, 'application/json');
});

// ── Perf page ──

function perfFixture(over = {}) {
  const summary = {
    samples: 3, success: 2, error: 1, cancelled: 0, partial: 0, attempts: 4, requests_per_s: 0.00005,
    output_tokens: 1200, output_samples: 2, output_tokens_per_s: 0.33,
    metrics: { total_ms: { n: 3, p50: 1200.456, p90: 2000, p95: 2100 }, output_tps: { n: 2, p50: 40, p90: 50, p95: 55 } },
  };
  return {
    available: true, window: '1h', kind: 'request', since: '2026-12-05T09:00:00Z', until: '2026-12-05T10:00:00Z',
    recording_since: '2026-12-01T00:00:00Z', summary,
    groups: [{ route: 'reasoning', channel: 'cpa', candidate: 'c1', model: null, ...summary }],
    rows: [{ id: 1, request_id: 'req-1', kind: 'request', at: '2026-12-05T09:30:00Z', route: 'reasoning',
      channel: 'cpa', candidate: 'c1', model: 'm1', status: 'success', total_ms: 1500, attempts: 2, failures: 1,
      client_stream: true, upstream_stream: false }],
    queue: { depth: 0, pending: 0, capacity: 1000, dropped: 0 },
    ...over,
  };
}

function bifrostFixture(over = {}) {
  return {
    available: true, window: '1h', provider: 'all', since: '2026-12-05T09:00:00Z', until: '2026-12-05T10:00:00Z',
    bucket_size_seconds: 300,
    throughput: [{ timestamp: '2026-12-05T09:00:00Z', tokens_per_second: 0.00001, total_completion_tokens: 10, total_requests: 1 }],
    latency: [
      { timestamp: '2026-12-05T09:00:00Z', avg_latency: 1234.5, p90_latency: 2000, p95_latency: 2100, p99_latency: 2500, total_requests: 1 },
      { timestamp: '2026-12-05T09:05:00Z', avg_latency: 0, p90_latency: 0, p95_latency: 0, p99_latency: 0, total_requests: 0 },
    ],
    ...over,
  };
}

function perfOpen() {
  const env = claudePerfKit();
  const page = createPerfPage(env.kit);
  env.doc.body.appendChild(page.root);
  page.open();
  return { ...env, page };
}

function perfStatusNode(page, bifrost = false) {
  return page.root.querySelectorAll('[role="status"]')[bifrost ? 1 : 0];
}

test('perf page: built synchronously with no request and no timer before open()', () => {
  const env = claudePerfKit();
  const page = createPerfPage(env.kit);
  assert.equal(page.root.className, 'cp-pane cp-perf');
  assert.equal(env.api.calls.length, 0);
  assert.equal(env.kit.pendingTimers, 0);
  assert.equal(page.root.querySelectorAll('form').length, 2);
  assert.deepEqual(page.root.querySelectorAll('[data-perf-view]').map((b) => b.getAttribute('aria-controls')),
    ['perf-ucp-body', 'perf-bifrost-body']);
});

test('perf page: open queries the default window and renders summary, groups and recent rows', async () => {
  const { api, page, timers } = perfOpen();
  assert.deepEqual(api.paths(), ['GET /api/ucp/perf?window=1h&kind=request&limit=40']);
  assert.equal(api.calls[0].opts.cache, 'no-store');
  assert.equal(perfStatusNode(page).textContent, '正在查询 UCP 持久化记录…');
  api.calls[0].reply(perfFixture());
  await claudePerfFlush();
  const root = page.root;
  assert.ok(perfStatusNode(page).textContent.startsWith('查询时间窗：'));
  assert.deepEqual(root.querySelectorAll('h2').map((n) => n.textContent),
    ['客户端请求汇总', '按路由、渠道、候选和模型分组', '最近客户端请求']);
  const dds = root.querySelector('.perf-pairs').querySelectorAll('dd').map((n) => n.textContent);
  assert.deepEqual(dds, ['3', '2 / 1 / 0 / 0', '4', '<0.0001', '1,200（2 / 3）', '0.33']);
  const rows = root.querySelector('.perf-metrics').querySelectorAll('tbody tr');
  assert.equal(rows.length, 4);
  assert.deepEqual(rows[0].children.map((n) => n.textContent), ['总耗时 (ms)', '3', '1,200.46', '2,000', '2,100']);
  assert.deepEqual(rows[1].children.map((n) => n.textContent).slice(1), ['—', '—', '—', '—'], 'missing metric shows —');
  assert.ok(root.querySelector('.perf-groups summary').textContent.includes('实际模型：—'));
  timers.advance(120_000);
  assert.equal(api.calls.length, 1, 'no polling');
});

test('perf page: form submit sends trimmed non-empty filters in form order', async () => {
  const { api, page } = perfOpen();
  api.calls[0].reply(perfFixture());
  await claudePerfFlush();
  const form = page.root.querySelectorAll('form')[0];
  const inputs = form.querySelectorAll('select').concat(form.querySelectorAll('input'));
  const byName = Object.fromEntries(inputs.map((n) => [n.name, n]));
  byName.window.value = '24h';
  byName.kind.value = 'attempt';
  byName.route.value = '  reasoning ';
  byName.role.value = '   ';
  byName.request_id.value = 'r 1&x';
  const evt = form.dispatch('submit');
  assert.equal(evt.defaultPrevented, true);
  assert.equal(api.last().path, '/api/ucp/perf?window=24h&kind=attempt&route=reasoning&request_id=r+1%26x&limit=100');
  assert.equal(page.root.querySelector('.perf-scope').hidden, false);
  assert.equal(page.root.querySelector('.perf-scope').textContent, '按请求 ID 筛选：r 1&x');
});

test('perf page: group filter and request drill-down build the legacy queries; Back restores', async () => {
  const { api, page } = perfOpen();
  api.calls[0].reply(perfFixture());
  await claudePerfFlush();
  const root = page.root;
  const group = root.querySelector('.perf-groups details');
  group.open = true;
  group.dispatch('toggle');
  group.dispatch('toggle');
  assert.equal(group.querySelectorAll('.perf-summary').length, 1, 'filled once');
  claudePerfButton(group, '仅查看此分组').click();
  assert.equal(api.last().path, '/api/ucp/perf?window=1h&kind=request&route=reasoning&channel=cpa&candidate=c1&limit=40');
  api.last().reply(perfFixture());
  await claudePerfFlush();

  const detail = root.querySelectorAll('section')[2].querySelector('details');
  detail.open = true;
  detail.dispatch('toggle');
  const dds = detail.querySelectorAll('dd').map((n) => n.textContent);
  assert.equal(dds[0], 'req-1');
  assert.ok(dds.includes('是') && dds.includes('否'));
  claudePerfButton(detail, '查看实际尝试').click();
  assert.equal(api.last().path, '/api/ucp/perf?window=1h&kind=attempt&request_id=req-1&limit=100');
  const back = claudePerfButton(root, '返回上次查询');
  assert.equal(back.hidden, false);
  api.last().reply(perfFixture({ kind: 'attempt', rows: [] }));
  await claudePerfFlush();
  assert.equal(root.querySelectorAll('h2')[0].textContent, '上游尝试汇总');
  back.click();
  assert.equal(api.last().path, '/api/ucp/perf?window=1h&kind=request&route=reasoning&channel=cpa&candidate=c1&limit=40');
  assert.equal(back.hidden, true);
});

test('perf page: a record skips its candidate in the route that holds it, after confirmation', async () => {
  const { api, page } = perfOpen();
  // A fallback attempt: the record names the requested route, the candidate lives in `backup`.
  api.calls[0].reply(perfFixture({ kind: 'attempt', rows: [{ id: 2, request_id: 'req-2', kind: 'attempt',
    at: '2026-12-05T09:30:00Z', route: 'reasoning', channel: 'cpa', candidate: 'fb-1', model: 'm2',
    status: 'error', total_ms: 900, attempt_no: 2 }] }));
  await claudePerfFlush();
  const detail = page.root.querySelectorAll('section')[2].querySelector('details');
  detail.open = true;
  detail.dispatch('toggle');
  const btn = claudePerfButton(detail, '在路由中停用此候选');
  btn.click();
  assert.equal(api.last().path, '/api/ucp/routes');
  api.last().reply({ routes: [
    { route: 'reasoning', models: [{ model: 'c1', enabled: true }] },
    { route: 'backup', models: [{ model: 'fb-1', enabled: true }] },
  ] });
  await claudePerfFlush();
  const ask = detail.querySelector('.svc-ask');
  assert.match(ask.textContent, /在 backup 中停用 fb-1？/);
  assert.equal(api.calls.filter((c) => c.method === 'POST').length, 0, 'nothing is written before confirming');
  claudePerfButton(detail, '确定').click();
  await claudePerfFlush();
  assert.deepEqual([api.last().method, api.last().path, api.last().body],
    ['POST', '/api/ucp/routes/enabled', { route: 'backup', model: 'fb-1', enabled: false }]);
  api.last().reply({ ok: true, route: 'backup', model: 'fb-1', enabled: false, matched: 1, live: true });
  await claudePerfFlush();
  assert.equal(btn.textContent, '已在 backup 停用（UCP 已生效）');
  assert.equal(btn.disabled, true);
});

test('perf page: a candidate held by several routes (none the record route) is not guessed', async () => {
  const { api, page } = perfOpen();
  api.calls[0].reply(perfFixture({ rows: [{ id: 3, request_id: 'req-3', kind: 'request', at: '2026-12-05T09:30:00Z',
    route: 'main', channel: 'cpa', candidate: 'x', model: 'm', status: 'error', total_ms: 1 }] }));
  await claudePerfFlush();
  const detail = page.root.querySelectorAll('section')[2].querySelector('details');
  detail.open = true;
  detail.dispatch('toggle');
  const btn = claudePerfButton(detail, '在路由中停用此候选');
  btn.click();
  api.last().reply({ routes: [{ route: 'a', models: [{ model: 'x' }] }, { route: 'b', models: [{ model: 'x' }] }] });
  await claudePerfFlush();
  assert.match(btn.textContent, /多条路由中（a、b）/);
  assert.equal(api.calls.filter((c) => c.method === 'POST').length, 0);
});

test('perf page: every failure maps to the legacy status text', async () => {
  const cases = [
    [(c) => c.reply({ available: false, error: 'busy' }, 503), '查询池繁忙，请稍后重试。', false],
    [(c) => c.reply({ available: false, error: 'not_ready' }, 503), '查询服务正在启动，请稍后重试。', false],
    [(c) => c.reply({ available: false, error: 'invalid_query' }, 400), 'UCP 性能数据不可用：筛选值无效或过长。', true],
    [(c) => c.reply({ available: false, error: 'timeout' }, 504), 'UCP 性能数据不可用：查询超时。', true],
    [(c) => c.fail(), 'UCP 性能数据不可用：无法连接工作台。', true],
    [(c) => c.reply(null, 401), 'UCP 性能数据不可用：请重新登录。', true],
    [(c) => c.reply({ available: false, error: 'upstream_unavailable' }, 503), 'UCP 性能数据不可用：UCP 或性能存储暂不可用。', true],
    [(c) => c.reply({ available: false }, 200), 'UCP 性能数据不可用：UCP 或性能存储暂不可用。', true],
  ];
  for (const [reply, text, isErr] of cases) {
    const { api, page } = perfOpen();
    reply(api.calls[0]);
    await claudePerfFlush();
    const status = perfStatusNode(page);
    assert.equal(status.textContent, text);
    assert.equal(status.classList.contains('err'), isErr, text);
  }
});

test('perf page: superseded and post-close replies are never painted (with negative control)', async () => {
  const { api, page } = perfOpen();
  const first = api.calls[0];
  page.refresh();
  assert.equal(first.opts.signal.aborted, true);
  first.reply(perfFixture());
  await claudePerfFlush();
  assert.equal(perfStatusNode(page).textContent, '正在查询 UCP 持久化记录…');
  // Negative control: the current request does paint.
  api.last().reply(perfFixture());
  await claudePerfFlush();
  assert.ok(perfStatusNode(page).textContent.startsWith('查询时间窗：'));

  page.refresh();
  const pending = api.last();
  page.close();
  assert.equal(pending.opts.signal.aborted, true);
  pending.reply(perfFixture());
  await claudePerfFlush();
  assert.equal(perfStatusNode(page).textContent, '正在查询 UCP 持久化记录…');
  assert.equal(page.root.querySelector('.perf-results').children.length, 0);
});

test('perf page: Bifrost view queries the native endpoint, renders tables and pins the end time', async () => {
  const { api, page } = perfOpen();
  const ucp = api.calls[0];
  const [ucpButton, bifrostButton] = page.root.querySelectorAll('[data-perf-view]');
  bifrostButton.click();
  assert.equal(ucp.opts.signal.aborted, true, 'switching views aborts the UCP query');
  assert.equal(api.last().path, '/api/ucp/perf/bifrost?window=1h&provider=all');
  assert.equal(api.last().opts.timeoutMs, 120000);
  assert.equal(bifrostButton.getAttribute('aria-pressed'), 'true');
  assert.equal(ucpButton.getAttribute('aria-pressed'), 'false');
  assert.equal(page.root.querySelector('#perf-ucp-body').hidden, true);
  assert.equal(page.root.querySelector('#perf-bifrost-body').hidden, false);
  const pin = claudePerfButton(page.root, '固定本次结束时间');
  assert.equal(pin.disabled, true);
  api.last().reply(bifrostFixture());
  await claudePerfFlush();
  assert.equal(perfStatusNode(page, true).textContent,
    '原生时间窗（UTC）：2026-12-05T09:00:00Z — 2026-12-05T10:00:00Z · 分桶宽度 300 秒 · Provider：全部');
  const tables = page.root.querySelectorAll('.perf-native-table');
  assert.equal(tables.length, 2);
  const tRow = tables[0].querySelector('tbody tr').children.map((n) => n.textContent);
  assert.deepEqual(tRow, ['12-05 09:00', '<0.0001', '10', '1']);
  const lRows = tables[1].querySelectorAll('tbody tr');
  assert.deepEqual(lRows[1].children.map((n) => n.textContent), ['12-05 09:05', '0', '—', '—', '—', '—']);
  assert.equal(tables[0].querySelector('time').getAttribute('datetime'), '2026-12-05T09:00:00.000Z');
  assert.equal(pin.disabled, false);
  pin.click();
  assert.equal(api.last().path, '/api/ucp/perf/bifrost?window=1h&provider=all&end_time=2026-12-05T10%3A00%3A00Z');
  assert.equal(pin.disabled, true);
  api.last().reply(bifrostFixture({ throughput: [{ ...bifrostFixture().throughput[0], total_requests: 0 }],
    latency: [bifrostFixture().latency[1]] }));
  await claudePerfFlush();
  assert.equal(page.root.querySelector('#perf-bifrost-results').children[0].textContent,
    '当前时间窗没有 Bifrost 样本。下方的 0 是原生统计中无样本分桶的占位值。');
  // Reopening stays on the Bifrost view (legacy perfView survives close).
  page.close();
  page.open();
  assert.equal(api.last().path, '/api/ucp/perf/bifrost?window=1h&provider=all&end_time=2026-12-05T10%3A00%3A00Z');
});

test('perf page: Bifrost failures map to the legacy text', async () => {
  for (const [reply, why] of [
    [(c) => c.reply({ available: false, error: 'invalid_query' }, 400), '参数无效'],
    [(c) => c.reply({ available: false, error: 'timeout' }, 504), '查询超时'],
    [(c) => c.reply({ available: false, error: 'bad_response' }, 502), '服务不可用'],
    [(c) => c.fail(), '服务不可用'],
  ]) {
    const { api, page } = perfOpen();
    claudePerfButton(page.root, 'Bifrost 原生统计').click();
    reply(api.last());
    await claudePerfFlush();
    const status = perfStatusNode(page, true);
    assert.equal(status.textContent, `Bifrost 原生统计不可用：${why}。`);
    assert.equal(status.classList.contains('err'), true);
    assert.equal(claudePerfButton(page.root, '固定本次结束时间').disabled, true);
  }
});

test('perf page: wire bytes through the real API client', async () => {
  const seen = [];
  const fetchImpl = async (url, init) => {
    seen.push({ url: String(url), method: init.method, cache: init.cache });
    return jsonResponse(perfFixture());
  };
  const env = claudePerfKit(createApiClient({ fetchImpl }));
  const page = createPerfPage(env.kit);
  page.open();
  await claudePerfFlush(20);
  assert.deepEqual(seen, [{ url: '/api/ucp/perf?window=1h&kind=request&limit=40', method: 'GET', cache: 'no-store' }]);
  assert.ok(perfStatusNode(page).textContent.startsWith('查询时间窗：'));
});

test('route editor: grip drag, grip arrow keys and the ↑/↓ buttons share one move', async () => {
  const h = cpModelsHarness();
  h.page.open();
  await cpSettle();
  cpButton(h.page.root, '编辑').click();
  await cpSettle();
  const names = () => h.page.state.draft.map((c) => c.upstream);
  const rows = () => cpByClass(h.page.root, 'r1e');
  const grip = (k) => cpByClass(rows()[k], 'grip')[0];
  // The fixture has no bubbling: dispatch on the actual delegated targets.
  const begin = (target, event) => target.closest('ul').dispatch('pointerdown', { target, ...event });
  const keydown = (target, key) => target.closest('ul').dispatch('keydown', { target, key });
  const layout = () => rows().forEach((r, k) => {
    r.getBoundingClientRect = () => ({ top: k * 40, bottom: k * 40 + 40, height: 40, left: 0, right: 300, width: 300, x: 0, y: k * 40 });
  });
  assert.deepEqual(names(), ['chan-a/model-x(high)', 'chan-b/model-y']);
  assert.equal(grip(0).textContent, '1');
  assert.equal(grip(0).tabIndex, 0);

  // Drag row 1 down past row 2's midpoint: the passed row slides into the vacated slot, one move on release.
  layout();
  const g0 = grip(0);
  const r0 = rows()[0];
  const r1 = rows()[1];
  begin(g0, { clientY: 20, pointerId: 7, button: 0 });
  h.win.dispatch('pointermove', { clientY: 23, pointerId: 7 });
  assert.equal(r0.classList.contains('dragging'), false, 'under the start threshold a tap never drags');
  h.win.dispatch('pointermove', { clientY: 60, pointerId: 7 });
  assert.equal(r1.style.transform, '', 'exactly on the midpoint does not pass it');
  h.win.dispatch('pointermove', { clientY: 65, pointerId: 7 });
  assert.equal(r0.classList.contains('dragging'), true);
  assert.equal(r0.style.transform, 'translateY(45px)');
  assert.equal(r1.style.transform, 'translateY(-40px)');
  assert.deepEqual(names(), ['chan-a/model-x(high)', 'chan-b/model-y'], 'the draft only changes on release');
  h.win.dispatch('pointerup', { clientY: 65, pointerId: 7 });
  assert.deepEqual(names(), ['chan-b/model-y', 'chan-a/model-x(high)']);
  assert.equal(r0.style.transform, '');
  assert.equal(r1.style.transform, '');

  // A cancelled drag restores everything and leaves the order alone.
  layout();
  const g1 = grip(1);
  const c0 = rows()[0];
  begin(g1, { clientY: 60, pointerId: 8, button: 0 });
  h.win.dispatch('pointermove', { clientY: 5, pointerId: 8 });
  assert.equal(c0.style.transform, 'translateY(40px)');
  h.win.dispatch('pointercancel', { pointerId: 8 });
  assert.equal(c0.style.transform, '');
  assert.deepEqual(names(), ['chan-b/model-y', 'chan-a/model-x(high)']);
  // A secondary button never starts a drag.
  begin(grip(0), { clientY: 20, pointerId: 9, button: 2 });
  h.win.dispatch('pointermove', { clientY: 65, pointerId: 9 });
  assert.equal(rows()[0].classList.contains('dragging'), false);

  // Keyboard: ↑ on the focused grip moves the row and the moved row's grip keeps the focus.
  const k = keydown(grip(1), 'ArrowUp');
  assert.equal(k.defaultPrevented, true);
  await cpSettle();
  assert.deepEqual(names(), ['chan-a/model-x(high)', 'chan-b/model-y']);
  assert.ok(h.doc.activeElement === grip(0), 'the moved row keeps the focus');
  keydown(grip(0), 'ArrowUp');
  assert.deepEqual(names(), ['chan-a/model-x(high)', 'chan-b/model-y'], 'the top row cannot move up');
  keydown(grip(0), 'Enter');
  assert.deepEqual(names(), ['chan-a/model-x(high)', 'chan-b/model-y']);

  // The ↑/↓ buttons stay as the second mode.
  cpButton(rows()[0], '↓').click();
  assert.deepEqual(names(), ['chan-b/model-y', 'chan-a/model-x(high)']);
  cpButton(rows()[1], '↑').click();
  assert.deepEqual(names(), ['chan-a/model-x(high)', 'chan-b/model-y']);
});

test('route editor: effort cells are dropdowns of the model values with clamp and unset states', async () => {
  const h = cpModelsHarness();
  h.page.open();
  await cpSettle();
  cpButton(h.page.root, '编辑').click();
  await cpSettle();
  const rows = () => cpByClass(h.page.root, 'r1e');
  const cell = (r, tier) => cpByClass(rows()[r], 'ec-in').find((n) => cpByClass(n, 'ec-t')[0].textContent === tier);
  const select = (node) => findAll(node, (n) => n.tagName === 'SELECT')[0];
  const options = (sel) => findAll(sel, (n) => n.tagName === 'OPTION').map((o) => [o.value, o.textContent, Boolean(o.disabled)]);

  assert.equal(cpByClass(rows()[0], 'ec-in').length, 5, 'one dropdown per tier');
  const low = select(cell(0, 'low'));
  assert.equal(low.value, 'low');
  assert.deepEqual(options(low).map((o) => o[0]), ['none', 'low', 'medium', 'high']);
  assert.match(cell(0, 'low').title, /^low 档 → 发送 low/);
  low.value = 'medium';
  low.dispatch('change');
  assert.equal(h.page.state.draft[0].efforts.low, 'medium');
  assert.equal(select(cell(0, 'low')).value, 'medium', 'the repaint shows the chosen value');

  // A value outside the model's levels is listed first with its clamp; an unset tier must be chosen.
  h.page.state.draft[0].efforts.max = 'xhigh';
  h.page.state.draft[1].efforts.low = '';
  select(cell(0, 'medium')).dispatch('change');
  select(cell(0, 'high')).value = 'low';
  select(cell(0, 'high')).dispatch('change');
  const max = cell(0, 'max');
  assert.ok(max.classList.contains('clamp'));
  assert.deepEqual(options(select(max))[0], ['xhigh', 'xhigh→high', false]);
  assert.equal(select(max).value, 'xhigh');
  const unset = cell(1, 'low');
  assert.ok(unset.classList.contains('unset'));
  assert.deepEqual(options(select(unset))[0], ['', '—', true]);
  assert.deepEqual(options(select(unset)).slice(1).map((o) => o[0]), ['1024', '8192', '24576', '32768']);
  select(unset).value = '8192';
  select(unset).dispatch('change');
  assert.equal(h.page.state.draft[1].efforts.low, '8192');

  // The matrix uses the same dropdowns (with labelled values) and stays open after a change.
  cpButtonStarting(rows()[0], '强度').click();
  const matrix = cpByClass(h.page.root, 'svc-eff')[0];
  const cells = findAll(matrix, (n) => n.tagName === 'SELECT' && n.classList.contains('ec'));
  assert.equal(cells.length, 10);
  assert.equal(cells[0].getAttribute('aria-label'), 'low 档强度');
  assert.ok(options(cells[1]).some(([v, t]) => v === 'medium' && t.startsWith('medium')));
  cells[1].value = 'high';
  cells[1].dispatch('change');
  assert.equal(h.page.state.draft[0].efforts.medium, 'high');
  assert.equal(cpByClass(h.page.root, 'svc-eff').length, 1);
});

test('Wave 4A1: background policy refresh preserves dirty draft while updating live telemetry', async () => {
  const body = cpAgyDoc();
  const h = cpHarness(cpPolicyRoutes({ [`GET ${cpAgyPath}`]: { body } }));
  const page = createPoliciesPage(h.kit);
  h.doc.body.appendChild(page.root);
  page.open();
  await cpSettle();
  const card = cpByClass(page.root, 'agy-safety-policy-card')[0];
  const logInput = findAll(card, (n) => n.name === 'log_path')[0];
  logInput.value = '/user/unsaved-draft.log';
  logInput.dispatchEvent({ type: 'input' });
  body.live.runtime.window_hits = 4;
  page.refresh();
  await cpSettle();
  const cardAfter = cpByClass(page.root, 'agy-safety-policy-card')[0];
  assert.equal(cardAfter, card, 'dirty policy card is retained across background refresh');
  assert.equal(findAll(cardAfter, (n) => n.name === 'log_path')[0].value, '/user/unsaved-draft.log');
  assert.match(cardAfter.textContent, /窗口命中 4 \/ 5/, 'telemetry still updates in place');
  page.close();
});

test('Claude MCP health updates status without replacing the open Add editor', async () => {
  const { api, page } = await claudeOpened();
  const root = page.root;
  const oldHealth = root.querySelector('.cdot');
  claudePerfButton(root, '+ 添加 MCP（URL 型）').click();
  assert.equal(root.querySelector('.cdot'), oldHealth, 'opening Add does not rebuild server status');
  const [name, url] = root.querySelectorAll('input.hin');
  name.value = 'search';
  url.value = 'https://search.example.invalid/mcp';
  claudePerfButton(root, 'sse').click();
  api.calls[2].reply({ health: { docs: { ok: true, text: 'Connected' } } });
  await claudePerfFlush();
  assert.equal(root.querySelector('.cdot').textContent, '● 已连接');
  assert.deepEqual(root.querySelectorAll('input.hin'), [name, url]);
  assert.deepEqual(root.querySelectorAll('.svc-pick .cur').map((node) => node.textContent), ['sse']);
  claudePerfButton(root, '添加').click();
  assert.deepEqual(api.last().body, { add: { name: 'search', url: 'https://search.example.invalid/mcp', transport: 'sse' } });
  page.close();
});

test('Wave 4A1: background MCP health observation preserves active Claude env editor draft', async () => {
  const { api, page } = await claudeOpened();
  const root = page.root;
  claudePerfButtons(root, '✎')[1].click();
  const inp = root.querySelector('input.hin');
  inp.value = 'http://unsaved-draft.example';
  api.calls[2].reply({ health: { docs: { ok: true, text: '✔ Connected' } }, error: null });
  await claudePerfFlush();
  assert.equal(root.querySelector('input.hin'), inp, 'MCP health arrival does not destroy the active env editor');
  assert.equal(inp.value, 'http://unsaved-draft.example');
  assert.equal(claudePerfTexts(root, 'cdot')[0], '● 已连接');
  page.close();
});
