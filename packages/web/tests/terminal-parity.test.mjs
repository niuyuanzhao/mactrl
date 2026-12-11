import assert from 'node:assert/strict';
import { test } from 'node:test';
import { decodeServerFrame, encodePaste, encodeResize, encodeSelectionRelease, encodeStdin } from '../terminal/wire.js';
import { attachTerminalLifecycle, createTerminalSession } from '../terminal/session.js';
import {
  KEY_SEQUENCES, NEWLINE_SEQ, UNDO_SEQ,
  createModifierState, createSysTerminalKeyHandler, createTerminalKeyHandler, createWheelScroller, mountKeyBar,
} from '../terminal/input-layer.js';
import { createPasteController, pasteBelongsToField } from '../terminal/paste.js';
import { createTmuxPoller } from '../terminal/tmux-poller.js';
import { createOsc52Clipboard } from '../terminal/input.js';
import { DEFAULT_XTERM_OPTIONS, mountXtermTerminal } from '../shared/render.js';
import { mountTerminalView } from '../views/terminal-view.js';
import { createFakeDocument, createFakeTimers, createFakeWebSocket, createFakeWindow, tick } from './helpers/fake-dom.mjs';

test('wire codec speaks terminado framing and tolerates unframed output', () => {
  assert.equal(encodeStdin('ls\r'), '["stdin","ls\\r"]');
  assert.equal(encodeResize(24, 80), '["set_size",24,80]');
  assert.equal(encodePaste('a\nb'), '["paste","a\\nb"]');
  assert.equal(encodeSelectionRelease(), '["selection_release"]');
  assert.throws(() => encodeResize(0, 80), RangeError);
  assert.deepEqual(decodeServerFrame('["stdout","hi"]'), { kind: 'stdout', data: 'hi' });
  assert.deepEqual(decodeServerFrame('["disconnect",1,0]'), { kind: 'disconnect', exitCode: 0 });
  assert.deepEqual(decodeServerFrame('{"type":"disconnect"}'), { kind: 'disconnect', exitCode: null });
  assert.deepEqual(decodeServerFrame('["panel","open",5]'), { kind: 'panel', action: 'open', ts: 5 });
  assert.deepEqual(decodeServerFrame('["paste_local"]'), { kind: 'paste_local' });
  assert.deepEqual(decodeServerFrame('["selection_error","tmux copy-mode busy"]'), {
    kind: 'selection_error',
    message: 'tmux copy-mode busy',
  });
  assert.deepEqual(decodeServerFrame('["setup",{}]'), { kind: 'setup' });
  // Raw text, JSON-looking shell output and non-terminado disconnect shapes stay output.
  for (const raw of ['plain', '[1,2]', '["disconnect",0]', '{"type":"disconnect","x":1}']) {
    assert.deepEqual(decodeServerFrame(raw), { kind: 'stdout', data: raw });
  }
});

function reconnectingSession(options = {}) {
  const timers = createFakeTimers();
  const sockets = [];
  const session = createTerminalSession({
    autoReconnect: true,
    socketFactory: (url) => { const s = createFakeWebSocket(url); sockets.push(s); return s; },
    setTimer: timers.setTimeout,
    clearTimer: timers.clearTimeout,
    ...options,
  });
  return { session, sockets, timers };
}

test('transport drops reconnect with capped doubling backoff and reset after open', () => {
  const { session, sockets, timers } = reconnectingSession();
  session.connect();
  sockets[0].open();
  sockets[0].serverClose(1006);
  assert.equal(sockets.length, 1);
  timers.advance(249);
  assert.equal(sockets.length, 1);
  timers.advance(1);
  assert.equal(sockets.length, 2, 'first retry after 250 ms');
  sockets[1].serverClose(1006);
  timers.advance(499);
  assert.equal(sockets.length, 2);
  timers.advance(1);
  assert.equal(sockets.length, 3, 'second retry after 500 ms');
  for (let i = 0; i < 8; i++) {
    sockets.at(-1).serverClose(1006);
    timers.advance(10000);
  }
  assert.equal(session.state.retry <= 10, true);
  sockets.at(-1).open();
  assert.equal(session.state.retry, 0);
});

test('no auto-reconnect after eviction, auth expiry, PTY death, explicit disconnect or while hidden', () => {
  for (const [label, act] of [
    ['evicted', (s) => s.serverClose(4409)],
    ['auth', (s) => s.serverClose(4401)],
    ['pty', (s) => { s.receive('["disconnect",1]'); s.serverClose(1000); }],
  ]) {
    const { session, sockets, timers } = reconnectingSession();
    session.connect();
    sockets[0].open();
    act(sockets[0]);
    timers.advance(60000);
    assert.equal(sockets.length, 1, label);
    assert.equal(session.resume(), false, label);
  }
  const explicit = reconnectingSession();
  explicit.session.connect();
  explicit.sockets[0].open();
  explicit.session.disconnect();
  explicit.timers.advance(60000);
  assert.equal(explicit.sockets.length, 1);

  let visible = false;
  const hidden = reconnectingSession({ isVisible: () => visible });
  hidden.session.connect();
  hidden.sockets[0].serverClose(1006);
  hidden.timers.advance(60000);
  assert.equal(hidden.sockets.length, 1, 'hidden page never reconnects on a timer');
  visible = true;
  assert.equal(hidden.session.resume(), true, 'becoming visible resumes immediately');
  assert.equal(hidden.sockets.length, 2);
  assert.equal(hidden.session.resume(), false, 'busy socket blocks a second connection');
  assert.equal(hidden.sockets.length, 2);
});

