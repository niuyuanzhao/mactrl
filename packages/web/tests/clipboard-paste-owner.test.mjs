import test from 'node:test';
import assert from 'node:assert/strict';

import {
  createPasteArbiter,
  extractDataTransferPayload,
  isEditableField,
  readSystemClipboard,
} from '../shared/clipboard.js';
import { bindPointerDragSession } from '../shared/pointer-ui.js';
import { createPasteController } from '../terminal/paste.js';
import { mountKeyBar, createModifierState } from '../terminal/input-layer.js';
import { createComposer } from '../explainer/composer.js';
import { createDomKit } from '../explainer/dom.js';
import { createExplainerController } from '../explainer/panel.js';
import { mountExplainerView } from '../views/explainer-view.js';
import { createFakeDocument, createFakeWindow } from './helpers/fake-dom.mjs';

function createFakeDom() {
  const doc = createFakeDocument();
  const win = createFakeWindow({ document: doc });
  return { doc, win };
}

function makeFile(name, type, size = 128) {
  return { name, type, size };
}

test('extractDataTransferPayload prefers FileList, falls back to items, and detects URI-only payloads without duplicates', () => {
  const png = makeFile('shot.png', 'image/png', 1024);
  const dup = makeFile('dup.png', 'image/png', 1024);
  const fromFiles = extractDataTransferPayload({
    files: [png],
    items: [{ kind: 'file', type: 'image/png', getAsFile: () => dup }],
    getData: (t) => (t === 'text/plain' ? 'caption' : ''),
  });
  assert.deepEqual(fromFiles.files, [png]);
  assert.deepEqual(fromFiles.images, [png]);
  assert.equal(fromFiles.hasUriOnly, false);

  const fromItems = extractDataTransferPayload({
    files: [],
    items: [{ kind: 'file', type: 'image/webp', getAsFile: () => dup }],
    getData: () => '',
  });
  assert.deepEqual(fromItems.images, [dup]);

  const uriOnly = extractDataTransferPayload({
    files: [],
    items: [],
    getData: (t) => (t === 'text/uri-list' ? 'file:///tmp/demo/pic.png' : t === 'text/plain' ? '/tmp/demo/pic.png' : ''),
  });
  assert.equal(uriOnly.hasUriOnly, true);
});

test('readSystemClipboard chooses one representation per ClipboardItem, prioritizes images over text, and distinguishes denied vs empty vs uri-only', async () => {
  const pngBlob = Object.assign({ type: 'image/png', size: 512 });
  const mixed = await readSystemClipboard({
    read: async () => [{
      types: ['text/plain', 'image/png', 'image/jpeg'],
      getType: async (t) => (t === 'image/png' ? pngBlob : { text: async () => 'fallback' }),
    }],
    readText: async () => 'should-not-win',
  });
  assert.equal(mixed.ok, true);
  assert.equal(mixed.images.length, 1);
  assert.equal(mixed.files.length, 1);
  assert.equal(mixed.images[0].type, 'image/png');
  assert.equal(mixed.text, '');

  const denied = await readSystemClipboard({
    read: async () => { const e = new Error('Permission denied'); e.name = 'NotAllowedError'; throw e; },
    readText: async () => { const e = new Error('Permission denied'); e.name = 'NotAllowedError'; throw e; },
  });
  assert.equal(denied.ok, false);
  assert.equal(denied.status, 'denied');

  const empty = await readSystemClipboard({
    read: async () => [],
    readText: async () => '',
  });
  assert.equal(empty.ok, false);
  assert.equal(empty.status, 'empty');

  const uriOnly = await readSystemClipboard({
    read: async () => [{
      types: ['text/uri-list', 'text/plain'],
      getType: async (t) => ({ text: async () => (t === 'text/uri-list' ? 'file:///tmp/doc.pdf' : 'doc.pdf') }),
    }],
  });
  assert.equal(uriOnly.ok, false);
  assert.equal(uriOnly.status, 'uri-only');

  const unavailable = await readSystemClipboard(null);
  assert.equal(unavailable.status, 'unavailable');
});

