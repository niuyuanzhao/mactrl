// Personal memory page of the control panel: rendering, filtering, in-place edits, 409 rebasing,
// scope aliases, skills, changes with undo, copy conflict settlement and request cancellation.
import assert from 'node:assert/strict';
import test from 'node:test';
import { createApiClient } from '../shared/api.js';
import { createPanelKit } from '../control-panel/panel.js';
import { createMemoryPage, shortTime } from '../control-panel/memory.js';
import {
  createFakeDocument, createFakeTimers, createFakeWindow, findAll, jsonResponse, tick,
} from './helpers/fake-dom.mjs';

const flush = async (n = 10) => { for (let i = 0; i < n; i++) await tick(); };
const byClass = (root, cls) => findAll(root, (n) => n.classList?.contains?.(cls));
const buttons = (root, text) => findAll(root, (n) => n.tagName === 'BUTTON' && n.textContent === text);
const button = (root, text) => buttons(root, text)[0] ?? null;

function makeDoc() {
  const doc = createFakeDocument();
  const { createElement } = doc;
  doc.createElement = (tag) => {
    const node = createElement(tag);
    node.after = (sibling) => node.parentNode?.insertBefore(sibling, node.nextSibling);
    return node;
  };
  return doc;
}

function sampleOverview(overrides = {}) {
  const now = Date.now();
  return {
    ready: true,
    scopes: [
      { id: 'user:owner', type: 'user', label: '所有项目', names: [], here: false, updated: 100 },
      { id: 'machine:desk', type: 'machine', label: 'desk', names: ['desk'], here: true, updated: 101 },
      { id: 'project:alpha', type: 'project', label: 'alpha', names: ['alpha'], here: false, updated: 102 },
      { id: 'audience:team', type: 'audience', label: '团队', names: ['团队'], here: false, updated: 103 },
      { id: 'task_kind:figure', type: 'task_kind', label: '画图', names: ['画图', '绘图'], here: false, updated: 104 },
    ],
    entries: [
      {
        id: 'mem:1', kind: 'rule', title: '不用感叹号', summary: '回答里用句号。', more: true,
        pinned: true, state: 'active', updated: now - 60_000,
        requires: ['user:owner'], excepts: [], cues: [],
      },
      {
        id: 'mem:2', kind: 'rule', title: '图不加标题', summary: '图里不写标题。', more: true,
        search_text: '图注重复\n原句关键词',
        pinned: false, state: 'active', updated: now - 30_000,
        requires: ['task_kind:figure'], excepts: ['audience:team'], cues: [],
      },
      {
        id: 'mem:3', kind: 'fact', title: '共享规矩', summary: '落在最窄范围里。', more: false,
        pinned: false, state: 'stale', updated: now - 20_000,
        requires: ['user:owner', 'project:alpha', 'audience:team'], excepts: [], cues: [],
      },
    ],
    retired: [],
    archived_skills: [],
    skills: [
      { name: 'small-tables', description: 'Use for small measurement tables.', base: 'card-hash', cues: ['task_kind:figure'], updated: now - 10_000 },
    ],
    changes: [
      {
        id: 2, token: 'edit-id', at: now - 5_000, by: 'user', action: 'save', undone: false,
        target: 'mem:2', file: '', title: '图不加标题',
        before: '旧说法', after: '图里不写标题。', ended: false, can_undo: true,
      },
      {
        id: 1, at: now - 120_000, by: 'agent', action: 'save', undone: true,
        target: 'mem:1', file: '', title: '不用感叹号',
        before: '', after: '回答里用句号。', ended: false, can_undo: false,
      },
    ],
    copy: { folder: '/cloud/memory', waiting: false, failures: 0, blocked: false },
    reviews: [{ at: now - 10_000, session: 's1', kind: 'memory', ended: 'done', said: '记下 1 条\n第二行' }],
    ...overrides,
  };
}

