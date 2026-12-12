// Models page side cards: the per-candidate context-window chip and its detail editor
// (POST /api/ucp/context/override) and the CPA upstream override card (GET/POST /api/cpa/overrides).
// "Live" labels only follow server facts: the window file sha the gateway reports, and the
// renderer status declaration sha catching up with the saved declaration.
import { formatCompactTokens } from './panel.js';

const LOCALE = 'en-US';
// Quick-pick window sizes when the server sends no presets for a candidate.
const DEFAULT_WINDOW_PRESETS = Object.freeze([200000, 272000, 372000, 1000000, 1050000]);
const CPA_FOLLOW_FIRST_MS = 1500;
const CPA_FOLLOW_EVERY_MS = 3000;
const CPA_FOLLOW_MAX = 15;

export const CARD_STRINGS = Object.freeze({
  ctxUnknown: '?',
  ctxUnknownTitle: '服务端未返回此候选的窗口信息（工作台后端或 UCP 为旧版），无法确定是否已设置',
  ctxSetTitle: (n) => `上下文窗口 ${n} token（已设置，生效中）\n查看参考值、修改或清除`,
  ctxRouteTitle: (route, n, why) => `路由 ${route} 生效窗口 ${n} token（${why}）\n点击查看详情、设置仅本路由窗口或全局模型窗口`,
  ctxPass: '透传',
  ctxPassTitle: '未设置上下文窗口：不限制，任何大小的请求都会发送给此候选\n查看参考值或设置',
  ctxNow: (n, at, source) => `生效：${n} token${at}${source}`,
  ctxNowRoute: (route, n, why) => `本路由 (${route}) 生效：${n} token（${why}）`,
  ctxNowGlobal: (n, at, source) => `全局模型窗口：${n} token${at}${source}`,
  ctxNowGlobalPass: '全局模型窗口：透传（未设置，不限制）',
  ctxTierHint: (th, cap) => `价表阶梯跳档线：${th} token${cap ? ` · 分类器自动封顶 ${cap} token（90%）` : ''}`,
  ctxSourceLabels: Object.freeze({
    route: '本路由独立窗口',
    low_tier_cap: '自动低价阶梯上限',
    classifier_default: '分类器默认上限',
    override: '全局模型窗口',
    passthrough: '透传',
  }),
  scopeGlobal: '全局模型',
  scopeRoute: (route) => `仅本路由 (${route})`,
  scopeRouteHint: (route) => `写入 routes.yaml 中 ${route} 的 input_budget，不影响同模型在其他路由的窗口`,
  clearRouteToDefault: '清除本路由独立窗口 → 恢复默认',
  clearRouteAsk: (route) => `清除 ${route} 中此候选的独立窗口？将回退到全局窗口或自动阶梯上限`,
  routeSavedLive: '已保存本路由窗口，UCP 已加载生效',
  routeSavedPending: '已写入 routes.yaml，等待 UCP 热加载（可稍后刷新查看）',
  ctxNowPass: '生效：透传（未设置，不限制）',
  notePlaceholder: '备注（可选）：此数值的依据',
  refCpa: (channel, n, low) => `CPA ${channel} ${n}${low ? ' ·最小' : ''}`,
  refCpaTitle: (version, channel, n) => `CPA ${version} 的 ${channel} 渠道声明 ${n}\n写入此值`,
  refCpaSource: (channel, n) => `CPA ${channel} 声明 ${n}`,
  refDocs: (n) => `文档 ${n}`,
  refDocsTitle: (source, why) => `${source}\n${why}\n写入此值`,
  refMeasured: (ok, no, at) => `实测：通过 ${ok} / 拒绝 ${no}${at}`,
  refDisputed: (n, why) => `有争议：CPA 声明 ${n} — ${why}`,
  refNone: '无参考值（CPA 无法识别此模型，且无文档记录）',
  refHead: '参考值（写入后才生效）',
  manual: '手动输入',
  anyValue: '任意值',
  write: '写入',
  mustBePositive: '须为正整数',
  clearToPass: '清除 → 透传',
  clearAsk: '清除后，此候选不再按窗口跳过',
  statNames: Object.freeze({ fits: '可容纳', too_long: '跳过', unknown: '无法确定', rejected: '被上游拒绝' }),
  statsSince: (parts) => `本次启动以来：${parts}`,
  statsNone: '本次启动以来尚未按窗口判定',
  savedLive: '已保存，UCP 已加载新版本（从下一个请求起生效）',
  savedPending: '已保存，UCP 尚未加载新版本，请刷新查看',
  cpaTitle: 'CPA 上游覆盖',
  cpaAdd: '新增',
  cpaAddTitle: '声明一个 CPA 原生无法访问的上游入口',
  cpaParseError: (err) => `无法解析声明（${err}），CPA 正在使用上一次渲染的配置`,
  cpaNone: '未声明任何覆盖',
  cpaDisable: '停用',
  cpaEnable: '启用',
  cpaEdit: '编辑',
  cpaCollapse: '收起',
  cpaDelete: '删除',
  cpaDeleteAsk: (name) => `删除 ${name}?CPA 中的此入口将一并撤销`,
  cpaAddHead: '新增一项',
  cpaNoStatus: '尚无渲染状态：LaunchAgent 可能未安装（mactrl run cpa-overrides install）',
  cpaRenderError: (err) => `渲染器出错：${err},CPA 配置未更改`,
  cpaSavedLive: '已保存，CPA 配置已按新版渲染',
  cpaSavedPending: '已保存，等待 LaunchAgent 渲染…',
  cpaWaitRender: '等待渲染（LaunchAgent 将在数秒内完成）',
  cpaDisabled: '已停用',
  cpaNotInStatus: '状态中无此项',
  cpaNoMatching: '没有匹配这些档位的账号',
  cpaNoUsable: '没有可用的账号（令牌已过期或账号已停用）',
  cpaNotListed: (n) => `已渲染 ${n} 个账号，但 CPA 未列出`,
  cpaActive: (n, lists) => `生效 · ${n} 个账号${lists === true ? ' · CPA 已列出' : ' · CPA 列表未知'}`,
  skip: Object.freeze({ account_disabled: '账号已停用', no_token: '无令牌', token_expired: '令牌已过期' }),
  takenBy: '被占用：',
  accountLine: (plan, id, until, why) => `${plan}#${id} 至 ${until} ${why}`,
  aliasPlaceholder: (prefix) => `对外名称：${prefix}/ 之后的部分（如 gpt-reserve）`,
  modelPlaceholder: '上游模型名（发送给上游的 model）',
  plansHead: '使用哪些档位的账号（按令牌中的 plan 识别，不依据文件名）',
  plansNone: '账号目录中没有此渠道的账号',
  headerPlaceholder: (h) => `${h}（可留空）`,
  cpaNotePlaceholder: '备注（可选）：用途及原因',
  cancel: '取消',
  save: '保存',
  overrideBadge: '覆盖',
  overrideTitle: (model) => `${model}\nCPA 原生无法访问的入口，由「CPA 上游覆盖」卡片声明`,
  sourceWorkspace: '工作台',
});

