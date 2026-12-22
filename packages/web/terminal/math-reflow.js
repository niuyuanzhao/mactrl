// Elastic local region reflow for the web terminal math overlay.
//
// When a non-table prose/list/blockquote band contains a space-starved formula (e.g. a single-row
// `$$...$$` fraction trapped between non-blank lines, a tall inline `\sum`/`\frac`/matrix, a wrapped
// inline formula, or wide raw-TeX horizontal voids), this module re-lays out that local band inside
// `.ws-math-layer` using the terminal's exact font and ANSI styling:
//   1. Horizontal void compaction: raw TeX collapses to natural KaTeX inline width, freeing 1-3 rows.
//   2. Adjacent blank-row borrowing: expands into unclaimed blank rows directly above/below.
//   3. Distant blank-row sliding: pulls safe intervening prose/rule rows into a reachable blank row
//      (with independent up/down backtracking so a bad greedy step never blocks a feasible direction).
//   4. Vertical leading compression: tightens normal line-height slightly inside tight bands.
//   5. Smart math compaction: scales math down to MIN_MATH_SCALE while preserving display mode first
//      (keeping `\tag{}` valid), and only falls back to inline mode when display mode still overflows.
// Every candidate is verified against both vertical and horizontal bounds and must actually render
// every match it claims; if no valid layout exists, null is returned so the caller falls back cleanly.
import { resolveTerminalRowLinks } from './links.js';
import { isScreenFiller } from './math-source.js';

const INPUT_BOX_SCAN_ROWS = 12;

const TABLE_BORDER_RE = /[│┌┐└┘├┤┬┴┼─]/;
const RULE_LINE_RE = /^(?:─{3,}|-{3,}|={3,})$/;
const CHROME_LINE_RE = /^[❯✻∷⎿⏵]/;
const URL_RE = /(?:https?:\/\/|file:\/\/)/i;
const LEAD_ITEM_RE = /^((?:[-*+•‣▪◦⏺]|\d{1,3}[.)]|[a-z]{1,2}[.)])\s+)/;
const CLOSE_PUNCT_PREFIX_RE = /^[，。、；：！？）》」』”’.,;:!?)]+/;
const QUOTE_BAR = '▎';
const DISTANT_SLIDE_ROWS = 8; // try zero-shrink leading tightening before dragging >8 intervening rows
const FIT_EPS = 0.5; // subpixel tolerance so 0.2 px KaTeX descender rounding never steals a blank row
const MIN_MATH_SCALE = 0.78;
const WASTE_COLS = 6;
const ROW_WASTE_COLS = 10;

function isWideFallback(ch) {
  return /[ᄀ-ᅟ⺀-꓏가-힣豈-﫿︰-﹏＀-｠￠-￦]/.test(ch);
}

/**
 * Inspect visible rows `[0 .. contentEnd - 1]` of an xterm buffer and classify structural features
 * (blank, table border, horizontal rule, prompt chrome, clickable link, blockquote bar, list
 * marker, indent, end column, first-token width, and row background).
 */
export function classifyRows(term, contentEnd, theme, readColors) {
  const buf = term.buffer?.active;
  const cols = term.cols ?? 0;
  const topY = buf?.viewportY ?? 0;
  const metas = new Array(contentEnd);
  for (let r = 0; r < contentEnd; r++) {
    const line = buf?.getLine?.(topY + r);
    const text = line?.translateToString?.(true) ?? '';
    const trimmed = text.trim();
    if (!trimmed) {
      let blankBg = theme.bg;
      let coloredBlank = false;
      for (let c = 0; c < cols; c++) {
        const cell = line?.getCell?.(c);
        if (!cell) continue;
        const cbg = readColors(r, c, theme).bg;
        if (cbg !== theme.bg) {
          blankBg = cbg;
          coloredBlank = true;
          break;
        }
      }
      metas[r] = {
        row: r, blank: true, coloredBlank, table: false, rule: false, chrome: false, hasLink: false,
        quoteCol: -1, quoteColor: theme.fg, quoteDim: false, leadCol: 0, bodyCol: 0, hasMarker: false,
        endCol: -1, firstTokenCols: 0, bg: blankBg, canvasBg: blankBg, text,
      };
      continue;
    }
    const rule = RULE_LINE_RE.test(trimmed);
    const table = !rule && TABLE_BORDER_RE.test(trimmed);
    const chrome = CHROME_LINE_RE.test(trimmed);
    let hasLink = URL_RE.test(trimmed);
    let quoteCol = -1;
    let quoteColor = theme.fg;
    let quoteDim = false;
    let leadCol = -1;
    let endCol = -1;
    for (let c = 0; c < cols; c++) {
      const cell = line?.getCell?.(c);
      if (!cell) continue;
      if (cell.extended?.urlId) hasLink = true;
      const w = cell.getWidth?.() ?? 1;
      if (w === 0) continue;
      if (cell.isInvisible?.()) continue;
      const ch = cell.getChars?.() ?? '';
      if (!ch || /\s/.test(ch[0])) continue;
      if (ch[0] === QUOTE_BAR && quoteCol < 0 && leadCol < 0) {
        quoteCol = c;
        quoteColor = readColors(r, c, theme).fg;
        quoteDim = Boolean(cell.isDim?.());
        continue;
      }
      if (leadCol < 0) leadCol = c;
      endCol = c + w - 1;
    }
    if (leadCol < 0) {
      const padBg = cols > 0 ? readColors(r, 0, theme).bg : theme.bg;
      metas[r] = {
        row: r, blank: true, coloredBlank: padBg !== theme.bg, table: false, rule: false, chrome: false, hasLink,
        quoteCol, quoteColor, quoteDim, leadCol: 0, bodyCol: 0, hasMarker: false,
        endCol: -1, firstTokenCols: 0, bg: padBg, canvasBg: padBg, text,
      };
      continue;
    }

    // Determine row background from the dominant printed cell background rather than only `leadCol`,
    // so prose starting with ANSI-highlighted inline code never splits its paragraph or tints the band.
    const bgCounts = new Map();
    const charCols = [];
    const charWidths = [];
    let fromLead = '';
    for (let c = leadCol; c <= endCol; c++) {
      const cell = line?.getCell?.(c);
      if (!cell) continue;
      const w = cell.getWidth?.() ?? 1;
      if (w === 0) continue;
      const invisible = Boolean(cell.isInvisible?.());
      const ch = invisible ? ' ' : (cell.getChars?.() || ' ');
      const cbg = readColors(r, c, theme).bg;
      bgCounts.set(cbg, (bgCounts.get(cbg) ?? 0) + w);
      for (let i = 0; i < ch.length; i++) {
        charCols.push(c);
        charWidths.push(i === 0 ? w : 0);
      }
      fromLead += ch;
    }
    let padBg = null;
    if (leadCol > 0) padBg = readColors(r, 0, theme).bg;
    else if (endCol + 1 < cols) padBg = readColors(r, endCol + 1, theme).bg;
    let bg = theme.bg;
    let bestCount = -1;
    for (const [color, count] of bgCounts) {
      if (count > bestCount || (count === bestCount && (color === padBg || color === theme.bg))) {
        bestCount = count;
        bg = color;
      }
    }
    const canvasBg = bgCounts.size === 1 ? (padBg ?? bg) : bg;

    const mk = LEAD_ITEM_RE.exec(fromLead);
    let bodyCol = leadCol;
    if (mk) {
      const idx = mk[1].length;
      if (idx < charCols.length) {
        bodyCol = charCols[idx];
      } else {
        bodyCol = endCol + 1;
      }
    }
    // First atomic token width measured from actual xterm cell widths.
    let firstTokenCols = 0;
    const trimmedLead = fromLead.trimStart();
    const leadOffset = fromLead.length - trimmedLead.length;
    if (trimmedLead) {
      const firstW = charWidths[leadOffset] || (isWideFallback(trimmedLead[0]) ? 2 : 1);
      if (firstW >= 2) {
        firstTokenCols = firstW;
      } else {
        for (let i = leadOffset; i < fromLead.length; i++) {
          const ch = fromLead[i];
          const w = charWidths[i] ?? 1;
          if (/\s/.test(ch) || w >= 2) break;
          firstTokenCols += w;
        }
      }
    }

    metas[r] = {
      row: r, blank: false, coloredBlank: false, table, rule, chrome, hasLink,
      quoteCol, quoteColor, quoteDim, leadCol, bodyCol, hasMarker: Boolean(mk),
      endCol, firstTokenCols, bg, canvasBg, text,
    };
  }
  return metas;
}

