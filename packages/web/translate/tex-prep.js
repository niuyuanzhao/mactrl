// LaTeX source preprocessing and formatting helpers: comment splitting, balanced braces,
// \input/\include inlining, user macro collection & expansion, inline macro normalization,
// math environment Markdown wrapping, tabular-to-GFM conversion, algorithmic pseudocode, and the
// parser-free translatability probe.
import { translatable } from './units.js';

const TEX_INLINE_DEPTH = 8;
const TEX_INLINE_MAX = 3 * 1024 * 1024;
const TEX_EXPAND_MAX = 8 * 1024 * 1024;
const TEX_CMD_RE = /\\([a-zA-Z]+)\*?/y;
const TEX_EXPAND_WORD_RE = /\\([A-Za-z@]+)/y;
const TEX_EXPAND_ARG_RE = /\\([A-Za-z@]+|.)/y;
const ALG_LINE = /\\(State|Statex|ForAll|For|EndFor|While|EndWhile|If|ElsIf|Else|EndIf|Repeat|Until|Loop|EndLoop|Function|EndFunction|Procedure|EndProcedure|Require|Ensure|Input|Output)(?![A-Za-z])/g;

const TEX_KEEP = new Set([
  'begin', 'end', 'section', 'subsection', 'subsubsection',
  'paragraph', 'subparagraph', 'caption', 'label', 'ref', 'eqref', 'autoref', 'cref',
  'Cref', 'cite', 'citep', 'citet', 'citealp', 'input', 'include', 'includegraphics',
  'item', 'textbf', 'emph', 'textit', 'texttt', 'url', 'multicolumn', 'multirow',
]);

/** Split one LaTeX line into `[code, comment]` at the first unescaped `%` (handling `\\%`). */
export function texCut(ln) {
  const s = String(ln ?? '');
  let j = 0;
  while (j < s.length) {
    if (s[j] === '\\') { j += 2; continue; }
    if (s[j] === '%') return [s.slice(0, j), s.slice(j + 1)];
    j++;
  }
  return [s, null];
}

/** Read a balanced `{...}` group starting at `s[i] === '{'`, returning `[inner, nextIndex]`. */
export function texBrace(s, i) {
  let d = 0;
  const st = i;
  while (i < s.length) {
    if (s[i] === '\\') { i += 2; continue; }
    if (s[i] === '{') d++;
    else if (s[i] === '}') { d--; if (!d) return [s.slice(st + 1, i), i + 1]; }
    i++;
  }
  return [s.slice(st + 1), s.length];
}

/** Normalize whitelisted inline LaTeX macros and typography into Markdown (unknown macros pass through). */
export function texNorm(t) {
  const src = String(t ?? '');
  let out = '';
  let i = 0;
  const len = src.length;
  while (i < len) {
    const bs = src.indexOf('\\', i);
    if (bs < 0) { out += i ? src.slice(i) : src; break; }
    if (bs > i) { out += src.slice(i, bs); i = bs; }
    TEX_CMD_RE.lastIndex = i;
    const m = TEX_CMD_RE.exec(src);
    if (!m) { out += src.slice(i, i + 2); i += 2; continue; }
    const name = m[1];
    let j = TEX_CMD_RE.lastIndex;
    while (src[j] === ' ') j++;
    const arg = () => (src[j] === '{' ? texBrace(src, j) : null);
    let a;
    if (/^(citep|citet|cite|citealp|citeauthor)$/.test(name) && (a = arg())) {
      out += `[${a[0].split(',').map((k) => k.trim()).join(', ')}]`;
      i = a[1];
      continue;
    }
    if (/^(ref|eqref|autoref|Cref|cref|pageref)$/.test(name) && (a = arg())) {
      out += `[${a[0]}]`;
      i = a[1];
      continue;
    }
    if (/^(textbf|bf|strong)$/.test(name) && (a = arg())) {
      out += `**${texNorm(a[0])}**`;
      i = a[1];
      continue;
    }
    if (/^(emph|textit|it|textsl)$/.test(name) && (a = arg())) {
      out += `*${texNorm(a[0])}*`;
      i = a[1];
      continue;
    }
    if (/^(texttt|verb|path|url)$/.test(name) && (a = arg())) {
      out += `\`${a[0]}\``;
      i = a[1];
      continue;
    }
    if (/^(label|vspace|hspace|centering|noindent|newpage|clearpage|small|footnotesize|scriptsize|tiny|normalsize|large|Large|huge|linebreak|indent|par|toprule|midrule|bottomrule|hline|xspace)$/.test(name)) {
      a = arg();
      i = a ? a[1] : j;
      continue;
    }
    out += m[0];
    i = TEX_CMD_RE.lastIndex;
  }
  return out.replace(/~/g, ' ').replace(/``/g, '"').replace(/''/g, '"')
    .replace(/\\ /g, ' ').replace(/---/g, '—').replace(/--/g, '–')
    .replace(/\s+/g, ' ').trim();
}

