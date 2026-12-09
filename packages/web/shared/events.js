const timerLimit = 2 ** 31 - 1;

export class WaiterRegistry {
  #waiters = new Set();

  wait(predicate, timeoutMs = 5000) {
    if (typeof predicate !== 'function' || !Number.isFinite(timeoutMs) || timeoutMs < 0 || timeoutMs > timerLimit) {
      return Promise.reject(new TypeError('Expected a predicate and a valid timeout.'));
    }
    return new Promise((resolve) => {
      const waiter = { predicate, resolve, timer: setTimeout(() => this.#settle(waiter, null), timeoutMs) };
      this.#waiters.add(waiter);
    });
  }

  #settle(waiter, message) {
    if (!this.#waiters.delete(waiter)) return false;
    clearTimeout(waiter.timer);
    waiter.resolve(message);
    return true;
  }

  resolve(message) {
    for (const waiter of this.#waiters) {
      if (waiter.predicate(message) && this.#settle(waiter, message)) return true;
    }
    return false;
  }

  clear() {
    for (const waiter of this.#waiters) this.#settle(waiter, null);
  }
}

function cursorUrl(url, seq) {
  const raw = String(url);
  const hashAt = raw.indexOf('#');
  const base = hashAt < 0 ? raw : raw.slice(0, hashAt);
  const hash = hashAt < 0 ? '' : raw.slice(hashAt);
  const queryAt = base.indexOf('?');
  const path = queryAt < 0 ? base : base.slice(0, queryAt);
  const query = new URLSearchParams(queryAt < 0 ? '' : base.slice(queryAt + 1));
  if (seq === null) query.delete('after');
  else query.set('after', String(seq));
  const search = query.toString();
  return search ? `${path}?${search}${hash}` : `${path}${hash}`;
}

function isCursor(seq) {
  return Number.isSafeInteger(seq) && seq >= 0;
}

export function createWatchClient({
  url, eventSourceFactory = (path) => new EventSource(path),
  onEvent, onResync, onStatus, initialCursor = null,
}) {
  let lastSeq = initialCursor;
  let source = null;
  let detach = null;

  function stopSource() {
    if (!source) return false;
    const current = source;
    const remove = detach;
    source = null;
    detach = null;
    remove?.();
    current.close();
    return true;
  }

  function reconnectWithCursor(seq = lastSeq) {
    if (seq !== null && !isCursor(seq)) throw new TypeError('Invalid watch cursor.');
    stopSource();
    const current = eventSourceFactory(cursorUrl(url, seq));
    const receive = (event) => {
      if (source !== current) return;
      let data;
      try {
        data = JSON.parse(event.data);
        if (!data || typeof data !== 'object' || Array.isArray(data)) throw new TypeError('Expected a watch event object.');
      } catch (error) {
        onStatus?.('invalid-message', error);
        return;
      }
      const reason = [event.type, data.kind, data.type, data.reason]
        .find((value) => value === 'resync' || value === 'watch_sync');
      const receivedSeq = isCursor(data.seq) ? data.seq : /^\d+$/.test(event.lastEventId) ? Number(event.lastEventId) : null;
      if (isCursor(receivedSeq) && (reason || lastSeq === null || receivedSeq > lastSeq)) lastSeq = receivedSeq;
      if (reason) onResync?.(data, reason);
      else onEvent?.(data);
    };
    const listeners = {
      message: receive,
      resync: receive,
      watch_sync: receive,
      open: () => { if (source === current) onStatus?.('open'); },
      error: () => {
        // Native reconnect keeps Last-Event-ID on this source.
        if (source !== current) return;
        if (current.readyState === 2) {
          stopSource();
          onStatus?.('closed');
        } else {
          onStatus?.('reconnecting');
        }
      },
    };
    const attached = [];
    const removeAttached = () => {
      for (const [type, listener] of attached) current.removeEventListener(type, listener);
    };
    try {
      for (const [type, listener] of Object.entries(listeners)) {
        current.addEventListener(type, listener);
        attached.push([type, listener]);
      }
    } catch (error) {
      try { removeAttached(); } catch {}
      try { current.close(); } catch {}
      throw error;
    }
    source = current;
    detach = removeAttached;
    lastSeq = seq;
    onStatus?.('connecting');
  }

  function close() {
    if (stopSource()) onStatus?.('closed');
  }

  reconnectWithCursor();
  return { get lastSeq() { return lastSeq; }, reconnectWithCursor, close };
}

const bridgeVersion = 1;

function makeAddress() {
  return Array.from(crypto.getRandomValues(new Uint32Array(4)), (part) => part.toString(16).padStart(8, '0')).join('');
}

function hasText(value) {
  return typeof value === 'string' && value.trim() !== '';
}

function defaultOriginCheck(origin) {
  const expected = globalThis.location?.origin;
  return typeof expected === 'string' && expected !== '' && expected !== 'null' && origin === expected;
}

export function createChannelBridge({
  channelName, channelFactory = (name) => new BroadcastChannel(name), originCheck, timeoutMs = 5000,
}) {
  if (!hasText(channelName) || !Number.isSafeInteger(timeoutMs) || timeoutMs <= 0 || timeoutMs > timerLimit) {
    throw new TypeError('Expected a channel name and a positive timeout.');
  }
  if (originCheck !== undefined && typeof originCheck !== 'function') {
    throw new TypeError('Expected originCheck to be a function.');
  }
  const verifyOrigin = originCheck ?? defaultOriginCheck;
  const address = makeAddress();
  const channel = channelFactory(channelName);
  const waiters = new WaiterRegistry();
  const handlers = new Map();
  let closed = false;
  let nextId = 0;

  function admitOrigin(event) {
    try {
      return verifyOrigin(event.origin, event) === true;
    } catch {
      return false;
    }
  }

  function receive(event) {
    if (closed || !admitOrigin(event)) return;
    const message = event.data;
    if (message?.version !== bridgeVersion || message.to !== address || !hasText(message.from) ||
        message.from === address || !hasText(message.id) || !hasText(message.type) ||
        !Number.isSafeInteger(message.expiresAt) || message.expiresAt <= Date.now()) return;
    if (message.kind === 'response') {
      waiters.resolve(message);
    } else if (message.kind === 'request') {
      const { from, id, type, expiresAt } = message;
      let replied = false;
      const reply = (payload) => {
        if (closed || replied || expiresAt <= Date.now()) return false;
        replied = true;
        try {
          channel.postMessage({ version: bridgeVersion, kind: 'response', from: address, to: from, id, type, expiresAt, payload });
        } catch (error) {
          replied = false;
          throw error;
        }
        return true;
      };
      handlers.get(type)?.(message, reply);
    }
  }

  async function request(to, type, payload) {
    if (closed) return null;
    if (!hasText(to) || to === address || !hasText(type)) throw new TypeError('Expected a peer address and request type.');
    const id = String(++nextId);
    const expiresAt = Date.now() + timeoutMs;
    const matches = (message) => message.from === to && message.id === id &&
      message.type === type && message.expiresAt === expiresAt;
    const reply = waiters.wait(matches, timeoutMs);
    try {
      channel.postMessage({ version: bridgeVersion, kind: 'request', from: address, to, id, type, expiresAt, payload });
    } catch (error) {
      waiters.resolve({ from: to, id, type, expiresAt });
      throw error;
    }
    return reply;
  }

  function onRequest(type, handler) {
    if (closed || !hasText(type) || typeof handler !== 'function' || handlers.has(type)) {
      throw new TypeError('Expected an open channel and a new request handler type.');
    }
    handlers.set(type, handler);
    return () => handlers.get(type) === handler && handlers.delete(type);
  }

  function close() {
    if (closed) return;
    closed = true;
    waiters.clear();
    handlers.clear();
    channel.removeEventListener('message', receive);
    channel.close();
  }

  channel.addEventListener('message', receive);
  return { address, request, onRequest, close };
}
