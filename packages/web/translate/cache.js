// Translation cache: content-hashed keys, the two-stage envelope and a two-tier client (server
// sqlite through POST /api/tr/cache first, browser localStorage as the offline second tier).
// Keys hash the content (paragraph text, or page number + neighbour hashes + page text layer), so
// an edited file invalidates exactly the changed units and reopening hits 100% with no requests.
import { classifyApiResult, KeyedWriteQueue } from '../shared/api.js';
import { canonS1, parseEnBlocks, repairStageTwo, slotsMovedSinceV7, stageOneError, stageTwoCacheError } from './stages.js';

/** Cache schema version; part of every key. 6: stage 1 transcribes one page with no neighbour context. */
export const CACHE_VERSION = 6;
/**
 * Stage-2 version stored in the envelope; a mismatch keeps stage 1 and re-runs only stage 2. 8: a cut
 * sentence skips every equation, table and figure up to its rest; 7 still counts on pages without one.
 */
export const STAGE2_VERSION = 8;
/** Translation target sent to the server and embedded in keys. */
export const TRANSLATE_TARGET = 'zh-Hans';
const CACHE_MODEL = 'im-model';
const CACHE_PATH = '/api/tr/cache';
const LOCAL_PREFIX = 'tp:';
const LOCAL_TS_RE = /"t":(\d+)\}$/;
const EVICT_RETRY_MS = 5000;

const hasText = (value) => typeof value === 'string' && value.trim() !== '';

/** cyrb53 string hash in base 36 (synchronous; the lookup sits on the render path). */
export function hashText(s) {
  let h1 = 0xdeadbeef;
  let h2 = 0x41c6ce57;
  const str = String(s);
  for (let i = 0; i < str.length; i++) {
    const ch = str.charCodeAt(i);
    h1 = Math.imul(h1 ^ ch, 2654435761);
    h2 = Math.imul(h2 ^ ch, 1597334677);
  }
  h1 = Math.imul(h1 ^ (h1 >>> 16), 2246822507) ^ Math.imul(h2 ^ (h2 >>> 13), 3266489909);
  h2 = Math.imul(h2 ^ (h2 >>> 16), 2246822507) ^ Math.imul(h1 ^ (h1 >>> 13), 3266489909);
  return (4294967296 * (2097151 & h2) + (h1 >>> 0)).toString(36);
}

/** Cache key of a unit's key body: `tp:<version>:<target>:<model>:<hash>`. */
export function cacheKey(text) {
  return `${LOCAL_PREFIX}${CACHE_VERSION}:${TRANSLATE_TARGET}:${CACHE_MODEL}:${hashText(text)}`;
}

const validCut = (cut) => (Array.isArray(cut) && cut.length === 2 && cut.every((n) => Number.isSafeInteger(n) && n >= 0)
  ? cut : null);

/**
 * Serialize a page envelope {v,s2v,en,zh,ov,ovt,refplan?,cut?} exactly as the server stores it. `cut`
 * ([block, at]) is where this page's continued sentence was split off; like the overfill text it
 * depends on the neighbouring page, so it is stored rather than re-derived.
 */
export function packEnv({ en = '', zh = '', ov = 0, ovt = '', refplan, cut } = {}) {
  return JSON.stringify({ v: CACHE_VERSION, s2v: STAGE2_VERSION, en: en || '', zh: zh || '',
    ov: ov || 0, ovt: ovt || '', refplan: Array.isArray(refplan) ? refplan : undefined, cut: validCut(cut) || undefined });
}

function parseEnvelope(raw) {
  if (typeof raw !== 'string') return raw;
  try { return JSON.parse(raw); } catch { return null; }
}

/**
 * Decode a page envelope. Stage 1 is reusable when v matches and `en` carries the `@@B` protocol;
 * stage 2 is kept when s2v is current, with a dropped closing `$` put back from the source.
 * Returns {valid, stage1, stage2, version, s2v, ov, ovt, refplan, cut, reason}.
 */
