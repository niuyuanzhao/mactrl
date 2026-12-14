// In-place formula overlay for the web terminal. Formulas come from the session transcript (the
// only place their TeX survives) and are located on the visible grid by math-locate.js; this module
// draws them in a layer inside `.xterm-screen` that never takes the pointer, so tmux and Claude Code
// mouse selection keep working. Everything is re-anchored from screen content after every settled
// frame: xterm decorations are hidden in the alternate buffer, and tmux/Claude scrolling is a
// redraw, not a buffer scroll. Under continuous output (spinners, streaming) it still re-anchors at
// least every MAX_WAIT_MS, and a drawn formula whose rows are repainted with different text is hidden
// at once, so nothing is left over stale cells. After a resize the layer stays hidden until tmux has
// redrawn; once a selection starts (a mouse drag, a double click, a touch long press, or an xterm
// selection) it stays hidden until the next plain click or key. A press alone, or a touch swipe that
// scrolls, does not hide it: the drawings follow the text.
//
// Each located formula is typeset in place at its natural size, the size KaTeX gives math next to
// text of the terminal's font (1.21 em), shrunk only as far as it must to fit and underlined when
// that would go below 0.75 (inline) or 0.8 (display) of the terminal font: an inline formula
// centred in its cells when prose sits on both sides within its row/cell and left-aligned at the
// start or end of a row/cell (so columns stay aligned and trailing labels keep no gap), a wrapped
// one in its widest row piece with the other pieces blanked; a display formula covers every row
// from its first to its last one (blank rows Markdown put in between included), out to the right
// edge and into the blank row above and below when it is taller, and is centred on the text axis:
// the centre of mass of all the text seen in the session, one value for every formula. Drawings
// are kept, pooled when off-screen, and moved via GPU transforms, never typeset again: a scroll
// moves them with the text in the same frame, and the next re-anchor only repositions them. Covers
// take the cell's own colours, so diff and highlight backgrounds stay intact. With a fine pointer,
// hovering a located formula opens a card with the full rendering and a copy button.
import { screenIndex, locateFormulas, splitWrappedTex } from './math-locate.js';

const STRINGS = Object.freeze({
  copy: '复制 LaTeX',
  copied: '已复制',
  copyFailed: '复制失败',
});

const SETTLE_MS = 80; // quiet time after the last parsed write before re-anchoring
const MAX_WAIT_MS = 300; // longest re-anchoring delay while output keeps coming
const TRAIL_MS = 1500; // one more pass after activity stops: the transcript lands at message end
const SOURCE_MIN_MS = 1500; // at most one transcript check per interval (the trailing pass may force one)
const RETRY_MAX_MS = 30000; // failed transcript checks retry with capped doubling
const RESIZE_HOLD_MS = 700; // tmux's redraw can trail a resize by ~0.6 s
const RELEASE_MS = 150; // after a pointer release, before the layer comes back
const DRAG_PX = 4; // pointer travel that turns a click into a selection drag
const LONG_PRESS_MS = 400; // a touch press this long starts a selection
const HOVER_MS = 250;
const CARD_HIDE_MS = 250; // grace for crossing from the formula to its card
// Scales are relative to the terminal font. A formula is drawn at KaTeX's own size for math next to
// text (`.katex { font-size: 1.21em }` in its stylesheet), never larger: the room around it does not
// make it bigger.
const NATURAL_SCALE = 1.21;
const INLINE_MIN_SCALE = 0.75;
const DISPLAY_MIN_SCALE = 0.8;
const CARD_FONT_PX = 18;
const AXIS_ROWS_MAX = 4000; // distinct text rows remembered for one session's text axis
const AXIS_STEP = 0.5; // columns: the axis moves in half-column steps...
const AXIS_HOLD = 1; // ...and only once the estimate is a whole column away
const INPUT_ROWS = 10; // the input box is looked for this far up from the bottom
const CACHE_MAX = 300;
const POOL_MAX = 120; // detached covers kept ready for scroll-back / tmux window switches
// Pure row/cell prefixes (list bullets, quote bars, Claude's message glyph, ordered markers) do
// not count as left-hand prose when deciding whether an inline formula is flanked on both sides.
const LEAD_MARK_RE = /^(?:[-*+>•‣▪◦⏺⎿]+|(?:[-*+>•‣▪◦⏺⎿])?(?:[a-z]{1,3}\.|\d{1,3}[.)]))$/;
// Full-width CJK punctuation carries generous left sidebearing, so a small right pad covering an
// italic closing `$` overhang never touches its ink.
const CJK_OPEN_PUNCT_RE = /^[（【《「『，。、；：！？）]/;
const ANSI_KEYS = Object.freeze([
  'black', 'red', 'green', 'yellow', 'blue', 'magenta', 'cyan', 'white',
  'brightBlack', 'brightRed', 'brightGreen', 'brightYellow', 'brightBlue', 'brightMagenta', 'brightCyan', 'brightWhite',
]);
// xterm.js defaults for the 16 ANSI colours when the theme leaves one out.
const ANSI_DEFAULTS = Object.freeze([
  '#2e3436', '#cc0000', '#4e9a06', '#c4a000', '#3465a4', '#75507b', '#06989a', '#d3d7cf',
  '#555753', '#ef2929', '#8ae234', '#fce94f', '#729fcf', '#ad7fa8', '#34e2e2', '#eeeeec',
]);

/** Fit a rendered size into a box: the scale (capped at `max`, 1 by default) or 0 when either side is empty. */
export function fitScale(boxW, boxH, w, h, max = 1) {
  if (!(w > 0) || !(h > 0) || !(boxW > 0) || !(boxH > 0)) return 0;
  return Math.min(max, boxW / w, boxH / h);
}

/**
 * How one located formula is drawn: 'render-inline' (single row), 'render-wrapped' (an inline
 * formula wrapped over rows), 'render-display' (rows it owns), or 'mark' (a display formula sharing
 * a row with prose).
 */
export function planMatch(match) {
  if (!match.item.display) return match.segments.length === 1 ? 'render-inline' : 'render-wrapped';
  if (match.ownsRows) return 'render-display';
  return 'mark';
}

/** CSS colour of xterm palette entry `index` (0-255) under `theme`; null when out of range. */
export function paletteColor(index, theme = {}) {
  if (!Number.isInteger(index) || index < 0 || index > 255) return null;
  if (index < 16) return theme?.[ANSI_KEYS[index]] || ANSI_DEFAULTS[index];
  if (index >= 232) {
    const v = 8 + (index - 232) * 10;
    return `rgb(${v}, ${v}, ${v})`;
  }
  const levels = [0, 95, 135, 175, 215, 255];
  const n = index - 16;
  return `rgb(${levels[Math.floor(n / 36)]}, ${levels[Math.floor(n / 6) % 6]}, ${levels[n % 6]})`;
}