/**
 * Format a LaTeX math environment body into `$$...$$` Markdown for KaTeX. When `labels` (from
 * `/api/texbuild`) is supplied, `\label{k}` becomes `\tag{n}` (per row in align/gather).
 */
export function texMathMd(name, inner, labels = null) {
  const base = String(name || '').replace('*', '');
  let b = String(inner || '').replace(/\\(nonumber|notag)\b/g, '').replace(/\\vspace\*?\s*\{[^}]*\}/g, '').trim();
  const num = (k) => { const x = labels && labels[k.trim()]; return x && x.n ? x.n : null; };
  if (labels && /&|\\\\/.test(b) && /^(align|alignat|flalign|gather|eqnarray)$/.test(base)) {
    let any = false;
    let body = b.replace(/\\label\{([^}]*)\}/g, (_m, k) => {
      const n = num(k);
      if (!n) return '';
      any = true;
      return `\\tag{${n}}`;
    }).trim();
    if (any) {
      if (base === 'eqnarray') body = body.replace(/&\s*(\S+?)\s*&/g, '&$1 ');
      const env = base === 'gather' ? 'gather*' : 'align*';
      return `$$\n\\begin{${env}}\n${body}\n\\end{${env}}\n$$`;
    }
  }
  const tags = labels ? (b.match(/\\label\{[^}]*\}/g) || []).map((x) => num(x.slice(7, -1))).filter(Boolean) : [];
  b = b.replace(/\\label\{[^}]*\}/g, '').trim();
  if (!/^(equation|displaymath|math)$/.test(base) && /&|\\\\/.test(b)) {
    b = base === 'eqnarray' ? `\\begin{array}{rcl}\n${b}\n\\end{array}`
      : /^(align|alignat|flalign|split)$/.test(base) ? `\\begin{aligned}\n${b}\n\\end{aligned}`
        : `\\begin{gathered}\n${b}\n\\end{gathered}`;
  }
  if (!b) return '';
  return `$$\n${b}${tags.length ? `\n\\tag{${tags.join(', ')}}` : ''}\n$$`;
}

/** Format `\textsuperscript` / `\textsubscript` content into KaTeX `$^{...}$` / `$_{...}$`. */
export function texScript(sup, inner) {
  const body = String(inner).split(/(\$[^$]*\$)/)
    .map((p, i) => (i % 2 ? p.slice(1, -1) : (p.trim() ? `\\text{${p}}` : ''))).join('');
  return `$${sup ? '^' : '_'}{${body}}$`;
}

function texSplitTop(s, sep) {
  const out = [];
  let d = 0;
  let last = 0;
  for (let i = 0; i < s.length; i++) {
    const ch = s[i];
    if (ch === '\\') {
      if (sep === '\\\\' && d === 0 && s[i + 1] === '\\') {
        out.push(s.slice(last, i)); i++; last = i + 1; continue;
      }
      i++; continue;
    }
    if (ch === '{') d++;
    else if (ch === '}') d = Math.max(0, d - 1);
    else if (sep === '&' && ch === '&' && d === 0) { out.push(s.slice(last, i)); last = i + 1; }
  }
  out.push(s.slice(last));
  return out;
}

