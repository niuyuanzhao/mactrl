// Terminal-local shared viewport read model (`screenSnapshot`) and gesture surface (`attachGestureSurface`).
import { resolveTerminalRowLinks } from './links.js';

/** Describe the cell grid for a terminal or fallback view at its current client rect. */
export function terminalGrid(term, rect) {
  const { cols, rows } = term ?? {};
  if (!(rect?.width > 0 && rect.height > 0 && cols > 0 && rows > 0)) return null;
  const cw = rect.width / cols, rh = rect.height / rows;
  const positionAt = (x, y) => ({ x: (x - rect.left) / cw, y: (y - rect.top) / rh });
  const cellAt = (x, y, clamp = true) => {
    const p = positionAt(x, y);
    if (!clamp && (p.x < 0 || p.y < 0 || p.x >= cols || p.y >= rows)) return null;
    return {
      col: Math.max(0, Math.min(cols - 1, Math.floor(p.x))),
      row: Math.max(0, Math.min(rows - 1, Math.floor(p.y))),
    };
  };
  return { term, cols, rows, rect, cw, rh, base: term.buffer?.active?.viewportY ?? 0, positionAt, cellAt };
}

/** Extract a compact background-style key for one xterm cell, or null when unsupported. */
export function readCellBgKey(cell) {
  if (!cell || typeof cell.isBgDefault !== 'function') return null;
  if (cell.isInverse?.()) {
    return `inv:${cell.isFgDefault?.() ? 'd' : (cell.isFgRGB?.() ? `r${cell.getFgColor?.()}` : `p${cell.getFgColor?.()}`)}`;
  }
  if (cell.isBgDefault()) return 'd';
  if (cell.isBgRGB?.()) return `r${cell.getBgColor?.()}`;
  if (cell.isBgPalette?.()) return `p${cell.getBgColor?.()}`;
  return 'd';
}

/** Lazily populated per-frame xterm viewport read model with independent text/style/link caches. */
export function screenSnapshot(term, { element = null, geometry = null, bufferGeneration = 0, dirtyRange = null } = {}) {
  const buf = term?.buffer?.active ?? null, rows = term?.rows ?? 0, cols = term?.cols ?? 0, base = buf?.viewportY ?? 0;
  const textCache = new Array(rows), bgCache = new Array(rows), linkCache = new Map();
  let rectCache = geometry ?? null;

  const textAt = (r) => (r < 0 || r >= rows ? '' : (textCache[r] ??= buf?.getLine?.(base + r)?.translateToString?.(true) ?? ''));
  const lines = (n = rows) => {
    const count = Math.max(0, Math.min(rows, n));
    if (!buf?.getLine || count <= 0) return null;
    const out = new Array(count);
    for (let r = 0; r < count; r++) out[r] = textAt(r);
    return out;
  };
  const bgKeysAt = (r) => {
    if (r < 0 || r >= rows || cols <= 0) return null;
    if (bgCache[r] !== undefined) return bgCache[r];
    const line = buf?.getLine?.(base + r);
    if (!line?.getCell) return (bgCache[r] = null);
    const out = new Array(cols); let has = false;
    for (let c = 0; c < cols; c++) { const k = readCellBgKey(line.getCell(c)); if (k !== null) has = true; out[c] = k; }
    return (bgCache[r] = has ? out : null);
  };
  const linksAt = (r) => {
    if (r < 0 || r >= rows) return [];
    const y1 = base + r + 1;
    let found = linkCache.get(y1);
    if (found === undefined) { found = resolveTerminalRowLinks(term, y1); linkCache.set(y1, found); }
    return found;
  };
  const screenRect = () => {
    if (rectCache) return rectCache;
    const screen = element?.classList?.contains?.('xterm-screen') ? element : element?.querySelector?.('.xterm-screen');
    const r = screen?.getBoundingClientRect?.();
    return r && r.width > 0 && r.height > 0 ? (rectCache = r) : null;
  };
  let grid;
  const cellAt = (cx, cy, { oneBased = false, clamp = false } = {}) => {
    grid ??= terminalGrid({ cols, rows }, screenRect());
    const cell = grid?.cellAt(cx, cy, clamp);
    if (!cell) return null;
    return oneBased ? { x: cell.col + 1, y: cell.row + 1 + base } : { ...cell, base };
  };
  const clearRange = (r0 = 0, r1 = rows - 1, fn) => { for (let r = Math.max(0, r0); r <= Math.min(rows - 1, r1); r++) fn(r); };

  return {
    term, rows, cols, base, bufferGeneration, dirtyRange, textAt, lines, bgKeysAt, linksAt, screenRect, cellAt,
    invalidateText: (a, b) => clearRange(a, b, (r) => { textCache[r] = undefined; }),
    invalidateStyle: (a, b) => clearRange(a, b, (r) => { bgCache[r] = undefined; }),
    invalidateLinks: (a, b) => clearRange(a, b, (r) => { linkCache.delete(base + r + 1); }),
  };
}

const frameCache = new WeakMap();

/** Return or refresh the shared frame snapshot for `term`, reusing cached reads within a tick. */
export function getSharedScreenSnapshot(term, opts = {}) {
  const rows = term?.rows ?? 0, cols = term?.cols ?? 0, base = term?.buffer?.active?.viewportY ?? 0;
  const cached = frameCache.get(term);
  if (cached && !opts.fresh && cached.rows === rows && cached.cols === cols && cached.base === base) return cached.snap;
  const snap = screenSnapshot(term, opts);
  if (term && typeof term === 'object') frameCache.set(term, { rows, cols, base, snap });
  return snap;
}

