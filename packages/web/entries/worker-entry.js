function parseHttpUrl(raw, base) {
  if (typeof raw !== 'string' || !raw.trim()) return null;
  try {
    const url = new URL(raw, base);
    return (url.protocol === 'http:' || url.protocol === 'https:') && !url.username && !url.password ? url : null;
  } catch {
    return null;
  }
}

function surface(url) {
  if (/^\/login(?:\/|$)/.test(url.pathname)) return 'login';
  return ['pop', 'win', 'popout'].some((key) => url.searchParams.has(key)) ? 'detached' : 'main';
}

export function pickNotificationClient(clients, { targetUrl, mainOnly = false } = {}) {
  const target = parseHttpUrl(targetUrl, globalThis.location?.href);
  let clientId = null;
  let best = 0;
  for (const client of clients) {
    const url = parseHttpUrl(client?.url);
    if (!target || !url || url.origin !== target.origin || typeof client.id !== 'string' || !client.id ||
        (client.type !== undefined && client.type !== 'window')) continue;
    const kind = surface(url);
    if ((mainOnly && kind !== 'main') || (kind !== 'login' && url.pathname !== target.pathname)) continue;
    const rank = { main: 8, detached: 4, login: 1 }[kind] + (client.visibilityState === 'visible' ? 2 : 0);
    if (rank > best) {
      clientId = client.id;
      best = rank;
    }
  }
  return { action: clientId === null ? 'open' : 'focus', clientId, passive: true };
}

function parsePushJson(rawEvent) {
  let payload;
  let error = '';
  try {
    payload = typeof rawEvent === 'string' ? JSON.parse(rawEvent) : rawEvent?.data?.json();
  } catch (err) {
    // An unreadable push still needs a visible notification.
    error = String(err?.message ?? err).slice(0, 80);
  }
  if (!payload || typeof payload !== 'object' || Array.isArray(payload)) payload = {};
  return { payload, error };
}

export function buildPushPayload(rawEvent) {
  const { payload } = parsePushJson(rawEvent);
  const text = (value, fallback, length) => typeof value === 'string' && value.trim()
    ? value.trim().slice(0, length) : fallback;
  const data = payload.data && typeof payload.data === 'object' && !Array.isArray(payload.data) ? payload.data : {};
  return {
    title: text(payload.title, 'Workspace', 120),
    body: text(payload.body, 'A task needs attention.', 500),
    tag: text(payload.tag, 'workspace-bell', 120),
    data: payload.source === 'service' ? { ...data, source: 'service' } : data,
  };
}

const NOTIFICATION_ICON = '/static/icon-192.png';
const ACK_TIMEOUT_MS = 5000;

// Every push must end in a visible notification (iOS revokes subscriptions after repeated silent
// pushes). The ack is the server's only evidence that the device really displayed it.
async function postAck(scope, body) {
  if (typeof scope.fetch !== 'function') return;
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), ACK_TIMEOUT_MS);
  try {
    await scope.fetch('/api/push/ack', {
      method: 'POST',
      credentials: 'include',
      signal: controller.signal,
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    });
  } catch {
    // The notification is already on screen; a lost ack is not fatal.
  } finally {
    clearTimeout(timer);
  }
}

function decodeVapidKey(key) {
  const bytes = atob(key.replace(/-/g, '+').replace(/_/g, '/'));
  return Uint8Array.from(bytes, (byte) => byte.charCodeAt(0));
}

