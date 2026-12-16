// Formulas of a Claude session, from its transcript (POST /api/term/math): the only place their TeX
// survives, since the rendered screen loses backslashes, emphasis marks and setext rules. Delimiters
// come from the KaTeX upstream splitter (MathSplit) and code/escapes from markdown-it, so ordinary
// text such as "50%" is never TeX. For each message this module gives the formulas, the form each
// takes on screen (the key the in-place locator searches for), its displayed neighbours, and the
// prose that proves the message is on screen.

const MAX_TEXT = 65536;
const MAX_MATH = 16384;
const MAX_ITEMS = 512;
const SOURCE_CACHE_MAX = 512;
const ENVS = ['equation', 'equation*', 'align', 'align*', 'alignat', 'alignat*', 'gather', 'gather*', 'aligned',
  'alignedat', 'gathered', 'cases', 'matrix', 'pmatrix', 'bmatrix', 'Bmatrix', 'vmatrix', 'Vmatrix', 'array', 'CD'];
const DELIMS = [
  { left: '$$', right: '$$', display: true },
  { left: '\\[', right: '\\]', display: true },
  { left: '\\(', right: '\\)', display: false },
  ...ENVS.map((env) => ({ left: `\\begin{${env}}`, right: `\\end{${env}}`, display: true })),
  { left: '$', right: '$', display: false },
];

// Custom macros Claude answers use without defining them (P0 corpus: most KaTeX parse failures).
export const TERM_MATH_MACROS = Object.freeze({
  '\\tr': '\\operatorname{tr}',
  '\\rank': '\\operatorname{rank}',
  '\\adj': '\\operatorname{adj}',
  '\\Real': '\\mathbb{R}',
  '\\T': '\\mathsf{T}',
  '\\calI': '\\mathcal{I}',
  '\\bmat': '\\begin{bmatrix}#1\\end{bmatrix}',
});

