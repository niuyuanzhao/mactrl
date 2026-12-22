// Translation module entry (loaded by the shell when the translate bundle is enabled): re-exports
// the prose checks and cache client, and owns the PDF.js canvas job coordinator used to render the
// fixed-width stage-1 page images.
export { checkableProse, checkBlocksProse } from './prose.js';
export { cacheKey, createTranslationCacheClient, hashText, packEnv, unpackEnv } from './cache.js';

/** Render one PDF page onto a fresh canvas (optional white fill, text-free ink base, DPR/crop). */
export async function renderPdfPageCanvas({
  document: pdfDoc, pageNumber, width, renderText = true, fillWhite = false,
  willReadFrequently = false, scale = null, crop = null, doc = globalThis.document,
}) {
  if (!pdfDoc || !doc?.createElement) return null;
  const page = await pdfDoc.getPage(pageNumber);
  const v1 = page.getViewport({ scale: 1 });
  const s = Number.isFinite(scale) && scale > 0 ? scale : width / v1.width;
  const vp = page.getViewport(crop
    ? { scale: s, offsetX: -((v1.width * crop.left) / 100) * s, offsetY: -((v1.height * crop.top) / 100) * s }
    : { scale: s });
  const canvas = doc.createElement('canvas');
  canvas.width = Math.round(crop ? ((v1.width * crop.width) / 100) * s : vp.width);
  canvas.height = Math.round(crop ? ((v1.height * crop.height) / 100) * s : vp.height);
  const ctx = willReadFrequently ? canvas.getContext('2d', { willReadFrequently: true }) : canvas.getContext('2d');
  if (ctx) {
    if (fillWhite) { ctx.fillStyle = '#fff'; ctx.fillRect?.(0, 0, canvas.width, canvas.height); }
    if (!renderText) { ctx.fillText = () => {}; ctx.strokeText = () => {}; }
  }
  await page.render({ canvasContext: ctx, viewport: vp }).promise;
  return canvas;
}

/** Coordinate PDF.js page rendering with per-profile concurrency, generation fencing, and source leases. */
export function createPdfCanvasRenderer({ renderPage, maxConcurrency = 2, document: domDoc = null }) {
  if (!Number.isSafeInteger(maxConcurrency) || maxConcurrency < 1) throw new TypeError('Expected a positive render concurrency.');
  const renderImpl = typeof renderPage === 'function' ? renderPage : (job) => renderPdfPageCanvas({ ...job, doc: domDoc ?? globalThis.document });
  let generation = 0;
  let document = null;
  let controller = new AbortController();
  const pending = new Map();
  const profiles = new Map();

  function setDocument(nextDocument) {
    const previous = controller;
    document = nextDocument ?? null;
    pending.clear();
    controller = new AbortController();
    const nextGeneration = ++generation;
    for (const profile of profiles.values()) for (const entry of profile.waiting.splice(0)) entry.resolve(null);
    previous.abort();
    return nextGeneration;
  }

  function finishRender(entry, profileKey, profile, { canvas, failure }) {
    profile.active--;
    if (pending.get(entry.key) === entry.promise) pending.delete(entry.key);
    pumpProfile(profileKey, profile);
    if (profile.active === 0) profiles.delete(profileKey);
    if (entry.job.generation !== generation) { if (canvas) canvas.width = canvas.height = 0; entry.resolve(null); }
    else if (failure) entry.reject(failure.error);
    else entry.resolve(canvas);
  }

  function pumpProfile(profileKey, profile) {
    while (profile.active < profile.limit && profile.waiting.length) {
      const entry = profile.waiting.shift();
      profile.active++;
      Promise.resolve().then(() => (entry.job.signal.aborted ? null : renderImpl(entry.job))).then(
        (canvas) => finishRender(entry, profileKey, profile, { canvas }),
        (error) => finishRender(entry, profileKey, profile, { failure: { error } }),
      );
    }
  }

  function renderPageCanvas(pageNumber, {
    width = 850, renderText = false, profile: profileName = null, fillWhite = false,
    willReadFrequently = false, scale = null, crop = null, concurrency = maxConcurrency,
  } = {}) {
    if (!Number.isSafeInteger(pageNumber) || pageNumber < 1 || !Number.isSafeInteger(width) || width < 1 || typeof renderText !== 'boolean') {
      return Promise.reject(new TypeError('Expected a positive page number, width, and boolean text flag.'));
    }
    if (!document) return Promise.resolve(null);
    const profileKey = profileName ? String(profileName) : `${width}:${renderText}`;
    const cropKey = crop ? `:${crop.left},${crop.top},${crop.width},${crop.height}:${scale ?? ''}` : '';
    const key = `${pageNumber}:${profileKey}${cropKey}`;
    if (pending.has(key)) return pending.get(key);
    const limit = Number.isSafeInteger(concurrency) && concurrency >= 1 ? concurrency : maxConcurrency;
    const profile = profiles.get(profileKey) ?? { active: 0, waiting: [], limit };
    profiles.set(profileKey, profile);
    const job = { document, pageNumber, width, renderText, profile: profileName, fillWhite, willReadFrequently, scale, crop, generation, signal: controller.signal };
    const work = Promise.withResolvers();
    pending.set(key, work.promise);
    profile.waiting.push({ key, job, ...work });
    pumpProfile(profileKey, profile);
    return work.promise;
  }

  /** Render one page from a separately owned PDF document and destroy it in `finally`. */
  async function renderSourceLease(openPdf, { pageNumber = 1, width = 850, dpr = 1, doc = domDoc ?? globalThis.document } = {}) {
    const pdfDoc = await openPdf();
    if (!pdfDoc) return null;
    try {
      const page = await pdfDoc.getPage(pageNumber);
      const vp = page.getViewport({ scale: (width / page.getViewport({ scale: 1 }).width) * dpr });
      const canvas = doc.createElement('canvas');
      canvas.width = vp.width;
      canvas.height = vp.height;
      await page.render({ canvasContext: canvas.getContext('2d'), viewport: vp }).promise;
      return canvas;
    } finally {
      try { await Promise.resolve(pdfDoc.destroy?.()).catch(() => {}); } catch { /* destroy optional */ }
    }
  }

  return { get generation() { return generation; }, setDocument, renderPageCanvas, renderSourceLease };
}