test('lifecycle resumes sessions on visibilitychange, persisted pageshow and online only when visible', () => {
  const doc = createFakeDocument();
  const win = createFakeWindow({ document: doc });
  let resumes = 0;
  const off = attachTerminalLifecycle({ window: win, document: doc, sessions: [{ resume: () => { resumes++; } }] });
  doc.dispatch('visibilitychange');
  win.dispatch('pageshow', { persisted: false });
  win.dispatch('pageshow', { persisted: true });
  win.dispatch('online');
  assert.equal(resumes, 3);
  doc.visibilityState = 'hidden';
  doc.dispatch('visibilitychange');
  assert.equal(resumes, 3);
  off();
  doc.visibilityState = 'visible';
  doc.dispatch('visibilitychange');
  assert.equal(resumes, 3);
});

test('session routes panel and paste_local frames and publishes reconnect on second open', () => {
  const events = [];
  const { session, sockets, timers } = reconnectingSession({
    onPanel: (action, ts) => events.push(['panel', action, ts]),
    onPasteLocal: () => events.push(['paste_local']),
    onOpen: (info) => events.push(['open', info.reconnected]),
    onData: (d) => events.push(['data', d]),
  });
  session.connect();
  sockets[0].open();
  sockets[0].receive('["panel","open",7]');
  sockets[0].receive('["paste_local"]');
  sockets[0].receive('["stdout","x"]');
  sockets[0].serverClose(1006);
  timers.advance(250);
  sockets[1].open();
  assert.deepEqual(events, [['open', false], ['panel', 'open', 7], ['paste_local'], ['data', 'x'], ['open', true]]);
  assert.equal(session.send('["stdin","a"]'), true);
  assert.deepEqual(sockets[1].sent, ['["stdin","a"]']);
});

test('sticky modifiers: one-shot vs locked, char and CSI application, shift-enter newline', () => {
  const mods = createModifierState();
  assert.equal(mods.transformInput('a'), 'a');
  mods.bump('ctrl');
  assert.equal(mods.transformInput('n'), '\x0e');
  assert.equal(mods.transformInput('n'), 'n', 'one-shot consumed');
  mods.bump('ctrl');
  mods.bump('ctrl');
  assert.equal(mods.state.ctrl, 2);
  assert.equal(mods.transformInput('n'), '\x0e');
  assert.equal(mods.transformInput('n'), '\x0e', 'locked persists');
  mods.bump('ctrl');
  assert.equal(mods.any(), false);
  mods.bump('shift');
  assert.equal(mods.applyToSeq(KEY_SEQUENCES.enter), NEWLINE_SEQ);
  assert.equal(mods.applyToSeq(KEY_SEQUENCES.tab), '\x1b[Z');
  assert.equal(mods.applyToSeq(KEY_SEQUENCES.up), '\x1b[1;2A');
  mods.bump('alt');
  assert.equal(mods.applyToSeq(KEY_SEQUENCES.up), '\x1b[1;4A');
  assert.equal(mods.applyToChar('a'), '\x1bA');
});

test('xterm key handler remaps undo and shift-enter; ctrl-v falls to browser paste off Apple', () => {
  const sent = [];
  const handler = createTerminalKeyHandler({ sendStdin: (d) => sent.push(d), isApple: false });
  const ev = (extra) => ({ type: 'keydown', preventDefault() { this.prevented = true; }, ...extra });
  assert.equal(handler(ev({ code: 'KeyZ', metaKey: true })), false);
  assert.equal(handler(ev({ code: 'KeyZ', ctrlKey: true })), false);
  assert.equal(handler(ev({ code: 'KeyZ', ctrlKey: true, metaKey: true })), true);
  assert.equal(handler(ev({ code: 'KeyZ', metaKey: true, shiftKey: true })), true);
  assert.equal(handler(ev({ code: 'Enter', shiftKey: true })), false);
  assert.equal(handler(ev({ code: 'Enter' })), true);
  assert.equal(handler(ev({ code: 'KeyV', ctrlKey: true })), false);
  assert.deepEqual(sent, [UNDO_SEQ, UNDO_SEQ, NEWLINE_SEQ]);
  const apple = createTerminalKeyHandler({ sendStdin: () => {}, isApple: true });
  assert.equal(apple(ev({ code: 'KeyV', ctrlKey: true })), true, 'Apple Ctrl+V stays a raw byte for Claude image paste');
});

