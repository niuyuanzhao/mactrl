// Pure figure geometry helpers, asset reconciliation against stage-1 Markdown, SVG sanitization
// to fresh SVG DOM nodes (via shared/render.js sanitizeSvgMarkup), and the fullscreen pan/zoom
// figure viewer (#tpfig). Shared by figures.js and tests without coupling to PDF/network state.
import { sanitizeSvgMarkup } from '../shared/render.js';

export const FIGURE_STRINGS = Object.freeze({
  zoomCloseTitle: '关闭',
  zoomCloseGlyph: '✕',
  zoomHint: '双指 / 滚轮缩放 · 拖动平移 · 双击复位',
  figUnreadable: (src) => `无法获取图片：${src}`,
  figTooLarge: (src, mb) => `${src} · ${mb}MB · 查看`,
});

export const FIGURE_LIMITS = Object.freeze({
  baseWidth: 850,
  shotWidth: 1700,
  renderConcurrency: 2,
  nearPages: 4,
  vecMinArea: 0.002,
  revecScale: 3,
  partMinHeight: 4,
  figMaxBytes: 4 * 1024 * 1024,
  figPdfWidth: 900,
  figNearMargin: '100% 0px',
  figFarMargin: '300% 0px',
  figIdleMs: 20000,
  retryDelayMs: 3000,
  watchdogMs: 1200,
});

const RECON_TOK = /\d+\.\d+|[A-Za-z]{3,}/g;
const SVG_NS = 'http://www.w3.org/2000/svg';
const XLINK_NS = 'http://www.w3.org/1999/xlink';
const svgParsers = new WeakMap();

const hayCache = { str: null, set: null };

function hayTokSet(hay) {
  if (!hay) return null;
  if (hayCache.str === hay) return hayCache.set;
  const s = new Set(String(hay).match(RECON_TOK) || []);
  hayCache.str = hay;
  hayCache.set = s;
  return s;
}

/**
 * Collect stage-1 Markdown table lines and `$$...$$` display-math blocks from `units` (optionally
 * filtered to `pageNo`) as the reconciliation haystack for asset band filtering.
 */
export function structuredHay(units, pageNo = null) {
  const parts = [];
  for (const u of units ?? []) {
    if (u.kind !== 'page' || !u.en) continue;
    if (pageNo != null && u.page !== pageNo) continue;
    const en = String(u.en).replace(/\$\\pm\$/g, '±').replace(/\\pm/g, '±');
    for (const l of en.split('\n')) {
      if (l.trim().startsWith('|')) parts.push(l);
    }
    const mm = en.match(/\$\$[\s\S]*?\$\$/g);
    if (mm) parts.push(...mm);
  }
  return parts.join(' ');
}

/** Whether >=85% of an asset band's distinctive tokens (>=8 tokens) appear in `hay` (already transcribed). */
export function assetTranscribed(u, hay) {
  if (!hay || !u?.bandText) return false;
  const toks = (String(u.bandText).replace(/\$\\pm\$/g, '±').match(RECON_TOK) || [])
    .filter((t) => t.length >= 3);
  if (toks.length < 8) return false;
  const set = hayTokSet(hay);
  let hit = 0;
  for (const t of toks) if ((set && set.has(t)) || hay.includes(t)) hit++;
  return hit / toks.length >= 0.85;
}

/**
 * When a band merges a transcribed table with an adjacent figure, peel transcribed rows from the
 * top or bottom and return the largest untranscribed slice `{top, height, rows, text}` (>=4% page
 * height), or null when the entire band was transcribed.
 */
