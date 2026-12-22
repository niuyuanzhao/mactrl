// /ws/voice protocol model: wire constants and pure decoders that turn legacy server frames into
// overlay state. Client frames: hello, set_mode, request_state, ping, pong, barge_in, mic_start,
// mic_stop, text, commit_draft, cancel_draft plus binary PCM. Server frames: state, status, event,
// draft, approval_dismissed, transcript, audio_start, audio_end, clear_audio, action_result,
// error, ping, pong plus binary PCM. Binary audio in both directions is headerless 24 kHz mono
// signed 16-bit little-endian PCM. No DOM, network or timer access.
import { VOICE_STRINGS as S } from './strings.js';

export const VOICE_WIRE = Object.freeze({
  sampleRate: 24000,
  chunkSamples: 960, // 40 ms at 24 kHz
  pingIntervalMs: 25000,
  reconnectMinMs: 1000,
  reconnectMaxMs: 15000,
  maxLogItems: 120,
  modeKey: 'ws_voice_mode_v1',
  backendKey: 'ws_voice_backend_v1',
});

export const VOICE_MODES = Object.freeze(['standby', 'handsfree', 'ptt']);
export const VOICE_BACKENDS = Object.freeze(['auto', 'realtime', 'fallback']);

const isObject = (value) => Boolean(value) && typeof value === 'object' && !Array.isArray(value);

/** Decode one server text frame; any JSON object is a message (unknown types are ignored later). */
export function parseVoiceServerMessage(raw) {
  if (typeof raw !== 'string') return { ok: false, message: null, reason: 'invalid-json' };
  let value;
  try {
    value = JSON.parse(raw);
  } catch {
    return { ok: false, message: null, reason: 'invalid-json' };
  }
  if (!isObject(value)) return { ok: false, message: null, reason: 'invalid-message' };
  return { ok: true, message: value, reason: null };
}

/** Tier 2 (high risk) marker on an event, draft, session or approval: never voice-approvable. */
export function isTier2Event(obj) {
  if (!isObject(obj)) return false;
  const tier = obj.tier !== undefined ? obj.tier : obj.risk_tier;
  const tierNum = parseInt(String(tier).replace(/\D+/g, ''), 10);
  if (Number.isFinite(tierNum) && tierNum >= 2) return true;
  if (/high|danger|critical/i.test(String(obj.risk || obj.severity || ''))) return true;
  const kind = String(obj.kind || '').toLowerCase();
  if (kind === 'permission_tier2' || kind === 'subagent_permission_terminal_only') return true;
  return obj.high_risk === true || obj.allow_voice_approve === false || obj.approvable === false;
}

export function formatActionKind(raw) {
  const key = String(raw || '').trim();
  return (Object.hasOwn(S.actionKinds, key) ? S.actionKinds[key] : '') || key || S.actionDefault;
}

/** Session chip class and label from a state-snapshot session row. */
export function classifySessionState(s) {
  const L = S.sessionStates;
  const apprs = isObject(s) && Array.isArray(s.pending_approvals) ? s.pending_approvals : [];
  const pendingTool = String((s && s.pending_tool) || '');
  const raw = String((s && (s.state || s.status || s.phase)) || '').toLowerCase();
  if (isTier2Event(s) || apprs.some((a) => isTier2Event(a)) || raw.includes('danger') || raw.includes('tier2')) {
    return { cls: 'st-danger', label: L.danger };
  }
  if (apprs.some((a) => a && a.tool_name === 'AskUserQuestion') || pendingTool === 'AskUserQuestion') {
    return { cls: 'st-question', label: L.question };
  }
  if (raw.includes('approv') || raw.includes('confirm') || raw.includes('permission') || apprs.length > 0) {
    return { cls: 'st-approval', label: L.approval };
  }
  if (raw === 'blocked') return { cls: 'st-approval', label: pendingTool ? L.blockedOn(pendingTool) : L.blocked };
  if (raw.includes('question') || raw.includes('ask') || raw.includes('input')) {
    return { cls: 'st-question', label: L.question };
  }
  if (raw.includes('busy') || raw.includes('run') || raw.includes('work') || raw.includes('think')) {
    return { cls: 'st-busy', label: L.busy };
  }
  if (raw.includes('idle') || raw.includes('ready') || raw.includes('wait')) return { cls: 'st-idle', label: L.idle };
  return { cls: '', label: raw || L.online };
}