function harness(t, routes = {}) {
  const doc = makeDoc();
  const win = createFakeWindow({ document: doc, origin: 'http://host.example:18850' });
  doc.defaultView = win;
  const timers = createFakeTimers({ startMs: new Date(2026, 11, 25, 11, 30, 0).getTime() });
  timers.install();
  t.after(() => timers.uninstall());
  const calls = [];
  const notices = [];
  const fetchImpl = async (url, init = {}) => {
    const method = init.method || 'GET';
    const body = typeof init.body === 'string' ? JSON.parse(init.body) : undefined;
    const call = { method, url: String(url), body, init };
    calls.push(call);
    const key = `${method} ${String(url).split('?')[0]}`;
    const handler = routes[key];
    if (!handler) return jsonResponse({ error: 'not_found' }, 404);
    const out = typeof handler === 'function' ? await handler(call) : handler;
    return out instanceof Response ? out : jsonResponse(out);
  };
  const api = createApiClient({ fetchImpl, onAuthRequired: () => {} });
  const kit = createPanelKit({
    api, document: doc, window: win,
    onNotice: (text) => notices.push(text),
    onAuth: () => {},
  });
  const page = createMemoryPage(kit);
  doc.body.appendChild(page.root);
  t.after(() => { page.dispose(); kit.dispose(); });
  return { doc, win, timers, calls, notices, page, root: page.root };
}

test('shortTime formats today as HH:MM, this year as M月D日, and another year with YYYY年', () => {
  const now = new Date(2026, 11, 25, 14, 0, 0);
  assert.equal(shortTime(new Date(2026, 11, 25, 9, 5, 0).getTime(), now), '09:05');
  assert.equal(shortTime(new Date(2026, 4, 3, 21, 0, 0).getTime(), now), '5月3日');
  assert.equal(shortTime(new Date(2025, 0, 9, 8, 0, 0).getTime(), now), '2025年1月9日');
});

test('memory page is inert before open, handles not-ready and HTTP errors, and cancels on close', async (t) => {
  let resolveFetch;
  const h = harness(t, {
    'GET /api/memory': ({ init }) => new Promise((resolve, reject) => {
      init.signal?.addEventListener('abort', () => reject(Object.assign(new Error('aborted'), { name: 'AbortError' })));
      resolveFetch = resolve;
    }),
  });
  assert.equal(h.calls.length, 0);
  h.page.refresh();
  await flush();
  assert.equal(h.calls.length, 0, 'refresh while closed does nothing');

  h.page.open();
  await flush(2);
  assert.equal(h.calls.length, 1);
  h.page.close();
  assert.equal(h.calls[0].init.signal.aborted, true, 'close aborts in-flight overview');
  resolveFetch?.(jsonResponse(sampleOverview()));
  await flush();
  assert.equal(h.root.children.length, 0);

  const notReady = harness(t, { 'GET /api/memory': { ready: false } });
  notReady.page.open();
  await flush();
  assert.match(notReady.root.textContent, /个人记忆未启用/);
  assert.match(notReady.root.textContent, /mactrl sync --only claude-memory/);

  const failing = harness(t, { 'GET /api/memory': jsonResponse({ detail: '数据库忙' }, 503) });
  failing.page.open();
  await flush();
  assert.match(failing.root.textContent, /数据库忙/);
});

