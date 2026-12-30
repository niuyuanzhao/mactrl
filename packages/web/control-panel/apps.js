import { writeClipboardText } from '../shared/clipboard.js';

const APPS_PATH = '/api/apps';
const POLL_MS = 10_000;
const COPY_FEEDBACK_MS = 1_500;
const STRINGS = Object.freeze({
  title: '应用入口',
  hint: '复制链接到手机 Safari 打开即可添加到主屏幕',
  tailnet: (dns) => `Tailscale：${dns}`,
  noTailnet: '未检测到 Tailscale 域名',
  managed: '已托管应用',
  builtin: '内置入口',
  unnamed: '未命名应用',
  open: '打开',
  remote: '远程地址',
  local: '本机地址',
  copy: '复制',
  copied: '已复制',
  copyFailed: '复制失败',
  loading: '正在加载应用…',
  empty: '暂无应用',
  error: '无法加载应用列表。',
  stale: '无法刷新应用列表，以下是上次加载的内容。',
  retry: '重试',
  ok: '运行中',
  down: '未连接',
  unknown: '未知',
  latency: (ms) => ` · ${ms} ms`,
});
const MOUNT_LABELS = Object.freeze({ path: '路径复用', subport: '独立端口', main: '主入口' });

const text = (value) => typeof value === 'string' ? value : '';
const cleanUrl = (value) => typeof value === 'string' && !/[\s\\\x00-\x1f\x7f]/.test(value);

function parseAbsolute(value) {
  if (!cleanUrl(value) || !/^https?:\/\/[^/]/i.test(value)) return null;
  try {
    const url = new URL(value);
    return !url.username && !url.password ? url : null;
  } catch {
    return null;
  }
}

function appLinks(app, location) {
  const local = parseAbsolute(app.local_url);
  const remote = parseAbsolute(app.tailscale_url);
  const relative = app.relative_url;
  const candidates = [[remote, app.tailscale_url], [local, app.local_url]].filter(([url]) => url);
  const protocolMatches = candidates.filter(([url]) => url.protocol === location?.protocol);
  const match = protocolMatches.find(([url]) => url.hostname === location.hostname) ??
    protocolMatches[0] ?? candidates[0];
  // Root-relative mounts follow the Workspace entrance in use, including custom LAN aliases.
  const href = cleanUrl(relative) && /^\/(?!\/)/.test(relative) ? relative : match?.[1] ?? null;
  return { href, local: local ? app.local_url : null, remote: remote ? app.tailscale_url : null };
}

