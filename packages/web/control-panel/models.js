// UCP models page: live routes and candidates from GET /api/ucp/routes (nothing hardcoded), UCP
// candidate cooldowns, UCP channel pauses and CPA credential cooldowns shown separately, scoped
// clears (POST /api/ucp/clear), the one-route-at-a-time editor (GET /api/ucp/catalog,
// POST /api/ucp/routes/save) and the confirmed UCP restart (POST /api/svc/restart). The only
// timer is the 1 s countdown, which runs only while a cooldown is visible on an open page.
import {
  createCatalogIndex, effortSummary, formatCountdown, formatEffortTable, parseEffortTable, sameSavedRoute,
  splitCandidate,
} from './models-catalog.js';
import { BREAKER_STRINGS, breakerPresentation } from './breakers.js';
import { createRouteEditor } from './models-edit.js';
import { createModelCards } from './models-cards.js';

const COUNTDOWN_MS = 1000;
const ROUTE_FOLLOW_FIRST_MS = 400;
const ROUTE_FOLLOW_EVERY_MS = 1000;
const ROUTE_FOLLOW_MAX = 15;
const RELOAD_AFTER_SAVE_MS = 900;
const RESTART_SETTLE_MS = 2500;
const CATALOG_TIMEOUT_MS = 35000;
// The release command may run for up to 15 minutes server-side; never cut it off client-side first.
const RESTART_TIMEOUT_MS = 960000;
const CARD_MIN_WIDTH = 254;
const CARD_GAP = 8;

export const MODELS_STRINGS = Object.freeze({
  available: '可用',
  ucpCooling: 'UCP 冷却',
  noUcpCooldown: 'UCP 无模型冷却',
  channelBlockedTitle: BREAKER_STRINGS.blockedRowTitle,
  cpaUnknownTitle: 'UCP 无模型冷却（CPA 返回该渠道的冷却状态未知）',
  okTitle: 'UCP 无模型冷却（CPA 凭据冷却单独标记；不代表上游一定能返回结果）',
  coolTitle: 'UCP 模型冷却中，此期间不会被选中',
  ucp: 'UCP',
  unreachable: 'UCP 未启动或不可达',
  unreachableWith: (why) => `UCP 未启动或不可达（${why}）`,
  notJson: '返回内容不是 JSON',
  headCooling: (n) => `${n} 个候选正在 UCP 冷却`,
  headRoutes: (n) => `${n} 条路由`,
  headCpaUnavailable: ' · CPA 冷却状态不可用',
  routeCooling: (n, total) => `${n}/${total} UCP 冷却`,
  routeOk: (n) => `${n} 个无 UCP 冷却`,
  cancel: '取消',
  save: '保存',
  saving: '保存中…',
  saved: '已保存',
  failed: '失败',
  failedWith: (why) => `失败：${why}`,
  edit: '编辑',
  editTitle: '编辑此路由的候选和思考强度',
  clearRoute: '清除本路由',
  clearRouteTitle: '只清此卡列出的候选在 UCP 的模型冷却与失败计数，不解除渠道暂停或锁定',
  notCleared: (n, names) => `未清除 ${n} 个候选：${names}`,
  savedLive: '已保存，UCP 已加载新版本（从下一个请求起生效）',
  savedGaveUp: '已写入 routes.yaml，UCP 尚未加载，请稍后刷新查看',
  savedWaiting: '已保存，等待 UCP 加载…',
  clear: '清除',
  clearTitle: '清除此模型在 UCP 的冷却与失败计数（不影响同渠道其他模型）',
  cpaCredentialCool: 'CPA 整凭据冷却',
  cpaCool: 'CPA 冷却',
  clearAll: BREAKER_STRINGS.clearAll,
  restart: '重启 UCP',
  restartAsk: '确定重启？进行中的请求将被中断',
  restarting: '重启中…',
  restarted: '已重启',
  clearing: '清理中…',
  candidatesChanged: '有候选已变更',
  cpaUnreachable: 'CPA 不可达',
  noRawConfig: '无原始配置',
});