test('memory page groups entries by narrowest scope, filters without losing search, and loads detail', async (t) => {
  const overview = sampleOverview();
  const h = harness(t, {
    'GET /api/memory': overview,
    'GET /api/memory/item': () => ({
      id: 'mem:2', body: '标题会和图注重复。', quote: '不要标题', from: 'alpha', since: 100,
      history: [{ at: overview.entries[1].updated, by: 'review', action: 'save', undone: false, before: '旧内容' }],
    }),
  });
  h.page.open();
  await flush();

  const cardTitles = byClass(h.root, 'rt-nm').map((n) => n.textContent);
  assert.deepEqual(cardTitles, ['所有项目', '项目 alpha', '工作类型 画图']);
  assert.equal(byClass(h.root, 'ment').length, 3);
  assert.match(byClass(h.root, 'mreview')[0].textContent, /最近一次后台回顾：.*记下 1 条/);

  // Filtering updates only the list, leaving the search input intact.
  const search = findAll(h.root, (n) => n.tagName === 'INPUT' && n.type === 'search')[0];
  search.value = '感叹号';
  search.dispatch('input');
  assert.equal(byClass(h.root, 'ment').length, 1);
  assert.equal(findAll(h.root, (n) => n.tagName === 'INPUT' && n.type === 'search')[0], search);

  search.value = '图注重复 原句关键词 绘图 团队';
  search.dispatch('input');
  assert.equal(byClass(h.root, 'ment').length, 1, 'matches body, quote, scope alias and exception');

  search.value = '不存在的词';
  search.dispatch('input');
  assert.equal(byClass(h.root, 'ment').length, 0);
  assert.match(byClass(h.root, 'empty')[0].textContent, /没有匹配的结果/);

  search.value = '';
  search.dispatch('input');
  const scopeSelect = findAll(h.root, (n) => n.tagName === 'SELECT')[0];
  scopeSelect.value = 'task_kind:figure';
  scopeSelect.dispatch('change');
  assert.equal(byClass(h.root, 'ment').length, 1);
  assert.match(byClass(h.root, 'ment')[0].textContent, /对象 团队 除外/);

  button(h.root, '详情').click();
  await flush();
  assert.equal(h.calls[h.calls.length - 1].url, '/api/memory/item?id=mem%3A2');
  const detail = byClass(h.root, 'mdetail')[0];
  assert.match(detail.textContent, /原始依据.*不要标题/);
  assert.match(detail.textContent, /标题会和图注重复/);
  assert.match(detail.textContent, /历史版本.*后台回顾：旧内容/);

  button(h.root, '收起').click();
  assert.equal(byClass(h.root, 'mdetail').length, 0);
});

test('memory page edits an entry, keeps the draft on 409 with rebased base, and retires after confirm', async (t) => {
  const initial = sampleOverview();
  const fresher = sampleOverview({
    entries: initial.entries.map((e) => (e.id === 'mem:2' ? { ...e, summary: '别人刚改的。', updated: 999999 } : e)),
  });
  let saveCalls = 0;
  let current = initial;
  const h = harness(t, {
    'GET /api/memory': () => current,
    'GET /api/memory/item': () => ({ id: 'mem:2', body: '细节', quote: '', from: '', since: 1, history: [] }),
    'POST /api/memory/save': ({ body }) => {
      saveCalls += 1;
      if (saveCalls === 1) return jsonResponse({ detail: '这条刚在别处改过', state: fresher }, 409);
      current = sampleOverview({
        entries: fresher.entries.map((e) => (e.id === 'mem:2' ? { ...e, summary: body.summary, pinned: body.pinned, updated: 1000001 } : e)),
      });
      return current;
    },
    'POST /api/memory/retire': ({ body }) => {
      current = sampleOverview({ entries: current.entries.filter((e) => e.id !== body.id) });
      return current;
    },
  });
  h.page.open();
  await flush();

  const figCard = byClass(h.root, 'svc-rt').find((c) => c.textContent.includes('工作类型 画图'));
  button(figCard, '编辑').click();
  await flush();
  const form = byClass(h.root, 'mform')[0];
  const summary = findAll(form, (n) => n.tagName === 'TEXTAREA')[0];
  summary.value = '我的新草稿。';
  const pin = button(form, '未固定');
  assert.equal(pin.getAttribute('aria-label'), '固定显示');
  assert.equal(pin.getAttribute('aria-pressed'), 'false');
  pin.click();
  assert.equal(pin.textContent, '已固定');
  assert.equal(pin.getAttribute('aria-pressed'), 'true');
  assert.equal(saveCalls, 0, 'pin is a draft edit until the form is saved');

  // First save hits 409: draft remains, present content and retry hint are shown, base rebases to 999999.
  button(form, '保存').click();
  await flush();
  assert.equal(summary.value, '我的新草稿。');
  assert.equal(pin.getAttribute('aria-pressed'), 'true');
  const err = byClass(form, 'cbad')[0];
  assert.equal(err.hidden, false);
  assert.match(err.textContent, /别人刚改的/);
  assert.match(err.textContent, /再次点击「保存」将以当前草稿覆盖最新版本/);

  // Second save sends the rebased base and closes the form.
  button(form, '保存').click();
  await flush();
  const writes = h.calls.filter((c) => c.url === '/api/memory/save');
  assert.equal(writes[1].body.base, 999999);
  assert.deepEqual(writes.map((c) => c.body.pinned), [true, true]);
  assert.equal(byClass(h.root, 'mform').length, 0);
  assert.match(h.root.textContent, /我的新草稿。/);

  // Retiring asks inline first, then posts id + updated base.
  const row = byClass(h.root, 'ment').find((r) => r.textContent.includes('图不加标题'));
  button(row, '停用').click();
  await flush(2);
  button(byClass(row, 'svc-ask')[0], '确定').click();
  await flush();
  const retireCall = h.calls.find((c) => c.url === '/api/memory/retire');
  assert.deepEqual(retireCall.body, { id: 'mem:2', base: 1000001 });
  assert.equal(byClass(h.root, 'ment').length, 2);
});

