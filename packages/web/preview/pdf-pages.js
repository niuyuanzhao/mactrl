// PDF page view: one vector `<img src=/api/pagesvg>` per page inside .pdfpg/.pdfin frames,
// mounted only near the viewport, with pdf.js canvas fallback, fit-width zoom ladder and crop.
import { createCropState } from './pdf-crop.js';
import { documentQuery } from './source.js';
import { createTextLayerManager, wireBlankExtend } from './text-layer.js';

/** Discrete zoom ladder; index of 1 is "100% = fit width". */
export const PDF_ZOOM_STEPS = Object.freeze([0.5, 0.67, 0.8, 1, 1.25, 1.5, 2, 2.5, 3, 4, 6]);
const ZOOM_100 = PDF_ZOOM_STEPS.indexOf(1);
const PAGE_AHEAD = 1;
const PAGE_KEEP = 3;
const PAGE_IDLE_MS = 20000;
const TL_SCROLL_IDLE_MS = 120;
const RELAYOUT_DEBOUNCE_MS = 120;
const SELECTION_SETTLE_MS = 400;
let fallbackFingerprint = 0;

/** Whole-page vector URL bound to the document fingerprint and the loaded file version. */
export function pageSvgUrl(rel, page, fingerprint, ver = '') {
  return `/api/pagesvg?${documentQuery(rel)}&page=${page}&v=${encodeURIComponent(fingerprint)}`
    + `${ver ? `&ver=${encodeURIComponent(ver)}` : ''}`;
}

/**
 * Build a PDF page view for a parsed pdf.js document. Pages are built detached when `geometry`
 * (per-page {width,height} at scale 1) is known; otherwise `mount()` paints them progressively.
 */
