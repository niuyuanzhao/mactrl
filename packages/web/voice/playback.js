// Gapless playback of server speech: each binary frame (24 kHz mono PCM16 LE) becomes one
// AudioBufferSourceNode scheduled right after the previous one; clear() stops everything at once
// (barge-in, clear_audio, close).
import { VOICE_WIRE } from './session.js';

/** Decode PCM16 LE bytes to [-1, 1] floats; a trailing odd byte is ignored, < 2 bytes yields null. */
export function decodePcm16(arrayBuffer) {
  if (!(arrayBuffer instanceof ArrayBuffer) || arrayBuffer.byteLength < 2) return null;
  const usable = arrayBuffer.byteLength - (arrayBuffer.byteLength % 2);
  const view = new DataView(arrayBuffer, 0, usable);
  const out = new Float32Array(usable >> 1);
  for (let i = 0; i < out.length; i++) {
    const s = view.getInt16(i * 2, true);
    out[i] = s < 0 ? s / 32768 : s / 32767;
  }
  return out;
}

/**
 * Scheduler over the engine's AudioContext. `serverSpeaking` mirrors audio_start/audio_end so the
 * queue is only considered drained after the server ended the turn; onChange() repaints.
 */
export function createPcmPlayer({ engine, onChange = () => {} } = {}) {
  const sources = new Set();
  let nextTime = 0;
  let scheduledCtx = null;
  let serverSpeaking = false;

  function schedule(arrayBuffer) {
    const samples = decodePcm16(arrayBuffer);
    if (!samples) return false;
    const ctx = engine.ensure();
    if (!ctx) return false;
    if (scheduledCtx !== ctx) {
      scheduledCtx = ctx;
      nextTime = 0;
    }
    let buf;
    try {
      buf = ctx.createBuffer(1, samples.length, VOICE_WIRE.sampleRate);
    } catch {
      return false;
    }
    buf.getChannelData(0).set(samples);
    const src = ctx.createBufferSource();
    src.buffer = buf;
    src.connect(ctx.destination);
    const now = ctx.currentTime;
    const startAt = nextTime > now + 0.004 ? nextTime : now + 0.015;
    nextTime = startAt + buf.duration;
    sources.add(src);
    src.onended = () => {
      sources.delete(src);
      try { src.disconnect(); } catch {}
      if (sources.size === 0 && !serverSpeaking) {
        nextTime = 0;
        onChange();
      }
    };
    try {
      src.start(startAt);
    } catch {
      sources.delete(src);
    }
    onChange();
    return true;
  }

  function clear() {
    serverSpeaking = false;
    for (const src of sources) {
      try {
        src.onended = null;
        src.stop(0);
      } catch {}
      try { src.disconnect(); } catch {}
    }
    sources.clear();
    nextTime = 0;
    onChange();
  }

  /** Milliseconds of already scheduled audio still to play (0 when idle). */
  function remainingMs() {
    const ctx = engine.context;
    if (!ctx || ctx !== scheduledCtx || !(nextTime > ctx.currentTime)) return 0;
    return Math.round((nextTime - ctx.currentTime) * 1000);
  }

  return {
    get playing() { return serverSpeaking || sources.size > 0; },
    get serverSpeaking() { return serverSpeaking; },
    set serverSpeaking(value) { serverSpeaking = Boolean(value); },
    schedule,
    clear,
    remainingMs,
  };
}
