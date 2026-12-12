// In-place formula locator: finds formulas from the session source (the Claude transcript) on the
// visible terminal grid and returns the exact cells each occupies. The grid is read through the
// xterm buffer API (`viewportY + row`, bounded by `cols`), never `isWrapped`: tmux leaves stale wrap
// flags after a reflow and Claude Code hard-wraps itself. Whitespace and drawing glyphs are skipped,
// so continuation indents, the blockquote bar and table borders vanish from the matching form, which
// is the same `squash` form the formula keys use (see math-preview.js).
import { isScreenFiller } from './math-preview.js';

/**
 * Index the visible rows of an xterm buffer: `text` is the squashed screen, and for every UTF-16
 * unit of it `pos` holds `row * cols + col` and `widths` the cell width (2 for wide characters).
 * `rowSpan[row]` is the [first, last] text index printed on that row, or undefined.
 */
export function screenIndex(buffer, rows, cols) {
  const units = [];
  const pos = [];
  const widths = [];
  const rowSpan = [];
  const top = Number.isInteger(buffer?.viewportY) ? buffer.viewportY : 0;
  const scratch = typeof buffer?.getNullCell === 'function' ? buffer.getNullCell() : undefined;
  for (let r = 0; r < rows; r++) {
    const line = buffer?.getLine?.(top + r);
    if (!line) continue;
    const first = units.length;
    for (let c = 0; c < cols; c++) {
      const cell = line.getCell(c, scratch);
      if (!cell) continue;
      const width = cell.getWidth();
      if (width === 0) continue; // trailing half of a wide character
      const chars = cell.getChars();
      if (!chars || isScreenFiller(chars[0])) continue;
      for (let i = 0; i < chars.length; i++) {
        units.push(chars[i]);
        pos.push(r * cols + c);
        widths.push(width);
      }
    }
    if (units.length > first) rowSpan[r] = [first, units.length - 1];
  }
  return { text: units.join(''), pos, widths, rowSpan, rows, cols, loose: null };
}

// The emphasis-free view of the index (no `*`/`_`), mapping back to full-text indices.
function looseView(index) {
  if (index.loose) return index.loose;
  let text = '';
  const map = [];
  for (let i = 0; i < index.text.length; i++) {
    const ch = index.text[i];
    if (ch === '*' || ch === '_') continue;
    text += ch;
    map.push(i);
  }
  index.loose = { text, map };
  return index.loose;
}

function allIndexes(hay, needle) {
  const out = [];
  if (!needle) return out;
  for (let at = hay.indexOf(needle); at >= 0; at = hay.indexOf(needle, at + needle.length)) out.push(at);
  return out;
}

/**
 * Keys short enough to collide with ordinary text are skipped: `$x$` or `(i)` would light up
 * prose. Six characters, or four that carry TeX structure or both `$` delimiters, are distinctive
 * on a terminal screen.
 */
export function acceptKey(key) {
  if (typeof key !== 'string') return false;
  if (key.length >= 6) return true;
  return key.length >= 4 && (/[\\^_{}=]/.test(key) || (key[0] === '$' && key[key.length - 1] === '$'));
}

