// Voice overlay DOM: header (close on both ends, connection, provider and wake badges, reconnect,
// sync), mode/backend segments, session chips, error banner, readback card, transcript log and
// the deck (status, follow-up countdown, meter, mute, mic, barge-in, text form). Plain nodes with
// textContent only; the controller owns all state and calls the paint functions.
import { VOICE_BACKENDS, VOICE_MODES, classifySessionState } from './session.js';
import { VOICE_STRINGS as S } from './strings.js';

const SVGNS = 'http://www.w3.org/2000/svg';

export const VOICE_ICONS = Object.freeze({
  mic: Object.freeze([
    'M12 3a3 3 0 0 0-3 3v6a3 3 0 0 0 6 0V6a3 3 0 0 0-3-3z', 'M19 10v2a7 7 0 0 1-14 0v-2', 'M12 19v3', 'M8 22h8',
  ]),
  micOff: Object.freeze([
    'M12 3a3 3 0 0 0-3 3v4', 'M15 9.3V6a3 3 0 0 0-3-3', 'M9 12a3 3 0 0 0 5.12 2.12', 'M19 10v2a7 7 0 0 1-1.18 3.9',
    'M5 10v2a7 7 0 0 0 10.67 5.95', 'M12 19v3', 'M8 22h8', 'M3 3l18 18',
  ]),
});

function clockTime(ts) {
  const d = ts ? new Date(ts) : new Date();
  if (Number.isNaN(d.getTime())) return '';
  return [d.getHours(), d.getMinutes(), d.getSeconds()].map((v) => String(v).padStart(2, '0')).join(':');
}

/**
 * Build the overlay (hidden) and return its paint surface. `actions` are the controller's
 * handlers: close, reconnect, sync, setMode, setBackend, toggleMute, micPointerDown,
 * micPointerRelease, micClick, bargeIn, submitText(text) -> boolean, commitDraft, cancelDraft.
 */
