// Shared open-files list (legacy pv* strip): the server list decides which files can be switched to;
// which file this window shows is this window's own choice (`setCurrent`). Disk staleness, remote
// closes and in-flight closes are tracked per item and published as strip/menu rows.
import { createStripMenuController } from '../shared/ui.js';
import { collectPreviewStats } from '../files/browser.js';

const OPEN_ENDPOINT = '/api/preview/open';

const copy = Object.freeze({
  rootDir: '根目录',
  remoteClosed: '另一端已关闭',
  missing: '文件已移走',
  dataless: '云端文件',
  stale: '磁盘已更新，点击 ↺ 重读',
});

const defaultOpId = () => globalThis.crypto?.randomUUID?.() || `${Date.now()}-${Math.random()}-${Math.random()}`;

/** Display path of a list entry: `abs:/x` entries are shown and opened as `/x` (legacy pvPath). */
export function pvPath(rel) {
  return rel.startsWith('abs:') ? rel.slice(4) : rel;
}

export function pvDir(relPath) {
  const path = pvPath(relPath);
  const end = path.lastIndexOf('/');
  return end === 0 ? '/' : end < 0 ? '.' : path.slice(0, end);
}

export function pvShortDir(relPath, maxChars = 34) {
  const dir = pvDir(relPath);
  const chars = Array.from(dir);
  if (!Number.isSafeInteger(maxChars) || maxChars < 1) throw new RangeError('Expected a positive display limit.');
  if (chars.length <= maxChars) return dir;
  const parts = dir.split('/');
  const head = parts[0] || `/${parts[1]}`;
  const tail = parts.at(-1);
  const compact = `${head}/…/${tail}`;
  if (Array.from(compact).length <= maxChars) return compact;
  return maxChars === 1 ? '…' : `…${chars.slice(1 - maxChars).join('')}`;
}

/**
 * Validate an open-list snapshot (legacy pvAcceptList): an items array of well-formed rows and an
 * integer revision not older than the current one. Equal revisions are accepted (idempotent).
 */
export function reconcileOpenFilesSnapshot(current, payload) {
  if (!payload || typeof payload !== 'object' || !Array.isArray(payload.items) || !Number.isSafeInteger(payload.rev) ||
      payload.rev < (current?.rev ?? -1)) return null;
  const ids = new Set();
  for (const item of payload.items) {
    if (typeof item?.id !== 'string' || !item.id || typeof item.rel !== 'string' || !item.rel ||
        typeof item.name !== 'string' || ids.has(item.id)) return null;
    ids.add(item.id);
  }
  const hasActive = Object.hasOwn(payload, 'last_active_id');
  return {
    rev: payload.rev,
    items: payload.items,
    last_active_id: hasActive ? payload.last_active_id || null : current?.last_active_id ?? null,
  };
}

function parentLabel(rel) {
  return pvPath(rel).split('/').slice(-2, -1)[0] || copy.rootDir;
}

/** Merge a stat probe into the previous disk state; fields the probe did not report are kept. */
function mergeDisk(previous, probe) {
  const next = { ...(previous ?? {}), status: probe.status };
  for (const key of ['ver', 'meta']) {
    if (typeof probe[key] === 'string' && probe[key]) next[key] = probe[key];
  }
  return next;
}

function sameDisk(a, b) {
  return Boolean(a && b) && a.status === b.status && (a.ver || '') === (b.ver || '') && (a.meta || '') === (b.meta || '');
}

