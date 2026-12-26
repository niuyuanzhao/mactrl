// DOM construction kit for the Explainer module: elements, buttons, SVG line icons, the in-panel
// confirmation bar, the image zoom overlay and clipboard copy. Text only via textContent.
import { cancelInlineConfirmation, confirmInline } from '../shared/ui.js';
import { T } from './strings.js';

const SVGNS = 'http://www.w3.org/2000/svg';

export const explainerIcons = Object.freeze({
  sidebar: Object.freeze(['M2.5 2.5h11v11h-11z', 'M6 2.5v11']),
  sliders: Object.freeze(['M2 4h12M2 8h12M2 12h12', 'M5 2.5v3M11 6.5v3M7 10.5v3']),
  graph: Object.freeze(['M4 4.5a1.5 1.5 0 1 0 0-.01', 'M12 3.5a1.5 1.5 0 1 0 0-.01', 'M8.5 12a1.5 1.5 0 1 0 0-.01',
    'M5.3 4.6l5.3-.9M4.8 5.8l2.9 5M11.4 4.9l-2.4 5.6']),
  chevron: Object.freeze(['M6 4l4 4-4 4']),
  gear: Object.freeze(['M8 1.5v1.5M8 13v1.5M1.5 8h1.5M13 8h1.5M3.4 3.4l1.1 1.1M11.5 11.5l1.1 1.1M3.4 12.6l1.1-1.1M11.5 4.5l1.1-1.1',
    'M10.4 8a2.4 2.4 0 1 1-4.8 0a2.4 2.4 0 1 1 4.8 0']),
  paperclip: Object.freeze(['M12.2 6.8l-5 5a2.6 2.6 0 0 1-3.7-3.7l5.6-5.6a1.8 1.8 0 0 1 2.5 2.5L6.1 10.5a.9.9 0 0 1-1.3-1.3l4.6-4.6']),
  clipboard: Object.freeze(['M6 2.5h4a1 1 0 0 1 1 1v1H5v-1a1 1 0 0 1 1-1z', 'M5 3.5H3.5a1 1 0 0 0-1 1v9a1 1 0 0 0 1 1h9a1 1 0 0 0 1-1v-9a1 1 0 0 0-1-1H11']),
});

export function createDomKit(doc) {
  if (!doc || typeof doc.createElement !== 'function') throw new TypeError('Expected a document.');

  function el(tag, className, content) {
    const node = doc.createElement(tag);
    if (className) node.className = className;
    if (content !== undefined && content !== null) node.textContent = String(content);
    return node;
  }

  function button(label, className, title, onClick) {
    const node = el('button', className ? `ws-btn ${className}` : 'ws-btn', label);
    node.type = 'button';
    node.setAttribute('type', 'button');
    if (title) node.title = title;
    if (typeof onClick === 'function') node.addEventListener('click', onClick);
    return node;
  }

  function svg(tag, attrs = {}) {
    const node = doc.createElementNS(SVGNS, tag);
    for (const [name, value] of Object.entries(attrs)) node.setAttribute(name, String(value));
    return node;
  }

  function icon(paths) {
    const root = svg('svg', {
      viewBox: '0 0 16 16', width: 16, height: 16, fill: 'none', stroke: 'currentColor', 'stroke-width': 1.5,
      'stroke-linecap': 'round', 'stroke-linejoin': 'round', 'aria-hidden': 'true',
    });
    for (const d of paths) root.appendChild(svg('path', { d }));
    return root;
  }

  function iconButton(paths, className, title, onClick) {
    const node = button('', className, title, onClick);
    node.setAttribute('aria-label', title);
    node.appendChild(icon(paths));
    return node;
  }

  function option(value, label) {
    const node = el('option', '', label);
    node.value = value;
    node.setAttribute('value', value);
    return node;
  }

  return { doc, el, button, svg, icon, iconButton, option };
}

