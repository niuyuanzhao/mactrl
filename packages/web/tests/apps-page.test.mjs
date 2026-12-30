import assert from 'node:assert/strict';
import test from 'node:test';
import { createAppsPage } from '../control-panel/apps.js';
import { createPanelKit } from '../control-panel/panel.js';
import { installNotificationHandlers, pickNotificationClient } from '../entries/worker-entry.js';
import { writeClipboardText } from '../shared/clipboard.js';
import { writeClipboardText as terminalClipboard } from '../terminal/selection.js';
import { mountControlPanel } from '../views/control-panel-view.js';
import { createFakeDocument, createFakeTimers, createFakeWindow, findAll, tick } from './helpers/fake-dom.mjs';

const remote = 'https://host.example.invalid:8850';
const local = 'http://127.0.0.1:8850';
const appsData = () => ({
  tailnet_dns: 'host.example.invalid', public_port: 8850,
  apps: [
    {
      slug: 'gemini', name: 'Gemini', description: '手机友好的 Gemini 对话',
      mount: 'path', builtin: false, relative_url: '/apps/gemini/',
      local_url: `${local}/apps/gemini/`, tailscale_url: `${remote}/apps/gemini/`, pwa: true,
      health: { state: 'ok', status_code: 200, ms: 4, detail: '' },
    },
    {
      slug: 'example', name: '<img src=x onerror=alert(1)>', description: '<b>Literal text</b>',
      mount: 'subport', builtin: false, relative_url: null,
      local_url: 'http://127.0.0.1:8860/demo/', tailscale_url: 'https://host.example.invalid:8860/demo/',
      health: { state: 'down', status_code: null, ms: 30, detail: '' },
    },
    { slug: 'workspace', name: 'Workspace', mount: 'main', builtin: true, relative_url: '/', local_url: `${local}/` },
  ],
});
const ok = (data = appsData()) => ({ ok: true, data });
const byClass = (root, cls) => findAll(root, (n) => n.classList?.contains(cls));
const contents = (nodes) => nodes.map((n) => n.textContent);

function harness({ origin = remote, hidden = false, reply = () => ok() } = {}) {
  const doc = createFakeDocument({ visibilityState: hidden ? 'hidden' : 'visible' });
  const win = createFakeWindow({ document: doc, origin });
  const timers = createFakeTimers();
  const calls = [];
  const copied = [];
  win.navigator.clipboard = { async writeText(text) { copied.push(text); } };
  const api = {
    async getJson(path, opts) { calls.push({ path, ...opts }); return reply(path, opts); },
    postJson: () => assert.fail('read-only directory made a write request'),
  };
  const options = { document: doc, window: win, api, setTimer: timers.setTimeout, clearTimer: timers.clearTimeout };
  const kit = createPanelKit(options);
  const page = createAppsPage(kit);
  doc.body.appendChild(page.root);
  return { page, doc, win, kit, timers, calls, copied, options };
}

const openHref = (root) => root.querySelector('.app-open')?.getAttribute('href');

test('Apps Directory renders mount, health, addresses, and safe text in API order', async () => {
  const { page, calls, timers } = harness();
  assert.equal(calls.length, 0);
  assert.equal(timers.pendingCount, 0);
  page.open();
  assert.deepEqual(calls.map((c) => c.path), ['/api/apps']);
  await tick();
  const { root } = page;
  const cards = byClass(root, 'app-card');
  assert.ok(cards.every((n) => n.classList.contains('svc-rt')));
  assert.equal(root.querySelector('h1').textContent, '应用入口');
  assert.equal(root.querySelector('.app-summary .cwhy').textContent, '复制链接到手机 Safari 打开即可添加到主屏幕');
  assert.equal(root.querySelector('.app-tailnet').textContent, 'Tailscale：host.example.invalid');
  assert.deepEqual(contents(byClass(root, 'rt-nm')), ['Gemini', '<img src=x onerror=alert(1)>', 'Workspace']);
  assert.equal(cards[1].querySelector('.cwhy').textContent, '<b>Literal text</b>');
  assert.equal(findAll(root, (n) => n.innerHTMLWrites > 0).length, 0);
  assert.equal(root.querySelector('img'), null);
  assert.deepEqual(cards.map((card) => contents(byClass(card, 'ctag'))), [
    ['已托管应用', '路径复用'], ['已托管应用', '独立端口'], ['内置入口', '主入口'],
  ]);
  assert.deepEqual(byClass(root, 'cdot').map((n) => n.className), ['cdot ok', 'cdot bad', 'cdot wait']);
  assert.deepEqual(contents(byClass(root, 'app-state')), ['运行中 · 4 ms', '未连接', '未知']);
  assert.deepEqual(cards.map(openHref), ['/apps/gemini/', 'https://host.example.invalid:8860/demo/', '/']);
  for (const link of byClass(root, 'app-open')) {
    assert.equal(link.getAttribute('target'), '_blank');
    assert.equal(link.getAttribute('rel'), 'noopener noreferrer');
    assert.equal(link.textContent, '打开');
  }
  assert.deepEqual(contents(byClass(cards[0], 'app-url-label')), ['远程地址', '本机地址']);
  assert.deepEqual(contents(byClass(cards[0], 'app-url')), [`${remote}/apps/gemini/`, `${local}/apps/gemini/`]);
  assert.deepEqual(contents(byClass(cards[2], 'app-url-label')), ['本机地址']);
  page.destroy();
});

