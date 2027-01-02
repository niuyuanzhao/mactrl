import test from 'node:test';
import assert from 'node:assert/strict';
import { createUiControl, deviceName } from '../entries/ui-control.js';

const settle = async () => { for (let i = 0; i < 12; i++) await Promise.resolve(); };

/** A page with just what the controller touches: listeners, visibility, focus and one body. */
function page({ narrow = true, views = ['terminal'], file = null, detached = false, popped = false, open = async () => null, pending = null } = {}) {
  const handlers = new Map();
  const make = () => {
    const el = { children: [], on: {}, attrs: {}, removed: false };
    return Object.assign(el, {
      setAttribute: (key, value) => { el.attrs[key] = value; },
      addEventListener: (type, fn) => { el.on[type] = fn; },
      append: (...nodes) => el.children.push(...nodes),
      appendChild: (node) => { el.children.push(node); },
      remove: () => { el.removed = true; },
    });
  };
  const h = {
    time: 1_000_000, posts: [], opened: [], went: [], timers: [], narrow, views, file, pending, asked: 0,
    doc: {
      visibilityState: 'visible', activeElement: null, body: make(), createElement: make,
      addEventListener: (type, fn) => handlers.set(type, [...(handlers.get(type) ?? []), fn]),
      removeEventListener: (type, fn) => handlers.set(type, (handlers.get(type) ?? []).filter((one) => one !== fn)),
    },
    win: { innerHeight: 800, visualViewport: { height: 800 } },
    fire: (type, target = null) => { for (const fn of handlers.get(type) ?? []) fn({ type, target }); },
    notices: () => h.doc.body.children.filter((node) => !node.removed),
    last: () => h.posts.at(-1),
  };
  h.control = createUiControl({
    document: h.doc, window: h.win, surface: 'page-1', device: 'iPhone', isDetached: detached, now: () => h.time,
    scheduleTimer: (fn) => h.timers.push(fn),
    api: {
      postJson: async (url, body) => { assert.equal(url, '/api/ui/reply'); h.posts.push(body); return { ok: true }; },
      getJson: async (url) => {
        h.asked += 1;
        assert.equal(url, '/api/ui/pending?surface=page-1');
        return { ok: true, data: { show: h.pending } };
      },
    },
    hooks: {
      isNarrow: () => h.narrow, isPopped: () => popped, views: () => h.views, file: () => h.file, go: (view) => { h.went.push(view); h.views = [view]; },
      open: async (...args) => { h.opened.push(args); const why = await open(...args); if (!why) { h.views = ['preview']; } return why; },
    },
  });
  return h;
}

const SHOW = { kind: 'ui', op: 'show', id: 'r1', rel: 'abs:/tmp/a.png', name: 'a.png' };

test('ui control: a show opens the file and reports it only after it is displayed', async () => {
  let finish;
  const h = page({ open: () => new Promise((resolve) => { finish = resolve; }) });
  h.control.onEvent({ ...SHOW, page: 4 });
  await settle();
  assert.deepEqual(h.opened, [['abs:/tmp/a.png', 'a.png', { page: 4, line: undefined }]]);
  assert.deepEqual(h.posts.map(({ done, shown }) => [done, shown]), [[false, false]]);
  finish(null);
  await settle();
  assert.deepEqual([h.last().done, h.last().shown, h.last().views], [true, true, ['preview']]);
  // The stream can repeat a frame after a reconnect.
  h.control.onEvent(SHOW);
  await settle();
  assert.equal(h.opened.length, 1);
});

test('ui control: a file that fails to load is never reported as shown', async () => {
  for (const open of [async () => 'the preview could not load it', async () => { throw new Error('boom'); }]) {
    const h = page({ open });
    h.control.onEvent(SHOW);
    await settle();
    assert.equal(h.last().shown, false);
    assert.match(h.last().reason, /could not load|boom/);
  }
});

test('ui control: a hidden page waits, and shows the file once the user is back', async () => {
  const h = page();
  h.doc.visibilityState = 'hidden';
  h.control.onEvent(SHOW);
  await settle();
  assert.deepEqual([h.opened.length, h.last().reason, h.last().visible], [0, 'hidden', false]);
  h.pending = { id: 'r1', op: 'show', rel: SHOW.rel, name: SHOW.name };
  h.time += 600_000;
  h.doc.visibilityState = 'visible';
  h.fire('visibilitychange');
  h.timers.forEach((fn) => fn());
  await settle();
  assert.equal(h.opened.length, 1);
  assert.deepEqual([h.last().shown, h.last().idle], [true, 0]);
});

test('ui control: writing on a one-pane layout keeps the pane and offers a button instead', async () => {
  const h = page();
  h.doc.activeElement = { tagName: 'TEXTAREA' };
  h.fire('keydown');
  h.time += 1000;
  h.control.onEvent(SHOW);
  await settle();
  assert.deepEqual([h.opened.length, h.last().reason, h.notices().length], [0, 'busy', 1]);
  const [text, open] = h.notices()[0].children;
  assert.match(text.textContent, /a\.png/);
  open.on.click();
  await settle();
  assert.deepEqual([h.opened.length, h.last().shown, h.notices().length], [1, true, 0]);
});

