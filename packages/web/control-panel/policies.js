// Policies page: read hot-reloaded runtime policy files and submit partial patches using the
// server's in-place writer. "Loaded" badges compare the disk sha with the live sha.
import { breakerPresentation } from './breakers.js';
import { formatCompactTokens } from './panel.js';

const LOCALE = 'en-US';
const AGY_POLICY_PATH = '/api/ucp/agy-safety-policy';
// Quick-pick compaction thresholds (tokens of the previous main turn).
const COMPACTION_PRESETS = Object.freeze([800000, 850000, 900000, 950000]);
const COMPACTION_MIN = 50000;
const COMPACTION_MAX = 2000000;

export const POLICY_STRINGS = Object.freeze({
  head: '动态运行策略（单文件只读 bind mount 原地更新，无需重启容器即可热生效）',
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
  subNoLive: 'UCP 实时状态暂不可用（仅显示磁盘配置，保存仍会原地生效）',
  hintsOn: (main, sub) => `客户端类别提示：已开启（主对话 ${main} · 子代理 ${sub}）`,
  hintsNone: '客户端类别提示：尚无计数（主对话 0 · 子代理 0）— 请确认 Claude env 已启用 CLAUDE_CODE_GATEWAY_HINT_HEADERS=1',
  tracker: (n, byMain, f, c, ce, u) => `已追踪会话 ${n}${byMain} · 跟随 ${f} / 封顶 ${c} / 显式封顶 ${ce} / 未知兜底 ${u}`,
  fileError: (file, err, lastGood) => `无法读取 ${file}（${err}），UCP 正在使用${lastGood ? '上一份有效配置' : '默认值'}`,
  savedNotLoaded: '已保存，UCP 尚未热加载新版本，请稍后刷新查看',
  subReadError: '无法读取 subagent-policy.json',
  agyTitle: 'Antigravity 违规信号哨兵 (agy-safety-policy.json)',
  agyReadError: '无法读取 agy-safety-policy.json',
  agyNoLive: 'UCP 哨兵实时状态暂不可用（仅显示磁盘配置，保存仍会原地生效）',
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
  compProactiveWhy: '上一轮主对话达到阈值后，下一轮先由 Claude Code 自行压缩，不等达到 1M',
  compDespite: '混有其他失败也返回「太长」',
  compDespiteWhy: '有模型明确报告超出客户端请求的窗口时，即使其他候选因额度用尽而失败，也让客户端执行压缩',
  compThreshold: (n) => `阈值：上一轮主对话输入达到 ${n} token 时触发`,
  anyValue: '任意值',
  write: '写入',
  compRange: `须为 ${COMPACTION_MIN}–${COMPACTION_MAX}`,
  compRoutes: (list) => `按路由的覆盖（在 compaction.json 中修改）：${list}`,
  compNoTrigger: '不触发',
  compHintsOn: (main, comp) => `客户端类别提示：已开启（本次启动以来 主对话 ${main} · 压缩 ${comp}）`,
  compHintsOff: (seen) => `${seen ? '客户端未开启类别提示' : '尚未收到 Claude Code 的请求'}：提前触发不会生效，仅能依靠上游返回「太长」作为后备。在「Claude」页的 env 中添加 CLAUDE_CODE_GATEWAY_HINT_HEADERS=1（或运行 mactrl run claude-gateway-hints）`,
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

export function createPoliciesPage(kit) {
  const { el, button, api } = kit;
  const P = POLICY_STRINGS;
  const root = el('div', 'cp-pane cp-policy');
  const pol = {
    loading: false, error: null, sub: null, agy: null, dec: null, rag: null, comp: null,
    subSaved: '', agySaved: '', decSaved: '', ragSaved: '', compSaved: '',
  };
  let ctl = null;
  let shown = false;
  let disposed = false;
  const line = (cls, text) => el('div', cls, text);
  const num = (n) => Number(n).toLocaleString(LOCALE);
  const numText = (v) => Number.isFinite(v) ? String(v) : '';

  function stop() {
    ctl?.abort();
    ctl = null;
  }

  async function load() {
    if (disposed) return;
    stop();
    const mine = new AbortController();
    ctl = mine;
    pol.loading = true;
    pol.error = null;
    paint();
    const fetchOne = async (url) => {
      const res = await api.getJson(url, { cache: 'no-store', signal: mine.signal });
      if (mine.signal.aborted || ctl !== mine) return { aborted: true };
      if (kit.isAuth(res)) return { guarded: true };
      if (res.kind === 'network') return { data: { error: P.requestFailed(res.error || '') } };
      const d = res.data && typeof res.data === 'object' ? res.data : {};
      return { data: res.ok ? d : { error: d.detail || d.error || P.loadFailed } };
    };
    const results = await Promise.all([
      fetchOne('/api/ucp/subagent-policy'),
      fetchOne(AGY_POLICY_PATH),
      fetchOne('/api/ucp/decision-policy'),
      fetchOne('/api/searxng-rag/policy'),
      fetchOne('/api/ucp/compaction'),
    ]);
    if (mine.signal.aborted || ctl !== mine) return;
    ctl = null;
    pol.loading = false;
    if (!results.some((r) => r.guarded || r.aborted)) {
      [pol.sub, pol.agy, pol.dec, pol.rag, pol.comp] = results.map((r) => r.data);
    }
    paint();
  }

  // A failure keeps the button (and the visible draft) and shows the server's reason; no retry.
  async function savePatch(path, patch, btn, savedKey) {
    const data = await kit.postAction(path, patch, btn, { busy: P.writing, sliceAt: 36, failMs: 3500, holdDisabled: true });
    if (!data || disposed) return;
    pol[savedKey] = data.sha256 || '';
    await load();
  }

  async function saveComp(patch, btn) {
    const data = await kit.postAction('/api/ucp/compaction', patch, btn);
    if (!data || disposed) return;
    pol.compSaved = data.sha256 || '';
    if (shown) await load();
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

  function shaBadge(sha, liveSha, matched, who) {
    const badge = el('span', 'pol-sha');
    if (!sha) return badge;
    badge.classList.add(matched ? 'ok' : 'warn');
    badge.textContent = matched ? P.loadedBadge(who, sha.slice(0, 8)) : P.diskBadge(sha.slice(0, 8), liveSha ? liveSha.slice(0, 8) : '');
    return badge;
  }

  function cardShell(title, badge, extraClass = '') {
    const card = el('section', `svc-rt policy-card${extraClass ? ` ${extraClass}` : ''}`);
    const hd = el('div', 'rt-hd');
    hd.append(kit.clipped('span', 'rt-nm', title), badge);
    card.appendChild(hd);
    return card;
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

  // Raw JSON editor plus "save and apply": the raw text wins while it is open.
  function actions(card, value, savePath, savedKey, buildPatch, draft = null) {
    const raw = el('textarea', 'pol-raw');
    const original = JSON.stringify(value, null, 2);
    raw.hidden = true;
    raw.value = original;
    card.appendChild(raw);
    const acts = el('div', 'pol-acts');
    let saving = false;
    let sync = () => {};
    const saveB = button(P.saveHot, '', '', async () => {
      let patch;
      if (!raw.hidden) {
        try {
          patch = JSON.parse(raw.value);
        } catch (e) {
          kit.notify(P.jsonError(e.message));
          return;
        }
      } else {
        patch = buildPatch();
        if (!patch) return;
      }
      saving = true;
      try {
        await savePatch(savePath, patch, saveB, savedKey);
      } finally {
        saving = false;
      }
    });
    acts.appendChild(saveB);
    const rawBtn = button(P.rawJson, 'ghost', '', () => {
      raw.hidden = !raw.hidden;
      rawBtn.textContent = raw.hidden ? P.rawJson : P.rawJsonHide;
      sync();
    });
    if (!draft) {
      acts.appendChild(rawBtn);
      card.appendChild(acts);
      return;
    }
    const resetB = button(P.agyReset, 'ghost', '', () => {
      draft.set(value);
      raw.value = original;
      sync();
    });
    const defaultsB = button(P.agyDefaults, 'ghost', '', () => {
      draft.set(draft.defaults);
      raw.value = JSON.stringify(draft.defaults, null, 2);
      sync();
    });
    const dirty = el('span', 'cw-ref warn', P.agyDirty);
    const update = () => {
      const changed = raw.hidden ? draft.changed() : raw.value !== original;
      if (!saving && saveB.textContent === P.saveHot) saveB.disabled = !changed;
      resetB.disabled = !changed;
      defaultsB.disabled = !draft.defaults;
      dirty.hidden = !changed;
    };
    sync = update;
    raw.addEventListener('input', update);
    draft.watch(update);
    acts.append(resetB, defaultsB, rawBtn, dirty);
    card.appendChild(acts);
    update();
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

  function subagentCard() {
    const sub = pol.sub;
    const liveFile = sub?.live_status?.file;
    const liveSha = liveFile?.sha256;
    const matched = Boolean(liveSha && liveSha === sub?.sha256 && !liveFile.error && !liveFile.serving_last_good);
    const card = cardShell(P.subTitle, shaBadge(sub?.sha256, liveSha, matched, P.ucp), 'subagent-policy-card');
    if (!sub || !sub.policy) {
      card.appendChild(el('div', 'err', (sub && sub.error) || P.subReadError));
      return card;
    }
    const sp = sub.policy;
    const avail = Array.isArray(sub.available_routes) ? sub.available_routes : [];
    const routeMap = sp.route_by_main || {};
    const { grid, add } = fieldGrid();
    add(P.subEnabled, toggleButton(Boolean(sp.enabled), P.on, (b) => savePatch('/api/ucp/subagent-policy', { enabled: !sp.enabled }, b, 'subSaved')).pick);
    const modePick = el('div', 'pol-pick');
    P.subModes.forEach(([val, lbl]) => {
      const b = button(lbl, (sp.mode || 'follow_main') === val ? 'cur' : '', '', () => savePatch('/api/ucp/subagent-policy', { mode: val }, b, 'subSaved'));
      modePick.appendChild(b);
    });
    add(P.subMode, modePick);
    const capOn = sp.cap_explicit_model !== false;
    add(P.subCap, toggleButton(capOn, P.on, (b) => savePatch('/api/ucp/subagent-policy', { cap_explicit_model: !capOn }, b, 'subSaved')).pick);
    const tierControls = policyTiers(sp).map((tier) => {
      const c = routeControl(routeMap[tier], avail);
      add(P.subTier(tier), c);
      return [tier, c];
    });
    const fbCtl = routeControl(sp.fallback_when_main_unknown, avail);
    add(P.subFallback, fbCtl);
    card.appendChild(grid);

    const meta = el('div', 'pol-meta');
    const live = sub.live_status;
    if (!live) {
      meta.appendChild(line('cw-ref warn', P.subNoLive));
    } else {
      const cls = live.request_classes || {};
      const mainN = Number(cls.main || 0);
      const subN = Number(cls.subagent || 0);
      meta.appendChild(mainN || subN ? line('cw-ref', P.hintsOn(mainN, subN)) : line('cw-ref warn', P.hintsNone));
      const tr = live.tracker || {};
      const cnt = tr.counts || {};
      const byMain = tr.by_main && Object.keys(tr.by_main).length
        ? ` (${Object.entries(tr.by_main).map(([k, v]) => `${k} ${v}`).join(' · ')})` : '';
      meta.appendChild(line('cw-ref', P.tracker(tr.sessions || 0, byMain, cnt.followed || 0, cnt.capped || 0,
        cnt.capped_explicit || 0, cnt.unknown_main_fallback || 0)));
      const lf = live.file || {};
      if (lf.error) {
        meta.appendChild(line('cw-ref warn', P.fileError('subagent-policy.json', lf.error, lf.serving_last_good)));
      } else if (pol.subSaved && sub.sha256 === pol.subSaved && lf.sha256 && lf.sha256 !== pol.subSaved) {
        meta.appendChild(line('cw-ref warn', P.savedNotLoaded));
      }
    }
    card.appendChild(meta);
    actions(card, sp, '/api/ucp/subagent-policy', 'subSaved', () => {
      const nextMap = {};
      tierControls.forEach(([tier, c]) => {
        const v = c.value.trim();
        if (v) nextMap[tier] = v;
      });
      const patch = {};
      if (Object.keys(nextMap).length) patch.route_by_main = nextMap;
      const fbVal = fbCtl.value.trim();
      if (fbVal) patch.fallback_when_main_unknown = fbVal;
      if (!Object.keys(patch).length) {
        kit.notify(P.subNeedOne);
        return null;
      }
      return patch;
    });
    return card;
  }

  function agyTelemetry(agy) {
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
    } else if (live?.available !== false && pol.agySaved && agy.sha256 === pol.agySaved
      && file?.sha256 && file.sha256 !== pol.agySaved) {
      tele.appendChild(line('cw-ref warn', P.savedNotLoaded));
    }
    return tele;
  }

  function agySafetyCard() {
    const agy = pol.agy;
    const liveFile = agy?.live?.file;
    const liveSha = liveFile?.sha256;
    const matched = Boolean(liveSha && liveSha === agy?.sha256 && !liveFile.error && !liveFile.serving_last_good);
    const card = cardShell(P.agyTitle, shaBadge(agy?.sha256, liveSha, matched, P.ucp), 'agy-safety-policy-card');
    if (!agy?.policy) {
      card.appendChild(line('err', agy?.error || P.agyReadError));
      return card;
    }
    const { policy, defaults } = agy;
    card.appendChild(agyTelemetry(agy));
    const { grid, add } = fieldGrid();
    const flags = {};
    let onChange = () => {};
    const addFlag = (field, label, onLabel, offLabel) => {
      const toggle = toggleButton(Boolean(policy[field]), onLabel, () => {
        flags[field] = !flags[field];
        toggle.set(flags[field]);
        onChange();
      }, offLabel);
      add(label, toggle.pick);
      return toggle;
    };
    const enabled = addFlag('enabled', P.agyEnabled, P.on, P.off);
    const numberFields = [
      ['trip_threshold', P.agyThreshold, 1, 100, 1],
      ['window_seconds', P.agyWindow, 30, 86400, 1],
      ['breaker_ttl_s', P.agyTtl, 60, 604800, 1],
      ['poll_interval_s', P.agyPoll, 0.5, 60, 0.5],
    ].map(([field, name, low, high, step]) => {
      const input = textInput(numText(policy[field]), '', 'number');
      input.name = field;
      input.min = String(low);
      input.max = String(high);
      input.step = String(step);
      add(P.agyNumberLabel(name, low, high), input);
      return { field, name, low, high, whole: step === 1, input };
    });
    const latch = addFlag('latch_breaker', P.agyLatch, P.agyLatchOn, P.agyLatchOff);
    const logPath = textInput(policy.log_path || '');
    logPath.name = 'log_path';
    add(P.agyLogPath, logPath);
    const verdictPick = el('div', 'pol-pick agy-verdicts');
    const verdicts = (agy.allowed_verdicts || []).map((verdict) => {
      const label = el('label');
      const input = el('input');
      input.type = 'checkbox';
      input.name = 'verdicts';
      input.value = verdict;
      label.append(input, el('span', '', verdict));
      verdictPick.appendChild(label);
      return input;
    });
    add(P.agyVerdicts, verdictPick);
    card.appendChild(grid);

    const set = (value) => {
      flags.enabled = Boolean(value.enabled);
      flags.latch_breaker = Boolean(value.latch_breaker);
      enabled.set(flags.enabled);
      latch.set(flags.latch_breaker);
      for (const { field, input } of numberFields) input.value = numText(value[field]);
      logPath.value = value.log_path || '';
      verdicts.forEach((input) => { input.checked = value.verdicts?.includes(input.value) === true; });
    };
    set(policy);
    const patch = (validate) => {
      const next = {};
      for (const [field, value] of Object.entries(flags)) {
        if (value !== policy[field]) next[field] = value;
      }
      for (const { field, name, low, high, whole, input } of numberFields) {
        const raw = input.value.trim();
        const value = raw === '' ? NaN : Number(raw);
        if (validate && (!Number.isFinite(value) || value < low || value > high || (whole && !Number.isInteger(value)))) {
          kit.notify(P.agyNumberError(name, low, high, whole));
          return null;
        }
        if (value !== policy[field]) next[field] = value;
      }
      const selected = verdicts.filter((input) => input.checked).map((input) => input.value);
      if (validate && !selected.length) {
        kit.notify(P.agyNeedVerdict);
        return null;
      }
      if (verdicts.some((input) => input.checked !== policy.verdicts?.includes(input.value))) next.verdicts = selected;
      if (logPath.value !== policy.log_path) next.log_path = logPath.value;
      return Object.keys(next).length ? next : null;
    };
    actions(card, policy, AGY_POLICY_PATH, 'agySaved', () => patch(true), {
      defaults,
      set,
      changed: () => patch(false) !== null,
      watch(fn) {
        onChange = fn;
        for (const { input } of numberFields) input.addEventListener('input', fn);
        logPath.addEventListener('input', fn);
        verdicts.forEach((input) => input.addEventListener('change', fn));
      },
    });
    return card;
  }

  function decisionCard() {
    const dec = pol.dec;
    const liveSha = dec?.live_status?.file?.sha256;
    const card = cardShell(P.decTitle, shaBadge(dec?.sha256, liveSha, Boolean(liveSha && liveSha === dec?.sha256), P.ucp));
    if (!dec || !dec.policy) {
      card.appendChild(el('div', 'err', (dec && dec.error) || P.decReadError));
      return card;
    }
    const dp = dec.policy;
    const { grid, add } = fieldGrid();
    add(P.decEnabled, toggleButton(Boolean(dp.enabled), P.on, (b) => savePatch('/api/ucp/decision-policy', { enabled: !dp.enabled }, b, 'decSaved')).pick);
    const dModel = textInput(dp.model || '', P.decModelPlaceholder);
    add(P.decModel, dModel);
    // Values the server did not send stay empty; the UI never invents a default number.
    const dOrder = textInput((dp.priority_order || []).join(', '), 'aistudio, bifrost');
    add(P.decOrder, dOrder);
    const dA2a = textInput(numText(dp.aistudio && dp.aistudio.timeout_s), '', 'number');
    dA2a.step = '0.5';
    add(P.decA2aTimeout, dA2a);
    const dGate = textInput(numText(dp.offload_gate && dp.offload_gate.max_new_judgment), '', 'number');
    dGate.step = '0.02';
    add(P.decGate, dGate);
    const dS1 = textInput(numText(dp.native_block && dp.native_block.stage1_allow_max_yes_prob), '', 'number');
    dS1.step = '0.02';
    add(P.decS1, dS1);
    card.appendChild(grid);
    actions(card, dp, '/api/ucp/decision-policy', 'decSaved', () => {
      // Empty fields stay out of the patch: the server's deep merge keeps their current values.
      const patch = { priority_order: dOrder.value.split(',').map((s) => s.trim()).filter(Boolean) };
      const modelStr = dModel.value.trim();
      if (modelStr) patch.model = modelStr;
      if (dA2a.value.trim() !== '') patch.aistudio = { timeout_s: Number(dA2a.value) };
      if (dGate.value.trim() !== '') patch.offload_gate = { max_new_judgment: Number(dGate.value) };
      if (dS1.value.trim() !== '') patch.native_block = { stage1_allow_max_yes_prob: Number(dS1.value) };
      return patch;
    });
    return card;
  }

  function ragCard() {
    const rag = pol.rag;
    const liveInfo = rag?.live_status?.policy_status;
    const matched = Boolean(rag?.sha256) && liveInfo?.sha256 === rag.sha256 && !liveInfo?.error && !liveInfo?.serving_last_good;
    const badge = el('span', 'pol-sha');
    if (rag && rag.sha256) {
      badge.classList.add(matched ? 'ok' : 'warn');
      badge.textContent = matched ? P.loadedBadge(P.bridge, rag.sha256.slice(0, 8)) : P.diskBadge(rag.sha256.slice(0, 8), '');
    }
    const card = cardShell(P.ragTitle, badge);
    if (!rag || !rag.policy) {
      card.appendChild(el('div', 'err', (rag && rag.error) || P.ragReadError));
      return card;
    }
    const rp = rag.policy;
    const gg = rp.grounding || {};
    const rr = rp.rerank || {};
    const { grid, add } = fieldGrid();
    add(P.ragRerank, toggleButton(rr.enabled !== false, P.ragRerankOn,
      (b) => savePatch('/api/searxng-rag/policy', { rerank: { enabled: rr.enabled === false } }, b, 'ragSaved')).pick);
    const list = (v) => (v || []).join(', ');
    const gOrder = textInput(list(gg.order));
    add(P.ragGOrder, gOrder);
    const gA2a = textInput(list(gg.aistudio_models));
    add(P.ragGA2a, gA2a);
    const gGcp = textInput(list(gg.gcp_models));
    add(P.ragGGcp, gGcp);
    const rOrder = textInput(list(rr.order));
    add(P.ragROrder, rOrder);
    const rA2a = textInput(list(rr.aistudio_models));
    add(P.ragRA2a, rA2a);
    const lr = rag.live_status?.reranker;
    const managedRerank = Object.entries(rag.rerank_model_fields || {})
      .filter(([, field]) => field !== 'aistudio_models' && field !== 'gcp_models')
      .map(([provider, field]) => {
        const live = lr?.[provider];
        const inOrder = (lr?.order || rr.order || []).includes(provider);
        const status = (lr?.enabled ?? rr.enabled) === false ? P.agOff
          : !inOrder ? P.agNotInOrder
            : !lr ? P.agPending
              : live?.has_key !== true ? P.agNoKey
                : !live.models?.length ? P.agNoModels
                  : live.cooldown_s > 0 ? P.agCooling : P.agIncluded;
        const input = textInput(list(rr[field]));
        add(P.ragRerankProvider(provider.charAt(0).toUpperCase() + provider.slice(1), status), input);
        return [field, input];
      });
    const rGcp = textInput(list(rr.gcp_models));
    add(P.ragRGcp, rGcp);
    card.appendChild(grid);
    const split = (s) => s.split(',').map((x) => x.trim()).filter(Boolean);
    actions(card, rp, '/api/searxng-rag/policy', 'ragSaved', () => ({
      grounding: { order: split(gOrder.value), aistudio_models: split(gA2a.value), gcp_models: split(gGcp.value) },
      rerank: {
        order: split(rOrder.value), aistudio_models: split(rA2a.value),
        ...Object.fromEntries(managedRerank.map(([field, input]) => [field, split(input.value)])),
        gcp_models: split(rGcp.value),
      },
    }));
    return card;
  }

  function compactionCard() {
    const comp = pol.comp;
    const card = cardShell(P.compTitle, el('span'), 'comp-card');
    const wrap = el('div', 'cwd');
    card.appendChild(wrap);
    if (!comp?.config) {
      wrap.appendChild(line('cw-ref warn', comp?.error || P.compReadError));
      return card;
    }
    const cfg = comp.config;
    const pro = cfg.proactive || {};
    const flags = el('div', 'svc-pick');
    const toggle = (label, on, key, why) => {
      const b = button(P.compToggle(label, on), on ? 'cur' : '', P.compToggleTitle(why, on), () => saveComp({ [key]: !on }, b));
      flags.appendChild(b);
    };
    toggle(P.compProactive, Boolean(pro.enabled), 'proactive_enabled', P.compProactiveWhy);
    toggle(P.compDespite, Boolean(cfg.too_long_despite_other_failures), 'despite', P.compDespiteWhy);
    wrap.appendChild(flags);

    wrap.appendChild(line('cw-h', P.compThreshold(num(pro.trigger_tokens || 0))));
    const quick = el('div', 'svc-pick cw-quick');
    COMPACTION_PRESETS.forEach((n) => {
      const b = button(formatCompactTokens(n), pro.trigger_tokens === n ? 'cur' : '', '', () => saveComp({ trigger_tokens: n }, b));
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
      saveComp({ trigger_tokens: n }, put);
    });
    quick.append(input, put);
    wrap.appendChild(quick);

    const routes = Object.entries(cfg.routes || {});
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
    const justSaved = Boolean(comp.sha256) && comp.sha256 === pol.compSaved;
    if (!comp.available) {
      wrap.appendChild(line('cw-ref warn', P.compUnavailable(justSaved)));
    } else if (file.error) {
      wrap.appendChild(line('cw-ref warn', P.compFileError(file.error, file.serving_last_good)));
    } else if (justSaved || (comp.sha256 && file.sha256 !== comp.sha256)) {
      const live = file.sha256 === comp.sha256 && !file.serving_last_good;
      wrap.appendChild(line(`cw-ref${live ? '' : ' warn'}`, live ? P.savedLive : justSaved ? P.savedPending : P.diskNotLoaded));
    }
    return card;
  }

  function paint() {
    if (disposed) return;
    root.textContent = '';
    root.appendChild(el('div', 'svc-hd', P.head));
    if (pol.loading && !pol.sub && !pol.agy && !pol.dec && !pol.rag && !pol.comp) {
      root.appendChild(el('div', 'empty', P.loading));
      return;
    }
    if (pol.error) {
      root.appendChild(el('div', 'err', pol.error));
      return;
    }
    root.append(subagentCard(), agySafetyCard(), decisionCard(), ragCard(), compactionCard());
    const ft = el('div', 'svc-ft');
    ft.appendChild(button(P.refresh, '', '', () => { void load(); }));
    root.appendChild(ft);
  }

  return {
    root,
    open() {
      shown = true;
      void load();
    },
    close() {
      shown = false;
      stop();
    },
    refresh() {
      void load();
    },
    onVisibility() {},
    dispose() {
      shown = false;
      stop();
      disposed = true;
      root.remove?.();
    },
  };
}
