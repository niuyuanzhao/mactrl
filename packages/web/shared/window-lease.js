// Ownership of a detached window as seen by the window that opened it. A detached window's pagehide
// also fires when it reloads, so an unload notice is not proof that it is gone: the owner keeps the
// window's claim until a live window reference reports it closed, or (without a reference, e.g. after
// the owner itself reloaded) until the reloaded page fails to announce itself within a grace period.
// One rule for every detached surface (preview popout, explainer, service and code windows).

export const UNLOAD_GRACE = Object.freeze({ withRef: 400, withoutRef: 1500 });
export const DETACHED_PANELS_CHANNEL = 'ws:detached-panels';

/**
 * Schedule the check that follows an unload notice. `stillPending()` turns false once the window
 * announced itself again (or the owner settled it some other way); `onGone()` runs only when the
 * window really went away. A reference that is still open means the window is reloading: the
 * owner's own liveness checks settle it if the new page never announces itself.
 */
export function confirmUnload({ later, ref = null, stillPending, onGone, grace = UNLOAD_GRACE }) {
  if (typeof later !== 'function' || typeof stillPending !== 'function' || typeof onGone !== 'function') {
    throw new TypeError('Expected later, stillPending and onGone functions.');
  }
  return later(() => {
    if (!stillPending()) return;
    if (ref && !ref.closed) return;
    onGone();
  }, ref ? grace.withRef : grace.withoutRef);
}

/**
 * The detached window's side of the lease (explainer, service and code windows). The window owns its
 * panel from its first line: `claim()` takes a fresh id and time, clears the retired stub, shows the
 * panel through `onOwned()` and announces itself; a newer claim of the same kind, or the opener's
 * pull, retires it through `onRetire()` (may be async) and leaves the retired stub. `describe()` adds
 * per-window fields (the service view) to every message; `onAsk(message, reply)` handles requests
 * addressed to this claim (explain-ask). An unload says `gone` with why:'unload' so the opener can
 * tell it from an explicit retire. Supply an external transport with postMessage/subscribe
 * (subscribe receives a MessageEvent and returns an unsubscribe), or a BroadcastChannel-like
 * EventTarget. Only internally created channels are closed. Adapters may override the close
 * effect and validate addressed pulls; the participant owns claim ordering and publication.
 */
export function createDetachedLease({
  window: win,
  document: doc = win?.document ?? null,
  kind,
  listen = (target, type, handler) => target?.addEventListener?.(type, handler),
  transport,
  isDisposed = () => false,
  describe = () => ({}),
  onOwned = () => {},
  onRetire = () => {},
  onAsk = null,
  acceptPull = () => true,
  closeWindow = () => win?.close?.(),
}) {
  if (typeof kind !== 'string' || !kind || typeof listen !== 'function') {
    throw new TypeError('Expected a window kind and a listen function.');
  }
  if (transport && (typeof transport.postMessage !== 'function' ||
      (typeof transport.subscribe !== 'function' && typeof transport.addEventListener !== 'function'))) {
    throw new TypeError('Expected a lease transport with send and subscribe methods.');
  }
  let bus = null;
  let running = false;
  let lifecycle = 0;
  let stop = null;
  let ownId = '';
  let ownAt = 0;
  let retired = false;
  let retiring = false;

  const send = (type, extra = {}) => {
    bus?.postMessage({ type, kind, claim: ownId, at: ownAt, ...describe(), ...extra });
  };
  const showStub = (shown) => {
    const el = doc?.getElementById?.('window-retired');
    if (shown) el?.removeAttribute?.('hidden');
    else el?.setAttribute?.('hidden', '');
    doc?.body?.classList?.toggle?.('window-retired', shown);
  };

  function claim() {
    if (retiring || isDisposed()) return;
    ownId = win?.crypto?.randomUUID?.() ?? `${Date.now()}-${Math.random()}`;
    ownAt = Date.now();
    retired = false;
    showStub(false);
    onOwned();
    send('claim');
  }

  async function retire(cause) {
    if (retired || retiring || isDisposed()) return;
    const generation = lifecycle;
    retiring = true;
    try {
      await onRetire(cause);
    } finally {
      if (generation === lifecycle) retiring = false;
    }
    if (generation !== lifecycle || isDisposed()) return;
    retired = true;
    send('gone', { why: 'retired' });
    try { closeWindow(cause); } catch { /* Desktop webviews may not support close. */ }
    showStub(true);
  }

  function onMessage({ data: m }) {
    if (isDisposed() || !ownId) return;
    if (m?.type === 'who') {
      if (!retired && !retiring) send('here');
      return;
    }
    if (m?.kind !== kind || typeof m.claim !== 'string' || !m.claim || retired || retiring) return;
    if (m.type === 'pull' && m.claim === ownId && acceptPull(m)) {
      void retire(m);
      return;
    }
    if (m.type === 'explain-ask' && m.claim === ownId && typeof onAsk === 'function') {
      const generation = lifecycle;
      const id = ownId;
      onAsk(m, (reply) => {
        if (generation === lifecycle && id === ownId && !retired && !retiring && !isDisposed()) {
          bus?.postMessage({ ...reply, kind, claim: id });
        }
      });
      return;
    }
    if ((m.type === 'claim' || m.type === 'here') && Number.isFinite(m.at)
      && (m.at > ownAt || (m.at === ownAt && m.claim > ownId))) {
      void retire(m);
    }
  }

  /** Bind a participant lifetime and claim immediately; return an idempotent closer. */
  function start() {
    if (running) return stop;
    bus = transport ?? (typeof win?.BroadcastChannel === 'function' ? new win.BroadcastChannel(DETACHED_PANELS_CHANNEL) : null);
    const generation = ++lifecycle;
    running = true;
    const cleanups = [];
    const fence = (handler) => (event) => { if (generation === lifecycle && !isDisposed()) handler(event); };
    const bind = (target, type, handler) => {
      const receive = fence(handler);
      const detach = listen(target, type, receive);
      cleanups.push(typeof detach === 'function' ? detach : () => target?.removeEventListener?.(type, receive));
    };
    stop = () => {
      if (generation !== lifecycle) return;
      lifecycle++;
      running = false;
      retiring = false;
      const current = bus;
      bus = null;
      try {
        for (const detach of cleanups) detach();
      } finally {
        if (!transport) current?.close?.();
      }
    };
    try {
      if (typeof bus?.subscribe === 'function') cleanups.push(bus.subscribe(fence(onMessage)));
      else if (bus) bind(bus, 'message', onMessage);
      claim();
      bind(win, 'pagehide', () => { if (!retired) send('gone', { why: 'unload' }); });
      bind(win, 'pageshow', (event) => { if (event?.persisted && !retired) claim(); });
      bind(doc?.getElementById?.('window-continue'), 'click', claim);
    } catch (error) {
      stop();
      throw error;
    }
    return stop;
  }

  return {
    start,
    claim,
    retire,
    get retired() { return retired; },
    get retiring() { return retiring; },
  };
}
