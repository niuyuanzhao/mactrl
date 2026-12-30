// Policies page: read hot-reloaded runtime policy files and submit partial patches using the
// server's in-place writer. "Loaded" badges compare the disk sha with the live sha.
import { validateField } from '../shared/settings.js';
import { breakerPresentation } from './breakers.js';
import { formatCompactTokens } from './panel.js';

const LOCALE = 'en-US';
const AGY_POLICY_PATH = '/api/ucp/agy-safety-policy';
// Quick-pick compaction thresholds (tokens of the previous main turn).
const COMPACTION_PRESETS = Object.freeze([800000, 850000, 900000, 950000]);
const COMPACTION_MIN = 50000;
const COMPACTION_MAX = 2000000;

export const POLICY_STRINGS = Object.freeze({
  head: '运行时策略（逐个原地更新只读绑定挂载的配置文件，容器无需重启）',
  loading: '正在读取运行策略…',
  loadFailed: '加载失败',
  requestFailed: (why) => `请求失败：${why}`,
  writing: '写入中…',
  on: '已开启',
  off: '已停用',
  loadedBadge: (who, sha) => `${who} 已热加载 · ${sha}`,
  diskBadge: (sha, live) => `磁盘 ${sha}${live ? ` · UCP ${live}` : ''}`,
  ucp: 'UCP',
  bridge: 'Bridge',
  saveHot: '保存并热生效',
  rawJson: '高级 JSON',
  rawJsonHide: '收起 JSON',
  jsonError: (why) => `JSON 语法错误：${why}`,
  refresh: '刷新策略状态',
  notSet: '（未设置）',
  routeName: '路由名',
  subTitle: '子代理确定性路由策略 (subagent-policy.json)',
  subEnabled: '总开关',
  subMode: '路由模式',
  subModes: Object.freeze([
    ['follow_main', '严格跟随主会话 (follow_main)'],
    ['cap_only', '仅封顶不越级 (cap_only)'],
    ['off', '关闭 (off)'],
  ]),
  subCap: '显式模型封顶',
  subTier: (tier) => `主会话 ${tier}`,
  subFallback: '未知主会话兜底',
  subNeedOne: '至少填写一项路由映射',
  subNoLive: '无法获取 UCP 实时状态；当前仅显示磁盘配置，仍可保存并等待热加载。',
  hintsOn: (main, sub) => `客户端类别提示：已开启（主对话 ${main} · 子代理 ${sub}）`,
  hintsNone: '尚未收到客户端类别提示（主对话 0 · 子代理 0）。请确认 Claude 的 env 中已设置 CLAUDE_CODE_GATEWAY_HINT_HEADERS=1。',
  tracker: (n, byMain, f, c, ce, u) => `已追踪会话 ${n}${byMain} · 跟随 ${f} / 封顶 ${c} / 显式封顶 ${ce} / 未知兜底 ${u}`,
  fileError: (file, err, lastGood) => `无法读取 ${file}（${err}），UCP 正在使用${lastGood ? '上一份有效配置' : '默认值'}`,
  savedNotLoaded: '配置已保存，UCP 尚未热加载新版本。请稍后刷新状态。',
  subReadError: '无法读取 subagent-policy.json',
  agyTitle: 'Antigravity 违规信号哨兵 (agy-safety-policy.json)',
  agyReadError: '无法读取 agy-safety-policy.json',
  agyNoLive: '无法获取 UCP 哨兵实时状态；当前仅显示磁盘配置，仍可保存并等待热加载。',
  agyEnabled: '启用自动哨兵熔断',
  agyThreshold: '触发阈值',
  agyWindow: '滑动窗口秒数',
  agyTtl: '熔断时长秒数',
  agyPoll: '轮询间隔秒数',
  agyLogPath: '日志路径',
  agyLatch: '持久化锁定直至手动解除',
  agyLatchOn: '已开启（需手动解除）',
  agyLatchOff: '已关闭（按 TTL 自动恢复）',
  agyVerdicts: '监控判定类型',
  agyNeedVerdict: '至少勾选一项监控判定类型 (verdicts)',
  agyReset: '重置',
  agyDefaults: '恢复默认值',
  agyClearing: '解除中…',
  agyDirty: '有未保存修改',
  agyNumberLabel: (label, lo, hi) => `${label} (${lo}–${hi})`,
  agyNumberError: (label, lo, hi, whole) => `${label} 须为 ${lo}–${hi} 之间的${whole ? '整数' : '数值'}`,
  agyRuntime: (running, readable, path) => `哨兵线程：${running ? '运行中' : '未运行'} · 日志：${readable ? '可读' : '不可读'}${path ? ` (${path})` : ''}`,
  agyCounters: (hits, threshold, total, trips, byVerdict) => `窗口命中 ${hits} / ${threshold} · 累计命中 ${total} · 触发熔断 ${trips} 次${byVerdict ? `（${byVerdict}）` : ''}`,
  agyLastHit: (at) => `最近命中 ${at}`,
  agyLastTrip: (at) => `最近熔断 ${at}`,
  agyCandidate: (candidate) => `候选：${candidate}`,
  decTitle: 'UCP Decision-1 策略 (decision-policy.json)',
  decEnabled: '总开关',
  decModel: 'Decision 模型名',
  decModelPlaceholder: '未设置',
  decOrder: '优先级链',
  decA2aTimeout: 'AI Studio 超时 (s)',
  decGate: '分流门限 new_judgment',
  decS1: 'Auto S1 放行上限',
  decReadError: '无法读取 decision-policy.json',
  ragTitle: 'SearXNG-RAG 搜索与 Google 重排策略',
  ragRerankOn: '已开启 (Google Listwise)',
  ragRerank: 'Google 重排',
  ragGOrder: 'Grounding 顺序',
  ragGA2a: 'Grounding AIStudio',
  ragGGcp: 'Grounding GCP',
  ragROrder: 'Rerank 顺序',
  ragRA2a: 'Rerank AIStudio',
  ragRerankProvider: (provider, status) => `Rerank ${provider} · ${status}`,
  ragRGcp: 'Rerank GCP',
  agOff: '重排已关闭',
  agNotInOrder: '未参与',
  agPending: '待确认',
  agNoKey: '缺 CPA 凭据',
  agNoModels: '无候选',
  agCooling: '冷却中',
  agIncluded: '已纳入顺序',
  ragReadError: '无法读取 searxng-rag-policy.json',
  compTitle: '自动压缩',
  compReadError: '无法读取 compaction.json',
  compToggle: (label, on) => `${label}:${on ? '开' : '关'}`,
  compToggleTitle: (why, on) => `${why}${on ? '\n关闭此项' : '\n开启此项'}`,
  compProactive: '提前触发',
  compProactiveWhy: '上一轮主对话的输入达到阈值后，Claude Code 会在下一轮先执行压缩，无需等到 1M token。',
  compDespite: '优先返回上下文超限错误',
  compDespiteWhy: '若任一模型明确报告超出客户端请求的上下文窗口，即使其他候选因额度耗尽失败，也返回超限错误以触发客户端压缩。',
  compThreshold: (n) => `阈值：上一轮主对话输入达到 ${n} token 时触发`,
  anyValue: '任意值',
  write: '写入',
  compRange: `须为 ${COMPACTION_MIN}–${COMPACTION_MAX}`,
  compRoutes: (list) => `路由级配置覆盖（在 compaction.json 中修改）：${list}`,
  compNoTrigger: '不触发',
  compHintsOn: (main, comp) => `客户端类别提示：已开启（本次启动以来 主对话 ${main} · 压缩 ${comp}）`,
  compHintsOff: (seen) => `${seen ? '客户端未开启类别提示' : '尚未收到 Claude Code 的请求'}：无法提前触发压缩，仅在上游报告上下文超限时触发。请在「Claude」页的 env 中设置 CLAUDE_CODE_GATEWAY_HINT_HEADERS=1，或运行 mactrl run claude-gateway-hints。`,
  compLedger: (n, largest, asked, seen) => `已记录的会话 ${n}${largest} · 已提醒压缩 ${asked} 次 · 收到压缩请求 ${seen} 次`,
  compLargest: (t) => ` · 最大 ${t}`,
  compLast: (ts, kind, tok) => `最近一次：${ts} ${kind}${tok}`,
  compDone: '完成压缩',
  compAsked: '提醒压缩',
  compUnavailable: (saved) => `${saved ? '已保存，' : ''}UCP 运行状态不可用，当前显示磁盘配置`,
  compFileError: (err, lastGood) => `无法读取 compaction.json（${err}），UCP 正在使用${lastGood ? '上一份有效配置' : '默认值'}`,
  savedLive: '已保存，UCP 已加载新版本（从下一个请求起生效）',
  savedPending: '已保存，UCP 尚未加载新版本，请刷新查看',
  diskNotLoaded: 'UCP 尚未加载磁盘版本，请刷新查看',
});

