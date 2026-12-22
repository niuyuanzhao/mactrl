// Voice copilot (opt-in bundle): the legacy full-screen overlay over the /ws/voice duplex audio and
// readback-approval protocol. Mounting builds the hidden overlay and injects
// /static/voice/voice.css once; no socket, microphone, AudioContext, WakeLock, timer or global
// listener exists until open(), and close() releases every one of them.
import { resolveWsUrl } from '../entries/app-lifecycle.js';
import { createVoiceController } from '../voice/controller.js';
import { resolveStaticAssetUrl } from '../shared/render.js';

const STYLESHEET_HREF = '/static/voice/voice.css';

/**
 * Mount the voice overlay; open/close control resources, dispose also removes the root.
 * `onClose` syncs the host on user-initiated close; `onAuthExpired` handles close code 4401.
 */
export function mountVoice({
  container,
  document: doc = container?.ownerDocument ?? globalThis.document ?? null,
  window: win = doc?.defaultView ?? globalThis.window ?? null,
  socketFactory = (target) => new WebSocket(target),
  audio = {},
  url = resolveWsUrl(win, '/ws/voice'),
  notify = null,
  onClose = null,
  onAuthExpired = null,
  timers = {},
  now = () => Date.now(),
} = {}) {
  if (!container || typeof container.appendChild !== 'function' || !doc || typeof doc.createElement !== 'function') {
    throw new TypeError('Expected a DOM container and document.');
  }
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

  function dispose() {
    if (disposed) return;
    disposed = true;
    controller.close();
    controller.root.remove?.();
  }

  return {
    get isOpen() { return controller.isOpen; },
    root: controller.root,
    elements: controller.elements,
    open,
    close: controller.close,
    dispose,
  };
}
