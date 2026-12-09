// Voice copilot state machine (legacy overlay semantics): modes standby/handsfree/ptt, backends
// auto/realtime/fallback, mute, push-to-talk, barge-in, follow-up mic window after spoken replies,
// readback draft approval (commit/cancel; Tier 2 never approvable), sessions, transcript log.
// Opening connects /ws/voice, takes the WakeLock and prepares audio; closing tears all of it down
// (socket closed, mic released, AudioContext closed, WakeLock released, listeners detached).
import { createAudioCapture } from './capture.js';
import { createVoiceConnection } from './connection.js';
import { createAudioEngine, createWakeLock } from './device.js';
import { createVoiceOverlay } from './overlay.js';
import { createPcmPlayer } from './playback.js';
import {
  VOICE_BACKENDS, VOICE_MODES, VOICE_WIRE, draftFromFrame, normalizeDraft, parseVoiceServerMessage,
  readServerEvent, readServerState, readServerStatus, readTranscript, recentEventEntries,
} from './session.js';
import { VOICE_STRINGS as S } from './strings.js';

const FOLLOWUP_TICK_MS = 200;
const DRAFT_TICK_MS = 250;
const FOLLOWUP_GUARD_MAX_MS = 4000;

function isTextEntry(target) {
  if (!target) return false;
  const tag = String(target.tagName || '').toUpperCase();
  return tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT' || target.isContentEditable === true;
}

/**
 * Build the controller and its (hidden, detached) overlay root. Returns the public surface used by
 * mountVoice; nothing connects, records or holds a lock until open().
 */