export function untranscribedPart(u, hay) {
  const rows = u?.bandRows;
  if (!hay || !Array.isArray(rows) || rows.length < 2) return null;
  const bot = u.top + u.height;
  const join = (a) => a.map((r) => r.s).join(' ').slice(0, 4000);
  const R = rows.length;
  const set = hayTokSet(hay);
  const prefTok = new Int32Array(R + 1);
  const prefHit = new Int32Array(R + 1);
  const prefLen = new Int32Array(R + 1);
  for (let i = 0; i < R; i++) {
    const rs = String(rows[i].s || '');
    const toks = (rs.replace(/\$\\pm\$/g, '±').match(RECON_TOK) || []).filter((t) => t.length >= 3);
    let h = 0;
    for (let k = 0; k < toks.length; k++) {
      const tok = toks[k];
      if ((set && set.has(tok)) || hay.includes(tok)) h++;
    }
    prefTok[i + 1] = prefTok[i] + toks.length;
    prefHit[i + 1] = prefHit[i] + h;
    prefLen[i + 1] = prefLen[i] + rs.length + (i > 0 ? 1 : 0);
  }
  const rangeTranscribed = (a, b) => {
    const spanLen = prefLen[b] - prefLen[a] - (a > 0 ? 1 : 0);
    if (spanLen > 4000) return assetTranscribed({ bandText: join(rows.slice(a, b)) }, hay);
    const tot = prefTok[b] - prefTok[a];
    if (tot < 8) return false;
    return (prefHit[b] - prefHit[a]) / tot >= 0.85;
  };
  for (let i = 1; i < R; i++) {
    const cut = (rows[i - 1].t + rows[i].t) / 2;
    if (bot - cut < FIGURE_LIMITS.partMinHeight) break;
    if (!rangeTranscribed(i, R)) {
      const rest = rows.slice(i);
      return { top: cut, height: bot - cut, rows: rest, text: join(rest) };
    }
  }
  for (let i = R - 1; i > 0; i--) {
    const cut = (rows[i - 1].t + rows[i].t) / 2;
    if (cut - u.top < FIGURE_LIMITS.partMinHeight) break;
    if (!rangeTranscribed(0, i)) {
      const rest = rows.slice(0, i);
      return { top: u.top, height: cut - u.top, rows: rest, text: join(rest) };
    }
  }
  return null;
}

/**
 * Measure the ink bounding box of asset unit `u` on the text-free base canvas. Returns percentage
 * `{left, top, width, height}` clamped inside `u`, or null when the region is pure whitespace or
 * decorative horizontal rules only.
 */
export function measureInkBox(base, u) {
  if (!base || !base.width || !base.height) return null;
  const W = base.width;
  const H = base.height;
  const sx = Math.max(0, Math.min(W - 1, Math.round((W * u.left) / 100)));
  const sy = Math.max(0, Math.min(H - 1, Math.round((H * u.top) / 100)));
  const sw = Math.max(1, Math.min(W - sx, Math.round((W * u.width) / 100)));
  const sh = Math.max(1, Math.min(H - sy, Math.round((H * u.height) / 100)));
  let d;
  try {
    d = base.getContext('2d', { willReadFrequently: true }).getImageData(sx, sy, sw, sh);
  } catch {
    return { left: u.left, top: u.top, width: u.width, height: u.height };
  }
  const { data, width: w, height: h } = d;
  const rowMinX = new Int32Array(h);
  const rowMaxX = new Int32Array(h);
  rowMinX.fill(w);
  rowMaxX.fill(-1);
  let anyInk = false;
  for (let y = 0; y < h; y++) {
    let rx0 = w;
    let rx1 = -1;
    const rowOff = y * w * 4;
    for (let x = 0; x < w; x++) {
      const i = rowOff + x * 4;
      if (data[i + 3] > 16 && (data[i] < 235 || data[i + 1] < 235 || data[i + 2] < 235)) {
        if (x < rx0) rx0 = x;
        if (x > rx1) rx1 = x;
      }
    }
    if (rx1 >= 0) {
      rowMinX[y] = rx0;
      rowMaxX[y] = rx1;
      anyInk = true;
    }
  }
  if (!anyInk) return null;

  const GAP = Math.max(4, Math.round(H * 0.012));
  const segs = [];
  let cur = null;
  let gap = 0;
  for (let y = 0; y < h; y++) {
    if (rowMaxX[y] >= 0) {
      if (cur) cur[1] = y;
      else cur = [y, y];
      gap = 0;
    } else if (cur && ++gap > GAP) {
      segs.push(cur);
      cur = null;
    }
  }
  if (cur) segs.push(cur);
  const RULE = Math.max(2, Math.round(H * 0.012));
  const keep = segs.filter((s) => s[1] - s[0] + 1 > RULE);
  if (!keep.length) return null;
  const y0Raw = keep[0][0];
  const y1Raw = keep[keep.length - 1][1];
  let x0Raw = w;
  let x1Raw = -1;
  for (let y = y0Raw; y <= y1Raw; y++) {
    if (rowMaxX[y] >= 0) {
      if (rowMinX[y] < x0Raw) x0Raw = rowMinX[y];
      if (rowMaxX[y] > x1Raw) x1Raw = rowMaxX[y];
    }
  }
  if (x1Raw < 0) return null;

  const pad = Math.round(W * 0.004);
  const x0 = Math.max(0, x0Raw - pad);
  const y0 = Math.max(0, y0Raw - pad);
  const x1 = Math.min(w - 1, x1Raw + pad);
  const y1 = Math.min(h - 1, y1Raw + pad);
  return {
    left: ((sx + x0) / W) * 100,
    top: ((sy + y0) / H) * 100,
    width: ((x1 - x0 + 1) / W) * 100,
    height: ((y1 - y0 + 1) / H) * 100,
  };
}

