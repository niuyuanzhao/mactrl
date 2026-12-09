// Obsidian-style knowledge-base browser: folder tree (drawer on narrow panes), reading view
// (title + properties + body + backlinks + related), note editing/rename/delete, relationship
// graph and the learning profile page.
import { T } from './strings.js';
import { explainRoutes, kbAssetUrl, resultDetail } from './wire.js';
import { explainerIcons } from './dom.js';
import { mountKbGraph } from './kb-graph.js';
import { createKbProfile } from './kb-profile.js';

const NARROW_PX = 640;
const FRONTMATTER_RE = /^---\s*\n[\s\S]*?\n---\s*(?:\n|$)/;

function noteName(note) {
  const base = String(note?.rel_path || '').split('/').pop().replace(/\.md$/i, '');
  return note?.title || base || T.untitled;
}

export function buildFolderTree(notes) {
  const root = { name: '', path: '', dirs: new Map(), files: [] };
  for (const note of Array.isArray(notes) ? notes : []) {
    const parts = String(note?.rel_path || '').split('/');
    parts.pop();
    let cur = root;
    let acc = '';
    for (const part of parts) {
      acc = acc ? `${acc}/${part}` : part;
      if (!cur.dirs.has(part)) cur.dirs.set(part, { name: part, path: acc, dirs: new Map(), files: [] });
      cur = cur.dirs.get(part);
    }
    cur.files.push(note);
  }
  return root;
}