/**
 * True when an inline match benefits from elastic paragraph reflow (either failed to fit in its
 * cells, wrapped across multiple rows, or left a wide horizontal void >= WASTE_COLS).
 */
export function matchNeedsReflow(match, size, cw, ch, minScale, fitScaleFn) {
  if (!match || !size || !(size.w > 0) || !(size.h > 0)) return false;
  if (match.item.display) {
    const rows = match.segments[match.segments.length - 1].row - match.segments[0].row + 1;
    const scale = fitScaleFn(Math.max(1, 200) * cw, rows * ch, size.w, size.h, 1.21);
    return scale < minScale;
  }
  if (match.segments.length > 1) return true;
  const seg = match.segments[0];
  const boxW = (seg.col1 - seg.col0 + 1) * cw;
  const scale = fitScaleFn(boxW, ch, size.w, size.h, 1.21);
  if (scale < minScale) return true;
  const renderedW = size.w * scale;
  return boxW - renderedW >= WASTE_COLS * cw;
}

/**
 * Horizontal blank columns wasted by a single-row inline formula (`rawCols - renderedCols`), used
 * to detect rows whose cumulative void across multiple formulas warrants local reflow.
 */
export function inlineWasteCols(match, size, cw, ch, fitScaleFn) {
  if (!match || match.item?.display || match.segments.length !== 1 || !size || !(size.w > 0) || !(size.h > 0) || !(cw > 0)) {
    return 0;
  }
  const seg = match.segments[0];
  const boxW = (seg.col1 - seg.col0 + 1) * cw;
  const scale = fitScaleFn(boxW, ch, size.w, size.h, 1.21);
  return Math.max(0, (boxW - size.w * scale) / cw);
}

export { ROW_WASTE_COLS };

function rowEligible(meta) {
  return Boolean(meta && !meta.blank && !meta.table && !meta.rule && !meta.chrome);
}

function isBorrowableBlank(meta, band, claimedRows, protectedRows) {
  if (!meta || !meta.blank || meta.coloredBlank) return false;
  if (claimedRows?.has?.(meta.row) || protectedRows?.has?.(meta.row)) return false;
  if (meta.quoteCol >= 0 && band && meta.quoteCol !== band.quoteCol) return false;
  if (band?.bg != null && meta.bg !== band.bg && meta.canvasBg !== band.bg) return false;
  return true;
}

/**
 * Group non-table rows with formulas into logical paragraphs and contiguous elastic bands.
 * Enforces ownership closure: multi-row display interior blanks are protected from borrowing, and
 * no emitted band ever covers only part of a multi-row formula.
 */
