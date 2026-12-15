// Elastic local region reflow for the web terminal math overlay.
//
// When a non-table, link-free prose/list/blockquote band contains a space-starved formula (e.g. a
// single-row `$$...$$` fraction trapped between non-blank lines, a tall inline `\sum`/`\frac`/matrix,
// a wrapped inline formula, or wide raw-TeX horizontal voids), this module re-lays out that local
// band inside `.ws-math-layer` using the terminal's exact font and ANSI styling:
//   1. Horizontal void compaction: raw TeX collapses to natural KaTeX inline width, freeing 1-3 rows.
//   2. Adjacent blank-row borrowing: expands into unclaimed blank rows directly above/below.
//   3. Distant blank-row sliding: pulls up to SLIDE_MAX intervening prose/rule rows into a nearby
//      blank row so buried tall formulas gain full vertical height without overlapping anything.
//   4. Vertical leading compression: tightens normal line-height slightly inside tight bands.
//   5. Smart math compaction: downgrades blocked display formulas to `\textstyle` or gently scales
//      only tall formulas down to MIN_MATH_SCALE. Prose is never clipped; if a band still cannot
//      fit, layout returns null so the caller falls back to per-formula covers/marks.

const TABLE_BORDER_RE = /[│┌┐└┘├┤┬┴┼─]/;
const RULE_LINE_RE = /^(?:─{3,}|-{3,}|={3,})$/;
const CHROME_LINE_RE = /^[❯✻∷⎿⏵]/;
const URL_RE = /(?:https?:\/\/|file:\/\/)/i;
const LEAD_ITEM_RE = /^((?:[-*+•‣▪◦⏺]|\d{1,3}[.)]|[a-z]{1,2}[.)])\s+)/;
const CLOSE_PUNCT_RE = /^[，。、；：！？）》」』”’.,;:!?)]/;
const QUOTE_BAR = '▎';
const DISTANT_SLIDE_ROWS = 8; // try zero-shrink leading tightening before dragging >8 intervening rows
const FIT_EPS = 0.5; // subpixel tolerance so 0.2 px KaTeX descender rounding never steals a blank row
const MIN_MATH_SCALE = 0.78;
const WASTE_COLS = 6;
const ROW_WASTE_COLS = 10;

function charWidth(ch) {
  return /[ᄀ-ᅟ⺀-꓏가-힣豈-﫿︰-﹏＀-｠￠-￦]/.test(ch) ? 2 : 1;
}

function displayWidth(s) {
  let w = 0;
  for (const ch of s) w += charWidth(ch);
  return w;
}

// Minimum non-splittable leading token width on a row: one CJK glyph (plus closing punct) or the
// first ASCII/word run before whitespace or CJK.
function leadingAtomicCols(text) {
  const s = text.trimStart();
  if (!s) return 0;
  if (charWidth(s[0]) === 2) return 2;
  let w = 0;
  for (const ch of s) {
    if (/\s/.test(ch) || charWidth(ch) === 2) break;
    w += 1;
  }
  return w;
}