test('S-21 & S-22: SysTerm key handler preserves Ctrl+Z/Shift+Enter, selection_error never prints to stdout, and xterm defaults match legacy', () => {
  const sysNonApple = createSysTerminalKeyHandler({ isApple: false });
  const ev = (extra) => ({ type: 'keydown', preventDefault() { this.prevented = true; }, ...extra });
  assert.equal(sysNonApple(ev({ code: 'KeyZ', ctrlKey: true })), true, 'Ctrl+Z stays native job control');
  assert.equal(sysNonApple(ev({ code: 'KeyZ', metaKey: true })), true);
  assert.equal(sysNonApple(ev({ code: 'Enter', shiftKey: true })), true, 'Shift+Enter passes through');
  assert.equal(sysNonApple(ev({ code: 'KeyV', ctrlKey: true })), false, 'non-Apple bare Ctrl+V falls through to browser paste');
  const sysApple = createSysTerminalKeyHandler({ isApple: true });
  assert.equal(sysApple(ev({ code: 'KeyV', ctrlKey: true })), true);

  const selectionErrors = [];
  const stdoutChunks = [];
  const { session, sockets } = reconnectingSession({
    channel: 'sys',
    onSelectionError: (msg) => selectionErrors.push(msg),
    onData: (chunk) => stdoutChunks.push(chunk),
  });
  session.connect({ passive: false, explicitGesture: true });
  sockets[0].open();
  sockets[0].onmessage({ data: '["selection_error","cannot select"]' });
  assert.deepEqual(selectionErrors, ['cannot select']);
  assert.deepEqual(stdoutChunks, [], 'selection_error must not be written to terminal stdout');

  const capturedOpts = [];
  class FakeTerminal {
    constructor(opts) { capturedOpts.push(opts); }
    open() {}
    write() {}
    dispose() {}
    onData() { return { dispose() {} }; }
    onResize() { return { dispose() {} }; }
  }
  const doc = createFakeDocument();
  const host = doc.createElement('div');
  const mounted = mountXtermTerminal({ container: host, TerminalCtor: FakeTerminal });
  assert.equal(capturedOpts[0].fontSize, 11);
  assert.equal(capturedOpts[0].fontFamily, DEFAULT_XTERM_OPTIONS.fontFamily);
  assert.match(capturedOpts[0].fontFamily, /^'Sarasa Term SC', /);
  assert.equal(capturedOpts[0].cursorBlink, true);
  assert.equal(capturedOpts[0].customGlyphs, true);
  assert.equal(capturedOpts[0].rescaleOverlappingGlyphs, true);
  assert.equal(capturedOpts[0].scrollback, 0);
  assert.equal(capturedOpts[0].allowProposedApi, true);
  assert.deepEqual(capturedOpts[0].theme, { background: '#1e1e1e', foreground: '#ddd' });
  mounted.dispose();

  const factoryArgs = [];
  const tvHost = doc.createElement('div');
  const tv = mountTerminalView({
    container: tvHost,
    session,
    document: doc,
    xtermFactory: (opts) => {
      factoryArgs.push(opts);
      return { write() {}, dispose() {}, term: { cols: 80, rows: 24, reset() {} } };
    },
  });
  assert.deepEqual(factoryArgs[0].options, DEFAULT_XTERM_OPTIONS);
  tv.dispose();

  // Low-DPI window (dpr = 1) bumps mountTerminalView fontSize to 12.
  const lowDpiDoc = createFakeDocument();
  lowDpiDoc.defaultView = { devicePixelRatio: 1 };
  const lowTvHost = lowDpiDoc.createElement('div');
  const lowFactoryArgs = [];
  const lowTv = mountTerminalView({
    container: lowTvHost,
    session,
    document: lowDpiDoc,
    xtermFactory: (opts) => {
      lowFactoryArgs.push(opts);
      return { write() {}, dispose() {}, term: { cols: 80, rows: 24, reset() {} } };
    },
  });
  assert.equal(lowFactoryArgs[0].options.fontSize, 12);
  assert.equal(lowFactoryArgs[0].options.rescaleOverlappingGlyphs, true);
  assert.equal(lowFactoryArgs[0].options.customGlyphs, true);
  lowTv.dispose();
  session.disconnect();
});

test('wheel scroller accumulates pixels into capped SGR wheel reports per flush window', () => {
  const timers = createFakeTimers();
  const sent = [];
  const scroller = createWheelScroller({ send: (s) => sent.push(s), setTimer: timers.setTimeout, clearTimer: timers.clearTimeout });
  scroller.wheel({ deltaY: 4 });
  assert.equal(sent.length, 0, '4px * 0.2 < 1 line');
  scroller.wheel({ deltaY: 6 });
  assert.equal(sent[0], '\x1b[<65;40;12M'.repeat(2));
  scroller.wheel({ deltaY: -1000 });
  timers.advance(50);
  assert.equal(sent[1], '\x1b[<64;40;12M'.repeat(30), 'capped per flush');
});

test('key bar: tap sends on pointerup, slop cancels, arrows repeat on hold, modifiers cycle', () => {
  const doc = createFakeDocument();
  const host = doc.createElement('div');
  doc.body.appendChild(host);
  const timers = createFakeTimers();
  const sent = [];
  const mods = createModifierState();
  const bar = mountKeyBar({
    container: host, document: doc, modifiers: mods, sendStdin: (d) => sent.push(d),
    setTimer: timers.setTimeout, clearTimer: timers.clearTimeout,
    setRepeat: timers.setInterval, clearRepeat: timers.clearInterval,
    onToggleReadMode: () => sent.push('read'),
  });
  const key = (k) => host.querySelector(`[data-k="${k}"]`);
  key('esc').dispatch('pointerdown', { clientX: 0, clientY: 0 });
  key('esc').dispatch('pointerup');
  assert.deepEqual(sent, ['\x1b']);
  key('tab').dispatch('pointerdown', { clientX: 0, clientY: 0 });
  key('tab').dispatch('pointermove', { clientX: 30, clientY: 0 });
  key('tab').dispatch('pointerup');
  assert.deepEqual(sent, ['\x1b'], 'horizontal scroll of the bar is not a key press');
  key('up').dispatch('pointerdown', { clientX: 0, clientY: 0 });
  timers.advance(449);
  assert.equal(sent.length, 1);
  timers.advance(1 + 80 * 3);
  key('up').dispatch('pointerup');
  assert.deepEqual(sent.slice(1), ['\x1b[A', '\x1b[A', '\x1b[A', '\x1b[A'], 'no extra send on release after repeat');
  key('ctrl').dispatch('pointerdown', { clientX: 0, clientY: 0 });
  key('ctrl').dispatch('pointerup');
  assert.equal(key('ctrl').classList.contains('is-armed'), true);
  key('left').dispatch('pointerdown', { clientX: 0, clientY: 0 });
  key('left').dispatch('pointerup');
  assert.equal(sent.at(-1), '\x1b[1;5D');
  assert.equal(key('ctrl').classList.contains('is-armed'), false);
  host.querySelector('[data-action="read-mode"]').dispatch('click');
  assert.equal(sent.at(-1), 'read');
  bar.dispose();
  assert.equal(host.children.length, 0);
});

