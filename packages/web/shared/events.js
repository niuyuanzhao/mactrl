const timerLimit = 2 ** 31 - 1;
const validDelay = (delay) => Number.isFinite(delay) && delay >= 0 && delay <= timerLimit;

// Browser window.setTimeout/clearTimeout throw TypeError("Illegal invocation") when called with
// a plain-object receiver (e.g. timers = { setTimeout, clearTimeout }). Normalize once at entry.
export function normalizeTimers(timers, owner = globalThis) {
  const clock = {};
  for (const method of ['setTimeout', 'clearTimeout', 'requestAnimationFrame', 'cancelAnimationFrame']) {
    const candidate = timers?.[method];
    const receiver = candidate && candidate === globalThis[method] ? globalThis
      : typeof candidate === 'function' && candidate !== owner[method] ? timers : owner;
    const fn = typeof candidate === 'function' ? candidate : owner[method];
    if (typeof fn === 'function') clock[method] = fn.bind(receiver);
    else if (method.endsWith('Timeout')) clock[method] = globalThis[method].bind(globalThis);
  }
  return clock;
}

/** Resolve a same-origin HTTP(S) path to a canonical WebSocket URL, without a fragment. */
export function formatWsUrl(path, loc = globalThis.location) {
  const base = new URL(loc?.href ?? loc?.origin ?? `${loc?.protocol}//${loc?.host ?? ''}`);
  const url = new URL(path, base);
  const protocol = base.protocol === 'https:' ? 'wss:' : 'ws:';
  const socketOrigin = `${protocol}//${base.host}`;
  if (!['http:', 'https:'].includes(base.protocol) || ![base.protocol, protocol].includes(url.protocol) ||
      ![base.origin, socketOrigin].includes(url.origin) || url.username || url.password) {
    throw new TypeError('Expected a same-origin WebSocket path.');
  }
  url.protocol = protocol;
  url.hash = '';
  return url.href;
}

/** Manage bounded, instance-local waits for already-admitted messages. */
export class WaiterRegistry {
  #waiters = new Set();
  #timers;

  constructor({ timers = globalThis } = {}) {
    this.#timers = normalizeTimers(timers);
  }

  /** Wait for the first match, or null on timeout or clear. */
  wait(predicate, timeoutMs = 5000) {
    return this.#register(predicate, timeoutMs);
  }