export function createVoiceOverlay({ document: doc, actions, maxLogItems }) {
  function el(tag, cls, text) {
    const node = doc.createElement(tag);
    if (cls) node.className = cls;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function button(cls, text, onClick) {
    const node = el('button', cls, text);
    node.type = 'button';
    if (onClick) node.addEventListener('click', onClick);
    return node;
  }

  function icon(paths, size) {
    const svg = doc.createElementNS(SVGNS, 'svg');
    const attrs = {
      viewBox: '0 0 24 24', width: size, height: size, fill: 'none', stroke: 'currentColor', 'stroke-width': '1.8',
      'stroke-linecap': 'round', 'stroke-linejoin': 'round', 'aria-hidden': 'true',
    };
    for (const [name, value] of Object.entries(attrs)) svg.setAttribute(name, String(value));
    for (const d of paths) {
      const path = doc.createElementNS(SVGNS, 'path');
      path.setAttribute('d', d);
      svg.appendChild(path);
    }
    return svg;
  }

  const root = el('div', 'vc-root');
  root.hidden = true;
  root.setAttribute('role', 'dialog');
  root.setAttribute('aria-modal', 'true');
  root.setAttribute('aria-label', S.title);
  root.dataset.status = 'standby';

  // Header: a close button on both ends for one-handed phone use.
  const closeButton = () => {
    const b = button('vc-head-close', '✕', () => actions.close());
    b.title = S.close;
    b.setAttribute('aria-label', S.close);
    return b;
  };
  const head = el('header', 'vc-head');
  const titleWrap = el('div', 'vc-title-wrap');
  const connBadge = el('span', 'vc-conn');
  const connText = el('span', 'vc-conn-text', S.connIdle);
  connBadge.append(el('span', 'vc-conn-dot'), connText);
  titleWrap.append(el('span', 'vc-title', S.title), connBadge);
  const headMeta = el('div', 'vc-head-meta');
  const providerBadge = el('span', 'vc-badge');
  providerBadge.hidden = true;
  const wakeBadge = el('span', 'vc-badge', S.wakeBadge);
  wakeBadge.hidden = true;
  const reconnBtn = button('vc-head-btn', S.reconnect, () => actions.reconnect());
  reconnBtn.hidden = true;
  const syncBtn = button('vc-head-btn', S.sync, () => actions.sync());
  syncBtn.title = S.syncTitle;
  headMeta.append(providerBadge, wakeBadge, reconnBtn, syncBtn);
  head.append(closeButton(), titleWrap, el('span', 'vc-grow'), headMeta, closeButton());

  // Mode and backend segments.
  function segment(label, groupLabel, values, names, key, onPick) {
    const group = el('div', 'vc-seg-group');
    group.appendChild(el('span', 'vc-seg-label', label));
    const seg = el('div', 'vc-seg');
    seg.setAttribute('role', 'group');
    seg.setAttribute('aria-label', groupLabel);
    const buttons = {};
    for (const value of values) {
      const b = button('', names[value], () => onPick(value));
      b.dataset[key] = value;
      seg.appendChild(b);
      buttons[value] = b;
    }
    group.appendChild(seg);
    return { group, buttons };
  }
  const bar = el('div', 'vc-bar');
  const modeSeg = segment(S.modeLabel, S.modeGroup, VOICE_MODES, S.modes, 'mode', (m) => actions.setMode(m));
  const backendSeg = segment(S.backendLabel, S.backendGroup, VOICE_BACKENDS, S.backends, 'backend',
    (b) => actions.setBackend(b));
  bar.append(modeSeg.group, backendSeg.group);

  const sessionsBar = el('div', 'vc-sessions');
  sessionsBar.setAttribute('aria-label', S.sessionsLabel);

  const errBar = el('div', 'vc-errbar');
  errBar.setAttribute('role', 'alert');
  errBar.hidden = true;
  const errMsg = el('span', 'vc-errbar-msg');
  const errClose = button('vc-errbar-x', '✕', () => clearError());
  errClose.setAttribute('aria-label', S.errorClose);
  errBar.append(errMsg, errClose);

  // Readback card and transcript log.
  const main = el('div', 'vc-main');
  const draftCard = el('section', 'vc-draft');
  draftCard.setAttribute('aria-live', 'assertive');
  draftCard.hidden = true;
  const draftHd = el('div', 'vc-draft-hd');
  const draftTag = el('span', 'vc-draft-tag');
  const draftTarget = el('span', 'vc-draft-target');
  const draftTtl = el('span', 'vc-draft-ttl');
  draftHd.append(draftTag, draftTarget, draftTtl);
  const draftText = el('div', 'vc-draft-text');
  const draftNote = el('div', 'vc-draft-note');
  draftNote.hidden = true;
  const draftActs = el('div', 'vc-draft-acts');
  draftCard.append(draftHd, draftText, draftNote, draftActs);
  const logBox = el('div', 'vc-log');
  logBox.setAttribute('aria-live', 'polite');
  main.append(draftCard, logBox);

  // Deck.
  const deck = el('div', 'vc-deck');
  const deckInner = el('div', 'vc-deck-inner');
  const statusRow = el('div', 'vc-status-row');
  const statusPill = el('div', 'vc-status-pill');
  const statusText = el('span', 'vc-status-text', S.statuses.standby);
  statusPill.append(el('span', 'vc-status-led'), statusText);
  const meterWrap = el('div', 'vc-meter-wrap');
  const followupEl = el('span', 'vc-followup');
  followupEl.hidden = true;
  const meter = el('div', 'vc-meter');
  const meterFill = el('div', 'vc-meter-fill');
  meter.appendChild(meterFill);
  meterWrap.append(followupEl, meter);
  statusRow.append(statusPill, meterWrap);

  const pad = el('div', 'vc-pad');
  const muteBtn = button('vc-side-btn', undefined, () => actions.toggleMute());
  const muteLabel = el('span', '', S.mute);
  muteBtn.append(icon(VOICE_ICONS.micOff, 18), muteLabel);
  const micBtn = button('vc-mic-btn');
  const micIconWrap = el('span', 'vc-mic-ico');
  const micLabel = el('span', 'vc-mic-lb', S.micInitial);
  micBtn.append(micIconWrap, micLabel);
  micBtn.addEventListener('pointerdown', (e) => actions.micPointerDown(e, micBtn));
  for (const type of ['pointerup', 'pointercancel', 'lostpointercapture']) {
    micBtn.addEventListener(type, (e) => actions.micPointerRelease(e));
  }
  micBtn.addEventListener('click', (e) => actions.micClick(e));
  const bargeBtn = button('vc-barge-btn', undefined, () => actions.bargeIn());
  bargeBtn.append(el('span', '', S.barge), el('span', 'vc-barge-sub', S.bargeSub));
  pad.append(muteBtn, micBtn, bargeBtn);

  const textForm = el('form', 'vc-text-form');
  const textInput = el('input', 'vc-text-in');
  textInput.type = 'text';
  textInput.placeholder = S.textPlaceholder;
  textInput.autocomplete = 'off';
  textInput.setAttribute('aria-label', S.textLabel);
  const textSend = el('button', 'vc-text-send', S.send);
  textSend.type = 'submit';
  textForm.append(textInput, textSend);
  textForm.addEventListener('submit', (e) => {
    e.preventDefault();
    if (actions.submitText(textInput.value)) textInput.value = '';
  });
  deckInner.append(statusRow, pad, textForm);
  deck.appendChild(deckInner);

  root.append(head, bar, sessionsBar, errBar, main, deck);

  function showError(msg) {
    errMsg.textContent = String(msg || S.unknownError);
    errBar.hidden = false;
  }

  function clearError() {
    errBar.hidden = true;
    errMsg.textContent = '';
  }

  function updateMeter(peak) {
    const clamped = Math.max(0, Math.min(1, Number(peak) || 0));
    meterFill.style.width = `${Math.round(Math.min(100, clamped * 160))}%`;
  }

  function paintWake(held) {
    wakeBadge.hidden = !held;
    wakeBadge.classList.toggle('on', held);
    if (held) wakeBadge.textContent = S.wakeOn;
  }

  function paintHeader({ connState, everOpened, open, activeBackend, wakeHeld }) {
    connBadge.className = 'vc-conn';
    if (connState === 'open') {
      connBadge.classList.add('ok');
      connText.textContent = S.connOpen;
      reconnBtn.hidden = true;
    } else if (connState === 'connecting') {
      connBadge.classList.add('warn');
      connText.textContent = S.connConnecting;
      reconnBtn.hidden = true;
    } else if (connState === 'auth_expired') {
      connBadge.classList.add('err');
      connText.textContent = S.connAuthExpired;
      reconnBtn.hidden = true;
    } else {
      connBadge.classList.add('err');
      connText.textContent = everOpened ? S.connLost : S.connIdle;
      reconnBtn.hidden = !open;
    }
    providerBadge.hidden = !activeBackend;
    if (activeBackend) providerBadge.textContent = activeBackend;
    paintWake(wakeHeld);
  }

  function paintBar(mode, backend) {
    for (const [value, b] of Object.entries(modeSeg.buttons)) {
      b.classList.toggle('on', value === mode);
      b.setAttribute('aria-pressed', String(value === mode));
    }
    for (const [value, b] of Object.entries(backendSeg.buttons)) {
      b.classList.toggle('on', value === backend);
      b.setAttribute('aria-pressed', String(value === backend));
    }
  }

  function paintSessions(sessions) {
    sessionsBar.replaceChildren();
    if (!Array.isArray(sessions) || sessions.length === 0) {
      sessionsBar.appendChild(el('span', 'vc-sess-empty', S.sessionsEmpty));
      return;
    }
    for (const s of sessions) {
      const st = classifySessionState(s);
      const chip = el('div', `vc-sess-chip ${st.cls}`.trim());
      const name = String((s && (s.name || s.title || s.window || s.id)) || S.sessionDefault);
      chip.append(el('span', 'vc-sess-dot'), el('span', 'vc-sess-name', name), el('span', 'vc-sess-st', st.label));
      sessionsBar.appendChild(chip);
    }
  }

  function paintDraft(draft, now) {
    if (!draft) {
      draftCard.hidden = true;
      draftCard.classList.remove('tier2');
      return;
    }
    draftCard.hidden = false;
    draftCard.classList.toggle('tier2', draft.tier2);
    draftTag.textContent = draft.tier2 ? S.draftTagTier2 : S.draftTag;
    draftTarget.textContent = S.draftHeading(draft.target, draft.action);
    draftTtl.textContent = draft.expiresAt > now
      ? S.draftTtl(Math.max(0, Math.ceil((draft.expiresAt - now) / 1000))) : '';
    draftText.textContent = draft.text || S.draftEmpty;
    const note = draft.tier2 ? (draft.note || S.draftTier2Note) : draft.note;
    draftNote.hidden = !note;
    draftNote.textContent = note || '';
    // Safety boundary: a Tier 2 card never renders an approve/commit button.
    draftActs.replaceChildren();
    if (draft.tier2) {
      draftActs.appendChild(button('vc-btn-cancel', S.draftDismiss, () => actions.cancelDraft()));
    } else {
      draftActs.append(button('vc-btn-commit', S.draftCommit, () => actions.commitDraft()),
        button('vc-btn-cancel', S.draftCancel, () => actions.cancelDraft()));
    }
  }

  function setDraftTtl(text) {
    draftTtl.textContent = text;
  }

  function paintFollowup(leftMs) {
    if (!(leftMs > 0)) {
      followupEl.hidden = true;
      followupEl.textContent = '';
      return;
    }
    followupEl.hidden = false;
    followupEl.textContent = S.followup(Math.max(0, leftMs / 1000));
  }

  function paintDeck({ status, playing, micSending, muted, mode, connState, followupLeftMs }) {
    const effective = status === 'error' ? 'error' : (playing ? 'speaking' : (micSending ? 'listening' : status));
    root.dataset.status = effective;
    const base = Object.hasOwn(S.statuses, effective) ? S.statuses[effective] : effective;
    statusText.textContent = muted ? S.mutedSuffix(base) : base;
    paintFollowup(followupLeftMs);
    muteBtn.classList.toggle('on', muted);
    muteBtn.setAttribute('aria-pressed', String(muted));
    muteLabel.textContent = muted ? S.muted : S.mute;
    const live = micSending && !muted;
    micBtn.classList.toggle('live', live);
    micBtn.classList.toggle('muted', muted);
    micBtn.setAttribute('aria-pressed', String(live));
    micIconWrap.replaceChildren(icon(muted ? VOICE_ICONS.micOff : VOICE_ICONS.mic, 24));
    if (muted) micLabel.textContent = S.micUnmute;
    else if (mode === 'ptt') micLabel.textContent = micSending ? S.micRelease : S.micHold;
    else micLabel.textContent = micSending ? S.micLive : S.micStart;
    bargeBtn.classList.toggle('hot', playing || status === 'thinking');
    textSend.disabled = connState !== 'open';
  }

  // Transcript log: newest last, capped, with live entries addressable by stream key.
  const items = [];
  const byKey = new Map();

  function renderEmptyHint() {
    if (items.length > 0) return;
    logBox.replaceChildren(el('div', 'vc-log-empty', S.logEmpty));
  }

  function append({ role, level = '', title = '', text = '', streaming = false, ts, streamKey = '' }) {
    if (items.length === 0) logBox.replaceChildren();
    const roleCls = role === 'user' ? 'role-user' : (role === 'assistant' ? 'role-assistant' : 'role-event');
    const card = el('article', `vc-item ${roleCls}${level ? ` ${level}` : ''}${streaming ? ' streaming' : ''}`);
    const meta = el('div', 'vc-item-meta');
    meta.append(el('span', 'vc-item-role', title), el('span', 'vc-item-time', clockTime(ts)));
    const body = el('div', 'vc-item-body', text);
    card.append(meta, body);
    logBox.appendChild(card);
    const entry = { el: card, bodyEl: body, text, streaming: Boolean(streaming), streamKey };
    items.push(entry);
    if (streamKey) byKey.set(streamKey, entry);
    while (items.length > maxLogItems) {
      const old = items.shift();
      if (old.streamKey && byKey.get(old.streamKey) === old) byKey.delete(old.streamKey);
      old.el.remove();
    }
    return entry;
  }

  function setEntry(entry, { text, streaming }) {
    if (typeof text === 'string') {
      entry.text = text;
      entry.bodyEl.textContent = text;
    }
    if (typeof streaming === 'boolean') {
      entry.streaming = streaming;
      entry.el.classList.toggle('streaming', streaming);
    }
  }

  function scrollToBottom() {
    logBox.scrollTop = logBox.scrollHeight;
  }

  renderEmptyHint();

  return {
    root,
    elements: Object.freeze({
      head, connBadge, connText, providerBadge, wakeBadge, reconnBtn, syncBtn, modeButtons: modeSeg.buttons,
      backendButtons: backendSeg.buttons, sessionsBar, errBar, errMsg, draftCard, draftTag, draftTarget, draftTtl,
      draftText, draftNote, draftActs, logBox, statusText, followupEl, meterFill, muteBtn, muteLabel, micBtn,
      micLabel, bargeBtn, textForm, textInput, textSend,
    }),
    showError,
    clearError,
    updateMeter,
    paintWake,
    paintHeader,
    paintBar,
    paintSessions,
    paintDraft,
    setDraftTtl,
    paintFollowup,
    paintDeck,
    log: {
      get size() { return items.length; },
      get: (key) => byKey.get(key) ?? null,
      forget: (key) => byKey.delete(key),
      append,
      setEntry,
      scrollToBottom,
    },
  };
}
