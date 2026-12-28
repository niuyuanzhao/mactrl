// Claude page of the control panel: hook toggles, allowlisted env, tier/route reconciliation and
// MCP servers. Every label, hook command, route name and tier comes from the server; nothing here
// restates a business literal.
//
// No polling: nothing on this page changes by itself, and a poll landing mid-edit would wipe the
// draft. Data is read on open, after every write (repainted from the state the server returns)
// and on Refresh. settings.json writes are CAS-guarded with `base` (the last content hash read);
// a 409 repaints the server's current state and never resends the operation. MCP writes have no
// CAS: the Claude CLI owns that file and the server returns the fresh list.

const STRINGS = Object.freeze({
  header: '~/.claude/settings.json：注入每个 Claude Code 会话的配置',
  headerTitle: 'env 修改约 2 秒后对已打开的会话生效（无需重启），'
    + '但钩子和终端中的子进程仍使用会话启动时的值。\n'
    + '本页不自动刷新，修改后会重新读取。',
  parseError: (why) => `此文件当前无法解析（${why}）。`
    + '修复之前，本页拒绝任何写入：在损坏的文件上做增量合并会把损坏的内容写回。',
  specsMissing: '无法读取 claude/ 下的安装器，钩子部分当前为只读。',
  unreachable: '工作台服务不可达',
  notJson: '响应不是 JSON',
  http: (status) => `HTTP ${status}`,
  sendFailed: '无法发送请求',
  writeSendFailed: '无法发送写入请求',
  // hooks
  hookEnabled: '已开启',
  hookDisabled: '已停用',
  hookSaving: '保存中',
  stale: '旧版',
  staleTitle: '已安装的是旧版（命令或超时设置已变更）；启用后将更新为当前版本',
  foreign: (n) => `+${n} 其他`,
  foreignTitle: (n) => `此事件下还有 ${n} 条其他钩子，本页不做任何修改`,
  more: '详情',
  less: '收起',
  riskOff: (text) => `关闭后：${text}`,
  confirmOff: '确定关闭？',
  // env
  envTitle: 'env（注入每个会话的环境变量）',
  tierKeysElsewhere: '（四个档位键在上方卡片中修改。）',
  noEnv: '没有 env 配置。',
  envKeyPlaceholder: 'ANTHROPIC_… 或 CLAUDE_CODE_…',
  envValuePlaceholder: '值',
  secretPlaceholder: (len) => `输入新值（当前值 ${len} 个字符，不显示）`,
  masked: (len) => `••••••••(${len} 个字符）`,
  editIcon: '✎',
  editTitle: '编辑此值',
  notAllowlisted: '不在白名单中（仅接受 ANTHROPIC_* / CLAUDE_CODE_*），本页不修改此项',
  removeIcon: '✕',
  removeEnvTitle: '删除此 env 键',
  confirmDelete: (name) => `删除 ${name}?`,
  save: '保存',
  add: '添加',
  cancel: '取消',
  // tiers
  tiersTitle: '档位 → UCP 路由（核对）',
  tiersError: (why) => `${why}：此部分当前无法核对（不代表配置有误）。`,
  missingRoute: '  ✗ routes.yaml 中没有此路由',
  missingRouteDetail: (route) => `路由 ${route} 不在 routes.yaml 中：UCP 会将此名称`
    + '视为原始的上游模型名直接转发，候选链、冷却和强度表均不生效，且不会报错。',
  pickRoute: '路由',
  pickContext: '上下文',
  edit: '编辑',
  noRoutes: '无法读取 routes.yaml，没有可选的路由',
  unbound: (names) => 'routes.yaml 中还有以下路由，但 Claude Code 的档位均未指向它们'
    + `（可能供其他客户端使用）：${names.join('、')}`,
  // MCP
  mcpTitle: 'MCP 服务器',
  mcpHint: '本页仅支持添加 URL 型（http / sse）',
  mcpHintTitle: '命令行型（stdio）需要填写一条命令，相当于将浏览器接入 exec。\n'
    + '添加命令行型：通过托管插件配置声明，然后运行 mactrl run claude-mcp（或 mpclaude-mcp sync）。',
  loading: '读取中…',
  mcpUnreachable: 'MCP 接口不可达',
  ownerRepo: '仓库管理',
  ownerManual: '手动安装',
  scopeUser: '全局',
  scopeProject: '项目',
  hasSecrets: '含密钥',
  checking: '检查中…',
  connected: '● 已连接',
  cannotConnect: '● 无法连接',
  delete: '删除',
  repoManagedTitle: '由托管配置管理：请从托管插件配置中移除，否则下次同步时会重新安装',
  projectScopeTitle: '这是项目级配置，本页不做修改',
  noServers: '没有任何服务器。',
  mcpNamePlaceholder: '名称（以字母或数字开头）',
  mcpUrlPlaceholder: 'https://…/mcp',
  // footer
  otherKeys: (keys) => `另有 ${keys.length} 个键由 Claude Code 自行管理，`
    + `本页不做修改：${keys.join('、')}`,
  refresh: '刷新',
  addEnv: '+ 添加 env',
  addEnvLabel: '添加 env',
  addMcp: '+ 添加 MCP（URL 型）',
  addMcpLabel: '添加 MCP（URL 型）',
});