export function planReflowBands(metas, matches, triggerMatches, termCols, { hardFailMatches = null } = {}) {
  const contentEnd = metas.length;
  const displayRowToMatch = new Map();
  const displayOwnedRows = new Set();
  const matchRows = new Set();
  const triggerRows = new Set();
  const wrappedJoinRows = new Set();
  const markerOverlapsFormula = new Set();
  const rowLeadFormulaCols = new Map();

  for (const m of matches) {
    // A multi-row display formula may contain blank rows in between its first and last segment.
    const isOwnedDisplay = Boolean(m.item.display && m.ownsRows);
    const ok = isOwnedDisplay
      ? m.segments.every((s) => s.row >= 0 && s.row < contentEnd && rowEligible(metas[s.row]))
      : m.segments.every((s) => s.row >= 0 && s.row < contentEnd && rowEligible(metas[s.row]));
    if (!ok) continue;
    for (let i = 0; i < m.segments.length; i++) {
      const seg = m.segments[i];
      matchRows.add(seg.row);
      if (triggerMatches.has(m)) triggerRows.add(seg.row);
      if (i > 0) wrappedJoinRows.add(seg.row);
      if (metas[seg.row].hasMarker && seg.col0 < metas[seg.row].bodyCol) {
        markerOverlapsFormula.add(seg.row);
      }
      if (seg.col0 === metas[seg.row].leadCol) {
        const spanW = seg.col1 - seg.col0 + 1;
        rowLeadFormulaCols.set(seg.row, Math.max(rowLeadFormulaCols.get(seg.row) ?? 0, spanW));
      }
    }
    if (isOwnedDisplay) {
      const r0 = m.segments[0].row;
      const r1 = m.segments[m.segments.length - 1].row;
      for (let r = r0; r <= r1; r++) {
        displayRowToMatch.set(r, m);
        displayOwnedRows.add(r);
      }
    }
  }
  if (!triggerRows.size) return { bands: [], bandMatches: new Set(), displayOwnedRows };

  // Estimate the page prose wrap column from non-display prose rows so an unwrapped raw `$$...$$`
  // line never inflates wrapCols and breaks paragraph wrap detection across the rest of the page.
  let proseMaxEnd = 0;
  let anyMaxEnd = 0;
  for (const mt of metas) {
    if (!rowEligible(mt)) continue;
    if (mt.endCol > anyMaxEnd) anyMaxEnd = mt.endCol;
    if (!displayRowToMatch.has(mt.row) && mt.endCol > proseMaxEnd) proseMaxEnd = mt.endCol;
  }
  const wrapCols = Math.min(termCols, Math.max(48, (proseMaxEnd || anyMaxEnd) + 1));

  // Build paragraph items across all eligible rows so adjacent items can pack cleanly.
  const items = [];
  const rowToItem = new Map();
  let r = 0;
  while (r < contentEnd) {
    const dm = displayRowToMatch.get(r);
    if (dm) {
      const mt = metas[r];
      const r1 = dm.segments[dm.segments.length - 1].row;
      const firstSegCol0 = dm.segments[0].col0;
      const markerEndCol = firstSegCol0 > mt.leadCol ? firstSegCol0 - 1 : -1;
      const it = {
        kind: 'display', match: dm, r0: r, r1, rows: [],
        quoteCol: mt.quoteCol, quoteColor: mt.quoteColor, quoteDim: mt.quoteDim,
        leadCol: mt.leadCol, markerEndCol, bg: mt.bg, canvasBg: mt.canvasBg ?? mt.bg,
        hasMatch: true, triggered: triggerMatches.has(dm),
      };
      for (let k = r; k <= r1; k++) {
        it.rows.push(k);
        rowToItem.set(k, it);
      }
      items.push(it);
      r = r1 + 1;
      continue;
    }
    const mt = metas[r];
    if (!rowEligible(mt)) {
      r += 1;
      continue;
    }
    const startHasMarker = mt.hasMarker && !markerOverlapsFormula.has(r);
    const startBodyCol = startHasMarker ? mt.bodyCol : mt.leadCol;
    const pRows = [r];
    const pMetas = [mt];
    let hasMatch = matchRows.has(r);
    let triggered = triggerRows.has(r);
    let next = r + 1;
    while (next < contentEnd) {
      const nm = metas[next];
      if (!rowEligible(nm) || displayRowToMatch.has(next)) break;
      const prevM = pMetas[pMetas.length - 1];
      const hardWrap = nm.quoteCol < 0 && nm.leadCol === 0 && prevM.endCol >= termCols - 2;
      const joinWrap = wrappedJoinRows.has(next);
      const nextHasMarker = nm.hasMarker && !markerOverlapsFormula.has(next);
      const bgOk = nm.bg === mt.bg || (joinWrap && (nm.canvasBg ?? nm.bg) === (mt.canvasBg ?? mt.bg));
      if ((nm.quoteCol !== mt.quoteCol && !hardWrap && !joinWrap) || !bgOk || (nextHasMarker && !joinWrap)) break;
      if (nm.leadCol < startBodyCol - 1 && !joinWrap && !hardWrap) break;
      const nextAtomic = Math.max(nm.firstTokenCols, rowLeadFormulaCols.get(next) ?? 0);
      const wrapped = joinWrap
        || hardWrap
        || (prevM.endCol + 1 + nextAtomic >= wrapCols - 2);
      if (!wrapped) break;
      pRows.push(next);
      pMetas.push(nm);
      if (matchRows.has(next)) hasMatch = true;
      if (triggerRows.has(next)) triggered = true;
      next += 1;
    }
    const it = {
      kind: 'prose', rows: pRows, metas: pMetas, r0: r, r1: pRows[pRows.length - 1],
      quoteCol: mt.quoteCol, quoteColor: mt.quoteColor, quoteDim: mt.quoteDim, leadCol: mt.leadCol, bodyCol: startBodyCol,
      bg: mt.bg, canvasBg: mt.canvasBg ?? mt.bg, hasMatch, triggered,
    };
    for (const pr of pRows) rowToItem.set(pr, it);
    items.push(it);
    r = next;
  }

  // Group contiguous blockquote items into one unified band; outside blockquotes keep each
  // paragraph/list item as its own independent band so scrolling across edges never chains huge
  // multi-item blocks together (fitBandVertically still slides neighbours into blanks when needed).
  const rawBands = [];
  for (const it of items) {
    const prev = rawBands[rawBands.length - 1];
    const mergeQuote = prev && prev.quoteCol >= 0 && it.quoteCol === prev.quoteCol
      && it.r0 === prev.r1 + 1 && it.bg === prev.bg;
    if (mergeQuote) {
      prev.items.push(it);
      prev.r1 = it.r1;
      prev.triggered ||= it.triggered;
    } else {
      rawBands.push({
        r0: it.r0, r1: it.r1, items: [it], bg: it.bg, canvasBg: it.canvasBg ?? it.bg,
        quoteCol: it.quoteCol, triggered: it.triggered,
      });
    }
  }

  // Match-span closure: if any match spans adjacent rawBands with compatible canvas background and
  // no ineligible gap rows between them, fuse those bands so no match is ever split across a boundary.
  let merged = true;
  while (merged) {
    merged = false;
    for (const m of matches) {
      if (m.segments.length < 2) continue;
      let firstIdx = -1;
      let lastIdx = -1;
      for (let bi = 0; bi < rawBands.length; bi++) {
        const rb = rawBands[bi];
        if (m.segments.some((s) => s.row >= rb.r0 && s.row <= rb.r1)) {
          if (firstIdx < 0) firstIdx = bi;
          lastIdx = bi;
        }
      }
      if (firstIdx < 0 || firstIdx === lastIdx) continue;
      const base = rawBands[firstIdx];
      let contiguous = true;
      for (let bi = firstIdx + 1; bi <= lastIdx; bi++) {
        const prev = rawBands[bi - 1];
        const cur = rawBands[bi];
        if (cur.r0 !== prev.r1 + 1 || cur.canvasBg !== base.canvasBg) {
          contiguous = false;
          break;
        }
      }
      if (!contiguous) continue;
      for (let bi = firstIdx + 1; bi <= lastIdx; bi++) {
        base.items.push(...rawBands[bi].items);
        base.r1 = rawBands[bi].r1;
        base.triggered ||= rawBands[bi].triggered;
      }
      rawBands.splice(firstIdx + 1, lastIdx - firstIdx);
      merged = true;
      break;
    }
  }

  const bands = [];
  const bandMatches = new Set();
  for (const b of rawBands) {
    if (!b.triggered) continue;
    b.r0 = b.items[0].r0;
    b.r1 = b.items[b.items.length - 1].r1;
    b.wrapCols = wrapCols;
    b.itemsByRow = rowToItem;
    b.allMatches = matches;
    b.displayOwnedRows = displayOwnedRows;
    const bMatchList = [];
    let hasPartialOverlap = false;
    for (const m of matches) {
      const anyIn = m.segments.some((s) => s.row >= b.r0 && s.row <= b.r1);
      if (!anyIn) continue;
      const allIn = m.segments.every((s) => s.row >= b.r0 && s.row <= b.r1);
      if (!allIn) {
        hasPartialOverlap = true;
        break;
      }
      bMatchList.push(m);
    }
    // Never emit a band whose opaque cover would cross a formula it cannot wholly own.
    if (hasPartialOverlap || !bMatchList.length) continue;
    const topClipped = b.r0 === 0
      && b.items[0].kind !== 'display'
      && !(metas[0].hasMarker && !markerOverlapsFormula.has(0))
      && (metas[0].leadCol >= 4 || metas[0].quoteCol >= 0);
    const botClipped = b.r1 === contentEnd - 1
      && b.items[b.items.length - 1].kind !== 'display'
      && (metas[b.r1].endCol >= wrapCols * 0.68 || metas[b.r1].quoteCol >= 0);
    const hasHardFail = !hardFailMatches || bMatchList.some((m) => hardFailMatches.has(m));
    if ((topClipped || botClipped) && !hasHardFail) continue;
    for (const m of bMatchList) bandMatches.add(m);
    b.matches = bMatchList;
    bands.push(b);
  }
  return { bands, bandMatches, displayOwnedRows };
}

