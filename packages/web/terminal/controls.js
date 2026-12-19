// Composition of the terminal input layer for the workspace shell: the active target (main or the
// system shell), key remaps, sticky modifiers + key bar, wheel/touch scrolling, paste routing and
// visibility-driven reconnect. Sessions and views are injected; everything here is client-local
// except the paste image upload, which goes through the injected API client.

import { encodePaste, encodeSelectionRelease, encodeStdin } from './wire.js';
import { attachTerminalLifecycle } from './session.js';
import {
  attachTouchScroll,
  createModifierState,
  createSysTerminalKeyHandler,
  createTerminalKeyHandler,
  createWheelScroller,
  isApplePlatform,
  mountKeyBar,
} from './input-layer.js';
import { createPasteController } from './paste.js';
import { attachVisualViewport } from './fit-guard.js';
import { createTerminalSelection } from './selection.js';

export function createTerminalControls({
  document: doc,
  window: win,
  api,
  sessions,
  getView,
  isSysOpen = () => false,
  isReadMode = () => false,
  onToggleReadMode = null,
  onAskSelection = null,
  onOpenMath = null,
  notify = () => {},
  isDetachedSurface = false,
} = {}) {
  if (!sessions?.main || typeof getView !== 'function') throw new TypeError('Expected sessions and getView.');
  const offs = [];
  let activeTarget = 'main';
  let keyBar = null;

  const target = () => (activeTarget === 'sys' && isSysOpen() && sessions.sys ? 'sys' : 'main');
  const sendStdinTo = (channel, data) => sessions[channel]?.send?.(encodeStdin(data)) ?? false;
  const sendStdin = (data) => sendStdinTo(target(), data);

  const modifiers = createModifierState({ onChange: () => keyBar?.paintModifiers() });

  function focusTerminal() {
    if (isReadMode()) return;
    getView(target())?.focus?.();
  }

  const paste = createPasteController({
    api,
    notify,
    getTarget: target,
    sendPaste: (channel, text) => sessions[channel]?.send?.(encodePaste(text)) ?? false,
    pasteLocally: (channel, text) => getView(channel)?.paste?.(text),
    getTerminalTextareas: () => ['main', 'sys'].flatMap((ch) => getView(ch)?.getInputTextareas?.() ?? []),
  });

  const viewports = new Map();
  const selection = doc ? createTerminalSelection({
    document: doc,
    window: win,
    getTerminal: (ch) => getView(ch)?.xterm ?? null,
    getHost: (ch) => viewports.get(ch) ?? null,
    onAsk: onAskSelection,
    onMath: onOpenMath,
    onRestoreFocus: (ch) => {
      setTarget(ch);
      focusTerminal();
    },
    notify,
  }) : null;

  const scrollers = new Map();
  function cellAtFor(channel) {
    return (clientX, clientY) => {
      const host = viewports.get(channel);
      const screen = host?.querySelector?.('.xterm-screen') ?? host;
      const rect = screen?.getBoundingClientRect?.();
      const size = getView(channel)?.size?.();
      if (!rect || !(rect.width > 0) || !(rect.height > 0) || !size?.cols || !size?.rows) return null;
      const col = Math.max(0, Math.min(size.cols - 1, Math.floor(((clientX - rect.left) / rect.width) * size.cols)));
      const row = Math.max(0, Math.min(size.rows - 1, Math.floor(((clientY - rect.top) / rect.height) * size.rows)));
      return { col, row };
    };
  }
  function scrollerFor(channel) {
    if (!scrollers.has(channel)) {
      scrollers.set(channel, createWheelScroller({
        send: (seq) => sendStdinTo(channel, seq),
        cellAt: cellAtFor(channel),
        getSize: () => getView(channel)?.size?.() ?? { cols: 80, rows: 24 },
      }));
    }
    return scrollers.get(channel);
  }

  function keyHandlerFor(channel) {
    const isApple = isApplePlatform(win?.navigator);
    if (channel === 'sys') return createSysTerminalKeyHandler({ isApple });
    return createTerminalKeyHandler({
      sendStdin: (data) => sendStdinTo(channel, data),
      isApple,
    });
  }

  function wheelHandlerFor(channel) {
    return (event) => {
      if (selection?.isSelecting(channel)) selection.exit(channel);
      return scrollerFor(channel).wheel(event);
    };
  }

  function releaseSysSelection() {
    return sessions.sys?.send?.(encodeSelectionRelease()) ?? false;
  }

  function setTarget(channel, { collapsing = false } = {}) {
    const next = channel === 'sys' && isSysOpen() && sessions.sys ? 'sys' : 'main';
    if (next === 'main' && (activeTarget === 'sys' || collapsing)) releaseSysSelection();
    activeTarget = next;
    if (selection?.active && selection.target !== next) selection.exit();
  }

  function attachViewport(channel, el, focusRegion = el) {
    if (!el || typeof el.addEventListener !== 'function') return;
    viewports.set(channel, el);
    const markActive = () => setTarget(channel);
    focusRegion.addEventListener('pointerdown', markActive, true);
    focusRegion.addEventListener('focusin', markActive);
    offs.push(() => {
      focusRegion.removeEventListener('pointerdown', markActive, true);
      focusRegion.removeEventListener('focusin', markActive);
    });
    if (channel === 'sys') {
      const desktopPointer = win?.matchMedia?.('(hover: hover) and (pointer: fine)');
      const releaseDesktopSelection = () => {
        if (desktopPointer?.matches && target() === 'sys') releaseSysSelection();
      };
      const onPointerCancel = (event) => {
        if (event.pointerType === 'mouse' || event.pointerType === 'pen') releaseDesktopSelection();
      };
      let focusTimer = null;
      const onFocusOut = ({ relatedTarget: next }) => {
        if (focusTimer !== null) clearTimeout(focusTimer);
        focusTimer = null;
        if (next?.nodeType !== 1 || focusRegion.contains(next) || viewports.get('main')?.contains(next)) return;
        // Temporary clipboard controls and focus losses without a destination do not count.
        focusTimer = setTimeout(() => {
          focusTimer = null;
          if (next.isConnected && doc.activeElement === next) releaseDesktopSelection();
        }, 0);
      };
      win?.addEventListener?.('blur', releaseDesktopSelection);
      el.addEventListener('pointercancel', onPointerCancel, true);
      focusRegion.addEventListener('focusout', onFocusOut);
      offs.push(() => {
        if (focusTimer !== null) clearTimeout(focusTimer);
        win?.removeEventListener?.('blur', releaseDesktopSelection);
        el.removeEventListener('pointercancel', onPointerCancel, true);
        focusRegion.removeEventListener('focusout', onFocusOut);
      });
    }
    offs.push(attachTouchScroll(el, scrollerFor(channel), {
      onTap: focusTerminal,
      isSelecting: () => Boolean(selection?.isSelecting(channel)),
      onEnterSelect: selection ? (clientY) => selection.enter(clientY, channel) : null,
      onExtendSelect: selection ? (x, y) => selection.extendTo(x, y, channel) : null,
      onExitSelect: selection ? () => selection.exit(channel) : null,
    }));
  }

  function mountKeys(host) {
    if (!host || !doc || keyBar) return null;
    keyBar = mountKeyBar({
      container: host,
      document: doc,
      modifiers,
      sendStdin,
      focusTerminal,
      onToggleReadMode,
      onPasteClipboard: () => { void paste.pasteFromClipboard(win?.navigator?.clipboard); },
      onPasteImageFile: (file) => { void paste.sendImage(file); },
    });
    return keyBar;
  }

  if (!isDetachedSurface && doc && typeof doc.addEventListener === 'function') {
    const onPaste = (event) => paste.handlePasteEvent(event);
    doc.addEventListener('paste', onPaste, true);
    offs.push(() => doc.removeEventListener('paste', onPaste, true));
    offs.push(attachTerminalLifecycle({
      window: win,
      document: doc,
      sessions: [sessions.main, { resume: () => (isSysOpen() ? sessions.sys?.resume?.() : false) }],
    }));
    let fitTimer = null;
    offs.push(() => { if (fitTimer !== null) clearTimeout(fitTimer); });
    offs.push(attachVisualViewport({
      window: win,
      document: doc,
      onKeyboardToggle: () => {
        getView('main')?.fit?.({ resetGuard: true });
        if (isSysOpen()) getView('sys')?.fit?.({ resetGuard: true });
      },
      onViewportChange: () => {
        if (fitTimer !== null) clearTimeout(fitTimer);
        fitTimer = setTimeout(() => {
          fitTimer = null;
          getView('main')?.fit?.();
          if (isSysOpen()) getView('sys')?.fit?.();
        }, 120);
      },
    }));
  }

  return {
    modifiers,
    paste,
    selection,
    get target() { return target(); },
    setTarget,
    transformInput: (data) => modifiers.transformInput(data),
    keyHandlerFor,
    wheelHandlerFor,
    attachViewport,
    mountKeys,
    setReadMode(active) { keyBar?.setReadMode(active); },
    dispose() {
      for (const off of offs.splice(0)) {
        try { off(); } catch { /* Continue tearing down remaining listeners. */ }
      }
      selection?.dispose();
      for (const s of scrollers.values()) s.cancel();
      keyBar?.dispose();
      keyBar = null;
    },
  };
}
