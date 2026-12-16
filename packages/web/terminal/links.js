// Terminal links. Link targets come from xterm's link providers (OSC 8 hyperlinks and URL
// detection), never from rendered DOM text. The gesture is captured before xterm's mouse reporting,
// otherwise opening a link would also click inside the PTY. This adapter is limited to the pinned
// xterm 6.0.0 provider contract; a missing contract throws so the caller can surface it.
//
// Resolution: `file:line` references, bare paths and file:// URIs resolve through
// POST /api/term/file and open in the preview pane; http(s) links whose file name looks previewable
// (pdf/image/text) are fetched by the server for preview, everything else opens in a new tab.

const STRINGS = Object.freeze({
  unsupported: '不支持打开此链接',
  fetching: '正在获取预览…',
  missing: '文件链接无法打开（文件不存在）',
  openedAsWeb: (detail) => `${detail}，已按网页打开`,
  openLink: '打开链接',
  close: '关闭',
});

const TAP_SLOP_PX = 10;
const TAP_MS = 450;
const IMAGE_RE = /\.(png|jpe?g|gif|webp|svg|bmp|ico|avif|heic)$/i;
const TEXT_RE = /\.(txt|md|markdown|json|ya?ml|toml|csv|tsv|log|py|js|mjs|ts|tsx|jsx|sh|zsh|c|h|cc|cpp|hpp|rs|go|java|kt|swift|rb|lua|sql|html?|css|xml|tex|bib|ipynb|epub)$/i;

/** True when an http(s) link names a file the preview pane can render. */
export function webPreviewable(uri) {
  let url;
  try { url = new URL(uri); } catch { return false; }
  if (url.protocol !== 'http:' && url.protocol !== 'https:') return false;
  let name;
  try { name = decodeURIComponent(url.pathname.slice(url.pathname.lastIndexOf('/') + 1)); } catch { return false; }
  return /\.pdf$/i.test(name) || IMAGE_RE.test(name) || (TEXT_RE.test(name) && !/\.epub$/i.test(name));
}

/** Classify a link text into the /api/term/file request body, or null when unsupported. */
export function termFileRequest(uri) {
  const text = String(uri ?? '');
  const lineRef = /^[^:/]+:\d+(?::\d+)?$/.test(text);
  const scheme = lineRef ? null : /^([A-Za-z][A-Za-z0-9+-]*):/.exec(text);
  if (!scheme) return { path: text };
  if (scheme[1].toLowerCase() === 'file') return { uri: text };
  return webPreviewable(text) ? { url: text } : null;
}

/** Open an http(s) URL in a new tab without an opener; falls back to a click-through bar. */
export function openExternal(uri, { window: win = globalThis.window, document: doc = globalThis.document } = {}) {
  let url;
  try { url = new URL(uri); } catch { return false; }
  if (url.protocol !== 'http:' && url.protocol !== 'https:') return false;
  const opened = win?.open?.('about:blank', '_blank');
  if (opened) {
    opened.opener = null;
    opened.location.replace(url.href);
    return true;
  }
  if (!doc?.body) return true;
  const bar = doc.createElement('div');
  bar.className = 'ws-link-bar';
  const a = doc.createElement('a');
  a.setAttribute('href', url.href);
  a.setAttribute('target', '_blank');
  a.setAttribute('rel', 'noopener noreferrer');
  a.textContent = STRINGS.openLink;
  const close = doc.createElement('button');
  close.setAttribute('type', 'button');
  close.textContent = STRINGS.close;
  close.addEventListener('click', () => bar.remove());
  a.addEventListener('click', () => bar.remove());
  bar.append(a, close);
  doc.body.appendChild(bar);
  return true;
}

/**
 * Resolve and open one terminal link. A newer user gesture (`isCurrent()` false) cancels a pending
 * resolution so a slow lookup cannot hijack the preview.
 */
