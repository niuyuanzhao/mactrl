// Translation queue: one queue per document, two job shapes. 'page' jobs (PDF) send one page per
// request through stage 1 (page image + text layer -> English blocks) and stage 2 (blocks ->
// Chinese); 'text' jobs send up to 8 paragraphs per stage-0 request. Concurrency is a counter
// (3 and 3, below the server's 6-way semaphores so interactive requests keep free connections).
// Cache hits skip the network: a complete page envelope paints at once, a stage-1-only envelope
// re-runs just stage 2. A 503 marks the queue dead once; cancel() aborts every request in flight.
import { TRANSLATE_TARGET, cacheKey, packEnv, unpackEnv } from './cache.js';
import {
  canonS1, checkPageProse, foldCont, neighbour, pageBlocks, pageSeam, parseEnBlocks, proseSendIds, referenceMask,
  replyBlocks, s1Ctx, seamAfter, seamHeadIdx, seamTailIdx, slotOf, zhStream,
} from './stages.js';

export const QUEUE_LIMITS = Object.freeze({ batch: 8, textConcurrency: 3, pageConcurrency: 3 });
const TRANSLATE_PATH = '/api/translate';
// Above the server's 150 s upstream timeout; the legacy client had no client-side bound.
const REQUEST_TIMEOUT_MS = 240000;

/** Memoized cache key of a unit's content key body. */
export function unitCacheKey(u) {
  if (!u?.ckey) return null;
  if (u.cacheKeyFor !== u.ckey) {
    u.cacheKey = cacheKey(u.ckey);
    u.cacheKeyFor = u.ckey;
  }
  return u.cacheKey;
}

/**
 * Create a queue. `pages()` returns the ordered page units (neighbour context, reference mask);
 * `src()` the current file path for cache tagging; `onDone(u, res)` receives {ok, text} (text) or
 * {ok, en, zh} / {ok:false, stage?, error, en?} (page); `onProgress()` fires on queue changes.
 */