/** Readback draft from a `draft` frame: only a pending draft is confirmable, anything else clears. */
export function draftFromFrame(msg) {
  const d0 = isObject(msg.draft) ? msg.draft : null;
  const st = String((d0 && d0.status) || msg.status || '').toLowerCase();
  if (msg.cleared === true || msg.hidden === true || msg.active === false || msg.visible === false ||
      msg.action === 'clear' || msg.draft === null || (st !== '' && st !== 'pending')) return null;
  const d = d0 || msg;
  if (!d.draft_id && !d.id && !d.readback_text && !d.readback && !d.text && !d.summary) return null;
  return d;
}

function draftExpiresAt(d, now) {
  if (typeof d.expires_at === 'number' && d.expires_at > 0) {
    return d.expires_at > 1e12 ? d.expires_at : d.expires_at * 1000;
  }
  for (const key of ['ttl_remaining_s', 'ttl_s', 'timeout_s', 'countdown_s']) {
    if (typeof d[key] === 'number' && d[key] > 0) return now + Math.round(d[key] * 1000);
  }
  return 0;
}

/** Normalize any server draft shape into the readback card model (null clears the card). */
export function normalizeDraft(d, now) {
  if (!isObject(d)) return null;
  return {
    draft_id: String(d.draft_id || d.id || ''),
    target: String(d.target || d.session_name || d.session || d.window || S.draftTargetDefault),
    action: formatActionKind(d.action_kind || d.action || d.action_type || d.kind),
    text: String(d.readback_text || d.readback || d.text || d.command || d.summary || ''),
    tier2: isTier2Event(d),
    expiresAt: draftExpiresAt(d, now),
    note: String(d.warning || d.note || ''),
  };
}

/** Decode a `state` snapshot or `status` update. An absent draft is unchanged; null clears it. */
export function readServerState(msg) {
  const snapshot = msg.type === 'state';
  const payload = snapshot && isObject(msg.state) ? msg.state : msg;
  const out = {};
  if (VOICE_MODES.includes(payload.mode)) out.mode = payload.mode;
  if (VOICE_BACKENDS.includes(payload.backend)) out.backend = payload.backend;
  if (typeof payload.active_backend === 'string') out.activeBackend = payload.active_backend;
  const status = snapshot ? payload.status : (msg.status || msg.state || msg.value);
  if (typeof status === 'string' && (snapshot || status)) out.status = status;
  if (snapshot) {
    if (out.activeBackend === undefined && typeof payload.provider === 'string') out.activeBackend = payload.provider;
    if (Array.isArray(payload.sessions)) out.sessions = payload.sessions;
    else if (Array.isArray(msg.sessions)) out.sessions = msg.sessions;
    if ('active_draft' in payload) out.draft = payload.active_draft;
    else if ('draft' in payload) out.draft = payload.draft;
    else if ('draft' in msg) out.draft = msg.draft;
    out.recentEvents = Array.isArray(payload.recent_events) ? payload.recent_events : [];
  } else {
    if (out.activeBackend === undefined && typeof msg.realtime_active === 'boolean') {
      out.activeBackend = msg.realtime_active ? S.realtimeActive : S.fallbackActive;
    }
    out.message = String(msg.message || msg.detail || '');
  }
  return out;
}

/** Decode a `transcript` frame into a stream update keyed by role and item id. */
export function readTranscript(msg) {
  const role = (msg.role === 'user' || msg.speaker === 'user') ? 'user' : 'assistant';
  const itemId = msg.id || msg.item_id || msg.turn_id || '';
  return {
    role,
    title: role === 'user' ? S.roleUser : S.roleAssistant,
    isDelta: msg.delta === true || msg.is_delta === true || typeof msg.delta === 'string',
    piece: typeof msg.delta === 'string' ? msg.delta : (typeof msg.text === 'string' ? msg.text : ''),
    isFinal: msg.final === true || msg.done === true || msg.is_final === true,
    streaming: Boolean(msg.streaming),
    streamKey: itemId ? `${role}:${itemId}` : `${role}:__live__`,
    ts: msg.ts || 0,
  };
}

const PROMPTING_KINDS = new Set(['permission_tier1', 'permission_tier2', 'ask_user_question', 'stop', 'stop_failure']);

