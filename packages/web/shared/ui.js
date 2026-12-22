import { normalizeTimers } from './events.js';

const badgeLabels = {
  active: 'Active',
  alert: 'Needs attention',
  both: 'Active; needs attention',
};

/** Own a strip menu's open state and status badges; focus and clicks belong to the DOM. */
export function createStripMenuController({ onStateChange } = {}) {
  let open = false, activeId = null, items = [];
  const snapshot = () => ({ open, items: items.slice(), activeId });
  const publish = () => onStateChange?.(snapshot());

  function setItems(nextItems, { activeId: nextActive = nextItems.find((item) => item.active === true)?.id } = {}) {
    const seen = new Set();
    for (const { id } of nextItems) {
      if (!(typeof id === 'string' || Number.isFinite(id)) || seen.has(id)) {
        throw new TypeError('Expected unique string or numeric item IDs.');
      }
      seen.add(id);
    }
    activeId = seen.has(nextActive) ? nextActive : null;
    items = nextItems.map((item) => Object.freeze({ ...item, active: item.id === activeId }));
    if (!items.length) open = false;
    publish();
  }

  function setOpen(next) {
    if (open === next || (next && !items.length)) return false;
    open = next;
    publish();
    return true;
  }

  function getTriggerState() {
    const active = activeId !== null, alert = items.some((item) => item.alert === true);
    const activeAndAlert = active && alert;
    const badgeLabel = activeAndAlert ? badgeLabels.both : alert ? badgeLabels.alert : active ? badgeLabels.active : '';
    return { active, alert, activeAndAlert, ariaExpanded: String(open), badgeLabel };
  }

  return { get state() { return snapshot(); }, setItems, openMenu: () => setOpen(true), closeMenu: () => setOpen(false),
    toggleMenu: () => setOpen(!open), getTriggerState };
}

/** Prepare and verify offscreen work before committing the latest intent synchronously. */
export function createPreparedTransaction() {
  let generation = 0;
  let active = null;
  let pending = null;
  let committing = false;

  async function run({ prepare, verify, commit, dispose, signal } = {}) {
    if (committing) throw new Error('Cannot start a transaction inside commit.');
    if (typeof prepare !== 'function' || typeof verify !== 'function' || typeof commit !== 'function' ||
        (dispose !== undefined && typeof dispose !== 'function')) {
      throw new TypeError('Expected prepare, verify, commit functions and optional dispose function.');
    }
    if (signal?.aborted) return { status: 'aborted', generation };
    const controller = new AbortController();
    const previous = pending;
    pending = null;
    const id = ++generation;
    const context = Object.freeze({ generation: id, signal: controller.signal, previous: active });
    const abort = () => controller.abort(signal.reason);
    const invalidated = () => id !== generation ? 'superseded' : controller.signal.aborted ? 'aborted' : null;
    let staged;
    let ownsStage = false;
    let inCommit = false;
    try {
      previous?.abort();
      if (id === generation) pending = controller;
      if (signal?.aborted) abort();
      else signal?.addEventListener('abort', abort, { once: true });
      let status = invalidated();
      if (!status) {
        staged = await prepare(context);
        ownsStage = true;
        status = invalidated();
      }
      if (!status) {
        const verified = await verify(staged, context);
        status = invalidated() ?? (verified === true ? null : 'rejected');
      }
      if (status) return { status, generation: id };
      committing = true;
      inCommit = true;
      try {
        const result = commit(staged, context);
        if (typeof result?.then === 'function') {
          throw new TypeError('commit must be synchronous');
        }
        active = staged;
        ownsStage = false;
        return { status: 'committed', generation: id, value: staged };
      } finally {
        committing = false;
      }
    } catch (error) {
      if (inCommit) throw error;
      const status = invalidated();
      if (status) return { status, generation: id };
      throw error;
    } finally {
      if (pending === controller) pending = null;
      signal?.removeEventListener('abort', abort);
      if (ownsStage) await dispose?.(staged);
    }
  }

  function cancel() {
    if (committing) throw new Error('Cannot cancel a synchronous commit.');
    pending?.abort();
  }

  return { get generation() { return generation; }, get active() { return active; }, run, cancel };
}

const collections = new WeakMap();

/**
 * Patch an ordered collection, reusing nodes by key (default entry.id). create/patch/remove
 * receive (entry, key) / (node, entry, previous) / (node, entry). Patch owned subslots only.
 * Dispose removes only managed rows; repeating the call updates the existing collection.
 */
