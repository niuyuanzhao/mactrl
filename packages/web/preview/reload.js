import { createPreparedTransaction } from '../shared/ui.js';

/** Coordinate offscreen preview preparation and latest-intent document open/reload transactions. */
export function createPreviewReloadController({ onCommit, onDispose } = {}) {
  const transaction = createPreparedTransaction();
  async function reload({ prepare, beforePrepare, commit, version, metadata, signal } = {}) {
    if (typeof prepare !== 'function' || typeof version !== 'string' || !version || typeof metadata !== 'string' || !metadata) {
      throw new TypeError('Expected prepare, document version, and metadata token.');
    }
    let rejection;
    const outcome = await transaction.run({
      signal,
      async prepare(context) {
        const { generation, signal, previous } = context;
        let artifact;
        const stage = (value) => {
          if (value === previous && value != null) throw new Error('Cannot stage the active artifact.');
          if (artifact !== undefined && artifact !== value) throw new Error('Only one artifact may be staged.');
          return artifact = value;
        };
        try {
          if (beforePrepare && await beforePrepare({ intent: generation, isCurrent: () => !signal.aborted }) === false) {
            rejection = { status: 'superseded' };
          } else {
            signal.throwIfAborted();
            const value = await prepare({ ...context, stage });
            if (value !== undefined) stage(value);
          }
        } catch (error) { rejection = { status: 'failed', error }; }
        return artifact;
      },
      verify: (artifact, { generation }) => !rejection && artifact?.generation === generation && artifact.version === version && artifact.metadata === metadata,
      commit(artifact, context) {
        const result = commit?.(artifact, context);
        return typeof result?.then === 'function' ? result : onCommit?.(artifact, { ...context });
      },
      dispose(artifact) {
        if (artifact != null && artifact !== transaction.active) return onDispose ? onDispose(artifact) : artifact.dispose?.();
      },
    });
    return outcome.status === 'rejected' && rejection ? { ...outcome, ...rejection } : outcome;
  }
  return Object.defineProperty({ reload, openOrReload: reload, cancel: transaction.cancel },
    'active', Object.getOwnPropertyDescriptor(transaction, 'active'));
}

const FRAME_TAG = 'fh';
const FRAME_SIG_LIMIT = 120;
const FRAME_TEXT_LIMIT = 4000;
const RECT_KEYS = Object.freeze(['left', 'top', 'right', 'bottom', 'width', 'height']);

function own(record, key) {
  return Object.hasOwn(record, key) ? record[key] : undefined;
}

function frameRect(value) {
  if (value === undefined) return null;
  if (!value || typeof value !== 'object' || Array.isArray(value)) return undefined;
  const rect = {};
  for (const key of RECT_KEYS) {
    const n = own(value, key);
    if (n === undefined) continue;
    if (!Number.isFinite(n)) return undefined;
    rect[key] = n;
  }
  return rect;
}

// Each projector returns the own fields of one legacy framehelper message, or undefined when malformed.
const frameProjectors = Object.freeze({
  ready(data) {
    const blocks = own(data, 'blocks');
    return Number.isSafeInteger(blocks) && blocks >= 0 ? { blocks } : undefined;
  },
  pos(data) {
    const b = own(data, 'b');
    const rel = own(data, 'rel') ?? 0;
    const sig = own(data, 'sig');
    const source = own(data, 'source');
    if (!Number.isSafeInteger(b) || b < 0 || !Number.isFinite(rel) || (sig !== undefined && typeof sig !== 'string')) {
      return undefined;
    }
    return { b, rel: Math.min(1, Math.max(0, rel)), sig: sig === undefined ? '' : sig.slice(0, FRAME_SIG_LIMIT),
      source: source === 'user' ? 'user' : 'prog' };
  },
  gesture: () => ({}),
  goto_ack(data) {
    const id = own(data, 'id');
    return Number.isSafeInteger(id) && id > 0 ? { id, ok: own(data, 'ok') === true } : undefined;
  },
  ext(data) {
    const url = own(data, 'url');
    return typeof url === 'string' && /^https?:\/\//i.test(url) ? { url } : undefined;
  },
  open(data) {
    const rel = own(data, 'rel');
    return typeof rel === 'string' && rel && !/^[a-z][a-z0-9+.-]*:/i.test(rel) ? { rel } : undefined;
  },
  sel(data) {
    const text = own(data, 'text');
    const rect = frameRect(own(data, 'rect'));
    return typeof text === 'string' && text.trim() && rect !== undefined
      ? { text: text.slice(0, FRAME_TEXT_LIMIT), rect } : undefined;
  },
  selclear: () => ({}),
  boxstart(data) {
    const x = own(data, 'x');
    const y = own(data, 'y');
    return Number.isFinite(x) && Number.isFinite(y) ? { x, y } : undefined;
  },
  boxtext_res(data) {
    const id = own(data, 'id');
    const text = own(data, 'text') ?? '';
    if (!((typeof id === 'string' && id) || (Number.isSafeInteger(id) && id > 0)) || typeof text !== 'string') return undefined;
    return { id, text: text.slice(0, FRAME_TEXT_LIMIT) };
  },
});

/**
 * Validate one postMessage from the sandboxed isolated-view frame (legacy framehelper protocol
 * `{ws:'fh', t, ...}`). The frame is opaque-origin, so the origin must be the string 'null' and the
 * source must be the current frame window. `expectedGeneration` is the frame's committed document
 * generation; every message except `ready` also requires `readyGeneration` to equal it, so a late
 * message from the previous document in the same frame cannot be applied to the new one.
 */
export function validateFrameMessage(event, { expectedSource, expectedGeneration, readyGeneration = null } = {}) {
  const reject = (reason) => ({ valid: false, payload: null, reason });
  if (!expectedSource || typeof expectedSource !== 'object' || event?.source !== expectedSource) return reject('wrong_source');
  if (event.origin !== 'null') return reject('wrong_origin');
  const data = event.data;
  if (!data || typeof data !== 'object' || Array.isArray(data) || own(data, 'ws') !== FRAME_TAG) {
    return reject('invalid_payload');
  }
  if (!Number.isSafeInteger(expectedGeneration) || expectedGeneration < 0) return reject('wrong_generation');
  const t = own(data, 't');
  if (typeof t !== 'string' || !Object.hasOwn(frameProjectors, t)) return reject('invalid_payload');
  if (t !== 'ready' && readyGeneration !== expectedGeneration) return reject('not_ready');
  const fields = frameProjectors[t](data);
  if (fields === undefined) return reject('invalid_payload');
  return { valid: true, payload: { t, generation: expectedGeneration, ...fields }, reason: null };
}
