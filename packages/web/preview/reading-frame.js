// Parent side of the isolated-view frame helper (framehelper.js): validates and dispatches the frame's
// messages for the current document generation, tracks the reported reading anchor, and drives
// navigate-to-block requests with acknowledgement.
import { validateFrameMessage } from './reload.js';
import { mdResolve } from './doc-view.js';

const GOTO_TIMEOUT_MS = 1000;
const OPEN_THROTTLE_MS = 2000;
const GOTO_SIG_LIMIT = 120;

function frameGeneration(frame) {
  const raw = frame?.getAttribute?.('data-generation');
  return typeof raw === 'string' && /^\d+$/.test(raw) ? Number(raw) : null;
}

/**
 * Create the frame channel. `getFrame()` returns the live sandboxed `<iframe>` whose
 * `data-generation` names the committed document; callbacks receive projected, validated payloads.
 */
export function createFrameChannel({
  getFrame,
  getDocumentRel = () => null,
  timers = globalThis,
  now = () => Date.now(),
  onReady = null,
  onPosition = null,
  onGesture = null,
  onOpenLink = null,
  onExternal = null,
  onSelection = null,
} = {}) {
  if (typeof getFrame !== 'function') throw new TypeError('Expected a frame accessor.');
  let boundGeneration = null;
  let readyGeneration = null;
  let position = null;
  let seq = 0;
  let lastOpenAt = -Infinity;
  let disposed = false;
  const waiters = new Map();

  function finishAll() {
    for (const finish of [...waiters.values()]) finish(false);
  }

  function bind(generation) {
    if (generation === boundGeneration) return;
    boundGeneration = generation;
    readyGeneration = null;
    position = null;
    finishAll();
  }

  function post(message) {
    const target = getFrame()?.contentWindow;
    if (!target || typeof target.postMessage !== 'function') return false;
    // An opaque-origin document can only be addressed with the wildcard target origin.
    target.postMessage({ ws: 'fh', ...message }, '*');
    return true;
  }

  function isReady() {
    const generation = frameGeneration(getFrame());
    return !disposed && generation !== null && generation === boundGeneration && readyGeneration === generation;
  }

  function handleMessage(event) {
    if (disposed) return false;
    const frame = getFrame();
    const generation = frameGeneration(frame);
    if (!frame?.contentWindow || generation === null) return false;
    bind(generation);
    const verdict = validateFrameMessage(event, {
      expectedSource: frame.contentWindow, expectedGeneration: generation, readyGeneration,
    });
    if (!verdict.valid) return false;
    const message = verdict.payload;
    switch (message.t) {
      case 'ready':
        readyGeneration = generation;
        position = null;
        post({ t: 'measure' });
        onReady?.(message);
        break;
      case 'pos':
        position = { b: message.b, rel: message.rel, sig: message.sig };
        onPosition?.({ ...position }, message.source);
        break;
      case 'gesture':
        onGesture?.();
        break;
      case 'goto_ack':
        waiters.get(message.id)?.(message.ok);
        break;
      case 'ext':
        onExternal?.(message.url);
        break;
      case 'open': {
        const at = now();
        if (at - lastOpenAt < OPEN_THROTTLE_MS) break;
        lastOpenAt = at;
        const base = getDocumentRel();
        const target = typeof base === 'string' && base ? mdResolve(base, message.rel) : null;
        if (target) onOpenLink?.(target, target.split('/').pop());
        break;
      }
      default:
        onSelection?.(message);
    }
    return true;
  }

  /** Ask the frame to scroll to `{b, rel}` or `{sig, rel}`; resolves true only on a positive ack. */
  function goto(anchor) {
    if (!isReady() || !anchor || typeof anchor !== 'object') return Promise.resolve(false);
    const request = Number.isSafeInteger(anchor.b) && anchor.b >= 0
      ? { b: anchor.b, rel: Number(anchor.rel) || 0 }
      : typeof anchor.sig === 'string' && anchor.sig ? { sig: anchor.sig.slice(0, GOTO_SIG_LIMIT), rel: Number(anchor.rel) || 0 }
        : null;
    if (!request) return Promise.resolve(false);
    return new Promise((resolve) => {
      const id = ++seq;
      const finish = (ok) => {
        timers.clearTimeout(timer);
        waiters.delete(id);
        resolve(ok === true);
      };
      const timer = timers.setTimeout(() => finish(false), GOTO_TIMEOUT_MS);
      waiters.set(id, finish);
      if (!post({ t: 'goto', id, ...request })) finish(false);
    });
  }

  function reset() {
    boundGeneration = null;
    readyGeneration = null;
    position = null;
    finishAll();
  }

  function dispose() {
    reset();
    disposed = true;
  }

  return {
    get ready() { return isReady(); },
    get position() { return isReady() && position ? { ...position } : null; },
    handleMessage,
    goto,
    measure: () => isReady() && post({ t: 'measure' }),
    reset,
    dispose,
  };
}