export function createPdfPageView({
  vectorPages = true,
  document: doc,
  window: win = doc?.defaultView ?? globalThis.window ?? null,
  fetch: fetchImpl = globalThis.fetch,
  pdfLibrary,
  scrollBox,
  rel,
  pdfDoc,
  geometry = null,
  ver = '',
  anchorRatio = 0.35,
  onStale,
  onZoomChange,
  onPageReady = null,
  onCropBusy,
  notify,
  onWarning = (...args) => globalThis.console?.warn?.(...args),
} = {}) {
  if (!doc || !pdfDoc || !scrollBox) throw new TypeError('Expected document, pdf document and scroll box.');
  const container = doc.createElement('div');
  container.className = 'pv-pages';
  const crop = createCropState();
  const pageSeen = new Set();
  const pageBlobs = [];
  const fallbackBusy = new WeakSet();
  const offs = [];
  const fingerprint = pdfDoc.fingerprints?.[0] || `t${++fallbackFingerprint}`;
  let task = 1;
  let alive = true;
  let mounted = false;
  let stale = false;
  let suspended = false;
  let savedScroll = null;
  let pageObs = null;
  let pageIdle = 0;
  let tlScrollIdle = 0;
  let tlLastScrollAt = 0;
  let selTimer = 0;
  let resizeTimer = 0;
  let pdfFit = 0;
  let pdfFitW = 0;
  let zoomIdx = ZOOM_100;
  let pdfZoom = 1;

  const isCurrent = (t) => alive && t === task;
  const pages = () => Array.from(container.querySelectorAll('.pdfpg'));
  const textLayers = createTextLayerManager({
    window: win, pdfLibrary, getDoc: () => (alive ? pdfDoc : null), isCurrent, onWarning,
    isSuspended: () => suspended, getFurniture: () => crop.furniture,
  });

  function listen(target, type, fn, opts) {
    if (!target?.addEventListener) return;
    target.addEventListener(type, fn, opts);
    offs.push(() => target.removeEventListener(type, fn, opts));
  }

  function pageAvail() {
    return container.clientWidth > 0 ? container.clientWidth : 0;
  }

  function pageWidthPx(pg, avail) {
    const w0 = parseFloat(pg.dataset.w) || 0;
    if (!(w0 > 0)) return 0;
    const cw = w0 * crop.cropBox()[2];
    if (!(pdfFit > 0)) {
      if (!avail) return 0;
      pdfFit = avail / cw;
      pdfFitW = avail;
    }
    if (pdfZoom === 1 && avail && Math.abs(cw * pdfFit - avail) < 1) return avail;
    return cw * pdfFit * pdfZoom;
  }

  function applyScale(pg, avail) {
    const w = pageWidthPx(pg, avail);
    if (!(w > 0)) return;
    const [cx, cy, cw, ch] = crop.cropBox();
    const w0 = parseFloat(pg.dataset.w) || 1;
    const h0 = parseFloat(pg.dataset.h) || 1;
    const full = w / cw;
    pg.style.width = `${w}px`;
    pg.style.height = `${full * (h0 / w0) * ch}px`;
    const inn = pg.querySelector('.pdfin');
    if (inn) {
      inn.style.width = `${full}px`;
      inn.style.left = `${-cx * full}px`;
      inn.style.top = `${-cy * full * (h0 / w0)}px`;
    }
  }

  function markStale() {
    if (stale) return;
    stale = true;
    onStale?.();
  }

  async function pageFallback(pg) {
    const img = pg.querySelector('.pdfpage');
    const my = task;
    if (!img || !isCurrent(my) || fallbackBusy.has(img)) return;
    if (img.dataset.fb) { img.setAttribute('src', img.dataset.fb); return; }
    fallbackBusy.add(img);
    try {
      if (!stale && vectorPages && img.dataset.src?.startsWith('/api/pagesvg')) {
        const r = await fetchImpl(img.dataset.src, { method: 'GET', cache: 'no-store', credentials: 'same-origin' })
          .catch(() => null);
        if (!isCurrent(my)) return;
        if (r?.status === 409) markStale();
      }
      const page = await pdfDoc.getPage(parseInt(img.dataset.page, 10));
      if (!isCurrent(my)) return;
      const v1 = page.getViewport({ scale: 1 });
      const inn = pg.querySelector('.pdfin');
      const w = (inn && parseFloat(inn.style.width)) || pg.getBoundingClientRect().width || v1.width;
      const vp = page.getViewport({ scale: Math.min(win?.devicePixelRatio || 1, 2) * w / v1.width });
      const canvas = doc.createElement('canvas');
      canvas.width = Math.max(1, Math.round(vp.width));
      canvas.height = Math.max(1, Math.round(vp.height));
      const ctx = canvas.getContext('2d');
      ctx.fillStyle = '#fff';
      ctx.fillRect(0, 0, canvas.width, canvas.height);
      await page.render({ canvasContext: ctx, viewport: vp }).promise;
      const blob = await new Promise((resolve) => canvas.toBlob(resolve, 'image/png'));
      canvas.width = 0;
      canvas.height = 0;
      if (!isCurrent(my) || !blob) return;
      const url = (win?.URL ?? globalThis.URL).createObjectURL(blob);
      pageBlobs.push(url);
      img.dataset.fb = url;
      if (!suspended && (img.getAttribute('src') || pg.dataset.want === '1' || stale)) img.setAttribute('src', url);
    } catch (error) {
      onWarning('[pdf] page fallback failed:', error);
    } finally {
      fallbackBusy.delete(img);
    }
  }

  function pageImgOn(pg) {
    const img = pg.querySelector('.pdfpage');
    if (!img) return;
    pg.dataset.want = '1';
    if (img.getAttribute('src')) return;
    // Without the documents bundle there is no /api/pagesvg: render with pdf.js directly.
    if (stale || !vectorPages) {
      if (img.dataset.fb) img.setAttribute('src', img.dataset.fb);
      else void pageFallback(pg);
      return;
    }
    if (img.dataset.src) img.setAttribute('src', img.dataset.src);
  }

  function pageImgOff(pg) {
    delete pg.dataset.want;
    const img = pg.querySelector('.pdfpage');
    if (img?.getAttribute('src')) img.removeAttribute('src');
    textLayers.remove(pg);
  }

  function scheduleTextLayers(immediate) {
    clearTimeout(tlScrollIdle);
    tlScrollIdle = 0;
    if (suspended || !alive) return;
    const my = task;
    const buildVisible = () => {
      if (suspended || !isCurrent(my) || !pageSeen.size) return;
      const lo = Math.min(...pageSeen);
      const hi = Math.max(...pageSeen);
      for (const pg of pages()) {
        const n = parseInt(pg.dataset.n, 10);
        if (n >= lo - PAGE_AHEAD && n <= hi + PAGE_AHEAD && !pg.dataset.tl) void textLayers.build(pg, my);
      }
    };
    if (immediate) {
      buildVisible();
      return;
    }
    const scrolling = Date.now() - tlLastScrollAt < TL_SCROLL_IDLE_MS;
    tlScrollIdle = setTimeout(() => {
      tlScrollIdle = 0;
      buildVisible();
    }, scrolling ? TL_SCROLL_IDLE_MS : 16);
  }

  function pageWindow() {
    if (suspended || !alive) return;
    if (!pageSeen.size) {
      if (!pageIdle) {
        pageIdle = setTimeout(() => {
          pageIdle = 0;
          if (pageSeen.size) return;
          for (const pg of pages()) pageImgOff(pg);
        }, PAGE_IDLE_MS);
      }
      return;
    }
    clearTimeout(pageIdle);
    pageIdle = 0;
    const lo = Math.min(...pageSeen);
    const hi = Math.max(...pageSeen);
    for (const pg of pages()) {
      const n = parseInt(pg.dataset.n, 10);
      if (n >= lo - PAGE_AHEAD && n <= hi + PAGE_AHEAD) pageImgOn(pg);
      else if (n < lo - PAGE_KEEP || n > hi + PAGE_KEEP) pageImgOff(pg);
      if (n < lo - PAGE_AHEAD || n > hi + PAGE_AHEAD) textLayers.remove(pg);
    }
    scheduleTextLayers(false);
  }

  function buildPage(n, v1) {
    const img = doc.createElement('img');
    img.className = 'pdfpage';
    img.dataset.page = String(n);
    img.setAttribute('width', String(Math.round(v1.width)));
    img.setAttribute('height', String(Math.round(v1.height)));
    img.setAttribute('decoding', 'async');
    img.setAttribute('alt', '');
    img.dataset.src = pageSvgUrl(rel, n, fingerprint, ver);
    const pg = doc.createElement('div');
    pg.className = 'pdfpg';
    pg.dataset.w = String(v1.width);
    pg.dataset.h = String(v1.height);
    pg.dataset.n = String(n);
    img.addEventListener('error', () => {
      const src = img.getAttribute('src');
      if (src && src !== img.dataset.fb) void pageFallback(pg);
    });
    img.addEventListener('load', () => onPageReady?.(n));
    const inn = doc.createElement('div');
    inn.className = 'pdfin';
    inn.appendChild(img);
    pg.appendChild(inn);
    return pg;
  }

  function relayout(refit) {
    const all = pages();
    if (!all.length) return;
    if (refit) pdfFit = 0;
    const avail = pageAvail();
    for (const pg of all) applyScale(pg, avail);
    let widest = 0;
    for (const pg of all) widest = Math.max(widest, parseFloat(pg.style.width) || 0);
    if (avail) container.classList.toggle('nopan', widest <= avail + 0.5);
    let rebuild = false;
    for (const pg of all) {
      if (!pg.querySelector('.textLayer') || textLayers.rescale(pg)) continue;
      textLayers.forceRemove(pg);
      rebuild = true;
    }
    if (rebuild) scheduleTextLayers(true);
  }

  function pageAtAnchor(box = scrollBox) {
    if (!box) return null;
    const y = box.getBoundingClientRect().top + box.clientHeight * anchorRatio;
    const vis = (c) => c.closest?.('.pdfpg') || c;
    const pick = (list) => {
      let best = null;
      let bestRect = null;
      let bd = Infinity;
      for (const c of list) {
        const r = vis(c).getBoundingClientRect();
        const d = Math.abs(r.top + r.height / 2 - y);
        if (d < bd) { bd = d; best = c; bestRect = r; }
      }
      return best ? { best, bestRect } : null;
    };
    const result = (hit) => {
      const r = hit.bestRect;
      const relPos = r.height > 0 ? Math.min(1, Math.max(0, (y - r.top) / r.height)) : 0;
      return { page: parseInt(hit.best.dataset.page, 10), rel: relPos };
    };
    if (pageSeen.size) {
      const seen = pick([...pageSeen].map((n) => container.querySelector(`.pdfpage[data-page="${n}"]`)).filter(Boolean));
      if (seen && y >= seen.bestRect.top - 4 && y <= seen.bestRect.bottom + 4) return result(seen);
    }
    const list = Array.from(container.querySelectorAll('.pdfpage'));
    if (!list.length) return null;
    let lo = 0;
    let hi = list.length - 1;
    while (lo < hi) {
      const mid = (lo + hi) >> 1;
      if (vis(list[mid]).getBoundingClientRect().bottom < y) lo = mid + 1; else hi = mid;
    }
    const near = pick(list.slice(Math.max(0, lo - 1), Math.min(list.length, lo + 2)));
    return near ? result(near) : null;
  }

  function scrollToAnchor(at, box = scrollBox) {
    if (!box || !at || !Number.isFinite(at.page)) return false;
    const img = container.querySelector(`.pdfpage[data-page="${at.page}"]`);
    if (!img) return false;
    const r = (img.closest?.('.pdfpg') || img).getBoundingClientRect();
    if (!box.clientHeight || !(r.height > 0)) return false;
    box.scrollTop += (r.top + r.height * (at.rel || 0)) - (box.getBoundingClientRect().top + box.clientHeight * anchorRatio);
    return true;
  }

  function keepAnchor(change) {
    const at = pageAtAnchor();
    change();
    if (at) scrollToAnchor(at);
  }

  function zoomStep(dir) {
    const next = Math.min(PDF_ZOOM_STEPS.length - 1, Math.max(0, zoomIdx + (dir > 0 ? 1 : -1)));
    if (next === zoomIdx) return false;
    keepAnchor(() => {
      zoomIdx = next;
      pdfZoom = PDF_ZOOM_STEPS[zoomIdx];
      relayout(false);
    });
    onZoomChange?.(pdfZoom);
    return true;
  }

  async function toggleCrop() {
    const my = task;
    const changed = await crop.toggle({
      fetch: fetchImpl, rel, pages: pdfDoc.numPages, isCurrent: () => isCurrent(my), notify, onBusy: onCropBusy,
      onDetail: (why, detail) => globalThis.console?.info?.('[crop]', why, detail),
    });
    if (!changed || !isCurrent(my)) return false;
    keepAnchor(() => relayout(true));
    return true;
  }

  function observePage(pg) {
    pageObs?.observe(pg);
    if (!pageObs) pageImgOn(pg);
  }

  async function paintProgressively(my) {
    let avail = pageAvail();
    for (let n = 1; n <= pdfDoc.numPages; n++) {
      if (!isCurrent(my)) return;
      const v1 = (await pdfDoc.getPage(n)).getViewport({ scale: 1 });
      if (!isCurrent(my)) return;
      const pg = buildPage(n, v1);
      if (!avail) avail = pageAvail();
      applyScale(pg, avail);
      container.appendChild(pg);
      observePage(pg);
    }
    if (isCurrent(my) && Math.abs(pageAvail() - avail) >= 1) relayout(true);
  }

  function mount(parent) {
    if (mounted || !alive) return;
    mounted = true;
    parent.appendChild(container);
    const IO = win?.IntersectionObserver;
    if (typeof IO === 'function') {
      const my = task;
      pageObs = new IO((entries) => {
        if (!isCurrent(my)) return;
        for (const e of entries) {
          const n = parseInt(e.target.dataset.n, 10);
          if (e.isIntersecting) pageSeen.add(n); else pageSeen.delete(n);
        }
        pageWindow();
      });
    }
    listen(scrollBox, 'scroll', () => {
      tlLastScrollAt = Date.now();
      if (tlScrollIdle) scheduleTextLayers(false);
    }, { passive: true });
    listen(doc, 'selectionchange', () => {
      clearTimeout(selTimer);
      selTimer = setTimeout(pageWindow, SELECTION_SETTLE_MS);
    });
    if (typeof win?.ResizeObserver === 'function') {
      const ro = new win.ResizeObserver(() => {
        clearTimeout(resizeTimer);
        resizeTimer = setTimeout(() => { if (alive) relayout(true); }, RELAYOUT_DEBOUNCE_MS);
      });
      ro.observe(scrollBox);
      offs.push(() => ro.disconnect());
    }
    if (win?.requestAnimationFrame) {
      offs.push(wireBlankExtend({ document: doc, window: win, root: container, isActive: () => alive }));
    }
    if (geometry) {
      relayout(true);
      for (const pg of pages()) observePage(pg);
    } else {
      void paintProgressively(task).catch((error) => onWarning('[pdf] page layout failed:', error));
    }
  }

  function suspend() {
    if (suspended) return;
    suspended = true;
    clearTimeout(pageIdle);
    pageIdle = 0;
    clearTimeout(tlScrollIdle);
    tlScrollIdle = 0;
    savedScroll = scrollBox.scrollTop;
    scrollBox.style.overflowAnchor = 'none';
    for (const pg of pages()) {
      const img = pg.querySelector('.pdfpage');
      if (img?.getAttribute('src')) img.removeAttribute('src');
      textLayers.forceRemove(pg);
    }
    scrollBox.scrollTop = savedScroll;
  }

  function resume() {
    if (!suspended) return;
    suspended = false;
    if (savedScroll !== null) scrollBox.scrollTop = savedScroll;
    pageWindow();
    scheduleTextLayers(true);
    scrollBox.style.overflowAnchor = '';
    savedScroll = null;
  }

  function dispose() {
    if (!alive) return;
    alive = false;
    task++;
    pageObs?.disconnect();
    pageObs = null;
    for (const id of [pageIdle, tlScrollIdle, selTimer, resizeTimer]) clearTimeout(id);
    for (const off of offs.splice(0)) {
      try { off(); } catch { /* listener target already gone */ }
    }
    pageSeen.clear();
    for (const url of pageBlobs.splice(0)) (win?.URL ?? globalThis.URL).revokeObjectURL(url);
    try { Promise.resolve(pdfDoc.destroy?.()).catch(() => {}); } catch { /* worker already torn down */ }
    container.remove();
  }

  if (geometry) geometry.forEach((v1, i) => container.appendChild(buildPage(i + 1, v1)));

  return {
    container,
    get numPages() { return pdfDoc.numPages; },
    get zoom() { return pdfZoom; },
    get fitWidth() { return pdfFitW; },
    get cropActive() { return crop.crop; },
    get stale() { return stale; },
    get suspended() { return suspended; },
    mount,
    relayout,
    zoomStep,
    toggleCrop,
    markStale,
    suspend,
    resume,
    pageElements: pages,
    pageElement: (n) => container.querySelector(`.pdfpg[data-n="${n}"]`),
    textSpans: (n) => Array.from(container.querySelector(`.pdfpg[data-n="${n}"]`)?.querySelectorAll('.textLayer span') ?? []),
    pageAtAnchor,
    scrollToAnchor,
    dispose,
  };
}
