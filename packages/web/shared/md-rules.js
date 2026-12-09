// markdown-it rule plugins and table planning for md-dom (port of the legacy md.js rules).
// Pure functions over markdown-it state and source strings; no DOM access.

const NUM_STRIP = /\*\*|\$|\\(?:pm|mp|times|cdot|approx|sim)|[±×·−–—\s%^{}()~≈<>]/g;
const FIGMARK = /^\[\[(?!(?:PAGE|FIG|TAB|EQ)-CONT\]\])[^\][\s]{1,12}\]\]/;
const BLOCK_START = /^\s*(#{1,6}\s|>|\||```|~~~|\$\$|\[\[)/;
const LIST_START = /^\s*([-*+]|\d+[.)])\s+/;
const LATEX_ENV_RE = /^\\begin\{(equation\*?|align\*?|alignat\*?|gather\*?|aligned|alignedat|gathered|cases|matrix|pmatrix|bmatrix|Bmatrix|vmatrix|Vmatrix)\}/;

/**
 * Inline-math detector shared by inline parsing and table cell splitting.
 * Returns the index of the closing `$` when text[i] opens inline math, otherwise -1.
 * Pandoc rules: no whitespace after the opening or before the closing `$`; a digit after
 * the closing `$` is accepted only when the body looks like math (no spaces, has a command).
 */
export function mathClose(text, i) {
  if (text[i] === '$' && text[i - 1] !== '\\') {
    const end = text.indexOf('$', i + 1);
    const body = end > i + 1 ? text.slice(i + 1, end) : '';
    const okOpen = end > i + 1 && !/\s/.test(text[i + 1]);
    const digitAfter = /\d/.test(text[end + 1] || '');
    const okClose = end > i + 1 && !/\s/.test(text[end - 1])
      && (!digitAfter || (!/\s/.test(body) && body.includes('\\')));
    if (okOpen && okClose && end - i < 400 && text[end - 1] !== '\\') return end;
  }
  return -1;
}

/** Share of CJK characters among CJK plus Latin letters (digits, punctuation and TeX are ignored). */
export function cjkRatio(s) {
  if (!s) return 0;
  const cjk = (String(s).match(/[一-鿿]/g) || []).length;
  const lat = (String(s).match(/[A-Za-z]/g) || []).length;
  return (cjk + lat) ? cjk / (cjk + lat) : 0;
}

function numish(c) {
  const s = String(c || '').trim();
  if (!s) return null;
  if (/^(n\.?\s?r\.?|n\/?a|[-–—])$/i.test(s)) return true;
  if (!/\d/.test(s)) return false;
  return /^[-+\d.,eE]*$/.test(s.replace(NUM_STRIP, ''));
}

function groupStarts(rows, width) {
  const first = rows.map((r) => String(r[0] || '').trim());
  if (first[0] && first.some((x) => !x)) {
    const at = first.map((x, i) => (x && i ? i : -1)).filter((i) => i > 0);
    const lens = [0].concat(at).map((s, k, a) => (a[k + 1] || rows.length) - s);
    if (at.length && lens.filter((n) => n >= 2).length >= 2) return at;
  }
  for (let j = 0; j < width; j++) {
    const col = rows.map((r) => String(r[j] || '').trim());
    if (col.some((x) => !x)) continue;
    const runs = [];
    col.forEach((v, i) => {
      if (i && v === col[i - 1]) runs[runs.length - 1].n++;
      else runs.push({ v, at: i, n: 1 });
    });
    if (runs.length < 2 || runs.filter((r) => r.n >= 2).length < 2) continue;
    if (new Set(runs.map((r) => r.v)).size !== runs.length) continue;
    return runs.slice(1).map((r) => r.at);
  }
  return [];
}

function isDivider(line) {
  return /^\s*\|?[\s:|-]*-[\s:|-]*\|?\s*$/.test(line) && line.includes('-');
}

const lineOf = (state, n) => state.src.slice(state.bMarks[n] + state.tShift[n], state.eMarks[n]);

function mathInlineRule(state, silent) {
  if (state.src.charCodeAt(state.pos) !== 0x24) return false;
  const end = mathClose(state.src, state.pos);
  if (end < 0) return false;
  if (!silent) state.push('tp_math', '', 0).content = state.src.slice(state.pos + 1, end);
  state.pos = end + 1;
  return true;
}