export function createMathOverlay({
  term,
  document: doc,
  window: win,
  getExtractor,
  fetchSources,
  typeset,
  copy,
  now = () => Date.now(),
  setTimer = (fn, ms) => win.setTimeout(fn, ms),
  clearTimer = (id) => win.clearTimeout(id),
}) {
  let disposed = false;
  let layer = null;
  let screenEl = null;
  let settleTimer = null;
  let trailTimer = null;
  let retryTimer = null;
  let failures = 0;
  let heldUntil = 0;
  let pendingSince = 0; // first activity not yet followed by a re-anchor
  let waitingVisible = false; // activity arrived while the page was hidden
  let press = null; // { at, x, y, touch, moved } while the primary button is down
  let selecting = false;
  let running = false;
  let rerun = false;
  let forceFetch = false;
  let lastFetch = -Infinity;
  let source = { stamp: '', messages: [] };
  // id -> { ident, plan, shape, match, nodes, cover?, body?, size?, blanks?, marks?, rects,
  //        rows (row -> text it covers), stale, noFit? }
  let drawn = new Map();
  let geometryKey = '';
  let cell = { cw: 0, ch: 0 }; // the cell size of the last paint, for moving drawings between paints
  let screenRect = null; // cached bounding rect of screenEl; invalidated on resize/scroll/visibility
  let axis = { sid: '', cols: 0, rows: new Map(), sum: 0, ink: 0, value: null };
  const sizes = new Map(); // natural size per (display, font, tex); null when it does not parse
  const templates = new Map(); // typeset body per (display, font, tex), cloned instead of re-typesetting
  const coverPool = new Map(); // key -> [{ cover, body, key }] detached covers reused across scroll/window flips
  let poolCount = 0;
  const boxes = new WeakMap(); // node -> { x, y, w, h } for GPU translate3d positioning and dirty-check skipping
  let card = null;
  let hoverTimer = null;
  let hideTimer = null;
  let hoverId = null;
  const disposers = [];

  // Any fine pointer: an iPad with a trackpad hovers even though its primary pointer is touch.
  const fineMql = win?.matchMedia?.('(any-pointer: fine)') ?? null;
  let fineCached = Boolean(fineMql?.matches);
  const fineTracksChange = typeof fineMql?.addEventListener === 'function';
  if (fineTracksChange) {
    const onFineChange = (e) => { fineCached = Boolean(e?.matches); };
    fineMql.addEventListener('change', onFineChange);
    disposers.push(() => fineMql.removeEventListener('change', onFineChange));
  }
  const fine = () => (fineTracksChange ? fineCached : Boolean(win?.matchMedia?.('(any-pointer: fine)')?.matches));
  const hidden = () => doc?.visibilityState === 'hidden';
  const invalidateRect = () => { screenRect = null; };
  const getScreenRect = () => {
    if (!screenEl) return null;
    if (!screenRect) screenRect = screenEl.getBoundingClientRect();
    return screenRect;
  };

  function node(tag, cls) {
    const el = doc.createElement(tag);
    if (cls) el.className = cls;
    return el;
  }

  function clearPool() {
    coverPool.clear();
    poolCount = 0;
  }

  function ensureLayer() {
    const screen = term?.element?.querySelector?.('.xterm-screen') ?? null;
    if (!screen) return null;
    if (layer && screenEl === screen && layer.parentNode === screen) return layer;
    layer?.remove?.();
    screenEl = screen;
    screenRect = null;
    layer = node('div', 'ws-math-layer');
    layer.setAttribute('aria-hidden', 'true');
    screen.appendChild(layer);
    drawn = new Map();
    clearPool();
    return layer;
  }

  function clearDrawn() {
    for (const entry of drawn.values()) for (const n of entry.nodes ?? []) n.remove();
    drawn = new Map();
    clearPool();
  }

  function setHeld(held) {
    layer?.classList?.toggle?.('is-held', held);
  }

  function remember(cache, key, value) {
    if (cache.size >= CACHE_MAX) cache.delete(cache.keys().next().value);
    cache.set(key, value);
  }

  // --- scheduling -------------------------------------------------------------------------------
  function schedule(ms) {
    if (disposed) return;
    clearTimer(settleTimer);
    settleTimer = setTimer(() => { settleTimer = null; void run(); }, ms);
  }

  function onActivity() {
    if (disposed) return;
    const t = now();
    if (!pendingSince) pendingSince = t;
    schedule(Math.max(0, Math.min(SETTLE_MS, pendingSince + MAX_WAIT_MS - t)));
    clearTimer(trailTimer);
    // The trailing pass always asks the transcript: the answer lands at message end, often just
    // after the settled pass already used up the 1.5 s allowance.
    trailTimer = setTimer(() => { trailTimer = null; forceFetch = true; void run(); }, TRAIL_MS);
  }

  function onResize() {
    if (disposed) return;
    screenRect = null;
    heldUntil = now() + RESIZE_HOLD_MS;
    setHeld(true);
    hideCard();
    schedule(RESIZE_HOLD_MS);
  }

  // --- sources ----------------------------------------------------------------------------------
  function retryLater() {
    if (retryTimer || disposed) return;
    const delay = Math.min(RETRY_MAX_MS, SOURCE_MIN_MS * 2 ** failures);
    failures += 1;
    retryTimer = setTimer(() => { retryTimer = null; forceFetch = true; void run(); }, delay);
  }

  async function refreshSource() {
    if (!forceFetch && now() - lastFetch < SOURCE_MIN_MS) return;
    forceFetch = false;
    lastFetch = now();
    let reply = null;
    try {
      reply = await fetchSources(source.stamp);
    } catch {
      reply = null;
    }
    if (!reply || typeof reply !== 'object') {
      retryLater();
      return;
    }
    failures = 0;
    if (reply.session === false) {
      source = { stamp: '', messages: [] };
    } else if (!reply.unchanged && Array.isArray(reply.messages)) {
      source = {
        stamp: typeof reply.stamp === 'string' ? reply.stamp : '',
        sid: typeof reply.sid === 'string' ? reply.sid : '',
        messages: reply.messages,
      };
    }
  }

  // --- painting ---------------------------------------------------------------------------------
  function themeColors() {
    const theme = term?.options?.theme ?? {};
    return { bg: theme.background || '#1e1e1e', fg: theme.foreground || '#ddd' };
  }

  function cellColor(cell, kind, fallback) {
    if (cell[`is${kind}Default`]?.()) return fallback;
    const value = cell[`get${kind}Color`]?.();
    if (cell[`is${kind}RGB`]?.()) return `#${((value >>> 0) & 0xffffff).toString(16).padStart(6, '0')}`;
    if (cell[`is${kind}Palette`]?.()) return paletteColor(value, term?.options?.theme) ?? fallback;
    return fallback;
  }

  // The colours of the cell a cover sits on, so a diff line or a highlight keeps its background.
  function colorsAt(row, col, theme) {
    const buffer = term.buffer?.active;
    const cell = buffer?.getLine?.((buffer.viewportY ?? 0) + row)?.getCell?.(col);
    if (!cell) return theme;
    let bg = cellColor(cell, 'Bg', theme.bg);
    let fg = cellColor(cell, 'Fg', theme.fg);
    if (cell.isInverse?.()) [bg, fg] = [fg, bg];
    return { bg, fg };
  }

  function setStyle(el, prop, value) {
    if (el.style[prop] !== value) el.style[prop] = value;
  }

  function place(el, x, y, w, h) {
    const prev = boxes.get(el);
    if (!prev || prev.x !== x || prev.y !== y) {
      el.style.transform = `translate3d(${x}px, ${y}px, 0)`;
    }
    if (!prev || prev.w !== w) el.style.width = `${w}px`;
    if (!prev || prev.h !== h) el.style.height = `${h}px`;
    boxes.set(el, { x, y, w, h });
  }

  function takePooled(key) {
    const list = coverPool.get(key);
    if (!list || !list.length) return null;
    const item = list.pop();
    if (!list.length) coverPool.delete(key);
    poolCount -= 1;
    return item;
  }

  function parkPooled(cover, body, key) {
    if (poolCount >= POOL_MAX) {
      const oldestKey = coverPool.keys().next().value;
      const oldestList = coverPool.get(oldestKey);
      if (oldestList) {
        oldestList.shift();
        if (!oldestList.length) coverPool.delete(oldestKey);
        poolCount -= 1;
      }
    }
    let list = coverPool.get(key);
    if (!list) {
      list = [];
      coverPool.set(key, list);
    }
    list.push({ cover, body, key });
    poolCount += 1;
  }

  function dropPiece(p, recycle = false) {
    if (!p) return;
    p.cover?.remove?.();
    if (recycle && p.cover && p.body && p.key) parkPooled(p.cover, p.body, p.key);
  }

  function dropNodes(d, recycle = false) {
    for (const n of d.nodes ?? []) n.remove();
    if (recycle && !d.noFit) {
      if (d.cover && d.body && d.key) parkPooled(d.cover, d.body, d.key);
      for (const p of d.pieces ?? []) {
        if (p.cover && p.body && p.key) parkPooled(p.cover, p.body, p.key);
      }
    }
    d.cover = null;
    d.body = null;
    d.pieces = null;
    d.blanks = [];
    d.marks = [];
    d.nodes = [];
  }

  function segmentRects(segs, cw, ch) {
    return segs.map((s) => ({ x0: s.col0 * cw, y0: s.row * ch, x1: (s.col1 + 1) * cw, y1: (s.row + 1) * ch }));
  }

  // The typeset body for one formula: a clone of an earlier rendering, or a fresh one. Null when it
  // does not parse (remembered) or the typesetter is not ready yet (tried again next time).
  function typesetBody(key, tex, display, fontPx, cls = 'ws-math-inplace-body') {
    const template = templates.get(key);
    if (template && typeof template.cloneNode === 'function') return template.cloneNode(true);
    const body = node('div', cls);
    body.style.fontSize = `${fontPx}px`;
    try {
      typeset(tex, display, body);
    } catch {
      return null;
    }
    if (body.querySelector?.('.katex-error')) {
      remember(sizes, key, null);
      return null;
    }
    if (typeof body.cloneNode === 'function') remember(templates, key, body.cloneNode(true));
    return body;
  }

  // Off-screen rows count as blank: a block scrolled to the edge keeps its size and runs off the
  // screen instead of shrinking.
  function rowBlank(row, textAt) {
    if (row < 0 || row >= (term.rows ?? 0)) return true;
    return !textAt(row).trim();
  }

  // The ink of one row read directly from screenIndex's already-collected cells (zero extra reads
  // of xterm's buffer): the sum of its printed cells' centre columns and how many cells that is (a
  // wide character weighs two; drawing glyphs weigh nothing). Null when the row has no text;
  // { frame: true } for a horizontal rule across at least half the width.
  function inkFromIndex(index, row) {
    const cells = index?.rowCells?.[row];
    if (!cells || !cells.length) return null;
    let sum = 0;
    let ink = 0;
    let drawing = 0;
    let rule = 0;
    for (let i = 0; i < cells.length; i++) {
      const [c, ch, ti] = cells[i];
      if (ti < 0) {
        drawing += 1;
        if (ch === '─') rule += 1;
        continue;
      }
      const width = Math.max(1, index.widths[ti] ?? 1);
      sum += (c + width / 2) * width;
      ink += width;
    }
    if (rule > 0 && rule === drawing && rule * 2 >= index.cols) return { frame: true };
    return ink ? { sum, ink } : null;
  }

  // Where the conversation ends: at the input box (the topmost frame among the last rows of the
  // screen), or the bottom of the screen when there is none.
  function contentEnd(inkOf) {
    const rows = term.rows ?? 0;
    let end = rows;
    for (let r = rows - 1; r >= Math.max(0, rows - INPUT_ROWS); r--) if (inkOf(r)?.frame) end = r;
    return end;
  }

  // The text axis every display formula is centred on: the horizontal centre of mass of all the
  // distinct text rows seen in this session at this width, each counted once however often it is
  // drawn, rows under display formulas (raw TeX) and the input box left out. It is one value for the
  // whole screen, and a streaming estimate over every screen seen, so scrolling does not move it; it
  // moves in half-column steps and only once the estimate is a whole column away.
  function updateAxis(covered, inkOf, textAt) {
    const sid = typeof source.sid === 'string' ? source.sid : '';
    if (axis.sid !== sid || axis.cols !== term.cols) axis = { sid, cols: term.cols, rows: new Map(), sum: 0, ink: 0, value: null };
    const end = contentEnd(inkOf);
    for (let r = 0; r < end; r++) {
      if (covered.has(r)) continue;
      const ink = inkOf(r);
      if (!ink || ink.frame) continue;
      const text = textAt(r);
      if (axis.rows.has(text)) continue;
      if (axis.rows.size >= AXIS_ROWS_MAX) {
        const [oldest, gone] = axis.rows.entries().next().value;
        axis.rows.delete(oldest);
        axis.sum -= gone.sum;
        axis.ink -= gone.ink;
      }
      axis.rows.set(text, ink);
      axis.sum += ink.sum;
      axis.ink += ink.ink;
    }
    if (!(axis.ink > 0)) return;
    const estimate = Math.round(axis.sum / axis.ink / AXIS_STEP) * AXIS_STEP;
    if (axis.value === null || Math.abs(estimate - axis.value) >= AXIS_HOLD) axis.value = estimate;
  }

  // The rows a display formula may cover: every row from its first to its last one (Markdown puts
  // blank rows inside a block, after a line it took for a heading underline), plus the blank row
  // above and below, used only when the formula is taller than its own rows, and never the one blank
  // row that separates it from another display block (`covered`: the rows display blocks span).
  function displayArea(match, covered, textAt) {
    const top = match.segments[0].row;
    const bottom = match.segments[match.segments.length - 1].row;
    return {
      top, bottom,
      above: rowBlank(top - 1, textAt) && !covered.has(top - 2),
      below: rowBlank(bottom + 1, textAt) && !covered.has(bottom + 2),
    };
  }

  function rowRange(top, bottom) {
    const rows = [];
    for (let r = top; r <= bottom; r++) rows.push(r);
    return rows;
  }

  function rowText(row) {
    const buffer = term.buffer?.active;
    return buffer?.getLine?.((buffer.viewportY ?? 0) + row)?.translateToString?.(true) ?? '';
  }

  // The text of the rows a drawing covers: a repaint that changes them either moved the drawing
  // (scrolling) or took its cells away.
  function rowsOf(rows, textAt) {
    return new Map(rows.map((r) => [r, textAt(r)]));
  }

  // Build (or pop from the detached pool) a hidden cover with the typeset body without reading
  // layout yet; paint() measures every unmeasured body together in one read pass to avoid O(N²)
  // forced synchronous layouts.
  function prepareCover(tex, display, fontPx) {
    const key = `${display ? 'D' : 'I'}|${fontPx}|${tex}`;
    if (sizes.get(key) === null) return null;
    const pooled = takePooled(key);
    let cover;
    let body;
    if (pooled) {
      ({ cover, body } = pooled);
    } else {
      body = typesetBody(key, tex, display, fontPx);
      if (!body) return null;
      cover = node('div', display ? 'ws-math-inplace is-display' : 'ws-math-inplace');
      cover.appendChild(body);
    }
    const size = sizes.get(key);
    if (!size && body.style.transform) body.style.transform = '';
    setStyle(cover, 'visibility', 'hidden');
    layer.appendChild(cover);
    return { cover, body, key, size: size ?? null };
  }

  function prepareRendered(match, plan, fontPx) {
    const built = prepareCover(match.item.tex, plan === 'render-display', fontPx);
    return built ? { ...built, blanks: [], nodes: [built.cover] } : null;
  }

  // Centre an inline formula only when real text sits on both sides of it within the same row or
  // table cell; at the start or end of a row/cell (after a border or list marker, or before empty
  // trailing space) left-alignment keeps columns straight and avoids floating voids after labels.
  function inlineCentered(index, seg) {
    const cells = index?.rowCells?.[seg.row];
    if (!cells || !cells.length) return false;
    let right = false;
    let leftChars = '';
    for (let i = 0; i < cells.length; i++) {
      const [col, ch, ti] = cells[i];
      if (col < seg.col0) {
        if (ti < 0) leftChars = ''; // box-drawing border starts a new cell
        else leftChars += ch;
      } else if (col > seg.col1) {
        if (ti < 0) break; // box-drawing border ends this cell
        right = true;
        break;
      }
    }
    return right && Boolean(leftChars) && !LEAD_MARK_RE.test(leftChars);
  }

  // True when `seg` is the last printed content on its row (no prose or table border to its right).
  function isRowEnd(index, seg) {
    const cells = index?.rowCells?.[seg.row];
    if (!cells || !cells.length) return false;
    for (let i = cells.length - 1; i >= 0; i--) {
      if (cells[i][0] > seg.col1) return false;
    }
    return true;
  }

  // An italic closing `$` (from Claude Code Markdown turning TeX `_` into emphasis, especially
  // synthetic oblique on iOS Safari) leans past its cell's right edge, leaving a stray tick outside
  // the cover. Pad the cover box into adjacent whitespace / CJK sidebearing without altering sizing.
  function italicPad(seg, cw) {
    const buffer = term.buffer?.active;
    const line = buffer?.getLine?.((buffer.viewportY ?? 0) + seg.row);
    if (!line) return { padL: 0, padR: 0 };
    const startCell = line.getCell?.(seg.col0);
    const endCell = line.getCell?.(seg.col1);
    let padL = 0;
    let padR = 0;
    if (startCell?.isItalic?.() && seg.col0 > 0) {
      const prev = line.getCell?.(seg.col0 - 1)?.getChars?.() ?? '';
      if (!prev || /\s/.test(prev[0])) padL = Math.ceil(cw * 0.25);
    }
    if (endCell?.isItalic?.()) {
      const next = seg.col1 + 1 < term.cols ? (line.getCell?.(seg.col1 + 1)?.getChars?.() ?? '') : '';
      const generous = !next || /\s/.test(next[0]) || CJK_OPEN_PUNCT_RE.test(next);
      padR = generous ? Math.ceil(cw * 0.5) : Math.min(2, Math.ceil(cw * 0.3));
    }
    return { padL, padR };
  }

  // Available width for an inline segment: its own cells, plus empty trailing space at the end of
  // the row only as far as needed so row-end formulas/pieces do not needlessly shrink or fail.
  function inlineBoxWidth(seg, size, g, allowFreeRight) {
    const baseW = (seg.col1 - seg.col0 + 1) * g.cw;
    if (!allowFreeRight || !size || !(size.w > 0) || !isRowEnd(g.index, seg)) return baseW;
    const targetScale = Math.min(NATURAL_SCALE, size.h > 0 ? g.ch / size.h : NATURAL_SCALE);
    const needW = size.w * targetScale;
    if (needW <= baseW) return baseW;
    const maxW = Math.max(baseW, (term.cols - seg.col0) * g.cw);
    return Math.min(maxW, Math.ceil(needW));
  }

  function placeBlank(el, seg, g) {
    const { padL, padR } = italicPad(seg, g.cw);
    const baseW = (seg.col1 - seg.col0 + 1) * g.cw;
    place(el, seg.col0 * g.cw - padL, seg.row * g.ch, baseW + padL + padR, g.ch);
    setStyle(el, 'background', colorsAt(seg.row, seg.col0, g.theme).bg);
    setStyle(el, 'visibility', '');
  }

  function placeInlineCover(cover, body, seg, w, scale, g) {
    const { padL, padR } = italicPad(seg, g.cw);
    const colors = colorsAt(seg.row, seg.col0, g.theme);
    place(cover, seg.col0 * g.cw - padL, seg.row * g.ch, w + padL + padR, g.ch);
    setStyle(cover, 'background', colors.bg);
    setStyle(cover, 'color', colors.fg);
    if (inlineCentered(g.index, seg)) {
      setStyle(body, 'left', padL || padR ? `${padL + w / 2}px` : '50%');
      setStyle(body, 'transformOrigin', 'center');
      setStyle(body, 'transform', `translate(-50%, -50%) scale(${scale})`);
    } else {
      setStyle(body, 'left', padL ? `${padL}px` : '0');
      setStyle(body, 'transformOrigin', 'left center');
      setStyle(body, 'transform', `translateY(-50%) scale(${scale})`);
    }
    setStyle(cover, 'visibility', '');
  }

  // True when a wrapped inline formula can sit unbroken on its last row segment without horizontal
  // shrinking and without leaving a blank hole before text on earlier rows.
  function fitsWholeOnLast(size, segs, g) {
    if (!size || !(size.w > 0) || !(size.h > 0) || segs.length < 2) return false;
    for (let i = 0; i < segs.length - 1; i++) {
      if (!isRowEnd(g.index, segs[i])) return false;
    }
    const last = segs[segs.length - 1];
    const lastW = inlineBoxWidth(last, size, g, true);
    const hScale = Math.min(NATURAL_SCALE, g.ch / size.h);
    const scale = fitScale(lastW, g.ch, size.w, size.h, NATURAL_SCALE);
    return scale >= INLINE_MIN_SCALE && size.w * hScale <= lastW + 0.5;
  }

  // Place a split wrapped inline formula with one cover per non-empty row piece (and blanks for
  // any delimiter-only pieces). Returns false when any piece fails `INLINE_MIN_SCALE`.
  function layoutSplit(d, entries, match, g) {
    const planned = [];
    for (const entry of entries) {
      if (!entry.piece) {
        planned.push({ seg: entry.seg, piece: null, w: 0, scale: 0 });
        continue;
      }
      const size = entry.piece.size ?? sizes.get(entry.piece.key) ?? { w: 0, h: 0 };
      entry.piece.size = size;
      const w = inlineBoxWidth(entry.seg, size, g, true);
      const scale = fitScale(w, g.ch, size.w, size.h, NATURAL_SCALE);
      if (scale < INLINE_MIN_SCALE) return false;
      planned.push({ seg: entry.seg, piece: entry.piece, w, scale });
    }
    const covers = [];
    const pieces = [];
    const blankSegs = [];
    for (const item of planned) {
      if (item.piece) {
        placeInlineCover(item.piece.cover, item.piece.body, item.seg, item.w, item.scale, g);
        covers.push(item.piece.cover);
        pieces.push(item.piece);
      } else {
        blankSegs.push(item.seg);
      }
    }
    d.blanks ??= [];
    while (d.blanks.length > blankSegs.length) d.blanks.pop().remove();
    blankSegs.forEach((seg, i) => {
      if (!d.blanks[i]) {
        d.blanks[i] = node('div', 'ws-math-inplace is-blank');
        layer.appendChild(d.blanks[i]);
      }
      placeBlank(d.blanks[i], seg, g);
    });
    d.cover = null;
    d.body = null;
    d.pieces = pieces;
    d.splitEntries = entries;
    d.nodes = [...covers, ...d.blanks];
    d.rows = rowsOf(match.segments.map((s) => s.row), g.textAt);
    d.rects = segmentRects(match.segments, g.cw, g.ch);
    return true;
  }

  // Place a typeset formula for this match; false when it does not fit at its minimum scale. An
  // inline formula sits centred in its row piece when flanked by text on both sides, otherwise
  // left-aligned (a wrapped one split per row when possible, or on one host with others blanked);
  // a display formula covers its area, whose rows are its own, out to the right edge, at its
  // natural size when it fits, and centred on the text axis, moved only as far as it needs to stay
  // inside (never left of its own column). Never reads layout: `d.size` was populated in the single
  // read pass before layout writes begin.
  function layoutRendered(d, match, plan, g, forcedHost = null) {
    if (!d.size) d.size = sizes.get(d.key) ?? { w: 0, h: 0 };
    const segs = match.segments;
    const display = plan === 'render-display';
    const { cw, ch, textAt } = g;
    let host = forcedHost ?? segs[0];
    let x;
    let y;
    let w;
    let h;
    let rows;
    if (display) {
      const area = displayArea(match, g.covered, textAt);
      let { top, bottom } = area;
      const col0 = Math.min(...segs.map((s) => s.col0));
      if (d.size.h * NATURAL_SCALE > (bottom - top + 1) * ch) {
        // Taller than its rows at its natural size: borrow the blank row above and below.
        if (area.above) top -= 1;
        if (area.below) bottom += 1;
      }
      [x, y, w, h] = [col0 * cw, top * ch, Math.max(1, term.cols - col0) * cw, (bottom - top + 1) * ch];
      rows = rowRange(top, bottom);
    } else {
      if (!forcedHost) {
        const allowFree = plan === 'render-wrapped';
        host = segs.reduce((a, b) => (inlineBoxWidth(b, d.size, g, allowFree) > inlineBoxWidth(a, d.size, g, allowFree) ? b : a));
      }
      w = inlineBoxWidth(host, d.size, g, plan === 'render-wrapped');
      [x, y, h] = [host.col0 * cw, host.row * ch, ch];
      rows = segs.map((s) => s.row);
    }
    const scale = fitScale(w, h, d.size.w, d.size.h, NATURAL_SCALE);
    if (scale < (display ? DISPLAY_MIN_SCALE : INLINE_MIN_SCALE)) return false;
    if (display) {
      const colors = colorsAt(host.row, host.col0, g.theme);
      place(d.cover, x, y, w, h);
      setStyle(d.cover, 'background', colors.bg);
      setStyle(d.cover, 'color', colors.fg);
      const half = (d.size.w * scale) / 2;
      const centre = g.axis === null ? w / 2 : g.axis * cw - x;
      setStyle(d.body, 'left', `${Math.min(Math.max(centre, half), w - half)}px`);
      setStyle(d.body, 'transformOrigin', 'center');
      setStyle(d.body, 'transform', `translate(-50%, -50%) scale(${scale})`);
      setStyle(d.cover, 'visibility', '');
    } else {
      placeInlineCover(d.cover, d.body, host, w, scale, g);
    }
    const others = display ? [] : segs.filter((s) => s !== host);
    while (d.blanks.length > others.length) d.blanks.pop().remove();
    others.forEach((s, i) => {
      if (!d.blanks[i]) {
        d.blanks[i] = node('div', 'ws-math-inplace is-blank');
        layer.appendChild(d.blanks[i]);
      }
      placeBlank(d.blanks[i], s, g);
    });
    d.pieces = null;
    d.splitEntries = null;
    d.nodes = [d.cover, ...d.blanks];
    d.rows = rowsOf(rows, textAt);
    d.rects = display ? [{ x0: x, y0: y, x1: x + w, y1: y + h }] : segmentRects(segs, cw, ch);
    return true;
  }

  // Underline the located cells (a formula that does not fit, or is not typeset yet).
  function layoutMarks(d, match, g) {
    const segs = match.segments;
    d.marks ??= [];
    while (d.marks.length > segs.length) d.marks.pop().remove();
    segs.forEach((s, i) => {
      if (!d.marks[i]) {
        d.marks[i] = node('div', 'ws-math-mark');
        layer.appendChild(d.marks[i]);
      }
      place(d.marks[i], s.col0 * g.cw, s.row * g.ch, (s.col1 - s.col0 + 1) * g.cw, g.ch);
      setStyle(d.marks[i], 'visibility', '');
    });
    d.nodes = d.marks.slice();
    d.rows = rowsOf(segs.map((s) => s.row), g.textAt);
    d.rects = segmentRects(segs, g.cw, g.ch);
  }

  const identOf = (match) => `${match.item.display ? 'D' : 'I'}|${match.item.source}`;
  const shapeOf = (match) => match.segments.map((s) => `${s.row - match.segments[0].row}:${s.col1 - s.col0}`).join(',');
  const firstRow = (d) => Math.min(...d.rows.keys());

  // A drawing the locator did not find again (its message's prose scrolled away, or part of the
  // block did) stays while every one of its rows still on screen holds the text it covered.
  function stillThere(d, textAt) {
    const rows = term.rows ?? 0;
    let seen = 0;
    for (const [r, text] of d.rows) {
      if (r < 0 || r >= rows) continue;
      if (textAt(r) !== text) return false;
      if (text.trim()) seen += 1;
    }
    return seen > 0;
  }

  function paint(matches, index) {
    const rect = screenEl.getBoundingClientRect();
    screenRect = rect;
    const cw = rect.width / term.cols;
    const ch = rect.height / term.rows;
    if (!(cw > 0) || !(ch > 0)) return;
    const fontPx = Number(term?.options?.fontSize) || 12;
    const geo = `${cw}|${ch}|${fontPx}|${term.cols}x${term.rows}`;
    if (geo !== geometryKey) {
      clearDrawn();
      geometryKey = geo;
    }
    cell = { cw, ch };
    const rowCount = term.rows ?? 0;
    const rowCache = new Array(rowCount);
    const textAt = (r) => (r >= 0 && r < rowCount ? (rowCache[r] ??= rowText(r)) : '');
    // Rows display formulas cover hold raw TeX, not text that sets the axis.
    const covered = new Set();
    for (const match of matches) {
      if (planMatch(match) !== 'render-display') continue;
      for (let r = match.segments[0].row; r <= match.segments[match.segments.length - 1].row; r++) covered.add(r);
    }
    const inks = new Map();
    updateAxis(covered, (r) => {
      if (!inks.has(r)) inks.set(r, inkFromIndex(index, r));
      return inks.get(r);
    }, textAt);
    const g = { cw, ch, fontPx, theme: themeColors(), axis: axis.value, covered, textAt, index };
    const pool = new Map();
    for (const d of drawn.values()) {
      const list = pool.get(d.ident) ?? [];
      list.push(d);
      pool.set(d.ident, list);
    }

    // Pass 1 (Write-Build): match existing drawings, attach new/pooled covers hidden, and clear
    // transforms on drawings whose font-size cache was invalidated — zero layout reads here.
    const work = [];
    const measureTargets = [];
    for (const match of matches) {
      const plan = planMatch(match);
      const ident = identOf(match);
      const shape = shapeOf(match);
      const list = pool.get(ident) ?? [];
      let best = -1;
      for (let i = 0; i < list.length; i++) {
        if (best < 0 || Math.abs(firstRow(list[i]) - match.segments[0].row) < Math.abs(firstRow(list[best]) - match.segments[0].row)) best = i;
      }
      const reuse = best >= 0 ? list.splice(best, 1)[0] : null;
      const same = reuse && reuse.plan === plan && (plan === 'render-display' || reuse.shape === shape);
      let d = same ? reuse : null;
      if (reuse && !same) dropNodes(reuse, true);
      let built = null;
      let splitEntries = null;
      if (plan !== 'mark') {
        if (d?.pieces?.length) {
          if (!d.pieces.every((p) => sizes.get(p.key))) {
            // Font load invalidated cached piece metrics: rebuild via pool so whole-vs-split re-evaluates.
            const keepId = d.id;
            dropNodes(d, true);
            d = keepId ? { id: keepId } : null;
          }
        }
        if (d?.cover) {
          if (!sizes.get(d.key)) {
            d.body.style.transform = '';
            measureTargets.push(d);
          }
        } else if (!d?.pieces?.length && !d?.noFit) {
          built = prepareRendered(match, plan, fontPx);
          if (built && !built.size) measureTargets.push(built);
          if (plan === 'render-wrapped' && !(built?.size && fitsWholeOnLast(built.size, match.segments, g))) {
            const spec = splitWrappedTex(index, match);
            if (spec) {
              const builtPieces = [];
              let ok = true;
              for (const s of spec) {
                if (!s.tex) {
                  builtPieces.push({ seg: s.seg, tex: '', piece: null });
                  continue;
                }
                const piece = prepareCover(s.tex, false, fontPx);
                if (!piece) {
                  ok = false;
                  break;
                }
                if (!piece.size) measureTargets.push(piece);
                builtPieces.push({ seg: s.seg, tex: s.tex, piece });
              }
              if (ok) splitEntries = builtPieces;
              else for (const bp of builtPieces) dropPiece(bp.piece, true);
            }
          }
        }
      } else if (d?.cover || d?.pieces?.length) {
        dropNodes(d, true);
        d = null;
      }
      work.push({ match, plan, ident, shape, d, built, splitEntries });
    }

    // Pass 2 (Single Read): measure every uncached body together so the browser runs one layout
    // instead of one layout per formula.
    for (const target of measureTargets) {
      let size = sizes.get(target.key);
      if (!size) {
        const r = target.body.getBoundingClientRect();
        size = { w: r.width, h: r.height };
        if (size.w > 0 && size.h > 0) remember(sizes, target.key, size);
      }
      target.size = size;
    }

    // Pass 3 (Write-Layout): position every cover/mark using only cached sizes (zero layout reads).
    const fresh = [];
    for (const item of work) {
      const { match, plan, ident, shape } = item;
      let d = item.d;
      let done = false;
      const dropSplit = (recycle) => {
        for (const e of item.splitEntries ?? []) dropPiece(e.piece, recycle);
      };
      if (plan !== 'mark') {
        if (d?.pieces?.length && d.splitEntries) {
          const synced = d.splitEntries.map((e, i) => ({ ...e, seg: match.segments[i] ?? e.seg }));
          if (layoutSplit(d, synced, match, g)) done = true;
          else {
            dropNodes(d, false);
            d = { noFit: true };
          }
        } else if (d?.cover) {
          if (layoutRendered(d, match, plan, g)) done = true;
          else {
            dropNodes(d, false);
            d = { noFit: true };
          }
        } else if (item.built || item.splitEntries) {
          const wholeSize = item.built ? (item.built.size ?? sizes.get(item.built.key)) : null;
          const preferWholeLast = plan === 'render-wrapped' && item.built && fitsWholeOnLast(wholeSize, match.segments, g);
          if (preferWholeLast) {
            dropSplit(true);
            if (layoutRendered(item.built, match, plan, g, match.segments[match.segments.length - 1])) {
              if (d) dropNodes(d, false);
              d = Object.assign(item.built, { id: d?.id });
              done = true;
            }
          }
          if (!done && item.splitEntries) {
            const target = { id: d?.id, blanks: [] };
            if (layoutSplit(target, item.splitEntries, match, g)) {
              if (item.built) dropNodes(item.built, true);
              if (d) dropNodes(d, false);
              d = target;
              done = true;
            } else {
              dropSplit(true);
            }
          }
          if (!done && item.built) {
            if (layoutRendered(item.built, match, plan, g)) {
              if (d) dropNodes(d, false);
              d = Object.assign(item.built, { id: d?.id });
              done = true;
            } else {
              dropNodes(item.built, false);
              d = Object.assign(d ?? {}, { noFit: true });
            }
          }
          if (!done && !item.built) {
            d = Object.assign(d ?? {}, { noFit: true });
          }
        }
      }
      if (!done) {
        d ??= {};
        layoutMarks(d, match, g);
      }
      Object.assign(d, { ident, plan, shape, match, stale: false });
      fresh.push(d);
    }
    for (const list of pool.values()) {
      for (const d of list) {
        if (!d.stale && stillThere(d, textAt)) fresh.push(d);
        else dropNodes(d, true);
      }
    }
    // Ids follow the formula, not the drawing: a rebuild (new fonts, the typesetter arriving) keeps
    // them, so an open hover card survives it.
    const next = new Map(fresh.filter((d) => d.id).map((d) => [d.id, d]));
    for (const d of fresh) {
      if (d.id) continue;
      let k = 0;
      while (next.has(`${d.ident}#${k}`)) k += 1;
      d.id = `${d.ident}#${k}`;
      next.set(d.id, d);
    }
    drawn = next;
    if (hoverId && !drawn.has(hoverId)) hideCard();
  }

  // Something on screen still owns the cells: a press that may become a selection, a selection, a
  // resize redraw in flight. A touch swipe is scrolling: re-anchoring goes on under it.
  function blocked() {
    return (press && !(press.touch && press.moved)) || selecting || heldUntil > now();
  }

  async function run() {
    if (disposed) return;
    if (running) {
      rerun = true;
      return;
    }
    if (hidden()) {
      waitingVisible = true; // a background tab neither polls the transcript nor paints
      return;
    }
    const wait = heldUntil - now();
    if (wait > 0) {
      schedule(wait);
      return;
    }
    if (blocked() || term?.modes?.synchronizedOutputMode === true) return;
    const extractor = getExtractor?.();
    if (!extractor || !ensureLayer()) return;
    pendingSince = 0;
    running = true;
    try {
      await refreshSource();
      if (disposed) return;
      // A press, selection or resize may have started while the transcript was being fetched.
      if (blocked()) {
        if (!press && !selecting) schedule(Math.max(0, heldUntil - now()));
        return;
      }
      const buffer = term.buffer?.active;
      const index = screenIndex(buffer, term.rows, term.cols);
      paint(locateFormulas(index, source.messages, extractor), index);
      setHeld(false);
    } finally {
      running = false;
      if (rerun) {
        rerun = false;
        schedule(SETTLE_MS);
      }
    }
  }

  // How far a drawing's rows moved: the smallest shift (rows) under which every row it covered that
  // is still on screen shows the same text again, with at least one non-blank row among them; null
  // when no shift explains the screen. `where` maps a row text to the rows that show it now.
  function shiftOf(d, textAt, where, rows, allowZero) {
    const candidates = new Set();
    for (const [r, text] of d.rows) {
      if (!text.trim()) continue;
      for (const at of where().get(text) ?? []) candidates.add(at - r);
    }
    let best = null;
    for (const k of candidates) {
      if ((k === 0 && !allowZero) || (best !== null && Math.abs(k) >= Math.abs(best))) continue;
      let seen = 0;
      let fits = true;
      for (const [r, text] of d.rows) {
        const at = r + k;
        if (at < 0 || at >= rows) continue;
        if (textAt(at) !== text) {
          fits = false;
          break;
        }
        if (text.trim()) seen += 1;
      }
      if (fits && seen) best = k;
    }
    return best;
  }

  function shiftDrawing(d, k) {
    const dy = k * cell.ch;
    for (const n of d.nodes) {
      const b = boxes.get(n);
      if (!b) continue;
      b.y += dy;
      n.style.transform = `translate3d(${b.x}px, ${b.y}px, 0)`;
    }
    d.rows = new Map([...d.rows].map(([r, text]) => [r + k, text]));
    d.rects = d.rects.map((b) => ({ ...b, y0: b.y0 + dy, y1: b.y1 + dy }));
    d.match = { ...d.match, segments: d.match.segments.map((s) => ({ ...s, row: s.row + k })) };
  }

  // A repaint that changes the text under a drawn formula: when the same text shows up some rows
  // away (Claude Code or tmux scrolled), the drawing moves with it in the same frame; otherwise it
  // hides until the next re-anchor. A hidden drawing whose text comes back (a frame drawn in two
  // writes) shows again. Cursor blinks and selection repaints leave the text alone and keep it.
  function onRender(range) {
    if (disposed || !drawn.size) return;
    const rows = term.rows ?? 0;
    const start = Number.isInteger(range?.start) ? range.start : 0;
    const end = Number.isInteger(range?.end) ? range.end : rows - 1;
    const textCache = new Array(rows);
    const textAt = (r) => (textCache[r] ??= rowText(r));
    let index = null;
    const where = () => {
      if (index) return index;
      index = new Map();
      for (let r = 0; r < rows; r++) {
        const t = textAt(r);
        const list = index.get(t) ?? [];
        list.push(r);
        index.set(t, list);
      }
      return index;
    };
    let changed = false;
    for (const [id, d] of drawn) {
      let touched = d.stale;
      for (const [row, text] of d.rows) {
        if (touched) break;
        if (row >= start && row <= end && row >= 0 && row < rows && textAt(row) !== text) touched = true;
      }
      if (!touched) continue;
      changed = true;
      const k = shiftOf(d, textAt, where, rows, d.stale);
      if (k !== null) {
        if (k) shiftDrawing(d, k);
        if (d.stale) for (const n of d.nodes) setStyle(n, 'visibility', '');
        d.stale = false;
        continue;
      }
      if (d.stale) continue;
      d.stale = true;
      for (const n of d.nodes) setStyle(n, 'visibility', 'hidden');
      if (hoverId === id) hideCard();
    }
    if (changed) onActivity();
  }

  // --- hover card -------------------------------------------------------------------------------
  function keepCard() {
    clearTimer(hideTimer);
    hideTimer = null;
  }

  function hideCardSoon() {
    if (hideTimer) return;
    hideTimer = setTimer(() => { hideTimer = null; hideCard(); }, CARD_HIDE_MS);
  }

  function hideCard() {
    clearTimer(hoverTimer);
    hoverTimer = null;
    keepCard();
    hoverId = null;
    card?.remove?.();
    card = null;
  }

  function hitTest(clientX, clientY) {
    if (!screenEl || !layer || layer.classList?.contains?.('is-held')) return null;
    const r = getScreenRect();
    if (!r) return null;
    const x = clientX - r.left;
    const y = clientY - r.top;
    for (const [id, entry] of drawn) {
      if (entry.stale) continue;
      if (entry.rects.some((b) => x >= b.x0 && x < b.x1 && y >= b.y0 && y < b.y1)) return { id, entry };
    }
    return null;
  }

  function showCard(id, entry) {
    hideCard();
    hoverId = id;
    const { item } = entry.match;
    card = node('div', 'ws-math-pop');
    card.setAttribute('role', 'tooltip');
    const cardKey = `C|${item.display ? 'D' : 'I'}|${CARD_FONT_PX}|${item.tex}`;
    const view = typesetBody(cardKey, item.tex, item.display, CARD_FONT_PX, 'ws-math-pop-render') ?? (() => {
      const fallback = node('div', 'ws-math-pop-render');
      fallback.style.fontSize = `${CARD_FONT_PX}px`;
      fallback.textContent = item.source;
      return fallback;
    })();
    const copyBtn = node('button', 'ws-math-pop-copy');
    copyBtn.setAttribute('type', 'button');
    copyBtn.textContent = STRINGS.copy;
    // Keep keyboard focus in the terminal: the button acts on click without taking focus.
    copyBtn.addEventListener('mousedown', (e) => e.preventDefault());
    copyBtn.addEventListener('click', async () => {
      try {
        await copy(item.source);
        copyBtn.textContent = STRINGS.copied;
      } catch {
        copyBtn.textContent = STRINGS.copyFailed;
      }
    });
    card.append(view, copyBtn);
    card.addEventListener('mouseenter', keepCard);
    card.addEventListener('mouseleave', (e) => {
      if (term?.element?.contains?.(e.relatedTarget)) hideCardSoon();
      else hideCard();
    });
    doc.body.appendChild(card);
    // Touch the formula's rows (no gap to cross) and stay inside the viewport.
    const r = getScreenRect();
    const last = entry.rects[entry.rects.length - 1];
    const first = entry.rects[0];
    const viewW = win?.innerWidth ?? 0;
    const viewH = win?.innerHeight ?? 0;
    const size = card.getBoundingClientRect();
    const below = r.top + last.y1;
    const top = below + size.height <= viewH ? below : Math.max(4, r.top + first.y0 - size.height);
    const left = Math.max(4, Math.min(r.left + first.x0, viewW - size.width - 4));
    card.style.left = `${left}px`;
    card.style.top = `${top}px`;
  }

  function onMouseMove(e) {
    if (!fine()) return;
    const hit = hitTest(e.clientX, e.clientY);
    if (!hit) {
      clearTimer(hoverTimer);
      hoverTimer = null;
      if (card && !card.contains(e.target)) hideCardSoon();
      return;
    }
    keepCard();
    if (hit.id === hoverId) return;
    clearTimer(hoverTimer);
    hoverTimer = setTimer(() => {
      hoverTimer = null;
      const again = drawn.get(hit.id);
      if (again && !again.stale) showCard(hit.id, again);
    }, HOVER_MS);
  }

  function onMouseLeave(e) {
    if (card && card.contains(e.relatedTarget)) return;
    hideCard();
  }

  // --- presses and selections -------------------------------------------------------------------
  // A primary press hides nothing yet: a mouse drag past DRAG_PX or a touch held still for
  // LONG_PRESS_MS starts a tmux, Claude or xterm selection, and only then does the layer get out of
  // the way. A touch swipe scrolls, and the drawings move with the text.
  function onPointerDown(e) {
    if (Number.isInteger(e?.button) && e.button !== 0) return; // a right click opens a menu
    clearTimer(press?.timer);
    press = { at: now(), x: e?.clientX ?? 0, y: e?.clientY ?? 0, touch: e?.pointerType === 'touch', moved: false, timer: null };
    selecting = false;
    hideCard();
    if (press.touch) {
      const p = press;
      p.timer = setTimer(() => { if (press === p && !p.moved) setHeld(true); }, LONG_PRESS_MS);
    }
  }

  function onPointerMove(e) {
    if (!press || press.moved) return;
    if (Math.abs((e?.clientX ?? 0) - press.x) <= DRAG_PX && Math.abs((e?.clientY ?? 0) - press.y) <= DRAG_PX) return;
    press.moved = true;
    if (!press.touch) setHeld(true); // a mouse drag selects
  }

  // A mouse drag or double click, or a touch long press, leaves a selection on screen; a touch
  // swipe only scrolls. The layer stays away from a selection until the next plain click or key.
  function onPointerUp(e) {
    if (!press) return;
    const p = press;
    press = null;
    clearTimer(p.timer);
    selecting = p.touch
      ? !p.moved && now() - p.at >= LONG_PRESS_MS
      : p.moved || (e?.detail ?? 0) >= 2;
    if (selecting) setHeld(true);
    else schedule(RELEASE_MS);
  }

  // The button went up where we cannot see it (blur, a context menu, a hidden page).
  function releasePress() {
    if (!press) return;
    clearTimer(press.timer);
    press = null;
    schedule(RELEASE_MS);
  }

  function endSelection() {
    if (!selecting) return;
    selecting = false;
    schedule(RELEASE_MS);
  }

  function onSelectionChange() {
    if (term?.hasSelection?.()) {
      selecting = true;
      setHeld(true);
      hideCard();
    } else {
      endSelection();
    }
  }

  function onVisibility() {
    invalidateRect();
    if (hidden()) {
      releasePress();
      hideCard();
      return;
    }
    if (waitingVisible) {
      waitingVisible = false;
      onActivity();
    }
  }

  function listen(target, type, fn, opts) {
    if (!target?.addEventListener) return;
    target.addEventListener(type, fn, opts);
    disposers.push(() => target.removeEventListener(type, fn, opts));
  }

  function subscribe(event, fn) {
    if (typeof event !== 'function') return;
    try {
      const sub = event.call(term, fn);
      if (sub?.dispose) disposers.push(() => sub.dispose());
    } catch {}
  }

  subscribe(term?.onWriteParsed, onActivity);
  subscribe(term?.onScroll, onActivity);
  subscribe(term?.onResize, onResize);
  subscribe(term?.onRender, onRender);
  subscribe(term?.onSelectionChange, onSelectionChange);
  subscribe(term?.onKey, endSelection);
  listen(term?.element, 'mousemove', onMouseMove, { passive: true });
  listen(term?.element, 'mouseleave', onMouseLeave, { passive: true });
  listen(term?.element, 'pointerdown', onPointerDown, { passive: true, capture: true });
  listen(term?.element, 'contextmenu', releasePress, { passive: true });
  listen(doc, 'pointermove', onPointerMove, { passive: true, capture: true });
  listen(doc, 'pointerup', onPointerUp, { passive: true, capture: true });
  listen(doc, 'pointercancel', releasePress, { passive: true, capture: true });
  listen(doc, 'visibilitychange', onVisibility);
  listen(win, 'blur', releasePress);
  listen(win, 'resize', invalidateRect, { passive: true });
  listen(win, 'scroll', invalidateRect, { passive: true, capture: true });
  // KaTeX fonts load on first use, so the first fit is measured in a fallback face: measure again,
  // on the drawings already there (ignoring unrelated terminal font slices such as CJK ranges).
  listen(doc?.fonts, 'loadingdone', (event) => {
    const faces = event?.fontfaces;
    if (Array.isArray(faces) && faces.length > 0 && !faces.some((f) => /^['"]?KaTeX_/i.test(String(f?.family ?? '')))) {
      return;
    }
    sizes.clear();
    for (const d of drawn.values()) d.noFit = false; // what did not fit in the fallback face may now
    schedule(SETTLE_MS);
  });
  onActivity();

  return {
    /** Ask the transcript again and re-anchor now (e.g. once the typesetter has loaded). */
    refresh() {
      forceFetch = true;
      schedule(0);
    },
    get matches() { return [...drawn.values()].map((e) => e.match); },
    dispose() {
      if (disposed) return;
      disposed = true;
      clearTimer(settleTimer);
      clearTimer(trailTimer);
      clearTimer(retryTimer);
      hideCard();
      for (const off of disposers.splice(0)) {
        try { off(); } catch {}
      }
      layer?.remove?.();
      layer = null;
      screenRect = null;
      drawn = new Map();
      clearPool();
    },
  };
}