export function installNotificationHandlers(scope) {
  scope.addEventListener('push', (event) => {
    const { title, ...options } = buildPushPayload(event);
    const { payload, error: parseError } = parsePushJson(event);
    const id = typeof payload.id === 'string' || typeof payload.id === 'number' ? String(payload.id).slice(0, 64) : '-';
    // Reduced retries for platforms rejecting rich options; a service alert keeps its click
    // destination (data first, then the svc: tag alone when data itself is unsupported).
    const reduced = options.data.source === 'service'
      ? [{ body: options.body, data: { source: 'service' }, tag: options.tag }, { body: options.body, tag: options.tag }]
      : [{ body: options.body }];
    event.waitUntil((async () => {
      let shown = false;
      let err = '';
      for (const attempt of [{ ...options, icon: NOTIFICATION_ICON, badge: NOTIFICATION_ICON, renotify: true }, ...reduced]) {
        try {
          await scope.registration.showNotification(title, attempt);
          shown = true;
          break;
        } catch (failure) {
          err ||= String(failure?.message ?? failure).slice(0, 80);
        }
      }
      let endpoint = '';
      try { endpoint = (await scope.registration.pushManager?.getSubscription?.())?.endpoint || ''; } catch {}
      await postAck(scope, {
        id, shown,
        ...(endpoint ? { endpoint } : {}),
        ...(err || parseError ? { err: err || parseError } : {}),
      });
    })());
  });
  scope.addEventListener('pushsubscriptionchange', (event) => {
    event.waitUntil((async () => {
      if (typeof scope.fetch !== 'function') return;
      try {
        const oldEndpoint = event.oldSubscription?.endpoint || '';
        const manager = scope.registration.pushManager;
        let sub = event.newSubscription ?? await manager?.getSubscription?.();
        if (!sub && typeof manager?.subscribe === 'function') {
          const resp = await scope.fetch('/api/push/key', { credentials: 'include', cache: 'no-store' });
          if (!resp.ok) return;
          const { key } = await resp.json();
          if (typeof key !== 'string' || !key) return;
          sub = await manager.subscribe({ userVisibleOnly: true, applicationServerKey: decodeVapidKey(key) });
        }
        if (!sub) return;
        const body = JSON.stringify({
          sub: sub.toJSON(),
          ...(oldEndpoint && oldEndpoint !== sub.endpoint ? { previous_endpoint: oldEndpoint } : {}),
        });
        for (let attempt = 0; attempt < 2; attempt++) {
          try {
            const resp = await scope.fetch('/api/push/sub', {
              method: 'POST', credentials: 'include', headers: { 'Content-Type': 'application/json' }, body,
            });
            if (resp.ok) return;
          } catch {
            // A transient network error can be retried once, just like an HTTP failure.
          }
        }
      } catch {
        // The page also re-reports its subscription on open and foreground wake.
      }
    })());
  });
  scope.addEventListener('install', () => { scope.skipWaiting?.(); });
  scope.addEventListener('activate', (event) => {
    if (typeof scope.clients?.claim === 'function') event.waitUntil(scope.clients.claim());
  });
  scope.addEventListener('notificationclick', (event) => {
    event.notification.close();
    event.waitUntil((async () => {
      const home = new URL(scope.registration.scope);
      const requested = parseHttpUrl(event.notification.data?.url, home);
      const target = requested?.origin === home.origin && requested.pathname === home.pathname &&
        surface(requested) === 'main' ? requested : home;
      target.searchParams.set('passive', '1');
      const service = event.notification.data?.source === 'service' || event.notification.tag?.startsWith('svc:') === true;
      if (service) target.searchParams.set('service-alerts', '1');
      const clients = await scope.clients.matchAll({ type: 'window', includeUncontrolled: true });
      const intent = pickNotificationClient(clients, { targetUrl: target.href, mainOnly: service });
      const client = clients.find(({ id }) => id === intent.clientId);
      if (client) {
        try {
          client.postMessage({ type: 'notification_click', passive: intent.passive, ...(service ? { source: 'service' } : {}) });
          return await client.focus();
        } catch {
          // A selected window can disappear before it receives the intent or focus.
        }
      }
      return scope.clients.openWindow(target.href);
    })());
  });
}

if (typeof ServiceWorkerGlobalScope !== 'undefined' && globalThis instanceof ServiceWorkerGlobalScope) {
  installNotificationHandlers(globalThis);
}
