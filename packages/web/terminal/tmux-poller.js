// tmux window strip synchronization: prefers real-time SSE (/api/tmux/watch, ~15ms updates via
// tmux wait-for hooks) and falls back automatically to 4 s polling when SSE is unavailable or
// disconnected. Two consecutive definite "no tmux" answers stop polling until the next kick;
// transient failures (network, 5xx) never clear the strip. The list is republished only on change.

import { createWatchClient } from '../shared/events.js';

const POLL_MS = 4000;
const FOCUS_THROTTLE_MS = 3000;
const STOP_AFTER_NO_TMUX = 2;
const WATCH_RECONNECT_BASE_MS = 1500;
const WATCH_RECONNECT_MAX_MS = 15000;

export function createTmuxPoller({
  fetchWindows,
  onList,
  isWanted = () => true,
  watchUrl = null,
  watchFactory = null,
  setRepeat = (fn, ms) => setInterval(fn, ms),
  clearRepeat = (id) => clearInterval(id),
  setTimer = (fn, ms) => setTimeout(fn, ms),
  clearTimer = (id) => clearTimeout(id),
  now = () => Date.now(),
} = {}) {
  if (typeof fetchWindows !== 'function' || typeof onList !== 'function') {
    throw new TypeError('Expected fetchWindows and onList callbacks.');
  }
  let timer = null;
  let watchClient = null;
  let watchOpen = false;
  let watchReconnectTimer = null;
  let watchReconnectDelay = WATCH_RECONNECT_BASE_MS;
  let fails = 0;
  let key = '';
  let epoch = 0;
  let focusAt = Number.NEGATIVE_INFINITY;
  let disposed = false;

  function resolveWatchFactory() {
    if (!watchUrl) return null;
    if (typeof watchFactory === 'function') return watchFactory;
    return typeof globalThis.EventSource === 'function' ? (url) => new globalThis.EventSource(url) : null;
  }

  function stopPollTimer() {
    if (timer !== null) {
      clearRepeat(timer);
      timer = null;
    }
  }

  function ensurePollTimer() {
    if (disposed || timer !== null || !isWanted()) return;
    timer = setRepeat(() => { void poll(); }, POLL_MS);
  }

  function clearWatchReconnect() {
    if (watchReconnectTimer !== null) {
      clearTimer(watchReconnectTimer);
      watchReconnectTimer = null;
    }
  }

  function stopWatch() {
    clearWatchReconnect();
    watchOpen = false;
    const client = watchClient;
    watchClient = null;
    if (client) {
      try { client.close(); } catch {}
    }
  }

  function stop() {
    stopPollTimer();
    stopWatch();
  }

  function applyPayload(data, { fromWatch = false } = {}) {
    if (!data || typeof data !== 'object' || typeof data.ok !== 'boolean') return;
    if (data.ok !== true || !Array.isArray(data.ws)) {
      const had = key !== '';
      key = '';
      if (fromWatch) {
        if (had || fails === 0) onList([]);
        fails = Math.max(fails, 1);
        return;
      }
      fails += 1;
      if (had || fails === 1) onList([]);
      if (fails >= STOP_AFTER_NO_TMUX) stop();
      return;
    }
    fails = 0;
    const next = JSON.stringify(data.ws);
    if (next === key) return;
    key = next;
    onList(data.ws);
  }

  function scheduleWatchReconnect() {
    if (disposed || !watchUrl || !isWanted() || watchClient || watchReconnectTimer !== null) return;
    const delay = watchReconnectDelay;
    watchReconnectDelay = Math.min(watchReconnectDelay * 2, WATCH_RECONNECT_MAX_MS);
    watchReconnectTimer = setTimer(() => {
      watchReconnectTimer = null;
      if (!disposed && isWanted() && !watchClient) startWatch();
    }, delay);
  }

  function startWatch() {
    if (disposed || watchClient) return Boolean(watchClient);
    const factory = resolveWatchFactory();
    if (!factory) return false;
    clearWatchReconnect();
    try {
      watchClient = createWatchClient({
        url: watchUrl,
        eventSourceFactory: factory,
        onEvent: (data) => {
          if (disposed) return;
          watchOpen = true;
          watchReconnectDelay = WATCH_RECONNECT_BASE_MS;
          stopPollTimer();
          applyPayload(data, { fromWatch: true });
        },
        onResync: (data) => {
          if (disposed) return;
          watchOpen = true;
          watchReconnectDelay = WATCH_RECONNECT_BASE_MS;
          stopPollTimer();
          if (data && typeof data.ok === 'boolean') applyPayload(data, { fromWatch: true });
          else void poll({ allowWhileWatching: true });
        },
        onStatus: (status) => {
          if (disposed) return;
          if (status === 'open') {
            watchOpen = true;
            watchReconnectDelay = WATCH_RECONNECT_BASE_MS;
            stopPollTimer();
          } else if (status === 'reconnecting') {
            watchOpen = false;
            ensurePollTimer();
          } else if (status === 'closed') {
            if (!watchClient) return;
            watchClient = null;
            watchOpen = false;
            ensurePollTimer();
            scheduleWatchReconnect();
          }
        },
      });
      return true;
    } catch {
      watchClient = null;
      watchOpen = false;
      return false;
    }
  }

  async function poll({ allowWhileWatching = false } = {}) {
    if (disposed) return;
    const ep = epoch;
    let res;
    try {
      res = await fetchWindows();
    } catch {
      return;
    }
    if (disposed || ep !== epoch || (watchOpen && !allowWhileWatching)) return;
    if (!res?.ok) return;
    applyPayload(res.data);
  }

  function kick() {
    if (disposed) return;
    fails = 0;
    if (!isWanted()) {
      epoch += 1;
      stop();
      key = '';
      return;
    }
    if (watchUrl && resolveWatchFactory()) {
      if (!watchClient) {
        if (startWatch()) {
          // Keep polling as a fallback until the SSE stream opens, and fetch immediately once.
          ensurePollTimer();
          void poll();
          return;
        }
      } else if (watchOpen) {
        return;
      }
    }
    ensurePollTimer();
    void poll();
  }

  // Window focus re-probes only when both SSE and polling are stopped (e.g. tmux was absent), throttled.
  function focusKick() {
    if (disposed || timer !== null || watchOpen) return;
    const t = now();
    if (t - focusAt < FOCUS_THROTTLE_MS) return;
    focusAt = t;
    kick();
  }

  function dispose() {
    disposed = true;
    epoch += 1;
    stop();
  }

  return {
    get polling() { return timer !== null || watchOpen; },
    get watching() { return watchOpen; },
    kick,
    focusKick,
    poll,
    stop,
    dispose,
  };
}
