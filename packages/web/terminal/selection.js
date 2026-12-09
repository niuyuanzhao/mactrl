// Touch selection mode for xterm (legacy app.js:5602-5950): long-pressing anywhere on a line
// selects that line via xterm's row/col API, shows two 44px drag handles and a clamped action bar
// (copy, explain, formulas, select all, cancel). Works on both DOM and WebGL renderers by falling
// back from `.xterm-selection` rects to cell geometry.

const STRINGS = Object.freeze({
  copy: '复制',
  explain: '讲解',
  math: '公式',
  selectAll: '全选',
  cancel: '取消',
  copied: (n) => `已复制 ${n} 个字符`,
  copyFailed: '复制失败',
});

const HANDLE_MARGIN_PX = 4;

/** Clamp the floating selection action bar vertically inside the terminal host bounds. */
export function selBarTop(firstTop, lastBottom, barH, hostTop, hostBottom) {
  let top = firstTop - 40;
  if (top < hostTop + 6) top = lastBottom + 8;
  return Math.min(Math.max(top, hostTop + 6), hostBottom - barH - 6);
}

/** Write text to the clipboard, falling back to a readonly off-screen textarea for iOS WebKit. */
export async function writeClipboardText(text, { window: win = globalThis.window, document: doc = globalThis.document } = {}) {
  try {
    if (typeof win?.navigator?.clipboard?.writeText === 'function') {
      await win.navigator.clipboard.writeText(text);
      return true;
    }
  } catch { /* Fall through to execCommand shim. */ }
  if (!doc?.body || typeof doc.execCommand !== 'function') return false;
  try {
    const ta = doc.createElement('textarea');
    ta.value = text;
    ta.readOnly = true;
    ta.style.position = 'fixed';
    ta.style.left = '-9999px';
    ta.style.top = '0';
    doc.body.appendChild(ta);
    ta.select?.();
    const ok = Boolean(doc.execCommand('copy'));
    ta.remove?.();
    return ok;
  } catch {
    return false;
  }
}

