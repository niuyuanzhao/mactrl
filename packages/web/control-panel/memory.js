// Memory page of the control panel: what Claude remembers across projects, entry by entry.
//
// Three lists over one overview: entries grouped by where they hold, skills, and the latest changes
// with undo. Nothing polls: the page reads on open, after its own writes and on Refresh. Every edit
// names the value it was based on; when that value has changed meanwhile the server answers 409 with
// the present state, and the draft stays so that nothing typed is lost.

const PATH = '/api/memory';

const STRINGS = Object.freeze({
  header: 'Claude 的跨项目记忆：规则、事实与技能保存在本机，并备份至 iCloud。',
  entries: '条目',
  skills: '技能',
  changes: '变更记录',
  search: '搜索标题和内容',
  active: '使用中',
  retired: '已停用',
  noRetiredEntries: '暂无已停用的条目。',
  noRetiredSkills: '暂无已停用的技能。',
  allScopes: '全部范围',
  add: '+ 新建',
  notReady: '个人记忆未启用。请在 Claude 集成配置（integration.yaml）中设置 memory_dir，再运行 mactrl sync --only claude-memory。',
  unreachable: '工作台服务不可达',
  http: (status) => `HTTP ${status}`,
  noEntries: '暂无记忆条目。Claude 会记录你确定的规则，也可手动新建条目。',
  noMatch: '没有匹配的结果。',
  noSkills: '暂无技能。Claude 可在完成同类任务后将可复用的流程整理为技能。',
  noChanges: '暂无变更记录。',
  blocked: 'iCloud 备份来自其他记忆库或包含更新的版本，备份已暂停。请选择要使用的版本；另一份将改名保留。',
  keepLocal: '保留本机版本',
  keepCopy: '使用 iCloud 版本',
  keepLocalAsk: '保留本机版本，并将现有 iCloud 备份改名留存？',
  keepCopyAsk: '使用 iCloud 版本，并将现有本机版本改名留存？',
  failing: (n) => `iCloud 备份已连续失败 ${n} 次。`,
  review: (day, said) => `最近一次后台回顾：${day}，${said}`,
  reviewed: { done: '完成', cancelled: '因收到新消息而取消', busy: '已跳过', too_large: '会话文件过大，已跳过', failed: '未完成' },
  // entries
  names: '别名',
  namesHint: '提及别名时，该范围的相关记忆可供 Claude 使用。请用顿号或逗号分隔。',
  pinned: '固定',
  stale: '长期未使用',
  archived: '已归档',
  archivedTitle: '因长期未使用而归档，不再自动提供给 Claude；可手动恢复。',
  except: (label) => `${label} 除外`,
  more: '详情',
  less: '收起',
  edit: '编辑',
  retire: '停用',
  retireAsk: '停用后不再提供给 Claude，可随时恢复',
  restore: '恢复',
  removeEntry: '删除',
  purge: '永久删除',
  purgeAsk: '永久删除此条目及历史记录，无法撤回',
  quote: '原始依据',
  from: (project) => `来自 ${project}`,
  body: '细节',
  noMore: '暂无其他详情。',
  history: '历史版本',
  // form
  title: '标题',
  summary: '内容',
  summaryHint: '用一两句话说明规则或事实',
  bodyHint: '按需读取的补充信息（选填）',
  requires: '适用范围',
  requiresHint: '满足所有适用范围后才会提供给 Claude',
  excepts: '例外',
  cues: '相关',
  cuesHint: '提及这些范围时，会优先检索此条目',
  addScope: '添加…',
  newScope: '新建范围',
  newScopeName: { task_kind: '新建工作类型…', audience: '新建对象…', tool: '新建工具…', domain: '新建领域…', machine: '新建机器范围…' },
  scopeName: '名称',
  remove: '移除',
  kind: '类别',
  kinds: { rule: '规则', fact: '事实' },
  pin: '固定显示',
  pinOn: '已固定',
  pinOff: '未固定',
  pinHint: '每次启动会话时提供给 Claude',
  save: '保存',
  cancel: '取消',
  present: (text) => `当前版本：${text}`,
  again: '再次点击「保存」将以当前草稿覆盖最新版本。',
  // skills
  file: '文件',
  skillAway: '暂时无法读取技能文件',
  retireSkillAsk: (name) => `停用技能「${name}」？停用后可随时恢复。`,
  purgeSkillAsk: (name) => `永久删除技能「${name}」的文件及变更记录，无法撤回。`,
  skillName: '名称（小写字母、数字、连字符）',
  skillTemplate: '---\nname: \ndescription: Use when …\nscopes: []\n---\n\n1. ',
  // changes
  undo: '撤回',
  undone: '已撤回',
  who: { user: '用户', agent: 'Claude', review: '后台回顾', tidy: '自动整理', sync: '同步' },
  did: {
    save: '更新', retire: '停用', restore: '恢复', except: '添加例外', rollback: '撤回', widen: '合并为通用条目', create: '新建技能',
    patch: '更新技能', write_file: '写入技能文件', remove_file: '删除技能文件', delete: '停用技能',
  },
  saved: '新增',
  replaced: '以新条目替换',
  refresh: '刷新',
});

