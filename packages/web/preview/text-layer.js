// PDF text layer: upstream TextLayerBuilder spans over each vector page, re-fitted to the PDF's
// real fonts and widths, furniture marked unselectable, and cross-page drag selection support.

const TL_PARAMS = Object.freeze({ includeMarkedContent: true, disableNormalization: true });
const DOCUMENT_POSITION_FOLLOWING = 4;
const GRAB_RADIUS = 60;
const spanBaseFont = new WeakMap();

const contentSpans = (layer) => Array.from(layer.querySelectorAll('span'))
  .filter((s) => !s.classList.contains('endOfContent'));
const textItems = (tc) => (tc?.items ?? []).filter((it) => it.str !== undefined && it.str !== '');
const nextTask = () => new Promise((resolve) => setTimeout(resolve, 0));

/**
 * Resize each text-layer span so its rendered width equals the PDF item width (font size, not scaleX).
 * Skips the whole page when spans and items do not pair up. Returns the number of spans adjusted.
 */
export function fitSpans(layer, tc, scale, { window: win = globalThis.window ?? null } = {}) {
  const spans = contentSpans(layer);
  const items = textItems(tc);
  if (!spans.length || items.length !== spans.length) return 0;
  const plan = [];
  for (let i = 0; i < spans.length; i++) {
    if (spans[i].textContent !== items[i].str) return 0;
    const want = (items[i].width || 0) * scale;
    if (want > 0) plan.push({ s: spans[i], want });
  }
  const computed = (s) => win?.getComputedStyle?.(s) ?? {};
  const baseFs = parseFloat(layer.style.getPropertyValue('--scale-factor')) || scale;
  for (const p of plan) {
    p.now = p.s.getBoundingClientRect().width;
    const rawFs = p.s.style.fontSize;
    if (rawFs && rawFs.includes('var(--scale-factor)*')) {
      const m = rawFs.match(/\*\s*([\d.]+)/);
      p.fs = m ? baseFs * parseFloat(m[1]) : (parseFloat(computed(p.s).fontSize) || 0);
    } else if (rawFs && rawFs.endsWith('px')) {
      p.fs = parseFloat(rawFs) || 0;
    } else {
      p.fs = parseFloat(computed(p.s).fontSize) || 0;
    }
    const tf = p.s.style.transform;
    if (!tf) {
      p.k0 = 1;
    } else {
      const sm = tf.match(/^scaleX\(\s*([+-]?[\d.eE]+)\s*\)$/);
      if (sm) {
        p.k0 = parseFloat(sm[1]);
      } else if (typeof win?.DOMMatrixReadOnly === 'function') {
        const m = new win.DOMMatrixReadOnly(computed(p.s).transform);
        p.k0 = (m.b === 0 && m.c === 0 && m.d === 1) ? m.a : null;
      } else {
        p.k0 = null;
      }
    }
  }
  let n = 0;
  for (const p of plan) {
    if (p.k0 === null || !(p.now > 0) || !(p.fs > 0)) continue;
    const f = (p.want * p.k0) / p.now;
    if (!(f > 0.5 && f < 2)) continue;
    p.s.style.fontSize = `${(p.fs * f).toFixed(3)}px`;
    if (scale > 0) spanBaseFont.set(p.s, (p.fs * f) / scale);
    p.s.style.transform = '';
    n++;
  }
  return n;
}

/** Switch paired spans to the PDF's own registered fonts (page.commonObjs loadedName). */
export function realFonts(layer, page, tc) {
  const spans = contentSpans(layer);
  if (!spans.length || !tc) return 0;
  const items = textItems(tc);
  if (items.length !== spans.length) return 0;
  const co = page.commonObjs;
  const plan = [];
  for (let i = 0; i < spans.length; i++) {
    if (spans[i].textContent !== items[i].str) return 0;
    const fn = items[i].fontName;
    let loaded = null;
    try { loaded = co?.has?.(fn) ? co.get(fn).loadedName : null; } catch { loaded = null; }
    if (!loaded) continue;
    plan.push({ s: spans[i], loaded, fam: tc.styles?.[fn]?.fontFamily || 'sans-serif' });
  }
  for (const p of plan) {
    p.s.style.fontFamily = `"${p.loaded}", ${p.fam}`;
    p.s.style.transform = '';
  }
  return plan.length;
}

/**
 * Mark spans whose position falls outside the body box [x, y, w, h] (fractions of the page) as
 * furniture: data-furn="1" and user-select:none. Returns the number of spans marked.
 */
