// Raw LaTeX (.tex) AST-based unit extraction using the vendored classic script
// `/static/vendor/dist/unified-latex.min.js` (loaded lazily on first .tex translation via
// shared/render.js loadClassicScript). Emits tex / note / raw / fig units.
import { loadClassicScript, resolveStaticAssetUrl } from '../shared/render.js';
import { translatable } from './units.js';
import {
  hasTranslatableTex, texAlgorithm, texBrace, texCut, texExpand, texInline, texMacros, texMathMd, texNorm,
  texPrepare, texScript, texTable, texTabulars, texWorthy,
} from './tex-prep.js';

export {
  hasTranslatableTex, texAlgorithm, texBrace, texCut, texExpand, texInline, texMacros, texMathMd, texNorm,
  texPrepare, texTable,
};

export const UNIFIED_LATEX_URL = '/static/vendor/dist/unified-latex.min.js';

export const TEX_UNIT_STRINGS = Object.freeze({
  missingInput: (rel) => `*（未能读入 \`\\input{${rel}}\`：文件不存在或无法读取）*`,
  parserMissing: '*（LaTeX 解析器 unified-latex.min.js 未加载，无法对 .tex 分块）*',
  parseFailed: (msg) => `*（LaTeX 解析失败：${msg}）*`,
});

const TEX_SIG_MACROS = Object.freeze({
  citep: 'o o m', citet: 'o o m', citealp: 'o o m', citealt: 'o o m', citeauthor: 'o o m',
  citeyear: 'o o m', citeyearpar: 'o o m', parencite: 'o o m', textcite: 'o o m', autocite: 'o o m',
  textsuperscript: 'm', textsubscript: 'm', sout: 'm', hl: 'm', uline: 'm', enquote: 'm',
  subfloat: 'o o m', subcaptionbox: 'o m o o m', adjustbox: 'm m', captionof: 's m o m',
  tpmissing: 'm', bibliography: 'm', bibliographystyle: 'm', addbibresource: 'o m',
  captionsetup: 'o m', definecolor: 'm m m', rowcolor: 'o m', arrayrulecolor: 'o m',
  fontsize: 'm m', hypersetup: 'm', graphicspath: 'm', nocite: 'm', index: 'm',
  phantom: 'm', hphantom: 'm', vphantom: 'm', stepcounter: 'm', refstepcounter: 'm',
  pagestyle: 'm', thispagestyle: 'm', addvspace: 'm', enlargethispage: 's m',
  setlength: 'm m', addtolength: 'm m', setcounter: 'm m', addtocounter: 'm m',
  centerline: 'm', IfFileExists: 'm m m', doi: 'm', crefrange: 's m m', Crefrange: 's m m',
});

const TEX_SIG_ENVS = Object.freeze({
  subfigure: 'o m', subtable: 'o m', wrapfigure: 'o m o m', wraptable: 'o m o m',
  tabularx: 'm m', tabulary: 'm m', algorithm: 'o', 'algorithm*': 'o', algorithmic: 'o',
  adjustwidth: 'm m', tcolorbox: 'o', mdframed: 'o', spacing: 'm',
  sidewaysfigure: 'o', sidewaystable: 'o',
});

const TEX_THEOREMS = [
  'theorem', 'lemma', 'proposition', 'corollary', 'definition', 'remark',
  'example', 'assumption', 'conjecture', 'claim', 'observation', 'fact', 'hypothesis',
  'problem', 'question', 'exercise', 'notation', 'property', 'axiom', 'condition',
];

const TEX_HEADING = Object.freeze({
  part: 1, chapter: 1, section: 2, subsection: 3, subsubsection: 4, paragraph: 4, subparagraph: 4,
});

const TEX_BLOCK_DROP = new Set([
  'maketitle', 'author', 'date', 'bibliographystyle', 'bibliography',
  'printbibliography', 'addbibresource', 'appendix', 'newpage', 'clearpage', 'cleardoublepage',
  'pagebreak', 'input', 'include', 'tableofcontents', 'listoffigures', 'listoftables',
  'iclrfinalcopy', 'onecolumn', 'twocolumn', 'frontmatter', 'mainmatter', 'backmatter',
  'FloatBarrier',
]);