/** Invalidate cached frame snapshots for `term` across selected text/style/link channels. */
export function invalidateScreenSnapshot(term, { text = true, style = true, links = true, start, end } = {}) {
  const entry = frameCache.get(term);
  if (!entry) return;
  if (text && style && links && start === undefined && end === undefined) { frameCache.delete(term); return; }
  if (text) entry.snap.invalidateText(start, end);
  if (style) entry.snap.invalidateStyle(start, end);
  if (links) entry.snap.invalidateLinks(start, end);
}

/** Normalize pointer and touch-fallback press/drag/hold/cancel gestures on a terminal element. */
export function attachGestureSurface(el, {
  document: doc = el?.ownerDocument ?? globalThis.document,
  window: win = doc?.defaultView ?? globalThis.window,
  capturePointer = false, holdMs = 0, holdAllPointers = false, slopPx = 0, captureDown = false, passive = false,
  moveOnDoc = false, admit = () => true, onStart, onHold, onMove, onEnd, onCancel,
  setTimer = (fn, ms) => setTimeout(fn, ms), clearTimer = (id) => clearTimeout(id), now = () => Date.now(),
} = {}) {
  if (!el?.addEventListener) return () => {};
  const offs = [];
  const on = (t, type, fn, opts) => { t?.addEventListener?.(type, fn, opts); offs.push(() => t?.removeEventListener?.(type, fn, opts)); };
  const moveTarget = moveOnDoc ? doc : el;
  const downOpts = captureDown ? { capture: true, passive } : (passive ? { passive: true } : undefined);
  let active = null;

  const clearHold = () => { if (active?.timer != null) { clearTimer(active.timer); active.timer = null; } };
  const finish = (kind, event, point) => {
    const cur = active; if (!cur) return;
    clearHold(); active = null;
    if (capturePointer && cur.source === 'pointer' && el.hasPointerCapture?.(cur.id)) {
      try { el.releasePointerCapture(cur.id); } catch {}
    }
    if (kind === 'end') onEnd?.(cur, event, point); else onCancel?.(cur, event);
  };
  const begin = (source, id, pt, event, touch) => {
    if (active) return false;
    const c = { source, id, x: pt.clientX ?? 0, y: pt.clientY ?? 0, at: now(), moved: false, held: false, timer: null, touch };
    if (admit(c, event, pt) === false) return false;
    active = c;
    onStart?.(c, event, pt, () => { if (active === c) finish('cancel', null, null); });
    if (active !== c) return false;
    if (holdMs > 0 && (holdAllPointers || touch)) {
      c.timer = setTimer(() => { c.timer = null; if (active === c && !c.moved) { c.held = true; onHold?.(c); } }, holdMs);
    }
    return true;
  };
  const step = (pt, event) => {
    if (!active) return;
    if (!active.moved && slopPx > 0 && Math.hypot((pt.clientX ?? 0) - active.x, (pt.clientY ?? 0) - active.y) >= slopPx) {
      active.moved = true; clearHold();
    }
    onMove?.(active, event, pt);
  };

  on(el, 'pointerdown', (e) => {
    if (e.isPrimary === false || (Number.isInteger(e.button) && e.button !== 0)) return;
    if (!begin('pointer', e.pointerId, e, e, e.pointerType === 'touch')) return;
    if (capturePointer) { try { el.setPointerCapture?.(e.pointerId); } catch {} }
  }, downOpts);
  on(moveTarget, 'pointermove', (e) => { if (active?.source === 'pointer' && active.id === e.pointerId) step(e, e); }, downOpts);
  for (const name of ['pointerup', 'pointercancel', 'lostpointercapture']) {
    on(moveTarget, name, (e) => {
      if (active?.source === 'pointer' && active.id === e.pointerId) finish(name === 'pointerup' ? 'end' : 'cancel', e, e);
    }, downOpts);
  }
  on(doc, 'pointerdown', (e) => {
    if (active?.source === 'pointer' && e.pointerId !== active.id) finish('cancel', null, null);
  }, true);
  if (!win?.PointerEvent) {
    const multitouch = (e) => (e.touches?.length ?? 0) > 1;
    on(doc, 'touchstart', (e) => {
      if (active?.source === 'touch' && multitouch(e)) finish('cancel', null, null);
    }, { capture: true, passive: true });
    on(el, 'touchstart', (e) => {
      if (active?.source === 'touch' && multitouch(e)) finish('cancel', null, null);
      const pt = e.changedTouches?.[0] ?? e.touches?.[0];
      if (e.touches?.length === 1 && pt) begin('touch', pt.identifier, pt, e, true);
    }, { passive: false });
    on(moveTarget, 'touchmove', (e) => {
      if (active?.source !== 'touch') return;
      if (multitouch(e)) { finish('cancel', null, null); return; }
      const pt = Array.from(e.changedTouches ?? e.touches ?? []).find((p) => p.identifier === active.id);
      if (pt) step(pt, e);
    }, downOpts ?? { passive: false });
    for (const name of ['touchend', 'touchcancel']) {
      on(moveTarget, name, (e) => {
        if (active?.source !== 'touch') return;
        const pt = Array.from(e.changedTouches ?? []).find((p) => p.identifier === active.id);
        if (pt || (name === 'touchcancel' && !e.changedTouches?.length)) {
          finish(name === 'touchend' && !e.touches?.length ? 'end' : 'cancel', e, pt ?? null);
        }
      }, downOpts);
    }
  }
  on(win, 'blur', (e) => finish('cancel', e, null));
  return () => { if (active) finish('cancel', null, null); for (const off of offs.splice(0)) off(); };
}
