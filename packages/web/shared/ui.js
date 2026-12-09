const badgeLabels = {
  active: 'Active',
  alert: 'Needs attention',
  both: 'Active; needs attention',
};

export function createStripMenuController({ onStateChange, onSelect, onOpenEffect, onCloseEffect } = {}) {
  let open = false;
  let items = [];
  let activeId = null;
  let focusedIndex = -1;
  let statusMap = new Map();

  function snapshot() {
    return { open, items: items.slice(), activeId, focusedIndex, statusMap: new Map(statusMap) };
  }

  function publish(effect) {
    const state = snapshot();
    onStateChange?.(state);
    if (effect && open === state.open) effect(state);
  }

  function setItems(nextItems, { activeId: nextActive } = {}) {
    const seen = new Set();
    const rawItems = nextItems.map((item) => {
      const { id } = item;
      if (!(typeof id === 'string' || Number.isFinite(id)) || seen.has(id)) {
        throw new TypeError('Expected unique string or numeric item IDs.');
      }
      seen.add(id);
      return item;
    });
    const focusedId = items[focusedIndex]?.id;
    const selected = nextActive === undefined ? rawItems.find((item) => item.active === true)?.id : nextActive;
    activeId = seen.has(selected) ? selected : null;
    items = rawItems.map((item) => Object.freeze({ ...item, active: item.id === activeId }));
    statusMap = new Map(items.map(({ id, alert }) => [id, Object.freeze({ active: id === activeId, alert: alert === true })]));
    if (open && items.length === 0) {
      closeMenu();
      return;
    }
    if (open) {
      const retained = items.findIndex(({ id }) => id === focusedId);
      focusedIndex = retained < 0 ? initialFocus() : retained;
    }
    publish();
  }

  function initialFocus() {
    return Math.max(0, items.findIndex(({ id }) => id === activeId));
  }

  function openMenu() {
    if (open || items.length === 0) return false;
    open = true;
    focusedIndex = initialFocus();
    publish(onOpenEffect);
    return true;
  }

  function closeMenu() {
    if (!open) return false;
    open = false;
    focusedIndex = -1;
    publish(onCloseEffect);
    return true;
  }

  function toggleMenu() {
    return open ? closeMenu() : openMenu();
  }

  function moveFocus(delta) {
    if (!open) return -1;
    if (!Number.isSafeInteger(delta)) throw new TypeError('Expected an integer focus offset.');
    const length = items.length;
    const next = (focusedIndex + (delta % length) + length) % length;
    if (next !== focusedIndex) {
      focusedIndex = next;
      publish();
    }
    return focusedIndex;
  }

  function selectFocused() {
    if (!open) return null;
    const item = items[focusedIndex];
    closeMenu();
    onSelect?.(item);
    return item;
  }

  function getTriggerState() {
    const active = activeId !== null;
    let alert = false;
    for (const status of statusMap.values()) if (status.alert) { alert = true; break; }
    const activeAndAlert = active && alert;
    const badgeLabel = activeAndAlert ? badgeLabels.both : alert ? badgeLabels.alert : active ? badgeLabels.active : '';
    return { active, alert, activeAndAlert, ariaExpanded: String(open), badgeLabel };
  }

  return { get state() { return snapshot(); }, setItems, openMenu, closeMenu, toggleMenu, moveFocus, selectFocused, getTriggerState };
}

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
