// /ws/voice transport backed by shared/events.js::createDemandWatch: one socket while open,
// 25 s ping, capped doubling reconnect (1 s..15 s) while open & visible, 4401 terminal auth latch.
import { createDemandWatch } from '../shared/events.js';
import { VOICE_WIRE } from './session.js';

const OPEN = 1;

/**
 * State is 'closed' | 'connecting' | 'open' | 'auth_expired'. `isOpen()` and `isHidden()` gate
 * reconnects; binary frames arrive as ArrayBuffer (or Blob converted to ArrayBuffer).
 */
export function createVoiceConnection({
  url, socketFactory, isOpen, isHidden,
  onStateChange = () => {}, onOpen = () => {}, onText = () => {}, onBinary = () => {},
  onClosed = () => {}, onConnectError = () => {},
  setTimer, clearTimer, setRepeat, clearRepeat,
} = {}) {
  if (typeof socketFactory !== 'function') throw new TypeError('Expected a socket factory.');
  let socket = null;
  let state = 'closed';
  let everOpened = false;
  let pingTimer = null;
  let closingPanel = false;

  const setState = (next) => { state = next; onStateChange(state); };
  const clearPing = () => { if (pingTimer !== null) { clearRepeat(pingTimer); pingTimer = null; } };
  const sendRaw = (payload) => {
    if (!socket || socket.readyState !== OPEN) return false;
    try { socket.send(payload); return true; } catch { return false; }
  };
  const send = (obj) => sendRaw(JSON.stringify(obj));

  const watch = createDemandWatch({
    authLatchCode: 4401,
    reconnect: Object.assign(
      (n) => (!isOpen() || isHidden() ? -1 : Math.min(VOICE_WIRE.reconnectMaxMs, VOICE_WIRE.reconnectMinMs * 2 ** n)),
      { timers: { setTimeout: (fn, ms) => setTimer(fn, ms), clearTimeout: (id) => clearTimer(id) }, resumeCursor: false },
    ),
    open({ onStatus }) {
      clearPing();
      setState('connecting');
      let sock;
      try {
        sock = socketFactory(url);
        sock.binaryType = 'arraybuffer';
      } catch (error) {
        setState('closed');
        onConnectError();
        onStatus('closed', error);
        return { close() {} };
      }
      socket = sock;
      const current = () => socket === sock;
      sock.onopen = () => {
        if (!current() || !isOpen()) { try { sock.close(1000, 'stale'); } catch {} return; }
        everOpened = true;
        pingTimer = setRepeat(() => { if (current() && sock.readyState === OPEN) send({ type: 'ping' }); }, VOICE_WIRE.pingIntervalMs);
        setState('open');
        onStatus('open');
        onOpen();
      };
      sock.onmessage = ({ data } = {}) => {
        if (!current() || !isOpen()) return;
        if (typeof data === 'string') onText(data);
        else if (data instanceof ArrayBuffer) onBinary(data);
        else if (data?.arrayBuffer) data.arrayBuffer().then((buf) => { if (current() && isOpen()) onBinary(buf); }).catch(() => {});
      };
      sock.onerror = () => {};
      sock.onclose = (ev) => {
        if (!current()) return;
        clearPing();
        socket = null;
        const authExpired = ev?.code === 4401;
        state = authExpired ? 'auth_expired' : 'closed';
        onClosed({ authExpired });
        onStateChange(state);
        onStatus(authExpired ? 'auth-expired' : 'closed', ev);
      };
      return {
        close() {
          clearPing();
          if (socket === sock) socket = null;
          sock.onopen = sock.onmessage = sock.onerror = sock.onclose = null;
          try { sock.close(1000, closingPanel ? 'voice panel closed' : 'stale'); } catch {}
        },
      };
    },
  });

  function connect() {
    if (!isOpen() || state === 'auth_expired' || (socket && socket.readyState <= OPEN)) return;
    watch.start();
  }

  /** Close for good (overlay closed): drop handlers so no late frame or reconnect can follow. */
  function disconnect() {
    closingPanel = true;
    try { watch.stop(); } finally { closingPanel = false; }
    clearPing();
    socket = null;
    setState('closed');
  }

  /** Explicit reconnect (button or page became visible): restart the backoff ladder. */
  function reconnectNow() {
    if (state === 'auth_expired' || watch.authLatched) return false;
    if (isOpen()) { watch.stop(); watch.start(); }
    return true;
  }

  return {
    get state() { return state; },
    get everOpened() { return everOpened; },
    get hasSocket() { return socket !== null; },
    get isOpenSocket() { return Boolean(socket && socket.readyState === OPEN); },
    connect, disconnect, reconnectNow, send, sendRaw,
  };
}
