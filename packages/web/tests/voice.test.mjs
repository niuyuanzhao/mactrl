// Regression tests for Wave 4A2 voice reducer (#6) and capture generation fencing.
import assert from 'node:assert/strict';
import test from 'node:test';
import { createAudioCapture } from '../voice/capture.js';
import { reduceVoiceIntent } from '../voice/session.js';
import { createVoiceController } from '../voice/controller.js';
import { createFakeDocument, createFakeTimers, createFakeWebSocket, createFakeWindow, tick } from './helpers/fake-dom.mjs';

test('reduceVoiceIntent fences capture permission races, follow-up guard, and hidden/close transitions', () => {
  const base = {
    open: true, mode: 'ptt', backend: 'auto', muted: false, socketOpen: true,
    capturePhase: 'off', captureGen: 0, pttPressed: false, pttPointerId: null,
    followupPhase: 'idle', followupEndsAt: 0,
  };
  const down = reduceVoiceIntent(base, { type: 'ptt_down', pointerId: 7 });
  assert.equal(down.next.capturePhase, 'requested');
  assert.equal(down.next.captureGen, 1);
  assert.deepEqual(down.effects.at(-1), { type: 'capture', generation: 1 });
  const pending = reduceVoiceIntent(down.next, { type: 'set_mode', mode: 'handsfree' });
  assert.equal(pending.next.captureGen, 1);
  assert.equal(pending.effects.some((e) => e.type === 'capture'), false, 'a pending permission request is reused');

  // Releasing PTT while getUserMedia is still awaiting advances captureGen and cancels mic start.
  const up = reduceVoiceIntent(down.next, { type: 'ptt_up', pointerId: 7 });
  assert.equal(up.next.capturePhase, 'off');
  assert.equal(up.next.captureGen, 2);
  assert.deepEqual(up.effects, [{ type: 'invalidate_capture', generation: 2 }, { type: 'meter_zero' }],
    'release fences the pending grant without sending mic_stop');

  // Late capture_ready from generation 1 is ignored.
  const late = reduceVoiceIntent(up.next, { type: 'capture_ready', generation: 1 });
  assert.equal(late.next.capturePhase, 'off');
  assert.deepEqual(late.effects, []);

  // Follow-up arms guard when playback tail > 40ms, then opens mic only when guard elapses unmuted.
  const armed = reduceVoiceIntent(up.next, { type: 'audio_end', followupSeconds: 5, remainingMs: 300, now: 1000 });
  assert.equal(armed.next.followupPhase, 'armed');
  assert.deepEqual(armed.effects, [{ type: 'followup_guard', delayMs: 300, seconds: 5 }]);
  const muted = reduceVoiceIntent(armed.next, { type: 'toggle_mute' });
  const afterGuard = reduceVoiceIntent(muted.next, { type: 'followup_guard_elapsed', seconds: 5, now: 1300 });
  assert.equal(afterGuard.next.capturePhase, 'off');
  assert.deepEqual(afterGuard.effects, []);
});

test('ensureCapture disposes obsolete MediaStream tracks when invalidated during getUserMedia', async () => {
  let stopped = 0;
  const grant = Promise.withResolvers();
  const fakeStream = {
    getTracks: () => [{ stop() { stopped++; } }],
    getAudioTracks: () => [{ addEventListener() {}, stop() { stopped++; } }],
  };
  let sessionType = 'auto';
  const capture = createAudioCapture({
    engine: { context: null, ensure: () => null, setSessionType: (t) => { sessionType = t; } },
    getUserMedia: () => grant.promise,
    isOpen: () => true,
    isSending: () => false,
    onChunk: () => {},
  });
  const pending = capture.ensureCapture(1);
  // PTT release or visibility change invalidates generation 1 before getUserMedia resolves.
  capture.invalidate(2);
  grant.resolve(fakeStream);
  assert.equal(await pending, false);
  assert.equal(stopped, 1, 'obsolete tracks are stopped immediately');
  assert.equal(capture.hasStream, false);
  assert.equal(sessionType, 'playback');
});

test('voice controller does not send mic_start when PTT releases during permission acquisition', async () => {
  const doc = createFakeDocument();
  const win = createFakeWindow({ document: doc });
  const timers = createFakeTimers();
  const sockets = [];
  const grant = Promise.withResolvers();
  let stopped = 0;
  const fakeStream = {
    getTracks: () => [{ stop() { stopped++; } }],
    getAudioTracks: () => [{ addEventListener() {}, stop() { stopped++; } }],
  };
  const ctl = createVoiceController({
    document: doc, window: win, url: 'ws://h/ws/voice',
    socketFactory: (u) => { const s = createFakeWebSocket(u); sockets.push(s); return s; },
    AudioContextCtor: class { constructor() { this.state = 'running'; this.destination = {}; } resume() { return Promise.resolve(); } createMediaStreamSource() { return { connect() {}, disconnect() {} }; } createGain() { return { gain: { value: 0 }, connect() {}, disconnect() {} }; } createScriptProcessor() { return { connect() {}, disconnect() {} }; } close() {} },
    getUserMedia: () => grant.promise,
    setTimer: timers.setTimeout, clearTimer: timers.clearTimeout,
    setRepeat: timers.setInterval, clearRepeat: timers.clearInterval,
    now: () => timers.now,
  });
  ctl.open();
  sockets[0].open();
  ctl.elements.modeButtons.ptt.click();
  assert.equal(doc.dispatch('keydown', { code: 'Space', target: doc.body }).defaultPrevented, true);
  // Release Space before getUserMedia resolves.
  assert.equal(doc.dispatch('keyup', { code: 'Space', target: doc.body }).defaultPrevented, true);
  grant.resolve(fakeStream);
  await tick();
  await tick();
  const sent = sockets[0].sent.map((raw) => JSON.parse(raw).type);
  assert.equal(sent.includes('mic_start'), false, 'released PTT press must never emit mic_start');
  assert.equal(ctl.elements.micBtn.getAttribute('aria-pressed'), 'false', 'the released mic is not live');
  assert.equal(stopped, 1, 'obsolete mic track is disposed');
  ctl.close();
});
