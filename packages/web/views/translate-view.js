// Immersive translation view (opt-in bundle): the window.TP surface for the preview. One stream,
// translated blocks interleaved into the original flow; a sliding window translates only around
// the reading position. Mounting builds DOM and injects /static/translate/translate.css once;
// setDocument() only probes (no network); nothing is fetched and no timer runs until activate().
// deactivate() stops scheduling new requests (in-flight ones finish); switching documents cancels.
import { createMarkdownHooks } from '../preview/doc-view.js';
import { READING_ANCHOR } from '../preview/reading-geometry.js';
import { createPdfCanvasRenderer } from '../translate/pipeline.js';
import { TRANSLATE_TARGET, createTranslationCacheClient, packEnv } from '../translate/cache.js';
import {
  CONT_ANY, CTX_CHARS, checkPageProse, ctxClean, foldCont, pageBlocks, parseZhBlocks, proseSendIds,
  referenceMask, s1Ctx, seamTailIdx, slotOf, zhStream,
} from '../translate/stages.js';
import { buildPdfUnits, extractMarkdown, extractText, probeSource, sourceKindFor } from '../translate/units.js';
import { createTranslationQueue, unitCacheKey } from '../translate/queue.js';
import { anchorUnitIndex, createWindowThrottle, planWindow } from '../translate/window.js';
import { STREAM_STRINGS, createTranslationStream } from '../translate/stream-view.js';
import { applyMarkToFlow, flowPos, placeFlow, placeFlowSig, readFlowMark, syncPdfParagraphs } from '../translate/anchor.js';
import { applyExactBoxes } from '../translate/figbox.js';
import { createFigureController } from '../translate/figures.js';
import { createFigureMirrors } from '../translate/figure-mirrors.js';
import { createTranslationFind } from '../translate/find.js';
import { createTexUnitSource } from '../translate/tex-units.js';
import { createTexBuildController } from '../translate/tex-build.js';
import { createDocUnitSource } from '../translate/doc-units.js';
import { exportZip as runExportZip } from '../translate/export.js';
import { resolveStaticAssetUrl } from '../shared/render.js';

const STYLESHEET_HREF = '/static/translate/translate.css';
const STAGE1_IMAGE_WIDTH = 1600;
const STAGE1_JPEG_QUALITY = 0.8;
const FONT_KEY = 'tp:font-size';
const READY_POLL_MS = 50;
const READY_POLLS = 160;
const SETTLE_FRAMES = 90;
const SETTLE_STOP_EVENTS = Object.freeze(['wheel', 'touchstart', 'pointerdown', 'keydown']);

export const TRANSLATE_STRINGS = Object.freeze({
  unsupported: '不支持翻译',
  confirmPurge: '清除此文件的译文并重新翻译？',
  confirmPurgeOk: '清空',
  purged: '已清空，正在重新翻译',
  cacheUnavailable: '译文缓存不可用',
  progress: (done, total) => `译 ${done}/${total}`,
});

const pageRatioOf = (artifact) => {
  const g = artifact?.geometry?.[0];
  return g?.width ? g.height / g.width : 1.414;
};

/**
 * Mount the translation view into `container`. `api` is the shared API client (required to
 * translate); `markdownDom` the md-dom builder; `storage` the localStorage-like cache tier;
 * `notify(msg)` the shell toast; `onStateChange(state)` receives {on, mode, canTranslate, reason,
 * done, total, paused, progressText} for the host toolbar; `hooks` carries figure-renderer
 * callbacks (renderFigure, renderAsset, onPagePainted, onWindow, relayout, pageReady, suspend,
 * resume); `unitSources` maps extra source kinds ('tex', 'doc') to {probe, build}.
 */
