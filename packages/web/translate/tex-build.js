// TeX compilation & display-time decoration (POST /api/texbuild). Numbering, cross-references,
// citations, and bibliography lists are resolved at display time without mutating unit `md`/`text`
// or translation cache keys. Build failures degrade visibly (original label keys, never internal
// `[cref:...]` sentinels, and an explicit bibliography status message).
import { extractTex, texMathMd } from './tex-units.js';

export const TEX_BUILD_STRINGS = Object.freeze({
  bibCompiling: '*（参考文献：正在编译 …）*',
  noLatexmk: '本机未找到 latexmk',
  timeout: '编译超时',
  compileFailed: '编译失败',
  compileRc: (rc) => `（latexmk 退出码 ${rc}）`,
  bibFailed: (why) => `*（无参考文献列表：${why}。引用和编号显示为原始键名）*`,
  floatWord: Object.freeze({
    figure: Object.freeze(['Figure', '图']),
    table: Object.freeze(['Table', '表']),
  }),
  referencesHeading: '## References\n\n',
});

const TEXBUILD_PATH = '/api/texbuild';
const TEXBUILD_TIMEOUT_MS = 210000;
const CALL_SENTINEL_RE = /\[((?:cref|Cref|crefrange|Crefrange|autoref):[^[\]\s]+)\]/g;
const REF_BRACKET_RE = /\[([^[\]\n]{1,400})\]/g;
const hasOwn = (o, k) => Boolean(o) && Object.prototype.hasOwnProperty.call(o, k);
const texNorm0 = (x) => String(x || '').replace(/\$[^$]*\$/g, ' ').toLowerCase().replace(/[^a-z0-9]/g, '').slice(0, 24);

/**
 * Replace `[label]` / `[cref:label]` / `[cite]` / `[@cite]` markers in string `s` using
 * `/api/texbuild` result `refs`. Every bracket entry must be recognized or the bracket stays intact.
 * Equation labels gain parentheses unless already preceded by `(`.
 */
export function texResolveStr(s, refs) {
  if (!refs || !s || !String(s).includes('[')) return s;
  const text = String(s);
  const L = refs.labels || {};
  const C = refs.cites || {};
  return text.replace(REF_BRACKET_RE, (m, inner, off) => {
    const typed = /^(cref|Cref|crefrange|Crefrange|autoref):(.+)$/.exec(inner.replace(/\s+/g, ''));
    if (typed) {
      const call = refs.calls && refs.calls[typed[0]];
      if (call) return call;
      const ks = typed[2].split(',');
      if (ks.every((k) => hasOwn(L, k) && L[k].n)) {
        return ks.map((k) => L[k].n).join(/range$/.test(typed[1]) ? '–' : ', ');
      }
      return refs.buildFailed ? `[${ks.join(', ')}]` : m;
    }
    const parts = inner.split(/[,，]/).map((x) => x.trim()).filter(Boolean);
    if (!parts.length) return m;
    if (parts.every((k) => hasOwn(L, k) && L[k].n)) {
      const paren = text[off - 1] === '(';
      return parts.map((k) => (L[k].t === 'equation' && !paren ? `(${L[k].n})` : L[k].n)).join(', ');
    }
    const textual = parts[0][0] === '@';
    if (textual) parts[0] = parts[0].slice(1);
    let i = 0;
    while (i < parts.length && hasOwn(C, parts[i])) i++;
    if (!i || parts.slice(i).some((k) => hasOwn(C, k) || hasOwn(L, k))) return m;
    const post = parts.slice(i).join(', ');
    const ks = parts.slice(0, i);
    const num = refs.citestyle === 'numeric' || !ks.every((k) => C[k].s);
    if (textual && ks.every((k) => C[k].s)) {
      return ks.map((k) => C[k].s + (num ? ` [${C[k].n}]` : ` (${C[k].y})`)).join(num ? ', ' : '; ')
        + (post ? ` (${post})` : '');
    }
    if (!num) return `(${ks.map((k) => `${C[k].s}, ${C[k].y}`).join('; ')}${post ? `, ${post}` : ''})`;
    return `[${ks.map((k) => C[k].n).join(', ')}${post ? `, ${post}` : ''}]`;
  });
}

function collectResolvableTextNodes(root, doc) {
  const skip = (el) => {
    let cur = el;
    while (cur && cur !== root) {
      const tag = String(cur.tagName || '').toUpperCase();
      if (tag === 'CODE' || tag === 'PRE' || cur.classList?.contains?.('katex') || cur.classList?.contains?.('tp-math-err')) {
        return true;
      }
      cur = cur.parentNode;
    }
    return false;
  };
  if (typeof doc?.createTreeWalker === 'function' && typeof globalThis.NodeFilter !== 'undefined') {
    root.normalize?.();
    const w = doc.createTreeWalker(root, globalThis.NodeFilter.SHOW_TEXT, {
      acceptNode: (n) => (n.parentElement && n.parentElement.closest?.('.katex, code, pre, .tp-math-err')
        ? globalThis.NodeFilter.FILTER_REJECT : globalThis.NodeFilter.FILTER_ACCEPT),
    });
    const list = [];
    while (w.nextNode()) list.push(w.currentNode);
    return list;
  }
  const out = [];
  const walk = (node) => {
    for (const child of Array.from(node?.childNodes ?? node?.children ?? [])) {
      if (child.nodeType === 3) {
        if (!skip(node)) out.push(child);
      } else if (child.nodeType === 1 && !skip(child)) {
        walk(child);
      }
    }
  };
  walk(root);
  return out;
}