  #register(predicate, timeoutMs, onTimeout, send) {
    let waiter;
    const promise = new Promise((resolve, reject) => {
      if (typeof predicate !== 'function' || !validDelay(timeoutMs)) {
        reject(new TypeError('Expected a predicate and a valid timeout.'));
        return;
      }
      waiter = { predicate, resolve, reject, timer: this.#timers.setTimeout(() => {
        if (this.#settle(waiter, null)) onTimeout?.();
      }, timeoutMs) };
      this.#waiters.add(waiter);
      if (!send) return;
      try {
        Promise.resolve(send()).catch((error) => this.#settle(waiter, null, { error }));
      } catch (error) {
        this.#settle(waiter, null, { error });
      }
    });
    return send ? Object.assign(promise, { cancel: () => this.#settle(waiter, null) }) : promise;
  }

  /** Arm before sending once. Match message.id (or a predicate); cancel() settles this wait with null. */
  sendAndWait(id, sendFn, { timeoutMs = 5000, onTimeout } = {}) {
    const matches = typeof id === 'function' ? id : (message) => message?.id === id;
    return this.#register(matches, timeoutMs, () => onTimeout?.(id), () => sendFn(id));
  }

  #settle(waiter, message, failure) {
    if (!this.#waiters.delete(waiter)) return false;
    this.#timers.clearTimeout(waiter.timer);
    if (failure) waiter.reject(failure.error);
    else waiter.resolve(message);
    return true;
  }

  /** Consume at most one matching waiter. Call only after validating source and scope. */
  resolve(message) {
    for (const waiter of this.#waiters) {
      if (waiter.predicate(message) && this.#settle(waiter, message)) return true;
    }
    return false;
  }

  /** Cancel every outstanding wait without closing the registry. */
  clear() {
    for (const waiter of this.#waiters) this.#settle(waiter, null);
  }
}

function cursorUrl(url, seq, param) {
  const raw = String(url);
  const hashAt = raw.indexOf('#');
  const base = hashAt < 0 ? raw : raw.slice(0, hashAt);
  const hash = hashAt < 0 ? '' : raw.slice(hashAt);
  const queryAt = base.indexOf('?');
  const path = queryAt < 0 ? base : base.slice(0, queryAt);
  const query = new URLSearchParams(queryAt < 0 ? '' : base.slice(queryAt + 1));
  if (seq === null) query.delete(param);
  else query.set(param, String(seq));
  const search = query.toString();
  return search ? `${path}?${search}${hash}` : `${path}${hash}`;
}

function isCursor(seq) {
  return Number.isSafeInteger(seq) && seq >= 0;
}

/** Decode one native EventSource stream, leaving transient reconnects to the browser. */
export function createWatchClient({
  url, eventSourceFactory = (path) => new EventSource(path),
  onEvent, onResync, onStatus, initialCursor = null, eventNames = [], cursorParam = 'after',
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
    const current = eventSourceFactory(cursorParam === null ? url : cursorUrl(url, seq, cursorParam));
    const receive = (event, name) => {
      if (source !== current) return;
      let data;
      try {
        data = JSON.parse(event.data);
        if (!data || typeof data !== 'object' || Array.isArray(data)) throw new TypeError('Expected a watch event object.');
      } catch (error) {
        onStatus?.('invalid-message', error);
        return;
      }
      if (name && data.type === undefined) data.type = name;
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
    for (const name of eventNames) {
      if (!Object.hasOwn(listeners, name)) listeners[name] = (event) => receive(event, name);
    }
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

/**
 * Own a watch while started or subscribed. An opener receives WatchClient callbacks and
 * initialCursor and returns a closeable handle (e.g. createWatchClient); WS profiles report
 * 'closed' with a CloseEvent and own their framing. Reconnect supplies delayMs (or false to
 * disable), timers and optional resumeCursor: false; fallback is a secondary opener.
 * cursorEpoch(data) identifies the replay generation; a change resyncs subscribers and reopens without a cursor.
 */
export function createDemandWatch({ open, onEvent, onStatus, onResync, reconnect = {}, fallback, authLatchCode = 4401, cursorEpoch }) {
  const subscribers = new Set();
  const timers = normalizeTimers(reconnect?.timers ?? globalThis);
  let started = false;
  let disposed = false;
  let latched = false;
  let usingFallback = false;
  let delivered = false;
  let active = null;
  let retry = null;
  let attempts = 0;
  let cursor = null, epoch = null;
  const wanted = () => !disposed && !latched && (started || subscribers.size > 0);

  const primary = { onEvent, onStatus, onResync };
  function publish(type, valid, ...args) {
    const listeners = [...subscribers];
    primary[type]?.(...args);
    for (const subscriber of listeners) {
      if (!valid()) break;
      if (subscribers.has(subscriber)) subscriber[type]?.(...args);
    }
  }

  function clearRetry() {
    if (retry !== null) timers.clearTimeout(retry);
    retry = null;
  }

  function release() {
    const attempt = active;
    active = null; // Fence even transports that dispatch from close().
    attempt?.handle?.close?.();
  }

  function retryLater(info) {
    if (!wanted() || active || retry !== null || reconnect === false) return;
    const n = attempts++;
    const delay = typeof reconnect === 'function' ? reconnect(n, info)
      : reconnect?.delayMs ?? Math.min(30000, 500 * 2 ** n);
    if (!validDelay(delay)) return;
    retry = timers.setTimeout(() => {
      retry = null;
      connect();
    }, delay);
  }

  function connect() {
    if (!wanted() || active || retry !== null) return false;
    const attempt = { handle: null };
    active = attempt;
    const current = () => active === attempt && wanted();
    const receive = (resync, data, reason) => {
      if (!current()) return;
      delivered = true;
      const nextEpoch = cursorEpoch?.(data);
      if (nextEpoch != null) {
        const changed = epoch !== null && nextEpoch !== epoch;
        epoch = nextEpoch;
        if (changed) {
          cursor = null;
          publish('onResync', current, data, 'epoch-reset');
          if (current()) { release(); connect(); }
          return;
        }
      }
      const seq = attempt.handle?.lastSeq ?? data?.seq;
      if (isCursor(seq) && (resync || cursor === null || seq > cursor)) cursor = seq;
      if (resync) publish('onResync', current, data, reason);
      else publish('onEvent', current, data);
    };
    const status = (state, info) => {
      if (!current()) return;
      const code = typeof info === 'number' ? info : info?.code;
      if (state === 'auth-expired' || (authLatchCode != null && code === authLatchCode)) {
        latched = true;
        clearRetry();
        release();
        publish('onStatus', () => !disposed, 'auth-expired', info);
        return;
      }
      if (state === 'open') attempts = 0;
      if (state !== 'closed') {
        publish('onStatus', current, state, info);
        return;
      }
      const switchProfile = !usingFallback && !delivered && typeof fallback === 'function';
      if (switchProfile) usingFallback = true;
      release();
      publish('onStatus', () => wanted() && !active, 'closed', info);
      if (switchProfile) connect();
      else retryLater(info);
    };
    // Defer synchronous callbacks until the handle is owned; close/fallback must not leak it.
    let queued = [];
    const buffer = (handler) => (...args) => queued ? queued.push([handler, args]) : handler(...args);
    try {
      const handle = (usingFallback ? fallback : open)({
        onEvent: buffer((data) => receive(false, data)),
        onResync: buffer((data, reason) => receive(true, data, reason)),
        onStatus: buffer(status),
        initialCursor: reconnect?.resumeCursor === false ? null : cursor,
      });
      if (typeof handle?.close !== 'function') throw new TypeError('Expected a closeable watch handle.');
      attempt.handle = handle;
    } catch (error) {
      queued.push([status, ['closed', error]]);
    }
    const callbacks = queued;
    queued = null;
    if (current()) for (const [handler, args] of callbacks) handler(...args);
    else attempt.handle?.close?.();
    return true;
  }

  function stopIfIdle() {
    if (wanted()) return;
    clearRetry();
    release();
    attempts = 0;
  }

  return {
    get authLatched() { return latched; },
    start() { if (disposed || latched) return false; started = true; return connect(); },
    kick() { clearRetry(); return connect(); },
    stop() { started = false; stopIfIdle(); },
    subscribe(handlers) {
      if (disposed || latched) return () => {};
      const subscription = typeof handlers === 'function' ? { onEvent: handlers } : { ...handlers };
      subscribers.add(subscription);
      connect();
      return () => { subscribers.delete(subscription); stopIfIdle(); };
    },
    dispose() { disposed = true; subscribers.clear(); stopIfIdle(); },
  };
}

/**
 * Serialize reads; invalidate fences old results, suspend also stops renewal.
 * A positive firstMs delays the first read after suspension; intervalMs (or a delay callback)
 * renews after settlement. wake({join:true}) returns the accepted read or null on failure/fencing;
 * ordinary wakes during a read request at most one trailing sample.
 */
export function observeSnapshot({ want = () => true, read, accept, onError, firstMs, intervalMs, timers = globalThis }) {
  const clock = normalizeTimers(timers);
  let enabled = false, disposed = false, epoch = 0, timer = null;
  let active = null, trailing = false, waiting = null, firstPending = false;
  const eligible = () => enabled && !disposed && want();

  function invalidate() {
    epoch++;
    active?.controller.abort();
    waiting?.resolve(null);
    waiting = null;
  }

  function suspend() {
    enabled = false;
    trailing = firstPending = false;
    if (timer !== null) clock.clearTimeout(timer);
    timer = null;
    invalidate();
  }

  async function sample(result) {
    const controller = new AbortController(), generation = epoch;
    active = { controller, generation, promise: result.promise };
    const current = () => eligible() && generation === epoch;
    let value = null;
    try {
      const snapshot = await read({ signal: controller.signal, epoch: generation });
      if (current()) { accept(snapshot); value = snapshot; }
    } catch (error) {
      if (current()) onError?.(error);
    } finally {
      result.resolve(current() ? value : null);
      active = null;
      const follow = trailing, next = waiting;
      trailing = false;
      waiting = null;
      if (firstPending) waiting = next;
      else if (eligible() && follow) void sample(next ?? Promise.withResolvers());
      else {
        next?.resolve(null);
        if (eligible()) {
          const delay = typeof intervalMs === 'function' ? intervalMs() : intervalMs;
          if (validDelay(delay) && delay > 0) timer = clock.setTimeout(wake, delay);
        }
      }
    }
  }

  function wake({ join = false } = {}) {
    if (disposed) return join ? Promise.resolve(null) : undefined;
    const first = !enabled;
    enabled = true;
    if (!eligible()) { suspend(); return join ? Promise.resolve(null) : undefined; }
    if (firstPending) return join ? (waiting ??= Promise.withResolvers()).promise : undefined;
    if (timer !== null) { clock.clearTimeout(timer); timer = null; }
    if (first && validDelay(firstMs) && firstMs > 0) {
      firstPending = true;
      timer = clock.setTimeout(() => { firstPending = false; wake(); }, firstMs);
      return join ? (waiting ??= Promise.withResolvers()).promise : undefined;
    }
    if (active) {
      if (!join || active.generation !== epoch) trailing = true;
      if (join) return active.generation === epoch ? active.promise : (waiting ??= Promise.withResolvers()).promise;
      return;
    }
    const result = waiting ?? Promise.withResolvers();
    waiting = null;
    void sample(result);
    return join ? result.promise : undefined;
  }

  return { wake, suspend, invalidate, dispose() { disposed = true; suspend(); } };
}
