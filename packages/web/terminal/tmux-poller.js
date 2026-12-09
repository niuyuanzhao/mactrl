// tmux window strip polling. Bells never reach the browser byte stream (tmux swallows BEL), so the
// strip polls GET /api/tmux/windows every 4 s while it is wanted (page visible, strip shown).
// A definite "no tmux" answer (200 with ok:false) twice in a row stops polling until the next kick;
// transient failures (network, 5xx) never clear the strip. The list is republished only on change.

const POLL_MS = 4000;
const FOCUS_THROTTLE_MS = 3000;
const STOP_AFTER_NO_TMUX = 2;

export function createTmuxPoller({
  fetchWindows,
  onList,
  isWanted = () => true,
  setRepeat = (fn, ms) => setInterval(fn, ms),
  clearRepeat = (id) => clearInterval(id),
  now = () => Date.now(),
} = {}) {
  if (typeof fetchWindows !== 'function' || typeof onList !== 'function') {
    throw new TypeError('Expected fetchWindows and onList callbacks.');
  }
  let timer = null;
  let fails = 0;
  let key = '';
  let epoch = 0;
  let focusAt = Number.NEGATIVE_INFINITY;
  let disposed = false;

  function stop() {
    if (timer !== null) {
      clearRepeat(timer);
      timer = null;
    }
  }

  async function poll() {
    if (disposed) return;
    const ep = epoch;
    let res;
    try {
      res = await fetchWindows();
    } catch {
      return;
    }
    if (disposed || ep !== epoch) return;
    const data = res?.data;
    if (!res?.ok || !data || typeof data.ok !== 'boolean') return;
    if (data.ok !== true || !Array.isArray(data.ws)) {
      const had = key !== '';
      fails += 1;
      key = '';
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

  function kick() {
    if (disposed) return;
    fails = 0;
    if (!isWanted()) {
      epoch += 1;
      stop();
      key = '';
      return;
    }
    if (timer === null) timer = setRepeat(() => { void poll(); }, POLL_MS);
    void poll();
  }

  // Window focus re-probes only when polling stopped (e.g. tmux was absent), throttled.
  function focusKick() {
    if (disposed || timer !== null) return;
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
    get polling() { return timer !== null; },
    kick,
    focusKick,
    poll,
    stop,
    dispose,
  };
}