/**
 * Locate the top row of a bottom input box (e.g., Claude Code's `──── / ❯ / ────` frame) within
 * the bottom `scanRows` of a `rows`-tall pane, without letting standalone Markdown horizontal rules
 * in conversation prose clip content below them.
 */
export function detectInputBoxEnd(rows, infoAt, scanRows = INPUT_BOX_SCAN_ROWS) {
  const start = Math.max(0, rows - scanRows);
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

/** Fast text-only input-box boundary detector shared by math overlay and native touch selection. */
export function detectContentEndFromText(textAt, rows, cols, scanRows = INPUT_BOX_SCAN_ROWS) {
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
  }, scanRows);
}

/**
 * Infer the dominant integer viewport scroll shift (`curRow - prevRow`) between two consecutive
 * screen snapshots of content rows. Returns `0` when no clear, unique scroll shift occurred.
 */
export function detectScrollDelta(prevLines, curLines, where) {
  if (!Array.isArray(prevLines) || !prevLines.length || !Array.isArray(curLines) || !curLines.length) return 0;
  const prevFreq = new Map();
  for (let r = 0; r < prevLines.length; r++) {
    const t = prevLines[r];
    if (!t || !t.trim()) continue;
    prevFreq.set(t, (prevFreq.get(t) ?? 0) + 1);
  }
  let uniquePrev = 0;
  const votes = new Map();
  for (let r = 0; r < prevLines.length; r++) {
    const t = prevLines[r];
    if (!t || !t.trim() || prevFreq.get(t) > 2) continue;
    uniquePrev += 1;
    const curRows = where.get(t);
    if (!curRows || curRows.length > 2) continue;
    const seenK = new Set();
    for (let j = 0; j < curRows.length; j++) {
      const k = curRows[j] - r;
      if (seenK.has(k)) continue;
      seenK.add(k);
      votes.set(k, (votes.get(k) ?? 0) + 1);
    }
  }
  if (!uniquePrev) return 0;
  const zeroVotes = votes.get(0) ?? 0;
  let bestK = 0;
  let bestVotes = 0;
  let secondVotes = 0;
  for (const [k, count] of votes) {
    if (k === 0) continue;
    if (count > bestVotes) {
      secondVotes = bestVotes;
      bestK = k;
      bestVotes = count;
    } else if (count === bestVotes) {
      secondVotes = count;
    } else if (count > secondVotes) {
      secondVotes = count;
    }
  }
  if (!bestVotes || bestVotes <= zeroVotes || bestVotes === secondVotes) return 0;
  const minVotes = uniquePrev <= 2 ? uniquePrev : Math.max(2, Math.ceil(Math.min(uniquePrev, 9) / 3));
  return bestVotes >= minVotes ? bestK : 0;
}

const LINK_IDS = new WeakMap();

/**
 * Read clickable link ranges on viewport row `row` from xterm's link providers (sharing the exact
 * provider resolution contract with `links.js`) plus `_oscLinkService` fallback.
 * Returns `[{ col0, col1, text, osc }]` in 0-based terminal columns.
 */
export function readRowLinks(term, row) {
  const buf = term?.buffer?.active;
  const cols = term?.cols ?? 0;
  if (!buf || !(cols > 0)) return [];
  const y0 = (buf.viewportY ?? 0) + row;
  const y1 = y0 + 1; // xterm link providers use 1-based buffer row coordinates
  const out = [];
  const covered = (c0, c1) => out.some((x) => c0 <= x.col1 && c1 >= x.col0);
  const providerLinks = resolveTerminalRowLinks(term, y1);
  for (const link of providerLinks) {
    const range = link?.range;
    if (!range || !link.text || y1 < range.start.y || y1 > range.end.y) continue;
    const col0 = range.start.y < y1 ? 0 : Math.max(0, range.start.x - 1);
    const col1 = range.end.y > y1 ? cols - 1 : Math.min(cols - 1, range.end.x - 1);
    if (col0 <= col1 && !covered(col0, col1)) {
      const text = String(link.text);
      const entry = { col0, col1, text, osc: false };
      LINK_IDS.set(entry, `p:${range.start.y}:${range.start.x}:${range.end.y}:${range.end.x}:${text}`);
      out.push(entry);
    }
  }
  const line = buf.getLine?.(y0);
  if (line) {
    const oscSvc = term?._core?._oscLinkService;
    let curId = 0;
    let curStart = -1;
    const flushOsc = (endCol) => {
      if (!curId || curStart < 0 || endCol < curStart) return;
      const uri = oscSvc?.getLinkData?.(curId)?.uri;
      // Only mark an existing provider span as OSC when it spans the same range and target;
      // otherwise emit the true OSC-8 URI for uncovered cells without corrupting provider targets.
      const exactExisting = out.find((x) => x.col0 === curStart && x.col1 === endCol && (!uri || x.text === String(uri)));
      if (exactExisting) {
        exactExisting.osc = true;
        return;
      }
      if (!uri) return;
      const uriText = String(uri);
      // Emit uncovered sub-intervals of [curStart..endCol].
      let segStart = curStart;
      for (let c = curStart; c <= endCol + 1; c++) {
        const blocked = c > endCol || covered(c, c);
        if (blocked) {
          if (segStart < c) {
            const entry = { col0: segStart, col1: c - 1, text: uriText, osc: true };
            LINK_IDS.set(entry, `osc:${curId}:${uriText}`);
            out.push(entry);
          }
          segStart = c + 1;
        }
      }
    };
    for (let c = 0; c < cols; c++) {
      const cell = line.getCell?.(c);
      const id = cell?.extended?.urlId || 0;
      if (id !== curId) {
        flushOsc(c - 1);
        curId = id;
        curStart = id ? c : -1;
      }
    }
    flushOsc(cols - 1);
  }
  return out.sort((a, b) => a.col0 - b.col0);
}

/** Stable signature of all clickable link targets across `rows` (detects same-label URI changes). */
export function rowLinksSignature(term, rows) {
  const parts = [];
  for (const r of rows) {
    if (r < 0 || r >= (term?.rows ?? 0)) continue;
    const links = readRowLinks(term, r);
    if (!links.length) continue;
    parts.push(`${r}:${links.map((l) => `${l.col0}-${l.col1}=${l.text}`).join(',')}`);
  }
  return parts.join('|');
}

function linkAtCol(links, col) {
  for (let i = 0; i < links.length; i++) {
    const l = links[i];
    if (col >= l.col0 && col <= l.col1) return l;
  }
  return null;
}