export function reconcileKeyed(container, entries, { key = (entry) => entry.id, create, patch, remove }) {
  const keyed = new Map();
  for (const entry of entries) {
    const id = key(entry);
    if (id == null || keyed.has(id)) throw new TypeError('Expected unique collection keys.');
    keyed.set(id, entry);
  }
  let collection = collections.get(container);
  if (!collection) {
    collection = { rows: new Map(), remove: null, dispose() {
      if (collections.get(container) !== collection) return;
      collections.delete(container);
      for (const row of collection.rows.values()) removeRow(row, collection.remove);
      collection.rows.clear();
    } };
    collections.set(container, collection);
  }
  collection.remove = remove;
  const doc = container.ownerDocument;
  const focused = doc?.activeElement;
  const scroll = [container.scrollLeft, container.scrollTop];
  const rows = new Map(), ordered = [];
  for (const [id, entry] of keyed) {
    const previous = collection.rows.get(id);
    const node = previous ? previous.node : create(entry, id);
    patch?.(node, entry, previous?.entry);
    rows.set(id, { node, entry });
    ordered.push(node);
  }
  for (const [id, row] of collection.rows) if (!rows.has(id)) removeRow(row, remove);
  // Move the other rows around the focused one, avoiding a native blur/selection loss.
  const fixed = ordered.findIndex((node) => node.parentNode === container && node.contains(focused));
  let next = fixed < 0 ? null : ordered[fixed];
  for (let i = (fixed < 0 ? ordered.length : fixed) - 1; i >= 0; i--) {
    const node = ordered[i];
    if (node.parentNode !== container || node.nextSibling !== next) container.insertBefore(node, next);
    next = node;
  }
  for (let i = fixed + 1; fixed >= 0 && i < ordered.length; i++) {
    const node = ordered[i];
    const before = ordered[i - 1].nextSibling;
    if (node !== before) container.insertBefore(node, before);
  }
  collection.rows = rows;
  if (focused && doc.activeElement !== focused && container.contains(focused)) focused.focus?.({ preventScroll: true });
  if (container.scrollLeft !== scroll[0]) container.scrollLeft = scroll[0];
  if (container.scrollTop !== scroll[1]) container.scrollTop = scroll[1];
  return { dispose: collection.dispose };
}

function removeRow({ node, entry }, remove) {
  try { remove?.(node, entry); } finally { node.remove(); }
}

const confirmations = new WeakMap();
let nextConfirmationId = 0;

/** Cancel a pending owner-scoped confirmation when its view closes or is disposed. */
export function cancelInlineConfirmation(owner) {
  confirmations.get(owner)?.(false);
}

/**
 * Ask once in an accessible slot after anchor (or inside owner). A new request, Escape,
 * detachment or cancelInlineConfirmation(owner) resolves the old promise false.
 */
export function confirmInline(owner, { anchor, message, detail, confirmLabel = 'Confirm', cancelLabel = 'Cancel', variant } = {}) {
  cancelInlineConfirmation(owner);
  const doc = owner.ownerDocument;
  if (!owner.isConnected || (anchor && !anchor.isConnected) || !doc) return Promise.resolve(false);
  const root = doc.createElement('div');
  root.className = 'inline-confirmation';
  if (variant) root.dataset.variant = variant;
  root.setAttribute('role', 'alertdialog');
  const title = doc.createElement('div');
  title.id = `inline-confirmation-${++nextConfirmationId}`;
  title.textContent = message;
  root.setAttribute('aria-labelledby', title.id);
  root.append(title);
  if (detail != null && detail !== '') {
    const description = doc.createElement('div');
    description.id = `${title.id}-detail`;
    description.textContent = detail;
    root.setAttribute('aria-describedby', description.id);
    root.append(description);
  }
  const confirm = doc.createElement('button');
  const cancel = doc.createElement('button');
  confirm.type = cancel.type = 'button';
  confirm.textContent = confirmLabel;
  cancel.textContent = cancelLabel;
  root.append(confirm, cancel);
  const previous = doc.activeElement;
  const attached = () => owner.isConnected && (!anchor || anchor.isConnected) && root.isConnected;
  return new Promise((resolve) => {
    const Observer = doc.defaultView?.MutationObserver ?? globalThis.MutationObserver;
    const observer = Observer ? new Observer(() => { if (!attached()) finish(false); }) : null;
    function finish(accepted) {
      if (confirmations.get(owner) !== finish) return;
      const restore = root.contains(doc.activeElement) || doc.activeElement === doc.body;
      confirmations.delete(owner);
      observer?.disconnect();
      doc.removeEventListener('keydown', escape, true);
      doc.defaultView?.removeEventListener?.('pagehide', cancelOnHide);
      root.remove();
      resolve(accepted);
      if (restore) (anchor?.isConnected ? anchor : previous?.isConnected ? previous : owner)?.focus?.({ preventScroll: true });
    }
    function escape(event) {
      if (event.key !== 'Escape' || event.defaultPrevented) return;
      // Keep Escape local when multiple dialogs on one page have different owners.
      if (!root.contains(event.target) && !owner.contains(event.target) && !anchor?.contains(event.target)) return;
      event.preventDefault();
      event.stopImmediatePropagation();
      finish(false);
    }
    const cancelOnHide = () => finish(false);
    const choose = (accepted) => (event) => {
      event.preventDefault();
      event.stopPropagation();
      finish(accepted && attached());
    };
    confirm.addEventListener('click', choose(true));
    cancel.addEventListener('click', choose(false));
    confirmations.set(owner, finish);
    doc.addEventListener('keydown', escape, true);
    doc.defaultView?.addEventListener?.('pagehide', cancelOnHide);
    if (anchor) anchor.after(root);
    else owner.append(root);
    observer?.observe(doc, { childList: true, subtree: true });
    cancel.focus({ preventScroll: true });
  });
}

