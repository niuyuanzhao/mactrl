import { observeSnapshot } from '../shared/events.js';
import { sortAlerts } from './model.js';

const POLL_MS = 30_000;
const MAX_BACKOFF_MS = 240_000;
const endpoint = '/api/alerts';

function isAlert(a) {
  return typeof a?.id === 'string' && a.id !== '' && (a.severity === 'critical' || a.severity === 'warning')
    && typeof a.title === 'string' && typeof a.detail === 'string' && Number.isFinite(a.since);
}

/** Poll /api/alerts while visible with single-flight observation, failure backoff, and pre-ACK GET fencing. */
export function createAlertsController({
  api, isVisible, onState, onCritical,
  setTimer = (fn, ms) => setTimeout(fn, ms), clearTimer = (id) => clearTimeout(id), now = Date.now,
}) {
  const lifetime = new AbortController();
  const pendingAcks = new Set();
  let state = { active: [], history: [], loaded: false, stale: false };
  let delay = POLL_MS;
  const publish = (next) => { state = next; onState(state); };
  const fail = () => { delay = Math.min(MAX_BACKOFF_MS, delay * 2); publish({ ...state, stale: true }); };
  const observer = observeSnapshot({
    want: () => !lifetime.signal.aborted && isVisible(),
    read: ({ signal }) => api.getJson(endpoint, { cache: 'no-store', signal }),
    intervalMs: () => delay,
    accept(result) {
      const { active, history } = result?.data ?? {};
      if (result?.ok && Array.isArray(active) && active.every(isAlert) && Array.isArray(history) && history.every(isAlert)) {
        const seen = new Map(state.active.filter((a) => a.severity === 'critical').map((a) => [a.id, a.since]));
        const fresh = state.loaded && isVisible() ? active.filter((a) => a.severity === 'critical' && seen.get(a.id) !== a.since) : [];
        delay = POLL_MS;
        publish({ active: sortAlerts(active), history: sortAlerts(history, true), loaded: true, stale: false });
        if (fresh.length) onCritical(fresh);
      } else fail();
    },
    onError: fail,
    timers: { setTimeout: setTimer, clearTimeout: clearTimer },
  });

  const refresh = () => observer.wake({ join: true });

  async function acknowledge(id, since) {
    const key = JSON.stringify([id, since]);
    const matches = (a) => a.id === id && a.since === since && a.acked_at == null;
    if (lifetime.signal.aborted || pendingAcks.has(key) || !state.active.some(matches)) return false;
    pendingAcks.add(key);
    try {
      const result = await api.postJson(`${endpoint}/ack`, { id, since }, { signal: lifetime.signal });
      if (!result.ok || result.data?.ok !== true || lifetime.signal.aborted) return false;
      observer.suspend();
      if (result.data.stale !== true) {
        publish({ ...state, active: state.active.map((a) => (matches(a) ? { ...a, acked_at: now() / 1000 } : a)) });
      }
      await refresh();
      return true;
    } finally { pendingAcks.delete(key); }
  }

  return { refresh, acknowledge, dispose() { lifetime.abort(); observer.dispose(); } };
}
