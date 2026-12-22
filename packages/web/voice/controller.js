// Voice copilot controller: binds overlay, transport, audio capture/playback and wake lock to
// session.js::reduceVoiceIntent, keeping readback drafts, transcripts and generation fencing intact.
import { createAudioCapture } from './capture.js';
import { createVoiceConnection } from './connection.js';
import { createAudioEngine, createWakeLock } from './device.js';
import { createVoiceOverlay } from './overlay.js';
import { createPcmPlayer } from './playback.js';
import {
  VOICE_BACKENDS, VOICE_MODES, VOICE_WIRE, draftFromFrame, normalizeDraft, parseVoiceServerMessage,
  readServerEvent, readServerState, readTranscript, recentEventEntries, reduceVoiceIntent,
} from './session.js';
import { VOICE_STRINGS as S } from './strings.js';

const FOLLOWUP_TICK_MS = 200;
const DRAFT_TICK_MS = 250;

const isTextEntry = (el) => Boolean(el && (/^(INPUT|TEXTAREA|SELECT)$/.test(String(el.tagName || '').toUpperCase()) || el.isContentEditable === true));

/** Build the voice controller and its hidden overlay root; nothing connects until open(). */
export function createVoiceController({
  document: doc, window: win, url, socketFactory, AudioContextCtor, getUserMedia, storage, notify,
  onAuthExpired, onRequestClose, setTimer, clearTimer, setRepeat, clearRepeat, now,
}) {
  const readPref = (key, allowed, fallback) => { try { const v = storage?.getItem(key); if (v && allowed.includes(v)) return v; } catch {} return fallback; };
  const writePref = (key, value) => { try { storage?.setItem(key, value); } catch {} };

  let intent = {
    open: false, mode: readPref(VOICE_WIRE.modeKey, VOICE_MODES, 'standby'), backend: readPref(VOICE_WIRE.backendKey, VOICE_BACKENDS, 'auto'),
    muted: false, socketOpen: false, capturePhase: 'off', captureGen: 0, pttPressed: false, pttPointerId: null,
    followupPhase: 'idle', followupEndsAt: 0,
  };
  let activeBackend = '';
  let status = 'standby';
  let sessions = [];
  let draft = null;
  let draftTimer = null;
  let followupTimer = null;
  let guardTimer = null;
  let recentEventsHydrated = false;
  let lastTextSent = '';
  let lastTextSentAt = 0;
  const detachers = [];

  const isOpen = () => intent.open;
  const isHidden = () => Boolean(doc.hidden);
  const isSending = () => intent.capturePhase === 'sending';
  const followupLeftMs = () => intent.followupPhase === 'listening' ? Math.max(0, intent.followupEndsAt - now()) : 0;

  const overlay = createVoiceOverlay({
    document: doc, maxLogItems: VOICE_WIRE.maxLogItems,
    actions: {
      close: requestClose,
      reconnect: () => conn.reconnectNow(),
      sync: () => { if (!conn.send({ type: 'request_state' })) toast(S.notReady); },
      setMode, setBackend, toggleMute, micPointerDown, micPointerRelease, micClick, bargeIn, submitText: sendText,
      commitDraft: () => resolveDraft(true), cancelDraft: () => resolveDraft(false),
    },
  });
  const toast = typeof notify === 'function' ? notify : overlay.showError;
  const nav = win?.navigator ?? null;
  const engine = createAudioEngine({ AudioContextCtor, navigator: nav });
  const wake = createWakeLock({ navigator: nav, isOpen, isHidden, onChange: overlay.paintWake });
  const player = createPcmPlayer({ engine, onChange: paintDeck });
  const capture = createAudioCapture({
    engine, getUserMedia, AudioWorkletNodeCtor: win?.AudioWorkletNode ?? null, BlobCtor: win?.Blob ?? null, URLApi: win?.URL ?? null,
    isOpen, isSending: () => isSending() && !intent.muted, onChunk: sendPcm,
    onLevel: overlay.updateMeter, onTrackEnded: () => dispatch({ type: 'track_ended' }), onError: overlay.showError,
  });
  const conn = createVoiceConnection({
    url, socketFactory, isOpen, isHidden, onStateChange: paintConnection,
    onOpen: handleOpen, onText: handleServerText, onBinary: playPcm, onClosed: handleClosed,
    onConnectError: () => overlay.showError(S.socketFailed), setTimer, clearTimer, setRepeat, clearRepeat,
  });

  const paintHeader = () => overlay.paintHeader({ connState: conn.state, everOpened: conn.everOpened, open: intent.open, activeBackend, wakeHeld: wake.held });
  function paintDeck() {
    overlay.paintDeck({ status, playing: player.playing, micSending: isSending(), muted: intent.muted, mode: intent.mode, connState: conn.state, followupLeftMs: followupLeftMs() });
  }
  function paintConnection() { paintHeader(); paintDeck(); }
  const paintAll = () => { overlay.paintBar(intent.mode, intent.backend); overlay.paintSessions(sessions); overlay.paintDraft(draft, now()); paintConnection(); };
  const logEntry = (entry) => { overlay.log.append(entry); overlay.log.scrollToBottom(); };

  function sendPcm(buffer, peak) {
    overlay.updateMeter(peak);
    if (isSending() && !intent.muted) conn.sendRaw(buffer);
  }

  function playPcm(buffer) {
    if (!intent.open || !buffer || buffer.byteLength < 2) return;
    if (!capture.hasStream) engine.setSessionType('playback');
    player.schedule(buffer);
  }

  const clearGuard = () => { if (guardTimer !== null) { clearTimer(guardTimer); guardTimer = null; } };
  const clearFollowupTimers = () => { clearGuard(); if (followupTimer !== null) { clearRepeat(followupTimer); followupTimer = null; } };
  const clearAudioPlayback = () => { clearGuard(); player.clear(); };

  const effectRunners = {
    clear_error: overlay.clearError,
    mic_not_ready: () => toast(S.micNotReady),
    meter_zero: () => overlay.updateMeter(0),
    clear_playback: clearAudioPlayback,
    clear_followup: clearFollowupTimers,
    write_pref: ({ key, value }) => writePref(key, value),
    send: (ef) => conn.send(ef.frame),
    teardown: capture.teardown,
    dispose_capture: capture.dispose,
    invalidate_capture: ({ generation }) => capture.invalidate(generation),
    capture: ({ generation: gen }) => void capture.ensureCapture(gen).then((ok) => dispatch({ type: ok ? 'capture_ready' : 'capture_failed', generation: gen })),
    followup_guard: ({ delayMs, seconds }) => {
      clearFollowupTimers();
      guardTimer = setTimer(() => { guardTimer = null; dispatch({ type: 'followup_guard_elapsed', seconds, now: now() }); }, delayMs);
    },
    followup_tick: () => {
      if (followupTimer !== null) clearRepeat(followupTimer);
      followupTimer = setRepeat(() => {
        const left = followupLeftMs();
        if (!intent.open || intent.muted || left <= 0) dispatch({ type: 'followup_clear', stopIfActive: true });
        else overlay.paintFollowup(left);
      }, FOLLOWUP_TICK_MS);
    },
  };

  function dispatch(event) {
    const { next, effects } = reduceVoiceIntent(intent, event, conn.isOpenSocket);
    const barChanged = next.mode !== intent.mode || next.backend !== intent.backend;
    intent = next;
    for (const ef of effects) effectRunners[ef.type]?.(ef);
    if (barChanged) overlay.paintBar(intent.mode, intent.backend);
    paintConnection();
  }

  function applyDraft(source) {
    if (draftTimer !== null) { clearRepeat(draftTimer); draftTimer = null; }
    draft = normalizeDraft(source, now());
    overlay.paintDraft(draft, now());
    if (!draft || !(draft.expiresAt > now())) return;
    draftTimer = setRepeat(() => {
      const left = draft ? Math.ceil((draft.expiresAt - now()) / 1000) : 0;
      if (!draft || left <= 0) {
        clearRepeat(draftTimer); draftTimer = null;
        if (draft) overlay.setDraftTtl(S.draftExpired);
      } else overlay.setDraftTtl(S.draftTtl(left));
    }, DRAFT_TICK_MS);
  }

  function resolveDraft(commit) {
    if (!draft || (commit && (draft.tier2 || !draft.draft_id))) return;
    if (draft.draft_id && !conn.send({ type: commit ? 'commit_draft' : 'cancel_draft', draft_id: draft.draft_id })) {
      overlay.showError(commit ? S.commitNotSent : S.cancelNotSent);
      return;
    }
    const title = commit ? S.draftCommitted : (draft.tier2 ? S.draftDismissed : S.draftCancelled);
    logEntry({ role: 'event', title, text: S.draftHeading(draft.target, draft.action), ts: now() });
    applyDraft(null);
  }

  function handleOpen() {
    overlay.clearError();
    conn.send({ type: 'hello', client: 'web', mode: intent.mode, backend: intent.backend });
    conn.send({ type: 'request_state' });
    void wake.request();
    dispatch({ type: 'socket_open' });
  }

  function handleClosed({ authExpired }) {
    dispatch({ type: 'socket_closed' });
    if (!authExpired) return;
    status = 'error';
    overlay.showError(S.authExpired);
    onAuthExpired?.();
  }

  function applyServerState(msg) {
    const st = readServerState(msg);
    intent.mode = st.mode ?? intent.mode;
    intent.backend = st.backend ?? intent.backend;
    activeBackend = st.activeBackend ?? activeBackend;
    status = st.status ?? status;
    if (msg.type === 'state') {
      if (st.mode) writePref(VOICE_WIRE.modeKey, st.mode);
      if (st.backend) writePref(VOICE_WIRE.backendKey, st.backend);
      if (st.sessions) sessions = st.sessions;
      if ('draft' in st) applyDraft(st.draft);
      if (!recentEventsHydrated && st.recentEvents.length > 0 && overlay.log.size === 0) {
        recentEventsHydrated = true;
        for (const entry of recentEventEntries(st.recentEvents, now())) overlay.log.append(entry);
        overlay.log.scrollToBottom();
      }
      paintAll();
    } else {
      overlay.paintBar(intent.mode, intent.backend);
      if (status === 'error' && st.message) overlay.showError(st.message);
      if (status === 'thinking' || status === 'speaking') dispatch({ type: 'followup_clear' });
      else paintConnection();
    }
  }

  function handleTranscript(msg) {
    const t = readTranscript(msg);
    const ts = t.ts || now();
    const log = overlay.log;
    const entry = log.get(t.streamKey);
    if (t.isDelta) {
      if (!entry) {
        if (!t.piece && t.isFinal) return;
        log.append({ role: t.role, title: t.title, text: t.piece, streaming: !t.isFinal, ts, streamKey: t.isFinal ? '' : t.streamKey });
      } else log.setEntry(entry, { text: t.piece ? entry.text + t.piece : undefined, streaming: !t.isFinal });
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
    if (t.role === 'user' && t.isFinal && lastTextSent && t.piece === lastTextSent && now() - lastTextSentAt < 4000) {
      lastTextSent = ''; lastTextSentAt = 0; return;
    }
    const streaming = t.streaming && !t.isFinal;
    logEntry({ role: t.role, title: t.title, text: t.piece, streaming, ts, streamKey: streaming ? t.streamKey : '' });
  }

  function handleServerText(raw) {
    const { ok, message: msg } = parseVoiceServerMessage(raw);
    if (!ok) return;
    switch (msg.type) {
      case 'ping': conn.send({ type: 'pong', ts: now() / 1000 }); return;
      case 'state':
      case 'status': applyServerState(msg); return;
      case 'audio_start': player.serverSpeaking = true; engine.ensure(); status = 'speaking'; dispatch({ type: 'audio_start' }); return;
      case 'audio_end':
        player.serverSpeaking = false;
        dispatch({ type: 'audio_end', followupSeconds: msg.open_followup_s, remainingMs: player.remainingMs(), now: now() });
        return;
      case 'clear_audio': clearAudioPlayback(); return;
      case 'transcript': handleTranscript(msg); return;
      case 'draft': applyDraft(draftFromFrame(msg)); return;
      case 'event': {
        const ev = readServerEvent(msg, now());
        if (ev.warning) applyDraft(ev.warning);
        logEntry(ev.entry);
        if (ev.sessions) { sessions = ev.sessions; overlay.paintSessions(sessions); }
        else if (ev.requestState) conn.send({ type: 'request_state' });
        return;
      }
      case 'approval_dismissed': conn.send({ type: 'request_state' }); return;
      case 'action_result': {
        const res = msg.result && typeof msg.result === 'object' ? msg.result : msg;
        if (res.ok === false && res.error) overlay.showError(String(res.error));
        return;
      }
      case 'error': {
        const text = String(msg.message || msg.error || msg.detail || S.serviceErrorDefault);
        status = 'error'; overlay.showError(text);
        logEntry({ role: 'event', level: 'tier2', title: S.serviceErrorTitle, text, ts: now() });
        paintDeck();
        return;
      }
      default:
    }
  }

  function bargeIn() { dispatch({ type: 'barge_in' }); }
  function setMode(next) { dispatch({ type: 'set_mode', mode: next }); }
  function toggleMute() { dispatch({ type: 'toggle_mute' }); }
  function setBackend(backend) { dispatch({ type: 'set_backend', backend }); }
  function sendText(raw) {
    const text = String(raw || '').trim();
    if (!text) return false;
    if (!conn.isOpenSocket) { toast(S.textNotConnected); return false; }
    overlay.clearError();
    dispatch({ type: 'followup_clear', stopIfActive: false });
    if (!conn.send({ type: 'text', text })) return false;
    lastTextSent = text; lastTextSentAt = now();
    logEntry({ role: 'user', title: S.roleUserText, text, ts: now() });
    return true;
  }
  function micPointerDown(e, btn) {
    if (intent.mode !== 'ptt' || (e.button && e.button !== 0)) return;
    e.preventDefault?.();
    try { btn.setPointerCapture(e.pointerId); } catch {}
    dispatch({ type: 'ptt_down', pointerId: e.pointerId });
  }
  function micPointerRelease(e) { dispatch({ type: 'ptt_up', pointerId: e?.pointerId }); }
  function micClick(e) { if (intent.mode === 'ptt') { e?.preventDefault?.(); return; } dispatch({ type: 'mic_toggle' }); }

  /** Escape closes; Space is push-to-talk in ptt mode, barge-in while speaking, else a mic toggle. */
  function handleKey(e) {
    if (!intent.open || !e || e.isComposing) return false;
    if (e.key === 'Escape') { e.preventDefault?.(); requestClose(); return true; }
    if (isTextEntry(e.target) || String(e.target?.tagName || '').toUpperCase() === 'BUTTON') return false;
    if (e.code !== 'Space' || e.metaKey || e.ctrlKey || e.altKey) return false;
    e.preventDefault?.();
    if (e.type === 'keyup') { dispatch({ type: 'space_up' }); return true; }
    if (!e.repeat) dispatch({ type: 'space_down', playing: player.playing, status });
    return true;
  }

  function onVisibilityChange() {
    if (!intent.open) return;
    if (isHidden()) { void wake.release(); dispatch({ type: 'hidden' }); return; }
    void wake.request();
    if (engine.context?.state === 'suspended') engine.ensure();
    if (!conn.hasSocket) conn.reconnectNow();
  }

  const listen = (target, type, handler, options) => {
    if (!target?.addEventListener) return;
    target.addEventListener(type, handler, options);
    detachers.push(() => target.removeEventListener(type, handler, options));
  };

  function open() {
    if (intent.open) return true;
    intent.open = true;
    overlay.root.hidden = false;
    overlay.clearError();
    try { doc.activeElement?.blur?.(); } catch {}
    listen(doc, 'keydown', handleKey, true);
    listen(doc, 'keyup', handleKey, true);
    listen(doc, 'visibilitychange', onVisibilityChange);
    listen(win, 'pagehide', requestClose);
    engine.ensure(); void wake.request(); conn.connect(); paintAll();
    return true;
  }

  function close() {
    if (!intent.open) { overlay.root.hidden = true; return; }
    for (const off of detachers.splice(0)) off();
    applyDraft(null);
    dispatch({ type: 'close' });
    conn.disconnect(); engine.close();
    void wake.release();
    overlay.root.hidden = true;
  }

  function requestClose() { close(); onRequestClose?.(); }

  paintAll();
  return {
    root: overlay.root, elements: overlay.elements,
    get isOpen() { return isOpen(); },
    open, close,
  };
}