function mathBlockRule(state, start, end, silent) {
  const first = lineOf(state, start).trim();
  if (!first.startsWith('$$')) return false;
  if (silent) return true;
  const buf = [];
  const s = first.slice(2);
  let next = start + 1;
  if (s.length && s.endsWith('$$')) buf.push(s.slice(0, -2));
  else {
    if (s) buf.push(s);
    while (next < end) {
      const l = lineOf(state, next).trim();
      next++;
      if (l.endsWith('$$')) { buf.push(l.replace(/\$\$$/, '')); break; }
      buf.push(l);
    }
  }
  const t = state.push('tp_mathblock', '', 0);
  t.content = buf.join('\n').trim();
  t.map = [start, next];
  state.line = next;
  return true;
}

function figcapRule(state, start, end, silent) {
  const first = lineOf(state, start).trim();
  if (!FIGMARK.test(first)) return false;
  if (silent) return true;
  const buf = [];
  const same = first.replace(FIGMARK, '').trim();
  let next = start + 1;
  if (same) buf.push(same);
  else {
    while (next < end) {
      const l = lineOf(state, next);
      if (!l.trim() || BLOCK_START.test(l) || LIST_START.test(l)) break;
      buf.push(l.trim());
      next++;
    }
  }
  state.push('tp_figcap_open', 'div', 1).map = [start, next];
  const inl = state.push('inline', '', 0);
  inl.content = buf.join(' ');
  inl.map = [start, next];
  inl.children = [];
  state.push('tp_figcap_close', 'div', -1);
  state.line = next;
  return true;
}

function tableRule(state, start, end, silent) {
  if (start + 1 >= end) return false;
  const first = lineOf(state, start);
  if (!/^\s*\|/.test(first) || !isDivider(lineOf(state, start + 1))) return false;
  if (silent) return true;
  const lines = [first, lineOf(state, start + 1)];
  let next = start + 2;
  while (next < end && /^\s*\|/.test(lineOf(state, next))) lines.push(lineOf(state, next++));
  const t = state.push('tp_table', '', 0);
  t.meta = { lines };
  t.map = [start, next];
  state.line = next;
  return true;
}

function latexInlineRule(state, silent) {
  if (!state.env || !state.env.latexDelims) return false;
  const { src, pos } = state;
  if (src.charCodeAt(pos) !== 0x5c) return false;
  const ch = src[pos + 1];
  let right = '';
  let display = false;
  if (ch === '(') right = '\\)';
  else if (ch === '[') { right = '\\]'; display = true; } else return false;
  const close = src.indexOf(right, pos + 2);
  if (close < 0 || close - pos > 16384) return false;
  const inner = src.slice(pos + 2, close);
  if (!inner.trim()) return false;
  if (!silent) state.push(display ? 'tp_math_d_inline' : 'tp_math', '', 0).content = inner.trim();
  state.pos = close + 2;
  return true;
}

function latexBlockRule(state, start, end, silent) {
  if (!state.env || !state.env.latexDelims) return false;
  const first = lineOf(state, start).trim();
  let closeTok;
  let dropDelim = false;
  if (first.startsWith('\\[')) {
    closeTok = '\\]';
    dropDelim = true;
  } else {
    const em = LATEX_ENV_RE.exec(first);
    if (!em) return false;
    closeTok = `\\end{${em[1]}}`;
  }
  if (silent) return true;
  const buf = [];
  let s = dropDelim ? first.slice(2) : first;
  let next = start + 1;
  if (s.includes(closeTok)) {
    if (dropDelim) s = s.slice(0, s.lastIndexOf(closeTok));
    if (s.trim()) buf.push(s);
  } else {
    if (s.trim()) buf.push(s);
    while (next < end) {
      const l = lineOf(state, next);
      next++;
      const lt = l.trim();
      if (lt.includes(closeTok)) {
        const piece = dropDelim ? lt.slice(0, lt.lastIndexOf(closeTok)) : lt;
        if (piece.trim()) buf.push(piece);
        break;
      }
      buf.push(l);
    }
  }
  const t = state.push('tp_mathblock', '', 0);
  t.content = buf.join('\n').trim();
  t.map = [start, next];
  state.line = next;
  return true;
}