function texColCount(spec) {
  let s = String(spec || '');
  for (let k = 0; k < 4 && /\*\{\d+\}\{/.test(s); k++) {
    s = s.replace(/\*\{(\d+)\}\{([^{}]*)\}/g, (_, n, c) => c.repeat(Number(n)));
  }
  let bare = '';
  for (let i = 0; i < s.length; i++) {
    if (s[i] === '{') { i = texBrace(s, i)[1] - 1; continue; }
    bare += s[i];
  }
  return (bare.match(/[lcrXSpmb]/g) || []).length;
}

const texOutsideMath = (s, fn) => s.split(/(\$[^$]*\$)/).map((p, i) => (i % 2 ? p : fn(p))).join('');

function texUnwrap(s, names, fn) {
  const r = new RegExp(`\\\\(${names})(?![A-Za-z])\\s*(?:\\[[^\\]]*\\]\\s*)*\\{`, 'g');
  let m;
  while ((m = r.exec(s))) {
    if ((s.slice(0, m.index).match(/(?:^|[^\\])\$/g) || []).length % 2) continue;
    const [inner, e] = texBrace(s, m.index + m[0].length - 1);
    s = s.slice(0, m.index) + fn(m[1], inner) + s.slice(e);
    r.lastIndex = m.index;
  }
  return s;
}

function texCell(c) {
  let s = String(c || '').replace(/^\s*\\(?:bf|bfseries)\s+([\s\S]*)$/, '\\textbf{$1}');
  s = texUnwrap(s, 'makebox|mbox|textup|textrm|textnormal|textmd|text', (_, x) => x);
  s = texUnwrap(s, 'textsuperscript|textsubscript', (k, x) => texScript(k === 'textsuperscript', x));
  s = texOutsideMath(s, (p) => p
    .replace(/\\(?:rowcolor|cellcolor)\s*(?:\[[^\]]*\])?\{[^}]*\}/g, '')
    .replace(/\{\\(?:bf|bfseries)\s+([^{}]*)\}/g, '\\textbf{$1}')
    .replace(/\{\\(?:em|it|itshape)\s+([^{}]*)\}/g, '\\emph{$1}')
    .replace(/\{\\(?:tt|ttfamily)\s+([^{}]*)\}/g, '\\texttt{$1}')
    .replace(/\\rule(?:\[[^\]]*\])?\{[^}]*\}\{[^}]*\}/g, '—')
    .replace(/\\q?quad\b\s*/g, '  ').replace(/\\[,;:]\s*/g, ' ').replace(/\\!/g, '')
    .replace(/\\(?:bfseries|boldmath|itshape|mdseries|normalfont|rmfamily|arraybackslash|raggedright|raggedleft)\b\s*/g, ''));
  for (const cmd of ['shortstack', 'makecell']) {
    let k;
    while ((k = s.indexOf(`\\${cmd}`)) >= 0) {
      let j = k + cmd.length + 1;
      if (s[j] === '[') j = s.indexOf(']', j) + 1;
      if (s[j] !== '{') break;
      const [inner, e] = texBrace(s, j);
      s = s.slice(0, k) + inner.replace(/\\\\(\[[^\]]*\])?/g, ' ') + s.slice(e);
    }
  }
  s = texNorm(s);
  return s.split(/(\$[^$]*\$)/).map((p, i) => {
    if (!(i % 2)) return p.replace(/\\([%&_#])/g, '$1').replace(/[{}]/g, '');
    const m = p.slice(1, -1).trim();
    return m ? `$${m}$` : '';
  }).join('').trim();
}

function texSpan(cell) {
  const s = cell.trim();
  let m = /^\\multicolumn\s*\{(\d+)\}\s*\{/.exec(s);
  if (m) {
    const specEnd = texBrace(s, m[0].length - 1)[1];
    let j = specEnd;
    while (s[j] === ' ') j++;
    if (s[j] !== '{') return null;
    const [x, e] = texBrace(s, j);
    return [x + s.slice(e), Number(m[1])];
  }
  m = /^\\multirow\s*(?:\[[^\]]*\])?\s*\{[^}]*\}\s*(?:\[[^\]]*\])?\s*\{[^}]*\}\s*\{/.exec(s);
  if (m) {
    const [x, e] = texBrace(s, m[0].length - 1);
    return [x + s.slice(e), 1];
  }
  return null;
}