/**
 * Decode an `event` frame: the log entry, an optional Tier 2 warning card (never approvable),
 * a fresh sessions list, or whether the client should re-request state.
 */
export function readServerEvent(msg, now) {
  const ev = isObject(msg.event) ? msg.event : msg;
  const tier2 = isTier2Event(ev);
  const level = tier2 ? 'tier2'
    : (ev.level === 'warn' || ev.severity === 'warn' || ev.priority === 1 || ev.priority === 2 ? 'warn' : '');
  const title = String(ev.title || (tier2 ? S.tier2Warning : formatActionKind(ev.kind || S.eventDefault)));
  const target = ev.session_name || ev.session || ev.target || ev.project || ev.window || '';
  const body = String(ev.headline || ev.summary || ev.message || ev.text || ev.detail || '');
  const extraDetail = ev.detail && ev.detail !== body ? String(ev.detail) : '';
  const warning = tier2 ? {
    draft_id: ev.draft_id || ev.id || '',
    target: target || S.tier2Target,
    action: title,
    text: body || S.tier2Body,
    tier: 2,
    warning: extraDetail ? S.tier2NoteDetail(extraDetail) : S.tier2Note,
  } : null;
  return {
    entry: {
      role: 'event',
      level,
      title: target ? S.eventTitleWithTarget(title, target) : title,
      text: body || title,
      ts: ev.created_at ? ev.created_at * 1000 : (ev.ts || now),
    },
    warning,
    sessions: Array.isArray(ev.sessions) ? ev.sessions : null,
    requestState: !Array.isArray(ev.sessions) && PROMPTING_KINDS.has(ev.kind),
  };
}

/** Log entries for the last eight `recent_events` of the first state snapshot. */
export function recentEventEntries(events, now) {
  const out = [];
  for (const ev of (Array.isArray(events) ? events : []).slice(-8)) {
    if (!isObject(ev)) continue;
    const tier2 = isTier2Event(ev);
    const body = String(ev.headline || ev.summary || ev.detail || ev.message || '');
    if (!body) continue;
    const title = String(ev.session_name || ev.project || (tier2 ? S.eventTier2 : S.eventDefault));
    out.push({
      role: 'event',
      level: tier2 ? 'tier2' : (ev.priority === 1 || ev.priority === 2 ? 'warn' : ''),
      title: tier2 ? S.eventTier2Title(title) : title,
      text: body,
      ts: ev.created_at ? ev.created_at * 1000 : now,
    });
  }
  return out;
}

/**
 * Pure reducer for voice capture, mode, mute, push-to-talk, visibility, barge-in and follow-up
 * intent. Returns `{ next, effects }` with generation-fenced capture effects (`captureGen`).
 */
