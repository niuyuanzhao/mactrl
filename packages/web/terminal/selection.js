// Touch selection uses xterm's cell geometry, independently of the active renderer.
import { detectContentEndFromText, detectScrollDelta } from './math-reflow.js';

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
const NATIVE_DRAG_DELAY = 25;
const EDGE_SCROLL_ZONE = 36;
const EDGE_SCROLL_INTERVAL = 85;
const OSC52_TIMEOUT = 700;
const NATIVE_SCROLL_PX_ALT = 12;
const NATIVE_SCROLL_PX_NORMAL = 22;
const SPONTANEOUS_SCROLL_GRACE_MS = 280;
const SPLIT_FRAME_HOLD_MS = 120;
const NEAR_HANDLE_MARGIN = 24;
const EFFORT_CHROME_RE = /^\s*[●○◐]\s+\S.*\/effort\b/;
const TASKS_SUMMARY_RE = /^\s*…\s*\+\d+\s+tasks?\b/;
const TASK_ITEM_RE = /^\s*[◼◻]\s/;
const TMUX_COPY_BADGE_RE = /\[\d+\/\d+\]\s*$/;
const clamp = (n, lo, hi) => Math.min(Math.max(n, lo), Math.max(lo, hi));
const cmpCell = (a, b) => (a.row - b.row) || (a.col - b.col);

function cellBgKey(cell) {
  if (!cell || typeof cell.isBgDefault !== 'function') return null;
  if (cell.isInverse?.()) {
    return `inv:${cell.isFgDefault?.() ? 'd' : (cell.isFgRGB?.() ? `r${cell.getFgColor?.()}` : `p${cell.getFgColor?.()}`)}`;
  }
  if (cell.isBgDefault()) return 'd';
  if (cell.isBgRGB?.()) return `r${cell.getBgColor?.()}`;
  if (cell.isBgPalette?.()) return `p${cell.getBgColor?.()}`;
  return 'd';
}

/** Keep 1:1 tracking inside the terminal and catch up any inward handle offset near the far edge. */
function applyEdgeRamp(coord, offset, lo, hi, guard) {
  let out = coord - offset;
  if (offset > 0) {
    const rampStart = hi - guard;
    if (coord > rampStart && hi > rampStart) {
      const t = clamp((coord - rampStart) / (hi - rampStart), 0, 1);
      const base = rampStart - offset;
      out = base + t * (hi - base);
    }
  } else if (offset < 0) {
    const rampStart = lo + guard;
    if (coord < rampStart && rampStart > lo) {
      const t = clamp((rampStart - coord) / (rampStart - lo), 0, 1);
      const base = rampStart - offset;
      out = base - t * (base - lo);
    }
  }
  return out;
}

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

async function writeClipboardPromise(textPromise, { window: win, document: doc, writeClip }) {
  const clipboard = win?.navigator?.clipboard;
  if (!writeClip && typeof win?.ClipboardItem === 'function' && typeof clipboard?.write === 'function') {
    // WebKit checks activation on write(), not on resolution of the promised item.
    const blob = textPromise.then((text) => {
      if (!text) throw new Error('Empty terminal selection.');
      return new Blob([text], { type: 'text/plain' });
    });
    // A constructor or write() that throws synchronously may never observe the promise.
    void blob.catch(() => {});
    try {
      await clipboard.write([new win.ClipboardItem({ 'text/plain': blob })]);
      return true;
    } catch { /* Retry through the text clipboard path. */ }
  }
  const text = await textPromise;
  if (!text) return false;
  try {
    return await (writeClip ? writeClip(text) : writeClipboardText(text, { window: win, document: doc }));
  } catch {
    return false;
  }
}

