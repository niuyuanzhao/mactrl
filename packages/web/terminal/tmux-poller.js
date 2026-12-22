// tmux window strip synchronization: demand-owned SSE (/api/tmux/watch) with single-flight 4 s
// fallback GETs. Two definite "no tmux" answers stop polling; one ingress fences older GETs.

import { createDemandWatch, createWatchClient, observeSnapshot } from '../shared/events.js';

const POLL_MS = 4000, FOCUS_THROTTLE_MS = 3000, STOP_AFTER_NO_TMUX = 2;
const WATCH_RECONNECT_BASE_MS = 1500, WATCH_RECONNECT_MAX_MS = 15000;

/** Extract the authoritative window list from an available tmux snapshot. */
export function readTmuxWindowList(data) {
  if (data?.ok !== true) return null;
  return Array.isArray(data.ws) ? data.ws : Array.isArray(data.windows) ? data.windows : null;
}

/** Synchronize tmux windows via demand-owned SSE + single-flight fallback GETs. */
export function createTmuxPoller({
  fetchWindows, onList, isWanted = () => true, watchUrl = null, watchFactory = null,
  setRepeat = (fn, ms) => setInterval(fn, ms), clearRepeat = (id) => clearInterval(id),
  setTimer = (fn, ms) => setTimeout(fn, ms), clearTimer = (id) => clearTimeout(id), now = () => Date.now(),
} = {}) {
  if (typeof fetchWindows !== 'function' || typeof onList !== 'function') throw new TypeError('Expected fetchWindows and onList callbacks.');
  let repeatTimer = null, watch = null, watchOpen = false, watchWanted = false, fails = 0, key = '';
  let focusAt = Number.NEGATIVE_INFINITY, disposed = false, allowWhileWatching = false;
  const timers = { setTimeout: setTimer, clearTimeout: clearTimer };
  const resolveFactory = () => (!watchUrl ? null : typeof watchFactory === 'function' ? watchFactory
    : typeof globalThis.EventSource === 'function' ? (url) => new globalThis.EventSource(url) : null);
  const stopPollTimer = () => { if (repeatTimer !== null) { clearRepeat(repeatTimer); repeatTimer = null; } };
  const ensurePollTimer = () => { if (!disposed && repeatTimer === null && isWanted()) repeatTimer = setRepeat(() => { void poll(); }, POLL_MS); };

  function applyPayload(data, { fromWatch = false } = {}) {
    if (!data || typeof data !== 'object' || typeof data.ok !== 'boolean') return;
    const rawList = readTmuxWindowList(data);
    if (!rawList) {
      const had = key !== ''; key = '';
      if (fromWatch) { if (had || fails === 0) onList([]); fails = Math.max(fails, 1); return; }
      fails += 1; if (had || fails === 1) onList([]); if (fails >= STOP_AFTER_NO_TMUX) stop();
      return;
    }
    fails = 0;
    const next = JSON.stringify(rawList);
    if (next !== key) { key = next; onList(rawList); }
  }

  const observer = observeSnapshot({
    want: () => !disposed && isWanted(),
    read: ({ signal }) => fetchWindows({ signal }),
    accept(res) {
      const allow = allowWhileWatching; allowWhileWatching = false;
      if ((!watchOpen || allow) && res?.ok) applyPayload(res.data);
    },
    onError: () => { allowWhileWatching = false; },
    timers,
  });

  function applyWatch(data) {
    watchOpen = true; stopPollTimer(); allowWhileWatching = false; observer.invalidate();
    applyPayload(data, { fromWatch: true });
  }

  function ensureWatch() {
    if (watch) return watch;
    const factory = resolveFactory();
    if (!factory) return null;
    watch = createDemandWatch({
      open: (cbs) => createWatchClient({ url: watchUrl, eventSourceFactory: factory, ...cbs }),
      onEvent: applyWatch,
      onResync(data) { applyWatch(data); if (typeof data?.ok !== 'boolean') void poll({ allowWhileWatching: true }); },
      onStatus(status) {
        if (disposed) return;
        if (status === 'open') { watchOpen = true; stopPollTimer(); }
        else if (status === 'reconnecting' || status === 'closed') { watchOpen = false; if (watchWanted) ensurePollTimer(); }
      },
      reconnect: Object.assign((n) => Math.min(WATCH_RECONNECT_MAX_MS, WATCH_RECONNECT_BASE_MS * 2 ** n), { timers, resumeCursor: false }),
    });
    return watch;
  }

  function stop() { watchWanted = watchOpen = allowWhileWatching = false; stopPollTimer(); observer.suspend(); watch?.stop(); }

  async function poll({ allowWhileWatching: allow = false } = {}) {
    if (disposed || !isWanted() || (watchOpen && !allow)) return null;
    if (allow) allowWhileWatching = true;
    return observer.wake({ join: true });
  }

  function kick() {
    if (disposed) return;
    fails = 0;
    if (!isWanted()) { stop(); key = ''; return; }
    const w = ensureWatch();
    if (w) {
      if (!watchWanted) { watchWanted = true; w.start(); if (!watchOpen) { ensurePollTimer(); void poll(); } return; }
      if (watchOpen) return;
      w.kick();
    }
    ensurePollTimer(); void poll();
  }

  function focusKick() {
    if (disposed || repeatTimer !== null || watchOpen) return;
    const t = now(); if (t - focusAt < FOCUS_THROTTLE_MS) return;
    focusAt = t; kick();
  }

  return {
    get polling() { return repeatTimer !== null || watchOpen; },
    get watching() { return watchOpen; },
    kick, focusKick, poll, refresh: () => poll({ allowWhileWatching: true }), stop,
    dispose() { disposed = true; watchWanted = false; watchOpen = false; stopPollTimer(); observer.dispose(); watch?.dispose(); watch = null; },
  };
}
