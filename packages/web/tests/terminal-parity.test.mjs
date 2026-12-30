import assert from 'node:assert/strict';
import { test } from 'node:test';
import { decodeServerFrame, encodePaste, encodeResize, encodeSelectionRelease, encodeStdin } from '../terminal/wire.js';
import { attachTerminalLifecycle, createTerminalSession } from '../terminal/session.js';
import {
  KEY_SEQUENCES, NEWLINE_SEQ, UNDO_SEQ,
  attachTouchScroll, createModifierState, createSysTerminalKeyHandler, createTerminalKeyHandler, createWheelScroller, mountKeyBar,
} from '../terminal/input-layer.js';
import { createPasteController, pasteBelongsToField } from '../terminal/paste.js';
import { createTmuxPoller } from '../terminal/tmux-poller.js';
import { createTerminalControls } from '../terminal/controls.js';
import { createOsc52Clipboard } from '../terminal/input.js';
import { DEFAULT_XTERM_OPTIONS, mountXtermTerminal } from '../shared/render.js';
import { mountTerminalView } from '../views/terminal-view.js';
import { createFakeDocument, createFakeEventSource, createFakeTimers, createFakeWebSocket, createFakeWindow, findAll, tick } from './helpers/fake-dom.mjs';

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

test('wheel scroller emits SGR 66/67 for horizontal deltaX and Shift+wheel, gated by canScrollX', () => {
  const timers = createFakeTimers();
  const sent = [];
  let allowX = true;
  const scroller = createWheelScroller({
    send: (s) => sent.push(s),
    cellAt: (x, y) => ({ col: Math.floor(x / 10), row: Math.floor(y / 10) }),
    canScrollX: () => allowX,
    setTimer: timers.setTimeout,
    clearTimer: timers.clearTimeout,
  });
  // Positive deltaX scrolls right (button 67); negative deltaX scrolls left (button 66).
  scroller.wheel({ deltaX: 15, deltaY: 2, clientX: 55, clientY: 105 });
  assert.equal(sent[0], '\x1b[<67;6;11M'.repeat(3));
  scroller.wheel({ deltaX: -10, deltaY: 0, clientX: 55, clientY: 105 });
  timers.advance(50);
  assert.equal(sent[1], '\x1b[<66;6;11M'.repeat(2));
  // Shift+vertical wheel maps to horizontal wheel at pointer cell.
  scroller.wheel({ deltaX: 0, deltaY: 10, shiftKey: true, clientX: 25, clientY: 85 });
  timers.advance(50);
  assert.equal(sent[2], '\x1b[<67;3;9M'.repeat(2));
  // Guard prevents sending SGR 66/67 to raw non-mouse shells.
  allowX = false;
  scroller.wheel({ deltaX: 20, deltaY: 0, clientX: 55, clientY: 105 });
  timers.advance(50);
  assert.equal(sent.length, 3, 'canScrollX=false suppresses SGR 66/67');
});

