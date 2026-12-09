// Device resources of the voice overlay: the single AudioContext (24 kHz requested, any rate
// accepted), the iOS/Bluetooth audio session category and the screen WakeLock. Every resource is
// created on demand and released by close()/release(); nothing is touched at import time.
import { VOICE_WIRE } from './session.js';

/**
 * AudioContext owner shared by capture and playback. ensure() creates or resumes the context and
 * returns null when Web Audio is unavailable; close() releases it. setSessionType() follows the
 * native order: 'play-and-record' before the mic opens, 'playback' while only listening, 'auto'
 * once the overlay is closed.
 */
export function createAudioEngine({ AudioContextCtor = null, navigator: nav = null } = {}) {
  let ctx = null;

  function resumeIfSuspended(target) {
    if (target.state === 'suspended') {
      try { target.resume().catch(() => {}); } catch {}
    }
  }

  function ensure() {
    if (ctx && ctx.state !== 'closed') {
      resumeIfSuspended(ctx);
      return ctx;
    }
    if (typeof AudioContextCtor !== 'function') return null;
    try {
      // Browsers that ignore the rate hint return 44.1/48 kHz; capture resamples to 24 kHz.
      ctx = new AudioContextCtor({ sampleRate: VOICE_WIRE.sampleRate });
    } catch {
      try { ctx = new AudioContextCtor(); } catch { ctx = null; return null; }
    }
    resumeIfSuspended(ctx);
    return ctx;
  }

  function close() {
    const closing = ctx;
    ctx = null;
    if (!closing) return;
    try { closing.close().catch(() => {}); } catch {}
  }

  function setSessionType(type) {
    try {
      const session = nav && nav.audioSession;
      if (session && 'type' in session && session.type !== type) session.type = type;
    } catch {}
  }

  return {
    get context() { return ctx && ctx.state !== 'closed' ? ctx : null; },
    ensure,
    close,
    setSessionType,
  };
}

/**
 * Screen WakeLock held while the overlay is open and visible. request() is idempotent and drops
 * a sentinel granted after the overlay closed; onChange(held) repaints the badge.
 */
export function createWakeLock({ navigator: nav = null, isOpen, isHidden, onChange = () => {} } = {}) {
  let sentinel = null;
  let inFlight = false;

  async function request() {
    if (!isOpen() || isHidden() || sentinel || inFlight) return;
    const api = nav && nav.wakeLock;
    if (!api || typeof api.request !== 'function') {
      onChange(false);
      return;
    }
    inFlight = true;
    try {
      const granted = await api.request('screen');
      if (!isOpen()) {
        try { await granted.release(); } catch {}
        return;
      }
      sentinel = granted;
      granted.addEventListener?.('release', () => {
        if (sentinel === granted) sentinel = null;
        onChange(sentinel !== null);
      });
    } catch {
      sentinel = null;
    } finally {
      inFlight = false;
      onChange(sentinel !== null);
    }
  }

  async function release() {
    const held = sentinel;
    sentinel = null;
    onChange(false);
    if (!held) return;
    try { await held.release(); } catch {}
  }

  return {
    get held() { return sentinel !== null; },
    request,
    release,
  };
}
