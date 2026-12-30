// Shared clipboard normalization, DataTransfer / Async Clipboard reading, and cross-pane paste
// owner arbitration. Keeps terminal and explainer/compute capture handlers synchronized without
// relying on listener registration order.

const IMAGE_MIME_PRIORITY = Object.freeze(['image/png', 'image/jpeg', 'image/webp', 'image/gif']);
const EXT_BY_MIME = Object.freeze({
  'image/png': 'png',
  'image/jpeg': 'jpg',
  'image/webp': 'webp',
  'image/gif': 'gif',
  'image/bmp': 'bmp',
  'image/svg+xml': 'svg',
});

/** True when node is an editable text/math/form control outside ignored terminal helper inputs. */
export function isEditableField(node, { ignore = [] } = {}) {
  if (!node || node.nodeType !== 1) return false;
  if (ignore.includes(node)) return false;
  if (node.classList?.contains?.('xterm-helper-textarea')) return false;
  if (node.hasAttribute?.('data-term-fallback')) return false;
  if (node.isContentEditable) return true;
  return /^(INPUT|TEXTAREA|SELECT|MATH-FIELD)$/.test(String(node.tagName || '').toUpperCase());
}

function normalizeImageFile(blob, mime) {
  if (!blob) return null;
  const type = String(blob.type || mime || 'image/png');
  const existingName = typeof blob.name === 'string' && blob.name.trim() ? blob.name.trim() : '';
  if (existingName) return blob;
  const ext = EXT_BY_MIME[type] || type.split('/')[1]?.replace(/[^a-z0-9]/gi, '') || 'png';
  const name = `clipboard-image.${ext}`;
  if (typeof globalThis.File === 'function' && blob instanceof globalThis.Blob) {
    try { return new globalThis.File([blob], name, { type }); } catch { /* Fall through to plain metadata. */ }
  }
  try {
    return Object.assign(blob, { name, type });
  } catch {
    return blob;
  }
}

