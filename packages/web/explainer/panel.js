// Explainer controller: a continuous explain or compute stream against the legacy wire
// protocol: history paging, search, live watch deltas, background jobs, composer drafts with
// failure recovery, configuration and selection hand-off. DOM-free; the view renders snapshots.
import { createDemandWatch, createWatchClient, observeSnapshot } from '../shared/events.js';
import { T } from './strings.js';
import {
  MAIN_EID, PAGE_SIZE, buildAskBody, explainMessageTypes, explainRoutes, firstLine, isTerminalJobStatus, resultDetail,
  sessionUrl,
} from './wire.js';
import { createComposerState } from './composer-state.js';

export { createExplainScroller } from './scroller.js';

const JOB_POLL_MS = 1500;
const SYNC_RETRY_START_MS = 2000;
const SYNC_RETRY_MAX_MS = 16000;
const WATCH_RETRY_START_MS = 1000;
const WATCH_RETRY_MAX_MS = 15000;

/**
 * Create a window-shared Explain/Compute watch hub backed by shared/events.js::createDemandWatch.
 * Shares one WS (with pre-delivery WS->SSE fallback and 4401 auth latch) across Explain (eid="main")
 * and Compute (eid="compute"), while letting each subscriber filter by eid and react to bus_epoch changes.
 */
export function createExplainWatchHub({
  watchFactory = (url) => new EventSource(url),
  watchUrl = explainRoutes.watch,
  socketFactory = null,
  onAuthExpired = null,
  timers = globalThis,
} = {}) {
  let busEpoch = null, lastStatus = 'idle', lastError = null;
  const appendEpoch = (url) => (busEpoch ? `${url}${url.includes('?') ? '&' : '?'}epoch=${encodeURIComponent(busEpoch)}` : url);

  function openSocket({ onEvent, onResync, onStatus, initialCursor }) {
    const q = [...(initialCursor != null ? [`after=${encodeURIComponent(String(initialCursor))}`] : []),
      ...(busEpoch ? [`epoch=${encodeURIComponent(busEpoch)}`] : [])].join('&');
    const socket = socketFactory(q ? `${explainRoutes.watchSocket}?${q}` : explainRoutes.watchSocket);
    let closed = false;
    const stop = () => { if (closed) return; closed = true; socket.onmessage = socket.onopen = socket.onclose = null; try { socket.close(); } catch {} };
    socket.onopen = () => { if (!closed) onStatus('open'); };
    socket.onmessage = (event) => {
      if (closed) return;
      let data;
      try {
        data = JSON.parse(event.data);
        if (!data || typeof data !== 'object' || Array.isArray(data)) throw new TypeError('Expected object');
      } catch (error) { onStatus('invalid-message', error); return; }
      const reason = [data.kind, data.type, data.reason].find((v) => v === 'resync' || v === 'watch_sync');
      if (reason) onResync(data, reason); else onEvent(data);
    };
    socket.onclose = (event) => {
      if (closed) return;
      stop();
      onStatus(event?.code === 4401 ? 'auth-expired' : 'closed', event);
    };
    onStatus('connecting');
    return { close: stop };
  }

  const openSse = (callbacks) => createWatchClient({
    ...callbacks, url: watchUrl, eventNames: explainMessageTypes, cursorParam: 'after',
    eventSourceFactory: (url) => watchFactory(appendEpoch(url)),
  });

  const hasSocket = typeof socketFactory === 'function';
  const hubWatch = createDemandWatch({
    open: hasSocket ? openSocket : openSse,
    fallback: hasSocket ? openSse : undefined,
    authLatchCode: 4401,
    reconnect: Object.assign((n) => Math.min(WATCH_RETRY_MAX_MS, WATCH_RETRY_START_MS * 2 ** n), { timers }),
    cursorEpoch(data) {
      if (typeof data.bus_epoch === 'string' && data.bus_epoch) return (busEpoch = data.bus_epoch);
    },
    onStatus(status, info) {
      if (status === 'invalid-message') return;
      lastStatus = status;
      lastError = info ?? null;
      if (status === 'auth-expired') onAuthExpired?.(info);
    },
  });

  return {
    get status() { return lastStatus; },
    get error() { return lastError; },
    get authLatched() { return hubWatch.authLatched; },
    subscribe: hubWatch.subscribe,
    kick: hubWatch.kick,
    dispose: hubWatch.dispose,
  };
}

