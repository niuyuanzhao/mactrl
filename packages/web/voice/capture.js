// Microphone capture: getUserMedia -> AudioWorklet (fallback ScriptProcessor) -> linear resampling
// to 24 kHz -> 40 ms Int16 chunks. Generation-fenced so obsolete permission grants never attach.
import { VOICE_WIRE } from './session.js';
import { VOICE_STRINGS as S } from './strings.js';

const PROCESSOR_NAME = 'voice-capture-processor';
const MIC_CONSTRAINTS = Object.freeze({
  audio: Object.freeze({ echoCancellation: true, noiseSuppression: true, autoGainControl: false, channelCount: 1 }),
  video: false,
});

/**
 * Streaming linear resampler + PCM16 chunker. push(float32 block) records peak, resamples
 * inputRate -> targetRate, and emits Int16Array(chunkSamples) + peak. Serialized into worklet.
 */
export function createPcmChunker({ inputRate, targetRate, chunkSamples, emit }) {
  const ratio = inputRate / targetRate;
  const passthrough = Math.abs(ratio - 1) < 1e-6;
  let srcPos = 0;
  let prevSample = 0;
  let hasPrev = false;
  let out = new Int16Array(chunkSamples);
  let outIdx = 0;
  let peak = 0;

  function put(sample) {
    const s = sample > 1 ? 1 : sample < -1 ? -1 : sample;
    out[outIdx++] = s < 0 ? (s * 0x8000) | 0 : (s * 0x7fff) | 0;
    if (outIdx >= chunkSamples) {
      const pcm = out;
      const level = peak;
      out = new Int16Array(chunkSamples);
      outIdx = 0;
      peak = 0;
      emit(pcm, level);
    }
  }

  function push(block) {
    const n = block.length;
    if (!n) return;
    for (let i = 0; i < n; i++) {
      const a = Math.abs(block[i]);
      if (a > peak) peak = a;
    }
    if (passthrough) {
      for (let i = 0; i < n; i++) put(block[i]);
    } else {
      let pos = srcPos;
      while (pos < n - 1) {
        const i0 = Math.floor(pos);
        const s0 = i0 < 0 ? (hasPrev ? prevSample : block[0]) : block[i0];
        put(s0 + (block[i0 + 1] - s0) * (pos - i0));
        pos += ratio;
      }
      srcPos = pos - n;
    }
    prevSample = block[n - 1];
    hasPrev = true;
  }

  return { push };
}

/** AudioWorklet module source: wraps createPcmChunker and posts transferable chunks. */
export function buildCaptureWorkletSource() {
  return `const createPcmChunker = ${createPcmChunker.toString()};
class VoiceCaptureProcessor extends AudioWorkletProcessor {
  constructor(options) {
    super();
    const opts = (options && options.processorOptions) || {};
    this.chunker = createPcmChunker({
      inputRate: sampleRate,
      targetRate: opts.targetRate || ${VOICE_WIRE.sampleRate},
      chunkSamples: opts.chunkSamples || ${VOICE_WIRE.chunkSamples},
      emit: (pcm, level) => this.port.postMessage({ pcm: pcm.buffer, level }, [pcm.buffer]),
    });
  }
  process(inputs) {
    const input = inputs && inputs[0];
    if (input && input[0] && input[0].length) this.chunker.push(input[0]);
    return true;
  }
}
registerProcessor('${PROCESSOR_NAME}', VoiceCaptureProcessor);
`;
}

const stopTracks = (stream) => { for (const track of stream.getTracks()) try { track.stop(); } catch {} };

/**
 * Capture graph owner. `ensureCapture(generation)` resolves true once the mic graph is live for
 * that generation; obsolete grants are immediately stopped and return false.
 */