function buildSvgDomFromSanitized(cleanSvg, doc, ParserCtor) {
  if (!/^<svg(?=[\s/>])/.test(cleanSvg)) return null;
  if (typeof ParserCtor === 'function') {
    let parsed = null;
    try {
      let parser = svgParsers.get(ParserCtor);
      if (!parser) {
        parser = new ParserCtor();
        svgParsers.set(ParserCtor, parser);
      }
      parsed = parser.parseFromString(cleanSvg, 'image/svg+xml');
    } catch {
      parsed = null;
    }
    const root = parsed?.documentElement ?? null;
    if (root && String(root.localName ?? root.nodeName ?? '').toLowerCase() === 'svg'
        && !parsed.querySelector?.('parsererror')) {
      return typeof doc.importNode === 'function' ? doc.importNode(root, true) : root;
    }
  }
  // Minimal XML tree builder for Node test environments without a global DOMParser: input has
  // already been strictly normalized & allowlisted by sanitizeSvgMarkup.
  const createEl = (tag) => (typeof doc.createElementNS === 'function'
    ? doc.createElementNS(SVG_NS, tag) : doc.createElement(tag));
  const tagRe = /<\/([A-Za-z][A-Za-z0-9:-]*)>|<([A-Za-z][A-Za-z0-9:-]*)((?:\s+[^<>]*?)?)(\/?)>|([^<]+)/g;
  const attrRe = /([A-Za-z][A-Za-z0-9:_-]*)\s*=\s*"([^"]*)"/g;
  const decodeEnt = (s) => s.replace(/&quot;/g, '"').replace(/&lt;/g, '<').replace(/&gt;/g, '>').replace(/&amp;/g, '&');
  const stack = [];
  let root = null;
  let m;
  while ((m = tagRe.exec(cleanSvg)) !== null) {
    if (m[1]) {
      if (stack.length) stack.pop();
    } else if (m[2]) {
      const node = createEl(m[2]);
      attrRe.lastIndex = 0;
      let am;
      while ((am = attrRe.exec(m[3] || '')) !== null) {
        const val = decodeEnt(am[2]);
        if (am[1] === 'xlink:href' && typeof node.setAttributeNS === 'function') {
          node.setAttributeNS(XLINK_NS, 'xlink:href', val);
        } else {
          node.setAttribute(am[1], val);
        }
      }
      if (!root) root = node;
      else if (stack.length) stack[stack.length - 1].appendChild(node);
      if (!m[4]) stack.push(node);
    } else if (m[5] && stack.length) {
      stack[stack.length - 1].appendChild(doc.createTextNode(decodeEnt(m[5])));
    }
  }
  return root;
}

