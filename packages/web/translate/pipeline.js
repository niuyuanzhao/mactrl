// Translation module entry (loaded by the shell when the translate bundle is enabled): re-exports
// the prose checks and cache client, and owns the PDF.js canvas job coordinator used to render the
// fixed-width stage-1 page images.
export { checkableProse, checkBlocksProse } from './prose.js';
export { cacheKey, createTranslationCacheClient, hashText, packEnv, unpackEnv } from './cache.js';

export function createPdfCanvasRenderer({ renderPage, maxConcurrency = 2 }) {
  if (!Number.isSafeInteger(maxConcurrency) || maxConcurrency < 1) {
    throw new TypeError('Expected a positive render concurrency.');
  }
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
    for (const profile of profiles.values()) {
      for (const entry of profile.waiting.splice(0)) entry.resolve(null);
    }
    previous.abort();
    return nextGeneration;
  }

  function finishRender(entry, profileKey, profile, { canvas, failure }) {
    profile.active--;
    if (pending.get(entry.key) === entry.promise) pending.delete(entry.key);
    pumpProfile(profileKey, profile);
    if (profile.active === 0) profiles.delete(profileKey);
    // Settle the caller's promise here, without a chained promise after the fence.
    if (entry.job.generation !== generation) {
      if (canvas) canvas.width = canvas.height = 0;
      entry.resolve(null);
    } else if (failure) {
      entry.reject(failure.error);
    } else {
      entry.resolve(canvas);
    }
  }

  function pumpProfile(profileKey, profile) {
    while (profile.active < maxConcurrency && profile.waiting.length) {
      const entry = profile.waiting.shift();
      profile.active++;
      Promise.resolve().then(() => entry.job.signal.aborted ? null : renderPage(entry.job)).then(
        (canvas) => finishRender(entry, profileKey, profile, { canvas }),
        (error) => finishRender(entry, profileKey, profile, { failure: { error } }),
      );
    }
  }

  function renderPageCanvas(pageNumber, { width = 850, renderText = false } = {}) {
    if (!Number.isSafeInteger(pageNumber) || pageNumber < 1 || !Number.isSafeInteger(width) ||
        width < 1 || typeof renderText !== 'boolean') {
      return Promise.reject(new TypeError('Expected a positive page number, width, and boolean text flag.'));
    }
    if (!document) return Promise.resolve(null);
    const profileKey = `${width}:${renderText}`;
    const key = `${pageNumber}:${profileKey}`;
    if (pending.has(key)) return pending.get(key);
    const profile = profiles.get(profileKey) ?? { active: 0, waiting: [] };
    profiles.set(profileKey, profile);
    const job = { document, pageNumber, width, renderText, generation, signal: controller.signal };
    const work = Promise.withResolvers();
    pending.set(key, work.promise);
    profile.waiting.push({ key, job, ...work });
    pumpProfile(profileKey, profile);
    return work.promise;
  }

  return { setDocument, renderPageCanvas };
}