test('memory page edits scope aliases, manages skills with 409 rebase, undoes changes, and settles copy conflicts', async (t) => {
  let overview = sampleOverview({
    copy: { folder: '/cloud/memory', waiting: false, failures: 0, blocked: true },
  });
  let skillBase = 'hash-v1';
  let skillSaves = 0;
  const h = harness(t, {
    'GET /api/memory': () => overview,
    'GET /api/memory/item': ({ url }) => {
      const file = new URL(url, 'http://x').searchParams.get('file') || 'SKILL.md';
      return { id: 'skill:small-tables', file, files: ['references/units.md'], content: `content:${file}`, base: skillBase };
    },
    'POST /api/memory/names': ({ body }) => {
      overview = sampleOverview({
        scopes: overview.scopes.map((s) => (s.id === body.id ? { ...s, names: body.names } : s)),
        copy: overview.copy,
      });
      return overview;
    },
    'POST /api/memory/skill': () => {
      skillSaves += 1;
      if (skillSaves === 1) {
        skillBase = 'hash-v2';
        return jsonResponse({ detail: '文件刚被改过', state: overview }, 409);
      }
      return overview;
    },
    'POST /api/memory/undo': () => {
      overview = { ...overview, changes: overview.changes.map((c, i) => (i === 0 ? { ...c, can_undo: false, undone: true } : c)) };
      return overview;
    },
    'POST /api/memory/settle': () => {
      overview = { ...overview, copy: { ...overview.copy, blocked: false } };
      return overview;
    },
  });
  h.page.open();
  await flush();

  // Conflict box settles after inline confirm.
  assert.equal(byClass(h.root, 'mconflict').length, 1);
  button(h.root, '保留本机版本').click();
  await flush(2);
  button(byClass(h.root, 'svc-ask')[0], '确定').click();
  await flush();
  assert.deepEqual(h.calls.find((c) => c.url === '/api/memory/settle').body, { keep: 'local' });
  assert.equal(byClass(h.root, 'mconflict').length, 0);

  // Scope names split Chinese and Latin separators.
  const figCard = byClass(h.root, 'svc-rt').find((c) => c.textContent.includes('工作类型 画图'));
  button(figCard, '别名').click();
  const namesArea = findAll(byClass(h.root, 'mform')[0], (n) => n.tagName === 'TEXTAREA')[0];
  namesArea.value = '画图、绘图, 示意图\n折线图';
  button(byClass(h.root, 'mform')[0], '保存').click();
  await flush();
  assert.deepEqual(h.calls.find((c) => c.url === '/api/memory/names').body, {
    id: 'task_kind:figure', names: ['画图', '绘图', '示意图', '折线图'], base: 104,
  });

  // Skills tab: open, hit 409, async present fetches hash-v2, retry succeeds, then delete.
  button(h.root, '技能 1').click();
  button(h.root, '编辑').click();
  await flush();
  const form = byClass(h.root, 'mform')[0];
  assert.equal(byClass(h.root, 'mwide').length, 1);
  const code = findAll(form, (n) => n.tagName === 'TEXTAREA')[0];
  code.value = 'updated';
  button(form, '保存').click();
  await flush();
  assert.equal(byClass(form, 'cbad')[0].hidden, false);
  assert.match(byClass(form, 'cbad')[0].textContent, /再次点击「保存」将以当前草稿覆盖最新版本/);
  button(form, '保存').click();
  await flush();
  const skillPosts = h.calls.filter((c) => c.url === '/api/memory/skill');
  assert.equal(skillPosts[0].body.base, 'hash-v1');
  assert.equal(skillPosts[1].body.base, 'hash-v2');
  assert.equal(byClass(h.root, 'mform').length, 0);

  // Changes tab: undo posts the exact history ID.
  button(h.root, '变更记录').click();
  assert.equal(byClass(h.root, 'mone').length, 1);
  assert.equal(buttons(h.root, '撤回').length, 1);
  button(h.root, '撤回').click();
  await flush();
  assert.deepEqual(h.calls.find((c) => c.url === '/api/memory/undo').body, { id: 2, token: 'edit-id' });
  assert.equal(buttons(h.root, '撤回').length, 0);
});