export async function openTerminalLink(uri, { api, onOpenPreview, notify = () => {}, isCurrent = () => true, openWeb = openExternal } = {}) {
  const web = webPreviewable(uri);
  if (!web && openWeb(uri)) return { action: 'external' };
  const body = termFileRequest(uri);
  if (!body) {
    notify(STRINGS.unsupported);
    return { action: 'unsupported' };
  }
  if (web) notify(STRINGS.fetching);
  const res = await api.postJson('/api/term/file', body);
  if (!isCurrent()) return { action: 'superseded' };
  const data = res?.data && typeof res.data === 'object' ? res.data : null;
  const target = data && (data.rel || data.abs);
  if (!res?.ok || !target) {
    if (web) {
      openWeb(uri);
      if (data?.detail) notify(STRINGS.openedAsWeb(data.detail));
      return { action: 'external' };
    }
    notify(data?.detail || STRINGS.missing);
    return { action: 'missing' };
  }
  await onOpenPreview?.(target, data.name ?? null, { abs: !data.rel && Boolean(data.abs), line: data.line ?? null });
  return { action: 'preview', target };
}

/**
 * Query xterm's registered link providers for 1-based buffer row `y1`, resolving intersections
 * through xterm's own linkifier priority order. Shared by terminal pointer hit-testing and
 * reflowed math blocks so both layers see identical link targets and precedence.
 */
export function resolveTerminalRowLinks(term, y1) {
  const service = term?._core?._linkProviderService;
  if (!service || !Array.isArray(service.linkProviders)) return [];
  const replies = new Map();
  service.linkProviders.forEach((provider, index) => {
    try {
      provider.provideLinks(y1, (links) => {
        replies.set(index, Array.isArray(links) ? links.map((link) => ({ link })) : undefined);
      });
    } catch {
      replies.set(index, undefined);
    }
  });
  try {
    term._core.linkifier?._removeIntersectingLinks?.(y1, replies);
  } catch {}
  const out = [];
  for (const links of replies.values()) {
    for (const entry of links || []) {
      if (entry?.link) out.push(entry.link);
    }
  }
  return out;
}

/**
 * Capture link gestures on an xterm instance. `open(text)` receives the provider link text.
 * `selecting()` reports an active touch selection (links are inert while selecting).
 */
