// Reading-position sync over the legacy multiplexed `POST /api/read` protocol and the unnamed-frame
// `GET /api/read/watch` stream. The server is the single source of truth and arbitrates writes by
// compare-and-swap on its own timestamp `t`; this window only decides when a write is the reader's
// own choice (restored + real gesture-driven scroll) and when a newer remote position may be followed.
import { createDemandWatch, createWatchClient } from '../shared/events.js';
import { placeWhenReady } from '../shared/ui.js';

const READ_ENDPOINT = '/api/read';
const WATCH_URL = '/api/read/watch';
const FOLLOW_KEY = 'ws_pv_follow';
const SNAP_THROTTLE_MS = 150;
const SAVE_DEBOUNCE_MS = 800;
const SAVE_MAX_MS = 5000;
const DIRTY_WINDOW_MS = 1500;
const FOLLOW_IDLE_MS = 10000;
const FOLLOW_GUARD_MIN_MS = 1600;
const FOLLOW_GAP_MS = 1000;
const LOAD_POLL_MS = 200;
const APPLY_POLL_MS = 50;
const APPLY_POLL_LIMIT = 120;
const RETRY_DELAY_MS = 5000;
const RETRY_LIMIT = 12;
const TRACE_LIMIT = 200;

const copy = Object.freeze({
  restoreFailed: '未能恢复上次的阅读位置',
});

/** Wire form of a document path: absolute paths travel as `abs:/...` (legacy pvReadRel). */
export function readRel(rel) {
  return rel.startsWith('/') ? `abs:${rel}` : rel;
}

// A snapshot-less resync may arrive as JSON null; coerce it to an object for the shared watch client.
function legacyEventSource(source) {
  const wrapped = new Map();
  const wrap = (fn) => wrapped.get(fn) ?? wrapped.set(fn, (ev) => fn(ev.data === 'null' ? { type: ev.type, data: '{}', lastEventId: ev.lastEventId } : ev)).get(fn);
  return {
    get readyState() { return source.readyState; },
    addEventListener: (t, fn) => source.addEventListener(t, wrap(fn)),
    removeEventListener: (t, fn) => source.removeEventListener(t, wrap(fn)),
    close: () => source.close(),
  };
}

function recordLoaded(prepared, d) {
  const matches = (!prepared.ver || !d?.ver || prepared.ver === d.ver) && (!prepared.meta || !d?.meta || prepared.meta === d.meta);
  return { ver: prepared.ver || d?.ver || '', meta: prepared.meta || (matches && d?.meta) || '', doc: (matches && d?.doc) || null };
}

/**
 * Create the reading-sync state machine. Geometry comes from `attachSurface()` (see
 * reading-geometry.js plus `visible`, `pageHidden`, `busy`, `setHold`). With `watch` true the legacy
 * SSE stream is opened immediately; `openFiles` (optional) receives `open_list` events and resync refreshes.
 */
