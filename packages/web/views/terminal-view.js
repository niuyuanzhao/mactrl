import { createOsc52Clipboard, dumpScreen, parseOsc52 } from '../terminal/input.js';
import { createSizeFlipGuard, healSplitBase } from '../terminal/fit-guard.js';
import { DEFAULT_XTERM_OPTIONS, resolveXtermFontSize } from '../shared/render.js';

const osc52SequencePattern = /\x1b\]52;([^\x07\x1b]*)(?:\x07|\x1b\\)/g;
const osc52Intro = '\x1b]52;';
const osc52PendingLimit = 1536 * 1024;
const fallbackBufferLimit = 262144;

/**
 * Pull complete OSC 52 sequences out of a chunk. An unterminated trailing sequence is returned as
 * `carry` so the caller can prepend it to the next frame (sequences may be split across frames).
 */
function extractOsc52Sequences(chunk) {
  if (typeof chunk !== 'string' || !chunk.includes(osc52Intro)) {
    return { text: typeof chunk === 'string' ? chunk : '', payloads: [], carry: '' };
  }
  const payloads = [];
  let text = chunk.replace(osc52SequencePattern, (_match, payload) => {
    payloads.push(payload);
    return '';
  });
  let carry = '';
  const open = text.lastIndexOf(osc52Intro);
  if (open >= 0) {
    carry = text.slice(open);
    text = text.slice(0, open);
  }
  return { text, payloads, carry };
}

function sendViaSession(session, payload, explicitSender) {
  if (typeof explicitSender === 'function') return explicitSender(payload);
  if (typeof session?.sendInput === 'function') return session.sendInput(payload);
  if (typeof session?.send === 'function') return session.send(payload);
  return false;
}

function resizeViaSession(session, dims, explicitResizer) {
  if (typeof explicitResizer === 'function') return explicitResizer(dims);
  if (typeof session?.sendResize === 'function') return session.sendResize(dims.rows, dims.cols);
  if (typeof session?.resize === 'function') return session.resize(dims.rows, dims.cols);
  return false;
}

function createEl(doc, tag, className, text) {
  const el = doc.createElement(tag);
  if (className) el.className = className;
  if (text !== undefined) el.textContent = text;
  return el;
}