const TEX_DROP = new Set([
  'label', 'vspace', 'addvspace', 'vskip', 'centering', 'raggedright',
  'raggedleft', 'noindent', 'indent', 'nopagebreak', 'allowbreak', 'smallskip', 'medskip',
  'bigskip', 'vfill', 'vfil', 'protect', 'relax', 'null', 'strut', 'phantom', 'hphantom',
  'vphantom', 'setlength', 'addtolength', 'setcounter', 'addtocounter', 'stepcounter',
  'refstepcounter', 'pagestyle', 'thispagestyle', 'captionsetup', 'hypersetup', 'graphicspath',
  'definecolor', 'color', 'arrayrulecolor', 'rowcolor', 'rowcolors', 'balance', 'linenumbers',
  'nolinenumbers', 'nocite', 'index', 'glossary', 'xspace', 'normalsize', 'small',
  'footnotesize', 'scriptsize', 'tiny', 'large', 'Large', 'LARGE', 'huge', 'Huge', 'bf',
  'bfseries', 'it', 'itshape', 'em', 'tt', 'ttfamily', 'sc', 'scshape', 'rm', 'rmfamily', 'sf',
  'sffamily', 'sl', 'slshape', 'normalfont', 'upshape', 'mdseries', 'boldmath', 'unboldmath',
  'selectfont', 'fontsize', 'hline', 'toprule', 'midrule', 'bottomrule', 'cline', 'cmidrule',
  'addlinespace', 'specialrule', 'begingroup', 'endgroup', 'ignorespaces', 'unskip',
  'leavevmode', 'makeatletter', 'makeatother', 'sloppy', 'fussy', 'frenchspacing',
  'raggedbottom', 'flushbottom', 'enlargethispage', 'newpage', 'clearpage', 'pagebreak',
  'newcommand', 'renewcommand', 'providecommand', 'newenvironment', 'renewenvironment',
  'DeclareMathOperator', 'newtheorem', 'theoremstyle', 'today', 'fi', 'else', 'rule', 'nobreak',
  'urlprefix', 'penalty', 'hrule', 'bgroup', 'egroup',
]);

const TEX_SPACE = new Set([
  '\\', ' ', ',', ';', ':', 'quad', 'qquad', 'enspace', 'thinspace',
  'medspace', 'thickspace', 'nobreakspace', 'hfill', 'hfil', 'hspace', 'hskip', 'newline',
  'linebreak', 'break', 'cr', 'newblock', 'item',
]);

const TEX_CHAR = new Map(Object.entries({
  S: '§', P: '¶', ldots: '…', dots: '…', textellipsis: '…', textendash: '–', textemdash: '—',
  textquoteleft: '‘', textquoteright: '’', textquotedblleft: '“', textquotedblright: '”',
  textbullet: '•', textdagger: '†', dag: '†', textdaggerdbl: '‡', ddag: '‡', textdegree: '°',
  textregistered: '®', texttrademark: '™', copyright: '©', textcopyright: '©', pounds: '£',
  textsterling: '£', euro: '€', texteuro: '€', ss: 'ß', ae: 'æ', AE: 'Æ', oe: 'œ', OE: 'Œ',
  o: 'ø', O: 'Ø', aa: 'å', AA: 'Å', l: 'ł', L: 'Ł', i: 'ı', j: 'ȷ', textperiodcentered: '·',
  textbar: '|', textless: '<', textgreater: '>', LaTeX: 'LaTeX', TeX: 'TeX', LaTeXe: 'LaTeX2ε',
  textasciitilde: '~', textasciicircum: '^', textbackslash: '\\', textunderscore: '_',
  textquotesingle: "'", textasciigrave: '`', '-': '', '/': '', '@': '',
  and: ' · ', And: ' · ', AND: ' · ',
}));

const TEX_ACCENT = new Map(Object.entries({
  "'": '́', '`': '̀', '^': '̂', '"': '̈', '~': '̃', '=': '̄',
  '.': '̇', u: '̆', v: '̌', H: '̋', r: '̊', c: '̧', k: '̨',
  d: '̣', b: '̱',
}));

const TEX_WRAP_LAST = new Set([
  'text', 'textrm', 'textsf', 'textup', 'textnormal', 'textmd',
  'textsc', 'underline', 'uline', 'sout', 'hl', 'mbox', 'makebox', 'fbox', 'framebox', 'hbox',
  'parbox', 'raisebox', 'rotatebox', 'scalebox', 'resizebox', 'adjustbox', 'textcolor',
  'colorbox', 'fcolorbox', 'hyperref', 'foreignlanguage', 'textlatin', 'centerline', 'natexlab',
]);

const TEX_CODE = new Set(['texttt', 'path', 'url', 'nolinkurl', 'lstinline', 'code', 'doi']);
const TEX_NOTE_MACROS = new Set(['footnote', 'thanks', 'footnotetext']);
const TEX_CODE_ENV = new Set(['lstlisting', 'minted', 'Verbatim', 'BVerbatim', 'LVerbatim', 'alltt', 'verbatim*']);
const TEX_RAW_ENV = new Set([
  'tikzpicture', 'pgfpicture', 'picture', 'forest', 'circuitikz',
  'tikzcd', 'axis', 'longtable', 'supertabular', 'filecontents', 'filecontents*',
]);
const TEX_FIG_FLOAT = new Set(['figure', 'figure*', 'wrapfigure', 'sidewaysfigure', 'SCfigure']);
const BLOCK_MACROS = new Set(['includegraphics', 'caption', 'captionof', 'par']);
const TEX_PH_A = String.fromCharCode(0xE000);
const TEX_PH_B = String.fromCharCode(0xE001);
const TEX_PH_RE = new RegExp(`${TEX_PH_A}(\\d+)${TEX_PH_B}`, 'g');

