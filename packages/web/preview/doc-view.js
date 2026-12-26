// Non-PDF preview views: Markdown document hooks, text zoom ladder, the Markdown source/rendered
// preference, and image / download / error panels. All DOM is built with element and text APIs.
import { previewFileUrl, previewPatterns } from './source.js';

/** Text zoom ladder; resets to 100% for every new document. */
export const TEXT_ZOOM_STEPS = Object.freeze([0.7, 0.8, 0.9, 1, 1.15, 1.3, 1.5, 1.75, 2]);
export const TEXT_ZOOM_100 = TEXT_ZOOM_STEPS.indexOf(1);
const MD_SOURCE_KEY = 'pv:mdsrc';

const copy = Object.freeze({
  unsupported: '不支持预览',
  download: '下载',
});

/**
 * Resolve a Markdown link/image reference against the document's directory. Collapses `.`/`..`;
 * climbing above the root yields null. Absolute documents (leading `/`) resolve to absolute paths.
 */
export function mdResolve(rel, ref) {
  let p = String(ref || '').split(/[?#]/)[0];
  try { p = decodeURIComponent(p); } catch { /* keep the raw reference */ }
  if (!p) return null;
  const parts = (p.startsWith('/') ? [] : String(rel).split('/').slice(0, -1)).concat(p.split('/'));
  const out = [];
  for (const s of parts) {
    if (!s || s === '.') continue;
    if (s === '..') {
      if (!out.length) return null;
      out.pop();
    } else {
      out.push(s);
    }
  }
  return out.length ? `${String(rel).startsWith('/') ? '/' : ''}${out.join('/')}` : null;
}

function openable(name) {
  return previewPatterns.pdf.test(name) || previewPatterns.image.test(name) || previewPatterns.text.test(name)
    || previewPatterns.isolated.test(name) || previewPatterns.office.test(name);
}

/**
 * md-dom document-mode hooks for a previewed file: https/data images and workspace images via
 * /api/file; relative links to previewable files call `onOpen(path, name)`; other links stay inert.
 */
export function createMarkdownHooks(rel, { onOpen = null, ...extra } = {}) {
  return {
    doc: true,
    img: (ref) => {
      if (/^data:image\/(?:png|jpeg|jpg|gif|webp|avif|bmp);base64,[A-Za-z0-9+/=]+$/i.test(ref) || /^https:\/\//i.test(ref)) return ref;
      if (/^[a-z][a-z0-9+.-]*:|^\/\//i.test(ref)) return null;
      const p = mdResolve(rel, ref);
      return p ? previewFileUrl(p) : null;
    },
    href: (ref) => {
      if (/^[a-z][a-z0-9+.-]*:|^\/\//i.test(ref)) return null;
      const p = mdResolve(rel, ref);
      const name = p ? p.split('/').pop() : '';
      return p && openable(name) && typeof onOpen === 'function' ? () => onOpen(p, name) : null;
    },
    ...extra,
  };
}

/** Whether Markdown files open in source view (persisted like the legacy `pv:mdsrc` key). */
export function readMarkdownSourcePreference(storage) {
  try { return storage?.getItem?.(MD_SOURCE_KEY) === '1'; } catch { return false; }
}

/** Persist the Markdown source/rendered preference; storage failures only affect this session. */
export function writeMarkdownSourcePreference(storage, sourceOn) {
  try { storage?.setItem?.(MD_SOURCE_KEY, sourceOn ? '1' : '0'); } catch { /* storage unavailable */ }
}

/** Next text zoom ladder index in direction `dir`, clamped to the ladder ends. */
export function stepTextZoomIndex(idx, dir) {
  return Math.min(TEXT_ZOOM_STEPS.length - 1, Math.max(0, idx + (dir > 0 ? 1 : -1)));
}

/** Apply a text zoom factor: Markdown view base 16px (`--tp-base`), source `<pre>` base 12px (`--pv-pre-fs`). */
export function applyTextZoom({ mdView = null, sourcePre = null } = {}, scale = 1) {
  const s = Number.isFinite(scale) ? scale : 1;
  const isDefault = Math.abs(s - 1) < 0.005;
  for (const [node, prop, base] of [[mdView, '--tp-base', 16], [sourcePre, '--pv-pre-fs', 12]]) {
    const style = node?.style;
    if (!style?.setProperty) continue;
    if (isDefault) style.removeProperty(prop);
    else style.setProperty(prop, `${+(base * s).toFixed(2)}px`);
  }
}

/** Rendered Markdown view (`div.mdview`) for a document, with heading ids and in-pane link hooks. */
export function buildMarkdownView(doc, markdownDom, text, rel, { onOpen = null } = {}) {
  const view = doc.createElement('div');
  view.className = 'mdview pv-mdview';
  view.appendChild(markdownDom.toNodes(text, createMarkdownHooks(rel, { onOpen, ids: true })));
  return view;
}

/** Decoded image element for a blob URL; rejects when the image cannot be decoded. */
export async function buildImageView(doc, url) {
  const img = doc.createElement('img');
  img.className = 'pv-image';
  img.setAttribute('alt', '');
  img.setAttribute('src', url);
  if (typeof img.decode === 'function') await img.decode();
  return img;
}

/** "Preview not supported" panel with a download link (`&dl=1`). */
export function buildDownloadView(doc, url) {
  const box = doc.createElement('div');
  box.className = 'dlbox';
  const label = doc.createElement('div');
  label.textContent = copy.unsupported;
  const link = doc.createElement('a');
  link.setAttribute('href', `${url}&dl=1`);
  link.setAttribute('download', '');
  link.textContent = copy.download;
  box.appendChild(label);
  box.appendChild(link);
  return box;
}

/** Visible error panel (role=alert) for a document that failed to load. */
export function buildErrorView(doc, message) {
  const box = doc.createElement('div');
  box.className = 'err pv-error';
  box.setAttribute('role', 'alert');
  box.textContent = String(message || '');
  return box;
}