export function markFurniture(layer, furn) {
  if (!layer || !furn) return 0;
  const [fx, fy, fw, fh] = furn;
  const pg = layer.closest?.('.pdfpg');
  const w0 = pg ? (parseFloat(pg.dataset.w) || 0) : 0;
  const h0 = pg ? (parseFloat(pg.dataset.h) || 0) : 0;
  const rotOk = (parseInt(layer.getAttribute('data-main-rotation') || '0', 10) % 360) === 0;
  const calcPxRe = /^calc\(var\(--scale-factor\)\s*\*\s*([+-]?[\d.]+)px\)$/;
  let box = null;
  const furniture = [];
  const spans = contentSpans(layer).filter((s) => !s.classList.contains('markedContent'));
  for (const s of spans) {
    const sl = s.style.left;
    const st = s.style.top;
    let lx = -1;
    let ty = -1;
    if (sl && st && sl.endsWith('%') && st.endsWith('%')) {
      lx = parseFloat(sl) / 100;
      ty = parseFloat(st) / 100;
    } else if (rotOk && sl && st && w0 > 0 && h0 > 0) {
      const ml = calcPxRe.exec(sl);
      const mt = calcPxRe.exec(st);
      if (ml && mt) {
        lx = parseFloat(ml[1]) / w0;
        ty = parseFloat(mt[1]) / h0;
      }
    }
    if (lx >= fx + 0.01 && lx <= fx + fw - 0.04 && ty >= fy + 0.01 && ty <= fy + fh - 0.02) continue;
    if (!box) {
      box = layer.getBoundingClientRect();
      if (!(box.width > 0 && box.height > 0)) return 0;
    }
    const r = s.getBoundingClientRect();
    const cx = (r.left + r.width / 2 - box.left) / box.width;
    const cy = (r.top + r.height / 2 - box.top) / box.height;
    if (!(cx >= fx && cx <= fx + fw && cy >= fy && cy <= fy + fh)) furniture.push(s);
  }
  for (const s of furniture) {
    s.dataset.furn = '1';
    s.style.userSelect = 'none';
    s.style.webkitUserSelect = 'none';
  }
  return furniture.length;
}

function offsetAtX(doc, node, x) {
  const len = (node.textContent || '').length;
  if (!len || typeof doc.createRange !== 'function') return 0;
  const r = doc.createRange();
  let lo = 0;
  let hi = len;
  while (lo < hi) {
    const mid = (lo + hi) >> 1;
    r.setStart(node, 0);
    r.setEnd(node, mid + 1);
    const rects = r.getClientRects();
    const right = rects.length ? rects[rects.length - 1].right : 0;
    if (right < x) lo = mid + 1; else hi = mid;
  }
  return lo;
}

/**
 * Resolve a viewport point to a text position {node, off} on the page under the finger
 * (or the page above when between pages): nearest line vertically, nearest character boundary by x.
 */
export function pointToTextPos(root, x, y, baseNode, { document: doc = root?.ownerDocument ?? null } = {}) {
  const pgs = Array.from(root?.querySelectorAll?.('.pdfpg') ?? []);
  if (!pgs.length) return null;
  let page = pgs.find((p) => { const r = p.getBoundingClientRect(); return y >= r.top && y <= r.bottom; });
  if (!page) {
    const above = pgs.filter((p) => p.getBoundingClientRect().bottom < y);
    page = above.length ? above[above.length - 1] : pgs[0];
  }
  const spans = Array.from(page.querySelectorAll('.textLayer span'))
    .filter((s) => s.dataset.furn === undefined && (s.textContent || '').trim());
  if (!spans.length) return null;
  const items = spans.map((s) => ({ s, r: s.getBoundingClientRect() }));
  let ref = null;
  let md = Infinity;
  for (const { r } of items) {
    const d = y < r.top ? r.top - y : (y > r.bottom ? y - r.bottom : 0);
    if (d < md) { md = d; ref = r; }
  }
  if (!ref) return null;
  const cy = (ref.top + ref.bottom) / 2;
  const tol = Math.max(2, ref.height * 0.6);
  const line = items.filter((it) => Math.abs((it.r.top + it.r.bottom) / 2 - cy) <= tol)
    .sort((a, b) => a.r.left - b.r.left);
  if (!line.length) return null;
  const hit = line.find((it) => x >= it.r.left && x <= it.r.right)?.s ?? null;
  if (!hit) {
    const first = line[0].s;
    const last = line[line.length - 1].s;
    const after = baseNode?.compareDocumentPosition
      ? Boolean(baseNode.compareDocumentPosition(last) & DOCUMENT_POSITION_FOLLOWING) : true;
    const node = (after ? last : first).firstChild || (after ? last : first);
    return { node, off: after ? (node.textContent || '').length : 0 };
  }
  const node = hit.firstChild || hit;
  return { node, off: offsetAtX(doc, node, x) };
}