export function createTerminalSelection({
  document: doc,
  window: win,
  getTerminal,
  getHost,
  onAsk = null,
  onMath = null,
  onRestoreFocus = null,
  notify = () => {},
  writeClip = null,
  raf = null,
} = {}) {
  if (!doc || typeof getTerminal !== 'function' || typeof getHost !== 'function') {
    throw new TypeError('Expected document, getTerminal and getHost.');
  }
  const scheduleFrame = typeof raf === 'function'
    ? raf
    : typeof win?.requestAnimationFrame === 'function'
      ? (fn) => win.requestAnimationFrame(fn)
      : (fn) => setTimeout(fn, 0);
  const clip = typeof writeClip === 'function'
    ? writeClip
    : (text) => writeClipboardText(text, { window: win, document: doc });

  let active = false;
  let target = null;
  let epoch = 0;
  let anchor = null;
  let focus = null;
  let ui = null;

  function screenEl(ch) {
    return getHost(ch)?.querySelector?.('.xterm-screen') ?? null;
  }

  function pxToCell(clientX, clientY, ch = 'main') {
    const term = getTerminal(ch);
    const screen = screenEl(ch);
    if (!term || !screen || typeof screen.getBoundingClientRect !== 'function') return null;
    const r = screen.getBoundingClientRect();
    const cw = r.width / term.cols;
    const chPx = r.height / term.rows;
    if (!cw || !chPx) return null;
    return {
      col: Math.max(0, Math.min(term.cols - 1, Math.floor((clientX - r.left) / cw))),
      row: Math.max(0, Math.min(term.rows - 1, Math.floor((clientY - r.top) / chPx))),
    };
  }

  function rectsFromCells() {
    const term = getTerminal(target);
    const screen = screenEl(target);
    if (!term || !screen || !anchor || !focus) return [];
    const r = screen.getBoundingClientRect();
    const cw = r.width / term.cols;
    const chPx = r.height / term.rows;
    if (!cw || !chPx) return [];
    let a = anchor;
    let b = focus;
    if (b.row < a.row || (b.row === a.row && b.col < a.col)) [a, b] = [b, a];
    const out = [];
    for (let row = Math.max(0, a.row); row <= Math.min(term.rows - 1, b.row); row++) {
      const c0 = row === a.row ? a.col : 0;
      const c1 = row === b.row ? b.col : term.cols - 1;
      const left = r.left + c0 * cw;
      const top = r.top + row * chPx;
      const width = (c1 - c0 + 1) * cw;
      out.push({ left, top, width, height: chPx, right: left + width, bottom: top + chPx });
    }
    return out;
  }

  function selectionRects() {
    const layer = getHost(target)?.querySelector?.('.xterm-selection');
    const dom = layer
      ? Array.from(layer.children || []).map((d) => d.getBoundingClientRect()).filter((r) => r.height > 0 && r.width > 0)
      : [];
    return dom.length ? dom : rectsFromCells();
  }

  function readEnds(term) {
    const pos = term?.getSelectionPosition?.();
    if (!pos) return;
    const base = term.buffer?.active?.viewportY ?? 0;
    anchor = { col: pos.start.x, row: pos.start.y - base };
    focus = pos.end.x > 0 || pos.start.y === pos.end.y
      ? { col: Math.max(0, pos.end.x - 1), row: pos.end.y - base }
      : { col: term.cols - 1, row: pos.end.y - base - 1 };
  }

  function killUI() {
    if (!ui) return;
    ui.a?.remove?.();
    ui.b?.remove?.();
    ui.bar?.remove?.();
    ui = null;
  }

  function placeHandle(handle, x, y) {
    const vw = win?.innerWidth ?? 1024;
    const vh = win?.innerHeight ?? 768;
    handle.style.left = `${Math.max(HANDLE_MARGIN_PX, Math.min(vw - HANDLE_MARGIN_PX, x))}px`;
    handle.style.top = `${Math.max(HANDLE_MARGIN_PX, Math.min(vh - HANDLE_MARGIN_PX, y))}px`;
  }

  function makeHandle(which) {
    const handle = doc.createElement('div');
    handle.className = `ws-sel-handle ws-sel-${which}`;
    handle.setAttribute('data-sel-handle', which);
    handle.addEventListener('touchstart', (e) => {
      e.preventDefault?.();
      e.stopPropagation?.();
      if (ui) ui.dragging = which;
    }, { passive: false });
    handle.addEventListener('touchmove', (e) => {
      if (!ui || ui.dragging !== which || (e.touches?.length ?? 0) !== 1) return;
      e.preventDefault?.();
      e.stopPropagation?.();
      const cell = pxToCell(e.touches[0].clientX, e.touches[0].clientY, target);
      if (!cell) return;
      if (which === 'a') anchor = cell;
      else focus = cell;
      applySelection();
    }, { passive: false });
    const stop = (e) => {
      e.stopPropagation?.();
      if (ui) ui.dragging = null;
    };
    handle.addEventListener('touchend', stop, { passive: true });
    handle.addEventListener('touchcancel', stop, { passive: true });
    return handle;
  }

  async function doCopy() {
    if (!target) return false;
    const ch = target;
    const text = getTerminal(ch)?.getSelection?.() ?? '';
    if (!text) return false;
    const myEpoch = epoch;
    const ok = await clip(text);
    notify(ok ? STRINGS.copied(text.length) : STRINGS.copyFailed);
    if (myEpoch !== epoch) return ok;
    if (ok) {
      exit(ch);
      onRestoreFocus?.(ch);
    }
    return ok;
  }

  function makeBar() {
    const bar = doc.createElement('div');
    bar.className = 'ws-sel-bar';
    const mk = (label, action, fn) => {
      const btn = doc.createElement('button');
      btn.setAttribute('type', 'button');
      btn.setAttribute('data-sel-action', action);
      btn.textContent = label;
      btn.addEventListener('click', (e) => {
        e.preventDefault?.();
        e.stopPropagation?.();
        fn();
      });
      btn.addEventListener('touchstart', (e) => e.stopPropagation?.(), { passive: true });
      return btn;
    };
    bar.appendChild(mk(STRINGS.copy, 'copy', () => { void doCopy(); }));
    if (target === 'main') {
      if (typeof onAsk === 'function') bar.appendChild(mk(STRINGS.explain, 'explain', () => { void onAsk(); }));
      if (typeof onMath === 'function') bar.appendChild(mk(STRINGS.math, 'math', () => onMath()));
    }
    bar.appendChild(mk(STRINGS.selectAll, 'all', () => {
      const term = getTerminal(target);
      if (!term) return;
      epoch++;
      term.selectAll?.();
      readEnds(term);
      paintSoon();
    }));
    bar.appendChild(mk(STRINGS.cancel, 'cancel', () => {
      const ch = target;
      exit(ch);
      if (ch) onRestoreFocus?.(ch);
    }));
    return bar;
  }

  function paintUI() {
    if (!active || !target) return;
    const rects = selectionRects();
    if (!rects.length) { killUI(); return; }
    if (!ui && doc.body) {
      ui = { a: makeHandle('a'), b: makeHandle('b'), bar: makeBar(), dragging: null };
      doc.body.appendChild(ui.a);
      doc.body.appendChild(ui.b);
      doc.body.appendChild(ui.bar);
    }
    if (!ui) return;
    const first = rects[0];
    const last = rects[rects.length - 1];
    placeHandle(ui.a, first.left, first.top + first.height / 2);
    placeHandle(ui.b, last.right, last.top + last.height / 2);
    const hostRect = getHost(target)?.getBoundingClientRect?.() ?? { top: 0, bottom: win?.innerHeight ?? 768 };
    const vw = win?.innerWidth ?? 1024;
    ui.bar.style.left = `${Math.max(6, Math.min(vw - (ui.bar.offsetWidth || 160) - 6, first.left))}px`;
    ui.bar.style.top = `${selBarTop(first.top, last.bottom, ui.bar.offsetHeight || 34, hostRect.top, hostRect.bottom)}px`;
  }

  function paintSoon() {
    scheduleFrame(() => scheduleFrame(paintUI));
  }

  function applySelection() {
    const term = getTerminal(target);
    if (!term || !anchor || !focus) return;
    let a = anchor;
    let b = focus;
    if (b.row < a.row || (b.row === a.row && b.col < a.col)) [a, b] = [b, a];
    const len = (b.row - a.row) * term.cols + (b.col - a.col) + 1;
    epoch++;
    term.select?.(a.col, a.row + (term.buffer?.active?.viewportY ?? 0), Math.max(1, len));
    paintSoon();
  }

  function enter(clientY, ch = 'main') {
    const term = getTerminal(ch);
    const cell = pxToCell(0, clientY, ch);
    if (!term || !cell) return false;
    exit();
    target = ch;
    getHost(ch)?.classList?.add?.('term-selecting');
    active = true;
    const base = term.buffer?.active?.viewportY ?? 0;
    term.selectLines?.(cell.row + base, cell.row + base);
    readEnds(term);
    if (!anchor) {
      anchor = { col: 0, row: cell.row };
      focus = { col: Math.max(0, term.cols - 1), row: cell.row };
    }
    win?.navigator?.vibrate?.(10);
    paintSoon();
    return true;
  }

  function extendTo(clientX, clientY, ch = target) {
    if (!active || target !== ch) return false;
    const cell = pxToCell(clientX, clientY, ch);
    if (!cell) return false;
    focus = cell;
    applySelection();
    return true;
  }

  function exit(ch = target) {
    if (!target || (ch !== undefined && ch !== null && target !== ch)) return false;
    const prev = target;
    epoch++;
    target = null;
    anchor = null;
    focus = null;
    active = false;
    getTerminal(prev)?.clearSelection?.();
    getHost(prev)?.classList?.remove?.('term-selecting');
    killUI();
    return true;
  }

  return {
    get active() { return active; },
    get target() { return target; },
    isSelecting: (ch) => active && (ch === undefined ? true : target === ch),
    pxToCell,
    enter,
    extendTo,
    exit,
    paintUI,
    paintSoon,
    doCopy,
    dispose: () => exit(),
  };
}
