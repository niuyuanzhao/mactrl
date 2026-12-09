// Terminal paste: text goes to the server as ["paste", text] so tmux can bracket it with
// `paste-buffer -p`; when the server answers ["paste_local"] (no tmux under the PTY) the pending
// text is pasted by xterm itself. Images are uploaded to POST /api/paste/image for Claude.

const STRINGS = Object.freeze({
  sendingImage: (kb) => `正在发送图片（${kb} KB）…`,
  imageDelivered: '图片已送达 Claude',
  imageFailed: (why) => `发送失败：${why}`,
  clipboardUnsupported: '此浏览器不支持读取剪贴板',
  clipboardEmpty: '剪贴板中没有文本或图片',
  clipboardDenied: '读取剪贴板被拒绝：iOS 会在首次使用时显示一次授权提示',
});

/** True when a paste event targets a non-terminal editable field, which owns its own paste. */
export function pasteBelongsToField(target, terminalTextareas = []) {
  if (!target || target.nodeType !== 1) return false;
  if (terminalTextareas.includes(target)) return false;
  return Boolean(target.isContentEditable) || /^(INPUT|TEXTAREA|SELECT)$/.test(target.tagName || '');
}

export function createPasteController({
  api,
  notify = () => {},
  sendPaste,
  pasteLocally,
  getTarget = () => 'main',
  getTerminalTextareas = () => [],
} = {}) {
  if (!api || typeof sendPaste !== 'function') throw new TypeError('Expected api and sendPaste.');
  const pending = new Map();

  function pasteText(text) {
    if (typeof text !== 'string' || !text) return false;
    const target = getTarget();
    pending.set(target, text);
    return sendPaste(target, text);
  }

  function onPasteLocal(target) {
    const text = pending.get(target) ?? '';
    pending.delete(target);
    if (text) pasteLocally?.(target, text);
  }

  async function sendImage(blob) {
    if (!blob) return { ok: false };
    notify(STRINGS.sendingImage(Math.round((blob.size || 0) / 1024)));
    const res = await api.requestJson('/api/paste/image', {
      method: 'POST',
      headers: { 'Content-Type': blob.type || 'image/png' },
      body: blob,
      timeoutMs: 120000,
    });
    const data = res?.data && typeof res.data === 'object' ? res.data : {};
    if (res?.ok && data.ok) {
      notify(STRINGS.imageDelivered);
      return { ok: true };
    }
    notify(STRINGS.imageFailed(data.error || data.detail || res?.error || res?.status || 'unknown'));
    return { ok: false };
  }

  /** Capture-phase document paste handler: images upload, text goes to the terminal. */
  function handlePasteEvent(event) {
    if (pasteBelongsToField(event?.target, getTerminalTextareas())) return false;
    const cd = event?.clipboardData;
    if (!cd) return false;
    for (const item of Array.from(cd.items || [])) {
      if (item.kind === 'file' && typeof item.type === 'string' && item.type.startsWith('image/')) {
        const blob = item.getAsFile?.();
        if (blob) {
          event.preventDefault?.();
          event.stopPropagation?.();
          void sendImage(blob);
          return true;
        }
      }
    }
    let text = '';
    try { text = cd.getData('text/plain') || ''; } catch { return false; }
    if (!text) return false;
    event.preventDefault?.();
    event.stopPropagation?.();
    pasteText(text);
    return true;
  }

  /** Key-bar clipboard button: text first, then an image; every failure is reported. */
  async function pasteFromClipboard(clipboard = globalThis.navigator?.clipboard) {
    if (!clipboard) {
      notify(STRINGS.clipboardUnsupported);
      return false;
    }
    try {
      const text = typeof clipboard.readText === 'function' ? await clipboard.readText() : '';
      if (text) {
        pasteText(text);
        return true;
      }
    } catch {
      // readText denial does not imply read() denial; fall through to images.
    }
    try {
      if (typeof clipboard.read === 'function') {
        const items = await clipboard.read();
        for (const item of items) {
          const type = (item.types || []).find((t) => t.startsWith('image/'));
          if (type) {
            await sendImage(await item.getType(type));
            return true;
          }
        }
      }
      notify(STRINGS.clipboardEmpty);
    } catch {
      notify(STRINGS.clipboardDenied);
    }
    return false;
  }

  return { pasteText, onPasteLocal, sendImage, handlePasteEvent, pasteFromClipboard };
}
