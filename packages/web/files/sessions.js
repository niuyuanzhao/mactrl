// Recent Claude sessions per project folder (GET /api/sessions). Keyed DOM projection preserves
// scroll position and controls while patching aging timestamps in place.

import { observeSnapshot } from '../shared/events.js';
import { reconcileKeyed } from '../shared/ui.js';

const POLL_MS = 5000;
const STRINGS = Object.freeze({
  title: '最近会话', empty: '没有会话记录', resume: '恢复', compact: '⇄ 压紧',
  compactDone: '已压紧窗口序号', noTmux: 'tmux 未运行',
  compactTitle: (i) => `压紧窗口序号（${i.join(',')} → 1..${i.length}）`,
  resumeTitle: (sid) => `在终端中恢复并接入此会话（${sid}）`,
  switchTitle: (w) => `正在终端窗口 #${w} 中运行 · 切换到该窗口`,
  activeTitle: (w) => `当前终端窗口 #${w}`,
  lastActive: (when) => `最近活动：${when}`,
  switched: (i, name) => `已切换到终端 #${i} · ${name}`,
  resumed: (name) => `已在终端中恢复 · ${name}`,
  failed: (why) => `未能接入终端：${why}`,
});

/** Compact relative time ("1分钟前", "3小时前", "2天前", or YYYY-MM-DD). */
export function formatRelativeTime(ts, now = Date.now()) {
  const t = Number(ts);
  if (!Number.isFinite(t) || t <= 0) return '';
  const ms = t < 1e12 ? t * 1000 : t;
  const diff = Math.max(0, now - ms) / 1000;
  if (diff < 3600) return `${Math.max(1, Math.floor(diff / 60))}分钟前`;
  if (diff < 86400) return `${Math.floor(diff / 3600)}小时前`;
  if (diff < 86400 * 30) return `${Math.floor(diff / 86400)}天前`;
  const d = new Date(ms);
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`;
}

/** Switch to a live tmux window or reattach a recent Claude session on the server. */
export async function reattachSession(api, project) {
  const live = project?.win !== null && project?.win !== undefined;
  const route = !project?.sid && live ? ['/api/tmux/select', { i: project.win }] : ['/api/sessions/reattach', { rel: project.rel, sid: project.sid }];
  const res = await api.postJson(route[0], route[1]);
  const data = res?.data && typeof res.data === 'object' ? res.data : {};
  if (!res?.ok || !data.ok) return { ok: false, message: STRINGS.failed(data.why || res?.error || STRINGS.noTmux) };
  const mode = !project?.sid && live ? 'switched' : data.mode;
  const index = !project?.sid && live ? project.win : (data.i ?? null);
  return { ok: true, mode, index, message: mode === 'switched' ? STRINGS.switched(index, project.name) : STRINGS.resumed(project.name) };
}

/** Mount the recent sessions list with keyed DOM projection and single-flight polling. */
export function mountSessionsList({
  container, document: doc = container?.ownerDocument ?? globalThis.document, api,
  reattach = (p) => reattachSession(api, p), onOpenProject, onAttached, notify = () => {},
  isWanted = () => true, setRepeat = (fn, ms) => setInterval(fn, ms), clearRepeat = (id) => clearInterval(id),
  now = () => Date.now(),
} = {}) {
  if (!container || !doc || !api) throw new TypeError('Expected container, document and api.');
  const el = (tag, cls, text = '') => Object.assign(doc.createElement(tag), { className: cls, ...(text ? { textContent: text } : {}) });
  const root = el('section', 'ws-sessions');
  const heading = el('div', 'ws-sessions-hd');
  const clock = el('span', 'ws-sessions-ic', '◷');
  clock.setAttribute('aria-hidden', 'true');
  const compactBtn = Object.assign(el('button', 'ws-btn ctl-xs ws-sessions-compact', STRINGS.compact), { hidden: true });
  compactBtn.setAttribute('type', 'button');
  compactBtn.setAttribute('data-action', 'tmux-compact');
  heading.append(clock, el('span', 'ws-sessions-hd-title', STRINGS.title), compactBtn);
  const list = el('ul', 'ws-sessions-list');
  list.setAttribute('data-role', 'sessions-list');
  root.append(heading, list);
  container.appendChild(root);

  let timer = null, disposed = false, collection = null, emptyNode = null;
  const slots = new WeakMap();

  const onCompactClick = async (e) => {
    e?.stopPropagation?.();
    const res = await api.postJson('/api/tmux/compact', {});
    if (res?.ok && res.data?.ok) { notify(STRINGS.compactDone); onAttached?.({ ok: true, mode: 'compacted' }); void refresh(); }
    else notify(STRINGS.failed(res?.data?.why || res?.error || STRINGS.noTmux));
  };
  compactBtn.addEventListener('click', onCompactClick);

  function createRow(entry) {
    const li = doc.createElement('li');
    const row = el('div', 'ws-sessions-row');
    const name = el('span', 'ws-sessions-name');
    const time = el('span', 'ws-sessions-time');
    row.append(name, time);
    li.appendChild(row);
    const s = { row, name, time, go: null, title: null, project: entry.project };
    li.addEventListener('click', () => onOpenProject?.(s.project.rel));
    slots.set(li, s);
    return li;
  }

  function patchRow(li, { project }) {
    const s = slots.get(li);
    s.project = project;
    const live = project.win !== null && project.win !== undefined;
    const active = live && project.active === true;
    const cls = `ws-sessions-item${live ? ' is-open' : ''}${active ? ' is-active' : ''}`;
    if (li.className !== cls) li.className = cls;
    const rel = String(project.rel ?? '');
    li.setAttribute('title', rel); li.setAttribute('data-rel', rel);
    if (active) li.setAttribute('aria-current', 'true'); else li.removeAttribute('aria-current');
    const nameText = String(project.name ?? project.rel ?? '');
    if (s.name.textContent !== nameText) s.name.textContent = nameText;
    s.time.setAttribute('data-ts', String(project.mtime ?? ''));
    const relTime = formatRelativeTime(project.mtime, now());
    if (s.time.textContent !== relTime) s.time.textContent = relTime;
    if (project.mtime) s.time.setAttribute('title', STRINGS.lastActive(new Date(Number(project.mtime) * (project.mtime < 1e12 ? 1000 : 1)).toLocaleString()));
    else s.time.removeAttribute('title');
    if (project.sid || live) {
      if (!s.go) {
        const go = doc.createElement('button');
        go.setAttribute('type', 'button'); go.setAttribute('data-action', 'session-attach');
        go.addEventListener('click', async (e) => {
          e?.stopPropagation?.();
          const res = await reattach(s.project);
          if (res?.message) notify(res.message);
          if (res?.ok) { onAttached?.(res); void refresh(); }
        });
        s.go = go; s.row.appendChild(go);
      }
      const gCls = `ws-btn ctl-xs ws-session-go${live ? ' is-live' : ''}${active ? ' is-active' : ''}`;
      if (s.go.className !== gCls) s.go.className = gCls;
      const gTxt = live ? `#${project.win}` : STRINGS.resume;
      if (s.go.textContent !== gTxt) s.go.textContent = gTxt;
      s.go.setAttribute('title', active ? STRINGS.activeTitle(project.win) : (live ? STRINGS.switchTitle(project.win) : STRINGS.resumeTitle(String(project.sid).slice(0, 8))));
    } else if (s.go) { s.go.remove(); s.go = null; }
    if (project.title) {
      const txt = String(project.title);
      if (!s.title) { s.title = el('div', 'ws-sessions-title'); li.appendChild(s.title); }
      if (s.title.textContent !== txt) s.title.textContent = txt;
      s.title.setAttribute('title', txt);
    } else if (s.title) { s.title.remove(); s.title = null; }
  }

  function render(projects, meta = null) {
    const canCompact = meta?.can_compact === true;
    const indices = Array.isArray(meta?.win_indices) ? meta.win_indices.filter((n) => Number.isSafeInteger(n) && n >= 1) : [];
    compactBtn.hidden = !canCompact;
    if (canCompact) { const tip = indices.length ? STRINGS.compactTitle(indices) : STRINGS.compact; compactBtn.setAttribute('title', tip); compactBtn.setAttribute('aria-label', tip); }
    if (!projects.length) {
      collection?.dispose(); collection = null;
      if (!emptyNode) { emptyNode = el('li', 'ws-sessions-empty', STRINGS.empty); list.appendChild(emptyNode); }
      return;
    }
    emptyNode?.remove(); emptyNode = null;
    const seen = new Map();
    const entries = projects.map((project) => {
      const base = `${project.rel ?? ''}\0${project.sid ?? ''}\0${project.win ?? ''}`;
      const n = seen.get(base) ?? 0; seen.set(base, n + 1);
      return { id: n ? `${base}#${n}` : base, project };
    });
    collection = reconcileKeyed(list, entries, { create: createRow, patch: patchRow });
  }

  const observer = observeSnapshot({
    want: () => !disposed,
    read: ({ signal }) => api.getJson('/api/sessions', { cache: 'no-store', signal }),
    accept: (res) => { if (!disposed && res?.ok && res.data) render(Array.isArray(res.data.projects) ? res.data.projects : [], res.data); },
  });

  const refresh = () => observer.wake({ join: true });

  function kick({ skipFirst = false } = {}) {
    if (disposed) return;
    if (!isWanted()) { if (timer !== null) clearRepeat(timer); timer = null; observer.suspend(); return; }
    if (timer === null) timer = setRepeat(() => { void refresh(); }, POLL_MS);
    if (!skipFirst) void refresh();
  }

  return {
    root, refresh, kick,
    dispose() {
      disposed = true;
      if (timer !== null) clearRepeat(timer);
      timer = null; observer.dispose(); collection?.dispose(); collection = null;
      emptyNode?.remove(); emptyNode = null; compactBtn.removeEventListener('click', onCompactClick); root.remove?.();
    },
  };
}
