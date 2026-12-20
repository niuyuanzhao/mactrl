// Touch selection uses xterm's cell geometry, independently of the active renderer.

const STRINGS = Object.freeze({
  copy: '复制',
  explain: '讲解',
  selectAll: '全选',
  cancel: '取消',
  copied: (n) => `已复制 ${n} 个字符`,
  copyEmpty: '没有可复制的选中内容',
  copyFailed: '复制失败',
});

const EDGE_GUARD = 24;
const BAR_MARGIN = 6;
const BAR_HEIGHT = 54;
const clamp = (n, lo, hi) => Math.min(Math.max(n, lo), Math.max(lo, hi));

/** Place a floating bar above or below the selection, or against the edge with more space. */
export function selBarTop(firstTop, lastBottom, barH, hostTop, hostBottom) {
  const height = barH || BAR_HEIGHT;
  const top = hostTop + BAR_MARGIN;
  const bottom = Math.max(top, hostBottom - height - BAR_MARGIN);
  const above = firstTop - height - 8;
  const below = lastBottom + 8;
  if (above >= top) return Math.min(above, bottom);
  if (below <= bottom) return Math.max(below, top);
  return firstTop - hostTop >= hostBottom - lastBottom ? top : bottom;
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
  const ta = doc.createElement('textarea');
  try {
    ta.value = text;
    ta.readOnly = true;
    ta.style.position = 'fixed';
    ta.style.left = '-9999px';
    ta.style.top = '0';
    doc.body.appendChild(ta);
    ta.select?.();
    return Boolean(doc.execCommand('copy'));
  } catch {
    return false;
  } finally {
    ta.remove?.();
  }
}

function visibleRect(el) {
  if (el?.hidden || el?.getClientRects?.().length === 0) return null;
  const r = el?.getBoundingClientRect?.();
  return r?.width > 0 && r.height > 0 ? r : null;
}

function overlaps(a, b) {
  return a.left < b.right && a.right > b.left && a.top < b.bottom && a.bottom > b.top;
}

function cellAt(g, x, y) {
  return {
    col: clamp(Math.floor((x - g.rect.left) / g.cw), 0, g.cols - 1),
    row: clamp(Math.floor((y - g.rect.top) / g.rh), 0, g.rows - 1),
  };
}

function handleCenters(a, b, bounds, rx, ry) {
  const left = bounds.left + rx;
  const right = bounds.right - rx;
  const top = bounds.top + ry;
  const bottom = bounds.bottom - ry;
  if (right < left) return null;
  const tightY = bottom < top;
  const midY = (bounds.top + bounds.bottom) / 2;
  const place = (p, direction) => {
    if (tightY) {
      return { x: clamp(p.x - direction * 9, left, right), y: midY };
    }
    const distance = ry + 5;
    const y = p.y + direction * distance;
    return {
      x: clamp(p.x - direction * 9, left, right),
      y: clamp(y < top || y > bottom ? p.y - direction * distance : y, top, bottom),
    };
  };
  const start = place(a, -1);
  const end = place(b, 1);
  const gapX = 2 * rx + 4;
  const gapY = 2 * ry + 4;
  if (Math.abs(end.y - start.y) < gapY && Math.abs(end.x - start.x) < gapX) {
    // Two targets in the same band must still have disjoint hitboxes.
    if (right - left >= gapX) {
      const low = clamp((start.x + end.x - gapX) / 2, left, right - gapX);
      [start.x, end.x] = a.x <= b.x ? [low, low + gapX] : [low + gapX, low];
    } else if (!tightY && bottom - top >= 2 * ry) {
      const gap = Math.min(gapY, bottom - top);
      start.y = clamp((start.y + end.y - gap) / 2, top, bottom - gap);
      end.y = start.y + gap;
    } else if (right - left >= 2 * rx) {
      [start.x, end.x] = a.x <= b.x ? [left, right] : [right, left];
    } else if (Math.abs(end.y - start.y) < 2 * ry) {
      // A viewport smaller than two targets in both axes cannot fit the pair.
      return null;
    }
  }
  return [start, end];
}