export function createModelsPage(kit) {
  const { el, button, api, win } = kit;
  const S = MODELS_STRINGS;
  const root = el('div', 'cp-pane cp-models');
  const st = {
    groups: [],
    channelBreakers: {},
    cpaAvailable: undefined,
    routesObservedMs: 0,
    batchClearNotice: null,
    editing: null,
    draft: null,
    effRoute: null,
    swapIdx: null,
    index: createCatalogIndex(null),
    ctxOpen: null,
    ctxScope: {},
    ctxFiles: null,
    ctxSaved: null,
    ctxRouteSaved: null,
    cpa: null,
    cpaOpen: null,
    cpaSaved: null,
    routeSaved: null,
  };
  let shown = false;
  let disposed = false;
  let modelsCtl = null;
  let countdownTimer = null;
  let routePoll = null;
  let countdowns = [];
  let rowRefs = [];
  let cols = null;

  const isShown = () => shown && !disposed;
  const editor = createRouteEditor(kit, st, () => paint());
  const cards = createModelCards(kit, st, { repaint: () => paint(), load: () => load(), isShown });

  // One state renderer for first paint and countdown expiry so both paths look identical.
  function setState(s, ok) {
    const blocked = s.dataset.channelBlocked === '1';
    const cpaUnknown = s.dataset.cpaUnknown === '1';
    const onlyUcp = blocked || s.dataset.cpaReported === '1' || cpaUnknown || st.cpaAvailable === false;
    s.className = `st${ok ? (onlyUcp ? '' : ' ok') : ' cool'}`;
    if (ok) {
      s.textContent = onlyUcp ? S.noUcpCooldown : S.available;
      s.title = blocked ? S.channelBlockedTitle : cpaUnknown ? S.cpaUnknownTitle : S.okTitle;
    } else {
      s.textContent = S.ucpCooling;
      s.title = S.coolTitle;
    }
    s.closest?.('li')?.classList.toggle('cool', !ok);
  }

  function syncModelTimer() {
    const active = isShown() && !kit.pageHidden() && countdowns.length > 0;
    if (active) {
      if (countdownTimer === null) countdownTimer = kit.every(tick, COUNTDOWN_MS);
    } else if (countdownTimer !== null) {
      kit.cancelEvery(countdownTimer);
      countdownTimer = null;
    }
  }

  function tick() {
    const now = Date.now();
    countdowns = countdowns.filter((c) => {
      const left = Math.ceil((Number(c.node.dataset.until) - now) / 1000);
      if (c.kind === 'channel') {
        // A countdown reaching zero does not verify the gateway has released the channel.
        c.node.textContent = breakerPresentation(c.channel, c.breaker, left > 0 ? left : null).chip;
        if (left <= 0) c.node.removeAttribute('data-until');
        return left > 0;
      }
      if (left > 0) {
        c.node.textContent = `${c.node.dataset.label || S.ucp} ${formatCountdown(left)}`;
        return true;
      }
      if (c.kind === 'cpa') {
        c.node.remove();
        c.row.cpaChips -= 1;
        if (c.row.cpaChips <= 0) {
          delete c.row.status.dataset.cpaReported;
          if (!c.row.ucpCooling) setState(c.row.status, true);
        }
        return false;
      }
      c.node.remove();
      c.row.ucpCooling = false;
      setState(c.row.status, true);
      return false;
    });
    syncModelTimer();
  }

  function row(m, route, cpaSet) {
    const li = el('li');
    const key = `${route}\u0000${m.model}`;
    li.dataset.model = m.model;
    if (m.ctx && m.ctx.upstream) li.dataset.upstream = m.ctx.upstream;

    const top = el('div', 'r1');
    // The order is the attempt order.
    top.appendChild(el('span', 'ord', m.order != null ? String(m.order) : '·'));
    const nm = el('span', 'nm', m.model);
    nm.title = m.model;
    if (m.ctx && cpaSet.has(m.ctx.upstream)) cards.applyOvrBadge(nm, m.model, true);
    top.appendChild(nm);
    const status = el('span');
    if (m.channel_blocked) status.dataset.channelBlocked = '1';
    if (m.cpa_unknown) status.dataset.cpaUnknown = '1';
    top.appendChild(status);

    const bot = el('div', 'r2');
    const meta = el('div', 'r2-meta');
    meta.appendChild(cards.ctxChip(m, key, route));
    const summary = effortSummary(m.efforts);
    if (summary) {
      const et = el('span', 'eff-ro', summary);
      et.title = Object.keys(m.efforts).map((k) => `${k} → ${m.efforts[k]}`).join('\n');
      meta.appendChild(et);
    }
    const ref = { li, status, cpaChips: 0, ucpCooling: false };
    if (m.cooldown > 0) {
      const chip = el('span', 'cooldown-chip ucp-cool', `${S.ucp} ${formatCountdown(m.cooldown)}`);
      chip.title = S.coolTitle;
      chip.dataset.until = String(Date.now() + m.cooldown * 1000);
      chip.dataset.label = S.ucp;
      countdowns.push({ node: chip, kind: 'ucp', row: ref });
      ref.ucpCooling = true;
      meta.appendChild(chip);
    }
    if (m.channel_blocked) {
      const breaker = st.channelBreakers[m.channel];
      const until = breaker?.latched !== true && Number.isFinite(breaker?.remaining_seconds)
        ? st.routesObservedMs + breaker.remaining_seconds * 1000 : null;
      const left = until === null ? null : Math.ceil((until - Date.now()) / 1000);
      const view = breakerPresentation(m.channel, breaker, left !== null && left > 0 ? left : null);
      const chip = el('span', 'cooldown-chip channel-blocked', view.chip);
      chip.title = view.title;
      if (left > 0) {
        chip.dataset.until = String(until);
        countdowns.push({ node: chip, kind: 'channel', channel: m.channel, breaker });
      }
      meta.appendChild(chip);
    }
    appendCpaCooldownChips(m, meta, ref);
    if (ref.cpaChips > 0) status.dataset.cpaReported = '1';
    // Every candidate gets a clear button, pinned on the far right after all cooldown chips.
    const clr = button(S.clear, 'btn-clr', S.clearTitle, () => clear('model', m.model, clr));
    bot.append(meta, clr);

    li.append(top, bot);
    setState(status, !ref.ucpCooling);
    if (st.ctxOpen === key && m.ctx) li.appendChild(cards.ctxDetail(m, key, route));
    rowRefs.push({ li, nm, model: m.model, upstream: li.dataset.upstream });
    return li;
  }

  function appendCpaCooldownChips(m, host, ref) {
    for (const state of m.cpa || []) {
      const until = state.remaining_seconds == null ? null : st.routesObservedMs + state.remaining_seconds * 1000;
      const left = until === null ? null : Math.ceil((until - Date.now()) / 1000);
      if (left !== null && left <= 0) continue;
      const text = state.scope === 'credential' ? S.cpaCredentialCool : S.cpaCool;
      const chip = el('span', 'cooldown-chip cpa-cool', left === null ? text : `${text} ${formatCountdown(left)}`);
      chip.title = [state.label, state.model_key, state.reason].filter(Boolean).join(' · ');
      if (until !== null) {
        chip.dataset.until = String(until);
        chip.dataset.label = text;
        countdowns.push({ node: chip, kind: 'cpa', row: ref });
      }
      ref.cpaChips += 1;
      host.appendChild(chip);
    }
  }

  // Longest-processing-time packing plus neighbour swaps balances measured card heights over columns.
  function balanceCols(box, container) {
    const list = Array.from(container.children);
    if (!list.length) return;
    const availW = (box.clientWidth || win?.innerWidth || 1400) - 20;
    const ncols = st.editing ? 1
      : Math.max(1, Math.min(5, list.length, Math.floor((availW + CARD_GAP) / (CARD_MIN_WIDTH + CARD_GAP))));
    container.style.setProperty('--rcols', String(ncols));
    if (ncols <= 1) return;
    const colEls = Array.from({ length: ncols }, () => ({ d: el('div', 'rcol'), items: [], h: 0 }));
    container.textContent = '';
    colEls.forEach((c) => container.appendChild(c.d));
    list.forEach((c) => colEls[0].d.appendChild(c));
    const items = list.map((c) => ({ el: c, h: c.getBoundingClientRect?.().height || 120 }));
    colEls[0].d.textContent = '';
    const gap = 5;
    items.sort((a, b) => b.h - a.h).forEach((it) => {
      let best = colEls[0];
      for (let i = 1; i < ncols; i++) if (colEls[i].h < best.h) best = colEls[i];
      best.h += (best.items.length ? gap : 0) + it.h;
      best.items.push(it);
    });
    const colH = (arr) => arr.reduce((s, x) => s + x.h, 0) + gap * Math.max(0, arr.length - 1);
    for (let step = 0; step < 8; step++) {
      let improved = false;
      let hi = 0;
      for (let i = 1; i < ncols; i++) if (colH(colEls[i].items) > colH(colEls[hi].items)) hi = i;
      const mh = colH(colEls[hi].items);
      for (let ia = 0; ia < colEls[hi].items.length && !improved; ia++) {
        const a = colEls[hi].items[ia];
        for (let j = 0; j < ncols && !improved; j++) {
          if (j === hi) continue;
          const nhi = colEls[hi].items.filter((_, k) => k !== ia);
          const nj = colEls[j].items.concat([a]);
          if (Math.max(colH(nhi), colH(nj)) < mh - 1) {
            colEls[hi].items = nhi;
            colEls[j].items = nj;
            improved = true;
            break;
          }
          for (let ib = 0; ib < colEls[j].items.length; ib++) {
            const nhi2 = colEls[hi].items.slice();
            nhi2[ia] = colEls[j].items[ib];
            const nj2 = colEls[j].items.slice();
            nj2[ib] = a;
            if (Math.max(colH(nhi2), colH(nj2)) < mh - 1) {
              colEls[hi].items = nhi2;
              colEls[j].items = nj2;
              improved = true;
              break;
            }
          }
        }
      }
      if (!improved) break;
    }
    colEls.forEach((col) => col.items.forEach((it) => col.d.appendChild(it.el)));
  }

  function routeCard(g, cpaSet) {
    const isEditing = st.editing === g.route;
    const sec = el('section', isEditing ? 'svc-rt editing-card' : 'svc-rt');
    sec.dataset.route = g.route;
    const h = el('div', 'rt-hd');
    h.appendChild(el('span', 'rt-nm', g.route));
    // Both states speak: silence would be indistinguishable from "not rendered yet".
    const models = Array.isArray(g.models) ? g.models : [];
    const c = el('span');
    if (g.cooling) {
      c.className = 'rt-cool';
      c.textContent = S.routeCooling(g.cooling, models.length);
    } else {
      const blocked = models.filter((m) => m.channel_blocked)
        .map((m) => breakerPresentation(m.channel, st.channelBreakers[m.channel]));
      c.className = 'rt-ok';
      c.textContent = (blocked.find((state) => state.latched) || blocked[0])?.summary ?? S.routeOk(models.length);
    }
    h.appendChild(c);
    if (isEditing) {
      h.appendChild(button(S.cancel, '', '', () => {
        resetEdit();
        paint();
      }));
      const save = button(S.save, 'warn', '', () => saveRoute(g.route, save));
      h.appendChild(save);
    } else {
      const eb = button(S.edit, '', S.editTitle, () => startEdit(g.route, eb));
      const cb = button(S.clearRoute, '', S.clearRouteTitle, () => clearMany(models.map((m) => m.model), g.route, cb));
      h.append(eb, cb);
    }
    sec.appendChild(h);
    if (st.batchClearNotice?.route === g.route) sec.appendChild(el('div', 'rt-clear-notice', st.batchClearNotice.text));
    const saved = st.routeSaved;
    if (saved && saved.route === g.route && !isEditing) {
      sec.appendChild(el('div', `rt-saved${saved.live ? '' : ' warn'}`,
        saved.live ? S.savedLive : saved.gaveUp ? S.savedGaveUp : S.savedWaiting));
    }
    if (isEditing && st.swapIdx !== null) {
      editor.swapPicker(sec, st.swapIdx);
      return sec;
    }
    if (isEditing && st.effRoute === g.route) {
      editor.effMatrix(sec, g.route);
      return sec;
    }
    const ul = el('ul');
    if (isEditing) st.draft.forEach((cand, i) => ul.appendChild(editor.editRow(cand, i)));
    else g.models.forEach((m) => ul.appendChild(row(m, g.route, cpaSet)));
    sec.appendChild(ul);
    if (isEditing) editor.addPicker(sec);
    return sec;
  }

  function paint() {
    if (disposed) return;
    root.textContent = '';
    countdowns = [];
    rowRefs = [];
    const cooling = st.groups.reduce((n, g) => n + (g.cooling || 0), 0);
    const head = el('div', 'svc-hd', cooling ? S.headCooling(cooling) : S.headRoutes(st.groups.length));
    if (st.cpaAvailable === false) head.textContent += S.headCpaUnavailable;
    root.appendChild(head);
    // Cards go into an inner multi-column box: a row grid would leave gaps under short cards.
    cols = el('div', st.editing ? 'rcols editing-mode' : 'rcols');
    root.appendChild(cols);
    const cpaSet = cards.cpaNames();
    st.groups.forEach((g) => {
      if (st.editing && st.editing !== g.route) return;
      cols.appendChild(routeCard(g, cpaSet));
    });
    if (st.cpa && !st.editing) cols.appendChild(cards.cpaCard());
    balanceCols(root, cols);

    const foot = el('div', 'svc-ft');
    Object.entries(st.channelBreakers).forEach(([channel, status]) => {
      const view = breakerPresentation(channel, status);
      const btn = button(view.release, 'btn-channel-clear', view.title);
      btn.addEventListener('click', async () => {
        if (await kit.askInline(btn, view.confirm) && btn.isConnected !== false) {
          await clear('channel', channel, btn);
        }
      });
      foot.appendChild(btn);
    });
    const ca = button(S.clearAll, '', '', () => clear('all', null, ca));
    foot.appendChild(ca);
    // The red button already says "dangerous"; it still asks once more.
    const rb = button(S.restart, 'warn', '', () => restart(rb));
    foot.appendChild(rb);
    root.appendChild(foot);
    syncModelTimer();
  }

  // CPA override data arrived after the routes paint: patch badges and the card in place.
  function patchCpaInPlace() {
    if (st.editing) return;
    if (!cols || cols.parentNode !== root) {
      paint();
      return;
    }
    const names = cards.cpaNames();
    rowRefs.forEach((r) => cards.applyOvrBadge(r.nm, r.model || '', names.has(r.upstream)));
    const cur = findCpaCard();
    if (!st.cpa) {
      cur?.remove();
      return;
    }
    const next = cards.cpaCard();
    if (cur) {
      cur.replaceWith(next);
      return;
    }
    const rcols = Array.from(cols.children).filter((c) => c.classList?.contains('rcol'));
    if (rcols.length) {
      let best = rcols[0];
      let bestH = best.getBoundingClientRect?.().height ?? 0;
      for (let i = 1; i < rcols.length; i++) {
        const h = rcols[i].getBoundingClientRect?.().height ?? 0;
        if (h < bestH) {
          best = rcols[i];
          bestH = h;
        }
      }
      best.appendChild(next);
    } else {
      cols.appendChild(next);
    }
  }

  function findCpaCard() {
    const stack = cols ? [...cols.children] : [];
    while (stack.length) {
      const node = stack.shift();
      if (node.classList?.contains('cpa-card')) return node;
      if (node.classList?.contains('rcol')) stack.push(...node.children);
    }
    return null;
  }

  function fail(message) {
    kit.failIn(root, message);
    countdowns = [];
    syncModelTimer();
  }

  async function load() {
    if (disposed) return;
    modelsCtl?.abort();
    const ctl = new AbortController();
    modelsCtl = ctl;
    // CPA overrides are independent of UCP: fetched in parallel; a failure only hides that card.
    const cpaP = api.getJson('/api/cpa/overrides', { signal: ctl.signal })
      .then((r) => (r.ok && r.data && typeof r.data === 'object' ? r.data : null), () => null);
    const res = await api.getJson('/api/ucp/routes', { signal: ctl.signal });
    if (ctl.signal.aborted || modelsCtl !== ctl) return;
    if (kit.isAuth(res)) return;
    if (!res.ok) {
      const why = res.kind === 'network' ? '' : kit.replyText(res);
      fail(why ? S.unreachableWith(why) : S.unreachable);
      return;
    }
    const d = res.data;
    if (!d || typeof d !== 'object') {
      fail(S.notJson);
      return;
    }
    st.groups = Array.isArray(d.routes) ? d.routes : [];
    st.channelBreakers = d.channel_breakers && typeof d.channel_breakers === 'object' ? d.channel_breakers : {};
    st.cpaAvailable = d.cpa_available;
    st.routesObservedMs = Date.now();
    st.ctxFiles = d.context_files || null;
    // Routes paint first; the CPA card is patched in when it arrives (no second full reflow).
    paint();
    const got = await cpaP;
    if (ctl.signal.aborted || modelsCtl !== ctl) return;
    if (JSON.stringify(got) !== JSON.stringify(st.cpa)) {
      st.cpa = got;
      patchCpaInPlace();
    }
  }

  // The catalog is fetched only when editing starts; viewing cooldowns never asks CPA for it.
  async function startEdit(route, btn) {
    const old = btn.textContent;
    btn.disabled = true;
    btn.textContent = '…';
    const res = await api.getJson('/api/ucp/catalog', { timeoutMs: CATALOG_TIMEOUT_MS });
    btn.disabled = false;
    if (disposed) return;
    if (kit.isAuth(res)) {
      btn.textContent = old;
      return;
    }
    if (!res.ok || !res.data || typeof res.data !== 'object') {
      // Without the catalog nothing can be validated or added: stay read-only.
      kit.flash(btn, res.kind === 'network' || res.ok ? S.failed : S.cpaUnreachable, 2200, { restore: old });
      return;
    }
    btn.textContent = old;
    st.index = createCatalogIndex(res.data);
    // The draft starts from the raw route text, not the lossy safe names of /api/ucp/routes.
    let raw = st.index.rawRoutes[route];
    const saved = st.routeSaved;
    if (saved && saved.route === route && !sameSavedRoute(raw, saved.models)) {
      // UCP has not loaded the last save yet: edit what was saved, or the next save would revert it.
      raw = saved.models.map((m) => ({ ...m, efforts: parseEffortTable(m.efforts) }));
    }
    if (!raw) {
      btn.textContent = S.noRawConfig;
      return;
    }
    st.draft = raw.map((c) => {
      const base = splitCandidate(c.upstream).base;
      const cm = st.index.model(base);
      const item = {
        upstream: c.upstream,
        provider: c.provider,
        image: c.image === null || c.image === undefined ? ((cm || {}).image || false) : Boolean(c.image),
        // The draft is the only source of the save; key order is kept for a byte-stable round trip.
        efforts: c.efforts && typeof c.efforts === 'object' ? { ...c.efforts } : null,
      };
      if (Number.isInteger(c.input_budget) && c.input_budget > 0) item.input_budget = c.input_budget;
      return item;
    });
    st.editing = route;
    paint();
  }

  function stopRouteFollow() {
    kit.cancel(routePoll);
    routePoll = null;
  }

  // Follow a save briefly until UCP reports the saved text (at most ~15 s, no standing poll).
  function routeFollow() {
    stopRouteFollow();
    let n = 0;
    const step = async () => {
      routePoll = null;
      const saved = st.routeSaved;
      if (!saved || saved.live) return;
      if (++n > ROUTE_FOLLOW_MAX || !isShown()) {
        saved.gaveUp = true;
        if (!disposed) paint();
        return;
      }
      const res = await api.getJson('/api/ucp/catalog', { timeoutMs: CATALOG_TIMEOUT_MS });
      if (disposed) return;
      if (res.ok && st.routeSaved === saved) {
        const raw = (res.data?.raw_routes || {})[saved.route];
        if (sameSavedRoute(raw, saved.models)) {
          saved.live = true;
          await load();
          return;
        }
      }
      routePoll = kit.later(step, ROUTE_FOLLOW_EVERY_MS);
    };
    routePoll = kit.later(step, ROUTE_FOLLOW_FIRST_MS);
  }

  async function saveRoute(route, btn) {
    // Effort tables leave as single-line flow mappings; the draft keeps objects for cell edits.
    const models = st.draft.map((c) => ({ ...c, efforts: formatEffortTable(c.efforts) }));
    // On rejection the draft stays in place and the button shows the server's reason.
    const data = await kit.postAction('/api/ucp/routes/save', { route, models }, btn, { busy: S.saving });
    if (!data || disposed) return;
    resetEdit();
    btn.textContent = S.saved;
    st.routeSaved = { route, models, live: false };
    routeFollow();
    kit.later(() => { void load(); }, RELOAD_AFTER_SAVE_MS);
  }

  async function postCooldown(body, btn, onResult) {
    const old = btn.textContent;
    btn.disabled = true;
    btn.textContent = S.clearing;
    try {
      const res = await api.postJson('/api/ucp/clear', body);
      if (kit.isAuth(res)) {
        btn.textContent = old;
        return;
      }
      const d = res.data && typeof res.data === 'object' ? res.data : {};
      if (!res.ok || !d.ok) {
        const why = res.kind === 'network' ? '' : kit.replyText(res);
        btn.textContent = Array.isArray(d.unknown) ? S.candidatesChanged : (why ? S.failedWith(why).slice(0, 40) : S.failed);
        btn.title = why;
        return;
      }
      onResult?.(d);
      btn.textContent = old;
      if (isShown()) await load();
    } finally {
      btn.disabled = false;
    }
  }

  function clear(scope, name, btn) {
    return postCooldown(name ? { scope, name } : { scope }, btn);
  }

  // Exactly the candidates on the card, in one batch: not the route scope that spreads to fallbacks.
  function clearMany(names, route, btn) {
    const unique = [...new Set(names)];
    return postCooldown({ scope: 'models', names: unique }, btn, (result) => {
      const cleared = new Set(result.cleared);
      const missing = unique.filter((n) => !cleared.has(n));
      st.batchClearNotice = missing.length ? { route, text: S.notCleared(missing.length, missing.join(', ')) } : null;
    });
  }

  async function restart(btn) {
    if (!await kit.askInline(btn, S.restartAsk)) return;
    const old = btn.textContent;
    btn.disabled = true;
    btn.textContent = S.restarting;
    const res = await api.postJson('/api/svc/restart', { svc: 'ucp' }, { timeoutMs: RESTART_TIMEOUT_MS });
    if (disposed) return;
    if (kit.isAuth(res)) {
      btn.disabled = false;
      btn.textContent = old;
      return;
    }
    const why = res.ok ? '' : kit.replyText(res);
    btn.textContent = res.ok ? S.restarted : (why ? S.failedWith(why).slice(0, 40) : S.failed);
    btn.title = res.ok ? String(res.data?.detail || '') : why;
    btn.disabled = false;
    kit.later(() => {
      btn.textContent = old;
      void load();
    }, RESTART_SETTLE_MS);
  }

  function resetEdit() {
    st.editing = null;
    st.draft = null;
    st.effRoute = null;
    st.swapIdx = null;
  }

  function stop() {
    if (countdownTimer !== null) kit.cancelEvery(countdownTimer);
    countdownTimer = null;
    cards.stopFollow();
    stopRouteFollow();
    modelsCtl?.abort();
    modelsCtl = null;
  }

  return {
    root,
    open() {
      shown = true;
      resetEdit();
      void load();
    },
    close() {
      shown = false;
      stop();
    },
    refresh() {
      void load();
    },
    onVisibility(visible) {
      if (!visible) {
        if (countdownTimer !== null) kit.cancelEvery(countdownTimer);
        countdownTimer = null;
        return;
      }
      syncModelTimer();
    },
    dispose() {
      shown = false;
      stop();
      disposed = true;
      root.remove?.();
    },
    get state() { return st; },
  };
}