function looksLikeUriOrPathOnly(text, uriList) {
  const uriLines = String(uriList || '')
    .split(/\r?\n/)
    .map((line) => line.trim())
    .filter((line) => line && !line.startsWith('#') && /^[a-z][a-z0-9+.-]*:\/\//i.test(line));
  if (!uriLines.length) return false;
  const cleanText = String(text || '').trim();
  if (!cleanText) return true;
  const textLines = cleanText.split(/\r?\n/).map((line) => line.trim()).filter(Boolean);
  if (!textLines.length) return true;
  return textLines.every((line) => (
    uriLines.includes(line)
    || /^file:\/\//i.test(line)
    || uriLines.some((uri) => {
      if (!/^file:\/\//i.test(uri)) return false;
      try {
        const decoded = decodeURIComponent(uri.replace(/^file:\/\//i, ''));
        return decoded === line || decoded.endsWith(`/${line}`);
      } catch {
        return false;
      }
    })
  ));
}

/**
 * Synchronously extract real files, images, non-image files, plain text, and URI-list metadata
 * from a paste event's DataTransfer. Prefers `clipboardData.files` over `items.getAsFile()` so
 * browsers that expose both never produce duplicate attachments.
 */
export function extractDataTransferPayload(clipboardData) {
  if (!clipboardData) {
    return { files: [], images: [], nonImageFiles: [], text: '', uriList: '', hasUriOnly: false };
  }
  const files = Array.from(clipboardData.files || []).filter(Boolean);
  if (!files.length) {
    for (const item of Array.from(clipboardData.items || [])) {
      if (item?.kind === 'file') {
        const file = item.getAsFile?.();
        if (file) files.push(file);
      }
    }
  }
  const images = [];
  const nonImageFiles = [];
  for (const file of files) {
    const type = String(file.type || '');
    if (type.startsWith('image/')) images.push(file);
    else nonImageFiles.push(file);
  }
  let text = '';
  let uriList = '';
  try { text = clipboardData.getData?.('text/plain') || ''; } catch { text = ''; }
  try { uriList = clipboardData.getData?.('text/uri-list') || ''; } catch { uriList = ''; }
  const hasUriOnly = files.length === 0 && Boolean(uriList.trim()) && looksLikeUriOrPathOnly(text, uriList);
  return { files, images, nonImageFiles, text, uriList, hasUriOnly };
}

function pickBestImageType(types) {
  for (const preferred of IMAGE_MIME_PRIORITY) {
    if (types.includes(preferred)) return preferred;
  }
  return types.find((t) => typeof t === 'string' && t.startsWith('image/')) || null;
}

function isDeniedError(error) {
  const name = String(error?.name || '');
  const msg = String(error?.message || '');
  return name === 'NotAllowedError' || name === 'SecurityError' || /denied|permission|not allowed/i.test(msg);
}

/**
 * Read the system clipboard within a user gesture. Uses `clipboard.read()` first so mixed
 * image+text/path clipboards preserve the image; selects at most one representation per
 * ClipboardItem; falls back to `readText()` when `read()` is absent or yields nothing.
 */
export async function readSystemClipboard(clipboard = globalThis.navigator?.clipboard) {
  const empty = (status, extra = {}) => ({
    ok: false,
    status,
    files: [],
    images: [],
    nonImageFiles: [],
    text: '',
    uriList: '',
    ...extra,
  });
  if (!clipboard || (typeof clipboard.read !== 'function' && typeof clipboard.readText !== 'function')) {
    return empty('unavailable');
  }

  let readDenied = false;
  let sawUnsupported = false;
  let sawUriList = '';
  const images = [];
  const textParts = [];

  if (typeof clipboard.read === 'function') {
    try {
      const items = Array.from((await clipboard.read()) || []);
      for (const item of items) {
        const types = Array.from(item?.types || []);
        if (!types.length) continue;
        const imageType = pickBestImageType(types);
        if (imageType) {
          const blob = await item.getType(imageType);
          const file = normalizeImageFile(blob, imageType);
          if (file) images.push(file);
          continue;
        }
        if (types.includes('text/uri-list')) {
          try {
            const uriBlob = await item.getType('text/uri-list');
            const uriText = typeof uriBlob?.text === 'function' ? await uriBlob.text() : '';
            if (uriText.trim()) sawUriList = sawUriList ? `${sawUriList}\n${uriText}` : uriText;
          } catch { /* Ignore unreadable URI list. */ }
        }
        if (types.includes('text/plain')) {
          const textBlob = await item.getType('text/plain');
          const plain = typeof textBlob?.text === 'function' ? await textBlob.text() : '';
          if (plain) textParts.push(plain);
          continue;
        }
        if (!types.includes('text/uri-list')) sawUnsupported = true;
      }
      if (images.length) {
        return { ok: true, status: 'ok', files: [...images], images, nonImageFiles: [], text: '', uriList: sawUriList };
      }
      const joinedText = textParts.join('\n');
      if (sawUriList && looksLikeUriOrPathOnly(joinedText, sawUriList)) {
        return empty('uri-only', { uriList: sawUriList, text: joinedText });
      }
      if (joinedText) {
        return { ok: true, status: 'ok', files: [], images: [], nonImageFiles: [], text: joinedText, uriList: sawUriList };
      }
    } catch (error) {
      if (isDeniedError(error)) readDenied = true;
    }
  }

  if (typeof clipboard.readText === 'function') {
    try {
      const plain = await clipboard.readText();
      if (plain) {
        if (sawUriList && looksLikeUriOrPathOnly(plain, sawUriList)) {
          return empty('uri-only', { uriList: sawUriList, text: plain });
        }
        return { ok: true, status: 'ok', files: [], images: [], nonImageFiles: [], text: plain, uriList: sawUriList };
      }
    } catch (error) {
      if (isDeniedError(error) || readDenied) return empty('denied', { error });
      return empty('unavailable', { error });
    }
  }

  if (readDenied) return empty('denied');
  if (sawUriList) return empty('uri-only', { uriList: sawUriList });
  if (sawUnsupported) return empty('unsupported');
  return empty('empty');
}

/** True when a DOM element and all of its ancestors are connected, unhidden, and non-inert. */
export function isElementVisible(node) {
  if (!node || node.nodeType !== 1 || node.isConnected === false) return false;
  for (let cur = node; cur && cur.nodeType === 1; cur = cur.parentNode) {
    if (cur.hidden === true || cur.inert === true) return false;
    if (cur.hasAttribute?.('hidden') || cur.hasAttribute?.('inert')) return false;
    if (cur.style?.display === 'none' || cur.style?.visibility === 'hidden') return false;
  }
  return true;
}

/** Locate any currently visible blocking modal or full-screen overlay in the document. */
export function findBlockingOverlay(doc) {
  if (!doc || typeof doc.querySelectorAll !== 'function') return null;
  const selectors = [
    '[role="dialog"][aria-modal="true"]',
    'dialog[open]',
    '.ex-imgov',
    '.cp-drawer-backdrop',
    '.cp-overlay',
    '.cp-code.is-open',
  ];
  for (const selector of selectors) {
    for (const el of doc.querySelectorAll(selector) ?? []) {
      if (!isElementVisible(el)) continue;
      if (selector === '.cp-overlay' && el.closest?.('.cp-code-only')) continue;
      return el;
    }
  }
  return null;
}

function eventNodes(event) {
  if (typeof event?.composedPath === 'function') {
    try {
      const path = event.composedPath();
      if (Array.isArray(path) && path.length) return path;
    } catch { /* Fall back to target walk. */ }
  }
  const nodes = [];
  for (let cur = event?.target ?? null; cur; cur = cur.parentNode) nodes.push(cur);
  return nodes;
}

function isBodyishTarget(target, doc) {
  return !target || target === doc || target === doc?.body || target === doc?.documentElement;
}

function nodeInside(root, nodes, fallbackTarget) {
  if (!root) return false;
  for (const node of nodes) {
    if (node === root || (node?.nodeType === 1 && root.contains?.(node))) return true;
  }
  return Boolean(fallbackTarget && fallbackTarget.nodeType === 1 && root.contains?.(fallbackTarget));
}

/**
 * Arbitrate which workspace surface owns a capture-phase paste event based on explicit target,
 * activeElement, modal blocking overlays, and last meaningful visible surface interaction.
 */
export function createPasteArbiter({
  document: doc = globalThis.document ?? null,
  getSurfaces = () => [],
  isBlocked = null,
} = {}) {
  let lastSurface = null;
  let disposed = false;

  function visibleSurfaces() {
    const out = [];
    for (const surface of getSurfaces() || []) {
      if (!surface?.name || !surface.root) continue;
      const visible = typeof surface.isVisible === 'function' ? Boolean(surface.isVisible()) : true;
      if (visible && isElementVisible(surface.root)) out.push(surface);
    }
    return out;
  }

  function matchSurface(nodes, fallbackTarget, surfaces = visibleSurfaces()) {
    for (const surface of surfaces) {
      if (nodeInside(surface.root, nodes, fallbackTarget)) return surface;
    }
    return null;
  }

  function recordInteraction(event) {
    if (disposed || event?.isPrimary === false) return;
    const target = event?.target ?? null;
    if (!target || target.nodeType !== 1) return;
    const surfaces = visibleSurfaces();
    const matched = matchSurface(eventNodes(event), target, surfaces);
    if (matched) lastSurface = matched.name;
  }

  if (doc && typeof doc.addEventListener === 'function') {
    doc.addEventListener('pointerdown', recordInteraction, true);
    doc.addEventListener('focusin', recordInteraction, true);
  }

  function resolveOwner(event) {
    if (disposed) return { owner: null, reason: 'disposed' };
    if (event?.defaultPrevented) return { owner: null, reason: 'prevented' };

    const blocker = typeof isBlocked === 'function' ? isBlocked(event) : findBlockingOverlay(doc);
    if (blocker) {
      return {
        owner: 'modal',
        reason: 'blocked',
        overlay: blocker && typeof blocker === 'object' ? blocker : null,
      };
    }

    const surfaces = visibleSurfaces();
    const target = event?.target ?? null;
    const nodes = eventNodes(event);
    const bodyish = isBodyishTarget(target, doc);

    if (!bodyish) {
      const explicit = matchSurface(nodes, target, surfaces);
      if (explicit) return { owner: explicit.name, reason: 'target', surface: explicit };
      return { owner: null, reason: 'outside' };
    }

    if (lastSurface) {
      const remembered = surfaces.find((s) => s.name === lastSurface);
      if (remembered) return { owner: remembered.name, reason: 'last', surface: remembered };
    }

    const active = doc?.activeElement ?? null;
    if (active && !isBodyishTarget(active, doc)) {
      const activeSurface = matchSurface([active], active, surfaces);
      if (activeSurface) return { owner: activeSurface.name, reason: 'active', surface: activeSurface };
    }
    return { owner: null, reason: 'none' };
  }

  return {
    resolveOwner,
    noteSurface(name) {
      if (typeof name === 'string' && name) lastSurface = name;
    },
    dispose() {
      if (disposed) return;
      disposed = true;
      lastSurface = null;
      doc?.removeEventListener?.('pointerdown', recordInteraction, true);
      doc?.removeEventListener?.('focusin', recordInteraction, true);
    },
  };
}

/** Write text to the clipboard, falling back to a readonly off-screen textarea for iOS WebKit. */
export async function writeClipboardText(text, { window: win = globalThis.window, document: doc = globalThis.document } = {}) {
  try {
    if (typeof win?.navigator?.clipboard?.writeText === 'function') {
      await win.navigator.clipboard.writeText(text);
      return true;
    }
  } catch { /* Fall through to execCommand shim. */ }
  if (!doc?.body || typeof doc.execCommand !== 'function') return false;
  const ta = doc.createElement('textarea');
  try {
    ta.value = text;
    ta.readOnly = true;
    ta.style.position = 'fixed';
    ta.style.left = '-9999px';
    ta.style.top = '0';
    doc.body.appendChild(ta);
    ta.select?.();
    return Boolean(doc.execCommand('copy'));
  } catch {
    return false;
  } finally {
    ta.remove?.();
  }
}
