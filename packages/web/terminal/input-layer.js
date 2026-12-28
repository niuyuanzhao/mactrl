// Terminal input layer: key remaps, sticky key-bar modifiers, wheel/touch scrolling as SGR mouse
// wheel reports, and the touch key bar. Everything sends through injected callbacks so read mode
// (keyboard suppressed) still lets the key bar, touch scrolling and paste reach the PTY.

import { attachGestureSurface } from './surface.js';

export const UNDO_SEQ = '\x1f';
export const NEWLINE_SEQ = '\x0a';

export const KEY_SEQUENCES = Object.freeze({
  esc: '\x1b',
  tab: '\t',
  up: '\x1b[A',
  down: '\x1b[B',
  left: '\x1b[D',
  right: '\x1b[C',
  home: '\x1b[H',
  end: '\x1b[F',
  enter: '\r',
  redraw: '\x0c',
});

const STRINGS = Object.freeze({
  ctrl: 'Ctrl',
  shift: 'Shift',
  alt: 'Alt',
  esc: 'Esc',
  tab: 'Tab',
  enter: '⏎',
  enterTitle: '提交（Shift 锁定时为换行）',
  up: '↑',
  down: '↓',
  left: '←',
  right: '→',
  home: 'Home',
  end: 'End',
  redraw: '^L',
  redrawTitle: '让应用重绘整个屏幕（Ctrl+L）',
  readMode: '👁',
  readModeTitle: '阅读模式：收起键盘，腾出屏幕空间（关闭后恢复输入）',
  pasteText: '📋',
  pasteTextTitle: '粘贴剪贴板内容（图片发送给 Claude，文本输入终端）',
  pasteImage: '📎',
  pasteImageTitle: '向 Claude 发送图片（相册/拍照）',
  toolbarLabel: '辅助按键条',
});

const MODIFIERS = Object.freeze(['ctrl', 'shift', 'alt']);
const KEY_ORDER = Object.freeze(['esc', 'tab', 'enter', 'up', 'down', 'left', 'right', 'home', 'end', 'redraw']);
const REPEATABLE = new Set(['up', 'down', 'left', 'right']);
const HOLD_MS = 450;
const REPEAT_MS = 80;
const TAP_SLOP_PX = 10;
const TAP_MS = 400;
const SCROLL_SENSITIVITY = 0.2;
const SCROLL_MAX_STEP = 30;
const SCROLL_FLUSH_MS = 50;

