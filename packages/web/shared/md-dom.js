// Markdown to DOM: markdown-it parses, this module builds nodes from the token stream.
// No HTML string from Markdown ever reaches innerHTML; KaTeX and Mermaid output is
// rebuilt as DOM (katex.render, allowlisted SVG reconstruction).
import { createDocumentRenderer, loadClassicScript, resolveStaticAssetUrl, sanitizeSvgMarkup } from './render.js';
import { installMarkdownRules, mathClose, planTable } from './md-rules.js';

export { cjkRatio, mathClose } from './md-rules.js';

const MERMAID_SCRIPT_URL = '/static/vendor/dist/mermaid.min.js';
const copy = Object.freeze({ mermaidSource: '源码' });

const KATEX_MACROS = Object.freeze({ '\\textsc': '\\text{#1}', '\\mbox': '\\text{#1}' });
const KATEX_CACHE_MAX = 2000;
const KATEX_MACRO_DEF_RE = /\\(?:g?def|e?def|x?def|let|(?:re)?newcommand|DeclareMathOperator)\b/;
const CELL_BR = /<br\s*\/?>/i;
const CELL_BR_ALL = /<br\s*\/?>/gi;
const ALGO_INFO = /^(algorithm|algorithmic|pseudocode)$/i;
const ALGO_LINE = /^(\s*)(\d{1,4}[:.)]?)(?=\s|$)(\s*)(.*)$/;
const ASCII_BOX_RE = /[┌┐└┘├┤┬┴┼─│═║╔╗╚╝╠╣╦╩╬]{3,}/;
const SAFE_LANG_RE = /^[a-zA-Z0-9_+-]{1,32}$/;
const MERMAID_SVG_CACHE_MAX = 100;

const HTML_KEEP = new Set(('a abbr b bdi bdo blockquote br caption cite code col colgroup dd del details dfn div dl dt em '
  + 'figcaption figure h1 h2 h3 h4 h5 h6 hr i img ins kbd li mark ol p pre q rp rt ruby s samp small span strong '
  + 'sub summary sup table tbody td tfoot th thead time tr u ul var wbr').split(' '));
const HTML_ALIAS = Object.freeze({ center: 'div', font: 'span', big: 'span', tt: 'code', strike: 's' });
const HTML_DROP = new Set(('script style template iframe frame frameset object embed applet noscript form input '
  + 'button select option textarea link meta base math video audio canvas dialog title head').split(' '));
const HTML_VOID = new Set(['br', 'hr', 'img', 'wbr', 'col']);

const SVG_NS = 'http://www.w3.org/2000/svg';
const XLINK_NS = 'http://www.w3.org/1999/xlink';
const XMLNS_NS = 'http://www.w3.org/2000/xmlns/';
const SVG_TAGS = new Set([
  'svg', 'g', 'path', 'rect', 'circle', 'ellipse', 'line', 'polyline', 'polygon', 'text', 'tspan', 'defs',
  'marker', 'lineargradient', 'radialgradient', 'stop', 'pattern', 'clippath', 'mask', 'use', 'title', 'desc',
  'symbol', 'filter', 'fedropshadow',
]);
const SVG_CANONICAL_TAG = Object.freeze({
  lineargradient: 'linearGradient', radialgradient: 'radialGradient', clippath: 'clipPath', fedropshadow: 'feDropShadow',
});
const SVG_ATTRS = new Map([
  'viewBox', 'width', 'height', 'preserveAspectRatio', 'xmlns', 'xmlns:xlink', 'id', 'class', 'role',
  'aria-roledescription', 'd', 'x', 'y', 'x1', 'y1', 'x2', 'y2', 'cx', 'cy', 'r', 'rx', 'ry', 'points', 'fill',
  'fill-opacity', 'fill-rule', 'clip-rule', 'stroke', 'stroke-width', 'stroke-dasharray', 'stroke-dashoffset',
  'stroke-linecap', 'stroke-linejoin', 'stroke-opacity', 'opacity', 'transform', 'text-anchor', 'dominant-baseline',
  'alignment-baseline', 'font-size', 'font-family', 'font-weight', 'font-style', 'dx', 'dy', 'offset', 'stop-color',
  'stop-opacity', 'gradientUnits', 'gradientTransform', 'markerWidth', 'markerHeight', 'refX', 'refY', 'orient',
  'markerUnits', 'marker-start', 'marker-mid', 'marker-end', 'clip-path', 'mask', 'filter', 'stdDeviation',
  'flood-opacity', 'flood-color', 'style',
].map((name) => [name.toLowerCase(), name]));
const SVG_URL_ATTRS = new Set(['clip-path', 'mask', 'filter', 'marker-start', 'marker-mid', 'marker-end']);