/**
 * Build a fresh SVG node with explicit viewBox sizing and `.tp-asset` styling.
 * Set `sanitized` only when replaying `clean` from a prior successful call.
 * Returns `{svg, clean}` or null when the SVG is rejected.
 */
export function buildVectorSvgNode(rawText, {
  document: doc, DOMParser: ParserCtor = doc?.defaultView?.DOMParser ?? globalThis.DOMParser ?? null,
  sanitized = false,
} = {}) {
  if (typeof rawText !== 'string' || !doc) return null;
  let clean = rawText;
  if (sanitized === true) {
    if (!rawText.startsWith('<svg')) return null;
  } else {
    if (!rawText.includes('<svg')) return null;
    try {
      clean = sanitizeSvgMarkup(rawText, { document: doc });
    } catch {
      return null;
    }
  }
  const svg = buildSvgDomFromSanitized(clean, doc, ParserCtor);
  if (!svg) return null;
  const vb = String(svg.getAttribute?.('viewBox') || '').split(/[\s,]+/).map(Number);
  if (vb.length === 4 && vb[2] > 0 && vb[3] > 0) {
    svg.setAttribute('width', String(vb[2]));
    svg.setAttribute('height', String(vb[3]));
  }
  svg.setAttribute('class', 'tp-asset');
  if (svg.style) {
    svg.style.width = '100%';
    svg.style.height = 'auto';
    svg.style.maxWidth = '100%';
    svg.style.display = 'block';
  }
  return { svg, clean };
}

function fitFigureRect(node, W, H) {
  let w = 0;
  let h = 0;
  if (String(node.tagName || '').toLowerCase() === 'svg') {
    const vb = String(node.getAttribute?.('viewBox') || '').split(/[\s,]+/).map(Number);
    if (vb.length === 4 && vb[2] > 0 && vb[3] > 0) { w = vb[2]; h = vb[3]; }
  }
  if (!w) { w = node.width || node.naturalWidth || 0; h = node.height || node.naturalHeight || 0; }
  if (!w || !h) { w = 4; h = 3; }
  const k = Math.min((W * 0.94) / w, (H * 0.9) / h);
  return { w: Math.max(1, w * k), h: Math.max(1, h * k) };
}

/** Clone a figure node for zoom/mirroring: copies `<canvas>` pixels via drawImage, clones SVG/img nodes. */
export function cloneFigureNode(src, doc) {
  if (!src) return null;
  if (String(src.tagName || '').toLowerCase() === 'canvas' && src.width) {
    const c = doc.createElement('canvas');
    c.width = src.width;
    c.height = src.height;
    try {
      c.getContext('2d').drawImage(src, 0, 0);
      return c;
    } catch {
      return typeof src.cloneNode === 'function' ? src.cloneNode(true) : c;
    }
  }
  return typeof src.cloneNode === 'function' ? src.cloneNode(true) : src;
}

/**
 * Open the fullscreen pan/zoom figure viewer overlay (`#tpfig`) for `src` (SVG, canvas, or img).
 * Zooms by layout `width`/`height` (never `transform: scale()`), pans with `transform: translate`.
 * Returns a `close()` handle.
 */