/** Three-state sticky modifiers (off -> one-shot -> locked -> off) used by the key bar. */
export function createModifierState({ onChange } = {}) {
  const level = { ctrl: 0, shift: 0, alt: 0 };
  const changed = () => onChange?.({ ...level });

  function bump(name) {
    if (!MODIFIERS.includes(name)) return;
    level[name] = (level[name] + 1) % 3;
    changed();
  }

  function consume() {
    let did = false;
    for (const name of MODIFIERS) {
      if (level[name] === 1) {
        level[name] = 0;
        did = true;
      }
    }
    if (did) changed();
  }

  function any() {
    return MODIFIERS.some((name) => level[name] > 0);
  }

  // Shift first (glyph), then Ctrl (control code), then Alt (ESC prefix).
  function applyToChar(ch) {
    let out = String(ch);
    if (level.shift > 0 && out.length === 1) out = out.toUpperCase();
    if (level.ctrl > 0 && out.length === 1) {
      const lower = out.toLowerCase();
      if (lower >= 'a' && lower <= 'z') out = String.fromCharCode(lower.charCodeAt(0) - 96);
      else if (out === '[') out = '\x1b';
      else if (out === ' ') out = '\x00';
      else if (out === '\\') out = '\x1c';
    }
    if (level.alt > 0) out = `\x1b${out}`;
    return out;
  }

  // CSI modifier parameter: 1 + shift(1) + alt(2) + ctrl(4).
  function applyToSeq(seq) {
    if (!any()) return seq;
    if (seq === '\r') {
      const out = level.shift > 0 ? NEWLINE_SEQ : '\r';
      return level.alt > 0 ? `\x1b${out}` : out;
    }
    if (seq === '\t') {
      const out = level.shift > 0 ? '\x1b[Z' : '\t';
      return level.alt > 0 ? `\x1b${out}` : out;
    }
    const m = 1 + (level.shift > 0 ? 1 : 0) + (level.alt > 0 ? 2 : 0) + (level.ctrl > 0 ? 4 : 0);
    return seq
      .replace(/^\x1b\[([A-H])$/, `\x1b[1;${m}$1`)
      .replace(/^\x1b\[(\d+)~$/, `\x1b[$1;${m}~`);
  }

  // Typed single characters pick up armed modifiers and consume one-shot ones.
  function transformInput(data) {
    if (!any() || typeof data !== 'string' || data.length !== 1) return data;
    const out = applyToChar(data);
    consume();
    return out;
  }

  return {
    get state() { return { ...level }; },
    bump,
    consume,
    any,
    applyToChar,
    applyToSeq,
    transformInput,
  };
}

export function isApplePlatform(nav = globalThis.navigator) {
  return /^(Mac|iPhone|iPad|iPod)/.test(nav?.platform || '');
}

/**
 * xterm custom key handler: Cmd+Z or Ctrl+Z -> undo byte, Shift+Enter -> newline byte, and on
 * non-Apple platforms Ctrl+V falls through to the browser paste path. Returns false when handled.
 */
export function createTerminalKeyHandler({ sendStdin, isApple = isApplePlatform() } = {}) {
  return (event) => {
    if (!event || event.type !== 'keydown') return true;
    if (event.keyCode === 90 || event.code === 'KeyZ') {
      if (event.shiftKey || event.altKey) return true;
      if (Boolean(event.ctrlKey) === Boolean(event.metaKey)) return true;
      event.preventDefault?.();
      sendStdin(UNDO_SEQ);
      return false;
    }
    if (event.keyCode === 13 || event.code === 'Enter') {
      if (!event.shiftKey || event.ctrlKey || event.altKey || event.metaKey) return true;
      event.preventDefault?.();
      sendStdin(NEWLINE_SEQ);
      return false;
    }
    if (event.keyCode === 86 || event.code === 'KeyV') {
      if (!event.ctrlKey || event.altKey || event.metaKey || event.shiftKey || isApple) return true;
      return false;
    }
    return true;
  };
}

/**
 * SysTerm xterm custom key handler: preserves all native shell keys (Ctrl+Z job control,
 * Shift+Enter, etc.), only letting bare Ctrl+V fall through to browser paste on non-Apple platforms.
 */
export function createSysTerminalKeyHandler({ isApple = isApplePlatform() } = {}) {
  return (event) => {
    if (!event || event.type !== 'keydown') return true;
    if (event.keyCode === 86 || event.code === 'KeyV') {
      if (!event.ctrlKey || event.altKey || event.metaKey || event.shiftKey || isApple) return true;
      return false;
    }
    return true;
  };
}

/**
 * Pixel-accumulating scroller that emits SGR wheel reports: vertical (CSI < 64/65 ; col ; row M)
 * and horizontal (CSI < 66/67 ; col ; row M), coalesced per flush window and capped per window,
 * so trackpads and touch drags scroll both vertically and across wide tables/code blocks cleanly.
 */
export function createWheelScroller({
  send,
  cellAt = () => null,
  getSize = () => ({ cols: 80, rows: 24 }),
  canScrollX = () => true,
  setTimer = (fn, ms) => setTimeout(fn, ms),
  clearTimer = (id) => clearTimeout(id),
} = {}) {
  let accY = 0;
  let pendingY = 0;
  let accX = 0;
  let pendingX = 0;
  let point = null;
  let timer = null;

  function emitAxis(n, posButton, negButton, col, row) {
    if (!n) return;
    send(`\x1b[<${n > 0 ? posButton : negButton};${col};${row}M`.repeat(Math.min(Math.abs(n), SCROLL_MAX_STEP)));
  }

  function flush() {
    const ny = pendingY;
    const nx = pendingX;
    pendingY = 0;
    pendingX = 0;
    if (ny || nx) {
      const cell = point ? cellAt(point.x, point.y) : null;
      point = null;
      const size = getSize() ?? {};
      const col = cell ? cell.col + 1 : Math.max(1, Math.ceil((size.cols || 80) / 2));
      const row = cell ? cell.row + 1 : Math.max(1, Math.ceil((size.rows || 24) / 2));
      emitAxis(ny, 64, 65, col, row);
      emitAxis(nx, 66, 67, col, row);
    }
    timer = setTimer(() => {
      timer = null;
      if (pendingY || pendingX) flush();
    }, SCROLL_FLUSH_MS);
  }

  function scroll(dy, x, y) {
    if (Number.isFinite(x) && Number.isFinite(y)) point = { x, y };
    accY += dy * SCROLL_SENSITIVITY;
    const n = Math.trunc(accY);
    if (!n) return;
    accY -= n;
    pendingY += n;
    if (timer === null) flush();
  }

  function scrollX(dx, x, y) {
    if (!canScrollX()) return;
    if (Number.isFinite(x) && Number.isFinite(y)) point = { x, y };
    accX += dx * SCROLL_SENSITIVITY;
    const n = Math.trunc(accX);
    if (!n) return;
    accX -= n;
    pendingX += n;
    if (timer === null) flush();
  }

  function wheelPx(delta, mode) {
    let px = Number(delta) || 0;
    if (mode === 1) px *= 16;
    else if (mode === 2) px *= 400;
    return px;
  }

  function wheel(event) {
    const mode = event?.deltaMode;
    let dx = wheelPx(event?.deltaX, mode);
    let dy = wheelPx(event?.deltaY, mode);
    if (event?.shiftKey && !dx && dy) {
      dx = dy;
      dy = 0;
    }
    if (dx && Math.abs(dx) > Math.abs(dy)) {
      scrollX(-dx, event?.clientX, event?.clientY);
    } else {
      scroll(-dy, event?.clientX, event?.clientY);
    }
    return false;
  }

  function cancel() {
    if (timer !== null) clearTimer(timer);
    timer = null;
    accY = 0;
    pendingY = 0;
    accX = 0;
    pendingX = 0;
    point = null;
  }

  return { scroll, scrollX, canScrollX, wheel, cancel };
}

function midpointY(touches) {
  return (touches[0].clientY + touches[1].clientY) / 2;
}

const NON_TERMINAL_TOUCH_TARGETS = [
  '.ws-sel-handle', '.ws-sel-bar', '.ws-keybar',
  'button', 'input', 'select', 'textarea', 'label', 'a[href]', '[role="button"]', '[contenteditable="true"]',
];

/**
 * One-finger vertical or horizontal drag and two-finger drag scroll the terminal through the wheel
 * scroller (horizontal drag emits SGR 66/67 anchored at the touch-start cell for wide tables/code).
 * A stationary long press enters selection and can drag its focus. A short stationary tap focuses
 * the terminal, or dismisses an existing selection on release without focusing. Returns a disposer.
 */
export function attachTouchScroll(el, scroller, {
  onTap,
  isSelecting = () => false,
  onEnterSelect = null,
  onExtendSelect = null,
  onEndExtendSelect = null,
  onScrollSelect = null,
  onExitSelect = null,
  longPressMs = HOLD_MS,
  setTimer = (fn, ms) => setTimeout(fn, ms),
  clearTimer = (id) => clearTimeout(id),
  now = () => Date.now(),
} = {}) {
  if (!el || typeof el.addEventListener !== 'function') return () => {};
  const doc = el.ownerDocument;
  let start = null;
  let lastY = null;
  let lastX = null;
  // A blocked selection gesture remains ineligible to dismiss or scroll until the next gesture.
  let mode = null;
  let lpTimer = null;
  const offs = [];
  const on = (type, fn, target = el, options = { passive: false }) => {
    target.addEventListener(type, fn, options);
    offs.push(() => target.removeEventListener(type, fn, options));
  };
  const stopLongPress = () => {
    if (lpTimer !== null) { clearTimer(lpTimer); lpTimer = null; }
  };
  const reset = () => {
    stopLongPress();
    start = null;
    lastY = null;
    lastX = null;
    mode = null;
  };
  const isTerminalTarget = (target) => {
    const node = target?.nodeType === 3 ? target.parentNode : target;
    return (node === el || el.contains?.(node))
      && !NON_TERMINAL_TOUCH_TARGETS.some((selector) => node?.closest?.(selector));
  };
  const selectionGesture = () => mode === 'select-tap' || mode === 'select-drag'
    || mode === 'select-scroll' || mode === 'blocked';
  const blockSelection = () => {
    if (mode === 'select-drag') onEndExtendSelect?.();
    mode = 'blocked';
  };
  const travel = (t) => Math.hypot(t.clientX - start.x, t.clientY - start.y);
  if (doc?.addEventListener) {
    // A second finger can land on a handle or action bar outside the terminal's event path.
    const capture = { capture: true, passive: true };
    on('touchstart', (e) => {
      if ((e.touches?.length ?? 0) <= 1) return;
      stopLongPress();
      if (selectionGesture()) blockSelection();
    }, doc, capture);
    on('touchcancel', () => {
      if (selectionGesture()) blockSelection();
    }, doc, capture);
  }
  on('touchstart', (e) => {
    stopLongPress();
    const touches = e.touches ?? [];
    const selecting = isSelecting();
    if (touches.length >= 2) {
      scroller.cancel();
      if (mode === 'select-drag') onEndExtendSelect?.();
      mode = selecting || selectionGesture() ? 'blocked' : 'multi';
      lastY = mode === 'multi' && touches.length === 2 ? midpointY(touches) : null;
      if (mode === 'multi' || isTerminalTarget(e.target ?? el)) e.preventDefault?.();
      return;
    }
    if (touches.length !== 1) return;
    const t = touches[0];
    lastY = null;
    lastX = null;
    start = { id: t.identifier, x: t.clientX, y: t.clientY, at: now() };
    if (selecting) {
      const terminalTarget = isTerminalTarget(t.target ?? e.target ?? el);
      mode = terminalTarget && Number.isInteger(t.identifier) ? 'select-tap' : 'blocked';
      if (terminalTarget) e.preventDefault?.();
      return;
    }
    mode = 'single';
    if (typeof onEnterSelect === 'function') {
      lpTimer = setTimer(() => {
        lpTimer = null;
        if (isSelecting()) return;
        scroller.cancel();
        if (onEnterSelect(t.clientY, t.clientX) !== false && isSelecting()) mode = 'select-drag';
      }, longPressMs);
    }
  });
  on('touchmove', (e) => {
    const touches = e.touches ?? [];
    if (selectionGesture()) {
      const t = touches[0];
      if (touches.length !== 1 || t.identifier !== start?.id) blockSelection();
      if (mode === 'select-tap' && travel(t) >= TAP_SLOP_PX) {
        const vertical = Math.abs(t.clientY - start.y) >= Math.abs(t.clientX - start.x);
        mode = vertical && onScrollSelect ? 'select-scroll' : 'blocked';
        lastY = start.y;
      }
      if (isTerminalTarget(e.target ?? el)) {
        e.preventDefault?.();
        if (mode === 'select-drag' && isSelecting()) onExtendSelect?.(t.clientX, t.clientY);
        if (mode === 'select-scroll' && isSelecting()) {
          if (onScrollSelect(t.clientY - lastY, t.clientX, t.clientY) !== true) mode = 'blocked';
          lastY = t.clientY;
        }
      }
      return;
    }
    if (isSelecting()) return;
    if (mode === 'multi') {
      if (touches.length !== 2) return;
      e.preventDefault?.();
      const y = midpointY(touches);
      const x = (touches[0].clientX + touches[1].clientX) / 2;
      if (lastY !== null) scroller.scroll(y - lastY, x, y);
      lastY = y;
      return;
    }
    if (!start || touches.length !== 1 || touches[0].identifier !== start.id) return;
    const t = touches[0];
    if (mode !== 'scroll' && mode !== 'hscroll') {
      if (travel(t) < TAP_SLOP_PX) return;
      stopLongPress();
      if (Math.abs(t.clientX - start.x) > Math.abs(t.clientY - start.y)) {
        if (typeof scroller.scrollX !== 'function' || scroller.canScrollX?.() === false) return;
        mode = 'hscroll';
        lastX = start.x;
      } else {
        mode = 'scroll';
        lastY = start.y;
      }
    }
    e.preventDefault?.();
    if (mode === 'hscroll') {
      // Anchor SGR coordinates at the gesture origin so vertical finger drift stays on the table row.
      scroller.scrollX(t.clientX - lastX, start.x, start.y);
      lastX = t.clientX;
      return;
    }
    scroller.scroll(t.clientY - lastY, t.clientX, t.clientY);
    lastY = t.clientY;
  });
  on('touchend', (e) => {
    stopLongPress();
    const selecting = isSelecting();
    const terminalTarget = (selecting || selectionGesture()) && isTerminalTarget(e.target ?? el);
    if (terminalTarget) e.preventDefault?.();
    if ((e.touches ?? []).length) {
      if (selectionGesture()) blockSelection();
      lastY = null;
      return;
    }
    const changed = e.changedTouches ?? [];
    const t = changed[0];
    const tap = start && changed.length === 1 && t.identifier === start.id
      && travel(t) < TAP_SLOP_PX && now() - start.at < TAP_MS;
    let exit = false;
    if (mode === 'select-tap' && selecting && terminalTarget && tap) {
      // TouchEvent.target stays at the origin even if the finger lifts over a control.
      const hit = typeof doc?.elementFromPoint === 'function'
        ? doc.elementFromPoint(t.clientX, t.clientY) : (t.target ?? e.target ?? el);
      exit = isTerminalTarget(hit);
    }
    const focus = !selecting && mode === 'single' && tap;
    const endingExtend = mode === 'select-drag';
    const tapX = t?.clientX;
    const tapY = t?.clientY;
    reset();
    if (endingExtend) onEndExtendSelect?.();
    if (exit) onExitSelect?.(tapX, tapY);
    else if (focus) onTap?.();
  });
  on('touchcancel', () => {
    scroller.cancel();
    const endingExtend = mode === 'select-drag';
    reset();
    if (endingExtend) onEndExtendSelect?.();
  });
  return () => {
    reset();
    for (const off of offs.splice(0)) off();
  };
}

function makeButton(doc, label, attrs = {}) {
  const btn = doc.createElement('button');
  btn.setAttribute('type', 'button');
  btn.textContent = label;
  for (const [name, value] of Object.entries(attrs)) {
    if (value !== undefined && value !== null) btn.setAttribute(name, String(value));
  }
  return btn;
}

/**
 * Touch key bar: sticky Ctrl/Shift/Alt, navigation keys with hold-to-repeat for arrows, read mode,
 * clipboard paste and image picker. Keys fire on pointerup only when the finger did not travel
 * (the bar scrolls horizontally); arrows repeat from HOLD_MS at REPEAT_MS.
 */
export function mountKeyBar({
  container,
  document: doc = container?.ownerDocument ?? globalThis.document,
  modifiers,
  sendStdin,
  focusTerminal = () => {},
  onToggleReadMode = null,
  onPasteClipboard = null,
  onPasteImageFile = null,
  setTimer = (fn, ms) => setTimeout(fn, ms),
  clearTimer = (id) => clearTimeout(id),
  setRepeat = (fn, ms) => setInterval(fn, ms),
  clearRepeat = (id) => clearInterval(id),
} = {}) {
  if (!container || !doc) throw new TypeError('Expected a key bar container.');
  if (!modifiers || typeof sendStdin !== 'function') throw new TypeError('Expected modifiers and sendStdin.');
  const root = doc.createElement('div');
  root.className = 'ws-keybar';
  root.setAttribute('role', 'toolbar');
  root.setAttribute('aria-label', STRINGS.toolbarLabel);
  const offs = [];
  const on = (target, type, fn, opts) => {
    target.addEventListener(type, fn, opts);
    offs.push(() => target.removeEventListener(type, fn, opts));
  };
  const modButtons = new Map();

  function paintModifiers() {
    const state = modifiers.state;
    for (const [name, btn] of modButtons) {
      btn.classList.toggle('is-armed', state[name] === 1);
      btn.classList.toggle('is-locked', state[name] === 2);
      btn.setAttribute('aria-pressed', String(state[name] > 0));
    }
  }

  function wireKey(btn, key, isModifier) {
    let repeatTimer = null, fired = false, heldSeq = '';
    const stopRepeat = () => { if (repeatTimer !== null) { clearRepeat(repeatTimer); repeatTimer = null; } };
    on(btn, 'mousedown', (e) => e.preventDefault?.());
    offs.push(attachGestureSurface(btn, {
      document: doc, slopPx: TAP_SLOP_PX, holdMs: !isModifier && REPEATABLE.has(key) ? HOLD_MS : 0,
      holdAllPointers: true, setTimer, clearTimer,
      onStart(_c, e) { e?.preventDefault?.(); fired = false; },
      onHold() {
        heldSeq = modifiers.applyToSeq(KEY_SEQUENCES[key] ?? '');
        sendStdin(heldSeq); modifiers.consume(); fired = true;
        repeatTimer = setRepeat(() => sendStdin(heldSeq), REPEAT_MS);
      },
      onMove(c) { if (c.moved) stopRepeat(); },
      onCancel() { stopRepeat(); },
      onEnd(c) {
        stopRepeat();
        if (c.moved) return;
        if (fired) { focusTerminal(); return; }
        if (isModifier) { modifiers.bump(key); paintModifiers(); focusTerminal(); return; }
        sendStdin(modifiers.applyToSeq(KEY_SEQUENCES[key] ?? ''));
        modifiers.consume(); paintModifiers(); focusTerminal();
      },
    }));
  }

  for (const name of MODIFIERS) {
    const btn = makeButton(doc, STRINGS[name], { 'data-k': name, 'data-mod': '1', 'aria-pressed': 'false' });
    modButtons.set(name, btn);
    wireKey(btn, name, true);
    root.appendChild(btn);
  }
  const appendKey = (key) => {
    const title = key === 'enter' ? STRINGS.enterTitle : key === 'redraw' ? STRINGS.redrawTitle : undefined;
    const btn = makeButton(doc, STRINGS[key], { 'data-k': key, title });
    wireKey(btn, key, false);
    root.appendChild(btn);
  };
  appendKey('esc');
  if (typeof onPasteClipboard === 'function') {
    const btn = makeButton(doc, STRINGS.pasteText, {
      'data-action': 'paste-text',
      title: STRINGS.pasteTextTitle,
      'aria-label': STRINGS.pasteTextTitle,
    });
    on(btn, 'mousedown', (e) => e.preventDefault?.());
    on(btn, 'click', () => onPasteClipboard());
    root.appendChild(btn);
  }
  for (const key of KEY_ORDER) {
    if (key === 'esc') continue;
    appendKey(key);
  }

  let readModeBtn = null;
  if (typeof onToggleReadMode === 'function') {
    readModeBtn = makeButton(doc, STRINGS.readMode, {
      'data-action': 'read-mode',
      title: STRINGS.readModeTitle,
      'aria-label': STRINGS.readModeTitle,
      'aria-pressed': 'false',
    });
    // Release focus one event earlier than click so leaving read mode re-focuses cleanly on iOS.
    on(readModeBtn, 'pointerdown', () => {
      const active = doc.activeElement;
      if (active && active !== doc.body && typeof active.blur === 'function' && active.readOnly) active.blur();
    });
    on(readModeBtn, 'click', () => onToggleReadMode());
    root.appendChild(readModeBtn);
  }
  if (typeof onPasteImageFile === 'function') {
    // A native <label for=input> opens the picker without script-initiated clicks (iOS ignores those).
    const inputId = `ws-paste-file-${Math.random().toString(36).slice(2, 10)}`;
    const input = doc.createElement('input');
    input.setAttribute('type', 'file');
    input.setAttribute('accept', 'image/*');
    input.setAttribute('id', inputId);
    input.setAttribute('aria-label', STRINGS.pasteImageTitle);
    input.className = 'ws-visually-hidden';
    const label = doc.createElement('label');
    label.setAttribute('for', inputId);
    label.setAttribute('title', STRINGS.pasteImageTitle);
    label.setAttribute('data-action', 'paste-image');
    label.className = 'ws-keybar-label';
    label.textContent = STRINGS.pasteImage;
    on(input, 'change', () => {
      const file = input.files && input.files[0];
      if (file) onPasteImageFile(file);
      input.value = '';
    });
    root.appendChild(label);
    root.appendChild(input);
  }
  container.appendChild(root);
  paintModifiers();

  return {
    root,
    paintModifiers,
    setReadMode(active) {
      if (!readModeBtn) return;
      readModeBtn.classList.toggle('is-locked', Boolean(active));
      readModeBtn.setAttribute('aria-pressed', String(Boolean(active)));
    },
    dispose() {
      for (const off of offs.splice(0)) off();
      root.remove?.();
    },
  };
}