test('paste controller: text via paste frame, paste_local fallback, image upload, field guard', async () => {
  const frames = [];
  const local = [];
  const notes = [];
  const requests = [];
  const api = {
    async requestJson(path, init) {
      requests.push([path, init.headers['Content-Type'], init.body]);
      return { ok: true, status: 200, data: { ok: true } };
    },
  };
  const paste = createPasteController({
    api,
    notify: (m) => notes.push(m),
    sendPaste: (target, text) => frames.push([target, text]),
    pasteLocally: (target, text) => local.push([target, text]),
  });
  paste.pasteText('line1\nline2');
  assert.deepEqual(frames, [['main', 'line1\nline2']]);
  paste.onPasteLocal('main');
  paste.onPasteLocal('main');
  assert.deepEqual(local, [['main', 'line1\nline2']], 'pending text is used once');

  const blob = { size: 2048, type: 'image/png' };
  const imageEvent = {
    target: { nodeType: 1, tagName: 'DIV' },
    clipboardData: { items: [{ kind: 'file', type: 'image/png', getAsFile: () => blob }], getData: () => 'x' },
    preventDefault() { this.prevented = true; },
    stopPropagation() {},
  };
  assert.equal(paste.handlePasteEvent(imageEvent), true);
  await tick();
  assert.deepEqual(requests, [['/api/paste/image', 'image/png', blob]]);
  assert.equal(notes.at(-1), '图片已送达 Claude');

  const input = { nodeType: 1, tagName: 'INPUT' };
  assert.equal(pasteBelongsToField(input), true);
  assert.equal(paste.handlePasteEvent({ target: input, clipboardData: { items: [], getData: () => 'x' } }), false);
  assert.equal(frames.length, 1, 'pastes into other fields are not stolen');

  const failing = createPasteController({
    api: { requestJson: async () => ({ ok: false, status: 413, data: { error: 'too_large' } }) },
    notify: (m) => notes.push(m),
    sendPaste: () => {},
  });
  await failing.sendImage(blob);
  assert.equal(notes.at(-1), '发送失败：too_large');
  await failing.pasteFromClipboard(undefined);
  assert.equal(notes.at(-1), '此浏览器不支持读取剪贴板');
});

test('tmux poller: change-only publish, transient failure keeps list, two no-tmux answers stop polling', async () => {
  const timers = createFakeTimers();
  const answers = [];
  const lists = [];
  const poller = createTmuxPoller({
    fetchWindows: async () => answers.shift() ?? { ok: true, data: { ok: true, ws: [{ i: 0 }] } },
    onList: (l) => lists.push(l),
    setRepeat: timers.setInterval,
    clearRepeat: timers.clearInterval,
  });
  answers.push({ ok: true, data: { ok: true, ws: [{ i: 0 }] } });
  poller.kick();
  await tick();
  assert.equal(poller.polling, true);
  assert.deepEqual(lists, [[{ i: 0 }]]);
  answers.push({ ok: true, data: { ok: true, ws: [{ i: 0 }] } });
  timers.advance(4000);
  await tick();
  assert.equal(lists.length, 1, 'unchanged list is not republished');
  answers.push({ ok: false, status: 0, data: null });
  timers.advance(4000);
  await tick();
  assert.equal(lists.length, 1, 'network failure does not clear the strip');
  answers.push({ ok: true, data: { ok: false } }, { ok: true, data: { ok: false } });
  timers.advance(4000);
  await tick();
  timers.advance(4000);
  await tick();
  assert.equal(poller.polling, false, 'stops after two definite no-tmux answers');
  assert.deepEqual(lists.at(-1), []);
  poller.focusKick();
  await tick();
  assert.equal(poller.polling, true, 'window focus re-probes a stopped poller');
  poller.dispose();
  assert.equal(poller.polling, false);
});

test('fallback terminal view reassembles an OSC 52 sequence split across frames', async () => {
  const doc = createFakeDocument();
  const host = doc.createElement('div');
  const copied = [];
  const view = mountTerminalView({
    container: host,
    document: doc,
    session: { connect() {}, state: { status: 'open' } },
    clipboardWriter: async (text) => { copied.push(text); },
    showToolbar: false,
  });
  const payload = Buffer.from('copied text').toString('base64');
  view.writeOutput(`before\x1b]52;c;${payload.slice(0, 5)}`);
  assert.deepEqual(copied, []);
  view.writeOutput(`${payload.slice(5)}\x07after`);
  await tick();
  assert.deepEqual(copied, ['copied text']);
  assert.equal(view.elements.preOutput.textContent, 'beforeafter');
  view.dispose();
});