test('createPasteArbiter coordinates terminal vs explainer vs modals without stealing focus or double-firing', () => {
  const { doc } = createFakeDom();
  const termPane = doc.createElement('section');
  termPane.id = 'terminal-pane';
  const termBody = doc.createElement('div');
  termPane.appendChild(termBody);

  const exPane = doc.createElement('section');
  exPane.id = 'explainer-panel';
  const exBody = doc.createElement('div');
  const mathField = doc.createElement('math-field');
  exPane.append(exBody, mathField);

  const modal = doc.createElement('div');
  modal.setAttribute('role', 'dialog');
  modal.setAttribute('aria-modal', 'true');
  modal.hidden = true;

  doc.body.append(termPane, exPane, modal);

  assert.equal(isEditableField(mathField), true);
  const xtermArea = doc.createElement('textarea');
  xtermArea.className = 'xterm-helper-textarea';
  assert.equal(isEditableField(xtermArea), false);

  const arbiter = createPasteArbiter({
    document: doc,
    getSurfaces: () => [
      { name: 'explainer', root: exPane, isVisible: () => !exPane.hidden },
      { name: 'terminal', root: termPane, isVisible: () => !termPane.hidden },
    ],
  });

  // Explicit click in explainer -> subsequent paste on body belongs to explainer, NOT terminal,
  // even when document.activeElement still sits on a stale button inside terminal-pane!
  const termBtn = doc.createElement('button');
  termPane.appendChild(termBtn);
  doc.activeElement = termBtn;
  doc.dispatch('pointerdown', { target: exBody, isPrimary: true });
  assert.equal(arbiter.resolveOwner({ target: doc.body, defaultPrevented: false }).owner, 'explainer');

  // Explicit target inside explainer always belongs to explainer even if terminal was last clicked.
  doc.dispatch('pointerdown', { target: termBody, isPrimary: true });
  assert.equal(arbiter.resolveOwner({ target: exBody, defaultPrevented: false }).owner, 'explainer');

  // Visible modal blocks both terminal and explainer.
  modal.hidden = false;
  assert.equal(arbiter.resolveOwner({ target: doc.body, defaultPrevented: false }).owner, 'modal');

  // Already prevented event yields null.
  modal.hidden = true;
  assert.equal(arbiter.resolveOwner({ target: termBody, defaultPrevented: true }).owner, null);

  // Terminal paste controller rejects non-terminal owner and calls stopImmediatePropagation when claiming.
  const sent = [];
  const notices = [];
  let targetChannel = 'main';
  const paste = createPasteController({
    api: { requestJson: async () => ({ ok: true, data: { ok: true } }) },
    notify: (m) => notices.push(m),
    getTarget: () => targetChannel,
    sendPaste: (ch, txt) => { sent.push([ch, txt]); return true; },
    resolvePasteOwner: arbiter.resolveOwner,
  });

  // Paste targeting explainer body must NOT be claimed by terminal.
  let prevented = false;
  let immediateStopped = false;
  const exEvt = {
    target: exBody,
    defaultPrevented: false,
    preventDefault() { prevented = true; this.defaultPrevented = true; },
    stopImmediatePropagation() { immediateStopped = true; },
    stopPropagation() {},
    clipboardData: { files: [], items: [], getData: () => 'explain text' },
  };
  assert.equal(paste.handlePasteEvent(exEvt), false);
  assert.equal(prevented, false);
  assert.equal(sent.length, 0);

  // Paste targeting terminal body IS claimed synchronously with stopImmediatePropagation.
  const termEvt = {
    target: termBody,
    defaultPrevented: false,
    preventDefault() { prevented = true; this.defaultPrevented = true; },
    stopImmediatePropagation() { immediateStopped = true; },
    stopPropagation() {},
    clipboardData: { files: [], items: [], getData: () => 'ls -la' },
  };
  assert.equal(paste.handlePasteEvent(termEvt), true);
  assert.equal(prevented, true);
  assert.equal(immediateStopped, true);
  assert.deepEqual(sent, [['main', 'ls -la']]);

  // Non-image file paste on terminal is rejected with clear notice (never written to PTY).
  const pdfEvt = {
    target: termBody,
    defaultPrevented: false,
    preventDefault() { this.defaultPrevented = true; },
    stopImmediatePropagation() {},
    stopPropagation() {},
    clipboardData: { files: [makeFile('paper.pdf', 'application/pdf', 9000)], items: [], getData: () => '/tmp/paper.pdf' },
  };
  assert.equal(paste.handlePasteEvent(pdfEvt), true);
  assert.equal(sent.length, 1);
  assert.equal(notices.some((m) => m.includes('文件')), true);

  // Image paste when target is standalone sys shell refuses cleanly and returns false.
  targetChannel = 'sys';
  return paste.pasteFromClipboard({
    read: async () => [{ types: ['image/png'], getType: async () => makeFile('a.png', 'image/png', 100) }],
  }).then((ok) => {
    assert.equal(ok, false);
    assert.equal(notices.some((m) => m.includes('独立 Shell')), true);
    arbiter.dispose();
  });
});