const leadingSpaces = (text) => text.match(/^ */)[0].length;
const prose = (text) => !/^\s*(?:[-*+•] |\d+[.)] |[|>`~#]|\w+\s*[({=])/.test(text)
  && /\p{L}{2,}.* \p{L}{2,}/u.test(text) && !/[|{};]/.test(text);

/** Read a linear xterm range. Trust soft-wrap metadata; infer drawn prose wraps only with a margin. */
export function extractCleanLocalText(term, position = term?.getSelectionPosition?.()) {
  const raw = () => term?.getSelection?.() ?? '';
  const buffer = term?.buffer?.active;
  if (!position || !buffer?.getLine || !term.cols) return raw();
  const { start, end } = position;
  const rows = [];
  for (let y = start.y; y <= end.y; y++) {
    const line = buffer.getLine(y);
    if (typeof line?.translateToString !== 'function') return raw();
    const from = y === start.y ? start.x : 0;
    const to = y === end.y ? end.x : term.cols;
    const text = line.translateToString(true, from, to).replace(/\u00a0/g, ' ');
    const edge = to === term.cols ? line.getCell?.(to - 1) : null;
    const edgeText = edge?.getChars?.();
    const full = to === term.cols && (edge ? Boolean(edgeText?.trim() || edge.getWidth?.() === 0)
      : line.translateToString(false, from, to).trimEnd().length === to - from);
    const margin = leadingSpaces(text);
    rows.push({ text, from, full, margin, wrapped: line.isWrapped, edgeText });
  }
  // Common padding is only inferred when there is visible prose. A standalone code block's
  // consistent leading spaces may be real indentation, not a layout margin.
  const nonblank = rows.filter((row) => row.text.trim() && !row.wrapped);
  const outer = nonblank.some((row) => prose(row.text))
    ? nonblank.reduce((min, row) => Math.min(min, row.from ? 0 : row.margin), Infinity)
    : 0;
  const result = [];
  let prev;
  let paragraphMargin = 0;
  for (const row of rows) {
    const drawnWrap = outer > 0 && prev?.full && !row.from && row.margin > paragraphMargin
      && prose(prev.text.trim()) && prose(row.text.trim()) && !/[.!?:]$/.test(prev.text);
    if (prev && row.wrapped) {
      // Preserve a real separator if the translated row trimmed it.
      const separator = prev.edgeText === ' ' && !prev.text.endsWith(' ') ? ' ' : '';
      result[result.length - 1] += separator + row.text;
    } else if (drawnWrap) {
      result[result.length - 1] += ` ${row.text.trimStart()}`;
    } else {
      paragraphMargin = row.margin;
      result.push(row.text.slice(Math.min(row.margin, outer)));
    }
    prev = row;
  }
  return result.join(raw().includes('\r\n') ? '\r\n' : '\n');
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

function handleCenters(a, b, bounds, rx, ry, dirA = -1, dirB = 1) {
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
  if (!a && !b) return null;
  if (!a) return [null, place(b, dirB)];
  if (!b) return [place(a, dirA), null];
  const start = place(a, dirA);
  const end = place(b, dirB);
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
  sendInput = null,
  releaseSelection = null,
  getStatusRows = () => 0,
  setTimer = (fn, ms) => setTimeout(fn, ms),
  clearTimer = (id) => clearTimeout(id),
  setRepeat = (fn, ms) => setInterval(fn, ms),
  clearRepeat = (id) => clearInterval(id),
  now = () => Date.now(),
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
  let native = null;
  const suppressOsc52 = new Map();
  const unsentRelease = new Map();

  function paneRows(rows, ch = target) {
    return Math.max(1, rows - Math.max(0, Math.floor(Number(getStatusRows(ch)) || 0)));
  }

  function nativeGrid(g, ch = target) {
    return { ...g, rows: paneRows(g.rows, ch) };
  }

  function readContentLines(term, count) {
    const buf = term?.buffer?.active;
    if (!buf?.getLine || count <= 0) return null;
    const base = buf.viewportY ?? 0;
    const out = new Array(count);
    for (let r = 0; r < count; r++) out[r] = buf.getLine(base + r)?.translateToString?.(true) ?? '';
    return out;
  }

  function captureAnchorFp(lines, row) {
    if (!lines || row < 0 || row >= lines.length) return null;
    const text = lines[row]?.trim() ?? '';
    if (!text) return null;
    return {
      text,
      prev: row > 0 ? (lines[row - 1]?.trim() ?? '') : null,
      next: row + 1 < lines.length ? (lines[row + 1]?.trim() ?? '') : null,
    };
  }

  function readRowBgKeys(term, row, cols) {
    const buf = term?.buffer?.active;
    const line = buf?.getLine?.((buf?.viewportY ?? 0) + row);
    if (!line?.getCell || cols <= 0) return null;
    const out = new Array(cols);
    let hasStyleApi = false;
    for (let c = 0; c < cols; c++) {
      const key = cellBgKey(line.getCell(c));
      if (key !== null) hasStyleApi = true;
      out[c] = key;
    }
    return hasStyleApi ? out : null;
  }

  function learnSelectionStyle(term, row, cols, preKeys, contentBottom, lines) {
    if (!preKeys || row < 0 || row > contentBottom) return null;
    const curKeys = readRowBgKeys(term, row, cols);
    if (!curKeys) return null;
    const counts = new Map();
    for (let c = 0; c < cols; c++) {
      const key = curKeys[c];
      if (!key || key === 'd' || key === preKeys[c]) continue;
      counts.set(key, (counts.get(key) ?? 0) + 1);
    }
    let bestKey = null;
    let bestCount = 0;
    for (const [key, count] of counts) {
      if (count > bestCount) { bestKey = key; bestCount = count; }
    }
    if (!bestKey || bestCount < 3) return null;
    // Reject a background color that already covers multiple unselected rows on screen.
    let otherRows = 0;
    for (let r = 0; r <= contentBottom; r++) {
      if (r === row) continue;
      const keys = readRowBgKeys(term, r, cols);
      if (!keys) continue;
      const limit = r === 0 ? badgeTrimCol(lines?.[0], cols) : cols;
      let hits = 0;
      for (let c = 0; c < limit; c++) if (keys[c] === bestKey) hits += 1;
      if (hits >= 3) otherRows += 1;
    }
    return otherRows <= 1 ? bestKey : null;
  }

  function badgeTrimCol(row0Text, cols) {
    const m = TMUX_COPY_BADGE_RE.exec(row0Text ?? '');
    return m ? Math.max(0, cols - m[0].length - 1) : cols;
  }

  function scanSelectionSpan(term, cols, contentBottom, hlStyle, lines) {
    if (!hlStyle) return null;
    let first = null;
    let last = null;
    let count = 0;
    for (let r = 0; r <= contentBottom; r++) {
      const keys = readRowBgKeys(term, r, cols);
      if (!keys) continue;
      const limit = r === 0 ? badgeTrimCol(lines?.[0], cols) : cols;
      for (let c = 0; c < limit; c++) {
        if (keys[c] !== hlStyle) continue;
        if (!first) first = { row: r, col: c };
        last = { row: r, col: c };
        count += 1;
      }
    }
    return count ? { first, last, count } : null;
  }

  function findUniqueAnchorRow(lines, fp) {
    if (!lines || !fp?.text) return -1;
    const matches = [];
    const stickyTop = /^\s*❯/.test(lines[0] ?? '');
    for (let r = 0; r < lines.length; r++) {
      if ((lines[r]?.trim() ?? '') !== fp.text) continue;
      const prevOk = fp.prev === null || r === 0 || (r === 1 && stickyTop)
        || (lines[r - 1]?.trim() ?? '') === fp.prev;
      const nextOk = fp.next === null || r + 1 >= lines.length || (lines[r + 1]?.trim() ?? '') === fp.next;
      if (prevOk && nextOk) matches.push(r);
    }
    return matches.length === 1 ? matches[0] : -1;
  }

  function nativeBounds(g, ch = target) {
    const pRows = paneRows(g.rows, ch);
    const buf = g.term?.buffer?.active;
    const base = buf?.viewportY ?? 0;
    const textAt = (r) => buf?.getLine?.(base + r)?.translateToString?.(true) ?? '';
    let end = buf?.getLine ? detectContentEndFromText(textAt, pRows, g.cols) : pRows;
    const hasChrome = end < pRows;
    if (hasChrome) {
      // Skip only pinned Claude Code footer chrome directly above the `────` input border:
      // an `/effort` pill or a task drawer anchored by a `… +N tasks` summary line.
      let scan = end - 1;
      if (scan >= 0 && !textAt(scan).trim()) scan -= 1;
      if (scan >= 0 && EFFORT_CHROME_RE.test(textAt(scan))) {
        end = scan;
      } else if (scan >= 0 && TASKS_SUMMARY_RE.test(textAt(scan))) {
        scan -= 1;
        while (scan >= 0 && TASK_ITEM_RE.test(textAt(scan))) scan -= 1;
        end = scan + 1;
      }
    }
    const contentBottom = Math.max(0, Math.min(pRows - 1, end - 1));
    // Both tmux copy-mode and Claude Code auto-scroll nonstop if Button 1 rests on row 0 or the
    // bottom edge / pinned chrome. Keep resting and scrolling focus strictly inside [safeTop, safeBottom].
    const baseSafeTop = contentBottom > 0 ? 1 : 0;
    const baseSafeBottom = hasChrome ? contentBottom : Math.max(baseSafeTop, contentBottom - 1);
    const safeTop = clamp(Math.max(baseSafeTop, native?.learnedSafeTop ?? 0), 0, contentBottom);
    const safeBottom = clamp(Math.min(baseSafeBottom, native?.learnedSafeBottom ?? contentBottom), safeTop, contentBottom);
    return { pRows, contentBottom, hasChrome, safeTop, safeBottom };
  }

  function sendMouse(button, point, final = 'M', ch = target) {
    const term = getTerminal(ch);
    const col = clamp(point.col, 0, (term?.cols ?? 1) - 1);
    const row = clamp(point.row, 0, paneRows(term?.rows ?? 1, ch) - 1);
    return sendInput(ch, `\x1b[<${button};${col + 1};${row + 1}${final}`);
  }

  function resumeRelease(ch) {
    const point = unsentRelease.get(ch);
    if (!point) return true;
    // Release only after regaining the same channel, and never copy the stale range.
    suppressOsc52.set(ch, now() + 450);
    if (!sendMouse(0, point, 'm', ch)) return false;
    unsentRelease.delete(ch);
    releaseCopyMode(ch);
    return true;
  }

  function stopEdgeScroll() {
    if (native?.autoScrollTimer == null) return;
    clearRepeat(native.autoScrollTimer);
    native.autoScrollTimer = null;
    native.autoScrollDir = 0;
  }

  function stopInitialDrag() {
    if (native?.dragTimer == null) return;
    clearTimer(native.dragTimer);
    native.dragTimer = null;
  }

  function dragNative(point, force = false) {
    if (!native?.downSent || native.releasing) return;
    stopInitialDrag();
    native.focus = point;
    if (force || point.col !== native.lastDrag?.col || point.row !== native.lastDrag?.row) {
      if (sendMouse(32, point)) native.lastDrag = point;
    }
    paintSoon();
  }

  function holdNative() {
    const held = native;
    held.downSent = sendMouse(0, held.anchor);
    held.lastDrag = null;
    if (held.downSent) {
      held.dragTimer = setTimer(() => {
        if (native === held) dragNative(held.focus);
      }, NATIVE_DRAG_DELAY);
    }
    return held.downSent;
  }

  function releaseNative({ collapse = false, suppressFor = 0 } = {}) {
    if (!native?.downSent) return false;
    if (suppressFor) suppressOsc52.set(target, now() + suppressFor);
    const point = collapse ? native.anchor : native.focus;
    if (collapse && native.lastDrag) dragNative(point);
    const sent = sendMouse(0, point, 'm');
    if (sent) {
      native.downSent = false;
      unsentRelease.delete(target);
    } else {
      unsentRelease.set(target, point);
    }
    return sent;
  }

  function releaseCopyMode(ch) {
    if (ch === 'sys') releaseSelection?.(ch);
  }

  function nativeOrder() {
    if (!native) return null;
    const focusIsEnd = cmpCell(native.focus, native.anchor) >= 0;
    return focusIsEnd
      ? { start: native.anchor, end: native.focus, focusIsEnd: true }
      : { start: native.focus, end: native.anchor, focusIsEnd: false };
  }

  function reanchorNative(anchor, focus) {
    if (!native?.downSent || native.releasing) return false;
    const g = grid(target);
    const bounds = g && nativeBounds(g);
    if (!bounds || anchor.row < 0 || anchor.row > bounds.contentBottom
      || focus.row < 0 || focus.row > bounds.contentBottom) return false;
    stopInitialDrag();
    if (!releaseNative({ collapse: true, suppressFor: 350 })) return false;
    releaseCopyMode(target);
    const lines = native.snapLines ?? readContentLines(g.term, bounds.contentBottom + 1);
    Object.assign(native, {
      anchor: { col: anchor.col, row: anchor.row },
      focus: { col: focus.col, row: focus.row },
      anchorFp: captureAnchorFp(lines, anchor.row),
    });
    if (!holdNative()) { exit(); return false; }
    paintSoon();
    return true;
  }

  function wheelNative(dir, count, wheelAt) {
    if (!native?.downSent || native.releasing || count <= 0) return false;
    const term = getTerminal(target);
    const wCol = clamp(wheelAt.col, 0, (term?.cols ?? 1) - 1) + 1;
    const wRow = clamp(wheelAt.row, 0, paneRows(term?.rows ?? 1) - 1) + 1;
    // Send SGR wheel without trailing 32M: both Claude Code and tmux update the held selection
    // directly on wheel, scroll smoothly without motion throttling, and never re-arm edge timers.
    if (!sendInput(target, `\x1b[<${dir < 0 ? 64 : 65};${wCol};${wRow}M`.repeat(count))) return false;
    native.lastWheelAt = now();
    if (native.stalledDir === dir) native.stalledTicks += 1;
    else { native.stalledDir = dir; native.stalledTicks = 1; }
    return true;
  }

  function syncNativeScroll() {
    if (!native || !target) return;
    const g = grid(target);
    if (!g || g.term.modes?.synchronizedOutputMode === true) return;
    const bounds = nativeBounds(g);
    const curLines = readContentLines(g.term, bounds.contentBottom + 1);
    if (!curLines) return;

    // Learn the terminal's rendered selection highlight style once the initial drag paints.
    if (!native.hlStyle && native.lastDrag && native.preBgKeys && native.anchor.row === native.focus.row) {
      const learned = learnSelectionStyle(
        g.term, native.anchor.row, g.cols, native.preBgKeys, bounds.contentBottom, curLines,
      );
      if (learned) {
        native.hlStyle = learned;
        native.preBgKeys = null;
      }
    }

    const prevLines = native.snapLines;
    let changed = false;
    let shift = 0;
    if (!prevLines) {
      native.snapLines = curLines;
    } else {
      let same = prevLines.length === curLines.length;
      if (same) {
        for (let i = 0; i < curLines.length; i++) {
          if (curLines[i] !== prevLines[i]) { same = false; break; }
        }
      }
      if (!same) {
        const minLen = Math.min(prevLines.length, curLines.length);
        const skipTop = minLen >= 4 ? 1 : 0;
        const pSlice = skipTop ? prevLines.slice(skipTop, minLen) : prevLines.slice(0, minLen);
        const cSlice = skipTop ? curLines.slice(skipTop, minLen) : curLines.slice(0, minLen);
        const where = new Map();
        for (let r = 0; r < cSlice.length; r++) {
          const t = cSlice[r];
          if (!t || !t.trim()) continue;
          const list = where.get(t);
          if (list) list.push(r);
          else where.set(t, [r]);
        }
        shift = detectScrollDelta(pSlice, cSlice, where);
        if (shift !== 0) {
          native.snapLines = curLines;
          native.pendingSnapAt = 0;
          native.anchor.row += shift;
          native.stalledDir = 0;
          native.stalledTicks = 0;
          if (shift > 0) native.atBottom = false;
          else native.atTop = false;
          changed = true;
          // If the server scrolled spontaneously without our wheel, pull focus inward to stop it.
          const recentWheel = native.autoScrollDir !== 0 || (now() - native.lastWheelAt <= SPONTANEOUS_SCROLL_GRACE_MS);
          if (!recentWheel && native.downSent && !native.releasing) {
            if (shift > 0 && native.focus.row <= bounds.safeTop) {
              native.learnedSafeTop = clamp(native.focus.row + 1, 1, Math.max(1, Math.floor(bounds.contentBottom / 2)));
              dragNative({ col: native.focus.col, row: native.learnedSafeTop }, true);
            } else if (shift < 0 && native.focus.row >= bounds.safeBottom) {
              native.learnedSafeBottom = clamp(native.focus.row - 1, bounds.safeTop, bounds.contentBottom);
              dragNative({ col: native.focus.col, row: native.learnedSafeBottom }, true);
            }
          }
        } else {
          // Hold the pre-scroll snapshot briefly so a redraw split across two WS frames still votes
          // cleanly once the second half arrives; commit after SPLIT_FRAME_HOLD_MS for in-place edits.
          const t = now();
          if (!native.pendingSnapAt) native.pendingSnapAt = t;
          else if (t - native.pendingSnapAt >= SPLIT_FRAME_HOLD_MS) {
            native.snapLines = curLines;
            native.pendingSnapAt = 0;
          }
        }
      }
    }

    // Ground-truth anchor sync from the rendered selection highlight: whenever a closed highlight
    // edge sits visibly inside the viewport, lock the anchor handle directly onto that row.
    const anchorOffscreen = native.anchor.row < 0 || native.anchor.row > bounds.contentBottom;
    if (native.hlStyle && (!drag || anchorOffscreen)) {
      const span = scanSelectionSpan(g.term, g.cols, bounds.contentBottom, native.hlStyle, curLines);
      if (span) {
        const stickyTop = /^\s*❯/.test(curLines[0] ?? '') ? 1 : 0;
        let topClosed = false;
        for (let r = stickyTop; r < span.first.row; r++) {
          if ((curLines[r] ?? '').trim()) { topClosed = true; break; }
        }
        let botClosed = false;
        for (let r = span.last.row + 1; r <= bounds.contentBottom; r++) {
          if ((curLines[r] ?? '').trim()) { botClosed = true; break; }
        }
        let nextRow = null;
        let nextCol = null;
        if (topClosed && botClosed) {
          if (span.first.row === span.last.row) {
            nextRow = span.first.row;
          } else if (Math.abs(native.focus.row - span.first.row) <= Math.abs(native.focus.row - span.last.row)) {
            nextRow = span.last.row;
            if (native.anchor.row !== nextRow) nextCol = span.last.col;
          } else {
            nextRow = span.first.row;
            if (native.anchor.row !== nextRow) nextCol = span.first.col;
          }
        } else if (botClosed && !topClosed && native.focus.row <= span.first.row + 1 && span.last.row > native.focus.row) {
          nextRow = span.last.row;
          if (native.anchor.row !== nextRow) nextCol = span.last.col;
        } else if (topClosed && !botClosed && native.focus.row >= span.last.row - 1 && span.first.row < native.focus.row) {
          nextRow = span.first.row;
          if (native.anchor.row !== nextRow) nextCol = span.first.col;
        }
        if (nextRow !== null && native.anchor.row !== nextRow) {
          native.anchor.row = nextRow;
          if (nextCol !== null) native.anchor.col = nextCol;
          native.anchorFp = captureAnchorFp(curLines, nextRow) ?? native.anchorFp;
          changed = true;
        }
      }
    }

    // Fallback text-fingerprint recovery (also covers terminals without distinct bg colors or edge rows).
    if (native.anchorFp && (!drag || native.anchor.row < 0 || native.anchor.row > bounds.contentBottom)) {
      const exact = findUniqueAnchorRow(curLines, native.anchorFp);
      if (exact >= 0 && native.anchor.row !== exact) {
        native.anchor.row = exact;
        changed = true;
      }
    }

    if (changed) paintSoon();
  }

  function scrollBy(dy, x, y, ch = target) {
    if (!native || target !== ch) return false;
    if (native.releasing || drag || !Number.isFinite(dy)) return true;
    const g = grid(ch);
    if (!g) return true;
    const bounds = nativeBounds(g);
    const isAlt = g.term.buffer?.active?.type === 'alternate' || bounds.hasChrome;
    const pxPerStep = isAlt ? NATIVE_SCROLL_PX_ALT : NATIVE_SCROLL_PX_NORMAL;
    const maxBurst = Math.max(1, Math.min(isAlt ? 8 : 4, Math.floor((bounds.contentBottom + 1) / 6)));
    native.scrollPx += dy;
    const steps = Math.trunc(native.scrollPx / pxPerStep);
    native.scrollPx -= steps * pxPerStep;
    if (steps) {
      const at = Number.isFinite(x) && Number.isFinite(y)
        ? { col: cellAt(g, x, y).col, row: clamp(cellAt(g, x, y).row, bounds.safeTop, bounds.safeBottom) }
        : native.focus;
      wheelNative(-Math.sign(steps), Math.min(Math.abs(steps), maxBurst), at);
    }
    return true;
  }

  function edgeZones(g, bounds) {
    const hostTop = visibleRect(getHost(target))?.top ?? g.rect.top;
    const paneTop = Math.max(hostTop, g.rect.top);
    const contentBottomPx = g.rect.top + (bounds.contentBottom + 1) * g.rh;
    const zone = Math.max(EDGE_SCROLL_ZONE, Math.round(g.rh * 2.2));
    return { hostTop, paneTop, contentBottomPx, zone };
  }

  function makeEdgeGuard(g, bounds, caretY, clientY) {
    const { hostTop, paneTop, contentBottomPx, zone } = edgeZones(g, bounds);
    const inTop = caretY <= paneTop + zone || clientY <= hostTop + zone;
    const inBottom = caretY >= contentBottomPx - zone || clientY >= contentBottomPx - zone;
    return { startY: clientY, armedUp: !inTop, armedDown: !inBottom };
  }

  function updateEdgeScroll(g, bounds, caretY, clientY, guard = null) {
    const { hostTop, paneTop, contentBottomPx, zone } = edgeZones(g, bounds);
    const inTop = caretY <= paneTop + zone || clientY <= hostTop + zone;
    const inBottom = caretY >= contentBottomPx - zone || clientY >= contentBottomPx - zone;
    if (guard) {
      if (!inTop || clientY <= guard.startY - 6) guard.armedUp = true;
      if (!inBottom || clientY >= guard.startY + 6) guard.armedDown = true;
    }
    const dir = inTop && (!guard || guard.armedUp) ? -1
      : inBottom && (!guard || guard.armedDown) ? 1 : 0;
    if (dir === native.autoScrollDir) return;
    stopEdgeScroll();
    if (!dir) return;
    const held = native;
    held.autoScrollDir = dir;
    held.autoScrollTimer = setRepeat(() => {
      if (native !== held) return;
      const latest = grid(target);
      if (!latest) { exit(); return; }
      const b = nativeBounds(latest);
      const isAlt = latest.term.buffer?.active?.type === 'alternate' || b.hasChrome;
      const targetRow = dir < 0 ? b.safeTop : b.safeBottom;
      if (held.focus.row !== targetRow) dragNative({ col: held.focus.col, row: targetRow });
      wheelNative(dir, isAlt ? 2 : 1, { col: held.focus.col, row: targetRow });
      if (held.stalledDir === dir && held.stalledTicks >= 3) {
        if (dir < 0) held.atTop = true;
        else if (!b.hasChrome) held.atBottom = true;
      }
    }, EDGE_SCROLL_INTERVAL);
  }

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

  function selectionEnds(g) {
    if (!native) return readEnds(g);
    const order = nativeOrder();
    const index = (point) => point.row * g.cols + clamp(point.col, 0, g.cols - 1);
    return [index(order.start), index(order.end) + 1];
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
    stopEdgeScroll();
    if (current?.offSecondary) current.offSecondary();
    if (current?.source === 'pointer' && current.handle.hasPointerCapture?.(current.id)) {
      current.handle.releasePointerCapture(current.id);
    }
    if (current && target) paintSoon();
  }

  function killUI() {
    stopDrag();
    if (!ui) return;
    ui.dock?.classList.remove('has-selection-bar');
    for (const el of [ui.a, ui.b, ui.bar, ui.connectors, ui.insets]) el.remove();
    ui = null;
  }

  function beginDrag(handle, point, id, source) {
    if (drag || !ui || !target || native?.releasing) return false;
    const g = grid(target);
    const end = handle === ui.b;
    const ends = g && selectionEnds(g);
    if (!ends) return false;
    let bounds = null;
    if (native) {
      bounds = nativeBounds(g);
      const order = nativeOrder();
      if (end !== order.focusIsEnd) {
        const anchorVisible = native.anchor.row >= 0 && native.anchor.row <= bounds.contentBottom;
        if (!anchorVisible) return false;
        if (cmpCell(native.anchor, native.focus) !== 0) {
          // Flip the held anchor immediately so dragging either visible handle updates the
          // terminal highlight live and can auto-scroll across pages.
          if (!reanchorNative(native.focus, native.anchor)) return false;
        }
      }
    }
    const rawIdx = ends[Number(end)];
    // Never rebase an offscreen selection endpoint onto the visible screen edge.
    const maxIdx = g.cols * (bounds ? bounds.contentBottom + 1 : g.rows);
    if (rawIdx < 0 || rawIdx > maxIdx) return false;
    const p = caret(g, rawIdx, end);
    const onSecondary = (e) => {
      if (drag && e.pointerId !== drag.id) stopDrag();
    };
    const offSecondary = source === 'pointer' && typeof doc.addEventListener === 'function'
      ? (doc.addEventListener('pointerdown', onSecondary, true), () => doc.removeEventListener('pointerdown', onSecondary, true))
      : null;
    const edgeGuard = native ? makeEdgeGuard(g, bounds, p.y + (end ? -0.5 : 0.5) * g.rh, point.clientY) : null;
    drag = {
      handle, source, id, end, fromEnd: end, fixed: ends[Number(!end)],
      dx: point.clientX - p.x, dy: point.clientY - p.y, offSecondary, edgeGuard,
    };
    return true;
  }

  function moveDrag(point) {
    const g = grid(target);
    if (!g || !drag) return;
    const bounds = native ? nativeBounds(g) : null;
    const caretX = applyEdgeRamp(point.clientX, drag.dx, g.rect.left, g.rect.right, EDGE_GUARD);
    const bottomEdgePx = g.rect.top + (bounds ? bounds.contentBottom + 1 : g.rows) * g.rh;
    const caretEdgeY = applyEdgeRamp(point.clientY, drag.dy, g.rect.top, bottomEdgePx, EDGE_GUARD);
    const x = (caretX - g.rect.left) / g.cw;
    const caretY = caretEdgeY + (drag.fromEnd ? -0.5 : 0.5) * g.rh;
    const y = (caretY - g.rect.top) / g.rh;
    if (native) {
      const minRow = native.atTop ? 0 : bounds.safeTop;
      const maxRow = native.atBottom && !bounds.hasChrome ? bounds.contentBottom : bounds.safeBottom;
      const cell = { col: clamp(Math.round(x) - Number(drag.fromEnd), 0, g.cols - 1),
        row: clamp(Math.floor(y), minRow, maxRow) };
      dragNative(cell);
      if (cmpCell(native.focus, native.anchor) !== 0) {
        drag.end = nativeOrder().focusIsEnd;
      }
      updateEdgeScroll(g, bounds, caretY, point.clientY, drag.edgeGuard);
      return;
    }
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
        stopDrag(name === 'pointerup');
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
              (name === 'touchcancel' && drag?.handle === handle && !e.changedTouches?.length)) stopDrag(name === 'touchend');
        });
      }
    }
    return handle;
  }

  function finishNativeForText(ch) {
    const held = native;
    if (!held || target !== ch || held.releasing) return Promise.resolve('');
    stopDrag();
    if (!held.lastDrag) dragNative(held.focus);
    held.releasing = true;
    const term = getTerminal(ch);
    const g = grid(ch);
    const bounds = g && nativeBounds(g, ch);
    const base = term?.buffer?.active?.viewportY ?? 0;
    const anchorOnScreen = bounds && held.anchor.row >= 0 && held.anchor.row <= bounds.contentBottom;
    let [a, b] = [held.anchor, held.focus];
    if (cmpCell(a, b) > 0) [a, b] = [b, a];
    const fallback = anchorOnScreen ? extractCleanLocalText(term, {
      start: { x: a.col, y: a.row + base }, end: { x: b.col + 1, y: b.row + base },
    }) : '';
    return new Promise((resolve) => {
      let timer = null;
      held.resolve = (text) => {
        if (timer !== null) clearTimer(timer);
        held.resolve = null;
        resolve(text);
      };
      const release = () => {
        // OSC 52 carries no request ID; don't send this release while old releases are muted.
        held.awaitingOsc52 = true;
        timer = setTimer(() => {
          suppressOsc52.set(ch, now() + 450);
          held.resolve(fallback);
        }, OSC52_TIMEOUT);
        if (!releaseNative()) held.resolve('');
      };
      const wait = (suppressOsc52.get(ch) ?? 0) - now();
      if (wait > 0) timer = setTimer(release, wait);
      else release();
    });
  }

  function handleOsc52(ch, text) {
    if (now() < (suppressOsc52.get(ch) ?? 0)) return true;
    if (target !== ch || !native?.awaitingOsc52) return false;
    native.resolve?.(text);
    return true;
  }

  async function commitForText(ch = target) {
    if (target !== ch) return '';
    if (!native) return extractCleanLocalText(getTerminal(ch));
    if (native.releasing) return '';
    const held = native;
    const text = await finishNativeForText(ch);
    if (native === held) exit(ch);
    return text;
  }

  async function doCopy() {
    const ch = target;
    if (native) {
      if (native.releasing) return false;
      const held = native;
      const textPromise = finishNativeForText(ch);
      const writing = writeClipboardPromise(textPromise, { window: win, document: doc, writeClip });
      const [text, ok] = await Promise.all([textPromise, writing]);
      if (native === held) dismiss(ch);
      if (text) notify(ok ? STRINGS.copied(text.length) : STRINGS.copyFailed);
      else notify(STRINGS.copyEmpty);
      return ok;
    }
    const text = ch ? extractCleanLocalText(getTerminal(ch)) : '';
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
    if (!native) add(STRINGS.selectAll, 'all', () => {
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
    const ends = g && selectionEnds(g);
    if (!hostRect || !ends) { exit(); return; }
    const [start, end] = ends.map((i) => clamp(i, 0, g.cols * g.rows));
    if (!native && end <= start) { exit(); return; }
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
      bottom: Math.min(hostRect.bottom, y + vh - inset('Bottom'), keybarRect?.top ?? Infinity, tabs?.top ?? Infinity,
        native ? g.rect.top + nativeGrid(g).rows * g.rh : Infinity),
    };
    const nBounds = native ? nativeBounds(g) : null;
    const order = native ? nativeOrder() : null;
    const startVisible = !native || (order.start.row >= 0 && order.start.row <= nBounds.contentBottom);
    const endVisible = !native || (order.end.row >= 0 && order.end.row <= nBounds.contentBottom);
    const a = startVisible ? caret(g, start, false) : null;
    const b = endVisible ? caret(g, end, true) : null;
    const rx = (ui.a.offsetWidth || 44) / 2;
    const ry = (ui.a.offsetHeight || 44) / 2;
    let dirA = -1;
    let dirB = 1;
    if (drag) {
      if (native && cmpCell(native.focus, native.anchor) !== 0) {
        drag.end = order.focusIsEnd;
      }
      if ((drag.handle === ui.a) === drag.end) [ui.a, ui.b] = [ui.b, ui.a];
      // Keep the actively dragged handle on its grab side until finger lift so crossing the
      // anchor never teleports the handle away from the finger.
      if (drag.end !== drag.fromEnd) {
        if (drag.end) dirB = drag.fromEnd ? 1 : -1;
        else dirA = drag.fromEnd ? 1 : -1;
      }
    }
    const centers = handleCenters(a, b, bounds, rx, ry, dirA, dirB);
    const boxes = [ui.a, ui.b].flatMap((handle, i) => {
      const center = centers?.[i];
      handle.style.visibility = center ? '' : 'hidden';
      ui.stems[i].style.visibility = center ? '' : 'hidden';
      if (!center) return [];
      const role = i === 0 ? 'a' : 'b';
      handle.className = `ws-sel-handle ws-sel-${role}`;
      handle.setAttribute('data-sel-handle', role);
      const point = i === 0 ? a : b;
      const { x: hx, y: hy } = center;
      handle.style.left = `${hx}px`;
      handle.style.top = `${hy}px`;
      ui.stems[i].setAttribute('points', `${point.x},${point.y} ${point.x},${(point.y + hy) / 2} ${hx},${hy}`);
      return [{ left: hx - rx, right: hx + rx, top: hy - ry, bottom: hy + ry }];
    });
    ui.connectors.style.visibility = centers ? '' : 'hidden';
    if (!ui.dock) {
      const first = a ?? { x: g.rect.left, y: bounds.top };
      const last = b ?? { x: g.rect.right, y: bounds.bottom };
      const multi = !a || !b || Math.abs(last.y - first.y) > g.rh + 0.01;
      const outerBounds = {
        left: x + inset('Left'), right: x + vw - inset('Right'),
        top: y + inset('Top'), bottom: Math.min(y + vh - inset('Bottom'), tabs?.top ?? Infinity),
      };
      paintFloatingBar(ui.bar, bounds, outerBounds, {
        left: multi ? g.rect.left : Math.min(first.x, last.x), right: multi ? g.rect.right : Math.max(first.x, last.x),
        top: Math.min(first.y, last.y), bottom: Math.max(first.y, last.y),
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

  function enter(clientY, ch = 'main', clientX = null) {
    const g = grid(ch);
    if (!g) return false;
    const { row } = cellAt(g, clientX ?? g.rect.left, clientY);
    exit();
    target = ch;
    initialRow = row + g.base;
    restoreFocus = Boolean(g.term.textarea && g.term.textarea === doc.activeElement);
    getHost(ch)?.classList.add('term-selecting');
    const onResize = () => {
      if (!native) { exit(ch); return; }
      const cur = grid(ch);
      if (!cur || cur.cols !== native.cols) { exit(ch); return; }
      // Row-only viewport jitter (iOS toolbar hide/show or split-base bounce) keeps native selection alive.
      const b = nativeBounds(cur, ch);
      native.snapLines = readContentLines(cur.term, b.contentBottom + 1);
      native.pendingSnapAt = 0;
      native.learnedSafeBottom = Math.min(native.learnedSafeBottom, b.contentBottom);
      paintSoon();
    };
    const mode = g.term.modes?.mouseTrackingMode;
    if (typeof sendInput === 'function' && (mode === 'drag' || mode === 'any') && resumeRelease(ch)) {
      const bounds = nativeBounds(g, ch);
      const paneRow = clamp(row, bounds.safeTop, bounds.safeBottom);
      const snapLines = readContentLines(g.term, bounds.contentBottom + 1);
      const preBgKeys = readRowBgKeys(g.term, paneRow, g.cols);
      native = {
        cols: g.cols,
        anchor: { col: 0, row: paneRow }, focus: { col: g.cols - 1, row: paneRow },
        anchorFp: captureAnchorFp(snapLines, paneRow), snapLines, pendingSnapAt: 0,
        preBgKeys, hlStyle: null,
        scrollPx: 0, downSent: false, dragTimer: null,
        autoScrollTimer: null, autoScrollDir: 0, releasing: false,
        lastWheelAt: 0, stalledDir: 0, stalledTicks: 0,
        atTop: false, atBottom: false, learnedSafeTop: 0, learnedSafeBottom: bounds.contentBottom,
        extendGuard: makeEdgeGuard(g, bounds, clientY, clientY), flippedOnExtend: false,
      };
      g.term.clearSelection?.();
      if (holdNative()) {
        const scrollSub = g.term.onWriteParsed?.(syncNativeScroll) ?? g.term.onRender?.(syncNativeScroll);
        subscriptions = [g.term.onResize?.(onResize), scrollSub];
        win?.navigator?.vibrate?.(10);
        paintSoon();
        return true;
      }
      native = null;
    }
    g.term.selectLines(row + g.base, row + g.base);
    lastSelectedText = g.term.getSelection?.() ?? '';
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
    if (!g) return false;
    if (native) {
      const bounds = nativeBounds(g);
      const minRow = native.atTop ? 0 : bounds.safeTop;
      const maxRow = native.atBottom && !bounds.hasChrome ? bounds.contentBottom : bounds.safeBottom;
      const raw = cellAt(g, clientX, clientY);
      const cell = { col: raw.col, row: clamp(raw.row, minRow, maxRow) };
      if (!native.flippedOnExtend && raw.row < native.anchor.row && cell.row < native.anchor.row
        && native.anchor.col === 0 && native.anchor.row >= 0 && native.anchor.row <= bounds.contentBottom) {
        native.flippedOnExtend = true;
        if (!reanchorNative({ col: g.cols - 1, row: native.anchor.row }, cell)) return false;
      }
      dragNative(cell);
      updateEdgeScroll(g, bounds, clientY, clientY, native.extendGuard);
      return true;
    }
    if (!readEnds(g)) return false;
    const { row, col } = cellAt(g, clientX, clientY);
    const origin = clamp(initialRow - g.base, 0, g.rows - 1);
    const forward = row >= origin;
    const edge = col + Number(forward);
    const fixed = forward ? origin * g.cols : (origin + 1) * g.cols;
    applySelection(g, fixed, row * g.cols + snapWide(g, row, edge, edge, forward));
    return true;
  }

  function endExtend(ch = target) {
    if (!native || (ch != null && target !== ch)) return;
    stopEdgeScroll();
  }

  function isNearHandle(clientX, clientY, margin = NEAR_HANDLE_MARGIN) {
    if (!ui || !Number.isFinite(clientX) || !Number.isFinite(clientY)) return false;
    for (const handle of [ui.a, ui.b]) {
      if (!handle || handle.style.visibility === 'hidden') continue;
      const hx = parseFloat(handle.style.left);
      const hy = parseFloat(handle.style.top);
      const rx = (handle.offsetWidth || 44) / 2 + margin;
      const ry = (handle.offsetHeight || 44) / 2 + margin;
      if (Number.isFinite(hx) && Number.isFinite(hy)
        && Math.abs(clientX - hx) <= rx && Math.abs(clientY - hy) <= ry) return true;
    }
    return false;
  }

  function dismiss(ch) {
    const focus = restoreFocus;
    if (exit(ch) && focus) onRestoreFocus?.(ch);
  }

  function exit(ch = target) {
    if (!target || (ch != null && target !== ch)) return false;
    const prev = target;
    for (const sub of subscriptions) sub?.dispose?.();
    subscriptions = [];
    if (native) {
      const held = native;
      stopInitialDrag();
      stopEdgeScroll();
      if (held.resolve) {
        if (held.awaitingOsc52) suppressOsc52.set(prev, now() + 450);
        held.resolve('');
      }
      if (held.downSent) {
        const g = grid(prev);
        const bounds = g && nativeBounds(g, prev);
        const onScreen = bounds && held.anchor.row >= 0 && held.anchor.row <= bounds.contentBottom;
        releaseNative({ collapse: Boolean(onScreen), suppressFor: 450 });
      }
      releaseCopyMode(prev);
      native = null;
    }
    target = null;
    restoreFocus = false;
    epoch++;
    killUI();
    getHost(prev)?.classList.remove('term-selecting');
    getTerminal(prev)?.clearSelection?.();
    return true;
  }

  return {
    get active() { return target !== null; },
    get target() { return target; },
    get mode() { return native ? 'native' : target ? 'local' : null; },
    isSelecting: (ch) => target !== null && (ch === undefined || target === ch),
    pxToCell,
    enter,
    extendTo,
    endExtend,
    scrollBy,
    isNearHandle,
    handleOsc52,
    commitForText,
    resumeRelease,
    forgetRelease: (ch) => unsentRelease.delete(ch),
    exit,
    paintUI,
    paintSoon,
    doCopy,
    dispose: () => exit(),
  };
}