/** Convert a LaTeX tabular column spec + body into a GFM Markdown table, or null when columns overflow. */
export function texTable(spec, body) {
  const ncol = texColCount(spec);
  if (!ncol) return null;
  const rows = [];
  let sawRule = false;
  let headEnd = -1;
  for (let r of texSplitTop(body, '\\\\')) {
    r = r.replace(/^\s*\[[^\]]*\]/, '');
    let mid = false;
    r = r.replace(/\\(toprule|midrule|bottomrule|hline|specialrule|addlinespace|cline|cmidrule)(\([^)]*\))?(\[[^\]]*\])?(\{[^}]*\})*/g,
      (_, k) => {
        if ((k === 'midrule' || (k === 'hline' && sawRule)) && rows.length) mid = true;
        if (k === 'toprule' || k === 'hline') sawRule = true;
        return '';
      });
    if (mid && headEnd < 0) headEnd = rows.length;
    if (!r.trim()) continue;
    rows.push(r);
  }
  if (!rows.length) return null;
  if (headEnd < 1) headEnd = 1;
  const grid = [];
  for (let k = 0; k < rows.length; k++) {
    const out = [];
    for (const c of texSplitTop(rows[k], '&')) {
      const sp = texSpan(c);
      if (!sp) { out.push(texCell(c)); continue; }
      out.push(texCell(sp[0]));
      for (let n = 1; n < sp[1]; n++) out.push('');
    }
    if (out.length > ncol) return null;
    while (out.length < ncol) out.push('');
    grid.push(out);
  }
  const header = [];
  for (let j = 0; j < ncol; j++) {
    const parts = [];
    for (let k = 0; k < headEnd; k++) {
      const x = grid[k][j];
      if (x && parts[parts.length - 1] !== x) parts.push(x);
    }
    header.push(parts.join(' '));
  }
  const esc = (x) => x.split(/(\$[^$]*\$)/).map((p, i) => (i % 2 ? p : p.replace(/\|/g, '\\|'))).join('');
  const line = (r) => `| ${r.map(esc).join(' | ')} |`;
  const out = [line(header), `| ${header.map(() => '---').join(' | ')} |`];
  for (const r of grid.slice(headEnd)) out.push(line(r));
  return out.join('\n');
}

/** Extract all balanced `tabular`/`tabular*`/`tabularx` blocks `{at, spec, body, src}` from LaTeX source. */
export function texTabulars(s) {
  const out = [];
  const re = /\\begin\{(tabular\*?|tabularx)\}/g;
  let m;
  while ((m = re.exec(s))) {
    const name = m[1];
    let j = re.lastIndex;
    const ws = () => { while (/\s/.test(s[j] || '')) j++; };
    ws();
    if (s[j] === '[') { j = s.indexOf(']', j) + 1; ws(); }
    if (name !== 'tabular') { if (s[j] !== '{') continue; j = texBrace(s, j)[1]; ws(); }
    if (s[j] !== '{') continue;
    const [spec, bodyAt] = texBrace(s, j);
    const open = `\\begin{${name}}`;
    const close = `\\end{${name}}`;
    let depth = 1;
    let k = bodyAt;
    while (depth > 0) {
      const o = s.indexOf(open, k);
      const c = s.indexOf(close, k);
      if (c < 0) { k = -1; break; }
      if (o >= 0 && o < c) { depth++; k = o + open.length; } else { depth--; k = c + close.length; }
    }
    if (k < 0) continue;
    out.push({ at: m.index, spec, body: s.slice(bodyAt, k - close.length), src: s.slice(m.index, k) });
    re.lastIndex = k;
  }
  return out;
}

