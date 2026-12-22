import { decodeServerFrame } from './wire.js';

function leaseUrl(url, selectPassive) {
  const [path, search = '', hash = ''] = String(url).match(/^([^?#]*)(\?[^#]*)?(#.*)?$/).slice(1);
  const query = new URLSearchParams(search);
  const passiveMode = selectPassive(query.getAll('passive').includes('1'));
  if (passiveMode) query.set('passive', '1');
  else query.delete('passive');
  const encoded = query.toString();
  return { url: `${path}${encoded ? `?${encoded}` : ''}${hash}`, passiveMode };
}

const RECONNECT_BASE_MS = 250;
const RECONNECT_MAX_MS = 10000;

/**
 * Terminal WebSocket session: exclusive lease (4409 eviction), auth latch (4401 or a confirmed 401
 * after a pre-open 1006), PTY death (terminado ["disconnect",1]) and optional transport
 * auto-reconnect with capped doubling backoff that never runs while the page is hidden.
 */
export function createTerminalSession({
  channel = 'main', wsUrl = channel === 'main' ? '/ws' : '/ws/sys',
  socketFactory = (url) => new WebSocket(url), isDetachedSurface = false,
  isVisible = () => true, shouldConnectPassive = null, onData, onStateChange, onAuthExpired, verifyAuth,
  onOpen, onPanel, onPasteLocal, onSelectionError,
  autoReconnect = false,
  setTimer = (fn, ms) => setTimeout(fn, ms),
  clearTimer = (id) => clearTimeout(id),
} = {}) {
  let socket = null;
  let connecting = false;
  let passiveMode = null;
  let generation = 0;
  let lifetime = 0;
  let status = 'idle';
  let termEvicted = false;
  let authExpired = false;
  let ptyDead = false;
  let ptyExitCode = null;
  let retry = 0;
  let retryTimer = null;
  let openedOnce = false;

  function snapshot() {
    return { channel, generation, status, termEvicted, authExpired, ptyDead, ptyExitCode, retry };
  }

  function shouldAutoReload() {
    return !isDetachedSurface && !termEvicted && !authExpired && !ptyDead && isVisible() === true;
  }

  function busy() {
    return connecting || socket !== null;
  }

  function clearRetry() {
    if (retryTimer !== null) {
      clearTimer(retryTimer);
      retryTimer = null;
    }
  }

  function resolveDynamicPassive() {
    if (typeof shouldConnectPassive === 'function') {
      return shouldConnectPassive() === true;
    }
    return undefined;
  }

  function scheduleReconnect() {
    if (!autoReconnect || !shouldAutoReload()) return false;
    clearRetry();
    const delay = Math.min(RECONNECT_MAX_MS, RECONNECT_BASE_MS * 2 ** retry);
    retry++;
    retryTimer = setTimer(() => {
      retryTimer = null;
      if (shouldAutoReload() && !busy()) {
        const passive = resolveDynamicPassive();
        connect(passive === true ? { passive: true } : undefined);
      }
    }, delay);
    return true;
  }

  function resume() {
    if (!shouldAutoReload() || busy()) return false;
    clearRetry();
    retry = 0;
    const passive = resolveDynamicPassive();
    return connect(passive === true ? { passive: true } : undefined).ok === true;
  }

  function connect({ passive, explicitGesture = false } = {}) {
    if (isDetachedSurface) return { ok: false, reason: 'detached_surface' };
    if (authExpired) return { ok: false, reason: 'auth_expired' };
    if (busy()) return { ok: false, reason: 'already_connected' };
    const explicit = explicitGesture === true;
    const reclaim = explicit && passive === false;
    if (termEvicted && !reclaim) return { ok: false, reason: 'evicted' };
    if (ptyDead && !explicit) return { ok: false, reason: 'pty_dead' };

    connecting = true;
    let current;
    try {
      const lease = leaseUrl(wsUrl, (configuredPassive) => !reclaim &&
        (passive === true || (passiveMode ?? configuredPassive) || (!explicit && isVisible() !== true)));
      current = socketFactory(lease.url);
      passiveMode = lease.passiveMode;
      socket = current;
    } finally {
      connecting = false;
    }
    clearRetry();
    const id = ++generation;
    const life = ++lifetime;
    const isCurrent = () => socket === current && generation === id && lifetime === life;
    let opened = false;
    status = 'connecting';
    termEvicted = false;
    ptyDead = false;
    ptyExitCode = null;
    current.onopen = () => {
      if (!isCurrent() || ptyDead) return;
      opened = true;
      retry = 0;
      status = 'open';
      const reconnected = openedOnce;
      openedOnce = true;
      onStateChange?.(snapshot());
      onOpen?.({ reconnected, generation: id });
    };
    current.onmessage = ({ data }) => {
      if (!isCurrent() || ptyDead) return;
      const frame = decodeServerFrame(data);
      if (frame.kind === 'disconnect') {
        ptyDead = true;
        ptyExitCode = frame.exitCode;
        status = 'pty_dead';
        onStateChange?.(snapshot());
      } else if (frame.kind === 'panel') {
        onPanel?.(frame.action, frame.ts);
      } else if (frame.kind === 'paste_local') {
        onPasteLocal?.();
      } else if (frame.kind === 'selection_error') {
        onSelectionError?.(frame.message);
      } else if (frame.kind === 'setup') {
        // terminado handshake frame; carries no terminal output.
      } else {
        onData?.(frame.data);
      }
    };
    current.onclose = async ({ code }) => {
      if (!isCurrent()) return;
      socket = null;
      termEvicted = code === 4409;
      authExpired = code === 4401;
      status = termEvicted ? 'evicted' : authExpired ? 'auth_expired' : ptyDead ? 'pty_dead' : 'closed';
      if (authExpired) onAuthExpired?.();
      onStateChange?.(snapshot());
      if (termEvicted || authExpired || ptyDead) return;
      if (code === 1006 && !opened && verifyAuth && id === generation && life === lifetime) {
        // WebSocket hides handshake HTTP status. Only a separate confirmed 401 can latch auth.
        let result;
        try { result = await verifyAuth(); } catch { result = null; }
        if (id !== generation || life !== lifetime) return;
        const unauthorized = result?.status == null ? result?.kind === 'auth' : result.status === 401;
        if (unauthorized) {
          authExpired = true;
          status = 'auth_expired';
          onAuthExpired?.();
          onStateChange?.(snapshot());
          return;
        }
        if (socket !== null) return;
      }
      scheduleReconnect();
    };
    onStateChange?.(snapshot());
    return { ok: true };
  }

  function send(payload) {
    if (!socket || typeof socket.send !== 'function') return false;
    if (socket.readyState !== undefined && socket.readyState !== 1) return false;
    try {
      socket.send(payload);
      return true;
    } catch {
      return false;
    }
  }

  function disconnect() {
    lifetime++;
    clearRetry();
    if (!socket) return false;
    const current = socket;
    socket = null;
    status = ptyDead ? 'pty_dead' : 'closed';
    current.close();
    onStateChange?.(snapshot());
    return true;
  }

  return {
    get state() { return snapshot(); },
    get socket() { return socket; },
    connect,
    disconnect,
    resume,
    send,
    shouldAutoReload,
  };
}

/**
 * Resume terminal sessions when the page becomes visible again (visibilitychange, bfcache pageshow,
 * network online). Returns a disposer.
 */
export function attachTerminalLifecycle({ window: win, document: doc, sessions = [] } = {}) {
  const offs = [];
  const resumeAll = () => {
    if (doc && doc.visibilityState === 'hidden') return;
    for (const session of sessions) {
      try { session?.resume?.(); } catch { /* A failing session must not block the others. */ }
    }
  };
  const on = (target, type, fn) => {
    if (!target || typeof target.addEventListener !== 'function') return;
    target.addEventListener(type, fn);
    offs.push(() => target.removeEventListener(type, fn));
  };
  on(doc, 'visibilitychange', resumeAll);
  on(win, 'pageshow', (event) => { if (event?.persisted) resumeAll(); });
  on(win, 'online', resumeAll);
  return () => {
    for (const off of offs.splice(0)) off();
  };
}
