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
import { isScreenFiller } from './math-source.js';
import { screenIndex, locateFormulas, splitWrappedTex } from './math-locate.js';
import {
  classifyRows, detectScrollDelta, inlineWasteCols, matchNeedsReflow, planReflowBands,
  buildBandDOM, fitBandVertically, rowLinksSignature, ROW_WASTE_COLS,
} from './math-reflow.js';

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
const CACHE_MAX = 1200; // typeset templates + natural sizes across all open windows
const POOL_MAX = 120; // detached covers kept ready for scroll-back / tmux window switches
const OVERSCAN_MAX = 120; // off-screen rendered blocks/covers kept across scrolls & window switches
const SESSIONS_MAX = 16; // preloaded open tmux windows cached concurrently
const PRELOAD_MIN_MS = 15000; // minimum interval between routine background multi-window preloads
const PREWARM_NEIGHBORS = 3; // neighboring assistant messages pre-typeset in idle time
const PREWARM_WINDOW_TAIL = 6; // tail messages pre-parsed & pre-typeset per inactive open window
const PREWARM_SLICE_BATCH = 8; // max uncached formulas pre-typeset per idle slice
const PREWARM_SLICE_MS = 8; // max main-thread budget (ms) per idle prewarm slice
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
  fetchAllSources = null,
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
  let preloadTimer = null;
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
  let preloading = false;
  let lastPreload = -Infinity;
  let pendingWindowSid = null;
  let sourceEpoch = 0;
  let source = { sid: '', stamp: '', messages: [], partial: false };
  const sessions = new Map(); // sid -> { sid, stamp, messages, partial, windowIndex }
  const windowSid = new Map(); // tmux window index -> sid
  // id -> { ident, plan, shape, match, nodes, cover?, body?, size?, blanks?, marks?, rects,
  //        rows (row -> text it covers), stale, noFit? }
  let drawn = new Map();
  const overscan = new Map(); // `${sid}\u0003${key}` -> entry, preserved across scrolls & window switches
  let virtualTop = 0; // cumulative virtual row of screen row 0 across scrolls
  let lastScreen = { rows: [], endRow: 0 };
  let liveEndRow = 0;
  let scrollRaf = null;
  let prewarmTimer = null;
  let prewarmQueue = [];
  let prewarmFontPx = 0;
  const warmedMsgs = new Set(); // message texts already parsed & typeset at prewarmFontPx
  let lastMatchedMsgs = new Set();
  let geometryKey = '';
  let cell = { cw: 0, ch: 0 }; // the cell size of the last paint, for moving drawings between paints
  let screenRect = null; // cached bounding rect of screenEl; invalidated on resize/scroll/visibility
  const axisBySid = new Map(); // sid -> { sid, cols, rows, sum, ink, value }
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
  let linkCursorActive = false;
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

  function clearOverscan(recycle = false) {
    for (const entry of overscan.values()) dropNodes(entry, recycle && !entry.isReflow);
    overscan.clear();
  }

  function cancelPrewarm() {
    if (!prewarmTimer) return;
    if (prewarmTimer.idle) win?.cancelIdleCallback?.(prewarmTimer.id);
    else clearTimer(prewarmTimer.id);
    prewarmTimer = null;
  }

  function cancelAsyncVisuals() {
    if (scrollRaf !== null) {
      win?.cancelAnimationFrame?.(scrollRaf);
      scrollRaf = null;
    }
    if (preloadTimer !== null) {
      if (preloadTimer.idle) win?.cancelIdleCallback?.(preloadTimer.id);
      else clearTimer(preloadTimer.id);
      preloadTimer = null;
    }
    cancelPrewarm();
  }

  function rememberSession(sid, entry) {
    if (!sid) return entry;
    sessions.delete(sid);
    if (sessions.size >= SESSIONS_MAX) {
      const oldestSid = sessions.keys().next().value;
      if (oldestSid && oldestSid !== (source.sid ?? '')) {
        sessions.delete(oldestSid);
        axisBySid.delete(oldestSid);
      }
    }
    sessions.set(sid, entry);
    return entry;
  }

  function parkAllDrawnToOverscan(sid) {
    if (!drawn.size) return;
    const ownerSid = sid ?? source.sid ?? '';
    for (const d of drawn.values()) {
      if (d.fontStale || d.noFit) {
        dropNodes(d, !d.isReflow);
        continue;
      }
      if (!d.isReflow && !d.cover && !d.pieces?.length) {
        dropNodes(d, false);
        continue;
      }
      parkOverscan(d, null, ownerSid);
    }
    drawn = new Map();
    hideCard();
  }

  function switchActiveSession(nextEntry, { parkCurrent = true } = {}) {
    const prevSid = source.sid ?? '';
    const nextSid = nextEntry?.sid ?? '';
    if (parkCurrent && prevSid !== nextSid && drawn.size) {
      parkAllDrawnToOverscan(prevSid);
    }
    sourceEpoch += 1;
    source = nextEntry ?? { sid: '', stamp: '', messages: [], partial: false };
    virtualTop = 0;
    lastScreen = { rows: [], endRow: 0 };
    lastMatchedMsgs = new Set();
    if (pendingWindowSid && pendingWindowSid === nextSid) pendingWindowSid = null;
    if (nextSid && axisBySid.has(nextSid) && axisBySid.get(nextSid).cols === term.cols) {
      axis = axisBySid.get(nextSid);
    }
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
    clearOverscan(false);
    clearPool();
    virtualTop = 0;
    lastScreen = { rows: [], endRow: 0 };
    return layer;
  }

  function clearDrawn() {
    for (const entry of drawn.values()) for (const n of entry.nodes ?? []) n.remove();
    drawn = new Map();
    clearOverscan(false);
    clearPool();
    virtualTop = 0;
    lastScreen = { rows: [], endRow: 0 };
  }

  function syncLayerClip(endRow, ch) {
    liveEndRow = endRow;
    if (!layer) return;
    const rows = term.rows ?? 0;
    if (endRow > 0 && endRow < rows && ch > 0) {
      setStyle(layer, 'bottom', 'auto');
      setStyle(layer, 'height', `${endRow * ch}px`);
    } else {
      setStyle(layer, 'bottom', '');
      setStyle(layer, 'height', '');
    }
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
    cancelAsyncVisuals();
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
    const epoch = sourceEpoch;
    const reqSince = source.partial ? '' : source.stamp;
    try {
      reply = await fetchSources(reqSince);
    } catch {
      reply = null;
    }
    if (disposed || epoch !== sourceEpoch) return;
    if (!reply || typeof reply !== 'object') {
      retryLater();
      return;
    }
    failures = 0;
    if (reply.session === false) {
      switchActiveSession({ sid: '', stamp: '', messages: [], partial: false }, { parkCurrent: Boolean(source.sid) });
    } else if (!reply.unchanged && Array.isArray(reply.messages)) {
      const nextSid = typeof reply.sid === 'string' ? reply.sid : '';
      const entry = rememberSession(nextSid, {
        sid: nextSid,
        stamp: typeof reply.stamp === 'string' ? reply.stamp : '',
        messages: reply.messages,
        partial: false,
        windowIndex: sessions.get(nextSid)?.windowIndex ?? null,
      });
      switchActiveSession(entry, { parkCurrent: nextSid !== (source.sid ?? '') });
    } else if (reply.unchanged && typeof reply.sid === 'string' && reply.sid && reply.sid !== (source.sid ?? '')) {
      const cached = sessions.get(reply.sid);
      if (cached) switchActiveSession(cached, { parkCurrent: true });
    }
  }

  async function preloadWindows({ force = false } = {}) {
    if (disposed || typeof fetchAllSources !== 'function' || preloading || hidden()) return;
    if (!force && now() - lastPreload < PRELOAD_MIN_MS) return;
    preloading = true;
    lastPreload = now();
    const epoch = sourceEpoch;
    const known = {};
    for (const [sid, entry] of sessions) {
      if (sid && entry.stamp) known[sid] = entry.stamp;
    }
    let reply = null;
    try {
      reply = await fetchAllSources(known);
    } catch {
      reply = null;
    } finally {
      preloading = false;
    }
    if (disposed || !reply || reply.ok === false || !Array.isArray(reply.windows)) return;
    const activeSids = new Set();
    if (source.sid) activeSids.add(source.sid);
    let updatedAny = false;
    windowSid.clear();
    for (const w of reply.windows) {
      const sid = typeof w?.sid === 'string' ? w.sid : '';
      if (!sid) continue;
      activeSids.add(sid);
      if (Number.isInteger(w.i) && w.i >= 0) windowSid.set(w.i, sid);
      const existing = sessions.get(sid);
      if (w.unchanged && existing) {
        existing.windowIndex = Number.isInteger(w.i) ? w.i : existing.windowIndex;
        continue;
      }
      if (!Array.isArray(w.messages)) continue;
      const nextStamp = typeof w.stamp === 'string' ? w.stamp : '';
      // Never downgrade a full transcript to a partial tail slice for the same stamp.
      if (existing && !existing.partial && w.partial && existing.stamp === nextStamp) {
        existing.windowIndex = Number.isInteger(w.i) ? w.i : existing.windowIndex;
        continue;
      }
      const entry = rememberSession(sid, {
        sid,
        stamp: nextStamp,
        messages: w.messages,
        partial: Boolean(w.partial),
        windowIndex: Number.isInteger(w.i) ? w.i : (existing?.windowIndex ?? null),
      });
      if (epoch === sourceEpoch && sid === (source.sid ?? '')) source = entry;
      updatedAny = true;
    }
    for (const sid of [...sessions.keys()]) {
      if (!activeSids.has(sid)) {
        sessions.delete(sid);
        axisBySid.delete(sid);
      }
    }
    if (updatedAny || sessions.size > 1) {
      schedulePrewarm(Number(term?.options?.fontSize) || 12);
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
    } catch (err) {
      if (err?.name === 'ParseError' || err?.katexParseError) remember(sizes, key, null);
      return null;
    }
    if (body.querySelector?.('.katex-error')) {
      remember(sizes, key, null);
      return null;
    }
    if (typeof body.cloneNode === 'function') remember(templates, key, body.cloneNode(true));
    return body;
  }

  // Off-screen rows (above row 0 or past the input-box boundary `endRow`) count as blank: a block
  // scrolled to either edge keeps its size and runs behind the clip edge instead of shrinking.
  function rowBlank(row, textAt, endRow = term.rows ?? 0) {
    if (row < 0 || row >= endRow) return true;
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
    if (rule > 0 && rule === drawing && rule * 2 >= index.cols) {
      return { frame: true, titled: ink > 0 };
    }
    return ink ? { sum, ink } : null;
  }

  // Shared input-box boundary detector used by both paint() and onRender() so a standalone
  // Markdown `---` horizontal rule in conversation prose never clips formulas below it:
  //   1. When a `❯` prompt sits in the bottom INPUT_ROWS, take only the nearest frame directly
  //      above it (never scanning higher past the input box into Markdown rules).
  //   2. Otherwise, accept a paired bottom input box (`rTop < rBot` near the bottom edge) or a
  //      titled box frame (`──── title ─`), while ignoring bare lone Markdown rules.
  function detectInputBoxEnd(rows, infoAt) {
    const start = Math.max(0, rows - INPUT_ROWS);
    let promptRow = -1;
    const frames = [];
    let lastTitled = -1;
    for (let r = start; r < rows; r++) {
      const info = infoAt(r);
      if (!info) continue;
      if (info.prompt) promptRow = r;
      if (info.frame) {
        frames.push(r);
        if (info.titled) lastTitled = r;
      }
    }
    if (promptRow >= 0) {
      for (let r = promptRow - 1; r >= Math.max(start, promptRow - 5); r--) {
        if (infoAt(r)?.frame) return r;
      }
      return rows;
    }
    if (frames.length >= 2) {
      const bot = frames[frames.length - 1];
      const top = frames[frames.length - 2];
      if (bot >= rows - 4 && bot - top <= 6) return top;
    }
    if (lastTitled >= 0) return lastTitled;
    return rows;
  }

  // Where the conversation ends: at the input box top border, or the bottom of the screen.
  function contentEnd(inkOf, textAt) {
    const rows = term.rows ?? 0;
    return detectInputBoxEnd(rows, (r) => {
      const ink = inkOf(r);
      const t = textAt ? textAt(r) : '';
      return {
        frame: Boolean(ink?.frame),
        titled: Boolean(ink?.titled),
        prompt: /^\s*❯/.test(t),
      };
    });
  }

  // Fast text-only equivalent of contentEnd for onRender (avoids building screenIndex).
  function contentEndFromText(textAt, rows) {
    const cols = term.cols ?? 0;
    return detectInputBoxEnd(rows, (r) => {
      const t = textAt(r);
      let drawing = 0;
      let rule = 0;
      let nonDrawing = 0;
      for (let i = 0; i < t.length; i++) {
        const ch = t[i];
        if (/\s/.test(ch)) continue;
        if (isScreenFiller(ch)) {
          drawing += 1;
          if (ch === '─') rule += 1;
        } else {
          nonDrawing += 1;
        }
      }
      const frame = rule > 0 && rule === drawing && rule * 2 >= cols;
      return { frame, titled: frame && nonDrawing > 0, prompt: /^\s*❯/.test(t) };
    });
  }

  // The text axis every display formula is centred on: the horizontal centre of mass of all the
  // distinct text rows seen in this session at this width, each counted once however often it is
  // drawn, rows under display formulas (raw TeX) and the input box left out. It is one value for the
  // whole screen, and a streaming estimate over every screen seen, so scrolling does not move it; it
  // moves in half-column steps and only once the estimate is a whole column away.
  function updateAxis(covered, inkOf, textAt) {
    const sid = typeof source.sid === 'string' ? source.sid : '';
    const saved = sid ? axisBySid.get(sid) : null;
    if (saved && saved.cols === term.cols) {
      axis = saved;
    } else if (axis.sid !== sid || axis.cols !== term.cols) {
      axis = { sid, cols: term.cols, rows: new Map(), sum: 0, ink: 0, value: null };
      if (sid) {
        if (axisBySid.size >= SESSIONS_MAX) axisBySid.delete(axisBySid.keys().next().value);
        axisBySid.set(sid, axis);
      }
    }
    const end = contentEnd(inkOf, textAt);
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
  function displayArea(match, covered, textAt, endRow = term.rows ?? 0) {
    const top = match.segments[0].row;
    const bottom = match.segments[match.segments.length - 1].row;
    return {
      top, bottom,
      above: rowBlank(top - 1, textAt, endRow) && !covered.has(top - 2),
      below: rowBlank(bottom + 1, textAt, endRow) && !covered.has(bottom + 2),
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
      const area = displayArea(match, g.covered, textAt, g.endRow);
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
  const sigOfMatches = (list) => list.map(identOf).sort().join('\u0001');
  const shapeOf = (match) => match.segments.map((s) => `${s.row - match.segments[0].row}:${s.col1 - s.col0}`).join(',');
  const firstRow = (d) => Math.min(...d.rows.keys());

  // A drawing the locator did not find again (its message's prose scrolled away, or part of the
  // block did) stays while every one of its rows still on screen holds the text it covered.
  function stillThere(d, textAt, endRow = term.rows ?? 0) {
    let seen = 0;
    for (const [r, text] of d.rows) {
      if (r < 0 || r >= endRow) continue;
      if (textAt(r) !== text) return false;
      if (text.trim()) seen += 1;
    }
    return seen > 0;
  }

  // Verify whether a mounted reflow block can stay untouched (0 DOM churn), including while
  // partially scrolled past the top edge or the input-box boundary `endRow`. Verifies both row
  // text and link targets so same-label URI changes never reuse stale links.
  function reflowIntact(d, textAt, endRow, matches) {
    if (d.fontStale || d.stale) return null;
    let seenNonBlank = 0;
    let partial = false;
    for (const [r, txt] of d.rows) {
      if (r < 0 || r >= endRow) {
        partial = true;
        continue;
      }
      if (textAt(r) !== txt) return null;
      if (d.rowLinkSigs && rowLinksSignature(term, [r]) !== (d.rowLinkSigs.get(r) ?? '')) return null;
      if (txt.trim()) seenNonBlank += 1;
    }
    if (!seenNonBlank) return null;
    const matchedHere = [];
    for (const m of matches) {
      if (!m.segments.some((s) => d.rows.has(s.row))) continue;
      if (!m.segments.every((s) => d.rows.has(s.row))) return null;
      if (!d.matchIdents?.has(identOf(m))) return null;
      matchedHere.push(m);
    }
    if (!partial) {
      const sig = sigOfMatches(matchedHere);
      if (!matchedHere.length || sig !== d.matchSig) return null;
    }
    return matchedHere;
  }

  function overscanKeyOf(d) {
    if (d.isReflow && d.reflowKey) return `R|${d.reflowKey}`;
    return `C|${d.ident}\u0002${[...d.rows.values()].join('\n')}`;
  }

  function parkOverscan(d, syncedTop, sid = source.sid ?? '') {
    if (!d || d.fontStale || d.noFit) {
      if (d) dropNodes(d, !d.isReflow);
      return;
    }
    if (!d.isReflow && !d.cover && !d.pieces?.length) {
      dropNodes(d, false);
      return;
    }
    for (const n of d.nodes ?? []) {
      setStyle(n, 'visibility', '');
      n.remove();
    }
    d.stale = false;
    d.sid = sid;
    d.parkedAtTop = syncedTop;
    const key = `${sid}\u0003${overscanKeyOf(d)}`;
    const prev = overscan.get(key);
    if (prev && prev !== d) dropNodes(prev, !prev.isReflow);
    overscan.delete(key);
    if (overscan.size >= OVERSCAN_MAX) {
      const oldestKey = overscan.keys().next().value;
      const oldest = overscan.get(oldestKey);
      overscan.delete(oldestKey);
      if (oldest) dropNodes(oldest, !oldest.isReflow);
    }
    overscan.set(key, d);
  }

  function makeRowWhere(textAt, endRow) {
    let map = null;
    return () => {
      if (map) return map;
      map = new Map();
      for (let r = 0; r < endRow; r++) {
        const t = textAt(r);
        const list = map.get(t) ?? [];
        list.push(r);
        map.set(t, list);
      }
      return map;
    };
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
    const inkOf = (r) => {
      if (!inks.has(r)) inks.set(r, inkFromIndex(index, r));
      return inks.get(r);
    };
    const endRow = contentEnd(inkOf, textAt);
    syncLayerClip(endRow, ch);
    updateAxis(covered, inkOf, textAt);
    const snapRows = new Array(endRow);
    for (let r = 0; r < endRow; r++) snapRows[r] = textAt(r);
    syncDrawingsToScreen(textAt, snapRows, endRow, {
      hideMismatched: false,
      rangeStart: 0,
      rangeEnd: rowCount - 1,
      allowRestore: source.messages.length > 0,
    });
    const g = { cw, ch, fontPx, theme: themeColors(), axis: axis.value, covered, textAt, index, endRow };
    const pool = new Map();
    const reflowPool = new Map();
    for (const d of drawn.values()) {
      if (d.isReflow) {
        const list = reflowPool.get(d.reflowKey) ?? [];
        list.push(d);
        reflowPool.set(d.reflowKey, list);
      } else {
        const list = pool.get(d.ident) ?? [];
        list.push(d);
        pool.set(d.ident, list);
      }
    }

    // Fast path: reuse mounted reflow blocks whose visible rows still match verbatim (0 DOM churn),
    // including blocks partially scrolled past the top edge or `endRow`.
    const fresh = [];
    const claimedByReflow = new Set();
    const claimedRows = new Set();
    const liveReflows = [];
    for (const list of reflowPool.values()) {
      for (let i = list.length - 1; i >= 0; i--) {
        const d = list[i];
        const matchedHere = reflowIntact(d, textAt, endRow, matches);
        if (!matchedHere) continue;
        list.splice(i, 1);
        for (const m of matchedHere) claimedByReflow.add(m);
        for (const r of d.rows.keys()) if (r >= 0 && r < endRow) claimedRows.add(r);
        if (matchedHere.length) d.matches = matchedHere;
        d.stale = false;
        liveReflows.push(d);
      }
    }

    // Pass 1 (Write-Build): match existing drawings, attach new/pooled covers hidden, and clear
    // transforms on drawings whose font-size cache was invalidated — zero layout reads here.
    const work = [];
    const measureTargets = [];
    for (const match of matches) {
      if (claimedByReflow.has(match)) continue;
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

    // Elastic Reflow Pass (real layout engines only): upgrade non-table, link-free bands that hold
    // space-starved, wrapped, or high-void formulas so horizontal voids collapse and tall formulas
    // borrow vertical room from nearby blank rows.
    const probeEl = doc.createElement('div');
    const canReflow = typeof probeEl.getBoundingClientRect === 'function' && typeof probeEl.cloneNode === 'function';
    if (canReflow && work.length) {
      const triggerMatches = new Set();
      const hardFailMatches = new Set();
      const nonReflowDisplayRows = new Set();
      const rowWaste = new Map();
      const rowInlines = new Map();
      for (const item of work) {
        const { match, plan } = item;
        const disp = plan === 'render-display';
        const key = `${disp ? 'D' : 'I'}|${fontPx}|${match.item.tex}`;
        const sz = item.built?.size ?? item.d?.size ?? sizes.get(key);
        if (plan === 'render-display') {
          if (sz && sz.w > 0 && sz.h > 0) {
            const area = displayArea(match, covered, textAt, endRow);
            let { top, bottom } = area;
            if (sz.h * NATURAL_SCALE > (bottom - top + 1) * ch) {
              if (area.above) top -= 1;
              if (area.below) bottom += 1;
            }
            const col0 = Math.min(...match.segments.map((s) => s.col0));
            const dw = Math.max(1, term.cols - col0) * cw;
            const dh = (bottom - top + 1) * ch;
            const sc = fitScale(dw, dh, sz.w, sz.h, NATURAL_SCALE);
            if (sc < DISPLAY_MIN_SCALE) {
              triggerMatches.add(match);
              hardFailMatches.add(match);
            } else if (sc < 1) {
              // Readable but noticeably shrunk below 1x: try full-page blank borrowing to upgrade
              // to full \displaystyle without allowing \textstyle downgrade if no blanks exist.
              triggerMatches.add(match);
            } else {
              for (let r = top; r <= bottom; r++) nonReflowDisplayRows.add(r);
            }
          }
        } else if (plan === 'mark') {
          triggerMatches.add(match);
          hardFailMatches.add(match);
        } else if (matchNeedsReflow(match, sz, cw, ch, INLINE_MIN_SCALE, fitScale)) {
          triggerMatches.add(match);
          if (match.segments.length === 1 && sz) {
            const s = match.segments[0];
            if (fitScale((s.col1 - s.col0 + 1) * cw, ch, sz.w, sz.h, NATURAL_SCALE) < INLINE_MIN_SCALE) {
              hardFailMatches.add(match);
            }
          } else if (match.segments.length > 1 && !item.splitEntries) {
            hardFailMatches.add(match);
          }
        } else if (plan === 'render-inline' && sz) {
          const w = inlineWasteCols(match, sz, cw, ch, fitScale);
          if (w > 0) {
            const r = match.segments[0].row;
            rowWaste.set(r, (rowWaste.get(r) ?? 0) + w);
            const list = rowInlines.get(r) ?? [];
            list.push(match);
            rowInlines.set(r, list);
          }
        }
      }
      for (const [r, totalWaste] of rowWaste) {
        if (totalWaste >= ROW_WASTE_COLS) {
          for (const m of rowInlines.get(r) ?? []) triggerMatches.add(m);
        }
      }
      if (triggerMatches.size) {
        const metas = classifyRows(term, endRow, g.theme, colorsAt);
        const remainingMatches = work.map((it) => it.match);
        const planResult = planReflowBands(metas, remainingMatches, triggerMatches, term.cols, { hardFailMatches });
        const { bands, displayOwnedRows } = planResult;
        // Solve vertically needy bands (display / hard-failing formulas) before horizontal-void-only
        // inline bands so they get first pick of reachable blank rows across the whole page.
        bands.sort((a, b) => {
          const needA = (a.items.some((it) => it.kind === 'display') || a.matches.some((m) => hardFailMatches.has(m))) ? 0 : 1;
          const needB = (b.items.some((it) => it.kind === 'display') || b.matches.some((m) => hardFailMatches.has(m))) ? 0 : 1;
          return needA - needB || a.r0 - b.r0;
        });
        const reservedRows = new Set();
        const rebuildOwnership = () => {
          reservedRows.clear();
          claimedRows.clear();
          claimedByReflow.clear();
          for (const r of nonReflowDisplayRows) reservedRows.add(r);
          for (const lr of liveReflows) {
            for (const r of lr.rows.keys()) {
              if (r >= 0 && r < endRow) {
                reservedRows.add(r);
                claimedRows.add(r);
              }
            }
            for (const m of lr.matches ?? []) claimedByReflow.add(m);
          }
        };
        rebuildOwnership();
        const hasRealWidth = typeof probeEl.scrollWidth === 'number';
        const measureWidth = hasRealWidth
          ? (el) => Math.max(el.scrollWidth || 0, el.getBoundingClientRect().width || 0)
          : null;
        const maxBlockW = term.cols * cw;
        const renderMath = (tex, display, px) => {
          const k = `${display ? 'D' : 'I'}|${px}|${tex}`;
          const el = typesetBody(k, tex, display, px);
          if (!el) return null;
          el.className = display ? 'ws-math-disp-body' : 'ws-math-inline-katex';
          return el;
        };
        const commitFittedBand = (band, fitted) => {
          const { top, bottom, availH, built: doneBuilt } = fitted;
          const renderedMatches = doneBuilt.renderedMatches ?? doneBuilt.matchEls.map((e) => e.match);
          const rows = rowRange(top, bottom);
          if (!renderedMatches.length || rows.some((r) => reservedRows.has(r))) {
            doneBuilt.block.remove();
            return false;
          }
          const blockW = term.cols * cw;
          place(doneBuilt.block, 0, top * ch, blockW, availH);
          setStyle(doneBuilt.block, 'visibility', '');
          const matchSig = sigOfMatches(renderedMatches);
          const rowLinkSigs = new Map(rows.map((r) => [r, rowLinksSignature(term, [r])]));
          const linkSig = [...rowLinkSigs.values()].filter(Boolean).join('|');
          const reflowKey = `${rows.map(textAt).join('\n')}\u0002${matchSig}\u0002${linkSig}`;
          liveReflows.push({
            isReflow: true,
            ident: `R|${matchSig.slice(0, 64)}`,
            reflowKey,
            matchSig,
            rowLinkSigs,
            matchIdents: new Set(renderedMatches.map(identOf)),
            nodes: [doneBuilt.block],
            rows: rowsOf(rows, textAt),
            rects: [{ x0: 0, y0: top * ch, x1: blockW, y1: top * ch + availH }],
            matches: renderedMatches,
            matchEls: doneBuilt.matchEls,
            linkEls: doneBuilt.linkEls ?? [],
            stale: false,
            fontStale: false,
          });
          rebuildOwnership();
          return true;
        };

        const bandOverlapsReserved = (b) => {
          for (let r = b.r0; r <= b.r1; r++) if (reservedRows.has(r)) return true;
          return false;
        };

        const failedNeedy = [];
        for (const band of bands) {
          if (bandOverlapsReserved(band)) continue;
          const buildOpts = (b, extra) => buildBandDOM({
            doc, term, band: b, theme: g.theme, cw, ch, fontPx,
            readColors: colorsAt, renderMath, axisCol: g.axis, ...extra,
          });
          const hasHardFail = band.matches.some((m) => hardFailMatches.has(m));
          const allowCompact = hasHardFail || !band.items.some((it) => it.kind === 'display');
          const origItems = band.items.slice();
          const origMatches = band.matches.slice();
          const initial = buildOpts(band, {});
          if (!initial) continue;
          setStyle(initial.block, 'visibility', 'hidden');
          layer.appendChild(initial.block);
          const fitted = fitBandVertically({
            band,
            built: initial,
            layer,
            metas,
            ch,
            fontPx,
            claimedRows: reservedRows,
            measureHeight: (el) => el.getBoundingClientRect().height,
            measureWidth,
            maxWidth: maxBlockW,
            protectedRows: displayOwnedRows,
            rebuild: (b, opts) => buildOpts(b, opts),
            allowCompact,
          });
          if (fitted) {
            commitFittedBand(band, fitted);
          } else if (hasHardFail) {
            band.items = origItems;
            band.matches = origMatches;
            failedNeedy.push(band);
          }
        }

        // Page-region co-solve fallback: when a hard-failing band still could not fit because an
        // already-mounted liveReflow or standalone display formula in the SAME barrier-free page
        // region walled off reachable blank rows, retry with the full page region open so those
        // formulas co-layout smoothly inside one unified block instead of degrading to a mark.
        const coSolvedRows = new Set();
        for (const fb of failedNeedy) {
          if (fb.matches.some((m) => claimedByReflow.has(m))) continue;
          let alreadyTouched = false;
          for (let r = fb.r0; r <= fb.r1; r++) if (coSolvedRows.has(r)) { alreadyTouched = true; break; }
          if (alreadyTouched) continue;
          let regTop = fb.r0;
          let regBot = fb.r1;
          while (regTop > 0) {
            const mt = metas[regTop - 1];
            if (mt.table || mt.chrome || mt.coloredBlank || (!mt.blank && mt.bg !== fb.bg && mt.canvasBg !== fb.bg)) break;
            regTop -= 1;
          }
          while (regBot + 1 < metas.length) {
            const mt = metas[regBot + 1];
            if (mt.table || mt.chrome || mt.coloredBlank || (!mt.blank && mt.bg !== fb.bg && mt.canvasBg !== fb.bg)) break;
            regBot += 1;
          }
          let hasBlockedBlank = false;
          let hasRegionWall = false;
          for (let r = regTop; r <= regBot; r++) {
            if (metas[r].blank && !metas[r].coloredBlank) hasBlockedBlank = true;
            if (reservedRows.has(r)) hasRegionWall = true;
          }
          if (!hasBlockedBlank || !hasRegionWall) continue;
          // Re-build region-wide items/matches including any formulas inside liveReflows in [regTop..regBot],
          // keeping rows already co-solved by an earlier failedNeedy protected.
          const regionReserved = new Set([...reservedRows].filter((r) => r < regTop || r > regBot || coSolvedRows.has(r)));
          const regionAllMatches = matches.filter((m) => m.segments.every((s) => s.row >= regTop && s.row <= regBot));
          const fullPlan = planReflowBands(metas, regionAllMatches, new Set(fb.matches), term.cols, { hardFailMatches });
          const retryBand = {
            ...fb,
            items: fb.items.slice(),
            matches: fb.matches.slice(),
            itemsByRow: fullPlan.bands[0]?.itemsByRow ?? fb.itemsByRow,
            allMatches: regionAllMatches,
            displayOwnedRows: fullPlan.displayOwnedRows,
          };
          const buildOpts = (b, extra) => buildBandDOM({
            doc, term, band: b, theme: g.theme, cw, ch, fontPx,
            readColors: colorsAt, renderMath, axisCol: g.axis, ...extra,
          });
          const initial = buildOpts(retryBand, {});
          if (!initial) continue;
          setStyle(initial.block, 'visibility', 'hidden');
          layer.appendChild(initial.block);
          const fitted = fitBandVertically({
            band: retryBand,
            built: initial,
            layer,
            metas,
            ch,
            fontPx,
            claimedRows: regionReserved,
            measureHeight: (el) => el.getBoundingClientRect().height,
            measureWidth,
            maxWidth: maxBlockW,
            protectedRows: fullPlan.displayOwnedRows,
            rebuild: (b, opts) => buildOpts(b, opts),
            allowCompact: true,
          });
          if (!fitted) continue;
          const renderedSet = new Set(fitted.built.renderedMatches ?? fitted.built.matchEls.map((e) => e.match));
          // Atomically drop previously mounted liveReflows overlapped by [fitted.top..fitted.bottom],
          // then rebuild all ownership sets from the authoritative liveReflows list.
          let droppedUnabsorbed = false;
          for (let i = liveReflows.length - 1; i >= 0; i--) {
            const old = liveReflows[i];
            if ([...old.rows.keys()].some((r) => r >= fitted.top && r <= fitted.bottom)) {
              liveReflows.splice(i, 1);
              for (const m of old.matches ?? []) {
                if (!renderedSet.has(m)) droppedUnabsorbed = true;
              }
              dropNodes(old, false);
            }
          }
          for (let r = fitted.top; r <= fitted.bottom; r++) nonReflowDisplayRows.delete(r);
          rebuildOwnership();
          if (commitFittedBand(retryBand, fitted)) {
            for (let r = fitted.top; r <= fitted.bottom; r++) coSolvedRows.add(r);
            if (droppedUnabsorbed) schedule(0);
          }
        }
      }
    }

    for (const d of liveReflows) fresh.push(d);

    // Pass 3 (Write-Layout): position every cover/mark using only cached sizes (zero layout reads).
    for (const item of work) {
      const { match, plan, ident, shape } = item;
      let d = item.d;
      const dropSplit = (recycle) => {
        for (const e of item.splitEntries ?? []) dropPiece(e.piece, recycle);
      };
      // Hard ownership invariant: never paint a standalone cover or mark over a reflowed block.
      if (claimedByReflow.has(match) || match.segments.some((s) => claimedRows.has(s.row))) {
        if (d) dropNodes(d, true);
        if (item.built) dropNodes(item.built, true);
        dropSplit(true);
        continue;
      }
      let done = false;
      if (plan !== 'mark') {
        if (d?.pieces?.length && d.splitEntries) {
          const synced = d.splitEntries.map((e, i) => ({ ...e, seg: match.segments[i] ?? e.seg }));
          if (layoutSplit(d, synced, match, g)) done = true;
          else {
            dropNodes(d, false);
            d = { noFit: true };
          }
        } else if (d?.cover) {
          const reuseSize = d.size ?? sizes.get(d.key);
          const forcedHost = plan === 'render-wrapped' && d.hostLast && fitsWholeOnLast(reuseSize, match.segments, g)
            ? match.segments[match.segments.length - 1]
            : null;
          if (layoutRendered(d, match, plan, g, forcedHost)) {
            d.hostLast = Boolean(forcedHost);
            done = true;
          } else {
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
              d = Object.assign(item.built, { id: d?.id, hostLast: true });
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
              d = Object.assign(item.built, { id: d?.id, hostLast: false });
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
    const workRows = new Set();
    for (const d of fresh) {
      if (d.isReflow) continue;
      for (const r of d.rows?.keys?.() ?? []) if (r >= 0 && r < endRow) workRows.add(r);
    }
    for (const list of pool.values()) {
      for (const d of list) {
        const overlapsReflow = [...d.rows.keys()].some((r) => claimedRows.has(r));
        if (stillThere(d, textAt, endRow)) {
          if (!d.stale && !overlapsReflow && source.messages.length) fresh.push(d);
          else dropNodes(d, true);
        } else if (!d.noFit && !d.fontStale && (d.cover || d.pieces?.length)) {
          parkOverscan(d, null);
        } else {
          dropNodes(d, true);
        }
      }
    }
    for (const list of reflowPool.values()) {
      for (const d of list) {
        const overlapsAny = [...d.rows.keys()].some((r) => claimedRows.has(r) || workRows.has(r));
        if (stillThere(d, textAt, endRow)) {
          if (!d.stale && !d.fontStale && !overlapsAny && source.messages.length) fresh.push(d);
          else dropNodes(d, false);
        } else if (!d.fontStale) {
          parkOverscan(d, null);
        } else {
          dropNodes(d, false);
        }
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
    const hoverOwner = hoverId && hoverId.includes('@') ? hoverId.slice(0, hoverId.lastIndexOf('@')) : hoverId;
    if (hoverId && !drawn.has(hoverId) && !drawn.has(hoverOwner)) hideCard();
  }

  // Something on screen still owns the cells: a press that may become a selection, a selection, a
  // resize redraw in flight. A touch swipe is scrolling: re-anchoring goes on under it.
  function blocked() {
    return (press && !(press.touch && press.moved)) || selecting || heldUntil > now();
  }

  function enqueuePrewarm(fontPx) {
    if (fontPx !== prewarmFontPx) {
      prewarmFontPx = fontPx;
      warmedMsgs.clear();
      prewarmQueue = [];
    }
    const seen = new Set(prewarmQueue);
    const push = (md) => {
      if (typeof md !== 'string' || !md || warmedMsgs.has(md) || seen.has(md)) return;
      seen.add(md);
      prewarmQueue.push(md);
    };
    const msgs = source.messages;
    for (const mi of lastMatchedMsgs) {
      for (let delta = -PREWARM_NEIGHBORS; delta <= PREWARM_NEIGHBORS; delta++) {
        const idx = mi + delta;
        if (idx >= 0 && idx < msgs.length) push(msgs[idx]);
      }
    }
    const activeSid = source.sid ?? '';
    for (const [sid, entry] of sessions) {
      if (sid === activeSid || !Array.isArray(entry.messages) || !entry.messages.length) continue;
      const list = entry.messages;
      const from = Math.max(0, list.length - PREWARM_WINDOW_TAIL);
      for (let i = list.length - 1; i >= from; i--) push(list[i]);
    }
    // Expand outward across further messages in the active window (up to 24 messages) during idle
    // slices so PageUp across multiple pages in a long conversation hits pre-warmed templates.
    if (msgs.length > PREWARM_NEIGHBORS * 2 + 1 && lastMatchedMsgs.size) {
      const anchor = Math.min(...lastMatchedMsgs);
      for (let dist = PREWARM_NEIGHBORS + 1; dist <= 24; dist++) {
        if (anchor - dist >= 0) push(msgs[anchor - dist]);
        if (anchor + dist < msgs.length) push(msgs[anchor + dist]);
      }
    }
  }

  function schedulePrewarm(fontPx) {
    if (disposed) return;
    if (typeof win?.requestAnimationFrame !== 'function' && typeof win?.requestIdleCallback !== 'function') return;
    enqueuePrewarm(fontPx);
    if (prewarmTimer !== null || !prewarmQueue.length) return;
    const scheduleNext = () => {
      if (disposed || prewarmTimer !== null || !prewarmQueue.length) return;
      if (typeof win?.requestIdleCallback === 'function') {
        prewarmTimer = { idle: true, id: win.requestIdleCallback(runSlice, { timeout: 600 }) };
      } else {
        prewarmTimer = { idle: false, id: setTimer(runSlice, 60) };
      }
    };
    const runSlice = (deadline) => {
      prewarmTimer = null;
      if (disposed || hidden() || blocked() || running) return;
      const extractor = getExtractor?.();
      if (!extractor?.sourceEntry) return;
      const sliceStart = now();
      const px = prewarmFontPx || (Number(term?.options?.fontSize) || 12);
      const fontsLoading = doc?.fonts?.status === 'loading';
      const canMeasure = Boolean(layer && !fontsLoading && typeof doc.createElement('div').cloneNode === 'function');
      const toMeasure = [];
      let done = 0;
      const hasBudget = () => {
        if (done >= PREWARM_SLICE_BATCH) return false;
        if (typeof deadline?.timeRemaining === 'function' && done > 0 && deadline.timeRemaining() < 2) return false;
        return now() - sliceStart < PREWARM_SLICE_MS;
      };
      while (prewarmQueue.length && hasBudget()) {
        const md = prewarmQueue.shift();
        if (warmedMsgs.has(md)) continue;
        const entry = extractor.sourceEntry(md);
        entry.prose();
        entry.contexts?.();
        entry.chunks?.();
        let allDone = true;
        for (const { it } of entry.keyed ?? []) {
          const key = `${it.display ? 'D' : 'I'}|${px}|${it.tex}`;
          if (templates.has(key) && (!canMeasure || sizes.has(key))) continue;
          if (sizes.get(key) === null) continue;
          if (!hasBudget()) {
            allDone = false;
            break;
          }
          const body = typesetBody(key, it.tex, it.display, px);
          if (body && canMeasure && !sizes.has(key)) toMeasure.push({ key, display: it.display, body });
          done += 1;
        }
        if (allDone && !fontsLoading) {
          if (warmedMsgs.size >= 512) warmedMsgs.delete(warmedMsgs.values().next().value);
          warmedMsgs.add(md);
        } else if (!allDone) {
          prewarmQueue.unshift(md);
          break;
        }
      }
      // Single-pass hidden measurement inside .ws-math-layer (contain: strict) at full viewport
      // width so CJK \text{} never wraps against a 0-px box and formula sizes are ready on switch.
      if (toMeasure.length && layer) {
        const probeW = Math.max(1000, (term.cols || 120) * (cell.cw || 8));
        const probe = node('div', 'ws-math-inplace');
        setStyle(probe, 'visibility', 'hidden');
        setStyle(probe, 'width', `${probeW}px`);
        setStyle(probe, 'height', '200px');
        for (const item of toMeasure) probe.appendChild(item.body);
        layer.appendChild(probe);
        for (const item of toMeasure) {
          const r = item.body.getBoundingClientRect();
          if (r.width > 0 && r.height > 0) remember(sizes, item.key, { w: r.width, h: r.height });
        }
        probe.remove();
      }
      if (prewarmQueue.length) scheduleNext();
    };
    scheduleNext();
  }

  function adoptMatchingSession(index, extractor) {
    if (!index?.text || sessions.size <= 1 || typeof extractor?.messageOnScreen !== 'function') return false;
    const curSid = source.sid ?? '';
    const looseHay = index.views?.context?.text ?? index.text;
    const order = [];
    if (pendingWindowSid && pendingWindowSid !== curSid && sessions.has(pendingWindowSid)) {
      order.push(sessions.get(pendingWindowSid));
    }
    for (const [sid, entry] of sessions) {
      if (sid === curSid || sid === pendingWindowSid) continue;
      order.push(entry);
    }
    for (const candidate of order) {
      const msgs = candidate?.messages;
      if (!Array.isArray(msgs) || !msgs.length) continue;
      const from = Math.max(0, msgs.length - PREWARM_WINDOW_TAIL);
      for (let i = msgs.length - 1; i >= from; i--) {
        const entry = extractor.sourceEntry(msgs[i]);
        if (!entry.keyed.length) continue;
        if (extractor.messageOnScreen(entry, index.text, looseHay)) {
          switchActiveSession(candidate, { parkCurrent: true });
          forceFetch = true;
          return true;
        }
      }
    }
    return false;
  }

  function locateForCurrentScreen(index, extractor, matched) {
    let located = source.messages.length
      ? locateFormulas(index, source.messages, extractor, { matchedMessages: matched })
      : [];
    if (!located.length && sessions.size > 1 && adoptMatchingSession(index, extractor)) {
      matched.clear();
      located = locateFormulas(index, source.messages, extractor, { matchedMessages: matched });
    }
    return located;
  }

  function paintCached() {
    if (disposed || running || hidden() || blocked()) return;
    if (term?.modes?.synchronizedOutputMode === true) return;
    if (!source.messages.length && !sessions.size) return;
    const extractor = getExtractor?.();
    if (!extractor || !ensureLayer()) return;
    const buffer = term.buffer?.active;
    const index = screenIndex(buffer, term.rows, term.cols);
    const matched = new Set();
    paint(locateForCurrentScreen(index, extractor, matched), index);
    if (matched.size) {
      lastMatchedMsgs = matched;
      schedulePrewarm(Number(term?.options?.fontSize) || 12);
    }
    setHeld(false);
  }

  function scheduleScrollPaint() {
    if (disposed || scrollRaf !== null || (!source.messages.length && !sessions.size)) return;
    if (typeof win?.requestAnimationFrame !== 'function') return;
    scrollRaf = win.requestAnimationFrame(() => {
      scrollRaf = null;
      paintCached();
    });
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
      if (hidden()) {
        waitingVisible = true;
        return;
      }
      if (term?.modes?.synchronizedOutputMode === true) {
        schedule(SETTLE_MS);
        return;
      }
      // A press, selection or resize may have started while the transcript was being fetched.
      if (blocked()) {
        if (!press && !selecting) schedule(Math.max(0, heldUntil - now()));
        return;
      }
      const buffer = term.buffer?.active;
      const index = screenIndex(buffer, term.rows, term.cols);
      const matched = new Set();
      paint(locateForCurrentScreen(index, extractor, matched), index);
      if (matched.size) {
        lastMatchedMsgs = matched;
        schedulePrewarm(Number(term?.options?.fontSize) || 12);
      }
      setHeld(false);
    } finally {
      running = false;
      if (rerun) {
        rerun = false;
        schedule(SETTLE_MS);
      }
    }
  }

  function fitsAt(d, k, textAt, endRow) {
    let seen = 0;
    for (const [r, text] of d.rows) {
      const at = r + k;
      if (at < 0 || at >= endRow) continue;
      if (textAt(at) !== text) return false;
      if (text.trim()) seen += 1;
    }
    return seen > 0;
  }

  // How far a drawing's rows moved: the smallest shift (rows) under which every row it covered that
  // is still on screen shows the same text again, with at least one non-blank row among them; null
  // when no shift explains the screen. `where` maps a row text to the rows that show it now.
  function shiftOf(d, textAt, where, endRow, allowZero) {
    const candidates = new Set();
    for (const [r, text] of d.rows) {
      if (!text.trim()) continue;
      for (const at of where().get(text) ?? []) candidates.add(at - r);
    }
    let best = null;
    for (const k of candidates) {
      if ((k === 0 && !allowZero) || (best !== null && Math.abs(k) >= Math.abs(best))) continue;
      if (fitsAt(d, k, textAt, endRow)) best = k;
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
    if (d.rowLinkSigs) {
      d.rowLinkSigs = new Map([...d.rowLinkSigs].map(([r, sig]) => [r + k, sig]));
    }
    d.rects = d.rects.map((b) => ({ ...b, y0: b.y0 + dy, y1: b.y1 + dy }));
    if (d.isReflow) {
      const shiftedByOrig = new Map();
      d.matches = d.matches.map((m) => {
        const nextM = { ...m, segments: m.segments.map((s) => ({ ...s, row: s.row + k })) };
        shiftedByOrig.set(m, nextM);
        return nextM;
      });
      if (Array.isArray(d.matchEls)) {
        d.matchEls = d.matchEls.map((item) => ({
          ...item,
          match: shiftedByOrig.get(item.match)
            ?? { ...item.match, segments: item.match.segments.map((s) => ({ ...s, row: s.row + k })) },
        }));
      }
    } else {
      if (d.match) {
        d.match = { ...d.match, segments: d.match.segments.map((s) => ({ ...s, row: s.row + k })) };
      }
      if (Array.isArray(d.splitEntries)) {
        d.splitEntries = d.splitEntries.map((entry) => (
          entry?.seg ? { ...entry, seg: { ...entry.seg, row: entry.seg.row + k } } : entry
        ));
      }
    }
    if (card && k !== 0) hideCard();
  }

  function overscanShiftFor(p, textAt, where, endRow) {
    if (p.fontStale) return null;
    if (p.parkedAtTop !== null && p.parkedAtTop !== undefined) {
      const exactK = p.parkedAtTop - virtualTop;
      if (fitsAt(p, exactK, textAt, endRow)) return exactK;
    }
    const cand = shiftOf(p, textAt, where, endRow, true);
    if (cand === null) return null;
    let totalNonBlank = 0;
    let seenNonBlank = 0;
    let anyUnique = false;
    let anyLong = false;
    for (const [r, txt] of p.rows) {
      const trimmed = txt.trim();
      if (!trimmed) continue;
      totalNonBlank += 1;
      const at = r + cand;
      if (at < 0 || at >= endRow) continue;
      seenNonBlank += 1;
      if ((where().get(txt)?.length ?? 0) === 1) anyUnique = true;
      if (trimmed.length >= 8) anyLong = true;
    }
    return (seenNonBlank >= 2 || seenNonBlank === totalNonBlank || anyUnique || anyLong) ? cand : null;
  }

  function findMatchingOverscanSid(textAt, where, endRow, excludeSid) {
    for (const p of overscan.values()) {
      if (!p.sid || p.sid === excludeSid || !sessions.has(p.sid)) continue;
      if (overscanShiftFor(p, textAt, where, endRow) !== null) return p.sid;
    }
    return null;
  }

  function restoreFromOverscan(textAt, where, endRow, targetSid = source.sid ?? '') {
    const fullRows = new Set();
    const inlineRows = new Set();
    const inlineRects = [];
    for (const d of drawn.values()) {
      if (d.stale) continue;
      if (d.isReflow || d.plan === 'render-display') {
        for (const r of d.rows.keys()) if (r >= 0 && r < endRow) fullRows.add(r);
      } else {
        for (const r of d.rows.keys()) if (r >= 0 && r < endRow) inlineRows.add(r);
        for (const b of d.rects ?? []) inlineRects.push(b);
      }
    }
    let restored = false;
    const entries = [...overscan.entries()];
    for (const [key, p] of entries) {
      if ((p.sid ?? '') !== targetSid) continue;
      const k = overscanShiftFor(p, textAt, where, endRow);
      if (k === null) continue;
      const isFull = Boolean(p.isReflow || p.plan === 'render-display');
      const visRows = [];
      let clash = false;
      for (const r of p.rows.keys()) {
        const at = r + k;
        if (at < 0 || at >= endRow) continue;
        if (fullRows.has(at) || (isFull && inlineRows.has(at))) { clash = true; break; }
        visRows.push(at);
      }
      if (clash || !visRows.length) continue;
      const dy = k * cell.ch;
      const shiftedRects = (p.rects ?? []).map((b) => ({ x0: b.x0, y0: b.y0 + dy, x1: b.x1, y1: b.y1 + dy }));
      if (!isFull) {
        for (const b of shiftedRects) {
          if (inlineRects.some((o) => b.x0 < o.x1 && b.x1 > o.x0 && b.y0 < o.y1 && b.y1 > o.y0)) {
            clash = true;
            break;
          }
        }
        if (clash) continue;
      }
      overscan.delete(key);
      p.parkedAtTop = null;
      p.stale = false;
      for (const n of p.nodes) {
        setStyle(n, 'visibility', '');
        layer.appendChild(n);
      }
      if (k) shiftDrawing(p, k);
      let id = p.id;
      if (!id || drawn.has(id)) {
        let n = 0;
        while (drawn.has(`${p.ident}#${n}`)) n += 1;
        id = `${p.ident}#${n}`;
        p.id = id;
      }
      drawn.set(id, p);
      if (isFull) {
        for (const r of visRows) fullRows.add(r);
      } else {
        for (const r of visRows) inlineRows.add(r);
        for (const b of shiftedRects) inlineRects.push(b);
      }
      restored = true;
    }
    return restored;
  }

  // Reconcile mounted drawings and the virtual overscan cache against the current content rows.
  // Shared by both onRender (0 ms same-frame scroll tracking) and paint (when a timer beats xterm's
  // onRender frame), so drawings never lose track of a scroll regardless of event order.
  function syncDrawingsToScreen(textAt, curLines, curEnd, { hideMismatched, rangeStart, rangeEnd, allowRestore }) {
    const prevRows = lastScreen.rows;
    const where = makeRowWhere((r) => curLines[r], curEnd);
    const scrollDelta = prevRows.length
      ? detectScrollDelta(prevRows, curLines, where())
      : 0;
    if (scrollDelta) virtualTop -= scrollDelta;
    lastScreen = { rows: curLines, endRow: curEnd };

    const curSid = source.sid ?? '';
    let changed = false;
    let screenReplaced = false;
    const toPark = [];
    let liveCount = 0;
    let mismatchCount = 0;
    for (const [id, d] of drawn) {
      if (!d.stale) liveCount += 1;
      let touched = d.stale;
      let hasMismatch = false;
      for (const [row, text] of d.rows) {
        if (row >= 0 && row < curEnd) {
          if ((scrollDelta !== 0 || (row >= rangeStart && row <= rangeEnd)) && textAt(row) !== text) {
            touched = true;
            hasMismatch = true;
            break;
          }
        } else if (scrollDelta !== 0) {
          const nextRow = row + scrollDelta;
          if (nextRow >= 0 && nextRow < curEnd) touched = true;
        }
      }
      if (!touched && !stillThere(d, textAt, curEnd)) {
        touched = true;
        hasMismatch = true;
      }
      if (!touched) continue;
      changed = true;
      let k = null;
      if (scrollDelta !== 0 && fitsAt(d, scrollDelta, textAt, curEnd)) {
        k = scrollDelta;
      } else {
        k = shiftOf(d, textAt, where, curEnd, d.stale || !hasMismatch);
      }
      if (k !== null) {
        if (k) shiftDrawing(d, k);
        if (d.stale) for (const n of d.nodes) setStyle(n, 'visibility', '');
        d.stale = false;
        continue;
      }
      if (!d.stale && scrollDelta !== 0) {
        let anyOnScreen = false;
        for (const r of d.rows.keys()) {
          const at = r + scrollDelta;
          if (at >= 0 && at < curEnd) { anyOnScreen = true; break; }
        }
        if (!anyOnScreen) {
          toPark.push([id, d]);
          continue;
        }
      }
      if (!d.stale) mismatchCount += 1;
      if (!hideMismatched || d.stale) continue;
      d.stale = true;
      for (const n of d.nodes) setStyle(n, 'visibility', 'hidden');
      if (hoverId === id || hoverId?.startsWith(`${id}@`)) hideCard();
    }
    for (const [id, d] of toPark) {
      drawn.delete(id);
      if (hoverId === id || hoverId?.startsWith(`${id}@`)) hideCard();
      shiftDrawing(d, scrollDelta);
      parkOverscan(d, virtualTop, curSid);
    }

    // Detect full-screen replacement (e.g. switching tmux windows via tab click or Ctrl-b) so we
    // switch sessions and restore cached overscan blocks in 0 ms or paint preloaded messages on rAF.
    if (allowRestore && scrollDelta === 0 && (sessions.size > 1 || pendingWindowSid)) {
      if (liveCount > 0 && mismatchCount === liveCount) {
        screenReplaced = true;
      } else if (liveCount === 0 && prevRows.length) {
        let prevNonBlank = 0;
        let unchangedLines = 0;
        for (let r = 0; r < prevRows.length; r++) {
          const t = prevRows[r];
          if (!t.trim()) continue;
          prevNonBlank += 1;
          if (r < curEnd && curLines[r] === t) unchangedLines += 1;
        }
        if (prevNonBlank > 0 && unchangedLines * 3 < prevNonBlank) screenReplaced = true;
      }
    }

    if (screenReplaced) {
      let targetSid = (pendingWindowSid && pendingWindowSid !== curSid && sessions.has(pendingWindowSid))
        ? pendingWindowSid
        : null;
      if (!targetSid && overscan.size) {
        targetSid = findMatchingOverscanSid(textAt, where, curEnd, curSid);
      }
      if (targetSid) {
        switchActiveSession(sessions.get(targetSid), { parkCurrent: true });
        forceFetch = true;
        changed = true;
      } else if (sessions.size > 1) {
        forceFetch = true;
      }
    }

    if (allowRestore && overscan.size) {
      if (restoreFromOverscan(textAt, where, curEnd, source.sid ?? '')) changed = true;
    }
    return { scrollDelta, changed, screenReplaced };
  }

  // A repaint that changes the text under a drawn formula: when the same text shows up some rows
  // away (Claude Code or tmux scrolled), the drawing moves with it in the same frame; drawings that
  // scroll completely off-screen are parked in the virtual overscan cache and restored in 0 ms on
  // scroll-back. A hidden drawing whose text comes back (two-write redraw) shows again; cursor
  // blinks and selection repaints leave the text alone and keep it.
  function onRender(range) {
    if (disposed || !layer) return;
    if (term?.modes?.synchronizedOutputMode === true) return;
    const rows = term.rows ?? 0;
    if (!(rows > 0)) return;
    const start = Number.isInteger(range?.start) ? range.start : 0;
    const end = Number.isInteger(range?.end) ? range.end : rows - 1;
    // Fast path: a narrow repaint (cursor blink / single-row spinner) that touches no drawn row
    // and cannot scroll content reads zero buffer lines.
    if (end - start < 2 && !overscan.size && !pendingWindowSid) {
      let hits = false;
      for (const d of drawn.values()) {
        if (d.stale) { hits = true; break; }
        for (const row of d.rows.keys()) {
          if (row >= start && row <= end) { hits = true; break; }
        }
        if (hits) break;
      }
      if (!hits) return;
    }
    // Typing inside the bottom input box (below liveEndRow) never moves conversation rows.
    if (liveEndRow > 0 && liveEndRow < rows && start >= liveEndRow && end - start < 2) return;

    const textCache = new Array(rows);
    const textAt = (r) => (r >= 0 && r < rows ? (textCache[r] ??= rowText(r)) : '');
    if (end === start && start < lastScreen.rows.length && textAt(start) === lastScreen.rows[start]) {
      let anyStale = false;
      for (const d of drawn.values()) if (d.stale) { anyStale = true; break; }
      if (!anyStale) return;
    }
    const curEnd = contentEndFromText(textAt, rows);
    if (cell.ch > 0 && curEnd !== liveEndRow) syncLayerClip(curEnd, cell.ch);

    const curLines = new Array(curEnd);
    for (let r = 0; r < curEnd; r++) curLines[r] = textAt(r);
    const { scrollDelta, changed, screenReplaced } = syncDrawingsToScreen(textAt, curLines, curEnd, {
      hideMismatched: true,
      rangeStart: start,
      rangeEnd: end,
      allowRestore: true,
    });
    if (scrollDelta !== 0 || screenReplaced) scheduleScrollPaint();
    if (changed || screenReplaced) onActivity();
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
    if (y < 0 || (liveEndRow > 0 && cell.ch > 0 && y >= liveEndRow * cell.ch)) return null;
    for (const [id, entry] of drawn) {
      if (entry.stale) continue;
      if (!entry.rects.some((b) => x >= b.x0 && x < b.x1 && y >= b.y0 && y < b.y1)) continue;
      if (entry.isReflow) {
        for (let i = 0; i < (entry.matchEls?.length ?? 0); i++) {
          const item = entry.matchEls[i];
          const mr = item.el?.getBoundingClientRect?.();
          if (!mr) continue;
          if (clientX >= mr.left && clientX <= mr.right && clientY >= mr.top && clientY <= mr.bottom) {
            const localRect = { x0: mr.left - r.left, y0: mr.top - r.top, x1: mr.right - r.left, y1: mr.bottom - r.top };
            return { id: `${id}@${i}`, ownerId: id, entry: { match: item.match, rects: [localRect] } };
          }
        }
        continue;
      }
      return { id, entry };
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

  // Resolve clickable links rendered inside a reflowed .ws-math-block so clicking opens the exact
  // target even when reflow shifted columns. Returns:
  //   - `{ text, range }` when the pointer is over a reflowed `.ws-math-link`;
  //   - `null` when inside a `.ws-math-block` but NOT over a link (blocks stale underlying cells);
  //   - `undefined` when outside every reflow block (lets xterm's normal link hit-test run).
  function hitLink(clientX, clientY) {
    if (!screenEl || !layer || layer.classList?.contains?.('is-held')) return undefined;
    const r = getScreenRect();
    if (!r) return undefined;
    const x = clientX - r.left;
    const y = clientY - r.top;
    if (x < 0 || y < 0 || x >= r.width || (liveEndRow > 0 && cell.ch > 0 && y >= liveEndRow * cell.ch)) {
      return undefined;
    }
    for (const [id, entry] of drawn) {
      if (!entry.isReflow || entry.stale) continue;
      if (!entry.rects.some((b) => x >= b.x0 && x < b.x1 && y >= b.y0 && y < b.y1)) continue;
      for (let i = 0; i < (entry.linkEls?.length ?? 0); i++) {
        const item = entry.linkEls[i];
        const rawRects = typeof item.el?.getClientRects === 'function' ? [...item.el.getClientRects()] : null;
        const rects = rawRects && rawRects.length
          ? rawRects
          : (item.el?.getBoundingClientRect ? [item.el.getBoundingClientRect()] : []);
        const hitFrag = rects.some((lr) => (
          lr && lr.width > 0 && lr.height > 0
          && clientX >= lr.left && clientX <= lr.right && clientY >= lr.top && clientY <= lr.bottom
        ));
        if (hitFrag) {
          return { text: item.text, range: { reflow: id, linkId: item.linkId || item.text } };
        }
      }
      return null;
    }
    return undefined;
  }

  function setLinkCursor(on) {
    if (linkCursorActive === on) return;
    linkCursorActive = on;
    if (screenEl) setStyle(screenEl, 'cursor', on ? 'pointer' : '');
  }

  function onMouseMove(e) {
    if (!fine()) return;
    setLinkCursor(Boolean(hitLink(e.clientX, e.clientY)));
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
      const again = drawn.get(hit.ownerId ?? hit.id);
      if (again && !again.stale) showCard(hit.id, hit.ownerId ? hit.entry : again);
    }, HOVER_MS);
  }

  function onMouseLeave(e) {
    setLinkCursor(false);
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
      cancelAsyncVisuals();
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
    cancelPrewarm();
    prewarmQueue = [];
    sizes.clear();
    warmedMsgs.clear();
    clearOverscan(false);
    for (const d of drawn.values()) {
      d.noFit = false; // what did not fit in the fallback face may now
      if (d.isReflow) d.fontStale = true;
    }
    schedule(SETTLE_MS);
  });
  onActivity();

  return {
    /** Ask the transcript again and re-anchor now (e.g. once the typesetter has loaded). */
    refresh() {
      forceFetch = true;
      schedule(0);
    },
    /** Preload and idle-warm transcripts + KaTeX templates for all open tmux windows. */
    preload(opts) {
      return preloadWindows(opts);
    },
    /** Hint that tmux switched to window `index` so preloaded data applies with zero throttle wait. */
    selectWindow(index) {
      if (disposed || !Number.isInteger(index) || index < 0) return;
      const targetSid = windowSid.get(index) ?? null;
      forceFetch = true;
      if (targetSid && targetSid !== (source.sid ?? '') && sessions.has(targetSid)) {
        sourceEpoch += 1;
        pendingWindowSid = targetSid;
        // If tmux already repainted the new window before selectWindow was called (e.g. poller catch-up),
        // let a 1-frame cached paint adopt it immediately; otherwise onRender switches on arrival.
        scheduleScrollPaint();
      }
      schedule(SETTLE_MS);
    },
    /** Resolve a clickable link inside a reflowed .ws-math-block (undefined outside reflow blocks). */
    hitLink,
    get matches() { return [...drawn.values()].flatMap((e) => (e.isReflow ? e.matches : [e.match])); },
    dispose() {
      if (disposed) return;
      disposed = true;
      setLinkCursor(false);
      clearTimer(settleTimer);
      clearTimer(trailTimer);
      clearTimer(retryTimer);
      cancelAsyncVisuals();
      hideCard();
      for (const off of disposers.splice(0)) {
        try { off(); } catch {}
      }
      layer?.remove?.();
      layer = null;
      screenRect = null;
      drawn = new Map();
      sessions.clear();
      windowSid.clear();
      axisBySid.clear();
      warmedMsgs.clear();
      prewarmQueue = [];
      clearOverscan(false);
      clearPool();
    },
  };
}