export function createTranslationQueue({
  api, cache, mode = 'text', pages = () => [], src = () => '', onDone, onProgress = () => {}, target = TRANSLATE_TARGET,
} = {}) {
  if (!api || typeof api.postJson !== 'function' || !cache) throw new TypeError('Expected an API client and a cache client.');
  const abort = new AbortController();
  let pending = [];
  let inflight = 0;
  let dead = false;
  const tag = () => { const s = src(); return typeof s === 'string' ? s : ''; };

  function useHit(u, raw) {
    if (mode !== 'page') {
      u.hit = true;
      onDone(u, { ok: true, text: raw });
      return true;
    }
    const env = unpackEnv(raw);
    if (!env.valid) return false;
    u.en = env.stage1;
    u.cut = env.cut;
    u.ovLen = env.ov;
    u.ovText = env.ovt;
    u.refplan = env.refplan;
    if (!env.stage2) return false;
    let zh = env.stage2;
    const blocks = pageBlocks(u);
    const keep = referenceMask(pages(), u, blocks);
    if (keep.size === blocks.length) {
      const { send } = foldCont(blocks, keep);
      u.refplan = [...keep];
      zh = zhStream(new Map(send.map((b, i) => [i + 1, b])));
    }
    u.hit = true;
    onDone(u, { ok: true, en: env.stage1, zh });
    return true;
  }

  async function enqueue(list, skipCache) {
    const fresh = [];
    for (const u of list) {
      if (u.enqueued || u.retryingStageTwo) continue;
      u.enqueued = true;
      const hit = !skipCache && cache.getLocal(unitCacheKey(u));
      if (hit && useHit(u, hit)) continue;
      fresh.push(u);
    }
    if (fresh.length && !skipCache) {
      const hits = await cache.fetchServer(fresh.map(unitCacheKey), { src: src() });
      if (abort.signal.aborted) return;
      for (let i = fresh.length - 1; i >= 0; i--) {
        const u = fresh[i];
        const v = hits[unitCacheKey(u)];
        if (!v) continue;
        cache.setLocal(unitCacheKey(u), v);
        if (useHit(u, v)) fresh.splice(i, 1);
      }
    }
    if (!fresh.length) { onProgress(); return; }
    pending.push(...fresh);
    onProgress();
    pump();
  }

  /** Remove not-yet-sent units and allow them to re-enqueue later (in-flight requests are kept). */
  function remove(list) {
    const drop = new Set(list);
    const kept = [];
    for (const u of pending) {
      if (drop.has(u)) u.enqueued = false;
      else kept.push(u);
    }
    pending = kept;
    onProgress();
  }

  function pump() {
    if (dead) return;
    const cap = mode === 'page' ? QUEUE_LIMITS.pageConcurrency : QUEUE_LIMITS.textConcurrency;
    while (inflight < cap && pending.length) void worker();
  }

  /** One POST /api/translate. Returns {dead:true} on 503 or {res}; throws on auth, HTTP and network failures. */
  async function post(body) {
    const r = await api.postJson(TRANSLATE_PATH, body, { signal: abort.signal, timeoutMs: REQUEST_TIMEOUT_MS });
    if (r.kind === 'auth') throw new Error('reauth');
    if (r.status === 503) return { dead: true };
    if (!r.ok) throw new Error(r.error || `HTTP ${r.status}`);
    return { res: (Array.isArray(r.data?.results) ? r.data.results[0] : null) || { ok: false, error: 'missing' } };
  }

  async function stageOneOnce(u) {
    const r1 = await post({ ...(await u.body()), stage: 1 });
    if (r1.dead) return { dead: true };
    if (!r1.res.ok) return { error: r1.res.error };
    if (!/^@@B$/m.test(String(r1.res.text || ''))) return { error: 'bad_protocol' };
    u.en = canonS1(r1.res.text);
    void cache.putPage(unitCacheKey(u), packEnv({ en: u.en }), { src: tag() });
    return { ok: true };
  }

  // One stage-1 run per page at a time: a neighbour may need this page's stage 1 as context.
  function stageOne(u) {
    if (u.en) return Promise.resolve({ ok: true });
    if (u.s1) return u.s1;
    u.s1 = stageOneOnce(u).finally(() => { u.s1 = null; });
    return u.s1;
  }

  async function ensureEn(p) {
    if (!p || p.en) return;
    const key = unitCacheKey(p);
    const raw = cache.getLocal(key) || (await cache.fetchServer([key], { src: src() }))[key];
    if (raw) {
      const env = unpackEnv(raw);
      if (env.valid) { p.en = env.stage1; if (!Array.isArray(p.cut)) p.cut = env.cut; return; }
    }
    if (abort.signal.aborted || dead) return;
    // Neighbour context is optional: on failure the text layer stands in.
    await stageOne(p).catch(() => null);
  }

  async function pageTwoStage(u) {
    const r = await stageOne(u);
    if (r.dead) return { dead: true };
    if (r.error) return { res: { ok: false, stage: 1, error: r.error } };
    const all = pages();
    const own = parseEnBlocks(u.en);
    if (!own.length) return { res: { ok: false, stage: 1, error: 'no_blocks' } };
    // Seams are read off both pages' labelled stage-1 blocks; a neighbour's stage 1 is awaited only
    // when this page's own edge could carry a sentence across the break.
    const prev = neighbour(all, u, -1);
    const next = neighbour(all, u, 1);
    const ownKeep = referenceMask(all, u, own);
    const ownTail = seamTailIdx(own, ownKeep);
    if (prev && seamHeadIdx(own, ownKeep) >= 0) await ensureEn(prev);
    if (next && ownTail >= 0 && seamAfter(own[ownTail])) await ensureEn(next);
    if (abort.signal.aborted) return { res: { ok: false, error: 'aborted' } };
    const edgeOf = (p) => (p && p.en ? parseEnBlocks(p.en) : null);
    const prevBlocks = edgeOf(prev);
    const before = prevBlocks ? pageSeam(prevBlocks, referenceMask(all, prev, prevBlocks), own, ownKeep) : null;
    u.cut = before ? [before.head, before.at] : null;
    const blocks = pageBlocks(u);
    const keep = referenceMask(all, u, blocks);
    const { send, plan } = foldCont(blocks, keep);
    const held = new Map();
    for (const p of plan) if (p.kind === 'plain' && keep.has(p.i)) held.set(p.sendIdx + 1, blocks[p.i]);
    // Overfill: the next page's continued sentence, exactly, rides on the slot of this page's seam tail.
    const nextBlocks = edgeOf(next);
    const after = nextBlocks ? pageSeam(blocks, keep, nextBlocks, referenceMask(all, next, nextBlocks)) : null;
    const slot = after ? slotOf(plan, after.tail) : null;
    const overlap = slot && !held.has(slot.sendIdx + 1) ? after.cont : '';
    if (overlap) send[slot.sendIdx] = `${send[slot.sendIdx]} ${overlap}`;
    u.ovLen = overlap ? overlap.length + 1 : 0;
    u.ovText = overlap;
    const ctx = s1Ctx(all, u);
    const firstPlan = plan[0];
    const lastPlan = plan[plan.length - 1];
    if (firstPlan && firstPlan.kind === 'plain' && keep.has(firstPlan.i)) ctx.before = '';
    if (lastPlan && lastPlan.kind === 'plain' && keep.has(lastPlan.i)) ctx.after = '';
    const ids = send.map((_, i) => i + 1).filter((id) => !held.has(id));
    let text = zhStream(held);
    u.refplan = [...keep];
    if (ids.length) {
      const sendIds = (wanted) => post({ stage: 2, blocks: wanted.map((id) => send[id - 1]), target,
        ctx_before: ctx.before, ctx_after: ctx.after });
      const r2 = await sendIds(ids);
      if (r2.dead) return { dead: true };
      const failed = (error) => ({ res: { ok: false, stage: 2, error, en: u.en } });
      if (!r2.res.ok) return failed(r2.res.error);
      if (abort.signal.aborted) return failed('aborted');
      const restored = new Map(held);
      const merge = (wanted, raw) => {
        const got = replyBlocks(raw, wanted.length);
        wanted.forEach((id, i) => { if (got.has(i + 1)) restored.set(id, got.get(i + 1)); });
      };
      merge(ids, r2.res.text);
      let check = checkPageProse(all, u, blocks, restored, u.refplan);
      // Missing or echoed blocks are re-sent on their own once.
      if (check.miss.length) {
        const retryIds = check.allMissed ? ids : proseSendIds(check, check.miss);
        const retry = await sendIds(retryIds).catch(() => null);
        if (retry?.res?.ok) merge(retryIds, retry.res.text);
        if (abort.signal.aborted) return failed('aborted');
        check = checkPageProse(all, u, blocks, restored, u.refplan);
        if (check.allMissed) return failed('untranslated');
        for (const id of proseSendIds(check, check.miss)) restored.delete(id);
      }
      text = zhStream(restored);
    }
    void cache.putPage(unitCacheKey(u),
      packEnv({ en: u.en, zh: text, ov: u.ovLen, ovt: u.ovText, refplan: u.refplan, cut: u.cut }), { src: tag() });
    return { res: { ok: true, en: u.en, zh: text } };
  }

  function failAll(batch, error) {
    for (const u of batch) onDone(u, { ok: false, error });
    pending.length = 0;
  }

  async function runPage(u) {
    try {
      const out = await pageTwoStage(u);
      if (out.dead) {
        dead = true;
        failAll([u], 'unreachable');
        return false;
      }
      onDone(u, out.res);
    } catch (error) {
      if (abort.signal.aborted) return false;
      onDone(u, { ok: false, error: error?.message === 'reauth' ? 'reauth' : 'network' });
    }
    return true;
  }

  async function runText(batch) {
    let r;
    try {
      r = await api.postJson(TRANSLATE_PATH, { texts: batch.map((u) => u.text), target },
        { signal: abort.signal, timeoutMs: REQUEST_TIMEOUT_MS });
    } catch {
      r = { ok: false, kind: 'network', status: 0 };
    }
    if (abort.signal.aborted) return false;
    if (r.status === 503) { dead = true; failAll(batch, 'unreachable'); return false; }
    if (r.kind === 'auth') { failAll(batch, 'reauth'); return false; }
    if (!r.ok) { for (const u of batch) onDone(u, { ok: false, error: 'network' }); return true; }
    const results = Array.isArray(r.data?.results) ? r.data.results : [];
    batch.forEach((u, i) => {
      const res = results[i] || { ok: false, error: 'missing' };
      if (res.ok) void cache.putText(unitCacheKey(u), res.text, { src: tag() });
      onDone(u, res);
    });
    return true;
  }

  async function worker() {
    inflight++;
    try {
      while (pending.length && !abort.signal.aborted && !dead) {
        const batch = pending.splice(0, mode === 'page' ? 1 : QUEUE_LIMITS.batch);
        const more = mode === 'page' ? await runPage(batch[0]) : await runText(batch);
        if (!more) break;
        onProgress();
      }
    } finally {
      inflight--;
    }
  }

  return {
    add(list, skipCache = false) { void enqueue(list, skipCache); },
    remove,
    /** Drop every not-yet-sent unit (pause); returns them with enqueued reset. */
    clearPending() {
      const dropped = pending.splice(0);
      for (const u of dropped) u.enqueued = false;
      onProgress();
      return dropped;
    },
    post,
    cancel() { abort.abort(); pending.length = 0; },
    get signal() { return abort.signal; },
    get dead() { return dead; },
    get pendingCount() { return pending.length; },
    get inflight() { return inflight; },
    get mode() { return mode; },
  };
}
