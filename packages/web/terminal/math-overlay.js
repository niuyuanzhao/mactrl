// In-place formula overlay for the web terminal. Formulas come from the session transcript (the
// only place their TeX survives) and are located on the visible grid by math-locate.js; this module
// draws them in a layer inside `.xterm-screen` that never takes the pointer, so tmux and Claude Code
// mouse selection keep working. Everything is re-anchored from screen content after every settled
// frame: xterm decorations are hidden in the alternate buffer, and tmux/Claude scrolling is a
// redraw, not a buffer scroll. Under continuous output (spinners, streaming) it still re-anchors at
// least every MAX_WAIT_MS, and a drawn formula whose rows are repainted with different text is hidden
// at once, so nothing is left over stale cells. After a resize the layer stays hidden until tmux has
// redrawn; while a selection may be on screen (a drag, a double click, a touch long press, or an
// xterm selection) it stays hidden until the next plain click or key.
//
// Each located formula is typeset in place when it fits and underlined otherwise: an inline formula
// left-aligned in its cells at scale >= 0.75, a wrapped one in its widest row piece with the other
// pieces blanked; a display formula covers every row from its first to its last one (blank rows
// Markdown put in between included), out to the right edge and into the blank row above and below
// when it is taller, grows up to 2x to fill its rows, at scale >= 0.8, and is centred on the
// horizontal centre of mass of the text around it rather than the whole width. Covers take the cell's own colours, so diff and highlight
// backgrounds stay intact. With a fine pointer, hovering a located formula opens a card with the full
// rendering and a copy button.
import { screenIndex, locateFormulas } from './math-locate.js';
import { isScreenFiller } from './math-source.js';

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
const INLINE_MIN_SCALE = 0.75;
const DISPLAY_MIN_SCALE = 0.8;
// A display formula grows to fill the rows it owns, up to twice the terminal font: there its smallest
// KaTeX size (scriptscript, 0.5 em, as in an underbrace label's subscript) is as large as the text.
const DISPLAY_MAX_SCALE = 2;
const CARD_FONT_PX = 18;
const MASS_SIGMA = 8; // rows: how fast the pull of text falls off with its distance from a display block
const MASS_REACH = 24; // rows looked at on each side (three sigma)
const CACHE_MAX = 300;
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
  let drawn = new Map(); // id -> { match, sig, nodes, rects, rowList, rows (row -> text), stale }
  let geometryKey = '';
  const sizes = new Map(); // natural size per (display, font, tex); null when it does not parse
  const templates = new Map(); // typeset body per (display, font, tex), cloned instead of re-typesetting
  let card = null;
  let hoverTimer = null;
  let hideTimer = null;
  let hoverId = null;
  const disposers = [];

  // Any fine pointer: an iPad with a trackpad hovers even though its primary pointer is touch.
  const fine = () => Boolean(win?.matchMedia?.('(any-pointer: fine)')?.matches);
  const hidden = () => doc?.visibilityState === 'hidden';

  function node(tag, cls) {
    const el = doc.createElement(tag);
    if (cls) el.className = cls;
    return el;
  }

  function ensureLayer() {
    const screen = term?.element?.querySelector?.('.xterm-screen') ?? null;
    if (!screen) return null;
    if (layer && screenEl === screen && layer.parentNode === screen) return layer;
    layer?.remove?.();
    screenEl = screen;
    layer = node('div', 'ws-math-layer');
    layer.setAttribute('aria-hidden', 'true');
    screen.appendChild(layer);
    drawn = new Map();
    return layer;
  }

  function clearDrawn() {
    for (const entry of drawn.values()) for (const n of entry.nodes) n.remove();
    drawn = new Map();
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
      source = { stamp: typeof reply.stamp === 'string' ? reply.stamp : '', messages: reply.messages };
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

  function box(cls, x, y, w, h) {
    const el = node('div', cls);
    el.style.left = `${x}px`;
    el.style.top = `${y}px`;
    el.style.width = `${w}px`;
    el.style.height = `${h}px`;
    return el;
  }

  function marks(match, cw, ch) {
    return match.segments.map((s) => box('ws-math-mark', s.col0 * cw, s.row * ch, (s.col1 - s.col0 + 1) * cw, ch));
  }

  // The typeset body for one formula: a clone of an earlier rendering, or a fresh one. Null when it
  // does not parse (remembered) or the typesetter is not ready yet (tried again next time).
  function typesetBody(key, tex, display, fontPx) {
    const template = templates.get(key);
    if (template && typeof template.cloneNode === 'function') return template.cloneNode(true);
    const body = node('div', 'ws-math-inplace-body');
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

  function rowBlank(row) {
    return row >= 0 && row < (term.rows ?? 0) && !rowText(row).trim();
  }

  // The ink of one row: the sum of its printed cells' centre columns and how many cells that is (a
  // wide character weighs two; drawing glyphs weigh nothing). Null when the row has no text (blank, a
  // table border); { frame: true } for a horizontal rule across at least half the width (the input
  // box frame, a Markdown rule), past which the text no longer belongs with the block.
  function rowInk(row) {
    const buffer = term.buffer?.active;
    const line = buffer?.getLine?.((buffer.viewportY ?? 0) + row);
    if (!line) return null;
    let sum = 0;
    let ink = 0;
    let drawing = 0;
    let rule = 0;
    for (let c = 0; c < term.cols; c++) {
      const cell = line.getCell?.(c);
      const ch = cell?.getChars?.() ?? '';
      if (!ch || /\s/.test(ch[0])) continue;
      if (isScreenFiller(ch[0])) {
        drawing += 1;
        if (ch[0] === '\u2500') rule += 1;
        continue;
      }
      const width = Math.max(1, cell.getWidth?.() ?? 1);
      sum += (c + width / 2) * width;
      ink += width;
    }
    if (rule > 0 && rule === drawing && rule * 2 >= term.cols) return { frame: true };
    return ink ? { sum, ink } : null;
  }

  // The horizontal centre of mass of the text around a display block, in columns: every printed cell
  // of the rows up to MASS_REACH above and below it, each row weighted by a Gaussian of its distance
  // from the block, skipping rows display formulas cover and stopping at a frame. Both edges of every
  // line count: full lines centre the formula on the text column, a short paragraph on a wide screen
  // keeps it under the paragraph, an indented list pulls it right. Null when there is no text around.
  function massCentre(top, bottom, covered, inks) {
    let sum = 0;
    let weight = 0;
    for (const [from, step] of [[top - 1, -1], [bottom + 1, 1]]) {
      for (let d = 1; d <= MASS_REACH; d++) {
        const r = from + step * (d - 1);
        if (r < 0 || r >= (term.rows ?? 0)) break;
        if (covered.has(r)) continue;
        if (!inks.has(r)) inks.set(r, rowInk(r));
        const ink = inks.get(r);
        if (ink?.frame) break;
        if (!ink) continue;
        const w = Math.exp(-(d * d) / (2 * MASS_SIGMA * MASS_SIGMA));
        sum += w * ink.sum;
        weight += w * ink.ink;
      }
    }
    return weight > 0 ? sum / weight : null;
  }

  // The rows a display formula may cover: every row from its first to its last one (Markdown puts
  // blank rows inside a block, after a line it took for a heading underline), plus the blank row
  // above and below, used only when the formula is taller than its own rows; and the centre of mass
  // of the text around it, where it is centred.
  function displayArea(match, covered, inks) {
    const top = match.segments[0].row;
    const bottom = match.segments[match.segments.length - 1].row;
    return {
      top, bottom, above: rowBlank(top - 1), below: rowBlank(bottom + 1), centre: massCentre(top, bottom, covered, inks),
    };
  }

  function rowRange(top, bottom) {
    const rows = [];
    for (let r = top; r <= bottom; r++) rows.push(r);
    return rows;
  }

  // Typeset into covering boxes and keep them only when the formula parses and fits at the minimum
  // scale. An inline formula sits left-aligned in its row piece (a wrapped one in its widest piece,
  // the other pieces blanked); a display formula covers its area, whose rows are its own, out to the
  // right edge, and is centred on the text's centre of mass, moved only as far as it needs to stay
  // inside (never left of its own column). Returns the nodes, the rows they cover and the box.
  function rendered(match, plan, cw, ch, fontPx, theme, area) {
    const segs = match.segments;
    const display = plan === 'render-display';
    let x;
    let y;
    let w;
    let h;
    let top = segs[0].row;
    let bottom = top;
    let host = segs[0];
    let col0 = segs[0].col0;
    if (display) {
      col0 = Math.min(...segs.map((s) => s.col0));
      ({ top, bottom } = area);
      [x, y, w, h] = [col0 * cw, top * ch, Math.max(1, term.cols - col0) * cw, (bottom - top + 1) * ch];
    } else {
      host = segs.reduce((a, b) => (b.col1 - b.col0 > a.col1 - a.col0 ? b : a));
      [x, y, w, h] = [host.col0 * cw, host.row * ch, (host.col1 - host.col0 + 1) * cw, ch];
    }
    const key = `${display ? 'D' : 'I'}|${fontPx}|${match.item.tex}`;
    let size = sizes.get(key);
    if (size === null) return null;
    const body = typesetBody(key, match.item.tex, display, fontPx);
    if (!body) return null;
    const colors = colorsAt(host.row, host.col0, theme);
    const cover = box(display ? 'ws-math-inplace is-display' : 'ws-math-inplace', x, y, w, h);
    cover.style.background = colors.bg;
    cover.style.color = colors.fg;
    cover.appendChild(body);
    if (!size) {
      // Measure once per formula (a forced layout), not on every re-anchor while output scrolls.
      // Measure the shrink-to-fit body, not `.katex-html`: that inline span only reports one line
      // box, while the body's height includes KaTeX's struts (fractions, sub/superscripts, matrices).
      cover.style.visibility = 'hidden';
      layer.appendChild(cover);
      const r = body.getBoundingClientRect();
      size = { w: r.width, h: r.height };
      if (size.w > 0 && size.h > 0) remember(sizes, key, size);
    }
    if (display && size.h > h) {
      // Taller than its rows: borrow the blank row above and below.
      if (area.above) top -= 1;
      if (area.below) bottom += 1;
      [y, h] = [top * ch, (bottom - top + 1) * ch];
      cover.style.top = `${y}px`;
      cover.style.height = `${h}px`;
    }
    const scale = fitScale(w, h, size.w, size.h, display ? DISPLAY_MAX_SCALE : 1);
    if (scale < (display ? DISPLAY_MIN_SCALE : INLINE_MIN_SCALE)) {
      cover.remove();
      return null;
    }
    if (display) {
      const half = (size.w * scale) / 2;
      const centre = area.centre === null ? w / 2 : area.centre * cw - x;
      body.style.left = `${Math.min(Math.max(centre, half), w - half)}px`;
      body.style.transform = `translate(-50%, -50%) scale(${scale})`;
    } else {
      body.style.left = '0';
      body.style.transformOrigin = 'left center';
      body.style.transform = `translateY(-50%) scale(${scale})`;
    }
    cover.style.visibility = '';
    if (cover.parentNode !== layer) layer.appendChild(cover);
    const nodes = [cover];
    for (const s of segs) {
      if (display || s === host) continue;
      const blank = box('ws-math-inplace is-blank', s.col0 * cw, s.row * ch, (s.col1 - s.col0 + 1) * cw, ch);
      const c = colorsAt(s.row, s.col0, theme);
      blank.style.background = c.bg;
      layer.appendChild(blank);
      nodes.push(blank);
    }
    const rows = display ? rowRange(top, bottom) : segs.map((s) => s.row);
    return { nodes, rows, rects: display ? [{ x0: x, y0: y, x1: x + w, y1: y + h }] : null };
  }

  function rowText(row) {
    const buffer = term.buffer?.active;
    return buffer?.getLine?.((buffer.viewportY ?? 0) + row)?.translateToString?.(true) ?? '';
  }

  // The text of the rows a drawing covers, to hide it when a repaint changes any of them.
  function rowsOf(rows) {
    return new Map(rows.map((r) => [r, rowText(r)]));
  }

  function paint(matches) {
    const rect = screenEl.getBoundingClientRect();
    const cw = rect.width / term.cols;
    const ch = rect.height / term.rows;
    if (!(cw > 0) || !(ch > 0)) return;
    const fontPx = Number(term?.options?.fontSize) || 12;
    const geo = `${cw}|${ch}|${fontPx}|${term.cols}x${term.rows}`;
    if (geo !== geometryKey) {
      clearDrawn();
      geometryKey = geo;
    }
    const theme = themeColors();
    const next = new Map();
    // Rows display formulas cover hold raw TeX, not text that sets where a neighbour is centred.
    const covered = new Set();
    const inks = new Map();
    for (const match of matches) {
      if (planMatch(match) !== 'render-display') continue;
      for (let r = match.segments[0].row; r <= match.segments[match.segments.length - 1].row; r++) covered.add(r);
    }
    for (const match of matches) {
      const plan = planMatch(match);
      const area = plan === 'render-display' ? displayArea(match, covered, inks) : null;
      const room = area ? `|${area.above ? 1 : 0}${area.below ? 1 : 0}|${area.centre?.toFixed(2) ?? '-'}` : '';
      const sig = `${plan}|${match.segments.map((s) => `${s.row}:${s.col0}-${s.col1}`).join(',')}${room}`;
      const old = drawn.get(match.id);
      if (old && old.sig === sig) {
        // Same formula, same cells, same plan: show it again if a repaint had hidden it.
        if (old.stale) for (const n of old.nodes) n.style.visibility = '';
        next.set(match.id, { ...old, rows: rowsOf(old.rowList), stale: false });
        continue;
      }
      if (old) for (const n of old.nodes) n.remove();
      let drawing = plan !== 'mark' ? rendered(match, plan, cw, ch, fontPx, theme, area) : null;
      if (!drawing) {
        drawing = { nodes: marks(match, cw, ch), rows: match.segments.map((s) => s.row), rects: null };
        for (const n of drawing.nodes) layer.appendChild(n);
      }
      const rects = drawing.rects ?? match.segments.map((s) => ({
        x0: s.col0 * cw, y0: s.row * ch, x1: (s.col1 + 1) * cw, y1: (s.row + 1) * ch,
      }));
      next.set(match.id, {
        match, sig, nodes: drawing.nodes, rects, rowList: drawing.rows, rows: rowsOf(drawing.rows), stale: false,
      });
    }
    for (const [id, entry] of drawn) {
      if (!next.has(id)) for (const n of entry.nodes) n.remove();
    }
    drawn = next;
    if (hoverId && !drawn.has(hoverId)) hideCard();
  }

  // Something on screen still owns the cells: a press, a selection, a resize redraw in flight.
  function blocked() {
    return Boolean(press) || selecting || heldUntil > now();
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
      paint(locateFormulas(index, source.messages, extractor));
      setHeld(false);
    } finally {
      running = false;
      if (rerun) {
        rerun = false;
        schedule(SETTLE_MS);
      }
    }
  }

  // A repaint that changes the text under a drawn formula hides it until the next re-anchor; cursor
  // blinks and selection repaints leave the text alone and keep it.
  function onRender(range) {
    if (disposed || !drawn.size) return;
    const start = Number.isInteger(range?.start) ? range.start : 0;
    const end = Number.isInteger(range?.end) ? range.end : (term.rows ?? 0) - 1;
    let changed = false;
    for (const [id, entry] of drawn) {
      if (entry.stale) continue;
      for (const [row, text] of entry.rows) {
        if (row >= start && row <= end && rowText(row) !== text) {
          entry.stale = true;
          break;
        }
      }
      if (!entry.stale) continue;
      for (const n of entry.nodes) n.style.visibility = 'hidden';
      if (hoverId === id) hideCard();
      changed = true;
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
    const r = screenEl.getBoundingClientRect();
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
    const view = node('div', 'ws-math-pop-render');
    view.style.fontSize = `${CARD_FONT_PX}px`;
    try {
      typeset(item.tex, item.display, view);
    } catch {
      view.textContent = item.source;
    }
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
    const r = screenEl.getBoundingClientRect();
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
  // A primary press may start a tmux, Claude or xterm selection: get out of the way at once.
  function onPointerDown(e) {
    if (Number.isInteger(e?.button) && e.button !== 0) return; // a right click opens a menu
    press = { at: now(), x: e?.clientX ?? 0, y: e?.clientY ?? 0, touch: e?.pointerType === 'touch', moved: false };
    selecting = false;
    setHeld(true);
    hideCard();
  }

  function onPointerMove(e) {
    if (!press || press.moved) return;
    if (Math.abs((e?.clientX ?? 0) - press.x) > DRAG_PX || Math.abs((e?.clientY ?? 0) - press.y) > DRAG_PX) press.moved = true;
  }

  // A mouse drag or double click, or a touch long press, leaves a selection on screen; a touch
  // swipe only scrolls. The layer stays away from a selection until the next plain click or key.
  function onPointerUp(e) {
    if (!press) return;
    const p = press;
    press = null;
    selecting = p.touch
      ? !p.moved && now() - p.at >= LONG_PRESS_MS
      : p.moved || (e?.detail ?? 0) >= 2;
    if (!selecting) schedule(RELEASE_MS);
  }

  // The button went up where we cannot see it (blur, a context menu, a hidden page).
  function releasePress() {
    if (!press) return;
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
  // KaTeX fonts load on first use, so the first fit is measured in a fallback face: measure again.
  listen(doc?.fonts, 'loadingdone', () => {
    sizes.clear();
    geometryKey = '';
    schedule(SETTLE_MS);
  });
  onActivity();

  return {
    /** Ask the transcript again and redraw everything (e.g. once the typesetter has loaded). */
    refresh() {
      forceFetch = true;
      geometryKey = '';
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
      drawn = new Map();
    },
  };
}