function readCellRuns(term, row, colStart, colEnd, theme, readColors, trimTrailing, rowLinks = []) {
  const buf = term.buffer?.active;
  const line = buf?.getLine?.((buf.viewportY ?? 0) + row);
  if (!line || colStart > colEnd) return [];
  const runs = [];
  let cur = null;
  for (let c = colStart; c <= colEnd; c++) {
    const cell = line.getCell?.(c);
    if (!cell) continue;
    const w = cell.getWidth?.() ?? 1;
    if (w === 0) continue;
    const invisible = Boolean(cell.isInvisible?.());
    const ch = invisible ? ' ' : (cell.getChars?.() || ' ');
    const { fg, bg } = readColors(row, c, theme);
    const bold = !invisible && Boolean(cell.isBold?.());
    const italic = !invisible && Boolean(cell.isItalic?.());
    const dim = !invisible && Boolean(cell.isDim?.());
    const underline = !invisible && Boolean(cell.isUnderline?.());
    const strikethrough = !invisible && Boolean(cell.isStrikethrough?.());
    const link = !invisible && rowLinks.length ? linkAtCol(rowLinks, c) : null;
    const linkText = link?.text ?? '';
    const linkOsc = Boolean(link?.osc);
    const linkId = link ? (LINK_IDS.get(link) ?? `${row}:${link.col0}-${link.col1}:${linkText}`) : '';
    const key = `${fg}|${bg}|${bold ? 1 : 0}${italic ? 1 : 0}${dim ? 1 : 0}${underline ? 1 : 0}${strikethrough ? 1 : 0}|${linkId}`;
    if (cur && cur.key === key) cur.text += ch;
    else {
      cur = { key, text: ch, fg, bg, bold, italic, dim, underline, strikethrough, linkText, linkOsc, linkId };
      runs.push(cur);
    }
  }
  if (trimTrailing) {
    while (runs.length && !runs[runs.length - 1].text.trimEnd()) runs.pop();
    if (runs.length) runs[runs.length - 1].text = runs[runs.length - 1].text.trimEnd();
  }
  return runs;
}

function appendRuns(doc, parent, runs, theme, linkEls = null) {
  for (const r of runs) {
    if (!r.text) continue;
    const sp = doc.createElement('span');
    sp.textContent = r.text;
    if (r.fg !== theme.fg) sp.style.color = r.fg;
    if (r.bg !== theme.bg) sp.style.background = r.bg;
    if (r.bold) sp.style.fontWeight = '700';
    if (r.italic) sp.style.fontStyle = 'italic';
    if (r.dim) sp.style.opacity = '0.65';
    if (r.linkText) {
      sp.className = r.linkOsc ? 'ws-math-link is-osc' : 'ws-math-link';
      sp.setAttribute?.('data-link', r.linkText);
      if (r.strikethrough) sp.style.textDecoration = 'underline dotted line-through';
      if (linkEls) linkEls.push({ el: sp, text: r.linkText, linkId: r.linkId || r.linkText });
    } else if (r.underline && r.strikethrough) {
      sp.style.textDecoration = 'underline line-through';
    } else if (r.underline) {
      sp.style.textDecoration = 'underline';
    } else if (r.strikethrough) {
      sp.style.textDecoration = 'line-through';
    }
    parent.appendChild(sp);
  }
}

/**
 * Build the DOM for an elastic reflow band (including any extra slid prose/rule rows).
 * Returns `{ block, inner, matchEls, linkEls, renderedMatches }` where `renderedMatches` is the
 * authoritative list of matches actually rendered into `matchEls`.
 */
