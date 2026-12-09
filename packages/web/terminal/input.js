const osc52ByteLimit = 1024 * 1024;

export function dumpScreen(term) {
  try {
    const buffer = term?.buffer?.active;
    if (!Number.isSafeInteger(buffer?.length) || buffer.length < 0) return '';
    const lines = [];
    for (let index = 0; index < buffer.length; index++) {
      const line = buffer.getLine(index);
      if (line) lines.push(line.translateToString(true));
    }
    return lines.join('\n');
  } catch {
    return '';
  }
}

export function parseOsc52(payload) {
  const reject = (reason) => ({ ok: false, text: '', reason });
  if (typeof payload !== 'string') return reject('invalid_base64');
  const separator = payload.indexOf(';');
  if (separator >= 0 && /[^cps0-7]/.test(payload.slice(0, separator))) return reject('invalid_selector');
  const encoded = payload.slice(separator + 1);
  if (encoded === '?') return reject('read_query');
  if (encoded.length > Math.ceil(osc52ByteLimit / 3) * 4) return reject('too_large');
  if (!/^[A-Za-z0-9+/]*={0,2}$/.test(encoded)) return reject('invalid_base64');
  let binary;
  try {
    binary = atob(encoded);
  } catch {
    return reject('invalid_base64');
  }
  if (binary.length > osc52ByteLimit) return reject('too_large');
  const canonical = btoa(binary);
  if (encoded !== canonical && encoded !== canonical.replace(/=+$/, '')) return reject('invalid_base64');
  try {
    const bytes = Uint8Array.from(binary, (char) => char.charCodeAt(0));
    const text = new TextDecoder('utf-8', { fatal: true }).decode(bytes);
    if (/[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]/.test(text)) return reject('invalid_control');
    return { ok: true, text, reason: null };
  } catch {
    return reject('invalid_utf8');
  }
}

export function createOsc52Clipboard({
  document: doc,
  window: win = doc?.defaultView ?? globalThis,
  writeText = null,
} = {}) {
  let disposed = false;
  let copyId = 0;
  let pending = null;
  let lastError = null;

  async function attempt(text, id, canRetry) {
    try {
      if (writeText) await writeText(text);
      else {
        const clipboard = win?.navigator?.clipboard;
        if (typeof clipboard?.writeText !== 'function') {
          lastError = 'Clipboard API unavailable';
          return;
        }
        await clipboard.writeText(text);
      }
    } catch (err) {
      if (disposed || id !== copyId) return;
      lastError = err instanceof Error ? err.message : String(err);
      if (canRetry) pending = text;
    }
  }

  function copy(text) {
    if (disposed) return;
    pending = null;
    lastError = null;
    void attempt(text, ++copyId, true);
  }

  function retry() {
    if (pending === null) return;
    const text = pending;
    pending = null;
    void attempt(text, copyId, false);
  }

  doc?.addEventListener?.('pointerdown', retry, true);
  doc?.addEventListener?.('keydown', retry, true);
  return {
    copy,
    get lastError() { return lastError; },
    dispose() {
      disposed = true;
      pending = null;
      doc?.removeEventListener?.('pointerdown', retry, true);
      doc?.removeEventListener?.('keydown', retry, true);
    },
  };
}

export function createReadModeFocusGuard({ textareas = [], clearSelection } = {}) {
  const writable = new Set();

  function enterReadMode() {
    const targets = Array.from(textareas);
    for (const textarea of targets) {
      if (!textarea.readOnly) writable.add(textarea);
      textarea.readOnly = true;
    }
    for (const textarea of targets) textarea.blur();
  }

  function leaveReadMode({ restoreWritable = false } = {}) {
    clearSelection?.();
    if (restoreWritable !== true) return;
    for (const textarea of writable) textarea.readOnly = false;
    writable.clear();
  }

  return { enterReadMode, leaveReadMode };
}