export function createTerminalSelection({
  document: doc,
  window: win,
  getTerminal,
  getHost,
  getActionBarHost = () => null,
  onAsk = null,
  canAsk = null,
  onRestoreFocus = null,
  notify = () => {},
  writeClip = null,
  raf = null,
} = {}) {
  if (!doc || typeof getTerminal !== 'function' || typeof getHost !== 'function') {
    throw new TypeError('Expected document, getTerminal and getHost.');
  }
  const scheduleFrame = raf ?? (win?.requestAnimationFrame ? win.requestAnimationFrame.bind(win) : (fn) => setTimeout(fn, 0));
  const clip = writeClip ?? ((text) => writeClipboardText(text, { window: win, document: doc }));

  let target = null;
  let epoch = 0;
  let ui = null;
  let drag = null;
  let pending = false;
  let restoreFocus = false;
  let initialRow = 0;
  let lastSelectedText = '';
  let subscriptions = [];

  function grid(ch) {
    const term = getTerminal(ch);
    const rect = visibleRect(getHost(ch)?.querySelector?.('.xterm-screen'));
    if (!rect || !term?.cols || !term.rows) return null;
    const { cols, rows } = term;
    return { term, cols, rows, rect, cw: rect.width / cols, rh: rect.height / rows,
      base: term.buffer?.active?.viewportY ?? 0 };
  }

  function pxToCell(clientX, clientY, ch = 'main') {
    const g = grid(ch);
    return g && cellAt(g, clientX, clientY);
  }

  function readEnds(g) {
    const pos = g.term.getSelectionPosition?.();
    if (!pos) return null;
    // xterm 6 reports zero-based buffer positions with an exclusive end.
    const at = (p) => (p.y - g.base) * g.cols + p.x;
    return [at(pos.start), at(pos.end)];
  }

  function caret(g, index, end) {
    // The exclusive end of a full row is on that row's right edge, not the
    // next row's left edge. The start at the same index uses the next row.
    const row = clamp(Math.floor((index - Number(end)) / g.cols), 0, g.rows - 1);
    return { x: g.rect.left + (index - row * g.cols) * g.cw,
      y: g.rect.top + (row + Number(end)) * g.rh };
  }

  function snapWide(g, row, col, fraction, end) {
    if (col === 0 || col === g.cols) return col;
    const cell = g.term.buffer?.active?.getLine?.(row + g.base)?.getCell?.(col);
    if (cell?.getWidth?.() !== 0) return col;
    // A width-zero cell is the continuation of a wide glyph, not a caret stop.
    return col + (fraction > col || (fraction === col && end) ? 1 : -1);
  }

  function applySelection(g, a, b) {
    const minIdx = -g.base * g.cols;
    const first = Math.max(minIdx, Math.min(a, b));
    const last = Math.max(a, b);
    const length = last - first;
    const ends = readEnds(g);
    if (length <= 0 || (ends?.[0] === first && ends[1] === first + length)) return;
    const absRow = g.base + Math.floor(first / g.cols);
    const col = ((first % g.cols) + g.cols) % g.cols;
    epoch++;
    g.term.select(col, absRow, length);
    lastSelectedText = g.term.getSelection?.() ?? '';
    paintSoon();
  }

  function stopDrag() {
    const current = drag;
    drag = null;
    if (current?.offSecondary) current.offSecondary();
    if (current?.source === 'pointer' && current.handle.hasPointerCapture?.(current.id)) {
      current.handle.releasePointerCapture(current.id);
    }
  }

  function killUI() {
    stopDrag();
    if (!ui) return;
    ui.dock?.classList.remove('has-selection-bar');
    for (const el of [ui.a, ui.b, ui.bar, ui.connectors, ui.insets]) el.remove();
    ui = null;
  }

  function beginDrag(handle, point, id, source) {
    if (drag || !ui || !target) return false;
    const g = grid(target);
    const ends = g && readEnds(g);
    if (!ends) return false;
    const end = handle === ui.b;
    const rawIdx = ends[Number(end)];
    // Never rebase an offscreen selection endpoint onto the visible screen edge.
    if (rawIdx < 0 || rawIdx > g.cols * g.rows) return false;
    const p = caret(g, rawIdx, end);
    const onSecondary = (e) => {
      if (drag && e.pointerId !== drag.id) stopDrag();
    };
    const offSecondary = source === 'pointer' && typeof doc.addEventListener === 'function'
      ? (doc.addEventListener('pointerdown', onSecondary, true), () => doc.removeEventListener('pointerdown', onSecondary, true))
      : null;
    drag = {
      handle, source, id, end, fromEnd: end, fixed: ends[Number(!end)],
      dx: point.clientX - p.x, dy: point.clientY - p.y, offSecondary,
    };
    return true;
  }

  function moveDrag(point) {
    const g = grid(target);
    if (!g || !drag) return;
    // Keep 1:1 tracking everywhere inside the terminal, and smoothly catch up any inward handle
    // offset across the final 24px near the far edge so col 0 and col cols-1 stay reachable in one drag.
    let caretX = point.clientX - drag.dx;
    if (drag.dx > 0) {
      const rampStart = g.rect.right - EDGE_GUARD;
      if (point.clientX > rampStart && g.rect.right > rampStart) {
        const t = clamp((point.clientX - rampStart) / (g.rect.right - rampStart), 0, 1);
        const base = rampStart - drag.dx;
        caretX = base + t * (g.rect.right - base);
      }
    } else if (drag.dx < 0) {
      const rampStart = g.rect.left + EDGE_GUARD;
      if (point.clientX < rampStart && rampStart > g.rect.left) {
        const t = clamp((rampStart - point.clientX) / (rampStart - g.rect.left), 0, 1);
        const base = rampStart - drag.dx;
        caretX = base - t * (base - g.rect.left);
      }
    }
    const x = (caretX - g.rect.left) / g.cw;
    const y = (point.clientY - drag.dy - g.rect.top) / g.rh + (drag.fromEnd ? -0.5 : 0.5);
    const row = clamp(Math.floor(y), 0, g.rows - 1);
    const col = snapWide(g, row, clamp(Math.round(x), 0, g.cols), x, drag.end);
    let moving = row * g.cols + col;
    const { fixed } = drag;
    if (moving === fixed) {
      // Keep one glyph selected and the opposite caret fixed while crossing.
      moving += drag.end ? 1 : -1;
      const r = Math.floor(moving / g.cols);
      if (moving >= 0 && moving < g.cols * g.rows) {
        moving = r * g.cols + snapWide(g, r, moving % g.cols, moving % g.cols, drag.end);
      }
      moving = clamp(moving, 0, g.cols * g.rows);
    }
    if (moving !== fixed) drag.end = moving > fixed;
    applySelection(g, fixed, moving);
  }

  function makeHandle(which) {
    const handle = doc.createElement('div');
    handle.className = `ws-sel-handle ws-sel-${which}`;
    handle.setAttribute('data-sel-handle', which);
    handle.setAttribute('aria-hidden', 'true');
    const consume = (e) => { e.preventDefault?.(); e.stopPropagation?.(); };
    const owns = (source, id) => drag?.handle === handle && drag.source === source && drag.id === id;
    handle.addEventListener('pointerdown', (e) => {
      if (e.isPrimary === false || (e.button ?? 0) !== 0 || !beginDrag(handle, e, e.pointerId, 'pointer')) return;
      consume(e);
      // Synthetic pointer events may not have an active browser pointer to capture.
      try { handle.setPointerCapture?.(e.pointerId); } catch { /* Continue on this target. */ }
    });
    handle.addEventListener('pointermove', (e) => {
      if (!owns('pointer', e.pointerId)) return;
      consume(e);
      moveDrag(e);
    });
    for (const name of ['pointerup', 'pointercancel', 'lostpointercapture']) {
      handle.addEventListener(name, (e) => {
        if (!owns('pointer', e.pointerId)) return;
        consume(e);
        stopDrag();
      });
    }
    // Old touch-only clients and DOM shims do not deliver pointer events.
    if (!win?.PointerEvent) {
      handle.addEventListener('touchstart', (e) => {
        const point = e.changedTouches?.[0] ?? e.touches?.[0];
        if (e.touches?.length === 1 && point && beginDrag(handle, point, point.identifier, 'touch')) consume(e);
      }, { passive: false });
      handle.addEventListener('touchmove', (e) => {
        const point = Array.from(e.changedTouches ?? e.touches ?? []).find((p) => owns('touch', p.identifier));
        if (!point) return;
        consume(e);
        moveDrag(point);
      }, { passive: false });
      for (const name of ['touchend', 'touchcancel']) {
        handle.addEventListener(name, (e) => {
          if (Array.from(e.changedTouches ?? []).some((p) => owns('touch', p.identifier)) ||
              (name === 'touchcancel' && drag?.handle === handle && !e.changedTouches?.length)) stopDrag();
        });
      }
    }
    return handle;
  }

  async function doCopy() {
    const ch = target;
    const text = ch ? getTerminal(ch)?.getSelection?.() : '';
    if (!text) {
      notify(STRINGS.copyEmpty);
      return false;
    }
    const myEpoch = epoch;
    const ok = await clip(text);
    notify(ok ? STRINGS.copied(text.length) : STRINGS.copyFailed);
    if (ok && myEpoch === epoch) {
      dismiss(ch);
    }
    return ok;
  }

  function makeBar() {
    const bar = doc.createElement('div');
    bar.className = 'ws-sel-bar';
    const add = (label, action, fn) => {
      const btn = doc.createElement('button');
      btn.setAttribute('type', 'button');
      btn.setAttribute('data-sel-action', action);
      btn.textContent = label;
      // Do not blur the terminal textarea and change the keyboard layout on press.
      btn.addEventListener('pointerdown', (e) => e.preventDefault());
      btn.addEventListener('click', async (e) => {
        e.preventDefault?.();
        e.stopPropagation?.();
        if (btn.disabled) return;
        btn.disabled = true;
        try { await fn(); }
        finally { btn.disabled = false; }
      });
      bar.appendChild(btn);
    };
    add(STRINGS.copy, 'copy', doCopy);
    if (target === 'main' && typeof onAsk === 'function' && (typeof canAsk !== 'function' || canAsk())) {
      add(STRINGS.explain, 'explain', async () => {
        const ch = target;
        const myEpoch = epoch;
        if (await onAsk(ch) && myEpoch === epoch) exit(ch);
      });
    }
    add(STRINGS.selectAll, 'all', () => {
      stopDrag();
      epoch++;
      getTerminal(target)?.selectAll?.();
      paintSoon();
    });
    add(STRINGS.cancel, 'cancel', () => dismiss(target));
    return bar;
  }

  function mountUI() {
    const svg = (name) => doc.createElementNS('http://www.w3.org/2000/svg', name);
    const connectors = svg('svg');
    connectors.setAttribute('class', 'ws-sel-connectors');
    connectors.setAttribute('aria-hidden', 'true');
    const stems = [svg('polyline'), svg('polyline')];
    connectors.append(...stems);
    const insets = doc.createElement('div');
    insets.className = 'ws-sel-insets';
    const a = makeHandle('a');
    const b = makeHandle('b');
    const bar = makeBar();
    doc.body.append(connectors, insets, a, b, bar);
    return { a, b, bar, stems, connectors, insets, dock: null };
  }

  function placeBar(host) {
    if (ui.dock === host) return;
    ui.dock?.classList.remove('has-selection-bar');
    ui.dock = host;
    if (host) {
      host.appendChild(ui.bar);
      host.classList.add('has-selection-bar');
    } else {
      doc.body.appendChild(ui.bar);
    }
    ui.bar.classList.toggle('is-docked', Boolean(host));
    for (const key of ['top', 'left', 'maxWidth']) ui.bar.style[key] = '';
  }

  function paintFloatingBar(bar, bounds, outerBounds, selection, handles) {
    const { left, right, top, bottom } = bounds;
    bar.style.maxWidth = `${Math.max(0, right - left - 2 * BAR_MARGIN)}px`;
    const w = bar.offsetWidth || 160;
    const h = bar.offsetHeight || BAR_HEIGHT;
    const x = clamp(selection.left, left + BAR_MARGIN, right - w - BAR_MARGIN);
    const first = selBarTop(selection.top, selection.bottom, h, top, bottom);
    const pickIn = (box) => {
      const minY = box.top + BAR_MARGIN;
      const maxY = box.bottom - h - BAR_MARGIN;
      if (maxY < minY) return { clear: null, fallback: null };
      const above = selection.top - h - 8;
      const below = selection.bottom + 8;
      const ys = [above, Math.min(above, ...handles.map((r) => r.top - h - 4)),
        below, Math.max(below, ...handles.map((r) => r.bottom + 4)), minY, maxY]
        .filter((y) => y >= minY && y <= maxY);
      const xs = [clamp(selection.left, box.left + BAR_MARGIN, box.right - w - BAR_MARGIN),
        selection.right + 8, selection.left - w - 8,
        box.left + BAR_MARGIN, box.right - w - BAR_MARGIN]
        .filter((px) => px >= box.left + BAR_MARGIN - 0.5 && px + w <= box.right - BAR_MARGIN + 0.5);
      const positions = ys.flatMap((y) => xs.map((px) => ({ left: px, right: px + w, top: y, bottom: y + h })));
      const clearHandles = positions.filter((r) => handles.every((handle) => !overlaps(r, handle)));
      return {
        clear: clearHandles.find((r) => !overlaps(r, selection)) ?? clearHandles[0] ?? null,
        fallback: positions[0] ?? null,
      };
    };
    const inner = pickIn(bounds);
    const outer = inner.clear ? null : pickIn(outerBounds);
    const chosen = inner.clear ?? outer?.clear ?? inner.fallback ?? outer?.fallback;
    const overlapsHandle = chosen ? handles.some((handle) => overlaps(chosen, handle)) : false;
    bar.classList.toggle('is-over-handles', overlapsHandle);
    bar.style.left = `${chosen?.left ?? x}px`;
    bar.style.top = `${chosen?.top ?? first}px`;
  }

  function paintUI() {
    if (!target || !doc.body) return;
    const hostRect = visibleRect(getHost(target));
    const g = grid(target);
    const ends = g && readEnds(g);
    if (!hostRect || !ends) { exit(); return; }
    const [start, end] = ends.map((i) => clamp(i, 0, g.cols * g.rows));
    if (end <= start) { exit(); return; }
    ui ??= mountUI();
    const keybar = getActionBarHost();
    const keybarRect = visibleRect(keybar);
    placeBar(keybarRect ? keybar : null);

    const vv = win?.visualViewport;
    const x = vv?.offsetLeft ?? 0;
    const y = vv?.offsetTop ?? 0;
    const vw = vv?.width ?? win?.innerWidth ?? 1024;
    const vh = vv?.height ?? win?.innerHeight ?? 768;
    const safe = win?.getComputedStyle?.(ui.insets);
    const inset = (side) => parseFloat(safe?.[`padding${side}`]) || 0;
    const edge = (win?.matchMedia?.('(pointer: coarse)').matches || vw <= 820) ? EDGE_GUARD : 0;
    const tabs = visibleRect(doc.getElementById?.('tabs'));
    const bounds = {
      left: Math.max(hostRect.left, x + inset('Left') + edge),
      right: Math.min(hostRect.right, x + vw - inset('Right') - edge),
      top: Math.max(hostRect.top, y + inset('Top')),
      bottom: Math.min(hostRect.bottom, y + vh - inset('Bottom'), keybarRect?.top ?? Infinity, tabs?.top ?? Infinity),
    };
    const a = caret(g, start, false);
    const b = caret(g, end, true);
    const rx = (ui.a.offsetWidth || 44) / 2;
    const ry = (ui.a.offsetHeight || 44) / 2;
    const centers = handleCenters(a, b, bounds, rx, ry);
    if (drag && (drag.handle === ui.a) === drag.end) [ui.a, ui.b] = [ui.b, ui.a];
    const boxes = [ui.a, ui.b].flatMap((handle, i) => {
      handle.style.visibility = centers ? '' : 'hidden';
      if (!centers) return [];
      const role = i === 0 ? 'a' : 'b';
      handle.className = `ws-sel-handle ws-sel-${role}`;
      handle.setAttribute('data-sel-handle', role);
      const point = i === 0 ? a : b;
      const { x: hx, y: hy } = centers[i];
      handle.style.left = `${hx}px`;
      handle.style.top = `${hy}px`;
      ui.stems[i].setAttribute('points', `${point.x},${point.y} ${point.x},${(point.y + hy) / 2} ${hx},${hy}`);
      return [{ left: hx - rx, right: hx + rx, top: hy - ry, bottom: hy + ry }];
    });
    ui.connectors.style.visibility = centers ? '' : 'hidden';
    if (!ui.dock) {
      const multi = b.y - a.y > g.rh + 0.01;
      const outerBounds = {
        left: x + inset('Left'), right: x + vw - inset('Right'),
        top: y + inset('Top'), bottom: Math.min(y + vh - inset('Bottom'), tabs?.top ?? Infinity),
      };
      paintFloatingBar(ui.bar, bounds, outerBounds, {
        left: multi ? g.rect.left : a.x, right: multi ? g.rect.right : b.x, top: a.y, bottom: b.y,
      }, boxes);
    } else {
      ui.bar.classList.remove('is-over-handles');
    }
  }

  function paintSoon() {
    if (!target || pending) return;
    pending = true;
    scheduleFrame(() => {
      pending = false;
      paintUI();
    });
  }

  function enter(clientY, ch = 'main') {
    const g = grid(ch);
    if (!g) return false;
    const { row } = cellAt(g, g.rect.left, clientY);
    exit();
    target = ch;
    initialRow = row + g.base;
    restoreFocus = Boolean(g.term.textarea && g.term.textarea === doc.activeElement);
    getHost(ch)?.classList.add('term-selecting');
    g.term.selectLines(row + g.base, row + g.base);
    lastSelectedText = g.term.getSelection?.() ?? '';
    // Any terminal grid resize (cols or rows) reflows content; dismiss cleanly instead of keeping stale coordinates.
    const onResize = () => { exit(ch); };
    // Output scrolling can shift lines underneath fixed row/col coordinates when scrollback is 0;
    // dismiss cleanly if the selected text silently changed, otherwise keep handles synced.
    const onScroll = () => {
      if (!target) return;
      if (!g.term.hasSelection?.()) { exit(ch); return; }
      const currentText = g.term.getSelection?.() ?? '';
      if (!drag && currentText !== lastSelectedText) { exit(ch); return; }
      lastSelectedText = currentText;
      paintSoon();
    };
    const selectionChanged = () => {
      epoch++;
      lastSelectedText = g.term.getSelection?.() ?? '';
      paintSoon();
    };
    subscriptions = [g.term.onSelectionChange?.(selectionChanged), g.term.onResize?.(onResize),
      g.term.onScroll?.(onScroll)];
    win?.navigator?.vibrate?.(10);
    paintSoon();
    return true;
  }

  function extendTo(clientX, clientY, ch = target) {
    if (!target || target !== ch) return false;
    const g = grid(ch);
    if (!g || !readEnds(g)) return false;
    const { row, col } = cellAt(g, clientX, clientY);
    const origin = clamp(initialRow - g.base, 0, g.rows - 1);
    const forward = row >= origin;
    const edge = col + Number(forward);
    const fixed = forward ? origin * g.cols : (origin + 1) * g.cols;
    applySelection(g, fixed, row * g.cols + snapWide(g, row, edge, edge, forward));
    return true;
  }

  function dismiss(ch) {
    const focus = restoreFocus;
    if (exit(ch) && focus) onRestoreFocus?.(ch);
  }

  function exit(ch = target) {
    if (!target || (ch != null && target !== ch)) return false;
    const prev = target;
    target = null;
    restoreFocus = false;
    epoch++;
    for (const sub of subscriptions) sub?.dispose?.();
    subscriptions = [];
    killUI();
    getHost(prev)?.classList.remove('term-selecting');
    getTerminal(prev)?.clearSelection?.();
    return true;
  }

  return {
    get active() { return target !== null; },
    get target() { return target; },
    isSelecting: (ch) => target !== null && (ch === undefined || target === ch),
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