export function buildBandDOM({
  doc, term, band, theme, cw, ch, fontPx, readColors, renderMath, axisCol = null,
  compactDisplay = false, lineHeightPx = ch, displayPadPx = 2, mathScale = 1,
}) {
  const block = doc.createElement('div');
  block.className = 'ws-math-block';
  block.style.background = band.bg || theme.bg;
  block.style.color = theme.fg;
  if (term?.options?.fontFamily) block.style.fontFamily = term.options.fontFamily;
  block.style.fontSize = `${fontPx}px`;
  block.style.lineHeight = `${lineHeightPx}px`;
  const termCols = term.cols ?? 0;
  block.style.width = `${termCols * cw}px`;

  // Keep reflowed prose width anchored to the page's actual prose wrap width (ignoring unwrapped
  // raw `$$...$$` display rows) so prose matches surrounding non-reflowed paragraphs uniformly.
  let bandMaxEnd = band.wrapCols ?? termCols;
  for (const it of band.items) {
    if (it.kind === 'display') continue;
    if (it.metas) {
      for (const m of it.metas) {
        if (m.endCol + 1 > bandMaxEnd) bandMaxEnd = m.endCol + 1;
      }
    } else if (it.endCol != null && it.endCol + 1 > bandMaxEnd) {
      bandMaxEnd = it.endCol + 1;
    }
  }
  const contentCols = Math.min(termCols, Math.max(48, bandMaxEnd));

  const inner = doc.createElement('div');
  inner.className = 'ws-math-flow-inner';
  inner.style.width = `${contentCols * cw}px`;

  const byRow = new Map();
  for (const m of band.matches) {
    for (const s of m.segments) {
      const list = byRow.get(s.row) ?? [];
      list.push({ match: m, seg: s });
      byRow.set(s.row, list);
    }
  }

  const matchEls = [];
  const linkEls = [];
  const emittedMatch = new Set();
  const linkCache = new Map();
  const linksForRow = (row) => {
    if (!linkCache.has(row)) linkCache.set(row, readRowLinks(term, row));
    return linkCache.get(row);
  };

  const appendRowInlineSegments = (container, r, startCol, endCol, rowLinks, trimEnd, state) => {
    const rowMatches = (byRow.get(r) ?? []).slice().sort((a, b) => a.seg.col0 - b.seg.col0);
    let curCol = startCol;
    let rmIdx = 0;
    while (rmIdx < rowMatches.length && rowMatches[rmIdx].seg.col0 === curCol && emittedMatch.has(rowMatches[rmIdx].match)) {
      curCol = rowMatches[rmIdx].seg.col1 + 1;
      rmIdx += 1;
    }
    if (state.isContinuation && rmIdx === 0 && state.lastWasAscii && curCol <= endCol) {
      const peek = readCellRuns(term, r, curCol, Math.min(curCol + 1, endCol), theme, readColors, false);
      const firstCh = peek[0]?.text?.[0] ?? '';
      if (firstCh && /[A-Za-z0-9$([\-+]/.test(firstCh)) {
        container.appendChild(doc.createTextNode(' '));
        state.lastMathEl = null;
      }
    }
    const appendRunsWithGlue = (runs) => {
      if (state.lastMathEl && runs.length) {
        let nobr = null;
        for (let ri = 0; ri < runs.length; ri++) {
          const pm = CLOSE_PUNCT_PREFIX_RE.exec(runs[ri].text);
          if (!pm) break;
          if (!nobr) {
            nobr = doc.createElement('span');
            nobr.className = 'ws-math-nobr';
            state.lastMathEl.parentNode?.insertBefore?.(nobr, state.lastMathEl);
            nobr.appendChild(state.lastMathEl);
          }
          const punct = pm[0];
          appendRuns(doc, nobr, [{ ...runs[ri], text: punct }], theme, linkEls);
          runs[ri] = { ...runs[ri], text: runs[ri].text.slice(punct.length) };
          if (runs[ri].text.length > 0) break;
        }
      }
      state.lastMathEl = null;
      const nonEmpty = runs.filter((x) => x.text.length > 0);
      appendRuns(doc, container, nonEmpty, theme, linkEls);
      return nonEmpty;
    };

    for (; rmIdx < rowMatches.length; rmIdx++) {
      const rm = rowMatches[rmIdx];
      if (rm.seg.col0 > curCol) {
        const runs = readCellRuns(term, r, curCol, rm.seg.col0 - 1, theme, readColors, false, rowLinks);
        const kept = appendRunsWithGlue(runs);
        const tail = kept[kept.length - 1]?.text ?? '';
        if (tail) state.lastWasAscii = /[A-Za-z0-9,.;:!?)]$/.test(tail.trimEnd());
      }
      if (!emittedMatch.has(rm.match)) {
        emittedMatch.add(rm.match);
        const body = renderMath(rm.match.item.tex, false, fontPx);
        if (!body) return false;
        body.className = 'ws-math-inline-katex';
        if (mathScale !== 1) body.style.fontSize = `${fontPx * mathScale}px`;
        container.appendChild(body);
        matchEls.push({ match: rm.match, el: body });
        state.lastMathEl = body;
        state.lastWasAscii = true;
      }
      curCol = rm.seg.col1 + 1;
    }
    if (curCol <= endCol) {
      const runs = readCellRuns(term, r, curCol, endCol, theme, readColors, trimEnd, rowLinks);
      const kept = appendRunsWithGlue(runs);
      const tail = kept[kept.length - 1]?.text ?? '';
      if (tail) state.lastWasAscii = /[A-Za-z0-9,.;:!?)]$/.test(tail);
    }
    return true;
  };

  for (const item of band.items) {
    if (item.kind === 'rule' || item.kind === 'raw') {
      const lineDiv = doc.createElement('div');
      lineDiv.className = 'ws-math-raw-row';
      lineDiv.style.paddingLeft = `${item.leadCol * cw}px`;
      const rowLinks = linksForRow(item.r0);
      if (item.kind === 'raw' && byRow.has(item.r0)) {
        const ok = appendRowInlineSegments(
          lineDiv, item.r0, item.leadCol, item.endCol, rowLinks, true,
          { isContinuation: false, lastWasAscii: false, lastMathEl: null },
        );
        if (!ok) return null;
      } else {
        const runs = readCellRuns(term, item.r0, item.leadCol, item.endCol, theme, readColors, true, rowLinks);
        appendRuns(doc, lineDiv, runs, theme, linkEls);
      }
      inner.appendChild(lineDiv);
      continue;
    }
    if (item.kind === 'display') {
      const wrap = doc.createElement('div');
      wrap.className = 'ws-math-disp-row';
      if (displayPadPx !== 2) wrap.style.padding = `${displayPadPx}px 0`;
      const leftPad = item.quoteCol >= 0 ? (item.quoteCol + 2) * cw : item.leadCol * cw;
      if (item.quoteCol >= 0) {
        wrap.classList.add('has-quote');
        const bar = doc.createElement('div');
        bar.className = 'ws-math-quote-bar';
        bar.style.left = `${item.quoteCol * cw}px`;
        bar.style.background = item.quoteColor;
        if (item.quoteDim) bar.style.opacity = '0.5';
        wrap.appendChild(bar);
      }
      if (item.markerEndCol != null && item.markerEndCol >= item.leadCol) {
        wrap.classList.add('has-quote');
        const leadEl = doc.createElement('span');
        leadEl.className = 'ws-math-lead';
        leadEl.style.position = 'absolute';
        leadEl.style.left = `${item.leadCol * cw}px`;
        const leadRuns = readCellRuns(
          term, item.r0, item.leadCol, item.markerEndCol, theme, readColors, false, linksForRow(item.r0),
        );
        appendRuns(doc, leadEl, leadRuns, theme, linkEls);
        wrap.appendChild(leadEl);
      }
      if (leftPad > 0) wrap.style.paddingLeft = `${leftPad}px`;
      if (axisCol !== null) {
        const maxW = termCols * cw;
        const axisW = Math.round(axisCol * 2 * cw - leftPad);
        const targetWidth = Math.min(maxW, Math.max(leftPad + 120, axisW));
        wrap.style.width = `${targetWidth}px`;
        wrap.style.maxWidth = `${maxW}px`;
      }
      const displayMode = !compactDisplay;
      const body = renderMath(item.match.item.tex, displayMode, fontPx);
      if (!body) return null;
      body.className = 'ws-math-disp-body';
      if (mathScale !== 1) body.style.fontSize = `${fontPx * mathScale}px`;
      wrap.appendChild(body);
      inner.appendChild(wrap);
      emittedMatch.add(item.match);
      matchEls.push({ match: item.match, el: body });
      continue;
    }

    const para = doc.createElement('div');
    para.className = 'ws-math-para';
    if (item.quoteCol >= 0) {
      para.classList.add('has-quote');
      const bar = doc.createElement('div');
      bar.className = 'ws-math-quote-bar';
      bar.style.left = `${item.quoteCol * cw}px`;
      bar.style.background = item.quoteColor;
      if (item.quoteDim) bar.style.opacity = '0.5';
      para.appendChild(bar);
    }
    const rowBox = doc.createElement('div');
    rowBox.className = 'ws-math-para-row';
    rowBox.style.paddingLeft = `${item.leadCol * cw}px`;

    const leadW = Math.max(0, item.bodyCol - item.leadCol);
    if (leadW > 0) {
      const leadEl = doc.createElement('span');
      leadEl.className = 'ws-math-lead';
      leadEl.style.width = `${leadW * cw}px`;
      const leadRuns = readCellRuns(
        term, item.rows[0], item.leadCol, item.bodyCol - 1, theme, readColors, false, linksForRow(item.rows[0]),
      );
      appendRuns(doc, leadEl, leadRuns, theme, linkEls);
      rowBox.appendChild(leadEl);
    }

    const textEl = doc.createElement('div');
    textEl.className = 'ws-math-text';
    const state = { isContinuation: false, lastWasAscii: false, lastMathEl: null };

    for (let i = 0; i < item.rows.length; i++) {
      const r = item.rows[i];
      const meta = item.metas[i];
      const rowLinks = linksForRow(r);
      const startCol = i === 0 ? item.bodyCol : meta.leadCol;
      const endCol = meta.endCol;
      state.isContinuation = i > 0;
      const ok = appendRowInlineSegments(textEl, r, startCol, endCol, rowLinks, true, state);
      if (!ok) return null;
    }
    rowBox.appendChild(textEl);
    para.appendChild(rowBox);
    inner.appendChild(para);
  }

  // Invariant: every match declared on the band must actually have been rendered.
  const renderedMatches = matchEls.map((e) => e.match);
  if (band.matches.some((m) => !emittedMatch.has(m))) return null;

  block.appendChild(inner);
  return { block, inner, matchEls, linkEls, renderedMatches };
}

