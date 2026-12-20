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
const PUSH_VERIFY_INTERVAL_MS = 5 * 60 * 1000;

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
  testPartial: (detail) => `测试推送部分失败：${detail}`,
  enableFailed: (why) => `开启通知失败：${why}`,
  syncFailed: (detail) => `后台推送同步失败：${detail}。请检查网络后重试。`,
  pushRevoked: '此设备的后台推送订阅已被撤销，请重新开启通知。',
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
  let trackPush = false;
  let lastEndpoint = '';
  let pushClientId = '';
  let lastPushWake = -Infinity;
  let lastPushVerified = -Infinity;
  let pushVerification = null;
  let busy = false;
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
    const id = typeof payload?.id === 'string' || typeof payload?.id === 'number' ? String(payload.id).trim().slice(0, 128) : '';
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
      if (disposed) return;
      if (activeMode === 'live') {
        if (liveClient) return;
        reconnectDelay = RECONNECT_BASE_MS;
        clearReconnectTimer();
        startLiveStream();
      } else if (trackPush && !busy && !pushVerification) {
        const time = now();
        if (time - lastPushWake < PUSH_VERIFY_INTERVAL_MS) return;
        lastPushWake = time;
        pushVerification = verifyPush().finally(() => { pushVerification = null; });
      }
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

  async function postSub(sub, { remove = false, previousEndpoint = '' } = {}) {
    return api.postJson('/api/push/sub', {
      sub: sub.toJSON(),
      ...(remove ? { remove: true } : {}),
      ...(previousEndpoint && previousEndpoint !== sub.endpoint ? { previous_endpoint: previousEndpoint } : {}),
    });
  }

  async function syncPush(sub) {
    const res = await postSub(sub, { previousEndpoint: lastEndpoint });
    if (disposed) return false;
    if (!res?.ok) throw new Error(res?.error || `HTTP ${res?.status ?? 0}`);
    activeMode = 'push';
    stopLiveStream();
    safeStorageRemove(storage, LIVE_STORAGE_KEY);
    lastEndpoint = res.data?.endpoint || sub.endpoint;
    pushClientId = res.data?.client_id || '';
    lastPushVerified = now();
    trackPush = true;
    bindWakeListeners();
    paint(true, 'push');
    return true;
  }

  async function verifyPush() {
    try {
      const current = await registration.pushManager.getSubscription();
      if (disposed) return;
      if (!current) {
        trackPush = false;
        activeMode = null;
        paint(false, null);
        notify(STRINGS.pushRevoked);
      } else if (current.endpoint !== lastEndpoint || activeMode !== 'push' || now() - lastPushVerified >= PUSH_VERIFY_INTERVAL_MS) {
        await syncPush(current);
      }
    } catch (err) {
      if (disposed) return;
      const wasActive = activeMode === 'push';
      activeMode = null;
      paint(false, null);
      if (wasActive) notify(STRINGS.syncFailed(err?.message ?? String(err)));
    }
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

    const granted = await readNotificationPermission(win) === 'granted';
    if (disposed) return { ok: false, mode: null, reason: 'disposed' };
    if (button) button.hidden = false;
    if (registration && granted) {
      busy = true;
      paint(false, null);
      try {
        const current = await registration.pushManager.getSubscription();
        if (disposed) return { ok: false, mode: null, reason: 'disposed' };
        if (current) {
          trackPush = true;
          bindWakeListeners();
          if (await syncPush(current)) return { ok: true, mode: 'push' };
          return { ok: false, mode: null, reason: 'disposed' };
        }
      } catch (err) {
        if (disposed) return { ok: false, mode: null, reason: 'disposed' };
        activeMode = null;
        paint(false, null);
        notify(STRINGS.syncFailed(err?.message ?? String(err)));
        return { ok: false, mode: null, reason: 'sync_failed' };
      } finally {
        busy = false;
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
    if (disposed || busy || (!registration && !canLive)) return false;
    busy = true;
    try {
      if (activeMode === 'live') {
        activeMode = null;
        stopLiveStream();
        safeStorageRemove(storage, LIVE_STORAGE_KEY);
        paint(false, null);
        return false;
      }

      const turningOff = activeMode === 'push';
      let permission = win.Notification.permission;
      // Ask within the click handler, before waiting for any subscription work.
      if (!turningOff && permission === 'default' && !isTauriShell(win)) {
        permission = await win.Notification.requestPermission();
      }
      // An in-flight registration must settle before a removal can be sent.
      if (pushVerification) await pushVerification;
      if (disposed) return false;
      if (registration && (turningOff || permission === 'granted')) {
        const existing = await registration.pushManager.getSubscription();
        if (existing) {
          await postSub(existing, { remove: true });
          await existing.unsubscribe();
        }
        if (existing || turningOff) {
          trackPush = false;
          lastEndpoint = '';
          pushClientId = '';
          activeMode = null;
          paint(false, null);
          return false;
        }
      }

      if (permission !== 'granted' && isTauriShell(win)) {
        permission = await readNotificationPermission(win);
        if (permission !== 'granted') permission = await win.Notification.requestPermission();
      }
      if (permission !== 'granted') {
        notify(permission === 'denied' ? deniedCopy(win) : STRINGS.notGranted);
        return false;
      }

      if (!registration) return await enableLiveMode();

      let sub;
      try {
        const keyRes = await api.getJson('/api/push/key', { cache: 'no-store' });
        const key = keyRes?.data?.key;
        if (!keyRes?.ok || typeof key !== 'string' || !key) {
          throw new Error(keyRes?.error || 'no VAPID key');
        }
        if (disposed) return false;
        sub = await registration.pushManager.subscribe({
          userVisibleOnly: true,
          applicationServerKey: base64UrlToBytes(key),
        });
      } catch (pushErr) {
        // A browser without a reachable Web Push service can still receive live SSE notifications.
        if (!canLive || disposed) throw pushErr;
        return await enableLiveMode({ fallbackFromPush: true });
      }
      if (disposed) return false;
      trackPush = true;
      bindWakeListeners();
      if (!await syncPush(sub)) return false;

      try {
        const test = await api.postJson('/api/push/test', {
          endpoint: sub.endpoint,
          ...(pushClientId ? { client_id: pushClientId } : {}),
        });
        const rawDetail = test?.data?.errors ?? test?.data?.failed ?? test?.data?.detail ?? test?.error ?? test?.data ?? {};
        const detail = (typeof rawDetail === 'string' ? rawDetail : JSON.stringify(rawDetail)).slice(0, 160);
        if (!disposed) {
          if (!test?.ok || !test.data?.ok) notify(STRINGS.testFailed(detail));
          else if (test.data.partial) notify(STRINGS.testPartial(detail));
          else notify(STRINGS.enabledTested);
        }
      } catch (err) {
        if (!disposed) notify(STRINGS.testFailed(err?.message ?? String(err)));
      }
      return true;
    } catch (err) {
      if (!disposed) {
        notify(STRINGS.enableFailed(err instanceof Error ? err.message : String(err)));
        activeMode = null;
        stopLiveStream();
        paint(false, null);
      }
      return false;
    } finally {
      busy = false;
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