test('touch horizontal drag emits SGR 66/67 anchored at touch-start cell without focusing or hijacking selection', () => {
  const doc = createFakeDocument();
  const host = doc.createElement('div');
  const timers = createFakeTimers();
  const sent = [];
  let taps = 0;
  let allowX = true;
  const scroller = createWheelScroller({
    send: (s) => sent.push(s),
    cellAt: (x, y) => ({ col: Math.floor(x / 10), row: Math.floor(y / 10) }),
    canScrollX: () => allowX,
    setTimer: timers.setTimeout,
    clearTimer: timers.clearTimeout,
  });
  const dispose = attachTouchScroll(host, scroller, {
    onTap: () => { taps += 1; },
    setTimer: timers.setTimeout,
    clearTimer: timers.clearTimeout,
    now: () => timers.now,
  });
  const pt = (x, y) => ({ identifier: 1, clientX: x, clientY: y, target: host });
  const dispatch = (type, x, y) => {
    const p = pt(x, y);
    return host.dispatch(type, { touches: type === 'touchend' ? [] : [p], changedTouches: [p], target: host });
  };

  // Drag finger left (x: 100 -> 75, dx = -25 => 5 ticks right = SGR 67) while drifting down by 2 rows (y: 115 -> 135).
  // Coordinates MUST remain anchored at the touch-start cell (col 11, row 12).
  dispatch('touchstart', 100, 115);
  const moveEv = dispatch('touchmove', 75, 120);
  assert.equal(moveEv.defaultPrevented, true, 'horizontal table drag prevents browser default');
  assert.equal(sent[0], '\x1b[<67;11;12M'.repeat(5));
  dispatch('touchmove', 50, 138);
  timers.advance(50);
  assert.equal(sent[1], '\x1b[<67;11;12M'.repeat(5), 'vertical finger drift keeps touch-start table row');
  // Reverse drag right (x: 50 -> 70, dx = +20 => 4 ticks left = SGR 66) still anchored at start cell.
  dispatch('touchmove', 70, 140);
  timers.advance(50);
  assert.equal(sent[2], '\x1b[<66;11;12M'.repeat(4));
  dispatch('touchend', 70, 140);
  assert.equal(taps, 0, 'horizontal drag release must not focus terminal / pop keyboard');

  // When mouse tracking is off (raw shell), horizontal drag is suppressed.
  allowX = false;
  dispatch('touchstart', 100, 115);
  const blockedEv = dispatch('touchmove', 60, 115);
  dispatch('touchend', 60, 115);
  timers.advance(50);
  assert.equal(blockedEv.defaultPrevented, false);
  assert.equal(sent.length, 3);
  dispose();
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

test('tmux poller SSE watch mode pushes instantly, pauses 4s poll while open, falls back & reconnects on fatal close, and stops cleanly', async () => {
  const timers = createFakeTimers();
  const sources = [];
  let fetchCount = 0;
  let wanted = true;
  const lists = [];
  const poller = createTmuxPoller({
    fetchWindows: async () => {
      fetchCount += 1;
      return { ok: true, data: { ok: true, ws: [{ i: 1, active: true, bell: false }] } };
    },
    onList: (l) => lists.push(l),
    isWanted: () => wanted,
    watchUrl: '/api/tmux/watch',
    watchFactory: (url) => {
      const es = createFakeEventSource(url);
      sources.push(es);
      return es;
    },
    setRepeat: timers.setInterval,
    clearRepeat: timers.clearInterval,
    setTimer: timers.setTimeout,
    clearTimer: timers.clearTimeout,
  });

  poller.kick();
  await tick();
  assert.equal(sources.length, 1);
  assert.equal(sources[0].url, '/api/tmux/watch');
  assert.equal(fetchCount, 1);

  // Opening SSE + pushing an update pauses the 4s fallback interval completely.
  sources[0].emit('open');
  assert.equal(poller.watching, true);
  sources[0].emit('message', {
    data: JSON.stringify({ type: 'windows', ok: true, ws: [{ i: 1, active: false, bell: true }] }),
  });
  assert.deepEqual(lists.at(-1), [{ i: 1, active: false, bell: true }]);
  timers.advance(12000);
  await tick();
  assert.equal(fetchCount, 1, 'no 4s HTTP polling while SSE is open');

  // ok:false over live SSE clears strip without tearing down SSE; subsequent ok:true restores immediately.
  sources[0].emit('message', { data: JSON.stringify({ type: 'windows', ok: false, ws: [] }) });
  assert.deepEqual(lists.at(-1), []);
  assert.equal(sources[0].closed, false);
  sources[0].emit('message', {
    data: JSON.stringify({ type: 'windows', ok: true, ws: [{ i: 2, active: true, bell: false }] }),
  });
  assert.deepEqual(lists.at(-1), [{ i: 2, active: true, bell: false }]);

  // Fatal SSE close (readyState=2 + error) falls back to 4s polling and schedules capped-doubling reconnect.
  sources[0].readyState = 2;
  sources[0].emit('error');
  assert.equal(poller.watching, false);
  assert.equal(poller.polling, true);
  timers.advance(1500);
  assert.equal(sources.length, 2, 'reconnects after 1500ms');
  sources[1].emit('open');
  assert.equal(poller.watching, true);

  // Hidden page closes SSE cleanly without spawning ghost reconnect or polling timers.
  wanted = false;
  poller.kick();
  assert.equal(sources[1].closed, true);
  assert.equal(poller.watching, false);
  assert.equal(poller.polling, false);
  timers.advance(20000);
  assert.equal(sources.length, 2, 'no reconnect while hidden');
  assert.equal(fetchCount, 1, 'no fallback poll while hidden');

  poller.dispose();
});

test('terminal controls wheel handler maps pointer coordinates into SGR cell coordinates', () => {
  const doc = createFakeDocument();
  const win = createFakeWindow({ document: doc });
  const host = doc.createElement('div');
  const screen = doc.createElement('div');
  screen.className = 'xterm-screen';
  screen.getBoundingClientRect = () => ({ left: 100, top: 50, width: 800, height: 240 });
  host.appendChild(screen);
  doc.body.appendChild(host);

  const sent = [];
  const controls = createTerminalControls({
    document: doc,
    window: win,
    api: { requestJson: async () => ({ ok: true, data: { ok: true } }) },
    sessions: Object.fromEntries(['main', 'sys'].map((ch) => [ch, { send: (frame) => { sent.push(frame); return true; } }])),
    getView: () => ({ size: () => ({ cols: 80, rows: 24 }), focus() {}, getInputTextareas: () => [] }),
  });
  controls.attachViewport('main', host);

  const handler = controls.wheelHandlerFor('main');
  // Pointer at x=300 (200px into 800px = col 20 -> 1-based col 21), y=170 (120px into 240px = row 12 -> 1-based row 13)
  handler({ deltaY: 10, deltaMode: 0, clientX: 300, clientY: 170, preventDefault() {} });
  assert.equal(sent.length, 1);
  assert.match(sent[0], /\\u001b\[<65;21;13M/);
  // A fallback-only terminal has no xterm screen or renderer geometry.
  const fallback = doc.createElement('div');
  fallback.getBoundingClientRect = () => ({ left: 100, top: 50, width: 800, height: 240 });
  doc.body.appendChild(fallback);
  controls.attachViewport('sys', fallback);
  controls.wheelHandlerFor('sys')({ deltaY: -10, deltaMode: 0, clientX: 900, clientY: 25, preventDefault() {} });
  assert.equal(sent.length, 2);
  assert.match(sent[1], /\\u001b\[<64;80;1M/);
  // Horizontal wheel sends SGR 67 on main (mouseTrackingMode active), and suppresses it when mouseTrackingMode === 'none'.
  let sysMode = 'none';
  const guardedControls = createTerminalControls({
    document: doc,
    window: win,
    api: { requestJson: async () => ({ ok: true, data: { ok: true } }) },
    sessions: Object.fromEntries(['main', 'sys'].map((ch) => [ch, { send: (frame) => { sent.push(frame); return true; } }])),
    getView: (ch) => ({
      size: () => ({ cols: 80, rows: 24 }),
      xterm: { modes: { mouseTrackingMode: ch === 'main' ? 'any' : sysMode } },
      focus() {},
      getInputTextareas: () => [],
    }),
  });
  guardedControls.attachViewport('main', host);
  guardedControls.attachViewport('sys', fallback);
  guardedControls.wheelHandlerFor('main')({ deltaX: 10, deltaY: 0, deltaMode: 0, clientX: 300, clientY: 170, preventDefault() {} });
  assert.equal(sent.length, 3);
  assert.match(sent[2], /\\u001b\[<67;21;13M/);
  guardedControls.wheelHandlerFor('sys')({ deltaX: 10, deltaY: 0, deltaMode: 0, clientX: 300, clientY: 170, preventDefault() {} });
  assert.equal(sent.length, 3, 'sys raw shell with mouseTrackingMode=none ignores horizontal SGR 67');
  sysMode = 'any';
  guardedControls.wheelHandlerFor('sys')({ deltaX: -10, deltaY: 0, deltaMode: 0, clientX: 300, clientY: 170, preventDefault() {} });
  assert.equal(sent.length, 4, 'sys with mouse tracking enabled forwards horizontal SGR 66');
  assert.match(sent[3], /\\u001b\[<66;21;13M/);
  guardedControls.dispose();
  controls.dispose();
});

test('terminal controls release native holds on target switch and blur, and retry a failed release only on reconnect', () => {
  const { doc, win, host, term } = selectionRig();
  term.modes = { mouseTrackingMode: 'any' };
  let connected = true;
  const frames = [];
  const sender = (ch) => ({
    send(frame) {
      if (!connected) return false;
      frames.push([ch, ...JSON.parse(frame)]);
      return true;
    },
  });
  const controls = createTerminalControls({
    document: doc, window: win, api: { requestJson: async () => ({ ok: true }) },
    sessions: { main: sender('main'), sys: sender('sys') }, getView: () => ({ xterm: term }), isSysOpen: () => true, getStatusRows: () => 2,
  });
  controls.attachViewport('main', host);
  controls.attachViewport('sys', host);
  const { selection } = controls;
  controls.setTarget('sys');
  selection.enter(235, 'sys');
  controls.setTarget('main');
  assert.deepEqual(frames.splice(0), [
    ['sys', 'stdin', '\x1b[<0;1;21M'], ['sys', 'stdin', '\x1b[<0;1;21m'], ['sys', 'selection_release'],
  ]);
  selection.enter(235);
  win.dispatch('blur');
  assert.equal(selection.active, false);
  assert.deepEqual(frames.splice(0), [['main', 'stdin', '\x1b[<0;1;21M'], ['main', 'stdin', '\x1b[<0;1;21m']]);

  selection.enter(235);
  connected = false;
  controls.sessionStateChanged('main', { status: 'closed' });
  assert.equal(selection.active, false);
  connected = true;
  controls.sessionStateChanged('sys', { status: 'open' });
  assert.deepEqual(frames, [['main', 'stdin', '\x1b[<0;1;21M']]);
  controls.sessionStateChanged('main', { status: 'open' });
  controls.sessionStateChanged('main', { status: 'open' });
  assert.deepEqual(frames.splice(0), [['main', 'stdin', '\x1b[<0;1;21M'], ['main', 'stdin', '\x1b[<0;1;21m']]);
  assert.equal(selection.handleOsc52('main', 'stale range'), true);

  selection.enter(235);
  connected = false;
  controls.sessionStateChanged('main', { status: 'evicted', termEvicted: true });
  connected = true;
  controls.sessionStateChanged('main', { status: 'open' });
  assert.deepEqual(frames, [['main', 'stdin', '\x1b[<0;1;21M']], 'a replacement lease does not replay stale input');
  controls.dispose();
});

test('fallback terminal view reassembles an OSC 52 sequence split across frames', async () => {
  const doc = createFakeDocument();
  const host = doc.createElement('div');
  const copied = [];
  const offered = [];
  const view = mountTerminalView({
    container: host,
    document: doc,
    session: { connect() {}, state: { status: 'open' } },
    clipboardWriter: async (text) => { copied.push(text); },
    onOsc52Copy: (text) => { offered.push(text); return text === 'intercepted'; },
    showToolbar: false,
  });
  const payload = Buffer.from('copied text').toString('base64');
  view.writeOutput(`before\x1b]52;c;${payload.slice(0, 5)}`);
  assert.deepEqual(copied, []);
  view.writeOutput(`${payload.slice(5)}\x07after`);
  await tick();
  assert.deepEqual(copied, ['copied text']);
  assert.equal(view.elements.preOutput.textContent, 'beforeafter');
  view.writeOutput(`\x1b]52;c;${Buffer.from('intercepted').toString('base64')}\x07`);
  await tick();
  assert.deepEqual(offered, ['copied text', 'intercepted']);
  assert.deepEqual(copied, ['copied text'], 'a consumed frame never falls through to desktop copy');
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
import { createMathExtractor, screenForm } from '../terminal/math-source.js';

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

test('terminal math source: real delimiters only, currency and code ignored, keys in their screen form', (t) => {
  const ctx = loadVendoredMath();
  if (!ctx) { t.skip('vendor/dist not synced'); return; }
  const ex = createMathExtractor({ markdownIt: ctx.markdownit, mathSplit: ctx.MathSplit });
  const keyed = (md) => ex.sourceEntry(md).keyed.map((k) => [k.it.tex, k.it.display, k.key]);
  assert.deepEqual(keyed('Cost is $5 and $10 today.\nEnergy $E=mc^2$ and `$not$` code.\n$$\\int_0^1 x\\,dx$$\n'),
    [['E=mc^2', false, '$E=mc^2$'], ['\\int_0^1 x\\,dx', true, '$$\\int_0^1x,dx$$']]);
  assert.deepEqual(keyed('50% done'), []);
  // The screen loses the backslash before ASCII punctuation; the key is what Claude Code shows.
  assert.deepEqual(keyed('The ratio $\\frac{a}{b}$ holds and \\(x\\) too.').map(([, , key]) => key), ['$\\frac{a}{b}$', '(x)']);
  assert.deepEqual(createMathExtractor({}).sourceEntry('$x$').keyed, [], 'no parser, no formulas');
  // Dense math messages with >64 inline formulas are not truncated at 64.
  const dense = Array.from({ length: 90 }, (_, i) => `item $x_{${i}} = ${i}$`).join(', ');
  assert.equal(ex.sourceEntry(dense).keyed.length, 90);
});

import { acceptKey, locateFormulas, looseForm, screenIndex, splitWrappedTex } from '../terminal/math-locate.js';
import {
  buildBandDOM, classifyRows, detectScrollDelta, findSlidableBlank, fitBandVertically,
  inlineWasteCols, matchNeedsReflow, planReflowBands, readRowLinks,
} from '../terminal/math-reflow.js';
import { createMathOverlay, fitScale, paletteColor, planMatch } from '../terminal/math-overlay.js';

// Real Claude Code 2.1.337 fullscreen screens (80/120 columns) of one crafted answer, plus its
// transcript text: the P0 probe capture, with the machine path in the banner scrubbed.
const TERMMATH_FIXTURES = new URL('./fixtures/termmath/', import.meta.url);
const termmathSource = () => fs.readFileSync(new URL('claude-2.1.337-source.md', TERMMATH_FIXTURES), 'utf8');
const termmathScreen = (cols) => fs.readFileSync(new URL(`claude-2.1.337-fullscreen-${cols}.txt`, TERMMATH_FIXTURES), 'utf8');

// A buffer shaped like xterm's IBuffer: wide (CJK) characters take two cells, the second empty.
function fakeBuffer(text, { viewportY = 0 } = {}) {
  const wide = (ch) => /[ᄀ-ᅟ⺀-꓏가-힣豈-﫿︰-﹏＀-｠￠-￦]/.test(ch);
  const parse = (value) => value.replace(/\n$/, '').split('\n').map((line) => {
    const cells = [];
    for (const ch of line) {
      if (wide(ch)) cells.push({ ch, w: 2 }, { ch: '', w: 0 });
      else cells.push({ ch, w: 1 });
    }
    return cells;
  });
  let lines = parse(text);
  return {
    viewportY,
    rowsOf: lines.length,
    setText(value) { lines = parse(value); },
    getLine: (y) => lines[y] && {
      getCell: (x) => {
        const c = lines[y][x] ?? { ch: '', w: 1 };
        return { getChars: () => c.ch, getWidth: () => c.w };
      },
      translateToString: (trim) => {
        const out = lines[y].map((c) => c.ch).join('');
        return trim ? out.replace(/\s+$/, '') : out;
      },
    },
  };
}

test('terminal math locator: real screens map every accepted source formula to its exact cells', (t) => {
  const ctx = loadVendoredMath();
  if (!ctx) { t.skip('vendor/dist not synced'); return; }
  const ex = createMathExtractor({ markdownIt: ctx.markdownit, mathSplit: ctx.MathSplit });
  const screen = termmathScreen(80);
  const buffer = fakeBuffer(screen);
  const index = screenIndex(buffer, buffer.rowsOf, 80);
  const matches = locateFormulas(index, [termmathSource()], ex);
  // All 28, including the long formula wrapped inside a table cell (read column by column).
  assert.equal(matches.length, 28);
  const at = (source) => matches.find((m) => m.item.source === source);
  // Same cells the P0 capture recorded (rows/cols 0-based).
  assert.deepEqual(at('$a_1 + b_1$').segments, [{ row: 16, col0: 31, col1: 41 }]);
  assert.equal(at('$a_1 + b_1$').ownsRows, false);
  assert.deepEqual(at('\\(x^2\\)').segments, [{ row: 25, col0: 31, col1: 35 }], 'paren form without backslashes');
  // Emphasis ate the stars on screen: the loose key still finds the visible `$abc$`.
  const stars = at('$a*b*c$');
  assert.equal(stars.segments.length, 1);
  assert.equal(screen.split('\n')[stars.segments[0].row].slice(stars.segments[0].col0, stars.segments[0].col1 + 1), '$abc$');
  // Display blocks own their rows; an aligned block spans four.
  assert.equal(at('$$E=mc^2$$').ownsRows, true);
  assert.equal(at('\\[ \\sum_{i=1}^n i \\]').ownsRows, true);
  assert.equal(matches.find((m) => m.item.tex.includes('aligned')).segments.length, 4);
  // A wrapped inline formula spans two rows; the blockquote bar between them is skipped.
  assert.ok(matches.some((m) => !m.item.display && m.segments.length === 2));
  assert.ok(matches.every((m) => m.segments.every((seg) => seg.col1 < 80)));
  const cell = at('$\\sum_{k=0}^{n} \\binom{n}{k} a^{k} b^{n-k} = (a+b)^{n} \\quad \\text{and} \\quad \\prod_{j=1}^{m} (1 + x^{j}) \\ge 1 + \\sum_{j=1}^{m} x^{j}$');
  assert.deepEqual(cell.segments, [{ row: 81, col0: 12, col1: 71 }, { row: 82, col0: 12, col1: 63 }, { row: 83, col0: 12, col1: 32 }],
    'three pieces in the same table column, none from the neighbouring column');
  // The same answer at 120 columns: all found again, at the new places.
  const wideBuffer = fakeBuffer(termmathScreen(120));
  const wideIndex = screenIndex(wideBuffer, wideBuffer.rowsOf, 120);
  const wideMatches = locateFormulas(wideIndex, [termmathSource()], ex);
  assert.equal(wideMatches.length, 28);
  assert.deepEqual(wideMatches.find((m) => m.item.source === '$a_1 + b_1$').segments, [{ row: 15, col0: 31, col1: 41 }]);
  // Nothing is located for a message that is not on screen.
  assert.deepEqual(locateFormulas(index, ['A different answer about $\\alpha+\\beta=\\gamma$ only.'], ex), []);
});

test('terminal math locator: wide characters, drawing glyphs, viewport offset and short keys', (t) => {
  const ctx = loadVendoredMath();
  if (!ctx) { t.skip('vendor/dist not synced'); return; }
  const ex = createMathExtractor({ markdownIt: ctx.markdownit, mathSplit: ctx.MathSplit });
  const text = 'older line\n公式 $x_i^2+1$ 在这里\n│ $\\beta$ │ (i) │\n';
  const buffer = fakeBuffer(text, { viewportY: 1 });
  const index = screenIndex(buffer, 2, 40);
  assert.equal(index.text, '公式$x_i^2+1$在这里$\\beta$(i)');
  const source = ['这一句里的公式 $x_i^2+1$ 在这里，还有表格。'];
  const [match] = locateFormulas(index, source, ex);
  // Two wide characters and a space put `$` at cell 5; the 9-char key ends at cell 13.
  assert.deepEqual(match.segments, [{ row: 0, col0: 5, col1: 13 }]);
  // A key under 8 chars cannot prove its message is on screen by itself.
  assert.deepEqual(locateFormulas(index, ['别处 $\\beta$ 的一句完全不同的话'], ex), []);
  assert.equal(acceptKey('$x$'), false);
  assert.equal(acceptKey('(i)'), false);
  assert.equal(acceptKey('$abc$'), true);
  assert.equal(acceptKey('(x^2)'), true);
  assert.equal(acceptKey('abcdef'), true);
});

test('terminal math overlay: fit and plan rules', () => {
  assert.equal(fitScale(60, 13, 30, 13), 1);
  assert.equal(fitScale(60, 13, 30, 26), 0.5);
  assert.equal(fitScale(0, 13, 30, 13), 0);
  assert.equal(fitScale(60, 39, 20, 13, 2), 2);
  assert.equal(fitScale(60, 39, 20, 13), 1);
  const inline = { item: { display: false }, segments: [{ row: 1, col0: 0, col1: 4 }], ownsRows: false };
  assert.equal(planMatch(inline), 'render-inline');
  assert.equal(planMatch({ ...inline, segments: [inline.segments[0], { row: 2, col0: 0, col1: 3 }] }), 'render-wrapped');
  assert.equal(planMatch({ item: { display: true }, segments: inline.segments, ownsRows: true }), 'render-display');
  assert.equal(planMatch({ item: { display: true }, segments: inline.segments, ownsRows: false }), 'mark');
});

// Extract [x, y] CSS pixel strings from a GPU translate3d(xpx, ypx, 0) transform.
function coverPos(el) {
  const m = /^translate3d\(([^,]+),\s*([^,]+),\s*0(?:px)?\)$/.exec(el.style.transform || '');
  return m ? [m[1].trim(), m[2].trim()] : [undefined, undefined];
}

test('terminal math overlay: settles, marks cells, asks the transcript with its stamp, holds through a resize', async (t) => {
  const ctx = loadVendoredMath();
  if (!ctx) { t.skip('vendor/dist not synced'); return; }
  const doc = createFakeDocument();
  const timers = createFakeTimers();
  const ex = createMathExtractor({ markdownIt: ctx.markdownit, mathSplit: ctx.MathSplit });
  const buffer = fakeBuffer(termmathScreen(80));
  const element = doc.createElement('div');
  const screenEl = doc.createElement('div');
  screenEl.className = 'xterm-screen';
  screenEl.getBoundingClientRect = () => ({ left: 0, top: 0, width: 80 * 6, height: buffer.rowsOf * 13, right: 480, bottom: buffer.rowsOf * 13 });
  element.appendChild(screenEl);
  doc.body.appendChild(element);
  const listeners = { write: [], resize: [] };
  const term = {
    element,
    cols: 80,
    rows: buffer.rowsOf,
    options: { fontSize: 11, theme: { background: '#000', foreground: '#fff' } },
    modes: { synchronizedOutputMode: false },
    buffer: { active: buffer },
    onWriteParsed: (fn) => { listeners.write.push(fn); return { dispose() {} }; },
    onResize: (fn) => { listeners.resize.push(fn); return { dispose() {} }; },
  };
  const asked = [];
  const overlay = createMathOverlay({
    term,
    document: doc,
    window: { matchMedia: () => ({ matches: false }), innerHeight: 900 },
    getExtractor: () => ex,
    fetchSources: async (since) => {
      asked.push(since);
      return since === 'stamp-1'
        ? { session: true, stamp: 'stamp-1', unchanged: true, messages: [] }
        : { session: true, stamp: 'stamp-1', unchanged: false, messages: [termmathSource()] };
    },
    typeset: () => { throw new Error('KaTeX is not loaded'); }, // so every formula is underlined
    copy: async () => {},
    now: () => timers.now,
    setTimer: timers.setTimeout,
    clearTimer: timers.clearTimeout,
  });
  timers.advance(80);
  await tick(); await tick(); await tick();
  const layer = doc.querySelector('.ws-math-layer');
  assert.ok(layer && layer.parentNode === screenEl, 'the layer lives inside .xterm-screen');
  assert.equal(overlay.matches.length, 28);
  assert.deepEqual(asked, ['']);
  const marks = findAll(layer, (n) => n.classList?.contains('ws-math-mark'));
  // $a_1 + b_1$ at row 16, cols 31-41: 6 px cells, 13 px rows.
  assert.ok(marks.some((m) => {
    const [x, y] = coverPos(m);
    return x === '186px' && y === '208px' && m.style.width === '66px' && m.style.height === '13px';
  }));
  // A second frame within 1.5 s re-anchors without asking again; after it, the stamp is sent.
  listeners.write.forEach((fn) => fn());
  timers.advance(80);
  await tick(); await tick();
  assert.deepEqual(asked, ['']);
  timers.advance(1500);
  await tick(); await tick();
  assert.deepEqual(asked, ['', 'stamp-1']);
  assert.equal(overlay.matches.length, 28, 'unchanged keeps the cached messages');
  // A resize hides the layer until tmux has had time to redraw.
  listeners.resize.forEach((fn) => fn());
  assert.equal(layer.classList.contains('is-held'), true);
  timers.advance(400);
  await tick();
  assert.equal(layer.classList.contains('is-held'), true);
  timers.advance(400);
  await tick(); await tick(); await tick();
  assert.equal(layer.classList.contains('is-held'), false);
  overlay.dispose();
  assert.equal(doc.querySelector('.ws-math-layer'), null);
});

test('terminal math overlay: renders in place, falls back to a mark, measures again once fonts load', async (t) => {
  const ctx = loadVendoredMath();
  if (!ctx) { t.skip('vendor/dist not synced'); return; }
  const doc = createFakeDocument();
  const fontListeners = [];
  doc.fonts = {
    addEventListener: (type, fn) => { if (type === 'loadingdone') fontListeners.push(fn); },
    removeEventListener: (type, fn) => { const i = fontListeners.indexOf(fn); if (i >= 0) fontListeners.splice(i, 1); },
  };
  const timers = createFakeTimers();
  const ex = createMathExtractor({ markdownIt: ctx.markdownit, mathSplit: ctx.MathSplit });
  const buffer = fakeBuffer('The pair $a_1 + b_1$ sits here.\n');
  const element = doc.createElement('div');
  const screenEl = doc.createElement('div');
  screenEl.className = 'xterm-screen';
  screenEl.getBoundingClientRect = () => ({ left: 0, top: 0, width: 40 * 6, height: buffer.rowsOf * 13 });
  element.appendChild(screenEl);
  doc.body.appendChild(element);
  const term = {
    element, cols: 40, rows: buffer.rowsOf,
    options: { fontSize: 11, theme: { background: '#000', foreground: '#fff' } },
    modes: { synchronizedOutputMode: false },
    buffer: { active: buffer },
    onWriteParsed: () => ({ dispose() {} }),
  };
  // The fallback face measures 90 px wide (scale 0.73 in the 66 px box), the loaded face 60 px.
  let measured = 90;
  const typeset = [];
  const overlay = createMathOverlay({
    term,
    document: doc,
    window: { matchMedia: () => ({ matches: false }), innerHeight: 900 },
    getExtractor: () => ex,
    fetchSources: async () => ({ session: true, stamp: 's', unchanged: false, messages: ['The pair $a_1 + b_1$ sits here.'] }),
    typeset: (tex, display, target) => {
      typeset.push(tex);
      const width = measured;
      target.getBoundingClientRect = () => ({ width, height: 12 });
    },
    copy: async () => {},
    now: () => timers.now,
    setTimer: timers.setTimeout,
    clearTimer: timers.clearTimeout,
  });
  timers.advance(80);
  await tick(); await tick(); await tick();
  const layer = doc.querySelector('.ws-math-layer');
  const kinds = () => findAll(layer, (n) => n.classList?.contains('ws-math-mark') || n.classList?.contains('ws-math-inplace'))
    .map((n) => `${n.className}@${coverPos(n)[0]},${n.style.width}`);
  assert.deepEqual(kinds(), ['ws-math-mark@54px,66px'], 'too narrow at 0.73: marked on its cells');
  assert.deepEqual(typeset, ['a_1 + b_1']);
  measured = 60;
  fontListeners.forEach((fn) => fn());
  timers.advance(80);
  await tick(); await tick(); await tick();
  assert.deepEqual(kinds(), ['ws-math-inplace@54px,66px'], 'measured again in the loaded face: rendered');
  const body = findAll(layer, (n) => n.classList?.contains('ws-math-inplace-body'))[0];
  assert.equal(body.style.left, '50%');
  assert.equal(body.style.transform, 'translate(-50%, -50%) scale(1.0833333333333333)'); // the row's height (13/12) under 1.21
  // More fonts arrive: the same drawing is measured again in place (80 px: scale 0.825), not rebuilt;
  // a refresh (the typesetter arriving) re-anchors without rebuilding either.
  const cover = body.parentNode;
  const typesetSoFar = typeset.length;
  body.getBoundingClientRect = () => ({ width: 80, height: 12 });
  fontListeners.forEach((fn) => fn());
  timers.advance(80);
  await tick(); await tick(); await tick();
  assert.deepEqual([body.parentNode, body.style.transform], [cover, 'translate(-50%, -50%) scale(0.825)']);
  overlay.refresh();
  timers.advance(1);
  await tick(); await tick(); await tick();
  assert.equal(findAll(layer, (n) => n.classList?.contains('ws-math-inplace'))[0], cover);
  assert.equal(typeset.length, typesetSoFar, 'not typeset again');
  overlay.dispose();
  assert.equal(fontListeners.length, 0, 'dispose drops the font listener');
});

test('terminal math overlay: re-anchors under continuous output, hides formulas whose text is repainted, measures each formula once', async (t) => {
  const ctx = loadVendoredMath();
  if (!ctx) { t.skip('vendor/dist not synced'); return; }
  const doc = createFakeDocument();
  const timers = createFakeTimers();
  const ex = createMathExtractor({ markdownIt: ctx.markdownit, mathSplit: ctx.MathSplit });
  const message = 'Line one has $a_1 + b_1$ here.';
  const buffer = fakeBuffer(`${message}\nsecond line\nthird line\n`);
  const element = doc.createElement('div');
  const screenEl = doc.createElement('div');
  screenEl.className = 'xterm-screen';
  screenEl.getBoundingClientRect = () => ({ left: 0, top: 0, width: 40 * 6, height: 3 * 13 });
  element.appendChild(screenEl);
  doc.body.appendChild(element);
  const listeners = { write: [], render: [] };
  const term = {
    element, cols: 40, rows: 3,
    options: { fontSize: 11, theme: { background: '#000', foreground: '#fff' } },
    modes: { synchronizedOutputMode: false },
    buffer: { active: buffer },
    onWriteParsed: (fn) => { listeners.write.push(fn); return { dispose() {} }; },
    onRender: (fn) => { listeners.render.push(fn); return { dispose() {} }; },
  };
  let runs = 0;
  let measured = 0;
  const typeset = [];
  const overlay = createMathOverlay({
    term,
    document: doc,
    window: { matchMedia: () => ({ matches: false }), innerHeight: 900 },
    getExtractor: () => { runs++; return ex; },
    fetchSources: async () => ({ session: true, stamp: 's', unchanged: false, messages: [message] }),
    typeset: (tex, display, target) => {
      typeset.push(tex);
      target.getBoundingClientRect = () => { measured++; return { width: 40, height: 12 }; };
    },
    copy: async () => {},
    now: () => timers.now,
    setTimer: timers.setTimeout,
    clearTimer: timers.clearTimeout,
  });
  const settle = async (ms = 80) => { timers.advance(ms); await tick(); await tick(); await tick(); };
  const write = () => listeners.write.forEach((fn) => fn());
  const render = (start, end) => listeners.render.forEach((fn) => fn({ start, end }));
  await settle();
  const layer = doc.querySelector('.ws-math-layer');
  const covers = () => findAll(layer, (n) => n.classList?.contains('ws-math-inplace'));
  assert.deepEqual(covers().map((c) => coverPos(c)[1]), ['0px']);
  assert.equal(measured, 1);
  // Output every 50 ms never goes quiet for 80 ms; it still re-anchors about every 300 ms.
  const before = runs;
  for (let i = 0; i < 20; i++) {
    write();
    timers.advance(50);
    await tick(); await tick();
  }
  assert.ok(runs - before >= 3, `re-anchored ${runs - before} times in 1 s of continuous output`);
  // The formula moves down a row: the same drawing is moved to its new cells, neither typeset nor
  // measured again.
  const first = covers()[0];
  buffer.setText(`\n${message}\nthird line\n`);
  write();
  await settle();
  assert.deepEqual(covers().map((c) => coverPos(c)[1]), ['13px']);
  assert.equal(covers()[0], first);
  assert.deepEqual(typeset, ['a_1 + b_1']);
  assert.equal(measured, 1);
  // A cursor blink repaints the rows without changing them; another row changes: the formula stays.
  render(0, 2);
  buffer.setText(`\n${message}\nfourth line\n`);
  render(2, 2);
  assert.equal(covers()[0].style.visibility, '');
  // Its row changes after it: hidden at once; the next re-anchor finds it in the same cells again.
  buffer.setText(`\n${message} Then more text.\nfourth line\n`);
  render(1, 1);
  assert.equal(covers()[0].style.visibility, 'hidden');
  await settle();
  assert.equal(covers().length, 1);
  assert.equal(covers()[0].style.visibility, '');
  // Its own row is repainted with other text: hidden at once, then dropped by the next re-anchor.
  buffer.setText('\nLine one has nothing at all.\nfourth line\n');
  render(1, 1);
  assert.equal(covers()[0].style.visibility, 'hidden');
  await settle();
  assert.equal(covers().length, 0);
  // Even with no repaint event for it, a re-anchor that no longer finds a formula keeps its drawing
  // only while the text under it is still there.
  buffer.setText(`\n${message}\nfourth line\n`);
  write();
  await settle();
  assert.equal(covers().length, 1);
  buffer.setText('\nLine one has nothing at all.\nfourth line\n');
  write();
  await settle();
  assert.equal(covers().length, 0);
  overlay.dispose();
});

test('terminal math locator: TeX in a diff, an old message or the input line is not a formula on screen', (t) => {
  const ctx = loadVendoredMath();
  if (!ctx) { t.skip('vendor/dist not synced'); return; }
  const ex = createMathExtractor({ markdownIt: ctx.markdownit, mathSplit: ctx.MathSplit });
  const message = 'Throughout this appendix we write $P_k := P_{bk}$ for the block projection, and the inner product is fixed.';
  // An older message whose formula has the same neighbours as the diff line: only the missing prose
  // tells them apart.
  const old = 'Let $\\phi_j$ be the Fourier column we use throughout this proof sketch.';
  const screen = [
    '14 +Fix an arbitrary block $b$. Throughout this appendix we write',
    '15 + $P_k := P_{bk}$ , $Q_k := Q_{bk}$ , and',
    '56 +construction of the coefficient map. Let $\\phi_j$ be column $j$',
    '',
    'Throughout this appendix we write $P_k := P_{bk}$ for the block',
    'projection, and the inner product is fixed.',
    '',
    '> explain $P_k := P_{bk}$ again',
  ].join('\n');
  const buffer = fakeBuffer(`${screen}\n`);
  const index = screenIndex(buffer, buffer.rowsOf, 80);
  // Only the answer's own occurrence: the diff copy and the typed question have other neighbours,
  // and the old message's prose is not on screen although its `$\phi_j$` is (inside the diff).
  assert.deepEqual(locateFormulas(index, [old, message], ex).map((m) => [m.item.source, m.segments[0].row]),
    [['$P_k := P_{bk}$', 4]]);
  // A TeX sample inside the message's own code is not anchored either.
  const withCode = 'Write `$x^2 + y^2$` to get the circle $x^2 + y^2$ on the plane, as usual for this.';
  const codeScreen = fakeBuffer('Write $x^2 + y^2$ to get the circle $x^2 + y^2$ on the plane,\nas usual for this.\n');
  const codeMatches = locateFormulas(screenIndex(codeScreen, codeScreen.rowsOf, 80), [withCode], ex);
  assert.deepEqual(codeMatches.map((m) => m.segments[0].col0), [36]);
});

test('terminal math locator: single-letter formulas are placed only where their neighbours match', (t) => {
  const ctx = loadVendoredMath();
  if (!ctx) { t.skip('vendor/dist not synced'); return; }
  const ex = createMathExtractor({ markdownIt: ctx.markdownit, mathSplit: ctx.MathSplit });
  const message = '开头只交代按单个块 $b$ 证明、省略块下标 $b$，证完后再拼回全网，并说明第 $j$ 列的含义。';
  const screen = [
    '14 +lock index $b$. The inner product',
    '开头只交代按单个块 $b$ 证明、省略块下标 $b$，证完后再拼回全网，',
    '并说明第 $j$ 列的含义。',
    '> 那 $b$ 呢',
  ].join('\n');
  const buffer = fakeBuffer(`${screen}\n`);
  const found = locateFormulas(screenIndex(buffer, buffer.rowsOf, 80), [message], ex);
  // Both `$b$` of the answer and its `$j$`; not the diff's `$b$` nor the question's.
  assert.deepEqual(found.map((m) => [m.item.source, m.segments[0].row]), [['$b$', 1], ['$b$', 1], ['$j$', 2]]);
  assert.equal(acceptKey('$b$'), false, 'short keys still need a matching neighbour');
  // A copy at the top of the screen, of a formula that ends its message: neither side can be
  // checked there, which is enough for a long key but not for a short one.
  const ending = '开头只交代按单个块的证明方式，最后再把它记作 $b$';
  const top = fakeBuffer('$b$ in a diff line\n开头只交代按单个块的证明方式，最后再把它记作 $b$\n');
  assert.deepEqual(locateFormulas(screenIndex(top, top.rowsOf, 80), [ending], ex).map((m) => m.segments[0].row), [1]);
});

test('terminal math locator: neighbours are read across rows, list markers, table re-layouts and Markdown quirks', (t) => {
  const ctx = loadVendoredMath();
  if (!ctx) { t.skip('vendor/dist not synced'); return; }
  const ex = createMathExtractor({ markdownIt: ctx.markdownit, mathSplit: ctx.MathSplit });
  const locate = (screen, md, cols = 60) => {
    const buffer = fakeBuffer(`${screen}\n`);
    return locateFormulas(screenIndex(buffer, buffer.rowsOf, cols), [md], ex).map((m) => [m.item.source, m.segments.map((g) => [g.row, g.col0, g.col1])]);
  };
  // A nested ordered list is lettered on screen (`a.`), and the item starts on its own row.
  assert.deepEqual(locate('  有两种写法：\n    a. 连发 $k$ 帧，发完最后一帧再放令牌。', '有两种写法：\n\n1. 连发 $k$ 帧，发完最后一帧再放令牌。'),
    [['$k$', [[1, 12, 14]]]]);
  // A bullet list: the next item's marker sits between a formula and its neighbour.
  assert.deepEqual(locate('  解出：\n  - $\\alpha_1=\\sin t$\n  - $\\alpha_2=\\cos t$\n  结论：两个系数都有界。',
    '解出：\n- $\\alpha_1=\\sin t$\n- $\\alpha_2=\\cos t$\n\n结论：两个系数都有界。').map(([src]) => src),
    ['$\\alpha_1=\\sin t$', '$\\alpha_2=\\cos t$']);
  // A boxed table: neighbours are the rest of the cell, a wrapped cell is read down its column, and a
  // formula that is a whole cell is a whole cell on both sides.
  const table = [
    '| 场合 | 原写法 | 说明 |',
    '|---|---|---|',
    '| 读出噪声 $\\sigma_v,\\sigma_r$ | $\\sigma_V,\\sigma_R$，下标就是状态 | $i$ |',
  ].join('\n');
  // Pad by display width (CJK cells are two columns wide) so the bars line up as Claude draws them.
  const cellWidth = (text) => [...text].reduce((n, ch) => n + (/[\u2e80-\ua4cf\uff00-\uff60]/.test(ch) ? 2 : 1), 0);
  const widths = [20, 17, 4];
  const row = (cells) => `  │ ${cells.map((c, j) => c + ' '.repeat(widths[j] - cellWidth(c))).join(' │ ')} │`;
  const rule = (l, m, r) => `  ${l}${widths.map((w) => '─'.repeat(w + 2)).join(m)}${r}`;
  const boxed = [
    '  下面是对照：',
    rule('┌', '┬', '┐'),
    row(['场合', '原写法', '说明']),
    rule('├', '┼', '┤'),
    row(['读出噪声', '$\\sigma_V,\\sigma_', '$i$']),
    row(['$\\sigma_v,\\sigma_r$', 'R$，下标就是状态', '']),
    rule('└', '┴', '┘'),
    '  以上就是这次对照的全部内容。',
  ].join('\n');
  const found = locate(boxed, `下面是对照：\n\n${table}\n\n以上就是这次对照的全部内容。`, 54);
  assert.deepEqual(found.map(([src]) => src).sort(), ['$\\sigma_V,\\sigma_R$', '$\\sigma_v,\\sigma_r$', '$i$'].sort());
  assert.deepEqual(found.find(([src]) => src === '$\\sigma_V,\\sigma_R$')[1], [[4, 27, 43], [5, 27, 28]], 'both pieces in the second column');
  // `\{` keeps its backslash on screen while `\}` loses it; a lone `=` line in a display block is
  // read as a heading underline and disappears.
  assert.deepEqual(locate('  记录 $K\\in\\{8,32}$ 的捕获比，然后比较两组结果。', '记录 $K\\in\\{8,32\\}$ 的捕获比，然后比较两组结果。').map(([src]) => src),
    ['$K\\in\\{8,32\\}$']);
  const display = '先写出矩阵的定义如下所示：\n\n$$\nF_{n}\n=\n[\\phi_0,\\ldots,\\phi_{n-1}]\n$$\n\n其中每一列都是傅里叶向量。';
  assert.deepEqual(locate('  先写出矩阵的定义如下所示：\n\n  $$\n  F_{n}\n  [\\phi_0,\\ldots,\\phi_{n-1}]\n  $$\n\n  其中每一列都是傅里叶向量。', display).map(([src]) => src.replace(/\n/g, ' ')),
    ['$$ F_{n} = [\\phi_0,\\ldots,\\phi_{n-1}] $$']);
  // Two `}_{` in one block pair up as emphasis and vanish from the screen (Claude Code 2.1.337, 79
  // columns). The block is found loosely and still owns its rows: only underscores lie between its
  // characters, so it is typeset over the whole block instead of being underlined.
  const braces = '那么：\n\n\\[\n\\underbrace{H(\\bar p)}_{\\text{混合分布的不确定性}}\n=\n\\underbrace{\\mathbb E_S[H(p_S)]}_{\\text{单次预测内部的不确定性}}\n+\n\\underbrace{I(Y;S)}_{\\text{预测对等价表达的依赖}}\n\\]\n\n右边最后一项也就是广义 Jensen–Shannon divergence。';
  const bracesScreen = [
    '  那么：', '', '  [', '  \\underbrace{H(\\bar p)}_{\\text{混合分布的不确定性}}', '',
    '  \\underbrace{\\mathbb E_S[H(p_S)]}{\\text{单次预测内部的不确定性}}', '  +',
    '  \\underbrace{I(Y;S)}{\\text{预测对等价表达的依赖}}', '  ]', '', '  右边最后一项也就是广义 Jensen–Shannon divergence。',
  ].join('\n');
  const bracesBuffer = fakeBuffer(`${bracesScreen}\n`);
  const blocks = locateFormulas(screenIndex(bracesBuffer, bracesBuffer.rowsOf, 79), [braces], ex);
  assert.deepEqual(blocks.map((m) => [m.item.display, m.ownsRows, m.segments.map((g) => g.row)]), [[true, true, [2, 3, 5, 6, 7, 8]]]);
  // A table cell found the same way does not own its row: other cells sit between its characters.
  const boxedBuffer = fakeBuffer(`${boxed}\n`);
  const cells = locateFormulas(screenIndex(boxedBuffer, boxedBuffer.rowsOf, 54), [`下面是对照：\n\n${table}\n\n以上就是这次对照的全部内容。`], ex);
  assert.deepEqual(cells.map((m) => m.ownsRows), [false, false, false]);
  // Setext underlines as Claude Code 2.1.337 (marked) draws them, measured on a probe message: a lone
  // `=` or `-` after text goes, `+` stays; a line indented four columns stops the heading, and the rest
  // of that paragraph keeps its rules; three columns do not; a block inside a list item counts from its
  // own indent.
  const shown = (src) => screenForm(src).split('\n').map((l) => l.trim()).filter(Boolean).join(' ');
  assert.equal(shown('\\[\nA_2\n=\nB_2\n\\]'), '[ A_2 B_2 ]');
  assert.equal(shown('\\[\nA_1\n    {B_1}\n=\nC_1\n\\]'), '[ A_1 {B_1} = C_1 ]');
  assert.equal(shown('\\[\nA_3\n    {B_3}\nx_3\n=\ny_3\n\\]'), '[ A_3 {B_3} x_3 = y_3 ]');
  assert.equal(shown('\\[\nA_5\n   {B_5}\n=\nC_5\n\\]'), '[ A_5 {B_5} C_5 ]');
  assert.equal(shown('\\[\n  A_6\n  =\n  B_6\n  \\]'), '[ A_6 B_6 ]');
  assert.equal(shown('\\[\nA_7\n-\nB_7\n+\nC_7\n\\]'), '[ A_7 B_7 + C_7 ]');
  assert.equal(shown('$$\nA_4\n=\nB_4\n$$'), '$$ A_4 B_4 $$');
  // A nested list item indents the block four columns as a whole; a line indented four columns right
  // after an underline is code, so the `-` after it starts a block and stays; an indented rule stays.
  assert.equal(shown('\\[\n    A_8\n    =\n    B_8\n    \\]'), '[ A_8 B_8 ]');
  assert.equal(shown('\\[\nA_10\n=\n    B_10\n-\nC_10\n\\]'), '[ A_10 B_10 - C_10 ]');
  assert.equal(shown('\\[\nA_11\n    =\nB_11\n\\]'), '[ A_11 = B_11 ]');
  assert.equal(shown('\\[\nA_12\n=\n    B_12\nC_12\n=\nD_12\n\\]'), '[ A_12 B_12 C_12 D_12 ]');
  // A display block in a list item, or right after Claude Code's message glyph, still owns its rows:
  // the marker stays outside its cells.
  const item = 'Case H, in a list item:\n\n- \\[\n  A_6\n  =\n  B_6\n  \\]\n- next item';
  const itemScreen = '  Case H, in a list item:\n\n  - [\n    A_6\n\n    B_6\n    ]\n  - next item';
  const itemBuffer = fakeBuffer(`${itemScreen}\n`);
  assert.deepEqual(locateFormulas(screenIndex(itemBuffer, itemBuffer.rowsOf, 79), [item], ex)
    .map((m) => [m.ownsRows, m.segments.map((g) => [g.row, g.col0])]), [[true, [[2, 4], [3, 4], [5, 4], [6, 4]]]]);
  const glyph = '\\[\nh_t\n\\rightarrow z_t\n\\rightarrow h_{t+1}\n\\]\n\n而你们原始连续场的思路是这样的。';
  const glyphBuffer = fakeBuffer('⏺ [\n  h_t\n  \\rightarrow z_t\n  \\rightarrow h_{t+1}\n  ]\n\n  而你们原始连续场的思路是这样的。\n');
  assert.deepEqual(locateFormulas(screenIndex(glyphBuffer, glyphBuffer.rowsOf, 79), [glyph], ex).map((m) => m.ownsRows), [true]);
  // Even when the cell starts its first row and ends its last one, the next column's text sits
  // between its characters: a display formula wrapped in a table cell is not typeset over the row.
  const tableDisplay = 'The update rule, written as a table entry:\n\n| eq | note |\n|---|---|\n| $$a+b$$ | x |\n\nThat is the whole rule for this step.';
  const tableScreen = [
    '  The update rule, written as a table entry:', '',
    '  ┌──────┬──────┐', '  │ eq   │ note │', '  ├──────┼──────┤', '  │ $$a+ │ x    │', '  │ b$$  │      │', '  └──────┴──────┘', '',
    '  That is the whole rule for this step.',
  ].join('\n');
  const tableBuffer = fakeBuffer(`${tableScreen}\n`);
  const inCell = locateFormulas(screenIndex(tableBuffer, tableBuffer.rowsOf, 40), [tableDisplay], ex);
  assert.deepEqual(inCell.map((m) => [m.item.source, m.ownsRows, m.segments.map((g) => [g.row, g.col0, g.col1])]),
    [['$$a+b$$', false, [[5, 4, 7], [6, 4, 6]]]]);
  // The loose form drops emphasis marks and any backslash before ASCII punctuation, on both sides.
  assert.equal(looseForm('$\\{x_1\\}*$'), '${x1}$');
  // A message quoting a diff line matches the diff on one side only: the short formula stays undrawn there.
  const quoting = '我把 "omit the block index $b$" 换成了显式说明，正文其余部分保持不变。';
  assert.deepEqual(locate('  14 -lock index $b$. The inner product\n  我把 "omit the block index $b$" 换成了显式说明，正文其余部分保持不变。', quoting),
    [['$b$', [[1, 29, 31]]]]);
  // Mixed exact + emphasis-eaten occurrences of the same formula on one screen: exact hits must
  // not shadow loose hits where Markdown paired `_` across two formulas on another line.
  const mixedMd = [
    '- 前提区 $\\mathcal{O}_{\\text{prem}}$ 保持 $\\sigma=0$，规划区 $\\mathcal{U}_{\\text{plan}}$ 加噪，只看 $\\mathcal{O}_{\\text{prem}}$ + 自身。',
    '- 检测期测 $\\mathcal{U}_{\\text{plan}}$ 的方差。',
  ].join('\n');
  const mixedScreen = [
    '  - 前提区 $\\mathcal{O}_{\\text{prem}}$ 保持 $\\sigma=0$，规划区 $\\mathcal{U}{\\text{plan}}$ 加噪，只看 $\\mathcal{O}{\\text{prem}}$ + 自身。',
    '  - 检测期测 $\\mathcal{U}_{\\text{plan}}$ 的方差。',
  ].join('\n');
  const mixedFound = locate(mixedScreen, mixedMd, 160).map(([src, segs]) => [src, segs[0][0]]);
  assert.deepEqual(
    mixedFound.filter(([src]) => src.includes('prem') || src.includes('plan')),
    [
      ['$\\mathcal{O}_{\\text{prem}}$', 0],
      ['$\\mathcal{U}_{\\text{plan}}$', 0],
      ['$\\mathcal{O}_{\\text{prem}}$', 0],
      ['$\\mathcal{U}_{\\text{plan}}$', 1],
    ],
  );
  // Same formula intact in prose AND wrapped inside a boxed table cell on the same screen: both found.
  const proseAndTableMd = 'Note $\\alpha_1 + \\beta_1$ in prose.\n\n| eq | v |\n|---|---|\n| $\\alpha_1 + \\beta_1$ | 1 |';
  const proseAndTableScreen = [
    '  Note $\\alpha_1 + \\beta_1$ in prose.',
    '  ┌───────────┬───┐',
    '  │ $\\alpha_1 │ 1 │',
    '  │ +\\beta_1$ │   │',
    '  └───────────┴───┘',
  ].join('\n');
  assert.equal(locate(proseAndTableScreen, proseAndTableMd).length, 2, 'finds both prose exact and wrapped table cell');
});

// A small overlay rig over a fake terminal: 40 columns of 6x13 px cells.
function overlayRig(ctx, { screen, messages, typeset, fetchSources, fetchAllSources = null, document: doc = createFakeDocument(),
  window: win = { matchMedia: () => ({ matches: false }), innerWidth: 1000, innerHeight: 900 }, theme = {} }) {
  const timers = createFakeTimers();
  const ex = createMathExtractor({ markdownIt: ctx.markdownit, mathSplit: ctx.MathSplit });
  const buffer = fakeBuffer(screen);
  const element = doc.createElement('div');
  const screenEl = doc.createElement('div');
  screenEl.className = 'xterm-screen';
  const rows = Math.max(buffer.rowsOf, 4);
  screenEl.getBoundingClientRect = () => ({ left: 0, top: 0, width: 40 * 6, height: rows * 13 });
  element.appendChild(screenEl);
  doc.body.appendChild(element);
  const listeners = { write: [], selection: [], key: [], data: [], scroll: [], render: [] };
  let selected = false;
  const term = {
    element, cols: 40, rows,
    options: { fontSize: 11, theme: { background: '#000', foreground: '#fff', ...theme } },
    modes: { synchronizedOutputMode: false },
    buffer: { active: buffer },
    hasSelection: () => selected,
    onWriteParsed: (fn) => { listeners.write.push(fn); return { dispose() {} }; },
    onSelectionChange: (fn) => { listeners.selection.push(fn); return { dispose() {} }; },
    onKey: (fn) => { listeners.key.push(fn); return { dispose() {} }; },
    onData: (fn) => { listeners.data.push(fn); return { dispose() {} }; },
    onScroll: (fn) => { listeners.scroll.push(fn); return { dispose() {} }; },
    onRender: (fn) => { listeners.render.push(fn); return { dispose() {} }; },
  };
  const calls = [];
  const overlay = createMathOverlay({
    term, document: doc, window: win,
    getExtractor: () => ex,
    fetchSources: fetchSources ?? (async (since) => { calls.push([timers.now, since]); return { session: true, stamp: 's', unchanged: false, messages }; }),
    fetchAllSources,
    typeset: typeset ?? ((tex, display, target) => { target.getBoundingClientRect = () => ({ width: 40, height: 12 }); }),
    copy: async () => {},
    now: () => timers.now,
    setTimer: timers.setTimeout,
    clearTimer: timers.clearTimeout,
  });
  const settle = async (ms = 80) => { timers.advance(ms); for (let i = 0; i < 4; i++) await tick(); };
  const layer = () => doc.querySelector('.ws-math-layer');
  const held = () => layer()?.classList.contains('is-held') ?? null;
  const nodes = (cls) => findAll(layer(), (n) => n.classList?.contains(cls));
  const select = (on) => { selected = on; listeners.selection.forEach((fn) => fn()); };
  const write = () => listeners.write.forEach((fn) => fn());
  const render = (start = 0, end = rows - 1) => listeners.render.forEach((fn) => fn({ start, end }));
  return {
    overlay, term, timers, buffer, element, doc, calls, settle, layer, held, nodes, select, write, render,
    key: () => listeners.key.forEach((fn) => fn()),
    data: () => listeners.data.forEach((fn) => fn('a')),
    scroll: () => listeners.scroll.forEach((fn) => fn(0)),
  };
}

test('terminal math overlay: inline formulas centre only when flanked on both sides, left-align at row/cell edges, on the cell colours', async (t) => {
  const ctx = loadVendoredMath();
  if (!ctx) { t.skip('vendor/dist not synced'); return; }
  const message = 'See the pair $a_1 + b_1$ here, long $x_1 + x_2 + x_3$ done.';
  const rig = overlayRig(ctx, {
    screen: 'See the pair $a_1 + b_1$ here, long $x_1\n + x_2 + x_3$ done.\n',
    messages: [message],
    theme: { green: '#00ff00' },
  });
  // Row 1 is a diff-style line on palette green.
  const getLine = rig.buffer.getLine;
  rig.buffer.getLine = (y) => {
    const line = getLine(y);
    if (!line || y !== 1) return line;
    return { ...line, getCell: (x) => ({ ...line.getCell(x), isBgDefault: () => false, isBgPalette: () => true, isBgRGB: () => false, getBgColor: () => 2 }) };
  };
  await rig.settle();
  const covers = rig.nodes('ws-math-inplace').filter((n) => !n.classList.contains('is-blank'));
  const blanks = rig.nodes('is-blank');
  assert.deepEqual(covers.map((c) => [...coverPos(c), c.style.width, c.style.background]),
    [['78px', '0px', '66px', '#000'], ['6px', '13px', '72px', '#00ff00']]);
  assert.ok(covers.every((c) => c.style.left === undefined && c.style.top === undefined), 'positioned via GPU translate3d');
  // The wrapped formula's short first piece (row 0, cols 36-39) is blanked on its own colours.
  assert.deepEqual(blanks.map((b) => [...coverPos(b), b.style.width, b.style.background]), [['216px', '0px', '24px', '#000']]);
  const bodies = rig.nodes('ws-math-inplace-body');
  // Natural size is 1.21x the terminal font; a 12 px tall formula in a 13 px row is limited to 13/12.
  // First formula is flanked by prose on both sides -> centred; second starts row 1 -> left-aligned.
  const centredFit = 'translate(-50%, -50%) scale(1.0833333333333333)';
  const leftFit = 'translateY(-50%) scale(1.0833333333333333)';
  assert.deepEqual(bodies.map((b) => [b.style.left, b.style.transformOrigin, b.style.transform]),
    [['50%', 'center', centredFit], ['0', 'left center', leftFit]]);
  assert.equal(paletteColor(2, { green: '#00ff00' }), '#00ff00');
  assert.equal(paletteColor(9, {}), '#ef2929');
  assert.equal(paletteColor(16), 'rgb(0, 0, 0)');
  assert.equal(paletteColor(196), 'rgb(255, 0, 0)');
  assert.equal(paletteColor(244), 'rgb(128, 128, 128)');
  assert.equal(paletteColor(256), null);
  rig.overlay.dispose();

  // Table cell boundaries and leading list bullets keep edge formulas left-aligned while flanked ones stay centred.
  const tblMd = [
    '| a | b |',
    '|---|---|',
    '| label $\\kappa(\\cdot)$ | $\\varepsilon$ |',
    '| $\\sigma_r$ mid $r$ tail | ($\\alpha_1$) |',
    '',
    '- $\\delta_1$ starts and ends $\\delta_2$',
  ].join('\n');
  const tblScreen = [
    '│ label $\\kappa(\\cdot)$ │ $\\varepsilon$ │',
    '│ $\\sigma_r$ mid $r$ tail │ ($\\alpha_1$) │',
    '- $\\delta_1$ starts and ends $\\delta_2$',
  ].join('\n');
  const tblRig = overlayRig(ctx, {
    screen: `${tblScreen}\n`,
    messages: [tblMd],
    typeset: (_tex, _display, target) => { target.getBoundingClientRect = () => ({ width: 12, height: 12 }); },
  });
  await tblRig.settle();
  const byTex = Object.fromEntries(tblRig.overlay.matches.map((m, i) => [m.item.tex, tblRig.nodes('ws-math-inplace-body')[i].style.left]));
  assert.deepEqual(byTex, {
    '\\kappa(\\cdot)': '0', // cell end
    '\\varepsilon': '0', // alone in cell
    '\\sigma_r': '0', // cell start
    r: '50%', // flanked inside cell
    '\\alpha_1': '50%', // flanked by parentheses inside cell
    '\\delta_1': '0', // right after leading list bullet
    '\\delta_2': '0', // row end
  });
  tblRig.overlay.dispose();
});

test('terminal math overlay: wrapped inline formulas split per row when single-host would shrink/fail, pad italic overhang, and fall back cleanly', async (t) => {
  const ctx = loadVendoredMath();
  if (!ctx) { t.skip('vendor/dist not synced'); return; }
  const ex = createMathExtractor({ markdownIt: ctx.markdownit, mathSplit: ctx.MathSplit });

  // Direct splitWrappedTex checks: exact wrap, loose wrap (dropped _), delimiter-only wrap, and unsafe wraps.
  const splitFor = (md, screen, cols = 60) => {
    const buf = fakeBuffer(`${screen}\n`);
    const idx = screenIndex(buf, buf.rowsOf, cols);
    const ms = locateFormulas(idx, [md], ex);
    return ms.map((m) => splitWrappedTex(idx, m)?.map((p) => p.tex) ?? null);
  };
  assert.deepEqual(
    splitFor('Note ($0\\le d<n$) and $(A_{k,d})_{rc}=1 \\iff Z_k(r,c)=d$ end.',
      'Note ($0\\le\nd<n$) and $(A_{k,d}){rc}=1\n\\iff Z_k(r,c)=d$ end.'),
    [['0\\le', 'd<n'], ['(A_{k,d})_{rc}=1', '\\iff Z_k(r,c)=d']],
  );
  assert.deepEqual(
    splitFor('Ratio $B=1.22, A=0.44 \\implies r = 2.77$ ok.', 'Ratio $B=1.22, A=0.44\n\\implies r = 2.77$ ok.'),
    [['B=1.22, A=0.44', '\\implies r = 2.77']],
  );
  assert.deepEqual(
    splitFor('Leading prose check $x_1 + y_1$ complete.', 'Leading prose check $\nx_1 + y_1$ complete.'),
    [['', 'x_1 + y_1']],
  );
  // Unsafe breaks inside braces, \left..\right, mid-macro, or before a subscript return null.
  assert.deepEqual(
    splitFor('Fraction prose check $\\frac{a+b}{c+d}$ complete.', 'Fraction prose check $\\frac{a+\nb}{c+d}$ complete.'),
    [null],
  );
  assert.deepEqual(
    splitFor('Delimiter prose check $\\left(a + b\\right)$ complete.', 'Delimiter prose check $\\left(a +\nb\\right)$ complete.'),
    [null],
  );
  assert.deepEqual(
    splitFor('Control word prose check $a \\implies b$ complete.', 'Control word prose check $a \\im\nplies b$ complete.'),
    [null],
  );
  assert.deepEqual(
    splitFor('Subscript prose check $X_{k,d}$ complete.', 'Subscript prose check $X\n{k,d}$ complete.'),
    [null],
  );

  // Overlay split rendering: when the whole formula (150 px) cannot fit on row 1 (96 px), each row
  // renders its own piece (65 px / 75 px) with zero marks and zero blanks, while hover keeps full TeX.
  const wrapMd = 'Check $B=1.22, A=0.44 \\implies r = 2.77$ and $\\frac{a+b}{c+d}$ end.';
  const wrapScreen = 'Check $B=1.22, A=0.44\n\\implies r = 2.77$ and $\\frac{a+\nb}{c+d}$ end.\n';
  const renderedTex = [];
  const rig = overlayRig(ctx, {
    screen: wrapScreen,
    messages: [wrapMd],
    cols: 60,
    typeset: (tex, _display, target) => {
      renderedTex.push(tex);
      const widths = {
        'B=1.22, A=0.44 \\implies r = 2.77': 150,
        'B=1.22, A=0.44': 65,
        '\\implies r = 2.77': 75,
        '\\frac{a+b}{c+d}': 55,
      };
      target.getBoundingClientRect = () => ({ width: widths[tex] ?? 40, height: 12 });
    },
  });
  await rig.settle();
  assert.equal(rig.nodes('ws-math-mark').length, 0, 'both wrapped formulas render with zero marks');
  // First formula split into 2 covers (0 blanks); second unsplittable formula uses 1 cover + 1 blank.
  assert.equal(rig.nodes('ws-math-inplace').filter((n) => !n.classList.contains('is-blank')).length, 3);
  assert.equal(rig.nodes('is-blank').length, 1);
  assert.ok(renderedTex.includes('B=1.22, A=0.44') && renderedTex.includes('\\implies r = 2.77'));
  // Full original match is preserved for hover/copy across both pieces.
  assert.equal(rig.overlay.matches[0].item.tex, 'B=1.22, A=0.44 \\implies r = 2.77');
  assert.equal(rig.overlay.matches[0].segments.length, 2);
  rig.overlay.dispose();

  // Italic closing `$` overhang padding: extends cover width on the right without affecting non-italic covers.
  const itMd = 'Before $(P_k)_{r,u}=1$ after.';
  const itRig = overlayRig(ctx, {
    screen: `${itMd}\n`,
    messages: [itMd],
    cols: 50,
    typeset: (_tex, _display, target) => { target.getBoundingClientRect = () => ({ width: 30, height: 12 }); },
  });
  const origGetLine = itRig.buffer.getLine;
  itRig.buffer.getLine = (y) => {
    const line = origGetLine(y);
    if (!line || y !== 0) return line;
    return {
      ...line,
      getCell: (x) => ({ ...line.getCell(x), isItalic: () => x === 21 }),
    };
  };
  await itRig.settle();
  const itCovers = itRig.nodes('ws-math-inplace').filter((n) => !n.classList.contains('is-blank'));
  // Raw `$(P_k)_{r,u}=1$` is 15 cols * 6 px = 90 px; italic closing `$` before space adds ceil(6 * 0.5) = 3 px.
  assert.equal(itCovers.length, 1);
  assert.equal(itCovers[0].style.width, '93px');
  itRig.overlay.dispose();
});

test('terminal math reflow: classifies rows, groups blockquote/prose bands, preserves clickable links, borrows/slides blanks, compacts display, and guards tables', (t) => {
  const ctx = loadVendoredMath();
  if (!ctx) { t.skip('vendor/dist not synced'); return; }
  const ex = createMathExtractor({ markdownIt: ctx.markdownit, mathSplit: ctx.MathSplit });
  const md = [
    '- See official solution:',
    '  > *After $k$ frames each station waits:*',
    '  > $$\\rho_{\\max} = \\frac{M \\cdot k \\cdot X_{\\text{frame}}}{M(k \\cdot X_{\\text{frame}} + X_{\\text{token}} + \\tau) + \\tau}$$',
    '  Because ring latency is counted once per station ($\\tau\'$).',
    '',
    '│ table $\\frac{a}{b}$ │',
  ].join('\n');
  const screen = [
    '  ❯ prompt chrome barrier',
    '  ▎ After $k$ frames each station waits:',
    '  ▎ $$\\rho_{\\max} = \\frac{M \\cdot k \\cdot X_{\\text{frame}}}{M(k \\cdot X_{\\text{frame}} + X_{\\text{token}} + \\tau) + \\tau}$$',
    '  ▎ Because ring latency is counted once per station ($\\tau\'$).',
    '  trailing prose row',
    '',
    '│ table $\\frac{a}{b}$ │',
  ].join('\n');
  const buf = fakeBuffer(`${screen}\n`);
  const term = { cols: 140, rows: buf.rowsOf, options: { fontFamily: 'monospace' }, buffer: { active: buf } };
  const theme = { bg: '#1e1e1e', fg: '#ddd' };
  const readColors = () => theme;
  const metas = classifyRows(term, buf.rowsOf, theme, readColors);
  assert.equal(metas[0].chrome, true, 'prompt chrome row excluded from reflow');
  assert.equal(metas[1].quoteCol, 2, 'blockquote bar column detected');
  assert.equal(metas[2].quoteCol, 2);
  assert.equal(metas[5].blank, true);
  assert.equal(metas[6].table, true, 'boxed table row excluded from reflow');

  const idx = screenIndex(buf, buf.rowsOf, 140);
  const matches = locateFormulas(idx, [md], ex);
  const dispMatch = matches.find((m) => m.item.display);
  assert.ok(dispMatch);
  assert.equal(matchNeedsReflow(dispMatch, { w: 180, h: 25.4 }, 6, 13, 0.8, fitScale), true);
  assert.equal(matchNeedsReflow(matches[0], { w: 10, h: 12 }, 6, 13, 0.75, fitScale), false);
  // Calligraphic symbols like $\mathcal{O}$ (13 raw cols -> ~1.5 rendered cols) waste ~11.5 cols and
  // trigger horizontal-void compression, while short $a_1 + b_1$ (~4.5 cols waste) stays in-place.
  const calMatch = { item: { display: false }, segments: [{ row: 0, col0: 4, col1: 16 }] };
  assert.equal(matchNeedsReflow(calMatch, { w: 9, h: 10 }, 6, 13, 0.75, fitScale), true);
  assert.ok(inlineWasteCols(calMatch, { w: 9, h: 10 }, 6, 13, fitScale) > 10);
  const mildMatch = { item: { display: false }, segments: [{ row: 0, col0: 4, col1: 14 }] };
  assert.equal(matchNeedsReflow(mildMatch, { w: 36, h: 10 }, 6, 13, 0.75, fitScale), false);
  assert.ok(inlineWasteCols(mildMatch, { w: 36, h: 10 }, 6, 13, fitScale) < 6);

  const { bands } = planReflowBands(metas, matches, new Set([dispMatch]), 140);
  assert.equal(bands.length, 1, 'blockquote forms one contiguous band; chrome and table rows untouched');
  assert.deepEqual([bands[0].r0, bands[0].r1], [1, 3]);
  assert.equal(findSlidableBlank(metas, 3, 1, new Set(), theme.bg), 5, 'finds blank row past 1 prose row');
  assert.equal(findSlidableBlank(metas, 3, -1, new Set(), theme.bg), -1, 'stops at chrome row upward');

  // Prose row with an OSC-8 hyperlink + formulas still reflows and emits a clickable .ws-math-link run.
  const linkMd = 'Check prosqa01/models.py for the $\\sigma$ field on $\\mathcal{O}$ here.';
  const linkScreen = '  Check prosqa01/models.py for the $\\sigma$ field on $\\mathcal{O}$ here.\n';
  const linkBuf = fakeBuffer(linkScreen);
  const origGetLine = linkBuf.getLine;
  linkBuf.getLine = (y) => {
    const line = origGetLine(y);
    if (!line || y !== 0) return line;
    return {
      ...line,
      getCell: (x) => {
        const c = line.getCell(x);
        if (!c) return c;
        return x >= 8 && x <= 25 ? { ...c, extended: { urlId: 7 } } : c;
      },
    };
  };
  const linkTerm = {
    cols: 120,
    rows: 2,
    options: { fontFamily: 'monospace' },
    buffer: { active: linkBuf },
    _core: {
      _oscLinkService: { getLinkData: (id) => (id === 7 ? { uri: 'file:///repo/prosqa01/models.py#L10' } : null) },
      _linkProviderService: {
        linkProviders: [{
          provideLinks: (y, cb) => cb(y === 1 ? [{ text: 'file:///repo/prosqa01/models.py#L10', range: { start: { x: 9, y: 1 }, end: { x: 26, y: 1 } } }] : []),
        }],
      },
      linkifier: { _removeIntersectingLinks() {} },
    },
  };
  const linkMetas = classifyRows(linkTerm, 1, theme, readColors);
  assert.equal(linkMetas[0].hasLink, true);
  assert.deepEqual(readRowLinks(linkTerm, 0), [{ col0: 8, col1: 25, text: 'file:///repo/prosqa01/models.py#L10', osc: true }]);
  const linkMatches = locateFormulas(screenIndex(linkBuf, 1, 120), [linkMd], ex);
  const { bands: linkBands } = planReflowBands(linkMetas, linkMatches, new Set(linkMatches), 120);
  assert.equal(linkBands.length, 1, 'row with OSC-8 link and formulas enters reflow');
  const linkDoc = createFakeDocument();
  const linkBuilt = buildBandDOM({
    doc: linkDoc, term: linkTerm, band: linkBands[0], theme, cw: 6, ch: 13, fontPx: 11, readColors,
    renderMath: (tex) => { const el = linkDoc.createElement('div'); el.textContent = tex; return el; },
  });
  assert.equal(linkBuilt.linkEls.length, 1);
  assert.equal(linkBuilt.linkEls[0].text, 'file:///repo/prosqa01/models.py#L10');
  assert.equal(linkBuilt.linkEls[0].el.textContent, 'prosqa01/models.py');
  assert.ok(linkBuilt.linkEls[0].el.className.includes('ws-math-link'));

  const doc = createFakeDocument();
  const layer = doc.createElement('div');
  const variants = [];
  const renderMath = (tex, display) => {
    const el = doc.createElement('div');
    el.textContent = `${display ? 'D' : 'I'}:${tex}`;
    return el;
  };
  const rebuild = (band, opts) => {
    variants.push(opts);
    return buildBandDOM({ doc, term, band, theme, cw: 6, ch: 13, fontPx: 11, readColors, renderMath, ...opts });
  };
  const initial = rebuild(bands[0], {});
  layer.appendChild(initial.block);
  assert.equal(initial.matchEls.length, 3, 'all 3 formulas in the blockquote tracked for hover');

  // Elastic solver slides row 4 down into blank row 5 (5 rows = 65 px), fitting a 62 px blockquote!
  const fitted = fitBandVertically({
    band: bands[0],
    built: initial,
    layer,
    metas,
    ch: 13,
    fontPx: 11,
    claimedRows: new Set(),
    measureHeight: (el) => (el.childNodes.length === 3 ? 52 : 62),
    rebuild,
  });
  assert.ok(fitted);
  assert.deepEqual([fitted.top, fitted.bottom, fitted.availH], [1, 5, 65]);
  assert.equal(variants.length, 2, 'initial + 1 downward slide into row 5');

  // Negative control: when no blanks exist and even compact+scaled overflows, returns null (never clips prose).
  const blockedMetas = metas.slice(0, 4);
  const tight = rebuild({ ...bands[0], items: bands[0].items.slice(0, 3) }, {});
  layer.appendChild(tight.block);
  const bail = fitBandVertically({
    band: { ...bands[0], r0: 1, r1: 3, items: bands[0].items.slice(0, 3) },
    built: tight,
    layer,
    metas: blockedMetas,
    ch: 13,
    fontPx: 11,
    claimedRows: new Set([0]),
    measureHeight: () => 200,
    rebuild,
  });
  assert.equal(bail, null, 'refuses to clip prose when no vertical room exists');
  assert.equal(variants.some((v) => v.compactDisplay === true), true, 'tried compact display fallback before bailing');
  assert.equal(variants.some((v) => v.mathScale === 0.78), true, 'always tries MIN_MATH_SCALE floor before bailing');

  // Math-only scale estimation: when a band has 5 prose rows + 1 tall \underbrace display formula
  // (37 px) and total availH = 90 px, scaling from math-only height fits cleanly instead of under-scaling.
  const tallVariants = [];
  const tallBand = {
    ...bands[0],
    r0: 1,
    r1: 3,
    items: bands[0].items.slice(0, 3),
  };
  const tallRebuild = (band, opts) => {
    tallVariants.push(opts);
    return buildBandDOM({ doc, term, band, theme, cw: 6, ch: 15, fontPx: 12, readColors, renderMath, ...opts });
  };
  const tallInit = tallRebuild(tallBand, {});
  layer.appendChild(tallInit.block);
  const tallFitted = fitBandVertically({
    band: tallBand,
    built: tallInit,
    layer,
    metas: metas.slice(0, 4), // 3 rows = 45 px; prose = 2 rows, math = 37 px (needs scale <= 0.78 -> 28.8 + 27 -> 56; wait use 4 rows)
    ch: 15,
    fontPx: 12,
    claimedRows: new Set([0]),
    measureHeight: (_el) => {
      const last = tallVariants[tallVariants.length - 1] ?? {};
      const lh = last.lineHeightPx ?? 15;
      const ms = last.mathScale ?? 1;
      const pad = last.displayPadPx ?? 2;
      // 2 prose rows (unscaled by mathScale) + 1 \underbrace display (22 px at 1x -> 17.6 px at 0.8x).
      return 2 * lh + 22 * ms + pad * 2;
    },
    rebuild: tallRebuild,
  });
  assert.ok(tallFitted, 'math-only scale estimate rescues band that total-height ratio would miss');
  assert.ok((tallVariants.at(-1)?.mathScale ?? 1) <= 0.85, tallVariants);

  // Full-page nearest-blank borrowing: a formula buried 15 rows from the nearest blank reaches
  // across the whole page (no 10-row artificial cap) and picks the closer direction (up vs down).
  const longLines = [
    '', // row 0: blank, 14 rows above row 14
    ...Array.from({ length: 13 }, (_, i) => `  - item above ${i}`),
    '  $$\\rho_{\\max} = \\frac{a}{b}$$', // row 14: trapped display formula
    ...Array.from({ length: 18 }, (_, i) => `  - item below ${i}`),
    '', // row 33: blank, 19 rows below row 14
  ];
  const longBuf = fakeBuffer(`${longLines.join('\n')}\n`);
  const longTerm = { cols: 80, rows: longBuf.rowsOf, options: { fontFamily: 'monospace' }, buffer: { active: longBuf } };
  const longMetas = classifyRows(longTerm, longBuf.rowsOf, theme, readColors);
  assert.equal(findSlidableBlank(longMetas, 14, -1, new Set(), theme.bg), 0, 'reaches blank 14 rows up');
  assert.equal(findSlidableBlank(longMetas, 14, 1, new Set(), theme.bg), 33, 'reaches blank 19 rows down');
  const longBand = {
    r0: 14, r1: 14, bg: theme.bg, quoteCol: -1, wrapCols: 80,
    items: [{ kind: 'display', match: dispMatch, r0: 14, r1: 14, rows: [14], quoteCol: -1, leadCol: 2, bg: theme.bg }],
    matches: [dispMatch], allMatches: [dispMatch], itemsByRow: new Map(),
  };
  const longBuilt = buildBandDOM({ doc, term: longTerm, band: longBand, theme, cw: 6, ch: 15, fontPx: 12, readColors, renderMath });
  layer.appendChild(longBuilt.block);
  const longFit = fitBandVertically({
    band: longBand,
    built: longBuilt,
    layer,
    metas: longMetas,
    ch: 15,
    fontPx: 12,
    claimedRows: new Set(),
    measureHeight: (el) => {
      // Initial 1-row display needs 28 px; adding 13 prose rows adds 13 * 15 = 195 px -> 223 px <= 15 * 15 = 225 px!
      const extra = el.childNodes.length - 1;
      return 28 + extra * 15;
    },
    rebuild: (b, opts) => buildBandDOM({ doc, term: longTerm, band: b, theme, cw: 6, ch: 15, fontPx: 12, readColors, renderMath, ...opts }),
  });
  assert.ok(longFit, 'borrows blank 14 rows away across the full page without shrinking math');
  assert.deepEqual([longFit.top, longFit.bottom], [0, 14], 'chose closer upward blank (14 rows) over downward blank (19 rows)');

  // Page-level wrapCols ignores long unwrapped raw `$$...$$` display rows, and display alignment
  // inside reflow blocks centres on the exact session axis (`(leftPad + width)/2 === axisCol * cw`).
  const axisMd = [
    'Short prose row here.',
    '$$a_k = \\operatorname{clip}(\\underbrace{a_{\\mathrm{ff},k}}_{\\text{QP feedforward}} - \\underbrace{K_d^\\star(\\hat z_{k|k} - z_{\\mathrm{ref},k})}_{\\text{LQR + Kalman feedback}})$$',
    'Short prose tail.',
  ].join('\n');
  const axisScreen = [
    '  Short prose row here.',
    '  $$a_k = \\operatorname{clip}(\\underbrace{a_{\\mathrm{ff},k}}_{\\text{QP feedforward}} - \\underbrace{K_d^\\star(\\hat z_{k|k} - z_{\\mathrm{ref},k})}_{\\text{LQR + Kalman feedback}})$$',
    '  Short prose tail.',
  ].join('\n');
  const axisBuf = fakeBuffer(`${axisScreen}\n`);
  const axisTerm = { cols: 240, rows: axisBuf.rowsOf, options: { fontFamily: 'monospace' }, buffer: { active: axisBuf } };
  const axisMetas = classifyRows(axisTerm, axisBuf.rowsOf, theme, readColors);
  const axisMatches = locateFormulas(screenIndex(axisBuf, axisBuf.rowsOf, 240), [axisMd], ex);
  const { bands: axisBands } = planReflowBands(axisMetas, axisMatches, new Set(axisMatches), 240);
  assert.equal(axisBands.length, 1);
  assert.equal(axisBands[0].wrapCols, 48, 'long raw display TeX row does not inflate page wrapCols');
  const axisBuilt = buildBandDOM({
    doc, term: axisTerm, band: axisBands[0], theme, cw: 6, ch: 15, fontPx: 12, readColors, renderMath, axisCol: 50,
  });
  const dispWrap = findAll(axisBuilt.block, (n) => n.className?.includes('ws-math-disp-row'))[0];
  // leftPad = 2 * 6 = 12 px, axisCol = 50 -> 2 * 50 * 6 - 12 = 588 px -> visual center = (12 + 588)/2 = 300 px = 50 * 6.
  assert.equal(dispWrap.style.paddingLeft, '12px');
  assert.equal(dispWrap.style.width, '588px');

  // Wrapped inline formula whose continuation row begins with a list-marker lookalike (`y) ...`):
  // planReflowBands must keep the whole list item in one band (never splitting the formula or
  // turning `y) ` into a bullet) and buildBandDOM must glue following `；` without an extra space.
  const wrapMd = '- 给出高能量 $\\mathcal{E}(x, y) \\approx \\|0 - C_w\\|^2 = 1.0$；只有截面 $x^*$ 对上前提，结尾 $\\mathcal{E} \\approx 1.0$。';
  const wrapScreen = [
    '  - 给出高能量 $\\mathcal{E}(x,',
    '    y) \\approx |0 - C_w|^2 = 1.0$；只有截面 $x^*$ 对上前提，',
    '    结尾 $\\mathcal{E} \\approx 1.0$。',
  ].join('\n');
  const wrapBuf = fakeBuffer(`${wrapScreen}\n`);
  const wrapTerm = { cols: 80, rows: wrapBuf.rowsOf, options: { fontFamily: 'monospace' }, buffer: { active: wrapBuf } };
  const wrapMetas = classifyRows(wrapTerm, wrapBuf.rowsOf, theme, readColors);
  assert.equal(wrapMetas[1].hasMarker, true, 'raw regex classifies `y) ` as a marker before formula context');
  const wrapMatches = locateFormulas(screenIndex(wrapBuf, wrapBuf.rowsOf, 80), [wrapMd], ex);
  assert.equal(wrapMatches.length, 3);
  const { bands: wrapBands, bandMatches: wrapClaimed } = planReflowBands(wrapMetas, wrapMatches, new Set(wrapMatches), 80);
  assert.equal(wrapBands.length, 1, 'continuation row starting with `y) ` stays inside the same bullet band');
  assert.equal(wrapBands[0].r0, 0);
  assert.equal(wrapBands[0].r1, 2);
  assert.equal(wrapClaimed.size, 3, 'wrapped formula is claimed and rendered, not orphaned');
  const wrapBuilt = buildBandDOM({
    doc, term: wrapTerm, band: wrapBands[0], theme, cw: 6, ch: 15, fontPx: 12, readColors, renderMath,
  });
  assert.equal(wrapBuilt.matchEls.length, 3);
  const nobrs = findAll(wrapBuilt.block, (n) => n.className === 'ws-math-nobr');
  assert.ok(
    nobrs.some((n) => n.childNodes?.[0]?.textContent === 'I:\\mathcal{E}(x, y) \\approx \\|0 - C_w\\|^2 = 1.0' && n.childNodes?.[1]?.textContent === '；'),
    'closing punctuation after wrapped formula glues directly with no spurious space',
  );
  const textContent = (n) => (n.nodeType === 3 ? n.nodeValue ?? n.textContent ?? '' : (n.childNodes?.length ? n.childNodes.map(textContent).join('') : (n.textContent ?? '')));
  assert.equal(textContent(wrapBuilt.block).includes('|0 - C_w|'), false, 'raw wrapped TeX tail is fully replaced');
});

test('terminal math overlay: a display block covers every row it spans, out to the right edge, and borrows blank rows when taller', async (t) => {
  const ctx = loadVendoredMath();
  if (!ctx) { t.skip('vendor/dist not synced'); return; }
  // As Claude Code draws `\[ ... \]`: the brackets lose their backslash, the lone `=` line is taken for
  // a heading underline and leaves a blank row behind.
  const message = '然后定义模型对反证的响应：\n\n\\[\n\\Delta_{\\mathrm{evidence}}\n=\ns(B,Y_A)-s(A,Y_A)\n\\]\n\n也就是说：保持候选答案完全相同。';
  const screen = [
    '  然后定义模型对反证的响应：', '', '  [', '  \\Delta_{\\mathrm{evidence}}', '', '  s(B,Y_A)-s(A,Y_A)', '  ]', '',
    '  也就是说：保持候选答案完全相同。',
  ].join('\n');
  const rig = overlayRig(ctx, { screen: `${screen}\n`, messages: [message] });
  await rig.settle();
  const covers = rig.nodes('is-display');
  assert.equal(rig.nodes('ws-math-mark').length, 0);
  // Rows 2-6, the closing bracket and the blank row inside included; columns 2-39.
  assert.deepEqual(covers.map((c) => [...coverPos(c), c.style.width, c.style.height]), [['12px', '26px', '228px', '65px']]);
  // Centred on the text axis, not the cover's middle (114 px): the centre of mass of the session's
  // text rows. Here two prose rows: 26 cells centred on column 15 and 32 on column 18, 966/58 = 16.66,
  // kept in half-column steps: 16.5 columns, 99 px, 87 px into the cover.
  const bodyLeft = (r, top) => parseFloat(r.nodes('is-display').find((c) => top === undefined || coverPos(c)[1] === top)
    .childNodes.find((n) => n.classList?.contains('ws-math-inplace-body')).style.left);
  assert.equal(bodyLeft(rig), 87);
  // Five rows of room do not make it bigger: it stays at its natural size, 1.21x the terminal font.
  assert.equal(rig.nodes('ws-math-inplace-body')[0].style.transform, 'translate(-50%, -50%) scale(1.21)');
  // Ten cells centred on column 19 join the estimate: (966 + 190) / 68 = 17.0, only half a column
  // away, so the formula stays where it is.
  const lower = screen.split('\n');
  lower[7] = '              ABCDEFGHIJ';
  rig.buffer.setText(`${lower.join('\n')}\n`);
  rig.write();
  await rig.settle();
  assert.equal(bodyLeft(rig), 87);
  // A full row (38 cells centred on 21) joins too; the rows seen before stay in the estimate:
  // (966 + 190 + 798) / 106 = 18.43, 18.5 columns, two columns away, so the formula moves.
  rig.buffer.setText(`${lower.join('\n').replace('完全相同。', '完全相同。只改一')}\n`);
  rig.write();
  await rig.settle();
  assert.equal(bodyLeft(rig), 99);
  rig.overlay.dispose();

  const centred = async (rows, md, typeset) => {
    const r = overlayRig(ctx, { screen: `${rows.join('\n')}\n`, messages: [md], typeset });
    await r.settle();
    return r;
  };
  // Both edges count. The same right edge with a deeper left edge (an indented block) pulls the axis
  // right: columns 2-21 put it on column 12 (60 px), columns 12-21 on column 17 (90 px).
  const flush = await centred(['  ABCDEFGHIJKLMNOPQRST', '', '  $$x+y$$', '', '  ABCDEFGHIJKLMNOPQRST'],
    'ABCDEFGHIJKLMNOPQRST\n\n$$x+y$$\n\nABCDEFGHIJKLMNOPQRST');
  assert.equal(bodyLeft(flush), 60);
  flush.overlay.dispose();
  const indented = await centred(['            ABCDEFGHIJ', '', '  $$x+y$$', '', '            ABCDEFGHIJ'],
    'ABCDEFGHIJ\n\n$$x+y$$\n\nABCDEFGHIJ');
  assert.equal(bodyLeft(indented), 90);
  indented.overlay.dispose();
  // Full lines centre it on the text column (column 21: 114 px, the cover's middle); a formula wider
  // than the room the axis leaves shifts only as far as it must (150 px at 1.21: centre 90.75 px in, its
  // left edge on its own column).
  const full = '上下两段都写满整行的文字一直到终端右边';
  const across = await centred([`  ${full}`, '', '  $$x+y$$', '', `  ${full}`], `${full}\n\n$$x+y$$\n\n${full}`);
  assert.equal(bodyLeft(across), 114);
  across.overlay.dispose();
  const broad = await centred(['  Short line above it.', '', '  $$x+y$$', '', '  Short line below it.'],
    'Short line above it.\n\n$$x+y$$\n\nShort line below it.',
    (tex, display, target) => { target.getBoundingClientRect = () => ({ width: display ? 150 : 40, height: 13 }); });
  assert.equal(bodyLeft(broad), 90.75);
  broad.overlay.dispose();
  // One axis for every formula on the screen, however far each sits from which text: the full row at
  // the top and the short row both count, (38*21 + 10*7) / 48 = 18.08, 18 columns, 96 px for both
  // blocks. Another block's raw TeX does not count, nor does anything from the input box frame down.
  const axisRows = [
    `  ${'X'.repeat(38)}`, ...Array(10).fill(''), '  ABCDEFGHIJ', '  $$x+y$$', '', '  $$\\alpha+\\beta+\\gamma+\\delta+z$$', '',
    `  ${'─'.repeat(30)} title ─`, `  ${'Y'.repeat(38)}`,
  ];
  const one = await centred(axisRows, 'ABCDEFGHIJ\n\n$$x+y$$\n\n$$\\alpha+\\beta+\\gamma+\\delta+z$$');
  assert.equal(one.nodes('is-display').length, 2, 'both blocks are typeset');
  assert.deepEqual([bodyLeft(one, `${12 * 13}px`), bodyLeft(one, `${14 * 13}px`)], [96, 96]);
  // Both are taller than a row at their natural size, but neither takes the blank row between them:
  // the upper one shrinks to its row, the lower one borrows the free row under it instead.
  assert.deepEqual(one.nodes('is-display').map((c) => [coverPos(c)[1], c.style.height]), [['156px', '13px'], ['182px', '26px']]);
  one.overlay.dispose();

  // A one-row display formula taller than its row takes the blank row above and below.
  const tall = '先写出比值的定义如下所示：\n\n$$\\frac{a}{b}$$\n\n其中分母不为零的情况成立。';
  const sized = (h) => (tex, display, target) => { target.getBoundingClientRect = () => ({ width: 40, height: display ? h : 12 }); };
  const lines = ['  先写出比值的定义如下所示：', '', '  $$\\frac{a}{b}$$', '', '  其中分母不为零的情况成立。'];
  const grow = overlayRig(ctx, { screen: `${lines.join('\n')}\n`, messages: [tall], typeset: sized(30) });
  await grow.settle();
  const cover = () => grow.nodes('is-display').map((c) => [coverPos(c)[1], c.style.height]);
  assert.deepEqual(cover(), [['13px', '39px']]);
  assert.equal(grow.nodes('ws-math-inplace-body')[0].style.transform, 'translate(-50%, -50%) scale(1.21)'); // natural: 36 of 39 px
  // Text appears in the row below: the formula keeps the row above only and shrinks to fit (26/30).
  lines[3] = '  另起一行。';
  grow.buffer.setText(`${lines.join('\n')}\n`);
  grow.write();
  await grow.settle();
  assert.deepEqual(cover(), [['13px', '26px']]);
  assert.match(grow.nodes('ws-math-inplace-body')[0].style.transform, /scale\(0\.86/);
  // At the top of the screen the row above is off-screen and counts as blank: it keeps its size and
  // runs off the screen instead of shrinking.
  const edge = overlayRig(ctx, { screen: '  $$\\frac{a}{b}$$\n\n  其中分母不为零的情况成立。\n', messages: [tall], typeset: sized(30) });
  await edge.settle();
  assert.deepEqual(edge.nodes('is-display').map((c) => [coverPos(c)[1], c.style.height]), [['-13px', '39px']]);
  edge.overlay.dispose();
  // No blank row on either side: too small to read, so it is marked instead.
  grow.buffer.setText(`${[lines[0], lines[2], lines[4]].join('\n')}\n`);
  grow.write();
  await grow.settle();
  assert.deepEqual(cover(), []);
  assert.equal(grow.nodes('ws-math-mark').length, 1);
  grow.overlay.dispose();
});

test('terminal math overlay: reflow masks stale OSC 8 targets but not cells outside the block', async (t) => {
  const ctx = loadVendoredMath();
  if (!ctx) { t.skip('vendor/dist not synced'); return; }
  const doc = createFakeDocument();
  const createElement = doc.createElement;
  const linkRect = { left: 5, right: 58, top: 2, bottom: 12, width: 53, height: 10 };
  const mathRect = { width: 12, height: 10 };
  doc.createElement = (tag) => {
    const el = createElement(tag);
    el.scrollWidth = 0;
    el.cloneNode = () => createElement(tag);
    el.getBoundingClientRect = () => el.classList.contains('ws-math-link') ? linkRect : mathRect;
    return el;
  };
  const message = 'See guide.py for $\\mathcal{O}$.';
  const rig = overlayRig(ctx, {
    screen: `  ${message}\n\nunchanged row\n`, messages: [message], document: doc,
    typeset: (_tex, _display, el) => { el.getBoundingClientRect = () => mathRect; },
  });
  const rawLine = rig.buffer.getLine;
  rig.buffer.getLine = (row) => {
    const line = rawLine(row);
    if (!line || row !== 0) return line;
    return { ...line, getCell: (col) => {
      const cell = line.getCell(col);
      return col >= 6 && col <= 13 ? { ...cell, extended: { urlId: 7 } } : cell;
    } };
  };
  let uri = 'file:///guide.py#L1';
  rig.term._core = { _oscLinkService: { getLinkData: () => ({ uri }) } };
  await rig.settle();
  assert.equal(rig.nodes('ws-math-block').length, 1, 'the test drives the actual reflow layer');
  assert.equal(rig.overlay.hitLink(8, 8)?.text, uri);
  assert.equal(rig.overlay.hitLink(180, 8), null, 'non-link cells inside the cover block xterm');
  assert.equal(rig.overlay.hitLink(8, 30), undefined, 'outside the cover xterm can hit-test');
  rig.term.modes.synchronizedOutputMode = true;
  uri = 'file:///guide.py#L2';
  rig.render(0, 0);
  assert.equal(rig.overlay.hitLink(8, 8), null, 'DEC 2026 must not open a stale visible link');
  rig.term.modes.synchronizedOutputMode = false;
  rig.render(0, 0);
  assert.equal(rig.overlay.hitLink(8, 8), null, 'same text with a new OSC 8 target blocks rather than falling through');
  await rig.settle();
  assert.equal(rig.overlay.hitLink(8, 8)?.text, uri, 'settled paint uses the current URI');
  rig.overlay.dispose();
});

test('terminal math overlay: the text axis is estimated per session', async (t) => {
  const ctx = loadVendoredMath();
  if (!ctx) { t.skip('vendor/dist not synced'); return; }
  let sid = 'a';
  let md = 'ABCDEFGHIJKLMNOPQRST\n\n$$x+y$$\n\nABCDEFGHIJKLMNOPQRST';
  const rig = overlayRig(ctx, {
    screen: `${['  ABCDEFGHIJKLMNOPQRST', '', '  $$x+y$$', '', '  ABCDEFGHIJKLMNOPQRST'].join('\n')}\n`,
    fetchSources: async () => ({ session: true, sid, stamp: sid, unchanged: false, messages: [md] }),
  });
  await rig.settle();
  const left = () => rig.nodes('ws-math-inplace-body')[0].style.left;
  assert.equal(left(), '60px'); // column 12
  // Another session in the same terminal: its rows alone set the axis (column 17), not a mix (13.5).
  sid = 'b';
  md = 'ABCDEFGHIJ\n\n$$x+y$$\n\nABCDEFGHIJ';
  rig.buffer.setText(`${['            ABCDEFGHIJ', '', '  $$x+y$$', '', '            ABCDEFGHIJ'].join('\n')}\n`);
  rig.write();
  await rig.settle(1600); // the trailing pass asks the transcript again
  await rig.settle();
  assert.equal(left(), '90px');
  rig.overlay.dispose();
});

test('terminal math overlay: scrolling moves the drawings in the same frame, keeps them past the edge, and never typesets again', async (t) => {
  const ctx = loadVendoredMath();
  if (!ctx) { t.skip('vendor/dist not synced'); return; }
  const message = '然后定义模型对反证的响应：\n\n\\[\n\\Delta_{\\mathrm{evidence}}\n=\ns(B,Y_A)-s(A,Y_A)\n\\]\n\n也就是说：保持候选答案完全相同。';
  const lines = [
    '  然后定义模型对反证的响应：', '', '  [', '  \\Delta_{\\mathrm{evidence}}', '', '  s(B,Y_A)-s(A,Y_A)', '  ]', '',
    '  也就是说：保持候选答案完全相同。', '', '', '', '',
  ];
  let typeset = 0;
  const rig = overlayRig(ctx, {
    screen: `${lines.join('\n')}\n`,
    messages: [message],
    typeset: (tex, display, target) => { typeset += 1; target.getBoundingClientRect = () => ({ width: 40, height: 12 }); },
  });
  await rig.settle();
  const cover = rig.nodes('is-display')[0];
  const show = (text) => { rig.buffer.setText(`${text.join('\n')}\n`); rig.render(); };
  assert.equal(coverPos(cover)[1], '26px');
  assert.equal(cover.style.top, undefined);
  const left = cover.childNodes[0].style.left;
  // Scrolled down two rows: the same cover moves with its text at once via GPU transform, never hidden.
  show(['', '', ...lines.slice(0, 11)]);
  assert.equal(coverPos(cover)[1], '52px');
  assert.equal(cover.style.top, undefined);
  assert.equal(cover.style.visibility, '');
  // A frame drawn in two writes: its rows blank out, then come back. Hidden, then shown again.
  show(['', '', ...lines.slice(0, 5), '', '', ...lines.slice(7, 11)]);
  assert.equal(cover.style.visibility, 'hidden');
  show(['', '', ...lines.slice(0, 11)]);
  assert.equal(cover.style.visibility, '');
  // The re-anchor finds it again and reuses the drawing: same node, same place, typeset once.
  await rig.settle();
  assert.deepEqual([rig.nodes('is-display')[0], coverPos(cover)[1], cover.childNodes[0].style.left, typeset], [cover, '52px', left, 1]);
  // Scrolled so that the first prose row is gone: the axis still counts it (rows seen in this session
  // stay in the estimate), so the formula does not move sideways.
  show(lines.slice(1));
  await rig.settle();
  assert.deepEqual([rig.nodes('is-display')[0], coverPos(cover)[1], cover.childNodes[0].style.left], [cover, '13px', left]);
  // Scrolled up past its first rows: it runs off the top of the screen, still drawn.
  show([...lines.slice(4), '', '', '', '']);
  assert.deepEqual([coverPos(cover)[1], cover.style.visibility], ['-26px', '']);
  // The locator cannot find the cut block, but its rows on screen still hold its text: kept.
  await rig.settle();
  assert.deepEqual([rig.nodes('is-display').length, rig.nodes('is-display')[0], typeset], [1, cover, 1]);
  // Other text in its cells: hidden at once, dropped by the next re-anchor.
  show(['', '  something else entirely', ...lines.slice(6), '', '', '', '']);
  assert.equal(cover.style.visibility, 'hidden');
  await rig.settle();
  assert.equal(rig.nodes('is-display').length, 0);
  rig.overlay.dispose();
});

test('terminal math overlay: stays off a selection until the next plain click or key, ignores right clicks, and redraws when the plan changes', async (t) => {
  const ctx = loadVendoredMath();
  if (!ctx) { t.skip('vendor/dist not synced'); return; }
  const winListeners = {};
  const message = 'The energy relation is shown below for reference.\n\n$$E=mc^2$$\n\nThat closes it.';
  const rig = overlayRig(ctx, {
    screen: 'The energy relation is shown below for\nreference.\n\n$$E=mc^2$$\n\nThat closes it.\n',
    messages: [message],
    window: {
      matchMedia: () => ({ matches: false }), innerWidth: 1000, innerHeight: 900,
      addEventListener: (type, fn) => { winListeners[type] = fn; }, removeEventListener() {},
    },
  });
  await rig.settle();
  assert.equal(rig.held(), false);
  assert.equal(rig.nodes('is-display').length, 1);
  // A right click opens a menu: the layer stays.
  rig.element.dispatch('pointerdown', { button: 2, clientX: 10, clientY: 10, pointerType: 'mouse' });
  assert.equal(rig.held(), false);
  // A press alone hides nothing; a drag past 4 px starts a selection: hidden from then on, past the
  // release, back after a key.
  rig.element.dispatch('pointerdown', { button: 0, clientX: 10, clientY: 10, pointerType: 'mouse' });
  assert.equal(rig.held(), false);
  rig.doc.dispatch('pointermove', { clientX: 13, clientY: 12 });
  assert.equal(rig.held(), false, 'within 4 px it is still a click');
  rig.doc.dispatch('pointermove', { clientX: 40, clientY: 12 });
  assert.equal(rig.held(), true);
  rig.doc.dispatch('pointerup', { clientX: 40, clientY: 12, detail: 1 });
  await rig.settle(400);
  assert.equal(rig.held(), true);
  rig.key();
  await rig.settle(160);
  assert.equal(rig.held(), false);
  // A double click selects a word: hidden until a plain click.
  rig.element.dispatch('pointerdown', { button: 0, clientX: 10, clientY: 10, pointerType: 'mouse' });
  rig.doc.dispatch('pointerup', { clientX: 10, clientY: 10, detail: 2 });
  await rig.settle(400);
  assert.equal(rig.held(), true);
  rig.element.dispatch('pointerdown', { button: 0, clientX: 10, clientY: 10, pointerType: 'mouse' });
  rig.doc.dispatch('pointerup', { clientX: 10, clientY: 10, detail: 1 });
  await rig.settle(160);
  assert.equal(rig.held(), false);
  // A touch swipe only scrolls: the formulas stay drawn the whole time, and re-anchoring goes on
  // under the finger. A touch held still for 400 ms selects: hidden from then on.
  rig.element.dispatch('pointerdown', { button: 0, clientX: 10, clientY: 10, pointerType: 'touch' });
  rig.doc.dispatch('pointermove', { clientX: 10, clientY: 80 });
  await rig.settle(600);
  assert.equal(rig.held(), false, 'not hidden during the swipe');
  const runs = rig.calls.length;
  rig.write();
  await rig.settle(1600); // the trailing pass asks the transcript
  await rig.settle(100);
  assert.ok(rig.calls.length > runs, 're-anchored (and asked the transcript) during the swipe');
  rig.doc.dispatch('pointerup', { clientX: 10, clientY: 80 });
  await rig.settle(160);
  assert.equal(rig.held(), false);
  rig.element.dispatch('pointerdown', { button: 0, clientX: 10, clientY: 10, pointerType: 'touch' });
  rig.timers.advance(350);
  assert.equal(rig.held(), false);
  rig.timers.advance(100);
  assert.equal(rig.held(), true, 'a long press hides it before the release');
  rig.doc.dispatch('pointerup', { clientX: 10, clientY: 10 });
  await rig.settle(400);
  assert.equal(rig.held(), true);
  rig.key();
  await rig.settle(160);
  // An xterm selection holds the layer until it is cleared.
  rig.select(true);
  assert.equal(rig.held(), true);
  rig.select(false);
  await rig.settle(160);
  assert.equal(rig.held(), false);
  // A press whose release is lost (window blur) does not hide the layer for good.
  rig.element.dispatch('pointerdown', { button: 0, clientX: 10, clientY: 10, pointerType: 'mouse' });
  winListeners.blur();
  await rig.settle(160);
  assert.equal(rig.held(), false);
  // Text now shares the display formula's row: same cells, but it no longer owns the row.
  rig.buffer.setText('The energy relation is shown below for\nreference.\n\n$$E=mc^2$$ (1)\n\nThat closes it.\n');
  rig.write();
  await rig.settle();
  assert.equal(rig.nodes('is-display').length, 0);
  assert.equal(rig.nodes('ws-math-mark').length, 1);
  rig.overlay.dispose();
});

test('terminal math overlay: the trailing pass always asks the transcript, failures back off, a hidden page waits', async (t) => {
  const ctx = loadVendoredMath();
  if (!ctx) { t.skip('vendor/dist not synced'); return; }
  const message = 'The quantity $a_1 + b_1$ is the first pair here.';
  const screen = 'The quantity $a_1 + b_1$ is the first pair here.\n';
  // The settled pass fetches at 80 ms; the trailing pass 1.42 s later is inside the 1.5 s allowance
  // and still fetches (the answer lands at message end, often right after the settled pass).
  const rig = overlayRig(ctx, { screen, messages: [message] });
  await rig.settle();
  const start = rig.calls[0][0];
  await rig.settle(1500 - 80);
  assert.deepEqual(rig.calls.map(([at]) => at - start), [0, 1420]);
  // Ordinary passes stay throttled.
  rig.write();
  await rig.settle();
  assert.equal(rig.calls.length, 2);
  rig.overlay.dispose();
  // A failed check retries after 1.5 s, then 3 s, then 6 s. The trailing pass at 1.42 s is one
  // more try, so the first retry waits for the 500 ms forced-fetch floor; subsequent retries back off.
  let fail = 4;
  const times = [];
  const timersRig = overlayRig(ctx, {
    screen, messages: [message],
    fetchSources: async () => {
      times.push(timersRig?.timers.now);
      if (fail-- > 0) throw new Error('offline');
      return { session: true, stamp: 's', unchanged: false, messages: [message] };
    },
  });
  for (let i = 0; i < 240; i++) await timersRig.settle(50);
  // Each retry is timed from when the failure is seen (here up to one 50 ms step after the call).
  assert.equal(times.length, 5);
  assert.equal(times[1] - times[0], 1420, 'trailing pass');
  assert.equal(times[2] - times[1], 500, 'first retry respects the floor after the trailing pass');
  assert.equal(times[3] - times[2], 3000);
  assert.equal(times[4] - times[3], 6000);
  assert.equal(timersRig.nodes('ws-math-inplace').length, 1);
  timersRig.overlay.dispose();
  // A hidden page neither fetches nor paints; it catches up when shown.
  const doc = createFakeDocument({ visibilityState: 'hidden' });
  const hiddenRig = overlayRig(ctx, { screen, messages: [message], document: doc });
  await hiddenRig.settle(5000);
  assert.equal(hiddenRig.calls.length, 0);
  doc.visibilityState = 'visible';
  doc.dispatch('visibilitychange');
  await hiddenRig.settle();
  assert.equal(hiddenRig.calls.length, 1);
  assert.equal(hiddenRig.nodes('ws-math-inplace').length, 1);
  hiddenRig.overlay.dispose();
});

test('terminal math overlay: disjoint formula-free screens do not force fetches, and forced checks share a 500 ms floor', async (t) => {
  const ctx = loadVendoredMath();
  if (!ctx) { t.skip('vendor/dist not synced'); return; }
  const page = (n) => Array.from({ length: 6 }, (_, i) => `Plain output on page ${n}, row ${i}`).join('\n') + '\n';
  const requests = [];
  const rig = overlayRig(ctx, {
    screen: page(0),
    fetchSources: async () => {
      requests.push(rig.timers.now);
      // Fresh bodies for the same SID must not repeatedly open a new throttle epoch.
      return { session: true, sid: 'one', stamp: String(requests.length), messages: [] };
    },
    fetchAllSources: async () => ({ windows: [
      { i: 1, sid: 'one', stamp: '1', messages: [] },
      { i: 2, sid: 'two', stamp: '2', messages: [] },
    ] }),
  });
  t.after(() => rig.overlay.dispose());
  await rig.settle();
  await rig.overlay.preload({ force: true });
  assert.equal(rig.overlay.matches.length, 0);
  for (let i = 1; i <= 10; i++) {
    rig.buffer.setText(page(i));
    rig.write();
    rig.render();
    await rig.settle(80);
  }
  assert.equal(requests.length, 1, 'unidentified redraws never force a transcript fetch');

  rig.overlay.refresh();
  await rig.settle(0);
  assert.equal(requests.length, 2);
  for (let i = 0; i < 6; i++) {
    rig.overlay.refresh();
    await rig.settle(80);
  }
  assert.equal(requests.length, 2, 'same-session force requests are coalesced inside the floor');
  await rig.settle(20);
  assert.equal(requests.length, 3);
  assert.equal(requests[2] - requests[1], 500);
});

test('terminal math overlay: multi-row input echo does not re-anchor, but conversation output and scroll still do', async (t) => {
  const ctx = loadVendoredMath();
  if (!ctx) { t.skip('vendor/dist not synced'); return; }
  const message = 'The quantity $a_1 + b_1$ is the first pair.';
  const screen = (input, row = 'The next answer is not on-screen yet.') => [
    message, row, '', '─'.repeat(32), `❯ ${input}`, '  Wrapped input', '  Footer', '',
  ].join('\n');
  const nextMessage = 'Now the answer uses $c_2 + d_2$.';
  const rig = overlayRig(ctx, { screen: screen('prompt'), messages: [message, nextMessage] });
  t.after(() => rig.overlay.dispose());
  let reads = 0;
  const getLine = rig.buffer.getLine;
  rig.buffer.getLine = (r) => { reads += 1; return getLine(r); };
  rig.key(); // The first parsed batch is still eligible for normal discovery.
  rig.write();
  await rig.settle();
  assert.equal(rig.layer().style.height, '39px', 'the first three rows are conversation content');
  assert.equal(rig.overlay.matches.length, 1);
  await rig.settle(1420); // The initial trailing check is independent of typing.
  reads = 0;
  for (let i = 0; i < 5; i++) {
    rig.key();
    rig.buffer.setText(screen(`char ${i}`));
    rig.write(); // xterm parses first; its render callback classifies the dirty range.
    rig.render(3, 6);
    await rig.settle(80);
  }
  await rig.settle(1500);
  assert.equal(reads, 0, 'no immediate, settled, or trailing grid scan for input echo');
  assert.equal(rig.calls.length, 2, 'typing did not extend or create transcript activity');

  rig.key();
  rig.buffer.setText(screen('typing while output arrives', nextMessage));
  rig.write();
  rig.render(1, 1);
  await rig.settle();
  assert.equal(rig.overlay.matches.length, 2, 'a parsed conversation repaint re-anchors while typing');

  reads = 0;
  rig.data();
  rig.scroll();
  rig.render(3, 6);
  await rig.settle();
  assert.ok(reads > 0, 'an input-only repaint never suppresses separate scroll activity');
});

test('terminal math overlay: WebKit fallback prewarm waits for both its slice delay and a quiet input interval', async (t) => {
  const ctx = loadVendoredMath();
  if (!ctx) { t.skip('vendor/dist not synced'); return; }
  const active = 'The quantity $a_1 + b_1$ is the first pair.';
  const neighbor = 'The next quantity is $c_2 + d_2$ here.';
  const typesetCalls = [];
  const rig = overlayRig(ctx, {
    screen: `${active}\n`, messages: [active, neighbor],
    window: { requestAnimationFrame() {} }, // No requestIdleCallback, as in WebKit.
    typeset: (tex, _display, target) => {
      typesetCalls.push(tex);
      target.getBoundingClientRect = () => ({ width: 40, height: 12 });
    },
  });
  t.after(() => rig.overlay.dispose());
  await rig.settle();
  assert.deepEqual(typesetCalls, ['a_1 + b_1']);
  await rig.settle(249);
  assert.deepEqual(typesetCalls, ['a_1 + b_1'], 'fallback is not an aggressive 60 ms timer');

  rig.key();
  await rig.settle(400);
  rig.data(); // IME/paste can emit onData without an onKey event.
  await rig.settle(499);
  assert.deepEqual(typesetCalls, ['a_1 + b_1'], 'queued slices stay paused as typing continues');
  await rig.settle(1);
  assert.ok(typesetCalls.includes('c_2 + d_2'), 'queued work resumes after 500 ms quiet');
});

test('terminal math overlay: a typesetter that is still loading is retried, and a press during a fetch keeps the layer away', async (t) => {
  const ctx = loadVendoredMath();
  if (!ctx) { t.skip('vendor/dist not synced'); return; }
  const message = 'The quantity $a_1 + b_1$ is the first pair here.';
  let ready = false;
  let release = null;
  const rig = overlayRig(ctx, {
    screen: 'The quantity $a_1 + b_1$ is the first pair here.\n',
    messages: [message],
    typeset: (tex, display, target) => {
      if (!ready) throw new Error('KaTeX is not loaded');
      target.getBoundingClientRect = () => ({ width: 40, height: 12 });
    },
    fetchSources: (since) => new Promise((resolve) => {
      release = () => resolve({ session: true, stamp: 's', unchanged: false, messages: [message] });
      if (since === '') release();
    }),
  });
  await rig.settle();
  assert.equal(rig.nodes('ws-math-mark').length, 1, 'not loaded yet: marked, not remembered as broken');
  release = null;
  await rig.settle(500);
  ready = true;
  rig.overlay.refresh();
  await rig.settle(0);
  // The refresh is waiting on the transcript; a press starts meanwhile.
  assert.ok(release, 'the refresh has started a new fetch');
  rig.element.dispatch('pointerdown', { button: 0, clientX: 10, clientY: 10, pointerType: 'mouse' });
  release();
  await rig.settle(0);
  assert.deepEqual([rig.nodes('ws-math-mark').length, rig.nodes('ws-math-inplace').length], [1, 0],
    'the fetch finishing does not repaint under a press that may become a selection');
  rig.doc.dispatch('pointerup', { clientX: 10, clientY: 10, detail: 1 });
  await rig.settle(160);
  assert.equal(rig.held(), false);
  assert.equal(rig.nodes('ws-math-inplace').length, 1);
  rig.overlay.dispose();
});

test('terminal math overlay: the hover card touches its formula, survives crossing to it, keeps focus and stays on screen', async (t) => {
  const ctx = loadVendoredMath();
  if (!ctx) { t.skip('vendor/dist not synced'); return; }
  const message = 'The quantity $a_1 + b_1$ is the first pair here.';
  const rig = overlayRig(ctx, {
    screen: 'The quantity $a_1 + b_1$ is the first pair here.\n\n\n',
    messages: [message],
    window: { matchMedia: (q) => ({ matches: q === '(any-pointer: fine)' }), innerWidth: 650, innerHeight: 900 },
  });
  await rig.settle();
  rig.element.dispatch('mousemove', { clientX: 80, clientY: 6 });
  rig.timers.advance(260);
  const card = rig.doc.querySelector('.ws-math-pop');
  assert.ok(card);
  assert.equal(card.style.top, '13px', 'starts right under the formula row');
  // The fake card is 600 px wide: in a 650 px viewport it moves left from x=78 to 650-600-4.
  assert.equal(card.style.left, '46px', 'clamped inside the viewport');
  // Crossing other cells towards the card does not drop it at once; entering it keeps it.
  rig.element.dispatch('mousemove', { clientX: 10, clientY: 20 });
  rig.timers.advance(100);
  card.dispatch('mouseenter');
  rig.timers.advance(400);
  assert.ok(rig.doc.querySelector('.ws-math-pop'));
  const copyButton = card.querySelector('.ws-math-pop-copy');
  assert.equal(copyButton.dispatch('mousedown').defaultPrevented, true, 'the copy button does not take focus');
  // Leaving to a plain cell drops it after the grace time.
  card.dispatch('mouseleave', { relatedTarget: rig.element });
  rig.timers.advance(300);
  assert.equal(rig.doc.querySelector('.ws-math-pop'), null);
  rig.overlay.dispose();
});

test('terminal math overlay: batches layout reads, pools detached covers, skips mousemove reflow and lazy-checks onRender', async (t) => {
  const ctx = loadVendoredMath();
  if (!ctx) { t.skip('vendor/dist not synced'); return; }
  const ops = [];
  let typesetCount = 0;
  let matchMediaCalls = 0;
  let screenRectCalls = 0;
  const fineListeners = new Set();
  const doc = createFakeDocument();
  const fontListeners = new Map();
  doc.fonts = {
    addEventListener: (type, fn) => { fontListeners.set(type, fn); },
    removeEventListener: (type) => { fontListeners.delete(type); },
  };
  const message = 'First $a_1 + b_1$ and second $c_2 + d_2$ and third $e_3 + f_3$ done.';
  const screen = 'First $a_1 + b_1$ and second $c_2 + d_2$\nand third $e_3 + f_3$ done.\n\n\n';
  const rig = overlayRig(ctx, {
    screen,
    messages: [message],
    document: doc,
    window: {
      matchMedia: (q) => {
        matchMediaCalls += 1;
        return {
          matches: q === '(any-pointer: fine)',
          addEventListener: (_t, fn) => fineListeners.add(fn),
          removeEventListener: (_t, fn) => fineListeners.delete(fn),
        };
      },
      innerWidth: 1000,
      innerHeight: 900,
    },
    typeset: (tex, display, target) => {
      typesetCount += 1;
      ops.push(`typeset:${tex}`);
      target.getBoundingClientRect = () => {
        ops.push(`measure:${tex}`);
        return { width: 40, height: 12 };
      };
    },
  });
  const screenEl = rig.element.querySelector('.xterm-screen');
  const origRect = screenEl.getBoundingClientRect;
  screenEl.getBoundingClientRect = () => { screenRectCalls += 1; return origRect(); };

  await rig.settle();
  // All 3 formulas must be typeset and attached in Pass 1 before ANY getBoundingClientRect() read in Pass 2.
  const firstMeasure = ops.findIndex((o) => o.startsWith('measure:'));
  const lastTypeset = ops.findLastIndex((o) => o.startsWith('typeset:'));
  assert.ok(firstMeasure > lastTypeset && firstMeasure === 3, `expected all typesets before first measure: ${ops.join(', ')}`);
  assert.equal(typesetCount, 3);

  // Zero-reflow mousemove: screenRect & matchMedia cached after paint.
  const rectBeforeMove = screenRectCalls;
  const mediaBeforeMove = matchMediaCalls;
  for (let i = 0; i < 15; i++) rig.element.dispatch('mousemove', { clientX: 20 + i * 3, clientY: 6 });
  assert.equal(screenRectCalls, rectBeforeMove, 'mousemove must reuse cached screenRect');
  assert.equal(matchMediaCalls, mediaBeforeMove, 'mousemove must reuse cached fine-pointer media query');

  // Lazy onRender: cursor blink on an uncovered row (row 3) reads 0 buffer lines.
  const origGetLine = rig.buffer.getLine;
  let lineReads = 0;
  rig.buffer.getLine = (y) => { lineReads += 1; return origGetLine(y); };
  rig.render(3, 3);
  assert.equal(lineReads, 0, 'unrelated row repaint should read zero buffer lines');
  rig.buffer.getLine = origGetLine;

  // Detached coverPool reuse: drop formulas off-screen, then bring them back -> same DOM cover reused, 0 re-typesets.
  const firstCovers = rig.nodes('ws-math-inplace');
  assert.equal(firstCovers.length, 3);
  rig.buffer.setText('completely unrelated output\n\n\n\n');
  rig.write();
  await rig.settle();
  assert.equal(rig.nodes('ws-math-inplace').length, 0);
  rig.buffer.setText(screen);
  rig.write();
  await rig.settle();
  const restoredCovers = rig.nodes('ws-math-inplace');
  assert.equal(restoredCovers.length, 3);
  assert.deepEqual(restoredCovers, firstCovers, 'pooled covers reused across scroll-out / scroll-back');
  assert.equal(typesetCount, 3, 'never re-typeset when coverPool holds the cover');

  // Font loadingdone ignores non-KaTeX terminal font batches, but re-measures on KaTeX faces.
  const measuresBefore = ops.filter((o) => o.startsWith('measure:')).length;
  fontListeners.get('loadingdone')?.({ fontfaces: [{ family: 'Sarasa Term SC' }] });
  await rig.settle();
  assert.equal(ops.filter((o) => o.startsWith('measure:')).length, measuresBefore, 'non-KaTeX font load skipped');
  fontListeners.get('loadingdone')?.({ fontfaces: [{ family: 'KaTeX_Main' }] });
  await rig.settle();
  assert.equal(ops.filter((o) => o.startsWith('measure:')).length, measuresBefore + 3, 'KaTeX font load re-measures');

  rig.overlay.dispose();
});

test('terminal math overlay: virtual overscan parks/restores in 0 ms, clips above input box, guards DEC 2026, and paints scrolled rows on rAF with prewarm', async (t) => {
  const ctx = loadVendoredMath();
  if (!ctx) { t.skip('vendor/dist not synced'); return; }

  // 1. detectScrollDelta: downward scroll, upward scroll, stationary edit, disjoint jump.
  const whereOf = (lines) => {
    const m = new Map();
    lines.forEach((l, i) => { const a = m.get(l) ?? []; a.push(i); m.set(l, a); });
    return m;
  };
  const docLines = Array.from({ length: 14 }, (_, i) => (i % 4 === 3 ? '' : `Line ${i}: distinct prose content ${i * 17}`));
  const view0 = docLines.slice(0, 8);
  const viewDown3 = docLines.slice(3, 11);
  assert.equal(detectScrollDelta(view0, viewDown3, whereOf(viewDown3)), -3);
  assert.equal(detectScrollDelta(viewDown3, docLines.slice(1, 9), whereOf(docLines.slice(1, 9))), 2);
  const edited = view0.slice();
  edited[2] = 'Line 2: edited in place';
  assert.equal(detectScrollDelta(view0, edited, whereOf(edited)), 0);
  const disjoint = Array.from({ length: 8 }, (_, i) => `Completely other page row ${i}`);
  assert.equal(detectScrollDelta(view0, disjoint, whereOf(disjoint)), 0);

  // 2. planReflowBands keeps non-blockquote items independent and skips premature edge-clipped bands without hardFail.
  const ex = createMathExtractor({ markdownIt: ctx.markdownit, mathSplit: ctx.MathSplit });
  const twoItemsMd = '- First item with $a_1 + b_1 + c_1$ here.\n- Second item with $x_1 + y_1 + z_1$ here.';
  const twoItemsScreen = [
    '  - First item with $a_1 + b_1 + c_1$ here.',
    '  - Second item with $x_1 + y_1 + z_1$ here.',
  ].join('\n');
  const twoBuf = fakeBuffer(`${twoItemsScreen}\n`);
  const twoTerm = { cols: 60, rows: twoBuf.rowsOf, options: { fontFamily: 'monospace' }, buffer: { active: twoBuf } };
  const twoTheme = { bg: '#000', fg: '#fff' };
  const twoMetas = classifyRows(twoTerm, twoBuf.rowsOf, twoTheme, () => twoTheme);
  const twoMatches = locateFormulas(screenIndex(twoBuf, twoBuf.rowsOf, 60), [twoItemsMd], ex);
  const { bands: sepBands } = planReflowBands(twoMetas, twoMatches, new Set(twoMatches), 60, { hardFailMatches: new Set(twoMatches) });
  assert.equal(sepBands.length, 2, 'non-blockquote list items form independent bands');
  const edgeScreen = [
    '    continued clipped prose with $a_1 + b_1 + c_1$ here.',
    '  normal row',
  ].join('\n');
  const edgeBuf = fakeBuffer(`${edgeScreen}\n`);
  const edgeTerm = { cols: 60, rows: edgeBuf.rowsOf, options: { fontFamily: 'monospace' }, buffer: { active: edgeBuf } };
  const edgeMetas = classifyRows(edgeTerm, edgeBuf.rowsOf, twoTheme, () => twoTheme);
  const edgeMatches = locateFormulas(screenIndex(edgeBuf, edgeBuf.rowsOf, 60), ['continued clipped prose with $a_1 + b_1 + c_1$ here.'], ex);
  assert.equal(
    planReflowBands(edgeMetas, edgeMatches, new Set(edgeMatches), 60, { hardFailMatches: new Set() }).bands.length,
    0,
    'edge-clipped band without hard-fail waits until fully scrolled into view',
  );
  assert.equal(
    planReflowBands(edgeMetas, edgeMatches, new Set(edgeMatches), 60, { hardFailMatches: new Set(edgeMatches) }).bands.length,
    1,
    'edge-clipped band with hard-fail still reflows',
  );

  // 3. Full overlay: endRow clipping, 0 ms overscan park & restore, DEC 2026 guard, rAF scroll paint + idle prewarm.
  const msg0 = 'Message zero lead.\n\n$$\\alpha_0 + \\beta_0$$\n\nMessage zero tail.';
  const msg1 = 'Message one lead.\n\n$$\\gamma_1 + \\delta_1$$\n\nMessage one tail.';
  const allRows = [
    '  Message zero lead.',
    '',
    '  $$\\alpha_0 + \\beta_0$$',
    '',
    '  Message zero tail.',
    '  Spacer alpha line for scroll tracking',
    '  Spacer beta line for scroll tracking',
    '  Spacer gamma line for scroll tracking',
    '  Spacer delta line for scroll tracking',
    '  Spacer epsilon line for scroll tracking',
    '  Message one lead.',
    '',
    '  $$\\gamma_1 + \\delta_1$$',
    '',
    '  Message one tail.',
  ];
  const inputBox = [`  ${'─'.repeat(30)}`, '  ❯ prompt'];
  const viewAt = (offset) => `${[...allRows.slice(offset, offset + 7), ...inputBox].join('\n')}\n`;

  let rafId = 0;
  const rafQueue = new Map();
  let idleId = 0;
  const idleQueue = new Map();
  const win = {
    matchMedia: () => ({ matches: false }),
    innerWidth: 1000,
    innerHeight: 900,
    requestAnimationFrame(fn) { assert.equal(this, win); const id = ++rafId; rafQueue.set(id, fn); return id; },
    cancelAnimationFrame(id) { assert.equal(this, win); rafQueue.delete(id); },
    requestIdleCallback(fn) { assert.equal(this, win); const id = ++idleId; idleQueue.set(id, fn); return id; },
    cancelIdleCallback(id) { assert.equal(this, win); idleQueue.delete(id); },
  };
  const flushRaf = () => { const fns = [...rafQueue.values()]; rafQueue.clear(); fns.forEach((fn) => fn()); };
  const flushIdle = () => { const fns = [...idleQueue.values()]; idleQueue.clear(); fns.forEach((fn) => fn()); };

  const typesetCalls = [];
  const rig = overlayRig(ctx, {
    screen: viewAt(0),
    messages: [msg0, msg1],
    window: win,
    typeset: (tex, display, target) => {
      typesetCalls.push(tex);
      target.getBoundingClientRect = () => ({ width: 40, height: 12 });
    },
  });

  await rig.settle();
  // Layer clips strictly above the bottom input box (7 content rows * 13 px = 91 px).
  assert.equal(rig.layer().style.bottom, 'auto');
  assert.equal(rig.layer().style.height, '91px');
  const cover0 = rig.nodes('is-display')[0];
  assert.ok(cover0);
  // Display formula (12 * 1.21 = 14.52 > 13 px) borrows blank rows 1 and 3 -> starts at row 1 (13 px).
  assert.equal(coverPos(cover0)[1], '13px');
  assert.deepEqual(typesetCalls, ['\\alpha_0 + \\beta_0']);

  // Idle prewarm extracts and pre-typesets neighbor message 1 before we even scroll to it.
  flushIdle();
  assert.ok(typesetCalls.includes('\\gamma_1 + \\delta_1'), 'idle prewarm cached neighbor formula template');
  const callsBeforeScroll = rig.calls.length;

  // DEC 2026 synchronized output mode suppresses onRender mid-frame updates.
  rig.term.modes.synchronizedOutputMode = true;
  rig.buffer.setText(viewAt(4));
  rig.render();
  assert.equal(rig.nodes('is-display').length, 1, 'DEC 2026 sync frame never hides/parks mid-write');
  assert.equal(cover0.style.visibility, '');
  rig.term.modes.synchronizedOutputMode = false;

  // Now commit the scroll down 4 rows (msg0 rows 1..3 -> -3..-1 -> completely off-screen -> parked in overscan).
  rig.render();
  assert.equal(rig.nodes('is-display').length, 0, 'scrolled-off cover parked out of live layer');
  const getLine = rig.buffer.getLine;
  let reads = 0;
  rig.buffer.getLine = (r) => { reads += 1; return getLine(r); };
  rig.render(4, 4);
  assert.equal(reads, 0, 'a narrow unrelated repaint does not inspect the grid with parked covers');
  rig.buffer.getLine = getLine;

  // Scroll further down to offset 8: msg1 enters screen -> rAF paintCached renders msg1 with 0 fetchSources!
  rig.buffer.setText(viewAt(8));
  rig.render();
  assert.ok(rafQueue.size > 0, 'scroll queued a 1-frame rAF paint');
  flushRaf();
  assert.equal(rig.calls.length, callsBeforeScroll, 'rAF scroll paint reuses cached transcript (0 fetches)');
  assert.equal(rig.nodes('is-display').length, 1, 'msg1 rendered in 1 animation frame');
  const cover1 = rig.nodes('is-display')[0];
  assert.equal(coverPos(cover1)[1], '39px');

  // Scroll back up to offset 1 (msg0 returns to rows 0..2, msg1 leaves screen):
  // BEFORE any rAF or settle(), onRender restores the EXACT SAME cover0 DOM node at 0 ms!
  rig.buffer.setText(viewAt(4));
  rig.render();
  rig.buffer.setText(viewAt(1));
  rig.render();
  assert.equal(rig.nodes('is-display').length, 1, '0 ms overscan restore on scroll-back');
  assert.equal(rig.nodes('is-display')[0], cover0, 'exact same cover0 DOM node restored from overscan');
  assert.equal(coverPos(cover0)[1], '0px', 'restored at exact shifted Y coordinate');
  assert.equal(cover0.style.visibility, '');

  // Scroll back to offset 0: cover0 shifts cleanly to 13 px.
  rig.buffer.setText(viewAt(0));
  rig.render();
  assert.equal(rig.nodes('is-display')[0], cover0);
  assert.equal(coverPos(cover0)[1], '13px');

  // Big disjoint jump (zero overlap) -> settle parks cover0, jumping back restores cover0 in 0 ms!
  const jumpLines = `${[...Array.from({ length: 7 }, (_, i) => `  Unrelated jump page row ${i}`), ...inputBox].join('\n')}\n`;
  rig.buffer.setText(jumpLines);
  rig.render();
  await rig.settle();
  assert.equal(rig.nodes('is-display').length, 0);
  rig.buffer.setText(viewAt(0));
  rig.render();
  assert.equal(rig.nodes('is-display').length, 1, '0 ms restore after PageUp jump back');
  assert.equal(rig.nodes('is-display')[0], cover0);
  rig.overlay.dispose();
});

test('terminal math overlay: preloads all open windows, pre-warms templates in idle slices, switches in 1 rAF on first entry and 0 ms on return', async (t) => {
  const ctx = loadVendoredMath();
  if (!ctx) { t.skip('vendor/dist not synced'); return; }
  const msg1 = 'Window one lead.\n\n$$\\alpha_1 + \\beta_1$$\n\nWindow one tail.';
  const msg2 = 'Window two lead.\n\n$$\\gamma_2 + \\delta_2$$\n\nWindow two tail.';
  const win1Screen = ['  Window one lead.', '', '  $$\\alpha_1 + \\beta_1$$', '', '  Window one tail.', '', ''].join('\n') + '\n';
  const win2Screen = ['  Window two lead.', '', '  $$\\gamma_2 + \\delta_2$$', '', '  Window two tail.', '', ''].join('\n') + '\n';

  let rafId = 0;
  const rafQueue = new Map();
  let idleId = 0;
  const idleQueue = new Map();
  const win = {
    matchMedia: () => ({ matches: false }),
    innerWidth: 1000,
    innerHeight: 900,
    requestAnimationFrame(fn) { assert.equal(this, win); const id = ++rafId; rafQueue.set(id, fn); return id; },
    cancelAnimationFrame(id) { assert.equal(this, win); rafQueue.delete(id); },
    requestIdleCallback(fn) { assert.equal(this, win); const id = ++idleId; idleQueue.set(id, fn); return id; },
    cancelIdleCallback(id) { assert.equal(this, win); idleQueue.delete(id); },
  };
  const flushRaf = () => { const fns = [...rafQueue.values()]; rafQueue.clear(); fns.forEach((fn) => fn()); };
  const flushIdle = () => {
    for (let guard = 0; guard < 10 && idleQueue.size; guard++) {
      const fns = [...idleQueue.values()];
      idleQueue.clear();
      fns.forEach((fn) => fn({ timeRemaining: () => 16 }));
    }
  };

  let activeWindow = 1;
  const fetchCalls = [];
  const preloadCalls = [];
  const typesetCalls = [];
  const rig = overlayRig(ctx, {
    screen: win1Screen,
    messages: [msg1],
    window: win,
    fetchSources: async (since) => {
      fetchCalls.push([activeWindow, since]);
      if (activeWindow === 1) {
        return since === 'st-1'
          ? { session: true, sid: 's1', stamp: 'st-1', unchanged: true, messages: [] }
          : { session: true, sid: 's1', stamp: 'st-1', unchanged: false, messages: [msg1] };
      }
      return { session: true, sid: 's2', stamp: 'st-2', unchanged: false, messages: [msg2] };
    },
    fetchAllSources: async (known) => {
      preloadCalls.push(known);
      return {
        ok: true,
        windows: [
          { i: 1, active: activeWindow === 1, sid: 's1', stamp: 'st-1', unchanged: known.s1 === 'st-1', partial: false, messages: known.s1 === 'st-1' ? [] : [msg1] },
          { i: 2, active: activeWindow === 2, sid: 's2', stamp: 'st-2', unchanged: known.s2 === 'st-2', partial: true, messages: known.s2 === 'st-2' ? [] : [msg2] },
        ],
      };
    },
    typeset: (tex, _display, target) => {
      typesetCalls.push(tex);
      target.getBoundingClientRect = () => ({ width: 40, height: 12 });
    },
  });

  // Initial paint on window 1, then preload all open windows + idle prewarm of window 2.
  await rig.settle();
  const cover1 = rig.nodes('is-display')[0];
  assert.ok(cover1);
  assert.deepEqual(typesetCalls, ['\\alpha_1 + \\beta_1']);
  await rig.overlay.preload({ force: true });
  flushIdle();
  assert.equal(preloadCalls.length, 1, 'multi-window preload ran once');
  assert.deepEqual(preloadCalls[0], { s1: 'st-1' }, 'preload sends already-known active stamp');
  assert.ok(typesetCalls.includes('\\gamma_2 + \\delta_2'), 'window 2 formula pre-typeset before switching');

  // Click window 2 (selectWindow): window 1 cover stays intact until tmux actually repaints window 2 (zero flash).
  const fetchesBeforeSwitch = fetchCalls.length;
  rig.overlay.selectWindow(2);
  assert.equal(rig.nodes('is-display')[0], cover1, 'window 1 stays visible until window 2 arrives');

  // Tmux paints window 2 -> 1 rAF renders window 2 from preloaded messages with 0 network wait!
  activeWindow = 2;
  rig.buffer.setText(win2Screen);
  rig.render();
  flushRaf();
  assert.equal(fetchCalls.length, fetchesBeforeSwitch, 'first entry into preloaded window 2 needs 0 fetches');
  assert.equal(rig.nodes('is-display').length, 1);
  const cover2 = rig.nodes('is-display')[0];
  assert.notEqual(cover2, cover1);

  // Background settle silently upgrades window 2 from partial:true using since='' (bypassing SOURCE_MIN_MS!).
  await rig.settle();
  assert.equal(fetchCalls.length, fetchesBeforeSwitch + 1);
  assert.deepEqual(fetchCalls.at(-1), [2, ''], 'partial preloaded window upgrades with empty since');

  // Pure keyboard switch back to window 1 (no selectWindow call!): onRender restores the EXACT SAME
  // cover1 DOM node from window 1's per-session overscan in 0 ms (before rAF or settle!).
  activeWindow = 1;
  rig.buffer.setText(win1Screen);
  rig.render();
  assert.equal(rig.nodes('is-display').length, 1, '0 ms restore on keyboard switch back to window 1');
  assert.equal(rig.nodes('is-display')[0], cover1, 'exact same cover1 DOM node restored from per-session overscan');
  assert.equal(cover1.style.visibility, '');
  rig.overlay.dispose();
});

test('terminal math hardening: ownership invariants, bg/invisible/punct/tag, 2D fit & backtracking, input-box vs HR, scroll confidence, and stale-fetch/link guards', async (t) => {
  const ctx = loadVendoredMath();
  if (!ctx) { t.skip('vendor/dist not synced'); return; }
  const ex = createMathExtractor({ markdownIt: ctx.markdownit, mathSplit: ctx.MathSplit });

  const theme = { bg: '#1e1e1e', fg: '#ddd' };
  const doc = createFakeDocument();
  const makeStyledCell = (ch, w = 1, { bg = '#1e1e1e', fg = '#ddd', invisible = false, strikethrough = false } = {}) => ({
    getChars: () => ch,
    getWidth: () => w,
    isBold: () => false,
    isItalic: () => false,
    isDim: () => false,
    isUnderline: () => false,
    isInvisible: () => invisible,
    isStrikethrough: () => strikethrough,
    _bg: bg,
    _fg: fg,
  });

  // 1. Inline-code-at-row-start must NOT split a wrapped paragraph or tint the whole block bg;
  //    SGR 8 invisible cells must NOT re-appear; consecutive closing punctuation `），` stays glued.
  const lines1 = [
    '  - First line wraps cleanly right up to the edge with $x_1$ and code',
    '    foo_bar continues the same bullet with（参见 $y_2$），and SECRET.',
  ];
  const makeStyledBuf = (rows, styleFn) => ({
    viewportY: 0,
    getLine: (y) => {
      const str = rows[y] ?? '';
      const cells = [];
      let col = 0;
      for (let i = 0; i < str.length; i++) {
        const ch = str[i];
        const w = /[ᄀ-ᅟ⺀-꓏가-힣豈-﫿︰-﹏＀-｠￠-￦]/.test(ch) ? 2 : 1;
        cells[col] = makeStyledCell(ch, w, styleFn(y, col, ch, i));
        if (w === 2) cells[col + 1] = makeStyledCell('', 0, {});
        col += w;
      }
      return { getCell: (c) => cells[c] ?? makeStyledCell(' ', 1, {}), translateToString: () => str };
    },
  });
  const buf1 = makeStyledBuf(lines1, (y, _col, _ch, i) => ({
    bg: y === 1 && i >= 4 && i <= 10 ? '#2b2d30' : '#1e1e1e',
    invisible: y === 1 && i >= 56 && i <= 61, // "SECRET"
  }));
  const term1 = { cols: 80, rows: 2, options: { fontFamily: 'monospace' }, buffer: { active: buf1 } };
  const readColors1 = (r, c) => {
    const cell = buf1.getLine(r).getCell(c);
    return { bg: cell._bg, fg: cell._fg };
  };
  const metas1 = classifyRows(term1, 2, theme, readColors1);
  assert.equal(metas1[0].bg, '#1e1e1e');
  assert.equal(metas1[1].bg, '#1e1e1e', 'dominant row bg ignores short leading inline-code highlight');
  const idx1 = screenIndex(buf1, 2, 80);
  const ms1 = locateFormulas(idx1, ['First line wraps cleanly right up to the edge with $x_1$ and code foo_bar continues the same bullet with（参见 $y_2$），and SECRET.'], ex);
  assert.equal(ms1.length, 2);
  const plan1 = planReflowBands(metas1, ms1, new Set(ms1), 80);
  assert.equal(plan1.bands.length, 1, 'inline-code start stays merged in one paragraph band');
  assert.equal(plan1.bands[0].bg, '#1e1e1e', 'block bg is not tainted by inline-code bg');
  const built1 = buildBandDOM({
    doc, term: term1, band: plan1.bands[0], theme, cw: 6, ch: 14, fontPx: 12,
    readColors: readColors1,
    renderMath: (tex) => { const el = doc.createElement('span'); el.textContent = `[M:${tex}]`; return el; },
  });
  assert.ok(built1);
  assert.equal(built1.renderedMatches.length, 2);
  const fullText1 = built1.inner.textContent;
  assert.ok(!fullText1.includes('SECRET'), `invisible SGR 8 text must not re-appear: ${fullText1}`);
  const nobrs1 = built1.inner.querySelectorAll('.ws-math-nobr');
  assert.equal(nobrs1.length, 1);
  assert.equal(nobrs1[0].textContent, '[M:y_2]），', 'both consecutive closing punctuation marks stay glued');

  // 2. Display formula in a bullet keeps its `- ` prefix; raw/rule width is not dropped by dangling else.
  const bulletDispBuf = fakeBuffer('  - $$a_1 + b_1$$\n');
  const bulletDispTerm = { cols: 80, rows: 1, options: { fontFamily: 'monospace' }, buffer: { active: bulletDispBuf } };
  const bulletDispMetas = classifyRows(bulletDispTerm, 1, theme, () => theme);
  const bulletDispIdx = screenIndex(bulletDispBuf, 1, 80);
  const bulletDispMs = locateFormulas(bulletDispIdx, ['- $$a_1 + b_1$$'], ex);
  assert.equal(bulletDispMs.length, 1);
  assert.equal(bulletDispMs[0].ownsRows, true);
  const bulletPlan = planReflowBands(bulletDispMetas, bulletDispMs, new Set(bulletDispMs), 80);
  assert.equal(bulletPlan.bands.length, 1);
  const bulletBuilt = buildBandDOM({
    doc, term: bulletDispTerm, band: bulletPlan.bands[0], theme, cw: 6, ch: 14, fontPx: 12,
    readColors: () => theme,
    renderMath: (tex) => { const el = doc.createElement('span'); el.textContent = `[D:${tex}]`; return el; },
  });
  assert.ok(bulletBuilt.inner.textContent.includes('- '), 'display item preserves leading list bullet');

  // 3. fitBandVertically: 2D width check rejects horizontal overflow, direction backtracking rescues
  //    an upward-only solution after a bad downward step, and displayMode scaling preserves `\tag{7}`
  //    before falling back to inline compactDisplay.
  const btLines = [
    '', // row 0: blank up (2 steps away)
    '  short line', // row 1: cheap row above
    '  $$x = 1 \\tag{7}$$', // row 2: trapped display
    '  tall blocker below', // row 3: sliding down pulls in tall content (worsens deficit!)
    '', // row 4: blank down (2 steps away, same distance -> greedy tries down first!)
  ];
  const btBuf = fakeBuffer(`${btLines.join('\n')}\n`);
  const btTerm = { cols: 80, rows: 5, options: { fontFamily: 'monospace' }, buffer: { active: btBuf } };
  const btMetas = classifyRows(btTerm, 5, theme, () => theme);
  const btIdx = screenIndex(btBuf, 5, 80);
  const btMs = locateFormulas(btIdx, ['short line\n\n$$x = 1 \\tag{7}$$\n\ntall blocker below'], ex);
  const btPlan = planReflowBands(btMetas, btMs, new Set(btMs), 80);
  const btLayer = doc.createElement('div');
  const btRender = (tex, displayMode) => {
    // Real KaTeX rejects \tag{7} when displayMode === false!
    if (!displayMode && tex.includes('\\tag')) return null;
    const el = doc.createElement('span');
    el.textContent = tex;
    return el;
  };
  const btRebuild = (b, opts) => {
    const built = buildBandDOM({ doc, term: btTerm, band: b, theme, cw: 6, ch: 15, fontPx: 12, readColors: () => theme, renderMath: btRender, ...opts });
    if (built) built._items = b.items;
    return built;
  };
  const btBand = btPlan.bands[0];
  const btInit = btRebuild(btBand, {});
  btLayer.appendChild(btInit.block);
  const btFit = fitBandVertically({
    band: btBand,
    built: btInit,
    layer: btLayer,
    metas: btMetas,
    ch: 15,
    fontPx: 12,
    claimedRows: new Set(),
    measureHeight: (inner) => {
      const txt = inner.textContent;
      // Display alone = 32 px (> 15 px). Sliding down pulls in a tall block (+45 px -> 77 px > 45 px,
      // and even after also pulling up -> 87 px > 75 px), whereas pure-upward sliding adds only
      // short line (+10 px -> 42 px <= 45 px) and succeeds cleanly.
      let h = 32;
      if (txt.includes('tall blocker')) h += 45;
      if (txt.includes('short line')) h += 10;
      return h;
    },
    rebuild: btRebuild,
    allowCompact: false,
  });
  assert.ok(btFit, 'backtracking finds pure-upward solution when greedy downward slide worsens deficit');
  assert.equal(btFit.top, 0);
  assert.equal(btFit.bottom, 2);

  // Horizontal overflow rejection: height fits (14 <= 15) but width overflows (600 > 480) -> bails cleanly.
  const tagBuf = fakeBuffer('  $$x = 1 \\tag{7}$$\n');
  const tagTerm = { cols: 80, rows: 1, options: { fontFamily: 'monospace' }, buffer: { active: tagBuf } };
  const tagMetas = classifyRows(tagTerm, 1, theme, () => theme);
  const tagIdx = screenIndex(tagBuf, 1, 80);
  const tagMs = locateFormulas(tagIdx, ['$$x = 1 \\tag{7}$$'], ex);
  const tagPlan = planReflowBands(tagMetas, tagMs, new Set(tagMs), 80);
  const wideBand = { ...tagPlan.bands[0], items: tagPlan.bands[0].items.slice(), matches: tagPlan.bands[0].matches.slice() };
  const wideRebuild = (b, opts) => buildBandDOM({ doc, term: tagTerm, band: b, theme, cw: 6, ch: 15, fontPx: 12, readColors: () => theme, renderMath: btRender, ...opts });
  const wideInit = wideRebuild(wideBand, {});
  btLayer.appendChild(wideInit.block);
  const wideFit = fitBandVertically({
    band: wideBand,
    built: wideInit,
    layer: btLayer,
    metas: tagMetas,
    ch: 15,
    fontPx: 12,
    claimedRows: new Set(),
    measureHeight: () => 14,
    measureWidth: () => 600,
    maxWidth: 480,
    rebuild: wideRebuild,
    allowCompact: false,
  });
  assert.equal(wideFit, null, '2D check rejects horizontally clipped band even when height fits');

  // \tag{7} rescue via scaled displayMode=true when no blanks exist (inline compactDisplay would fail!).
  const tagBand = { ...tagPlan.bands[0], items: tagPlan.bands[0].items.slice(), matches: tagPlan.bands[0].matches.slice() };
  const tagModes = [];
  const tagRebuild = (b, opts) => {
    tagModes.push({ compactDisplay: Boolean(opts.compactDisplay), mathScale: opts.mathScale ?? 1 });
    return buildBandDOM({ doc, term: tagTerm, band: b, theme, cw: 6, ch: 20, fontPx: 12, readColors: () => theme, renderMath: btRender, ...opts });
  };
  const tagInit = tagRebuild(tagBand, {});
  btLayer.appendChild(tagInit.block);
  const tagFit = fitBandVertically({
    band: tagBand,
    built: tagInit,
    layer: btLayer,
    metas: tagMetas,
    ch: 20,
    fontPx: 12,
    claimedRows: new Set(),
    measureHeight: () => 22 * (tagModes.at(-1)?.mathScale ?? 1),
    rebuild: tagRebuild,
    allowCompact: true,
  });
  assert.ok(tagFit, 'scaled displayMode=true rescues \\tag{7} without triggering inline-mode ParseError');
  assert.equal(tagModes.at(-1).compactDisplay, false);

  // 4. detectScrollDelta rejects 1-row false positives and ties on multi-row screens.
  const whereOf = (ls) => {
    const m = new Map();
    ls.forEach((l, i) => { const a = m.get(l) ?? []; a.push(i); m.set(l, a); });
    return m;
  };
  assert.equal(detectScrollDelta(['ready', 'job a'], ['job b', 'ready'], whereOf(['job b', 'ready'])), 0, '1 of 2 lines matching is not a scroll');
  assert.equal(detectScrollDelta(
    ['a', 'b', 'c', 'd', 'e', 'f', 'g'],
    ['x', 'y', 'a', 'z', 'w', 'q', 'r'],
    whereOf(['x', 'y', 'a', 'z', 'w', 'q', 'r']),
  ), 0, 'single accidental line match on 7-row screen does not spoof scroll');

  // 5. Markdown `---` horizontal rule above Claude input box (and lone `---` without input box)
  //    must NOT clip formulas rendered below the rule.
  const hrRule = `  ${'─'.repeat(30)}`;
  const hrScreen = [
    '  Section one prose before divider.',
    hrRule,
    '',
    '  Formula below rule: $a_1 + b_1 = c_1$.',
    '',
    '─'.repeat(40),
    '❯ ',
    '─'.repeat(40),
  ].join('\n') + '\n';
  const hrRig = overlayRig(ctx, {
    screen: hrScreen,
    cols: 40,
    rows: 8,
    messages: ['Section one prose before divider.\n\n---\n\nFormula below rule: $a_1 + b_1 = c_1$.'],
    typeset: (_tex, _d, target) => { target.getBoundingClientRect = () => ({ width: 50, height: 12 }); },
  });
  await hrRig.settle();
  assert.equal(hrRig.nodes('ws-math-inplace').length, 1, 'formula between Markdown --- and Claude input box is NOT clipped');
  assert.equal(hrRig.layer().style.height, `${5 * 13}px`, 'layer clips at actual input box top (row 5), not Markdown rule (row 1)');
  // Lone Markdown `---` with NO input box at bottom must not clip at all.
  hrRig.buffer.setText(['  Section one prose before divider.', hrRule, '', '  Formula below rule: $a_1 + b_1 = c_1$.', '', '', '', ''].join('\n') + '\n');
  hrRig.write();
  await hrRig.settle();
  assert.equal(hrRig.nodes('ws-math-inplace').length, 1, 'lone Markdown --- does not clip formulas below it');
  assert.equal(hrRig.layer().style.height, '', 'no bottom clip when no input box exists');
  hrRig.overlay.dispose();

  // 6. Permanent KaTeX ParseError is cached (not re-run every frame), while transient loader error retries;
  //    empty source clears old covers (stillThere does not keep zombie covers); hidden after await skips paint.
  let parseCalls = 0;
  const errRig = overlayRig(ctx, {
    screen: '  Bad macro $\\unknowncmd{x}$ here.\n  Good formula $x_1 + y_1$ done.\n',
    messages: ['Bad macro $\\unknowncmd{x}$ here.\n\nGood formula $x_1 + y_1$ done.'],
    typeset: (tex, _d, target) => {
      if (tex.includes('unknowncmd')) {
        parseCalls += 1;
        const e = new Error('Undefined control sequence');
        e.name = 'ParseError';
        throw e;
      }
      target.getBoundingClientRect = () => ({ width: 40, height: 12 });
    },
  });
  await errRig.settle();
  assert.equal(parseCalls, 1);
  assert.equal(errRig.nodes('ws-math-mark').length, 1, 'ParseError falls back to mark');
  assert.equal(errRig.nodes('ws-math-inplace').length, 1, 'valid sibling formula still renders');
  errRig.write();
  await errRig.settle();
  assert.equal(parseCalls, 1, 'ParseError is negatively cached instead of re-parsed every frame');
  errRig.overlay.dispose();

  // Empty source (e.g. session: false) must clear previously drawn in-place covers even when text stays.
  let hasSession = true;
  const emptyRig = overlayRig(ctx, {
    screen: '  Active formula $p_1 + q_1 = r_1$ ok.\n',
    fetchSources: async () => (hasSession
      ? { session: true, sid: 'live', stamp: 'st1', unchanged: false, messages: ['Active formula $p_1 + q_1 = r_1$ ok.'] }
      : { session: false, sid: '', stamp: '', unchanged: false, messages: [] }),
    typeset: (_t, _d, target) => { target.getBoundingClientRect = () => ({ width: 40, height: 12 }); },
  });
  await emptyRig.settle();
  assert.equal(emptyRig.nodes('ws-math-inplace').length, 1);
  hasSession = false;
  emptyRig.timers.advance(2000);
  emptyRig.overlay.refresh();
  await emptyRig.settle();
  assert.equal(emptyRig.nodes('ws-math-inplace').length, 0, 'empty session clears zombie in-place covers');
  emptyRig.overlay.dispose();

  // Stale fetch epoch guard: switching window while an old fetchSources is in flight discards the stale reply.
  let resolveSlow = null;
  let fetchN = 0;
  const epochRig = overlayRig(ctx, {
    screen: '  Window one formula $u_1 + v_1$.\n',
    fetchSources: () => {
      fetchN += 1;
      if (fetchN === 1) return Promise.resolve({ session: true, sid: 'w1', stamp: '1', unchanged: false, messages: ['Window one formula $u_1 + v_1$.'] });
      if (fetchN === 2) return new Promise((resolve) => { resolveSlow = resolve; });
      return Promise.resolve({ session: true, sid: 'w2', stamp: '2', unchanged: false, messages: ['Window two formula $m_2 + n_2$.'] });
    },
    fetchAllSources: async () => ({
      ok: true,
      windows: [
        { i: 1, active: true, sid: 'w1', stamp: '1', unchanged: false, partial: false, messages: ['Window one formula $u_1 + v_1$.'] },
        { i: 2, active: false, sid: 'w2', stamp: '2', unchanged: false, partial: false, messages: ['Window two formula $m_2 + n_2$.'] },
      ],
    }),
    typeset: (_t, _d, target) => { target.getBoundingClientRect = () => ({ width: 40, height: 12 }); },
  });
  await epochRig.settle();
  await epochRig.overlay.preload({ force: true });
  epochRig.timers.advance(2000);
  epochRig.write();
  epochRig.timers.advance(100); // starts fetch #2 (slow reply for w1)
  assert.ok(resolveSlow, 'slow w1 fetch is in flight');
  epochRig.overlay.selectWindow(2);
  // Stale w1 reply arrives after selectWindow(2) bumped sourceEpoch -> must be ignored!
  resolveSlow({ session: true, sid: 'w1', stamp: '1-stale', unchanged: false, messages: ['Stale w1 $z_9$'] });
  await Promise.resolve();
  await Promise.resolve();
  epochRig.buffer.setText('  Window two formula $m_2 + n_2$.\n');
  epochRig.timers.advance(2000);
  await epochRig.settle();
  assert.ok(epochRig.overlay.matches.some((m) => m.item.tex === 'm_2 + n_2'), 'newer window 2 wins over stale slow w1 reply');
  epochRig.overlay.dispose();

  // 7. Source & locator hardening: currency `$` does not swallow following inline formula; escaped `\$`
  //    does not skew sourceLayout contexts; wrapped table loose match finds emphasis-eaten TeX;
  //    splitWrappedTex refuses unsafe cuts inside `\frac{a}|{b}` and after top-level `\color{red}`.
  const curEntry = ex.sourceEntry('Costs $5, use ($x+1$) and $0.5\\text{ ms}$ or $1, 2, 3$ total.');
  assert.deepEqual(curEntry.keyed.map((k) => k.it.tex), ['x+1', '0.5\\text{ ms}', '1, 2, 3']);

  const escMd = 'Escaped \\$a_1 + b_1$ here, then real alpha $a_1 + b_1$ omega.';
  const escEntry = ex.sourceEntry(escMd);
  assert.equal(escEntry.keyed.length, 1);
  assert.equal(escEntry.contexts()[0]?.before, 'pha');
  assert.equal(escEntry.contexts()[0]?.after, 'ome');

  const tblBuf = fakeBuffer([
    '  ┌───────────┬─────┐',
    '  │ $a_{1} +  │ col │',
    '  │ b{2}$     │ two │',
    '  └───────────┴─────┘',
  ].join('\n') + '\n');
  const tblIdx = screenIndex(tblBuf, tblBuf.rowsOf, 40);
  const tblMs = locateFormulas(tblIdx, ['| $a_{1} + b_{2}$ | col two |'], ex);
  assert.equal(tblMs.length, 1, 'wrapped table loose match locates emphasis-eaten formula inside cell');
  assert.equal(tblMs[0].item.tex, 'a_{1} + b_{2}');

  // splitWrappedTex must reject splitting between \frac's numerator and denominator, or across \color scope.
  const fracBuf = fakeBuffer('  prefix $\\frac{a_1}\n  {b_1}$ suffix\n');
  const fracIdx = screenIndex(fracBuf, fracBuf.rowsOf, 40);
  const fracMs = locateFormulas(fracIdx, ['prefix $\\frac{a_1}{b_1}$ suffix'], ex);
  assert.equal(fracMs.length, 1);
  assert.equal(splitWrappedTex(fracIdx, fracMs[0]), null, 'refuses cut between \\frac numerator and denominator');

  const colorBuf = fakeBuffer('  prefix $\\color{red}a_1 +\n  b_1$ suffix\n');
  const colorIdx = screenIndex(colorBuf, colorBuf.rowsOf, 40);
  const colorMs = locateFormulas(colorIdx, ['prefix $\\color{red}a_1 + b_1$ suffix'], ex);
  assert.equal(colorMs.length, 1);
  assert.equal(splitWrappedTex(colorIdx, colorMs[0]), null, 'refuses cut across top-level \\color scope');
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

import { createTerminalSelection, extractCleanLocalText, selBarTop } from '../terminal/selection.js';

function selectionRig({ native = false, clipboardItem = false, statusRows = 2, alt = false } = {}) {
  const doc = createFakeDocument();
  const createElement = doc.createElement;
  doc.createElement = (...args) => {
    const el = createElement(...args);
    for (const key of ['offsetWidth', 'offsetHeight']) {
      Object.defineProperty(el, key, { get: () => el.classList.contains('ws-sel-handle') ? 44 : 0 });
    }
    return el;
  };
  const win = createFakeWindow({ document: doc });
  const host = doc.createElement('div');
  const screen = doc.createElement('div');
  screen.className = 'xterm-screen';
  host.getBoundingClientRect = screen.getBoundingClientRect = () => (
    { left: 0, top: 0, width: 390, height: 240, right: 390, bottom: 240 });
  host.appendChild(screen);
  doc.body.appendChild(host);
  const keybar = doc.createElement('div');
  doc.body.appendChild(keybar);
  keybar.hidden = true;

  let range = null;
  let onChange;
  const writeListeners = [];
  const update = (start, end) => { range = { start, end }; onChange?.(); };
  const term = {
    cols: 39, rows: 24, text: 'hello world',
    buffer: { active: { viewportY: 0, type: alt ? 'alternate' : 'normal' } },
    selectLines(a, b) { update({ x: 0, y: a }, { x: this.cols, y: b }); },
    select(col, row, len) {
      const wrap = Math.floor((col + len - 1) / this.cols);
      update({ x: col, y: row }, { x: col + len - wrap * this.cols, y: row + wrap });
    },
    onSelectionChange(fn) { onChange = fn; return { dispose() { onChange = null; } }; },
    onWriteParsed(fn) {
      writeListeners.push(fn);
      return { dispose() { const i = writeListeners.indexOf(fn); if (i >= 0) writeListeners.splice(i, 1); } };
    },
    emitWriteParsed() { for (const fn of [...writeListeners]) fn(); },
    getSelectionPosition: () => range,
    getSelection() { return this.text; },
    clearSelection() { range = null; onChange?.(); },
  };
  const notes = [];
  const copied = [];
  const frames = [];
  const timers = createFakeTimers();
  if (native) term.modes = { mouseTrackingMode: alt ? 'any' : 'drag' };
  const sel = createTerminalSelection({
    document: doc,
    window: win,
    getTerminal: () => term,
    getHost: () => host,
    getActionBarHost: () => keybar,
    notify: (m) => notes.push(m),
    writeClip: clipboardItem ? null : async (text) => { copied.push(text); return true; },
    sendInput: native ? (ch, frame) => { frames.push([ch, frame]); return true; } : null,
    releaseSelection: (ch) => { frames.push([ch, 'release']); return true; },
    getStatusRows: () => statusRows,
    setTimer: timers.setTimeout,
    clearTimer: timers.clearTimeout,
    setRepeat: timers.setInterval,
    clearRepeat: timers.clearInterval,
    now: () => timers.now,
    raf: (fn) => fn(),
  });
  return { doc, win, host, keybar, term, notes, copied, sel, frames, timers };
}

test('touch selection docks without renderer rects and restores the keybar on copy or external clear', async () => {
  assert.equal(selBarTop(100, 120, 0, 0, 200), 38, 'the default 54px bar and 8px gap fit above');
  assert.equal(selBarTop(10, 30, 54, 0, 200), 38, 'flips below when the measured height does not fit above');
  assert.equal(selBarTop(10, 190, 54, 0, 200), 6, 'uses the edge with more free space if neither fits');
  const { doc, host, keybar, term, notes, copied, sel } = selectionRig();
  assert.equal(sel.enter(25, 'main'), true);
  assert.deepEqual(term.getSelectionPosition(), { start: { x: 0, y: 2 }, end: { x: 39, y: 2 } });
  const bar = doc.querySelector('.ws-sel-bar');
  assert.equal(bar.parentNode, doc.body, 'a hidden host uses a floating bar');
  keybar.hidden = false;
  sel.paintSoon();
  assert.equal(bar.parentNode, keybar);
  assert.equal(keybar.classList.contains('has-selection-bar'), true);
  assert.equal(host.classList.contains('term-selecting'), true);
  assert.equal(doc.querySelectorAll('.ws-sel-handle').length, 2);
  assert.equal(doc.querySelector('[data-sel-action="math"]'), null);
  assert.equal(sel.extendTo(150, 35, 'main'), true);
  term.text = '';
  assert.equal(await sel.doCopy(), false);
  assert.equal(notes.at(-1), '没有可复制的选中内容');
  assert.equal(sel.active, true);
  term.text = 'hello world';
  assert.equal(await sel.doCopy(), true);
  assert.deepEqual(copied, ['hello world']);
  assert.equal(notes.at(-1), '已复制 11 个字符');
  assert.equal(sel.active, false);
  assert.equal(keybar.classList.contains('has-selection-bar'), false);
  assert.equal(doc.querySelectorAll('.ws-sel-handle').length, 0);

  sel.enter(25, 'main');
  term.clearSelection();
  assert.equal(sel.active, false, 'xterm clearing the range also removes the overlay');
  assert.equal(keybar.classList.contains('has-selection-bar'), false);
});

test('touch selection preserves the grab point, snaps wide glyphs and keeps capture through crossing', () => {
  const { doc, win, term, sel } = selectionRig();
  win.visualViewport = { width: 390, height: 240, offsetTop: 0, offsetLeft: 0 };
  term.buffer.active.getLine = () => ({ getCell: (x) => ({ getWidth: () => x === 5 ? 0 : 1 }) });
  sel.enter(25, 'main');
  term.select(0, 2, 8);
  const a = doc.querySelector('.ws-sel-a');
  const x = parseFloat(a.style.left) + 16;
  const y = parseFloat(a.style.top) - 12;
  let capture;
  a.setPointerCapture = (id) => { capture = id; };
  a.hasPointerCapture = (id) => capture === id;
  a.releasePointerCapture = () => { capture = null; };
  const pointer = (type, dx, id = 7) => a.dispatch(type, { pointerId: id, clientX: x + dx, clientY: y });
  const range = () => [term.getSelectionPosition().start.x, term.getSelectionPosition().end.x];
  pointer('pointerdown', 0);
  assert.equal(capture, 7);
  pointer('pointermove', 1);
  pointer('pointermove', 30, 8);
  assert.deepEqual(range(), [0, 8]);
  pointer('pointermove', 50);
  assert.deepEqual(range(), [4, 8], 'the start edge skips the wide glyph continuation');
  pointer('pointermove', 90);
  assert.deepEqual(range(), [8, 9]);
  assert.equal(doc.querySelector('.ws-sel-b'), a, 'the captured element takes its new role');
  pointer('pointermove', 100);
  assert.deepEqual(range(), [8, 10]);
  pointer('pointercancel', 100);
  assert.equal(capture, null);
  pointer('pointermove', 110);
  assert.deepEqual(range(), [8, 10]);
});

test('selection handle cancels capture on a second pointer and ignores multitouch fallback completion', () => {
  const { doc, term, sel } = selectionRig();
  sel.enter(25);
  term.select(0, 2, 8);
  const a = doc.querySelector('.ws-sel-a');
  const x = parseFloat(a.style.left), y = parseFloat(a.style.top);
  let captured = null;
  let released = 0;
  a.setPointerCapture = function (id) { assert.equal(this, a); captured = id; };
  a.hasPointerCapture = (id) => id === captured;
  a.releasePointerCapture = function (id) {
    assert.equal(this, a);
    captured = null;
    released += 1;
    a.dispatch('lostpointercapture', { pointerId: id });
  };
  a.dispatch('pointerdown', { pointerId: 1, clientX: x, clientY: y });
  assert.equal(captured, 1);
  const outside = doc.dispatch('pointerdown', { pointerId: 2, isPrimary: false });
  assert.equal(outside.defaultPrevented, false, 'the other contact is not owned by the handle');
  assert.equal(captured, null);
  assert.equal(released, 1);
  a.dispatch('pointermove', { pointerId: 1, clientX: x + 40, clientY: y });
  a.dispatch('pointerup', { pointerId: 1 });
  assert.equal(term.getSelectionPosition().start.x, 0);
  assert.equal(released, 1, 'late pointerup and lost capture do not finish again');

  const first = { identifier: 11, clientX: x, clientY: y };
  const second = { identifier: 12, clientX: x + 20, clientY: y };
  a.dispatch('touchstart', { touches: [first], changedTouches: [first] });
  doc.dispatch('touchstart', { touches: [first, second], changedTouches: [second] });
  const move = { ...first, clientX: x + 40 };
  a.dispatch('touchmove', { touches: [move], changedTouches: [move] });
  a.dispatch('touchend', { touches: [], changedTouches: [move] });
  assert.equal(term.getSelectionPosition().start.x, 0);
  assert.equal(sel.active, true, 'cancel ends only the drag, not the active range');

  a.dispatch('touchstart', { touches: [first], changedTouches: [first] });
  a.dispatch('touchmove', { touches: [move], changedTouches: [move] });
  assert.equal(term.getSelectionPosition().start.x, 4, 'a new single touch can drag again');
  a.dispatch('touchcancel', { touches: [], changedTouches: [] });
  const lateMove = { ...first, clientX: x + 60 };
  a.dispatch('touchmove', { touches: [lateMove], changedTouches: [lateMove] });
  assert.equal(term.getSelectionPosition().start.x, 4);
  sel.dispose();
});

test('touch selection reaches far-edge columns, keeps origin line on upward drag, and dismisses on resize or scrolled text change', () => {
  const { doc, win, term, sel } = selectionRig();
  let onResize;
  let onScroll;
  term.onResize = (fn) => { onResize = fn; return { dispose() { onResize = null; } }; };
  term.onScroll = (fn) => { onScroll = fn; return { dispose() { onScroll = null; } }; };
  term.hasSelection = () => term.getSelectionPosition() !== null;
  win.visualViewport = { width: 390, height: 240, offsetTop: 0, offsetLeft: 0 };

  // Upward extendTo from line 4 to line 2 keeps line 4 included (fixed at end of line 4).
  sel.enter(45, 'main');
  assert.deepEqual(term.getSelectionPosition(), { start: { x: 0, y: 4 }, end: { x: 39, y: 4 } });
  sel.extendTo(50, 25, 'main');
  assert.deepEqual(term.getSelectionPosition(), { start: { x: 5, y: 2 }, end: { x: 39, y: 4 } });

  // Edge-shifted start handle A reaches far-right col 39 in a single drag to x=390.
  term.select(0, 2, 8);
  const a = doc.querySelector('.ws-sel-a');
  const grabX = parseFloat(a.style.left) + 16;
  const grabY = parseFloat(a.style.top);
  a.dispatch('pointerdown', { pointerId: 9, clientX: grabX, clientY: grabY });
  a.dispatch('pointermove', { pointerId: 9, clientX: 390, clientY: grabY });
  assert.equal(term.getSelectionPosition().end.x, 39, 'far-right column is reachable from edge-shifted A');
  a.dispatch('pointerup', { pointerId: 9, clientX: 390, clientY: grabY });

  // Output scroll that shifts different text under fixed coordinates dismisses selection.
  term.text = 'shifted line';
  onScroll?.();
  assert.equal(sel.active, false, 'output scroll changing selected text clears stale selection');

  // Column/row resize dismisses selection cleanly instead of leaving stale row/col highlight.
  sel.enter(25, 'main');
  assert.equal(sel.active, true);
  onResize?.();
  assert.equal(sel.active, false, 'terminal resize clears selection');
});

test('native touch selection tracks real screen scroll, hides/reappears anchor handle on scroll-back, and copies OSC 52', async () => {
  const { doc, term, keybar, sel, frames, timers, copied } = selectionRig({ native: true });
  const history = Array.from({ length: 80 }, (_, i) => `LOG-${String(i).padStart(2, '0')} distinct body content line`);
  let top = 58; // bottom of 80-line history in a 22-row pane (58..79)
  const paintScreen = () => {
    bufferLines(term, [...history.slice(top, top + 22), 'tmux-status-0', 'tmux-status-1']);
    term.emitWriteParsed();
  };
  paintScreen();
  keybar.hidden = false;
  // Row 23 clamps to safeBottom = 20 (1-based 21) so resting Button 1 never triggers tmux auto-scroll.
  assert.equal(sel.enter(239, 'sys', 270), true);
  assert.equal(sel.mode, 'native');
  assert.equal(term.getSelectionPosition(), null, 'native highlight is never a local xterm range');
  assert.equal(doc.querySelector('.ws-sel-bar').parentNode, keybar);
  assert.deepEqual(frames, [['sys', '\x1b[<0;1;21M']]);
  timers.advance(24);
  assert.equal(frames.length, 1);
  timers.advance(1);
  assert.deepEqual(frames.at(-1), ['sys', '\x1b[<32;39;21M']);
  assert.equal(sel.handleOsc52('sys', 'unrelated while held'), false);
  assert.equal(sel.extendTo(389, 239, 'sys'), true);
  assert.equal(frames.length, 2, 'identical cells are not sent twice');
  // Body swipe accumulates pixels (22 px/step on normal screen) and emits wheel WITHOUT trailing 32M.
  assert.equal(sel.scrollBy(21, 100, 200, 'sys'), true);
  assert.equal(frames.length, 2);
  assert.equal(sel.scrollBy(1, 100, 200, 'sys'), true);
  assert.deepEqual(frames.at(-1), ['sys', '\x1b[<64;11;21M']);
  // Scroll up 5 rows: anchor moves from row 20 -> 25 (off-screen below contentBottom=21) -> bottom handle hides.
  top -= 5;
  paintScreen();
  assert.equal(doc.querySelector('.ws-sel-a').style.visibility, '');
  assert.equal(doc.querySelector('.ws-sel-b').style.visibility, 'hidden');
  assert.equal(doc.querySelector('.ws-sel-connectors').children[1].style.visibility, 'hidden');
  // Scroll further up 10 rows (still hidden), then scroll ALL THE WAY BACK DOWN (even overshooting bottom!):
  top -= 10;
  paintScreen();
  assert.equal(doc.querySelector('.ws-sel-b').style.visibility, 'hidden');
  top += 10;
  paintScreen();
  top += 5; // back at exact original viewport; anchor returns to row 20 -> handle b REAPPEARS!
  paintScreen();
  assert.equal(doc.querySelector('.ws-sel-a').style.visibility, '');
  assert.equal(doc.querySelector('.ws-sel-b').style.visibility, '');
  // Overshooting scroll-down at the bottom sends 65M, screen doesn't move, BOTH handles stay visible!
  sel.scrollBy(-200, 100, 200, 'sys');
  paintScreen();
  assert.equal(doc.querySelector('.ws-sel-a').style.visibility, '');
  assert.equal(doc.querySelector('.ws-sel-b').style.visibility, '');
  // Scroll back up off-screen and verify Copy delivers the OSC 52 payload cleanly.
  top -= 8;
  paintScreen();
  assert.equal(frames.some(([, frame]) => frame.endsWith('m')), false, 'the original anchor is still held');
  const copy = sel.doCopy();
  assert.deepEqual(frames.at(-1), ['sys', '\x1b[<0;39;21m']);
  assert.equal(sel.handleOsc52('main', 'desktop copy'), false);
  const text = 'One long logical line without layout wrapping.\n    preserve code';
  assert.equal(sel.handleOsc52('sys', text), true);
  assert.equal(sel.handleOsc52('sys', 'duplicate'), true);
  assert.equal(await copy, true);
  assert.deepEqual(copied, [text]);
  assert.deepEqual(frames.at(-1), ['sys', 'release']);
  assert.equal(sel.active, false);
  assert.equal(keybar.classList.contains('has-selection-bar'), false);
  assert.equal(sel.handleOsc52('sys', 'desktop after copy'), false);
});

test('native handles keep focus inside safe rows, autoscroll smoothly without runaway, and suppress cancel OSC 52', () => {
  const { doc, win, term, sel, frames, timers } = selectionRig({ native: true, alt: true });
  win.visualViewport = { width: 390, height: 240, offsetTop: 0, offsetLeft: 0 };
  // Simulate Claude Code screen with effort pill + input box at bottom (rows 17..21).
  const claudeRows = [
    ...Array.from({ length: 17 }, (_, i) => `  P-${String(i).padStart(2, '0')} transcript text line`),
    '                  ● high · /effort',
    '───────────────────────────────────────',
    '❯ ',
    '───────────────────────────────────────',
    '  ⏵⏵ auto mode on',
    'tmux-0', 'tmux-1',
  ];
  bufferLines(term, claudeRows);
  sel.enter(85, 'main');
  const b = doc.querySelector('.ws-sel-b');
  const x = parseFloat(b.style.left);
  const y = parseFloat(b.style.top);
  const point = (type, clientY) => b.dispatch(type, { clientX: x, clientY, pointerId: 7 });
  point('pointerdown', y);
  // Drag b up into the top edge zone: clamped to safeTop = row 1 (1-based 2), NEVER row 0 (1-based 1)!
  point('pointermove', 42);
  assert.equal(frames[1][1], '\x1b[<32;39;2M', 'focus stays on safeTop (row 2) so server auto-scroll never arms');
  timers.advance(255);
  assert.equal(frames.filter(([, frame]) => frame === '\x1b[<64;39;2M\x1b[<64;39;2M').length, 3);
  assert.equal(b.style.visibility, '', 'held handle stays visible after crossing upward');
  point('pointermove', 120);
  const before = frames.length;
  timers.advance(340);
  assert.equal(frames.length, before, 'pulling out of edge zone stops autoscroll immediately');
  // Drag b down onto the input box (clientY=210): clamped to contentBottom=16 (1-based 17, strictly above effort/input box!).
  point('pointermove', 210);
  assert.equal(frames.at(-1)[1], '\x1b[<32;39;17M', 'never enters Claude Code effort/input box chrome');
  timers.advance(85);
  assert.deepEqual(frames.at(-1), ['main', '\x1b[<65;39;17M\x1b[<65;39;17M']);
  point('pointerup', 210);
  const last = frames.length;
  timers.advance(340);
  assert.equal(frames.length, last, 'lifting finger halts autoscroll completely');
  sel.exit('main');
  assert.deepEqual(frames.at(-1), ['main', '\x1b[<0;1;9m'], 'on-screen anchor collapses cleanly on exit');
  assert.equal(sel.handleOsc52('main', 'discard'), true);
  assert.equal(sel.handleOsc52('sys', 'separate channel'), false);
  timers.advance(450);
  assert.equal(sel.handleOsc52('main', 'desktop again'), false);
});

test('native start handle flips anchor live, autoscrolls safely at safeTop, and quarantines flip OSC 52', async () => {
  const { doc, win, term, sel, frames, copied, timers } = selectionRig({ native: true });
  win.visualViewport = { width: 390, height: 240, offsetTop: 0, offsetLeft: 0 };
  const history = Array.from({ length: 60 }, (_, i) => `ROW-${String(i).padStart(2, '0')} distinct tmux history`);
  let top = 38;
  const paint = () => {
    bufferLines(term, [...history.slice(top, top + 22), 'st0', 'st1']);
    term.emitWriteParsed();
  };
  paint();
  sel.enter(155, 'sys');
  timers.advance(25);
  const a = doc.querySelector('.ws-sel-a');
  const b = doc.querySelector('.ws-sel-b');
  const x = parseFloat(a.style.left);
  const y = parseFloat(a.style.top);
  a.dispatch('pointerdown', { clientX: x, clientY: y, pointerId: 11 });
  assert.deepEqual(frames.slice(2), [
    ['sys', '\x1b[<32;1;16M'], ['sys', '\x1b[<0;1;16m'], ['sys', 'release'], ['sys', '\x1b[<0;39;16M'],
  ]);
  assert.equal(sel.handleOsc52('sys', 'old range'), true);
  // Drag top handle to the top edge: clamped to safeTop (row 1 = 1-based 2), emits 1 tick/85ms on tmux.
  a.dispatch('pointermove', { clientX: x, clientY: 0, pointerId: 11 });
  assert.equal(frames.at(-1)[1], '\x1b[<32;1;2M');
  timers.advance(170);
  assert.equal(frames.filter(([, frame]) => frame === '\x1b[<64;1;2M').length, 2);
  // Simulate tmux actually scrolling up 10 lines -> anchor moves from row 15 to 25 (off-screen) -> b hides, a stays!
  top -= 10;
  paint();
  assert.equal(a.style.visibility, '');
  assert.equal(b.style.visibility, 'hidden');
  a.dispatch('pointerup', { clientX: x, clientY: 0, pointerId: 11 });
  const text = sel.commitForText('sys');
  assert.equal(sel.handleOsc52('sys', 'late old range'), true);
  timers.advance(350);
  assert.deepEqual(frames.at(-1), ['sys', '\x1b[<0;1;2m']);
  assert.equal(sel.handleOsc52('sys', '  exact indentation\nnext line'), true);
  assert.equal(await text, '  exact indentation\nnext line');
  assert.deepEqual(copied, [], 'Explain never writes to the clipboard');
  assert.deepEqual(frames.at(-1), ['sys', 'release']);
  assert.equal(sel.active, false);
});

test('native long-press drag flips upward safely, edge-scrolls while held, stops on endExtend, and catches spontaneous runaway', () => {
  const { win, term, sel, frames, timers } = selectionRig({ native: true, alt: true });
  win.visualViewport = { width: 390, height: 240, offsetTop: 0, offsetLeft: 0 };
  const history = Array.from({ length: 60 }, (_, i) => `CC-${String(i).padStart(2, '0')} conversation line`);
  let top = 38;
  const paint = () => {
    bufferLines(term, [...history.slice(top, top + 22), 'st0', 'st1']);
    term.emitWriteParsed();
  };
  paint();
  sel.enter(155, 'main', 100);
  timers.advance(25);
  assert.equal(sel.extendTo(40, 6, 'main'), true);
  assert.ok(frames.some(([, f]) => f === '\x1b[<0;39;16M'));
  assert.equal(frames.at(-1)[1], '\x1b[<32;5;2M', 'clamped to safeTop row 2');
  timers.advance(170);
  assert.equal(frames.filter(([, f]) => f === '\x1b[<64;5;2M\x1b[<64;5;2M').length, 2);
  sel.endExtend('main');
  const countAfterLift = frames.length;
  timers.advance(340);
  assert.equal(frames.length, countAfterLift, 'lifting finger stops long-press edge autoscroll');
  // Simulate spontaneous server-side upward scroll after grace period: guard pulls focus inward to row 3!
  top -= 3;
  paint();
  assert.equal(frames.at(-1)[1], '\x1b[<32;5;3M', 'anti-runaway guard pulls focus inward to kill server timer');
});

test('native selection learns rendered highlight style, recovers handles across split/missed scrolls, survives row-only resize, and ignores near-handle taps', () => {
  const { doc, win, term, sel, timers } = selectionRig({ native: true, alt: true });
  win.visualViewport = { width: 390, height: 240, offsetTop: 0, offsetLeft: 0 };
  const resizeListeners = [];
  term.onResize = (fn) => {
    resizeListeners.push(fn);
    return { dispose() { const i = resizeListeners.indexOf(fn); if (i >= 0) resizeListeners.splice(i, 1); } };
  };
  // Buffer factory supporting per-row RGB highlight background (matching real Claude Code / tmux).
  const setStyledScreen = (rows, hlRows = new Set(), hlRgb = 0x194c7f) => {
    term.buffer.active.getLine = (i) => {
      const text = rows[i];
      if (text === undefined) return null;
      const isHl = hlRows.has(i);
      return {
        isWrapped: false,
        getCell: (x) => ({
          getChars: () => text[x] || '',
          isInverse: () => false,
          isBgDefault: () => !isHl || x < 2 || x >= text.length,
          isBgRGB: () => isHl && x >= 2 && x < text.length,
          isBgPalette: () => false,
          getBgColor: () => (isHl && x >= 2 && x < text.length ? hlRgb : 0),
        }),
        translateToString: (trim, from, to) => {
          const part = text.slice(from, to);
          return trim ? part.trimEnd() : part;
        },
      };
    };
    term.emitWriteParsed();
  };

  // Normal checklist items (`✔` / `☐`) above `────` must NOT shrink contentBottom.
  const baseRows = [
    ...Array.from({ length: 16 }, (_, i) => `  P-${String(i).padStart(2, '0')} conversation body line`),
    '  ✔ checklist item in normal prose',
    '  ☐ second checklist item in prose',
    '───────────────────────────────────────',
    '❯ ',
    '───────────────────────────────────────',
    '  ⏵⏵ auto mode on',
    'st0', 'st1',
  ];
  setStyledScreen(baseRows);
  sel.enter(175, 'main'); // row 17 = `☐ second checklist item` -> kept inside contentBottom (17)!
  timers.advance(25);
  // Paint initial blue highlight on row 17 so selection learns hlStyle = r1657983.
  setStyledScreen(baseRows, new Set([17]));
  assert.equal(doc.querySelector('.ws-sel-a').style.visibility, '');
  assert.equal(doc.querySelector('.ws-sel-b').style.visibility, '');

  // Row-only resize (iOS Safari toolbar / healSplitBase) must NOT destroy native selection.
  term.rows = 25;
  resizeListeners.forEach((fn) => fn());
  assert.equal(sel.active, true, 'row-only resize keeps native selection alive');
  term.rows = 24;
  resizeListeners.forEach((fn) => fn());

  // Near-handle tap (within 24px of handle `a`) must NOT dismiss; far tap DOES dismiss via controls guard.
  const aEl = doc.querySelector('.ws-sel-a');
  const ax = parseFloat(aEl.style.left);
  const ay = parseFloat(aEl.style.top);
  assert.equal(sel.isNearHandle(ax + 30, ay + 10), true, 'thumb near-miss within 24px margin is protected');
  assert.equal(sel.isNearHandle(360, 10), false, 'far tap away from handles is allowed to dismiss');

  // Split-frame scroll: half the rows update on write #1, rest on write #2 -> still detects full shift!
  const shifted5 = [
    '❯ sticky prompt',
    '  OLD-01 above', '  OLD-02 above', '  OLD-03 above', '  OLD-04 above', '  OLD-05 above',
    ...baseRows.slice(1, 13),
    ...baseRows.slice(18),
  ];
  const halfFrame = [...shifted5.slice(0, 9), ...baseRows.slice(9)];
  // Focus is at row 17 while anchor scrolled off-screen below (row 22), so only row 17 is highlighted.
  setStyledScreen(halfFrame, new Set([17]));
  setStyledScreen(shifted5, new Set([17]));
  // Anchor moved off-screen below (17 + 5 = 22 > 17) -> bottom handle b hides (and bottom-clipped [17] does NOT falsely resurrect it)!
  assert.equal(doc.querySelector('.ws-sel-b').style.visibility, 'hidden');

  // Now simulate a disjoint/missed scroll-back where text is completely replaced (detectScrollDelta=0,
  // anchorFp doesn't match), EXCEPT the rendered blue highlight visibly ends at row 12 with prose on 13..17!
  const scrolledBack = [
    '❯ sticky prompt',
    ...Array.from({ length: 17 }, (_, i) => `  RECOVERED-${String(i).padStart(2, '0')} completely fresh line`),
    ...baseRows.slice(18),
  ];
  // Move focus to row 1 first, then paint highlight [1..12] (closed at bottom: rows 13..17 are unselected prose).
  const a = doc.querySelector('.ws-sel-a');
  a.dispatch('pointerdown', { clientX: parseFloat(a.style.left), clientY: parseFloat(a.style.top), pointerId: 3 });
  a.dispatch('pointermove', { clientX: parseFloat(a.style.left), clientY: 0, pointerId: 3 });
  a.dispatch('pointerup', { clientX: parseFloat(a.style.left), clientY: 0, pointerId: 3 });
  setStyledScreen(scrolledBack, new Set([1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12]));
  assert.equal(doc.querySelector('.ws-sel-a').style.visibility, '', 'top handle stays visible');
  assert.equal(doc.querySelector('.ws-sel-b').style.visibility, '', 'bottom handle REAPPEARS from rendered highlight even after missed scroll frames');

  // Column-width resize (orientation change) DOES exit native selection cleanly.
  term.cols = 60;
  resizeListeners.forEach((fn) => fn());
  assert.equal(sel.active, false, 'column resize exits native selection');
});

test('native Copy calls Clipboard.write synchronously with an unresolved ClipboardItem Promise', async () => {
  const { win, sel, timers } = selectionRig({ native: true, clipboardItem: true, statusRows: 0 });
  const copied = [];
  win.ClipboardItem = class { constructor(data) { Object.assign(this, data); } };
  const clipboard = {
    async write([item]) {
      assert.equal(this, clipboard);
      assert.equal(item['text/plain'] instanceof Promise, true);
      activationCalls++;
      copied.push(await (await item['text/plain']).text());
    },
    writeText() { assert.fail('must use the promised item first'); },
  };
  Object.defineProperty(win.navigator, 'clipboard', { value: clipboard });
  let activationCalls = 0;
  sel.enter(155, 'main');
  timers.advance(25);
  const result = sel.doCopy();
  assert.equal(activationCalls, 1, 'called in the click stack, before OSC 52 has arrived');
  assert.deepEqual(copied, []);
  assert.equal(sel.handleOsc52('sys', 'wrong channel'), false);
  assert.equal(sel.handleOsc52('main', 'exact content'), true);
  assert.equal(sel.handleOsc52('main', 'duplicate content'), true, 'a second frame cannot replace the first copy');
  assert.equal(await result, true);
  assert.equal(activationCalls, 1);
  assert.deepEqual(copied, ['exact content']);
});

function bufferLines(term, rows) {
  term.buffer.active.getLine = (i) => {
    const row = rows[i];
    if (row === undefined) return null;
    const [text, isWrapped] = Array.isArray(row) ? row : [row, false];
    return {
      isWrapped,
      getCell: (x) => ({ getChars: () => text[x] || '' }),
      translateToString: (trim, from, to) => {
        const part = text.slice(from, to);
        return trim ? part.trimEnd() : part;
      },
    };
  };
}

test('local fallback unwraps real and drawn wraps without losing hard rows or code indentation', async () => {
  const { term, sel, copied } = selectionRig();
  const wrapped = '  A sentence that reaches the last cell';
  assert.equal(wrapped.length, term.cols);
  bufferLines(term, [wrapped, '      and continues right here.', '', '      const answer = 42;',
    '  A second hard line.', '  - a list item', '  | A | B |']);
  sel.enter(5);
  term.selectLines(0, 6);
  assert.equal(await sel.doCopy(), true);
  assert.deepEqual(copied, ['A sentence that reaches the last cell and continues right here.\n\n'
    + '    const answer = 42;\nA second hard line.\n- a list item\n| A | B |']);
  const wrappedAtSpace = 'A line that wraps on a real blank cell ';
  assert.equal(wrappedAtSpace.length, term.cols);
  bufferLines(term, [wrappedAtSpace, ['continues here', true], 'ROW-00: hard line', 'ROW-01: another hard line']);
  assert.equal(extractCleanLocalText(term, { start: { x: 0, y: 0 }, end: { x: 39, y: 3 } }),
    `${wrappedAtSpace}continues here\nROW-00: hard line\nROW-01: another hard line`);
});

test('native timeout falls back to visible cells only when anchor is on screen and rejects late OSC 52', async () => {
  const { term, sel, frames, timers, copied } = selectionRig({ native: true, statusRows: 0 });
  const history = Array.from({ length: 60 }, (_, i) => `FB-${String(i).padStart(2, '0')} local fallback line`);
  bufferLines(term, history.slice(36, 60));
  sel.enter(225);
  const copy = sel.doCopy();
  assert.deepEqual(frames.at(-1), ['main', '\x1b[<0;39;23m']);
  timers.advance(700);
  assert.equal(await copy, true);
  assert.deepEqual(copied, ['FB-58 local fallback line']);
  assert.equal(sel.handleOsc52('main', 'stale OSC 52'), true);
  timers.advance(450);
  sel.enter(225);
  timers.advance(25);
  sel.scrollBy(500, 10, 225);
  // Shift buffer up 10 lines so the anchor at row 22 moves off-screen to row 32.
  bufferLines(term, history.slice(26, 50));
  term.emitWriteParsed();
  const text = sel.commitForText();
  timers.advance(700);
  assert.equal(await text, '');
  assert.equal(sel.active, false);
});

test('an active selection dismisses only on a confirmed single touch tap', () => {
  const doc = createFakeDocument();
  const host = doc.createElement('div');
  const control = doc.createElement('button');
  host.appendChild(control);
  const timers = createFakeTimers();
  const point = (identifier, x = 24, target = host) => ({ identifier, clientX: x, clientY: 120, target });
  const event = (name, touches, changedTouches = touches, target = host) =>
    host.dispatch(name, { touches, changedTouches, target });
  let dismissals = 0;
  const dispose = attachTouchScroll(host, { cancel() {}, scroll() { assert.fail('selection must not scroll'); } }, {
    isSelecting: () => true,
    onExitSelect: () => dismissals++,
    now: () => timers.now,
  });
  const t = point(1);
  event('touchstart', [t]);
  assert.equal(dismissals, 0, 'touchstart is not enough to dismiss');
  event('touchmove', [point(1, 42)]);
  event('touchend', [], [t]);
  event('touchstart', [t]);
  event('touchend', [], [point(2)]);
  event('touchstart', [t]);
  doc.dispatch('touchstart', { touches: [t, point(2, 24, control)] });
  event('touchend', [], [t]);
  event('touchstart', [t]);
  event('touchcancel', [], [t]);
  event('touchend', [], [t]);
  event('touchstart', [point(1, 24, control)], undefined, control);
  event('touchend', [], [point(1, 24, control)], control);
  event('touchstart', [t]);
  timers.advance(450);
  event('touchend', [], [t]);
  assert.equal(dismissals, 0);
  event('touchstart', [t]);
  event('touchend', [], [point(1, 25)]);
  assert.equal(dismissals, 1);
  dispose();
});


test('touch input routes native body drags without confusing them with taps or the initial long press', () => {
  const doc = createFakeDocument();
  const host = doc.createElement('div');
  const timers = createFakeTimers();
  const events = [];
  let selecting = false;
  const point = (x, y) => ({ identifier: 1, clientX: x, clientY: y, target: host });
  const touch = (type, x, y) => {
    const p = point(x, y);
    host.dispatch(type, { touches: type === 'touchend' ? [] : [p], changedTouches: [p], target: host });
  };
  const dispose = attachTouchScroll(host, { cancel() {}, scroll() { assert.fail('native selection owns the gesture'); } }, {
    isSelecting: () => selecting,
    onEnterSelect(y, x) { selecting = true; events.push(['enter', y, x]); return true; },
    onExtendSelect(x, y) { events.push(['extend', x, y]); },
    onEndExtendSelect() { events.push(['end-extend']); },
    onScrollSelect(dy, x, y) { events.push(['scroll', dy, x, y]); return true; },
    onExitSelect() { selecting = false; events.push(['exit']); },
    setTimer: timers.setTimeout, clearTimer: timers.clearTimeout, now: () => timers.now,
  });
  touch('touchstart', 117, 140);
  timers.advance(450);
  touch('touchmove', 128, 173);
  touch('touchend', 128, 173);
  touch('touchstart', 80, 80);
  touch('touchmove', 83, 96);
  touch('touchmove', 88, 167);
  touch('touchend', 80, 80);
  touch('touchstart', 80, 80);
  touch('touchend', 81, 83);
  assert.deepEqual(events, [['enter', 140, 117], ['extend', 128, 173], ['end-extend'],
    ['scroll', 16, 83, 96], ['scroll', 71, 88, 167], ['exit']]);
  dispose();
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

