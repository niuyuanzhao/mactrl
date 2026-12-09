// HTML / MHTML / Jupyter Notebook (.ipynb) / Markdown document unit extraction.
// Converts isolated-view HTML or notebook JSON into the same unit contract (`tex`, `raw`, `fig`)
// used by `.tex` and `.md` so translation, rendering, and ZIP export share one pipeline.
// Pure DOMParser-backed parsing (inert document: scripts never execute, subresources never fetch).
import { translatable } from './units.js';

export const DOC_UNIT_STRINGS = Object.freeze({
  defaultImageLabel: '图',
  notebookOutputImage: '输出图',
  interactiveOutput: '*交互输出 · 见原页*',
  streamTruncated: (totalLines) => `\n…（共 ${totalLines} 行）`,
  nothingNotebook: '此笔记本没有可翻译的文本',
  nothingDocument: '此文件没有可翻译的内容',
});

const DOC_SKIP = new Set([
  'script', 'style', 'noscript', 'template', 'iframe', 'object', 'embed',
  'canvas', 'form', 'input', 'button', 'select', 'textarea', 'head', 'meta', 'link', 'title',
]);

const DOC_BLOCK = new Set([
  'html', 'body', 'p', 'div', 'section', 'article', 'main', 'header',
  'footer', 'aside', 'nav', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'ul', 'ol', 'li', 'dl', 'dt', 'dd',
  'pre', 'table', 'thead', 'tbody', 'tfoot', 'tr', 'figure', 'figcaption', 'blockquote', 'hr',
  'details', 'summary', 'center', 'address', 'caption', 'img',
]);

