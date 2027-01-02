// Translation queue: one queue per document, two job shapes. 'page' jobs (PDF) send one page per
// request through stage 1 (page image + text layer -> English blocks) and stage 2 (blocks ->
// Chinese); 'text' jobs send up to 8 paragraphs per stage-0 request. Concurrency is a counter
// (3 and 3, below the server's 6-way semaphores so interactive requests keep free connections).
// Cache hits skip the network: a complete page envelope paints at once, a stage-1-only envelope
// re-runs just stage 2. A 503 marks the queue dead once; cancel() aborts every request in flight.
import { closeInlineMath, divideTables, mathStructureError, normalizeMath } from '../shared/md-rules.js';
import { TRANSLATE_TARGET, cacheKey, packEnv, unpackEnv } from './cache.js';
import {
  CONT_ANY, CTX_CHARS, canonS1, checkPageProse, contClean, ctxClean, foldCont, maskDisplayMath, neighbour,
  pageBlocks, pageSeam, parseEnBlocks, parseZhBlocks, proseSendIds, pureDisplayBlock, referenceMask, replyBlocks,
  s1Ctx, seamAfter, seamHeadIdx, seamTailIdx, slotOf, stageOneError, unmaskDisplayMath, zhStream,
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
 * `retryBlock(u, index)` retries a zero-based original page block and publishes only a valid repair.
 */
export function createTranslationQueue({
  api, cache, mode = 'text', pages = () => [], src = () => '', onDone, onProgress = () => {}, target = TRANSLATE_TARGET,
} = {}) {
  if (!api || typeof api.postJson !== 'function' || !cache) throw new TypeError('Expected an API client and a cache client.');
  const abort = new AbortController();
  const { signal } = abort;
  const sourceGen = cache.sourceGeneration;
  const stageOnes = new WeakMap();
  let pending = [];
  let inflight = 0;
  let dead = false;
  const tag = () => { const s = src(); return typeof s === 'string' ? s : ''; };
  const stale = () => signal.aborted || sourceGen !== cache.sourceGeneration;

  function useHit(u, raw, { fromServer = false } = {}) {
    if (mode !== 'page') {
      if (fromServer) cache.setLocal?.(unitCacheKey(u), raw);
      u.hit = true;
      onDone(u, { ok: true, text: raw });
      return true;
    }
    const key = unitCacheKey(u);
    const env = unpackEnv(raw, { equationLabels: u.equationLabels });
    if (!env.valid) {
      if (fromServer && env.reason !== 'envelope-version') {
        void cache.replacePage?.(key, null, { expected: raw, src: tag(), sourceGen });
      } else if (!fromServer) {
        cache.deleteLocal?.(key);
      }
      return false;
    }
    u.en = env.stage1;
    u.cut = env.cut;
    u.ovLen = env.ov;
    u.ovText = env.ovt;
    u.refplan = env.refplan;
    if (!env.stage2) {
      const stageTwoCorrupt = env.reason !== 'stage1-only' && env.reason !== 'stage2-version';
      if (stageTwoCorrupt) {
        const bare = packEnv({ en: env.stage1 });
        if (fromServer) void cache.replacePage?.(key, bare, { expected: raw, src: tag(), sourceGen });
        else cache.setLocal?.(key, bare);
      } else if (fromServer) {
        cache.setLocal?.(key, raw);
      }
      return false;
    }
    if (fromServer) cache.setLocal?.(key, raw);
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
    if (stale()) return;
    const fresh = [];
    for (const u of list) {
      if (stale()) return;
      if (u.enqueued || u.retryingStageTwo) continue;
      u.enqueued = true;
      const hit = !skipCache && cache.getLocal(unitCacheKey(u));
      if (hit && useHit(u, hit, { fromServer: false })) continue;
      fresh.push(u);
    }
    if (fresh.length && !skipCache) {
      const hits = await cache.fetchServer(fresh.map(unitCacheKey), { src: src() });
      if (stale()) return;
      for (let i = fresh.length - 1; i >= 0 && !stale(); i--) {
        const u = fresh[i];
        const v = hits[unitCacheKey(u)];
        if (!v) continue;
        if (useHit(u, v, { fromServer: true })) fresh.splice(i, 1);
      }
    }
    if (stale()) return;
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
    if (dead || stale()) return;
    const cap = mode === 'page' ? QUEUE_LIMITS.pageConcurrency : QUEUE_LIMITS.textConcurrency;
    while (inflight < cap && pending.length) void worker();
  }

  /** One POST /api/translate. Returns {dead:true} on 503 or {res}; throws on auth, HTTP and network failures. */
  async function post(body) {
    const r = await api.postJson(TRANSLATE_PATH, body, { signal, timeoutMs: REQUEST_TIMEOUT_MS });
    if (r.kind === 'auth') throw new Error('reauth');
    if (r.status === 503) return { dead: true };
    if (!r.ok) throw new Error(r.error || `HTTP ${r.status}`);
    return { res: (Array.isArray(r.data?.results) ? r.data.results[0] : null) || { ok: false, error: 'missing' } };
  }

  async function stageOneOnce(u) {
    const body = await u.body();
    if (stale()) return { error: 'aborted' };
    let lastError = 'bad_protocol';
    for (let attempt = 0; attempt < 2; attempt++) {
      const r1 = await post({ ...body, stage: 1 });
      if (stale()) return { error: 'aborted' };
      if (r1.dead) return { dead: true };
      if (!r1.res.ok) {
        lastError = r1.res.error || 'stage1_failed';
        if (lastError === 'truncated' && attempt === 0) continue;
        return { error: lastError };
      }
      if (!/^@@B$/m.test(String(r1.res.text || ''))) {
        lastError = 'bad_protocol';
        if (attempt === 0) continue;
        return { error: lastError };
      }
      const en = canonS1(r1.res.text, u.equationLabels);
      const mathErr = stageOneError(en);
      if (mathErr) {
        lastError = mathErr;
        if (attempt === 0) continue;
        return { error: lastError };
      }
      u.en = en;
      void cache.putPage(unitCacheKey(u), packEnv({ en: u.en }), { src: tag(), sourceGen });
      return { ok: true };
    }
    return { error: lastError };
  }

  // One stage-1 run per page at a time: a neighbour may need this page's stage 1 as context.
  function stageOne(u) {
    if (u.en) return Promise.resolve({ ok: true });
    if (!stageOnes.has(u)) stageOnes.set(u, stageOneOnce(u).finally(() => stageOnes.delete(u)));
    return stageOnes.get(u);
  }

  async function ensureEn(p) {
    if (!p || p.en || stale() || dead) return;
    const key = unitCacheKey(p);
    const raw = cache.getLocal(key) || (await cache.fetchServer([key], { src: src() }))[key];
    if (stale() || dead) return;
    if (raw) {
      const env = unpackEnv(raw, { equationLabels: p.equationLabels });
      if (env.valid) { p.en = env.stage1; if (!Array.isArray(p.cut)) p.cut = env.cut; return; }
    }
    // Neighbour context is optional: on failure the text layer stands in.
    await stageOne(p).catch(() => null);
  }

  async function pageTwoStage(u) {
    const r = await stageOne(u);
    if (stale()) return {};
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
    if (stale()) return {};
    const prevBlocks = prev?.en ? parseEnBlocks(prev.en) : null;
    const before = prevBlocks ? pageSeam(prevBlocks, referenceMask(all, prev, prevBlocks), own, ownKeep) : null;
    u.cut = before ? [before.head, before.at] : null;
    return stageTwo(u, all, next);
  }

  async function stageTwo(u, all, next, blockIndex) {
    const repair = blockIndex !== undefined;
    const blocks = pageBlocks(u);
    const keep = repair && Array.isArray(u.refplan) ? new Set(u.refplan) : referenceMask(all, u, blocks);
    const { send, plan } = foldCont(blocks, keep);
    const held = new Map(
      plan
        .filter((p) => p.kind === 'plain' && (keep.has(p.i) || pureDisplayBlock(blocks[p.i])))
        .map((p) => [p.sendIdx + 1, keep.has(p.i) ? blocks[p.i] : normalizeMath(blocks[p.i])]),
    );
    const failed = (error) => ({ res: { ok: false, stage: 2, error, en: u.en } });
    const entry = repair ? slotOf(plan, blockIndex) : null;
    if (repair && (!entry || held.has(entry.sendIdx + 1))) return failed('no_plan_entry');

    const { en, cut, refplan: previousPlan } = u;
    const refplan = repair && Array.isArray(previousPlan) ? previousPlan : [...keep];
    const nextBlocks = next?.en ? parseEnBlocks(next.en) : null;
    const after = nextBlocks ? pageSeam(blocks, keep, nextBlocks, referenceMask(all, next, nextBlocks)) : null;
    const tail = slotOf(plan, repair ? seamTailIdx(blocks, keep) : after?.tail);
    const overlap = repair ? u.ovText : after?.cont;
    const overfillId = overlap && tail && !held.has(tail.sendIdx + 1) ? tail.sendIdx + 1 : null;
    if (!repair) Object.assign(u, { refplan, ovLen: overfillId ? overlap.length + 1 : 0, ovText: overfillId ? overlap : '' });

    const ctx = s1Ctx(all, u);
    const near = (i) => ctxClean(send[i].replace(CONT_ANY, ''));
    const lo = entry?.sendIdx ?? 0;
    const hi = entry?.sendIdx ?? send.length - 1;
    const before = lo > 0 ? near(lo - 1).slice(-CTX_CHARS) : held.has(lo + 1) ? '' : ctx.before;
    const afterText = hi + 1 < send.length ? near(hi + 1).slice(0, CTX_CHARS) : held.has(hi + 1) ? '' : ctx.after;
    const ids = repair ? [lo + 1] : send.map((_, i) => i + 1).filter((id) => !held.has(id));
    const slotSource = (id) => (id === overfillId ? `${send[id - 1]} ${overlap}` : send[id - 1]);
    const sendIds = async (wanted) => {
      const masks = wanted.map((id) => maskDisplayMath(slotSource(id), id));
      const out = await post({
        stage: 2, target, ctx_before: before, ctx_after: afterText, blocks: masks.map((m) => m.text),
      });
      return { ...out, masks };
    };
    const slotBad = new Set();
    const merge = (map, wanted, raw, masks) => {
      const got = replyBlocks(raw, wanted.length);
      wanted.forEach((id, i) => {
        slotBad.delete(id);
        if (!got.has(i + 1)) return;
        const source = slotSource(id);
        const unmasked = unmaskDisplayMath(got.get(i + 1), masks[i], source);
        if (!unmasked.ok) { slotBad.add(id); map.delete(id); return; }
        const zh = divideTables(closeInlineMath(source, unmasked.text));
        if (mathStructureError(contClean(source), contClean(zh))) {
          slotBad.add(id);
          map.delete(id);
          return;
        }
        map.set(id, zh);
      });
    };

    let restored = held;
    if (ids.length) {
      let first = await sendIds(ids);
      if (stale() || (repair && (!u.zh || u.retryingStageTwo || u.en !== en || u.cut !== cut))) return failed('aborted');
      if (first.dead) return { dead: true };
      if (!first.res.ok && first.res.error === 'truncated' && !repair) {
        first = await sendIds(ids);
        if (stale()) return failed('aborted');
        if (first.dead) return { dead: true };
      }
      if (!first.res.ok) return failed(first.res.error);
      merge(restored, ids, first.res.text, first.masks);
      if (repair) {
        if (!restored.has(ids[0])) return failed(slotBad.has(ids[0]) ? 'bad_math' : 'empty_zh');
        restored = new Map([...parseZhBlocks(u.zh), ...restored]);
      }
      const check = () => checkPageProse(all, u, blocks, restored, refplan);
      let status = check();
      const needRetry = [...new Set([...proseSendIds(status, status.miss), ...slotBad])];
      if (!repair && needRetry.length) {
        const retryIds = status.allMissed ? ids : needRetry;
        const retry = await sendIds(retryIds).catch(() => null);
        if (stale()) return failed('aborted');
        if (retry?.res?.ok) merge(restored, retryIds, retry.res.text, retry.masks);
        status = check();
      }
      const bad = [...new Set([
        ...proseSendIds(status, repair ? [...status.echoed, ...status.mathBad] : status.miss),
        ...slotBad,
      ])];
      const allFailed = !repair && (status.allMissed || (ids.length > 0 && bad.length >= ids.length && restored.size === held.size));
      if (repair ? bad.includes(ids[0]) : allFailed) {
        return failed((slotBad.size || status.mathBad.length) && !status.echoed.length ? 'bad_math' : 'untranslated');
      }
      for (const id of bad) restored.delete(id);
    }
    const zh = zhStream(restored);
    u.refplan = refplan;
    if (repair) u.zh = zh;
    void cache.putPage(unitCacheKey(u),
      packEnv({ en: u.en, zh, ov: u.ovLen, ovt: u.ovText, refplan, cut: u.cut }), { src: tag(), sourceGen });
    return { res: { ok: true, en: u.en, zh } };
  }

  async function retryBlock(u, index) {
    if (stale() || !u?.en || !u.zh || u.retryingStageTwo || !Number.isInteger(index)) return false;
    let out;
    try {
      out = await stageTwo(u, pages(), null, index);
    } catch {
      return false;
    }
    if (stale() || !out.res?.ok) return false;
    u.ovTaken = false;
    onDone(u, out.res);
    return true;
  }

  function failAll(batch, error) {
    for (const u of batch) onDone(u, { ok: false, error });
    pending.length = 0;
  }

  async function runPage(u) {
    try {
      const out = await pageTwoStage(u);
      if (stale()) return false;
      if (out.dead) {
        dead = true;
        failAll([u], 'unreachable');
        return false;
      }
      onDone(u, out.res);
    } catch (error) {
      if (stale()) return false;
      onDone(u, { ok: false, error: error?.message === 'reauth' ? 'reauth' : 'network' });
    }
    return true;
  }

  async function runText(batch) {
    let r;
    try {
      r = await api.postJson(TRANSLATE_PATH, { texts: batch.map((u) => u.text), target },
        { signal, timeoutMs: REQUEST_TIMEOUT_MS });
    } catch {
      r = { ok: false, kind: 'network', status: 0 };
    }
    if (stale()) return false;
    if (r.status === 503) { dead = true; failAll(batch, 'unreachable'); return false; }
    if (r.kind === 'auth') { failAll(batch, 'reauth'); return false; }
    if (!r.ok) { for (const u of batch) onDone(u, { ok: false, error: 'network' }); return true; }
    const results = Array.isArray(r.data?.results) ? r.data.results : [];
    for (const [i, u] of batch.entries()) {
      if (stale()) return false;
      const res = results[i] || { ok: false, error: 'missing' };
      if (res.ok) void cache.putText(unitCacheKey(u), res.text, { src: tag(), sourceGen });
      onDone(u, res);
    }
    return true;
  }

  async function worker() {
    inflight++;
    try {
      while (pending.length && !stale() && !dead) {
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
    retryBlock,
    cancel() { abort.abort(); pending.length = 0; },
    get dead() { return dead; },
    get pendingCount() { return pending.length; },
    get inflight() { return inflight; },
    get mode() { return mode; },
  };
}