/**
 * Bind trigger, panel and viewport. State may supply {open, canOpen, onChange(open, reason)};
 * placement may specify {align, gap, padding} or return {left, top} from measured rectangles.
 * Outside dismiss never steals focus; Escape and explicit close return it unless disabled.
 */
export function bindAnchoredPanel({ trigger, panel, state, placement, onShow, onHide, returnFocus = true }) {
  const doc = panel.ownerDocument;
  const win = doc.defaultView;
  const viewport = win?.visualViewport;
  let open = false;
  let disposed = false;
  const clamp = (value, min, max) => Math.max(min, Math.min(value, max));

  function place() {
    if (!open) return;
    const anchor = trigger.getBoundingClientRect();
    const rect = panel.getBoundingClientRect();
    const left = viewport?.offsetLeft ?? 0;
    const top = viewport?.offsetTop ?? 0;
    const right = left + (viewport?.width ?? win.innerWidth);
    const bottom = top + (viewport?.height ?? win.innerHeight);
    const options = typeof placement === 'function' ? placement({ anchor, panel: rect, viewport: { left, right, top, bottom } }) : placement;
    const { align = 'start', gap = 4, padding = 8 } = options ?? {};
    const below = anchor.bottom + gap;
    const above = anchor.top - gap - rect.height;
    const x = options?.left ?? (align === 'end' ? anchor.right - rect.width : anchor.left);
    const y = options?.top ?? (below + rect.height > bottom - padding && above >= top + padding ? above : below);
    panel.style.left = `${clamp(x, left + padding, right - padding - rect.width)}px`;
    panel.style.top = `${clamp(y, top + padding, bottom - padding - rect.height)}px`;
  }

  const Observer = win?.ResizeObserver ?? globalThis.ResizeObserver;
  const observer = Observer ? new Observer(place) : null;
  const repaint = [[win, 'resize'], [doc, 'scroll', true], [viewport, 'resize'], [viewport, 'scroll']];
  function setOpen(next, reason) {
    if (disposed || next === open || (next && (trigger.disabled || state?.canOpen?.() === false))) return false;
    open = next;
    panel.hidden = !next;
    trigger.setAttribute('aria-expanded', String(next));
    for (const [target, type, capture] of repaint) {
      if (next) target?.addEventListener(type, place, capture);
      else target?.removeEventListener(type, place, capture);
    }
    if (next) {
      observer?.observe(trigger);
      observer?.observe(panel);
      place();
    } else {
      observer?.disconnect();
      cancelInlineConfirmation(panel);
    }
    state?.onChange?.(next, reason);
    if (open !== next || disposed) return true;
    if (next) onShow?.(reason);
    else {
      onHide?.(reason);
      if (!open && !disposed && reason !== 'outside' && reason !== 'dispose') {
        if (typeof returnFocus === 'function') returnFocus(trigger, reason);
        else if (returnFocus && trigger.isConnected) trigger.focus?.({ preventScroll: true });
      }
    }
    return true;
  }
  const toggle = () => setOpen(!open, 'trigger');
  const outside = (event) => {
    if (!panel.contains(event.target) && !trigger.contains(event.target)) setOpen(false, 'outside');
  };
  const escape = (event) => {
    if (open && event.key === 'Escape' && !event.defaultPrevented) {
      event.preventDefault();
      setOpen(false, 'escape');
    }
  };
  panel.hidden = true;
  trigger.setAttribute('aria-expanded', 'false');
  trigger.addEventListener('click', toggle);
  doc.addEventListener('pointerdown', outside, true);
  doc.addEventListener('keydown', escape);
  if (state?.open) setOpen(true, 'initial');
  return {
    get open() { return open; },
    show: () => setOpen(true, 'explicit'),
    hide: () => setOpen(false, 'explicit'),
    toggle, place,
    dispose() {
      if (disposed) return;
      setOpen(false, 'dispose');
      disposed = true;
      trigger.removeEventListener('click', toggle);
      doc.removeEventListener('pointerdown', outside, true);
      doc.removeEventListener('keydown', escape);
    },
  };
}

