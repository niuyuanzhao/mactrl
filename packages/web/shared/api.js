const httpFailures = {
  400: ['validation', 'Invalid request.'],
  401: ['auth', 'Authentication required.'],
  409: ['conflict', 'Revision conflict.'],
  422: ['validation', 'Invalid request.'],
};

/** @typedef {{ok: boolean, kind: 'ok'|'auth'|'conflict'|'validation'|'network'|'http', status: number, data: unknown, error: string|null}} ApiResult */
/** @typedef {RequestInit & {timeoutMs?: number}} JsonRequestOptions */

/** @returns {ApiResult} */
export function classifyApiResult(response, body = null) {
  const status = response?.status ?? 0;
  if (status >= 200 && status < 300) {
    return { ok: true, kind: 'ok', status, data: body, error: null };
  }
  const [kind, error] = status === 0
    ? ['network', 'Network request failed.']
    : httpFailures[status] ?? ['http', `HTTP ${status}.`];
  return {
    ok: false, kind, status, data: body,
    error: typeof body?.error === 'string' && body.error ? body.error : error,
  };
}

export function createApiClient({ fetchImpl = fetch, onAuthRequired, defaultHeaders } = {}) {
  const defaults = new Headers(defaultHeaders);
  if (!defaults.has('Accept')) defaults.set('Accept', 'application/json');
  let authFailure = null;
  const authListeners = new Set();
  if (typeof onAuthRequired === 'function') authListeners.add(onAuthRequired);

  function notifyAuth(result) {
    if (authFailure) return;
    authFailure = result;
    for (const listener of authListeners) listener(result);
  }

  function subscribeAuthRequired(listener) {
    authListeners.add(listener);
    if (authFailure) listener(authFailure);
    return () => authListeners.delete(listener);
  }

  // Also guard raw same-origin responses whose body is not consumed by requestJson().
  function guard(response) {
    if (response?.status !== 401) return false;
    notifyAuth(classifyApiResult(response));
    return true;
  }

  /** @param {string|URL} path @param {JsonRequestOptions} [opts] @returns {Promise<ApiResult>} */
  async function requestJson(path, { headers, signal, timeoutMs = 15000, ...init } = {}) {
    if (!Number.isFinite(timeoutMs) || timeoutMs < 0 || timeoutMs > 2 ** 31 - 1) {
      return { ...classifyApiResult(null), kind: 'validation', error: 'Invalid request timeout.' };
    }
    let merged;
    try {
      merged = new Headers(defaults);
      new Headers(headers).forEach((value, name) => merged.set(name, value));
    } catch {
      return { ...classifyApiResult(null), kind: 'validation', error: 'Invalid request headers.' };
    }
    const controller = new AbortController();
    const abort = () => controller.abort(signal.reason);
    let response;
    let result;
    let timedOut = false;
    let timer;
    let rejectAbort;
    try {
      if (signal?.aborted) abort();
      else signal?.addEventListener('abort', abort, { once: true });
      controller.signal.throwIfAborted();
      const canceled = new Promise((_, reject) => {
        rejectAbort = () => reject(controller.signal.reason);
        controller.signal.addEventListener('abort', rejectAbort, { once: true });
      });
      timer = setTimeout(() => {
        timedOut = true;
        controller.abort();
      }, timeoutMs);
      const exchange = async () => {
        response = await fetchImpl(path, { ...init, signal: controller.signal, headers: merged });
        controller.signal.throwIfAborted();
        let body = null;
        try {
          body = await response.json();
        } catch (error) {
          controller.signal.throwIfAborted();
          if (!(error instanceof SyntaxError)) throw error;
        }
        return classifyApiResult(response, body);
      };
      const flight = exchange();
      flight.catch(() => {});
      result = await Promise.race([flight, canceled]);
    } catch {
      const callerAborted = controller.signal.aborted && !timedOut;
      result = !callerAborted && response?.status === 401 ? classifyApiResult(response) : classifyApiResult(null);
      if (result.kind === 'network' && controller.signal.aborted) {
        result.error = timedOut ? 'Request timed out.' : 'Request aborted.';
      }
    } finally {
      clearTimeout(timer);
      controller.signal.removeEventListener('abort', rejectAbort);
      signal?.removeEventListener('abort', abort);
    }
    if (result.kind === 'auth') notifyAuth(result);
    return result;
  }

  function getJson(path, opts) {
    return requestJson(path, { ...opts, method: 'GET', body: undefined });
  }

  async function postJson(path, body, opts) {
    let encoded;
    try {
      encoded = JSON.stringify(body);
      if (encoded === undefined) throw new TypeError('Missing JSON body.');
    } catch {
      return { ...classifyApiResult(null), kind: 'validation', error: 'Request body is not JSON-serializable.' };
    }
    let headers;
    try {
      headers = new Headers(opts?.headers);
    } catch {
      return { ...classifyApiResult(null), kind: 'validation', error: 'Invalid request headers.' };
    }
    if (!headers.has('Content-Type')) {
      headers.set('Content-Type', defaults.get('Content-Type') ?? 'application/json');
    }
    return requestJson(path, { ...opts, headers, method: 'POST', body: encoded });
  }

  return { requestJson, getJson, postJson, guard, subscribeAuthRequired };
}

export class KeyedWriteQueue {
  #lanes = new Map();

  enqueue(key, taskFn) {
    if (typeof taskFn !== 'function') return Promise.reject(new TypeError('Expected a task function.'));
    let lane = this.#lanes.get(key);
    if (!lane) {
      lane = { tail: Promise.resolve(), pending: 0 };
      this.#lanes.set(key, lane);
    }
    lane.pending++;
    const item = lane.tail.then(() => taskFn()).finally(() => {
      if (--lane.pending === 0) this.#lanes.delete(key);
    });
    lane.tail = item.then(() => undefined, () => undefined);
    return item;
  }

  async drain(key) {
    const all = arguments.length === 0;
    while (this.#lanes.size) {
      if (all) {
        await Promise.all(Array.from(this.#lanes.values(), ({ tail }) => tail));
      } else {
        const lane = this.#lanes.get(key);
        if (!lane) break;
        await lane.tail;
      }
    }
  }

  pendingCount(key) {
    if (arguments.length > 0) return this.#lanes.get(key)?.pending ?? 0;
    let total = 0;
    for (const lane of this.#lanes.values()) total += lane.pending;
    return total;
  }
}