/** Lazily load the vendored `unified-latex.min.js` classic script and return its `ULATEX` global. */
export async function loadUnifiedLatex({
  document: doc = globalThis.document ?? null,
  window: win = doc?.defaultView ?? globalThis.window ?? null,
  loadScript = loadClassicScript,
  scriptUrl = resolveStaticAssetUrl(UNIFIED_LATEX_URL, win),
  loadedScripts = undefined,
} = {}) {
  const existing = win?.ULATEX ?? globalThis.ULATEX ?? null;
  if (existing && typeof existing.getParser === 'function') return existing;
  const opts = { document: doc, globalName: 'ULATEX' };
  if (loadedScripts) opts.loadedScripts = loadedScripts;
  return loadScript(scriptUrl, opts);
}

function texTheorems(src) {
  const m = new Map();
  const cap = (k) => k[0].toUpperCase() + k.slice(1);
  for (const k of TEX_THEOREMS) { m.set(k, cap(k)); m.set(`${k}*`, cap(k)); }
  for (const ln of String(src).split('\n')) {
    const code = texCut(ln)[0];
    if (!code.includes('theorem')) continue;
    let x;
    const re = /\\newtheorem\*?\s*\{([^}]+)\}\s*(?:\[[^\]]*\]\s*)?\{([^}]+)\}/g;
    while ((x = re.exec(code))) {
      m.set(x[1].trim(), x[2].trim());
      m.set(`${x[1].trim()}*`, x[2].trim());
    }
    const re2 = /\\declaretheorem\s*(?:\[([^\]]*)\])?\s*\{([^}]+)\}/g;
    while ((x = re2.exec(code))) {
      const nm = /(?:^|,)\s*name\s*=\s*\{?([^,}\]]+)/.exec(x[1] || '');
      m.set(x[2].trim(), nm ? nm[1].trim() : cap(x[2].trim()));
    }
  }
  return m;
}

const parserMemo = new WeakMap();
function getTexParser(ulatex, thm) {
  const key = [...thm.keys()].sort().join(',');
  const cached = parserMemo.get(ulatex);
  if (cached && cached.key === key) return cached.p;
  const macros = {};
  const environments = {};
  for (const [k, v] of Object.entries(TEX_SIG_MACROS)) macros[k] = { signature: v };
  for (const [k, v] of Object.entries(TEX_SIG_ENVS)) environments[k] = { signature: v };
  for (const k of thm.keys()) environments[k] = { signature: 'o' };
  const p = ulatex.getParser({ macros, environments });
  parserMemo.set(ulatex, { key, p });
  return p;
}

/**
 * Walk a LaTeX source document through `ulatex` (vendored `unified-latex`) and emit translation
 * units (`tex`, `note`, `raw`, `fig`) matching the legacy contract.
 */
