// Terminal paste: text goes to the server as ["paste", text] so tmux can bracket it with
// `paste-buffer -p`; when the server answers ["paste_local"] (no tmux under the PTY) the pending
// text is pasted by xterm itself. Images are uploaded to POST /api/paste/image for Claude.

import { extractDataTransferPayload, isEditableField, readSystemClipboard } from '../shared/clipboard.js';

const STRINGS = Object.freeze({
  sendingImage: (kb) => `正在发送图片（${kb} KB）…`,
  imageDelivered: '图片已送达 Claude',
  imageFailed: (why) => `发送失败：${why}`,
  imageSysUnsupported: '图片粘贴仅支持主终端（Claude），独立 Shell 不支持贴图',
  nonImageFileHint: '终端仅支持粘贴文字或图片；文件请改用文件栏上传或在讲解栏附加',
  clipboardUnsupported: '此浏览器不支持读取剪贴板',
  clipboardEmpty: '剪贴板中没有文本或图片',
  clipboardContentUnsupported: '剪贴板内容不是终端可粘贴的文字或图片',
  clipboardDenied: '读取剪贴板被拒绝：请在浏览器提示中允许读取剪贴板',
});

const NON_TERMINAL_PANE_SELECTOR = '[data-role="explainer-root"], #explainer-panel, #files-pane, #preview-pane, #control-panel-pane, .cp-overlay, [aria-modal="true"]';

/** True when a paste event targets a non-terminal editable field, which owns its own paste. */
export function pasteBelongsToField(target, terminalTextareas = []) {
  return isEditableField(target, { ignore: terminalTextareas });
}

export function createPasteController({
  api,
  notify = () => {},
  sendPaste,
  pasteLocally,
  getTarget = () => 'main',
  getTerminalTextareas = () => [],
  resolvePasteOwner = null,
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

  async function sendImage(blob, channel = getTarget()) {
    if (!blob) return { ok: false };
    if (channel === 'sys') {
      notify(STRINGS.imageSysUnsupported);
      return { ok: false, reason: 'sys_unsupported' };
    }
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

  function claimEvent(event) {
    event?.preventDefault?.();
    event?.stopImmediatePropagation?.();
    event?.stopPropagation?.();
  }

  /** Capture-phase document paste handler: images upload, text goes to the terminal. */
  function handlePasteEvent(event) {
    if (event?.defaultPrevented) return false;
    const termAreas = getTerminalTextareas();
    if (pasteBelongsToField(event?.target, termAreas)) return false;
    if (typeof resolvePasteOwner === 'function') {
      const verdict = resolvePasteOwner(event);
      if (verdict?.owner !== 'terminal') return false;
    } else if (event?.target?.closest?.(NON_TERMINAL_PANE_SELECTOR)) {
      return false;
    }
    const payload = extractDataTransferPayload(event?.clipboardData);
    const channel = getTarget();
    if (payload.images.length) {
      claimEvent(event);
      void sendImage(payload.images[0], channel);
      return true;
    }
    if (payload.nonImageFiles.length || payload.hasUriOnly) {
      claimEvent(event);
      notify(STRINGS.nonImageFileHint);
      return true;
    }
    if (!payload.text) return false;
    claimEvent(event);
    pasteText(payload.text);
    return true;
  }

  /** Key-bar clipboard button: reads images before plain text; reports real status accurately. */
  async function pasteFromClipboard(clipboard = globalThis.navigator?.clipboard) {
    const channel = getTarget();
    const res = await readSystemClipboard(clipboard);
    if (res.images.length) {
      const sent = await sendImage(res.images[0], channel);
      return sent?.ok === true;
    }
    if (res.nonImageFiles.length || res.status === 'uri-only') {
      notify(STRINGS.nonImageFileHint);
      return false;
    }
    if (res.ok && res.text) {
      pending.set(channel, res.text);
      return sendPaste(channel, res.text);
    }
    if (res.status === 'unavailable') notify(STRINGS.clipboardUnsupported);
    else if (res.status === 'denied') notify(STRINGS.clipboardDenied);
    else if (res.status === 'unsupported') notify(STRINGS.clipboardContentUnsupported);
    else notify(STRINGS.clipboardEmpty);
    return false;
  }

  return { pasteText, onPasteLocal, sendImage, handlePasteEvent, pasteFromClipboard };
}