const MCP_TRANSPORTS = Object.freeze(['http', 'sse']);
const HEALTH_TIMEOUT_MS = 120000;
const MCP_WRITE_TIMEOUT_MS = 120000;

/** Build the Claude settings + MCP page over the shared control-panel kit. */
export function createClaudePage(kit) {
  const { api, el } = kit;
  const root = el('div', 'cp-pane cp-claude');

  const OBS_KEY = 'claude:load';
  let cst = null;          // server state, the single source of truth (never edited locally)
  let cedit = null;        // env key being edited; '' = adding a new key; null = not editing
  let mcp = null;          // GET /api/claude/mcp result
  let mcpAdd = false;      // the "add MCP" row is open
  let mcpHealth = null;    // GET /api/claude/mcp/health result (slow, separate leg)
  const copen = new Set(); // expanded hook rows (all collapsed by default)
  let gen = 0;             // bumped by every reset: writes started earlier do not repaint
  let isOpen = false;
  let mcpRowsNode = null;
  let addMcpBtn = null;

  function stopClaude() {
    kit.cancelObservation(OBS_KEY);
    kit.cancelObservation(`${OBS_KEY}:mcp`);
  }

  function resetClaude() {
    stopClaude();
    gen += 1;
    cst = null;
    cedit = null;
    mcp = null;
    mcpAdd = false;
    mcpHealth = null;
    mcpRowsNode = addMcpBtn = null;
    copen.clear();
  }

  async function loadClaude(forceHealth) {
    stopClaude();
    await kit.observe(OBS_KEY, async ({ signal, current }) => {
      const res = await api.getJson('/api/claude/settings', { signal });
      if (!current() || kit.isAuth(res)) return null;
      if (res.kind === 'network') { kit.failIn(root, STRINGS.unreachable); return null; }
      if (!res.ok) { kit.failIn(root, STRINGS.http(res.status)); return null; }
      if (!res.data || typeof res.data !== 'object') { kit.failIn(root, STRINGS.notJson); return null; }
      cst = res.data;
      paintClaude();
      await runMcpChain(Boolean(forceHealth), signal, current);
      return true;
    });
  }

  async function runMcpChain(forceHealth, signal, current) {
    const res = await api.getJson('/api/claude/mcp', { signal });
    if (!current() || kit.isAuth(res)) return;
    if (res.kind === 'network' || (res.ok && (!res.data || typeof res.data !== 'object'))) {
      mcp = { servers: [], error: STRINGS.mcpUnreachable };
    } else {
      mcp = res.ok ? res.data : { servers: [], error: STRINGS.http(res.status) };
    }
    patchMcpCard();
    const url = forceHealth ? '/api/claude/mcp/health?force=1' : '/api/claude/mcp/health';
    const healthRes = await api.getJson(url, { signal, timeoutMs: HEALTH_TIMEOUT_MS });
    if (!current() || kit.isAuth(healthRes)) return;
    const health = healthRes.ok && healthRes.data && typeof healthRes.data === 'object' ? healthRes.data.health : null;
    mcpHealth = health && typeof health === 'object' ? health : {};
    if (isOpen) patchMcpCard();
  }

  async function loadMcp(forceHealth) {
    await kit.observe(`${OBS_KEY}:mcp`, ({ signal, current }) => runMcpChain(Boolean(forceHealth), signal, current));
  }

  function patchMcpCard() {
    if (!cst) return;
    // Patch only the MCP card and its Add button so an active env/tier editor draft is never clobbered.
    if (!mcpRowsNode?.parentNode) { paintClaude(); return; }
    mcpRowsNode.replaceChildren();
    if (!mcp) mcpRowsNode.appendChild(el('div', 'cwhy', STRINGS.loading));
    else {
      if (mcp.error) mcpRowsNode.appendChild(el('div', 'cbad', mcp.error));
      for (const sv of Array.isArray(mcp.servers) ? mcp.servers : []) mcpRowsNode.appendChild(mcpRow(sv));
      if (!mcpRowsNode.firstChild) mcpRowsNode.appendChild(el('div', 'cwhy', STRINGS.noServers));
    }
    if (addMcpBtn) addMcpBtn.disabled = !mcp || !!mcp.error;
  }

  // Admit 409 replies for authoritative repaint/readback, never resending the operation.
  function saveClaude(op, btn, scope = 'settings') {
    if (!cst) return;
    const started = gen, isMcp = scope === 'mcp';
    return kit.postAction(isMcp ? '/api/claude/mcp' : '/api/claude/settings/save',
      isMcp ? op : { base: cst.hash, ...op }, btn, {
        busy: op.hook ? STRINGS.hookSaving : null, holdDisabled: true, timeoutMs: isMcp ? MCP_WRITE_TIMEOUT_MS : undefined,
        interpret(res, target, old) {
          if (started !== gen) return { handled: true };
          if (res.kind === 'network') {
            target.disabled = false;
            target.textContent = old;
            if (op.hook) paintClaude(STRINGS.writeSendFailed);
            else kit.failIn(root, isMcp ? STRINGS.sendFailed : STRINGS.writeSendFailed);
            return { handled: true };
          }
          return { ok: true };
        },
        async after(data, res) {
          if (isMcp) {
            if (data.servers) mcp = data;
            mcpAdd = false;
          } else {
            if (data.state) cst = data.state;
            cedit = null;
          }
          paintClaude(res.ok ? '' : data.detail || STRINGS.http(res.status));
          if (isMcp && !data.servers) await loadMcp();
          else if (!isMcp && !res.ok && !data.state) await loadClaude();
        },
      });
  }

  function card(title) {
    return kit.card({ title, tag: 'div', titleTag: 'div' }).node;
  }

  function cancelEdit() {
    cedit = null;
    paintClaude();
  }

  function hookRow(h, dead) {
    const row = el('div', 'chook');
    const toggle = kit.button(h.on ? STRINGS.hookEnabled : STRINGS.hookDisabled, 'cp-state');
    toggle.setAttribute('aria-label', h.label);
    toggle.setAttribute('aria-pressed', String(Boolean(h.on)));
    toggle.disabled = !!dead;
    const top = el('div', 'ctop');
    top.appendChild(el('div', 'cnm', h.label));
    if (h.stale) {
      const tag = el('span', 'ctag warn', STRINGS.stale);
      tag.title = STRINGS.staleTitle;
      top.appendChild(tag);
    }
    if (h.foreign) {
      const tag = el('span', 'ctag', STRINGS.foreign(h.foreign));
      tag.title = STRINGS.foreignTitle(h.foreign);
      top.appendChild(tag);
    }
    const open = copen.has(h.id);
    top.appendChild(kit.button(open ? STRINGS.less : STRINGS.more, 'cmore', '', () => {
      if (open) copen.delete(h.id);
      else copen.add(h.id);
      paintClaude();
    }));
    top.appendChild(toggle);
    row.appendChild(top);

    // At rest: one clamped line of rationale. Expanded: full text, the cost of turning it off
    // and the command body.
    row.appendChild(el('div', `cwhy${open ? '' : ' clamp'}`, h.why));
    if (open) {
      if (h.risk_off) row.appendChild(el('div', 'crisk', STRINGS.riskOff(h.risk_off)));
      row.appendChild(el('div', 'ccmd', h.command));
    }
    toggle.addEventListener('click', async () => {
      // Confirm in its own row so long warnings do not crowd the title and state button.
      if (h.on && h.confirm_off && !await kit.askInline(toggle, h.risk_off || STRINGS.confirmOff)) return;
      await saveClaude({ hook: { id: h.id, on: !h.on } }, toggle);
    });
    return row;
  }

  function envRow(e, dead) {
    const row = el('div', 'cenv'), left = el('div'), btns = el('div');
    if (e) left.appendChild(el('div', 'cek', e.key));
    if (!e || cedit === e.key) {
      const key = e ? null : el('input', 'hin');
      if (key) { key.placeholder = STRINGS.envKeyPlaceholder; left.appendChild(key); }
      const value = el('input', 'hin');
      value.placeholder = e?.secret ? STRINGS.secretPlaceholder(e.len) : e ? '' : STRINGS.envValuePlaceholder;
      if (e && !e.secret) value.value = e.value || '';
      left.appendChild(value);
      const save = kit.button(e ? STRINGS.save : STRINGS.add, '', '', () =>
        saveClaude({ env: { set: { [e?.key ?? key.value.trim()]: value.value } } }, save));
      btns.append(kit.button(STRINGS.cancel, '', '', cancelEdit), save);
      kit.later(() => (key ?? value).focus(), 0);
    } else {
      left.appendChild(el('div', `cev${e.secret ? ' mask' : ''}`, e.secret ? STRINGS.masked(e.len) : (e.value || '')));
      const ed = kit.button(STRINGS.editIcon, 'cico', e.editable ? STRINGS.editTitle : STRINGS.notAllowlisted, () => { cedit = e.key; paintClaude(); });
      const rm = kit.button(STRINGS.removeIcon, 'cico', STRINGS.removeEnvTitle, async () => {
        if (await kit.askInline(rm, STRINGS.confirmDelete(e.key))) await saveClaude({ env: { unset: [e.key] } }, rm);
      });
      ed.disabled = rm.disabled = !!dead || !e.editable;
      btns.append(ed, rm);
    }
    row.append(left, btns);
    return row;
  }

  function envCard(dead) {
    const ce = card(STRINGS.envTitle), all = Array.isArray(cst.env) ? cst.env : [], rest = all.filter((e) => !e.tier);
    rest.forEach((e) => ce.appendChild(envRow(e, dead)));
    if (all.length !== rest.length) ce.appendChild(el('div', 'cwhy', STRINGS.tierKeysElsewhere));
    if (!rest.length) ce.appendChild(el('div', 'cwhy', STRINGS.noEnv));
    if (cedit === '') ce.appendChild(envRow(null, dead));
    return ce;
  }

  function pickRow(title, opts, cur, onPick) {
    const wrap = el('div', 'cpickrow'), pick = el('div', 'svc-pick');
    opts.forEach((o) => { pick.appendChild(kit.button(o.label, o.id === cur ? 'cur' : '', o.note || '', (e) => onPick(o, e.currentTarget))); });
    wrap.append(el('div', 'cpicklb', title), pick);
    return wrap;
  }

  function tierCard(mo, dead) {
    const routes = Array.isArray(mo.routes) ? mo.routes : [], cm = card(STRINGS.tiersTitle);
    if (mo.error) cm.appendChild(el('div', 'cstale', STRINGS.tiersError(mo.error)));
    (mo.tiers || []).forEach((t) => {
      const row = el('div', 'cenv'), left = el('div'), btns = el('div');
      const v = el('div', `cev${t.ok === false ? ' bad' : ''}`, t.value + (t.ok === false ? STRINGS.missingRoute : ''));
      left.append(el('div', 'cek', `${t.tier}  ·  ${t.key}`), v);
      if (t.ok === false) left.appendChild(el('div', 'cbad', STRINGS.missingRouteDetail(t.route)));
      if (cedit === t.key) {
        const setTier = (value, b) => saveClaude({ env: { set: { [t.key]: value } } }, b);
        left.append(
          pickRow(STRINGS.pickRoute, routes.map((rn) => ({ id: rn, label: rn })), t.route, (o, b) => setTier(o.id + (t.ctx || ''), b)),
          pickRow(STRINGS.pickContext, mo.ctx_options || [], t.ctx || '', (o, b) => setTier(t.route + o.id, b)),
        );
        btns.appendChild(kit.button(STRINGS.cancel, '', '', cancelEdit));
      } else {
        const ed = kit.button(STRINGS.edit, '', routes.length ? '' : STRINGS.noRoutes, () => { cedit = t.key; paintClaude(); });
        ed.disabled = !!dead || !routes.length;
        btns.appendChild(ed);
      }
      row.append(left, btns); cm.appendChild(row);
    });
    if ((mo.unbound || []).length) cm.appendChild(el('div', 'cwhy', STRINGS.unbound(mo.unbound)));
    return cm;
  }

  function healthDot(sv) {
    const hs = mcpHealth?.[sv.name];
    const dot = el('span', `cdot ${!mcpHealth ? 'wait' : hs?.ok ? 'ok' : 'bad'}`, !mcpHealth ? STRINGS.checking : hs?.ok ? STRINGS.connected : STRINGS.cannotConnect);
    if (hs?.text) dot.title = hs.text;
    return dot;
  }

  function mcpRow(sv) {
    const row = el('div', 'cenv'), left = el('div'), btns = el('div');
    const k = el('div', 'cek', `${sv.name}  ·  ${sv.type}  ·  ${sv.scope === 'user' ? STRINGS.scopeUser : STRINGS.scopeProject}  ·  `
      + `${sv.owner === 'repo' ? STRINGS.ownerRepo : STRINGS.ownerManual}${sv.has_secrets ? `  ·  ${STRINGS.hasSecrets}` : ''}`);
    k.appendChild(healthDot(sv));
    left.append(k, el('div', 'cev', sv.where + (sv.project ? `   (${sv.project})` : '')));
    const hs = mcpHealth?.[sv.name];
    if (hs && !hs.ok) left.appendChild(el('div', 'cbad', hs.text));
    if (sv.why) left.appendChild(el('div', 'cwhy', sv.why));
    const rm = kit.button(STRINGS.delete, '', sv.owner === 'repo' ? STRINGS.repoManagedTitle : sv.scope !== 'user' ? STRINGS.projectScopeTitle : '', async () => {
      if (await kit.askInline(rm, STRINGS.confirmDelete(sv.name))) await saveClaude({ remove: { name: sv.name } }, rm, 'mcp');
    });
    rm.disabled = sv.owner === 'repo' || sv.scope !== 'user';
    btns.appendChild(rm);
    row.append(left, btns);
    return row;
  }

  function mcpAddRow() {
    const row = el('div', 'cenv'), left = el('div'), btns = el('div'), pick = el('div', 'svc-pick');
    const ni = el('input', 'hin'), ui = el('input', 'hin');
    ni.placeholder = STRINGS.mcpNamePlaceholder; ui.placeholder = STRINGS.mcpUrlPlaceholder;
    let transport = MCP_TRANSPORTS[0];
    for (const t of MCP_TRANSPORTS) {
      pick.appendChild(kit.button(t, t === transport ? 'cur' : '', '', (e) => {
        transport = t;
        for (const node of pick.children) node.classList.toggle('cur', node === e.currentTarget);
      }));
    }
    left.append(ni, ui, pick);
    const add = kit.button(STRINGS.add, '', '', () =>
      saveClaude({ add: { name: ni.value.trim(), url: ui.value.trim(), transport } }, add, 'mcp'));
    btns.append(kit.button(STRINGS.cancel, '', '', () => { mcpAdd = false; row.remove(); }), add);
    row.append(left, btns);
    kit.later(() => ni.focus(), 0);
    return row;
  }

  function mcpCard() {
    const c = card(STRINGS.mcpTitle), hint = el('div', 'cwhy', STRINGS.mcpHint);
    hint.title = STRINGS.mcpHintTitle;
    mcpRowsNode = el('div');
    c.append(hint, mcpRowsNode);
    patchMcpCard();
    if (mcpAdd) c.appendChild(mcpAddRow());
    return c;
  }

  function footer(dead) {
    const ft = el('div', 'svc-ft');
    const rf = kit.button(STRINGS.refresh, '', '', () => {
      cedit = null;
      mcpHealth = null;
      loadClaude(true);
    });
    const add = kit.button(STRINGS.addEnv, '', '', () => {
      cedit = '';
      paintClaude();
    });
    add.setAttribute('aria-label', STRINGS.addEnvLabel);
    add.disabled = dead;
    const addm = kit.button(STRINGS.addMcp, '', '', () => {
      if (mcpAdd) return;
      mcpAdd = true;
      mcpRowsNode.parentNode.appendChild(mcpAddRow());
    });
    addm.setAttribute('aria-label', STRINGS.addMcpLabel);
    addm.disabled = !mcp || !!mcp.error;
    addMcpBtn = addm;
    ft.append(rf, add, addm);
    return ft;
  }

  function paintClaude(note) {
    root.textContent = '';
    mcpRowsNode = addMcpBtn = null;
    if (!cst) return;
    const dead = !!cst.parse_error || !cst.specs_ok;

    const hd = el('div', 'svc-hd', STRINGS.header);
    hd.title = STRINGS.headerTitle;
    root.appendChild(hd);
    if (note) root.appendChild(el('div', 'err', note));
    if (cst.parse_error) root.appendChild(el('div', 'err', STRINGS.parseError(cst.parse_error)));
    else if (!cst.specs_ok) root.appendChild(el('div', 'err', STRINGS.specsMissing));

    // Cards go into an inner wrapper whose height follows its content, so a multi-column layout
    // grows downwards instead of opening extra columns sideways.
    const cols = el('div', 'ccols');
    const groups = [];   // hooks grouped by installer; names and order come from the server
    (cst.hooks || []).forEach((h) => {
      let g = groups.find((x) => x.owner === h.owner);
      if (!g) {
        g = { owner: h.owner, title: h.title, rows: [] };
        groups.push(g);
      }
      g.rows.push(h);
    });
    groups.forEach((g) => {
      const c = card(g.title);
      g.rows.forEach((h) => c.appendChild(hookRow(h, dead)));
      cols.appendChild(c);
    });
    const mo = cst.models || {};
    if (mo.error || (mo.tiers || []).length) cols.appendChild(tierCard(mo, dead));
    cols.appendChild(envCard(dead));
    cols.appendChild(mcpCard());
    root.appendChild(cols);

    // Keys this page does not own: names only, so the page can say honestly what it leaves alone.
    if ((cst.other_keys || []).length) root.appendChild(el('div', 'cother', STRINGS.otherKeys(cst.other_keys)));
    root.appendChild(footer(dead));
  }

  return {
    root,
    open() {
      isOpen = true;
      // Reset first so a half-filled editor from the last visit never returns with new data.
      resetClaude();
      loadClaude();
    },
    close() {
      isOpen = false;
      resetClaude();
    },
    refresh() {
      if (isOpen) loadClaude();
    },
    onVisibility() {},
    dispose() {
      isOpen = false;
      resetClaude();
    },
  };
}