test('terminal keybar keeps Paste second-to-last (between Read and Image), uses named emoji, and preserves raw Ctrl+v', () => {
  const { doc } = createFakeDom();
  const host = doc.createElement('div');
  doc.body.appendChild(host);
  const modifiers = createModifierState();
  let pasted = 0;
  const bar = mountKeyBar({
    container: host,
    document: doc,
    modifiers,
    sendStdin: () => true,
    onToggleReadMode: () => {},
    onPasteClipboard: () => { pasted++; },
    onPasteImageFile: () => {},
  });
  const controls = bar.root.children.filter((el) => el.tagName === 'BUTTON' || el.tagName === 'LABEL');
  const pasteIdx = controls.findIndex((b) => b.getAttribute('data-action') === 'paste-text');
  assert.equal(pasteIdx, controls.length - 2, `expected Paste second-to-last (${controls.length - 2}), got ${pasteIdx}`);
  assert.equal(controls[pasteIdx - 1].getAttribute('data-action'), 'read-mode');
  assert.equal(controls[pasteIdx + 1].getAttribute('data-action'), 'paste-image');
  assert.equal(controls[pasteIdx].textContent, '📋');
  assert.match(controls[pasteIdx].getAttribute('aria-label'), /^粘贴/);

  const readMode = bar.root.querySelector('[data-action="read-mode"]');
  assert.equal(readMode.textContent, '👁');
  assert.match(readMode.getAttribute('aria-label'), /^阅读模式/);
  assert.equal(readMode.getAttribute('title'), readMode.getAttribute('aria-label'));
  assert.equal(readMode.getAttribute('aria-pressed'), 'false');
  bar.setReadMode(true);
  assert.equal(readMode.getAttribute('aria-pressed'), 'true');
  assert.equal(readMode.classList.contains('is-locked'), true);
  bar.setReadMode(false);
  assert.equal(readMode.getAttribute('aria-pressed'), 'false');
  assert.equal(readMode.classList.contains('is-locked'), false);

  const imageLabel = bar.root.querySelector('[data-action="paste-image"]');
  const imageInput = bar.root.querySelector('input[type="file"]');
  assert.equal(imageLabel.textContent, '📎');
  assert.equal(imageLabel.getAttribute('for'), imageInput.getAttribute('id'));
  assert.match(imageInput.getAttribute('aria-label'), /发送图片/);
  assert.equal(imageLabel.getAttribute('title'), imageInput.getAttribute('aria-label'));

  controls[pasteIdx].click();
  assert.equal(pasted, 1);

  // Virtual Ctrl one-shot + 'v' still produces raw 0x16.
  modifiers.bump('ctrl');
  assert.equal(modifiers.transformInput('v'), '\x16');
  bar.dispose();
});

test('explainer composer Paste button attaches images, inserts text at selection, serializes clicks, and KB tab never auto-switches on paste', async () => {
  const { doc, win } = createFakeDom();
  const host = doc.createElement('div');
  doc.body.appendChild(host);
  const kit = createDomKit(doc);
  const api = {
    getJson: async () => ({ ok: true, data: { ok: true, notes: [], events: [] } }),
    postJson: async () => ({ ok: true, data: { ok: true } }),
    requestJson: async () => ({ ok: true, data: { ok: true } }),
  };
  const controller = createExplainerController({ api, connectOnInit: false });
  const picker = { isOpen: false, element: kit.el('div'), toggle: () => false, setOpen: () => {}, repaint: () => {} };
  const composer = createComposer({ controller, kit, picker, window: win });
  host.appendChild(composer.element);

  // Explicit Paste button sits right next to Attach with SVG + label.
  assert.equal(composer.pasteBtn.getAttribute('data-action'), 'paste');
  assert.equal(composer.pasteBtn.textContent.includes('粘贴'), true);

  // Inserts plain text at current selection without overwriting surrounding text.
  composer.textarea.value = 'hello world';
  composer.textarea.selectionStart = 6;
  composer.textarea.selectionEnd = 11;
  const textOk = await composer.pasteFromClipboard({
    readText: async () => 'tensor',
  });
  assert.equal(textOk, true);
  assert.equal(composer.textarea.value, 'hello tensor');
  assert.equal(controller.state.draft, 'hello tensor');

  // Overlapping click while a slow clipboard read is pending is ignored.
  let releaseRead;
  const slowClipboard = {
    readText: () => new Promise((resolve) => { releaseRead = resolve; }),
  };
  const first = composer.pasteFromClipboard(slowClipboard);
  const second = await composer.pasteFromClipboard(slowClipboard);
  assert.equal(second, false);
  releaseRead('!');
  assert.equal(await first, true);
  assert.equal(composer.textarea.value, 'hello tensor!');

  // Stale async clipboard read after composer is hidden does not mutate draft.
  let releaseHidden;
  const hiddenPromise = composer.pasteFromClipboard({
    readText: () => new Promise((resolve) => { releaseHidden = resolve; }),
  });
  host.hidden = true;
  releaseHidden('SHOULD_NOT_INSERT');
  assert.equal(await hiddenPromise, false);
  assert.equal(composer.textarea.value, 'hello tensor!');

  // KB tab must NOT auto-switch to Chat when a paste event arrives inside explainer.
  const viewHost = doc.createElement('div');
  doc.body.appendChild(viewHost);
  const view = mountExplainerView({ container: viewHost, controller, api, document: doc, window: win });
  view.switchTab('kb');
  assert.equal(view.tab, 'kb');
  let kbPrevented = false;
  doc.dispatch('paste', {
    target: view.elements.kbPane,
    defaultPrevented: false,
    preventDefault() { kbPrevented = true; this.defaultPrevented = true; },
    stopImmediatePropagation() {},
    stopPropagation() {},
    clipboardData: { files: [], items: [], getData: () => 'kb text' },
  });
  assert.equal(view.tab, 'kb');
  assert.equal(kbPrevented, false);
  view.dispose();
});