export function extractTex(txt, dir = '', { ulatex = globalThis.ULATEX ?? null } = {}) {
  const src = String(txt || '');
  const out = [];
  let idxOfLastProse = -1;
  let algNo = 0;
  let fnNo = 0;
  let listDepth = 0;
  let para = [];
  let pending = [];
  let lead = null;
  let item = null;
  const doneFigs = new Set();
  let cur = '';
  let curFloat = null;

  const put = (u) => {
    u.page = 1; u.left = 0; u.top = 0; u.width = 100; u.height = 0;
    if (listDepth > 1) u.depth = listDepth - 1;
    out.push(u);
    return u;
  };
  const emitNote = (t) => {
    if (!t || !translatable(t)) return;
    put({ kind: 'note', text: t, ckey: `tex-note:${t}`, after: idxOfLastProse });
  };
  const paraHas = () => para.some((n) => n.type !== 'whitespace');
  const note = (t) => {
    const clean = String(t).replace(/[ \t]+$/gm, '').trim();
    if (!clean) return;
    if (paraHas()) pending.push(clean);
    else emitNote(clean);
  };
  const texUnit = (s, md, ckey, cap) => {
    const u = put({ kind: 'tex', text: s, md, ckey, cap: Boolean(cap) });
    idxOfLastProse = out.length - 1;
    return u;
  };
  const leadOut = () => {
    if (!lead) return;
    const l = lead.trim();
    lead = null;
    texUnit(l, l, `tex:${l}`);
  };
  const blockRaw = (md) => {
    if (!md || !md.trim()) return null;
    leadOut(); item = null;
    return put({ kind: 'raw', md });
  };
  const fence = (s) => `\`\`\`\n${String(s).replace(/^\n+|\s+$/g, '')}\n\`\`\``;

  if (!ulatex || typeof ulatex.getParser !== 'function' || typeof ulatex.printRaw !== 'function') {
    blockRaw(TEX_UNIT_STRINGS.parserMissing);
    return out;
  }
  const P = (x) => ulatex.printRaw(x);
  const lastArg = (n) => {
    const a = n.args || [];
    for (let k = a.length - 1; k >= 0; k--) if (a[k].openMark === '{') return a[k].content;
    return null;
  };
  const optArg = (n, k) => {
    const a = n.args && n.args[k];
    return a && a.openMark === '[' && a.content.length ? a.content : null;
  };
  const labelsIn = (nodes, acc = []) => {
    for (const x of nodes || []) {
      if (x.type === 'macro' && x.content === 'label' && lastArg(x)) acc.push(P(lastArg(x)).trim());
      else if (x.type === 'group') labelsIn(x.content, acc);
    }
    return acc;
  };
  const newCtx = () => ({ keep: [], fns: [], notes: [] });
  const ph = (ctx, md) => { ctx.keep.push(md); return TEX_PH_A + (ctx.keep.length - 1) + TEX_PH_B; };
  const restore = (s, ctx) => s.replace(TEX_PH_RE, (_, k) => ctx.keep[Number(k)]);
  const srcOf = (n) => (n.position ? cur.slice(n.position.start.offset, n.position.end.offset) : P(n));
  const stripComments = (s) => s.split('\n').map((l) => texCut(l)[0]).join('\n');
  const sig = (x) => x.replace(/[^A-Za-z0-9]/g, '');
  const mathSrc = (n) => {
    const m = /^(\$\$|\$|\\\(|\\\[)([\s\S]*?)(\$\$|\$|\\\)|\\\])$/.exec(n.position ? srcOf(n) : '');
    const pr = P(n.content || []);
    return stripComments(m && sig(stripComments(m[2])) === sig(pr) ? m[2] : pr);
  };
  const code = (t) => (t.includes('`') ? `\`\` ${t} \`\`` : `\`${t}\``);
  const envName = (n) => (typeof n.env === 'string' ? n.env : P(n.env));

  function plain(nodes) {
    let s = '';
    for (const n of nodes || []) {
      if (n.type === 'string') s += n.content;
      else if (n.type === 'whitespace' || n.type === 'parbreak') s += ' ';
      else if (n.type === 'group') s += plain(n.content);
      else if (n.type === 'macro') {
        const c = n.content;
        if (TEX_CHAR.has(c)) s += TEX_CHAR.get(c);
        else if (/^[^A-Za-z]$/.test(c) && !TEX_ACCENT.has(c)) s += c === '\\' ? ' ' : c;
        else s += (n.escapeToken ?? '\\') + c + (n.args || []).map((a) => (a.openMark || '') + plain(a.content) + (a.closeMark || '')).join('');
      } else if (n.type === 'inlinemath') s += `$${mathSrc(n)}$`;
      else if (n.type === 'verb') s += n.content;
      else if (n.type !== 'comment') s += P(n);
    }
    return s;
  }

  function ser(nodes, ctx) {
    let s = '';
    for (let i = 0; i < nodes.length; i++) {
      const n = nodes[i];
      switch (n.type) {
        case 'string': s += n.content; break;
        case 'whitespace': case 'parbreak': s += ' '; break;
        case 'comment':
          ctx.notes.push(n.content);
          if (!n.sameline || n.leadingWhitespace) s += ' ';
          break;
        case 'inlinemath': case 'displaymath':
          s += ph(ctx, `$${mathSrc(n).replace(/\s+/g, ' ').trim()}$`); break;
        case 'verb': s += ph(ctx, code(n.content)); break;
        case 'group': s += serGroup(n, nodes[i - 1], ctx); break;
        case 'macro': i = serMacro(nodes, i, ctx, (x) => { s += x; }); break;
        default: s += ` ${P(n)} `;
      }
    }
    return s;
  }

  function serGroup(n, prev, ctx) {
    const c = n.content;
    const k = c.findIndex((x) => x.type !== 'whitespace');
    const f = k >= 0 && c[k].type === 'macro' ? c[k].content : '';
    if (f === 'bf' || f === 'bfseries') return `\\textbf{${ser(c.slice(k + 1), ctx)}}`;
    if (/^(em|it|itshape|sl|slshape)$/.test(f)) return `\\emph{${ser(c.slice(k + 1), ctx)}}`;
    if (f === 'tt' || f === 'ttfamily') return ph(ctx, code(plain(c.slice(k + 1)).trim()));
    if (prev && prev.type === 'macro') return `{${ser(c, ctx)}}`;
    return ser(c, ctx);
  }

  function serMacro(nodes, i, ctx, emit) {
    const n = nodes[i];
    const name = n.content;
    const a = n.args || [];
    const last = lastArg(n);
    if (TEX_SPACE.has(name)) { emit(' '); return i; }
    if (TEX_DROP.has(name)) return i;
    if (TEX_CHAR.has(name)) { emit(ph(ctx, TEX_CHAR.get(name))); return i; }
    if (TEX_ACCENT.has(name) && !a.length) {
      let j = i + 1;
      if (/^[a-z]$/i.test(name)) while (nodes[j] && nodes[j].type === 'whitespace') j++;
      const nx = nodes[j];
      let base = null;
      let rest = '';
      if (nx && nx.type === 'string') { base = nx.content[0]; rest = nx.content.slice(1); }
      else if (nx && nx.type === 'group') { const t = plain(nx.content); base = t[0] || ''; rest = t.slice(1); }
      else if (nx && nx.type === 'macro' && (nx.content === 'i' || nx.content === 'j')) base = nx.content;
      if (base != null) {
        if (base === 'ı') base = 'i';
        if (base === 'ȷ') base = 'j';
        emit(ph(ctx, (base + TEX_ACCENT.get(name)).normalize('NFC')) + rest);
        return j;
      }
    }
    if (TEX_NOTE_MACROS.has(name) && last) {
      const no = ++fnNo;
      ctx.fns.push({ no, nodes: last });
      emit(ph(ctx, `$^{${no}}$`));
      return i;
    }
    if (/^(cite|citep|citet|citealp|citealt|citeauthor|citeyear|citeyearpar|parencite|textcite|autocite|Cite|Citep|Citet)$/.test(name) && last) {
      const opts = [optArg(n, 0), optArg(n, 1)].filter(Boolean);
      const post = opts.length ? ser(opts[opts.length - 1], ctx).trim() : '';
      const textual = /^(citet|Citet)$/.test(name) ? '@' : '';
      emit(`\\citep{${textual}${P(last).replace(/\s+/g, '')}${post ? `, ${post}` : ''}}`);
      return i;
    }
    if (/^(cref|Cref|autoref)$/.test(name) && last) {
      emit(`\\ref{${name}:${P(last).split(',').map((k) => k.trim()).filter(Boolean).join(',')}}`);
      return i;
    }
    if (/^(crefrange|Crefrange)$/.test(name)) {
      const b = a.filter((x) => x.openMark === '{');
      if (b.length === 2) { emit(`\\ref{${name}:${P(b[0].content).trim()},${P(b[1].content).trim()}}`); return i; }
    }
    if (/^(ref|eqref|pageref|nameref|vref|Vref|cpageref|labelcref)$/.test(name) && last) {
      emit(`\\ref{${P(last).trim()}}`);
      return i;
    }
    if ((name === 'textbf' || name === 'strong') && last) { emit(`\\textbf{${ser(last, ctx)}}`); return i; }
    if (/^(textit|emph|textsl)$/.test(name) && last) { emit(`\\emph{${ser(last, ctx)}}`); return i; }
    if (TEX_CODE.has(name) && last) { emit(ph(ctx, code(plain(last).trim()))); return i; }
    if (name === 'href' && last) {
      const firstBrace = a.find((x) => x.openMark === '{');
      const url = firstBrace ? plain(firstBrace.content).trim() : '';
      const txtVal = ser(last, ctx);
      emit(/^(https?:|mailto:)/i.test(url) ? `[${txtVal}](${ph(ctx, url)})` : txtVal);
      return i;
    }
    if (name === 'enquote' && last) { emit(`“${ser(last, ctx)}”`); return i; }
    if (name === 'texorpdfstring' && a[0]) { emit(ser(a[0].content, ctx)); return i; }
    if (TEX_WRAP_LAST.has(name) && last) { emit(ser(last, ctx)); return i; }
    if ((name === 'textsuperscript' || name === 'textsubscript') && last) {
      emit(ph(ctx, texScript(name === 'textsuperscript', P(last))));
      return i;
    }
    if (name === 'ensuremath' && last) { emit(ph(ctx, `$${P(last)}$`)); return i; }
    if (name === 'begin' || name === 'end') return nodes[i + 1] && nodes[i + 1].type === 'group' ? i + 1 : i;
    emit((n.escapeToken ?? '\\') + name + a.map((x) => (x.openMark || '') + ser(x.content, ctx) + (x.closeMark || '')).join(''));
    return i;
  }

  const inline = (nodes, ctx) => restore(texNorm(ser(nodes, ctx)), ctx);

  function tail(ctx) {
    for (const f of ctx.fns) {
      const c2 = newCtx();
      const s = inline(f.nodes, c2);
      if (s) { const t = `$^{${f.no}}$ ${s}`; texUnit(t, t, `tex:${t}`, true); }
      tail(c2);
    }
    ctx.notes.forEach((t) => note(t));
  }

  function prose(s) {
    if (lead) { s = lead + s; lead = null; }
    if (item) {
      const it = item; item = null;
      const t = it.label ? `${it.label} ${s}` : s;
      const md = it.prefix + t;
      if (texWorthy(t)) { put({ kind: 'tex', text: t, md, ckey: `tex-item:${t}` }); idxOfLastProse = out.length - 1; }
      else put({ kind: 'raw', md });
      return;
    }
    if (texWorthy(s)) texUnit(s, s, `tex:${s}`);
    else if (/\p{L}/u.test(s)) put({ kind: 'raw', md: s });
  }

  function flushPara() {
    const nodes = para; para = [];
    const notes = pending; pending = [];
    if (nodes.some((n) => n.type !== 'whitespace')) {
      const ctx = newCtx();
      const s = inline(nodes, ctx);
      if (s) prose(s);
      tail(ctx);
    }
    notes.forEach(emitNote);
  }

  function comments(nodes, i) {
    const first = nodes[i];
    const lines = [first.content];
    let j = i;
    if (!first.sameline) {
      for (let k = i + 1; k < nodes.length; k++) {
        const x = nodes[k];
        if (x.type === 'whitespace') continue;
        if (x.type === 'comment' && !x.sameline) { lines.push(x.content); j = k; continue; }
        break;
      }
    }
    if (paraHas() && (!first.sameline || first.leadingWhitespace)) para.push({ type: 'whitespace' });
    note(lines.join('\n'));
    return j;
  }

  function hasBlockIn(nodes) {
    for (const x of nodes || []) {
      if (x.type === 'environment' || x.type === 'mathenv' || x.type === 'displaymath' || x.type === 'verbatim') return true;
      if (x.type === 'macro') {
        if (BLOCK_MACROS.has(x.content) || TEX_HEADING[x.content]) return true;
        if (!TEX_NOTE_MACROS.has(x.content) && (x.args || []).some((y) => hasBlockIn(y.content))) return true;
      }
      if (x.type === 'group' && hasBlockIn(x.content)) return true;
    }
    return false;
  }

  function heading(n, level) {
    leadOut(); item = null;
    const ctx = newCtx();
    const s = inline(lastArg(n), ctx);
    if (s) {
      const md = `${'#'.repeat(level)} ${s}`;
      const u = texUnit(s, md, `tex:${md}`);
      const a0 = n.args && n.args[0];
      u.sec = { k: n.content, star: Boolean(a0 && a0.content.length && P(a0.content).trim() === '*') };
    }
    tail(ctx);
  }

  function capUnit(nodes) {
    leadOut(); item = null;
    const ctx = newCtx();
    const s = inline(nodes, ctx);
    if (s) {
      const u = texUnit(s, s, `tex:${s}`, true);
      if (curFloat) { u.float = curFloat.kind; u.labels = labelsIn(nodes).concat(curFloat.labels); }
    }
    tail(ctx);
  }

  function figUnit(n) {
    if (doneFigs.has(n)) return;
    doneFigs.add(n);
    const rel = plain(lastArg(n)).trim();
    if (!rel) return;
    leadOut(); item = null;
    put({ kind: 'fig', src: rel, path: `${dir ? `${dir.replace(/\/+$/, '')}/` : ''}${rel}` });
  }

  function figsIn(nodes, acc) {
    for (const x of nodes || []) {
      if (x.type === 'macro' && x.content === 'includegraphics' && lastArg(x)) acc.push(x);
      if (x.args) x.args.forEach((y) => figsIn(y.content, acc));
      if (Array.isArray(x.content)) figsIn(x.content, acc);
    }
    return acc;
  }

  function envNotes(n) {
    const acc = [];
    const w = (nodes) => (nodes || []).forEach((x) => {
      if (x.type === 'comment') acc.push(x.content);
      if (x.args) x.args.forEach((y) => w(y.content));
      if (Array.isArray(x.content)) w(x.content);
    });
    w(n.content);
    acc.forEach((t) => note(t));
  }

  function blockMacro(nodes, i) {
    const n = nodes[i];
    const name = n.content;
    const a = n.args || [];
    const last = lastArg(n);
    if (name === 'iffalse') {
      let d = 0;
      let k = i + 1;
      for (; k < nodes.length; k++) {
        const x = nodes[k];
        if (x.type !== 'macro') continue;
        if (/^if(?!thenelse)/.test(x.content)) d++;
        else if (x.content === 'fi') { if (!d) break; d--; } else if (x.content === 'else' && !d) break;
      }
      return k;
    }
    if (name === 'par') { flushPara(); return i; }
    if (TEX_HEADING[name] && last) { flushPara(); heading(n, TEX_HEADING[name]); return i; }
    if ((name === 'caption' || name === 'captionof') && last) { flushPara(); capUnit(last); return i; }
    if (name === 'title' && last) { flushPara(); heading(n, 1); return i; }
    if (name === 'includegraphics' && last) { flushPara(); figUnit(n); return i; }
    if (name === 'tpmissing') { flushPara(); blockRaw(TEX_UNIT_STRINGS.missingInput(P(last || []))); return i; }
    if (name === 'bibliography' || name === 'printbibliography') {
      flushPara(); leadOut(); item = null; put({ kind: 'raw', md: '', bib: true }); return i;
    }
    if (TEX_BLOCK_DROP.has(name)) { flushPara(); return i; }
    if (name === 'IfFileExists' && a[1]) { flushPara(); walk(a[1].content); return i; }
    if (name === 'item' || name === 'bibitem') { flushPara(); return i; }
    if ((name === 'subfloat' || name === 'subcaptionbox') && last) {
      flushPara(); walk(last);
      const c = name === 'subcaptionbox' ? (a[1] && a[1].content) : (optArg(n, 1) || optArg(n, 0));
      if (c && c.length) capUnit(c);
      return i;
    }
    if (!TEX_NOTE_MACROS.has(name) && a.length) {
      let blockArgs = null;
      for (let k = 0; k < a.length; k++) {
        if (hasBlockIn(a[k].content)) { if (!blockArgs) blockArgs = []; blockArgs.push(a[k].content); }
      }
      if (blockArgs) { flushPara(); for (const ba of blockArgs) walk(ba); return i; }
    }
    return null;
  }

  function walk(nodes) {
    for (let i = 0; i < (nodes || []).length; i++) {
      const n = nodes[i];
      if (n.type === 'comment') { i = comments(nodes, i); continue; }
      if (n.type === 'parbreak') { flushPara(); continue; }
      if (n.type === 'whitespace') { if (para.length) para.push(n); continue; }
      if (n.type === 'macro') { const j = blockMacro(nodes, i); if (j !== null) { i = j; continue; } }
      else if (n.type === 'group') { if (hasBlockIn(n.content)) { flushPara(); walk(n.content); continue; } }
      else if (n.type === 'displaymath') { flushPara(); mathEnv('equation*', mathSrc(n), null); continue; }
      else if (n.type === 'mathenv' || n.type === 'environment' || n.type === 'verbatim') { flushPara(); env(n); continue; }
      para.push(n);
    }
  }

  function mathEnv(name, inner, n) {
    const labels = (inner.match(/\\label\{[^}]*\}/g) || []).map((x) => x.slice(7, -1).trim());
    const u = blockRaw(texMathMd(name, inner, null));
    if (u && labels.length) { u.labels = labels; u.eq = { name, inner }; }
    if (n) envNotes(n);
  }

  function innerOf(name, whole) {
    const esc = name.replace(/[*]/g, '\\*');
    const om = new RegExp(`\\\\begin\\{${esc}\\}(?:\\[[^\\]]*\\])?(?:\\{[^}]*\\})?`).exec(whole);
    const closeAt = whole.lastIndexOf(`\\end{${name}}`);
    return whole.slice(om ? om.index + om[0].length : 0, closeAt >= 0 ? closeAt : whole.length);
  }

  function grabCaptions(s) {
    const caps = [];
    let k = 0;
    while ((k = s.indexOf('\\caption', k)) >= 0) {
      const br = s.indexOf('{', k);
      if (br < 0) break;
      const [c, next] = texBrace(s, br);
      caps.push(c);
      k = next;
    }
    return caps;
  }

  const thm = texTheorems(src);
  const parser = getTexParser(ulatex, thm);

  function env(n) {
    const name = envName(n);
    if (n.type === 'verbatim') { if (name === 'comment') note(n.content); else blockRaw(fence(n.content)); return; }
    if (n.type === 'mathenv' || /^(equation|align|alignat|flalign|gather|multline|eqnarray|displaymath)\*?$/.test(name)) {
      const whole = stripComments(srcOf(n)); mathEnv(name, innerOf(name, whole), n); return;
    }
    if (/^(tabular\*?|tabularx)$/.test(name)) {
      const whole = stripComments(srcOf(n));
      const t = texTabulars(whole)[0];
      blockRaw((t ? texTable(t.spec, t.body) : null) || fence(whole.trim()));
      envNotes(n); return;
    }
    if (name === 'algorithm' || name === 'algorithm*' || name === 'algorithmic') {
      const whole = stripComments(srcOf(n));
      const isFloat = name !== 'algorithmic';
      const cap = isFloat ? grabCaptions(whole)[0] : null;
      const am = /\\begin\{algorithmic\}(\[[^\]]*\])?([\s\S]*?)\\end\{algorithmic\}/.exec(whole);
      const no = isFloat ? ++algNo : 0;
      const md = am ? texAlgorithm(am[2], /\[\s*[1-9]/.test(am[1] || ''),
        cap != null ? `**Algorithm ${no}** ${texNorm(cap)}` : null) : null;
      blockRaw(md || fence(whole.trim())); envNotes(n); return;
    }
    if (TEX_CODE_ENV.has(name)) { blockRaw(fence(innerOf(name, srcOf(n)))); return; }
    if (TEX_RAW_ENV.has(name)) { blockRaw(fence(srcOf(n).trim())); return; }
    if (name === 'thebibliography') { bib(n); return; }
    if (thm.has(name) || name === 'proof') { theorem(n, thm.get(name) || null); return; }
    if (/^(itemize|enumerate|description|compactitem|compactenum|compactdesc|inparaenum|asparaenum|asparaitem)\*?$/.test(name)
        || (n.content || []).some((x) => x.type === 'macro' && x.content === 'item')) { list(n, name); return; }
    if (TEX_FIG_FLOAT.has(name)) figsIn(n.content, []).forEach(figUnit);
    if (name === 'abstract') { flushPara(); texUnit('Abstract', '### Abstract', 'tex:### Abstract'); }
    const fk = /^(sub)?(figure|table)/.exec(name.replace(/^(wrap|sideways|SC)/, ''));
    const saved = curFloat;
    if (fk) curFloat = { kind: (fk[1] || '') + fk[2], labels: labelsIn(n.content) };
    walk(n.content);
    curFloat = saved;
  }

  function list(n, name) {
    const ord = /enum/i.test(name);
    const desc = /desc/i.test(name);
    const pre = [];
    const items = [];
    let it = null;
    for (const x of n.content || []) {
      if (x.type === 'macro' && x.content === 'item') {
        it = { label: optArg(x, 1), body: [] };
        if (x.args && x.args[3]) it.body.push(...x.args[3].content);
        items.push(it);
      } else (it ? it.body : pre).push(x);
    }
    walk(pre); flushPara();
    listDepth++;
    items.forEach((t, k) => {
      flushPara();
      const lab = t.label ? inline(t.label, newCtx()) : '';
      item = {
        prefix: lab ? (desc ? '- ' : '') : (ord ? `${k + 1}. ` : '- '),
        label: lab ? (desc ? `**${lab}**` : lab) : '',
      };
      walk(t.body); flushPara();
      item = null;
    });
    listDepth--;
  }

  function theorem(n, disp) {
    const o = optArg(n, 0);
    const nm = o ? inline(o, newCtx()) : '';
    const lab = (n.content || []).find((x) => x.type === 'macro' && x.content === 'label' && lastArg(x));
    flushPara(); leadOut();
    lead = disp
      ? `**${disp}${lab ? ` [${P(lastArg(lab)).trim()}]` : ''}${nm ? ` (${nm})` : ''}.** `
      : `*${nm || 'Proof'}.* `;
    walk(n.content); flushPara(); leadOut();
  }

  function bib(n) {
    const rows = [];
    let it = null;
    for (const x of n.content || []) {
      if (x.type === 'macro' && x.content === 'bibitem') {
        it = { key: P(lastArg(x) || []).trim(), body: [] };
        (x.args || []).filter((y) => !y.openMark).forEach((y) => it.body.push(...y.content));
        rows.push(it);
      } else if (it) it.body.push(x);
    }
    blockRaw(rows.map((r) => `- ${r.key ? `[${r.key}] ` : ''}${inline(r.body, newCtx())}`).join('\n'));
  }

  let body = src;
  let preamble = '';
  const bi = body.indexOf('\\begin{document}');
  if (bi >= 0) { preamble = body.slice(0, bi); body = body.slice(bi + '\\begin{document}'.length); }
  const ei = body.indexOf('\\end{document}');
  if (ei >= 0) body = body.slice(0, ei);

  try {
    const pc = stripComments(preamble);
    const tm = /\\title\s*(?:\[[^\]]*\]\s*)?\{/.exec(pc);
    if (tm) {
      cur = texBrace(pc, tm.index + tm[0].length - 1)[0];
      const ctx = newCtx();
      const s = inline(parser.parse(cur).content, ctx);
      if (s) texUnit(s, `# ${s}`, `tex:# ${s}`);
      tail(ctx);
    }
    const am = /\\author\s*(?:\[[^\]]*\]\s*)?\{/.exec(pc);
    if (am) {
      cur = texBrace(pc, am.index + am[0].length - 1)[0];
      const ctx = newCtx();
      const s = inline(parser.parse(cur).content, ctx);
      if (s) blockRaw(s);
      tail(ctx);
    }
    cur = body;
    walk(parser.parse(body).content);
    flushPara();
    leadOut();
  } catch (e) {
    blockRaw(TEX_UNIT_STRINGS.parseFailed(String(e?.message || e).slice(0, 200)));
  }
  return out;
}