test('OSC 52 clipboard ignores a rejection that arrives after a newer copy and retries only once', async () => {
  const doc = new EventTarget();
  const writes = [];
  let rejectOld;
  const clipboard = createOsc52Clipboard({
    document: doc,
    writeText(text) {
      writes.push(text);
      if (text === 'old') return new Promise((_resolve, reject) => { rejectOld = reject; });
      if (text === 'denied') throw new Error('Clipboard denied');
    },
  });
  clipboard.copy('old');
  clipboard.copy('new');
  rejectOld(new Error('Stale denial'));
  await tick();
  doc.dispatchEvent(new Event('pointerdown'));
  assert.deepEqual(writes, ['old', 'new']);
  assert.equal(clipboard.lastError, null);

  clipboard.copy('denied');
  doc.dispatchEvent(new Event('keydown'));
  doc.dispatchEvent(new Event('pointerdown'));
  assert.deepEqual(writes, ['old', 'new', 'denied', 'denied']);
  assert.equal(clipboard.lastError, 'Clipboard denied');
  clipboard.copy('denied');
  clipboard.dispose();
  doc.dispatchEvent(new Event('keydown'));
  assert.deepEqual(writes, ['old', 'new', 'denied', 'denied', 'denied']);
});

import { openTerminalLink, termFileRequest, webPreviewable } from '../terminal/links.js';

test('terminal link classification follows the legacy path/uri/url split', () => {
  assert.deepEqual(termFileRequest('src/app.js:42'), { path: 'src/app.js:42' });
  assert.deepEqual(termFileRequest('README.md:3:7'), { path: 'README.md:3:7' });
  assert.deepEqual(termFileRequest('/tmp/notes.txt'), { path: '/tmp/notes.txt' });
  assert.deepEqual(termFileRequest('file:///tmp/a.pdf'), { uri: 'file:///tmp/a.pdf' });
  assert.deepEqual(termFileRequest('https://example.test/paper.pdf'), { url: 'https://example.test/paper.pdf' });
  assert.equal(termFileRequest('https://example.test/page'), null);
  assert.equal(termFileRequest('javascript:alert(1)'), null);
  assert.equal(webPreviewable('https://example.test/a/b.png?x=1'), true);
  assert.equal(webPreviewable('https://example.test/book.epub'), false);
  assert.equal(webPreviewable('ftp://example.test/a.pdf'), false);
});

test('openTerminalLink resolves files to the preview, surfaces misses, and yields to newer gestures', async () => {
  const posts = [];
  const opened = [];
  const notes = [];
  const web = [];
  const api = {
    async postJson(path, body) {
      posts.push([path, body]);
      if (body.path === 'gone.py:1') return { ok: false, status: 404, data: { detail: 'No such file' } };
      if (body.url) return { ok: false, status: 415, data: { detail: 'HTML page' } };
      return { ok: true, status: 200, data: { rel: 'src/app.js', name: 'app.js' } };
    },
  };
  const deps = { api, notify: (m) => notes.push(m), onOpenPreview: (t, n) => opened.push([t, n]), openWeb: (u) => { web.push(u); return /^https?:/.test(u); } };
  assert.deepEqual(await openTerminalLink('src/app.js:42', deps), { action: 'preview', target: 'src/app.js' });
  assert.deepEqual(opened, [['src/app.js', 'app.js']]);
  assert.deepEqual(await openTerminalLink('gone.py:1', deps), { action: 'missing' });
  assert.equal(notes.at(-1), 'No such file');
  assert.deepEqual(await openTerminalLink('https://example.test/page', deps), { action: 'external' });
  assert.equal(posts.length, 2, 'non-previewable web links never hit the server');
  assert.deepEqual(await openTerminalLink('https://example.test/x.pdf', deps), { action: 'external' });
  assert.equal(notes.at(-1), 'HTML page，已按网页打开');
  let current = true;
  const pending = openTerminalLink('src/app.js:1', { ...deps, isCurrent: () => current });
  current = false;
  assert.deepEqual(await pending, { action: 'superseded' });
  assert.equal(opened.length, 1);
});

import fs from 'node:fs';
import vm from 'node:vm';
import { createMathExtractor, createMathPreview, readTerminalSnapshot, renderedForm } from '../terminal/math-preview.js';

function loadVendoredMath() {
  const dist = new URL('../vendor/dist/', import.meta.url);
  const ctx = vm.createContext({ console, setTimeout, clearTimeout, URL, atob, btoa, TextDecoder, TextEncoder });
  ctx.globalThis = ctx;
  ctx.window = ctx;
  ctx.self = ctx;
  for (const name of ['markdown-it.min.js', 'mathsplit.min.js']) {
    const file = new URL(name, dist);
    if (!fs.existsSync(file)) return null;
    vm.runInContext(fs.readFileSync(file, 'utf8'), ctx);
  }
  return ctx;
}