test('Apps Directory chooses matching subport address and rejects unsafe href forms', async () => {
  const malformed = [
    'javascript:alert(1)', 'JaVaScRiPt:alert(1)', 'https:\\outside.example/', '//outside.example/',
    '/\\outside.example/', '/\tout.example/', 'https:///outside.example/', 'https://user:pass@outside.example/',
  ];
  const data = appsData();
  data.apps.push(...malformed.map((url, i) => ({ slug: `unsafe-${i}`, relative_url: url, tailscale_url: url, local_url: url })));
  data.apps.push({ slug: 'valid-local', relative_url: '//outside.example/', local_url: `${local}/safe/` });
  const { page } = harness({ origin: local, reply: () => ok(data) });
  page.open();
  await tick();
  const links = byClass(page.root, 'app-card').map(openHref);
  assert.deepEqual(links, ['/apps/gemini/', 'http://127.0.0.1:8860/demo/', '/', ...malformed.map(() => undefined), `${local}/safe/`]);
  page.destroy();
});

test('Copies exact addresses with 1500ms feedback without replacing focused buttons on poll', async () => {
  const data = appsData();
  const { page, timers, copied, doc, kit } = harness({ reply: () => ok(data) });
  page.open();
  await tick();
  const firstCard = page.root.querySelector('.app-card');
  const buttons = firstCard.querySelectorAll('button');
  buttons[0].focus();
  timers.advance(9_500);
  for (const btn of buttons) btn.click();
  await tick();
  assert.deepEqual(copied, [`${remote}/apps/gemini/`, `${local}/apps/gemini/`]);
  assert.deepEqual(contents(buttons), ['已复制', '已复制']);
  data.apps[0].health.ms = 12;
  timers.advance(500);
  await tick();
  assert.equal(firstCard.querySelector('.app-state').textContent, '运行中 · 12 ms');
  assert.equal(page.root.querySelector('.app-card'), firstCard);
  assert.equal(doc.activeElement, buttons[0]);
  timers.advance(999);
  assert.equal(buttons[0].textContent, '已复制');
  timers.advance(1);
  assert.deepEqual(contents(buttons), ['复制', '复制']);
  buttons[0].click();
  await tick();
  assert.equal(kit.pendingTimers, 2);
  page.destroy();
  assert.equal(kit.pendingTimers, 0);
  assert.equal(timers.pendingCount, 0);
});

test('An iOS-style clipboard rejection falls back to offscreen copy and preserves the terminal export', async () => {
  assert.equal(terminalClipboard, writeClipboardText);
  const { page, doc, win } = harness();
  win.navigator.clipboard.writeText = async () => { throw new Error('Clipboard denied'); };
  const copyAttempts = [];
  doc.execCommand = (cmd) => {
    const ta = doc.body.querySelector('textarea');
    copyAttempts.push([cmd, ta.value, ta.readOnly, ta.style.position, ta.style.left]);
    return copyAttempts.length === 1;
  };
  page.open();
  await tick();
  const copy = page.root.querySelector('.app-url-row button');
  copy.click();
  await tick();
  assert.deepEqual(copyAttempts, [['copy', `${remote}/apps/gemini/`, true, 'fixed', '-9999px']]);
  assert.equal(copy.textContent, '已复制');
  assert.equal(doc.body.querySelector('textarea'), null);
  copy.click();
  await tick();
  assert.equal(copy.textContent, '复制失败');
  assert.equal(doc.body.querySelector('textarea'), null);
  page.destroy();
});

test('Apps polling runs every 10 seconds while visible; reload bypasses cache; close and destroy stop it', async () => {
  const { page, calls, timers, doc } = harness();
  page.open();
  await tick();
  timers.advance(9_999);
  assert.equal(calls.length, 1);
  timers.advance(1);
  await tick();
  assert.deepEqual(calls.map((c) => c.path), ['/api/apps', '/api/apps']);
  await page.reload();
  assert.equal(calls.at(-1).path, '/api/apps?fresh=1');
  assert.equal(calls.at(-1).cache, 'no-store');
  doc.visibilityState = 'hidden';
  page.onVisibility(false);
  assert.equal(timers.pendingCount, 0);
  timers.advance(60_000);
  assert.equal(calls.length, 3);
  doc.visibilityState = 'visible';
  page.onVisibility(true);
  await tick();
  assert.equal(calls.at(-1).path, '/api/apps');
  assert.equal(calls.length, 4);
  page.close();
  page.onVisibility(true);
  timers.advance(60_000);
  assert.equal(calls.length, 4);
  page.open();
  await tick();
  assert.equal(calls.length, 5);
  page.destroy();
  assert.equal(timers.pendingCount, 0);
  page.open();
  page.reload();
  timers.advance(60_000);
  assert.equal(calls.length, 5);
});