/**
 * Inspect visible rows `[0 .. contentEnd - 1]` of an xterm buffer and classify structural features
 * (blank, table border, horizontal rule, prompt chrome, clickable link, blockquote bar, list
 * marker, indent, end column, and first-token width for wrap detection).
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
      metas[r] = {
        row: r, blank: true, table: false, rule: false, chrome: false, hasLink: false,
        quoteCol: -1, quoteColor: theme.fg, quoteDim: false, leadCol: 0, bodyCol: 0, hasMarker: false,
        endCol: -1, firstTokenCols: 0, bg: theme.bg, text,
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
    let bg = theme.bg;
    let afterQuoteStr = '';
    for (let c = 0; c < cols; c++) {
      const cell = line?.getCell?.(c);
      if (!cell) continue;
      if (cell.extended?.urlId) hasLink = true;
      const w = cell.getWidth?.() ?? 1;
      if (w === 0) continue;
      const ch = cell.getChars?.() ?? '';
      if (!ch || /\s/.test(ch[0])) continue;
      if (ch[0] === QUOTE_BAR && quoteCol < 0 && leadCol < 0) {
        quoteCol = c;
        quoteColor = readColors(r, c, theme).fg;
        quoteDim = Boolean(cell.isDim?.());
        continue;
      }
      if (leadCol < 0) {
        leadCol = c;
        bg = readColors(r, c, theme).bg;
      }
      endCol = c + w - 1;
    }
    if (leadCol < 0) {
      metas[r] = {
        row: r, blank: true, table: false, rule: false, chrome: false, hasLink,
        quoteCol, quoteColor, quoteDim, leadCol: 0, bodyCol: 0, hasMarker: false,
        endCol: -1, firstTokenCols: 0, bg: theme.bg, text,
      };
      continue;
    }
    // Extract text from leadCol onward to test list marker & first-token width.
    let fromLead = '';
    for (let c = leadCol; c <= endCol; c++) {
      const cell = line?.getCell?.(c);
      if (!cell || (cell.getWidth?.() ?? 1) === 0) continue;
      fromLead += cell.getChars?.() || ' ';
    }
    afterQuoteStr = fromLead;
    const mk = LEAD_ITEM_RE.exec(afterQuoteStr);
    const markerCols = mk ? displayWidth(mk[1]) : 0;
    const bodyCol = leadCol + markerCols;
    const firstTokenCols = leadingAtomicCols(afterQuoteStr);
    metas[r] = {
      row: r, blank: false, table, rule, chrome, hasLink,
      quoteCol, quoteColor, quoteDim, leadCol, bodyCol, hasMarker: Boolean(mk),
      endCol, firstTokenCols, bg, text,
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
    // Only reflow a display match when single/multi-row in-place display cannot fit.
    const rows = match.segments[match.segments.length - 1].row - match.segments[0].row + 1;
    // Caller checks actual available display height (including adjacent blanks); here check bare rows.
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

/**
 * Group non-table, link-free rows with formulas into logical paragraphs and contiguous elastic
 * bands. Returns `{ bands, bandMatches }` where each band covers `[r0..r1]` with structured items
 * (`kind: 'prose' | 'display' | 'rule'`), and `bandMatches` is the Set of matches claimed by bands.
 */