function canSlideRow(meta, claimedRows, protectedRows, bandBg) {
  return Boolean(meta && !claimedRows.has(meta.row) && !protectedRows?.has?.(meta.row)
    && !meta.table && !meta.chrome && !meta.coloredBlank
    && (bandBg == null || meta.bg === bandBg || meta.canvasBg === bandBg));
}

/**
 * Find the nearest unclaimed blank row across the visible page (up to `maxSteps`, defaulting to
 * `metas.length`) in direction `dir` (+1 down, -1 up) where every intervening row can safely be
 * slid inside the band (non-table, non-chrome, unclaimed, compatible background).
 */
export function findSlidableBlank(
  metas, startRow, dir, claimedRows, bandBg = null, maxSteps = metas.length,
  { protectedRows = null, quoteCol = -1 } = {},
) {
  const limit = Math.max(0, Math.min(maxSteps, metas.length));
  const bandRef = { bg: bandBg, quoteCol };
  for (let step = 1; step <= limit; step++) {
    const r = startRow + dir * step;
    if (r < 0 || r >= metas.length) return -1;
    if (claimedRows.has(r) || protectedRows?.has?.(r)) return -1;
    const mt = metas[r];
    if (mt.blank) return isBorrowableBlank(mt, bandRef, claimedRows, protectedRows) ? r : -1;
    if (!canSlideRow(mt, claimedRows, protectedRows, bandBg)) return -1;
  }
  return -1;
}

/**
 * Fit an already-attached reflow band into vertical (and optional horizontal) space using an
 * immutable 2D elastic solver:
 *   1. Own rows `[r0..r1]`
 *   2. Adjacent unclaimed blank rows (`bottom + 1`, `top - 1`)
 *   3. Full-page blank borrowing with independent up/down backtracking so an unhelpful greedy step
 *      in one direction never blocks a feasible layout in the opposite direction
 *   4. Tight leading (still 100% math size)
 *   5. Math scaling keeping displayMode=true first (preserving `\tag{}`), falling back to
 *      compactDisplay only if displayMode still overflows
 * Returns `{ top, bottom, availH, built, items, matches }` or `null` if content would still clip.
 */