export function createModelCards(kit, st, { repaint, load, isShown }) {
  const { el, button } = kit;
  const fmt = formatCompactTokens;
  const num = (n) => Number(n).toLocaleString(LOCALE);
  const line = (cls, text) => el('div', cls, text);
  let cpaPoll = null;

  async function saveCtx(upstream, value, source, note, btn, route = null) {
    const body = route
      ? { route, upstream, value }
      : { upstream, value, source: source || undefined, note: (note || '').trim() || undefined };
    const data = await kit.postAction('/api/ucp/context/override', body, btn);
    if (!data) return;
    if (route) {
      st.ctxRouteSaved = { route, upstream, value: value === 'clear' ? null : value };
      st.ctxSaved = null;
    } else {
      st.ctxSaved = data.sha256 || null;
      st.ctxRouteSaved = null;
    }
    void load();
  }

  function ctxChip(m, key, route = '') {
    const b = button('', 'cw');
    const ctx = m.ctx || null;
    if (!ctx) {
      // Missing window info is not "unset": an older backend cannot answer, so say "unknown".
      b.textContent = CARD_STRINGS.ctxUnknown;
      b.title = CARD_STRINGS.ctxUnknownTitle;
    } else {
      const eff = ctx.effective_budget ?? ctx.budget;
      const src = ctx.effective_source || (ctx.budget ? 'override' : 'passthrough');
      if (eff) {
        b.textContent = `${fmt(eff)} ✎`;
        b.classList.add(src === 'low_tier_cap' || src === 'classifier_default' ? 'auto' : 'set');
        if (src === 'override' || !route) {
          b.title = CARD_STRINGS.ctxSetTitle(num(eff));
        } else {
          const why = CARD_STRINGS.ctxSourceLabels[src] || src;
          b.title = CARD_STRINGS.ctxRouteTitle(route, num(eff), why);
        }
      } else {
        b.textContent = CARD_STRINGS.ctxPass;
        b.title = CARD_STRINGS.ctxPassTitle;
      }
    }
    b.disabled = !ctx;
    b.addEventListener('click', () => {
      st.ctxOpen = st.ctxOpen === key ? null : key;
      repaint();
    });
    return b;
  }

  function ctxDetail(m, key = '', route = '') {
    const ctx = m.ctx;
    const wrap = el('div', 'cwd');
    const ov = ctx.override;
    const eff = ctx.effective_budget ?? ctx.budget;
    const src = ctx.effective_source || (ctx.budget ? 'override' : 'passthrough');
    const routeBudget = ctx.route_budget ?? null;
    const hasRouteDiff = Boolean(route && (src === 'route' || src === 'low_tier_cap' || src === 'classifier_default'));

    if (hasRouteDiff && eff) {
      const why = CARD_STRINGS.ctxSourceLabels[src] || src;
      wrap.appendChild(line('cw-now', CARD_STRINGS.ctxNowRoute(route, num(eff), why)));
      if (ov) {
        wrap.appendChild(line('cw-ref', CARD_STRINGS.ctxNowGlobal(num(ov.input_budget),
          ov.at ? ` · ${String(ov.at).slice(0, 10)}` : '', ov.source ? ` · ${ov.source}` : '')));
      } else {
        wrap.appendChild(line('cw-ref', CARD_STRINGS.ctxNowGlobalPass));
      }
    } else if (ov) {
      wrap.appendChild(line('cw-now', CARD_STRINGS.ctxNow(num(ov.input_budget),
        ov.at ? ` · ${String(ov.at).slice(0, 10)}` : '', ov.source ? ` · ${ov.source}` : '')));
      if (ov.note) wrap.appendChild(line('cw-note', ov.note));
    } else {
      wrap.appendChild(line('cw-now', CARD_STRINGS.ctxNowPass));
    }
    if (ctx.low_tier_threshold) {
      wrap.appendChild(line('cw-ref', CARD_STRINGS.ctxTierHint(
        num(ctx.low_tier_threshold), ctx.low_tier_cap ? num(ctx.low_tier_cap) : null)));
    }

    const scopes = st.ctxScope || (st.ctxScope = {});
    const scope = route ? (scopes[key] || (routeBudget ? 'route' : 'global')) : 'global';
    const isRouteScope = Boolean(route && scope === 'route');

    if (route) {
      const scopeRow = el('div', 'svc-pick cw-scope');
      const bg = button(CARD_STRINGS.scopeGlobal, scope === 'global' ? 'cur' : '', '', () => {
        scopes[key] = 'global';
        repaint();
      });
      const br = button(CARD_STRINGS.scopeRoute(route), scope === 'route' ? 'cur' : '', '', () => {
        scopes[key] = 'route';
        repaint();
      });
      scopeRow.append(bg, br);
      wrap.appendChild(scopeRow);
      if (isRouteScope) wrap.appendChild(line('cw-ref', CARD_STRINGS.scopeRouteHint(route)));
    }

    // The note sits above every write button (global overrides only) so it is filled before a value is written.
    const note = el('input', 'cw-in cw-note-in');
    note.placeholder = CARD_STRINGS.notePlaceholder;
    note.value = '';
    if (!isRouteScope) wrap.appendChild(note);
    const send = (value, source, btn) => saveCtx(
      ctx.upstream, value, source, isRouteScope ? '' : note.value, btn, isRouteScope ? route : null);

    const refs = ctx.refs || {};
    const pick = el('div', 'svc-pick cw-refs');
    (refs.cpa || []).forEach((c) => {
      if (!c.context_length) return;
      const low = c.context_length === refs.cpa_min && (refs.cpa || []).length > 1;
      const b = button(CARD_STRINGS.refCpa(c.channel, fmt(c.context_length), low), '',
        CARD_STRINGS.refCpaTitle(refs.cpa_version || '', c.channel, num(c.context_length)));
      b.addEventListener('click', () => send(c.context_length, CARD_STRINGS.refCpaSource(c.channel, c.context_length), b));
      pick.appendChild(b);
    });
    if (refs.vendor && refs.vendor.context_length) {
      const n = refs.vendor.context_length;
      const b = button(CARD_STRINGS.refDocs(fmt(n)), '', CARD_STRINGS.refDocsTitle(refs.vendor.source || '', refs.vendor.why || ''));
      b.addEventListener('click', () => send(n, CARD_STRINGS.refDocs(n), b));
      pick.appendChild(b);
    }
    if (refs.measured) {
      const x = refs.measured;
      pick.appendChild(line('cw-ref', CARD_STRINGS.refMeasured(num(x.accepted_tokens), num(x.refused_tokens),
        x.at ? ` · ${x.at}` : '')));
    }
    if (refs.disputed) {
      pick.appendChild(line('cw-ref warn', CARD_STRINGS.refDisputed(num(refs.disputed.cpa_declares),
        refs.disputed.contradiction || refs.disputed.effect || '')));
    }
    if (!pick.childNodes.length) pick.appendChild(line('cw-ref', CARD_STRINGS.refNone));
    wrap.appendChild(line('cw-h', CARD_STRINGS.refHead));
    wrap.appendChild(pick);

    const quick = el('div', 'svc-pick cw-quick');
    const basePresets = Array.isArray(ctx.presets) ? ctx.presets : DEFAULT_WINDOW_PRESETS;
    const extraPresets = [];
    if (ctx.low_tier_cap && !basePresets.includes(ctx.low_tier_cap)) extraPresets.push(ctx.low_tier_cap);
    if (ctx.classifier_default && !basePresets.includes(ctx.classifier_default) && !extraPresets.includes(ctx.classifier_default)) {
      extraPresets.push(ctx.classifier_default);
    }
    const allPresets = [...extraPresets, ...basePresets].sort((a, b) => a - b);
    const activeVal = isRouteScope ? routeBudget : (ov ? ov.input_budget : null);
    allPresets.forEach((n) => {
      const b = button(fmt(n));
      if (activeVal === n) b.classList.add('cur');
      b.addEventListener('click', () => send(n, CARD_STRINGS.manual, b));
      quick.appendChild(b);
    });
    const input = el('input', 'cw-in cw-num');
    input.type = 'number';
    input.min = '1';
    input.placeholder = CARD_STRINGS.anyValue;
    const put = button(CARD_STRINGS.write, 'cw-put', '', () => {
      const n = parseInt(input.value, 10);
      if (!(n > 0)) {
        kit.flash(put, CARD_STRINGS.mustBePositive, 1800, { restore: CARD_STRINGS.write });
        return;
      }
      send(n, CARD_STRINGS.manual, put);
    });
    quick.append(input, put);
    wrap.appendChild(quick);

    if (isRouteScope && routeBudget) {
      const clr = button(CARD_STRINGS.clearRouteToDefault, 'cw-clear', '', async () => {
        if (!await kit.askInline(clr, CARD_STRINGS.clearRouteAsk(route))) return;
        saveCtx(ctx.upstream, 'clear', null, '', clr, route);
      });
      wrap.appendChild(clr);
    } else if (!isRouteScope && ov) {
      const clr = button(CARD_STRINGS.clearToPass, 'cw-clear', '', async () => {
        if (!await kit.askInline(clr, CARD_STRINGS.clearAsk)) return;
        saveCtx(ctx.upstream, 'clear', null, '', clr, null);
      });
      wrap.appendChild(clr);
    }

    const stats = ctx.stats || {};
    const parts = Object.keys(CARD_STRINGS.statNames).filter((k) => stats[k])
      .map((k) => `${CARD_STRINGS.statNames[k]} ${stats[k]}`);
    wrap.appendChild(line('cw-ref', parts.length ? CARD_STRINGS.statsSince(parts.join(' · ')) : CARD_STRINGS.statsNone));
    if (st.ctxRouteSaved && st.ctxRouteSaved.route === route && st.ctxRouteSaved.upstream === ctx.upstream) {
      const live = (ctx.route_budget ?? null) === st.ctxRouteSaved.value;
      wrap.appendChild(line(`cw-ref${live ? '' : ' warn'}`,
        live ? CARD_STRINGS.routeSavedLive : CARD_STRINGS.routeSavedPending));
    } else if (st.ctxSaved) {
      const live = st.ctxFiles && st.ctxFiles.overrides && st.ctxFiles.overrides.sha256 === st.ctxSaved;
      wrap.appendChild(line(`cw-ref${live ? '' : ' warn'}`, live ? CARD_STRINGS.savedLive : CARD_STRINGS.savedPending));
    }
    return wrap;
  }

  // Enabled override names (candidate upstreams without a level suffix).
  function cpaNames() {
    const ov = (st.cpa && st.cpa.declaration && st.cpa.declaration.overrides) || {};
    return new Set(Object.keys(ov).filter((n) => ov[n].enabled));
  }

  function cpaState(name, entry) {
    const status = st.cpa.status || {};
    if (status.declaration_sha256 !== st.cpa.declaration_sha256) return [CARD_STRINGS.cpaWaitRender, true];
    if (!entry.enabled) return [CARD_STRINGS.cpaDisabled, false];
    const s = (status.overrides || {})[name];
    if (!s) return [CARD_STRINGS.cpaNotInStatus, true];
    if (s.state === 'no_matching_account') return [CARD_STRINGS.cpaNoMatching, true];
    if (s.state === 'no_usable_account') return [CARD_STRINGS.cpaNoUsable, true];
    if (s.state !== 'active') return [String(s.state), true];
    if (s.cpa_lists === false) return [CARD_STRINGS.cpaNotListed(s.rendered), true];
    return [CARD_STRINGS.cpaActive(s.rendered, s.cpa_lists), s.cpa_lists !== true];
  }

  function cpaAccounts(name) {
    const s = ((st.cpa.status || {}).overrides || {})[name] || {};
    return (s.accounts || []).map((a) => {
      const why = !a.skipped ? '✓' : (CARD_STRINGS.skip[a.skipped] || a.skipped.replace('account_taken_by:', CARD_STRINGS.takenBy));
      return CARD_STRINGS.accountLine(a.plan_type, a.id, String(a.expires_at || '?').slice(0, 10), why);
    }).join(' · ');
  }

  function cpaEditor(name, entry) {
    const cpa = st.cpa;
    const wrap = el('div');
    const isNew = !name;
    const channels = cpa.channels || {};
    const chName = isNew ? Object.keys(channels)[0] : entry.channel;
    const ch = channels[chName] || { prefix: chName, headers: [] };
    let alias = null;
    if (isNew) {
      alias = el('input', 'cw-in cpa-alias');
      alias.placeholder = CARD_STRINGS.aliasPlaceholder(ch.prefix);
      wrap.appendChild(alias);
    }
    const model = el('input', 'cw-in cpa-model');
    model.placeholder = CARD_STRINGS.modelPlaceholder;
    model.value = entry ? entry.upstream_model : '';
    wrap.appendChild(model);

    wrap.appendChild(line('cw-h', CARD_STRINGS.plansHead));
    const knownPlans = Object.keys(((cpa.status || {}).plan_types || {})[chName] || {});
    const chosen = new Set(entry ? entry.accounts.plan_type : []);
    const plans = el('div', 'svc-pick cpa-plans');
    Array.from(new Set([...knownPlans, ...chosen])).sort().forEach((p) => {
      const b = button(p);
      b.classList.toggle('cur', chosen.has(p));
      b.addEventListener('click', () => {
        if (chosen.has(p)) chosen.delete(p);
        else chosen.add(p);
        b.classList.toggle('cur', chosen.has(p));
      });
      plans.appendChild(b);
    });
    if (!plans.childNodes.length) plans.appendChild(line('cw-ref', CARD_STRINGS.plansNone));
    wrap.appendChild(plans);

    const heads = {};
    (ch.headers || []).forEach((h) => {
      const inp = el('input', 'cw-in cpa-head');
      inp.placeholder = CARD_STRINGS.headerPlaceholder(h);
      inp.value = (entry && entry.headers && entry.headers[h]) || '';
      heads[h] = inp;
      wrap.appendChild(inp);
    });
    const note = el('input', 'cw-in cw-note-in');
    note.placeholder = CARD_STRINGS.cpaNotePlaceholder;
    note.value = (entry && entry.note) || '';
    wrap.appendChild(note);

    const act = el('div', 'svc-pick');
    const cancel = button(CARD_STRINGS.cancel, '', '', () => {
      st.cpaOpen = null;
      repaint();
    });
    const save = button(CARD_STRINGS.save, 'cw-put cpa-save', '', () => {
      const headers = {};
      Object.entries(heads).forEach(([h, inp]) => {
        if (inp.value.trim()) headers[h] = inp.value.trim();
      });
      saveCpa({
        name: isNew ? `${ch.prefix}/${alias.value.trim()}` : name,
        entry: {
          upstream_model: model.value.trim(),
          plan_type: Array.from(chosen).sort(),
          headers,
          enabled: entry ? entry.enabled : true,
          note: note.value,
          source: (entry && entry.source) || CARD_STRINGS.sourceWorkspace,
        },
      }, save);
    });
    act.append(cancel, save);
    wrap.appendChild(act);
    return wrap;
  }

  function cpaCard() {
    const cpa = st.cpa;
    const sec = el('section', 'svc-rt cpa-card');
    const h = el('div', 'rt-hd');
    h.appendChild(kit.clipped('span', 'rt-nm', CARD_STRINGS.cpaTitle));
    const wrap = el('div', 'cwd');
    const entries = Object.entries((cpa.declaration && cpa.declaration.overrides) || {});
    if (cpa.declaration) {
      h.appendChild(button(CARD_STRINGS.cpaAdd, '', CARD_STRINGS.cpaAddTitle, () => {
        st.cpaOpen = st.cpaOpen === '+' ? null : '+';
        repaint();
      }));
    }
    sec.append(h, wrap);
    if (cpa.declaration_error) wrap.appendChild(line('cw-ref warn', CARD_STRINGS.cpaParseError(cpa.declaration_error)));
    if (!entries.length && cpa.declaration) wrap.appendChild(line('cw-ref', CARD_STRINGS.cpaNone));
    entries.forEach(([name, entry]) => {
      const [label, warn] = cpaState(name, entry);
      wrap.appendChild(line('cw-now cpa-item', `${name} → ${entry.upstream_model}`));
      wrap.appendChild(line(`cw-ref cpa-override-status${warn ? ' warn' : ''}`, label));
      const accts = cpaAccounts(name);
      if (accts) wrap.appendChild(line('cw-ref cpa-accts', accts));
      if (entry.note) wrap.appendChild(line('cw-note', entry.note));
      const act = el('div', 'svc-pick');
      const tog = button(entry.enabled ? CARD_STRINGS.cpaDisable : CARD_STRINGS.cpaEnable, 'cpa-toggle', '', () => saveCpa({
        name,
        entry: {
          upstream_model: entry.upstream_model, plan_type: entry.accounts.plan_type, headers: entry.headers || {},
          enabled: !entry.enabled, note: entry.note || '', source: entry.source || '',
        },
      }, tog));
      const ed = button(st.cpaOpen === name ? CARD_STRINGS.cpaCollapse : CARD_STRINGS.cpaEdit, '', '', () => {
        st.cpaOpen = st.cpaOpen === name ? null : name;
        repaint();
      });
      const del = button(CARD_STRINGS.cpaDelete, 'cpa-del', '', async () => {
        if (!await kit.askInline(del, CARD_STRINGS.cpaDeleteAsk(name))) return;
        saveCpa({ name, delete: true }, del);
      });
      act.append(tog, ed, del);
      wrap.appendChild(act);
      if (st.cpaOpen === name) wrap.appendChild(cpaEditor(name, entry));
    });
    if (st.cpaOpen === '+') {
      wrap.appendChild(line('cw-h', CARD_STRINGS.cpaAddHead));
      wrap.appendChild(cpaEditor(null, null));
    }
    const status = cpa.status;
    if (!status) wrap.appendChild(line('cw-ref warn', CARD_STRINGS.cpaNoStatus));
    else if (status.error) wrap.appendChild(line('cw-ref warn', CARD_STRINGS.cpaRenderError(status.error)));
    if (st.cpaSaved && status) {
      const live = status.declaration_sha256 === st.cpaSaved;
      wrap.appendChild(line(`cw-ref${live ? '' : ' warn'}`, live ? CARD_STRINGS.cpaSavedLive : CARD_STRINGS.cpaSavedPending));
    }
    return sec;
  }

  function stopFollow() {
    kit.cancel(cpaPoll);
    cpaPoll = null;
  }

  // Rendering is asynchronous: follow briefly after a save and stop once it caught up (no standing poll).
  function cpaFollow() {
    stopFollow();
    let n = 0;
    const step = async () => {
      cpaPoll = null;
      if (++n > CPA_FOLLOW_MAX || !isShown()) return;
      await load();
      if (st.cpa && st.cpa.status && st.cpa.status.declaration_sha256 === st.cpaSaved) return;
      if (isShown()) cpaPoll = kit.later(step, CPA_FOLLOW_EVERY_MS);
    };
    cpaPoll = kit.later(step, CPA_FOLLOW_FIRST_MS);
  }

  async function saveCpa(body, btn) {
    const data = await kit.postAction('/api/cpa/overrides', body, btn);
    if (!data) return;
    st.cpaSaved = data.sha256 || null;
    st.cpaOpen = null;
    await load();
    cpaFollow();
  }

  function applyOvrBadge(nm, modelName, isOvr) {
    const old = Array.from(nm.children || []).find((c) => c.classList?.contains('ovr')) || null;
    if (isOvr) {
      if (!old) nm.prepend(el('span', 'ovr', CARD_STRINGS.overrideBadge));
      nm.title = CARD_STRINGS.overrideTitle(modelName);
    } else {
      if (old) old.remove();
      nm.title = modelName;
    }
  }

  return { ctxChip, ctxDetail, cpaNames, cpaCard, applyOvrBadge, stopFollow };
}
