// Voice copilot overlay parity: protocol model, resampler/worklet, transport backoff, and the
// mounted overlay driven end to end through fake socket, audio graph, WakeLock and timers.
import assert from 'node:assert/strict';
import test from 'node:test';
import vm from 'node:vm';
import { createApiClient } from '../shared/api.js';
import { createWorkspaceShell } from '../entries/main-entry.js';
import { mountVoice } from '../views/voice-view.js';
import { buildCaptureWorkletSource, createPcmChunker } from '../voice/capture.js';
import { createVoiceConnection } from '../voice/connection.js';
import { decodePcm16 } from '../voice/playback.js';
import {
  VOICE_WIRE, classifySessionState, draftFromFrame, formatActionKind, isTier2Event, normalizeDraft,
  parseVoiceServerMessage, readServerEvent, readServerState, readTranscript, recentEventEntries,
} from '../voice/session.js';
import { VOICE_STRINGS as S } from '../voice/strings.js';
import {
  createFakeDocument, createFakeTimers, createFakeWebSocket, createFakeWindow, findAll, jsonResponse, tick,
} from './helpers/fake-dom.mjs';

// ── fakes ───────────────────────────────────────────────────────────────
function createFakeAudio({ sampleRate = 24000, worklet = true } = {}) {
  const fake = { contexts: [], worklets: [], streams: [], created: [], revoked: [], gumError: null, gumCalls: [] };
  class FakeAudioContext {
    constructor(opts) {
      this.requested = opts;
      this.sampleRate = sampleRate;
      this.state = 'running';
      this.currentTime = 0;
      this.destination = { kind: 'destination' };
      this.sources = [];
      this.modules = [];
      this.processors = [];
      if (worklet) this.audioWorklet = { addModule: async (url) => { this.modules.push(url); } };
      fake.contexts.push(this);
    }
    resume() { this.state = 'running'; return Promise.resolve(); }
    close() { this.state = 'closed'; return Promise.resolve(); }
    createBuffer(_channels, length, rate) {
      const data = new Float32Array(length);
      return { length, sampleRate: rate, duration: length / rate, getChannelData: () => data };
    }
    createBufferSource() {
      const src = {
        buffer: null, startedAt: null, stopped: false, onended: null,
        connect() {}, disconnect() {}, start(t) { src.startedAt = t; }, stop() { src.stopped = true; },
      };
      this.sources.push(src);
      return src;
    }
    createGain() { return { gain: { value: 1 }, connect() {}, disconnect() {} }; }
    createMediaStreamSource(stream) { return { stream, connect() {}, disconnect() {} }; }
    createScriptProcessor() {
      const proc = { onaudioprocess: null, disconnected: false, connect() {}, disconnect() { proc.disconnected = true; } };
      this.processors.push(proc);
      return proc;
    }
  }
  class FakeAudioWorkletNode {
    constructor(ctx, name, options) {
      Object.assign(this, { ctx, name, options, disconnected: false, port: { onmessage: null } });
      fake.worklets.push(this);
    }
    connect() {}
    disconnect() { this.disconnected = true; }
  }
  fake.AudioContext = FakeAudioContext;
  fake.AudioWorkletNode = worklet ? FakeAudioWorkletNode : undefined;
  fake.getUserMedia = async (constraints) => {
    fake.gumCalls.push(constraints);
    if (fake.gumError) throw fake.gumError;
    const track = {
      stopped: false, listeners: {}, stop() { track.stopped = true; }, addEventListener(type, fn) { track.listeners[type] = fn; },
    };
    const stream = { track, getTracks: () => [track], getAudioTracks: () => [track] };
    fake.streams.push(stream);
    return stream;
  };
  fake.URLApi = {
    createObjectURL(blob) {
      const url = `blob:voice-${fake.created.length}`;
      fake.created.push({ url, blob });
      return url;
    },
    revokeObjectURL(url) { fake.revoked.push(url); },
  };
  return fake;
}

function createFakeWakeLock() {
  const lock = { requests: 0, released: 0, sentinels: [] };
  lock.request = async () => {
    lock.requests++;
    const sentinel = {
      released: false,
      async release() { sentinel.released = true; lock.released++; },
      addEventListener() {},
    };
    lock.sentinels.push(sentinel);
    return sentinel;
  };
  return lock;
}

function harness({ prefs = {}, origin, headless = false, sampleRate = 24000, worklet = true } = {}) {
  const doc = createFakeDocument();
  const win = createFakeWindow({ document: doc, origin });
  if (headless) delete win.location;
  for (const [key, value] of Object.entries(prefs)) win.localStorage.setItem(key, value);
  const audio = createFakeAudio({ sampleRate, worklet });
  const wake = createFakeWakeLock();
  Object.assign(win, { AudioWorkletNode: audio.AudioWorkletNode, Blob, URL: audio.URLApi });
  win.navigator.wakeLock = wake;
  win.navigator.audioSession = { type: 'auto' };
  const timers = createFakeTimers();
  const sockets = [];
  const notices = [];
  const closes = [];
  const authExpired = [];
  const container = doc.createElement('div');
  doc.body.appendChild(container);
  const voice = mountVoice({
    container,
    document: doc,
    window: win,
    socketFactory: (url) => {
      const sock = createFakeWebSocket(url);
      sockets.push(sock);
      return sock;
    },
    audio: { AudioContextCtor: audio.AudioContext, getUserMedia: audio.getUserMedia },
    notify: (msg) => notices.push(msg),
    onClose: () => closes.push(true),
    onAuthExpired: () => authExpired.push(true),
    timers,
    now: () => timers.now,
  });
  return { doc, win, audio, wake, timers, sockets, notices, closes, authExpired, container, voice, el: voice.elements };
}