/** Resolve reference/citation keys in every non-KaTeX, non-code text node under `root`. */
export function texResolveEl(root, refs, { document: doc = root?.ownerDocument ?? null } = {}) {
  if (!root || !refs) return;
  for (const t of collectResolvableTextNodes(root, doc)) {
    const raw = t.nodeValue !== undefined ? t.nodeValue : t.textContent;
    const v = texResolveStr(raw, refs);
    if (v !== raw) {
      if (t.nodeValue !== undefined) t.nodeValue = v;
      else t.textContent = v;
    }
  }
}

/**
 * Assign display numbers onto TeX units (`u.secNo`, `u.capNo`, `u.eqNo`) from `/api/texbuild`
 * results (`toc` + `labels`). Also infers `t: 'equation'` on unlabeled-type math labels.
 */
export function texNumber(units, refs) {
  const toc = (refs && refs.toc) || [];
  const L = (refs && refs.labels) || {};
  let p = 0;
  for (const u of units ?? []) {
    u.secNo = null;
    u.capNo = null;
    u.eqNo = null;
    if (u.sec && !u.sec.star) {
      const h = texNorm0(u.text);
      for (let q = p; h && q < Math.min(toc.length, p + 4); q++) {
        if (toc[q].k === u.sec.k && texNorm0(toc[q].t) === h) { u.secNo = toc[q].n; p = q + 1; break; }
      }
    }
    const got = (u.labels || []).map((k) => L[k]).filter((x) => x && x.n);
    if (!got.length) continue;
    if (u.kind === 'raw') {
      u.eqNo = got.map((x) => x.n);
      for (const x of got) if (!x.t) x.t = 'equation';
    } else if (u.cap && (u.float === 'figure' || u.float === 'table')) {
      u.capNo = { n: got[0].n, t: u.float };
    }
  }
}

/** Convert a compiled `.bbl` string into a Markdown References section via `extractTex`. */
export function texBibMd(bbl, refs, { ulatex = globalThis.ULATEX ?? null } = {}) {
  if (!bbl) return '';
  const us = extractTex(`\\begin{document}\n${bbl}\n\\end{document}`, '', { ulatex });
  const list = us.find((x) => x.kind === 'raw' && /^- /.test(x.md || ''));
  if (!list) return '';
  const C = (refs && refs.cites) || {};
  const num = refs && refs.citestyle === 'numeric';
  const md = list.md.split('\n').map((l) => l.replace(/^- \[([^\]]*)\] /, (_m, k) => (
    C[k] && (num || !C[k].s) ? `- [${C[k].n}] ` : '- '))).join('\n');
  return TEX_BUILD_STRINGS.referencesHeading + md;
}

/** Collect every `[cref:...]` / `[autoref:...]` sentinel across `units` for `/api/texbuild` probing. */
export function collectTexCalls(units) {
  const calls = new Set();
  for (const u of units ?? []) {
    for (const t of [u.md, u.text]) {
      for (const m of String(t || '').matchAll(CALL_SENTINEL_RE)) calls.add(m[1]);
    }
  }
  return [...calls];
}

/**
 * Decorate one rendered side (`'src' | 'zh' | 'raw'`) of unit `u` with TeX numbering, equation
 * `\tag`s, and resolved references/citations. Idempotent per `gen`.
 */
export function texDecorate(u, which, { refs, gen = 1, document: doc, markdownDom = null } = {}) {
  if (!refs || !u || !u.el) return;
  const el = which === 'raw' ? u.el : u.el.querySelector?.(which === 'zh' ? '.tp-zh' : '.tp-src');
  if (!el || el.dataset?.texdec === String(gen)) return;
  if (which === 'zh' && (el.classList?.contains?.('tp-err') || el.textContent === '…')) return;
  if (el.dataset) el.dataset.texdec = String(gen);
  const owner = doc ?? el.ownerDocument;
  const renderMd = (md) => {
    if (markdownDom && typeof markdownDom.toNodes === 'function') return markdownDom.toNodes(md);
    const p = owner.createElement('p');
    p.textContent = md;
    return p;
  };
  if (which === 'raw' && u.eq && u.eqNo) {
    const md = texMathMd(u.eq.name, u.eq.inner, refs.labels);
    if (md && md !== u.md) {
      el.replaceChildren(renderMd(md));
    }
  }
  texResolveEl(el, refs, { document: owner });
  let pre = null;
  if (u.secNo) {
    pre = owner.createTextNode(`${u.secNo} `);
  } else if (u.capNo) {
    const words = TEX_BUILD_STRINGS.floatWord[u.capNo.t];
    if (words) {
      pre = owner.createElement('strong');
      pre.className = 'tp-capno';
      pre.textContent = `${words[which === 'zh' ? 1 : 0]} ${u.capNo.n}: `;
    }
  }
  if (pre) {
    const tgt = el.querySelector?.('h1, h2, h3, h4, p, li') || el;
    tgt.insertBefore(pre, tgt.firstChild);
  }
}