test('Hiding aborts an in-flight response; opening hidden fetches once without scheduling a poll', async () => {
  const first = Promise.withResolvers();
  const { page, calls, timers, doc } = harness({ reply: () => first.promise });
  page.open();
  doc.visibilityState = 'hidden';
  page.onVisibility(false);
  assert.equal(calls[0].signal.aborted, true);
  first.resolve(ok());
  await tick();
  assert.equal(page.root.querySelector('.app-card'), null, 'stale response cannot publish');
  page.close();
  page.open();
  await tick();
  assert.equal(calls.length, 2);
  assert.ok(page.root.querySelector('.app-card'));
  assert.equal(timers.pendingCount, 0);
  timers.advance(60_000);
  assert.equal(calls.length, 2);
  await page.reload();
  assert.equal(calls.at(-1).path, '/api/apps?fresh=1');
  assert.equal(timers.pendingCount, 0);
  doc.visibilityState = 'visible';
  page.onVisibility(true);
  await tick();
  assert.equal(calls.length, 4);
  // If the timer becomes runnable before the visibility event, visibility still gates the GET.
  doc.visibilityState = 'hidden';
  timers.advance(10_000);
  await tick();
  assert.equal(calls.length, 4);
  assert.equal(timers.pendingCount, 0);
  page.destroy();
});

test('Apps errors are inline and retry clears the error and renders a successful empty result', async () => {
  const { page, calls } = harness({ reply(path) {
    if (!path.endsWith('?fresh=1')) throw new Error('Network disconnected');
    return ok({ tailnet_dns: null, apps: [] });
  } });
  page.open();
  await tick();
  const error = page.root.querySelector('.app-error');
  assert.equal(error.hidden, false);
  assert.equal(error.querySelector('span').textContent, '无法加载应用列表。');
  assert.equal(error.querySelector('button').textContent, '重试');
  error.querySelector('button').click();
  await tick();
  assert.equal(calls.at(-1).path, '/api/apps?fresh=1');
  assert.equal(error.hidden, true);
  assert.equal(page.root.querySelector('.empty').textContent, '暂无应用');
  assert.equal(page.root.querySelector('.empty').hidden, false);
  assert.equal(page.root.querySelector('.app-tailnet').textContent, '未检测到 Tailscale 域名');
  page.destroy();
});

test('Control Panel wires the Apps tab lazily through the existing reload and dispose actions', async () => {
  const { doc, options, calls, timers } = harness();
  const panel = mountControlPanel({ container: doc.body, ...options });
  panel.show('apps');
  assert.equal(calls.length, 0);
  assert.equal(panel.pages.has('apps'), false);
  panel.activate();
  // The first real dynamic import may need an event-loop turn, not just microtasks.
  for (let i = 0; i < 20 && !panel.pages.has('apps'); i++) {
    const notice = panel.root.querySelector('.cp-notice');
    assert.ok(notice.hidden, notice.textContent);
    await new Promise((resolve) => setImmediate(resolve));
  }
  assert.deepEqual(calls.map((c) => c.path), ['/api/apps']);
  panel.root.querySelector('.cp-reload').click();
  await tick();
  assert.equal(calls.at(-1).path, '/api/apps?fresh=1');
  panel.dispose();
  assert.equal(timers.pendingCount, 0);
});

test('Workspace worker installs no fetch listener and will not focus /apps clients', () => {
  const events = [];
  installNotificationHandlers({ addEventListener: (name) => events.push(name) });
  assert.ok(events.includes('notificationclick'));
  assert.equal(events.includes('fetch'), false);
  for (const path of ['/apps', '/apps/gemini/']) {
    const targetUrl = `${remote}${path}`;
    const client = { id: 'standalone-app', type: 'window', url: targetUrl, visibilityState: 'visible' };
    // A matching pathname would otherwise win; this checks the explicit exclusion.
    assert.deepEqual(pickNotificationClient([client], { targetUrl }), { action: 'open', clientId: null, passive: true });
  }
  const url = `${remote}/apps-extra/`;
  const workspace = { id: 'workspace', type: 'window', url };
  assert.deepEqual(pickNotificationClient([workspace], { targetUrl: url }), { action: 'focus', clientId: 'workspace', passive: true });
});