const jsonFrames = (sock) => sock.sent.filter((f) => typeof f === 'string').map((f) => JSON.parse(f));
const binaryFrames = (sock) => sock.sent.filter((f) => f instanceof ArrayBuffer);
const types = (sock) => jsonFrames(sock).map((f) => f.type);
const serverSend = (sock, obj) => sock.receive(JSON.stringify(obj));
const button = (root, text) => findAll(root, (n) => n.tagName === 'BUTTON' && n.textContent === text)[0] ?? null;
const settle = async () => { for (let i = 0; i < 6; i++) await tick(); };

async function openConnected(h) {
  h.voice.open();
  const sock = h.sockets.at(-1);
  sock.open();
  await settle();
  return sock;
}

// ── protocol model ──────────────────────────────────────────────────────
test('voice server frames decode as legacy JSON objects; non-objects are rejected', () => {
  assert.deepEqual(parseVoiceServerMessage('{"type":"state","state":{}}'),
    { ok: true, message: { type: 'state', state: {} }, reason: null });
  for (const raw of ['', '{bad', '[]', '"x"', '7', 'null']) {
    assert.equal(parseVoiceServerMessage(raw).ok, false, raw);
  }
  assert.equal(parseVoiceServerMessage(new ArrayBuffer(2)).reason, 'invalid-json');
});

test('Tier 2 detection covers tier, risk words, kinds and explicit non-approvable flags', () => {
  for (const obj of [{ tier: 2 }, { risk_tier: 'tier3' }, { risk: 'HIGH' }, { severity: 'critical' },
    { kind: 'permission_tier2' }, { kind: 'subagent_permission_terminal_only' }, { high_risk: true },
    { allow_voice_approve: false }, { approvable: false }]) {
    assert.equal(isTier2Event(obj), true, JSON.stringify(obj));
  }
  for (const obj of [null, [], { tier: 1 }, { kind: 'permission_tier1' }, { risk: 'low' }, { approvable: true }]) {
    assert.equal(isTier2Event(obj), false, JSON.stringify(obj));
  }
});

test('action kinds and session chips use the legacy labels', () => {
  assert.equal(formatActionKind('tier1_allow'), '批准（Tier 1）');
  assert.equal(formatActionKind('custom_kind'), 'custom_kind');
  assert.equal(formatActionKind(''), '执行操作');
  assert.equal(formatActionKind('constructor'), 'constructor');
  assert.deepEqual(classifySessionState({ pending_approvals: [{ tier: 2 }] }), { cls: 'st-danger', label: '高危待审' });
  assert.deepEqual(classifySessionState({ pending_tool: 'AskUserQuestion' }), { cls: 'st-question', label: '提问中' });
  assert.deepEqual(classifySessionState({ pending_approvals: [{ tool_name: 'Bash' }] }), { cls: 'st-approval', label: '待审批' });
  assert.deepEqual(classifySessionState({ state: 'blocked', pending_tool: 'Edit' }), { cls: 'st-approval', label: '阻塞 · Edit' });
  assert.deepEqual(classifySessionState({ state: 'blocked' }), { cls: 'st-approval', label: '等待操作' });
  assert.deepEqual(classifySessionState({ status: 'running' }), { cls: 'st-busy', label: '运行中' });
  assert.deepEqual(classifySessionState({ phase: 'idle' }), { cls: 'st-idle', label: '空闲' });
  assert.deepEqual(classifySessionState({ state: 'Mystery' }), { cls: '', label: 'mystery' });
  assert.deepEqual(classifySessionState({}), { cls: '', label: '在线' });
});

test('draft frames: only pending drafts are shown; normalization maps every legacy field alias', () => {
  const pending = { draft_id: 'd1', status: 'pending', readback_text: 'Send hi', session_name: 'proj', action_kind: 'message' };
  assert.equal(draftFromFrame({ type: 'draft', draft: pending }), pending);
  for (const frame of [{ draft: null }, { draft: { ...pending, status: 'sent' } }, { draft: pending, cleared: true },
    { status: 'expired', draft_id: 'x' }, { draft: {} }, { action: 'clear', draft_id: 'x' }]) {
    assert.equal(draftFromFrame(frame), null, JSON.stringify(frame));
  }
  assert.deepEqual(normalizeDraft({ ...pending, expires_at: 1_700_000_100 }, 0), {
    draft_id: 'd1', target: 'proj', action: '发送指令', text: 'Send hi', tier2: false, expiresAt: 1_700_000_100_000, note: '',
  });
  assert.equal(normalizeDraft({ draft_id: 'd', expires_at: 1_700_000_100_000 }, 0).expiresAt, 1_700_000_100_000);
  assert.equal(normalizeDraft({ draft_id: 'd', ttl_remaining_s: 2.5 }, 1000).expiresAt, 3500);
  assert.equal(normalizeDraft({ draft_id: 'd', countdown_s: 1 }, 1000).expiresAt, 2000);
  assert.equal(normalizeDraft({ id: 'd', summary: 'x' }, 0).target, '当前会话');
  assert.equal(normalizeDraft(null, 0), null);
});

