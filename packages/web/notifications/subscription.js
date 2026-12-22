// Worker-safe Web Push subscription payload codec and VAPID key decoding.

/** Decode a URL-safe base64 VAPID applicationServerKey into raw bytes. */
export function base64UrlToBytes(b64) {
  const text = String(b64 ?? '');
  const pad = '='.repeat((4 - (text.length % 4)) % 4);
  return Uint8Array.from(atob((text + pad).replace(/-/g, '+').replace(/_/g, '/')), (c) => c.charCodeAt(0));
}

/** Build the /api/push/sub payload for registration, rotation, or explicit removal. */
export function buildSubscriptionPayload(sub, { remove = false, previousEndpoint = '' } = {}) {
  return {
    sub: sub.toJSON(),
    ...(remove ? { remove: true } : {}),
    ...(previousEndpoint && previousEndpoint !== sub.endpoint ? { previous_endpoint: previousEndpoint } : {}),
  };
}

/** Minimal worker-safe fetch wrapper matching createApiClient's getJson/postJson shape. */
export function createWorkerPushApi(fetchFn) {
  return {
    async getJson(path, { cache = 'no-store' } = {}) {
      const r = await fetchFn(path, { credentials: 'include', cache });
      return { ok: Boolean(r?.ok), status: r?.status ?? (r?.ok ? 200 : 0), data: r?.ok ? await r.json?.().catch(() => null) : null };
    },
    async postJson(path, body, { timeoutMs = 0 } = {}) {
      const ctrl = timeoutMs > 0 ? new AbortController() : null;
      const timer = ctrl ? setTimeout(() => ctrl.abort(), timeoutMs) : null;
      try {
        const r = await fetchFn(path, {
          method: 'POST', credentials: 'include', ...(ctrl ? { signal: ctrl.signal } : {}),
          headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
        });
        return { ok: Boolean(r?.ok), status: r?.status ?? (r?.ok ? 200 : 0), data: null };
      } finally { if (timer !== null) clearTimeout(timer); }
    },
  };
}

/** Fetch the server VAPID public key and subscribe via PushManager. */
export async function subscribeWithServerKey({ api, pushManager, isAborted = () => false }) {
  const keyRes = await api.getJson('/api/push/key', { cache: 'no-store' });
  const key = keyRes?.data?.key;
  if (!keyRes?.ok || typeof key !== 'string' || !key) throw new Error(keyRes?.error || 'no VAPID key');
  if (isAborted()) return null;
  return pushManager.subscribe({ userVisibleOnly: true, applicationServerKey: base64UrlToBytes(key) });
}

/** Report a subscription change to /api/push/sub with optional bounded retries. */
export async function reportSubscription({ api, sub, remove = false, previousEndpoint = '', attempts = 1 }) {
  const body = buildSubscriptionPayload(sub, { remove, previousEndpoint });
  let last = null;
  for (let i = 0; i < attempts; i++) {
    try { last = await api.postJson('/api/push/sub', body); if (last?.ok) return last; }
    catch (err) { if (i + 1 >= attempts) throw err; }
  }
  return last;
}