const TYPES = Object.freeze({
  user: '', machine: '机器', project: '项目', audience: '对象', task_kind: '工作类型', tool: '工具', domain: '领域',
});
const TYPE_ORDER = Object.keys(TYPES);
// The card an entry stands in: the narrowest of the scopes it needs.
const HOME_ORDER = ['project', 'audience', 'machine', 'tool', 'task_kind', 'domain', 'user'];
const MAIN_FILE = 'SKILL.md';
const typeOf = (scope) => scope.slice(0, scope.indexOf(':'));

/** Short local time: the clock for today, else month and day, with the year when it is another one. */
export function shortTime(value, now = new Date()) {
  const at = new Date(value);
  const two = (n) => String(n).padStart(2, '0');
  if (at.toDateString() === now.toDateString()) return `${two(at.getHours())}:${two(at.getMinutes())}`;
  const day = `${at.getMonth() + 1}月${at.getDate()}日`;
  return at.getFullYear() === now.getFullYear() ? day : `${at.getFullYear()}年${day}`;
}

/** Build the memory page over the shared control-panel kit. */
export function createMemoryPage(kit) {
  const { api, el, button } = kit;
  const root = el('div', 'cp-pane cp-claude cp-memory');
  const OBS_KEY = 'memory:load';
  let data = null;            // the server's overview, never edited locally
  let mode = 'entries';
  const status = { entries: 'active', skills: 'active' };
  let scope = '';
  let query = '';
  let editor = null;          // {id, node}: the open form, kept across repaints
  let isOpen = false;
  let list = null;
  const details = new Map();  // entry id -> loaded detail; present while its row is unfolded

  const scopes = () => new Map(data.scopes.map((s) => [s.id, s]));
  const label = (id) => scopes().get(id)?.label ?? id.slice(id.indexOf(':') + 1);
  const named = (id) => [TYPES[typeOf(id)], label(id)].filter(Boolean).join(' ');
  const retiredEntries = () => data.retired ?? [];
  const archivedSkills = () => data.archived_skills ?? [];
  const homeOf = (entry) => [...entry.requires].sort((a, b) => HOME_ORDER.indexOf(typeOf(a)) - HOME_ORDER.indexOf(typeOf(b)))[0];

  // -- reading ---------------------------------------------------------------------------------------------

  function load() {
    return kit.observe(OBS_KEY, ({ signal }) => api.getJson(PATH, { signal }), (res) => {
      if (kit.isAuth(res)) return;
      if (!res.ok || !res.data || typeof res.data !== 'object') {
        data = null;
        kit.failIn(root, res.kind === 'network' ? STRINGS.unreachable : kit.replyText(res, STRINGS.http(res.status)));
        return;
      }
      data = res.data;
      paint();
    });
  }

  // One write: the reply is the new overview. A refusal is told next to where it was asked for.
  function write(operation, body, btn, { say, done } = {}) {
    return kit.postAction(`${PATH}/${operation}`, body, btn, {
      busy: null,
      holdDisabled: true,
      interpret(res, target) {
        target.disabled = false;
        if (res.ok) return { ok: true };
        if (res.data?.state?.ready) data = res.data.state;
        const why = res.kind === 'network' ? STRINGS.unreachable : kit.replyText(res, STRINGS.http(res.status));
        if (say) say(why, res.status === 409);
        else { paint(); kit.notify(why); }
        return { handled: true };
      },
      after(state) {
        data = state;
        details.clear();
        done?.();
        paint();
      },
    });
  }

  function action(label, operation, payload, ask = '') {
    const control = button(label, 'cmore', '', async () => {
      if (!ask || await kit.askInline(control, ask)) await write(operation, payload, control);
    });
    return control;
  }

  // -- building blocks -------------------------------------------------------------------------------------

  function tag(text, title = '', tone = '') {
    const node = el('span', `ctag${tone ? ` ${tone}` : ''}`, text);
    if (title) node.title = title;
    return node;
  }

  function field(name, control, hint = '') {
    const row = el('label', 'mfield');
    row.append(el('span', 'mlabel', name), control);
    if (hint) row.appendChild(el('span', 'cwhy', hint));
    return row;
  }

  function input(value, placeholder = '') {
    const node = el('input', 'hin');
    node.value = value;
    node.placeholder = placeholder;
    return node;
  }

  function area(value, rows, placeholder = '') {
    const node = el('textarea', 'hin marea');
    node.value = value;
    node.placeholder = placeholder;
    node.setAttribute('rows', String(rows));
    return node;
  }

  function choice(options, value, onPick) {
    const node = el('select', 'hin');
    for (const group of options) {
      const into = group.label ? el('optgroup') : node;
      if (group.label) { into.setAttribute('label', group.label); node.appendChild(into); }
      for (const [id, text] of group.items) {
        const option = el('option', '', text);
        option.value = id;
        option.setAttribute('value', id);
        into.appendChild(option);
      }
    }
    node.value = value;
    if (onPick) node.addEventListener('change', () => onPick(node.value));
    return node;
  }

  const byType = (ids) => TYPE_ORDER.map((type) => ({
    label: TYPES[type],
    items: ids.filter((id) => typeOf(id) === type).map((id) => [id, label(id)]).sort((a, b) => a[1].localeCompare(b[1])),
  })).filter((group) => group.items.length);

  // Chosen scopes as removable labels, with a menu of the others and a way to name a new one.
  function scopePicker(chosen) {
    const box = el('div', 'mscopes');
    const picked = [...chosen];
    function draw() {
      box.replaceChildren();
      for (const id of picked) {
        const chip = el('span', 'ctag mchip', named(id) || label(id));
        const drop = button('✕', 'cico', STRINGS.remove, () => { picked.splice(picked.indexOf(id), 1); draw(); });
        drop.setAttribute('aria-label', `${STRINGS.remove} ${label(id)}`);
        chip.appendChild(drop);
        box.appendChild(chip);
      }
      const rest = data.scopes.map((s) => s.id).filter((id) => !picked.includes(id));
      const menu = choice([
        { items: [['', STRINGS.addScope]] }, ...byType(rest),
        { label: STRINGS.newScope, items: Object.entries(STRINGS.newScopeName).map(([type, text]) => [`${type}:`, text]) },
      ], '', (value) => {
        if (!value) return;
        if (!value.endsWith(':')) { picked.push(value); draw(); return; }
        const name = input('', STRINGS.scopeName);
        const take = () => { const text = name.value.trim(); if (text && !picked.includes(value + text)) picked.push(value + text); draw(); };
        name.addEventListener('keydown', (e) => { if (e.key === 'Enter') { e.preventDefault(); take(); } });
        name.addEventListener('blur', take);
        menu.replaceWith(name);
        kit.later(() => name.focus(), 0);
      });
      box.appendChild(menu);
    }
    draw();
    return { node: box, get value() { return [...picked]; } };
  }

  // A form in place of a row (or on top for a new one). `collect` returns the body of the write, `present` the
  // value stored now, which the next save is then based on.
  function openForm(id, operation, fields, collect, { base, present } = {}) {
    const node = el('div', 'mform');
    const why = el('div', 'cbad');
    why.hidden = true;
    let known = base;
    const actions = el('div', 'mactions');
    const save = button(STRINGS.save, 'mgo', '', () => write(operation, { ...collect(), ...(known === undefined ? {} : { base: known }) }, save, {
      async say(text, outdated) {
        const now = outdated ? await present?.() : null;
        if (now) known = now.base;
        why.textContent = [text, now?.text ? STRINGS.present(now.text) : '', now ? STRINGS.again : ''].filter(Boolean).join('\n');
        why.hidden = false;
      },
      done() { editor = null; },
    }));
    actions.append(button(STRINGS.cancel, '', '', () => { editor = null; paint(); }), save);
    node.append(...fields, why, actions);
    editor = { id, node };
    paint();
  }

  // -- entries ---------------------------------------------------------------------------------------------

  function editEntry(entry, detail) {
    const title = input(entry?.title ?? '');
    const summary = area(entry?.summary ?? '', 3, STRINGS.summaryHint);
    const body = area(detail?.body ?? '', 3, STRINGS.bodyHint);
    const requires = scopePicker(entry?.requires ?? (scope ? [scope] : ['user:owner']));
    const excepts = scopePicker(entry?.excepts ?? []);
    const cues = scopePicker(entry?.cues ?? []);
    const kind = choice([{ items: Object.entries(STRINGS.kinds) }], entry?.kind ?? 'rule');
    let pinned = entry?.pinned ?? false;
    const pin = button(pinned ? STRINGS.pinOn : STRINGS.pinOff, 'cp-state', '', () => {
      pinned = !pinned;
      pin.textContent = pinned ? STRINGS.pinOn : STRINGS.pinOff;
      pin.setAttribute('aria-pressed', String(pinned));
    });
    pin.setAttribute('aria-pressed', String(pinned));
    pin.setAttribute('aria-label', STRINGS.pin);
    const pinField = el('div', 'mfield mfield-inline');
    pinField.append(el('span', 'mlabel', STRINGS.pin), pin);
    const block = (name, node, hint) => { const row = el('div', 'mfield'); row.append(el('span', 'mlabel', name), node, ...(hint ? [el('span', 'cwhy', hint)] : [])); return row; };
    openForm(entry?.id ?? 'new', 'save', [
      field(STRINGS.title, title), field(STRINGS.summary, summary),
      block(STRINGS.requires, requires.node, STRINGS.requiresHint), block(STRINGS.excepts, excepts.node), block(STRINGS.cues, cues.node, STRINGS.cuesHint),
      field(STRINGS.body, body), field(STRINGS.kind, kind), pinField,
    ], () => ({
      ...(entry ? { id: entry.id } : {}), title: title.value, summary: summary.value, body: body.value, kind: kind.value,
      requires: requires.value, excepts: excepts.value, cues: cues.value, pinned,
    }), {
      base: entry?.updated,
      present: () => { const now = data.entries.find((e) => e.id === entry?.id); return now ? { base: now.updated, text: now.summary } : null; },
    });
    if (!entry) kit.later(() => title.focus(), 0);
  }

  async function withDetail(entry, use) {
    const res = await api.getJson(`${PATH}/item?id=${encodeURIComponent(entry.id)}`);
    if (!isOpen || kit.isAuth(res)) return;
    if (!res.ok) { kit.notify(kit.replyText(res, STRINGS.http(res.status))); return; }
    use(res.data);
  }

  function detailBlock(detail) {
    const box = el('div', 'mdetail');
    const part = (name, text) => { box.append(el('div', 'cek', name), el('div', 'mtext', text)); };
    if (detail.quote) part([STRINGS.quote, detail.from ? STRINGS.from(detail.from) : ''].filter(Boolean).join(' · '), detail.quote);
    if (detail.body) part(STRINGS.body, detail.body);
    const past = detail.history.filter((h) => h.before);
    if (past.length) {
      box.appendChild(el('div', 'cek', STRINGS.history));
      for (const h of past) box.appendChild(el('div', 'mpast', `${shortTime(h.at)} ${STRINGS.who[h.by] ?? h.by}：${h.before}`));
    }
    if (!box.firstChild) box.appendChild(el('div', 'cwhy', STRINGS.noMore));
    return box;
  }

  function entryRow(entry, home, retired) {
    if (editor?.id === entry.id) return editor.node;
    const row = el('div', 'ment');
    const top = el('div', 'ctop');
    top.appendChild(el('div', 'cnm', entry.title));
    if (!retired && entry.pinned) top.appendChild(tag(STRINGS.pinned, STRINGS.pinHint));
    if (!retired && entry.state !== 'active') top.appendChild(tag(STRINGS[entry.state], entry.state === 'archived' ? STRINGS.archivedTitle : '', 'warn'));
    row.append(top, el('div', 'mtext', entry.summary));
    const foot = el('div', 'mfoot');
    const where = el('div', 'mtags');
    where.appendChild(el('span', 'mday', shortTime(entry.updated)));
    for (const id of entry.requires) if (id !== home) where.appendChild(tag(named(id) || label(id)));
    for (const id of entry.excepts) where.appendChild(tag(STRINGS.except(named(id) || label(id))));
    const payload = { id: entry.id, base: entry.updated };
    const shown = details.has(entry.id);
    const acts = el('div', 'macts');
    acts.append(
      button(shown ? STRINGS.less : STRINGS.more, 'cmore', '', () => {
        if (shown) { details.delete(entry.id); paint(); return; }
        void withDetail(entry, (detail) => { details.set(entry.id, detail); paint(); });
      }),
    );
    if (retired) acts.appendChild(action(STRINGS.restore, 'restore', payload));
    else {
      acts.appendChild(button(STRINGS.edit, 'cmore', '', () => void withDetail(entry, (detail) => editEntry(entry, detail))));
      if (entry.state === 'archived') acts.appendChild(action(STRINGS.restore, 'restore', payload));
      acts.appendChild(action(STRINGS.retire, 'retire', payload, STRINGS.retireAsk));
    }
    acts.appendChild(action(retired ? STRINGS.purge : STRINGS.removeEntry, 'purge', payload, STRINGS.purgeAsk));
    foot.append(where, acts);
    row.appendChild(foot);
    if (shown) row.appendChild(detailBlock(details.get(entry.id)));
    return row;
  }

  function editNames(s) {
    const names = area(s.names.join('、'), 2);
    openForm(`names:${s.id}`, 'names', [field(STRINGS.names, names, STRINGS.namesHint)],
      () => ({ id: s.id, names: names.value.split(/[、,，\n]/).map((n) => n.trim()).filter(Boolean) }), {
        base: s.updated,
        present: () => { const now = scopes().get(s.id); return now ? { base: now.updated, text: now.names.join('、') } : null; },
      });
  }

  function paintEntries() {
    const words = query.toLowerCase().split(/\s+/).filter(Boolean);
    const retired = status.entries === 'retired';
    const current = retired ? retiredEntries() : data.entries;
    const scopeNames = scopes();
    const rows = current.filter((e) => {
      if (scope && !e.requires.includes(scope)) return false;
      if (!words.length) return true;
      const names = [...e.requires, ...e.excepts, ...e.cues].flatMap((id) => [named(id), ...(scopeNames.get(id)?.names ?? [])]);
      const searchable = [e.title, e.summary, e.search_text, ...names].join('\n').toLowerCase();
      return words.every((word) => searchable.includes(word));
    });
    if (editor?.id === 'new') { const c = kit.card({ title: STRINGS.add.slice(2), tag: 'div', titleTag: 'div' }).node; c.appendChild(editor.node); list.appendChild(c); }
    if (!rows.length && !editor) { list.appendChild(el('div', 'empty', current.length ? STRINGS.noMatch : retired ? STRINGS.noRetiredEntries : STRINGS.noEntries)); return; }
    const groups = new Map();
    for (const entry of rows) {
      const home = scope || homeOf(entry);
      if (!groups.has(home)) groups.set(home, []);
      groups.get(home).push(entry);
    }
    const order = ([a], [b]) => TYPE_ORDER.indexOf(typeOf(a)) - TYPE_ORDER.indexOf(typeOf(b)) || label(a).localeCompare(label(b));
    for (const [home, members] of [...groups].sort(order)) {
      const s = scopes().get(home);
      const extras = [el('span', 'mcount', String(members.length))];
      if (s && home !== 'user:owner') extras.push(button(STRINGS.names, 'cmore', STRINGS.namesHint, () => editNames(s)));
      const c = kit.card({ title: named(home), tag: 'div', titleTag: 'div', headerExtras: extras }).node;
      if (editor?.id === `names:${home}`) c.appendChild(editor.node);
      for (const entry of members) c.appendChild(entryRow(entry, home, retired));
      list.appendChild(c);
    }
  }

  // -- skills ----------------------------------------------------------------------------------------------

  async function openSkill(name, file = '') {
    const at = `${PATH}/item?id=${encodeURIComponent(`skill:${name}`)}&file=${encodeURIComponent(file)}`;
    const res = await api.getJson(at);
    if (!isOpen || kit.isAuth(res)) return;
    if (!res.ok) { kit.notify(kit.replyText(res, STRINGS.http(res.status))); return; }
    const item = res.data;
    const text = area(item.content, 18);
    text.classList.add('mcode');
    text.spellcheck = false;
    const files = choice([{ items: [MAIN_FILE, ...item.files].map((f) => [f, f]) }], item.file, (f) => void openSkill(name, f === MAIN_FILE ? '' : f));
    openForm(`skill:${name}`, 'skill', [field(STRINGS.file, files), text],
      () => ({ name, file: item.file === MAIN_FILE ? '' : item.file, content: text.value }),
      {
        base: item.base,
        present: async () => { const now = await api.getJson(at); return now.ok ? { base: now.data.base } : null; },
      });
  }

  function newSkill() {
    const name = input('', STRINGS.skillName);
    const text = area(STRINGS.skillTemplate, 12);
    text.classList.add('mcode');
    text.spellcheck = false;
    openForm('new', 'skill', [field(STRINGS.title, name), text], () => ({ action: 'create', name: name.value.trim(), content: text.value }));
    kit.later(() => name.focus(), 0);
  }

  function paintSkills() {
    const words = query.toLowerCase().split(/\s+/).filter(Boolean);
    const retired = status.skills === 'retired';
    const current = retired ? archivedSkills() : data.skills;
    const rows = current.filter((s) => words.every((w) => `${s.name}\n${s.description}`.toLowerCase().includes(w)));
    if (editor?.id === 'new') { const c = kit.card({ title: STRINGS.add.slice(2), tag: 'div', titleTag: 'div' }).node; c.appendChild(editor.node); list.appendChild(c); }
    if (!rows.length && !editor) { list.appendChild(el('div', 'empty', current.length ? STRINGS.noMatch : retired ? STRINGS.noRetiredSkills : STRINGS.noSkills)); return; }
    for (const s of rows) {
      const editing = editor?.id === `skill:${s.name}`;
      const c = kit.card({ title: s.name, tag: 'div', titleTag: 'div', headerExtras: [el('span', 'mday', shortTime(s.updated))] }).node;
      if (editing) { c.classList.add('mwide'); c.appendChild(editor.node); } else {
        const foot = el('div', 'mfoot');
        const where = el('div', 'mtags');
        const acts = el('div', 'macts');
        const payload = { ...(retired ? { handle: s.handle } : { name: s.name }), base: s.base };
        for (const id of s.cues ?? []) where.appendChild(tag(named(id)));
        if (!s.base) acts.appendChild(el('span', 'cwhy', STRINGS.skillAway));
        else {
          if (retired) acts.appendChild(action(STRINGS.restore, 'restore', payload));
          else acts.append(
            button(STRINGS.edit, 'cmore', '', () => void openSkill(s.name)),
            action(STRINGS.retire, 'skill', { ...payload, action: 'retire' }, STRINGS.retireSkillAsk(s.name)),
          );
          acts.appendChild(action(retired ? STRINGS.purge : STRINGS.removeEntry, 'purge', payload, STRINGS.purgeSkillAsk(s.name)));
        }
        foot.append(where, acts);
        c.append(el('div', 'mtext', s.description), foot);
      }
      list.appendChild(c);
    }
  }

  // -- changes ---------------------------------------------------------------------------------------------

  function changeRow(change) {
    const row = el('div', 'ment');
    const top = el('div', 'ctop');
    const did = change.action === 'save' ? (change.ended ? STRINGS.replaced : change.before ? STRINGS.did.save : STRINGS.saved) : STRINGS.did[change.action] ?? change.action;
    top.append(el('div', 'cnm', `${STRINGS.who[change.by] ?? change.by} ${did}「${change.title}」`), el('span', 'mday', shortTime(change.at)));
    if (change.can_undo) {
      const back = action(STRINGS.undo, 'undo', { id: change.id, token: change.token });
      top.appendChild(back);
    }
    row.appendChild(top);
    if (change.file) row.appendChild(el('div', 'cek', change.file));
    if (change.before && change.before !== change.after) row.appendChild(el('div', 'mpast', change.before));
    if (change.after && !change.ended && change.before !== change.after) row.appendChild(el('div', 'mtext', change.after));
    if (change.undone) row.appendChild(el('div', 'cwhy', STRINGS.undone));
    return row;
  }

  function paintChanges() {
    if (!data.changes.length) { list.appendChild(el('div', 'empty', STRINGS.noChanges)); return; }
    const days = new Map();
    for (const change of data.changes) {
      const day = new Date(change.at).toLocaleDateString('zh-CN', { year: 'numeric', month: 'long', day: 'numeric' });
      if (!days.has(day)) days.set(day, []);
      days.get(day).push(change);
    }
    for (const [day, rows] of days) {
      const c = kit.card({ title: day, tag: 'div', titleTag: 'div' }).node;
      for (const change of rows) c.appendChild(changeRow(change));
      list.appendChild(c);
    }
  }

  // -- the page --------------------------------------------------------------------------------------------

  function conflictBox() {
    const box = el('div', 'mconflict');
    box.appendChild(el('div', 'cbad', STRINGS.blocked));
    const acts = el('div', 'macts');
    for (const [keep, text, ask] of [['local', STRINGS.keepLocal, STRINGS.keepLocalAsk], ['copy', STRINGS.keepCopy, STRINGS.keepCopyAsk]]) {
      acts.appendChild(action(text, 'settle', { keep }, ask));
    }
    box.appendChild(acts);
    return box;
  }

  function toolbar() {
    const bar = el('div', 'mbar');
    const pick = el('div', 'svc-pick mpick');
    for (const [id, text, count] of [['entries', STRINGS.entries, data.entries.length], ['skills', STRINGS.skills, data.skills.length], ['changes', STRINGS.changes, 0]]) {
      pick.appendChild(button(count ? `${text} ${count}` : text, id === mode ? 'cur' : '', '', () => { if (mode !== id) { mode = id; editor = null; paint(); } }));
    }
    bar.appendChild(pick);
    if (mode === 'changes') return bar;
    const entries = mode === 'entries';
    const statuses = el('div', 'mstatus');
    for (const [id, count] of [['active', entries ? data.entries.length : data.skills.length], ['retired', entries ? retiredEntries().length : archivedSkills().length]]) {
      const b = button(`${STRINGS[id]} ${count}`, 'cp-state', '', () => {
        if (status[mode] !== id) { status[mode] = id; editor = null; paint(); }
      });
      b.setAttribute('aria-pressed', String(status[mode] === id));
      statuses.appendChild(b);
    }
    bar.appendChild(statuses);
    const find = input(query, STRINGS.search);
    find.type = 'search';
    find.setAttribute('aria-label', STRINGS.search);
    find.addEventListener('input', () => { query = find.value; paintList(); });
    bar.appendChild(find);
    if (mode === 'entries') {
      const used = [...new Set([...data.entries, ...retiredEntries()].flatMap((e) => e.requires))];
      if (scope && !used.includes(scope)) scope = '';
      const where = choice([{ items: [['', STRINGS.allScopes]] }, ...byType(used)], scope, (value) => { scope = value; paintList(); });
      where.setAttribute('aria-label', STRINGS.requires);
      bar.appendChild(where);
    }
    if (status[mode] === 'active') bar.appendChild(button(STRINGS.add, 'mgo', '', () => (mode === 'skills' ? newSkill() : editEntry(null, null))));
    return bar;
  }

  function paintList() {
    list.replaceChildren();
    list.classList.toggle('mone', mode === 'changes');
    ({ entries: paintEntries, skills: paintSkills, changes: paintChanges })[mode]();
  }

  function paint() {
    const top = root.scrollTop;
    root.replaceChildren();
    if (!data) return;
    if (!data.ready) { root.appendChild(el('div', 'empty', STRINGS.notReady)); return; }
    const hd = el('div', 'svc-hd', STRINGS.header);
    if (data.copy.folder) hd.title = data.copy.folder;
    root.appendChild(hd);
    if (data.copy.blocked) root.appendChild(conflictBox());
    else if (data.copy.failures) root.appendChild(el('div', 'cbad', STRINGS.failing(data.copy.failures)));
    root.appendChild(toolbar());
    list = el('div', 'ccols mlist');
    root.appendChild(list);
    paintList();
    const last = data.reviews[data.reviews.length - 1];
    const foot = el('div', 'svc-ft');
    foot.appendChild(button(STRINGS.refresh, '', '', () => void load()));
    if (last) {
      const how = last.ended === 'done' && last.said ? last.said.split('\n')[0] : STRINGS.reviewed[last.ended] ?? STRINGS.reviewed.failed;
      foot.appendChild(kit.clipped('span', 'cother mreview', STRINGS.review(shortTime(last.at), how), last.said));
    }
    root.appendChild(foot);
    root.scrollTop = top;
  }

  function reset() {
    kit.cancelObservation(OBS_KEY);
    data = editor = list = null;
    details.clear();
  }

  return {
    root,
    open() { isOpen = true; void load(); },
    close() { isOpen = false; reset(); root.replaceChildren(); },
    refresh() { if (isOpen) void load(); },
    onVisibility() {},
    dispose() { isOpen = false; reset(); },
  };
}