export function createReadingSync({
  api,
  watchFactory = (url) => new EventSource(url),
  watch = true,
  openFiles = null,
  onStateChange = null,
  notify = null,
  storage = null,
  timers = globalThis,
  now = () => Date.now(),
  raf = null,
  followIdleMs = FOLLOW_IDLE_MS,
  control = null,
} = {}) {
  if (!api || typeof api.postJson !== 'function') throw new TypeError('Expected an API client.');
  const nextFrame = typeof raf === 'function' ? raf : (fn) => timers.setTimeout(fn, 16);
  const observers = new Set();
  const pendingTimers = new Set();
  const activeWaits = new Set();
  let surface = null;
  let closed = false;
  let file = null;
  let task = 0;
  let intent = 0;
  let mark = null;
  let dirty = false;
  let restored = false;
  let saveTimer = null;
  let firstScroll = 0;
  let snapTimer = null;
  let snapAt = 0;
  let seenT = 0;
  let baseKnown = false;
  let loadedDoc = null;
  let loadedVer = '';
  let loadedMeta = '';
  let saveFlight = null;
  let gestureAt = 0;
  let program = null;
  let restoreEpoch = 0;
  let followTimer = null;
  let followPending = null;
  let followAt = 0;
  let followRunning = false;
  let followEnabled = storage?.getItem?.(FOLLOW_KEY) !== '0';
  let pending = null;
  let hold = false;
  let lastServer = null;
  let openList = null;
  let watchStatus = watch ? 'connecting' : 'off';
  let watchError = null;
  let lastError = null;
  let watchOpened = false;
  const followStats = { n: 0, ok: 0, lastMs: 0, maxMs: 0 };

  function later(fn, ms) {
    const id = timers.setTimeout(() => {
      pendingTimers.delete(id);
      if (!closed) fn();
    }, ms);
    pendingTimers.add(id);
    return id;
  }

  function cancel(id) {
    if (id === null || id === undefined) return null;
    timers.clearTimeout(id);
    pendingTimers.delete(id);
    return null;
  }

  function clearActiveWaits() {
    for (const stop of [...activeWaits]) stop();
    activeWaits.clear();
  }

  function waitUntil({ valid, pollMs, fallbackMs = null, place }) {
    const attempt = placeWhenReady({ clock: timers, pollMs, fallbackMs, immediate: true, place,
      valid: () => !closed && valid(),
    });
    activeWaits.add(attempt.cancel);
    return attempt.finally(() => activeWaits.delete(attempt.cancel));
  }
  const hasGeometry = () => Boolean(surface?.hasGeometry());
  const paneVisible = () => Boolean(surface?.visible());
  const followGuard = () => Math.max(followIdleMs, FOLLOW_GUARD_MIN_MS);
  const gestureBusy = () => now() - gestureAt < followGuard();
  const busy = () => Boolean(surface?.busy?.());
  const sameFile = (rel, my) => my === task && file?.rel === rel;

  function state() {
    return {
      rel: file?.rel ?? null, docKey: file?.rel ?? null, name: file?.name ?? null, id: file?.id ?? null,
      loadedVer, loadedMeta, loadedDoc, baseRev: seenT, baseKnown, restored, dirty, hold,
      loading: Boolean(file) && !restored, followEnabled, followPending: Boolean(followPending),
      serverPosition: lastServer ? structuredClone(lastServer) : null, openList: openList ? structuredClone(openList) : null,
      watchStatus, watchError, error: lastError,
    };
  }

  function publish(change = 'state') {
    if (closed) return;
    const snapshot = state();
    onStateChange?.(snapshot);
    for (const observer of [...observers]) observer(snapshot, change);
  }

  function noteServer(pos, t) {
    if (Number.isInteger(t) && (!lastServer || t >= lastServer.t)) lastServer = { t, pos: pos ?? null };
  }

  async function post(body) {
    const result = await api.postJson(READ_ENDPOINT, body);
    if (!result?.ok) {
      lastError = result?.error ?? result?.kind ?? 'request failed';
      publish();
      return null;
    }
    if (lastError) {
      lastError = null;
      publish();
    }
    return result.data && typeof result.data === 'object' ? result.data : null;
  }

  function trace(message) {
    return post({ trace: String(message).slice(0, TRACE_LIMIT) });
  }

  function setHold(on) {
    if (hold === Boolean(on)) return;
    hold = Boolean(on);
    surface?.setHold?.(hold);
    publish();
  }

  function markStale() {
    if (file?.id) openFiles?.markStale?.(file.id);
  }

  async function withProgram(place) {
    const token = {};
    program = token;
    try {
      return await place();
    } finally {
      // Hold until the browser has dispatched the resulting scroll; a real gesture clears it at once.
      nextFrame(() => nextFrame(() => { if (program === token) program = null; }));
    }
  }

  const canSave = () => Boolean(file) && dirty && restored;

  function saveBody(pos) {
    return { save: { rel: readRel(file.rel), pos, base: seenT, doc: loadedDoc || undefined, ver: loadedVer || undefined } };
  }

  function measure() {
    try {
      return surface?.snapshot() ?? null;
    } catch {
      return null;
    }
  }

  function captureMark() {
    snapTimer = cancel(snapTimer);
    snapAt = now();
    const snap = measure();
    if (snap) mark = snap;
    return snap;
  }

  function save() {
    if (saveFlight?.my === task) return saveFlight.promise;
    if (!canSave() || !baseKnown) return undefined;
    const pos = measure() || mark;
    if (!pos) return undefined;
    mark = pos;
    const current = file;
    const my = task;
    const saveGestureAt = gestureAt;
    const flight = { my, gesture: saveGestureAt, promise: null };
    saveFlight = flight;
    flight.promise = post(saveBody(pos)).then((d) => {
      if (my !== task || file !== current || !d) return;
      const unchanged = saveGestureAt === gestureAt;
      if (d.version_mismatch) {
        followPending = null;
        markStale();
        if (unchanged) dirty = false;
        publish();
        return;
      }
      baseKnown = true;
      if (Number.isInteger(d.t)) seenT = Math.max(seenT, d.t);
      if (unchanged) dirty = false;
      if (d.stale) {
        // A conflict only adopts the winner as the new base; the losing position is never resubmitted.
        noteServer(d.pos, d.t);
        if (unchanged && paneVisible() && !gestureBusy()) queueFollow(d.pos, d.t);
        else if (followPending && followPending.t <= seenT) followPending = null;
      } else {
        noteServer(pos, d.t);
        if (followPending && followPending.t <= seenT) followPending = null;
      }
      publish();
    }).finally(() => {
      if (saveFlight === flight) saveFlight = null;
      if (my === task && file === current && saveGestureAt !== gestureAt && dirty && saveTimer === null) scheduleSave();
    });
    return flight.promise;
  }

  /** Persist the current document now (switch, close, hide); captures a fresh mark when allowed. */
  function flush() {
    saveTimer = cancel(saveTimer);
    snapTimer = cancel(snapTimer);
    if (canSave()) captureMark();
    const flight = saveFlight;
    const generation = task;
    if (flight?.my === generation && flight.gesture !== gestureAt) {
      return flight.promise.then(() => (generation === task ? save() : undefined));
    }
    return Promise.resolve(save());
  }

  function scheduleSave() {
    if (!canSave()) return;
    const at = now();
    const gap = SNAP_THROTTLE_MS - (at - snapAt);
    if (gap <= 0) {
      captureMark();
    } else if (snapTimer === null) {
      snapTimer = later(() => {
        snapTimer = null;
        if (canSave()) captureMark();
      }, gap);
    }
    if (!firstScroll) firstScroll = at;
    if (at - firstScroll > SAVE_MAX_MS) {
      firstScroll = 0;
      void flush();
      return;
    }
    cancel(saveTimer);
    saveTimer = later(() => {
      saveTimer = null;
      firstScroll = 0;
      void save();
    }, SAVE_DEBOUNCE_MS);
  }

  function userGesture() {
    gestureAt = Math.max(now(), gestureAt + 1);
    program = null;
  }

  function markUserScroll() {
    dirty = true;
    if (followPending && followPending.my === task && followPending.rel === file?.rel) {
      // An explicit gesture after a newer remote base arrived supersedes the pending follow.
      seenT = Math.max(seenT, followPending.t);
      baseKnown = true;
      followPending = null;
    }
  }

  function onScroll(target) {
    if (!surface?.isScrollTarget(target) || !surface.hasGeometry(target) || program) return;
    if (now() - gestureAt < DIRTY_WINDOW_MS) markUserScroll();
    scheduleSave();
  }

  /** Frame-reported user scroll (isolated view): same gate as a native scroll with a gesture. */
  function frameUserScroll() {
    userGesture();
    markUserScroll();
    scheduleSave();
  }

  function beacon(beaconFn = null) {
    if (!canSave() || (saveFlight?.my === task && saveFlight.gesture === gestureAt) || !baseKnown) return false;
    const pos = measure() || mark;
    if (!pos) return false;
    const payload = saveBody(pos);
    try {
      if (beaconFn?.(READ_ENDPOINT, new Blob([JSON.stringify(payload)], { type: 'application/json' }))) return true;
    } catch {
      // A refused beacon falls back to the regular POST below.
    }
    void post(payload);
    return true;
  }

  function queueFollow(pos, t, immediate = false) {
    if (!Number.isInteger(t) || t < seenT || t < (followPending?.t || 0)) return;
    if (!followEnabled || !pos) {
      seenT = Math.max(seenT, t);
      baseKnown = true;
      return;
    }
    followPending = { pos, t, my: task, rel: file?.rel, immediate };
    if (immediate) followTimer = cancel(followTimer);
    kickFollow();
  }

  function kickFollow() {
    if (followTimer !== null || followRunning || !followPending || !restored || !hasGeometry() || busy()) return;
    const at = now();
    const wait = followGuard() - (at - gestureAt);
    const gap = FOLLOW_GAP_MS - (at - followAt);
    followTimer = later(runFollow, followPending.immediate ? 0 : Math.max(wait > 0 ? wait + 50 : 0, gap, 0));
  }

  async function runFollow() {
    followTimer = null;
    const p = followPending;
    if (!p || !followEnabled || followRunning || !hasGeometry() || !restored || busy()) return;
    if (p.my !== task || file?.rel !== p.rel || p.t < seenT) {
      followPending = null;
      return;
    }
    if (!p.immediate && gestureBusy()) {
      kickFollow();
      return;
    }
    const reqTask = task;
    const reqGesture = gestureAt;
    const reqView = surface.viewStamp();
    const wanted = () => reqTask === task && reqGesture === gestureAt && reqView === surface?.viewStamp()
      && followEnabled && followPending === p && hasGeometry();
    followAt = now();
    followRunning = true;
    restoreEpoch++; // A settled forward restore must not overwrite this later placement.
    p.immediate = false;
    let ok = false;
    const started = now();
    try {
      ok = await withProgram(async () => (await surface.applyLight(p.pos, wanted))
        || (wanted() && await surface.applyCross(p.pos, wanted)));
    } catch (error) {
      lastError = error instanceof Error ? error.message : String(error);
    } finally {
      followRunning = false;
    }
    const ms = now() - started;
    followStats.n++;
    followStats.lastMs = ms;
    followStats.maxMs = Math.max(followStats.maxMs, ms);
    if (ok && wanted()) {
      followStats.ok++;
      seenT = Math.max(seenT, p.t);
      baseKnown = true;
      dirty = false;
      followPending = null;
      noteServer(p.pos, p.t);
      publish();
    } else if (followPending !== p || reqGesture !== gestureAt || reqView !== surface?.viewStamp()) {
      kickFollow();
    }
  }

  function sameLoaded(d) {
    return !(loadedVer && d.ver && loadedVer !== d.ver) && !(loadedMeta && d.meta && loadedMeta !== d.meta)
      && !(loadedDoc && d.doc && loadedDoc !== d.doc);
  }

  /** Ask whether another device saved a newer position and, if so, follow it (legacy rpSyncNewer). */
  async function syncNewer(_heavy = false, returning = false, force = false) {
    if (!file || surface?.pageHidden?.() || !restored) return;
    const current = file;
    const my = task;
    const g0 = gestureAt;
    const d = await post({ peek: { rel: readRel(current.rel) } });
    if (!d || my !== task || file !== current) return;
    if (!sameLoaded(d)) {
      followPending = null;
      markStale();
      return;
    }
    if (!loadedDoc && d.doc) loadedDoc = d.doc;
    baseKnown = true;
    if (d.t > seenT || (force && d.pos && d.t === seenT)) queueFollow(d.pos, d.t, Boolean(returning) && g0 === gestureAt);
    kickFollow();
  }

  async function applyPos(pos, my, matchByContent = false) {
    if (!pos) return true;
    const gesture = gestureAt;
    const request = intent;
    const epoch = restoreEpoch;
    const currentSurface = surface;
    const stillValid = () => !closed && my === task && request === intent && gesture === gestureAt
      && epoch === restoreEpoch && surface === currentSurface && paneVisible();
    const canPlace = () => stillValid() && hasGeometry();
    if (!canPlace()) return false;
    const translation = await currentSurface.restoreTranslate?.(pos, stillValid);
    if (!stillValid()) return false;
    if (translation != null) return translation;
    if (!canPlace()) return false;
    if (matchByContent) {
      return !pos.at || (await currentSurface.applyLight(pos, canPlace, true))
        || (canPlace() && await currentSurface.applyCross(pos, canPlace));
    }
    const view = pos.view;
    if ((view === 'text' || view === 'md') && currentSurface.kind() !== 'tp') {
      return currentSurface.kind() === view ? currentSurface.applyLight(pos, canPlace) : currentSurface.applyCross(pos, canPlace);
    }
    if (view === 'img') return currentSurface.applyLight(pos, canPlace);
    if (view !== 'pdf' && view !== 'orig' && currentSurface.kind() !== 'tp' && !pos.at) return true;
    // Paged, framed, and freshly-started translation views render progressively; stop polling at the deadline.
    return Boolean(await waitUntil({
      valid: canPlace, pollMs: APPLY_POLL_MS, fallbackMs: APPLY_POLL_LIMIT * APPLY_POLL_MS,
      place: ({ valid }) => currentSurface.kind() === view
        ? currentSurface.applyLight(pos, valid)
        : currentSurface.applyCross(pos, valid),
    }));
  }

  function settleRestored(rel, label) {
    setHold(false);
    restored = true;
    dirty = false;
    void trace(`restore ${label} ${rel}`);
    kickFollow();
    publish();
  }

  function retryRestore(rel, pos, my, n) {
    if (!sameFile(rel, my)) return;
    if (n >= RETRY_LIMIT) {
      setHold(false);
      void trace(`restore fail ${rel}`);
      notify?.(copy.restoreFailed);
      restored = true;
      dirty = false;
      publish();
      return;
    }
    setHold(true);
    later(async () => {
      if (!sameFile(rel, my) || restored) return;
      if (!hasGeometry()) { setHold(false); pending = { rel, pos, my }; return; }
      const ok = await withProgram(() => applyPos(pos, my));
      if (my !== task || restored) return;
      if (ok) settleRestored(rel, `ok@retry${n}`);
      else retryRestore(rel, pos, my, n + 1);
    }, RETRY_DELAY_MS);
  }

  async function restore(rel, pos, my) {
    restored = false;
    dirty = false;
    pending = null;
    if (!pos) { if (my === task) restored = true; publish(); return; }
    if (!hasGeometry()) { pending = { rel, pos, my }; return; }
    setHold(true);
    // Wait for content without a timeout: an unloaded view must never overwrite a saved position.
    let deferred = false;
    const ready = await waitUntil({
      valid: () => sameFile(rel, my) && !restored,
      pollMs: LOAD_POLL_MS,
      place() {
        if (!hasGeometry()) { setHold(false); pending = { rel, pos, my }; deferred = true; return true; }
        return Boolean(surface.loaded());
      },
    });
    if (!ready || deferred || !sameFile(rel, my) || restored) return;
    const ok = await withProgram(() => applyPos(pos, my));
    if (!sameFile(rel, my) || restored) return;
    if (ok) settleRestored(rel, 'ok');
    else retryRestore(rel, pos, my, 0);
  }

  function applyPending() {
    if (!pending || !hasGeometry()) return;
    const p = pending;
    pending = null;
    if (!file || file.rel !== p.rel || p.my !== task) return;
    if (p.localReload) {
      void withProgram(() => applyPos(p.pos, p.my, true)).then(() => {
        if (p.my === task) {
          restored = true;
          kickFollow();
          publish();
        }
      });
      return;
    }
    setHold(true);
    void withProgram(() => applyPos(p.pos, p.my)).then((ok) => {
      if (p.my !== task || restored) return;
      if (ok) {
        setHold(false);
        restored = true;
        dirty = false;
        kickFollow();
        publish();
      } else {
        retryRestore(p.rel, p.pos, p.my, 0);
      }
    });
  }

  /** The pane became visible: place a deferred restore, resume following, optionally ask for newer. */
  function reveal(sync = false) {
    if (!paneVisible()) return;
    applyPending();
    kickFollow();
    if (sync) void syncNewer(false, true);
  }

  /** "Start from here" while restoring: the reader explicitly takes over the current screen. */
  function takeOver() {
    restoreEpoch++;
    clearActiveWaits();
    setHold(false);
    restored = true;
    dirty = false;
    kickFollow();
    publish();
  }

  function setLoaded(loaded) {
    loadedDoc = loaded.doc;
    loadedVer = loaded.ver;
    loadedMeta = loaded.meta;
  }

  function resetFile() {
    task++;
    clearActiveWaits();
    restored = false;
    dirty = false;
    mark = null;
    firstScroll = 0;
    seenT = 0;
    baseKnown = false;
    lastServer = null;
    lastError = null;
    setLoaded({ doc: null, ver: '', meta: '' });
    followPending = null;
    pending = null;
    followTimer = cancel(followTimer);
    saveTimer = cancel(saveTimer);
    snapTimer = cancel(snapTimer);
    surface?.resetCache?.();
    setHold(false);
  }

  /**
   * Start switching documents: persist the current one, then reset. Resolves false when a newer
   * begin/close superseded this one while the flush was in flight (legacy pvIntent).
   */
  async function beginDocument(rel, name = null) {
    if (typeof rel !== 'string' || !rel) throw new TypeError('Expected a document path.');
    const mine = ++intent;
    await flush();
    if (closed || mine !== intent) return false;
    resetFile();
    file = { rel, name: name || rel.split('/').pop() || rel, id: null };
    publish();
    return true;
  }

  /**
   * The document `rel` is committed on screen: fetch its shared position (`open` with `no_ptr`),
   * record the loaded source tokens, and restore (or place `pos`, e.g. a reload's local anchor).
   */
  async function loadDocument(rel, options = null) {
    if (typeof rel !== 'string' || !rel) throw new TypeError('Expected a document path.');
    const { name = null, id = null, ver = '', meta = '', pos: localPos = null, mapPos = null, reload = false } = options ?? {};
    if (file?.rel !== rel || reload) {
      if (file?.rel !== rel) {
        intent++;
        void flush();
      }
      resetFile();
    }
    file = { rel, name: name || file?.name || rel.split('/').pop() || rel, id: id ?? file?.id ?? null };
    const my = task;
    publish();
    const d = await post({ open: { rel: readRel(rel), name: file.name, no_ptr: true } });
    if (!sameFile(rel, my)) return { ok: false, reason: 'superseded' };
    const loaded = recordLoaded({ ver: typeof ver === 'string' ? ver : '', meta: typeof meta === 'string' ? meta : '' }, d);
    setLoaded(loaded);
    if (file.id) openFiles?.setLoadedMetadata?.(file.id, { ver: loaded.ver || null, meta: loaded.meta || null });
    let got = null;
    if (d && !sameLoaded(d)) {
      markStale();
    } else if (d) {
      seenT = Number.isInteger(d.t) ? d.t : 0;
      baseKnown = true;
      got = d.pos || null;
      noteServer(got, seenT);
    }
    let pos = localPos || got;
    if (typeof mapPos === 'function') pos = mapPos(pos);
    if (reload && localPos) {
      let placed = !pos?.at && !pos?.tp?.on;
      if (hasGeometry()) placed = await withProgram(() => applyPos(pos, my, true));
      else pending = { rel, pos, my, localReload: true };
      if (!sameFile(rel, my)) return { ok: false, reason: 'superseded' };
      restored = !pending;
      kickFollow();
      publish();
      return { ok: Boolean(d), placed };
    }
    await restore(rel, pos, my);
    if (!sameFile(rel, my)) return { ok: false, reason: 'superseded' };
    kickFollow();
    publish();
    return { ok: Boolean(d), restored };
  }

  /** The current document failed to load: open the save gate so the error screen is not held. */
  function failDocument() {
    restored = true;
    setHold(false);
    publish();
  }

  /** Close the current document (legacy closeFile); `keepPointer` keeps the server's last-opened pointer. */
  function closeDocument(keepPointer = false) {
    void flush();
    if (!keepPointer && file) void post({ close: true, if_rel: readRel(file.rel) });
    intent++;
    resetFile();
    file = null;
    publish(keepPointer ? 'close_keep' : 'close');
  }

  /** The server's last-opened pointer with its shared position (`{last: true}`), or null on failure. */
  function last() {
    return post({ last: true });
  }

  function setFollowEnabled(on) {
    followEnabled = Boolean(on);
    try { storage?.setItem?.(FOLLOW_KEY, followEnabled ? '1' : '0'); } catch { /* preference is best effort */ }
    if (!followEnabled && followPending) {
      seenT = Math.max(seenT, followPending.t);
      followPending = null;
    }
    publish();
    if (followEnabled) void syncNewer(false, true, true);
  }

  function resync() {
    void control?.catchUp();
    void openFiles?.refresh?.();
    void syncNewer();
    kickFollow();
  }

  function acceptPosition(d) {
    if (!file || !baseKnown) return;
    const mine = d.doc && loadedDoc ? d.doc === loadedDoc : d.rel === readRel(file.rel);
    if (!mine || (d.ver && loadedVer && d.ver !== loadedVer) || !(d.t > seenT)) return;
    if (d.pos) queueFollow(d.pos, d.t);
    else if (restored) void syncNewer();
  }

  const watchClient = watch ? createDemandWatch({
    open: (callbacks) => createWatchClient({
      ...callbacks,
      url: WATCH_URL,
      eventSourceFactory: (url) => legacyEventSource(watchFactory(url)),
    }),
    reconnect: { timers, resumeCursor: false },
    onEvent(d) {
      if (d.kind === 'open_list') {
        openList = d;
        openFiles?.applyWatchSnapshot?.(d);
        publish('open_list');
      } else if (d.kind === 'ui') {
        control?.onEvent(d);
      } else if (d.kind === 'resync') {
        resync();
      } else {
        // Never advance reading CAS base from the transport cursor; only accept position frames.
        acceptPosition(d);
      }
    },
    onResync: () => resync(),
    onStatus(status, error = null) {
      watchStatus = status;
      watchError = error ? String(error?.message ?? error) : null;
      if (status === 'open') {
        if (watchOpened) resync();
        watchOpened = true;
      }
      publish();
    },
  }) : null;
  watchClient?.start();

  function attachSurface(next) {
    if (!next || typeof next.snapshot !== 'function') throw new TypeError('Expected a reading surface.');
    surface = next;
    return () => { if (surface === next) surface = null; };
  }

  function observe(fn) {
    if (typeof fn !== 'function') throw new TypeError('Expected an observer.');
    observers.add(fn);
    return () => observers.delete(fn);
  }

  function close() {
    if (closed) return;
    closed = true;
    clearActiveWaits();
    for (const id of pendingTimers) timers.clearTimeout(id);
    pendingTimers.clear();
    followPending = null;
    pending = null;
    observers.clear();
    watchClient?.dispose();
  }

  return {
    get state() { return state(); },
    get intent() { return intent; },
    get followEnabled() { return followEnabled; },
    get followStats() { return { ...followStats }; },
    attachSurface, observe, beginDocument, loadDocument, failDocument, closeDocument,
    snapshot: () => measure() || mark,
    flush, save, beacon, onScroll, userGesture, markUserScroll, scheduleSave, frameUserScroll,
    syncNewer, reveal, takeOver, setFollowEnabled, trace, last, close,
  };
}