const DOC_MATH_RE = /(\$\$[\s\S]+?\$\$|\\\[[\s\S]+?\\\]|\\\([\s\S]+?\\\)|\$[^$\n]+?\$)/;
const MD_PROSE = new Set(['paragraph_open', 'heading_open', 'blockquote_open', 'bullet_list_open', 'ordered_list_open']);
const DOC_PROBE_BAD = 'script, style, noscript, template, form, pre, table, math, ul, ol, li, p, div, img, .katex, [aria-hidden="true"], [hidden]';
const ANSI_RE = /\x1b\[[0-9;]*[A-Za-z]/g;

const safeDecode = (s) => { try { return decodeURIComponent(s); } catch { return s; } };
const docJoin = (dir, rel) => (dir ? `${dir.replace(/\/+$/, '')}/` : '') + rel;
const tagOf = (n) => String(n?.localName || n?.tagName || '').toLowerCase();
const isTexTranslatable = (u) => Boolean(u && (u.kind === 'tex' || u.kind === 'note'));

function docText(s) {
  return String(s ?? '').replace(/\s+/g, ' ').split(DOC_MATH_RE).map((seg, i) => {
    if (i % 2) {
      if (seg.startsWith('\\(')) return `$${seg.slice(2, -2)}$`;
      if (seg.startsWith('\\[')) return `$$${seg.slice(2, -2)}$$`;
      return seg;
    }
    return seg.replace(/([\\`*_[\]])/g, '\\$1');
  }).join('');
}

function docMath(n) {
  const t = tagOf(n);
  const texOf = (el) => {
    const a = el.querySelector?.('annotation[encoding*="tex" i]')
      ?? el.querySelector?.('annotation');
    if (a && /tex/i.test(String(a.getAttribute?.('encoding') || ''))) return String(a.textContent || '').trim();
    return '';
  };
  if (t === 'math') {
    const tex = texOf(n);
    return {
      tex: tex || String(n.textContent || '').replace(/\s+/g, ' ').trim(),
      display: n.getAttribute?.('display') === 'block',
      raw: !tex,
    };
  }
  if (t === 'script' && /^math\/tex/i.test(n.getAttribute?.('type') || '')) {
    return {
      tex: String(n.textContent || '').trim(),
      display: /mode=display/i.test(n.getAttribute?.('type') || ''),
    };
  }
  const cls = n.classList;
  if (cls && (cls.contains('katex') || cls.contains('katex-display'))) {
    const tex = texOf(n);
    if (tex) return { tex, display: cls.contains('katex-display') || Boolean(n.closest?.('.katex-display')) };
  }
  return null;
}

const mathMd = (m) => (m.raw ? docText(m.tex) : m.display ? `$$${m.tex}$$` : `$${m.tex}$`);

function docInline(nodes) {
  const parts = [];
  for (const n of Array.from(nodes ?? [])) {
    if (n.nodeType === 3) { parts.push(docText(n.nodeValue ?? n.textContent)); continue; }
    if (n.nodeType !== 1) continue;
    const t = tagOf(n);
    const m = docMath(n);
    if (m) { parts.push(mathMd(m)); continue; }
    if (DOC_SKIP.has(t) || n.getAttribute?.('aria-hidden') === 'true') continue;
    if (t === 'br') { parts.push(' '); continue; }
    if (t === 'img') { const a = n.getAttribute?.('alt'); if (a) parts.push(docText(a)); continue; }
    if (t === 'code' || t === 'kbd' || t === 'samp' || t === 'tt') {
      const c = String(n.textContent || '').replace(/\s+/g, ' ');
      if (c.trim()) parts.push(c.includes('`') ? `\`\` ${c} \`\`` : `\`${c}\``);
      continue;
    }
    const inner = docInline(n.childNodes ?? n.children);
    const core = inner.trim();
    if (!core) { if (inner) parts.push(' '); continue; }
    const lead = /^\s/.test(inner) ? ' ' : '';
    const tail = /\s$/.test(inner) ? ' ' : '';
    if (t === 'strong' || t === 'b') parts.push(`${lead}**${core}**${tail}`);
    else if (t === 'em' || t === 'i') parts.push(`${lead}*${core}*${tail}`);
    else if (t === 'a') {
      const h = String(n.getAttribute?.('href') || '').trim();
      parts.push(/^https?:\/\//i.test(h)
        ? `${lead}[${core}](${h.replace(/[()\s]/g, (c) => encodeURIComponent(c))})${tail}`
        : inner);
    } else {
      parts.push(DOC_BLOCK.has(t) ? ` ${inner} ` : inner);
    }
  }
  return parts.join('');
}

function docFence(s, lang) {
  const str = String(s ?? '');
  const n = Math.max(3, ...((str.match(/`+/g) || []).map((x) => x.length + 1)));
  const f = '`'.repeat(n);
  return `${f}${lang || ''}\n${str.replace(/\n+$/, '')}\n${f}`;
}

/** Whether a prose or heading block is worth translating (headings need >=3 letters, non-Chinese). */
export function docWorthy(plain, heading = false) {
  if (!heading) return translatable(plain);
  const s = String(plain || '');
  const cjk = (s.match(/[一-鿿]/g) || []).length;
  return /\p{L}{3,}/u.test(s) && cjk / Math.max(1, s.length) <= 0.3;
}

/** Parse HTML markup into an inert Document using `DOMParser` (or a minimal fallback parser in Node). */
export function parseInertHtml(html, { DOMParser: ParserCtor = globalThis.DOMParser ?? null } = {}) {
  const raw = String(html ?? '');
  if (typeof ParserCtor === 'function') {
    return new ParserCtor().parseFromString(raw, 'text/html');
  }
  return parseHtmlTreeFallback(raw);
}

// Lightweight inert HTML tree builder for Node environments without a browser DOMParser.
function parseHtmlTreeFallback(input) {
  const VOID = new Set(['area', 'base', 'br', 'col', 'embed', 'hr', 'img', 'input', 'link', 'meta', 'param', 'source', 'track', 'wbr']);
  const RAW_TEXT = new Set(['script', 'style', 'textarea', 'title']);
  const decode = (s) => String(s).replace(/&(?:#x([0-9a-f]+);|#(\d+);|(amp|lt|gt|quot|apos|nbsp);)/gi, (f, hex, dec, nm) => {
    if (hex) return String.fromCodePoint(parseInt(hex, 16));
    if (dec) return String.fromCodePoint(parseInt(dec, 10));
    const map = { amp: '&', lt: '<', gt: '>', quot: '"', apos: "'", nbsp: ' ' };
    return map[nm.toLowerCase()] ?? f;
  });

  function makeEl(tag, attrs = new Map()) {
    const localName = tag.toLowerCase();
    const childNodes = [];
    const classes = new Set(String(attrs.get('class') || '').split(/\s+/).filter(Boolean));
    const el = {
      nodeType: 1,
      localName,
      tagName: localName.toUpperCase(),
      parentNode: null,
      childNodes,
      get children() { return childNodes.filter((c) => c.nodeType === 1); },
      get className() { return [...classes].join(' '); },
      classList: { contains: (c) => classes.has(c) },
      getAttribute(k) { const v = attrs.get(String(k).toLowerCase()); return v === undefined ? null : v; },
      hasAttribute(k) { return attrs.has(String(k).toLowerCase()); },
      get textContent() { return childNodes.map((c) => (c.nodeType === 3 ? c.nodeValue : c.textContent)).join(''); },
      closest(sel) {
        let cur = el;
        while (cur && cur.nodeType === 1) {
          if (matchesSimple(cur, sel)) return cur;
          cur = cur.parentNode;
        }
        return null;
      },
      querySelector(sel) { return queryMany(el, sel, true)[0] ?? null; },
      querySelectorAll(sel) { return queryMany(el, sel, false); },
    };
    return el;
  }

  function matchesSimple(el, sel) {
    const parts = String(sel).split(',').map((s) => s.trim()).filter(Boolean);
    for (const rawSel of parts) {
      const s = rawSel.replace(/^:scope\s*>\s*/, '');
      if (s.startsWith('.')) { if (el.classList.contains(s.slice(1))) return true; continue; }
      const attrM = /^([a-z0-9_-]*)\[([a-z0-9_-]+)(?:(\*?=)"([^"]*)"(?:\s+i)?)?\]$/i.exec(s);
      if (attrM) {
        if (attrM[1] && el.localName !== attrM[1].toLowerCase()) continue;
        const val = el.getAttribute(attrM[2]);
        if (val === null) continue;
        if (!attrM[3]) return true;
        if (attrM[3] === '=' && val === attrM[4]) return true;
        if (attrM[3] === '*=' && val.toLowerCase().includes(attrM[4].toLowerCase())) return true;
        continue;
      }
      if (/^[a-z0-9_-]+$/i.test(s) && el.localName === s.toLowerCase()) return true;
    }
    return false;
  }

  function queryMany(root, sel, firstOnly) {
    const out = [];
    const directOnly = /^\s*:scope\s*>/.test(sel);
    const list = directOnly ? root.children : null;
    if (directOnly) {
      for (const ch of list) if (matchesSimple(ch, sel)) { out.push(ch); if (firstOnly) return out; }
      return out;
    }
    const walk = (n) => {
      for (const ch of n.children) {
        if (matchesSimple(ch, sel)) { out.push(ch); if (firstOnly) return true; }
        if (walk(ch) && firstOnly) return true;
      }
      return false;
    };
    walk(root);
    return out;
  }

  const root = makeEl('html');
  const body = makeEl('body');
  body.parentNode = root;
  root.childNodes.push(body);
  const stack = [body];
  let i = 0;
  const len = input.length;

  while (i < len) {
    const lt = input.indexOf('<', i);
    if (lt < 0) {
      if (i < len) stack[stack.length - 1].childNodes.push({ nodeType: 3, nodeValue: decode(input.slice(i)), parentNode: stack[stack.length - 1] });
      break;
    }
    if (lt > i) {
      stack[stack.length - 1].childNodes.push({ nodeType: 3, nodeValue: decode(input.slice(i, lt)), parentNode: stack[stack.length - 1] });
    }
    if (input.startsWith('<!--', lt)) {
      const end = input.indexOf('-->', lt + 4);
      i = end < 0 ? len : end + 3;
      continue;
    }
    if (input.startsWith('<!', lt) || input.startsWith('<?', lt)) {
      const end = input.indexOf('>', lt + 2);
      i = end < 0 ? len : end + 1;
      continue;
    }
    if (input[lt + 1] === '/') {
      const gt = input.indexOf('>', lt + 2);
      const name = input.slice(lt + 2, gt < 0 ? len : gt).trim().toLowerCase();
      i = gt < 0 ? len : gt + 1;
      for (let s = stack.length - 1; s > 0; s--) {
        if (stack[s].localName === name) { stack.length = s; break; }
      }
      continue;
    }
    if (!/[A-Za-z]/.test(input[lt + 1] || '')) {
      stack[stack.length - 1].childNodes.push({ nodeType: 3, nodeValue: '<', parentNode: stack[stack.length - 1] });
      i = lt + 1;
      continue;
    }
    let j = lt + 1;
    while (j < len && !/[\s/>]/.test(input[j])) j++;
    const tag = input.slice(lt + 1, j).toLowerCase();
    const attrs = new Map();
    let selfClose = false;
    while (j < len) {
      while (j < len && /\s/.test(input[j])) j++;
      if (j >= len) break;
      if (input[j] === '>') { j++; break; }
      if (input[j] === '/' && input[j + 1] === '>') { selfClose = true; j += 2; break; }
      const as = j;
      while (j < len && !/[\s=/>]/.test(input[j])) j++;
      const aname = input.slice(as, j).toLowerCase();
      if (!aname) { j++; continue; }
      while (j < len && /\s/.test(input[j])) j++;
      let aval = '';
      if (input[j] === '=') {
        j++;
        while (j < len && /\s/.test(input[j])) j++;
        if (input[j] === '"' || input[j] === "'") {
          const q = input[j++];
          const vs = j;
          while (j < len && input[j] !== q) j++;
          aval = decode(input.slice(vs, j));
          if (input[j] === q) j++;
        } else {
          const vs = j;
          while (j < len && !/[\s>]/.test(input[j])) j++;
          aval = decode(input.slice(vs, j));
        }
      }
      attrs.set(aname, aval);
    }
    i = j;
    if (tag === 'html' || tag === 'body') continue;
    const node = makeEl(tag, attrs);
    const parent = stack[stack.length - 1];
    node.parentNode = parent;
    parent.childNodes.push(node);
    if (RAW_TEXT.has(tag) && !selfClose) {
      const closeRe = new RegExp(`</${tag}\\s*>`, 'i');
      const rest = input.slice(i);
      const cm = closeRe.exec(rest);
      const rawBody = cm ? rest.slice(0, cm.index) : rest;
      if (rawBody) node.childNodes.push({ nodeType: 3, nodeValue: rawBody, parentNode: node });
      i = cm ? i + cm.index + cm[0].length : len;
      continue;
    }
    if (!selfClose && !VOID.has(tag)) stack.push(node);
  }
  return { documentElement: root, body };
}

/**
 * Extract units from a parsed HTML Document (or HTML string) into `tex`, `raw`, and `fig` units.
 * Nothing is dropped so export matches the full document.
 */
export function extractHtml(docOrHtml, dir = '', pre = 'html:', { DOMParser: ParserCtor = globalThis.DOMParser ?? null } = {}) {
  const doc = typeof docOrHtml === 'string' ? parseInertHtml(docOrHtml, { DOMParser: ParserCtor }) : docOrHtml;
  const out = [];
  if (!doc) return out;
  const put = (u) => {
    u.page = 1; u.left = 0; u.top = 0; u.width = 100; u.height = 0;
    out.push(u);
    return u;
  };
  const prose = (md, o = {}) => {
    const clean = String(md).replace(/[ \t ]+/g, ' ').trim();
    if (!clean) return;
    const plain = clean.replace(/[*_`#[\]()\\]/g, ' ');
    const u = docWorthy(plain, o.heading)
      ? put({ kind: 'tex', text: clean, md: clean, ckey: (pre || 'html:') + clean, cap: Boolean(o.cap) })
      : put({ kind: 'raw', md: clean });
    if (o.depth > 1) u.depth = o.depth - 1;
  };
  const fig = (img) => {
    const src = String(img.getAttribute?.('src') || '').trim();
    if (!src) return;
    const alt = String(img.getAttribute?.('alt') || '').trim();
    const name = alt || safeDecode(src.split(/[?#]/)[0].split('/').pop() || '').slice(0, 60);
    if (/^data:image\//i.test(src)) put({ kind: 'fig', src: name || DOC_UNIT_STRINGS.defaultImageLabel, data: src });
    else if (/^https?:\/\//i.test(src)) put({ kind: 'fig', src: name, url: src });
    else if (/^\/api\/raw\/[^/]+\//.test(src)) {
      put({ kind: 'fig', src: name, path: safeDecode(src.replace(/^\/api\/raw\/[^/]+\//, '')) });
    } else if (!/^[a-z]+:/i.test(src)) {
      put({ kind: 'fig', src: name, path: docJoin(dir, safeDecode(src.split(/[?#]/)[0])) });
    }
  };
  const table = (t, depth) => {
    const cap = t.querySelector?.(':scope > caption');
    if (cap) prose(docInline(cap.childNodes), { cap: true, depth });
    const rows = Array.from(t.querySelectorAll?.('tr') ?? []).filter((tr) => tr.closest?.('table') === t);
    const cells = rows.map((tr) => Array.from(tr.children ?? [])
      .filter((c) => tagOf(c) === 'td' || tagOf(c) === 'th')
      .map((c) => docInline(c.childNodes).replace(/\|/g, '\\|').replace(/\s+/g, ' ').trim()));
    const w = Math.max(0, ...cells.map((r) => r.length));
    if (!w) return;
    const row = (r) => `| ${r.concat(Array(w - r.length).fill('')).join(' | ')} |`;
    put({ kind: 'raw', md: [row(cells[0]), `|${' --- |'.repeat(w)}`].concat(cells.slice(1).map(row)).join('\n') });
    for (const img of Array.from(t.querySelectorAll?.('img') ?? [])) fig(img);
  };
  const list = (l, depth) => {
    let k = 0;
    for (const li of Array.from(l.children ?? [])) {
      if (tagOf(li) !== 'li') continue;
      k++;
      item(li, depth, tagOf(l) === 'ol' ? `${k}. ` : '- ');
    }
  };
  const item = (li, depth, marker) => {
    let parts = [];
    let first = true;
    const emit = () => {
      const md = parts.join('').trim();
      parts = [];
      if (md) { prose((first ? marker : '') + md, { depth }); first = false; }
    };
    for (const n of Array.from(li.childNodes ?? [])) {
      const t = n.nodeType === 1 ? tagOf(n) : '';
      if (t === 'ul' || t === 'ol') { emit(); list(n, depth + 1); continue; }
      const m = n.nodeType === 1 ? docMath(n) : null;
      if (t === 'pre' || t === 'table' || t === 'img' || (m && m.display)) {
        emit(); walk([n], depth); continue;
      }
      parts.push(docInline([n]));
    }
    emit();
  };
  let para = [];
  const flush = (depth) => {
    const md = para.join('');
    para = [];
    prose(md, { depth });
  };
  function walk(nodes, depth) {
    for (const n of Array.from(nodes ?? [])) {
      if (n.nodeType === 3) { para.push(docText(n.nodeValue ?? n.textContent)); continue; }
      if (n.nodeType !== 1) continue;
      const t = tagOf(n);
      const m = docMath(n);
      if (m) {
        if (m.display) { flush(depth); put({ kind: 'raw', md: mathMd(m) }); } else para.push(mathMd(m));
        continue;
      }
      if (DOC_SKIP.has(t) || n.getAttribute?.('aria-hidden') === 'true' || n.hasAttribute?.('hidden')) continue;
      if (!DOC_BLOCK.has(t)) {
        if (n.querySelector?.('img')) walk(n.childNodes, depth); else para.push(docInline([n]));
        continue;
      }
      flush(depth);
      if (/^h[1-6]$/.test(t)) prose(`${'#'.repeat(Number(t[1]))} ${docInline(n.childNodes)}`, { heading: true, depth });
      else if (t === 'figcaption' || t === 'caption') prose(docInline(n.childNodes), { cap: true, depth });
      else if (t === 'pre') {
        const c = n.querySelector?.('code');
        const lang = ((c && c.className) || n.className || '').match(/(?:language|lang)-([\w+-]+)/);
        put({ kind: 'raw', md: docFence(n.textContent, lang ? lang[1] : '') });
      } else if (t === 'table') table(n, depth);
      else if (t === 'ul' || t === 'ol') list(n, Math.max(1, depth + 1));
      else if (t === 'li') item(n, depth, '- ');
      else if (t === 'img') fig(n);
      else if (t !== 'hr') { walk(n.childNodes, depth); flush(depth); }
    }
  }
  const root = doc.body || doc.documentElement;
  if (root) walk([root], 0);
  flush(0);
  return out;
}

/**
 * Shared Markdown-to-units slicer used by notebook markdown cells (`pre='nb:'`, model mode) and
 * `.md` files (`pre='md:'`, document mode). Requires `markdownDom.blocks` (or pre-parsed `preBlocks`).
 */
export function mdUnits(s, dir, put, att = {}, pre = 'md:', docMode = false, preBlocks = null, firstOnly = false, { markdownDom = null } = {}) {
  const srcOf = (x) => (Array.isArray(x) ? x.join('') : String(x == null ? '' : x));
  const list = preBlocks || (typeof markdownDom?.blocks === 'function'
    ? markdownDom.blocks(String(s || ''), docMode ? { doc: true } : undefined)
    : String(s || '').split(/\n\s*\n/).map((b) => b.trim()).filter(Boolean).map((src) => ({
      type: /^#{1,6}\s/.test(src) ? 'heading_open' : /^```/.test(src) ? 'fence' : 'paragraph_open',
      src,
    })));
  for (const b of list) {
    const src = String(b.src || '');
    const img = /^!\[([^\]]*)\]\(<?([^)\s>]+)>?(?:\s+"[^"]*")?\)$/.exec(src.trim());
    if (img) {
      if (firstOnly) continue;
      const ref = img[2];
      const a = /^attachment:(.+)$/.exec(ref);
      const bundle = a && att[safeDecode(a[1])];
      const mime = bundle && Object.keys(bundle).find((k) => /^image\//.test(k));
      if (mime) {
        put({ kind: 'fig', src: img[1] || a[1], data: `data:${mime};base64,${srcOf(bundle[mime]).replace(/\s/g, '')}` });
      } else if (/^data:image\//i.test(ref)) {
        put({ kind: 'fig', src: img[1] || DOC_UNIT_STRINGS.defaultImageLabel, data: ref });
      } else if (/^https?:\/\//i.test(ref)) {
        put({ kind: 'fig', src: img[1] || ref, url: ref });
      } else if (!/^[a-z]+:/i.test(ref)) {
        const p = docJoin(dir, safeDecode(ref));
        put(dir.startsWith('/')
          ? { kind: 'fig', src: img[1] || ref, url: `/api/file?abs=${encodeURIComponent(p)}` }
          : { kind: 'fig', src: img[1] || ref, path: p });
      }
      continue;
    }
    const heading = b.type === 'heading_open';
    const plain = src.replace(/[*_`#>[\]()\\-]/g, ' ');
    if (MD_PROSE.has(b.type) && docWorthy(plain, heading)) {
      const u = put({ kind: 'tex', text: src, md: src, ckey: pre + src });
      if (firstOnly && isTexTranslatable(u)) return;
    } else if (!firstOnly) {
      put({ kind: 'raw', md: src });
    }
  }
}

/** Extract Jupyter notebook (`.ipynb` nbformat 4) JSON into `tex` / `raw` / `fig` units. */
export function extractNotebook(nb, dir = '', { markdownDom = null, DOMParser: ParserCtor = globalThis.DOMParser ?? null } = {}) {
  const out = [];
  const put = (u, ci) => {
    u.page = 1; u.left = 0; u.top = 0; u.width = 100; u.height = 0; u.cell = ci;
    out.push(u);
    return u;
  };
  if (!nb || !Array.isArray(nb.cells)) return out;
  const md0 = nb.metadata || {};
  const lang = (md0.language_info && md0.language_info.name)
    || (md0.kernelspec && md0.kernelspec.language) || '';
  const src = (x) => (Array.isArray(x) ? x.join('') : String(x == null ? '' : x));
  const htmlUnits = (html, ci) => {
    for (const u of extractHtml(html, dir, 'html:', { DOMParser: ParserCtor })) {
      put(u.kind === 'tex' ? { kind: 'raw', md: u.md } : u, ci);
    }
  };
  nb.cells.forEach((c, ci) => {
    if (!c || typeof c !== 'object') return;
    const s = src(c.source);
    if (c.cell_type === 'markdown') {
      mdUnits(s, dir, (u) => put(u, ci), c.attachments || {}, 'nb:', false, null, false, { markdownDom });
    } else if (c.cell_type === 'code') {
      if (s.trim()) put({ kind: 'raw', md: docFence(s, lang) }, ci);
      for (const o of c.outputs || []) {
        const ot = o.output_type;
        if (ot === 'stream') {
          const lines = src(o.text).replace(ANSI_RE, '').split('\n');
          const t = lines.length > 200
            ? lines.slice(0, 200).join('\n') + DOC_UNIT_STRINGS.streamTruncated(lines.length)
            : lines.join('\n');
          if (t.trim()) put({ kind: 'raw', md: docFence(t, '') }, ci);
        } else if (ot === 'error') {
          const t = (o.traceback || []).join('\n').replace(ANSI_RE, '') || `${o.ename}: ${o.evalue}`;
          put({ kind: 'raw', md: docFence(t, '') }, ci);
        } else if (ot === 'display_data' || ot === 'execute_result') {
          const d = o.data || {};
          const html = d['text/html'] != null ? src(d['text/html']) : null;
          if (d['application/vnd.jupyter.widget-view+json'] || d['application/javascript']
              || Object.keys(d).some((k) => /plotly|bokeh|vega/i.test(k))
              || (html && /<script/i.test(html))) {
            put({ kind: 'raw', md: DOC_UNIT_STRINGS.interactiveOutput }, ci);
            continue;
          }
          const im = ['image/png', 'image/jpeg', 'image/gif'].find((k) => d[k]);
          if (im) {
            put({ kind: 'fig', src: DOC_UNIT_STRINGS.notebookOutputImage, data: `data:${im};base64,${src(d[im]).replace(/\s/g, '')}` }, ci);
          } else if (d['image/svg+xml']) {
            put({ kind: 'fig', src: DOC_UNIT_STRINGS.notebookOutputImage, data: `data:image/svg+xml;charset=utf-8,${encodeURIComponent(src(d['image/svg+xml']))}` }, ci);
          } else if (html != null) {
            htmlUnits(html, ci);
          } else if (d['text/markdown'] != null) {
            put({ kind: 'raw', md: src(d['text/markdown']) }, ci);
          } else if (d['text/latex'] != null) {
            put({ kind: 'raw', md: src(d['text/latex']).trim() }, ci);
          } else if (d['text/plain'] != null) {
            put({ kind: 'raw', md: docFence(src(d['text/plain']), '') }, ci);
          }
        }
      }
    } else if (c.cell_type === 'raw' && s.trim()) {
      put({ kind: 'raw', md: docFence(s, '') }, ci);
    }
  });
  return out;
}

/** Fast early-exit translatability probe for HTML / MHTML / ipynb documents. */
export function hasTranslatableDoc(kind, t, { dir = '', markdownDom = null, DOMParser: ParserCtor = globalThis.DOMParser ?? null } = {}) {
  try {
    if (kind === 'ipynb') {
      const nb = JSON.parse(String(t || ''));
      if (!nb || !Array.isArray(nb.cells)) return false;
      const srcOf = (x) => (Array.isArray(x) ? x.join('') : String(x == null ? '' : x));
      for (const c of nb.cells) {
        if (!c || c.cell_type !== 'markdown') continue;
        const s = srcOf(c.source);
        if (!s.trim()) continue;
        let hit = false;
        mdUnits(s, '', (u) => { if (isTexTranslatable(u)) hit = true; return u; }, c.attachments || {}, 'nb:', false, null, true, { markdownDom });
        if (hit) return true;
      }
      return false;
    }
    const d = parseInertHtml(t, { DOMParser: ParserCtor });
    const root = d.body || d.documentElement;
    if (!root) return false;
    const stack = [root];
    while (stack.length) {
      const n = stack.pop();
      if (!n || n.nodeType !== 1) continue;
      const tag = tagOf(n);
      if (DOC_SKIP.has(tag) || tag === 'pre' || tag === 'table' || tag === 'math'
          || n.getAttribute?.('aria-hidden') === 'true' || n.hasAttribute?.('hidden')
          || n.classList?.contains?.('katex') || n.classList?.contains?.('katex-display')) continue;
      if (/^h[1-6]$/.test(tag)) {
        if (!n.querySelector?.(DOC_PROBE_BAD)) {
          const txt = String(n.textContent || '').replace(/\s+/g, ' ').trim().replace(/[*_`#[\]()\\]/g, ' ');
          if (txt && docWorthy(txt, true)) return true;
        }
        continue;
      }
      if (tag === 'p' || tag === 'li' || tag === 'figcaption' || tag === 'caption' || tag === 'dt' || tag === 'dd') {
        if (!n.querySelector?.(DOC_PROBE_BAD)) {
          const txt = String(n.textContent || '').replace(/\s+/g, ' ').trim().replace(/[*_`#[\]()\\]/g, ' ');
          if (txt.length >= 12 && docWorthy(txt, false)) return true;
        }
        if (tag === 'li') {
          const ch = Array.from(n.children ?? []);
          for (let i = ch.length - 1; i >= 0; i--) {
            const ct = tagOf(ch[i]);
            if (ct === 'ul' || ct === 'ol') stack.push(ch[i]);
          }
          continue;
        }
      }
      const ch = Array.from(n.children ?? []);
      for (let i = ch.length - 1; i >= 0; i--) stack.push(ch[i]);
    }
    return extractHtml(d, dir, 'html:', { DOMParser: ParserCtor }).some(isTexTranslatable);
  } catch {
    return false;
  }
}

/** Build document units for an HTML, MHTML, or ipynb source string. */
export function docUnits(docKind, textSrc, dir = '', { markdownDom = null, DOMParser: ParserCtor = globalThis.DOMParser ?? null } = {}) {
  try {
    if (docKind === 'ipynb') return extractNotebook(JSON.parse(String(textSrc || '')), dir, { markdownDom, DOMParser: ParserCtor });
    return extractHtml(String(textSrc || ''), dir, 'html:', { DOMParser: ParserCtor });
  } catch {
    return [];
  }
}

/** Build a `unitSources.doc` adapter `{probe, build}` for HTML / MHTML / ipynb isolated documents. */
export function createDocUnitSource({ markdownDom = null, DOMParser: ParserCtor = globalThis.DOMParser ?? null } = {}) {
  const dirOf = (rel) => String(rel || '').replace(/\/?[^/]*$/, '');
  const kindOf = (artifact) => {
    if (artifact?.docKind) return artifact.docKind;
    const rel = String(artifact?.rel || artifact?.name || '');
    if (/\.ipynb$/i.test(rel)) return 'ipynb';
    if (/\.mhtml?$/i.test(rel)) return 'mhtml';
    return 'html';
  };
  return {
    probe(artifact) {
      const kind = kindOf(artifact);
      const ok = hasTranslatableDoc(kind, artifact?.text || '', { dir: dirOf(artifact?.rel), markdownDom, DOMParser: ParserCtor });
      return ok ? { ok: true }
        : { ok: false, reason: kind === 'ipynb' ? DOC_UNIT_STRINGS.nothingNotebook : DOC_UNIT_STRINGS.nothingDocument };
    },
    build(artifact) {
      return docUnits(kindOf(artifact), artifact?.text || '', dirOf(artifact?.rel), { markdownDom, DOMParser: ParserCtor });
    },
  };
}