export function createOpenFilesController({
  api, onStateChange, newOpId = defaultOpId,
} = {}) {
  let rev = -1;
  let lastActiveId = null;
  let items = [];
  let current = null;
  let statBusy = false;
  let queuedStat = null;
  const statListeners = new Set();
  const loaded = new Map();
  const disk = new Map();
  const forced = new Set();
  const remoteClosed = new Set();
  const closing = new Set();
  const menu = createStripMenuController({
    onStateChange: (state) => onStateChange?.(snapshot(state)),
  });
  const { openMenu, closeMenu, toggleMenu, getTriggerState } = menu;
  const menuActions = Object.freeze({ openMenu, closeMenu, toggleMenu, getTriggerState });

  function isStale(id) {
    const d = disk.get(id);
    const l = loaded.get(id);
    return forced.has(id) || Boolean(d && l && (d.status === 'ok' || d.status === 'dataless') &&
      ((l.ver && d.ver && l.ver !== d.ver) || (l.meta && d.meta && l.meta !== d.meta)));
  }

  function tagOf(id) {
    if (remoteClosed.has(id)) return copy.remoteClosed;
    const status = disk.get(id)?.status;
    return status === 'missing' ? copy.missing : status === 'dataless' ? copy.dataless : '';
  }

  function rows() {
    const list = [...items];
    if (current?.id && remoteClosed.has(current.id) && !list.some(({ id }) => id === current.id)) list.push(current);
    return list;
  }

  function snapshot(state = menu.state) {
    return {
      ...state, rev, lastActiveId, currentId: current?.id ?? null,
      staleIds: new Set(rows().filter(({ id }) => isStale(id)).map(({ id }) => id)),
      remoteClosed: new Set(remoteClosed), closing: new Set(closing),
      list: items.map((item) => ({ ...item })),
    };
  }

  function publish() {
    const all = rows();
    const counts = new Map();
    for (const item of all) counts.set(item.name, (counts.get(item.name) || 0) + 1);
    menu.setItems(all.map((item) => {
      const parent = parentLabel(item.rel);
      const short = counts.get(item.name) > 1 ? `${parent}/${item.name}` : item.name;
      const clash = all.some((other) => other !== item && other.name === item.name && parentLabel(other.rel) === parent);
      return {
        id: item.id, name: item.name, label: clash ? pvPath(item.rel) : short, dir: pvDir(item.rel),
        shortDir: pvShortDir(item.rel), fullPath: pvPath(item.rel), rev: item.rev ?? null,
        tag: tagOf(item.id), staleTitle: isStale(item.id) ? copy.stale : '',
        active: item.id === current?.id, alert: isStale(item.id), closing: closing.has(item.id),
        remoteClosed: remoteClosed.has(item.id),
      };
    }), { activeId: current?.id ?? null });
  }

  function applyWatchSnapshot(payload) {
    const next = reconcileOpenFilesSnapshot({ rev, last_active_id: lastActiveId }, payload);
    if (!next) return false;
    rev = next.rev;
    lastActiveId = next.last_active_id;
    items = next.items.map(({ id, rel, name, abs, rev: itemRev, updated_at: updatedAt, ord }) => ({
      id, rel, name, abs: abs === true, rev: itemRev, updated_at: updatedAt, ord,
    }));
    const ids = new Set(items.map(({ id }) => id));
    if (current?.id) {
      if (ids.has(current.id)) remoteClosed.delete(current.id);
      else remoteClosed.add(current.id);
    }
    for (const id of new Set([...loaded.keys(), ...disk.keys(), ...remoteClosed, ...forced])) {
      if (!ids.has(id) && id !== current?.id) {
        loaded.delete(id);
        disk.delete(id);
        forced.delete(id);
        remoteClosed.delete(id);
      }
    }
    publish();
    for (const listener of statListeners) listener();
    return true;
  }

  /** Refetch the shared list (`GET /api/preview/open`); resolves whether a snapshot was accepted. */
  async function refresh() {
    const result = await api.getJson(OPEN_ENDPOINT, { cache: 'no-store' });
    return applyWatchSnapshot(result.ok ? result.data : null);
  }

  async function open(rel, { name, doc_key: docKey, op_id: opId } = {}) {
    const body = { action: 'open', rel, name, abs: rel.startsWith('/'), op_id: opId ?? newOpId() };
    if (docKey !== undefined) body.doc_key = docKey;
    const result = await api.postJson(OPEN_ENDPOINT, body);
    applyWatchSnapshot(result.data);
    const item = result.data?.item ?? null;
    if (result.ok && result.data?.ok === false) return { ...result, ok: false, item, reason: result.data.error || 'open_failed' };
    return { ...result, item };
  }

  async function close(itemId, ifRev = rows().find(({ id }) => id === itemId)?.rev) {
    if (!Number.isSafeInteger(ifRev) || ifRev < 1) return { ok: false, reason: 'missing_item_revision' };
    if (closing.has(itemId)) return { ok: false, reason: 'close_in_flight' };
    closing.add(itemId);
    publish();
    try {
      const result = await api.postJson(OPEN_ENDPOINT, { action: 'close', id: itemId, if_rev: ifRev, op_id: newOpId() });
      if (!applyWatchSnapshot(result.data)) await refresh();
      const stale = result.data?.stale === true;
      const ok = result.ok && result.data?.ok !== false && !stale;
      return { ...result, ok, reason: ok ? null : stale ? 'stale' : (result.data?.error || result.error || 'close_failed') };
    } finally {
      closing.delete(itemId);
      publish();
    }
  }

  /** This window now shows `item` (or nothing); a current item missing from the list is remote-closed. */
  function setCurrent(item) {
    current = item?.id ? { id: item.id, rel: item.rel, name: item.name, rev: item.rev ?? null } : null;
    if (current) {
      if (items.some(({ id }) => id === current.id)) remoteClosed.delete(current.id);
      else if (rev >= 0) remoteClosed.add(current.id);
    }
    publish();
  }

  function markStale(itemId) {
    if (typeof itemId !== 'string' || !itemId) return false;
    forced.add(itemId);
    publish();
    return true;
  }

  function setLoadedMetadata(itemId, { ver = null, meta = null } = {}) {
    if (typeof itemId !== 'string' || !itemId || [ver, meta].some((token) => token !== null && typeof token !== 'string')) {
      return false;
    }
    const baseline = { ver: ver || '', meta: meta || '' };
    loaded.set(itemId, baseline);
    disk.set(itemId, { status: 'ok', ver: baseline.ver, meta: baseline.meta });
    forced.delete(itemId);
    publish();
    return true;
  }

  async function pollUpdates(statBatchFn, loadingId) {
    const currentRev = rev;
    const probeById = new Map();
    if (current?.id) probeById.set(current.id, current);
    for (const item of items) if (!probeById.has(item.id)) probeById.set(item.id, item);
    const probe = [...probeById.values()];
    const baselines = new Map(probe.map(({ id }) => [id, loaded.get(id)]));
    const result = await collectPreviewStats(probe.map(({ id, rel, abs }) => ({ id, rel, abs: abs === true })), statBatchFn);
    if (currentRev !== rev) return { ok: false, reason: 'superseded' };
    if (!result.ok) return result;
    const openIds = new Set(items.map(({ id }) => id));
    const loading = typeof loadingId === 'function' ? loadingId() : loadingId;
    let changed = false;
    for (const [id, state] of Object.entries(result.states)) {
      if (!state || typeof state.status !== 'string' || state.status === 'unknown' || baselines.get(id) !== loaded.get(id)) continue;
      if (!openIds.has(id) && current?.id !== id) continue;
      const hadBaseline = loaded.has(id);
      if (openIds.has(id) && id !== loading && !hadBaseline && (state.status === 'ok' || state.status === 'dataless')) {
        const { ver, meta } = state;
        loaded.set(id, { ver: typeof ver === 'string' ? ver : '', meta: typeof meta === 'string' ? meta : '' });
        changed = true;
      }
      const prev = disk.get(id);
      const next = mergeDisk(prev, state);
      if (!sameDisk(prev, next)) {
        disk.set(id, next);
        changed = true;
      }
    }
    if (changed) publish();
    return result;
  }

  /**
   * Busy callers share one trailing poll using the latest call's arguments.
   * Supply a function for loadingId to read it when applying the stat response.
   */
  function checkUpdates(statBatchFn, { loadingId } = {}) {
    if (statBusy) {
      queuedStat ??= Promise.withResolvers();
      Object.assign(queuedStat, { statBatchFn, loadingId });
      return queuedStat.promise;
    }
    statBusy = true;
    return pollUpdates(statBatchFn, loadingId).finally(() => {
      statBusy = false;
      const queued = queuedStat;
      queuedStat = null;
      if (queued) queued.resolve(checkUpdates(queued.statBatchFn, { loadingId: queued.loadingId }));
    });
  }

  return { get state() { return snapshot(); }, menu: menuActions, open, close, refresh, setCurrent, markStale,
    applyWatchSnapshot, setLoadedMetadata, checkUpdates,
    onStatNeeded(listener) { statListeners.add(listener); return () => statListeners.delete(listener); } };
}