export function fitBandVertically({
  band, built, layer, metas, ch, fontPx, claimedRows, measureHeight, rebuild, allowCompact = true,
  measureWidth = null, maxWidth = Infinity, protectedRows = null,
}) {
  const displayProtected = protectedRows ?? band.displayOwnedRows ?? null;
  const checkWidth = typeof measureWidth === 'function' && Number.isFinite(maxWidth) && maxWidth > 0;
  const measureBox = (candBuilt) => {
    const h = measureHeight(candBuilt.inner);
    const w = checkWidth ? measureWidth(candBuilt.inner) : 0;
    return { h, w };
  };
  const fitsDims = (h, w, availH) => (
    h > 0 && h <= availH + FIT_EPS && (!checkWidth || !(w > 0) || w <= maxWidth + FIT_EPS)
  );
  const attachHidden = (candBuilt) => {
    candBuilt.block.style.visibility = 'hidden';
    layer.appendChild(candBuilt.block);
    return measureBox(candBuilt);
  };

  const initDims = measureBox(built);
  if (!(initDims.h > 0)) {
    built.block.remove();
    return null;
  }

  const borrowAdjacent = (state) => {
    let { top, bottom, availH } = state;
    let grew = true;
    while (!fitsDims(state.needH, state.needW, availH) && grew) {
      grew = false;
      if (bottom + 1 < metas.length && isBorrowableBlank(metas[bottom + 1], band, claimedRows, displayProtected)) {
        bottom += 1;
        availH = (bottom - top + 1) * ch;
        grew = true;
      }
      if (!fitsDims(state.needH, state.needW, availH)
          && top - 1 >= 0 && isBorrowableBlank(metas[top - 1], band, claimedRows, displayProtected)) {
        top -= 1;
        availH = (bottom - top + 1) * ch;
        grew = true;
      }
    }
    return { ...state, top, bottom, availH };
  };

  let initState = borrowAdjacent({
    top: band.r0,
    bottom: band.r1,
    availH: (band.r1 - band.r0 + 1) * ch,
    items: band.items.slice(),
    matches: band.matches.slice(),
    built,
    needH: initDims.h,
    needW: initDims.w,
  });

  const finalize = (state) => {
    band.items = state.items;
    band.matches = state.matches;
    return {
      top: state.top,
      bottom: state.bottom,
      availH: state.availH,
      built: state.built,
      items: state.items,
      matches: state.matches,
    };
  };

  if (fitsDims(initState.needH, initState.needW, initState.availH)) {
    return finalize(initState);
  }

  const tightLineH = Math.max(fontPx + 0.5, ch - 1.5);
  const tryVariantOn = (state, opts) => {
    const candBand = { ...band, items: state.items, matches: state.matches };
    const nextBuilt = rebuild(candBand, opts);
    if (!nextBuilt) return null;
    const dims = attachHidden(nextBuilt);
    if (fitsDims(dims.h, dims.w, state.availH)) {
      return { ...state, built: nextBuilt, needH: dims.h, needW: dims.w };
    }
    nextBuilt.block.remove();
    return null;
  };

  const buildSlideCandidate = (state, dir, blankRow) => {
    if (blankRow < 0) return null;
    const extraItems = [];
    const seenExtra = new Set();
    const from = dir > 0 ? state.bottom + 1 : blankRow + 1;
    const to = dir > 0 ? blankRow - 1 : state.top - 1;
    for (let r = from; r <= to; r++) {
      const existing = band.itemsByRow?.get?.(r);
      if (existing) {
        // Never slice an existing multi-row prose or display item in half into raw rows.
        if (existing.r0 < from || existing.r1 > to) return null;
        if (!seenExtra.has(existing)) {
          seenExtra.add(existing);
          extraItems.push(existing);
        }
        continue;
      }
      const mt = metas[r];
      extraItems.push({
        kind: mt.rule ? 'rule' : 'raw', r0: r, r1: r, rows: [r],
        leadCol: mt.leadCol, endCol: mt.endCol, quoteCol: mt.quoteCol, quoteColor: mt.quoteColor,
        quoteDim: mt.quoteDim, bg: mt.bg, canvasBg: mt.canvasBg ?? mt.bg,
      });
    }
    const nextTop = dir > 0 ? state.top : blankRow;
    const nextBottom = dir > 0 ? blankRow : state.bottom;
    const nextItems = dir > 0 ? [...state.items, ...extraItems] : [...extraItems, ...state.items];
    const nextMatches = [...state.matches];
    for (const m of band.allMatches ?? []) {
      const anyIn = m.segments.some((s) => s.row >= nextTop && s.row <= nextBottom);
      if (!anyIn) continue;
      const allIn = m.segments.every((s) => s.row >= nextTop && s.row <= nextBottom);
      if (!allIn) return null; // Never cover only part of a formula.
      if (!nextMatches.includes(m)) nextMatches.push(m);
    }
    const candBand = { ...band, items: nextItems, matches: nextMatches };
    const nextBuilt = rebuild(candBand, {});
    if (!nextBuilt) return null;
    const dims = attachHidden(nextBuilt);
    if (!(dims.h > 0)) {
      nextBuilt.block.remove();
      return null;
    }
    const nextState = borrowAdjacent({
      top: nextTop,
      bottom: nextBottom,
      availH: (nextBottom - nextTop + 1) * ch,
      items: nextItems,
      matches: nextMatches,
      built: nextBuilt,
      needH: dims.h,
      needW: dims.w,
    });
    return nextState;
  };

  // Run a slide search from `startState` under strategy `mode`: 'nearest' | 'up' | 'down'.
  // Never mutates `startState.built`; frees any intermediate DOM nodes it creates.
  const runSlideStrategy = (startState, mode) => {
    let cur = startState;
    let ownsBuilt = false;
    let blockedDown = mode === 'up';
    let blockedUp = mode === 'down';
    let triedTightAtSpan = -1;
    const blankOpts = { protectedRows: displayProtected, quoteCol: band.quoteCol ?? -1 };
    for (let slides = 0; !fitsDims(cur.needH, cur.needW, cur.availH) && slides < metas.length; slides++) {
      const downBlank = blockedDown ? -1 : findSlidableBlank(metas, cur.bottom, 1, claimedRows, band.bg, metas.length, blankOpts);
      const upBlank = blockedUp ? -1 : findSlidableBlank(metas, cur.top, -1, claimedRows, band.bg, metas.length, blankOpts);
      if (downBlank < 0 && upBlank < 0) break;
      const downDist = downBlank >= 0 ? downBlank - cur.bottom : Infinity;
      const upDist = upBlank >= 0 ? cur.top - upBlank : Infinity;
      const minDist = Math.min(downDist, upDist);
      if (minDist > DISTANT_SLIDE_ROWS && triedTightAtSpan !== cur.bottom - cur.top) {
        triedTightAtSpan = cur.bottom - cur.top;
        const tightWin = tryVariantOn(cur, { lineHeightPx: tightLineH, displayPadPx: 0 });
        if (tightWin) {
          if (ownsBuilt) cur.built.block.remove();
          return { state: tightWin, solved: true, ownsBuilt: true };
        }
      }
      const dir = mode === 'up' ? -1 : mode === 'down' ? 1 : (downDist <= upDist ? 1 : -1);
      const targetBlank = dir > 0 ? downBlank : upBlank;
      const next = buildSlideCandidate(cur, dir, targetBlank);
      if (next) {
        if (ownsBuilt) cur.built.block.remove();
        cur = next;
        ownsBuilt = true;
      } else if (dir > 0) {
        blockedDown = true;
      } else {
        blockedUp = true;
      }
    }
    return { state: cur, solved: fitsDims(cur.needH, cur.needW, cur.availH), ownsBuilt };
  };

  // Layer 3: greedy nearest-blank search, with backtracking to pure-up / pure-down if greedy stalls.
  const greedy = runSlideStrategy(initState, 'nearest');
  if (greedy.solved) {
    if (greedy.ownsBuilt) initState.built.block.remove();
    return finalize(greedy.state);
  }

  let best = greedy;
  const deficitOf = (st) => Math.max(0, st.needH - st.availH) + (checkWidth ? Math.max(0, st.needW - maxWidth) : 0);
  for (const dirMode of ['up', 'down']) {
    const alt = runSlideStrategy(initState, dirMode);
    if (alt.solved) {
      if (best.ownsBuilt) best.state.built.block.remove();
      if (alt.ownsBuilt) initState.built.block.remove();
      return finalize(alt.state);
    }
    if (deficitOf(alt.state) < deficitOf(best.state)) {
      if (best.ownsBuilt) best.state.built.block.remove();
      best = alt;
    } else if (alt.ownsBuilt) {
      alt.state.built.block.remove();
    }
  }

  const working = best.state;
  const cleanupAll = () => {
    if (best.ownsBuilt) working.built.block.remove();
    initState.built.block.remove();
  };
  const winWith = (solvedState) => {
    cleanupAll();
    return finalize(solvedState);
  };

  const variants = [{ lineHeightPx: tightLineH, displayPadPx: 0 }];
  if (allowCompact) {
    // Layer 5: scale math down while KEEPING displayMode=true first (preserves `\tag{}` and display
    // typography), then try compactDisplay only as a last resort when displayMode still overflows.
    const hasDisplay = working.items.some((it) => it.kind === 'display');
    const proseRows = working.items.reduce((n, it) => n + (it.kind === 'display' ? 0 : (it.rows?.length ?? 1)), 0);
    const estProseH = proseRows * tightLineH;
    const curMathH = Math.max(1, working.needH - estProseH);
    const availMathH = working.availH - estProseH;
    const hScale = availMathH > 0 ? (availMathH / curMathH) * 0.95 : MIN_MATH_SCALE;
    const wScale = (checkWidth && working.needW > maxWidth && working.needW > 0)
      ? (maxWidth / working.needW) * 0.96
      : 1;
    const estScale = Math.max(MIN_MATH_SCALE, Math.min(0.92, hScale, wScale));
    for (const compact of (hasDisplay ? [false, true] : [false])) {
      if (compact) variants.push({ compactDisplay: true, lineHeightPx: tightLineH, displayPadPx: 0 });
      variants.push({ compactDisplay: compact, lineHeightPx: tightLineH, displayPadPx: 0, mathScale: estScale });
      if (estScale > MIN_MATH_SCALE) {
        variants.push({ compactDisplay: compact, lineHeightPx: tightLineH, displayPadPx: 0, mathScale: MIN_MATH_SCALE });
      }
    }
  }
  for (const opts of variants) {
    const win = tryVariantOn(working, opts);
    if (win) return winWith(win);
  }

  cleanupAll();
  return null;
}

/**
 * Measure and fit a single reflow band candidate offscreen using `buildBandDOM` + `fitBandVertically`.
 * Shared by primary needy-first band solving and page-region co-solving.
 */
export function measureBandCandidate({
  band,
  buildOpts,
  layer,
  metas,
  ch,
  fontPx,
  claimedRows,
  protectedRows,
  measureWidth,
  maxWidth,
  allowCompact,
}) {
  const initial = buildOpts(band, {});
  if (!initial) return null;
  initial.block.style.visibility = 'hidden';
  layer.appendChild(initial.block);
  return fitBandVertically({
    band,
    built: initial,
    layer,
    metas,
    ch,
    fontPx,
    claimedRows,
    measureHeight: (el) => el.getBoundingClientRect().height,
    measureWidth,
    maxWidth,
    protectedRows,
    rebuild: (b, opts) => buildOpts(b, opts),
    allowCompact,
  });
}