/** Create an Explainer/Compute session controller over a dedicated or shared watch hub. */
export function createExplainerController({
  api,
  eid = MAIN_EID,
  watchFactory = (url) => new EventSource(url),
  watchUrl = explainRoutes.watch,
  socketFactory = null,
  watchHub = null,
  onAuthExpired = null,
  onOpenFile = null,
  onStateChange,
  connectOnInit = true,
  timers = globalThis,
  isVisible = () => true,
} = {}) {
  if (!api || typeof api.getJson !== 'function' || typeof api.postJson !== 'function') {
    throw new TypeError('Expected an api client with getJson and postJson.');
  }
  const jobs = new Map();
  const cancelling = new Set();
  const workersByJob = new Map();
  const removedEventIds = new Set();
  let events = [];
  let meta = null;
  let total = 0;
  let offset = 0;
  let hasMoreBefore = false;
  let searchQuery = '';
  let hits = null;
  let focusEventId = '';
  let inlineProposals = Object.create(null);
  let inlineFolded = Object.create(null);
  let runtime = null;
  let liveTurnId = '';
  let liveBlocks = [];
  let contextWarning = '';
  let config = null;
  let configRevision = 0;
  let configApplied = 0;
  let configWritesPending = 0;
  let peerSaving = false;
  let submitting = false;
  let loaded = false;
  let initialLoadInFlight = false;
  let skipNextWatchSync = false;
  let suspended = false;
  let closed = false;
  let streamNeedsSync = false;
  let streamSeq = 0;
  let recentCompacts = [];
  let searchSeq = 0;
  let syncRetryTimer = 0;
  let syncRetryMs = SYNC_RETRY_START_MS;
  let ownHub = null;
  let unsubWatch = null;
  let watchStatus = 'idle';
  let watchError = null;
  let notice = null;
  let noticeSeq = 0;
  let revision = 0;
  const composer = createComposerState({
    api, eid, onChange: () => notify({ kind: 'composer' }), setNotice: (text, tone) => setNotice(text, tone), isClosed: () => closed,
  });

  let jobPolling = false;
  const jobObserver = observeSnapshot({
    want: () => !closed && !suspended && !hasLiveWatch(),
    read: ({ signal }) => refreshJobs({ signal }),
    accept() { if (!activeJob()) stopJobPoll(); },
    firstMs: JOB_POLL_MS,
    intervalMs: JOB_POLL_MS,
    timers,
  });

  const syncObserver = observeSnapshot({
    want: () => !closed && !suspended && streamNeedsSync && isVisible(),
    read: () => loadSession({ silentKeepScroll: true, isSync: true }),
    accept() {},
    timers,
  });

  function activeJob() {
    for (const job of jobs.values()) {
      if (job.eid === eid && job.kind !== 'calibration' && !isTerminalJobStatus(job.status)) return job;
    }
    return null;
  }

  function snapshot(change) {
    return Object.freeze({
      eid, meta, events: events.slice(), total, offset, hasMoreBefore, searchQuery, hits, focusEventId,
      jobs: Array.from(jobs.values()), activeJob: activeJob(), cancelling: Array.from(cancelling),
      workers: Array.from(workersByJob.values()).filter((w) => (w.eid || MAIN_EID) === eid).flatMap((w) => w.workers || []),
      runtime, liveTurnId, liveBlocks, contextWarning, config, peerSaving,
      draft: composer.draft, pending: composer.pending, submitting, recovered: composer.recovered,
      inlineProposals, inlineFolded, loaded, streamNeedsSync, watchStatus, watchError, notice, revision,
      change: change ?? { kind: 'state' },
    });
  }

  function notify(change) {
    revision++;
    onStateChange?.(snapshot(change));
  }

  function setNotice(text, tone = 'info') {
    if (!text) return;
    notice = Object.freeze({ seq: ++noticeSeq, text: String(text), tone });
    notify({ kind: 'notice' });
  }

  function hasLiveWatch() {
    return watchStatus === 'open';
  }

  function clear(timer) {
    if (timer) timers.clearTimeout(timer);
    return 0;
  }

  // Config
  async function refreshConfig() {
    const rev = configRevision;
    const saveInFlight = configWritesPending > 0;
    const result = await api.getJson(explainRoutes.config, { cache: 'no-store' });
    if (closed) return result;
    // A read taken before or during a save must not roll back its confirmed value.
    if (result.ok && result.data && !saveInFlight && rev === configRevision) {
      config = result.data;
      notify({ kind: 'config' });
    }
    return result;
  }

  async function saveConfig(patch) {
    const rev = ++configRevision;
    configWritesPending++;
    const result = await api.postJson(explainRoutes.config, patch);
    configWritesPending--;
    if (closed) return result;
    const peerWrite = Object.hasOwn(patch, 'peer_inquiry_enabled');
    if (!result.ok || !result.data || (peerWrite && result.data.peer_inquiry_enabled !== patch.peer_inquiry_enabled)) {
      setNotice(resultDetail(result, T.saveSettingsFailed), 'alert');
      return { ...result, ok: false };
    }
    if (rev < configApplied) return result;
    configApplied = rev;
    config = result.data;
    notify({ kind: 'config' });
    setNotice(T.settingsUpdated);
    return result;
  }

  async function togglePeerInquiry() {
    const previous = config?.peer_inquiry_enabled;
    if (typeof previous !== 'boolean' || peerSaving) return null;
    peerSaving = true;
    notify({ kind: 'composer' });
    try {
      return await saveConfig({ peer_inquiry_enabled: !previous });
    } finally {
      peerSaving = false;
      notify({ kind: 'composer' });
    }
  }

  // Stream
  function scheduleSyncRetry() {
    if (suspended || !isVisible()) return true;
    if (syncRetryTimer) return true;
    if (syncRetryMs > SYNC_RETRY_MAX_MS) return false;
    const delay = syncRetryMs;
    syncRetryMs *= 2;
    syncRetryTimer = timers.setTimeout(() => {
      syncRetryTimer = 0;
      syncObserver.wake();
    }, delay);
    return true;
  }

  function resetSyncRetry() {
    syncRetryTimer = clear(syncRetryTimer);
    syncObserver.suspend();
    syncRetryMs = SYNC_RETRY_START_MS;
  }

  function adoptRuntime(rt, fallbackTurnId = '') {
    if (!rt) return false;
    runtime = rt;
    if (rt.busy && Array.isArray(rt.live_blocks)) {
      liveTurnId = rt.active_turn_id || fallbackTurnId;
      liveBlocks = rt.live_blocks;
    } else if (!rt.busy) clearLive();
    return true;
  }

  async function loadSession(opts = {}) {
    if (closed) return { ok: false, reason: 'closed' };
    const isSearch = Boolean(opts.searchOnly);
    const isPrepend = Boolean(opts.prepend);
    const isFull = !isSearch && !isPrepend;
    const reqSeq = isFull ? ++streamSeq : 0;
    const sSeq = isSearch ? ++searchSeq : 0;
    const stale = () => closed || (isFull && reqSeq !== streamSeq) || (isSearch && sSeq !== searchSeq);
    const jobsPromise = opts.skipJobs ? null : refreshJobs();
    if (isFull) recentCompacts = [];
    const result = await api.getJson(sessionUrl({ eid, limit: opts.limit || PAGE_SIZE, offset: opts.offset, q: opts.q, around: opts.around }),
      { cache: 'no-store' });
    if (stale()) return { ok: false, reason: 'superseded' };
    if (!result.ok || !result.data) {
      if (isFull || opts.isSync) {
        streamNeedsSync = true;
        if (scheduleSyncRetry() && opts.isSync) return result;
      }
      setNotice(resultDetail(result, T.loadStreamFailed), 'alert');
      return result;
    }
    if (jobsPromise) {
      await jobsPromise;
      if (stale()) return { ok: false, reason: 'superseded' };
    }
    const data = result.data;
    if (isFull) {
      streamNeedsSync = false;
      resetSyncRetry();
    }
    meta = data.meta || null;
    adoptRuntime(data.runtime);
    if (isSearch) {
      if (opts.isSync && hits === null) return result;
      hits = Array.isArray(data.hits) ? data.hits : [];
      notify({ kind: 'stream', stick: 'top' });
      return result;
    }
    if (isPrepend) {
      const seen = new Set(events.map((ev) => ev.id));
      events = [...(Array.isArray(data.events) ? data.events : []).filter((ev) => !seen.has(ev.id)), ...events];
      offset = Number.isInteger(data.offset) ? data.offset : 0;
      total = Number.isInteger(data.total) ? data.total : events.length;
      hasMoreBefore = Boolean(data.has_more_before);
      notify({ kind: 'stream', prepend: true });
      return result;
    }
    const preserveSearch = Boolean(opts.isSync && hits !== null && searchQuery);
    if (!preserveSearch) {
      searchSeq++;
      hits = null;
    }
    events = Array.isArray(data.events) ? data.events : [];
    // A watch completion can arrive after the server took this page's snapshot.
    for (const completion of recentCompacts) insertCompact(completion);
    total = Number.isInteger(data.total) ? data.total : events.filter((ev) => ev.role !== 'compaction_boundary').length;
    offset = Number.isInteger(data.offset) ? data.offset : 0;
    hasMoreBefore = Boolean(data.has_more_before);
    focusEventId = opts.around || '';
    const stick = focusEventId ? false : (opts.silentKeepScroll ? undefined : true);
    notify({ kind: 'stream', stick, focus: focusEventId || null, restore: true });
    if (preserveSearch) void loadSession({ q: searchQuery, searchOnly: true, skipJobs: true, isSync: true });
    return result;
  }

  function loadOlder() {
    return loadSession({ offset: Math.max(0, offset - PAGE_SIZE), limit: PAGE_SIZE, prepend: true });
  }

  function search(query) {
    searchQuery = String(query ?? '').trim();
    if (!searchQuery) return clearSearch();
    return loadSession({ q: searchQuery, searchOnly: true });
  }

  function clearSearch() {
    searchSeq++;
    searchQuery = '';
    hits = null;
    notify({ kind: 'stream', stick: 'bottom' });
    return Promise.resolve({ ok: true });
  }

  function jumpToEvent(eventId) {
    searchSeq++;
    hits = null;
    return loadSession({ around: eventId });
  }

  function replaceUpdatedEvent(ev) {
    if (!ev || !ev.id) return false;
    const idx = events.findIndex((x) => x.id === ev.id);
    if (idx < 0) return false;
    const { context_excludable, context_excluded, context_turn_id } = events[idx];
    events[idx] = { context_excludable, context_excluded, context_turn_id, ...ev };
    return true;
  }

  function applyUpdatedEvent(ev) {
    if (replaceUpdatedEvent(ev)) notify({ kind: 'stream', stick: false });
  }

  function patchEvent(eventId, patch) {
    const idx = events.findIndex((x) => x.id === eventId);
    if (idx < 0) return false;
    events[idx] = { ...events[idx], ...patch };
    notify({ kind: 'stream', stick: false });
    return true;
  }

  function applyRemovedEvents(data) {
    if (!data || (data.eid || MAIN_EID) !== eid || !Array.isArray(data.event_ids)) return false;
    const indices = Array.isArray(data.indices) ? data.indices : [];
    let fresh = 0;
    data.event_ids.forEach((id, n) => {
      if (!id || removedEventIds.has(id)) return;
      removedEventIds.add(id);
      fresh++;
      if (Number.isInteger(indices[n]) && indices[n] < offset) offset--;
    });
    if (!fresh) return false;
    if (data.meta) meta = data.meta;
    const gone = new Set(data.event_ids);
    events = events.filter((ev) => !gone.has(ev.id));
    total = Math.max(events.filter((ev) => ev.role !== 'compaction_boundary').length, total - fresh);
    hasMoreBefore = hasMoreBefore && offset > 0;
    if (hits !== null && searchQuery) void loadSession({ q: searchQuery, searchOnly: true });
    else notify({ kind: 'stream', stick: false, removedTurnId: data.turn_id || null });
    return true;
  }

  function applyContextUpdate(data) {
    if (!data || (data.eid || MAIN_EID) !== eid || !Array.isArray(data.event_ids)) return false;
    const turnId = data.context_turn_id || data.event_ids[1];
    if (!turnId) return false;
    const ids = new Set(data.event_ids);
    let changed = false;
    events = events.map((ev) => {
      if (!ids.has(ev.id) || (ev.context_turn_id === turnId && Boolean(ev.context_excluded) === Boolean(data.excluded))) return ev;
      changed = true;
      return { ...ev, context_turn_id: turnId, context_excludable: true, context_excluded: Boolean(data.excluded) };
    });
    if (hits !== null && searchQuery) void loadSession({ q: searchQuery, searchOnly: true });
    else if (changed) notify({ kind: 'stream', stick: false, contextTurnId: turnId, excluded: Boolean(data.excluded) });
    return changed;
  }

  async function postEventAction(eventId, route, fields, apply, fallback) {
    if (!eventId || closed) return { ok: false };
    const result = await api.postJson(route, { eid, event_id: eventId, ...fields });
    if (closed) return { ok: false, reason: 'closed' };
    if (result.ok && result.data?.ok === true) {
      apply(result.data);
      return result;
    }
    setNotice(resultDetail(result, result.data?.error || fallback), 'alert');
    return { ...result, ok: false };
  }

  // Event-keyed maps use null prototypes so ids such as "__proto__" or "toString" stay plain keys.
  function withKey(map, key, value) {
    const next = Object.assign(Object.create(null), map);
    if (value === undefined) delete next[key];
    else next[key] = value;
    return next;
  }

  function setInlineProposal(eventId, proposal) {
    inlineProposals = withKey(inlineProposals, eventId || '_latest', proposal);
    notify({ kind: 'stream', stick: false });
  }

  function foldInlineProposal(eventId) {
    inlineFolded = withKey(inlineFolded, eventId, true);
    notify({ kind: 'stream', stick: false });
  }

  function clearInlineProposal(eventId) {
    inlineProposals = withKey(inlineProposals, eventId, undefined);
    inlineFolded = withKey(inlineFolded, eventId, undefined);
    notify({ kind: 'stream', stick: false });
  }

  // Jobs
  function updateJob(job, paint = true) {
    if (!job?.job_id || (job.eid || MAIN_EID) !== eid) return false;
    if (!job.eid) job = { ...job, eid };
    const previous = jobs.get(job.job_id);
    if (previous && (previous.updated_at > job.updated_at ||
        (previous.updated_at === job.updated_at && previous.status === job.status && previous.stage === job.stage))) return false;
    jobs.set(job.job_id, job);
    if (isTerminalJobStatus(job.status)) {
      workersByJob.delete(job.job_id);
      const knownSubmission = composer.hasSubmission(job.job_id);
      if (job.status === 'completed') composer.forgetSubmission(job.job_id);
      else composer.recoverSubmission(job.job_id);
      if (job.status === 'failed' && job.kind !== 'calibration' && (previous || knownSubmission)) {
        setNotice(job.error || T.jobFailed, 'alert');
      }
    } else if (job.eid === eid && !hasLiveWatch()) {
      scheduleJobPoll();
    }
    if (paint && job.eid === eid) notify({ kind: 'jobs' });
    return true;
  }

  async function refreshJobs({ signal } = {}) {
    if (closed) return { ok: false, reason: 'closed' };
    const previous = new Map(jobs);
    const result = await api.getJson(`${explainRoutes.job}?eid=${encodeURIComponent(eid)}`, { cache: 'no-store', signal });
    if (closed || signal?.aborted || !result.ok || !result.data) return result;
    const incoming = new Map((Array.isArray(result.data.jobs) ? result.data.jobs : []).map((job) => [job.job_id, job]));
    let changed = false;
    for (const job of incoming.values()) changed = updateJob(job, false) || changed;
    for (const [id, job] of previous) {
      // Drop only snapshots known before this poll, never jobs that arrived over the watch meanwhile.
      if (job.eid === eid && !incoming.has(id) && jobs.get(id) === job) {
        if (composer.hasSubmission(id)) composer.recoverSubmission(id);
        jobs.delete(id);
        workersByJob.delete(id);
        changed = true;
      }
    }
    if (changed) notify({ kind: 'jobs' });
    return result;
  }

  function scheduleJobPoll() {
    if (jobPolling || suspended || closed || hasLiveWatch()) return;
    jobPolling = true;
    jobObserver.wake();
  }

  function stopJobPoll() {
    jobPolling = false;
    jobObserver.suspend();
  }

  async function cancelActiveJob(jobId) {
    if (closed) return { ok: false, reason: 'closed' };
    const job = jobs.get(jobId);
    if (!job || !job.cancellable || cancelling.has(jobId)) return { ok: false, reason: 'not_cancellable' };
    cancelling.add(jobId);
    notify({ kind: 'jobs' });
    const result = await api.postJson(explainRoutes.jobCancel, { job_id: jobId });
    cancelling.delete(jobId);
    if (closed) return result;
    if (result.ok && result.data?.job) {
      updateJob(result.data.job);
    } else {
      setNotice(resultDetail(result, T.cancelFailed), 'alert');
      void refreshJobs();
    }
    notify({ kind: 'jobs' });
    return result;
  }

  async function stopTask(taskId) {
    const result = await api.postJson(explainRoutes.stopTask, { eid, task_id: taskId });
    if (!result.ok && !closed) setNotice(resultDetail(result, T.stopTaskFailed), 'alert');
    return result;
  }

  function interrupt() {
    const job = activeJob();
    return job ? cancelActiveJob(job.job_id) : stopTask('__interrupt__');
  }

  async function retryTurn(turnOrEventId, mode = 'same_params') {
    if (closed) return { ok: false, reason: 'closed' };
    if (!turnOrEventId) return { ok: false, kind: 'validation', error: T.invalidTurn };
    if (activeJob() || submitting) return { ok: false, reason: 'busy' };
    const payload = { eid, turn_id: turnOrEventId, mode, background: true };
    if (mode === 'with_current_model' && config) {
      payload.model_alias = config.model_alias || '';
      payload.effort = config.main_effort || '';
    }
    const result = await api.postJson(explainRoutes.turnRetry, payload);
    if (closed) return result;
    if (result.ok && result.data) {
      if (result.data.job) updateJob(result.data.job, false);
      if (result.data.context_warning) contextWarning = String(result.data.context_warning);
      setNotice(mode === 'with_current_model' ? T.retryCurrentModelStarted : T.retrySameStarted);
      notify({ kind: 'jobs', stick: 'bottom' });
      // The stream now ends at this question; without a live watch no refresh frame says so.
      if (!hasLiveWatch()) await loadSession();
    } else {
      setNotice(resultDetail(result, T.retryFailed), 'alert');
    }
    return result;
  }

  async function switchAttempt(turnId, version) {
    if (closed) return { ok: false, reason: 'closed' };
    if (!turnId || !Number.isInteger(version) || version < 1) return { ok: false, kind: 'validation', error: T.invalidVersion };
    const result = await api.postJson(explainRoutes.turnAttempt, { eid, turn_id: turnId, version });
    if (closed) return result;
    if (result.ok) await loadSession({ silentKeepScroll: true });
    else setNotice(resultDetail(result, T.switchVersionFailed), 'alert');
    return result;
  }

  // Composer
  async function submitAsk(rawText, { compactOnly = false, priorContext = '' } = {}) {
    if (closed) return { ok: false, reason: 'closed' };
    if (submitting || activeJob() || (!compactOnly && peerSaving)) return { ok: false, reason: 'busy' };
    const built = buildAskBody(rawText, composer.pending, { eid, compactOnly, priorContext });
    if (!built.ok) {
      setNotice(built.hasContextRefs ? T.askNeedsQuestion : T.askNeedsInput, 'alert');
      return { ok: false, reason: 'empty' };
    }
    submitting = true;
    const saved = composer.take({ compactOnly, text: rawText || '' });
    notify({ kind: 'composer', stick: 'bottom', submitted: true });
    const result = await api.postJson(explainRoutes.ask, built.body);
    submitting = false;
    if (closed) return result;
    if (result.ok && result.data) {
      const job = result.data.job;
      if (job) {
        updateJob(job, false);
        if (!compactOnly) {
          const latest = jobs.get(job.job_id);
          if (latest?.status !== 'completed') {
            composer.trackSubmission(job.job_id, saved);
            if (isTerminalJobStatus(latest?.status)) composer.recoverSubmission(job.job_id);
          }
        }
      }
      meta = result.data.meta || meta;
      if (result.data.context_warning) contextWarning = String(result.data.context_warning);
      notify({ kind: 'jobs' });
      if (result.data.error) setNotice(result.data.error, 'alert');
      // Live watch frames deliver the new events; reload only without a watch or for a synchronous reply.
      if (!job || !hasLiveWatch()) await loadSession();
      return result;
    }
    if (!compactOnly) composer.restoreOrPark(saved);
    setNotice(resultDetail(result, T.sendFailed), 'alert');
    return result;
  }

  // Selection hand-off from terminal, preview, transcript or box capture (legacy askWithContext).
  function sendContext(ctx, opts = {}) {
    if (closed) return false;
    const { incoming, preview } = composer.mergeContext(ctx, opts);
    if (!preview && incoming.autoSend && (incoming.question || incoming.selected_text || incoming.images?.length)) {
      void submitAsk(incoming.question || T.defaultAutoQuestion);
    }
    return true;
  }

  // Watch
  function showContextWarning(text, fromEid) {
    const value = String(text || '').trim();
    if (!value || (fromEid || MAIN_EID) !== eid) return;
    contextWarning = value;
    notify({ kind: 'warning' });
  }

  function dismissContextWarning() {
    contextWarning = '';
    notify({ kind: 'warning' });
  }

  function clearLive() {
    liveTurnId = '';
    liveBlocks = [];
  }

  function handleResync({ force = false } = {}) {
    clearLive();
    if (!force && skipNextWatchSync) {
      skipNextWatchSync = false;
      notify({ kind: 'live' });
      return;
    }
    if (!loaded || (!force && initialLoadInFlight)) {
      notify({ kind: 'live' });
      return;
    }
    if (suspended) {
      streamNeedsSync = true;
      return;
    }
    resetSyncRetry();
    void loadSession({ silentKeepScroll: true, isSync: true, skipJobs: true });
    void refreshConfig();
  }

  function handleStreamRefresh(msg) {
    if ((msg.eid || MAIN_EID) !== eid) return;
    if (msg.reason === 'turn_started') contextWarning = '';
    if (msg.reason === 'turn_done' || msg.reason === 'retry_done') clearLive();
    notify({ kind: 'live' });
    if (!loaded) return;
    if (suspended) {
      streamNeedsSync = true;
      return;
    }
    void loadSession({ silentKeepScroll: true });
  }

  function handleUpdate(msg) {
    if ((msg.eid || MAIN_EID) !== eid) return;
    if (msg.meta) meta = msg.meta;
    if (Array.isArray(msg.removed_event_ids)) {
      applyRemovedEvents({ eid, event_ids: msg.removed_event_ids, indices: msg.removed_indices });
      return;
    }
    const updated = msg.updated_event;
    if (updated && updated.id) {
      if (updated.approved_rel && inlineProposals[updated.id]) clearInlineProposal(updated.id);
      if (!replaceUpdatedEvent(updated) && offset === 0) events = [...events, updated];
    } else if (msg.new_event && !events.some((ev) => ev.id === msg.new_event.id)) {
      const ev = { ...msg.new_event };
      if (ev.role === 'assistant' && ev.reply_to_event_id) {
        ev.context_excludable = true;
        ev.context_turn_id = ev.id;
        events = events.map((user) => (user.role === 'user' && user.id === ev.reply_to_event_id
          ? { ...user, context_excludable: true, context_turn_id: ev.id } : user));
      }
      events = [...events, ev];
      total = Math.max(total + 1, events.filter((ev) => ev.role !== 'compaction_boundary').length);
    }
    // New content follows only while pinned to the bottom; updates never move the reader.
    notify({ kind: 'stream', stick: msg.new_event ? undefined : false });
  }

  function insertCompact({ boundary, anchor_turn_id: turnId, after_turn: after }) {
    if (events.some((ev) => ev.id === boundary.id)) return false;
    const anchor = events.findIndex((ev) => ev.turn_id === turnId && ev.role === (after ? 'assistant' : 'user'));
    const user = events.find((ev) => ev.turn_id === turnId && ev.role === 'user');
    let at = anchor < 0 ? events.length : anchor + Number(Boolean(after));
    if (after) while (events[at]?.role === 'compaction_boundary') at++;
    events = [...events.slice(0, at), { ...boundary, ts: user?.ts ?? boundary.ts }, ...events.slice(at)];
    return true;
  }

  function activeHub() {
    if (watchHub) return watchHub;
    if (!ownHub) {
      ownHub = createExplainWatchHub({ watchFactory, watchUrl, socketFactory, onAuthExpired, timers });
    }
    return ownHub;
  }

  function handleWatchEvent(msg) {
    if (closed || !msg || !msg.type || msg.type === 'ping') return;
    if (msg.type !== 'explain_config' && (msg.eid || MAIN_EID) !== eid) return;
    switch (msg.type) {
      case 'explain_handoff': {
        const title = String(msg.title || '').trim();
        setNotice(title ? T.handoffWithTitle(firstLine(title, 20)) : T.handoff);
        notify({ kind: 'handoff' });
        if (loaded) void loadSession();
        else void refresh();
        break;
      }
      case 'explain_update': handleUpdate(msg); break;
      case 'explain_context': applyContextUpdate(msg); break;
      case 'explain_job': updateJob(msg); break;
      case 'explain_progress': {
        const key = msg.job_id || msg.eid || MAIN_EID;
        if ((msg.workers || []).length) workersByJob.set(key, msg);
        else workersByJob.delete(key);
        notify({ kind: 'workers' });
        break;
      }
      case 'explain_runtime_status':
        if (adoptRuntime(msg.status, liveTurnId)) notify({ kind: 'live' });
        break;
      case 'explain_live_delta':
        liveTurnId = msg.turn_id || liveTurnId;
        liveBlocks = Array.isArray(msg.blocks) ? msg.blocks : [];
        notify({ kind: 'live' });
        break;
      case 'explain_context_warning':
        showContextWarning(msg.message || msg.context_warning, msg.eid);
        break;
      case 'explain_stream_refresh':
        if (msg.reason === 'watch_sync') handleResync();
        else handleStreamRefresh(msg);
        break;
      case 'explain_compact': {
        const boundary = msg.boundary;
        if (!boundary?.id || boundary.role !== 'compaction_boundary') {
          handleStreamRefresh({ ...msg, reason: msg.type });
          break;
        }
        if (!recentCompacts.some((completion) => completion.boundary.id === boundary.id)) recentCompacts.push(msg);
        if (insertCompact(msg)) notify({ kind: 'stream' });
        break;
      }
      case 'explain_config':
        if (configWritesPending === 0 && msg && typeof msg === 'object') {
          const { type: _type, ...nextCfg } = msg;
          config = { ...(config ?? {}), ...nextCfg };
          notify({ kind: 'config' });
        }
        break;
      case 'explain_note_draft':
      case 'explain_remediation_draft':
      case 'explain_note_approved':
      case 'explain_note_updated':
      case 'explain_event_deleted':
      case 'explain_peer_reply_arrived':
      case 'explain_peer_followup_done':
        handleStreamRefresh({ ...msg, reason: msg.type });
        break;
      default:
        break;
    }
  }

  function onWatchStatus(status, error = null) {
    if (closed) return;
    if (status === 'invalid-message') return;
    watchStatus = status === 'auth-expired' ? 'closed' : status;
    watchError = error;
    if (status === 'open') {
      stopJobPoll();
      if (loaded && !initialLoadInFlight) void refreshJobs();
    } else if (status === 'reconnecting' || (status === 'closed' && unsubWatch)) {
      skipNextWatchSync = false;
      scheduleJobPoll();
    }
    notify({ kind: 'watch' });
  }

  function connectWatch() {
    if (closed || suspended) return false;
    const hub = activeHub();
    if (unsubWatch) {
      if (watchStatus !== 'closed') return false;
      return hub.kick();
    }
    if (hub.status === 'open') watchStatus = 'open';
    unsubWatch = hub.subscribe({
      onEvent: handleWatchEvent,
      onResync(data, reason) {
        const force = reason === 'epoch-reset';
        if (!closed && (force || !data?.eid || data.eid === eid)) handleResync({ force });
      },
      onStatus: onWatchStatus,
    });
    return true;
  }

  function disconnectWatch() {
    const off = unsubWatch;
    unsubWatch = null;
    skipNextWatchSync = false;
    off?.();
  }

  // First activation: config, the stream page and the job list in parallel (legacy ensureLoaded).
  async function refresh({ absorbInitialWatchSync = false } = {}) {
    if (closed) return { ok: false, reason: 'closed' };
    if (loaded) return loadSession({ silentKeepScroll: true, isSync: true });
    loaded = true;
    initialLoadInFlight = true;
    if (absorbInitialWatchSync && unsubWatch) skipNextWatchSync = true;
    notify({ kind: 'stream' });
    try {
      const [, session] = await Promise.all([
        refreshConfig(),
        loadSession({ skipJobs: true }),
        refreshJobs(),
      ]);
      return session;
    } finally {
      initialLoadInFlight = false;
    }
  }

  function suspend() {
    if (suspended || closed) return;
    suspended = true;
    disconnectWatch();
    stopJobPoll();
    resetSyncRetry();
    watchStatus = 'idle';
    notify({ kind: 'watch' });
  }

  function resume() {
    if (!suspended || closed) return;
    suspended = false;
    resetSyncRetry();
    connectWatch();
    if (loaded) {
      void loadSession({ silentKeepScroll: true, isSync: true });
      void refreshConfig();
    }
  }

  function close() {
    if (closed) return;
    closed = true;
    disconnectWatch();
    ownHub?.dispose();
    jobObserver.dispose();
    syncRetryTimer = clear(syncRetryTimer);
    syncObserver.dispose();
    watchStatus = 'closed';
    onStateChange?.(snapshot({ kind: 'closed' }));
  }

  if (connectOnInit) connectWatch();

  return {
    get state() { return snapshot(); },
    // The same-origin API client; view features (notes, transcripts, knowledge base) reuse it.
    get api() { return api; },
    onOpenFile,
    // Shared watch hub so sibling notebooks (Compute) reuse the same transport connection.
    get watchHub() { return activeHub(); },
    refresh, connectWatch, suspend, resume, close,
    loadSession, loadOlder, search, clearSearch, jumpToEvent, refreshJobs, refreshConfig, saveConfig, togglePeerInquiry,
    setDraft: composer.setDraft,
    appendDraft: composer.appendDraft,
    addImage: composer.addImage,
    addTextFile: composer.addTextFile,
    removeAttachment: composer.removeAttachment,
    clearQuote: composer.clearQuote,
    addContextRef: composer.addContextRef,
    toggleSessionContextRef: composer.toggleSessionContextRef,
    restoreRecoveredDraft: composer.restoreRecoveredDraft,
    discardRecoveredDraft: composer.discardRecoveredDraft,
    selectPreviewCandidate: composer.selectPreviewCandidate,
    retryPreviewCandidates: composer.retryPreviewCandidates,
    submitAsk, sendContext, cancelActiveJob, stopTask, interrupt, retryTurn, switchAttempt,
    setContextExcluded: (eventId, excluded) => postEventAction(eventId, explainRoutes.eventContext, { excluded }, applyContextUpdate, T.contextUpdateFailed),
    deleteFailedTurn: (eventId) => postEventAction(eventId, explainRoutes.eventDelete, null, applyRemovedEvents, T.deleteFailed),
    applyUpdatedEvent, patchEvent, setInlineProposal, foldInlineProposal,
    clearInlineProposal, dismissContextWarning, setNotice,
  };
}
