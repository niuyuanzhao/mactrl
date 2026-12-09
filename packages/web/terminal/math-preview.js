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

const STRINGS = Object.freeze({
  dialog: '公式预览',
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

const squash = (s) => String(s).replace(/\s+/g, '');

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
    const keyed = extract(md, false).items.map((it) => ({ it, key: squash(renderedForm(it.source)) }));
    entry = { keyed, prose: null };
    if (sourceCache.size >= SOURCE_CACHE_MAX) sourceCache.delete(sourceCache.keys().next().value);
    sourceCache.set(md, entry);
    return entry;
  }

  const proseKeys = (md) => md.split('\n').map((line) => squash(renderedForm(line
    .replace(/^\s*(?:[-*+]|\d+[.)]|#{1,6}|>)\s+/, '').replace(/\*\*|__|`/g, ''))))
    .filter((k) => k.length >= 16);

  function fromSource(messages, text, selected) {
    const hay = squash(text);
    const found = new Map();
    if (!hay || !Array.isArray(messages)) return [];
    for (const md of messages) {
      if (typeof md !== 'string' || !md || !MATH_CAND_RE.test(md)) continue;
      const entry = cachedSourceExtract(md);
      if (!entry.keyed.length) continue;
      let shown = selected || entry.keyed.some((k) => k.key.length >= 8 && hay.includes(k.key));
      if (!shown) {
        if (!entry.prose) entry.prose = proseKeys(md);
        shown = entry.prose.some((k) => hay.includes(k));
      }
      if (!shown) continue;
      for (const k of entry.keyed) {
        if (!k.key || (selected && k.key.length < 4 && k.key !== hay)) continue;
        const idx = hay.indexOf(k.key);
        const id = (k.it.display ? 'D' : 'I') + k.it.source;
        if (idx >= 0 && !found.has(id)) found.set(id, { ...k.it, key: k.key, at: idx });
      }
    }
    return [...found.values()].sort((a, b) => a.at - b.at);
  }

  function collect(snap) {
    const src = snap.sources ? fromSource(snap.sources, snap.text, snap.selected) : [];
    const screen = extract(snap.text, snap.selected && !src.length);
    const keys = src.map((x) => x.key);
    const extra = screen.items.filter((it) => {
      const k = squash(it.source);
      return !keys.some((key) => key.includes(k));
    });
    return { items: [...src, ...extra], fromSource: src.length, limited: screen.limited, error: screen.error };
  }

  return { extract, fromSource, collect };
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
    top.append(label,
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
