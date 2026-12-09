import { createPreparedTransaction } from '../shared/ui.js';

const statLimit = 64;
const SORT_KEY = 'sort2';
const SORTS = ['name', 'size', 'mtime'];
const directoryUrl = (rel, sort) => `/api/files?${new URLSearchParams({ rel, sort })}`;

export async function collectPreviewStats(items, requestBatch) {
  const states = Object.create(null);
  for (let offset = 0; offset < items.length; offset += statLimit) {
    const batch = items.slice(offset, offset + statLimit);
    const result = await requestBatch(batch);
    if (result?.ok === false) return result;
    if (!result?.states || typeof result.states !== 'object' || Array.isArray(result.states)) {
      return { ok: false, reason: 'invalid_stat_response' };
    }
    for (const { id } of batch) {
      if (Object.hasOwn(result.states, id)) states[id] = result.states[id];
    }
  }
  return { ok: true, states };
}

export function createFileBrowser({ api, onStateChange, storage = globalThis.window?.localStorage ?? null } = {}) {
  const directory = createPreparedTransaction();
  let storedSort;
  try { storedSort = storage?.getItem(SORT_KEY); } catch { /* storage may be disabled */ }
  let state = { relPath: null, sort: SORTS.includes(storedSort) ? storedSort : 'mtime',
    items: Object.freeze([]), loading: false, error: null };
  let refreshing = null;

  async function loadDir(relPath, { sort = state.sort, background = false } = {}) {
    if (!SORTS.includes(sort)) return { ok: false, reason: 'invalid_sort' };
    if (background && (state.loading || relPath !== state.relPath || sort !== state.sort)) return null;
    const url = directoryUrl(relPath, sort);
    let result;
    const outcome = await directory.run({
      async prepare({ signal }) {
        if (!background) {
          state = { ...state, loading: true, error: null };
          onStateChange?.({ ...state });
        }
        signal.throwIfAborted();
        try {
          result = await api.getJson(url, { signal });
        } catch (error) {
          result = { ok: false, error: error instanceof Error ? error.message : String(error) };
        }
        return result.data?.items;
      },
      verify(items) {
        if (!result.ok || !Array.isArray(items)) return false;
        for (const item of items) {
          if (item === null || typeof item !== 'object') return false;
          const proto = Object.getPrototypeOf(item);
          if ((proto !== Object.prototype && proto !== null) || !Object.hasOwn(item, 'name') || typeof item.name !== 'string') return false;
        }
        return true;
      },
      commit(items) {
        const stay = background && items.length === state.items.length && items.every((item, i) => {
          const prev = state.items[i];
          const keys = Object.keys(item);
          return keys.length === Object.keys(prev).length && keys.every((key) => Object.is(item[key], prev[key]));
        });
        const nextItems = stay ? state.items : Object.freeze(items.map((item) => Object.freeze({ ...item })));
        state = { relPath, sort, items: nextItems, loading: false, error: null };
      },
    });
    if (outcome.generation !== directory.generation) return { ok: false, reason: 'superseded' };
    if (outcome.status === 'rejected') {
      if (result.ok) result = { ok: false, reason: 'invalid_directory_response' };
      if (background) return result;
      state = { ...state, loading: false, error: result.error ?? result.reason ?? result.kind };
    } else if (!background) {
      try { storage?.setItem(SORT_KEY, sort); } catch { /* storage may be disabled */ }
    }
    onStateChange?.({ ...state });
    return result;
  }

  /** Revalidate the committed directory without competing with foreground navigation. */
  function refreshDir() {
    if (refreshing || state.loading || state.relPath === null) return refreshing;
    refreshing = loadDir(state.relPath, { background: true }).finally(() => { refreshing = null; });
    return refreshing;
  }

  // The file row owns the recheck, but only the server may clear its cloud placeholder.
  async function recheckCloud(relPath, name) {
    if (state.loading || state.relPath !== relPath || !state.items.some((item) => item.name === name && item.cloud)) return false;
    const generation = directory.generation;
    const result = await api.getJson(directoryUrl(relPath, state.sort), { cache: 'no-store' });
    if (generation !== directory.generation || !result?.ok || !Array.isArray(result.data?.items)) return false;
    const fresh = result.data.items.find((item) => item?.name === name);
    if (!fresh || fresh.cloud || fresh.dir) return false;
    let changed = false;
    const items = state.items.map((item) => {
      if (item.name !== name || !item.cloud) return item;
      changed = true;
      return Object.freeze({ ...item, cloud: false });
    });
    if (changed) {
      state = { ...state, items: Object.freeze(items) };
      onStateChange?.({ ...state });
    }
    return changed;
  }

  function statBatch(items) {
    return collectPreviewStats(items, async (batch) => {
      const result = await api.postJson('/api/preview/stat', { items: batch });
      return result.ok ? result.data ?? { ok: false, reason: 'invalid_stat_response' } : result;
    });
  }

  return { get state() { return { ...state }; }, loadDir, refreshDir, recheckCloud, statBatch };
}
