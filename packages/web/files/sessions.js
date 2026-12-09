// Recent Claude sessions per project folder (GET /api/sessions). Each row jumps the file browser to
// the project; a session with a live tmux window shows "#N" (switch), otherwise "Resume" reattaches
// it through POST /api/sessions/reattach. Polls every 5 s while visible; the DOM is rebuilt only
// when the list changes so the scroll position survives.

const POLL_MS = 5000;

const STRINGS = Object.freeze({
  title: '最近会话',
  empty: '没有会话记录',
  resume: '恢复',
  resumeTitle: (sid) => `在终端中恢复并接入此会话（${sid}）`,
  switchTitle: (win) => `正在终端窗口 #${win} 中运行 · 切换到该窗口`,
  lastActive: (when) => `最近活动：${when}`,
  switched: (i, name) => `已切换到终端 #${i} · ${name}`,
  resumed: (name) => `已在终端中恢复 · ${name}`,
  failed: (why) => `未能接入终端：${why}`,
  noTmux: 'tmux 未运行',
});

/** Compact relative time like the file list ("now", "5m", "3h", "2d", then a date). */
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

export async function reattachSession(api, project) {
  const res = await api.postJson('/api/sessions/reattach', { rel: project.rel, sid: project.sid });
  const data = res?.data && typeof res.data === 'object' ? res.data : {};
  if (res?.ok && data.ok) {
    return {
      ok: true,
      mode: data.mode,
      index: data.i ?? null,
      message: data.mode === 'switched' ? STRINGS.switched(data.i, project.name) : STRINGS.resumed(project.name),
    };
  }
  return { ok: false, message: STRINGS.failed(data.why || res?.error || STRINGS.noTmux) };
}

export function mountSessionsList({
  container,
  document: doc = container?.ownerDocument ?? globalThis.document,
  api,
  reattach = (project) => reattachSession(api, project),
  onOpenProject,
  onAttached,
  notify = () => {},
  isWanted = () => true,
  setRepeat = (fn, ms) => setInterval(fn, ms),
  clearRepeat = (id) => clearInterval(id),
  now = () => Date.now(),
} = {}) {
  if (!container || !doc || !api) throw new TypeError('Expected container, document and api.');
  const root = doc.createElement('section');
  root.className = 'ws-sessions';
  const heading = doc.createElement('div');
  heading.className = 'ws-sessions-hd';
  const clock = doc.createElement('span');
  clock.className = 'ws-sessions-ic';
  clock.setAttribute('aria-hidden', 'true');
  clock.textContent = '◷';
  const headingText = doc.createElement('span');
  headingText.className = 'ws-sessions-hd-title';
  headingText.textContent = STRINGS.title;
  heading.append(clock, headingText);
  const list = doc.createElement('ul');
  list.className = 'ws-sessions-list';
  list.setAttribute('data-role', 'sessions-list');
  root.append(heading, list);
  container.appendChild(root);
  let key = '';
  let generation = 0;
  let timer = null;
  let disposed = false;
  const rowOffs = [];

  function clearRows() {
    for (const off of rowOffs.splice(0)) off();
    list.replaceChildren();
  }

  function bind(node, type, fn) {
    node.addEventListener(type, fn);
    rowOffs.push(() => node.removeEventListener(type, fn));
  }

  function render(projects) {
    const prevScroll = list.scrollTop;
    clearRows();
    if (!projects.length) {
      const li = doc.createElement('li');
      li.className = 'ws-sessions-empty';
      li.textContent = STRINGS.empty;
      list.appendChild(li);
      return;
    }
    for (const project of projects) {
      const li = doc.createElement('li');
      li.className = 'ws-sessions-item';
      li.setAttribute('title', String(project.rel ?? ''));
      li.setAttribute('data-rel', String(project.rel ?? ''));
      const row = doc.createElement('div');
      row.className = 'ws-sessions-row';
      const name = doc.createElement('span');
      name.className = 'ws-sessions-name';
      name.textContent = String(project.name ?? project.rel ?? '');
      const time = doc.createElement('span');
      time.className = 'ws-sessions-time';
      time.setAttribute('data-ts', String(project.mtime ?? ''));
      time.textContent = formatRelativeTime(project.mtime, now());
      if (project.mtime) time.setAttribute('title', STRINGS.lastActive(new Date(Number(project.mtime) * (project.mtime < 1e12 ? 1000 : 1)).toLocaleString()));
      row.append(name, time);
      if (project.sid) {
        const live = project.win !== null && project.win !== undefined;
        const go = doc.createElement('button');
        go.setAttribute('type', 'button');
        go.className = `ws-btn ctl-xs ws-session-go${live ? ' is-live' : ''}`;
        go.setAttribute('data-action', 'session-attach');
        go.textContent = live ? `#${project.win}` : STRINGS.resume;
        go.setAttribute('title', live ? STRINGS.switchTitle(project.win) : STRINGS.resumeTitle(String(project.sid).slice(0, 8)));
        bind(go, 'click', async (event) => {
          event?.stopPropagation?.();
          const res = await reattach(project);
          if (res?.message) notify(res.message);
          if (res?.ok) {
            onAttached?.(res);
            void refresh();
          }
        });
        row.appendChild(go);
      }
      li.appendChild(row);
      if (project.title) {
        const title = doc.createElement('div');
        title.className = 'ws-sessions-title';
        title.textContent = String(project.title);
        title.setAttribute('title', String(project.title));
        li.appendChild(title);
      }
      bind(li, 'click', () => onOpenProject?.(project.rel));
      list.appendChild(li);
    }
    if (prevScroll) list.scrollTop = prevScroll;
  }

  async function refresh() {
    if (disposed) return null;
    const gen = ++generation;
    const res = await api.getJson('/api/sessions', { cache: 'no-store' });
    if (disposed || gen !== generation || !res?.ok || !res.data) return res ?? null;
    const projects = Array.isArray(res.data.projects) ? res.data.projects : [];
    const next = JSON.stringify(projects);
    if (next === key && list.children.length) {
      for (const time of list.querySelectorAll('[data-ts]')) {
        time.textContent = formatRelativeTime(time.getAttribute('data-ts'), now());
      }
      return res;
    }
    key = next;
    render(projects);
    return res;
  }

  function kick({ skipFirst = false } = {}) {
    if (disposed) return;
    if (!isWanted()) {
      if (timer !== null) clearRepeat(timer);
      timer = null;
      return;
    }
    if (timer === null) timer = setRepeat(() => { void refresh(); }, POLL_MS);
    if (!skipFirst) void refresh();
  }

  return {
    root,
    refresh,
    kick,
    dispose() {
      disposed = true;
      if (timer !== null) clearRepeat(timer);
      timer = null;
      clearRows();
      root.remove?.();
    },
  };
}
