// In-place formula locator: finds formulas from the session source (the Claude transcript) on the
// visible terminal grid and returns the exact cells each occupies. The grid is read through the
// xterm buffer API (`viewportY + row`, bounded by `cols`), never `isWrapped`: tmux leaves stale wrap
// flags after a reflow and Claude Code hard-wraps itself. Whitespace and drawing glyphs are skipped,
// so continuation indents, the blockquote bar and table borders vanish from the matching form, which
// is the same `squash` form the formula keys use (see math-source.js). Everything compares across
// rows: a wrapped line, a list item or a paragraph boundary is just more squashed text.
//
// Matching runs over views of the squashed screen, each mapping back to cells:
//   - the screen itself, for the exact screen form of a formula;
//   - a loose view without emphasis marks and without the backslash before ASCII punctuation, for
//     formulas Claude Code's Markdown changed in a way the key does not model exactly;
//   - a table view that reads boxed table cells column by column, for formulas wrapped inside a
//     cell (on the screen itself the neighbouring columns interleave with them);
//   - a context view without list markers at row starts, emphasis marks, ticks, pipes and bullets,
//     for comparing a formula's displayed neighbours with the message.
import { isScreenFiller } from './math-source.js';

const PUNCT_RE = /[!-/:-@[-`{-~]/;
const NOISE_RE = /[*_`|\u2022\u2023\u25aa\u25e6]/;
const NOISE_ALL_RE = new RegExp(NOISE_RE.source, 'g');
// What Claude Code prints at the start of a row in front of the text: list markers (nested ordered
// lists are lettered: `a.`), the quote marker, its own message and tool glyphs.
const ROW_MARK_RE = /^(?:[a-z]{1,3}\.|[-+>\u23fa\u23bf]|\d{1,3}[.)])/;
const BOX_BAR = '\u2502';
const CELL_END = '\u0000';
const CONTEXT_WINDOW = 48;
const ONE_TEX_ARG = new Set([
  'sqrt', 'text', 'textrm', 'textit', 'textbf', 'mathrm', 'mathbf', 'mathit', 'mathsf', 'mathtt',
  'mathcal', 'mathbb', 'mathfrak', 'mathscr', 'boldsymbol', 'operatorname', 'hat', 'widehat', 'tilde',
  'widetilde', 'bar', 'overline', 'underline', 'vec', 'dot', 'ddot', 'boxed', 'phantom', 'hphantom',
  'vphantom', 'xrightarrow', 'xleftarrow', 'substack', 'cancel', 'bcancel', 'xcancel', 'overbrace',
  'underbrace', 'color',
]);
const TWO_TEX_ARGS = new Set([
  'frac', 'dfrac', 'tfrac', 'cfrac', 'binom', 'dbinom', 'tbinom', 'overset', 'underset', 'stackrel',
  'textcolor', 'colorbox',
]);
const OPTIONAL_TEX_ARG = new Set(['sqrt', 'cfrac', 'xrightarrow', 'xleftarrow']);
const TEX_SCOPE_SWITCHES = new Set([
  'color', 'bf', 'it', 'rm', 'sf', 'tt', 'tiny', 'scriptsize', 'footnotesize', 'small', 'normalsize',
  'large', 'Large', 'LARGE', 'huge', 'Huge', 'displaystyle', 'textstyle', 'scriptstyle', 'scriptscriptstyle',
]);
const TEX_BOUND_RIGHT = /^(?:[_^'}]|\\(?:limits|nolimits)(?![a-zA-Z]))/;
const TEX_BOUND_LEFT = /(?:[_^]|\\(?:not|left|middle|right|[bB]igg?[lmr]?))$/;

/**
 * Index the visible rows of an xterm buffer: `text` is the squashed screen, and for every UTF-16
 * unit of it `pos` holds `row * cols + col` and `widths` the cell width (2 for wide characters).
 * `rowSpan[row]` is the [first, last] text index printed on that row, or undefined. `rowCells[row]`
 * lists every printed cell as [col, char, text index or -1 for a drawing glyph].
 */
export function screenIndex(buffer, rows, cols) {
  const units = [];
  const pos = [];
  const widths = [];
  const rowSpan = [];
  const rowCells = [];
  const top = Number.isInteger(buffer?.viewportY) ? buffer.viewportY : 0;
  const scratch = typeof buffer?.getNullCell === 'function' ? buffer.getNullCell() : undefined;
  for (let r = 0; r < rows; r++) {
    const line = buffer?.getLine?.(top + r);
    const cells = [];
    rowCells[r] = cells;
    if (!line) continue;
    const first = units.length;
    for (let c = 0; c < cols; c++) {
      const cell = line.getCell(c, scratch);
      if (!cell) continue;
      const width = cell.getWidth();
      if (width === 0) continue; // trailing half of a wide character
      const chars = cell.getChars();
      if (!chars || /\s/.test(chars[0])) continue;
      if (isScreenFiller(chars[0])) {
        cells.push([c, chars[0], -1]);
        continue;
      }
      cells.push([c, chars, units.length]);
      for (let i = 0; i < chars.length; i++) {
        units.push(chars[i]);
        pos.push(r * cols + c);
        widths.push(width);
      }
    }
    if (units.length > first) rowSpan[r] = [first, units.length - 1];
  }
  return { text: units.join(''), pos, widths, rowSpan, rowCells, rows, cols, views: {} };
}

// Characters the loose view leaves out: emphasis marks and a backslash before ASCII punctuation.
function looseDrops(s, i) {
  const ch = s[i];
  return ch === '*' || ch === '_' || (ch === '\\' && PUNCT_RE.test(s[i + 1] ?? ''));
}

/** Loose matching form: no emphasis marks, no backslash before ASCII punctuation. */
export function looseForm(s) {
  let out = '';
  for (let i = 0; i < s.length; i++) if (!looseDrops(s, i)) out += s[i];
  return out;
}

function filteredView(index, keep) {
  let text = '';
  const map = [];
  for (let i = 0; i < index.text.length; i++) {
    if (!keep(i)) continue;
    text += index.text[i];
    map.push(i);
  }
  return { text, map };
}

function looseView(index) {
  return (index.views.loose ??= filteredView(index, (i) => !looseDrops(index.text, i)));
}

// The context view drops list markers at row starts and noise characters; `at[i]` is the view
// position of the first kept character at or after text index i.
function contextView(index) {
  if (index.views.context) return index.views.context;
  const drop = new Uint8Array(index.text.length);
  for (const span of index.rowSpan) {
    if (!span) continue;
    const m = ROW_MARK_RE.exec(index.text.slice(span[0], span[0] + 4));
    if (m) drop.fill(1, span[0], span[0] + m[0].length);
  }
  const view = filteredView(index, (i) => !drop[i] && !NOISE_RE.test(index.text[i]));
  const at = new Int32Array(index.text.length + 1);
  let v = view.text.length;
  at[index.text.length] = v;
  for (let i = index.text.length - 1; i >= 0; i--) {
    if (view.map[v - 1] === i) v -= 1;
    at[i] = v;
  }
  view.at = at;
  return (index.views.context = view);
}

// Boxed tables (│ separators): each cell read column by column across its wrapped rows, cells
// separated by CELL_END. Rows without bars but with box glyphs (├───┼───┤) end a table row.
function tableView(index) {
  if (index.views.table) return index.views.table;
  let text = '';
  const map = [];
  const cellAt = new Int32Array(index.text.length).fill(-1); // text index -> table view index
  let group = null; // { bars: [cols], cells: [[text indices]] }
  const flush = () => {
    if (!group) return;
    for (const cell of group.cells) {
      const units = cell.filter((ti) => ti >= 0);
      if (!units.length) continue;
      for (const ti of units) {
        cellAt[ti] = text.length;
        text += index.text[ti];
        map.push(ti);
      }
      text += CELL_END;
      map.push(-1);
    }
    group = null;
  };
  for (const cells of index.rowCells) {
    const bars = (cells ?? []).filter(([, ch]) => ch === BOX_BAR).map(([col]) => col);
    if (bars.length < 2) {
      flush(); // a border row (├───┼───┤) or any other row ends the table row
      continue;
    }
    if (!group || group.bars.join() !== bars.join()) {
      flush();
      group = { bars, cells: bars.slice(1).map(() => []) };
    }
    for (const [col, ch, ti] of cells) {
      if (ti < 0) continue;
      const j = bars.findIndex((b, k) => k + 1 < bars.length && col > b && col < bars[k + 1]);
      if (j >= 0) for (let u = 0; u < ch.length; u++) group.cells[j].push(ti + u);
    }
  }
  flush();
  return (index.views.table = { text, map, cellAt });
}

function tableLooseView(index) {
  if (index.views.tableLoose) return index.views.tableLoose;
  const table = tableView(index);
  const { text, map: tableIndex } = filteredView(table, (i) => table.text[i] === CELL_END || !looseDrops(table.text, i));
  return (index.views.tableLoose = { text, map: tableIndex.map((i) => table.map[i]), tableIndex });
}

function allIndexes(hay, needle) {
  const out = [];
  if (!needle) return out;
  for (let at = hay.indexOf(needle); at >= 0; at = hay.indexOf(needle, at + 1)) out.push(at);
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

// One side of a formula on screen against its neighbours in the message: 'match', 'mismatch', or
// 'unknown' when the message has nothing there or the screen ends first.
function sideFits(screen, want, atEdge, before) {
  if (!want) return 'unknown';
  if (screen.length < want.length) return atEdge ? 'unknown' : 'mismatch';
  return (before ? screen.endsWith(want) : screen.startsWith(want)) ? 'match' : 'mismatch';
}

// The table-view range of a span lying inside one table cell, or null.
function cellRange(index, span) {
  if (span.cell) return [span.v0, span.v1];
  const { text, cellAt } = tableView(index);
  if (!text) return null;
  const v0 = cellAt[span.units[0]];
  const v1 = cellAt[span.units[span.units.length - 1]] + 1;
  if (v0 < 0 || v1 <= v0 || text.slice(v0, v1).includes(CELL_END)) return null;
  return [v0, v1];
}

// Displayed neighbours of a span: [before, after, beforeAtEdge, afterAtEdge]. Inside a table cell
// the neighbours are the rest of that cell: Claude re-lays tables, and the next column or the
// row above is not the formula's neighbour in the message.
function neighbours(index, span) {
  const range = cellRange(index, span);
  if (range) {
    const { text } = tableView(index);
    const start = text.lastIndexOf(CELL_END, range[0] - 1) + 1;
    const end = text.indexOf(CELL_END, range[1]);
    const before = text.slice(start, range[0]).replace(NOISE_ALL_RE, '');
    const after = text.slice(range[1], end < 0 ? text.length : end).replace(NOISE_ALL_RE, '');
    return [before, after, false, false];
  }
  const view = contextView(index);
  const s = view.at[span.start];
  const e = view.at[span.end];
  const from = Math.max(0, s - CONTEXT_WINDOW);
  const to = Math.min(view.text.length, e + CONTEXT_WINDOW);
  return [view.text.slice(from, s), view.text.slice(e, to), from === 0, to === view.text.length];
}

/**
 * Whether a screen occurrence is the formula itself rather than a copy of its TeX in a diff, a file,
 * code or the input line: one displayed neighbour matches, or (unless `strict`) neither side can be
 * checked.
 */
function contextFits(index, span, context, strict) {
  if (!context) return !strict;
  const [screenBefore, screenAfter, edgeBefore, edgeAfter] = neighbours(index, span);
  // A formula that is a whole table cell in the message and a whole cell on screen.
  if (!context.before && !context.after && !screenBefore && !screenAfter && cellRange(index, span)) return true;
  const before = sideFits(screenBefore, context.before, edgeBefore, true);
  const after = sideFits(screenAfter, context.after, edgeAfter, false);
  // A short formula needs a matching neighbour and no contradicting one: a message quoting a line of
  // a diff ("omit the block index $b$") matches the diff on one side only.
  if (strict) return (before === 'match' || after === 'match') && before !== 'mismatch' && after !== 'mismatch';
  if (before === 'match' || after === 'match') return true;
  return before !== 'mismatch' && after !== 'mismatch';
}

function buildMatch(index, keyed, units) {
  const rows = new Map();
  for (const i of units) {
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
  const start = Math.min(...units);
  const end = Math.max(...units) + 1;
  const firstRow = segments[0].row;
  const lastRow = segments[segments.length - 1].row;
  // The formula owns its rows when nothing else printable shares the first or the last row, and
  // nothing else sits between its characters: a loose match may skip only what the loose view drops
  // (emphasis marks Markdown left standing, an escaping backslash), while a table cell's characters
  // interleave with the other cells.
  // The first row may open with a row marker (a list bullet, Claude Code's message glyph): it stays
  // outside the formula's cells.
  const own = new Set(units);
  let solid = true;
  for (let i = start; solid && i < end; i++) solid = own.has(i) || looseDrops(index.text, i);
  const lead = index.rowSpan[firstRow] ? index.text.slice(index.rowSpan[firstRow][0], start) : null;
  const opens = lead === '' || (lead !== null && ROW_MARK_RE.exec(lead)?.[0] === lead);
  const ownsRows = solid && opens && index.rowSpan[lastRow]?.[1] === end - 1;
  return {
    id: `${keyed.it.display ? 'D' : 'I'}${segments[0].row}:${segments[0].col0}:${keyed.key}`,
    item: keyed.it,
    key: keyed.key,
    start,
    end,
    segments,
    ownsRows,
    units,
  };
}

// Distinct occurrences must reach the context check, even when a higher-ranked match overlaps.
function spansOf(index, key, strict, accept) {
  const spans = [];
  const seen = new Set();
  const add = (span) => {
    const signature = span.units.join(',');
    if (seen.has(signature)) return;
    seen.add(signature);
    spans.push(span);
  };
  for (const s of allIndexes(index.text, key)) {
    const units = [];
    for (let i = s; i < s + key.length; i++) units.push(i);
    add({ start: s, end: s + key.length, units, rank: 0 });
  }
  const loose = looseForm(key);
  const useLoose = !strict && accept(loose);
  if (useLoose) {
    const view = looseView(index);
    for (const s of allIndexes(view.text, loose)) {
      const units = view.map.slice(s, s + loose.length);
      add({ start: units[0], end: units[units.length - 1] + 1, units, rank: 1 });
    }
  }
  const table = tableView(index);
  if (!table.text) return spans;
  const views = [[key, table, 2]];
  if (useLoose) views.push([loose, tableLooseView(index), 3]);
  for (const [needle, view, rank] of views) {
    for (const s of allIndexes(view.text, needle)) {
      const last = s + needle.length - 1;
      const units = view.map.slice(s, last + 1);
      if (units.some((u) => u < 0)) continue;
      add({
        start: units[0], end: units[units.length - 1] + 1, units, rank, cell: true,
        v0: view.tableIndex?.[s] ?? s, v1: (view.tableIndex?.[last] ?? last) + 1,
      });
    }
  }
  return spans;
}

/**
 * Locate the formulas of the messages whose own prose is on screen. A formula's TeX also appears in
 * diffs, files, code and the input line; only occurrences whose displayed neighbours fit the message
 * are kept (the same formula can still be visible twice). Short formulas (`$b$`) need a neighbour
 * that actually matches. Overlapping matches keep the longest key. `extractor` is
 * createMathExtractor(); `messages` are assistant text blocks, oldest first.
 */
export function locateFormulas(index, messages, extractor, { accept = acceptKey, matchedMessages = null } = {}) {
  if (!index?.text || !Array.isArray(messages) || typeof extractor?.sourceEntry !== 'function') return [];
  index.views ??= {};
  const found = [];
  const looseHay = contextView(index).text;
  const tableHay = tableView(index).text;
  for (let mi = 0; mi < messages.length; mi++) {
    const md = messages[mi];
    if (typeof md !== 'string' || !md) continue;
    const entry = extractor.sourceEntry(md);
    if (!entry.keyed.length) continue;
    if (!extractor.messageOnScreen(entry, index.text, looseHay, tableHay)) continue;
    matchedMessages?.add?.(mi);
    const contexts = typeof entry.contexts === 'function' ? entry.contexts() : [];
    entry.keyed.forEach((keyed, i) => {
      // A short formula such as `$b$` is too common to place by its text alone: it needs a
      // displayed neighbour that matches the message.
      const strict = !accept(keyed.key);
      for (const span of spansOf(index, keyed.key, strict, accept)) {
        if (!contextFits(index, span, contexts[i], strict)) continue;
        found.push({ ...buildMatch(index, keyed, span.units), _rank: span.rank });
      }
    });
  }
  // Overlapping matches keep the longest key, preferring exact matches on ties. Cells, not text
  // ranges, decide overlap: a table cell's units are not contiguous in the squashed screen.
  found.sort((a, b) => b.units.length - a.units.length || a._rank - b._rank || a.start - b.start);
  const kept = [];
  const claimed = new Set();
  for (const { _rank, ...m } of found) {
    if (m.units.some((u) => claimed.has(u))) continue;
    for (const u of m.units) claimed.add(u);
    kept.push(m);
  }
  return kept.sort((a, b) => a.start - b.start);
}

/**
 * Split a wrapped inline formula's TeX across its screen segments so each row can render its own
 * piece in place instead of squeezing the whole formula into one row or blanking the next row.
 * Returns `[{ seg, tex }, ...]` (one entry per segment; `tex` may be empty for a delimiter-only
 * edge piece), or null when a line break lands inside a TeX group, `\left..\right`, environment,
 * control sequence, or between a base and its script/prime.
 */
export function splitWrappedTex(index, match) {
  if (!index?.text || !match || match.item?.display || !Array.isArray(match.segments) || match.segments.length < 2) {
    return null;
  }
  const source = String(match.item.source ?? '');
  const tex = String(match.item.tex ?? '');
  const openLen = source.indexOf(tex);
  if (openLen < 0 || !tex) return null;
  const closeStart = openLen + tex.length;

  const byRow = new Map(match.segments.map((s) => [s.row, []]));
  for (const u of match.units ?? []) {
    const bucket = byRow.get(Math.floor(index.pos[u] / index.cols));
    if (bucket) bucket.push(u);
  }
  const segTexts = match.segments.map((s) => (byRow.get(s.row) ?? []).map((u) => index.text[u]).join(''));
  if (segTexts.some((t) => !t)) return null;

  const align = (loose) => {
    let pos = 0;
    const cuts = [];
    for (let k = 0; k < segTexts.length; k++) {
      const want = segTexts[k];
      for (let j = 0; j < want.length; j++) {
        const target = want[j];
        let matched = false;
        while (pos < source.length) {
          const ch = source[pos];
          if (isScreenFiller(ch)) {
            pos += 1;
            continue;
          }
          if (ch === '\\' && PUNCT_RE.test(source[pos + 1] ?? '') && source[pos + 1] === target) {
            pos += 2;
            matched = true;
            break;
          }
          if (ch === target) {
            pos += 1;
            matched = true;
            break;
          }
          if (loose && looseDrops(source, pos)) {
            pos += 1;
            continue;
          }
          return null;
        }
        if (!matched) return null;
      }
      cuts.push(Math.max(openLen, Math.min(closeStart, pos)));
    }
    while (pos < source.length) {
      if (isScreenFiller(source[pos]) || (loose && looseDrops(source, pos))) pos += 1;
      else return null;
    }
    return cuts;
  };

  const cuts = align(false) ?? align(true);
  if (!cuts) return null;

  // Mark groups, command tokens and their unfinished argument lists as unsplittable.
  const depths = new Int32Array(tex.length + 1);
  const args = []; // Each frame waits for arguments at its opening brace depth.
  let brace = 0;
  let lr = 0;
  let env = 0;
  let scopeStart = Infinity;
  for (let i = 0; i < tex.length;) {
    depths[i] = brace + lr + env + args.length;
    const pending = args[args.length - 1];
    const ch = tex[i];
    if (pending?.brace === brace) {
      if (pending.brackets) {
        if (ch === '[') pending.brackets += 1;
        else if (ch === ']') pending.brackets -= 1;
      } else if (!/\s/.test(ch)) {
        if (pending.star && ch === '*') {
          pending.star = false;
          i += 1;
          continue;
        }
        if (pending.optional && ch === '[') {
          pending.brackets = 1;
          pending.optional = false;
          i += 1;
          continue;
        }
        if (ch === '}') return null;
        pending.star = pending.optional = false;
        if (--pending.remaining === 0) args.pop();
      }
    }
    if (ch === '\\') {
      const rest = tex.slice(i);
      const envM = /^\\(begin|end)\s*\{[^}]+\}/.exec(rest);
      if (envM) {
        env += envM[1] === 'begin' ? 1 : -1;
        if (env < 0) return null;
        for (let k = 1; k < envM[0].length; k++) depths[i + k] = 1;
        i += envM[0].length;
        continue;
      }
      const lrM = /^\\(left|right)(?![a-zA-Z])/.exec(rest);
      if (lrM) {
        lr += lrM[1] === 'left' ? 1 : -1;
        if (lr < 0) return null;
        for (let k = 1; k < lrM[0].length; k++) depths[i + k] = 1;
        i += lrM[0].length;
        continue;
      }
      let len = 2;
      if (i + 1 < tex.length && /[a-zA-Z]/.test(tex[i + 1])) {
        while (i + len < tex.length && /[a-zA-Z]/.test(tex[i + len])) len += 1;
      }
      const command = tex.slice(i + 1, i + len);
      if (depths[i] === 0 && TEX_SCOPE_SWITCHES.has(command)) scopeStart = Math.min(scopeStart, i);
      const remaining = ONE_TEX_ARG.has(command) ? 1 : TWO_TEX_ARGS.has(command) ? 2 : command === 'fcolorbox' ? 3 : 0;
      if (remaining) args.push({ brace, remaining, optional: OPTIONAL_TEX_ARG.has(command), star: command === 'operatorname', brackets: 0 });
      for (let k = 1; k < len && i + k < tex.length; k++) depths[i + k] = 1;
      i += Math.min(len, tex.length - i);
      continue;
    }
    if (ch === '{') brace += 1;
    else if (ch === '}') {
      brace -= 1;
      if (brace < 0) return null;
    }
    i += 1;
  }
  depths[tex.length] = brace + lr + env + args.length;
  if (depths[tex.length] !== 0) return null;

  const pieces = [];
  let prev = openLen;
  for (let k = 0; k < match.segments.length; k++) {
    const end = k === match.segments.length - 1 ? closeStart : cuts[k];
    if (end < prev) return null;
    const cut = end - openLen;
    if (cut < tex.length && (depths[cut] !== 0 || scopeStart < cut)) return null;
    pieces.push({ seg: match.segments[k], tex: source.slice(prev, end).trim() });
    prev = end;
  }

  let left = '';
  for (const { tex: right } of pieces) {
    if (!right) continue;
    if (left && (TEX_BOUND_RIGHT.test(right) || TEX_BOUND_LEFT.test(left))) return null;
    left = right;
  }
  return left ? pieces : null;
}