/** Create the runtime policies page over the shared control-panel kit. */
export function createPoliciesPage(kit) {
  const { el, button, api } = kit;
  const P = POLICY_STRINGS;
  const root = el('div', 'cp-pane cp-policy');
  const OBS_KEY = 'policies:load';
  let shown = false, disposed = false, frame = null;
  const cardSpecs = [
    { key: 'sub', path: '/api/ucp/subagent-policy', title: P.subTitle,
      fields: { render: subagentFields, className: 'subagent-policy-card', readError: P.subReadError },
      evidence: { source: ['live_status', 'file'], strict: true, render: subagentEvidence, trackSave: true } },
    { key: 'agy', path: AGY_POLICY_PATH, title: P.agyTitle,
      fields: { render: agySafetyFields, className: 'agy-safety-policy-card', readError: P.agyReadError },
      evidence: { source: ['live', 'file'], strict: true, render: agyTelemetry, trackSave: true, liveWhileDirty: true } },
    { key: 'dec', path: '/api/ucp/decision-policy', title: P.decTitle,
      fields: { render: decisionFields, readError: P.decReadError }, evidence: { source: ['live_status', 'file'] } },
    { key: 'rag', path: '/api/searxng-rag/policy', title: P.ragTitle,
      fields: { render: ragFields, readError: P.ragReadError },
      evidence: { source: ['live_status', 'policy_status'], strict: true, who: P.bridge } },
    { key: 'comp', path: '/api/ucp/compaction', title: P.compTitle,
      fields: { render: compactionFields, className: 'comp-card', readError: P.compReadError, value: 'config' },
      evidence: { render: compactionEvidence, trackSave: true } },
  ];
  const line = (cls, text) => el('div', cls, text);
  const num = (n) => Number(n).toLocaleString(LOCALE);
  const numText = (v) => Number.isFinite(v) ? String(v) : '';

  async function load() {
    if (disposed) return;
    if (!frame && !cardSpecs.some(({ data }) => data)) {
      root.replaceChildren(el('div', 'svc-hd', P.head), el('div', 'empty', P.loading));
    }
    await kit.observe(OBS_KEY, ({ signal, current }) => Promise.all(cardSpecs.map(async ({ path }) => {
      const res = await api.getJson(path, { cache: 'no-store', signal });
      if (!current() || kit.isAuth(res)) return null;
      if (res.kind === 'network') return { error: P.requestFailed(res.error || '') };
      const data = res.data && typeof res.data === 'object' ? res.data : {};
      return res.ok ? data : { error: data.detail || data.error || P.loadFailed };
    })), (results) => {
      if (results.every(Boolean)) cardSpecs.forEach((spec, i) => { spec.data = results[i]; });
      paint();
    });
  }

  // Failed writes leave the draft intact. Compaction controls write immediately without draft UI.
  async function savePatch(spec, patch, btn) {
    const data = await kit.postAction(spec.path, patch, btn,
      spec.key === 'comp' ? undefined : { busy: P.writing, sliceAt: 36, failMs: 3500, holdDisabled: true });
    if (!data || disposed) return;
    if (spec.evidence.trackSave) spec.saved = data.sha256 || '';
    spec.isDirty = null;
    if (shown || spec.key !== 'comp') await load();
  }

  async function releaseBreaker(channel, btn) {
    const data = await kit.postAction('/api/ucp/clear', { scope: 'channel', name: channel }, btn,
      { busy: P.agyClearing, sliceAt: 36, failMs: 3500, holdDisabled: true });
    if (!data || disposed) return;
    if (data.ok === false) {
      btn.disabled = false;
      kit.notify(P.requestFailed(data.error || P.loadFailed));
      return;
    }
    if (shown) await load();
  }

  function shaBadge({ data, evidence }) {
    if (!evidence.source) return el('span');
    const [status, file] = evidence.source;
    const live = data?.[status]?.[file], liveSha = live?.sha256, sha = data?.sha256;
    const matched = Boolean(sha && liveSha === sha && (!evidence.strict || (!live.error && !live.serving_last_good)));
    return el('span', `pol-sha${sha ? (matched ? ' ok' : ' warn') : ''}`, sha && (matched
      ? P.loadedBadge(evidence.who ?? P.ucp, sha.slice(0, 8))
      : P.diskBadge(sha.slice(0, 8), evidence.who === P.bridge ? '' : liveSha?.slice(0, 8))));
  }

  function fieldGrid() {
    const grid = el('div', 'pol-grid');
    const add = (label, control) => grid.append(el('span', 'pol-k', label), control);
    return { grid, add };
  }

  function toggleButton(on, onLabel, onClick, offLabel = P.off) {
    const pick = el('div', 'pol-pick');
    const b = button('', '', '', () => onClick(b));
    const set = (value) => {
      b.textContent = value ? onLabel : offLabel;
      b.classList.toggle('cur', value);
      b.setAttribute('aria-pressed', String(value));
    };
    set(on);
    pick.appendChild(b);
    return { pick, set };
  }

  function textInput(value, placeholder, type) {
    const inp = el('input', 'pol-in');
    if (type) inp.type = type;
    inp.value = value;
    if (placeholder) inp.placeholder = placeholder;
    return inp;
  }

  function csvControls(gridAdd, specs, source) {
    const out = {};
    for (const [key, label, placeholder] of specs) {
      const inp = textInput((source[key] || []).join(', '), placeholder);
      gridAdd(label, inp);
      out[key] = inp;
    }
    return out;
  }
  const splitCsv = (input) => input.value.split(',').map((s) => s.trim()).filter(Boolean);

  function actions(card, spec, value, buildPatch, draft = null) {
    const raw = el('textarea', 'pol-raw'), original = JSON.stringify(value, null, 2);
    raw.hidden = true; raw.value = original;
    card.appendChild(raw);
    const acts = el('div', 'pol-acts');
    let saving = false, dirtyFlag = false, sync = () => {};
    const saveB = button(P.saveHot, '', '', async () => {
      let patch;
      if (!raw.hidden) {
        const parsed = validateField({ type: 'json' }, raw.value);
        if (!parsed.valid) {
          let detail = parsed.errors[0];
          try { JSON.parse(raw.value); } catch (e) { detail = e.message; }
          kit.notify(P.jsonError(detail));
          return;
        }
        patch = parsed.normalized;
      } else if (!(patch = buildPatch())) return;
      saving = true;
      try { await savePatch(spec, patch, saveB); } finally { saving = false; }
    });
    const rawBtn = button(P.rawJson, 'ghost', '', () => {
      raw.hidden = !raw.hidden; rawBtn.textContent = raw.hidden ? P.rawJson : P.rawJsonHide; sync();
    });
    const isDirty = () => !raw.hidden || raw.value !== original || (draft ? draft.changed() : dirtyFlag);
    acts.appendChild(saveB);
    if (!draft) {
      const mark = () => { dirtyFlag = true; };
      raw.addEventListener('input', mark); card.addEventListener('input', mark); card.addEventListener('change', mark);
      acts.appendChild(rawBtn); card.appendChild(acts);
      return { isDirty };
    }
    const resetB = button(P.agyReset, 'ghost', '', () => { draft.set(value); raw.value = original; sync(); });
    const defaultsB = button(P.agyDefaults, 'ghost', '', () => { draft.set(draft.defaults); raw.value = JSON.stringify(draft.defaults, null, 2); sync(); });
    const dirty = el('span', 'cw-ref warn', P.agyDirty);
    const update = () => {
      const changed = raw.hidden ? draft.changed() : raw.value !== original;
      if (!saving && saveB.textContent === P.saveHot) saveB.disabled = !changed;
      resetB.disabled = !changed; defaultsB.disabled = !draft.defaults; dirty.hidden = !changed;
    };
    sync = update;
    raw.addEventListener('input', update); draft.watch(update);
    acts.append(resetB, defaultsB, rawBtn, dirty); card.appendChild(acts); update();
    return { isDirty };
  }

  function routeControl(curVal, avail) {
    const v = typeof curVal === 'string' ? curVal : '';
    if (!avail.length) return textInput(v, P.routeName);
    const sel = el('select', 'pol-in');
    const opts = avail.slice();
    if (!v) {
      const o0 = el('option', '', P.notSet);
      o0.value = '';
      o0.selected = true;
      sel.appendChild(o0);
    } else if (!opts.includes(v)) {
      opts.unshift(v);
    }
    opts.forEach((rn) => {
      const o = el('option', '', rn);
      o.value = rn;
      if (rn === v) o.selected = true;
      sel.appendChild(o);
    });
    if (v) sel.value = v;
    return sel;
  }

  // Main-session tiers come from the policy itself (route_by_main keys, then tier_order high to low).
  function policyTiers(sp) {
    const out = Object.keys(sp.route_by_main || {});
    const order = Array.isArray(sp.tier_order) ? sp.tier_order.slice().reverse() : [];
    order.forEach((t) => { if (typeof t === 'string' && !out.includes(t)) out.push(t); });
    return out;
  }

  function subagentFields(card, spec) {
    const { policy: sp, available_routes: routes } = spec.data;
    const avail = Array.isArray(routes) ? routes : [], routeMap = sp.route_by_main || {};
    const { grid, add } = fieldGrid();
    add(P.subEnabled, toggleButton(Boolean(sp.enabled), P.on, (b) => savePatch(spec, { enabled: !sp.enabled }, b)).pick);
    const modePick = el('div', 'pol-pick');
    P.subModes.forEach(([val, lbl]) => modePick.appendChild(button(lbl, (sp.mode || 'follow_main') === val ? 'cur' : '', '',
      (e) => savePatch(spec, { mode: val }, e.currentTarget))));
    add(P.subMode, modePick);
    const capOn = sp.cap_explicit_model !== false;
    add(P.subCap, toggleButton(capOn, P.on, (b) => savePatch(spec, { cap_explicit_model: !capOn }, b)).pick);
    const tierControls = policyTiers(sp).map((tier) => { const c = routeControl(routeMap[tier], avail); add(P.subTier(tier), c); return [tier, c]; });
    const fbCtl = routeControl(sp.fallback_when_main_unknown, avail);
    add(P.subFallback, fbCtl);
    card.append(grid, spec.evidence.render(spec));
    return actions(card, spec, sp, () => {
      const nextMap = Object.fromEntries(tierControls.map(([t, c]) => [t, c.value.trim()]).filter(([, v]) => v));
      const patch = {};
      if (Object.keys(nextMap).length) patch.route_by_main = nextMap;
      if (fbCtl.value.trim()) patch.fallback_when_main_unknown = fbCtl.value.trim();
      if (!Object.keys(patch).length) { kit.notify(P.subNeedOne); return null; }
      return patch;
    });
  }

  function subagentEvidence({ data: sub, saved }) {
    const meta = el('div', 'pol-meta'), live = sub.live_status;
    if (!live) meta.appendChild(line('cw-ref warn', P.subNoLive));
    else {
      const cls = live.request_classes || {}, mainN = Number(cls.main || 0), subN = Number(cls.subagent || 0);
      const tr = live.tracker || {}, cnt = tr.counts || {}, lf = live.file || {};
      const byMain = tr.by_main && Object.keys(tr.by_main).length ? ` (${Object.entries(tr.by_main).map(([k, v]) => `${k} ${v}`).join(' · ')})` : '';
      meta.append(
        mainN || subN ? line('cw-ref', P.hintsOn(mainN, subN)) : line('cw-ref warn', P.hintsNone),
        line('cw-ref', P.tracker(tr.sessions || 0, byMain, cnt.followed || 0, cnt.capped || 0, cnt.capped_explicit || 0, cnt.unknown_main_fallback || 0)),
      );
      if (lf.error) meta.appendChild(line('cw-ref warn', P.fileError('subagent-policy.json', lf.error, lf.serving_last_good)));
      else if (saved && sub.sha256 === saved && lf.sha256 && lf.sha256 !== saved) meta.appendChild(line('cw-ref warn', P.savedNotLoaded));
    }
    return meta;
  }

  function agyTelemetry({ data: agy, saved }) {
    const { policy, live } = agy;
    const tele = el('div', 'pol-meta agy-safety-tele');
    // The server names the guarded channel (from the sentinel module); live views are fallbacks only.
    const channel = agy.channel || live?.channel || live?.runtime?.channel || '';
    if (channel && Object.hasOwn(agy.channel_breakers || {}, channel)) {
      const view = breakerPresentation(channel, agy.channel_breakers[channel]);
      const row = el('div', 'agy-breaker-row');
      row.appendChild(line('agy-breaker-pill', view.banner));
      const btn = button(view.release, 'btn-channel-clear', view.title);
      btn.addEventListener('click', async () => {
        if (await kit.askInline(btn, view.confirm) && btn.isConnected !== false && !disposed) {
          await releaseBreaker(channel, btn);
        }
      });
      row.appendChild(btn);
      tele.appendChild(row);
    }
    const file = live?.file;
    if (!live || live.available === false) {
      tele.appendChild(line('cw-ref warn', P.agyNoLive));
    } else {
      const rt = live.runtime || {};
      const statusWarn = (!rt.running && policy.enabled) || !rt.log_readable;
      tele.appendChild(line(`cw-ref${statusWarn ? ' warn' : ''}`, P.agyRuntime(rt.running, rt.log_readable, rt.log_path)));
      const hits = Number(rt.window_hits || 0);
      const threshold = Number(live.config?.trip_threshold || policy.trip_threshold || 0);
      const byVerdict = Object.entries(rt.by_verdict || {}).filter(([, n]) => Number(n) > 0)
        .map(([verdict, n]) => `${verdict} ${n}`).join(' · ');
      tele.appendChild(line(`cw-ref${hits > 0 ? ' warn' : ''}`,
        P.agyCounters(hits, threshold, Number(rt.total_hits || 0), Number(rt.trips || 0), byVerdict)));
      const fmt = (at) => new Date(at * 1000).toLocaleString([], {
        month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', second: '2-digit',
      });
      const recent = [];
      if (Number.isFinite(rt.last_hit_at)) recent.push(P.agyLastHit(fmt(rt.last_hit_at)));
      if (Number.isFinite(rt.last_trip_at)) recent.push(P.agyLastTrip(fmt(rt.last_trip_at)));
      if (recent.length) tele.appendChild(line('cw-ref', recent.join(' · ')));
      if (rt.candidate) tele.appendChild(line('cw-ref', P.agyCandidate(rt.candidate)));
    }
    if (file?.error) {
      tele.appendChild(line('cw-ref warn', P.fileError('agy-safety-policy.json', file.error, file.serving_last_good)));
    } else if (live?.available !== false && saved && agy.sha256 === saved && file?.sha256 && file.sha256 !== saved) {
      tele.appendChild(line('cw-ref warn', P.savedNotLoaded));
    }
    return tele;
  }

  function agySafetyFields(card, spec) {
    const { policy, defaults, allowed_verdicts } = spec.data;
    const { grid, add } = fieldGrid();
    const flags = {};
    let onChange = () => {};
    const addFlag = (field, label, onLabel, offLabel) => {
      const toggle = toggleButton(Boolean(policy[field]), onLabel, () => { flags[field] = !flags[field]; toggle.set(flags[field]); onChange(); }, offLabel);
      add(label, toggle.pick);
      return toggle;
    };
    const enabled = addFlag('enabled', P.agyEnabled, P.on, P.off);
    const numberFields = [
      ['trip_threshold', P.agyThreshold, 1, 100, 1], ['window_seconds', P.agyWindow, 30, 86400, 1],
      ['breaker_ttl_s', P.agyTtl, 60, 604800, 1], ['poll_interval_s', P.agyPoll, 0.5, 60, 0.5],
    ].map(([field, name, low, high, step]) => {
      const input = textInput(numText(policy[field]), '', 'number');
      Object.assign(input, { name: field, min: String(low), max: String(high), step: String(step) });
      add(P.agyNumberLabel(name, low, high), input);
      return { field, name, low, high, whole: step === 1, input };
    });
    const latch = addFlag('latch_breaker', P.agyLatch, P.agyLatchOn, P.agyLatchOff);
    const logPath = textInput(policy.log_path || ''); logPath.name = 'log_path';
    add(P.agyLogPath, logPath);
    const verdictPick = el('div', 'pol-pick agy-verdicts');
    const verdicts = (allowed_verdicts || []).map((verdict) => {
      const label = el('label'), input = el('input');
      Object.assign(input, { type: 'checkbox', name: 'verdicts', value: verdict });
      label.append(input, el('span', '', verdict));
      verdictPick.appendChild(label);
      return input;
    });
    add(P.agyVerdicts, verdictPick);
    card.appendChild(grid);

    const set = (value) => {
      flags.enabled = Boolean(value.enabled); flags.latch_breaker = Boolean(value.latch_breaker);
      enabled.set(flags.enabled); latch.set(flags.latch_breaker);
      for (const { field, input } of numberFields) input.value = numText(value[field]);
      logPath.value = value.log_path || '';
      verdicts.forEach((input) => { input.checked = value.verdicts?.includes(input.value) === true; });
    };
    set(policy);
    const patch = (validate) => {
      const next = {};
      for (const [f, v] of Object.entries(flags)) if (v !== policy[f]) next[f] = v;
      for (const { field, name, low, high, whole, input } of numberFields) {
        const checked = validateField({ type: whole ? 'integer' : 'number', min: low, max: high }, input.value);
        if (validate && !checked.valid) { kit.notify(P.agyNumberError(name, low, high, whole)); return null; }
        const v = checked.valid ? checked.normalized : NaN;
        if (v !== policy[field]) next[field] = v;
      }
      const selected = verdicts.filter((i) => i.checked).map((i) => i.value);
      if (validate && !selected.length) { kit.notify(P.agyNeedVerdict); return null; }
      if (verdicts.some((i) => i.checked !== policy.verdicts?.includes(i.value))) next.verdicts = selected;
      if (logPath.value !== policy.log_path) next.log_path = logPath.value;
      return Object.keys(next).length ? next : null;
    };
    return actions(card, spec, policy, () => patch(true), {
      defaults, set, changed: () => patch(false) !== null,
      watch(fn) {
        onChange = fn;
        for (const { input } of numberFields) input.addEventListener('input', fn);
        logPath.addEventListener('input', fn);
        verdicts.forEach((i) => i.addEventListener('change', fn));
      },
    });
  }

  function decisionFields(card, spec) {
    const dp = spec.data.policy;
    const { grid, add } = fieldGrid();
    add(P.decEnabled, toggleButton(Boolean(dp.enabled), P.on, (b) => savePatch(spec, { enabled: !dp.enabled }, b)).pick);
    const dModel = textInput(dp.model || '', P.decModelPlaceholder);
    add(P.decModel, dModel);
    const dOrder = textInput((dp.priority_order || []).join(', '), 'aistudio, bifrost');
    add(P.decOrder, dOrder);
    // Values the server did not send stay empty; the UI never invents a default number.
    const numSpecs = [
      ['aistudio', 'timeout_s', P.decA2aTimeout, '0.5'],
      ['offload_gate', 'max_new_judgment', P.decGate, '0.02'],
      ['native_block', 'stage1_allow_max_yes_prob', P.decS1, '0.02'],
    ].map(([section, key, label, step]) => {
      const inp = textInput(numText(dp[section]?.[key]), '', 'number');
      inp.step = step;
      add(label, inp);
      return [section, key, inp];
    });
    card.appendChild(grid);
    return actions(card, spec, dp, () => {
      const patch = { priority_order: splitCsv(dOrder) };
      if (dModel.value.trim()) patch.model = dModel.value.trim();
      for (const [section, key, inp] of numSpecs) if (inp.value.trim() !== '') patch[section] = { [key]: Number(inp.value) };
      return patch;
    });
  }

  function ragFields(card, spec) {
    const rag = spec.data, rp = rag.policy, gg = rp.grounding || {}, rr = rp.rerank || {}, lr = rag.live_status?.reranker;
    const { grid, add } = fieldGrid();
    add(P.ragRerank, toggleButton(rr.enabled !== false, P.ragRerankOn,
      (b) => savePatch(spec, { rerank: { enabled: rr.enabled === false } }, b)).pick);
    const gIn = csvControls(add, [['order', P.ragGOrder], ['aistudio_models', P.ragGA2a], ['gcp_models', P.ragGGcp]], gg);
    const rIn = csvControls(add, [['order', P.ragROrder], ['aistudio_models', P.ragRA2a]], rr);
    const managedRerank = Object.entries(rag.rerank_model_fields || {})
      .filter(([, field]) => field !== 'aistudio_models' && field !== 'gcp_models')
      .map(([provider, field]) => {
        const live = lr?.[provider], inOrder = (lr?.order || rr.order || []).includes(provider);
        const status = (lr?.enabled ?? rr.enabled) === false ? P.agOff : !inOrder ? P.agNotInOrder
          : !lr ? P.agPending : live?.has_key !== true ? P.agNoKey : !live.models?.length ? P.agNoModels
            : live.cooldown_s > 0 ? P.agCooling : P.agIncluded;
        const input = textInput((rr[field] || []).join(', '));
        add(P.ragRerankProvider(provider.charAt(0).toUpperCase() + provider.slice(1), status), input);
        return [field, input];
      });
    const rGcp = textInput((rr.gcp_models || []).join(', '));
    add(P.ragRGcp, rGcp);
    card.appendChild(grid);
    return actions(card, spec, rp, () => ({
      grounding: { order: splitCsv(gIn.order), aistudio_models: splitCsv(gIn.aistudio_models), gcp_models: splitCsv(gIn.gcp_models) },
      rerank: {
        order: splitCsv(rIn.order), aistudio_models: splitCsv(rIn.aistudio_models),
        ...Object.fromEntries(managedRerank.map(([field, input]) => [field, splitCsv(input)])),
        gcp_models: splitCsv(rGcp),
      },
    }));
  }

  function compactionFields(wrap, spec) {
    const cfg = spec.data.config;
    const pro = cfg.proactive || {};
    const flags = el('div', 'svc-pick');
    const toggle = (label, on, key, why) => {
      const b = button(P.compToggle(label, on), on ? 'cur' : '', P.compToggleTitle(why, on), () => savePatch(spec, { [key]: !on }, b));
      flags.appendChild(b);
    };
    toggle(P.compProactive, Boolean(pro.enabled), 'proactive_enabled', P.compProactiveWhy);
    toggle(P.compDespite, Boolean(cfg.too_long_despite_other_failures), 'despite', P.compDespiteWhy);
    wrap.appendChild(flags);

    wrap.appendChild(line('cw-h', P.compThreshold(num(pro.trigger_tokens || 0))));
    const quick = el('div', 'svc-pick cw-quick');
    COMPACTION_PRESETS.forEach((n) => {
      const b = button(formatCompactTokens(n), pro.trigger_tokens === n ? 'cur' : '', '', () => savePatch(spec, { trigger_tokens: n }, b));
      quick.appendChild(b);
    });
    const input = el('input', 'cw-in cw-num');
    input.type = 'number';
    input.min = String(COMPACTION_MIN);
    input.max = String(COMPACTION_MAX);
    input.placeholder = P.anyValue;
    const put = button(P.write, 'cw-put', '', () => {
      const n = parseInt(input.value, 10);
      if (!(n >= COMPACTION_MIN && n <= COMPACTION_MAX)) {
        kit.flash(put, P.compRange, 1800, { restore: P.write });
        return;
      }
      savePatch(spec, { trigger_tokens: n }, put);
    });
    quick.append(input, put);
    wrap.appendChild(quick);

  }

  function compactionEvidence({ data: comp, saved }, wrap) {
    const routes = Object.entries(comp.config.routes || {});
    if (routes.length) {
      wrap.appendChild(line('cw-ref', P.compRoutes(routes.map(([r, v]) => `${r} ${v.enabled === false ? P.compNoTrigger : ''}`
        + `${v.trigger_tokens ? formatCompactTokens(v.trigger_tokens) : ''}`).join(' · '))));
    }
    if (comp.available) {
      const cls = comp.request_classes || {};
      const seen = Object.keys(cls).reduce((n, k) => n + cls[k], 0);
      wrap.appendChild(cls.main || cls.compaction
        ? line('cw-ref', P.compHintsOn(cls.main || 0, cls.compaction || 0))
        : line('cw-ref warn', P.compHintsOff(seen)));
      const led = comp.ledger || {};
      const c = led.counts || {};
      wrap.appendChild(line('cw-ref', P.compLedger(led.sessions || 0,
        led.largest_tokens ? P.compLargest(formatCompactTokens(led.largest_tokens)) : '', c.asked || 0, c.compaction_seen || 0)));
      const recent = Array.isArray(led.recent) ? led.recent : [];
      if (recent.length) {
        const last = recent[recent.length - 1];
        const ts = last && last.at ? new Date(last.at * 1000).toLocaleString(LOCALE, {
          month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit',
        }) : '';
        const kind = last && last.kind === 'compaction_seen' ? P.compDone : P.compAsked;
        const tok = last && last.tokens ? ` (${formatCompactTokens(last.tokens)})` : '';
        wrap.appendChild(line('cw-ref', P.compLast(ts, kind, tok)));
      }
    }
    const file = comp.file || {};
    const justSaved = Boolean(comp.sha256) && comp.sha256 === saved;
    if (!comp.available) {
      wrap.appendChild(line('cw-ref warn', P.compUnavailable(justSaved)));
    } else if (file.error) {
      wrap.appendChild(line('cw-ref warn', P.compFileError(file.error, file.serving_last_good)));
    } else if (justSaved || (comp.sha256 && file.sha256 !== comp.sha256)) {
      const live = file.sha256 === comp.sha256 && !file.serving_last_good;
      wrap.appendChild(line(`cw-ref${live ? '' : ' warn'}`, live ? P.savedLive : justSaved ? P.savedPending : P.diskNotLoaded));
    }
  }

  function paint() {
    if (!frame || frame.parentNode !== root) {
      frame = el('div', 'svc-ft');
      frame.appendChild(button(P.refresh, '', '', () => { void load(); }));
      root.replaceChildren(el('div', 'svc-hd', P.head), frame);
    }
    for (const spec of cardSpecs) {
      const { data, title, fields, evidence, node } = spec;
      const hasFields = Boolean(data?.[fields.value ?? 'policy']);
      if (spec.isDirty?.()) {
        if (hasFields && evidence.liveWhileDirty) {
          node.querySelector('.pol-sha')?.replaceWith(shaBadge(spec));
          spec.telemetry.replaceWith(spec.telemetry = evidence.render(spec));
        }
        continue;
      }
      const card = kit.card({ title, badge: shaBadge(spec), className: `svc-rt policy-card ${fields.className ?? ''}`.trimEnd() }).node;
      const comp = spec.key === 'comp', body = comp ? card.appendChild(el('div', 'cwd')) : card;
      if (hasFields) {
        if (evidence.liveWhileDirty) body.appendChild(spec.telemetry = evidence.render(spec));
        spec.isDirty = fields.render(body, spec)?.isDirty;
        if (comp) evidence.render(spec, body);
      } else body.appendChild(line(comp ? 'cw-ref warn' : 'err', data?.error || fields.readError));
      if (node?.parentNode === root) node.replaceWith(card);
      else root.insertBefore(card, frame);
      spec.node = card;
    }
  }

  return {
    root,
    open() { shown = true; for (const spec of cardSpecs) spec.isDirty = null; void load(); },
    close() { shown = false; kit.cancelObservation(OBS_KEY); },
    refresh: load,
    dispose() { disposed = true; shown = false; kit.cancelObservation(OBS_KEY); root.remove?.(); },
  };
}