export function unpackEnv(raw, { expectedS1Version = CACHE_VERSION, expectedS2Version = STAGE2_VERSION, equationLabels } = {}) {
  const out = { valid: false, stage1: '', stage2: '', version: null, s2v: null, ov: 0, ovt: '', refplan: null,
    cut: null, reason: 'invalid-envelope' };
  const env = parseEnvelope(raw);
  if (!env || typeof env !== 'object' || Array.isArray(env)) return out;
  if (Number.isSafeInteger(env.s2v) && env.s2v >= 0) out.s2v = env.s2v;
  if (!Number.isSafeInteger(env.v) || env.v <= 0 || env.v !== expectedS1Version) return { ...out, reason: 'envelope-version' };
  out.version = env.v;
  if (!hasText(env.en)) return { ...out, reason: 'invalid-stage1' };
  if (!/^@@B$/m.test(env.en)) return { ...out, reason: 'bad-protocol' };
  // Stage-2 display math is restored from Stage 1 by pairUp at paint/export time. Keep the cached
  // Chinese slots as-is apart from their existing validation/repair; their ids haven't changed.
  const stage1 = canonS1(env.en, equationLabels);
  const s1Err = stageOneError(stage1);
  if (s1Err) return { ...out, reason: s1Err };
  out.valid = true;
  out.stage1 = stage1;
  out.ov = Number(env.ov) || 0;
  out.ovt = typeof env.ovt === 'string' ? env.ovt : '';
  out.refplan = Array.isArray(env.refplan) ? env.refplan.filter((i) => Number.isInteger(i) && i >= 0) : null;
  out.cut = validCut(env.cut);
  if (env.zh === '' || env.zh === undefined) return { ...out, reason: 'stage1-only' };
  const current = out.s2v === expectedS2Version || (out.s2v === 7 && expectedS2Version === 8
    && !slotsMovedSinceV7(parseEnBlocks(env.en), parseEnBlocks(stage1)));
  if (!current || !(out.s2v > 0)) return { ...out, reason: 'stage2-version' };
  if (!hasText(env.zh)) return { ...out, reason: 'invalid-stage2' };
  const zh = repairStageTwo(stage1, env.zh, out);
  const s2Err = stageTwoCacheError(stage1, zh, out);
  if (s2Err) return { ...out, reason: s2Err };
  return { ...out, stage2: zh, reason: null };
}

function invalidCacheRequest(error) {
  return { ...classifyApiResult(null), kind: 'validation', error };
}

/**
 * Two-tier translation cache client. `storage` is the localStorage-like second tier (optional);
 * server writes are serialized per key so a stage-1 write can never land after the stage-2 write of
 * the same page. A source generation fences writes from producers that started before a purge.
 * `onError(result)` sees failed server reads/writes (the cache never blocks translation).
 */