export function createAudioCapture({
  engine, getUserMedia = null, AudioWorkletNodeCtor = null, BlobCtor = null, URLApi = null,
  isOpen, isSending, onChunk, onLevel = () => {}, onTrackEnded = () => {}, onError = () => {},
} = {}) {
  let stream = null;
  let source = null;
  let node = null;
  let silentGain = null;
  let workletUrl = '';
  let workletCtx = null;
  let pending = null;
  let activeGeneration = 0;

  async function attachWorklet(ctx, stillCurrent) {
    if (!ctx.audioWorklet || typeof AudioWorkletNodeCtor !== 'function' || !BlobCtor || !URLApi) return false;
    try {
      if (workletCtx !== ctx) {
        if (workletUrl) try { URLApi.revokeObjectURL(workletUrl); } catch {}
        workletUrl = URLApi.createObjectURL(new BlobCtor([buildCaptureWorkletSource()], { type: 'application/javascript' }));
        await ctx.audioWorklet.addModule(workletUrl);
        workletCtx = ctx;
      }
      if (!stillCurrent() || !source || !silentGain) return false;
      const worklet = new AudioWorkletNodeCtor(ctx, PROCESSOR_NAME, {
        numberOfInputs: 1, numberOfOutputs: 1, channelCount: 1,
        processorOptions: { targetRate: VOICE_WIRE.sampleRate, chunkSamples: VOICE_WIRE.chunkSamples },
      });
      worklet.port.onmessage = ({ data: msg }) => { if (msg?.pcm) onChunk(msg.pcm, msg.level || 0); };
      source.connect(worklet);
      worklet.connect(silentGain);
      node = worklet;
      return true;
    } catch { return false; }
  }

  function attachScriptProcessor(ctx) {
    const chunker = createPcmChunker({
      inputRate: ctx.sampleRate || 48000, targetRate: VOICE_WIRE.sampleRate, chunkSamples: VOICE_WIRE.chunkSamples,
      emit: (pcm, level) => onChunk(pcm.buffer, level),
    });
    const proc = ctx.createScriptProcessor(2048, 1, 1);
    proc.onaudioprocess = (ev) => {
      if (!isSending()) { onLevel(0); return; }
      chunker.push(ev.inputBuffer.getChannelData(0));
    };
    source.connect(proc);
    proc.connect(silentGain);
    node = proc;
  }

  const abortGrant = (granted) => { stopTracks(granted); engine.setSessionType(isOpen() ? 'playback' : 'auto'); return false; };

  async function build(generation) {
    const stillCurrent = () => generation === activeGeneration && isOpen();
    const live = engine.context;
    if (stream && node && live) {
      if (live.state === 'suspended') try { await live.resume(); } catch {}
      return stillCurrent();
    }
    if (typeof getUserMedia !== 'function') { onError(S.micUnsupported); return false; }
    engine.setSessionType('play-and-record');
    let granted;
    try {
      granted = await getUserMedia(MIC_CONSTRAINTS);
    } catch (e) {
      engine.setSessionType(isOpen() ? 'playback' : 'auto');
      if (generation === activeGeneration) {
        onError(e?.name === 'NotAllowedError' ? S.micDenied : S.micFailed(e?.message || S.unknownError));
      }
      return false;
    }
    if (!stillCurrent()) return abortGrant(granted);
    const ctx = engine.ensure();
    if (!ctx) { onError(S.webAudioUnsupported); return abortGrant(granted); }
    if (ctx.state === 'suspended') try { await ctx.resume(); } catch {}
    if (!stillCurrent()) return abortGrant(granted);
    stream = granted;
    for (const track of granted.getAudioTracks()) {
      track.addEventListener('ended', () => { if (stream === granted) onTrackEnded(); });
    }
    source = ctx.createMediaStreamSource(granted);
    silentGain = ctx.createGain();
    silentGain.gain.value = 0;
    silentGain.connect(ctx.destination);
    if (await attachWorklet(ctx, stillCurrent)) return stillCurrent();
    if (!stillCurrent()) { teardown(); return false; }
    try { attachScriptProcessor(ctx); } catch { teardown(); onError(S.captureNodeFailed); return false; }
    return stillCurrent();
  }

  /** Ensure the capture graph runs for `generation`; obsolete permission grants are disposed. */
  function ensureCapture(generation = activeGeneration + 1) {
    if (pending && generation === activeGeneration) return pending;
    activeGeneration = generation;
    const flight = build(generation).finally(() => { if (pending === flight) pending = null; });
    return (pending = flight);
  }

  /** Advance generation to fence any in-flight getUserMedia without dropping an active stream. */
  function invalidate(nextGeneration = activeGeneration + 1) {
    activeGeneration = Math.max(activeGeneration + 1, nextGeneration);
  }

  /** Release the mic and capture nodes (keeps AudioContext and loaded worklet). */
  function teardown() {
    activeGeneration++;
    if (node) {
      try {
        if (node.port) node.port.onmessage = null;
        if ('onaudioprocess' in node) node.onaudioprocess = null;
        node.disconnect();
      } catch {}
      node = null;
    }
    if (source) { try { source.disconnect(); } catch {} source = null; }
    if (silentGain) { try { silentGain.disconnect(); } catch {} silentGain = null; }
    if (stream) { stopTracks(stream); stream = null; }
    engine.setSessionType(isOpen() ? 'playback' : 'auto');
  }

  /** Full release before the AudioContext closes: also revokes the worklet module URL. */
  function dispose() {
    teardown();
    if (workletUrl) { try { URLApi.revokeObjectURL(workletUrl); } catch {} workletUrl = ''; }
    workletCtx = null;
  }

  return {
    get hasStream() { return stream !== null; },
    get generation() { return activeGeneration; },
    ensure: ensureCapture, ensureCapture, invalidate, teardown, dispose,
  };
}