test('state/status/transcript/event readers follow the legacy precedence rules', () => {
  const st = readServerState({ type: 'state', state: { mode: 'ptt', backend: 'nope', provider: 'P', sessions: [{ name: 'a' }],
    active_draft: null, recent_events: [{ headline: 'h' }] } });
  assert.deepEqual(st, { mode: 'ptt', activeBackend: 'P', sessions: [{ name: 'a' }], draft: null, recentEvents: [{ headline: 'h' }] });
  assert.equal('draft' in readServerState({ type: 'state', state: {} }), false);
  const draft = { id: 'outer' };
  assert.deepEqual(readServerState({ type: 'state', sessions: [], draft, state: { status: '', active_backend: '', provider: 'ignored' } }),
    { status: '', activeBackend: '', sessions: [], draft, recentEvents: [] });
  assert.equal(readServerState({ type: 'state', draft, state: { active_draft: null, draft } }).draft, null);
  assert.deepEqual(readServerState({ type: 'status', state: 'listening', realtime_active: true, mode: 'handsfree' }),
    { status: 'listening', mode: 'handsfree', activeBackend: 'Realtime', message: '' });
  assert.equal(readServerState({ type: 'status', realtime_active: false }).activeBackend, '免费降级');
  assert.equal(readServerState({ type: 'status', status: 'error', detail: 'boom' }).message, 'boom');
  assert.deepEqual(readServerState({ type: 'status', status: 'error', state: 'thinking', value: 'listening',
    active_backend: '', realtime_active: true, message: 'first', detail: 'second', draft }),
  { status: 'error', activeBackend: '', message: 'first' });
  assert.equal(readServerState({ type: 'status', status: '', state: '', value: 'speaking' }).status, 'speaking');
  assert.deepEqual(readTranscript({ role: 'assistant', delta: 'Hi', item_id: 'i1' }), {
    role: 'assistant', title: '语音副驾', isDelta: true, piece: 'Hi', isFinal: false, streaming: false, streamKey: 'assistant:i1', ts: 0,
  });
  assert.equal(readTranscript({ speaker: 'user', text: 'x', final: true }).streamKey, 'user:__live__');
  const ev = readServerEvent({ type: 'event', event: { kind: 'permission_tier2', session_name: 's', headline: 'rm -rf', detail: 'why', id: 'e1' } }, 5);
  assert.equal(ev.entry.level, 'tier2');
  assert.equal(ev.entry.title, '高危操作警告（Tier 2） · s');
  assert.equal(ev.warning.warning, 'why（Tier 2 高危操作禁止语音批准，请在终端中核对。）');
  assert.equal(ev.requestState, true);
  const info = readServerEvent({ type: 'event', event: { kind: 'notify', headline: 'done', priority: 2, created_at: 10 } }, 5);
  assert.deepEqual([info.entry.level, info.entry.title, info.entry.ts, info.warning, info.requestState], ['warn', '通知', 10000, null, false]);
  const entries = recentEventEntries(Array.from({ length: 10 }, (_, i) => ({ headline: `e${i}`, session_name: 'w' })), 7);
  assert.deepEqual(entries.map((e) => e.text), ['e2', 'e3', 'e4', 'e5', 'e6', 'e7', 'e8', 'e9']);
});

// ── audio format, resampler, worklet ────────────────────────────────────
test('legacy /ws/voice binary frames carry 24 kHz mono PCM16 LE without a header', async () => {
  const h = harness();
  const sock = await openConnected(h);
  const frame = Uint8Array.of(0, 0, 0, 128, 255, 127, 0, 0).buffer;
  sock.receive(frame);
  const [source] = h.audio.contexts[0].sources;
  assert.equal(source.buffer.sampleRate, 24000);
  assert.deepEqual([...source.buffer.getChannelData(0)], [0, -1, 1, 0]);
  assert.equal(decodePcm16(Uint8Array.of(255).buffer), null);
  assert.equal(decodePcm16(new ArrayBuffer(5)).length, 2, 'a trailing odd byte is ignored');
  h.voice.dispose();
});

test('chunker clips, passes 24 kHz through, halves 48 kHz across block edges and resets the peak per chunk', () => {
  const chunks = [];
  const pass = createPcmChunker({ inputRate: 24000, targetRate: 24000, chunkSamples: 4, emit: (pcm, level) => chunks.push([[...pcm], level]) });
  pass.push(new Float32Array([2, -2, 0.5, -0.5, 0.1]));
  assert.deepEqual(chunks, [[[32767, -32768, 16383, -16384], 2]]);
  const halves = [];
  const down = createPcmChunker({ inputRate: 48000, targetRate: 24000, chunkSamples: 4, emit: (pcm, level) => halves.push([[...pcm], level]) });
  const ramp = Float32Array.from({ length: 10 }, (_, i) => i / 100);
  down.push(ramp.subarray(0, 5));
  down.push(ramp.subarray(5));
  // Linear interpolation at ratio 2 picks every other input sample, continuously across blocks.
  assert.deepEqual(halves[0][0], [0, 0.02, 0.04, 0.06].map((s) => (s * 0x7fff) | 0));
  assert.equal(halves.length, 1);
  assert.equal(halves[0][1], Math.fround(0.09));
});

test('the AudioWorklet module runs the same resampler as the ScriptProcessor fallback', () => {
  const posted = [];
  const registry = new Map();
  const context = vm.createContext({
    sampleRate: 48000,
    Int16Array,
    AudioWorkletProcessor: class { constructor() { this.port = { postMessage: (msg, transfer) => posted.push({ msg, transfer }) }; } },
    registerProcessor: (name, cls) => registry.set(name, cls),
  });
  vm.runInContext(buildCaptureWorkletSource(), context);
  const Processor = registry.get('voice-capture-processor');
  const proc = new Processor({ processorOptions: { targetRate: 24000, chunkSamples: 960 } });
  const input = Float32Array.from({ length: 2048 }, (_, i) => Math.sin(i / 7) * 0.8);
  for (let i = 0; i < 2048; i += 128) assert.equal(proc.process([[input.subarray(i, i + 128)]]), true);
  assert.equal(posted.length, 1);
  assert.equal(posted[0].msg.pcm.byteLength, 1920);
  assert.equal(posted[0].transfer.length, 1);
  assert.equal(posted[0].transfer[0], posted[0].msg.pcm, 'the chunk buffer is transferred, not copied');
  const direct = [];
  const chunker = createPcmChunker({ inputRate: 48000, targetRate: 24000, chunkSamples: 960, emit: (pcm, level) => direct.push({ pcm, level }) });
  for (let i = 0; i < 2048; i += 128) chunker.push(input.subarray(i, i + 128));
  assert.deepEqual([...new Int16Array(posted[0].msg.pcm)], [...direct[0].pcm]);
  assert.equal(posted[0].msg.level, direct[0].level);
  // Negative control: a different input rate produces different bytes, so the comparison is meaningful.
  const other = [];
  const wrong = createPcmChunker({ inputRate: 44100, targetRate: 24000, chunkSamples: 960, emit: (pcm) => other.push(pcm) });
  for (let i = 0; i < 2048; i += 128) wrong.push(input.subarray(i, i + 128));
  assert.notDeepEqual([...other[0]], [...direct[0].pcm]);
});