export function createVoiceController({
  document: doc,
  window: win,
  url,
  socketFactory,
  AudioContextCtor,
  getUserMedia,
  storage,
  notify,
  onAuthExpired,
  onRequestClose,
  setTimer,
  clearTimer,
  setRepeat,
  clearRepeat,
  now,
}) {
  const readPref = (key, allowed, fallback) => {
    try {
      const value = storage?.getItem(key);
      if (value && allowed.includes(value)) return value;
    } catch {}
    return fallback;
  };
  const writePref = (key, value) => {
    try { storage?.setItem(key, value); } catch {}
  };

  let openState = false;
  let mode = readPref(VOICE_WIRE.modeKey, VOICE_MODES, 'standby');
  let backend = readPref(VOICE_WIRE.backendKey, VOICE_BACKENDS, 'auto');
  let activeBackend = '';
  let status = 'standby';
  let muted = false;
  let sessions = [];
  let draft = null;
  let draftTimer = null;
  let followupTimer = null;
  let followupEndsAt = 0;
  let followupActive = false;
  let micSending = false;
  let pttPressed = false;
  let pttPointerId = null;
  let guardTimer = null;
  let recentEventsHydrated = false;
  let lastTextSent = '';
  let lastTextSentAt = 0;
  const detachers = [];

  const overlay = createVoiceOverlay({
    document: doc,
    maxLogItems: VOICE_WIRE.maxLogItems,
    actions: {
      close: requestClose,
      reconnect: () => {
        if (conn.state !== 'auth_expired') conn.reconnectNow();
      },
      sync: () => {
        if (!conn.send({ type: 'request_state' })) toast(S.notReady);
      },
      setMode,
      setBackend,
      toggleMute,
      micPointerDown,
      micPointerRelease,
      micClick,
      bargeIn,
      submitText: sendText,
      commitDraft: () => resolveDraft(true),
      cancelDraft: () => resolveDraft(false),
    },
  });
  const toast = typeof notify === 'function' ? notify : (message) => overlay.showError(message);
  const nav = win?.navigator ?? null;
  const engine = createAudioEngine({ AudioContextCtor, navigator: nav });
  const wake = createWakeLock({
    navigator: nav, isOpen: () => openState, isHidden: () => Boolean(doc.hidden), onChange: (held) => overlay.paintWake(held),
  });
  const player = createPcmPlayer({ engine, onChange: () => paintDeck() });
  const capture = createAudioCapture({
    engine,
    getUserMedia,
    AudioWorkletNodeCtor: win?.AudioWorkletNode ?? null,
    BlobCtor: win?.Blob ?? null,
    URLApi: win?.URL ?? null,
    isOpen: () => openState,
    isSending: () => micSending && !muted,
    onChunk: sendPcm,
    onLevel: (peak) => overlay.updateMeter(peak),
    onTrackEnded: () => {
      const wasSending = micSending;
      teardownCapture();
      if (wasSending) conn.send({ type: 'mic_stop' });
      paintDeck();
    },
    onError: (text) => overlay.showError(text),
  });
  const conn = createVoiceConnection({
    url,
    socketFactory,
    isOpen: () => openState,
    isHidden: () => Boolean(doc.hidden),
    onStateChange: () => {
      paintHeader();
      paintDeck();
    },
    onOpen: handleOpen,
    onText: handleServerText,
    onBinary: playPcm,
    onClosed: handleClosed,
    onConnectError: () => overlay.showError(S.socketFailed),
    setTimer,
    clearTimer,
    setRepeat,
    clearRepeat,
  });

  // ── painting ──────────────────────────────────────────────────────────
  const followupLeftMs = () => (followupActive && followupEndsAt > now() ? followupEndsAt - now() : 0);

  function paintHeader() {
    overlay.paintHeader({
      connState: conn.state, everOpened: conn.everOpened, open: openState, activeBackend, wakeHeld: wake.held,
    });
  }

  function paintDeck() {
    overlay.paintDeck({
      status, playing: player.playing, micSending, muted, mode, connState: conn.state, followupLeftMs: followupLeftMs(),
    });
  }

  function paintAll() {
    paintHeader();
    overlay.paintBar(mode, backend);
    overlay.paintSessions(sessions);
    overlay.paintDraft(draft, now());
    paintDeck();
  }

  function logEntry(entry) {
    overlay.log.append(entry);
    overlay.log.scrollToBottom();
  }

  // ── audio ─────────────────────────────────────────────────────────────
  function sendPcm(buffer, peak) {
    overlay.updateMeter(peak);
    if (!micSending || muted) return;
    conn.sendRaw(buffer);
  }

  function playPcm(buffer) {
    if (!openState || !buffer || buffer.byteLength < 2) return;
    if (!capture.hasStream) engine.setSessionType('playback');
    player.schedule(buffer);
  }

  function clearAudioPlayback() {
    if (guardTimer !== null) {
      clearTimer(guardTimer);
      guardTimer = null;
    }
    player.clear();
  }

  function teardownCapture() {
    micSending = false;
    overlay.updateMeter(0);
    capture.teardown();
  }

  async function startMic() {
    if (!openState || muted) return false;
    overlay.clearError();
    if (!conn.isOpenSocket) {
      toast(S.micNotReady);
      return false;
    }
    if (micSending) return true;
    const ok = await capture.ensure();
    if (!ok || !openState || muted || !conn.isOpenSocket) return false;
    micSending = true;
    conn.send({ type: 'mic_start' });
    paintDeck();
    return true;
  }

  function stopMic(sendStopFrame = true) {
    const wasSending = micSending;
    micSending = false;
    pttPressed = false;
    pttPointerId = null;
    overlay.updateMeter(0);
    if (wasSending && sendStopFrame) conn.send({ type: 'mic_stop' });
    paintDeck();
  }

  // ── follow-up window: the mic reopens briefly after a spoken reply ─────
  function clearFollowup(stopIfActive) {
    if (followupTimer !== null) {
      clearRepeat(followupTimer);
      followupTimer = null;
    }
    const wasActive = followupActive;
    followupActive = false;
    followupEndsAt = 0;
    if (stopIfActive && wasActive && mode !== 'handsfree' && !pttPressed) stopMic(true);
    paintDeck();
  }

  function startFollowup(seconds) {
    clearFollowup(false);
    const dur = Number(seconds);
    if (!openState || muted || !Number.isFinite(dur) || dur <= 0) return;
    followupEndsAt = now() + Math.round(dur * 1000);
    followupActive = true;
    void startMic();
    paintDeck();
    followupTimer = setRepeat(() => {
      if (!openState || muted || followupEndsAt - now() <= 0) {
        clearFollowup(true);
        return;
      }
      overlay.paintFollowup(followupLeftMs());
    }, FOLLOWUP_TICK_MS);
  }

  // ── drafts ────────────────────────────────────────────────────────────
  function applyDraft(source) {
    if (draftTimer !== null) {
      clearRepeat(draftTimer);
      draftTimer = null;
    }
    draft = normalizeDraft(source, now());
    overlay.paintDraft(draft, now());
    if (!draft || !(draft.expiresAt > now())) return;
    draftTimer = setRepeat(() => {
      const left = draft ? Math.ceil((draft.expiresAt - now()) / 1000) : 0;
      if (!draft || left <= 0) {
        clearRepeat(draftTimer);
        draftTimer = null;
        if (draft) overlay.setDraftTtl(S.draftExpired);
        return;
      }
      overlay.setDraftTtl(S.draftTtl(left));
    }, DRAFT_TICK_MS);
  }

  /**
   * Commit or cancel the readback card over /ws/voice. Safety gate: a Tier 2 draft can never be
   * committed from the voice overlay, only dismissed. A send failure keeps the card and says so.
   */
  function resolveDraft(commit) {
    if (!draft || (commit && (draft.tier2 || !draft.draft_id))) return;
    if (draft.draft_id && !conn.send({ type: commit ? 'commit_draft' : 'cancel_draft', draft_id: draft.draft_id })) {
      overlay.showError(commit ? S.commitNotSent : S.cancelNotSent);
      return;
    }
    const title = commit ? S.draftCommitted : (draft.tier2 ? S.draftDismissed : S.draftCancelled);
    overlay.log.append({ role: 'event', title, text: S.draftHeading(draft.target, draft.action), ts: now() });
    applyDraft(null);
    overlay.log.scrollToBottom();
  }

  // ── server frames ─────────────────────────────────────────────────────
  function handleOpen() {
    overlay.clearError();
    conn.send({ type: 'hello', client: 'web', mode, backend });
    conn.send({ type: 'request_state' });
    void wake.request();
    if (mode === 'handsfree' && !muted) void startMic();
    paintHeader();
    paintDeck();
  }

  function handleClosed({ authExpired }) {
    stopMic(false);
    clearFollowup(false);
    clearAudioPlayback();
    if (!authExpired) return;
    status = 'error';
    overlay.showError(S.authExpired);
    onAuthExpired?.();
  }

  function applyState(msg) {
    const st = readServerState(msg);
    if (st.mode) {
      mode = st.mode;
      writePref(VOICE_WIRE.modeKey, mode);
    }
    if (st.backend) {
      backend = st.backend;
      writePref(VOICE_WIRE.backendKey, backend);
    }
    if (st.activeBackend !== undefined) activeBackend = st.activeBackend;
    if (st.status !== undefined) status = st.status;
    if (st.sessions) sessions = st.sessions;
    if ('draft' in st) applyDraft(st.draft);
    if (!recentEventsHydrated && st.recentEvents.length > 0 && overlay.log.size === 0) {
      recentEventsHydrated = true;
      for (const entry of recentEventEntries(st.recentEvents, now())) overlay.log.append(entry);
      overlay.log.scrollToBottom();
    }
    paintAll();
  }

  function applyStatus(msg) {
    const st = readServerStatus(msg);
    if (st.status) status = st.status;
    if (st.mode) mode = st.mode;
    if (st.backend) backend = st.backend;
    if (st.activeBackend !== undefined) activeBackend = st.activeBackend;
    if (status === 'thinking' || status === 'speaking') clearFollowup(false);
    if (status === 'error' && st.message) overlay.showError(st.message);
    paintHeader();
    overlay.paintBar(mode, backend);
    paintDeck();
  }

  function handleAudioEnd(msg) {
    player.serverSpeaking = false;
    const followupS = Number(msg.open_followup_s || 0);
    if (followupS > 0 && !muted) {
      // Let buffered speech finish first so the follow-up mic does not record its own tail.
      const remain = Math.min(FOLLOWUP_GUARD_MAX_MS, Math.max(0, player.remainingMs()));
      if (guardTimer !== null) clearTimer(guardTimer);
      guardTimer = null;
      if (remain > 40) {
        guardTimer = setTimer(() => {
          guardTimer = null;
          if (openState && !muted) startFollowup(followupS);
        }, remain);
      } else {
        startFollowup(followupS);
      }
    }
    paintDeck();
  }

  function handleTranscript(msg) {
    const t = readTranscript(msg);
    const ts = t.ts || now();
    const log = overlay.log;
    const entry = log.get(t.streamKey);
    if (t.isDelta) {
      if (!entry) {
        if (!t.piece && t.isFinal) return;
        log.append({
          role: t.role, title: t.title, text: t.piece, streaming: !t.isFinal, ts, streamKey: t.isFinal ? '' : t.streamKey,
        });
      } else {
        log.setEntry(entry, { text: t.piece ? entry.text + t.piece : undefined, streaming: !t.isFinal });
      }
      if (t.isFinal) log.forget(t.streamKey);
      log.scrollToBottom();
      return;
    }
    if (entry) {
      const streaming = !t.isFinal && t.streaming;
      log.setEntry(entry, { text: t.piece || undefined, streaming });
      if (!streaming) log.forget(t.streamKey);
      log.scrollToBottom();
      return;
    }
    if (!t.piece) return;
    // The server echoes a typed `text` turn as a final user transcript; the local copy is already shown.
    if (t.role === 'user' && t.isFinal && lastTextSent && t.piece === lastTextSent && now() - lastTextSentAt < 4000) {
      lastTextSent = '';
      lastTextSentAt = 0;
      return;
    }
    const streaming = t.streaming && !t.isFinal;
    logEntry({ role: t.role, title: t.title, text: t.piece, streaming, ts, streamKey: streaming ? t.streamKey : '' });
  }

  function handleEvent(msg) {
    const ev = readServerEvent(msg, now());
    if (ev.warning) applyDraft(ev.warning);
    logEntry(ev.entry);
    if (ev.sessions) {
      sessions = ev.sessions;
      overlay.paintSessions(sessions);
    } else if (ev.requestState) {
      conn.send({ type: 'request_state' });
    }
  }

  function handleError(msg) {
    const text = String(msg.message || msg.error || msg.detail || S.serviceErrorDefault);
    status = 'error';
    overlay.showError(text);
    logEntry({ role: 'event', level: 'tier2', title: S.serviceErrorTitle, text, ts: now() });
    paintDeck();
  }

  function handleServerText(raw) {
    const { ok, message: msg } = parseVoiceServerMessage(raw);
    if (!ok) return;
    switch (msg.type) {
      case 'ping':
        conn.send({ type: 'pong', ts: now() / 1000 });
        return;
      case 'state':
        applyState(msg);
        return;
      case 'status':
        applyStatus(msg);
        return;
      case 'audio_start':
        player.serverSpeaking = true;
        clearFollowup(false);
        engine.ensure();
        status = 'speaking';
        paintDeck();
        return;
      case 'audio_end':
        handleAudioEnd(msg);
        return;
      case 'clear_audio':
        clearAudioPlayback();
        return;
      case 'transcript':
        handleTranscript(msg);
        return;
      case 'draft':
        applyDraft(draftFromFrame(msg));
        return;
      case 'event':
        handleEvent(msg);
        return;
      case 'approval_dismissed':
        conn.send({ type: 'request_state' });
        return;
      case 'action_result': {
        const res = msg.result && typeof msg.result === 'object' ? msg.result : msg;
        if (res.ok === false && res.error) overlay.showError(String(res.error));
        return;
      }
      case 'error':
        handleError(msg);
        return;
      default:
    }
  }

  // ── user actions ──────────────────────────────────────────────────────
  function bargeIn() {
    clearAudioPlayback();
    clearFollowup(false);
    conn.send({ type: 'barge_in' });
    if (!muted && conn.isOpenSocket && (mode === 'handsfree' || mode === 'standby')) void startMic();
    paintDeck();
  }

  function setMode(next) {
    if (!VOICE_MODES.includes(next) || mode === next) return;
    mode = next;
    writePref(VOICE_WIRE.modeKey, mode);
    clearFollowup(false);
    conn.send({ type: 'set_mode', mode, backend });
    if (mode === 'handsfree') {
      if (!muted && conn.isOpenSocket) void startMic();
    } else if (mode === 'ptt') {
      if (!pttPressed && micSending) stopMic(true);
    } else if (micSending) {
      stopMic(true);
    }
    overlay.paintBar(mode, backend);
    paintDeck();
  }

  function setBackend(next) {
    if (!VOICE_BACKENDS.includes(next) || backend === next) return;
    backend = next;
    writePref(VOICE_WIRE.backendKey, backend);
    conn.send({ type: 'set_mode', mode, backend });
    overlay.paintBar(mode, backend);
    paintHeader();
  }

  function toggleMute() {
    muted = !muted;
    if (muted) {
      clearFollowup(false);
      stopMic(true);
    } else if (mode === 'handsfree' && conn.isOpenSocket) {
      void startMic();
    }
    paintHeader();
    paintDeck();
  }

  function sendText(raw) {
    const text = String(raw || '').trim();
    if (!text) return false;
    if (!conn.isOpenSocket) {
      toast(S.textNotConnected);
      return false;
    }
    overlay.clearError();
    clearFollowup(false);
    if (!conn.send({ type: 'text', text })) return false;
    lastTextSent = text;
    lastTextSentAt = now();
    logEntry({ role: 'user', title: S.roleUserText, text, ts: now() });
    return true;
  }

  function unmuteForGesture() {
    if (!muted) return;
    muted = false;
    paintHeader();
  }

  // Push-to-talk on the mic button: hold to talk in ptt mode, click toggles in the other modes.
  function micPointerDown(e, btn) {
    if (mode !== 'ptt' || (e.button && e.button !== 0)) return;
    e.preventDefault?.();
    unmuteForGesture();
    pttPressed = true;
    pttPointerId = e.pointerId;
    try { btn.setPointerCapture(e.pointerId); } catch {}
    clearFollowup(false);
    void startMic();
  }

  function micPointerRelease(e) {
    if (mode !== 'ptt' || !pttPressed) return;
    if (pttPointerId !== null && e && e.pointerId !== undefined && e.pointerId !== pttPointerId) return;
    pttPressed = false;
    pttPointerId = null;
    stopMic(true);
  }

  function micClick(e) {
    if (mode === 'ptt') {
      e?.preventDefault?.();
      return;
    }
    unmuteForGesture();
    clearFollowup(false);
    if (micSending) stopMic(true);
    else void startMic();
  }

  /** Escape closes; Space is push-to-talk in ptt mode, barge-in while speaking, else a mic toggle. */
  function handleKey(e) {
    if (!openState || !e || e.isComposing) return false;
    if (e.key === 'Escape') {
      e.preventDefault?.();
      requestClose();
      return true;
    }
    if (isTextEntry(e.target)) return false;
    // A focused button activates natively on Space; handling it here would press it twice.
    if (e.target && String(e.target.tagName || '').toUpperCase() === 'BUTTON') return false;
    if (e.code !== 'Space' || e.metaKey || e.ctrlKey || e.altKey) return false;
    e.preventDefault?.();
    if (e.type === 'keyup') {
      if (mode === 'ptt' && pttPressed) {
        pttPressed = false;
        stopMic(true);
      }
      return true;
    }
    if (e.repeat) return true;
    if (player.playing || status === 'thinking') {
      bargeIn();
    } else if (mode === 'ptt') {
      if (!pttPressed) {
        pttPressed = true;
        muted = false;
        clearFollowup(false);
        void startMic();
      }
    } else if (micSending) {
      stopMic(true);
    } else {
      muted = false;
      void startMic();
    }
    return true;
  }

  function onVisibilityChange() {
    if (!openState) return;
    if (doc.hidden) {
      // Background capture is unreliable and must not run: drop the lock and the mic, never reconnect.
      void wake.release();
      clearFollowup(false);
      stopMic(true);
      teardownCapture();
      return;
    }
    void wake.request();
    const ctx = engine.context;
    if (ctx && ctx.state === 'suspended') {
      try { ctx.resume().catch(() => {}); } catch {}
    }
    if (!conn.hasSocket && conn.state !== 'auth_expired') conn.reconnectNow();
  }

  function listen(target, type, handler, options) {
    if (!target || typeof target.addEventListener !== 'function') return;
    target.addEventListener(type, handler, options);
    detachers.push(() => target.removeEventListener(type, handler, options));
  }

  // ── lifecycle ─────────────────────────────────────────────────────────
  function open() {
    if (openState) return true;
    openState = true;
    overlay.root.hidden = false;
    overlay.clearError();
    // Keystrokes typed while the overlay is open must not reach the terminal's hidden input.
    try {
      const active = doc.activeElement;
      if (active && typeof active.blur === 'function') active.blur();
    } catch {}
    listen(doc, 'keydown', handleKey, true);
    listen(doc, 'keyup', handleKey, true);
    listen(doc, 'visibilitychange', onVisibilityChange);
    listen(win, 'pagehide', () => requestClose());
    engine.ensure();
    void wake.request();
    conn.connect();
    paintAll();
    return true;
  }

  function close() {
    if (!openState) {
      overlay.root.hidden = true;
      return;
    }
    openState = false;
    for (const off of detachers.splice(0)) off();
    clearFollowup(false);
    applyDraft(null);
    conn.disconnect();
    clearAudioPlayback();
    teardownCapture();
    capture.dispose();
    engine.close();
    engine.setSessionType('auto');
    void wake.release();
    overlay.root.hidden = true;
  }

  function requestClose() {
    close();
    onRequestClose?.();
  }

  paintAll();

  return {
    root: overlay.root,
    elements: overlay.elements,
    get isOpen() { return openState; },
    get connectionState() { return conn.state; },
    get mode() { return mode; },
    get backend() { return backend; },
    get muted() { return muted; },
    get micSending() { return micSending; },
    get draft() { return draft; },
    open,
    close,
    handleKey,
    bargeIn,
    setMode,
    setBackend,
    sendText,
  };
}
