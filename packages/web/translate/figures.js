// PDF figure lifecycle controller: text-free base + high-res shot rendering, `cropInto`,
// `/api/figvec` vector upgrade/retry/logging, viewport parking/unparking, stage-3 scanned-page
// geometry (`askFigures`/`placeFigures`), asset reconciliation (`fillAssets`), and lazy
// `\includegraphics`/HTML/Markdown figure boxes (`renderFigure`, `renderFigPdf`, `renderFigImg`).
import { TRANSLATE_TARGET } from './cache.js';
import { overlapsY } from './figbox.js';
import {
  FIGURE_LIMITS, FIGURE_STRINGS, assetTranscribed, buildVectorSvgNode, cloneFigureNode,
  measureInkBox, openFigureViewer, structuredHay, untranscribedPart,
} from './figure-render.js';

export {
  FIGURE_LIMITS, FIGURE_STRINGS, assetTranscribed, buildVectorSvgNode, cloneFigureNode,
  measureInkBox, openFigureViewer, structuredHay, untranscribedPart,
};

const FIGVEC_PATH = '/api/figvec';
const TRANSLATE_PATH = '/api/translate';

/**
 * Create the figure controller wired into `mountTranslateView` via `hooks`.
 * Handles PDF asset cropping, vector folding, viewport parking, zoom viewer delegation,
 * scanned-page figure placement, and lazy `fig` boxes.
 */