export function planReflowBands(metas, matches, triggerMatches, termCols, { hardFailMatches = null } = {}) {
  const contentEnd = metas.length;
  const displayRowToMatch = new Map();
  const matchRows = new Set();
  const triggerRows = new Set();
  const wrappedJoinRows = new Set();
  const rowLeadFormulaCols = new Map();

  for (const m of matches) {
    const ok = m.segments.every((s) => s.row >= 0 && s.row < contentEnd && rowEligible(metas[s.row]));
    if (!ok) continue;
    for (let i = 0; i < m.segments.length; i++) {
      const seg = m.segments[i];
      matchRows.add(seg.row);
      if (triggerMatches.has(m)) triggerRows.add(seg.row);
      if (i > 0) wrappedJoinRows.add(seg.row);
      if (seg.col0 === metas[seg.row].leadCol) {
        const spanW = seg.col1 - seg.col0 + 1;
        rowLeadFormulaCols.set(seg.row, Math.max(rowLeadFormulaCols.get(seg.row) ?? 0, spanW));
      }
    }
    if (m.item.display && m.ownsRows) {
      for (let r = m.segments[0].row; r <= m.segments[m.segments.length - 1].row; r++) {
        displayRowToMatch.set(r, m);
      }
    }
  }
  if (!triggerRows.size) return { bands: [], bandMatches: new Set() };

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
    const mt = metas[r];
    if (!rowEligible(mt)) {
      r += 1;
      continue;
    }
    const dm = displayRowToMatch.get(r);
    if (dm) {
      const r1 = dm.segments[dm.segments.length - 1].row;
      const it = {
        kind: 'display', match: dm, r0: r, r1, rows: [],
        quoteCol: mt.quoteCol, quoteColor: mt.quoteColor, quoteDim: mt.quoteDim, leadCol: mt.leadCol, bg: mt.bg,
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
      if ((nm.quoteCol !== mt.quoteCol && !hardWrap) || nm.bg !== mt.bg || nm.hasMarker) break;
      if (nm.leadCol < mt.bodyCol - 1 && !wrappedJoinRows.has(next) && !hardWrap) break;
      const nextAtomic = Math.max(nm.firstTokenCols, rowLeadFormulaCols.get(next) ?? 0);
      const wrapped = wrappedJoinRows.has(next)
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
      quoteCol: mt.quoteCol, quoteColor: mt.quoteColor, quoteDim: mt.quoteDim, leadCol: mt.leadCol, bodyCol: mt.bodyCol,
      bg: mt.bg, hasMatch, triggered,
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
      rawBands.push({ r0: it.r0, r1: it.r1, items: [it], bg: it.bg, quoteCol: it.quoteCol, triggered: it.triggered });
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
    const bMatchList = [];
    for (const m of matches) {
      if (m.segments.every((s) => s.row >= b.r0 && s.row <= b.r1)) {
        bMatchList.push(m);
      }
    }
    if (!bMatchList.length) continue;
    const topClipped = b.r0 === 0
      && b.items[0].kind !== 'display'
      && !metas[0].hasMarker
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
  return { bands, bandMatches };
}

/**
 * Infer the dominant integer viewport scroll shift (`curRow - prevRow`) between two consecutive
 * screen snapshots of content rows. Returns `0` when no clear scroll shift occurred (e.g. edits,
 * spinners, or window switch).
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
    for (let j = 0; j < curRows.length; j++) {
      const k = curRows[j] - r;
      votes.set(k, (votes.get(k) ?? 0) + 1);
    }
  }
  const zeroVotes = votes.get(0) ?? 0;
  let bestK = 0;
  let bestVotes = 0;
  for (const [k, count] of votes) {
    if (k === 0) continue;
    if (count > bestVotes || (count === bestVotes && Math.abs(k) < Math.abs(bestK))) {
      bestK = k;
      bestVotes = count;
    }
  }
  const minVotes = uniquePrev <= 3 ? 1 : 2;
  return bestVotes >= minVotes && bestVotes > zeroVotes ? bestK : 0;
}

/**
 * Read clickable link ranges on viewport row `row` from xterm's link providers (OSC-8 hyperlinks
 * and WebLinksAddon URLs), falling back to `_oscLinkService` or plain URL regex when needed.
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
  const service = term?._core?._linkProviderService;
  if (service && Array.isArray(service.linkProviders)) {
    const replies = new Map();
    service.linkProviders.forEach((provider, idx) => {
      try {
        provider.provideLinks(y1, (links) => {
          if (Array.isArray(links) && links.length) replies.set(idx, links.map((link) => ({ link })));
        });
      } catch {}
    });
    try {
      term._core.linkifier?._removeIntersectingLinks?.(y1, replies);
    } catch {}
    for (const list of replies.values()) {
      for (const { link } of list ?? []) {
        const range = link?.range;
        if (!range || !link.text || y1 < range.start.y || y1 > range.end.y) continue;
        const col0 = range.start.y < y1 ? 0 : Math.max(0, range.start.x - 1);
        const col1 = range.end.y > y1 ? cols - 1 : Math.min(cols - 1, range.end.x - 1);
        if (col0 <= col1 && !covered(col0, col1)) {
          out.push({ col0, col1, text: String(link.text), osc: false });
        }
      }
    }
  }
  const line = buf.getLine?.(y0);
  if (line) {
    const oscSvc = term?._core?._oscLinkService;
    let curId = 0;
    let curStart = -1;
    const flushOsc = (endCol) => {
      if (!curId || curStart < 0 || endCol < curStart) return;
      const existing = out.find((x) => curStart <= x.col1 && endCol >= x.col0);
      if (existing) {
        existing.osc = true;
      } else {
        const uri = oscSvc?.getLinkData?.(curId)?.uri;
        if (uri) out.push({ col0: curStart, col1: endCol, text: String(uri), osc: true });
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
    const ch = cell.getChars?.() || ' ';
    const { fg, bg } = readColors(row, c, theme);
    const bold = Boolean(cell.isBold?.());
    const italic = Boolean(cell.isItalic?.());
    const dim = Boolean(cell.isDim?.());
    const underline = Boolean(cell.isUnderline?.());
    const link = rowLinks.length ? linkAtCol(rowLinks, c) : null;
    const linkText = link?.text ?? '';
    const linkOsc = Boolean(link?.osc);
    const key = `${fg}|${bg}|${bold ? 1 : 0}${italic ? 1 : 0}${dim ? 1 : 0}${underline ? 1 : 0}|${linkText}`;
    if (cur && cur.key === key) cur.text += ch;
    else {
      cur = { key, text: ch, fg, bg, bold, italic, dim, underline, linkText, linkOsc };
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
      if (linkEls) linkEls.push({ el: sp, text: r.linkText });
    } else if (r.underline) {
      sp.style.textDecoration = 'underline';
    }
    parent.appendChild(sp);
  }
}

/**
 * Build the DOM for an elastic reflow band (including any extra slid prose/rule rows).
 * Returns `{ block, inner, matchEls }` where `matchEls` maps each located match to its rendered
 * formula element so hover cards and copy stay exact.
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
    if (it.metas) for (const m of it.metas) if (m.endCol + 1 > bandMaxEnd) bandMaxEnd = m.endCol + 1;
    else if (it.endCol != null && it.endCol + 1 > bandMaxEnd) bandMaxEnd = it.endCol + 1;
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

  for (const item of band.items) {
    if (item.kind === 'rule' || item.kind === 'raw') {
      const lineDiv = doc.createElement('div');
      lineDiv.className = 'ws-math-raw-row';
      lineDiv.style.paddingLeft = `${item.leadCol * cw}px`;
      const runs = readCellRuns(term, item.r0, item.leadCol, item.endCol, theme, readColors, true, linksForRow(item.r0));
      appendRuns(doc, lineDiv, runs, theme, linkEls);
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
      if (leftPad > 0) wrap.style.paddingLeft = `${leftPad}px`;
      if (axisCol !== null) {
        // Centre display formulas on the exact session/page text axis (`(leftPad + W)/2 === axisCol * cw`),
        // matching standalone `.ws-math-inplace.is-display`; min-width: max-content prevents left clipping.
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
      const leadRuns = readCellRuns(term, item.rows[0], item.leadCol, item.bodyCol - 1, theme, readColors, false);
      appendRuns(doc, leadEl, leadRuns, theme);
      rowBox.appendChild(leadEl);
    }

    const textEl = doc.createElement('div');
    textEl.className = 'ws-math-text';
    let lastWasAscii = false;
    let lastMathEl = null;

    // Bind leading closing punctuation (`。`, `，`, `）`, etc.) to the preceding inline formula so
    // it never wraps onto an orphaned line of its own.
    const appendRunsWithGlue = (runs) => {
      if (lastMathEl && runs.length && CLOSE_PUNCT_RE.test(runs[0].text)) {
        const ch0 = runs[0].text[0];
        const nobr = doc.createElement('span');
        nobr.className = 'ws-math-nobr';
        lastMathEl.parentNode?.insertBefore?.(nobr, lastMathEl);
        nobr.appendChild(lastMathEl);
        appendRuns(doc, nobr, [{ ...runs[0], text: ch0 }], theme, linkEls);
        runs[0] = { ...runs[0], text: runs[0].text.slice(1) };
      }
      lastMathEl = null;
      appendRuns(doc, textEl, runs, theme, linkEls);
    };

    for (let i = 0; i < item.rows.length; i++) {
      const r = item.rows[i];
      const meta = item.metas[i];
      const rowLinks = meta.hasLink ? linksForRow(r) : [];
      const startCol = i === 0 ? item.bodyCol : meta.leadCol;
      const endCol = meta.endCol;
      const rowMatches = (byRow.get(r) ?? []).slice().sort((a, b) => a.seg.col0 - b.seg.col0);
      let curCol = startCol;
      if (i > 0 && lastWasAscii && curCol <= endCol) {
        const peek = readCellRuns(term, r, curCol, Math.min(curCol + 1, endCol), theme, readColors, false);
        const firstCh = peek[0]?.text?.[0] ?? '';
        if (firstCh && /[A-Za-z0-9$([\-+]/.test(firstCh)) {
          textEl.appendChild(doc.createTextNode(' '));
          lastMathEl = null;
        }
      }
      for (const rm of rowMatches) {
        if (rm.seg.col0 > curCol) {
          // Preserve exact spacing immediately before a formula!
          const runs = readCellRuns(term, r, curCol, rm.seg.col0 - 1, theme, readColors, false, rowLinks);
          appendRunsWithGlue(runs);
          const tail = runs[runs.length - 1]?.text ?? '';
          if (tail) lastWasAscii = /[A-Za-z0-9,.;:!?)]$/.test(tail.trimEnd());
        }
        if (!emittedMatch.has(rm.match)) {
          emittedMatch.add(rm.match);
          const body = renderMath(rm.match.item.tex, false, fontPx);
          if (!body) return null;
          body.className = 'ws-math-inline-katex';
          if (mathScale !== 1) body.style.fontSize = `${fontPx * mathScale}px`;
          textEl.appendChild(body);
          matchEls.push({ match: rm.match, el: body });
          lastMathEl = body;
          lastWasAscii = true;
        }
        curCol = rm.seg.col1 + 1;
      }
      if (curCol <= endCol) {
        const runs = readCellRuns(term, r, curCol, endCol, theme, readColors, true, rowLinks);
        appendRunsWithGlue(runs);
        const tail = runs[runs.length - 1]?.text ?? '';
        if (tail) lastWasAscii = /[A-Za-z0-9,.;:!?)]$/.test(tail);
      }
    }
    rowBox.appendChild(textEl);
    para.appendChild(rowBox);
    inner.appendChild(para);
  }

  block.appendChild(inner);
  return { block, inner, matchEls, linkEls };
}

function canSlideRow(meta, claimedRows, bandBg) {
  return Boolean(meta && !claimedRows.has(meta.row) && !meta.table && !meta.chrome
    && (bandBg == null || meta.bg === bandBg));
}

/**
 * Find the nearest unclaimed blank row across the visible page (up to `maxSteps`, defaulting to
 * `metas.length`) in direction `dir` (+1 down, -1 up) where every intervening row can safely be
 * slid inside the band (non-table, non-chrome, unclaimed, same background). Returns the blank row
 * index or -1.
 */
export function findSlidableBlank(metas, startRow, dir, claimedRows, bandBg = null, maxSteps = metas.length) {
  const limit = Math.max(0, Math.min(maxSteps, metas.length));
  for (let step = 1; step <= limit; step++) {
    const r = startRow + dir * step;
    if (r < 0 || r >= metas.length) return -1;
    if (claimedRows.has(r)) return -1;
    const mt = metas[r];
    if (mt.blank) return r;
    if (!canSlideRow(mt, claimedRows, bandBg)) return -1;
  }
  return -1;
}

/**
 * Fit an already-attached reflow band into vertical space using the full-page elastic solver:
 *   1. Own rows `[r0..r1]`
 *   2. Adjacent unclaimed blank rows (`bottom + 1`, `top - 1`)
 *   3. Full-page nearest-blank borrowing: slides intervening safe rows into the closer reachable
 *      blank row (up or down across the whole visible page, up to real barriers) before shrinking
 *      any math; tries zero-shrink leading tightening first when the next blank is >8 rows away
 *   4. Tighten non-math line-height slightly and collapse display padding
 *   5. Compact display formulas to `\textstyle` and/or math-only scale down to MIN_MATH_SCALE
 * Returns `{ top, bottom, availH, built }` or `null` if prose would still clip.
 */
export function fitBandVertically({
  band, built, layer, metas, ch, fontPx, claimedRows, measureHeight, rebuild, allowCompact = true,
}) {
  let top = band.r0;
  let bottom = band.r1;
  let current = built;
  let needH = measureHeight(current.inner);
  if (!(needH > 0)) {
    current.block.remove();
    return null;
  }
  let availH = (bottom - top + 1) * ch;
  const fits = () => needH <= availH + FIT_EPS;

  const borrowAdjacentBlanks = () => {
    let grew = true;
    while (!fits() && grew) {
      grew = false;
      if (bottom + 1 < metas.length && metas[bottom + 1].blank && !claimedRows.has(bottom + 1)) {
        bottom += 1;
        availH = (bottom - top + 1) * ch;
        grew = true;
      }
      if (!fits() && top - 1 >= 0 && metas[top - 1].blank && !claimedRows.has(top - 1)) {
        top -= 1;
        availH = (bottom - top + 1) * ch;
        grew = true;
      }
    }
  };

  borrowAdjacentBlanks();
  if (fits()) return { top, bottom, availH, built: current };

  const tightLineH = Math.max(fontPx + 0.5, ch - 1.5);
  const tryVariant = (opts) => {
    const nextBuilt = rebuild(band, opts);
    if (!nextBuilt) return false;
    nextBuilt.block.style.visibility = 'hidden';
    layer.appendChild(nextBuilt.block);
    const nextNeed = measureHeight(nextBuilt.inner);
    current.block.remove();
    current = nextBuilt;
    needH = nextNeed;
    return fits();
  };

  // Slide intervening safe rows into a reachable blank row in direction `dir` (+1 down, -1 up).
  const trySlide = (dir, blankRow) => {
    if (blankRow < 0) return false;
    const extraItems = [];
    const seenExtra = new Set();
    const from = dir > 0 ? bottom + 1 : blankRow + 1;
    const to = dir > 0 ? blankRow - 1 : top - 1;
    for (let r = from; r <= to; r++) {
      const existing = band.itemsByRow?.get?.(r);
      if (existing && existing.r0 >= from && existing.r1 <= to) {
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
        quoteDim: mt.quoteDim, bg: mt.bg,
      });
    }
    const nextItems = dir > 0 ? [...band.items, ...extraItems] : [...extraItems, ...band.items];
    const nextTop = dir > 0 ? top : blankRow;
    const nextBottom = dir > 0 ? blankRow : bottom;
    const nextMatches = [...band.matches];
    for (const m of band.allMatches ?? []) {
      if (nextMatches.includes(m)) continue;
      if (m.segments.every((s) => s.row >= from && s.row <= to)) nextMatches.push(m);
    }
    const candidateBand = { ...band, items: nextItems, matches: nextMatches };
    const nextBuilt = rebuild(candidateBand, {});
    if (!nextBuilt) return false;
    nextBuilt.block.style.visibility = 'hidden';
    layer.appendChild(nextBuilt.block);
    const nextNeed = measureHeight(nextBuilt.inner);
    const nextAvail = (nextBottom - nextTop + 1) * ch;
    current.block.remove();
    current = nextBuilt;
    band.items = nextItems;
    band.matches = nextMatches;
    top = nextTop;
    bottom = nextBottom;
    needH = nextNeed;
    availH = nextAvail;
    return true;
  };

  // Layer 3: borrow reachable blank rows across the whole visible page (no arbitrary row or count
  // cap — bounded only by structural barriers and page size), nearest blank first, so formulas keep
  // full standard \displaystyle size whenever the page has unclaimed blank rows.
  let blockedDown = false;
  let blockedUp = false;
  let triedTightAtSpan = -1;
  for (let slides = 0; !fits() && slides < metas.length; slides++) {
    const downBlank = blockedDown ? -1 : findSlidableBlank(metas, bottom, 1, claimedRows, band.bg);
    const upBlank = blockedUp ? -1 : findSlidableBlank(metas, top, -1, claimedRows, band.bg);
    if (downBlank < 0 && upBlank < 0) break;
    const downDist = downBlank >= 0 ? downBlank - bottom : Infinity;
    const upDist = upBlank >= 0 ? top - upBlank : Infinity;
    const minDist = Math.min(downDist, upDist);
    // If the nearest blank is far away and mere leading tightening (zero math shrinking) already
    // fits, avoid dragging a distant block of prose just for a few pixels.
    if (minDist > DISTANT_SLIDE_ROWS && triedTightAtSpan !== bottom - top) {
      triedTightAtSpan = bottom - top;
      if (tryVariant({ lineHeightPx: tightLineH, displayPadPx: 0 })) {
        return { top, bottom, availH, built: current };
      }
    }
    const dir = downDist <= upDist ? 1 : -1;
    const targetBlank = dir > 0 ? downBlank : upBlank;
    if (trySlide(dir, targetBlank)) {
      borrowAdjacentBlanks();
    } else if (dir > 0) {
      blockedDown = true;
    } else {
      blockedUp = true;
    }
  }
  if (fits()) return { top, bottom, availH, built: current };

  // Layer 4 & 5: no more reachable blank rows on the page — tighten leading first (still 100% full
  // math size); only downgrade to \textstyle / scale math when `allowCompact` is true (hard-failing
  // formulas that would otherwise degrade to an underline mark).
  if (tryVariant({ lineHeightPx: tightLineH, displayPadPx: 0 })) {
    return { top, bottom, availH, built: current };
  }
  if (!allowCompact) {
    current.block.remove();
    return null;
  }
  const hasDisplay = band.items.some((it) => it.kind === 'display');
  if (hasDisplay && tryVariant({ compactDisplay: true, lineHeightPx: tightLineH, displayPadPx: 0 })) {
    return { top, bottom, availH, built: current };
  }
  const proseRows = band.items.reduce((n, it) => n + (it.kind === 'display' ? 0 : (it.rows?.length ?? 1)), 0);
  const estProseH = proseRows * tightLineH;
  const curMathH = Math.max(1, needH - estProseH);
  const availMathH = availH - estProseH;
  const estScale = availMathH > 0
    ? Math.max(MIN_MATH_SCALE, Math.min(0.92, (availMathH / curMathH) * 0.95))
    : MIN_MATH_SCALE;
  if (tryVariant({ compactDisplay: hasDisplay, lineHeightPx: tightLineH, displayPadPx: 0, mathScale: estScale })) {
    return { top, bottom, availH, built: current };
  }
  if (estScale > MIN_MATH_SCALE
      && tryVariant({ compactDisplay: hasDisplay, lineHeightPx: tightLineH, displayPadPx: 0, mathScale: MIN_MATH_SCALE })) {
    return { top, bottom, availH, built: current };
  }

  // Still overflows: never clip prose! Clean up and let caller fall back to per-formula overlay.
  current.block.remove();
  return null;
}