/** Convert an `algorithmic` (algpseudocode) body into an md-dom ```` ```algorithm ```` block, or null. */
export function texAlgorithm(inner, numbered = false, caption = null) {
  const hits = [];
  let m;
  ALG_LINE.lastIndex = 0;
  while ((m = ALG_LINE.exec(inner))) hits.push({ cmd: m[1], at: m.index, end: ALG_LINE.lastIndex });
  if (!hits.length) return null;
  const lines = [];
  let depth = 0;
  let n = 0;
  const arg = (s, j) => {
    while (/\s/.test(s[j] || '')) j++;
    return s[j] === '{' ? texBrace(s, j) : ['', j];
  };
  const rest = (s) => texNorm(s
    .replace(/\\Comment\s*\{/g, '\\tpcmt{')
    .replace(/\\Return\b/g, '\\textbf{return}')
    .replace(/\\Call\s*\{([^}]*)\}\s*\{([^}]*)\}/g, '$1($2)'))
    .replace(/\\tpcmt\s*\{([^}]*)\}/g, '  ▷ $1');
  const kw = (w) => `**${w}**`;
  hits.forEach((h, idx) => {
    const seg = inner.slice(h.end, idx + 1 < hits.length ? hits[idx + 1].at : inner.length);
    let text = '';
    let num = true;
    let before = 0;
    let after = 0;
    let j = 0;
    let a;
    switch (h.cmd) {
      case 'State': text = rest(seg); break;
      case 'Statex': text = rest(seg); num = false; break;
      case 'Require': case 'Ensure': case 'Input': case 'Output':
        text = `${kw(`${h.cmd}:`)} ${rest(seg)}`; num = false; break;
      case 'For': case 'ForAll': case 'While':
        [a, j] = arg(seg, 0);
        text = `${kw(h.cmd === 'ForAll' ? 'for all' : h.cmd.toLowerCase())} ${texNorm(a)} ${kw('do')}${rest(seg.slice(j)).replace(/^(?=\S)/, ' ')}`;
        after = 1; break;
      case 'If': case 'ElsIf':
        [a, j] = arg(seg, 0);
        text = `${kw(h.cmd === 'If' ? 'if' : 'else if')} ${texNorm(a)} ${kw('then')}${rest(seg.slice(j)).replace(/^(?=\S)/, ' ')}`;
        if (h.cmd === 'ElsIf') { before = -1; after = 1; } else after = 1;
        break;
      case 'Else': text = `${kw('else')}${rest(seg).replace(/^(?=\S)/, ' ')}`; before = -1; after = 1; break;
      case 'Repeat': text = kw('repeat'); after = 1; break;
      case 'Loop': text = kw('loop'); after = 1; break;
      case 'Until': [a, j] = arg(seg, 0); before = -1; text = `${kw('until')} ${texNorm(a)}`; break;
      case 'Function': case 'Procedure': {
        const [name, j1] = arg(seg, 0);
        const [params] = arg(seg, j1);
        text = `${kw(h.cmd.toLowerCase())} ${texNorm(name)}(${texNorm(params)})`;
        after = 1; break;
      }
      default: text = kw(`end ${h.cmd.slice(3).toLowerCase()}`); before = -1;
    }
    depth = Math.max(0, depth + before);
    lines.push({ num: numbered && num ? ++n : 0, depth, text: text.trim() });
    depth += after;
  });
  const W = numbered && n ? String(n).length + 2 : 0;
  const body = lines.map((l) => (l.num ? `${l.num}:`.padEnd(W) : ' '.repeat(W)) + '  '.repeat(l.depth) + l.text);
  if (caption) body.unshift(caption);
  return `\`\`\`algorithm\n${body.join('\n')}\n\`\`\``;
}

function texJoin(dir, rel) {
  const out = [];
  for (const p of (dir ? dir.split('/') : []).concat(String(rel).split('/'))) {
    if (!p || p === '.') continue;
    if (p === '..') { out.pop(); continue; }
    out.push(p);
  }
  return out.join('/');
}