function localFragmentUrls(value) {
  return value.replace(/url\s*\(\s*(['"]?)(.*?)\1\s*\)/gi, (_, _q, u) => {
    const t = String(u || '').trim();
    return t.startsWith('#') ? `url(${t})` : 'none';
  });
}

function sanitizeSvgCss(cssText) {
  if (!cssText) return '';
  return localFragmentUrls(String(cssText)
    .replace(/@import\b[^;]*;/gi, '')
    .replace(/expression\s*\([^)]*\)/gi, '')
    .replace(/behavior\s*:[^;]*;/gi, '')
    .replace(/javascript\s*:/gi, ''));
}

const slug = (s) => String(s || '').trim().toLowerCase().replace(/[^\p{L}\p{N}\s_-]/gu, '').replace(/\s/g, '-');
const safeDecode = (s) => { try { return decodeURIComponent(s); } catch { return s; } };

/**
 * Lazy Mermaid renderer: loads the pinned mermaid.min.js on the first diagram only and
 * renders through shared/render.js createDocumentRenderer (strict security, sanitized SVG).
 */
export function createLazyMermaidRenderer({
  document: doc = globalThis.document ?? null, loadScript = loadClassicScript, scriptUrl = resolveStaticAssetUrl(MERMAID_SCRIPT_URL),
} = {}) {
  let pending = null;
  return async function renderMermaid(source) {
    if (!pending) {
      pending = Promise.resolve()
        .then(() => loadScript(scriptUrl, { document: doc, globalName: 'mermaid' }))
        .then((mermaid) => createDocumentRenderer({ mermaid }));
      pending.catch(() => { pending = null; });
    }
    const renderer = await pending;
    return renderer.renderMermaidSvg(source);
  };
}

/**
 * Create a Markdown-to-DOM builder (port of the legacy md.js).
 * Model mode (no opts) disables indented code, setext headings, reference definitions and raw HTML;
 * document mode ({doc:true}) is CommonMark with allowlisted HTML rebuilt as fresh nodes.
 */
export function createMarkdownDom({
  markdownIt,
  katex = null,
  document: doc = globalThis.document ?? null,
  DOMParser: ParserCtor = doc?.defaultView?.DOMParser ?? globalThis.DOMParser ?? null,
  IntersectionObserver: ObserverCtor = doc?.defaultView?.IntersectionObserver ?? globalThis.IntersectionObserver ?? null,
  renderMermaid = createLazyMermaidRenderer({ document: doc }),
} = {}) {
  if (!doc || typeof doc.createElement !== 'function') throw new TypeError('Expected a document.');
  const factory = typeof markdownIt === 'function' ? markdownIt : null;
  const katexCache = new Map();
  const tagOf = new WeakMap();
  const mermaidCache = new Map();
  let modelEngine = null;
  let docEngine = null;
  let hooks = null;
  let parser = null;
  let mermaidQueue = Promise.resolve();
  let mermaidObserver = null;

  const el = (tag, cls) => { const e = doc.createElement(tag); if (cls) e.className = cls; return e; };
  const text = (value) => doc.createTextNode(String(value ?? ''));

  function engine(documentMode) {
    if (!factory) return null;
    if (documentMode) {
      if (!docEngine) {
        const md = factory('default', { html: true, linkify: true, typographer: false });
        md.disable(['table']);
        docEngine = installMarkdownRules(md, { figures: false });
      }
      return docEngine;
    }
    if (!modelEngine) {
      const md = factory('default', { html: false, linkify: false, typographer: false });
      md.disable(['code', 'lheading', 'reference', 'html_block', 'html_inline', 'table']);
      modelEngine = installMarkdownRules(md, { figures: true });
    }
    return modelEngine;
  }

  function mathNode(tex, display) {
    const span = el('span', display ? 'tp-math tp-math-d' : 'tp-math');
    if (katex && typeof katex.render === 'function') {
      const cacheable = !KATEX_MACRO_DEF_RE.test(tex);
      const key = cacheable ? `${display ? 'D:' : 'I:'}${tex}` : '';
      const hit = cacheable ? katexCache.get(key) : undefined;
      if (hit) {
        katexCache.delete(key);
        katexCache.set(key, hit);
        return hit.cloneNode(true);
      }
      try {
        katex.render(tex, span, {
          displayMode: display, throwOnError: true, output: 'html', trust: false, macros: { ...KATEX_MACROS },
        });
        if (cacheable && typeof span.cloneNode === 'function') {
          if (katexCache.size >= KATEX_CACHE_MAX) katexCache.delete(katexCache.keys().next().value);
          katexCache.set(key, span.cloneNode(true));
        }
        return span;
      } catch {
        span.classList.add('tp-math-err');
      }
    }
    span.textContent = display ? `$$${tex}$$` : `$${tex}$`;
    return span;
  }

  function cellInline(value, into) {
    if (!CELL_BR.test(value)) { renderInline(value, into); return; }
    let s = '';
    for (let i = 0; i < value.length; i++) {
      const end = mathClose(value, i);
      if (end > 0) { s += value.slice(i, end + 1).replace(CELL_BR_ALL, '$<br>$'); i = end; continue; }
      s += value[i];
    }
    s.split(CELL_BR_ALL).forEach((part, k) => {
      if (k) into.appendChild(el('br'));
      renderInline(part.trim(), into);
    });
  }

  function table(lines, frag) {
    const wrap = el('div', 'tp-tablewrap');
    const t = el('table');
    const head = el('thead');
    const hr = el('tr');
    const { head: head0, rows, width, colClasses: colCls, groupRows: grp } = planTable(lines, {
      latexDelims: Boolean(hooks?.latexDelims),
    });
    const pad = (n) => Array(Math.max(0, n)).fill('');
    head0.forEach((c, j) => {
      const th = el('th', colCls[j]);
      cellInline(c, th);
      hr.appendChild(th);
    });
    head.appendChild(hr);
    t.appendChild(head);
    const body = el('tbody');
    rows.forEach((r, i) => {
      const tr = el('tr', grp.has(i) ? 'tp-grp' : '');
      r.concat(pad(width - r.length)).forEach((c, j) => {
        const td = el('td', colCls[j]);
        cellInline(c, td);
        tr.appendChild(td);
      });
      body.appendChild(tr);
    });
    t.appendChild(body);
    wrap.appendChild(t);
    frag.appendChild(wrap);
  }

  function algorithm(lines, frag) {
    let a = 0;
    let b = lines.length;
    while (a < b && !lines[a].trim()) a++;
    while (b > a && !lines[b - 1].trim()) b--;
    const rows = lines.slice(a, b).map((raw) => {
      const s = raw.replace(/\t/g, '  ');
      const m = ALGO_LINE.exec(s);
      return m ? { num: m[2], col: m[1].length + m[2].length + m[3].length, text: m[4] }
        : { num: '', col: /^\s*/.exec(s)[0].length, text: s.trim() };
    });
    const numbered = rows.some((r) => r.num);
    const ref = rows.filter((r) => r.text && (r.num || !numbered));
    const base = ref.length ? Math.min(...ref.map((r) => r.col)) : 0;
    const box = el('div', 'tp-algo');
    for (const { num, col, text: body } of rows) {
      const level = body ? Math.max(0, Math.floor((col - base) / 2)) : 0;
      const row = el('div', 'tp-algo-l');
      if (numbered) {
        const n = el('span', 'tp-algo-n');
        n.textContent = num;
        row.appendChild(n);
      }
      const c = el('span', 'tp-algo-c');
      if (level) c.style.paddingLeft = `${level}em`;
      renderInline(body, c);
      row.appendChild(c);
      box.appendChild(row);
    }
    frag.appendChild(box);
  }

  function wireLink(a, href) {
    if (/^(https?:|mailto:)/i.test(href)) {
      a.setAttribute('href', href);
      a.setAttribute('target', '_blank');
      a.setAttribute('rel', 'noopener noreferrer');
      return;
    }
    if (!hooks || !href) return;
    let go = null;
    if (href.startsWith('#')) {
      const id = `md-${slug(safeDecode(href.slice(1)))}`;
      go = () => doc.getElementById?.(id)?.scrollIntoView?.({ block: 'start' });
    } else if (hooks.href) {
      go = hooks.href(href);
    }
    if (!go) return;
    a.className = 'mdlink';
    a.tabIndex = 0;
    a.addEventListener('click', (ev) => { ev.preventDefault(); go(); });
  }

  function imgNode(ref, alt) {
    const miss = () => { const s = el('span', 'mdimg-miss'); s.textContent = alt || ref; return s; };
    const url = hooks && hooks.img ? hooks.img(ref) : null;
    if (!url) return miss();
    const im = el('img');
    im.setAttribute('loading', 'lazy');
    im.setAttribute('alt', alt || '');
    im.setAttribute('referrerpolicy', 'no-referrer');
    im.addEventListener('error', () => { if (im.parentNode) im.replaceWith(miss()); });
    im.setAttribute('src', url);
    return im;
  }

  function inertParse(markup, type) {
    if (typeof ParserCtor !== 'function') return null;
    parser ??= new ParserCtor();
    return parser.parseFromString(String(markup), type);
  }

  function svgFromElement(root, { allowStyle = false } = {}) {
    if (!root || String(root.localName || '').toLowerCase() !== 'svg') return null;
    const clone = (src) => {
      if (src.nodeType === 3) return text(src.nodeValue ?? src.textContent ?? '');
      if (src.nodeType !== 1 || !src.localName) return null;
      const ltag = src.localName.toLowerCase();
      if (ltag === 'style') {
        if (!allowStyle) return null;
        const st = doc.createElementNS(SVG_NS, 'style');
        st.textContent = sanitizeSvgCss(src.textContent || '');
        return st;
      }
      if (!SVG_TAGS.has(ltag)) return null;
      const out = doc.createElementNS(SVG_NS, SVG_CANONICAL_TAG[ltag] ?? ltag);
      const setNs = (ns, name, value) => (typeof out.setAttributeNS === 'function'
        ? out.setAttributeNS(ns, name, value) : out.setAttribute(name, value));
      for (const attr of Array.from(src.attributes ?? [])) {
        const aname = String(attr.name).toLowerCase();
        if (aname.startsWith('on')) continue;
        if (ltag === 'use' && (aname === 'href' || aname === 'xlink:href')) {
          const val = String(attr.value || '').trim();
          if (val.startsWith('#')) {
            if (aname === 'xlink:href') setNs(XLINK_NS, 'xlink:href', val);
            else out.setAttribute('href', val);
          }
          continue;
        }
        const canonical = SVG_ATTRS.get(aname);
        if (!canonical) continue;
        let val = String(attr.value ?? '');
        if (aname === 'style') val = sanitizeSvgCss(val);
        else if (SVG_URL_ATTRS.has(aname) && /url\s*\(/i.test(val)) val = localFragmentUrls(val);
        if (canonical === 'xmlns:xlink') setNs(XMLNS_NS, 'xmlns:xlink', val);
        else out.setAttribute(canonical, val);
      }
      const kids = src.childNodes ? Array.from(src.childNodes) : [];
      for (const child of kids) {
        const node = clone(child);
        if (node) out.appendChild(node);
      }
      return out;
    };
    return clone(root);
  }

  function svgNodeFromText(rawSvg, opts) {
    if (!rawSvg || typeof rawSvg !== 'string') return null;
    let parsed;
    try {
      parsed = inertParse(rawSvg, 'image/svg+xml');
    } catch {
      return null;
    }
    if (!parsed || parsed.querySelector?.('parsererror')) return null;
    return svgFromElement(parsed.documentElement, opts);
  }

  function htmlElement(src) {
    const name = src.localName;
    if (name === 'svg') {
      const svgEl = svgFromElement(src, { allowStyle: false });
      if (!svgEl) return null;
      const wrap = el('div', 'tp-diagram tp-svgwrap');
      tagOf.set(wrap, 'svg');
      wrap.appendChild(svgEl);
      return wrap;
    }
    const tag = HTML_KEEP.has(name) ? name : HTML_ALIAS[name];
    if (!tag) return null;
    if (tag === 'img') {
      const im = imgNode(src.getAttribute('src') || '', src.getAttribute('alt') || '');
      for (const k of ['width', 'height']) {
        const v = src.getAttribute(k);
        if (im.tagName === 'IMG' && v && /^\d{1,4}%?$/.test(v)) im.setAttribute(k, v);
      }
      return im;
    }
    const e = doc.createElement(tag);
    tagOf.set(e, name);
    const al = (src.getAttribute('align') || (name === 'center' ? 'center' : '')).toLowerCase();
    if (/^(left|right|center|justify)$/.test(al)) e.style.textAlign = al;
    for (const k of ['title', 'colspan', 'rowspan', 'span', 'start', 'datetime']) {
      const v = src.getAttribute(k);
      if (v != null && /^[\w\s.:+-]{0,200}$/.test(v)) e.setAttribute(k, v);
    }
    if (tag === 'details' && src.hasAttribute('open')) e.setAttribute('open', '');
    if (tag === 'a') wireLink(e, src.getAttribute('href') || '');
    return e;
  }

  function htmlInto(html, into) {
    const parsed = inertParse(html, 'text/html');
    if (!parsed?.body) { into.appendChild(text(html)); return; }
    const walk = (nodes, parent) => {
      for (const n of Array.from(nodes ?? [])) {
        if (n.nodeType === 3) { parent.appendChild(text(n.nodeValue ?? n.textContent)); continue; }
        if (n.nodeType !== 1 || HTML_DROP.has(n.localName)) continue;
        const e = htmlElement(n);
        if (!e) { walk(n.childNodes, parent); continue; }
        parent.appendChild(e);
        if (e.tagName !== 'IMG' && n.localName !== 'svg' && !HTML_VOID.has(n.localName)) walk(n.childNodes, e);
      }
    };
    walk(parsed.body.childNodes, into);
  }

  function htmlInline(s, cur, open, close) {
    const m = /^<\s*(\/)?\s*([a-zA-Z][\w-]*)\b[^<>]*>$/.exec(String(s || '').trim());
    if (!m) return;
    const name = m[2].toLowerCase();
    if (m[1]) { if (tagOf.get(cur()) === name) close(); return; }
    if (HTML_DROP.has(name)) return;
    const probe = inertParse(s, 'text/html')?.body?.firstElementChild;
    const e = probe && htmlElement(probe);
    if (!e) return;
    if (HTML_VOID.has(name) || /\/\s*>$/.test(s) || !tagOf.get(e)) cur().appendChild(e);
    else open(e);
  }

  function inlineTokens(children, into) {
    const stack = [into];
    const cur = () => stack[stack.length - 1];
    const open = (e) => { cur().appendChild(e); stack.push(e); };
    const close = () => { if (stack.length > 1) stack.pop(); };
    for (const c of children) {
      switch (c.type) {
        case 'text': cur().appendChild(text(c.content)); break;
        case 'softbreak': cur().appendChild(text(' ')); break;
        case 'hardbreak': cur().appendChild(el('br')); break;
        case 'code_inline': { const e = el('code'); e.textContent = c.content; cur().appendChild(e); break; }
        case 'tp_math': cur().appendChild(mathNode(c.content, false)); break;
        case 'tp_math_d_inline': cur().appendChild(mathNode(c.content, true)); break;
        case 'tp_wiki_embed': {
          const ref = c.meta?.target || '';
          if (hooks && hooks.img) cur().appendChild(imgNode(ref, c.meta?.alias || ref));
          else cur().appendChild(text(`![[${ref}]]`));
          break;
        }
        case 'tp_wikilink': {
          const target = c.meta?.target || '';
          const alias = c.meta?.alias || target;
          const go = hooks && typeof hooks.wiki === 'function' ? hooks.wiki(target, alias) : null;
          if (go) {
            const a = el('a', 'mdlink mdwiki');
            a.textContent = alias;
            a.tabIndex = 0;
            a.dataset.wiki = target;
            a.addEventListener('click', (ev) => { ev.preventDefault(); go(target, alias); });
            cur().appendChild(a);
          } else {
            const s = el('span', 'mdwiki-miss');
            s.textContent = alias;
            cur().appendChild(s);
          }
          break;
        }
        case 'strong_open': open(el('strong')); break;
        case 'em_open': open(el('em')); break;
        case 's_open': open(el('s')); break;
        case 'link_open': {
          const a = el('a');
          wireLink(a, c.attrGet('href') || '');
          open(a);
          break;
        }
        case 'strong_close': case 'em_close': case 's_close': case 'link_close': close(); break;
        case 'image':
          if (hooks && hooks.img) cur().appendChild(imgNode(c.attrGet('src') || '', c.content || ''));
          else inlineTokens(c.children || [], cur());
          break;
        case 'html_inline': htmlInline(c.content, cur, open, close); break;
        default: if (c.content) cur().appendChild(text(c.content));
      }
    }
  }

  function renderInline(value, into) {
    const md = engine(false);
    if (!md) { into.appendChild(text(value)); return; }
    const env = hooks ? { latexDelims: !!hooks.latexDelims, wiki: !!hooks.wiki } : {};
    const toks = md.parseInline(String(value || ''), env);
    inlineTokens(toks[0]?.children || [], into);
  }

  function fence(t, parent) {
    const body = t.content.replace(/\n$/, '');
    const rawInfo = t.type === 'fence' ? String(t.info || '').trim() : '';
    if (t.type === 'fence' && ALGO_INFO.test(rawInfo)) { algorithm(body.split('\n'), parent); return; }
    const lang = rawInfo ? rawInfo.split(/\s+/)[0].toLowerCase() : '';
    if (t.type === 'fence' && lang === 'svg') {
      let clean = '';
      try { clean = sanitizeSvgMarkup(body, { document: doc }); } catch { clean = ''; }
      const svgEl = svgNodeFromText(clean, { allowStyle: false });
      if (svgEl) {
        const wrap = el('div', 'tp-diagram tp-svgwrap');
        wrap.appendChild(svgEl);
        parent.appendChild(wrap);
        return;
      }
    }
    if (t.type === 'fence' && lang === 'mermaid') {
      const wrap = el('div', 'tp-diagram tp-mermaid');
      wrap.dataset.mermaid = body;
      const pre = el('pre', 'tp-mermaid-src');
      const code = el('code', 'language-mermaid');
      pre.dataset.lang = 'mermaid';
      code.dataset.lang = 'mermaid';
      code.textContent = body;
      pre.appendChild(code);
      wrap.appendChild(pre);
      parent.appendChild(wrap);
      observeMermaid(wrap);
      return;
    }
    const pre = el('pre');
    const code = el('code');
    if (lang && SAFE_LANG_RE.test(lang)) {
      pre.dataset.lang = lang;
      code.dataset.lang = lang;
      code.className = `language-${lang}`;
    }
    if ((!lang || /^(text|txt|plaintext|ascii|diagram)$/i.test(lang)) && ASCII_BOX_RE.test(body)) pre.classList.add('tp-ascii');
    code.textContent = body;
    pre.appendChild(code);
    parent.appendChild(pre);
  }

  function build(tokens, frag) {
    const stack = [frag];
    const cur = () => stack[stack.length - 1];
    const open = (e) => { cur().appendChild(e); stack.push(e); };
    for (let i = 0; i < tokens.length; i++) {
      const t = tokens[i];
      switch (t.type) {
        case 'paragraph_open': {
          if (t.hidden) { stack.push(cur()); break; }
          const inl = tokens[i + 1];
          if (!(hooks && hooks.img) && inl?.type === 'inline' && inl.children?.[0]?.type === 'image') {
            open(el('div', 'tp-figcap'));
            break;
          }
          open(el('p'));
          break;
        }
        case 'heading_open': {
          const h = el(`h${Math.min(+t.tag.slice(1) || 2, 4)}`);
          if (hooks && hooks.ids) {
            const base = `md-${slug(tokens[i + 1]?.content || '')}`;
            let id = base;
            for (let k = 1; hooks.seen.has(id); k++) id = `${base}-${k}`;
            hooks.seen.add(id);
            h.id = id;
          }
          open(h);
          break;
        }
        case 'bullet_list_open': open(el('ul')); break;
        case 'ordered_list_open': {
          const e = el('ol');
          const st = +t.attrGet('start');
          if (st && st !== 1) e.setAttribute('start', String(st));
          open(e);
          break;
        }
        case 'list_item_open': open(el('li')); break;
        case 'blockquote_open': open(el('blockquote')); break;
        case 'tp_figcap_open': open(el('div', 'tp-figcap')); break;
        case 'paragraph_close': case 'heading_close': case 'bullet_list_close': case 'ordered_list_close':
        case 'list_item_close': case 'blockquote_close': case 'tp_figcap_close':
          if (stack.length > 1) stack.pop();
          break;
        case 'hr': cur().appendChild(el('hr')); break;
        case 'inline': inlineTokens(t.children || [], cur()); break;
        case 'fence': case 'code_block': fence(t, cur()); break;
        case 'html_block': {
          const s = t.content.trim();
          const shut = /^<\/\s*([a-zA-Z][\w-]*)\s*>$/.exec(s);
          if (shut) {
            if (stack.length > 1 && tagOf.get(cur()) === shut[1].toLowerCase()) stack.pop();
            break;
          }
          const one = /^<\s*([a-zA-Z][\w-]*)\b[^<>]*>$/.exec(s);
          if (one && one[1].toLowerCase() !== 'svg' && !HTML_VOID.has(one[1].toLowerCase())) {
            const probe = inertParse(s, 'text/html')?.body?.firstElementChild;
            const e = probe && !HTML_DROP.has(probe.localName) ? htmlElement(probe) : null;
            if (e) { open(e); break; }
          }
          htmlInto(t.content, cur());
          break;
        }
        case 'tp_mathblock': {
          const d = el('div', 'tp-mathblock');
          d.appendChild(mathNode(t.content, true));
          cur().appendChild(d);
          break;
        }
        case 'tp_table': table(t.meta.lines, cur()); break;
        default:
          if (t.content) cur().appendChild(text(t.content));
      }
    }
  }

  function toNodes(src, opts) {
    const frag = doc.createDocumentFragment();
    if (!src) return frag;
    const source = String(src).replace(/\r\n?/g, '\n');
    const md = engine(Boolean(opts?.doc));
    if (!md) {
      for (const b of source.split(/\n\s*\n/)) {
        if (!b.trim()) continue;
        const p = el('p');
        p.textContent = b;
        frag.appendChild(p);
      }
      return frag;
    }
    const prev = hooks;
    hooks = opts ? { seen: new Set(), ...opts } : null;
    try {
      const env = opts?.env ? { ...opts.env } : {};
      if (opts?.latexDelims) env.latexDelims = true;
      if (opts?.wiki) env.wiki = true;
      build(md.parse(source, env), frag);
    } finally {
      hooks = prev;
    }
    return frag;
  }

  function refs(src) {
    const md = engine(true);
    if (!md) return {};
    const env = {};
    md.parse(String(src || '').replace(/\r\n?/g, '\n'), env);
    return env.references || {};
  }

  function blocksAndRefs(src, opts) {
    const source = String(src || '').replace(/\r\n?/g, '\n');
    const documentMode = Boolean(opts?.doc);
    const md = engine(documentMode);
    if (!md) return { blocks: source.trim() ? [{ type: 'paragraph_open', src: source.trim() }] : [], refs: {} };
    const lines = source.split('\n');
    const out = [];
    const env = {};
    let at = 0;
    const gap = (a, b) => {
      if (!documentMode || b <= a) return;
      const s = lines.slice(a, b).join('\n').replace(/^\s*\n/, '').replace(/\s+$/, '');
      if (s.trim()) out.push({ type: 'reference', src: s });
    };
    for (const t of md.parse(source, env)) {
      if (t.level !== 0 || !t.map || t.nesting < 0) continue;
      gap(at, t.map[0]);
      out.push({ type: t.type, src: lines.slice(t.map[0], t.map[1]).join('\n').replace(/\s+$/, '') });
      at = Math.max(at, t.map[1]);
    }
    gap(at, lines.length);
    return { blocks: out, refs: env.references || {} };
  }

  function applyMermaidSvg(wrap, src, svgMarkup) {
    const svgEl = svgMarkup ? svgNodeFromText(svgMarkup, { allowStyle: true }) : null;
    if (!svgEl) return false;
    const det = el('details', 'tp-mermaid-src-toggle');
    const sum = el('summary');
    sum.textContent = copy.mermaidSource;
    const pre = el('pre', 'tp-mermaid-src');
    const code = el('code');
    code.textContent = src;
    pre.appendChild(code);
    det.appendChild(sum);
    det.appendChild(pre);
    wrap.replaceChildren(svgEl, det);
    wrap.dataset.mmdState = 'done';
    return true;
  }

  async function renderMermaidEl(wrap) {
    if (!wrap || wrap.dataset.mmdState === 'done' || wrap.dataset.mmdState === 'loading') return;
    const src = wrap.dataset.mermaid || '';
    if (!src.trim()) return;
    mermaidObserver?.unobserve?.(wrap);
    const cached = mermaidCache.get(src);
    if (cached !== undefined) {
      mermaidCache.delete(src);
      mermaidCache.set(src, cached);
      if (applyMermaidSvg(wrap, src, cached)) return;
    }
    wrap.dataset.mmdState = 'loading';
    try {
      if (typeof renderMermaid !== 'function') throw new Error('Mermaid renderer is not configured.');
      mermaidQueue = mermaidQueue.then(async () => {
        const hit = mermaidCache.get(src);
        if (hit !== undefined) return hit;
        const svg = String(await renderMermaid(src) ?? '');
        if (svg) {
          if (mermaidCache.size >= MERMAID_SVG_CACHE_MAX) mermaidCache.delete(mermaidCache.keys().next().value);
          mermaidCache.set(src, svg);
        }
        return svg;
      }).catch(() => '');
      const svg = await mermaidQueue;
      if (!applyMermaidSvg(wrap, src, svg)) throw new Error('Mermaid produced no usable SVG.');
    } catch {
      wrap.dataset.mmdState = 'err';
    }
  }

  function observeMermaid(wrap) {
    if (typeof ObserverCtor === 'function') {
      mermaidObserver ??= new ObserverCtor((entries) => {
        for (const entry of entries) {
          if (!entry.isIntersecting) continue;
          mermaidObserver.unobserve(entry.target);
          void renderMermaidEl(entry.target);
        }
      }, { rootMargin: '400px 0px' });
      mermaidObserver.observe(wrap);
      return;
    }
    void Promise.resolve().then(() => renderMermaidEl(wrap));
  }

  function renderDiagrams(rootEl) {
    const scope = rootEl?.querySelectorAll ? rootEl : doc;
    const nodes = Array.from(scope.querySelectorAll?.('.tp-mermaid[data-mermaid]') ?? []);
    return Promise.all(nodes.map((n) => renderMermaidEl(n))).then(() => undefined);
  }

  return Object.freeze({
    toNodes,
    render: toNodes,
    refs,
    blocks: (src, opts) => blocksAndRefs(src, opts).blocks,
    blocksAndRefs,
    svgNodeFromText,
    renderDiagrams,
  });
}