// ── transport ───────────────────────────────────────────────────────────
test('connection pings every 25 s, backs off 1 s..15 s while open and visible, and latches 4401', () => {
  const timers = createFakeTimers();
  const sockets = [];
  let open = true;
  let hidden = false;
  const closed = [];
  const conn = createVoiceConnection({
    url: 'ws://h/ws/voice',
    socketFactory: (url) => { const s = createFakeWebSocket(url); sockets.push(s); return s; },
    isOpen: () => open,
    isHidden: () => hidden,
    onClosed: (info) => closed.push(info),
    setTimer: timers.setTimeout, clearTimer: timers.clearTimeout, setRepeat: timers.setInterval, clearRepeat: timers.clearInterval,
  });
  conn.connect();
  assert.equal(sockets[0].binaryType, 'arraybuffer');
  conn.connect();
  assert.equal(sockets.length, 1, 'no second socket while connecting');
  sockets[0].open();
  timers.advance(25000);
  assert.deepEqual(jsonFrames(sockets[0]), [{ type: 'ping' }]);
  const delays = [];
  for (let i = 0; i < 6; i++) {
    const before = sockets.length;
    sockets.at(-1).serverClose(1006);
    let waited = 0;
    for (let guard = 0; sockets.length === before && guard < 200; guard++) {
      timers.advance(250);
      waited += 250;
    }
    delays.push(waited);
  }
  assert.deepEqual(delays, [1000, 2000, 4000, 8000, 15000, 15000]);
  sockets.at(-1).open();
  sockets.at(-1).serverClose(1006);
  timers.advance(1000);
  assert.equal(sockets.at(-1).readyState, 0, 'backoff restarts at 1 s after a successful open');
  hidden = true;
  sockets.at(-1).serverClose(1006);
  assert.equal(timers.pendingCount, 0, 'never reconnects in the background');
  hidden = false;
  conn.reconnectNow();
  sockets.at(-1).open();
  sockets.at(-1).serverClose(4401);
  assert.equal(conn.state, 'auth_expired');
  assert.deepEqual(closed.at(-1), { authExpired: true });
  assert.equal(timers.pendingCount, 0);
  assert.equal(conn.reconnectNow(), false);
  open = false;
  conn.disconnect();
  assert.equal(conn.state, 'closed');
});

// ── overlay: mount, open, close ─────────────────────────────────────────
test('mounting builds a hidden overlay and injects the stylesheet once, with zero socket, timer or listener', () => {
  const h = harness();
  assert.equal(h.voice.root.hidden, true);
  assert.equal(h.container.children[0], h.voice.root);
  assert.equal(h.doc.head.querySelectorAll('link[data-voice-css]').length, 1);
  assert.equal(h.doc.head.querySelector('link[data-voice-css]').getAttribute('href'), '/static/voice/voice.css');
  mountVoice({ container: h.doc.createElement('div'), document: h.doc, window: h.win, socketFactory: () => assert.fail('socket') });
  assert.equal(h.doc.head.querySelectorAll('link[data-voice-css]').length, 1);
  assert.equal(h.sockets.length, 0);
  assert.equal(h.timers.pendingCount, 0);
  assert.equal(h.audio.contexts.length, 0);
  assert.equal(h.wake.requests, 0);
  assert.equal(h.doc.listenerCount('keydown') + h.doc.listenerCount('visibilitychange') + h.win.listenerCount('pagehide'), 0);
  assert.equal(h.el.textSend.disabled, true);
  assert.equal(h.el.logBox.textContent, S.logEmpty);
  // Negative control: opening is what creates the socket.
  h.voice.open();
  assert.equal(h.sockets.length, 1);
  h.voice.dispose();
  assert.equal(h.container.children.length, 0);
  assert.equal(h.voice.open(), false, 'a disposed overlay cannot reopen');
});

test('default voice socket URL uses the secure origin or stays relative without a host', () => {
  for (const [options, url] of [
    [{ origin: 'https://voice.example.test:8443' }, 'wss://voice.example.test:8443/ws/voice'],
    [{ headless: true }, '/ws/voice'],
  ]) {
    const h = harness(options);
    h.voice.open();
    assert.equal(h.sockets[0].url, url);
    h.voice.dispose();
  }
});