export function reduceVoiceIntent(state, event, socketOpen = state.socketOpen) {
  const next = { ...state, socketOpen };
  const effects = [];
  const push = (type, extra) => effects.push(extra ? { type, ...extra } : { type });

  const stop = (sendStop = true, release) => {
    const had = next.capturePhase !== 'off';
    const sending = next.capturePhase === 'sending';
    next.captureGen += 1;
    next.capturePhase = 'off';
    next.pttPressed = false;
    next.pttPointerId = null;
    if (!release) push('invalidate_capture', { generation: next.captureGen });
    if (had || release) push('meter_zero');
    if (release) push(release);
    if (sending && sendStop) push('send', { frame: { type: 'mic_stop' } });
  };

  const clearFollowup = (stopIfActive = false) => {
    const active = next.followupPhase === 'listening';
    if (next.followupPhase !== 'idle') {
      next.followupPhase = 'idle';
      next.followupEndsAt = 0;
      push('clear_followup');
    }
    if (stopIfActive && active && next.mode !== 'handsfree' && !next.pttPressed) stop(true);
  };

  const wantMic = () => {
    if (!next.open || next.muted) return;
    push('clear_error');
    if (!next.socketOpen) { push('mic_not_ready'); return; }
    if (next.capturePhase !== 'off') return;
    next.captureGen += 1;
    next.capturePhase = 'requested';
    push('capture', { generation: next.captureGen });
  };

  const startFollowup = (dur, nowMs) => {
    next.followupPhase = 'listening';
    next.followupEndsAt = (nowMs ?? 0) + Math.round(dur * 1000);
    push('followup_tick');
    wantMic();
  };

  const type = event.type === 'space_down' && (event.playing || event.status === 'thinking') ? 'barge_in' : event.type;
  switch (type) {
    case 'socket_open':
      if (next.mode === 'handsfree' && !next.muted) wantMic();
      break;
    case 'socket_closed':
      stop(false); clearFollowup(false); push('clear_playback');
      break;
    case 'capture_ready':
      if (event.generation === next.captureGen && next.capturePhase === 'requested' && next.open && !next.muted && next.socketOpen) {
        next.capturePhase = 'sending';
        push('send', { frame: { type: 'mic_start' } });
      }
      break;
    case 'capture_failed':
      if (event.generation === next.captureGen && next.capturePhase === 'requested') next.capturePhase = 'off';
      break;
    case 'track_ended':
      stop(true, 'teardown');
      break;
    case 'set_mode':
    case 'set_backend': {
      const modeChanged = type === 'set_mode';
      const field = modeChanged ? 'mode' : 'backend';
      const value = event[field];
      if (!(modeChanged ? VOICE_MODES : VOICE_BACKENDS).includes(value) || next[field] === value) break;
      next[field] = value;
      if (modeChanged) clearFollowup(false);
      push('write_pref', { key: modeChanged ? VOICE_WIRE.modeKey : VOICE_WIRE.backendKey, value });
      push('send', { frame: { type: 'set_mode', mode: next.mode, backend: next.backend } });
      if (!modeChanged) break;
      if (next.mode === 'handsfree') { if (!next.muted && next.socketOpen) wantMic(); }
      else if (next.capturePhase !== 'off' && (next.mode !== 'ptt' || !next.pttPressed)) stop(true);
      break;
    }
    case 'toggle_mute':
      next.muted = !next.muted;
      if (next.muted) { clearFollowup(false); stop(true); }
      else if (next.mode === 'handsfree' && next.socketOpen) wantMic();
      break;
    case 'barge_in':
      push('clear_playback'); clearFollowup(false); push('send', { frame: { type: 'barge_in' } });
      if (!next.muted && next.socketOpen && next.mode !== 'ptt') wantMic();
      break;
    case 'ptt_down':
      if (next.mode !== 'ptt') break;
      next.muted = false; next.pttPressed = true; next.pttPointerId = event.pointerId ?? null;
      clearFollowup(false); wantMic();
      break;
    case 'ptt_up':
      if (next.mode === 'ptt' && next.pttPressed &&
          (next.pttPointerId === null || event.pointerId === undefined || event.pointerId === next.pttPointerId)) stop(true);
      break;
    case 'mic_toggle':
      if (next.mode === 'ptt') break;
      next.muted = false; clearFollowup(false);
      if (next.capturePhase !== 'off') stop(true); else wantMic();
      break;
    case 'space_down':
      if (next.mode === 'ptt') {
        if (!next.pttPressed) { next.pttPressed = true; next.muted = false; clearFollowup(false); wantMic(); }
      } else if (next.capturePhase !== 'off') stop(true);
      else { next.muted = false; wantMic(); }
      break;
    case 'space_up':
      if (next.mode === 'ptt' && next.pttPressed) stop(true);
      break;
    case 'audio_start':
      clearFollowup(false);
      break;
    case 'audio_end': {
      const dur = Number(event.followupSeconds || 0);
      if (!next.open || next.muted || !Number.isFinite(dur) || dur <= 0) break;
      const remain = Math.min(4000, Math.max(0, Number(event.remainingMs || 0)));
      clearFollowup(false);
      if (remain > 40) { next.followupPhase = 'armed'; push('followup_guard', { delayMs: remain, seconds: dur }); }
      else startFollowup(dur, event.now);
      break;
    }
    case 'followup_guard_elapsed': {
      const dur = Number(event.seconds || 0);
      if (next.open && !next.muted && next.followupPhase === 'armed' && Number.isFinite(dur) && dur > 0) startFollowup(dur, event.now);
      break;
    }
    case 'followup_clear':
      clearFollowup(Boolean(event.stopIfActive));
      break;
    case 'hidden':
      clearFollowup(false); stop(true, 'teardown');
      break;
    case 'close':
      next.open = false; clearFollowup(false); stop(false, 'dispose_capture'); push('clear_playback');
      break;
    default:
  }
  return { next, effects };
}
