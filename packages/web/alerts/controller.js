import { sortAlerts } from './model.js';

const POLL_MS = 30_000;
const MAX_BACKOFF_MS = 240_000;
const endpoint = '/api/alerts';

function isAlert(alert) {
  return typeof alert?.id === 'string' && alert.id !== ''
    && (alert.severity === 'critical' || alert.severity === 'warning')
    && typeof alert.title === 'string' && typeof alert.detail === 'string'
    && Number.isFinite(alert.since);
}

export function createAlertsController({
  api, isVisible, onState, onCritical,
  setTimer = setTimeout, clearTimer = clearTimeout, now = Date.now,
}) {
  const lifetime = new AbortController();
  const pendingAcks = new Set();
  let state = { active: [], history: [], loaded: false, stale: false };
  let delay = POLL_MS;
  let timer = null;
  let flight = null;

  function stopPoll() {
    clearTimer(timer);
    timer = null;
    const previous = flight;
    flight = null;
    previous?.abort.abort();
  }

  function publish(next) {
    state = next;
    onState(state);
  }

  async function sample(current) {
    const result = await api.getJson(endpoint, { cache: 'no-store', signal: current.abort.signal });
    if (flight !== current) return;
    flight = null;
    const { active, history } = result.data ?? {};
    if (result.ok && Array.isArray(active) && active.every(isAlert)
        && Array.isArray(history) && history.every(isAlert)) {
      const seen = new Map(state.active.filter((alert) => alert.severity === 'critical')
        .map((alert) => [alert.id, alert.since]));
      const fresh = state.loaded && isVisible() ? active.filter((alert) => (
        alert.severity === 'critical' && seen.get(alert.id) !== alert.since
      )) : [];
      delay = POLL_MS;
      publish({ active: sortAlerts(active), history: sortAlerts(history, true), loaded: true, stale: false });
      if (fresh.length) onCritical(fresh);
    } else {
      delay = Math.min(MAX_BACKOFF_MS, delay * 2);
      publish({ ...state, stale: true });
    }
    if (!lifetime.signal.aborted && isVisible()) timer = setTimer(refresh, delay);
  }

  function refresh() {
    clearTimer(timer);
    timer = null;
    if (lifetime.signal.aborted || !isVisible()) {
      stopPoll();
      return;
    }
    if (flight) return flight.done;
    const current = { abort: new AbortController() };
    flight = current;
    current.done = sample(current);
    return current.done;
  }

  async function acknowledge(id, since) {
    const key = JSON.stringify([id, since]);
    const matches = (alert) => alert.id === id && alert.since === since && alert.acked_at == null;
    if (lifetime.signal.aborted || pendingAcks.has(key) || !state.active.some(matches)) return false;
    pendingAcks.add(key);
    try {
      const result = await api.postJson(`${endpoint}/ack`, { id, since }, { signal: lifetime.signal });
      if (!result.ok || result.data?.ok !== true || lifetime.signal.aborted) return false;
      // Only a confirmed acknowledgement can update this incident. Read back either way,
      // without letting a GET dispatched before the POST undo the confirmed state.
      stopPoll();
      if (result.data.stale !== true) {
        publish({ ...state, active: state.active.map((alert) => (
          matches(alert) ? { ...alert, acked_at: now() / 1000 } : alert
        )) });
      }
      await refresh();
      return true;
    } finally {
      pendingAcks.delete(key);
    }
  }

  return {
    refresh,
    acknowledge,
    dispose() {
      lifetime.abort();
      stopPoll();
    },
  };
}