/** Non-modal confirmation bar anchored to the Explainer root backed by shared/ui.js::confirmInline. */
export function askConfirm(kit, host, message, okLabel, detail) {
  if (!host) return Promise.resolve(false);
  const label = okLabel || T.confirm;
  if (!host.isConnected) {
    return new Promise((resolve) => {
      for (const stale of host.querySelectorAll?.('.ex-confirm') ?? []) stale.remove();
      const bar = kit.el('div', 'ex-confirm'), actions = kit.el('div', 'ex-confirm-acts');
      bar.setAttribute('role', 'alertdialog');
      bar.appendChild(kit.el('div', 'ex-confirm-msg', message));
      if (detail) bar.appendChild(kit.el('div', 'ex-confirm-detail', detail));
      const done = (v) => { bar.remove(); resolve(v); };
      const cancel = kit.button(T.cancel, 'ctl-sm ex-confirm-no', '', () => done(false));
      const ok = kit.button(label, 'ctl-sm is-alert ex-confirm-yes', '', () => done(true));
      ok.setAttribute('data-action', 'confirm-yes'); cancel.setAttribute('data-action', 'confirm-no');
      actions.append(cancel, ok); bar.appendChild(actions); host.appendChild(bar);
    });
  }
  const pending = confirmInline(host, { message, detail, confirmLabel: label, cancelLabel: T.cancel });
  const bar = host.lastChild;
  if (bar?.classList?.contains('inline-confirmation')) {
    bar.classList.add('ex-confirm');
    const [ok, cancel] = bar.querySelectorAll('button'), [msgEl, detEl] = bar.children;
    msgEl?.classList.add('ex-confirm-msg');
    if (detail && detEl && detEl.tagName !== 'BUTTON') detEl.classList.add('ex-confirm-detail');
    if (ok && cancel) {
      ok.className = 'ws-btn ctl-sm is-alert ex-confirm-yes'; ok.setAttribute('data-action', 'confirm-yes');
      cancel.className = 'ws-btn ctl-sm ex-confirm-no'; cancel.setAttribute('data-action', 'confirm-no');
      const actions = kit.el('div', 'ex-confirm-acts'); actions.append(cancel, ok); bar.appendChild(actions);
    }
  }
  return pending;
}

/** Cancel any pending confirmation bar owned by the Explainer host. */
export const cancelConfirm = (host) => { if (host) cancelInlineConfirmation(host); };

function isSafeZoomImageUrl(rawUrl) {
  if (typeof rawUrl !== 'string') return false;
  const trimmed = rawUrl.trim();
  if (!trimmed || /[\x00-\x1f\x7f\\]/.test(trimmed)) return false;
  if (trimmed.startsWith('//')) return false;
  if (trimmed.startsWith('/')) return true;
  if (/^data:image\/(?:png|jpeg|jpg|gif|webp|avif|bmp);base64,[A-Za-z0-9+/=]+$/i.test(trimmed)) return true;
  try {
    const parsed = new URL(trimmed);
    return parsed.protocol === 'http:' || parsed.protocol === 'https:' || parsed.protocol === 'blob:';
  } catch {
    return false;
  }
}

export function zoomImage(kit, host, url, alt) {
  if (!host || !isSafeZoomImageUrl(url)) return null;
  const overlay = kit.el('div', 'ex-imgov');
  const img = kit.el('img');
  img.referrerPolicy = 'no-referrer';
  img.src = url.trim();
  img.alt = alt || '';
  const close = kit.button('✕', 'ctl-sm ex-imgx', T.close, () => overlay.remove());
  overlay.addEventListener('click', (event) => {
    if (event.target === overlay) overlay.remove();
  });
  overlay.append(img, close);
  host.appendChild(overlay);
  return overlay;
}

export async function copyText(win, value) {
  const clip = win?.navigator?.clipboard;
  if (!clip || typeof clip.writeText !== 'function') return { ok: false, error: T.copyUnavailable };
  try {
    await clip.writeText(String(value ?? ''));
    return { ok: true, error: null };
  } catch (error) {
    return { ok: false, error: error?.message || T.copyFailed };
  }
}