test('open connects /ws/voice with hello + request_state from stored prefs; close releases every resource', async () => {
  const h = harness({ prefs: { ws_voice_mode_v1: 'ptt', ws_voice_backend_v1: 'fallback' } });
  h.doc.activeElement = h.doc.createElement('textarea');
  const focused = h.doc.activeElement;
  assert.equal(h.voice.open(), true);
  assert.equal(h.voice.isOpen, true);
  assert.equal(focused.blurred, 1, 'focus leaves the terminal input');
  assert.equal(h.voice.root.hidden, false);
  const sock = h.sockets[0];
  assert.equal(sock.url, 'ws://127.0.0.1:18850/ws/voice');
  assert.equal(h.el.connText.textContent, '连接中…');
  assert.deepEqual(h.audio.contexts[0].requested, { sampleRate: 24000 });
  sock.open();
  await settle();
  assert.deepEqual(jsonFrames(sock), [{ type: 'hello', client: 'web', mode: 'ptt', backend: 'fallback' }, { type: 'request_state' }]);
  assert.equal(h.el.connText.textContent, '已连接');
  assert.equal(h.el.textSend.disabled, false);
  assert.equal(h.wake.requests, 1);
  assert.equal(h.el.wakeBadge.textContent, '常亮中');
  assert.equal(h.el.modeButtons.ptt.getAttribute('aria-pressed'), 'true');
  assert.equal(h.el.micLabel.textContent, '按住说话');
  h.timers.advance(25000);
  assert.equal(types(sock).at(-1), 'ping');
  serverSend(sock, { type: 'ping', ts: 1 });
  assert.deepEqual(jsonFrames(sock).at(-1), { type: 'pong', ts: h.timers.now / 1000 });

  // Mic on (PTT hold), then close: socket, mic, context, lock, listeners and timers all go away.
  h.el.micBtn.dispatch('pointerdown', { button: 0, pointerId: 3 });
  await settle();
  assert.equal(types(sock).at(-1), 'mic_start');
  h.voice.close();
  assert.equal(h.voice.isOpen, false);
  assert.equal(sock.closed, true);
  assert.equal(sock.closeCode, 1000);
  assert.equal(h.audio.streams[0].track.stopped, true);
  assert.equal(h.audio.contexts[0].state, 'closed');
  assert.deepEqual(h.audio.revoked, [h.audio.created[0].url]);
  await settle();
  assert.equal(h.wake.sentinels[0].released, true);
  assert.equal(h.win.navigator.audioSession.type, 'auto');
  assert.equal(h.timers.pendingCount, 0);
  assert.equal(h.doc.listenerCount('keydown') + h.doc.listenerCount('keyup') + h.win.listenerCount('pagehide'), 0);
  assert.equal(h.voice.root.hidden, true);
  sock.onmessage?.({ data: '{"type":"state"}' });
  assert.equal(h.sockets.length, 1, 'no reconnect after close');
});

test('state frames render sessions, the readback card, recent events and persist mode/backend', async () => {
  const h = harness();
  const sock = await openConnected(h);
  serverSend(sock, {
    type: 'state',
    state: {
      mode: 'handsfree', backend: 'realtime', sessions: [{ name: 'api', state: 'running' }, { title: 'docs', pending_tool: 'AskUserQuestion' }],
      active_draft: { draft_id: 'd-1', session_name: 'api', action_kind: 'message', readback_text: 'run tests', ttl_remaining_s: 3 },
      recent_events: [{ headline: 'build ok', session_name: 'api', created_at: 1 }, { headline: 'risky', tier: 2 }],
    },
  });
  await settle();
  assert.equal(h.win.localStorage.getItem('ws_voice_mode_v1'), 'handsfree');
  assert.equal(h.win.localStorage.getItem('ws_voice_backend_v1'), 'realtime');
  const chips = h.el.sessionsBar.children.map((c) => [c.className, c.textContent]);
  assert.deepEqual(chips, [['vc-sess-chip st-busy', 'api运行中'], ['vc-sess-chip st-question', 'docs提问中']]);
  assert.equal(h.el.draftCard.hidden, false);
  assert.equal(h.el.draftTag.textContent, '待确认复诵');
  assert.equal(h.el.draftTarget.textContent, 'api · 发送指令');
  assert.equal(h.el.draftText.textContent, 'run tests');
  assert.equal(h.el.draftTtl.textContent, '3s');
  const log = h.el.logBox.children;
  assert.deepEqual(log.map((c) => c.className), ['vc-item role-event', 'vc-item role-event tier2']);
  assert.equal(log[1].textContent.startsWith('高危警告 · 高危警告（Tier 2）'), true);
  h.timers.advance(1000);
  assert.equal(h.el.draftTtl.textContent, '2s');
  h.timers.advance(2000);
  assert.equal(h.el.draftTtl.textContent, '已超时');
  // A status update applies mode/backend in memory without persisting them or clearing the draft.
  serverSend(sock, { type: 'status', mode: 'ptt', backend: 'fallback', draft: null });
  assert.equal(h.el.modeButtons.ptt.getAttribute('aria-pressed'), 'true');
  assert.equal(h.el.backendButtons.fallback.getAttribute('aria-pressed'), 'true');
  assert.equal(h.win.localStorage.getItem('ws_voice_mode_v1'), 'handsfree');
  assert.equal(h.win.localStorage.getItem('ws_voice_backend_v1'), 'realtime');
  assert.equal(h.el.draftCard.hidden, false);
  // Hydration happens once; an absent draft keeps the card, an explicit null clears it.
  serverSend(sock, { type: 'state', state: { recent_events: [{ headline: 'again' }] } });
  assert.equal(h.el.logBox.children.length, 2);
  assert.equal(h.el.draftCard.hidden, false);
  serverSend(sock, { type: 'state', state: { active_draft: null } });
  assert.equal(h.el.draftCard.hidden, true);
});