export function mountTranslateView({
  container,
  api = null,
  document: doc = container?.ownerDocument ?? globalThis.document ?? null,
  window: win = doc?.defaultView ?? globalThis.window ?? null,
  fetch: fetchImpl = win?.fetch?.bind(win) ?? globalThis.fetch,
  pdfLibrary = null,
  markdownDom = null,
  storage = win?.localStorage ?? null,
  notify = () => {},
  onStateChange = () => {},
  setTimer = (fn, ms) => setTimeout(fn, ms),
  clearTimer = (id) => clearTimeout(id),
  requestFrame = (fn) => (typeof win?.requestAnimationFrame === 'function' ? win.requestAnimationFrame(fn) : setTimer(fn, 16)),
  hooks = {},
  unitSources = null,
  loadScript = undefined,
  getTexFile = null,
  getUlatex = null,
  DOMParser: ParserCtor = win?.DOMParser ?? globalThis.DOMParser ?? null,
  IntersectionObserver: ObserverCtor = win?.IntersectionObserver ?? globalThis.IntersectionObserver ?? null,
  download = null,
  findHost = null,
} = {}) {
  if (!container || !doc || typeof doc.createElement !== 'function') throw new TypeError('Expected a DOM container and document.');
  if (doc.head && !doc.querySelector?.('link[data-translate-css]')) {
    const link = doc.createElement('link');
    link.setAttribute('rel', 'stylesheet');
    link.setAttribute('href', resolveStaticAssetUrl(STYLESHEET_HREF, win));
    link.setAttribute('data-translate-css', '');
    doc.head.appendChild(link);
  }
  const T = TRANSLATE_STRINGS;
  let disposed = false;
  let active = false;
  let on = false;
  let paused = false;
  let fullShow = 'zh';
  let allowBothFlag = false;
  let units = [];
  let pages = [];
  let probe = { ok: false, reason: '' };
  let srcKind = null;
  let artifact = null;
  let rel = '';
  let mdRefs = null;
  let queue = null;
  let task = 0;
  let cache = null;
  let cacheWarned = false;
  let anchorRequest = 0;
  let scrollBound = false;
  let textByPage = new Map();
  let fontSize = 0;
  let refreshPending = false;
  let tableFramePending = false;
  const stateListeners = new Set();
  try { fontSize = Number(storage?.getItem(FONT_KEY)) || 0; } catch { /* storage may be disabled */ }

  const renderer = createPdfCanvasRenderer({ renderPage: renderStageOnePage });
  const defaultTexSource = createTexUnitSource({
    document: doc, window: win, fetch: fetchImpl,
    ...(typeof loadScript === 'function' ? { loadScript } : {}),
    getFile: getTexFile, getUlatex,
  });
  const defaultDocSource = createDocUnitSource({ markdownDom, DOMParser: ParserCtor });
  const resolvedSources = { tex: defaultTexSource, doc: defaultDocSource, ...(unitSources || {}) };

  const texBuilder = createTexBuildController({
    api, fetch: fetchImpl, document: doc, markdownDom,
    getState: () => ({ task, units, rel }),
    getUlatex: () => defaultTexSource.ulatex || win?.ULATEX || globalThis.ULATEX || null,
  });

  let stream = null;
  let mirrors;
  let find;
  const figures = createFigureController({
    document: doc, window: win, fetch: fetchImpl, api, pdfLibrary,
    pageImage, mirrorSourceFor: (slot) => mirrors?.sourceFor(slot), setTimer, clearTimer, requestFrame,
    DOMParser: ParserCtor, IntersectionObserver: ObserverCtor,
    getState: () => ({
      pdfDoc: srcKind === 'pdf' ? artifact?.doc ?? null : null,
      units, rel, srcKind, on, task,
      flow: stream?.flow ?? null,
      currentPage: () => {
        if (srcKind !== 'pdf' || !stream) return 1;
        const p = flowPos(units, stream.flow);
        return p && Number.isFinite(p.page) ? p.page : 1;
      },
    }),
  });

  const mergedHooks = {
    renderFigure: (u, box) => (typeof hooks.renderFigure === 'function' ? hooks.renderFigure(u, box) : figures.renderFigure(u, box)),
    renderAsset: (u, box) => hooks.renderAsset?.(u, box),
    onPagePainted: (u) => { figures.onPagePainted(u); find?.update(); fitBilingualTables(); hooks.onPagePainted?.(u); },
    onUnitPainted: (u) => {
      if (srcKind === 'tex') texBuilder.onUnitPainted(u);
      find?.update();
      hooks.onUnitPainted?.(u);
    },
    onWindow: () => { figures.onWindow(); hooks.onWindow?.(); },
    relayout: () => { figures.relayout(); fitBilingualTables(); hooks.relayout?.(); },
    pageReady: (n) => { figures.pageReady(n); hooks.pageReady?.(n); },
    suspend: () => { figures.suspend(); hooks.suspend?.(); },
    resume: () => { figures.resume(); hooks.resume?.(); },
  };

  const throttle = createWindowThrottle({ run: () => { applyWindow(); mergedHooks.onWindow(); }, setTimer, clearTimer });
  stream = createTranslationStream({
    document: doc, markdownDom, pages: () => pages, hooks: mergedHooks,
    markdownHooks: () => ({ ...createMarkdownHooks(rel), ...(mdRefs ? { env: { references: mdRefs } } : {}) }),
    actions: { retryUnit, retryStageTwo, retryBlock, togglePause },
  });
  figures.bindFlow(stream.flow);
  const onScroll = () => throttle.schedule();
  mirrors = createFigureMirrors({ document: doc, window: win, flow: stream.flow,
    isVisible: () => translationVisible() && doc.visibilityState !== 'hidden' });
  find = createTranslationFind({ document: doc, window: win, host: stream.root, flow: stream.flow,
    getUnits: () => units, onNavigate: onScroll, setTimer, clearTimer,
    isVisible: translationVisible });
  const findButton = doc.createElement('button');
  findButton.setAttribute('type', 'button');
  findButton.setAttribute('id', 'pvfind');
  findButton.setAttribute('title', '在本文中搜索');
  findButton.setAttribute('aria-label', '在本文中搜索');
  findButton.className = 'ws-btn ctl-sm ws-icon-btn';
  findButton.textContent = '⌕';
  findButton.hidden = true;
  findButton.addEventListener('click', () => { if (on && active && fullShow !== 'src') find.open(); });
  const findTarget = findHost ?? stream.root;
  const cropBtn = findHost?.querySelector?.('#pvcrop') ?? null;
  if (cropBtn && cropBtn.parentNode === findTarget && typeof findTarget.insertBefore === 'function') {
    findTarget.insertBefore(findButton, cropBtn);
  } else {
    findTarget.appendChild(findButton);
  }
  if (fontSize) stream.flow.style?.setProperty?.('--tp-base', `${fontSize}px`);

  function cacheClient() {
    cache ??= createTranslationCacheClient({ api, storage, onError: () => {
      if (cacheWarned) return;
      cacheWarned = true;
      notify(T.cacheUnavailable);
    } });
    return cache;
  }

  function progressNow() {
    let done = 0;
    let total = 0;
    for (const u of units) {
      if (!u.ckey) continue;
      total++;
      if (u.zh || u.hit) done++;
    }
    return { done, total };
  }

  function translationVisible() {
    return on && active && fullShow !== 'src' && !container.hidden &&
      (typeof container.getClientRects !== 'function' || container.getClientRects().length > 0);
  }

  function fitBilingualTables() {
    if (tableFramePending || !win?.getComputedStyle || !on) return;
    tableFramePending = true;
    requestFrame(() => {
      tableFramePending = false;
      const flow = stream.flow;
      if (disposed || fullShow !== 'zh' || !flow.classList.contains('tp-wide')) return;
      const style = win.getComputedStyle(flow);
      const half = (flow.clientWidth - parseFloat(style.paddingLeft) - parseFloat(style.paddingRight)) / 2 - currentFontSize() * 0.7;
      const updates = Array.from(flow.querySelectorAll('.tp-blk:has(> .tp-src-table)'), (block) => [block,
        Array.from(block.querySelectorAll('table')).some((table) => table.getBoundingClientRect().width > half + 1)]);
      for (const [block, stack] of updates) block.classList.toggle('tp-tbl-stack', stack);
    });
  }

  const tableResize = typeof win?.ResizeObserver === 'function' ? new win.ResizeObserver(fitBilingualTables) : null;

  function currentFontSize() {
    return fontSize || parseFloat(win?.getComputedStyle?.(stream.flow)?.fontSize) || 16;
  }

  function setFontSize(px) {
    if (!Number.isFinite(px)) return currentFontSize();
    const mark = captureAnchor();
    fontSize = Math.min(32, Math.max(12, Math.round(px)));
    stream.flow.style?.setProperty?.('--tp-base', `${fontSize}px`);
    try { storage?.setItem(FONT_KEY, String(fontSize)); } catch { /* storage may be disabled */ }
    if (mark) void restoreAnchor(mark);
    mergedHooks.relayout();
    emit();
    return fontSize;
  }

  function emit() {
    findButton.hidden = !(on && active && fullShow !== 'src');
    const { done, total } = progressNow();
    stream.paintBar({ done, total, paused, on });
    const state = { on, active, mode: fullShow, canTranslate: Boolean(probe.ok), reason: probe.reason || '', done, total, paused,
      progressText: total ? T.progress(done, total) : '' };
    onStateChange(state);
    for (const listener of stateListeners) listener(state);
  }

  async function renderStageOnePage({ document: pdfDoc, pageNumber, width }) {
    const page = await pdfDoc.getPage(pageNumber);
    const v1 = page.getViewport({ scale: 1 });
    const vp = page.getViewport({ scale: width / v1.width });
    const canvas = doc.createElement('canvas');
    canvas.width = Math.round(vp.width);
    canvas.height = Math.round(vp.height);
    await page.render({ canvasContext: canvas.getContext('2d'), viewport: vp }).promise;
    return canvas;
  }

  // Stage-1 input: a fixed 1600 px JPEG, independent of the on-screen zoom (the result is cached).
  async function pageImage(pn) {
    try {
      const canvas = await renderer.renderPageCanvas(pn, { width: STAGE1_IMAGE_WIDTH });
      if (!canvas) return null;
      const url = canvas.toDataURL('image/jpeg', STAGE1_JPEG_QUALITY);
      canvas.width = 0;
      canvas.height = 0;
      const i = url.indexOf(',');
      return i >= 0 ? url.slice(i + 1) : null;
    } catch {
      // No image: the server refuses the stage-1 request and the page shows its retry state.
      return null;
    }
  }

  function attach() {
    if (stream.root.parentNode !== container) container.appendChild(stream.root);
    if (!scrollBound) {
      stream.flow.addEventListener('scroll', onScroll, { passive: true });
      tableResize?.observe(stream.flow);
      doc.addEventListener('visibilitychange', mirrors.refresh);
      scrollBound = true;
    }
  }

  function newQueue(my) {
    return createTranslationQueue({
      api, cache: cacheClient(), mode: srcKind === 'pdf' ? 'page' : 'text', pages: () => pages, src: () => rel,
      onDone: (u, res) => {
        if (my !== task || disposed) return;
        if (srcKind === 'pdf') stream.paintPage(u, res);
        else stream.paintResult(u, res);
        emit();
        throttle.schedule();
      },
      onProgress: () => { if (my === task) emit(); },
    });
  }

  async function buildUnits(my) {
    if (srcKind === 'pdf') {
      const tcByPage = new Map();
      const built = await buildPdfUnits({
        pdfDoc: artifact.doc, rel, isCurrent: () => my === task && !disposed, pageImage, tcByPage,
      });
      if (!built || my !== task || disposed) return null;
      textByPage = tcByPage;
      if (rel && (api || typeof fetchImpl === 'function')) {
        const res = await applyExactBoxes({
          units: built, srcPath: rel, api, fetch: fetchImpl, tcByPage,
          isCurrent: () => my === task && !disposed,
        });
        if (my !== task || disposed) return null;
        return res.units;
      }
      return built;
    }
    if (srcKind === 'md') {
      const dir = String(rel || '').replace(/\/?[^/]*$/, '');
      const { units: out, refs } = extractMarkdown(artifact.text, { markdownDom, dir });
      mdRefs = refs;
      return out;
    }
    if (srcKind === 'text') return extractText(artifact.text);
    const external = resolvedSources?.[srcKind];
    return typeof external?.build === 'function' ? external.build(artifact, { isCurrent: () => my === task && !disposed }) : [];
  }

  async function start() {
    const my = ++task;
    attach();
    units = [];
    pages = [];
    texBuilder.reset();
    stream.setShow(fullShow);
    mirrors.attach();
    stream.clear();
    emit();
    const built = await buildUnits(my);
    if (my !== task || disposed || !built) return;
    units = built;
    pages = units.filter((u) => u.kind === 'page');
    stream.render(units, { srcKind, pageRatio: pageRatioOf(artifact) });
    find.update();
    if (srcKind === 'pdf') figures.fillAssets();
    if (srcKind === 'tex') {
      texBuilder.decorateAll(units);
      if (rel) void texBuilder.build(my, { units, srcPath: rel });
    }
    const keys = units.filter((u) => u.ckey).map(unitCacheKey);
    if (rel && keys.length) {
      const c = cacheClient();
      void c.reconcile(rel, keys, { complete: true, sourceGen: c.sourceGeneration });
    }
    queue = newQueue(my);
    emit();
    applyWindow();
  }

  function turnOn(mode = 'zh') {
    attach();
    if (!api) {
      stream.setError(stream.flow, STREAM_STRINGS.unreachable, null);
      return;
    }
    fullShow = normalizeMode(mode);
    on = true;
    void start();
  }

  function applyWindow() {
    if (!on || !queue || paused || !active || fullShow === 'src') return;
    const anchor = anchorUnitIndex(units, stream.flow);
    if (anchor < 0) return;
    const { want, drop, figs } = planWindow(units, anchor, { pdf: srcKind === 'pdf' });
    if (drop.length) queue.remove(drop);
    if (want.length) queue.add(want);
    for (const u of figs) u.load?.();
    emit();
  }

  function holdUntranslated() {
    queue?.clearPending();
    for (const u of units) if (!u.zh && !u.hit) u.enqueued = false;
  }

  function togglePause() {
    paused = !paused;
    if (paused) holdUntranslated();
    else { mirrors.refresh(); applyWindow(); }
    emit();
  }

  function retryUnit(u, { dropCache = false } = {}) {
    u.enqueued = false;
    if (dropCache) {
      cacheClient().deleteLocal(unitCacheKey(u));
      u.en = '';
    }
    queue?.add([u]);
  }

  // Keep u.en, clear the stored translation, and re-run only stage 2 for this page.
  async function retryStageTwo(u, zhEl, tip) {
    if (u.retryingStageTwo) return;
    tip?.remove();
    zhEl.replaceChildren();
    zhEl.textContent = STREAM_STRINGS.pending;
    Object.assign(u, { zh: '', hit: false, enqueued: false, ovTaken: false, ovOpen: false, ovOpenDone: false });
    const q = queue;
    q?.remove([u]);
    u.retryingStageTwo = true;
    if (u.en && u.ckey) await cacheClient().putPage(unitCacheKey(u), packEnv({ en: u.en }), { src: rel });
    u.retryingStageTwo = false;
    if (queue && queue === q) queue.add([u], true);
  }

  // Re-translate one fallback block: resend exactly the sent unit that carries it.
  async function retryBlock(u, origIdx, btn) {
    if (!u || !u.en || !btn || btn.disabled) return;
    const fail = () => { btn.disabled = false; btn.textContent = STREAM_STRINGS.retryBlockFailed; btn.classList.add('err'); };
    if (!queue) { fail(); return; }
    btn.disabled = true;
    btn.classList.remove('err');
    btn.textContent = STREAM_STRINGS.retryingBlock;
    const q = queue;
    try {
      const blocks = pageBlocks(u);
      if (!blocks.length) throw new Error('no_blocks');
      const keep = Array.isArray(u.refplan) ? new Set(u.refplan) : referenceMask(pages, u, blocks);
      const { send, plan } = foldCont(blocks, keep);
      const entry = slotOf(plan, origIdx);
      if (!entry) throw new Error('no_plan_entry');
      const { sendIdx } = entry;
      let sendText = send[sendIdx];
      const tail = seamTailIdx(blocks, keep);
      if (u.ovText && tail >= 0 && slotOf(plan, tail) === entry) sendText = `${sendText} ${u.ovText}`;
      const pageCtx = s1Ctx(pages, u);
      const held = entry.kind === 'plain' && keep.has(entry.i);
      const near = (k) => ctxClean(send[k].replace(CONT_ANY, ''));
      const ctxBefore = sendIdx > 0 ? near(sendIdx - 1).slice(-CTX_CHARS) : (held ? '' : pageCtx.before);
      const ctxAfter = sendIdx + 1 < send.length ? near(sendIdx + 1).slice(0, CTX_CHARS) : (held ? '' : pageCtx.after);
      const r2 = await q.post({ stage: 2, blocks: [sendText], target: TRANSLATE_TARGET, ctx_before: ctxBefore, ctx_after: ctxAfter });
      if (q.signal.aborted) return;
      if (r2.dead || !r2.res || !r2.res.ok) throw new Error(r2.res?.error || 's2_fail');
      const piece = parseZhBlocks(r2.res.text).get(1);
      if (!piece) throw new Error('empty_zh');
      const curMap = parseZhBlocks(u.zh || '');
      curMap.set(sendIdx + 1, piece);
      const refPlan = Array.isArray(u.refplan) ? u.refplan : [...keep];
      const check = checkPageProse(pages, u, blocks, curMap, refPlan);
      const badIds = proseSendIds(check, check.echoed);
      if (badIds.includes(sendIdx + 1)) throw new Error('untranslated');
      for (const id of badIds) curMap.delete(id);
      const newZh = zhStream(curMap);
      u.refplan = refPlan;
      u.zh = newZh;
      void cacheClient().putPage(unitCacheKey(u), packEnv({ en: u.en, zh: newZh, ov: u.ovLen, ovt: u.ovText, refplan: refPlan }),
        { src: rel });
      u.ovTaken = false;
      stream.paintPage(u, { ok: true, en: u.en, zh: newZh });
      emit();
    } catch {
      if (!q.signal.aborted) fail();
    }
  }

  /** Stop all work for the current document (legacy cancel): requests, timers, units, DOM. */
  function cancel() {
    task++;
    queue?.cancel();
    queue = null;
    throttle.cancel();
    find.close();
    mirrors.reset();
    figures.reset();
    textByPage = new Map();
    texBuilder.reset();
    anchorRequest++;
    paused = false;
    on = false;
    units = [];
    pages = [];
    stream.clear();
    renderer.setDocument(null);
    emit();
  }

  /** Bind the previewed document (preview artifact, or null). Probes only; no network. */
  function setDocument(next, { autoActivate = true } = {}) {
    if (disposed || artifact === next) return probe;
    const resumeMode = on ? fullShow : 'zh';
    if (!autoActivate) active = false;
    cancel();
    artifact = next ?? null;
    srcKind = sourceKindFor(artifact);
    rel = typeof artifact?.rel === 'string' ? artifact.rel : '';
    mdRefs = null;
    cacheWarned = false;
    probe = !srcKind ? { ok: false, reason: '' } : probeSource(srcKind, artifact, { markdownDom, unitSources: resolvedSources });
    if (srcKind === 'pdf') renderer.setDocument(artifact.doc);
    emit();
    if (active && probe.ok) turnOn(resumeMode);
    return probe;
  }

  function activate() {
    if (disposed) return false;
    active = true;
    attach();
    if (!probe.ok) {
      if (probe.reason) notify(probe.reason);
      emit();
      return false;
    }
    if (!on) turnOn();
    else { mirrors.refresh(); applyWindow(); }
    return true;
  }

  function deactivate() {
    active = false;
    find.close();
    mirrors.refresh();
    throttle.cancel();
    holdUntranslated();
    emit();
  }

  /** Clear this file's translations on both cache tiers and translate again (after confirmation). */
  async function refresh() {
    if (!on || !units.length || refreshPending) return false;
    const my = task;
    refreshPending = true;
    try {
      if (!await stream.ask(T.confirmPurge, T.confirmPurgeOk) || my !== task) return false;
      const keys = units.filter((u) => u.ckey).map(unitCacheKey);
      const c = cacheClient();
      queue?.cancel();
      queue = null;
      if (rel) {
        const result = await c.purge(rel, keys);
        if (my !== task) return false;
        if (!result?.ok) notify(result?.error || T.cacheUnavailable);
      } else {
        for (const k of keys) c.deleteLocal(k);
      }
      return restartPurged(my);
    } finally {
      refreshPending = false;
    }
  }

  function restartPurged(my) {
    for (const u of units) {
      if (!u.ckey) continue;
      Object.assign(u, { zh: '', en: '', cut: null, hit: false, enqueued: false, cont: false, contIdx: -1, tailIdx: -1, ovLen: 0, ovText: '',
        ovSplit: '', ovTaken: false, ovOpen: false, ovOpenDone: false });
    }
    queue?.cancel();
    stream.render(units, { srcKind, pageRatio: pageRatioOf(artifact) });
    find.update();
    if (srcKind === 'pdf') figures.fillAssets();
    if (srcKind === 'tex') texBuilder.decorateAll(units);
    queue = newQueue(my);
    applyWindow();
    notify(T.purged);
    return true;
  }

  function exportZip() {
    if (!on || !units.length) return Promise.resolve({ ok: false, error: 'empty' });
    return runExportZip({
      units,
      srcKind,
      srcPath: rel,
      textSrc: typeof artifact?.text === 'string' ? artifact.text : '',
      texRefs: texBuilder.refs,
      progress: progressNow(),
      ask: (msg, okText) => stream.ask(msg, okText),
      notify,
      api,
      fetch: fetchImpl,
      download,
      window: win,
    });
  }

  function normalizeMode(mode) {
    if (mode === 'src' || (mode === 'both' && allowBothFlag && srcKind === 'pdf')) return mode;
    return 'zh';
  }

  function captureAnchor() {
    return on && fullShow !== 'src' ? readFlowMark(units, stream.flow, srcKind) : null;
  }

  function setMode(next) {
    const mode = normalizeMode(next);
    if (!on || mode === fullShow) return;
    const mark = captureAnchor();
    fullShow = mode;
    anchorRequest++;
    stream.setShow(mode);
    if (mode === 'src') { find.close(); queue?.clearPending(); }
    mirrors.refresh();
    figures.figVisibility(mode !== 'src');
    if (mode !== 'src' && srcKind === 'pdf') figures.scheduleFillAssets(0);
    emit();
    if (mode === fullShow && mode !== 'src') {
      if (mark) void restoreAnchor(mark);
      throttle.schedule();
    }
  }

  function settle(mark, valid) {
    let frames = 0;
    let userMoved = false;
    const stop = () => { userMoved = true; };
    for (const type of SETTLE_STOP_EVENTS) stream.flow.addEventListener(type, stop, { passive: true });
    const step = () => {
      if (userMoved || !valid() || ++frames > SETTLE_FRAMES) {
        for (const type of SETTLE_STOP_EVENTS) stream.flow.removeEventListener(type, stop);
        return;
      }
      applyMarkToFlow(units, stream.flow, mark);
      requestFrame(step);
    };
    requestFrame(step);
  }

  // Place a mark; the active form waits for the stream to exist and re-applies while layout grows.
  async function restoreAnchor(mark, light, stillValid) {
    if (!on || fullShow === 'src' || !mark || (stillValid && !stillValid())) return false;
    const my = task;
    const mode = fullShow;
    const request = light ? anchorRequest : ++anchorRequest;
    const valid = () => on && task === my && fullShow === mode && anchorRequest === request && (!stillValid || stillValid());
    let provisional = false;
    for (let i = 0; valid(); i++) {
      if (stream.flow.clientHeight && units.some((u) => u.el)) {
        if (applyMarkToFlow(units, stream.flow, mark, { exact: !light })) {
          if (light) anchorRequest++;
          else settle(mark, valid);
          throttle.schedule();
          return true;
        }
        if (!mark.paragraph) break;
        if (!provisional && applyMarkToFlow(units, stream.flow, mark)) {
          provisional = true;
          // Move the translation window immediately so this page's paragraph can be painted.
          applyWindow();
        }
      }
      if (light || i >= READY_POLLS) break;
      await new Promise((resolve) => setTimer(resolve, READY_POLL_MS));
    }
    return false;
  }

  async function applyState(st, opts = {}) {
    if (!st) return { back: false };
    const stillValid = opts.stillValid || st.stillValid;
    if (stillValid && !stillValid()) return { back: false };
    if (opts.passive || opts.noSwitch || st.passive || st.noSwitch) {
      return { back: await restoreAnchor(st.mark, true, stillValid) };
    }
    if (st.on === false) {
      active = false;
      if (on) cancel();
      return { back: false };
    }
    if (st.on) {
      if (!probe.ok) return probe.reason ? { back: false, noContent: true } : { back: false };
      const wasActive = active;
      active = true;
      if (!on) turnOn(st.mode);
      else {
        setMode(st.mode);
        if (!wasActive) { emit(); mirrors.refresh(); applyWindow(); }
      }
    }
    return { back: await restoreAnchor(st.mark, false, stillValid) };
  }

  function dispose() {
    if (disposed) return;
    cancel();
    disposed = true;
    figures.bindFlow(null);
    tableResize?.disconnect();
    doc.removeEventListener('visibilitychange', mirrors.refresh);
    find.dispose();
    stateListeners.clear();
    findButton.remove();
    if (scrollBound) stream.flow.removeEventListener('scroll', onScroll);
    stream.root.remove?.();
  }

  return {
    root: stream.root,
    get disposed() { return disposed; },
    get units() { return units; },
    setDocument,
    activate,
    deactivate,
    cancel,
    refresh,
    exportZip,
    togglePause,
    isOn: () => on,
    isActive: () => active,
    canTranslate: () => Boolean(probe.ok),
    get flow() { return stream.flow; },
    get mode() { return fullShow; },
    get active() { return active; },
    get on() { return on; },
    get fontSize() { return currentFontSize(); },
    captureAnchor,
    restoreAnchor,
    setFontSize,
    adjustFontSize: (delta) => setFontSize(currentFontSize() + delta),
    subscribeState(fn) { stateListeners.add(fn); return () => stateListeners.delete(fn); },
    showMode: () => fullShow,
    setMode(v) {
      if (!on) {
        if (!probe.ok) { notify(probe.reason || T.unsupported); return; }
        active = true;
        turnOn(v);
      } else setMode(v);
    },
    toggle() {
      if (!probe.ok) { notify(probe.reason || T.unsupported); return; }
      if (on) setMode(fullShow === 'src' || fullShow === 'both' ? 'zh' : 'src');
      else { active = true; turnOn(); }
    },
    allowBoth(v) { allowBothFlag = Boolean(v); },
    canBoth: () => allowBothFlag && srcKind === 'pdf',
    hasUnits: () => Boolean(on && units.length && units.some((u) => u.el)),
    progress: progressNow,
    texState: () => texBuilder.state(),
    openFig: (src) => figures.openFig(src),
    getState: () => ({ on, mode: fullShow, mark: captureAnchor() }),
    applyState,
    applyMark(mark, opts = {}) {
      if (!on || !mark) return Promise.resolve(false);
      return restoreAnchor(mark, true, typeof opts === 'function' ? opts : opts.stillValid);
    },
    syncPdfParagraphs(original, pdfView, from) {
      return syncPdfParagraphs({ units, flow: stream.flow, original, pdfView, textByPage, from });
    },
    pdfPosition: () => flowPos(units, stream.flow),
    placePage(p) {
      if (!on || !p || !Number.isFinite(p.page) || fullShow === 'src') return false;
      return placeFlow(units, stream.flow, p);
    },
    placeSig(at) {
      if (!on || !at || !at.sig || fullShow === 'src') return false;
      return placeFlowSig(units, stream.flow, at);
    },
    relayout: () => { if (on) mergedHooks.relayout(); },
    pageReady: (n) => { if (on) mergedHooks.pageReady(n); },
    suspend: () => mergedHooks.suspend(),
    resume: () => mergedHooks.resume(),
    ANCHOR: READING_ANCHOR,
    dispose,
  };
}
