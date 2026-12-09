// Web Push subscription for the installed PWA. Push needs a secure context, a service worker and
// (on iOS) a home-screen install, and permission must be requested inside the click gesture before
// any network round trip. Every open re-reports the current subscription because iOS rotates
// endpoints silently.

const STRINGS = Object.freeze({
  on: '🔔',
  off: '🔕',
  titleOn: '通知已开启 · 关闭通知',
  titleOff: '开启通知',
  denied: '通知权限被拒绝：如需重新开启，请在 iOS 设置中修改此 App 的通知权限',
  notGranted: '未授予通知权限',
  enabledTested: '通知已开启，测试通知已发送',
  testFailed: (detail) => `订阅成功，但测试推送失败：${detail}`,
  enableFailed: (why) => `开启通知失败：${why}`,
});

export const SERVICE_WORKER_URL = '/static/entries/worker-entry.js';

export function base64UrlToBytes(b64) {
  const text = String(b64 ?? '');
  const pad = '='.repeat((4 - (text.length % 4)) % 4);
  const raw = atob((text + pad).replace(/-/g, '+').replace(/_/g, '/'));
  return Uint8Array.from(raw, (c) => c.charCodeAt(0));
}

export function pushSupported(win = globalThis.window) {
  return Boolean(win?.isSecureContext && win?.navigator?.serviceWorker && win?.PushManager && win?.Notification);
}

/** Register the module service worker at root scope, falling back to its own directory scope. */
export async function registerServiceWorker(container, url = SERVICE_WORKER_URL) {
  try {
    return await container.register(url, { scope: '/', type: 'module' });
  } catch (rootError) {
    // Root scope needs the server's Service-Worker-Allowed header; push works from any scope.
    try {
      return await container.register(url, { type: 'module' });
    } catch {
      throw rootError;
    }
  }
}

export function createPushController({
  api,
  window: win = globalThis.window,
  button = null,
  notify = () => {},
} = {}) {
  let registration = null;

  function paint(on) {
    if (!button) return;
    button.textContent = on ? STRINGS.on : STRINGS.off;
    button.setAttribute('title', on ? STRINGS.titleOn : STRINGS.titleOff);
    button.setAttribute('aria-pressed', String(Boolean(on)));
  }

  async function postSub(sub, remove = false) {
    const body = remove ? { sub: sub.toJSON(), remove: true } : { sub: sub.toJSON() };
    return api.postJson('/api/push/sub', body);
  }

  async function init() {
    if (!pushSupported(win)) return { ok: false, reason: 'unsupported' };
    try {
      registration = await registerServiceWorker(win.navigator.serviceWorker);
    } catch (err) {
      return { ok: false, reason: 'register_failed', error: err };
    }
    if (button) button.hidden = false;
    const current = await registration.pushManager.getSubscription();
    const granted = win.Notification.permission === 'granted';
    paint(Boolean(current) && granted);
    if (current && granted) {
      const res = await postSub(current);
      if (!res?.ok) notify(STRINGS.enableFailed(res?.error || `HTTP ${res?.status ?? 0}`));
    }
    return { ok: true };
  }

  async function toggle() {
    if (!registration) return false;
    try {
      const existing = await registration.pushManager.getSubscription();
      if (existing) {
        await postSub(existing, true);
        await existing.unsubscribe();
        paint(false);
        return false;
      }
      // Permission must be requested while the click gesture is still active.
      const permission = await win.Notification.requestPermission();
      if (permission !== 'granted') {
        notify(permission === 'denied' ? STRINGS.denied : STRINGS.notGranted);
        return false;
      }
      const keyRes = await api.getJson('/api/push/key', { cache: 'no-store' });
      const key = keyRes?.data?.key;
      if (!keyRes?.ok || typeof key !== 'string' || !key) {
        throw new Error(keyRes?.error || 'no VAPID key');
      }
      const sub = await registration.pushManager.subscribe({
        userVisibleOnly: true,
        applicationServerKey: base64UrlToBytes(key),
      });
      const res = await postSub(sub);
      if (!res?.ok) throw new Error(`subscription registration failed (${res?.status ?? 0})`);
      paint(true);
      const test = await api.postJson('/api/push/test', {});
      notify(test?.ok && test.data?.ok ? STRINGS.enabledTested : STRINGS.testFailed(JSON.stringify(test?.data ?? {}).slice(0, 80)));
      return true;
    } catch (err) {
      notify(STRINGS.enableFailed(err instanceof Error ? err.message : String(err)));
      paint(false);
      return false;
    }
  }

  return { init, toggle, get registration() { return registration; } };
}