export function createFigureController({
  document: doc,
  window: win = doc?.defaultView ?? globalThis.window ?? null,
  fetch: fetchImpl = win?.fetch?.bind(win) ?? globalThis.fetch,
  api = null,
  pdfLibrary = null,
  getState,
  pageImage,
  mirrorSourceFor = () => null,
  setTimer = (fn, ms) => setTimeout(fn, ms),
  clearTimer = (id) => clearTimeout(id),
  requestFrame = (fn) => (typeof win?.requestAnimationFrame === 'function' ? win.requestAnimationFrame(fn) : setTimer(fn, 16)),
  DOMParser: ParserCtor = win?.DOMParser ?? globalThis.DOMParser ?? null,
  IntersectionObserver: ObserverCtor = win?.IntersectionObserver ?? globalThis.IntersectionObserver ?? null,
  URL: urlApi = win?.URL ?? globalThis.URL ?? null,
} = {}) {
  if (!doc || typeof doc.createElement !== 'function') throw new TypeError('Expected a document.');
  const baseCache = new Map();
  const basePending = new Set();
  const shotCache = new Map();
  const shotPending = new Set();
  const geoAsked = new Set();
  const blobUrls = [];
  const figUnit = new WeakMap();
  const figOut = new Set();
  const figHolders = new Set();
  const vecRetryPending = new WeakSet();
  let revecQueue = Promise.resolve();
  let figNearObs = null;
  let figFarObs = null;
  let figIdle = null;
  let figHidden = false;
  let figSuspended = false;
  let fillTimer = null;
  let fillTimerDelay = Infinity;
  let figClose = null;
  let flowBound = null;
  let flowClickHandler = null;

  const state = () => (typeof getState === 'function' ? getState() : {});

  function postFigvecLog(payload) {
    if (typeof fetchImpl !== 'function') return;
    try {
      Promise.resolve(fetchImpl(FIGVEC_PATH, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
      })).catch(() => {});
    } catch { /* diagnostic telemetry only */ }
  }

  function figSkip(u, m, why) {
    if (!u || u.__skipLogged) return;
    u.__skipLogged = true;
    const { rel } = state();
    postFigvecLog({
      path: rel || '?',
      page: u.page || 0,
      box: { left: m.left, top: m.top, width: m.width, height: m.height },
      reject: `skip ${why}`,
    });
  }

  function dropBase(pn) {
    const c = baseCache.get(pn);
    if (!c) return;
    c.width = 0;
    c.height = 0;
    baseCache.delete(pn);
  }

  function dropShot(pn) {
    const c = shotCache.get(pn);
    if (!c) return;
    c.width = 0;
    c.height = 0;
    shotCache.delete(pn);
  }

  async function renderPageCanvas(pn, cache, pending, width, textFree) {
    const { pdfDoc, on } = state();
    if (!pdfDoc) return null;
    if (cache.has(pn)) return cache.get(pn);
    if (pending.has(pn) || pending.size >= FIGURE_LIMITS.renderConcurrency) return null;
    pending.add(pn);
    try {
      const page = await pdfDoc.getPage(pn);
      const v1 = page.getViewport({ scale: 1 });
      const vp = page.getViewport({ scale: width / v1.width });
      const c = doc.createElement('canvas');
      c.width = Math.round(vp.width);
      c.height = Math.round(vp.height);
      const ctx = textFree ? c.getContext('2d', { willReadFrequently: true }) : c.getContext('2d');
      if (ctx) {
        ctx.fillStyle = '#fff';
        ctx.fillRect?.(0, 0, c.width, c.height);
        if (textFree) {
          ctx.fillText = () => {};
          ctx.strokeText = () => {};
        }
      }
      await page.render({ canvasContext: ctx, viewport: vp }).promise;
      if (state().pdfDoc !== pdfDoc) { c.width = 0; c.height = 0; return null; }
      cache.set(pn, c);
      return c;
    } catch {
      return null;
    } finally {
      pending.delete(pn);
      if (on || state().on) scheduleFillAssets(0);
    }
  }

  const makeBase = (pn) => renderPageCanvas(pn, baseCache, basePending, FIGURE_LIMITS.baseWidth, true);
  const pageShot = (pn) => renderPageCanvas(pn, shotCache, shotPending, FIGURE_LIMITS.shotWidth, false);

  function figObsReset() {
    figNearObs?.disconnect?.();
    figFarObs?.disconnect?.();
    figNearObs = null;
    figFarObs = null;
    figOut.clear();
    figHolders.clear();
    figHidden = false;
    if (figIdle !== null) { clearTimer(figIdle); figIdle = null; }
  }

  function figPark(holder) {
    const u = figUnit.get(holder);
    const svg = holder?.isConnected && (holder.querySelector?.(':scope > svg.tp-asset')
      || Array.from(holder.children ?? []).find((c) => String(c.tagName).toLowerCase() === 'svg' && c.classList?.contains?.('tp-asset')));
    if (!u || !u.vecSvg || !svg) return false;
    const vb = String(svg.getAttribute?.('viewBox') || '').split(/[\s,]+/).map(Number);
    const ph = doc.createElement('div');
    ph.className = 'tp-asset tp-parked';
    ph.style.width = '100%';
    ph.style.maxWidth = '100%';
    ph.style.display = 'block';
    ph.style.aspectRatio = vb.length === 4 && vb[2] > 0 && vb[3] > 0 ? `${vb[2]} / ${vb[3]}` : '4 / 3';
    holder.replaceChildren(ph);
    return true;
  }

  function figUnpark(holder) {
    if (figSuspended || !holder) return false;
    const u = figUnit.get(holder);
    const ph = Array.from(holder.children ?? []).find((c) => c.classList?.contains?.('tp-parked'));
    if (!u || !u.vecSvg || !ph) return false;
    const built = buildVectorSvgNode(u.vecSvg, { document: doc, DOMParser: ParserCtor, sanitized: true });
    if (!built) return false;
    holder.replaceChildren(built.svg);
    return true;
  }

  function figVisibility(visible) {
    if (!visible) {
      if (figHidden) return;
      figHidden = true;
      if (figIdle !== null) clearTimer(figIdle);
      figIdle = setTimer(() => {
        figIdle = null;
        if (figHidden) for (const h of figHolders) figPark(h);
      }, FIGURE_LIMITS.figIdleMs);
      return;
    }
    if (!figHidden) return;
    figHidden = false;
    if (figIdle !== null) { clearTimer(figIdle); figIdle = null; }
    if (!figNearObs) return;
    for (const h of [...figHolders]) {
      if (!h.isConnected) { figHolders.delete(h); continue; }
      figNearObs.unobserve(h);
      figFarObs.unobserve(h);
      figNearObs.observe(h);
      figFarObs.observe(h);
    }
  }

  function figTrack(u, holder) {
    const { flow } = state();
    figUnit.set(holder, u);
    figHolders.add(holder);
    if (typeof ObserverCtor !== 'function' || !flow) return;
    if (!figNearObs) {
      figNearObs = new ObserverCtor((es) => {
        for (const e of es) if (e.isIntersecting) figUnpark(e.target);
      }, { root: flow, rootMargin: FIGURE_LIMITS.figNearMargin });
      figFarObs = new ObserverCtor((es) => {
        for (const e of es) {
          if (e.isIntersecting) figOut.delete(e.target);
          else figOut.add(e.target);
        }
        if (flow.isConnected && flow.clientHeight > 0) for (const h of figOut) figPark(h);
      }, { root: flow, rootMargin: FIGURE_LIMITS.figFarMargin });
    }
    figNearObs.observe(holder);
    figFarObs.observe(holder);
  }

  async function tryVector(u, holder, m) {
    const { srcKind, rel } = state();
    if (srcKind !== 'pdf' || !rel || !u.page) {
      figSkip(u, m, `nopdf kind=${srcKind} src=${Boolean(rel)} page=${u.page}`);
      return 'final-no';
    }
    const holderRect = holder.getBoundingClientRect?.() ?? { width: 0, height: 0 };
    if (holderRect.width < 8) return 'retry';
    if (typeof fetchImpl !== 'function') return 'final-no';
    try {
      let text = u.vecSvg;
      if (!text) {
        const r = await fetchImpl(FIGVEC_PATH, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            path: rel,
            page: u.page,
            box: { left: m.left, top: m.top, width: m.width, height: m.height },
          }),
        });
        if (r.status === 204) return 'final-no';
        if (r.status !== 200) return 'retry';
        text = await r.text();
      }
      if (!holder.isConnected) return 'retry';
      if (!text || !text.includes('<svg')) return 'final-no';
      const built = buildVectorSvgNode(text, { document: doc, DOMParser: ParserCtor });
      if (!built) return 'final-no';
      if (/<image\b/i.test(text) && !/<image\b/i.test(built.clean)) return 'final-no';
      u.vecSvg = built.clean;
      const keep = Array.from(holder.childNodes ?? holder.children ?? []);
      holder.replaceChildren(built.svg);
      const own = built.svg.getBoundingClientRect?.() ?? { width: 0, height: 0 };
      if (own.width < 8 || own.height < 8) {
        holder.replaceChildren(...keep);
        u.vecCollapse = (u.vecCollapse || 0) + 1;
        if (u.vecCollapse < 2) return 'retry';
        postFigvecLog({
          path: rel,
          page: u.page,
          box: { left: m.left, top: m.top, width: m.width, height: m.height },
          reject: `layout ${Math.round(own.width)}x${Math.round(own.height)}`,
        });
        return 'final-no';
      }
      u.vector = true;
      u.vecCollapse = 0;
      if (holder.style) {
        holder.style.contain = 'content';
        holder.style.contentVisibility = 'auto';
        holder.style.containIntrinsicSize = `auto ${Math.round(own.width)}px auto ${Math.round(own.height)}px`;
      }
      figTrack(u, holder);
      return 'ok';
    } catch {
      return 'retry';
    }
  }

  function vecRetryLater(u, holder, m) {
    if (vecRetryPending.has(holder) || !holder.isConnected) return;
    vecRetryPending.add(holder);
    setTimer(() => {
      vecRetryPending.delete(holder);
      if (holder.isConnected) revectorize(u, holder, m);
    }, FIGURE_LIMITS.retryDelayMs);
  }

  function revectorize(u, holder, m) {
    const { pdfDoc, rel } = state();
    if (!pdfDoc || u.vecBusy) return;
    const hasSvg = Boolean(holder.querySelector?.('svg')
      || Array.from(holder.children ?? []).some((c) => String(c.tagName).toLowerCase() === 'svg'));
    if (u.vecState === 'ok' && hasSvg) return;
    const area = (m.width / 100) * (m.height / 100);
    if (!u.exact && area < FIGURE_LIMITS.vecMinArea) {
      figSkip(u, m, `area ${area.toFixed(4)} < ${FIGURE_LIMITS.vecMinArea}`);
      return;
    }
    u.vecBusy = true;
    revecQueue = revecQueue.then(async () => {
      try {
        if (u.vecState !== 'final-no') {
          const v = await tryVector(u, holder, m);
          u.vecTries = (u.vecTries || 0) + 1;
          if ((v !== 'retry' && !u.vecReported) || u.vecTries % 4 === 0) {
            if (v !== 'retry') u.vecReported = true;
            const sv = holder.querySelector?.('svg');
            const rr = sv?.getBoundingClientRect?.() ?? { width: 0, height: 0 };
            const ua = String(win?.navigator?.userAgent || '');
            const wk = /AppleWebKit/.test(ua) && !/Chrome/.test(ua) ? 1 : 0;
            postFigvecLog({
              path: rel || '',
              page: u.page,
              box: { left: m.left, top: m.top, width: m.width, height: m.height },
              reject: `verdict ${v} try${u.vecTries} svg=${sv ? 1 : 0} ${Math.round(rr.width)}x${Math.round(rr.height)} wk=${wk}`,
            });
          }
          if (v === 'ok') { u.vecState = 'ok'; return; }
          if (v === 'final-no') u.vecState = 'final-no';
          else { vecRetryLater(u, holder, m); return; }
        }
        if (u.revec) return;
        u.revec = true;
        const activeDoc = state().pdfDoc;
        if (!activeDoc) return;
        try {
          const page = await activeDoc.getPage(u.page);
          const v1 = page.getViewport({ scale: 1 });
          const dpr = Math.min(win?.devicePixelRatio || 1, 2);
          const S = FIGURE_LIMITS.revecScale * dpr;
          const x = (v1.width * m.left) / 100;
          const y = (v1.height * m.top) / 100;
          const w = (v1.width * m.width) / 100;
          const h = (v1.height * m.height) / 100;
          const vp = page.getViewport({ scale: S, offsetX: -x * S, offsetY: -y * S });
          const cv = doc.createElement('canvas');
          cv.width = Math.round(w * S);
          cv.height = Math.round(h * S);
          cv.className = 'tp-asset';
          cv.style.width = '100%';
          await page.render({ canvasContext: cv.getContext('2d'), viewport: vp }).promise;
          if (holder.isConnected) holder.replaceChildren(cv);
        } catch { /* keep the initial raster crop */ }
      } finally {
        u.vecBusy = false;
      }
    });
  }

  function cropInto(holder, u) {
    const page = shotCache.get(u.page);
    if (!page || !page.width) { void pageShot(u.page); return false; }
    const base = baseCache.get(u.page);
    if (!base) { void makeBase(u.page); return false; }
    const ink = measureInkBox(base, u);
    if (!ink) return 'empty';
    const m = u.exact ? { left: u.left, top: u.top, width: u.width, height: u.height } : ink;
    const sx = Math.round((page.width * m.left) / 100);
    const sy = Math.round((page.height * m.top) / 100);
    const sw = Math.max(1, Math.round((page.width * m.width) / 100));
    const sh = Math.max(1, Math.round((page.height * m.height) / 100));
    const c = doc.createElement('canvas');
    c.width = sw;
    c.height = sh;
    c.className = 'tp-asset';
    c.getContext('2d')?.drawImage?.(page, sx, sy, sw, sh, 0, 0, sw, sh);
    holder.replaceChildren(c);
    revectorize(u, holder, m);
    return `${sx},${sy},${sw},${sh}`;
  }

  function scheduleFillAssets(ms) {
    if (!state().on) return;
    if (fillTimer !== null) {
      if (ms >= fillTimerDelay) return;
      clearTimer(fillTimer);
      fillTimer = null;
    }
    fillTimerDelay = ms;
    fillTimer = setTimer(() => {
      fillTimer = null;
      fillTimerDelay = Infinity;
      fillAssets();
    }, ms);
  }

  async function askFigures(pageNo) {
    if (geoAsked.has(pageNo)) return;
    geoAsked.add(pageNo);
    const img = typeof pageImage === 'function' ? await pageImage(pageNo) : null;
    if (!img) { geoAsked.delete(pageNo); return; }
    const my = state().task;
    let figs = [];
    try {
      const body = { stage: 3, target: TRANSLATE_TARGET, image: img, mime: 'image/jpeg' };
      if (api && typeof api.postJson === 'function') {
        const res = await api.postJson(TRANSLATE_PATH, body);
        if (!res?.ok) return;
        figs = Array.isArray(res.data?.figures) ? res.data.figures : [];
      } else if (typeof fetchImpl === 'function') {
        const res = await fetchImpl(TRANSLATE_PATH, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(body),
        });
        if (!res.ok) return;
        const data = await res.json();
        figs = Array.isArray(data?.figures) ? data.figures : [];
      } else {
        return;
      }
    } catch {
      return;
    }
    const st = state();
    if (my !== st.task || !figs.length) return;
    const units = st.units || [];
    const pu = units.find((x) => x.kind === 'page' && x.page === pageNo);
    if (!pu || !pu.el || !pu.el.parentNode) return;
    let after = pu.el;
    figs.forEach((f, fi) => {
      const hasX = Number.isFinite(f.left) && Number.isFinite(f.width);
      const nu = {
        page: pageNo, kind: 'asset', exact: true, geo: true, idx: pu.idx, figIdx: fi,
        left: hasX ? f.left : 0, top: f.top, width: hasX ? f.width : 100, height: f.height,
      };
      for (const x of units) {
        if (x.kind === 'asset' && x.page === pageNo && !x.exact && x.el && overlapsY(nu, x)) {
          x.el.remove?.(); x.el = null; x.filled = true;
        }
      }
      const a = doc.createElement('div');
      a.className = 'tp-assetbox';
      nu.el = a;
      after.parentNode.insertBefore(a, after.nextSibling);
      after = a;
      units.push(nu);
    });
    fillAssets();
  }

  function placeFigures(pageNo) {
    const { units = [], srcKind } = state();
    const pu = units.find((x) => x.kind === 'page' && x.page === pageNo);
    if (!pu || !pu.el) return;
    const caps = Array.from(pu.el.querySelectorAll?.('.tp-figcap') ?? []);
    if (!caps.length) return;
    if (srcKind === 'pdf' && !units.some((x) => x.kind === 'asset' && x.page === pageNo && x.exact)) {
      void askFigures(pageNo);
    }
    const ready = units
      .filter((x) => x.kind === 'asset' && x.page === pageNo && x.el && x.filled && !x.placed)
      .sort((a, b) => a.top - b.top);
    if (!ready.length) return;
    const onPage = units.filter((x) => x.kind === 'asset' && x.page === pageNo && x.el);
    const exact = onPage.filter((x) => x.exact);
    const all = (exact.length ? exact : onPage).sort((a, b) => a.top - b.top);
    for (const a of ready) {
      const cap = a.exact && a.figIdx != null ? caps[a.figIdx] : caps[all.indexOf(a)];
      if (!cap || !cap.parentNode) continue;
      cap.parentNode.insertBefore(a.el, cap);
      a.placed = true;
    }
  }

  function fillAssets() {
    if (fillTimer !== null) { clearTimer(fillTimer); fillTimer = null; fillTimerDelay = Infinity; }
    const { units = [], on, currentPage } = state();
    let pending = 0;
    let deferredFar = 0;
    const touched = new Set();
    const seen = new Set();
    const hay = structuredHay(units);
    const curPage = typeof currentPage === 'function' ? currentPage() : 1;
    const todo = units.filter((u) => u.kind === 'asset' && u.el && !u.filled);
    if (!todo.length) return;
    todo.sort((a, b) => Math.abs(a.page - curPage) - Math.abs(b.page - curPage) || a.page - b.page);
    const hasNearPending = todo.some((u) => Math.abs(u.page - curPage) <= FIGURE_LIMITS.nearPages);

    for (const u of todo) {
      if (!u.el || u.filled) continue;
      touched.add(u.page);
      if (assetTranscribed(u, hay)) {
        if (u.__partCut) continue;
        const part = untranscribedPart(u, hay);
        if (!part) { u.el.remove?.(); u.el = null; u.filled = true; continue; }
        u.__partCut = true;
        u.top = part.top; u.height = part.height; u.bandText = part.text; u.bandRows = part.rows;
      }
      const cachedReady = shotCache.has(u.page) && baseCache.has(u.page);
      if (!cachedReady && hasNearPending && Math.abs(u.page - curPage) > FIGURE_LIMITS.nearPages) {
        deferredFar++; pending++; continue;
      }
      const r = cropInto(u.el, u);
      if (r === 'empty') {
        u.el.remove?.(); u.el = null; u.filled = true;
      } else if (r) {
        u.filled = true;
        const page = shotCache.get(u.page);
        const parts = String(r).split(',');
        const sw = Number(parts[2]) || 0;
        const sh = Number(parts[3]) || 0;
        const ph = page?.height || 0;
        if (u.exact) {
          const k = `${u.page}:${r}`;
          if (seen.has(k)) { u.el.remove?.(); u.el = null; } else seen.add(k);
        } else if ((page?.width && sw / page.width < 0.25) || (ph && sh / ph < 0.04)) {
          u.el.remove?.(); u.el = null;
        } else {
          const k = `${u.page}:${r}`;
          if (seen.has(k)) { u.el.remove?.(); u.el = null; } else seen.add(k);
        }
      } else {
        pending++;
      }
    }
    for (const pn of touched) placeFigures(pn);
    for (const pn of touched) {
      if (!units.some((u) => u.kind === 'asset' && u.page === pn && !u.filled)) { dropBase(pn); dropShot(pn); }
    }
    if (deferredFar && !units.some((u) => u.kind === 'asset' && u.el && !u.filled
      && Math.abs(u.page - curPage) <= FIGURE_LIMITS.nearPages)) {
      scheduleFillAssets(0);
    } else if (pending && on) {
      scheduleFillAssets(FIGURE_LIMITS.watchdogMs);
    }
  }

  async function renderFigPdf(blob) {
    let task;
    if (pdfLibrary && typeof pdfLibrary.openDocument === 'function') {
      task = await pdfLibrary.openDocument(new Uint8Array(await blob.arrayBuffer()));
    } else if (win?.pdfjsLib && typeof win.pdfjsLib.getDocument === 'function') {
      task = win.pdfjsLib.getDocument({ data: await blob.arrayBuffer(), isEvalSupported: false });
    } else {
      throw new Error('pdfjs_unavailable');
    }
    const pdfDoc = await task.promise;
    try {
      const page = await pdfDoc.getPage(1);
      const v1 = page.getViewport({ scale: 1 });
      const dpr = Math.min(win?.devicePixelRatio || 1, 2);
      const vp = page.getViewport({ scale: (FIGURE_LIMITS.figPdfWidth / v1.width) * dpr });
      const cv = doc.createElement('canvas');
      cv.width = vp.width;
      cv.height = vp.height;
      cv.style.width = '100%';
      await page.render({ canvasContext: cv.getContext('2d'), viewport: vp }).promise;
      return cv;
    } finally {
      try { Promise.resolve(pdfDoc.destroy?.()).catch(() => {}); } catch { /* destroy optional */ }
    }
  }

  function renderFigImg(blob) {
    return new Promise((resolve) => {
      if (!urlApi || typeof urlApi.createObjectURL !== 'function') { resolve(null); return; }
      const url = urlApi.createObjectURL(blob);
      blobUrls.push(url);
      const img = doc.createElement('img');
      const ok = () => resolve(img);
      const bad = () => resolve(null);
      if (typeof img.addEventListener === 'function') {
        img.addEventListener('load', ok, { once: true });
        img.addEventListener('error', bad, { once: true });
      } else {
        img.onload = ok; img.onerror = bad;
      }
      img.src = url;
    });
  }

  function renderFigure(u, box) {
    const S = FIGURE_STRINGS;
    const label = u.src || u.alt || u.ref || '';
    const ph = doc.createElement('div');
    ph.className = 'ph';
    ph.textContent = label;
    box.replaceChildren(ph);
    let started = false;
    u.load = async () => {
      if (started) return;
      started = true;
      try {
        if (u.url) {
          const img = doc.createElement('img');
          img.referrerPolicy = 'no-referrer';
          img.addEventListener('error', () => { ph.classList.add('miss'); ph.textContent = S.figUnreadable(label); });
          img.addEventListener('load', () => ph.remove?.());
          img.src = u.url;
          box.insertBefore(img, box.firstChild);
          return;
        }
        const url = u.data || (u.path ? `/api/file?path=${encodeURIComponent(u.path)}` : '');
        if (!url || typeof fetchImpl !== 'function') throw new Error('missing_url');
        const r = await fetchImpl(url);
        if (!r.ok) throw new Error(`http ${r.status}`);
        const blob = await r.blob();
        if (blob.size > FIGURE_LIMITS.figMaxBytes) {
          ph.textContent = S.figTooLarge(label, Math.round(blob.size / 1e6));
          ph.style.cursor = 'pointer';
          ph.addEventListener('click', () => {
            const w = win?.open?.('about:blank', '_blank');
            if (w && win?.location?.href) w.location.replace(new URL(url, win.location.href).href);
          });
          return;
        }
        const node = /\.pdf$/i.test(label) ? await renderFigPdf(blob) : await renderFigImg(blob);
        if (!node) throw new Error('decode');
        ph.remove?.();
        box.insertBefore(node, box.firstChild);
      } catch {
        ph.classList.add('miss');
        ph.textContent = S.figUnreadable(label);
      }
    };
  }

  function bindFlow(flow) {
    if (flowBound === flow) return;
    if (flowBound && flowClickHandler) flowBound.removeEventListener('click', flowClickHandler);
    flowBound = flow;
    if (!flow) { flowClickHandler = null; return; }
    flowClickHandler = (e) => {
      const slot = e.target?.closest?.('.tp-figslot');
      let a = e.target?.closest?.('.tp-asset') || (slot && mirrorSourceFor(slot));
      if (a && a.classList?.contains?.('tp-parked')) {
        const h = a.parentNode;
        figUnpark(h);
        a = h?.querySelector?.('.tp-asset') ?? null;
      }
      if (a) {
        if (figClose) figClose();
        figClose = openFigureViewer(a, { document: doc, onClose: () => { figClose = null; } });
      }
    };
    flow.addEventListener('click', flowClickHandler);
  }

  function onPagePainted(u) {
    const { units = [] } = state();
    for (const x of units) if (x.kind === 'asset' && x.page === u.page) x.placed = false;
    const hay = structuredHay(units, u.page);
    for (const x of units) {
      if (x.kind === 'asset' && x.page === u.page && x.el && x.filled && assetTranscribed(x, hay)) {
        x.el.remove?.(); x.el = null;
      }
    }
    placeFigures(u.page);
  }

  function relayout() {
    const { units = [], on } = state();
    if (!on) return;
    for (const u of units) if (u.kind === 'asset' && u.vecState !== 'ok') { u.filled = false; u.revec = false; }
    requestFrame(() => fillAssets());
  }

  function suspend() {
    if (figSuspended) return;
    figSuspended = true;
    if (figIdle !== null) { clearTimer(figIdle); figIdle = null; }
    const { flow } = state();
    const top = flow ? flow.scrollTop : null;
    if (flow?.style) flow.style.overflowAnchor = 'none';
    for (const h of figHolders) figPark(h);
    if (flow && top !== null) flow.scrollTop = top;
  }

  function resume() {
    if (!figSuspended) return;
    figSuspended = false;
    const { flow } = state();
    if (flow?.style) flow.style.overflowAnchor = '';
    if (!figNearObs || figHidden) return;
    for (const h of [...figHolders]) {
      if (!h.isConnected) { figHolders.delete(h); continue; }
      figNearObs.unobserve(h); figFarObs.unobserve(h);
      figNearObs.observe(h); figFarObs.observe(h);
    }
  }

  function reset() {
    if (figClose) { figClose(); figClose = null; }
    while (blobUrls.length) { try { urlApi?.revokeObjectURL?.(blobUrls.pop()); } catch { /* ignore */ } }
    for (const u of state().units ?? []) u.vecSvg = null;
    figObsReset();
    if (fillTimer !== null) { clearTimer(fillTimer); fillTimer = null; fillTimerDelay = Infinity; }
    for (const c of baseCache.values()) { if (c) { c.width = 0; c.height = 0; } }
    for (const c of shotCache.values()) { if (c) { c.width = 0; c.height = 0; } }
    baseCache.clear(); basePending.clear();
    shotCache.clear(); shotPending.clear();
    geoAsked.clear();
    figSuspended = false;
  }

  return {
    makeBase, pageShot, cropInto, tryVector, figSkip, revectorize,
    figVisibility, figPark, figUnpark, figTrack,
    askFigures, placeFigures, fillAssets, scheduleFillAssets,
    renderFigure, renderFigPdf, renderFigImg,
    openFig: (src) => {
      if (figClose) figClose();
      figClose = openFigureViewer(src, { document: doc, onClose: () => { figClose = null; } });
      return figClose;
    },
    bindFlow, onPagePainted,
    onWindow: () => { if (state().srcKind === 'pdf' && state().on) scheduleFillAssets(0); },
    pageReady: () => { if (state().on) scheduleFillAssets(0); },
    relayout, suspend, resume, reset,
    get revectorQueue() { return revecQueue; },
  };
}
