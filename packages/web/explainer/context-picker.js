// Temporary context picker: attach directories or sessions to the next question only
// (GET /api/explain/context-picker). Nothing is persisted; the list filters in place.
import { T } from './strings.js';
import { explainRoutes, normalizeDirRef, relativeTime, resultDetail } from './wire.js';

export function createContextPicker({ api, controller, kit, now = () => Date.now() }) {
  let open = false;
  let status = 'idle';
  let items = [];
  let query = '';
  let reqId = 0;
  let errorText = '';

  const pop = kit.el('div', 'ex-ctx-menu');
  pop.setAttribute('data-role', 'context-picker');
  pop.appendChild(kit.el('div', 'ex-dim', T.pickerTitle));
  const searchIn = kit.el('input', 'ws-input ctl-sm ex-ctx-search');
  searchIn.type = 'search';
  searchIn.placeholder = T.pickerSearchPlaceholder;
  searchIn.addEventListener('input', () => {
    query = searchIn.value;
    paintList();
  });
  const listEl = kit.el('div', 'ex-ctx-list');
  const addRow = kit.el('div', 'ex-ctx-add');
  const dirIn = kit.el('input', 'ws-input ctl-sm');
  dirIn.type = 'text';
  dirIn.placeholder = T.pickerDirPlaceholder;
  dirIn.setAttribute('data-role', 'context-dir');
  const addDir = () => {
    const ref = normalizeDirRef(dirIn.value);
    if (!ref) {
      controller.setNotice(T.pickerInvalidPath, 'alert');
      return;
    }
    const res = controller.addContextRef(ref);
    if (res.ok) dirIn.value = '';
    else if (res.reason === 'duplicate') controller.setNotice(T.pickerDirAttached, 'alert');
  };
  dirIn.addEventListener('keydown', (event) => {
    if (event.key === 'Enter' && !event.isComposing) {
      event.preventDefault();
      addDir();
    }
  });
  const addBtn = kit.button(T.add, 'ctl-sm', T.pickerAddTitle, addDir);
  addBtn.setAttribute('data-action', 'context-add-dir');
  addRow.append(dirIn, addBtn);
  pop.append(searchIn, listEl, addRow, kit.el('div', 'ex-dim ex-ctx-note', T.pickerNote));

  function attachedSids() {
    const refs = controller.state.pending?.context_refs;
    return new Set((Array.isArray(refs) ? refs : []).filter((r) => r?.kind === 'session').map((r) => r.sid));
  }

  function paintList() {
    listEl.replaceChildren();
    const stateLine = (text) => listEl.appendChild(kit.el('div', 'ex-dim ex-ctx-state', text));
    if (status === 'loading') return stateLine(T.pickerLoading);
    if (status === 'error') return stateLine(T.pickerLoadFailed(errorText));
    if (!items.length) return stateLine(T.pickerEmpty);
    const q = query.trim().toLowerCase();
    const hits = q
      ? items.filter((it) => [it.title, it.name, it.rel, it.sid].some((v) => String(v || '').toLowerCase().includes(q)))
      : items;
    if (!hits.length) return stateLine(T.pickerNoMatch);
    const attached = attachedSids();
    for (const it of hits) {
      const sid = String(it.sid || '').trim();
      const isAttached = attached.has(sid);
      const title = String(it.title || it.name || it.rel || sid.slice(0, 8)).trim();
      const rawDir = String(it.name || it.rel || '').trim();
      const dirLabel = it.title || rawDir !== title ? rawDir : (it.rel && it.rel !== title ? String(it.rel).trim() : '');
      const row = kit.button('', `ctl-sm ex-ctx-item${isAttached ? ' is-active' : ''}`, [title, it.rel || rawDir].filter(Boolean).join(' · '),
        () => {
          controller.toggleSessionContextRef(it);
          paintList();
        });
      row.setAttribute('data-ctx-sid', sid);
      row.setAttribute('aria-pressed', String(isAttached));
      if (isAttached) row.appendChild(kit.el('span', 'ex-ctx-chk', '✓'));
      row.appendChild(kit.el('span', 'ex-ctx-title', title));
      if (dirLabel) row.appendChild(kit.el('span', 'ex-ctx-dir', ` · ${dirLabel}`));
      const rel = relativeTime(it.mtime, now());
      if (rel) row.appendChild(kit.el('span', 'ex-ctx-time', rel));
      if (it.live) row.appendChild(kit.el('span', 'ex-ctx-live', T.online));
      listEl.appendChild(row);
    }
    return null;
  }

  async function load() {
    const id = ++reqId;
    status = 'loading';
    paintList();
    const res = await api.getJson(explainRoutes.contextPicker, { cache: 'no-store' });
    if (id !== reqId || !open) return res;
    if (res.ok && res.data && res.data.ok !== false && Array.isArray(res.data.items)) {
      items = res.data.items;
      status = 'ready';
    } else {
      items = [];
      status = 'error';
      errorText = resultDetail(res, '');
    }
    paintList();
    return res;
  }

  function setOpen(next) {
    open = Boolean(next);
    if (open) {
      query = '';
      searchIn.value = '';
      void load();
    } else {
      reqId++;
    }
    return open;
  }

  return {
    element: pop,
    get isOpen() { return open; },
    get status() { return status; },
    setOpen,
    toggle() { return setOpen(!open); },
    repaint: paintList,
  };
}
