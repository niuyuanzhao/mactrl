// Cross-platform notifications for iOS PWA, desktop browsers (macOS/Windows/Linux), and
// desktop webview shells (e.g. macOS Workspace.app via Tauri notification shim).
//
// Two mutually exclusive delivery modes:
//   1. "push": Standard W3C Web Push (APNs / FCM / WNS / Mozilla Autopush) via Service Worker.
//      Works in background when supported (iOS home-screen PWA, macOS Safari/Chrome/Edge,
//      Windows/Linux Chrome/Edge/Firefox over HTTPS or localhost).
//   2. "live": Server-Sent Events (/api/push/events) + window.Notification.
//      Used automatically when PushManager is unavailable (macOS Workspace.app WKWebView) or
//      when browser push registration fails (e.g. Linux Brave / Ungoogled Chromium without FCM,
//      or a server without VAPID configured).

import { createWatchClient } from '../shared/events.js';

export const SERVICE_WORKER_URL = '/static/entries/worker-entry.js';
export const LIVE_EVENTS_URL = '/api/push/events';
const NOTIFICATION_ICON = '/static/icon-192.png';
const LIVE_STORAGE_KEY = 'ws:live-notify';
const LIVE_DEDUP_KEY = 'ws:live-notify-dedup';
const LIVE_DEDUP_WINDOW_MS = 5000;
const SEEN_ID_CAP = 64;
const READY_TIMEOUT_MS = 4000;
const RECONNECT_BASE_MS = 2000;
const RECONNECT_MAX_MS = 30000;

const STRINGS = Object.freeze({
  on: '🔔',
  off: '🔕',
  titlePushOn: '通知已开启（后台推送） · 点击关闭',
  titleLiveOn: '通知已开启（桌面在线） · 点击关闭',
  titleOff: '开启通知',
  deniedIos: '通知权限被拒绝：如需重新开启，请在 iOS 设置中允许此 App 的通知权限',
  deniedTauri: '通知权限被拒绝：请在系统设置 → 通知中允许「Workspace」发送通知',
  deniedDesktop: '通知权限被拒绝：请在浏览器站点设置和系统通知设置中允许本页通知',
  notGranted: '未授予通知权限',
  enabledTested: '通知已开启，测试通知已发送',
  liveEnabledTested: '桌面在线通知已开启，测试通知已发送',
  liveFallbackTested: '已开启桌面在线通知（当前浏览器不支持后台推送，保持页面打开即可接收）',
  testFailed: (detail) => `订阅成功，但测试推送失败：${detail}`,
  enableFailed: (why) => `开启通知失败：${why}`,
});

export function base64UrlToBytes(b64) {
  const text = String(b64 ?? '');
  const pad = '='.repeat((4 - (text.length % 4)) % 4);
  const raw = atob((text + pad).replace(/-/g, '+').replace(/_/g, '/'));
  return Uint8Array.from(raw, (c) => c.charCodeAt(0));
}

export function isTauriShell(win = globalThis.window) {
  return Boolean(win?.__TAURI_INTERNALS__ && typeof win.__TAURI_INTERNALS__.invoke === 'function');
}

export function pushSupported(win = globalThis.window) {
  return Boolean(win?.isSecureContext && win?.navigator?.serviceWorker && win?.PushManager && win?.Notification);
}

export function liveNotificationSupported(win = globalThis.window) {
  return Boolean(
    typeof win?.Notification === 'function'
    && (win?.isSecureContext !== false || isTauriShell(win)),
  );
}

export function notificationsSupported(win = globalThis.window) {
  return pushSupported(win) || liveNotificationSupported(win);
}

function deniedCopy(win) {
  if (isTauriShell(win)) return STRINGS.deniedTauri;
  const ua = String(win?.navigator?.userAgent ?? '');
  if (/iPhone|iPad|iPod/i.test(ua)) return STRINGS.deniedIos;
  return STRINGS.deniedDesktop;
}