export function openFigureViewer(src, { document: doc, onClose = null } = {}) {
  if (!src || !doc?.body) return () => {};
  const S = FIGURE_STRINGS;
  const ov = doc.createElement('div');
  ov.id = 'tpfig';
  const wrap = doc.createElement('div');
  wrap.className = 'fw';
  const node = cloneFigureNode(src, doc);
  node.removeAttribute?.('class');
  if (node.style) {
    node.style.width = '';
    node.style.height = '';
    node.style.maxWidth = 'none';
  }
  wrap.appendChild(node);
  const bx = doc.createElement('button');
  bx.type = 'button';
  bx.className = 'fx';
  bx.textContent = S.zoomCloseGlyph;
  bx.title = S.zoomCloseTitle;
  const hint = doc.createElement('div');
  hint.className = 'fh';
  hint.textContent = S.zoomHint;
  ov.append(bx, wrap, hint);
  doc.body.appendChild(ov);

  const W = ov.clientWidth || 800;
  const H = ov.clientHeight || 600;
  const fit = fitFigureRect(node, W, H);
  let s = 1;
  let tx = (W - fit.w) / 2;
  let ty = (H - fit.h) / 2;
  const apply = () => {
    if (wrap.style) wrap.style.transform = `translate(${tx}px,${ty}px)`;
    if (node.style) {
      node.style.width = `${fit.w * s}px`;
      node.style.height = `${fit.h * s}px`;
    }
  };
  apply();

  const zoomAt = (cx, cy, f) => {
    const ns = Math.min(24, Math.max(0.2, s * f));
    const k = ns / s;
    tx = cx - (cx - tx) * k;
    ty = cy - (cy - ty) * k;
    s = ns;
    apply();
  };

  const pts = new Map();
  let last = null;
  ov.addEventListener('wheel', (e) => {
    e.preventDefault?.();
    zoomAt(e.clientX ?? W / 2, e.clientY ?? H / 2, Math.exp(-(e.deltaY ?? 0) * 0.0022));
  }, { passive: false });
  ov.addEventListener('pointerdown', (e) => {
    if (e.target === bx) return;
    pts.set(e.pointerId ?? 0, { x: e.clientX ?? 0, y: e.clientY ?? 0 });
    try { ov.setPointerCapture?.(e.pointerId); } catch { /* pointer capture optional */ }
    last = null;
  });
  ov.addEventListener('pointermove', (e) => {
    const id = e.pointerId ?? 0;
    if (!pts.has(id)) return;
    const prev = pts.get(id);
    pts.set(id, { x: e.clientX ?? 0, y: e.clientY ?? 0 });
    const all = [...pts.values()];
    if (all.length === 1) {
      tx += (e.clientX ?? 0) - prev.x;
      ty += (e.clientY ?? 0) - prev.y;
      apply();
    } else if (all.length >= 2) {
      const [a, b] = all;
      const cx = (a.x + b.x) / 2;
      const cy = (a.y + b.y) / 2;
      const d = Math.hypot(a.x - b.x, a.y - b.y);
      if (last && last.d > 0) {
        tx += cx - last.cx;
        ty += cy - last.cy;
        zoomAt(cx, cy, d / last.d);
      }
      last = { cx, cy, d };
    }
  });
  const onUp = (e) => {
    pts.delete(e.pointerId ?? 0);
    if (pts.size < 2) last = null;
  };
  ov.addEventListener('pointerup', onUp);
  ov.addEventListener('pointercancel', onUp);
  ov.addEventListener('dblclick', (e) => {
    e.preventDefault?.();
    if (s > 1.05) { s = 1; tx = (W - fit.w) / 2; ty = (H - fit.h) / 2; apply(); }
    else zoomAt(e.clientX ?? W / 2, e.clientY ?? H / 2, 2.5);
  });

  let closed = false;
  function onKey(e) {
    if (e.key === 'Escape') { e.preventDefault?.(); close(); }
  }
  function close() {
    if (closed) return;
    closed = true;
    doc.removeEventListener?.('keydown', onKey, true);
    ov.remove?.();
    onClose?.();
  }
  doc.addEventListener?.('keydown', onKey, true);
  bx.addEventListener('click', close);
  ov.addEventListener('click', (e) => {
    if (e.target === ov || e.target === hint) close();
  });
  return close;
}