test('commit/cancel go over /ws/voice only; Tier 2 never renders an approve button; send failures are visible', async () => {
  const h = harness();
  const sock = await openConnected(h);
  serverSend(sock, { type: 'draft', draft: { draft_id: 'd-9', status: 'pending', session_name: 'w1', action_kind: 'tier1_allow', readback_text: 'allow Bash' } });
  const commit = button(h.el.draftActs, '同意执行');
  assert.ok(commit && button(h.el.draftActs, '取消'));
  commit.click();
  assert.deepEqual(jsonFrames(sock).at(-1), { type: 'commit_draft', draft_id: 'd-9' });
  assert.equal(h.el.draftCard.hidden, true);
  assert.equal(h.el.logBox.children.at(-1).textContent.includes('已确认复诵'), true);

  serverSend(sock, { type: 'event', event: { kind: 'permission_tier2', session_name: 'w2', headline: 'rm -rf /', approval_id: 'a', id: 'ev-2' } });
  assert.equal(h.el.draftCard.classList.contains('tier2'), true);
  assert.equal(h.el.draftTag.textContent, '高危警告 · Tier 2');
  assert.deepEqual(h.el.draftActs.children.map((b) => b.textContent), ['知道了（关闭警告）']);
  assert.equal(types(sock).at(-1), 'request_state');
  const sentBefore = sock.sent.length;
  h.doc.dispatch('keydown', { key: 'Enter', target: h.el.draftCard });
  assert.equal(sock.sent.length, sentBefore);
  button(h.el.draftActs, '知道了（关闭警告）').click();
  assert.deepEqual(jsonFrames(sock).at(-1), { type: 'cancel_draft', draft_id: 'ev-2' });
  assert.equal(h.el.logBox.children.at(-1).textContent.includes('已收起高危提示'), true);

  // A draft whose status left pending is withdrawn; a non-pending replay cannot be confirmed.
  serverSend(sock, { type: 'draft', draft: { draft_id: 'd-10', status: 'pending', readback_text: 'x' } });
  serverSend(sock, { type: 'draft', draft: { draft_id: 'd-10', status: 'sent' } });
  assert.equal(h.el.draftCard.hidden, true);

  // Disconnected: the click reports that nothing was sent and keeps the card.
  serverSend(sock, { type: 'draft', draft: { draft_id: 'd-11', status: 'pending', readback_text: 'y' } });
  sock.readyState = 3;
  button(h.el.draftActs, '同意执行').click();
  assert.equal(h.el.errMsg.textContent, '语音连接已断开，未发送确认。请重连后再次点击「同意执行」。');
  assert.equal(h.el.draftCard.hidden, false);
  assert.equal(jsonFrames(sock).some((f) => f.draft_id === 'd-11'), false);
});

test('transcripts stream by item id, finalize, and dedupe the echo of a typed text turn', async () => {
  const h = harness();
  const sock = await openConnected(h);
  serverSend(sock, { type: 'transcript', role: 'assistant', delta: 'Hel', item_id: 'r1' });
  serverSend(sock, { type: 'transcript', role: 'assistant', delta: 'lo', item_id: 'r1' });
  const entry = h.el.logBox.children.at(-1);
  assert.equal(entry.classList.contains('streaming'), true);
  serverSend(sock, { type: 'transcript', role: 'assistant', delta: '', item_id: 'r1', final: true });
  assert.equal(entry.classList.contains('streaming'), false);
  assert.equal(entry.children[1].textContent, 'Hello');
  assert.equal(h.el.logBox.children.length, 1);
  h.el.textInput.value = '  status?  ';
  h.el.textForm.dispatch('submit');
  assert.equal(h.el.textInput.value, '');
  assert.deepEqual(jsonFrames(sock).at(-1), { type: 'text', text: 'status?' });
  serverSend(sock, { type: 'transcript', role: 'user', text: 'status?', final: true });
  assert.equal(h.el.logBox.children.length, 2, 'server echo of the typed turn is not duplicated');
  serverSend(sock, { type: 'transcript', role: 'user', text: 'status?', final: true });
  assert.equal(h.el.logBox.children.length, 3, 'only the first echo is swallowed');
  for (let i = 0; i < 130; i++) serverSend(sock, { type: 'transcript', role: 'assistant', text: `t${i}`, final: true });
  assert.equal(h.el.logBox.children.length, VOICE_WIRE.maxLogItems);
});

test('speech plays gapless, audio_end opens the follow-up mic after the buffered tail, then closes it', async () => {
  const h = harness();
  const sock = await openConnected(h);
  serverSend(sock, { type: 'audio_start' });
  assert.equal(h.voice.root.dataset.status, 'speaking');
  sock.receive(new ArrayBuffer(9600));
  sock.receive(new ArrayBuffer(9600));
  const ctx = h.audio.contexts[0];
  assert.deepEqual(ctx.sources.map((s) => Math.round(s.startedAt * 1e6) / 1e6), [0.015, 0.215]);
  assert.equal(h.el.bargeBtn.classList.contains('hot'), true);
  serverSend(sock, { type: 'audio_end', interrupted: false, open_followup_s: 10 });
  assert.equal(types(sock).includes('mic_start'), false, 'the mic waits for the buffered tail (415 ms)');
  h.timers.advance(414);
  assert.equal(types(sock).includes('mic_start'), false);
  h.timers.advance(1);
  await settle();
  assert.equal(types(sock).at(-1), 'mic_start');
  assert.deepEqual(h.audio.gumCalls[0], {
    audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: false, channelCount: 1 }, video: false,
  });
  assert.equal(h.el.followupEl.hidden, false);
  assert.equal(h.el.followupEl.textContent, '追问窗口 10.0s');
  h.timers.advance(5000);
  assert.equal(h.el.followupEl.textContent, '追问窗口 5.0s');
  h.timers.advance(5000);
  assert.equal(types(sock).at(-1), 'mic_stop');
  assert.equal(h.el.followupEl.hidden, true);
});

test('muted overlays never open the follow-up mic (negative control for the follow-up path)', async () => {
  const h = harness();
  const sock = await openConnected(h);
  h.el.muteBtn.click();
  assert.equal(h.el.muteLabel.textContent, '已静音');
  assert.equal(h.el.statusText.textContent, '待命中 · 已静音');
  serverSend(sock, { type: 'audio_end', open_followup_s: 10 });
  h.timers.advance(1000);
  await settle();
  assert.equal(types(sock).includes('mic_start'), false);
  assert.equal(h.audio.gumCalls.length, 0);
});

test('barge-in stops playback, notifies the server and retakes the mic in standby', async () => {
  const h = harness();
  const sock = await openConnected(h);
  sock.receive(new ArrayBuffer(960));
  serverSend(sock, { type: 'clear_audio' });
  assert.equal(h.audio.contexts[0].sources[0].stopped, true);
  sock.receive(new ArrayBuffer(960));
  h.el.bargeBtn.click();
  assert.equal(h.audio.contexts[0].sources[1].stopped, true);
  assert.equal(types(sock).at(-1), 'barge_in');
  await settle();
  assert.equal(types(sock).at(-1), 'mic_start');
});