/**
 * Create the TeX build controller for `mountTranslateView`: posts `/api/texbuild` asynchronously
 * after rendering a `.tex` document, updates bibliography placeholders, and re-decorates units as
 * translations arrive.
 */
export function createTexBuildController({
  api = null,
  fetch: fetchImpl = globalThis.fetch,
  document: doc,
  markdownDom = null,
  getState,
  getUlatex = () => globalThis.ULATEX ?? null,
} = {}) {
  let texRefs = null;
  let texGen = 0;

  const state = () => (typeof getState === 'function' ? getState() : {});

  function renderMdNode(md) {
    if (markdownDom && typeof markdownDom.toNodes === 'function') return markdownDom.toNodes(md);
    const p = doc.createElement('p');
    p.textContent = md;
    return p;
  }

  function showBib(units, md, isFinal) {
    for (const u of units ?? []) {
      if (!u.bib || !u.el) continue;
      u.md = isFinal ? md : '';
      u.el.replaceChildren();
      if (u.el.dataset) delete u.el.dataset.texdec;
      if (md) u.el.appendChild(renderMdNode(md));
    }
  }

  function decorate(u, which) {
    if (!texRefs) return;
    texDecorate(u, which, { refs: texRefs, gen: texGen, document: doc, markdownDom });
  }

  function decorateAll(units = state().units) {
    if (!texRefs) return;
    for (const u of units ?? []) {
      if (u.kind === 'raw') decorate(u, 'raw');
      else if (u.kind === 'tex') { decorate(u, 'src'); decorate(u, 'zh'); }
    }
  }

  function onUnitPainted(u) {
    if (!texRefs || !u?.el) return;
    const zh = u.el.querySelector?.('.tp-zh');
    if (zh?.dataset) delete zh.dataset.texdec;
    decorate(u, 'zh');
  }

  function formatFailure(d) {
    const S = TEX_BUILD_STRINGS;
    if (!d) return '';
    if (d.why === 'no-latexmk') return S.noLatexmk;
    if (d.why === 'timeout') return S.timeout;
    const rc = d.rc != null ? S.compileRc(d.rc) : '';
    const err = d.first_error ? `:\`${String(d.first_error).replace(/`/g, "'")}\`` : '';
    return S.compileFailed + rc + err;
  }

  async function build(taskId, { units = state().units, srcPath = state().rel } = {}) {
    texRefs = null;
    if (!srcPath) return null;
    const hasBib = (units ?? []).some((u) => u.bib);
    if (hasBib) showBib(units, TEX_BUILD_STRINGS.bibCompiling, false);
    const calls = collectTexCalls(units);
    let d = null;
    try {
      if (api && typeof api.postJson === 'function') {
        const res = await api.postJson(TEXBUILD_PATH, { path: srcPath, calls }, { timeoutMs: TEXBUILD_TIMEOUT_MS });
        if (res?.kind === 'auth') return null;
        d = res?.ok ? res.data : (res?.data && typeof res.data === 'object' ? { ok: false, ...res.data } : { ok: false, why: `HTTP ${res?.status || 0}` });
      } else if (typeof fetchImpl === 'function') {
        const r = await fetchImpl(TEXBUILD_PATH, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ path: srcPath, calls }),
        });
        if (r.status === 401) return null;
        d = r.ok ? await r.json() : { ok: false, why: `HTTP ${r.status}` };
      } else {
        d = { ok: false, why: 'network' };
      }
    } catch {
      d = { ok: false, why: 'network' };
    }
    if (taskId !== state().task) return null;
    if (!d || !d.ok) {
      texRefs = { labels: {}, cites: {}, toc: [], calls: {}, citestyle: 'authoryear', buildFailed: true };
      texGen++;
      decorateAll(units);
      if (hasBib) showBib(units, TEX_BUILD_STRINGS.bibFailed(formatFailure(d)), false);
      return texRefs;
    }
    texRefs = d;
    texGen++;
    texNumber(units, d);
    if (hasBib) showBib(units, d.bbl ? texBibMd(d.bbl, d, { ulatex: getUlatex() }) : '', true);
    decorateAll(units);
    return texRefs;
  }

  function reset() {
    texRefs = null;
  }

  return {
    build,
    decorate,
    decorateAll,
    onUnitPainted,
    reset,
    get refs() { return texRefs; },
    get gen() { return texGen; },
    state: () => ({ gen: texGen, ok: Boolean(texRefs && !texRefs.buildFailed), source: texRefs?.source ?? null }),
  };
}