/** Read notification permission, resolving Tauri's async startup race when available. */
export async function readNotificationPermission(win = globalThis.window) {
  const current = win?.Notification?.permission;
  if (current === 'granted' || current === 'denied') return current;
  if (isTauriShell(win)) {
    try {
      const ok = await win.__TAURI_INTERNALS__.invoke('plugin:notification|is_permission_granted', {});
      if (ok === true) return 'granted';
      if (ok === false) return 'denied';
    } catch {
      // Fall through to window.Notification.permission when IPC is unavailable.
    }
  }
  return current ?? 'default';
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

function safeStorageGet(storage, key) {
  try { return storage?.getItem?.(key) ?? null; } catch { return null; }
}

function safeStorageSet(storage, key, value) {
  try { storage?.setItem?.(key, value); } catch {}
}

function safeStorageRemove(storage, key) {
  try { storage?.removeItem?.(key); } catch {}
}

export function createPushController({
  api,
  window: win = globalThis.window,
  button = null,
  notify = () => {},
  storage = win?.localStorage ?? null,
  watchFactory = null,
  onNotificationClick = null,
  setTimer = (fn, ms) => setTimeout(fn, ms),
  clearTimer = (id) => clearTimeout(id),
  now = () => Date.now(),
} = {}) {
  let registration = null;
  let activeMode = null; // null | 'push' | 'live'
  let liveClient = null;
  let liveReady = false;
  let reconnectTimer = null;
  let reconnectDelay = RECONNECT_BASE_MS;
  let disposed = false;
  let readyWaiters = [];
  const seenIds = [];
  const cleanups = [];

  function paint(on, mode = activeMode) {
    if (!button) return;
    button.textContent = on ? STRINGS.on : STRINGS.off;
    const title = !on ? STRINGS.titleOff : (mode === 'live' ? STRINGS.titleLiveOn : STRINGS.titlePushOn);
    button.setAttribute('title', title);
    button.setAttribute('aria-pressed', String(Boolean(on)));
    if (on && mode) button.setAttribute('data-notify-mode', mode);
    else button.removeAttribute?.('data-notify-mode');
  }

  function settleReady(ok) {
    if (!readyWaiters.length) return;
    const batch = readyWaiters;
    readyWaiters = [];
    for (const resolve of batch) resolve(ok);
  }

  function clearReconnectTimer() {
    if (reconnectTimer !== null) {
      clearTimer(reconnectTimer);
      reconnectTimer = null;
    }
  }

  function stopLiveStream() {
    clearReconnectTimer();
    reconnectDelay = RECONNECT_BASE_MS;
    liveReady = false;
    if (liveClient) {
      try { liveClient.close(); } catch {}
      liveClient = null;
    }
    settleReady(false);
  }

  function scheduleLiveReconnect() {
    if (disposed || activeMode !== 'live' || liveClient || reconnectTimer !== null) return;
    const delay = reconnectDelay;
    reconnectDelay = Math.min(reconnectDelay * 2, RECONNECT_MAX_MS);
    reconnectTimer = setTimer(() => {
      reconnectTimer = null;
      if (!disposed && activeMode === 'live' && !liveClient) startLiveStream();
    }, delay);
  }

  function rememberSeen(id) {
    if (!id) return false;
    if (seenIds.includes(id)) return true;
    const rawDedup = safeStorageGet(storage, LIVE_DEDUP_KEY);
    if (rawDedup) {
      try {
        const parsed = JSON.parse(rawDedup);
        if (parsed?.id === id && typeof parsed?.at === 'number' && Math.abs(now() - parsed.at) < LIVE_DEDUP_WINDOW_MS) {
          seenIds.push(id);
          if (seenIds.length > SEEN_ID_CAP) seenIds.shift();
          return true;
        }
      } catch {}
    }
    seenIds.push(id);
    if (seenIds.length > SEEN_ID_CAP) seenIds.shift();
    safeStorageSet(storage, LIVE_DEDUP_KEY, JSON.stringify({ id, at: now() }));
    return false;
  }

  function showLiveNotification(payload) {
    if (disposed || activeMode !== 'live' || !liveNotificationSupported(win)) return false;
    if (payload?.type && payload.type !== 'notification') return false;
    const id = typeof payload?.id === 'string' || typeof payload?.id === 'number' ? String(payload.id).slice(0, 64) : '';
    if (id && rememberSeen(id)) return false;
    const title = typeof payload?.title === 'string' && payload.title.trim() ? payload.title.trim().slice(0, 120) : '工作台';
    const body = typeof payload?.body === 'string' && payload.body.trim() ? payload.body.trim().slice(0, 500) : '有任务待处理';
    const tag = typeof payload?.tag === 'string' && payload.tag.trim() ? payload.tag.trim().slice(0, 120) : 'workspace-bell';
    let shown = false;
    let errText = '';
    try {
      const options = isTauriShell(win) ? { body } : { body, tag, icon: NOTIFICATION_ICON };
      const notice = new win.Notification(title, options);
      shown = true;
      if (notice && typeof notice === 'object') {
        notice.onclick = () => {
          try { win.focus?.(); } catch {}
          try { notice.close?.(); } catch {}
          onNotificationClick?.(payload);
        };
      }
    } catch (err) {
      errText = String(err?.message ?? err).slice(0, 80);
    }
    void api?.postJson?.('/api/push/ack', {
      id: id || '-',
      shown,
      ...(errText ? { err: errText } : {}),
    }).catch?.(() => {});
    return shown;
  }

  function resolveEventSourceFactory() {
    if (typeof watchFactory === 'function') return watchFactory;
    const Es = win?.EventSource ?? globalThis.EventSource;
    if (typeof Es !== 'function') return null;
    return (url) => new Es(url);
  }

  function startLiveStream() {
    if (disposed || liveClient) return Boolean(liveClient);
    const factory = resolveEventSourceFactory();
    if (!factory) return false;
    clearReconnectTimer();
    try {
      liveClient = createWatchClient({
        url: LIVE_EVENTS_URL,
        eventSourceFactory: factory,
        onEvent: (data) => { showLiveNotification(data); },
        onResync: () => {
          reconnectDelay = RECONNECT_BASE_MS;
          liveReady = true;
          settleReady(true);
        },
        onStatus: (status) => {
          if (status === 'open') {
            reconnectDelay = RECONNECT_BASE_MS;
            liveReady = true;
            settleReady(true);
          } else if (status === 'closed') {
            liveClient = null;
            liveReady = false;
            settleReady(false);
            scheduleLiveReconnect();
          }
        },
      });
      return true;
    } catch {
      liveClient = null;
      settleReady(false);
      scheduleLiveReconnect();
      return false;
    }
  }

  function waitLiveReady() {
    if (!liveClient) return Promise.resolve(false);
    if (liveReady) return Promise.resolve(true);
    return new Promise((resolve) => {
      let settled = false;
      const done = (ok) => {
        if (settled) return;
        settled = true;
        clearTimer(timer);
        resolve(ok);
      };
      const timer = setTimer(() => {
        readyWaiters = readyWaiters.filter((fn) => fn !== done);
        done(Boolean(liveClient));
      }, READY_TIMEOUT_MS);
      readyWaiters.push(done);
    });
  }

  function bindWakeListeners() {
    if (cleanups.length) return;
    const kick = () => {
      if (disposed || activeMode !== 'live' || liveClient) return;
      reconnectDelay = RECONNECT_BASE_MS;
      clearReconnectTimer();
      startLiveStream();
    };
    if (typeof win?.addEventListener === 'function') {
      win.addEventListener('online', kick);
      cleanups.push(() => win.removeEventListener('online', kick));
    }
    const doc = win?.document;
    if (typeof doc?.addEventListener === 'function') {
      const onVis = () => { if (!doc.hidden) kick(); };
      doc.addEventListener('visibilitychange', onVis);
      cleanups.push(() => doc.removeEventListener('visibilitychange', onVis));
    }
  }

  async function postSub(sub, remove = false) {
    const body = remove ? { sub: sub.toJSON(), remove: true } : { sub: sub.toJSON() };
    return api.postJson('/api/push/sub', body);
  }

  async function enableLiveMode({ fallbackFromPush = false } = {}) {
    activeMode = 'live';
    safeStorageSet(storage, LIVE_STORAGE_KEY, '1');
    bindWakeListeners();
    if (!startLiveStream()) {
      activeMode = null;
      safeStorageRemove(storage, LIVE_STORAGE_KEY);
      paint(false, null);
      throw new Error('live notification stream unavailable');
    }
    await waitLiveReady();
    paint(true, 'live');
    const test = await api.postJson('/api/push/test', { mode: 'live' });
    if (test?.ok && test.data?.ok) {
      notify(fallbackFromPush ? STRINGS.liveFallbackTested : STRINGS.liveEnabledTested);
      return true;
    }
    notify(STRINGS.testFailed(JSON.stringify(test?.data ?? {}).slice(0, 80)));
    return true;
  }

  async function init() {
    const canPush = pushSupported(win);
    const canLive = liveNotificationSupported(win);
    if (!canPush && !canLive) return { ok: false, reason: 'unsupported' };
    if (canPush) {
      try {
        registration = await registerServiceWorker(win.navigator.serviceWorker);
      } catch (err) {
        registration = null;
        if (!canLive) return { ok: false, reason: 'register_failed', error: err };
      }
    }
    if (!registration && !canLive) return { ok: false, reason: 'unsupported' };
    if (button) button.hidden = false;

    const permission = await readNotificationPermission(win);
    const granted = permission === 'granted';
    if (registration) {
      const current = await registration.pushManager.getSubscription();
      if (current && granted) {
        stopLiveStream();
        safeStorageRemove(storage, LIVE_STORAGE_KEY);
        activeMode = 'push';
        paint(true, 'push');
        const res = await postSub(current);
        if (!res?.ok) notify(STRINGS.enableFailed(res?.error || `HTTP ${res?.status ?? 0}`));
        return { ok: true, mode: 'push' };
      }
    }
    if (canLive && granted && safeStorageGet(storage, LIVE_STORAGE_KEY) === '1') {
      activeMode = 'live';
      bindWakeListeners();
      startLiveStream();
      paint(true, 'live');
      return { ok: true, mode: 'live' };
    }
    activeMode = null;
    paint(false, null);
    return { ok: true, mode: null };
  }

  async function toggle() {
    const canLive = liveNotificationSupported(win);
    if (!registration && !canLive) return false;
    try {
      if (activeMode === 'live') {
        activeMode = null;
        stopLiveStream();
        safeStorageRemove(storage, LIVE_STORAGE_KEY);
        paint(false, null);
        return false;
      }
      if (registration) {
        const existing = await registration.pushManager.getSubscription();
        if (existing) {
          await postSub(existing, true);
          await existing.unsubscribe();
          activeMode = null;
          stopLiveStream();
          safeStorageRemove(storage, LIVE_STORAGE_KEY);
          paint(false, null);
          return false;
        }
      }

      // Permission must be requested synchronously in the click gesture on standard browsers.
      let permission = win.Notification.permission;
      if (permission !== 'granted' && isTauriShell(win)) {
        permission = await readNotificationPermission(win);
      }
      if (permission !== 'granted') {
        permission = await win.Notification.requestPermission();
      }
      if (permission !== 'granted') {
        notify(permission === 'denied' ? deniedCopy(win) : STRINGS.notGranted);
        return false;
      }

      if (registration) {
        try {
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
          stopLiveStream();
          safeStorageRemove(storage, LIVE_STORAGE_KEY);
          activeMode = 'push';
          paint(true, 'push');
          const test = await api.postJson('/api/push/test', {});
          notify(test?.ok && test.data?.ok ? STRINGS.enabledTested : STRINGS.testFailed(JSON.stringify(test?.data ?? {}).slice(0, 80)));
          return true;
        } catch (pushErr) {
          // Browsers without a reachable push service (e.g. Linux Brave / Ungoogled Chromium,
          // private mode, or servers without VAPID) degrade seamlessly to live SSE notifications.
          if (!canLive) throw pushErr;
          return await enableLiveMode({ fallbackFromPush: true });
        }
      }

      return await enableLiveMode({ fallbackFromPush: false });
    } catch (err) {
      notify(STRINGS.enableFailed(err instanceof Error ? err.message : String(err)));
      activeMode = null;
      stopLiveStream();
      paint(false, null);
      return false;
    }
  }

  function dispose() {
    if (disposed) return;
    disposed = true;
    stopLiveStream();
    for (const fn of cleanups.splice(0)) {
      try { fn(); } catch {}
    }
  }

  return {
    init,
    toggle,
    dispose,
    get mode() { return activeMode; },
    get registration() { return registration; },
  };
}