test('status lists restore or permanently delete exact entries and skill generations', async (t) => {
  const initial = sampleOverview();
  const [entry, retiring] = initial.entries;
  const [skill] = initial.skills;
  const archive = { name: skill.name, handle: 'archive-A', base: 'version-A', updated: skill.updated };
  const other = { ...archive, handle: 'archive-B', base: 'version-B', description: 'Other generation' };
  let overview = { ...initial, retired: [{ ...entry, updated: 321 }], entries: initial.entries.slice(1), archived_skills: [other] };
  const h = harness(t, {
    'GET /api/memory': () => overview,
    'POST /api/memory/restore': ({ body }) => {
      overview = body.handle
        ? { ...overview, skills: [skill], archived_skills: overview.archived_skills.filter((s) => s.handle !== body.handle) }
        : { ...overview, entries: [...overview.entries, entry], retired: overview.retired.filter((e) => e.id !== body.id) };
      return overview;
    },
    'POST /api/memory/retire': () => {
      overview = { ...overview, entries: overview.entries.filter((e) => e.id !== retiring.id), retired: [{ ...retiring, updated: 654 }] };
      return overview;
    },
    'POST /api/memory/purge': ({ body }) => {
      overview = { ...overview, archived_skills: overview.archived_skills.filter((s) => s.handle !== body.handle), retired: [] };
      return overview;
    },
    'POST /api/memory/skill': () => {
      overview = { ...overview, skills: [], archived_skills: [archive, other] };
      return overview;
    },
  });
  const post = (url) => h.calls.filter((call) => call.method === 'POST' && call.url.endsWith(`/${url}`)).at(-1);
  const confirm = async (root, label, message) => {
    const before = h.calls.length;
    button(root, label).click();
    await flush();
    assert.equal(h.calls.length, before, 'first click never writes');
    const ask = byClass(root, 'svc-ask')[0];
    assert.match(ask.textContent, message);
    button(ask, '确定').click();
    await flush();
  };
  h.page.open();
  await flush();
  button(h.root, '已停用 1').click();
  assert.equal(button(h.root, '已停用 1').getAttribute('aria-pressed'), 'true');
  assert.equal(button(h.root, '编辑'), null);
  assert.equal(byClass(h.root, 'ment').length, 1);
  button(h.root, '恢复').click();
  await flush();
  assert.deepEqual(post('restore').body, { id: entry.id, base: 321 });
  assert.equal(byClass(h.root, 'ment').length, 0);
  button(h.root, '使用中 3').click();
  await confirm(byClass(h.root, 'ment').find((r) => r.textContent.includes(retiring.title)), '停用', /可随时恢复/);
  button(h.root, '已停用 1').click();
  await confirm(h.root, '永久删除', /历史记录，无法撤回/);
  assert.deepEqual(post('purge').body, { id: retiring.id, base: 654 });
  assert.equal(byClass(h.root, 'ment').length, 0);

  button(h.root, '技能 1').click();
  assert.ok(button(h.root, '编辑'));
  await confirm(h.root, '停用', /small-tables/);
  assert.deepEqual(post('skill').body, { name: skill.name, base: skill.base, action: 'retire' });
  button(h.root, '已停用 2').click();
  const cards = byClass(h.root, 'svc-rt');
  await confirm(cards[1], '永久删除', /small-tables.*无法撤回/);
  assert.deepEqual(post('purge').body, { handle: 'archive-B', base: 'version-B' });
  button(h.root, '恢复').click();
  await flush();
  assert.deepEqual(post('restore').body, { handle: 'archive-A', base: 'version-A' });
  assert.equal(byClass(h.root, 'svc-rt').length, 0);
});