// The screen in context form (see contextForm in math-preview.js): no emphasis marks, code ticks,
// ASCII pipes or list bullets, which Claude Code adds or removes around the same prose.
const SCREEN_NOISE_RE = /[*_`|\u2022\u2023\u25aa\u25e6]/g;
const CONTEXT_WINDOW = 48;

// One side of a formula on screen against its neighbours in the message: 'match', 'mismatch', or
// 'unknown' when the message has nothing there or the screen ends first.
function sideFits(screen, want, atEdge, before) {
  if (!want) return 'unknown';
  if (screen.length < want.length) return atEdge ? 'unknown' : 'mismatch';
  return (before ? screen.endsWith(want) : screen.startsWith(want)) ? 'match' : 'mismatch';
}

/**
 * Whether a screen occurrence is the formula itself rather than a copy of its TeX in a diff, a file,
 * code or the input line: one displayed neighbour matches, or (unless `strict`) neither side can be
 * checked.
 */
function contextFits(index, start, end, context, strict = false) {
  if (!context) return !strict;
  const from = Math.max(0, start - CONTEXT_WINDOW);
  const to = Math.min(index.text.length, end + CONTEXT_WINDOW);
  const before = sideFits(index.text.slice(from, start).replace(SCREEN_NOISE_RE, ''), context.before, from === 0, true);
  const after = sideFits(index.text.slice(end, to).replace(SCREEN_NOISE_RE, ''), context.after, to === index.text.length, false);
  if (before === 'match' || after === 'match') return true;
  return !strict && before !== 'mismatch' && after !== 'mismatch';
}

function buildMatch(index, keyed, start, end) {
  const rows = new Map();
  for (let i = start; i < end; i++) {
    const p = index.pos[i];
    const row = Math.floor(p / index.cols);
    const col = p % index.cols;
    const last = col + index.widths[i] - 1;
    const seg = rows.get(row);
    if (seg) {
      seg.col0 = Math.min(seg.col0, col);
      seg.col1 = Math.max(seg.col1, last);
    } else {
      rows.set(row, { row, col0: col, col1: last });
    }
  }
  const segments = [...rows.values()].sort((a, b) => a.row - b.row);
  const firstRow = segments[0].row;
  const lastRow = segments[segments.length - 1].row;
  // The formula owns its rows when nothing else printable shares the first or the last row.
  const ownsRows = index.rowSpan[firstRow]?.[0] === start && index.rowSpan[lastRow]?.[1] === end - 1;
  return {
    id: `${keyed.it.display ? 'D' : 'I'}${segments[0].row}:${segments[0].col0}:${keyed.key}`,
    item: keyed.it,
    key: keyed.key,
    start,
    end,
    segments,
    ownsRows,
  };
}

/**
 * Locate the formulas of the messages whose own prose is on screen. A formula's TeX also appears in
 * diffs, files, code and the input line; only occurrences whose displayed neighbours fit the message
 * are kept (the same formula can still be visible twice). Short formulas (`$b$`) need a neighbour
 * that actually matches. Overlapping matches keep the longest key. `extractor` is
 * createMathExtractor(); `messages` are assistant text blocks, oldest first.
 */
export function locateFormulas(index, messages, extractor, { accept = acceptKey } = {}) {
  if (!index?.text || !Array.isArray(messages) || typeof extractor?.sourceEntry !== 'function') return [];
  const found = [];
  const looseHay = index.text.replace(SCREEN_NOISE_RE, '');
  for (const md of messages) {
    if (typeof md !== 'string' || !md) continue;
    const entry = extractor.sourceEntry(md);
    if (!entry.keyed.length) continue;
    const shown = typeof extractor.messageOnScreen === 'function'
      ? extractor.messageOnScreen(entry, index.text, looseHay)
      : extractor.messageShown(entry, index.text);
    if (!shown) continue;
    const contexts = typeof entry.contexts === 'function' ? entry.contexts() : [];
    entry.keyed.forEach((keyed, i) => {
      // A short formula such as `$b$` is too common to place by its text alone: it needs a
      // displayed neighbour that matches the message.
      const strict = !accept(keyed.key);
      let spans = allIndexes(index.text, keyed.key).map((s) => [s, s + keyed.key.length]);
      if (!spans.length && !strict && keyed.loose !== keyed.key && accept(keyed.loose)) {
        const view = looseView(index);
        spans = allIndexes(view.text, keyed.loose)
          .map((s) => [view.map[s], view.map[s + keyed.loose.length - 1] + 1]);
      }
      for (const [start, end] of spans) {
        if (contextFits(index, start, end, contexts[i], strict)) found.push(buildMatch(index, keyed, start, end));
      }
    });
  }
  found.sort((a, b) => (b.end - b.start) - (a.end - a.start) || a.start - b.start);
  const kept = [];
  for (const m of found) {
    if (kept.some((k) => m.start < k.end && k.start < m.end)) continue;
    kept.push(m);
  }
  return kept.sort((a, b) => a.start - b.start);
}

