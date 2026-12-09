// Voice copilot (opt-in bundle): the legacy full-screen overlay over the /ws/voice duplex audio and
// readback-approval protocol. Mounting builds the hidden overlay and injects
// /static/voice/voice.css once; no socket, microphone, AudioContext, WakeLock, timer or global
// listener exists until open(), and close() releases every one of them.
import { createVoiceController } from '../voice/controller.js';
import { resolveStaticAssetUrl } from '../shared/render.js';

const STYLESHEET_HREF = '/static/voice/voice.css';

function voiceSocketUrl(win) {
  const loc = win?.location;
  if (!loc?.host) return '/ws/voice';
  return `${loc.protocol === 'https:' ? 'wss:' : 'ws:'}//${loc.host}/ws/voice`;
}

/**
 * Mount the voice overlay into `container`. Returns {open, close, toggle, dispose, isOpen,
 * handleKey, root, elements}. `api` is accepted for the optional-view contract: the legacy client
 * talks only over /ws/voice and issues no HTTP request. `audio` injects {AudioContextCtor,
 * getUserMedia}; `notify(text)` shows transient notices (defaults to the overlay error banner);
 * `onClose()` lets the host sync its panel toggle when the overlay closes itself (close buttons,
 * Escape, pagehide); `onAuthExpired()` runs when the server rejects the session (close 4401).
 */
export function mountVoice({
  container,
  api = null,
  document: doc = container?.ownerDocument ?? globalThis.document ?? null,
  window: win = doc?.defaultView ?? globalThis.window ?? null,
  socketFactory = (target) => new WebSocket(target),
  audio = {},
  url = voiceSocketUrl(win),
  notify = null,
  onClose = null,
  onAuthExpired = null,
  timers = {},
  now = () => Date.now(),
} = {}) {
  if (!container || typeof container.appendChild !== 'function' || !doc || typeof doc.createElement !== 'function') {
    throw new TypeError('Expected a DOM container and document.');
  }
  void api;
  if (doc.head && !doc.querySelector?.('link[data-voice-css]')) {
    const link = doc.createElement('link');
    link.setAttribute('rel', 'stylesheet');
    link.setAttribute('href', resolveStaticAssetUrl(STYLESHEET_HREF, win));
    link.setAttribute('data-voice-css', '');
    doc.head.appendChild(link);
  }

  const mediaDevices = win?.navigator?.mediaDevices;
  const getUserMedia = audio.getUserMedia ?? (typeof mediaDevices?.getUserMedia === 'function'
    ? (constraints) => mediaDevices.getUserMedia(constraints)
    : null);
  const controller = createVoiceController({
    document: doc,
    window: win,
    url,
    socketFactory,
    AudioContextCtor: audio.AudioContextCtor ?? win?.AudioContext ?? win?.webkitAudioContext ?? null,
    getUserMedia,
    storage: (() => { try { return win?.localStorage ?? null; } catch { return null; } })(),
    notify,
    onAuthExpired,
    onRequestClose: onClose,
    setTimer: timers.setTimeout ?? ((fn, ms) => setTimeout(fn, ms)),
    clearTimer: timers.clearTimeout ?? ((id) => clearTimeout(id)),
    setRepeat: timers.setInterval ?? ((fn, ms) => setInterval(fn, ms)),
    clearRepeat: timers.clearInterval ?? ((id) => clearInterval(id)),
    now,
  });
  container.appendChild(controller.root);

  let disposed = false;

  function open() {
    return disposed ? false : controller.open();
  }

  function close() {
    controller.close();
  }

  function toggle() {
    if (controller.isOpen) close();
    else open();
    return controller.isOpen;
  }

  function dispose() {
    if (disposed) return;
    disposed = true;
    controller.close();
    controller.root.remove?.();
  }

  return {
    get disposed() { return disposed; },
    get isOpen() { return controller.isOpen; },
    root: controller.root,
    elements: controller.elements,
    controller,
    open,
    close,
    toggle,
    dispose,
    handleKey: (e) => controller.handleKey(e),
  };
}