/**
 * Attempt placement until place({signal,valid}) returns truthy, validity ends, or fallbackMs
 * elapses. observeReady(wake) may register readiness signals and return a cleanup, or be a
 * ResizeObserver target. settle(value, {signal,valid}) may hold success for final alignment.
 * clock supplies timers, pollMs replaces frame scheduling, immediate probes without delay,
 * and fallbackMs: null disables the deadline.
 * The returned promise resolves false on cancel()/dispose(), even while an attempt awaits I/O.
 */
export function placeWhenReady({ valid = () => true, observeReady, place, settle, fallbackMs = 1000, clock, pollMs, immediate = false }) {
  const controller = new AbortController();
  const win = observeReady?.ownerDocument?.defaultView ?? globalThis;
  const timers = normalizeTimers(clock, win);
  const useFrame = pollMs === undefined && timers.requestAnimationFrame && timers.cancelAnimationFrame;
  const cancelFrame = useFrame ? timers.cancelAnimationFrame : timers.clearTimeout;
  let resolve;
  let reject;
  let frame = null;
  let timer = null;
  let cleanup;
  let finished = false;
  let running = false;
  let pending = false;
  const context = { signal: controller.signal, valid: () => !finished && valid() };
  const promise = new Promise((yes, no) => { resolve = yes; reject = no; });
  function finish(value, failure) {
    if (finished) return;
    finished = true;
    if (value === false || failure) controller.abort();
    if (frame !== null) cancelFrame(frame);
    if (timer !== null) timers.clearTimeout(timer);
    try { cleanup?.(); } finally {
      if (failure) reject(failure.error);
      else resolve(value);
    }
  }
  const cancel = () => finish(false);
  function wake() {
    if (finished) return;
    if (running) { pending = true; return; }
    if (frame === null) frame = useFrame ? timers.requestAnimationFrame(attempt) : timers.setTimeout(attempt, pollMs ?? 16);
  }
  async function attempt() {
    frame = null;
    if (finished) return;
    running = true;
    try {
      if (!context.valid()) { cancel(); return; }
      const value = await place(context);
      if (!context.valid()) { cancel(); return; }
      if (value) {
        await settle?.(value, context);
        finish(context.valid() ? value : false);
      }
    } catch (error) { finish(false, { error }); }
    finally {
      running = false;
      if (!observeReady || pollMs !== undefined || pending) { pending = false; wake(); }
    }
  }
  try {
    if (fallbackMs !== null && (!Number.isFinite(fallbackMs) || fallbackMs < 0 || fallbackMs > 2 ** 31 - 1)) throw new TypeError('Expected a bounded placement deadline.');
    if (pollMs !== undefined && (!Number.isFinite(pollMs) || pollMs < 0 || pollMs > 2 ** 31 - 1)) throw new TypeError('Expected a bounded placement cadence.');
    if (typeof observeReady === 'function') cleanup = observeReady(wake);
    else if (observeReady) {
      const Observer = win.ResizeObserver ?? globalThis.ResizeObserver;
      if (Observer) {
        const observer = new Observer(wake);
        observer.observe(observeReady);
        cleanup = () => observer.disconnect();
      }
    }
    if (fallbackMs !== null) timer = timers.setTimeout(cancel, fallbackMs);
    if (immediate && frame === null) void attempt();
    else wake();
  } catch (error) { finish(false, { error }); }
  return Object.assign(promise, { cancel, dispose: cancel });
}