export function mountKbBrowser({ api, kit, md, confirm, notify, timers = globalThis, requestFrame, cancelFrame, ResizeObserver: RO }) {
  const element = kit.el('div', 'ob');
  element.setAttribute('data-role', 'kb-browser');
  let notes = [];
  let view = 'note';
  let curNote = null;
  let filterQ = '';
  const collapsed = new Set();
  let sideWide = true;
  let sideNarrow = false;
  let editing = null;
  let saving = false;
  let graph = null;
  let graphSeq = 0;
  let searchTimer = 0;
  let disposed = false;
  let treeEl = null;

  const profile = createKbProfile({
    api, kit, notify,
    onNotesChanged: () => refreshNotes(),
    onRepaint: () => { if (view === 'profile') render(); else paintProfileBanner(); },
  });

  const isNarrow = () => {
    const width = element.parentNode?.clientWidth ?? element.clientWidth ?? 0;
    return width > 0 && width < NARROW_PX;
  };
  const sideShown = (narrow) => (narrow ? sideNarrow || (view === 'note' && !curNote) : sideWide);

  function relayout() {
    const narrow = isNarrow();
    element.classList.toggle('ob-narrow', narrow);
    element.classList.toggle('ob-side-on', sideShown(narrow));
  }

  let profileBanner = null;
  function paintProfileBanner() {
    if (!profileBanner) return;
    profileBanner.replaceChildren();
    const show = Boolean(profile.profileError && view !== 'profile');
    profileBanner.hidden = !show;
    if (show) profileBanner.appendChild(profile.errorBanner(profile.profileError, false));
  }

  async function refreshNotes() {
    const res = await api.getJson(explainRoutes.kbNotes, { cache: 'no-store' });
    if (disposed) return res;
    if (res.ok && res.data) {
      notes = Array.isArray(res.data.notes) ? res.data.notes : [];
      profile.setProfile(res.data.profile, res.data.profile_error);
      render();
      if (view === 'profile') void profile.refreshMemory(filterQ, true);
    } else {
      notify(resultDetail(res, T.kbLoadFailed), 'alert');
    }
    return res;
  }

  async function openNote(target) {
    const res = await api.getJson(`${explainRoutes.kbNote}?target=${encodeURIComponent(target)}`, { cache: 'no-store' });
    if (disposed) return res;
    if (!res.ok || !res.data) {
      notify(resultDetail(res, T.noteMissing(target)), 'alert');
      return res;
    }
    curNote = res.data;
    view = 'note';
    sideNarrow = false;
    editing = null;
    saving = false;
    // Reveal the active file: expand every ancestor folder.
    const parts = String(curNote.rel_path || '').split('/');
    let acc = '';
    for (const part of parts.slice(0, -1)) {
      acc = acc ? `${acc}/${part}` : part;
      collapsed.delete(acc);
    }
    render();
    return res;
  }

  function showProfile() {
    view = 'profile';
    sideNarrow = false;
    render();
    void profile.refreshMemory(filterQ, true);
  }

  function scheduleQuery(immediate) {
    if (searchTimer) timers.clearTimeout(searchTimer);
    searchTimer = 0;
    const run = () => {
      if (disposed) return;
      if (view === 'profile') void profile.refreshMemory(filterQ, true);
      else if (view === 'graph') void drawGraph();
    };
    if (immediate) run();
    else searchTimer = timers.setTimeout(() => { searchTimer = 0; run(); }, 250);
  }

  function fileRow(note, withFolder) {
    const on = view === 'note' && curNote?.rel_path === note.rel_path;
    const row = kit.button('', `ob-row ob-file${on ? ' on is-active' : ''}`, note.rel_path, () => void openNote(note.rel_path));
    row.setAttribute('data-rel', note.rel_path || '');
    row.appendChild(kit.el('span', 'ob-name', noteName(note)));
    if (withFolder) {
      const folder = String(note.rel_path || '').split('/').slice(0, -1).join('/');
      if (folder) row.appendChild(kit.el('span', 'ob-folder', folder));
    }
    if (note.lean_verified) row.appendChild(kit.el('span', 'ob-flag', 'Lean'));
    return row;
  }

  function renderLevel(container, node) {
    const cmp = (a, b) => a.localeCompare(b, undefined, { numeric: true });
    for (const dir of [...node.dirs.values()].sort((a, b) => cmp(a.name, b.name))) {
      const isClosed = collapsed.has(dir.path);
      const row = kit.button('', `ob-row ob-dir${isClosed ? ' closed' : ''}`, dir.path);
      row.setAttribute('data-dir', dir.path);
      row.setAttribute('aria-expanded', String(!isClosed));
      row.append(kit.icon(explainerIcons.chevron), kit.el('span', 'ob-name', dir.name));
      const kids = kit.el('div', 'ob-kids');
      kids.hidden = isClosed;
      row.addEventListener('click', () => {
        if (collapsed.has(dir.path)) collapsed.delete(dir.path);
        else collapsed.add(dir.path);
        const nowClosed = collapsed.has(dir.path);
        row.classList.toggle('closed', nowClosed);
        row.setAttribute('aria-expanded', String(!nowClosed));
        kids.hidden = nowClosed;
      });
      container.append(row);
      renderLevel(kids, dir);
      container.append(kids);
    }
    for (const note of [...node.files].sort((a, b) => cmp(noteName(a), noteName(b)))) container.appendChild(fileRow(note, false));
  }

  function fillTree(tree) {
    tree.replaceChildren();
    const pin = kit.button('', `ob-row ob-file ob-pin${view === 'profile' ? ' on is-active' : ''}`, T.profileTitle, showProfile);
    pin.setAttribute('data-action', 'kb-profile');
    pin.append(kit.el('span', 'ob-ico', '◎'), kit.el('span', 'ob-name', T.profileShort));
    if (profile.profileError) pin.appendChild(kit.el('span', 'ob-flag is-alert', T.readFailed));
    tree.appendChild(pin);
    const q = filterQ.trim().toLowerCase();
    if (q) {
      const hits = notes.filter((n) => `${n.title} ${n.rel_path} ${(n.tags || []).join(' ')}`.toLowerCase().includes(q));
      if (!hits.length) tree.appendChild(kit.el('div', 'ob-none', T.noMatchingNotes));
      for (const note of hits) tree.appendChild(fileRow(note, true));
      return;
    }
    renderLevel(tree, buildFolderTree(notes));
  }

  function renderProps(page, note) {
    const fm = note.frontmatter || {};
    const props = [];
    if (note.tags?.length) props.push(['tags', note.tags]);
    if (note.category) props.push(['category', note.category]);
    if (note.domain && note.domain !== note.category) props.push(['domain', note.domain]);
    if (fm.mastery) props.push(['mastery', String(fm.mastery)]);
    if (fm.lean_verified) props.push(['lean', T.leanVerifiedProp]);
    for (const key of ['created', 'updated', 'date', 'source']) if (fm[key]) props.push([key, String(fm[key])]);
    if (!props.length) return;
    const det = kit.el('details', 'ob-props');
    det.open = true;
    det.appendChild(kit.el('summary', '', T.properties));
    for (const [key, value] of props) {
      const row = kit.el('div', 'ob-prop');
      row.appendChild(kit.el('span', 'ob-pk', key));
      const val = kit.el('span', 'ob-pv');
      if (Array.isArray(value)) for (const tag of value) val.appendChild(kit.el('span', 'ob-tag', `#${tag}`));
      else val.textContent = value;
      row.appendChild(val);
      det.appendChild(row);
    }
    page.appendChild(det);
  }

  async function saveEdit(note) {
    const newRel = editing.path.trim();
    if (!newRel || !editing.content.trim()) {
      notify(T.pathContentRequired, 'alert');
      return;
    }
    saving = true;
    render();
    const res = await api.postJson(explainRoutes.kbNoteUpdate, { old_rel_path: note.rel_path, rel_path: newRel, content: editing.content });
    saving = false;
    if (res.ok && res.data?.ok) {
      const savedRel = res.data.note?.rel_path || newRel;
      editing = null;
      notify(T.savedNote(savedRel));
      await refreshNotes();
      await openNote(savedRel);
    } else {
      notify(resultDetail(res, T.saveFailed), 'alert');
      render();
    }
  }

  async function deleteNote(note, button) {
    if (!await confirm(T.deleteNoteConfirm(note.rel_path || noteName(note)), T.delete)) return;
    button.disabled = true;
    const res = await api.postJson(explainRoutes.kbNoteDelete, { rel_path: note.rel_path });
    button.disabled = false;
    if (res.ok && res.data?.ok) {
      curNote = null;
      editing = null;
      view = 'note';
      notify(T.deletedNote(res.data.rel_path || note.rel_path));
      await refreshNotes();
    } else {
      notify(resultDetail(res, T.deleteFailed), 'alert');
    }
  }

  function renderNotePage(container, note) {
    const page = kit.el('article', 'ob-page');
    page.setAttribute('data-note-rel', note.rel_path || '');
    const titleRow = kit.el('div', 'ob-title-row');
    titleRow.appendChild(kit.el('h1', 'ob-title', note.title || noteName(note)));
    const acts = kit.el('div', 'ob-note-acts');
    if (editing) {
      const save = kit.button(saving ? T.saving : T.save, 'ctl-sm is-active', T.saveNoteTitle, () => void saveEdit(note));
      save.setAttribute('data-action', 'kb-save');
      save.disabled = saving;
      const cancel = kit.button(T.cancel, 'ctl-sm', T.discardEditTitle, () => { editing = null; render(); });
      cancel.disabled = saving;
      acts.append(save, cancel);
    } else {
      const edit = kit.button(T.edit, 'ctl-sm', T.editNoteTitle, () => {
        editing = { path: note.rel_path || '', content: note.content || '' };
        render();
      });
      edit.setAttribute('data-action', 'kb-edit');
      acts.appendChild(edit);
      if (note.rel_path) {
        acts.appendChild(profile.ragControl('note', note.rel_path, note.rag_excluded === true, (value) => {
          note.rag_excluded = value;
          const entry = notes.find((n) => n.rel_path === note.rel_path);
          if (entry) entry.rag_excluded = value;
          if (curNote === note) render();
        }));
      }
    }
    const del = kit.button(T.delete, 'ctl-sm is-alert', T.deleteNoteTitle, () => void deleteNote(note, del));
    del.setAttribute('data-action', 'kb-delete');
    del.disabled = saving;
    acts.appendChild(del);
    titleRow.appendChild(acts);
    page.appendChild(titleRow);
    if (editing) {
      const editor = kit.el('div', 'ob-editor');
      const pathRow = kit.el('div', 'ex-cfg-row ob-edit-path');
      pathRow.appendChild(kit.el('label', '', T.pathRename));
      const pathIn = kit.el('input', 'ws-input ctl-sm');
      pathIn.type = 'text';
      pathIn.value = editing.path;
      pathIn.placeholder = T.pathPlaceholder;
      pathIn.disabled = saving;
      pathIn.setAttribute('data-role', 'kb-edit-path');
      pathIn.addEventListener('input', () => { editing.path = String(pathIn.value ?? ''); });
      pathRow.appendChild(pathIn);
      const ta = kit.el('textarea', 'ex-note-edit ob-edit-ta');
      ta.value = editing.content;
      ta.disabled = saving;
      ta.setAttribute('data-role', 'kb-edit-content');
      ta.addEventListener('input', () => { editing.content = String(ta.value ?? ''); });
      editor.append(pathRow, ta);
      page.appendChild(editor);
      container.appendChild(page);
      return;
    }
    renderProps(page, note);
    const content = kit.el('div', 'ex-md ob-content');
    md.render(content, String(note.content || '').replace(FRONTMATTER_RE, ''), {
      wiki: (target) => () => void openNote(target),
      img: (ref) => kbAssetUrl(ref),
    });
    page.appendChild(content);
    const backlinks = Array.isArray(note.backlinks) ? note.backlinks : [];
    const blSec = kit.el('details', 'ob-sec ob-backlinks');
    blSec.open = true;
    blSec.appendChild(kit.el('summary', '', T.backlinks(backlinks.length)));
    if (!backlinks.length) blSec.appendChild(kit.el('div', 'ob-none', T.noBacklinks));
    for (const link of backlinks) {
      const row = kit.button('', 'ob-link-item', link.src_rel, () => void openNote(link.src_rel));
      row.setAttribute('data-backlink', link.src_rel || '');
      row.append(kit.el('span', 'ob-link-t', link.title || link.src_rel), kit.el('span', 'ob-folder', String(link.src_rel || '').split('/').slice(0, -1).join('/')));
      blSec.appendChild(row);
    }
    page.appendChild(blSec);
    const related = Array.isArray(note.related_suggestions) ? note.related_suggestions : [];
    if (related.length) {
      const sec = kit.el('details', 'ob-sec');
      sec.appendChild(kit.el('summary', '', T.relatedUnlinked(related.length)));
      for (const s of related) {
        const row = kit.button('', 'ob-link-item', s.rel_path, () => void openNote(s.rel_path));
        row.appendChild(kit.el('span', 'ob-link-t', s.title));
        if (s.snippet) row.appendChild(kit.el('span', 'ob-snip', s.snippet));
        sec.appendChild(row);
      }
      page.appendChild(sec);
    }
    container.appendChild(page);
  }

  async function drawGraph() {
    graph?.stop();
    graph = null;
    const box = element.querySelector?.('.ob-graph');
    if (!box) return null;
    const seq = ++graphSeq;
    const q = filterQ.trim();
    box.replaceChildren(kit.el('div', 'ob-none', T.graphLoading));
    const res = await api.getJson(q ? `${explainRoutes.kbGraph}?graphiti_query=${encodeURIComponent(q)}` : explainRoutes.kbGraph, { cache: 'no-store' });
    if (disposed || seq !== graphSeq || element.querySelector?.('.ob-graph') !== box) return res;
    if (!res.ok || !res.data) {
      box.replaceChildren(kit.el('div', 'ob-none is-alert', resultDetail(res, T.graphLoadFailed)));
      return res;
    }
    profile.setProfileError(res.data.profile_error);
    paintProfileBanner();
    graph = mountKbGraph({
      container: box, data: res.data, kit, query: q, currentId: curNote?.rel_path ?? null,
      onOpenNote: (id) => void openNote(id), onOpenProfile: showProfile,
      ...(requestFrame ? { requestFrame } : {}), ...(cancelFrame ? { cancelFrame } : {}), ...(RO !== undefined ? { ResizeObserver: RO } : {}),
    });
    return res;
  }

  function render() {
    if (disposed) return;
    if (graph && view !== 'graph') {
      graph.stop();
      graph = null;
    }
    element.replaceChildren();
    const side = kit.el('aside', 'ob-side');
    const sideHd = kit.el('div', 'ob-side-hd');
    const search = kit.el('input', 'ws-input ctl-sm ob-search');
    search.type = 'search';
    search.placeholder = T.kbSearchPlaceholder;
    search.value = filterQ;
    search.setAttribute('data-role', 'kb-search');
    search.addEventListener('input', () => {
      filterQ = String(search.value ?? '');
      if (treeEl) fillTree(treeEl);
      scheduleQuery(false);
    });
    search.addEventListener('keydown', (event) => {
      if (event.key === 'Enter') {
        filterQ = String(search.value ?? '');
        scheduleQuery(true);
      }
    });
    sideHd.appendChild(search);
    treeEl = kit.el('div', 'ob-tree');
    fillTree(treeEl);
    side.append(sideHd, treeEl, kit.el('div', 'ob-side-ft', T.noteCount(notes.length)));

    const main = kit.el('section', 'ob-main');
    const hd = kit.el('div', 'ob-hd');
    const toggleSide = kit.iconButton(explainerIcons.sidebar, 'ctl-sm', T.toggleFileList, () => {
      if (isNarrow()) sideNarrow = !sideShown(true);
      else sideWide = !sideWide;
      relayout();
    });
    toggleSide.setAttribute('data-action', 'kb-toggle-side');
    const crumb = kit.el('div', 'ob-crumb');
    if (view === 'graph') crumb.appendChild(kit.el('span', 'cur', T.graph));
    else if (view === 'profile') crumb.appendChild(kit.el('span', 'cur', T.profileShort));
    else if (curNote) {
      const parts = String(curNote.rel_path || '').split('/');
      for (const part of parts.slice(0, -1)) crumb.append(kit.el('span', '', part), kit.el('span', 'sep', '/'));
      crumb.appendChild(kit.el('span', 'cur', curNote.title || parts[parts.length - 1]));
    }
    const graphBtn = kit.iconButton(explainerIcons.graph, `ctl-sm${view === 'graph' ? ' is-active' : ''}`, T.graph, () => {
      view = view === 'graph' ? 'note' : 'graph';
      render();
    });
    graphBtn.setAttribute('data-action', 'kb-graph');
    graphBtn.setAttribute('aria-pressed', String(view === 'graph'));
    hd.append(toggleSide, crumb, graphBtn);
    profileBanner = kit.el('div', 'ob-banner-slot');
    const pageView = kit.el('div', 'ob-view');
    main.append(hd, profileBanner, pageView);
    paintProfileBanner();
    if (view === 'graph') pageView.classList.add('ob-graph');
    else if (view === 'profile') profile.render(pageView);
    else if (curNote) renderNotePage(pageView, curNote);
    else {
      const empty = kit.el('div', 'ob-empty');
      empty.appendChild(kit.el('div', 'ob-empty-t', notes.length ? T.pickNote : T.vaultEmpty));
      empty.appendChild(kit.el('div', 'ob-empty-s', notes.length ? T.orOpenGraph : T.vaultEmptyHint));
      pageView.appendChild(empty);
    }
    const scrim = kit.el('div', 'ob-scrim');
    scrim.addEventListener('click', () => {
      sideNarrow = false;
      relayout();
    });
    element.append(side, scrim, main);
    relayout();
    if (view === 'graph') void drawGraph();
  }

  function dispose() {
    disposed = true;
    graph?.stop();
    graph = null;
    if (searchTimer) timers.clearTimeout(searchTimer);
    element.remove?.();
  }

  return {
    element,
    activate: refreshNotes,
    refreshNotes,
    openNote,
    showProfile,
    showGraph() { view = 'graph'; render(); },
    relayout,
    render,
    dispose,
    get view() { return view; },
    get currentNote() { return curNote; },
  };
}