test('terminal math extraction: real delimiters only, currency and code ignored, session source preferred', (t) => {
  const ctx = loadVendoredMath();
  if (!ctx) { t.skip('vendor/dist not synced'); return; }
  const ex = createMathExtractor({ markdownIt: ctx.markdownit, mathSplit: ctx.MathSplit });
  const screen = 'Cost is $5 and $10 today.\nEnergy $E=mc^2$ and `$not$` code.\n$$\\int_0^1 x\\,dx$$\n';
  const items = ex.extract(screen, false).items;
  assert.deepEqual(items.map((i) => [i.tex, i.display]), [['E=mc^2', false], ['\\int_0^1 x\\,dx', true]]);
  assert.equal(ex.extract('50% done', false).items.length, 0);
  assert.equal(ex.extract('x^2 + y^2', true).items[0].display, true, 'bare selected TeX is typeset');
  assert.equal(ex.extract('x^2 $ broken', true).items.length, 0, 'partial delimiters are never completed');
  // Screen lost the backslashes; the session source restores them.
  const source = ['The ratio $\\frac{a}{b}$ holds and \\(x\\) too.'];
  const shown = renderedForm(source[0]);
  const collected = ex.collect({ text: shown, selected: false, sources: source });
  assert.equal(collected.fromSource, 2);
  assert.equal(collected.items[0].tex, '\\frac{a}{b}');
  assert.deepEqual(ex.collect({ text: 'nothing', selected: false, sources: null }).items, []);
  assert.equal(createMathExtractor({}).extract('$x$').error, '公式解析组件未加载');
});

test('math preview modal paints from snapshot, waits for session source, typesets and closes on Escape', async () => {
  const ctx = loadVendoredMath();
  if (!ctx) return;
  const doc = createFakeDocument();
  const typeset = [];
  let resolveSource;
  const preview = createMathPreview({
    document: doc,
    extractor: createMathExtractor({ markdownIt: ctx.markdownit, mathSplit: ctx.MathSplit }),
    read: () => ({ text: 'see $a+b$ here', selected: false, truncated: false }),
    source: () => new Promise((r) => { resolveSource = r; }),
    typeset: (tex, display, target) => { typeset.push([tex, display]); target.textContent = tex; },
    copy: async () => {},
    setTimer: () => 0,
  });
  preview.open();
  assert.equal(preview.isOpen, true);
  assert.match(doc.querySelector('.ws-math-title').textContent, /读取中/);
  await tick();
  resolveSource(null);
  await tick();
  await tick();
  assert.match(doc.querySelector('.ws-math-title').textContent, /0 行间 \/ 1 行内/);
  assert.deepEqual(typeset, [['a+b', false]]);
  doc.dispatch('keydown', { key: 'Escape', stopImmediatePropagation() {} });
  assert.equal(preview.isOpen, false);
  assert.equal(doc.querySelector('#ws-math-preview'), null);
});

test('terminal snapshot prefers selection, then a fresh copy, then the screen with wrapped lines joined', () => {
  const lines = [{ text: 'abc', wrapped: false }, { text: 'def', wrapped: true }, { text: 'ghi', wrapped: false }];
  const term = {
    rows: 3,
    hasSelection: () => false,
    buffer: { active: { viewportY: 0, length: 3, getLine: (y) => lines[y] && { isWrapped: lines[y].wrapped, translateToString: () => lines[y].text } } },
  };
  assert.deepEqual(readTerminalSnapshot(term, null), { text: 'abcdef\nghi\n', selected: false, truncated: false });
  assert.deepEqual(readTerminalSnapshot(term, 'copied'), { text: 'copied', selected: true, truncated: false });
  assert.deepEqual(readTerminalSnapshot({ ...term, hasSelection: () => true, getSelection: () => 'sel' }, 'x'), { text: 'sel', selected: true, truncated: false });
});

import { createSizeFlipGuard, healSplitBase } from '../terminal/fit-guard.js';

test('healSplitBase repairs viewportY !== baseY via scrollToBottom or rows+1/rows bounce', () => {
  const okTerm = { buffer: { active: { viewportY: 0, baseY: 0 } }, cols: 80, rows: 24 };
  assert.equal(healSplitBase(okTerm), 'ok');

  const scrollTerm = {
    buffer: { active: { viewportY: 0, baseY: 1 } },
    cols: 80,
    rows: 24,
    scrollToBottom() { this.buffer.active.viewportY = this.buffer.active.baseY; },
  };
  assert.equal(healSplitBase(scrollTerm), 'scrolled');

  const resizes = [];
  const sentSizes = [];
  const stuckTerm = {
    buffer: { active: { viewportY: 0, baseY: 1 } },
    cols: 80,
    rows: 24,
    scrollToBottom() {},
    resize(cols, rows) { resizes.push([cols, rows]); },
  };
  assert.equal(healSplitBase(stuckTerm, (r, c) => sentSizes.push([r, c])), 'bounced');
  assert.deepEqual(resizes, [[80, 25], [80, 24]]);
  assert.deepEqual(sentSizes, [[25, 80], [24, 80]]);
});

test('createSizeFlipGuard latches on 4 alternating oscillations inside 3 s and resets explicitly', () => {
  let t = 1000;
  const guard = createSizeFlipGuard({ now: () => t });
  assert.equal(guard.shouldBlock('75x294', '75x292'), false);
  t += 100;
  assert.equal(guard.shouldBlock('75x292', '75x294'), false);
  t += 100;
  assert.equal(guard.shouldBlock('75x294', '75x292'), false);
  t += 100;
  assert.equal(guard.shouldBlock('75x292', '75x294'), true, '4th flip to larger area is blocked');
  assert.equal(guard.held, true);
  assert.equal(guard.shouldBlock('75x292', '75x294'), true);
  guard.reset();
  assert.equal(guard.held, false);
  assert.equal(guard.shouldBlock('75x292', '75x294'), false);
});

import { attachVisualViewport } from '../terminal/fit-guard.js';