/** Recursively inline `\input{x}` / `\include{x}` using `get(path)` (defaulting to GET `/api/file`). */
export async function texInline(src, dir = '', { get = null, fetch: fetchImpl = globalThis.fetch } = {}) {
  const loader = typeof get === 'function' ? get : async (path) => {
    if (typeof fetchImpl !== 'function') return null;
    try {
      const r = await fetchImpl(`/api/file?path=${encodeURIComponent(path)}`);
      return r.ok ? await r.text() : null;
    } catch { return null; }
  };
  const seen = new Set();
  let budget = TEX_INLINE_MAX;
  const walk = async (text, depth) => {
    const out = [];
    for (const ln of String(text).split('\n')) {
      const [code, com] = texCut(ln);
      if (!/\\(input|include)\s*\{/.test(code)) { out.push(ln); continue; }
      const re = /\\(input|include)\s*\{([^}]*)\}/g;
      let built = '';
      let last = 0;
      let m;
      while ((m = re.exec(code))) {
        built += code.slice(last, m.index);
        last = re.lastIndex;
        const rel = m[2].trim();
        let got = null;
        for (const cand of /\.tex$/i.test(rel) ? [rel] : [`${rel}.tex`, rel]) {
          const path = texJoin(dir, cand);
          if (seen.has(path)) { got = ''; break; }
          if (depth >= TEX_INLINE_DEPTH || budget <= 0) break;
          got = await loader(path);
          if (got != null) { seen.add(path); budget -= got.length; got = await walk(got, depth + 1); break; }
        }
        built += got == null ? `\n\\tpmissing{${rel}}\n` : `\n${got}\n`;
      }
      built += code.slice(last);
      out.push(com !== null ? `${built}%${com}` : built);
    }
    return out.join('\n');
  };
  return walk(src, 0);
}