test('ui control: an open keyboard counts as writing, a field that only kept the focus does not', async () => {
  const h = page();
  h.doc.activeElement = { tagName: 'TEXTAREA' };
  h.win.visualViewport.height = 450;
  h.control.onEvent(SHOW);
  await settle();
  assert.equal(h.last().reason, 'busy');
  h.win.visualViewport.height = 800;
  h.control.onEvent({ ...SHOW, id: 'r2' });
  await settle();
  assert.deepEqual([h.last().shown, h.notices().length], [true, 0]);
});

test('ui control: beside the terminal typing does not hold a file back, but reading another one does', async () => {
  const h = page({ narrow: false, views: ['terminal', 'preview'], file: '/tmp/paper.pdf' });
  h.doc.activeElement = { tagName: 'TEXTAREA' };
  h.fire('keydown');
  h.control.onEvent(SHOW);
  await settle();
  assert.equal(h.last().shown, true);
  h.views = ['terminal', 'preview'];
  h.fire('wheel', { closest: (selector) => selector === '#preview-pane' });
  h.control.onEvent({ ...SHOW, id: 'r2' });
  await settle();
  assert.equal(h.last().reason, 'busy');
  // The same file is not taken away from its reader: it is reloaded.
  h.file = '/tmp/a.png';
  h.control.onEvent({ ...SHOW, id: 'r3' });
  await settle();
  assert.equal(h.last().shown, true);
  h.file = '/tmp/paper.pdf';
  h.time += 31_000;
  h.control.onEvent({ ...SHOW, id: 'r4' });
  await settle();
  assert.equal(h.last().shown, true);
});

test('ui control: dismissing reports it, and a newer file replaces the button', async () => {
  const h = page();
  h.doc.activeElement = { tagName: 'TEXTAREA' };
  h.fire('keydown');
  h.control.onEvent(SHOW);
  h.control.onEvent({ ...SHOW, id: 'r2', name: 'b.png' });
  await settle();
  assert.equal(h.notices().length, 1);
  assert.match(h.notices()[0].children[0].textContent, /b\.png/);
  h.notices()[0].children[2].on.click();
  await settle();
  assert.deepEqual([h.notices().length, h.opened.length, h.last().id, h.last().reason], [0, 0, 'r2', 'the user dismissed it']);
});

test('ui control: state and go answer with what is on screen', async () => {
  const h = page({ views: ['terminal'], file: '/tmp/a.png' });
  h.time += 5000;
  h.control.onEvent({ op: 'state', id: 's1' });
  await settle();
  assert.deepEqual([h.last().idle, h.last().views, h.last().file, h.last().device], [5, ['terminal'], '/tmp/a.png', 'iPhone']);
  h.control.onEvent({ op: 'go', id: 'g1', view: 'files' });
  await settle();
  assert.deepEqual([h.went, h.last().views], [['files'], ['files']]);
});

test('ui control: with the preview in its own window, that window shows the file and the main page stays put', async () => {
  const main = page({ narrow: false, popped: true });
  main.control.onEvent(SHOW);
  await settle();
  assert.deepEqual([main.opened.length, main.last().reason, main.last().shown], [0, 'popped', false]);
  const own = page({ detached: true, views: ['preview'], file: '/tmp/paper.pdf', pending: { ...SHOW, id: 'r0' } });
  await own.control.catchUp();
  await settle();
  assert.deepEqual([own.opened.length, own.last().shown, own.last().detached], [1, true, true]);
  own.control.onEvent({ op: 'go', id: 'g1', view: 'files' });
  await settle();
  assert.equal(own.went.length, 0);
  // Whatever is touched there is the document being read.
  own.fire('pointerdown', {});
  own.control.onEvent(SHOW);
  await settle();
  assert.deepEqual([own.opened.length, own.last().reason, own.notices().length], [1, 'busy', 1]);
});

test('ui control: dispose stops listening and answering', async () => {
  const h = page();
  h.control.dispose();
  h.control.onEvent(SHOW);
  h.fire('visibilitychange');
  await settle();
  assert.deepEqual([h.posts.length, h.timers.length], [0, 0]);
});

test('ui control: devices are named the way their owner would', () => {
  const name = (userAgent, maxTouchPoints = 0, options) => deviceName({ userAgent, maxTouchPoints }, options);
  assert.equal(name('Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X)', 5, { standalone: true }), 'iPhone (home-screen app)');
  assert.equal(name('Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)', 5), 'iPad');
  assert.equal(name('Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)'), 'Mac');
  assert.equal(name('Mozilla/5.0 (X11; CrOS x86_64 14541.0.0)'), 'Chromebook');
  assert.equal(name('Mozilla/5.0 (Linux; Android 15) Mobile'), 'Android phone');
  assert.equal(name(''), 'browser');
});