test('attachVisualViewport updates --vtop/--vvh/--kb and detects keyboard toggle', () => {
  const doc = createFakeDocument();
  const win = createFakeWindow({ document: doc });
  win.innerHeight = 800;
  const vvListeners = new Map();
  win.visualViewport = {
    scale: 1,
    offsetTop: 0,
    height: 800,
    addEventListener(type, fn) { vvListeners.set(type, fn); },
    removeEventListener(type) { vvListeners.delete(type); },
  };
  const toggles = [];
  const off = attachVisualViewport({
    window: win,
    document: doc,
    onKeyboardToggle: (up) => toggles.push(up),
    setTimer: () => 1,
    clearTimer: () => {},
  });
  assert.equal(doc.documentElement.style.getPropertyValue('--kb'), '0px');
  assert.equal(doc.documentElement.style.getPropertyValue('--vvh'), '800px');
  win.visualViewport.height = 480;
  vvListeners.get('resize')();
  assert.equal(doc.documentElement.style.getPropertyValue('--kb'), '320px');
  assert.equal(doc.documentElement.style.getPropertyValue('--vvh'), '480px');
  assert.deepEqual(toggles, [true]);
  win.visualViewport.height = 800;
  vvListeners.get('resize')();
  assert.deepEqual(toggles, [true, false]);
  off();
  assert.equal(vvListeners.size, 0);
});

import { createTerminalSelection, selBarTop } from '../terminal/selection.js';

test('touch selection mode computes rects from cells (WebGL safe), clamps action bar, and copies text', async () => {
  assert.equal(selBarTop(10, 30, 34, 0, 200), 38, 'too close to top flips below selection');
  assert.equal(selBarTop(10, 190, 34, 0, 200), 160, 'bottom clamp keeps bar inside host');

  const doc = createFakeDocument();
  const win = createFakeWindow({ document: doc });
  const host = doc.createElement('div');
  const screen = doc.createElement('div');
  screen.className = 'xterm-screen';
  screen.getBoundingClientRect = () => ({ left: 0, top: 0, width: 800, height: 240, right: 800, bottom: 240 });
  host.appendChild(screen);
  doc.body.appendChild(host);

  let selectedRange = null;
  let cleared = 0;
  const term = {
    cols: 80,
    rows: 24,
    buffer: { active: { viewportY: 0 } },
    selectLines(a, b) { selectedRange = { start: { x: 0, y: a }, end: { x: 80, y: b } }; },
    select(col, row, len) { selectedRange = { start: { x: col, y: row }, end: { x: col + len, y: row } }; },
    getSelectionPosition: () => selectedRange,
    getSelection: () => 'hello world',
    clearSelection() { cleared++; selectedRange = null; },
  };
  const notes = [];
  const copied = [];
  const sel = createTerminalSelection({
    document: doc,
    window: win,
    getTerminal: () => term,
    getHost: () => host,
    notify: (m) => notes.push(m),
    writeClip: async (text) => { copied.push(text); return true; },
    raf: (fn) => fn(),
  });
  assert.equal(sel.enter(25, 'main'), true);
  assert.equal(sel.active, true);
  assert.equal(host.classList.contains('term-selecting'), true);
  assert.equal(doc.querySelectorAll('.ws-sel-handle').length, 2);
  const copyBtn = doc.querySelector('[data-sel-action="copy"]');
  assert.ok(copyBtn, 'copy button mounted');
  assert.equal(sel.extendTo(150, 35, 'main'), true);
  await sel.doCopy();
  assert.deepEqual(copied, ['hello world']);
  assert.equal(notes.at(-1), '已复制 11 个字符');
  assert.equal(sel.active, false);
  assert.equal(cleared >= 1, true);
  assert.equal(doc.querySelectorAll('.ws-sel-handle').length, 0);
});


test('xterm defaults to tmux-owned scrollback, and only the fallback shows a composer', () => {
  const doc = createFakeDocument();
  const container = doc.register('terminal');
  class Terminal {
    constructor(options) { this.options = options; }
    open() {}
    write() {}
    dispose() {}
  }
  const mount = (options) => mountXtermTerminal({ container, TerminalCtor: Terminal, options });
  const primary = mount();
  const override = mount({ scrollback: 42 });
  assert.equal(primary.term.options.scrollback, 0);
  assert.equal(override.term.options.scrollback, 42);
  primary.dispose();
  override.dispose();
  const session = { state: {}, connect() {} };
  const live = mountTerminalView({ container, session, xtermFactory: ({ container }) => mountXtermTerminal({ container, TerminalCtor: Terminal }) });
  assert.equal(live.elements.composerForm.hidden, true);
  live.dispose();
  const fallback = mountTerminalView({ container, session });
  assert.equal(fallback.elements.composerForm.hidden, false);
  fallback.dispose();
});

test('S-23: scheduleReconnect and resume re-evaluate dynamic shouldConnectPassive before dialing', () => {
  let passiveNow = false;
  const { session, sockets, timers } = reconnectingSession({
    shouldConnectPassive: () => passiveNow,
  });
  // Initial connect is active on term pane.
  assert.equal(session.connect({ passive: false }).ok, true);
  assert.equal(sockets[0].url, '/ws');
  sockets[0].open();

  // User switches to a non-terminal pane on a narrow viewport (or receives SW passive push), then WS drops.
  passiveNow = true;
  sockets[0].serverClose(1006);
  timers.advance(250);
  assert.equal(sockets.length, 2);
  assert.equal(sockets[1].url, '/ws?passive=1', 'scheduled reconnect re-evaluates shouldConnectPassive -> passive');
  sockets[1].open();

  // Explicit active reclaim clears passive mode again.
  passiveNow = false;
  sockets[1].serverClose(4409);
  assert.equal(session.connect({ passive: false, explicitGesture: true }).ok, true);
  assert.equal(sockets[2].url, '/ws');
  sockets[2].open();

  // Visibility resume while passiveNow flips true also dials passive instead of stealing active lease.
  passiveNow = true;
  session.disconnect();
  assert.equal(session.resume(), true);
  assert.equal(sockets[3].url, '/ws?passive=1');
});

