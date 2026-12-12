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
 * tell it from an explicit retire.
 */
export function createDetachedLease({
  window: win,
  document: doc = win?.document ?? null,
  kind,
  listen,
  isDisposed = () => false,
  describe = () => ({}),
  onOwned = () => {},
  onRetire = () => {},
  onAsk = null,
}) {
  if (typeof kind !== 'string' || !kind || typeof listen !== 'function') {
    throw new TypeError('Expected a window kind and a listen function.');
  }
  let bus = null;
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

  async function retire() {
    if (retired || retiring || isDisposed()) return;
    retiring = true;
    await onRetire();
    if (isDisposed()) return;
    retiring = false;
    retired = true;
    send('gone', { why: 'retired' });
    try { win?.close?.(); } catch { /* Desktop webviews may not support close. */ }
    showStub(true);
  }

  function onMessage({ data: m }) {
    if (m?.type === 'who') {
      if (!retired && !retiring) send('here');
      return;
    }
    if (m?.kind !== kind || typeof m.claim !== 'string' || !m.claim || retired || retiring) return;
    if (m.type === 'pull' && m.claim === ownId) {
      void retire();
      return;
    }
    if (m.type === 'explain-ask' && m.claim === ownId && typeof onAsk === 'function') {
      onAsk(m, (reply) => bus?.postMessage({ ...reply, kind, claim: ownId }));
      return;
    }
    if ((m.type === 'claim' || m.type === 'here') && Number.isFinite(m.at)
      && (m.at > ownAt || (m.at === ownAt && m.claim > ownId))) {
      void retire();
    }
  }

  /** Open the bus and claim, with the unload / bfcache / "continue here" wiring. Returns a closer. */
  function start() {
    if (!bus && typeof win?.BroadcastChannel === 'function') {
      bus = new win.BroadcastChannel(DETACHED_PANELS_CHANNEL);
      listen(bus, 'message', onMessage);
    }
    claim();
    listen(win, 'pagehide', () => { if (!retired) send('gone', { why: 'unload' }); });
    listen(win, 'pageshow', (event) => { if (event?.persisted && !retired) claim(); });
    listen(doc?.getElementById?.('window-continue'), 'click', claim);
    return () => { bus?.close?.(); bus = null; };
  }

  return {
    start,
    claim,
    retire,
    get retired() { return retired; },
    get retiring() { return retiring; },
  };
}