/** Build a read-only Apps Directory; mount is inert and only a foreground tab polls. */
export function createAppsPage(kit) {
  const { el, button } = kit;
  const root = el('div', 'cp-pane cp-apps');
  const header = el('header', 'svc-hd app-summary');
  const tailnet = el('span', 'ctag app-tailnet');
  header.append(el('h1', '', STRINGS.title), tailnet, el('p', 'cwhy', STRINGS.hint));
  const message = el('p', 'empty', STRINGS.loading);
  message.setAttribute('role', 'status');
  const error = el('div', 'err app-error');
  const errorText = el('span');
  errorText.setAttribute('role', 'status');
  error.append(errorText, button(STRINGS.retry, 'app-action', '', () => reload()));
  tailnet.hidden = error.hidden = true;
  root.append(header, error, message);

  let opened = false, visible = false, destroyed = false, loaded = false;
  let requestPath = null, cards = null;
  const copyFeedback = new Map();

  async function copyUrl(btn, url) {
    if (!opened || !root.contains(btn)) return;
    kit.cancel(copyFeedback.get(btn)?.timer);
    // Each click owns its result until the page closes or a newer click replaces it.
    const pending = { timer: null };
    copyFeedback.set(btn, pending);
    const copied = await writeClipboardText(url, { window: kit.win, document: kit.doc });
    if (copyFeedback.get(btn) !== pending) return;
    if (!root.contains(btn)) { copyFeedback.delete(btn); return; }
    btn.textContent = copied ? STRINGS.copied : STRINGS.copyFailed;
    pending.timer = kit.later(() => {
      btn.textContent = STRINGS.copy;
      copyFeedback.delete(btn);
    }, COPY_FEEDBACK_MS);
  }

  function urlRow(label, url) {
    const row = el('div', 'app-url-row');
    const copy = button(STRINGS.copy, 'app-action', '', () => { void copyUrl(copy, url); });
    copy.setAttribute('aria-label', `${STRINGS.copy}${label}`);
    copy.setAttribute('aria-live', 'polite');
    row.append(el('span', 'app-url-label', label), el('code', 'app-url', url), copy);
    return row;
  }

  function createCard({ name, description, mount, builtin, href, remote, local }) {
    const { node, header: head } = kit.card({ title: name, className: 'svc-rt app-card' });
    const status = el('span', 'cdot');
    const dot = el('span', 'app-dot');
    dot.setAttribute('aria-hidden', 'true');
    status.append(dot, el('span', 'app-state'));
    head.append(status, el('span', 'ctag', builtin ? STRINGS.builtin : STRINGS.managed));
    if (mount) head.append(el('span', 'ctag', mount));
    if (href) {
      const open = el('a', 'app-action app-open', STRINGS.open);
      open.setAttribute('href', href);
      open.setAttribute('target', '_blank');
      open.setAttribute('rel', 'noopener noreferrer');
      head.append(open);
    }
    if (description) node.append(el('p', 'cwhy', description));
    if (remote) node.append(urlRow(STRINGS.remote, remote));
    if (local) node.append(urlRow(STRINGS.local, local));
    return node;
  }

  function updateHealth(card, { health }) {
    const state = health?.state;
    const status = card.querySelector('.cdot');
    status.className = `cdot ${state === 'ok' ? 'ok' : state === 'down' ? 'bad' : 'wait'}`;
    const label = status.querySelector('.app-state');
    const next = state === 'ok' ? STRINGS.ok + (Number.isFinite(health.ms) ? STRINGS.latency(health.ms) : '') :
      state === 'down' ? STRINGS.down : STRINGS.unknown;
    if (label.textContent !== next) label.textContent = next;
  }

  function paint({ apps, tailnet_dns: dns }) {
    const entries = apps.filter((app) => app && typeof app === 'object').map((app, i) => {
      const shape = {
        name: text(app.name) || text(app.slug) || STRINGS.unnamed,
        description: text(app.description),
        mount: Object.hasOwn(MOUNT_LABELS, app.mount) ? MOUNT_LABELS[app.mount] : '',
        builtin: app.builtin === true,
        ...appLinks(app, kit.win?.location),
      };
      // Health changes in place so a background refresh cannot steal focus or interrupt copying.
      return { id: JSON.stringify([i, app.slug, shape]), ...shape, health: app.health };
    });
    cards = kit.reconcileKeyed(root, entries, { create: createCard, patch: updateHealth });
    tailnet.textContent = text(dns) ? STRINGS.tailnet(dns) : STRINGS.noTailnet;
    tailnet.hidden = false;
    error.hidden = true;
    message.textContent = STRINGS.empty;
    message.hidden = entries.length > 0;
    loaded = true;
  }

  function showError() {
    errorText.textContent = loaded ? STRINGS.stale : STRINGS.error;
    error.hidden = false;
    message.hidden = true;
  }

  const canPoll = () => visible && !kit.pageHidden();
  const observer = kit.pollSnapshot({
    want: () => opened,
    intervalMs: () => canPoll() ? POLL_MS : 0,
    read({ signal }) {
      const path = requestPath;
      requestPath = null;
      // Explicit open/reload reads are allowed once; never start a hidden background poll.
      if (path === null && !canPoll()) return undefined;
      return kit.api.getJson(path ?? APPS_PATH, { signal, cache: 'no-store' });
    },
    accept(res) {
      if (res === undefined) return;
      if (res?.ok && Array.isArray(res.data?.apps)) paint(res.data);
      else showError();
      if (kit.isAuth(res)) observer.suspend();
    },
    onError: showError,
  });

  function reload() {
    if (!opened) return;
    requestPath = `${APPS_PATH}?fresh=1`;
    observer.invalidate();
    return observer.wake({ join: true });
  }

  function stop() {
    requestPath = null;
    observer.suspend();
  }

  function onVisibility(showing) {
    if (!opened) return;
    if (!showing) { visible = false; stop(); }
    else if (!visible) { visible = true; observer.wake(); }
  }

  function close() {
    opened = visible = false;
    stop();
    for (const [btn, { timer }] of copyFeedback) {
      kit.cancel(timer);
      btn.textContent = STRINGS.copy;
    }
    copyFeedback.clear();
  }

  function destroy() {
    if (destroyed) return;
    close();
    destroyed = true;
    observer.dispose();
    cards?.dispose();
  }

  return {
    root,
    open() {
      if (opened || destroyed) return;
      opened = true;
      visible = !kit.pageHidden();
      requestPath = APPS_PATH;
      observer.wake();
    },
    close,
    reload,
    refresh: reload,
    onVisibility,
    destroy,
    dispose: destroy,
  };
}