export function mountTerminalView({
  container,
  session,
  inputGuard = null,
  xtermFactory = null,
  clipboardWriter = null,
  osc52Clipboard = null,
  onSendInput = null,
  onSendResize = null,
  onLinkActivate = null,
  keyHandler = null,
  wheelHandler = null,
  transformInput = null,
  onOsc52Copy = null,
  linkAttacher = null,
  showToolbar = true,
  title = '终端',
  document: doc = container?.ownerDocument ?? globalThis.document ?? null,
} = {}) {
  if (!container || !doc || typeof doc.createElement !== 'function') {
    throw new TypeError('Expected a DOM container and document.');
  }
  if (!session || typeof session.connect !== 'function') {
    throw new TypeError('Expected a terminal session controller.');
  }

  const listeners = [];
  let disposed = false;
  let readMode = false;
  let fallbackBuffer = '';
  let xtermHandle = null;
  let resizeObserver = null;
  const clipboard = osc52Clipboard ?? createOsc52Clipboard({ document: doc, writeText: clipboardWriter });
  let osc52Carry = '';
  const flipGuard = createSizeFlipGuard();
  let linkHandle = null;
  let lastLinkError = null;
  let pendingWriteChunks = [];
  let writeFlushScheduled = false;
  let writeParsedDisposable = null;
  let healQueued = false;
  let healRafId = null;

  function listen(target, type, handler, options) {
    if (!target || typeof target.addEventListener !== 'function') return;
    target.addEventListener(type, handler, options);
    listeners.push(() => target.removeEventListener(type, handler, options));
  }

  function submitComposerText(raw) {
    if (typeof raw !== 'string' || !raw) return false;
    const payload = raw.endsWith('\r') || raw.endsWith('\n') ? raw : `${raw}\r`;
    sendViaSession(session, payload, onSendInput);
    return true;
  }

  const root = createEl(doc, 'div', 'ws-term-view');
  let toolbar = null;
  let statusEl = null;
  let reclaimBtn = null;
  let readModeBtn = null;

  if (showToolbar) {
    toolbar = createEl(doc, 'div', 'ws-term-toolbar');
    const titleEl = createEl(doc, 'span', 'ws-term-title', title);
    statusEl = createEl(doc, 'span', 'ws-status ctl-xs', 'Idle');
    statusEl.setAttribute('role', 'status');
    statusEl.setAttribute('aria-live', 'polite');

    reclaimBtn = createEl(doc, 'button', 'ws-btn ctl-xs', '⟳ 重连');
    reclaimBtn.setAttribute('type', 'button');
    reclaimBtn.setAttribute('data-action', 'reclaim');
    reclaimBtn.hidden = true;

    readModeBtn = createEl(doc, 'button', 'ws-btn ctl-xs', '阅读模式');
    readModeBtn.setAttribute('type', 'button');
    readModeBtn.setAttribute('data-action', 'read-mode');
    readModeBtn.setAttribute('aria-pressed', 'false');

    toolbar.appendChild(titleEl);
    toolbar.appendChild(statusEl);
    toolbar.appendChild(reclaimBtn);
    toolbar.appendChild(readModeBtn);
  }

  const stage = createEl(doc, 'div', 'ws-term-stage');
  const preOutput = createEl(doc, 'pre', 'ws-terminal-output');
  preOutput.setAttribute('data-role', 'fallback-output');
  const disconnectNotice = createEl(doc, 'div', 'ws-term-disconnect');
  disconnectNotice.setAttribute('data-role', 'disconnect-notice');
  disconnectNotice.setAttribute('role', 'status');
  disconnectNotice.setAttribute('aria-live', 'polite');
  disconnectNotice.hidden = true;
  const disconnectCard = createEl(doc, 'div', 'ws-term-disconnect-card');
  const disconnectTitle = createEl(doc, 'div', 'ws-term-disconnect-title');
  const disconnectDetail = createEl(doc, 'div', 'ws-term-disconnect-detail');
  disconnectCard.appendChild(disconnectTitle);
  disconnectCard.appendChild(disconnectDetail);
  disconnectNotice.appendChild(disconnectCard);

  const composerForm = createEl(doc, 'form', 'ws-term-composer');
  const composerInput = createEl(doc, 'textarea', 'ws-terminal-input');
  composerInput.setAttribute('rows', '1');
  composerInput.setAttribute('aria-label', `${title}输入`);
  composerInput.setAttribute('data-role', 'terminal-input');
  const sendBtn = createEl(doc, 'button', 'ws-btn ctl-sm', '发送');
  sendBtn.setAttribute('type', 'submit');
  composerForm.appendChild(composerInput);
  composerForm.appendChild(sendBtn);

  if (toolbar) root.appendChild(toolbar);
  root.appendChild(stage);
  root.appendChild(composerForm);
  container.appendChild(root);

  function fitTerminal({ resetGuard = false } = {}) {
    if (disposed || !xtermHandle || typeof xtermHandle.fit !== 'function') return;
    if (resetGuard) flipGuard.reset();
    const term = xtermHandle.term;
    const proposed = typeof xtermHandle.proposeDimensions === 'function' ? xtermHandle.proposeDimensions() : null;
    const cur = term ? `${term.rows}x${term.cols}` : null;
    const next = proposed && Number.isSafeInteger(proposed.rows) && Number.isSafeInteger(proposed.cols)
      ? `${proposed.rows}x${proposed.cols}` : cur;
    if (!(cur && next && next !== cur && flipGuard.shouldBlock(cur, next))) {
      try { xtermHandle.fit(); } catch {}
      healSplitBase(term, (rows, cols) => resizeViaSession(session, { rows, cols }, onSendResize));
    }
  }

  const win = doc?.defaultView ?? globalThis.window ?? null;
  if (typeof xtermFactory === 'function') {
    try {
      const mounted = xtermFactory({
        container: stage,
        onData: (data) => {
          if (disposed || typeof data !== 'string' || data.length === 0) return;
          const out = typeof transformInput === 'function' ? transformInput(data) : data;
          sendViaSession(session, out, onSendInput);
        },
        onResize: (dims) => {
          if (!disposed && dims && Number.isSafeInteger(dims.rows) && Number.isSafeInteger(dims.cols)) {
            resizeViaSession(session, dims, onSendResize);
          }
        },
        onLinkActivate: typeof onLinkActivate === 'function' ? onLinkActivate : undefined,
        customKeyEventHandler: typeof keyHandler === 'function' ? keyHandler : undefined,
        customWheelEventHandler: typeof wheelHandler === 'function' ? wheelHandler : undefined,
        oscHandlers: { 52: (data) => { handleOsc52(data); return true; } },
        options: {
          ...DEFAULT_XTERM_OPTIONS,
          fontSize: resolveXtermFontSize(win, DEFAULT_XTERM_OPTIONS.fontSize),
          theme: { ...DEFAULT_XTERM_OPTIONS.theme },
        },
      });
      if (mounted && typeof mounted.write === 'function') {
        xtermHandle = mounted;
        composerForm.hidden = true;
        fitTerminal();
        if (typeof mounted.term?.onWriteParsed === 'function') {
          try {
            writeParsedDisposable = mounted.term.onWriteParsed(() => scheduleHealSplitBase());
          } catch {
            writeParsedDisposable = null;
          }
        }
        if (typeof linkAttacher === 'function' && mounted.term) {
          try {
            linkHandle = linkAttacher(mounted.term, stage);
          } catch (err) {
            lastLinkError = err instanceof Error ? err.message : String(err);
          }
        }
        const ResizeObserverCtor = win?.ResizeObserver ?? globalThis.ResizeObserver ?? null;
        if (typeof ResizeObserverCtor === 'function') {
          try {
            resizeObserver = new ResizeObserverCtor(() => fitTerminal());
            resizeObserver.observe(stage);
          } catch {
            resizeObserver = null;
          }
        }
        listen(win, 'resize', () => fitTerminal({ resetGuard: true }));
      }
    } catch {
      xtermHandle = null;
    }
  }
  if (!xtermHandle) {
    composerForm.hidden = false;
    stage.appendChild(preOutput);
  }
  stage.appendChild(disconnectNotice);

  function getInputTextareas() {
    const out = [composerInput];
    const xtermTextarea = xtermHandle?.term?.textarea
      ?? (typeof stage.querySelector === 'function' ? stage.querySelector('.xterm-helper-textarea') : null);
    if (xtermTextarea && !out.includes(xtermTextarea)) out.push(xtermTextarea);
    return out;
  }

  function handleOsc52(payload) {
    const parsed = parseOsc52(payload);
    if (disposed || !parsed.ok) return parsed;
    if (onOsc52Copy?.(parsed.text) === true) return parsed;
    clipboard.copy(parsed.text);
    return parsed;
  }

  function scheduleHealSplitBase() {
    if (disposed || !xtermHandle?.term || healQueued) return;
    if (xtermHandle.term.modes?.synchronizedOutputMode === true) return;
    healQueued = true;
    const run = () => {
      healQueued = false;
      healRafId = null;
      if (disposed || !xtermHandle?.term) return;
      if (xtermHandle.term.modes?.synchronizedOutputMode === true) return;
      healSplitBase(
        xtermHandle.term,
        (rows, cols) => resizeViaSession(session, { rows, cols }, onSendResize),
      );
    };
    if (typeof win?.requestAnimationFrame === 'function') {
      healRafId = win.requestAnimationFrame(run);
    } else {
      queueMicrotask(run);
    }
  }

  function flushPendingWrites() {
    writeFlushScheduled = false;
    if (disposed || !xtermHandle || pendingWriteChunks.length === 0) {
      pendingWriteChunks = [];
      return;
    }
    const merged = pendingWriteChunks.length === 1 ? pendingWriteChunks[0] : pendingWriteChunks.join('');
    pendingWriteChunks = [];
    if (writeParsedDisposable) {
      xtermHandle.write(merged);
    } else {
      xtermHandle.write(merged, scheduleHealSplitBase);
    }
  }

  function writeOutput(chunk) {
    if (disposed || typeof chunk !== 'string') return;
    if (xtermHandle && typeof xtermHandle.term?.parser?.registerOscHandler === 'function') {
      if (!chunk) return;
      // xterm's own parser handles OSC 52 (registered above), including sequences split across frames.
      // Coalesce burst frames arriving in the same turn so WriteBuffer parses them as one atomic batch.
      pendingWriteChunks.push(chunk);
      if (!writeFlushScheduled) {
        writeFlushScheduled = true;
        queueMicrotask(flushPendingWrites);
      }
      return;
    }
    const joined = osc52Carry + chunk;
    const { text, payloads, carry } = extractOsc52Sequences(joined);
    osc52Carry = carry.length > osc52PendingLimit ? '' : carry;
    for (const payload of payloads) handleOsc52(payload);
    if (!text) return;
    if (xtermHandle) {
      xtermHandle.write(text);
      return;
    }
    fallbackBuffer += text;
    if (fallbackBuffer.length > fallbackBufferLimit) {
      fallbackBuffer = fallbackBuffer.slice(fallbackBuffer.length - fallbackBufferLimit);
    }
    preOutput.textContent = fallbackBuffer;
  }

  function paste(text) {
    if (disposed || !xtermHandle || typeof xtermHandle.paste !== 'function') return false;
    return xtermHandle.paste(text);
  }

  function focus() {
    if (disposed || readMode) return;
    xtermHandle?.focus?.();
  }

  function reset() {
    if (disposed) return;
    pendingWriteChunks = [];
    writeFlushScheduled = false;
    osc52Carry = '';
    fallbackBuffer = '';
    preOutput.textContent = '';
    try { xtermHandle?.term?.reset?.(); } catch {}
  }

  function size() {
    const term = xtermHandle?.term;
    return { cols: term?.cols ?? 80, rows: term?.rows ?? 24 };
  }

  function setReadMode(nextReadMode) {
    readMode = Boolean(nextReadMode);
    if (readModeBtn) {
      readModeBtn.setAttribute('aria-pressed', String(readMode));
      readModeBtn.classList?.toggle?.('is-active', readMode);
    }
    if (xtermHandle && typeof xtermHandle.setReadOnly === 'function') {
      xtermHandle.setReadOnly(readMode);
    }
    if (readMode) {
      composerInput.readOnly = true;
      composerInput.blur?.();
      inputGuard?.enterReadMode?.();
    } else {
      composerInput.readOnly = false;
      inputGuard?.leaveReadMode?.({ restoreWritable: true });
    }
    render();
    return readMode;
  }

  function render(state = session.state) {
    if (disposed) return;
    const current = state ?? session.state ?? {};
    const evicted = current.termEvicted === true;
    const authExpired = current.authExpired === true;
    const ptyDead = current.ptyDead === true;
    const isAlert = evicted || authExpired || ptyDead;
    const isActive = current.status === 'open' && !isAlert;
    if (statusEl) {
      statusEl.textContent = authExpired
        ? 'Auth Expired'
        : evicted
          ? 'Evicted'
          : ptyDead
            ? 'PTY Closed'
            : current.status === 'open'
              ? 'Connected'
              : current.status === 'connecting'
                ? 'Connecting'
                : 'Disconnected';
      statusEl.classList?.toggle?.('is-active', isActive);
      statusEl.classList?.toggle?.('is-alert', isAlert);
    }
    if (reclaimBtn) {
      reclaimBtn.hidden = !evicted;
      reclaimBtn.classList?.toggle?.('is-alert', evicted);
    }
    const showDisconnect = authExpired || evicted || ptyDead || current.status === 'closed';
    disconnectNotice.hidden = !showDisconnect;
    disconnectNotice.classList?.toggle?.('is-alert', authExpired);
    if (showDisconnect) {
      const label = title || '终端';
      if (authExpired) {
        disconnectTitle.textContent = '登录已失效 · 终端已断开';
        disconnectDetail.textContent = '请重新登录后继续使用';
      } else if (evicted) {
        disconnectTitle.textContent = `${label}已断开连接`;
        disconnectDetail.textContent = '已在其他窗口接管 · 请点击顶栏「重连」恢复';
      } else if (ptyDead) {
        const code = current.ptyExitCode !== null && current.ptyExitCode !== undefined
          ? `（code ${current.ptyExitCode}）`
          : '';
        disconnectTitle.textContent = `${label}已断开连接`;
        disconnectDetail.textContent = `进程已退出${code} · 请点击顶栏「重连」恢复`;
      } else {
        disconnectTitle.textContent = `${label}连接已断开`;
        disconnectDetail.textContent = '正在尝试自动重连…';
      }
    }
    sendBtn.disabled = readMode || evicted || authExpired || ptyDead;
  }

  function dumpText() {
    flushPendingWrites();
    if (xtermHandle) {
      if (typeof xtermHandle.dumpText === 'function') return xtermHandle.dumpText();
      if (xtermHandle.term) return dumpScreen(xtermHandle.term);
    }
    return fallbackBuffer;
  }

  if (reclaimBtn) {
    listen(reclaimBtn, 'click', () => {
      if (disposed) return;
      session.connect({ passive: false, explicitGesture: true });
      render();
    });
  }

  if (readModeBtn) {
    listen(readModeBtn, 'click', () => {
      if (disposed) return;
      setReadMode(!readMode);
    });
  }

  listen(composerForm, 'submit', (event) => {
    event?.preventDefault?.();
    if (disposed || readMode) return;
    const text = typeof composerInput.value === 'string' ? composerInput.value : '';
    if (submitComposerText(text)) {
      composerInput.value = '';
    }
  });

  listen(composerInput, 'keydown', (event) => {
    if (disposed || readMode) return;
    if (event?.key === 'Enter' && !event.shiftKey) {
      event.preventDefault?.();
      const text = typeof composerInput.value === 'string' ? composerInput.value : '';
      if (submitComposerText(text)) {
        composerInput.value = '';
      }
    }
  });

  render();

  function dispose() {
    if (disposed) return;
    disposed = true;
    pendingWriteChunks = [];
    writeFlushScheduled = false;
    healQueued = false;
    if (healRafId !== null && typeof win?.cancelAnimationFrame === 'function') {
      try { win.cancelAnimationFrame(healRafId); } catch {}
      healRafId = null;
    }
    try { writeParsedDisposable?.dispose?.(); } catch {}
    writeParsedDisposable = null;
    if (!osc52Clipboard) clipboard.dispose();
    if (resizeObserver) {
      try { resizeObserver.disconnect(); } catch {}
      resizeObserver = null;
    }
    for (const off of listeners.splice(0)) {
      try { off(); } catch {}
    }
    try { linkHandle?.dispose?.(); } catch {}
    linkHandle = null;
    try { xtermHandle?.dispose?.(); } catch {}
    xtermHandle = null;
    root.remove?.();
  }

  return {
    get disposed() { return disposed; },
    get readMode() { return readMode; },
    get usingXterm() { return xtermHandle !== null; },
    get lastClipboardError() { return clipboard.lastError; },
    get lastLinkError() { return lastLinkError; },
    root,
    elements: {
      toolbar,
      statusEl,
      reclaimBtn,
      readModeBtn,
      stage,
      disconnectNotice,
      preOutput,
      composerForm,
      composerInput,
      sendBtn,
    },
    render,
    fit: fitTerminal,
    getInputTextareas,
    writeOutput,
    handleOsc52,
    paste,
    focus,
    reset,
    size,
    rendererInfo: () => xtermHandle?.getRendererInfo?.() ?? null,
    get xterm() { return xtermHandle?.term ?? null; },
    setReadMode,
    dumpText,
    dispose,
  };
}