test('mountTerminalView coalesces same-turn writes, skips healSplitBase during DEC 2026 sync, and exposes rendererInfo', async () => {
  const doc = createFakeDocument();
  const rafQueue = [];
  let nextRafId = 1;
  doc.defaultView = {
    devicePixelRatio: 1,
    requestAnimationFrame(fn) {
      const id = nextRafId++;
      rafQueue.push({ id, fn });
      return id;
    },
    cancelAnimationFrame(id) {
      const idx = rafQueue.findIndex((item) => item.id === id);
      if (idx >= 0) rafQueue.splice(idx, 1);
    },
  };
  const host = doc.createElement('div');
  const session = { state: { status: 'open' }, connect() {} };
  const writes = [];
  const callbacks = [];
  let writeParsedCb = null;
  let scrollCalls = 0;
  const fakeTerm = {
    cols: 80,
    rows: 24,
    modes: { synchronizedOutputMode: true },
    buffer: { active: { viewportY: 0, baseY: 2 } },
    parser: { registerOscHandler() { return { dispose() {} }; } },
    onWriteParsed(fn) { writeParsedCb = fn; return { dispose() { writeParsedCb = null; } }; },
    scrollToBottom() { scrollCalls += 1; this.buffer.active.viewportY = this.buffer.active.baseY; },
    reset() {},
  };
  const view = mountTerminalView({
    container: host,
    session,
    document: doc,
    xtermFactory: () => ({
      term: fakeTerm,
      write(data, cb) { writes.push(data); callbacks.push(cb); },
      dumpText() { return writes.join(''); },
      getRendererInfo() { return { renderer: 'webgl2', glRenderer: 'Apple M2', softwareRenderer: false, fontSize: 12 }; },
      dispose() {},
    }),
  });

  // Burst writes in one turn coalesce into a single xtermHandle.write with no per-chunk callback.
  view.writeOutput('\x1b[?2026hpart1-');
  view.writeOutput('part2-');
  view.writeOutput('part3\x1b[?2026l');
  assert.equal(writes.length, 0, 'queued until microtask flush');
  await new Promise((r) => queueMicrotask(r));
  assert.deepEqual(writes, ['\x1b[?2026hpart1-part2-part3\x1b[?2026l']);
  assert.deepEqual(callbacks, [undefined]);

  // While synchronizedOutputMode is active, onWriteParsed must NOT run healSplitBase.
  writeParsedCb?.();
  assert.equal(rafQueue.length, 0);
  assert.equal(scrollCalls, 0);

  // Once synchronizedOutputMode closes, multiple onWriteParsed ticks coalesce into ONE rAF heal.
  fakeTerm.modes.synchronizedOutputMode = false;
  writeParsedCb?.();
  writeParsedCb?.();
  assert.equal(rafQueue.length, 1);
  rafQueue.shift().fn();
  assert.equal(scrollCalls, 1);

  // dumpText synchronously flushes any pending microtask chunk first.
  view.writeOutput('tail');
  assert.equal(view.dumpText(), '\x1b[?2026hpart1-part2-part3\x1b[?2026ltail');
  assert.deepEqual(view.rendererInfo(), { renderer: 'webgl2', glRenderer: 'Apple M2', softwareRenderer: false, fontSize: 12 });

  view.dispose();
  assert.equal(writeParsedCb, null);

  // Verify mountXtermTerminal getRendererInfo detects software WebGL (SwiftShader) and DOM fallback.
  let ctxLossCb = null;
  const softCanvas = {
    width: 400,
    height: 300,
    style: { width: '400px', height: '300px' },
    clientWidth: 400,
    clientHeight: 300,
    getContext() {
      return {
        RENDERER: 0x1F01,
        getExtension() { return { UNMASKED_RENDERER_WEBGL: 0x9246 }; },
        getParameter(k) { return k === 0x9246 ? 'Google SwiftShader' : 'WebKit WebGL'; },
      };
    },
  };
  const softHost = {
    ownerDocument: { defaultView: { devicePixelRatio: 1 } },
    querySelector(sel) { return sel.includes(':not(.xterm-link-layer)') ? softCanvas : null; },
  };
  const mounted = mountXtermTerminal({
    container: softHost,
    TerminalCtor: class { constructor(o) { this.options = o; this.modes = { synchronizedOutputMode: false }; } open() {} loadAddon() {} dispose() {} },
    WebglAddonCtor: class { onContextLoss(cb) { ctxLossCb = cb; return { dispose() {} }; } dispose() {} },
  });
  assert.equal(mounted.getRendererInfo().renderer, 'webgl2');
  assert.equal(mounted.getRendererInfo().glRenderer, 'Google SwiftShader');
  assert.equal(mounted.getRendererInfo().softwareRenderer, true);
  ctxLossCb?.();
  assert.equal(mounted.getRendererInfo().renderer, 'dom');
  assert.equal(mounted.getRendererInfo().softwareRenderer, false);
  mounted.dispose();
});