/**
 * Drive drag selection across text-layer gaps and page boundaries: the grabbed handle moves,
 * the other end stays pinned. Returns a dispose function that removes every listener.
 */
export function wireBlankExtend({ document: doc, window: win, root, isActive = () => true } = {}) {
  const offs = [];
  const on = (type, fn) => {
    doc.addEventListener(type, fn, { passive: true });
    offs.push(() => doc.removeEventListener(type, fn, { passive: true }));
  };
  const inLayer = (el) => Boolean(el?.closest && root.contains(el) && el.closest('.textLayer span')
    && el.closest('.textLayer span').dataset.furn === undefined);
  let anchor = null;
  let held = null;
  let moveRaf = 0;
  let movePt = null;
  on('selectionchange', () => {
    if (held) return;
    const s = doc.getSelection?.();
    if (!s || !s.rangeCount || s.isCollapsed || !s.anchorNode) return;
    const el = s.anchorNode.nodeType === 3 ? s.anchorNode.parentElement : s.anchorNode;
    if (inLayer(el)) anchor = { node: s.anchorNode, off: s.anchorOffset };
  });
  const start = (e) => {
    held = null;
    const s = doc.getSelection?.();
    const p = e.touches ? e.touches[0] : e;
    if (!s || !s.rangeCount || s.isCollapsed || !p) { anchor = null; return; }
    const r = s.getRangeAt(0);
    const rects = r.getClientRects();
    if (!rects.length) { anchor = null; return; }
    const a = rects[0];
    const b = rects[rects.length - 1];
    const dS = Math.hypot(p.clientX - a.left, p.clientY - (a.top + a.bottom) / 2);
    const dE = Math.hypot(p.clientX - b.right, p.clientY - (b.top + b.bottom) / 2);
    if (Math.min(dS, dE) > GRAB_RADIUS) { anchor = null; return; }
    held = dS < dE ? { node: r.endContainer, off: r.endOffset } : { node: r.startContainer, off: r.startOffset };
  };
  const end = () => { held = null; };
  const runMove = () => {
    moveRaf = 0;
    const pt = movePt;
    movePt = null;
    if (!pt || !isActive()) return;
    const sel = doc.getSelection?.();
    const base = held || anchor;
    if (!sel || !base?.node?.isConnected) return;
    const hit = doc.elementFromPoint?.(pt.x, pt.y);
    const baseEl = base.node.nodeType === 3 ? base.node.parentElement : base.node;
    const basePg = baseEl?.closest?.('.pdfpg') ?? null;
    const hitPg = hit?.closest ? hit.closest('.pdfpg') : null;
    if (inLayer(hit) && hitPg && hitPg === basePg) return;
    const tgt = pointToTextPos(root, pt.x, pt.y, base.node, { document: doc });
    if (!tgt?.node) return;
    try { sel.setBaseAndExtent(base.node, base.off, tgt.node, tgt.off); } catch { /* engine keeps its own selection */ }
  };
  const onMove = (e) => {
    if (!isActive()) return;
    const p = e.touches ? e.touches[0] : e;
    if (!p) return;
    movePt = { x: p.clientX, y: p.clientY };
    if (!moveRaf) moveRaf = win.requestAnimationFrame(runMove);
  };
  on('touchstart', start);
  on('pointerdown', start);
  for (const type of ['touchend', 'touchcancel', 'pointerup', 'pointercancel']) on(type, end);
  on('touchmove', onMove);
  on('pointermove', (e) => { if (e.pointerType === 'touch' || e.buttons) onMove(e); });
  return () => {
    for (const off of offs.splice(0)) off();
    if (moveRaf) win.cancelAnimationFrame?.(moveRaf);
  };
}

/**
 * Text-layer lifecycle for one PDF view: lazy build per page (upstream TextLayerBuilder from
 * pdf_viewer.mjs), real fonts, width fit, furniture marking, rescale on zoom, and teardown.
 */
