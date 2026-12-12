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
  hookOff: '关闭此钩子',
  hookOn: '安装此钩子',
  stale: '旧版',
  staleTitle: '已安装的是旧版（命令或超时设置已变更）；开启开关即更新为当前版本',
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

  let cst = null;          // server state, the single source of truth (never edited locally)
  let cedit = null;        // env key being edited; '' = adding a new key; null = not editing
  let mcp = null;          // GET /api/claude/mcp result
  let mcpAdd = false;      // the "add MCP" row is open
  let mcpHealth = null;    // GET /api/claude/mcp/health result (slow, separate leg)
  const copen = new Set(); // expanded hook rows (all collapsed by default)
  let ctl = null;          // AbortController of the current read chain
  let gen = 0;             // bumped by every reset: writes started earlier do not repaint
  let isOpen = false;

  function stopClaude() {
    if (ctl) {
      ctl.abort();
      ctl = null;
    }
  }

  function resetClaude() {
    stopClaude();
    gen += 1;
    cst = null;
    cedit = null;
    mcp = null;
    mcpAdd = false;
    mcpHealth = null;
    copen.clear();
  }

  const stale = (c) => c.signal.aborted || ctl !== c;

  async function loadClaude(forceHealth) {
    stopClaude();
    const c = new AbortController();
    ctl = c;
    const res = await api.getJson('/api/claude/settings', { signal: c.signal });
    if (stale(c)) return;
    if (kit.isAuth(res)) return;
    if (res.kind === 'network') {
      kit.failIn(root, STRINGS.unreachable);
      return;
    }
    if (!res.ok) {
      kit.failIn(root, STRINGS.http(res.status));
      return;
    }
    if (!res.data || typeof res.data !== 'object') {
      kit.failIn(root, STRINGS.notJson);
      return;
    }
    cst = res.data;
    paintClaude();
    loadMcp(forceHealth, c);   // separate leg: each fails on its own
  }

  async function loadMcp(forceHealth, parentCtl) {
    let c = parentCtl || ctl;
    if (!c) {
      c = new AbortController();
      ctl = c;
    }
    const res = await api.getJson('/api/claude/mcp', { signal: c.signal });
    if (stale(c)) return;
    if (kit.isAuth(res)) return;
    if (res.kind === 'network' || (res.ok && (!res.data || typeof res.data !== 'object'))) {
      mcp = { servers: [], error: STRINGS.mcpUnreachable };
    } else {
      mcp = res.ok ? res.data : { servers: [], error: STRINGS.http(res.status) };
    }
    paintClaude();
    loadMcpHealth(!!forceHealth, c);   // slow (it really connects), so the list paints first
  }

  // The only observation on this page of whether a server actually works.
  async function loadMcpHealth(force, parentCtl) {
    const c = parentCtl || ctl;
    const url = force ? '/api/claude/mcp/health?force=1' : '/api/claude/mcp/health';
    const res = await api.getJson(url, { signal: c.signal, timeoutMs: HEALTH_TIMEOUT_MS });
    if (stale(c)) return;
    if (kit.isAuth(res)) return;
    const health = res.ok && res.data && typeof res.data === 'object' ? res.data.health : null;
    mcpHealth = health && typeof health === 'object' ? health : {};
    if (isOpen) paintClaude();
  }

  // Shared write leg: disable the button, POST, then hand back {res, d, note} unless the page was
  // reset meanwhile (null), the session expired (null, silent) or the request never left (null,
  // button re-enabled, page-level error).
  async function writeOnce(path, body, btn, sendFailed, opts) {
    const started = gen;
    if (btn) btn.disabled = true;
    const res = await api.postJson(path, body, opts);
    if (started !== gen || kit.isAuth(res)) return null;
    if (res.kind === 'network') {
      if (btn) btn.disabled = false;
      kit.failIn(root, sendFailed);
      return null;
    }
    const d = res.data && typeof res.data === 'object' ? res.data : {};
    return { res, d, note: res.ok ? '' : (d.detail || STRINGS.http(res.status)) };
  }

  async function saveMcp(op, btn) {
    const got = await writeOnce('/api/claude/mcp', op, btn, STRINGS.sendFailed, { timeoutMs: MCP_WRITE_TIMEOUT_MS });
    if (!got) return;
    if (got.d.servers) mcp = got.d;
    mcpAdd = false;
    paintClaude(got.note);
    if (!got.d.servers) await loadMcp();
  }

  // One write. Success or failure, repaint from the state the server returns: a locally guessed
  // state could show a switch position the file does not have.
  async function saveClaude(op, btn) {
    if (!cst) return false;
    const got = await writeOnce('/api/claude/settings/save', { base: cst.hash, ...op }, btn, STRINGS.writeSendFailed);
    if (!got) return false;
    if (got.d.state) cst = got.d.state;
    cedit = null;
    paintClaude(got.note);
    if (!got.res.ok && !got.d.state) await loadClaude();   // no state came back: reread once
    return got.res.ok;
  }

  function card(title) {
    const c = el('div', 'svc-rt');
    const hd = el('div', 'rt-hd');
    hd.appendChild(kit.clipped('div', 'rt-nm', title));
    c.appendChild(hd);
    return c;
  }

  function cancelEdit() {
    cedit = null;
    paintClaude();
  }

  function hookRow(h, dead) {
    const row = el('div', 'chook');
    const sw = kit.button('', `csw${h.on ? ' on' : ''}`, h.on ? STRINGS.hookOff : STRINGS.hookOn);
    sw.disabled = !!dead;
    const body = el('div', 'cbody');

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
    body.appendChild(top);

    // At rest: one clamped line of rationale. Expanded: full text, the cost of turning it off
    // and the command body.
    body.appendChild(el('div', `cwhy${open ? '' : ' clamp'}`, h.why));
    if (open) {
      if (h.risk_off) body.appendChild(el('div', 'crisk', STRINGS.riskOff(h.risk_off)));
      body.appendChild(el('div', 'ccmd', h.command));
    }
    sw.addEventListener('click', async () => {
      // The cost of turning a hook off is stated once, at the moment it matters.
      if (h.on && h.confirm_off && !await kit.askInline(sw, h.risk_off || STRINGS.confirmOff)) return;
      await saveClaude({ hook: { id: h.id, on: !h.on } }, sw);
    });
    row.append(sw, body);
    return row;
  }

  function envRow(e, dead) {
    const row = el('div', 'cenv');
    const left = el('div');
    left.appendChild(el('div', 'cek', e.key));
    const btns = el('div');

    if (cedit === e.key) {
      const inp = el('input', 'hin');
      inp.type = 'text';
      // A masked key has no value to prefill: the server never returns it.
      inp.placeholder = e.secret ? STRINGS.secretPlaceholder(e.len) : '';
      if (!e.secret) inp.value = e.value || '';
      left.appendChild(inp);
      const save = kit.button(STRINGS.save, '', '', () => saveClaude({ env: { set: { [e.key]: inp.value } } }, save));
      btns.append(kit.button(STRINGS.cancel, '', '', cancelEdit), save);
      kit.later(() => inp.focus(), 0);
    } else {
      left.appendChild(el('div', `cev${e.secret ? ' mask' : ''}`, e.secret ? STRINGS.masked(e.len) : (e.value || '')));
      const ed = kit.button(STRINGS.editIcon, 'cico', e.editable ? STRINGS.editTitle : STRINGS.notAllowlisted, () => {
        cedit = e.key;
        paintClaude();
      });
      ed.disabled = !!dead || !e.editable;
      const rm = kit.button(STRINGS.removeIcon, 'cico', STRINGS.removeEnvTitle, async () => {
        if (!await kit.askInline(rm, STRINGS.confirmDelete(e.key))) return;
        await saveClaude({ env: { unset: [e.key] } }, rm);
      });
      rm.disabled = !!dead || !e.editable;
      btns.append(ed, rm);
    }
    row.append(left, btns);
    return row;
  }

  function newEnvRow() {
    const row = el('div', 'cenv');
    const left = el('div');
    const ki = el('input', 'hin');
    ki.placeholder = STRINGS.envKeyPlaceholder;
    const vi = el('input', 'hin');
    vi.placeholder = STRINGS.envValuePlaceholder;
    left.append(ki, vi);
    const btns = el('div');
    const add = kit.button(STRINGS.add, '', '', () => saveClaude({ env: { set: { [ki.value.trim()]: vi.value } } }, add));
    btns.append(kit.button(STRINGS.cancel, '', '', cancelEdit), add);
    row.append(left, btns);
    kit.later(() => ki.focus(), 0);
    return row;
  }

  function envCard(dead) {
    const ce = card(STRINGS.envTitle);
    // Tier keys (ANTHROPIC_DEFAULT_*_MODEL) belong to the tier card, where they are picked
    // from live routes; listing them here too would offer a second, blind way to edit them.
    const all = Array.isArray(cst.env) ? cst.env : [];
    const rest = all.filter((e) => !e.tier);
    rest.forEach((e) => ce.appendChild(envRow(e, dead)));
    if (all.length !== rest.length) ce.appendChild(el('div', 'cwhy', STRINGS.tierKeysElsewhere));
    if (!rest.length) ce.appendChild(el('div', 'cwhy', STRINGS.noEnv));
    if (cedit === '') ce.appendChild(newEnvRow());
    return ce;
  }

  function pickRow(title, opts, cur, onPick) {
    const wrap = el('div', 'cpickrow');
    const pick = el('div', 'svc-pick');
    opts.forEach((o) => {
      const b = kit.button(o.label, o.id === cur ? 'cur' : '', o.note || '', () => onPick(o, b));
      pick.appendChild(b);
    });
    wrap.append(el('div', 'cpicklb', title), pick);
    return wrap;
  }

  // Tier -> route reconciliation: a tier value naming no live route is silently forwarded as a
  // raw model name, so a mismatch must show red here.
  function tierCard(mo, dead) {
    const routes = Array.isArray(mo.routes) ? mo.routes : [];
    const cm = card(STRINGS.tiersTitle);
    if (mo.error) cm.appendChild(el('div', 'cstale', STRINGS.tiersError(mo.error)));
    (mo.tiers || []).forEach((t) => {
      const row = el('div', 'cenv');
      const left = el('div');
      const v = el('div', 'cev', t.value + (t.ok === false ? STRINGS.missingRoute : ''));
      if (t.ok === false) v.classList.add('bad');
      left.append(el('div', 'cek', `${t.tier}  ·  ${t.key}`), v);
      if (t.ok === false) left.appendChild(el('div', 'cbad', STRINGS.missingRouteDetail(t.route)));
      const btns = el('div');
      if (cedit === t.key) {
        // Pick from live routes rather than typing into a blank box; route and context window
        // are two independent rows.
        const setTier = (value, b) => saveClaude({ env: { set: { [t.key]: value } } }, b);
        left.appendChild(pickRow(STRINGS.pickRoute, routes.map((rn) => ({ id: rn, label: rn })), t.route,
          (o, b) => setTier(o.id + (t.ctx || ''), b)));
        left.appendChild(pickRow(STRINGS.pickContext, mo.ctx_options || [], t.ctx || '',
          (o, b) => setTier(t.route + o.id, b)));
        btns.appendChild(kit.button(STRINGS.cancel, '', '', cancelEdit));
      } else {
        const ed = kit.button(STRINGS.edit, '', routes.length ? '' : STRINGS.noRoutes, () => {
          cedit = t.key;
          paintClaude();
        });
        ed.disabled = !!dead || !routes.length;
        btns.appendChild(ed);
      }
      row.append(left, btns);
      cm.appendChild(row);
    });
    if ((mo.unbound || []).length) cm.appendChild(el('div', 'cwhy', STRINGS.unbound(mo.unbound)));
    return cm;
  }

  function healthDot(sv) {
    const hs = mcpHealth && mcpHealth[sv.name];
    const state = !mcpHealth ? 'wait' : (hs && hs.ok ? 'ok' : 'bad');
    const text = !mcpHealth ? STRINGS.checking : (hs && hs.ok ? STRINGS.connected : STRINGS.cannotConnect);
    const dot = el('span', `cdot ${state}`, text);
    if (hs && hs.text) dot.title = hs.text;
    return dot;
  }

  function mcpRow(sv) {
    const row = el('div', 'cenv');
    const left = el('div');
    const tag = sv.owner === 'repo' ? STRINGS.ownerRepo : STRINGS.ownerManual;
    const scope = sv.scope === 'user' ? STRINGS.scopeUser : STRINGS.scopeProject;
    const k = el('div', 'cek', `${sv.name}  ·  ${sv.type}  ·  ${scope}  ·  ${tag}`
      + (sv.has_secrets ? `  ·  ${STRINGS.hasSecrets}` : ''));
    k.appendChild(healthDot(sv));
    // Only "where it connects": env/header values never leave the server.
    left.append(k, el('div', 'cev', sv.where + (sv.project ? `   (${sv.project})` : '')));
    const hs = mcpHealth && mcpHealth[sv.name];
    // Show the upstream's own words; a summary would discard the only clue.
    if (hs && !hs.ok) left.appendChild(el('div', 'cbad', hs.text));
    if (sv.why) left.appendChild(el('div', 'cwhy', sv.why));
    const btns = el('div');
    const title = sv.owner === 'repo' ? STRINGS.repoManagedTitle
      : (sv.scope !== 'user' ? STRINGS.projectScopeTitle : '');
    const rm = kit.button(STRINGS.delete, '', title, async () => {
      if (!await kit.askInline(rm, STRINGS.confirmDelete(sv.name))) return;
      await saveMcp({ remove: { name: sv.name } }, rm);
    });
    rm.disabled = sv.owner === 'repo' || sv.scope !== 'user';
    btns.appendChild(rm);
    row.append(left, btns);
    return row;
  }

  function mcpAddRow() {
    const row = el('div', 'cenv');
    const left = el('div');
    const ni = el('input', 'hin');
    ni.placeholder = STRINGS.mcpNamePlaceholder;
    const ui = el('input', 'hin');
    ui.placeholder = STRINGS.mcpUrlPlaceholder;
    let transport = MCP_TRANSPORTS[0];
    const pick = el('div', 'svc-pick');
    const choices = MCP_TRANSPORTS.map((t) => {
      const b = kit.button(t, t === transport ? 'cur' : '', '', () => {
        transport = t;
        for (const [name, node] of choices) node.classList.toggle('cur', name === t);
      });
      pick.appendChild(b);
      return [t, b];
    });
    left.append(ni, ui, pick);
    const btns = el('div');
    const add = kit.button(STRINGS.add, '', '', () => saveMcp(
      { add: { name: ni.value.trim(), url: ui.value.trim(), transport } }, add));
    btns.append(kit.button(STRINGS.cancel, '', '', () => {
      mcpAdd = false;
      paintClaude();
    }), add);
    row.append(left, btns);
    kit.later(() => ni.focus(), 0);
    return row;
  }

  function mcpCard() {
    const c = card(STRINGS.mcpTitle);
    const hint = el('div', 'cwhy', STRINGS.mcpHint);
    hint.title = STRINGS.mcpHintTitle;
    c.appendChild(hint);
    if (!mcp) {
      c.appendChild(el('div', 'cwhy', STRINGS.loading));
      return c;
    }
    if (mcp.error) c.appendChild(el('div', 'cbad', mcp.error));
    const servers = Array.isArray(mcp.servers) ? mcp.servers : [];
    servers.forEach((sv) => c.appendChild(mcpRow(sv)));
    if (!servers.length && !mcp.error) c.appendChild(el('div', 'cwhy', STRINGS.noServers));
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
      mcpAdd = true;
      paintClaude();
    });
    addm.setAttribute('aria-label', STRINGS.addMcpLabel);
    addm.disabled = !mcp || !!mcp.error;
    ft.append(rf, add, addm);
    return ft;
  }

  function paintClaude(note) {
    root.textContent = '';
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
