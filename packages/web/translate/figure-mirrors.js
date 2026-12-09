import { cloneFigureNode } from './figure-render.js';

const WIDE_PX = 720;
const isBox = (node) => node?.classList?.contains('tp-assetbox');
const direct = (node, cls) => Array.from(node.children).filter((child) => child.classList.contains(cls));

/** Mirror PDF figure assets into the English column without changing the source or export DOM. */
export function createFigureMirrors({ document: doc, window: win, flow, isVisible }) {
  const copies = new Map();
  let slots = new WeakMap();
  let mutations;
  let resize;
  let showing = false;
  let stale = true;

  function removeSlot(record) {
    const { slot, node } = record;
    if (slot.classList.contains('tp-figslot-solo')) slot.remove();
    else if (node?.parentNode !== slot) return;
    else node.remove();
    slots.delete(slot);
  }

  function sync(box) {
    const previous = copies.get(box);
    let slot = null;
    const original = flow.contains(box) ? direct(box, 'tp-asset')[0] : null;
    if (original && !original.classList.contains('tp-parked')) {
      const parent = box.parentNode;
      if (parent.classList.contains('tp-blk')) {
        const index = direct(parent, 'tp-assetbox').indexOf(box);
        slot = direct(parent, 'tp-src')[0]?.querySelectorAll('.tp-figslot')[index] ?? null;
      } else {
        const old = previous?.slot;
        slot = old?.classList.contains('tp-figslot-solo') ? old : doc.createElement('div');
        slot.className = 'tp-figslot tp-figslot-solo';
        if (slot.nextSibling !== box) box.parentNode.insertBefore(slot, box);
      }
    }
    if (previous && previous.slot !== slot) removeSlot(previous);
    if (!slot) { copies.delete(box); return; }
    const node = previous?.original === original ? previous.node : cloneFigureNode(original, doc);
    if (!node || node === original) {
      if (slot.classList.contains('tp-figslot-solo')) slot.remove();
      copies.delete(box);
      return;
    }
    node.setAttribute('class', 'tp-mirror');
    if (node.parentNode !== slot || slot.childNodes.length !== 1) slot.replaceChildren(node);
    copies.set(box, { slot, original, node });
    slots.set(slot, box);
  }

  function refresh() {
    flow.classList.toggle('tp-wide', flow.clientWidth >= WIDE_PX);
    const next = Boolean(isVisible() && flow.classList.contains('tp-wide'));
    if (next && !showing && stale) {
      const boxes = new Set([...copies.keys(), ...flow.querySelectorAll('.tp-assetbox')]);
      for (const box of boxes) sync(box);
      stale = false;
    }
    showing = next;
  }

  function onMutations(records) {
    if (!showing) { stale = true; return; }
    const boxes = new Set();
    for (const record of records) {
      if (record.target.closest?.('.tp-figslot')) continue;
      if (isBox(record.target)) boxes.add(record.target);
      if (record.target.classList?.contains('tp-blk')) {
        for (const box of direct(record.target, 'tp-assetbox')) boxes.add(box);
      }
      for (const node of [...record.addedNodes, ...record.removedNodes]) {
        if (isBox(node)) boxes.add(node);
        else for (const box of node.querySelectorAll?.('.tp-assetbox') ?? []) boxes.add(box);
      }
    }
    for (const box of boxes) sync(box);
  }

  function attach() {
    if (!mutations && typeof win?.MutationObserver === 'function') {
      mutations = new win.MutationObserver(onMutations);
      mutations.observe(flow, { childList: true, subtree: true });
    }
    if (!resize && typeof win?.ResizeObserver === 'function') {
      resize = new win.ResizeObserver(refresh);
      resize.observe(flow);
    }
    refresh();
  }

  function reset() {
    mutations?.disconnect();
    resize?.disconnect();
    mutations = resize = undefined;
    for (const record of copies.values()) removeSlot(record);
    copies.clear();
    slots = new WeakMap();
    showing = false;
    stale = true;
  }

  return { attach, refresh, reset, sourceFor: (slot) => {
    const box = slots.get(slot);
    return box && flow.contains(box) ? direct(box, 'tp-asset')[0] : null;
  } };
}