export function createTextLayerManager({
  window: win = globalThis.window ?? null,
  pdfLibrary,
  getDoc,
  isCurrent,
  isSuspended = () => false,
  getFurniture = () => null,
  onWarning = (...args) => globalThis.console?.warn?.(...args),
} = {}) {
  const builders = new WeakMap();
  const pageCache = new WeakMap();
  let lock = Promise.resolve();

  function acquire() {
    let release;
    const wait = lock;
    lock = new Promise((resolve) => { release = resolve; });
    return wait.then(() => release);
  }

  function cancelBuilder(pg) {
    const builder = builders.get(pg);
    if (!builder) return;
    try { builder.cancel(); } catch { /* builder already finished */ }
    builders.delete(pg);
  }

  function drop(pg, { keepSelected }) {
    const tl = pg.querySelector('.textLayer');
    if (!tl) {
      if (!keepSelected) {
        cancelBuilder(pg);
        delete pg.dataset.tl;
      }
      return false;
    }
    if (keepSelected) {
      const sel = win?.getSelection?.();
      if (sel && sel.rangeCount && sel.containsNode?.(pg, true)) return false;
    }
    cancelBuilder(pg);
    tl.remove();
    delete pg.dataset.tl;
    return true;
  }

  async function build(pg, task) {
    const doc = getDoc();
    if (isSuspended() || !pg || pg.dataset.tl || !isCurrent(task) || !doc) return;
    pg.dataset.tl = '1';
    const img = pg.querySelector('.pdfpage');
    if (!img) { delete pg.dataset.tl; return; }
    const stale = () => isSuspended() || !isCurrent(task) || !pg.isConnected;
    try {
      const viewer = await pdfLibrary.loadViewer();
      const Builder = viewer?.TextLayerBuilder;
      if (!Builder || stale()) { delete pg.dataset.tl; return; }
      const page = await doc.getPage(parseInt(img.dataset.page, 10));
      if (stale()) { delete pg.dataset.tl; return; }
      const host = pg.querySelector('.pdfin') || pg;
      const v1 = page.getViewport({ scale: 1 });
      const hostW = parseFloat(host.style.width);
      const scale = (hostW > 0 ? hostW : img.getBoundingClientRect().width) / v1.width;
      if (!(scale > 0)) { delete pg.dataset.tl; return; }
      host.style.setProperty('--scale-factor', scale);
      const builder = new Builder({ pdfPage: page, onAppend: (div) => { if (!stale()) host.appendChild(div); } });
      builders.set(pg, builder);
      await builder.render(page.getViewport({ scale }));
      if (stale()) {
        cancelBuilder(pg);
        pg.querySelector('.textLayer')?.remove();
        delete pg.dataset.tl;
        return;
      }
      let cached = pageCache.get(page);
      if (!cached || cached.task !== task) {
        cached = { task, tc: await page.getTextContent(TL_PARAMS), ops: false };
        pageCache.set(page, cached);
      }
      if (stale()) { delete pg.dataset.tl; return; }
      if (!cached.ops) {
        await page.getOperatorList();
        cached.ops = true;
      }
      if (stale()) { delete pg.dataset.tl; return; }
      const release = await acquire();
      try {
        if (stale() || !builder.div.isConnected) return;
        realFonts(builder.div, page, cached.tc);
        await nextTask();
        if (isCurrent(task)) fitSpans(builder.div, cached.tc, scale, { window: win });
        const furn = getFurniture();
        if (isCurrent(task) && furn) {
          await nextTask();
          if (isCurrent(task) && builder.div.isConnected) {
            markFurniture(builder.div, furn);
            builder.div.dataset.furnDone = '1';
          }
        }
        if (isCurrent(task) && builder.div.isConnected) pg.dataset.tl = 'ready';
        await nextTask();
      } finally {
        release();
      }
    } catch (error) {
      delete pg.dataset.tl;
      onWarning('[textlayer] build failed:', error);
    }
  }

  function rescale(pg) {
    if (pg.dataset.tl !== 'ready') return false;
    const tl = pg.querySelector('.textLayer');
    const host = pg.querySelector('.pdfin') || pg;
    const w0 = parseFloat(pg.dataset.w) || 0;
    const full = parseFloat(host.style.width) || 0;
    if (!tl || !(w0 > 0) || !(full > 0)) return false;
    const scale = full / w0;
    host.style.setProperty('--scale-factor', scale);
    for (const s of tl.querySelectorAll('span')) {
      const base = spanBaseFont.get(s);
      if (base > 0) s.style.fontSize = `${(base * scale).toFixed(3)}px`;
    }
    const furn = getFurniture();
    if (furn && tl.dataset.furnDone !== '1') {
      markFurniture(tl, furn);
      tl.dataset.furnDone = '1';
    }
    return true;
  }

  return {
    build,
    rescale,
    remove: (pg) => drop(pg, { keepSelected: true }),
    forceRemove: (pg) => drop(pg, { keepSelected: false }),
  };
}