/** Collect `\newcommand`/`\renewcommand`/`\providecommand`/`\DeclareRobustCommand`/`\def`/`\DeclareMathOperator` definitions and source spans. */
export function texMacros(src) {
  const defs = new Map();
  const spans = [];
  const re = /\\(newcommand|renewcommand|providecommand|DeclareRobustCommand)\*?\s*(\{\s*)?\\([A-Za-z@]+)\s*(\})?|\\def\s*\\([A-Za-z@]+)((?:#\d)*)|\\DeclareMathOperator(\*?)\s*(\{\s*)?\\([A-Za-z@]+)\s*(\})?/g;
  let m;
  while ((m = re.exec(src))) {
    const ls = src.lastIndexOf('\n', m.index) + 1;
    if (texCut(src.slice(ls, m.index))[1] !== null) continue;
    let j = re.lastIndex;
    const ws = () => { while (/\s/.test(src[j] || '')) j++; };
    ws();
    let name;
    let n = 0;
    let d = null;
    let body;
    if (m[3]) {
      name = m[3];
      if (src[j] === '[') {
        const e = src.indexOf(']', j);
        n = parseInt(src.slice(j + 1, e), 10) || 0;
        j = e + 1;
        ws();
        if (src[j] === '[') { const e2 = src.indexOf(']', j); d = src.slice(j + 1, e2); j = e2 + 1; ws(); }
      }
      if (src[j] !== '{') continue;
      const [b, e] = texBrace(src, j); body = b; j = e;
      if (m[1] === 'providecommand' && defs.has(name)) { spans.push([m.index, j]); re.lastIndex = j; continue; }
    } else if (m[5]) {
      name = m[5];
      n = (m[6].match(/#/g) || []).length;
      if (src[j] !== '{') continue;
      const [b, e] = texBrace(src, j); body = b; j = e;
    } else {
      name = m[9];
      if (src[j] !== '{') continue;
      const [b, e] = texBrace(src, j); j = e;
      body = `\\operatorname${m[7] ? '*' : ''}{${b}}`;
    }
    defs.set(name, { n, d, body });
    spans.push([m.index, j]);
    re.lastIndex = j;
  }
  return { defs, spans };
}

/** Expand collected user macros in `text` (up to 10 passes, capped at 8 MB, preserving structural commands). */
export function texExpand(text, defs) {
  if (!defs || !defs.size) return text;
  let s = text;
  for (let pass = 0; pass < 10; pass++) {
    let out = '';
    let i = 0;
    let changed = false;
    const len = s.length;
    while (i < len) {
      const bs = s.indexOf('\\', i);
      if (bs < 0) { out += i ? s.slice(i) : s; break; }
      if (bs > i) { out += s.slice(i, bs); i = bs; }
      TEX_EXPAND_WORD_RE.lastIndex = i;
      const m = TEX_EXPAND_WORD_RE.exec(s);
      if (!m) { out += s.slice(i, i + 2); i += 2; continue; }
      const def = defs.get(m[1]);
      let k = TEX_EXPAND_WORD_RE.lastIndex;
      if (!def || TEX_KEEP.has(m[1])) { out += m[0]; i = k; continue; }
      const args = [];
      let need = def.n;
      let ok = true;
      if (need && def.d !== null) {
        if (s[k] === '[') { const e = s.indexOf(']', k); args.push(s.slice(k + 1, e)); k = e + 1; }
        else args.push(def.d);
        need--;
      }
      for (let a = 0; a < need; a++) {
        while (s[k] === ' ') k++;
        if (s[k] === '{') { const [v, e] = texBrace(s, k); args.push(v); k = e; }
        else if (s[k] === '\\') {
          TEX_EXPAND_ARG_RE.lastIndex = k;
          const t = TEX_EXPAND_ARG_RE.exec(s);
          args.push(t[0]); k = TEX_EXPAND_ARG_RE.lastIndex;
        } else if (s[k] && s[k] !== '\n') { args.push(s[k]); k++; } else { ok = false; break; }
      }
      if (!ok) { out += m[0]; i += m[0].length; continue; }
      if (!def.n && s[k] === '{' && s[k + 1] === '}') k += 2;
      out += def.body.replace(/#(\d)/g, (_, d) => (args[Number(d) - 1] != null ? args[Number(d) - 1] : ''));
      i = k;
      changed = true;
      if (out.length > TEX_EXPAND_MAX) return text;
    }
    s = out;
    if (!changed) break;
  }
  return s;
}

/** Full `.tex` preparation chain: inline `\input`/`\include`, strip macro definitions, expand outside verbatim environments. */
export async function texPrepare(src, dir = '', opts = {}) {
  const full = await texInline(src, dir, opts);
  const { defs, spans } = texMacros(full);
  let cut = '';
  let last = 0;
  for (const [a, b] of spans) { cut += full.slice(last, a); last = b; }
  cut += full.slice(last);
  return cut.split(/(\\begin\{(?:verbatim|lstlisting|minted|alltt)\}[\s\S]*?\\end\{(?:verbatim|lstlisting|minted|alltt)\})/)
    .map((part, i) => (i % 2 ? part : texExpand(part, defs))).join('');
}

/** Whether a LaTeX prose run is worth translating: has a 2+ letter word and is not mostly Chinese. */
export function texWorthy(s) {
  const t = String(s).replace(/\$[^$]*\$/g, ' ').replace(/\[[^\]]*\]/g, ' ');
  const kana = (t.match(/[぀-ヿ]/g) || []).length;
  const cjk = (t.match(/[一-鿿]/g) || []).length;
  if (!kana && cjk && cjk / Math.max(1, t.replace(/\s+/g, '').length) > 0.3) return false;
  return /\p{L}{2,}/u.test(t);
}

/** Fast early-exit translatability probe for `.tex` files (does not trigger lazy unified-latex loading). */
export function hasTranslatableTex(t, { ulatex = globalThis.ULATEX ?? null, requireParser = false } = {}) {
  const s = String(t || '');
  if (!s.trim()) return false;
  if (requireParser && !ulatex) return false;
  const bi = s.indexOf('\\begin{document}');
  let body = bi >= 0 ? s.slice(bi + '\\begin{document}'.length) : s;
  const ei = body.indexOf('\\end{document}');
  if (ei >= 0) body = body.slice(0, ei);
  if (bi >= 0) {
    const pre = s.slice(0, bi);
    const tm = /\\title\s*(?:\[[^\]]*\]\s*)?\{([^{}\\\n]{2,})\}/.exec(pre);
    if (tm) {
      const ls = pre.lastIndexOf('\n', tm.index) + 1;
      if (texCut(pre.slice(ls, tm.index))[1] === null && tm[1].trim()) return true;
    }
  }
  const lines = body.split('\n');
  let skipEnv = '';
  let inDisplayMath = false;
  let iffalseDepth = 0;
  let braceDepth = 0;
  const skipEnvRe = /\\begin\{(equation\*?|align\*?|alignat\*?|flalign\*?|gather\*?|multline\*?|eqnarray\*?|displaymath|math|split|tabular\*?|tabularx|verbatim\*?|lstlisting|minted|Verbatim|BVerbatim|LVerbatim|alltt|tikzpicture|pgfpicture|picture|forest|circuitikz|tikzcd|axis|longtable|supertabular|thebibliography|algorithm\*?|algorithmic|filecontents\*?|comment)\}/;
  const headingRe = /^\\(?:part|chapter|section|subsection|subsubsection|paragraph|subparagraph|caption|captionof)\*?(?:\[[^\]]*\])?\{([^{}\\]+)\}\s*$/;
  const maxLines = Math.min(lines.length, 400);
  for (let i = 0; i < maxLines; i++) {
    const [code, com] = texCut(lines[i]);
    const tr = code.trim();
    const prevBrace = braceDepth;
    for (let j = 0; j < code.length; j++) {
      if (code[j] === '\\') { j++; continue; }
      if (code[j] === '{') braceDepth++;
      else if (code[j] === '}') braceDepth = Math.max(0, braceDepth - 1);
    }
    if (skipEnv) { if (tr.includes(`\\end{${skipEnv}}`)) skipEnv = ''; continue; }
    if (inDisplayMath) { if (tr.includes('$$') || tr.includes('\\]')) inDisplayMath = false; continue; }
    if (iffalseDepth > 0) {
      if (/\\if(?!thenelse)/.test(tr)) iffalseDepth++;
      if (/\\fi\b/.test(tr)) iffalseDepth = Math.max(0, iffalseDepth - 1);
      else if (iffalseDepth === 1 && /\\else\b/.test(tr)) iffalseDepth = 0;
      continue;
    }
    if (/\\iffalse\b/.test(tr)) { iffalseDepth = 1; continue; }
    const sm = skipEnvRe.exec(tr);
    if (sm) { if (!tr.includes(`\\end{${sm[1]}}`)) skipEnv = sm[1]; continue; }
    if (tr.startsWith('$$') && !tr.slice(2).includes('$$')) { inDisplayMath = true; continue; }
    if (tr.startsWith('\\[') && !tr.includes('\\]')) { inDisplayMath = true; continue; }
    if (prevBrace === 0 && com && translatable(com.trim())) return true;
    if (prevBrace !== 0 || braceDepth !== 0 || !tr) continue;
    const hm = headingRe.exec(tr);
    if (hm && hm[1].trim()) return true;
    if (tr[0] === '\\' || tr.includes('\\') || tr.includes('{') || tr.includes('}') || tr.includes('&')) continue;
    if (tr.startsWith('$$') || tr.startsWith('$')) continue;
    const prevBlank = i === 0 || !texCut(lines[i - 1])[0].trim();
    const nextBlank = i + 1 >= lines.length || !texCut(lines[i + 1])[0].trim();
    const stripped = tr.replace(/\$[^$]*\$/g, ' ').trim();
    if (prevBlank && nextBlank && stripped.length >= 24 && texWorthy(stripped) && translatable(stripped)) return true;
  }
  return false;
}