/** Rendered-screen form of Markdown source: backslash + ASCII punctuation loses the backslash. */
export function renderedForm(src) {
  return String(src).replace(/\\([!-/:-@[-`{-~])/g, '$1');
}

/**
 * Screen form of a formula's source: renderedForm, with the lines Claude Code's Markdown (marked)
 * takes for setext heading underlines dropped. A line of only `=` or only `-` (indented at most three
 * columns) after text in the same paragraph is an underline, as in a display block written
 * `F\n=\nG`; the next line starts a new paragraph. A heading cannot span a line indented four or
 * more columns, and setext headings do not interrupt a paragraph, so once such a line appears the
 * rest of that paragraph keeps its `=` and `-` lines. Indentation counts from the block's common
 * indent (a display block inside a list item is indented as a whole).
 */
export function screenForm(src) {
  const lines = String(src).split('\n');
  const width = (line) => line.length - line.trimStart().length;
  const rest = lines.slice(1).filter((line) => line.trim());
  const base = rest.length ? Math.min(...rest.map(width)) : 0;
  const kept = [];
  let start = 0; // first line of the current paragraph
  let plain = false; // the current paragraph can no longer end in a setext heading
  lines.forEach((line, i) => {
    const indent = width(line) - (i > 0 ? base : 0);
    if (!line.trim()) {
      start = i + 1;
      plain = false;
    } else if (i > start && !plain && indent <= 3 && /^\s*(?:=+|-+)\s*$/.test(line)) {
      start = i + 1; // an underline: dropped, and a new paragraph begins after it
      return;
    } else if (indent >= 4) {
      if (i === start) start = i + 1; // an indented code line, not part of a paragraph
      else plain = true;
    }
    kept.push(line);
  });
  return renderedForm(kept.join('\n'));
}

// Claude Code draws box-drawing and block glyphs (table borders, the blockquote bar) into wrapped
// formula rows; they are never TeX, so the matching form drops them together with whitespace.
const DECOR_RE = /[\u2500-\u259f]/g;
const DECOR_TEST = /[\u2500-\u259f]/;

/** Matching form of screen or source text: no whitespace, no box-drawing or block glyphs. */
export function squash(s) {
  return String(s).replace(/\s+/g, '').replace(DECOR_RE, '');
}

/** True for a character the screen index skips (whitespace or a drawing glyph). */
export function isScreenFiller(ch) {
  return /\s/.test(ch) || DECOR_TEST.test(ch);
}

/** Markdown emphasis can eat `*` and `_` around formula pieces; this form compares without them. */
export function emphasisFree(s) {
  return String(s).replace(/[*_]/g, '');
}

/**
 * Neighbourhood form of source text, used to tell a formula from copies of it elsewhere on screen
 * (code, diffs, the input line): matching form without emphasis, code ticks or table pipes.
 */
export function contextForm(s) {
  return emphasisFree(squash(renderedForm(s))).replace(/[`|]/g, '');
}

const CONTEXT_CHARS = 3; // displayed characters compared on each side of a formula
const CHUNK_CHARS = 10; // a prose piece this long proves its message is on screen
const CHUNK_LETTERS = 5;
const LINE_MARK_RE = /^\s*(?:(?:[-*+]|\d+[.)]|#{1,6}|>)\s+)+/;
const FENCE_MARK_RE = /^\s*(?:`{3,}|~{3,})/;
const LETTER_RE = /\p{L}/gu;
const INLINE_CODE_RE = /(`+)[^\n]*?\1/g;
const TABLE_ROW_RE = /^\s*\|.*\|\s*$/;
const TABLE_RULE_RE = /^\s*\|?\s*:?-{2,}:?\s*(?:\|\s*:?-{2,}:?\s*)*\|?\s*$/;
const CURRENCY_START_RE = /^\d+(?:,\d{3})*(?:\.\d+)?(?:\s*[kKmMbB])?(?:[\s,.;:!?(\[]|$)/;
const NUMBERS_RE = /^\d+(?:\.\d+)?(?:\s*,\s*\d+(?:\.\d+)?)*$/;
const MATH_STRUCTURE_RE = /[\\^_{}=+\-*/<>|≈≠≤≥∑∫∏]/;
const UNESCAPED_TICK_RE = /(?<!\\)(?:\\\\)*`/;

// Keep offsets stable. Apply the same mask to a formula key, which can contain escaped punctuation.
function maskEscapedDelimiters(src) {
  let masked = '';
  let slashes = 0;
  for (const ch of src) {
    masked += slashes % 2 && /[\\$[(]/.test(ch) ? ' ' : ch;
    slashes = ch === '\\' ? slashes + 1 : 0;
  }
  return masked;
}

/** Formula extraction over a pluggable markdown-it factory and KaTeX splitter. */
export function createMathExtractor({ markdownIt, mathSplit }) {
  let parser = null;
  const sourceCache = new Map();

  function at(src, pos) {
    const d = DELIMS.find((x) => src.startsWith(x.left, pos));
    if (!d) return null;
    const close = src.indexOf(d.right, pos + d.left.length);
    const end = close + d.right.length;
    if (close < 0 || end > pos + MAX_MATH) return null;
    let first = mathSplit(src.slice(pos, end), [d])[0];
    if (!first || first.type !== 'math') first = mathSplit(src.slice(pos, pos + MAX_MATH), [d])[0];
    if (!first || first.type !== 'math') return null;
    if (d.left === '$$' && !first.data.trim()) return null;
    if (d.left === '$') {
      const body = first.data;
      const after = src[pos + first.rawData.length] || '';
      if (!body || /^\s|\s$/.test(body) || (/\d/.test(after) && (/\s/.test(body) || !body.includes('\\')))) return null;
      if (body.includes('\n\n') || UNESCAPED_TICK_RE.test(body)) return null;
      if (CURRENCY_START_RE.test(body) && !NUMBERS_RE.test(body) && !MATH_STRUCTURE_RE.test(body)) return null;
    }
    return { tex: first.data, source: first.rawData, display: first.display };
  }

  function engine() {
    if (parser) return parser;
    const md = markdownIt('default', { html: false, linkify: false, typographer: false });
    md.disable(['code', 'table', 'lheading', 'reference', 'html_block', 'html_inline']);
    const pushMath = (state, m) => {
      const key = m.display ? 'mathDisplayCount' : 'mathInlineCount';
      if ((state.env[key] || 0) >= MAX_ITEMS) return;
      state.push('terminal_math', '', 0).meta = m;
      state.env[key] = (state.env[key] || 0) + 1;
    };
    md.inline.ruler.before('text', 'terminal_math', (state, silent) => {
      const m = at(state.src, state.pos);
      if (!m) {
        if (!state.src.startsWith('$$', state.pos)) return false;
        if (!silent) state.pending += '$$';
        state.pos += 2;
        return true;
      }
      if (!silent) pushMath(state, m);
      state.pos += m.source.length;
      return true;
    });
    md.block.ruler.before('fence', 'terminal_math', (state, start, end, silent) => {
      const pos = state.bMarks[start] + state.tShift[start];
      const m = at(state.src, pos);
      if (!m || !m.display) return false;
      const finish = pos + m.source.length;
      if (finish > state.eMarks[end - 1]) return false;
      let next = start + 1;
      while (next < end && state.bMarks[next] < finish) next++;
      if (state.src.slice(finish, state.eMarks[next - 1]).trim()) return false;
      if (silent) return true;
      pushMath(state, m);
      state.line = next;
      return true;
    }, { alt: ['paragraph', 'blockquote', 'list'] });
    parser = md;
    return md;
  }

  // The formulas of a Markdown text in order (none inside code), at most MAX_ITEMS of each kind.
  function extract(text) {
    if (typeof mathSplit !== 'function' || typeof markdownIt !== 'function') return [];
    const items = [];
    const walk = (tokens) => {
      for (const token of tokens) {
        if (token.type === 'terminal_math') items.push(token.meta);
        else if (token.children) walk(token.children);
      }
    };
    try {
      walk(engine().parse(String(text || '').replace(/\r\n?/g, '\n').slice(0, MAX_TEXT), {}));
    } catch {
      return [];
    }
    return items;
  }

  function cachedSourceExtract(md) {
    let entry = sourceCache.get(md);
    if (entry !== undefined) {
      sourceCache.delete(md);
      sourceCache.set(md, entry);
      return entry;
    }
    const keyed = extract(md).map((it) => ({ it, key: squash(screenForm(it.source)) }));
    entry = { keyed, prose: null, layout: null };
    if (sourceCache.size >= SOURCE_CACHE_MAX) sourceCache.delete(sourceCache.keys().next().value);
    sourceCache.set(md, entry);
    return entry;
  }

  const proseKeys = (md) => md.split('\n').map((line) => squash(renderedForm(line
    .replace(/^\s*(?:[-*+]|\d+[.)]|#{1,6}|>)\s+/, '').replace(/\*\*|__|`/g, ''))))
    .filter((k) => k.length >= 16);

  // Where each formula sits in its message, and which prose proves the message is on screen. Code
  // (fences and inline code) is masked first, so a TeX sample in code never anchors a formula.
  function sourceLayout(md, keyed) {
    const src = String(md).slice(0, MAX_TEXT).replace(/\r\n?/g, '\n');
    const skip = new Uint8Array(src.length); // 1 = code, 2 = formula
    try {
      const starts = [0];
      for (let i = 0; i < src.length; i++) if (src[i] === '\n') starts.push(i + 1);
      for (const block of engine().parse(src, {})) {
        if (block.type !== 'fence' || !block.map) continue;
        skip.fill(1, starts[block.map[0]], starts[block.map[1]] ?? src.length);
      }
    } catch {}
    for (const m of src.matchAll(INLINE_CODE_RE)) {
      if (!skip[m.index]) skip.fill(1, m.index, m.index + m[0].length);
    }
    const escaped = maskEscapedDelimiters(src);
    let masked = '';
    for (let i = 0; i < src.length; i++) masked += skip[i] && src[i] !== '\n' ? ' ' : escaped[i];
    let cursor = 0;
    const contexts = keyed.map((k) => {
      const { source } = k.it;
      const needle = maskEscapedDelimiters(source);
      const singleDollar = source.startsWith('$') && !source.startsWith('$$');
      let at = masked.indexOf(needle, cursor);
      while (at >= 0 && (!src.startsWith(source, at)
          || (singleDollar && (masked[at - 1] === '$' || masked[at + needle.length] === '$')))) {
        at = masked.indexOf(needle, at + 1);
      }
      if (at < 0) return null;
      cursor = at + needle.length;
      skip.fill(2, at, cursor);
      return tableCellContext(src, at, cursor) ?? { before: contextBefore(src, at), after: contextAfter(src, cursor) };
    });
    // Prose pieces never span code or a formula: on screen those sit between them.
    const chunks = [];
    let piece = '';
    const flush = () => {
      const c = contextForm(piece.replace(LINE_MARK_RE, ''));
      for (let i = 0; i + CHUNK_CHARS <= c.length; i += CHUNK_CHARS) {
        const chunk = c.slice(i, i + CHUNK_CHARS);
        if ((chunk.match(LETTER_RE) || []).length >= CHUNK_LETTERS) chunks.push(chunk);
      }
      piece = '';
    };
    for (const line of src.matchAll(/[^\n]+/g)) {
      const tableRow = TABLE_ROW_RE.test(line[0]);
      const end = line.index + line[0].length;
      for (let i = line.index; i < end; i++) {
        if (skip[i] || (tableRow && src[i] === '|')) flush();
        else piece += src[i];
      }
      flush();
    }
    return { contexts, chunks };
  }

  // Displayed text of one source line next to a formula: list/heading/quote markers and fence
  // lines are not shown; a table row shows its cells without the pipes.
  const shownLine = (line) => (FENCE_MARK_RE.test(line) || TABLE_RULE_RE.test(line) ? '' : contextForm(line.replace(LINE_MARK_RE, '')));

  // The CONTEXT_CHARS displayed characters before a formula, reading back across lines as needed.
  function contextBefore(src, pos) {
    let lineStart = pos > 0 ? src.lastIndexOf('\n', pos - 1) + 1 : 0;
    let acc = contextForm(src.slice(lineStart, pos).replace(LINE_MARK_RE, ''));
    for (let hops = 0; acc.length < CONTEXT_CHARS && lineStart > 0 && hops < 6; hops++) {
      const prevEnd = lineStart - 1;
      lineStart = prevEnd > 0 ? src.lastIndexOf('\n', prevEnd - 1) + 1 : 0;
      acc = shownLine(src.slice(lineStart, prevEnd)) + acc;
    }
    return acc.slice(-CONTEXT_CHARS);
  }

  // The CONTEXT_CHARS displayed characters after a formula, reading on across lines as needed.
  function contextAfter(src, pos) {
    let lineEnd = src.indexOf('\n', pos);
    if (lineEnd < 0) lineEnd = src.length;
    let acc = contextForm(src.slice(pos, lineEnd));
    for (let hops = 0; acc.length < CONTEXT_CHARS && lineEnd < src.length && hops < 6; hops++) {
      const nextStart = lineEnd + 1;
      lineEnd = src.indexOf('\n', nextStart);
      if (lineEnd < 0) lineEnd = src.length;
      acc += shownLine(src.slice(nextStart, lineEnd));
    }
    return acc.slice(0, CONTEXT_CHARS);
  }

  // A formula in a Markdown table cell: its neighbours are the rest of that cell only (possibly
  // empty). Null when the formula is not in a table row.
  function tableCellContext(src, at, end) {
    const lineStart = at > 0 ? src.lastIndexOf('\n', at - 1) + 1 : 0;
    let lineEnd = src.indexOf('\n', end);
    if (lineEnd < 0) lineEnd = src.length;
    const line = src.slice(lineStart, lineEnd);
    if (!TABLE_ROW_RE.test(line)) return null;
    const left = src.slice(lineStart, at);
    const right = src.slice(end, lineEnd);
    const cellStart = left.lastIndexOf('|');
    const cellEnd = right.indexOf('|');
    if (cellStart < 0 || cellEnd < 0) return null;
    return {
      before: contextForm(left.slice(cellStart + 1)).slice(-CONTEXT_CHARS),
      after: contextForm(right.slice(0, cellEnd)).slice(0, CONTEXT_CHARS),
    };
  }

  /**
   * Cached formula keys of one assistant message: {keyed:[{it,key}], prose(),
   * contexts() (per keyed formula: {before, after} displayed neighbours, or null), chunks() (prose
   * pieces outside code and formulas)}.
   */
  function sourceEntry(md) {
    const entry = cachedSourceExtract(md);
    const layout = () => (entry.layout ??= sourceLayout(md, entry.keyed));
    return {
      keyed: entry.keyed,
      prose: () => (entry.prose ??= proseKeys(md)),
      contexts: () => layout().contexts,
      chunks: () => layout().chunks,
    };
  }

  /** True when one long formula key or one prose line is visible. */
  function messageShown(entry, hay, looseHay, tableHay) {
    const looseScreen = renderedForm(looseHay);
    const looseTable = emphasisFree(renderedForm(tableHay));
    for (const { key } of entry.keyed) {
      if (key.length < 8) continue;
      if (hay.includes(key) || tableHay.includes(key)) return true;
      const loose = contextForm(key);
      if (loose && looseScreen.includes(loose)) return true;
      const tableKey = emphasisFree(renderedForm(key));
      if (tableKey && looseTable.includes(tableKey)) return true;
    }
    return entry.prose().some((k) => hay.includes(k));
  }

  /**
   * Stricter proof for drawing over the screen: a piece of the message's own prose is visible
   * (`looseHay` is the screen without emphasis marks, ticks, pipes or bullets). A formula key alone
   * is not enough, since the same TeX shows up in diffs, files and the input line. Messages without
   * prose chunks fall back to messageShown, including wrapped table formulas.
   */
  function messageOnScreen(entry, hay, looseHay = '', tableHay = '') {
    const chunks = entry.chunks();
    if (!chunks.length) return messageShown(entry, hay, looseHay, tableHay);
    return chunks.some((c) => looseHay.includes(c));
  }

  return { sourceEntry, messageOnScreen };
}