export function createTranslationCacheClient({ api, storage = null, queue = new KeyedWriteQueue(), now = Date.now,
  onError = null } = {}) {
  let maintenance = null;
  let sourceGeneration = 0;
  let evictSkipUntil = 0;
  const report = (result) => { if (!result?.ok) onError?.(result); return result; };

  function getLocal(key) {
    try {
      const raw = storage?.getItem(key);
      if (!raw) return null;
      const value = JSON.parse(raw).z;
      return typeof value === 'string' ? value : null;
    } catch { return null; }
  }

  // Quota full: evict the oldest 25% of translation entries once, then give up for this write.
  function setLocal(key, value) {
    if (!storage) return false;
    const t = now();
    const val = JSON.stringify({ z: value, t });
    try {
      storage.setItem(key, val);
      return true;
    } catch {
      if (t < evictSkipUntil) return false;
      try {
        const items = [];
        for (let i = 0; i < storage.length; i++) {
          const k = storage.key(i);
          if (!k || !k.startsWith(LOCAL_PREFIX)) continue;
          const raw = storage.getItem(k) || '';
          const m = LOCAL_TS_RE.exec(raw);
          let ts = m ? Number(m[1]) || 0 : 0;
          if (!m) { try { ts = JSON.parse(raw).t || 0; } catch { ts = 0; } }
          items.push([k, ts]);
        }
        items.sort((a, b) => a[1] - b[1]);
        for (const [k] of items.slice(0, Math.ceil(items.length * 0.25))) storage.removeItem(k);
        storage.setItem(key, val);
        return true;
      } catch {
        evictSkipUntil = t + EVICT_RETRY_MS;
        return false;
      }
    }
  }

  function deleteLocal(key) {
    try { storage?.removeItem(key); } catch { /* storage unavailable: nothing cached locally */ }
  }

  /** One batched server read tagged with the file path; failures count as misses. Returns {key: value}. */
  async function fetchServer(keys, { src = '' } = {}) {
    const wanted = [...new Set((keys ?? []).filter(hasText))];
    if (!wanted.length) return {};
    const result = report(await api.postJson(CACHE_PATH, { get: wanted, src: typeof src === 'string' ? src : '' }));
    const hits = result.ok && result.data && typeof result.data.hits === 'object' ? result.data.hits : {};
    const out = {};
    for (const k of wanted) if (typeof hits?.[k] === 'string' && hits[k]) out[k] = hits[k];
    return out;
  }

  async function write(key, value, src, sourceGen) {
    if (sourceGen !== sourceGeneration) return invalidCacheRequest('stale-source-generation');
    while (maintenance && sourceGen === sourceGeneration) await maintenance;
    if (sourceGen !== sourceGeneration) return invalidCacheRequest('stale-source-generation');
    setLocal(key, value);
    const item = { k: key, v: value, src };
    return queue.enqueue(key, async () => report(await api.postJson(CACHE_PATH, { put: [item] })));
  }

  const sourceTag = (src) => {
    if (src === undefined || src === null) return '';
    return typeof src === 'string' ? src : null;
  };

  /** Write a page envelope (stage-1-only or complete) to both tiers, tagged with the file path. */
  async function putPage(key, envelope, { sourceGen = sourceGeneration, src } = {}) {
    if (sourceGen !== sourceGeneration) return invalidCacheRequest('stale-source-generation');
    if (!hasText(key)) return invalidCacheRequest('Expected a cache key.');
    const env = parseEnvelope(envelope);
    const { valid, stage1, stage2, reason, ov, ovt, refplan, cut } = unpackEnv(env);
    if (!valid || (reason !== null && reason !== 'stage1-only')) return invalidCacheRequest(reason);
    if (env.s2v !== STAGE2_VERSION) return invalidCacheRequest('stage2-version');
    const source = sourceTag(src ?? env.src);
    if (source === null) return invalidCacheRequest('Invalid cache source.');
    return write(key, packEnv({ en: stage1, zh: stage2, ov, ovt, refplan: refplan ?? undefined, cut }), source, sourceGen);
  }

  /**
   * Compare-and-swap one cached page entry (update to a validated envelope, or delete when
   * `envelope` is null) only if the stored value still equals `expected`.
   */
  async function replacePage(key, envelope, { expected, sourceGen = sourceGeneration, src } = {}) {
    if (sourceGen !== sourceGeneration) return invalidCacheRequest('stale-source-generation');
    if (!hasText(key) || typeof expected !== 'string') return invalidCacheRequest('Expected a cache key and expected value.');
    const source = sourceTag(src);
    if (source === null) return invalidCacheRequest('Invalid cache source.');
    let nextValue = null;
    if (envelope !== null) {
      const env = parseEnvelope(envelope);
      const { valid, stage1, stage2, reason, ov, ovt, refplan, cut } = unpackEnv(env);
      if (!valid || (reason !== null && reason !== 'stage1-only')) return invalidCacheRequest(reason);
      if (env.s2v !== STAGE2_VERSION) return invalidCacheRequest('stage2-version');
      nextValue = packEnv({ en: stage1, zh: stage2, ov, ovt, refplan: refplan ?? undefined, cut });
    }
    while (maintenance && sourceGen === sourceGeneration) await maintenance;
    if (sourceGen !== sourceGeneration) return invalidCacheRequest('stale-source-generation');
    const curLocal = getLocal(key);
    if (curLocal === expected) {
      if (nextValue === null) deleteLocal(key);
      else setLocal(key, nextValue);
    }
    return queue.enqueue(key, async () => report(await api.postJson(CACHE_PATH, {
      replace: { k: key, v: nextValue, expected, src: source },
    })));
  }

  /** Write a plain-text unit translation to both tiers, tagged with the file path. */
  async function putText(key, text, { sourceGen = sourceGeneration, src } = {}) {
    if (sourceGen !== sourceGeneration) return invalidCacheRequest('stale-source-generation');
    if (!hasText(key) || !hasText(text)) return invalidCacheRequest('Expected a cache key and text.');
    const source = sourceTag(src);
    if (source === null) return invalidCacheRequest('Invalid cache source.');
    return write(key, text, source, sourceGen);
  }

  function flushBeforePurge(key) {
    sourceGeneration++;
    return key === undefined ? queue.drain() : queue.drain(key);
  }

  function maintain(operation, source, keys, sourceGen) {
    const run = (maintenance ?? Promise.resolve()).then(async () => {
      await queue.drain();
      if (sourceGen !== undefined && sourceGen !== sourceGeneration) return invalidCacheRequest('stale-source-generation');
      return report(await api.postJson(CACHE_PATH, { [operation]: { src: source, keys } }));
    });
    const tail = run.then(() => undefined, () => undefined);
    maintenance = tail;
    void tail.then(() => { if (maintenance === tail) maintenance = null; });
    return run;
  }

  /** Delete these keys locally, fence old producers, drain admitted writes, then purge src + keys on the server. */
  async function purge(source, keys = []) {
    if (!hasText(source) || !Array.isArray(keys) || !Array.from(keys).every(hasText)) {
      return invalidCacheRequest('Expected a source and an array of cache keys.');
    }
    for (const k of keys) deleteLocal(k);
    sourceGeneration++;
    return maintain('purge', source, [...new Set(keys)]);
  }

  async function reconcile(source, validKeys, proof) {
    if (!hasText(source) || !Array.isArray(validKeys) || !validKeys.length || !Array.from(validKeys).every(hasText)) {
      return invalidCacheRequest('Reconciliation requires a source and a nonempty keep set.');
    }
    const { complete, sourceGen } = proof ?? {};
    if (complete !== true || sourceGen !== sourceGeneration) {
      return invalidCacheRequest('Reconciliation requires a complete scan of the current source generation.');
    }
    return maintain('reconcile', source, [...new Set(validKeys)], sourceGen);
  }

  return {
    getLocal, setLocal, deleteLocal, fetchServer, putPage, replacePage, putText, flushBeforePurge, purge, reconcile,
    drain: () => queue.drain(),
    get sourceGeneration() { return sourceGeneration; },
  };
}