test('worklet capture streams 40 ms PCM only while sending and unmuted; the meter tracks the level', async () => {
  const h = harness();
  const sock = await openConnected(h);
  h.el.micBtn.click();
  await settle();
  assert.equal(types(sock).at(-1), 'mic_start');
  assert.equal(h.audio.contexts[0].modules.length, 1);
  assert.match(await h.audio.created[0].blob.text(), /registerProcessor\('voice-capture-processor'/);
  const node = h.audio.worklets[0];
  assert.deepEqual(node.options.processorOptions, { targetRate: 24000, chunkSamples: 960 });
  node.port.onmessage({ data: { pcm: new Int16Array(960).buffer, level: 0.5 } });
  assert.equal(binaryFrames(sock).length, 1);
  assert.equal(binaryFrames(sock)[0].byteLength, 1920);
  assert.equal(h.el.meterFill.style.width, '80%');
  h.el.muteBtn.click();
  assert.equal(types(sock).at(-1), 'mic_stop');
  node.port.onmessage({ data: { pcm: new Int16Array(960).buffer, level: 0.2 } });
  assert.equal(binaryFrames(sock).length, 1, 'muted: nothing leaves the device');
  h.el.micBtn.click();
  await settle();
  assert.equal(h.audio.gumCalls.length, 1, 'the live graph is reused');
  assert.equal(types(sock).at(-1), 'mic_start');
  // The OS revoking the microphone ends the track: capture is released and the server told.
  h.audio.streams[0].track.listeners.ended();
  assert.equal(types(sock).at(-1), 'mic_stop');
  assert.equal(h.audio.streams[0].track.stopped, true);
  assert.equal(node.disconnected, true);
});

test('ScriptProcessor fallback resamples 48 kHz input and respects the sending gate', async () => {
  const h = harness({ worklet: false, sampleRate: 48000 });
  const sock = await openConnected(h);
  h.el.micBtn.click();
  await settle();
  const proc = h.audio.contexts[0].processors[0];
  const block = new Float32Array(2048).fill(0.25);
  proc.onaudioprocess({ inputBuffer: { getChannelData: () => block } });
  assert.equal(binaryFrames(sock).length, 1);
  assert.equal(new Int16Array(binaryFrames(sock)[0])[10], (0.25 * 0x7fff) | 0);
  h.el.micBtn.click();
  assert.equal(types(sock).at(-1), 'mic_stop');
  proc.onaudioprocess({ inputBuffer: { getChannelData: () => block } });
  assert.equal(binaryFrames(sock).length, 1);
  assert.equal(h.el.meterFill.style.width, '0%');
});

test('microphone denial and missing transport surface visibly without sending mic_start', async () => {
  const h = harness();
  h.voice.open();
  h.el.micBtn.click();
  await settle();
  assert.deepEqual(h.notices, ['语音连接尚未就绪']);
  const sock = h.sockets[0];
  sock.open();
  await settle();
  h.audio.gumError = Object.assign(new Error('denied'), { name: 'NotAllowedError' });
  h.el.micBtn.click();
  await settle();
  assert.equal(h.el.errMsg.textContent, '麦克风权限被拒绝，请在浏览器设置中允许麦克风。');
  assert.equal(h.el.errBar.hidden, false);
  assert.equal(types(sock).includes('mic_start'), false);
  h.audio.gumError = new Error('busy device');
  h.el.micBtn.click();
  await settle();
  assert.equal(h.el.errMsg.textContent, '无法打开麦克风：busy device');
});

test('mode/backend switches send set_mode; handsfree opens the mic, standby closes it', async () => {
  const h = harness();
  const sock = await openConnected(h);
  h.el.modeButtons.handsfree.click();
  await settle();
  assert.deepEqual(jsonFrames(sock).filter((f) => f.type === 'set_mode').at(-1), { type: 'set_mode', mode: 'handsfree', backend: 'auto' });
  assert.equal(types(sock).at(-1), 'mic_start');
  assert.equal(h.win.localStorage.getItem('ws_voice_mode_v1'), 'handsfree');
  h.el.backendButtons.realtime.click();
  assert.deepEqual(jsonFrames(sock).at(-1), { type: 'set_mode', mode: 'handsfree', backend: 'realtime' });
  h.el.modeButtons.standby.click();
  assert.deepEqual(types(sock).slice(-2), ['set_mode', 'mic_stop']);
  const count = sock.sent.length;
  h.el.modeButtons.standby.click();
  assert.equal(sock.sent.length, count, 'reselecting the current mode is a no-op');
  serverSend(sock, { type: 'status', state: 'thinking', realtime_active: true });
  assert.equal(h.el.providerBadge.textContent, 'Realtime');
  assert.equal(h.el.statusText.textContent, '思考中');
});

test('keyboard: Space is push-to-talk in ptt and barge-in while speaking; Escape closes and syncs the host', async () => {
  const h = harness({ prefs: { ws_voice_mode_v1: 'ptt' } });
  const sock = await openConnected(h);
  const key = (type, extra = {}) => h.doc.dispatch(type, { code: 'Space', key: ' ', target: h.doc.body, ...extra });
  assert.equal(key('keydown', { isComposing: true }).defaultPrevented, false);
  await settle();
  assert.equal(types(sock).includes('mic_start'), false, 'IME composition does not start push-to-talk');
  key('keydown');
  await settle();
  assert.equal(types(sock).at(-1), 'mic_start');
  key('keydown', { repeat: true });
  key('keyup');
  assert.equal(types(sock).at(-1), 'mic_stop');
  h.el.micBtn.dispatch('pointerdown', { button: 0, pointerId: 4 });
  await settle();
  assert.equal(types(sock).at(-1), 'mic_start');
  h.el.micBtn.dispatch('pointercancel', { pointerId: 4 });
  assert.equal(types(sock).at(-1), 'mic_stop');
  const input = h.doc.createElement('input');
  const before = sock.sent.length;
  key('keydown', { target: input });
  assert.equal(sock.sent.length, before, 'typing in an input is not push-to-talk');
  serverSend(sock, { type: 'audio_start' });
  key('keydown');
  assert.equal(types(sock).at(-1), 'barge_in');
  h.doc.dispatch('keydown', { key: 'Escape', target: h.doc.body });
  assert.equal(h.voice.isOpen, false);
  assert.deepEqual(h.closes, [true]);
  assert.equal(sock.closed, true);
});

test('hidden page releases the lock and mic and never reconnects; visible again reconnects at once', async () => {
  const h = harness();
  const sock = await openConnected(h);
  h.el.micBtn.click();
  await settle();
  h.doc.visibilityState = 'hidden';
  h.doc.dispatch('visibilitychange');
  await settle();
  assert.equal(types(sock).at(-1), 'mic_stop');
  assert.equal(h.audio.streams[0].track.stopped, true);
  assert.equal(h.wake.sentinels[0].released, true);
  sock.serverClose(1006);
  h.timers.advance(60000);
  assert.equal(h.sockets.length, 1);
  h.doc.visibilityState = 'visible';
  h.doc.dispatch('visibilitychange');
  assert.equal(h.sockets.length, 2);
  assert.equal(h.wake.requests, 2);
  h.win.dispatch('pagehide');
  assert.equal(h.voice.isOpen, false);
  assert.deepEqual(h.closes, [true]);
  assert.equal(h.sockets[1].closed, true);
});

test('close code 4401 latches auth expiry: visible error, no reconnect, host hook called once', async () => {
  const h = harness();
  const sock = await openConnected(h);
  sock.serverClose(4401);
  assert.equal(h.el.connText.textContent, '需重新登录');
  assert.equal(h.el.errMsg.textContent, '登录已过期，请重新登录后再使用语音副驾。');
  assert.equal(h.voice.root.dataset.status, 'error');
  assert.deepEqual(h.authExpired, [true]);
  h.timers.advance(60000);
  h.el.reconnBtn.click();
  h.doc.dispatch('visibilitychange');
  assert.equal(h.sockets.length, 1);
  // Negative control: an ordinary drop does reconnect.
  const h2 = harness();
  const sock2 = await openConnected(h2);
  sock2.serverClose(1006);
  assert.equal(h2.el.connText.textContent, '已断开');
  assert.equal(h2.el.reconnBtn.hidden, false);
  h2.timers.advance(1000);
  assert.equal(h2.sockets.length, 2);
});

test('server errors, failed action results and dismissed approvals are surfaced or resynced', async () => {
  const h = harness();
  const sock = await openConnected(h);
  serverSend(sock, { type: 'action_result', result: { ok: false, error: 'session gone' } });
  assert.equal(h.el.errMsg.textContent, 'session gone');
  h.el.errBar.children[1].click();
  assert.equal(h.el.errBar.hidden, true);
  serverSend(sock, { type: 'error', message: 'TTS failed' });
  assert.equal(h.el.errMsg.textContent, 'TTS failed');
  assert.equal(h.el.logBox.children.at(-1).className, 'vc-item role-event tier2');
  serverSend(sock, { type: 'approval_dismissed', approval_ids: ['a'] });
  assert.equal(types(sock).at(-1), 'request_state');
  h.el.syncBtn.click();
  assert.equal(types(sock).at(-1), 'request_state');
  serverSend(sock, { type: 'event', event: { kind: 'notify', headline: 'x', sessions: [{ name: 'n' }] } });
  assert.equal(h.el.sessionsBar.textContent, 'n在线');
});

// ── shell integration ───────────────────────────────────────────────────
test('workspace shell mounts the voice overlay without connecting; the toggle opens it and close tears down', async (t) => {
  const doc = createFakeDocument();
  for (const id of ['optional-panels', 'voice-panel', 'toggle-voice']) doc.register(id, id.startsWith('toggle') ? 'button' : 'section');
  const win = createFakeWindow({ document: doc });
  const paths = [];
  const sockets = [];
  const api = createApiClient({ fetchImpl: async (path) => { paths.push(String(path)); return jsonResponse({}); } });
  const shell = await createWorkspaceShell({
    document: doc,
    window: win,
    api,
    capabilities: { bundles: ['voice'] },
    renderers: {},
    socketFactory: (url) => { const s = createFakeWebSocket(url); sockets.push(s); return s; },
    watchFactory: () => ({ addEventListener() {}, removeEventListener() {}, close() {} }),
  });
  const voice = shell.mountedViews.get('voice');
  assert.equal(typeof voice?.open, 'function');
  const voiceSockets = () => sockets.filter((s) => s.url.endsWith('/ws/voice'));
  assert.equal(voiceSockets().length, 0, 'mounting never connects');
  assert.equal(doc.head.querySelectorAll('link[data-voice-css]').length, 1);
  doc.getElementById('toggle-voice').click();
  assert.equal(doc.getElementById('voice-panel').hidden, false);
  assert.equal(voice.isOpen, true);
  const sock = voiceSockets()[0];
  sock.open();
  assert.deepEqual(jsonFrames(sock)[0], { type: 'hello', client: 'web', mode: 'standby', backend: 'auto' });
  voice.elements.head.children[0].click();
  assert.equal(voice.isOpen, false);
  assert.equal(doc.getElementById('voice-panel').hidden, true);
  assert.equal(sock.closed, true);
  doc.getElementById('toggle-voice').click();
  assert.equal(voiceSockets().length, 2);
  shell.dispose();
  assert.equal(voiceSockets()[1].closed, true);
  assert.equal(doc.getElementById('voice-panel').children.length, 0);
  assert.equal(paths.some((p) => p.includes('/api/voice')), false, 'the legacy client issues no HTTP voice requests');
});