/** Build a `unitSources.tex` adapter `{probe, build}` backed by lazy `unified-latex.min.js`. */
export function createTexUnitSource({
  document: doc = globalThis.document ?? null,
  window: win = doc?.defaultView ?? globalThis.window ?? null,
  fetch: fetchImpl = win?.fetch?.bind(win) ?? globalThis.fetch,
  loadScript = loadClassicScript,
  scriptUrl = null,
  loadedScripts = undefined,
  getFile = null,
  getUlatex = null,
} = {}) {
  const dirOf = (rel) => String(rel || '').replace(/\/?[^/]*$/, '');
  const isTranslatableUnit = (u) => u.kind === 'tex' || u.kind === 'note';
  let loadedUlatex = null;

  async function resolveUlatex() {
    if (typeof getUlatex === 'function') {
      const injected = await getUlatex();
      if (injected) { loadedUlatex = injected; return injected; }
    }
    if (loadedUlatex) return loadedUlatex;
    loadedUlatex = await loadUnifiedLatex({
      document: doc, window: win, loadScript, loadedScripts,
      ...(scriptUrl ? { scriptUrl } : {}),
    });
    return loadedUlatex;
  }

  function probe(artifact) {
    const text = String(artifact?.text ?? '');
    if (!text.trim()) return { ok: false, reason: '此文件没有可翻译的内容' };
    const ulatex = loadedUlatex || win?.ULATEX || globalThis.ULATEX || null;
    if (hasTranslatableTex(text, { ulatex, requireParser: false })) return { ok: true };
    if (ulatex && extractTex(text, dirOf(artifact?.rel), { ulatex }).some(isTranslatableUnit)) return { ok: true };
    if (!ulatex && (/\\(?:input|include)\s*\{/.test(text) || translatable(text.replace(/\\[A-Za-z@]+\*?/g, ' ')))) {
      return { ok: true };
    }
    return { ok: false, reason: '此文件没有可翻译的内容' };
  }

  async function build(artifact, { isCurrent = () => true } = {}) {
    const dir = dirOf(artifact?.rel);
    let ulatex = null;
    try { ulatex = await resolveUlatex(); } catch { ulatex = null; }
    if (!isCurrent()) return null;
    const prepared = await texPrepare(artifact?.text || '', dir, { get: getFile, fetch: fetchImpl });
    if (!isCurrent()) return null;
    return extractTex(prepared, dir, { ulatex });
  }

  return { probe, build, resolveUlatex, get ulatex() { return loadedUlatex; } };
}
