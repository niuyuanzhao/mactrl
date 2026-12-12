// Terminal formula preview: reads a read-only xterm snapshot (selection, last OSC 52 copy, or the
// visible screen) without touching the character grid. Delimiters come from the KaTeX upstream
// splitter (MathSplit) and code/escapes from markdown-it, so ordinary terminal text such as "50%"
// is never treated as TeX. When the terminal shows a Claude session, the session's original answer
// text (POST /api/term/math) is preferred because the rendered screen loses backslashes.

const MAX_TEXT = 65536;
const MAX_MATH = 16384;
const MAX_ITEMS = 64;
const MAX_LINES = 512;
const INLINE_OPEN = 12;
const SOURCE_WAIT_MS = 3000;
const SOURCE_CACHE_MAX = 256;
const MATHY = /[\\_^=+*/<>]|^[\d.]+$|[±²³·¹×÷Ͱ-Ͽ⁰-₟℀-⅏←-⏿⟀-⟯⦀-⫿]|[\u{1d400}-\u{1d7ff}]/u;
const PARTIAL = /\$|\\[()[\]]|\\(?:begin|end)\{/;
const MATH_CAND_RE = /\$|\\[([]|\\begin\{/;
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

const INPLACE_LABELS = Object.freeze({ render: '渲染', mark: '标记', off: '关' });
const INPLACE_ORDER = Object.freeze(['render', 'mark', 'off']);

const STRINGS = Object.freeze({
  dialog: '公式预览',
  inplace: (mode) => `原地：${INPLACE_LABELS[mode] ?? INPLACE_LABELS.render}`,
  inplaceTitle: '终端里原地显示公式：渲染 → 标记 → 关',
  smaller: '缩小公式字号',
  larger: '放大公式字号',
  reread: '重新读取终端',
  close: '关闭公式预览',
  source: 'LaTeX 源码',
  copy: '复制源码',
  copyTitle: '复制 LaTeX 源码',
  copied: '已复制',
  copyFailed: '复制失败',
  renderFailed: (why) => `无法排版：${why}`,
  selection: '选区',
  screen: '当前屏幕',
  reading: ' · 读取中…',
  fromSession: ' · 会话原文',
  counts: (d, i) => ` · ${d} 行间 / ${i} 行内`,
  limited: '内容超出预览上限；可缩小选区后重试。',
  sourceNote: '公式按会话原文排版（终端显示会丢失反斜杠，屏幕上显示的内容不完整）。',
  screenNote: '仅读取当前屏幕。被终端程序截断或拆分的公式，可能需要选中完整源码后再预览。',
  none: '未找到完整公式。可选中公式源码后再打开预览；未闭合的公式不会自动补全。',
  inlineGroup: (n) => `行内公式 ${n} 条`,
  parserMissing: '公式解析组件未加载',
  parseFailed: '未能解析预览内容',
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
    }
    return { tex: first.data, source: first.rawData, display: first.display };
  }

  function engine() {
    if (parser) return parser;
    const md = markdownIt('default', { html: false, linkify: false, typographer: false });
    md.disable(['code', 'table', 'lheading', 'reference', 'html_block', 'html_inline']);
    const pushMath = (state, m) => {
      const key = m.display ? 'mathDisplayCount' : 'mathInlineCount';
      if ((state.env[key] || 0) >= MAX_ITEMS) {
        state.env.mathLimited = true;
        return;
      }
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

  function extract(text, selected) {
    const full = String(text || '').replace(/\r\n?/g, '\n');
    const src = full.slice(0, MAX_TEXT);
    const items = [];
    const result = { items, limited: full.length > MAX_TEXT, error: '' };
    if (typeof mathSplit !== 'function' || typeof markdownIt !== 'function') {
      result.error = STRINGS.parserMissing;
      return result;
    }
    const walk = (tokens) => {
      for (const token of tokens) {
        if (token.type === 'terminal_math') items.push(token.meta);
        else if (token.children) walk(token.children);
      }
    };
    const env = {};
    try {
      walk(engine().parse(src, env));
    } catch {
      result.error = STRINGS.parseFailed;
      return result;
    }
    result.limited = result.limited || Boolean(env.mathLimited);
    if (!items.length && src.length > MAX_MATH && MATH_CAND_RE.test(src)) result.limited = true;
    if (!items.length && selected) {
      let bare = src.trim();
      const tokens = engine().parse(bare, {});
      if (tokens.length === 1 && tokens[0].type === 'fence') bare = tokens[0].content.trim();
      else if (tokens.length === 3 && tokens[1].children?.length === 1 && tokens[1].children[0].type === 'code_inline') {
        bare = tokens[1].children[0].content;
      }
      const m = at(bare, 0);
      if (m && m.source.length === bare.length) items.push(m);
      else if (!PARTIAL.test(bare) && MATHY.test(bare)) {
        if (bare.length <= MAX_MATH) items.push({ tex: bare, source: bare, display: true });
        else result.limited = true;
      }
    }
    return result;
  }

  function cachedSourceExtract(md) {
    let entry = sourceCache.get(md);
    if (entry !== undefined) {
      sourceCache.delete(md);
      sourceCache.set(md, entry);
      return entry;
    }
    const keyed = extract(md, false).items.map((it) => {
      const key = squash(screenForm(it.source));
      return { it, key, loose: emphasisFree(key) };
    });
    entry = { keyed, prose: null, code: null, layout: null };
    if (sourceCache.size >= SOURCE_CACHE_MAX) sourceCache.delete(sourceCache.keys().next().value);
    sourceCache.set(md, entry);
    return entry;
  }

  const proseKeys = (md) => md.split('\n').map((line) => squash(renderedForm(line
    .replace(/^\s*(?:[-*+]|\d+[.)]|#{1,6}|>)\s+/, '').replace(/\*\*|__|`/g, ''))))
    .filter((k) => k.length >= 16);

  // Inline code and fenced blocks reach the screen verbatim (markers removed): TeX shown there is
  // code, not a formula, and must not be typeset from the screen.
  function codeText(md) {
    const parts = [];
    const walk = (tokens) => {
      for (const token of tokens) {
        if (token.type === 'code_inline' || token.type === 'fence' || token.type === 'code_block') parts.push(token.content);
        if (token.children) walk(token.children);
      }
    };
    try {
      walk(engine().parse(String(md).slice(0, MAX_TEXT), {}));
    } catch {
      return '';
    }
    return squash(parts.join('\n'));
  }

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
    let masked = '';
    for (let i = 0; i < src.length; i++) masked += skip[i] && src[i] !== '\n' ? ' ' : src[i];
    let cursor = 0;
    const contexts = keyed.map((k) => {
      const at = masked.indexOf(k.it.source, cursor);
      if (at < 0) return null;
      cursor = at + k.it.source.length;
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
    for (let i = 0; i < src.length; i++) {
      if (skip[i] || src[i] === '\n') flush();
      else piece += src[i];
    }
    flush();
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
   * Cached formula keys of one assistant message: {keyed:[{it,key,loose}], prose(), code(),
   * contexts() (per keyed formula: {before, after} displayed neighbours, or null), chunks() (prose
   * pieces outside code and formulas)}.
   */
  function sourceEntry(md) {
    const entry = cachedSourceExtract(md);
    const layout = () => (entry.layout ??= sourceLayout(md, entry.keyed));
    return {
      keyed: entry.keyed,
      prose: () => (entry.prose ??= proseKeys(md)),
      code: () => (entry.code ??= codeText(md)),
      contexts: () => layout().contexts,
      chunks: () => layout().chunks,
    };
  }

  /** True when the message is visibly on the screen: one long formula key or one prose line matches. */
  function messageShown(entry, hay) {
    if (entry.keyed.some((k) => k.key.length >= 8 && hay.includes(k.key))) return true;
    return entry.prose().some((k) => hay.includes(k));
  }

  /**
   * Stricter proof for drawing over the screen: a piece of the message's own prose is visible
   * (`looseHay` is the screen without emphasis marks, ticks, pipes or bullets). A formula key alone
   * is not enough, since the same TeX shows up in diffs, files and the input line. Messages without
   * prose fall back to messageShown.
   */
  function messageOnScreen(entry, hay, looseHay) {
    const chunks = entry.chunks();
    if (!chunks.length) return messageShown(entry, hay);
    return chunks.some((c) => looseHay.includes(c));
  }

  function fromSource(messages, text, selected) {
    const hay = squash(text);
    const found = new Map();
    if (!hay || !Array.isArray(messages)) return [];
    let looseHay = null;
    for (const md of messages) {
      if (typeof md !== 'string' || !md || !MATH_CAND_RE.test(md)) continue;
      const entry = sourceEntry(md);
      if (!entry.keyed.length) continue;
      if (!selected && !messageShown(entry, hay)) continue;
      for (const k of entry.keyed) {
        if (!k.key || (selected && k.key.length < 4 && k.key !== hay)) continue;
        let idx = hay.indexOf(k.key);
        // Markdown emphasis may have eaten `*`/`_`: compare both sides without them.
        if (idx < 0 && k.loose !== k.key && k.loose.length >= 4) {
          looseHay ??= emphasisFree(hay);
          idx = looseHay.indexOf(k.loose);
        }
        const id = (k.it.display ? 'D' : 'I') + k.it.source;
        if (idx >= 0 && !found.has(id)) found.set(id, { ...k.it, key: k.key, at: idx });
      }
    }
    return [...found.values()].sort((a, b) => a.at - b.at);
  }

  // A screen-only formula is dropped when the session source explains it: it is a source formula
  // whose `*`/`_` Markdown emphasis ate, it carries drawing glyphs from a wrapped table or quote,
  // or it sits inside a message's inline code or code fence.
  function screenExtras(screenItems, sources, srcItems) {
    const keys = srcItems.map((x) => x.key);
    const entries = Array.isArray(sources)
      ? sources.filter((md) => typeof md === 'string' && md).map((md) => sourceEntry(md))
      : [];
    const loose = entries.flatMap((e) => e.keyed.map((k) => k.loose)).filter((k) => k.length >= 4);
    return screenItems.filter((it) => {
      const k = squash(it.source);
      if (keys.some((key) => key.includes(k))) return false;
      if (!entries.length) return true;
      if (DECOR_TEST.test(it.source)) return false;
      const lk = emphasisFree(k);
      if (loose.some((key) => key === lk || (lk.length >= 4 && key.includes(lk)))) return false;
      return !entries.some((e) => e.code().includes(k));
    });
  }

  function collect(snap) {
    const src = snap.sources ? fromSource(snap.sources, snap.text, snap.selected) : [];
    const screen = extract(snap.text, snap.selected && !src.length);
    const extra = screenExtras(screen.items, snap.sources, src);
    return { items: [...src, ...extra], fromSource: src.length, limited: screen.limited, error: screen.error };
  }

  return { extract, fromSource, collect, sourceEntry, messageShown, messageOnScreen };
}

/** Snapshot the selection, a fresh OSC 52 copy, or the visible screen (joining wrapped lines). */
export function readTerminalSnapshot(term, copied) {
  if (!term) return { text: '', selected: false, truncated: false };
  if (term.hasSelection?.()) return { text: term.getSelection(), selected: true, truncated: false };
  if (copied) return { text: String(copied).slice(0, MAX_TEXT), selected: true, truncated: String(copied).length > MAX_TEXT };
  const b = term.buffer.active;
  let start = b.viewportY;
  let end = Math.min(b.length, start + term.rows);
  let budget = MAX_LINES - (end - start);
  let truncated = false;
  while (start > 0 && b.getLine(start)?.isWrapped && budget > 0) { start--; budget--; }
  if (start > 0 && b.getLine(start)?.isWrapped) truncated = true;
  while (end < b.length && b.getLine(end)?.isWrapped && budget > 0) { end++; budget--; }
  if (end < b.length && b.getLine(end)?.isWrapped) truncated = true;
  let text = '';
  for (let y = start; y < end; y++) {
    const next = y + 1 < end && b.getLine(y + 1)?.isWrapped;
    const line = b.getLine(y);
    if (line) text += line.translateToString(!next) + (next ? '' : '\n');
    if (text.length > MAX_TEXT) {
      text = text.slice(0, MAX_TEXT);
      truncated = true;
      break;
    }
  }
  return { text, selected: false, truncated };
}

/**
 * Modal formula preview. `read()` returns a snapshot, `source()` resolves to the session messages
 * or null, `typeset(tex, display, target)` renders sanitized KaTeX into target, `copy(text)` writes
 * the clipboard.
 */
export function createMathPreview({
  document: doc,
  extractor,
  read,
  source = null,
  typeset,
  copy,
  beforeOpen = null,
  inplace = null,
  setTimer = (fn, ms) => setTimeout(fn, ms),
}) {
  let root = null;
  let body = null;
  let label = null;
  let snapshot = null;
  let size = 20;
  let keyListener = null;
  const node = (tag, cls, text) => {
    const e = doc.createElement(tag);
    if (cls) e.className = cls;
    if (text !== undefined) e.textContent = text;
    return e;
  };
  const button = (text, title, action) => {
    const b = node('button', '', text);
    b.setAttribute('type', 'button');
    b.setAttribute('title', title);
    b.setAttribute('aria-label', title);
    b.addEventListener('click', action);
    return b;
  };

  function formula(item) {
    const card = node('section', item.display ? 'ws-math-card' : 'ws-math-inline');
    const view = node('div', 'ws-math-render');
    const details = node('details', 'ws-math-source');
    details.appendChild(node('summary', '', STRINGS.source));
    details.appendChild(node('pre', '', item.source));
    const copyBtn = button(STRINGS.copy, STRINGS.copyTitle, async () => {
      try {
        await copy(item.source);
        copyBtn.textContent = STRINGS.copied;
      } catch {
        copyBtn.textContent = STRINGS.copyFailed;
      }
    });
    try {
      typeset(item.tex, item.display, view);
    } catch (err) {
      view.appendChild(node('p', 'ws-math-error', STRINGS.renderFailed(err?.message ?? String(err))));
      details.open = true;
    }
    card.append(view, copyBtn, details);
    return card;
  }

  function loadSources(snap) {
    if (typeof source !== 'function') {
      snap.sources = null;
      return;
    }
    snap.sources = undefined;
    let done = false;
    const finish = (messages) => {
      if (done) return;
      done = true;
      snap.sources = Array.isArray(messages) ? messages : null;
      if (snapshot === snap && root) paint();
    };
    setTimer(() => finish(null), SOURCE_WAIT_MS);
    Promise.resolve().then(() => source()).then(finish, () => finish(null));
  }

  function paint() {
    body.replaceChildren();
    const where = snapshot.selected ? STRINGS.selection : STRINGS.screen;
    if (snapshot.sources === undefined) {
      label.textContent = where + STRINGS.reading;
      return;
    }
    const result = extractor.collect(snapshot);
    const displays = result.items.filter((item) => item.display);
    const inlines = result.items.filter((item) => !item.display);
    label.textContent = where + (result.fromSource ? STRINGS.fromSession : '') + STRINGS.counts(displays.length, inlines.length);
    if (snapshot.truncated || result.limited) body.appendChild(node('p', 'ws-math-note', STRINGS.limited));
    if (result.fromSource) body.appendChild(node('p', 'ws-math-note', STRINGS.sourceNote));
    else if (!snapshot.selected) body.appendChild(node('p', 'ws-math-note', STRINGS.screenNote));
    if (result.error) body.appendChild(node('p', 'ws-math-note', result.error));
    if (!result.items.length && !result.error) body.appendChild(node('p', 'ws-math-note', STRINGS.none));
    for (const item of displays) body.appendChild(formula(item));
    if (!inlines.length) return;
    const list = node('div', 'ws-math-inline-list');
    const renderInlines = () => list.replaceChildren(...inlines.map(formula));
    if ((snapshot.selected && !displays.length) || inlines.length <= INLINE_OPEN) {
      renderInlines();
      body.appendChild(list);
    } else {
      const group = node('details', 'ws-math-inlines');
      group.appendChild(node('summary', '', STRINGS.inlineGroup(inlines.length)));
      group.appendChild(list);
      let rendered = false;
      group.addEventListener('toggle', () => {
        if (group.open && !rendered) {
          rendered = true;
          renderInlines();
        }
      });
      body.appendChild(group);
    }
  }

  function close() {
    if (!root) return;
    root.remove();
    root = body = label = snapshot = null;
    if (keyListener) doc.removeEventListener('keydown', keyListener, true);
    keyListener = null;
  }

  function open() {
    if (root) {
      snapshot = read();
      loadSources(snapshot);
      paint();
      return;
    }
    snapshot = read();
    loadSources(snapshot);
    beforeOpen?.();
    root = node('div', 'ws-math-backdrop');
    root.setAttribute('id', 'ws-math-preview');
    const panel = node('section', 'ws-math-panel');
    panel.setAttribute('role', 'dialog');
    panel.setAttribute('aria-modal', 'true');
    panel.setAttribute('aria-label', STRINGS.dialog);
    panel.setAttribute('tabindex', '-1');
    const top = node('div', 'ws-math-toolbar');
    label = node('strong', 'ws-math-title');
    const resize = (d) => {
      size = Math.max(16, Math.min(36, size + d));
      body.style.fontSize = `${size}px`;
    };
    const extras = [];
    if (inplace && typeof inplace.get === 'function' && typeof inplace.set === 'function') {
      // Cycle the terminal's in-place mode: render -> mark -> off.
      // The accessible name carries the current mode as well as what the button does.
      const label = () => `${STRINGS.inplace(inplace.get())}（${STRINGS.inplaceTitle}）`;
      const modeBtn = button(STRINGS.inplace(inplace.get()), STRINGS.inplaceTitle, () => {
        const next = INPLACE_ORDER[(INPLACE_ORDER.indexOf(inplace.get()) + 1) % INPLACE_ORDER.length];
        inplace.set(next);
        modeBtn.textContent = STRINGS.inplace(inplace.get());
        modeBtn.setAttribute('aria-label', label());
      });
      modeBtn.setAttribute('aria-label', label());
      modeBtn.classList.add('ws-math-inplace-mode');
      extras.push(modeBtn);
    }
    top.append(label, ...extras,
      button('−', STRINGS.smaller, () => resize(-2)),
      button('＋', STRINGS.larger, () => resize(2)),
      button('↻', STRINGS.reread, () => { snapshot = read(); loadSources(snapshot); paint(); }),
      button('×', STRINGS.close, close));
    body = node('div', 'ws-math-body');
    body.style.fontSize = `${size}px`;
    panel.append(top, body);
    root.appendChild(panel);
    doc.body.appendChild(root);
    root.addEventListener('click', (e) => { if (e.target === root) close(); });
    // Keep terminal gesture handlers from seeing events inside the dialog.
    for (const name of ['pointerdown', 'pointerup', 'mousedown', 'mouseup', 'touchstart', 'touchmove', 'touchend', 'wheel', 'keydown', 'keyup']) {
      root.addEventListener(name, (e) => e.stopPropagation(), { passive: true });
    }
    keyListener = (e) => {
      if (!root) return;
      if (e.key === 'Escape') {
        e.preventDefault();
        e.stopImmediatePropagation?.();
        close();
      }
    };
    doc.addEventListener('keydown', keyListener, true);
    paint();
    panel.focus?.({ preventScroll: true });
  }

  return { open, close, get isOpen() { return Boolean(root); } };
}