function wikiInlineRule(state, silent) {
  if (!state.env || !state.env.wiki) return false;
  const { src, pos } = state;
  let embed = false;
  let start;
  if (src.startsWith('![[', pos)) { embed = true; start = pos + 3; } else if (src.startsWith('[[', pos)) start = pos + 2;
  else return false;
  const close = src.indexOf(']]', start);
  if (close < 0 || close - start > 300) return false;
  const raw = src.slice(start, close);
  if (!raw.trim() || raw.includes('\n')) return false;
  if (!silent) {
    const bar = raw.indexOf('|');
    const target = (bar >= 0 ? raw.slice(0, bar) : raw).trim();
    const alias = (bar >= 0 ? raw.slice(bar + 1) : raw).trim();
    state.push(embed ? 'tp_wiki_embed' : 'tp_wikilink', '', 0).meta = { target, alias };
  }
  state.pos = close + 2;
  return true;
}

/** Install the math, LaTeX, figure-caption, table and wiki-link rules on a markdown-it instance. */
export function installMarkdownRules(md, { figures = false } = {}) {
  const interrupt = { alt: ['paragraph', 'reference', 'blockquote', 'list'] };
  md.block.ruler.before('fence', 'tp_mathblock', mathBlockRule, interrupt);
  md.block.ruler.before('fence', 'tp_latexblock', latexBlockRule, interrupt);
  if (figures) md.block.ruler.before('fence', 'tp_figcap', figcapRule, interrupt);
  md.block.ruler.before('fence', 'tp_table', tableRule, { alt: ['paragraph', 'reference'] });
  md.inline.ruler.before('escape', 'tp_math', mathInlineRule);
  md.inline.ruler.before('escape', 'tp_latex_inline', latexInlineRule);
  md.inline.ruler.before('link', 'tp_wikilink', wikiInlineRule);
  return md;
}

/**
 * Split one pipe-table row into cells. `|` separates cells only outside inline math (and outside
 * `\(...\)` when LaTeX delimiters are enabled); `\|` outside math is a literal pipe.
 */
export function splitTableRow(line, { latexDelims = false } = {}) {
  let s = String(line ?? '').trim();
  if (s.startsWith('|')) s = s.slice(1);
  if (s.endsWith('|') && !s.endsWith('\\|')) s = s.slice(0, -1);
  const out = [];
  let cur = '';
  for (let i = 0; i < s.length; i++) {
    if (s[i] === '\\' && s[i + 1] === '|') { cur += '|'; i++; continue; }
    if (latexDelims && s[i] === '\\' && s[i + 1] === '(') {
      const close = s.indexOf('\\)', i + 2);
      if (close > i + 1 && close - i < 400) { cur += s.slice(i, close + 2); i = close + 1; continue; }
    }
    const end = mathClose(s, i);
    if (end > 0) { cur += s.slice(i, end + 1); i = end; continue; }
    if (s[i] === '|') { out.push(cur.trim()); cur = ''; continue; }
    cur += s[i];
  }
  out.push(cur.trim());
  return out;
}

/**
 * Plan a pipe table: pad every row to one width (a short header is padded on the left when the
 * first body column is a row-group label), pick per-column alignment classes, and find group rows.
 */
export function planTable(lines, { latexDelims = false } = {}) {
  const split = (line) => splitTableRow(line, { latexDelims });
  const hcells = split(lines[0]);
  const rows = lines.slice(2).map(split);
  const width = Math.max(hcells.length, ...rows.map((r) => r.length));
  const pad = (n) => Array(Math.max(0, n)).fill('');
  const groupCol = rows.some((r) => r.length === width && !r[0]);
  const head = hcells.length < width && groupCol
    ? pad(width - hcells.length).concat(hcells)
    : hcells.concat(pad(width - hcells.length));
  const seps = split(lines[1] || '');
  const colClasses = Array.from({ length: width }, (_, j) => {
    const s = (seps[j] || '').trim();
    if (/^:-+:$/.test(s)) return 'tp-c';
    if (/^-+:$/.test(s)) return 'tp-num';
    const votes = rows.map((r) => numish(r[j])).filter((v) => v !== null);
    const yes = votes.filter(Boolean).length;
    return yes >= 2 && yes >= votes.length * 0.6 ? 'tp-num' : '';
  });
  return { head, rows, width, colClasses, groupRows: new Set(groupStarts(rows, width)) };
}
