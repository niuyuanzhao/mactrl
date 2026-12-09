// /ws/voice transport: one socket while the overlay is open, 25 s application ping, capped doubling
// reconnect (1 s .. 15 s) only while the overlay is open and the page visible, and a terminal
// auth latch on close code 4401 (never reconnects). Text frames go to onText, binary frames
// (ArrayBuffer or Blob) to onBinary. Nothing happens until connect().
import { VOICE_WIRE } from './session.js';

const OPEN = 1;
const CONNECTING = 0;

/**
 * State is 'closed' | 'connecting' | 'open' | 'auth_expired'. isOpen() is the overlay's open
 * flag and isHidden() the page visibility; both gate reconnects.
 */
export function createVoiceConnection({
  url,
  socketFactory,
  isOpen,
  isHidden,
  onStateChange = () => {},
  onOpen = () => {},
  onText = () => {},
  onBinary = () => {},
  onClosed = () => {},
  onConnectError = () => {},
  setTimer,
  clearTimer,
  setRepeat,
  clearRepeat,
} = {}) {
  if (typeof socketFactory !== 'function') throw new TypeError('Expected a socket factory.');
  let socket = null;
  let state = 'closed';
  let everOpened = false;
  let backoffMs = VOICE_WIRE.reconnectMinMs;
  let reconnectTimer = null;
  let pingTimer = null;

  function setState(next) {
    state = next;
    onStateChange(state);
  }

  function clearTimers() {
    if (reconnectTimer !== null) {
      clearTimer(reconnectTimer);
      reconnectTimer = null;
    }
    if (pingTimer !== null) {
      clearRepeat(pingTimer);
      pingTimer = null;
    }
  }

  function sendRaw(payload) {
    if (!socket || socket.readyState !== OPEN) return false;
    try {
      socket.send(payload);
      return true;
    } catch {
      return false;
    }
  }

  const send = (obj) => sendRaw(JSON.stringify(obj));

  function scheduleReconnect() {
    if (!isOpen() || isHidden() || state === 'auth_expired' || reconnectTimer !== null) return;
    const delay = backoffMs;
    backoffMs = Math.min(VOICE_WIRE.reconnectMaxMs, backoffMs * 2);
    reconnectTimer = setTimer(() => {
      reconnectTimer = null;
      if (isOpen() && !isHidden()) connect();
    }, delay);
  }

  function connect() {
    if (!isOpen()) return;
    if (socket && (socket.readyState === OPEN || socket.readyState === CONNECTING)) return;
    clearTimers();
    setState('connecting');
    let sock;
    try {
      sock = socketFactory(url);
      sock.binaryType = 'arraybuffer';
    } catch {
      setState('closed');
      onConnectError();
      scheduleReconnect();
      return;
    }
    socket = sock;
    const current = () => socket === sock;

    sock.onopen = () => {
      if (!current() || !isOpen()) {
        try { sock.close(1000, 'stale'); } catch {}
        return;
      }
      everOpened = true;
      backoffMs = VOICE_WIRE.reconnectMinMs;
      pingTimer = setRepeat(() => {
        if (current() && sock.readyState === OPEN) send({ type: 'ping' });
      }, VOICE_WIRE.pingIntervalMs);
      setState('open');
      onOpen();
    };

    sock.onmessage = (ev) => {
      if (!current() || !isOpen()) return;
      const data = ev?.data;
      if (typeof data === 'string') {
        onText(data);
      } else if (data instanceof ArrayBuffer) {
        onBinary(data);
      } else if (data && typeof data.arrayBuffer === 'function') {
        data.arrayBuffer().then((buf) => {
          if (current() && isOpen()) onBinary(buf);
        }).catch(() => {});
      }
    };

    // onclose owns every reconnect and state decision.
    sock.onerror = () => {};

    sock.onclose = (ev) => {
      if (!current()) return;
      clearTimers();
      socket = null;
      const authExpired = ev?.code === 4401;
      state = authExpired ? 'auth_expired' : 'closed';
      onClosed({ authExpired });
      onStateChange(state);
      if (!authExpired && isOpen()) scheduleReconnect();
    };
  }

  /** Close for good (overlay closed): drop handlers so no late frame or reconnect can follow. */
  function disconnect() {
    clearTimers();
    const sock = socket;
    socket = null;
    if (sock) {
      sock.onopen = null;
      sock.onmessage = null;
      sock.onerror = null;
      sock.onclose = null;
      try { sock.close(1000, 'voice panel closed'); } catch {}
    }
    setState('closed');
  }

  /** Explicit reconnect (button or page became visible): restart the backoff ladder. */
  function reconnectNow() {
    if (state === 'auth_expired') return false;
    backoffMs = VOICE_WIRE.reconnectMinMs;
    connect();
    return true;
  }

  return {
    get state() { return state; },
    get everOpened() { return everOpened; },
    get hasSocket() { return socket !== null; },
    get isOpenSocket() { return Boolean(socket && socket.readyState === OPEN); },
    connect,
    disconnect,
    reconnectNow,
    send,
    sendRaw,
  };
}