test('bindPointerDragSession locks single primary pointer, survives capture throw, ignores synchronous lostpointercapture on release, and rolls back once on cancel/blur/dispose', () => {
  const { doc, win } = createFakeDom();
  const handle = doc.createElement('div');
  doc.body.appendChild(handle);

  const log = [];
  let releaseFiresLost = false;
  let captureThrows = false;
  handle.setPointerCapture = (id) => {
    log.push(['capture', id]);
    if (captureThrows) throw new Error('no capture');
  };
  handle.releasePointerCapture = (id) => {
    log.push(['release', id]);
    if (releaseFiresLost) handle.dispatchEvent({ type: 'lostpointercapture', pointerId: id });
  };

  const session = bindPointerDragSession(handle, {
    window: win,
    onStart: (ev) => ({ startX: ev.clientX }),
    onMove: (ev, state) => log.push(['move', ev.pointerId, ev.clientX - state.startX]),
    onCommit: (ev, state) => log.push(['commit', ev.pointerId, ev.clientX - state.startX]),
    onCancel: (state) => log.push(['cancel', state.startX]),
  });

  // Non-primary pointer and secondary mouse button are rejected.
  handle.dispatchEvent({ type: 'pointerdown', pointerId: 1, button: 0, isPrimary: false, clientX: 10 });
  handle.dispatchEvent({ type: 'pointerdown', pointerId: 2, button: 2, isPrimary: true, clientX: 10 });
  assert.equal(session.isActive(), false);

  // Start primary pointer 5; ignore simultaneous pointer 6; release fires synchronous lostpointercapture -> only commit runs once!
  releaseFiresLost = true;
  handle.dispatchEvent({ type: 'pointerdown', pointerId: 5, button: 0, isPrimary: true, clientX: 100 });
  assert.equal(session.isActive(), true);
  assert.equal(handle.classList.contains('is-dragging'), true);
  win.dispatch('pointermove', { pointerId: 6, clientX: 999 });
  win.dispatch('pointermove', { pointerId: 5, clientX: 140 });
  win.dispatch('pointerup', { pointerId: 5, clientX: 160 });
  assert.equal(session.isActive(), false);
  assert.equal(handle.classList.contains('is-dragging'), false);
  assert.deepEqual(log, [
    ['capture', 5],
    ['move', 5, 40],
    ['release', 5],
    ['commit', 5, 60],
  ]);

  // Capture throw falls back to window listeners, and pointercancel rolls back exactly once.
  log.length = 0;
  captureThrows = true;
  releaseFiresLost = false;
  handle.dispatchEvent({ type: 'pointerdown', pointerId: 7, button: 0, isPrimary: true, clientX: 200 });
  assert.equal(session.isActive(), true);
  win.dispatch('pointercancel', { pointerId: 7 });
  assert.equal(session.isActive(), false);
  assert.deepEqual(log, [
    ['capture', 7],
    ['release', 7],
    ['cancel', 200],
  ]);

  // Window blur cancels active drag and dispose cleans up all listeners.
  log.length = 0;
  handle.dispatchEvent({ type: 'pointerdown', pointerId: 8, button: 0, isPrimary: true, clientX: 300 });
  win.dispatch('blur', {});
  assert.equal(session.isActive(), false);
  assert.deepEqual(log, [
    ['capture', 8],
    ['release', 8],
    ['cancel', 300],
  ]);

  session.dispose();
  assert.equal(handle.listenerCount('pointerdown'), 0);
  assert.equal(win.listenerCount('pointermove'), 0);
  assert.equal(win.listenerCount('blur'), 0);
});