export function attachTerminalLinks({
  term, element, open, selecting = () => false, hitOverride = null, WebLinksAddonCtor, loadHttpAddon = true,
  document: doc = globalThis.document, window: win = globalThis.window,
}) {
  const service = term?._core?._linkProviderService;
  if (!service || !Array.isArray(service.linkProviders)
      || typeof term._core.linkifier?._removeIntersectingLinks !== 'function') {
    throw new Error('Terminal link provider interface unavailable');
  }
  term.options.linkHandler = { allowNonHttpProtocols: true, activate() {} };
  if (typeof WebLinksAddonCtor === 'function') {
    if (loadHttpAddon) term.loadAddon(new WebLinksAddonCtor(() => {}));
    term.loadAddon(new WebLinksAddonCtor(() => {}, {
      urlRegex: /file:\/\/[^\s"'!*(){}|\\^<>`]*[^\s"':,.!?{}|\\^~[\]`()<>]/i,
    }));
  }
  let mouse = null;
  let touch = null;
  let touchBlocked = false;
  let touchCount = 0;
  let screenEl = null;
  const listeners = [];
  const listen = (target, type, fn, options) => {
    target.addEventListener(type, fn, options);
    listeners.push(() => target.removeEventListener(type, fn, options));
  };
  function cell(x, y) {
    if (!screenEl || !screenEl.isConnected) screenEl = element.querySelector('.xterm-screen');
    if (!screenEl) return null;
    const r = screenEl.getBoundingClientRect();
    if (!r.width || !r.height || x < r.left || y < r.top || x >= r.right || y >= r.bottom) return null;
    return {
      x: Math.floor((x - r.left) / (r.width / term.cols)) + 1,
      y: Math.floor((y - r.top) / (r.height / term.rows)) + 1 + term.buffer.active.viewportY,
    };
  }
  const contains = (range, p) => p.y >= range.start.y && p.y <= range.end.y
    && (p.y !== range.start.y || p.x >= range.start.x)
    && (p.y !== range.end.y || p.x <= range.end.x);
  function hit(x, y) {
    if (typeof hitOverride === 'function') {
      const over = hitOverride(x, y);
      if (over !== undefined) return over ? { text: over.text, range: over.range, cell: cell(x, y) } : null;
    }
    const p = cell(x, y);
    if (!p) return null;
    const found = resolveTerminalRowLinks(term, p.y).find((link) => contains(link.range, p));
    return found ? { text: found.text, range: found.range, cell: p } : null;
  }
  const same = (a, b) => a && b && a.text === b.text && JSON.stringify(a.range) === JSON.stringify(b.range);
  const stop = (e) => { e.preventDefault(); e.stopImmediatePropagation(); };
  listen(element, 'mousedown', (e) => {
    mouse = null;
    if (e.button !== 0 || e.shiftKey || selecting() || term.hasSelection()) return;
    const link = hit(e.clientX, e.clientY);
    if (!link) return;
    mouse = { link, x: e.clientX, y: e.clientY, cell: link.cell, moved: false };
    stop(e);
  }, true);
  listen(doc, 'mousemove', (e) => {
    if (!mouse) return;
    if (Math.hypot(e.clientX - mouse.x, e.clientY - mouse.y) >= TAP_SLOP_PX) mouse.moved = true;
    if (mouse.moved) {
      const end = cell(e.clientX, e.clientY);
      const start = mouse.cell;
      if (end && start) {
        const a = (start.y - 1) * term.cols + start.x - 1;
        const b = (end.y - 1) * term.cols + end.x - 1;
        const lo = Math.min(a, b);
        term.select(lo % term.cols, Math.floor(lo / term.cols), Math.abs(b - a) + 1);
      }
    }
    stop(e);
  }, true);
  listen(doc, 'mouseup', (e) => {
    if (!mouse || e.button !== 0) return;
    const start = mouse;
    mouse = null;
    stop(e);
    if (!start.moved && Math.hypot(e.clientX - start.x, e.clientY - start.y) < TAP_SLOP_PX
        && same(start.link, hit(e.clientX, e.clientY))) open(start.link.text);
  }, true);
  listen(doc, 'touchstart', (e) => {
    touchCount = e.touches.length;
    if (touchCount > 1) {
      touchBlocked = true;
      if (touch) touch.moved = true;
    }
  }, { capture: true, passive: true });
  listen(element, 'touchstart', (e) => {
    touch = null;
    if (selecting()) { e.preventDefault(); return; }
    if (e.touches.length !== 1) return;
    touchBlocked = false;
    const t = e.touches[0];
    const link = hit(t.clientX, t.clientY);
    if (!link) return;
    touch = { link, id: t.identifier, x: t.clientX, y: t.clientY, at: Date.now(), moved: false };
    e.preventDefault();
  }, { capture: true, passive: false });
  listen(element, 'touchmove', (e) => {
    if (!touch) return;
    const t = [...e.touches].find((x) => x.identifier === touch.id);
    if (e.touches.length !== 1 || !t || Math.hypot(t.clientX - touch.x, t.clientY - touch.y) >= TAP_SLOP_PX) touch.moved = true;
  }, { capture: true, passive: true });
  listen(element, 'touchend', (e) => {
    if (!touch) return;
    const start = touch;
    touch = null;
    const t = [...e.changedTouches].find((x) => x.identifier === start.id);
    if (!t || touchCount !== 1 || touchBlocked || start.moved || selecting() || Date.now() - start.at >= TAP_MS
        || Math.hypot(t.clientX - start.x, t.clientY - start.y) >= TAP_SLOP_PX) return;
    const link = hit(t.clientX, t.clientY);
    if (!same(start.link, link)) return;
    e.preventDefault();
    open(link.text);
  }, { capture: true, passive: false });
  listen(element, 'touchcancel', () => { touch = null; }, true);
  listen(win, 'blur', () => { mouse = null; touch = null; }, true);
  return { dispose() { for (const remove of listeners.splice(0)) remove(); } };
}
