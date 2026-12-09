// VPN tunnel cards, the Colab compute card and its per-slot CCU trend chart for the Hosts page.
// Both cards ride the host sampling round: hosts.js feeds every round's auxiliary replies into
// acceptSample() and places render() output between the header and the host cards. Card
// primitives (metric rows, uptime text, state lookup) and page hooks (repaint, invalidate) are
// injected by hosts.js, so this module imports nothing and owns only VPN/Colab state.

/** Generous client timeout for host-page requests: the backend runs ssh, docker and Colab CLIs. */
export const SLOW_REQUEST_MS = 120000;

/** Chart colours shared by the host sparklines and the CCU trend chart. */
export const CHART_PALETTE = Object.freeze({
  line: 'var(--cp-ok, #69c78a)',
  area: 'var(--cp-ok-bg, #244031)',
  cross: 'var(--cp-chart-cross, #a6a6a6)',
  dot: 'var(--cp-half, #e0b252)',
});

const FAIL_SHOW_MS = 2500;
const RANGES = Object.freeze(['24h', '7d', '30d']);
const TREND_W = 280;
const TREND_H = 56;

const STRINGS = Object.freeze({
  dash: '—',
  failed: '失败',
  vpnName: (name) => `VPN · ${name}`,
  vpnState: Object.freeze({
    up: '已连接',
    expired: '已过期',
    dialing: '拨号中',
    unhealthy: '隧道异常',
    down: '已断开',
    docker_unavailable: '引擎未启动',
  }),
  vpnForce: '强制重新登录',
  vpnCancelRedial: '取消并重拨',
  vpnRedial: '重新拨号',
  vpnAskForce: '确定强制重新登录？将先断开隧道（进行中的连接将被中断）',
  vpnAskCancel: '取消本次拨号并重新发起？',
  vpnAskRedial: '重新拨号？',
  vpnStarting: '发起中…',
  vpnBusy: '正在拨号',
  vpnAuth: '认证',
  vpnExpires: (when, connected) => `到期 ${when}，已连接 ${connected}`,
  vpnNoExpiry: '到期时间未知（拨号日志中没有认证期限记录）',
  vpnDialingNow: '正在拨号…',
  vpnDialingFor: (span) => `拨号已进行 ${span}`,
  vpnEngineDown: '容器引擎不可达',
  vpnIdle: '隧道未连接（按需拨号）',
  vpnLeftExpired: (span) => `已过期 ${span}`,
  vpnLeftMinutes: (m) => `${m}分钟`,
  vpnLeftHours: (h, m) => `${h}小时${m}分`,
  colabName: 'Colab 算力',
  colabState: Object.freeze({
    running: '运行中',
    idle: '空闲',
    error: '异常',
    timeout: '超时',
    missing: '未安装',
    partial: '部分异常',
    unconfigured: '未配置',
  }),
  rate: (value) => `${value}/h`,
  ccu: (value) => `${value} CCU`,
  totalBalance: (text) => `总余额 ${text}`,
  balanceIncomplete: '—（账号数据不完整）',
  balance: (text) => `余额 ${text}`,
  hoursLeft: (h) => ` · 约可运行 ${h} 小时`,
  accountRow: (slot, balance, rate, state) => `slot ${slot} · ${balance} · ${rate} · ${state}`,
  accountError: (slot, detail) => `slot ${slot}: ${detail}`,
  slotPrefix: (slot) => `slot ${slot} · `,
  unnamed: '[未命名] ',
  named: (name) => `[${name}] `,
  unknownHardware: '?',
  highRam: ' · High-RAM',
  release: '释放',
  colabAskStop: (tag) => `确定释放实例 ${tag}？内存状态将被销毁`,
  colabStopping: '释放中…',
  colabBusy: '正在释放',
  noRuntimesIdle: '无运行实例（不计费）',
  noRuntimesListed: '暂无可列出的实例',
  activeRuntimes: (n) => `活跃实例 ${n} 个`,
  trendLabel: (slot) => `slot ${slot} · CCU 历史`,
  spent: (h1, h24, d7) => `已用 1h ${h1} · 24h ${h24} · 7d ${d7}`,
  spent30d: (value) => `30天累计消耗 ${value} CCU`,
  collecting: '采样点累积中…',
  noHistory: '暂无历史点',
  capDefault: (when, first, last) => `${when} ${first} → ${last} CCU`,
  capHover: (when, value) => `${when} · ${value} CCU`,
  capRate: (rate) => ` (${rate}/h)`,
});

const VPN_CLASS = Object.freeze({
  up: 'ok', expired: 'half', dialing: 'wait', unhealthy: 'half', down: 'cool', docker_unavailable: 'cool',
});
const COLAB_CLASS = Object.freeze({
  running: 'ok', idle: 'wait', error: 'half', timeout: 'cool', missing: 'cool', partial: 'half', unconfigured: 'cool',
});

const num = (v) => typeof v === 'number';
const fixed = (v, digits) => (num(v) ? v.toFixed(digits) : STRINGS.dash);
const isObject = (v) => Boolean(v) && typeof v === 'object';

/**
 * VPN and Colab cards for the Hosts page.
 * host: { metric, updateMetric, formatUptime, stateMeta, repaint, invalidate } from hosts.js.
 */
export function createCloudCards(kit, host) {
  const { metric, updateMetric, formatUptime, stateMeta } = host;
  let vpnTunnels = null; // /api/vpnbox/status tunnels; null until a round brought them
  let colabStatus = null; // /api/colab/status snapshot; null until a round brought it
  let colabRange = '24h';
  let rangeCtl = null; // AbortController of the trend range switch
  const vpnRefs = new WeakMap();
  const colabRefs = new WeakMap();
  const trendRefs = new WeakMap();

  // POST behind a confirmed card button. The button stays disabled with a busy label; a failure
  // shows a short label (the server's reason in the title) for FAIL_SHOW_MS, then the button
  // returns to its live label and the page repaints from the latest round.
  async function cardAction(btn, { path, body, busy, busyCodes, busyLabel, onReply, liveLabel }) {
    btn.disabled = true;
    btn.textContent = busy;
    const res = await kit.api.postJson(path, body, { timeoutMs: SLOW_REQUEST_MS });
    if (kit.isAuth(res)) return;
    const data = isObject(res.data) ? res.data : {};
    onReply(res.ok, data);
    const restore = () => {
      btn.disabled = false;
      btn.title = '';
      btn.textContent = liveLabel();
      host.repaint();
    };
    if (res.ok) {
      restore();
      return;
    }
    btn.textContent = busyCodes.includes(data.error) ? busyLabel : STRINGS.failed;
    btn.title = kit.replyText(res, '');
    kit.later(restore, FAIL_SHOW_MS);
  }

  // ── VPN ────────────────────────────────────────────────────────────────────────────────
  const isUp = (t) => t.state === 'up' || t.state === 'unhealthy';
  const vpnMeta = (t) => {
    const expired = t.state === 'up' && num(t.remaining_s) && t.remaining_s < 0;
    return stateMeta(VPN_CLASS, STRINGS.vpnState, expired ? 'expired' : t.state);
  };
  const vpnButtonText = (t) => {
    if (isUp(t)) return STRINGS.vpnForce;
    return t.state === 'dialing' ? STRINGS.vpnCancelRedial : STRINGS.vpnRedial;
  };
  const vpnDownText = (t) => (t.state === 'docker_unavailable' ? STRINGS.vpnEngineDown : STRINGS.vpnIdle);

  function formatVpnLeft(s) {
    if (s < 0) return STRINGS.vpnLeftExpired(formatUptime(-s));
    if (s < 3600) return STRINGS.vpnLeftMinutes(Math.floor(s / 60));
    return STRINGS.vpnLeftHours(Math.floor(s / 3600), Math.floor((s % 3600) / 60));
  }

  function vpnExpiryText(t, now) {
    const when = new Date(t.expire_at * 1000).toLocaleString([], {
      month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit',
    });
    return STRINGS.vpnExpires(when, formatUptime(now - t.started_at));
  }

  function vpnShapeSig(t) {
    const up = isUp(t);
    if (up && num(t.expire_at) && num(t.started_at)) return 'up-timed';
    if (up) return 'up-notime';
    if (t.state === 'dialing') return `dialing:${num(t.started_at) ? 1 : 0}`;
    return `down:${t.detail ? 1 : 0}`;
  }

  // Dialing stays clickable: a stale push can lock a dial for minutes, which is exactly when a
  // fresh attempt is wanted. The server cancels the in-flight dial through the control port.
  async function vpnRelogin(btn, ref) {
    const t = ref.t;
    let msg = STRINGS.vpnAskRedial;
    if (isUp(t)) msg = STRINGS.vpnAskForce;
    else if (t.state === 'dialing') msg = STRINGS.vpnAskCancel;
    if (!(await kit.askInline(btn, msg))) return;
    await cardAction(btn, {
      path: '/api/vpnbox/relogin',
      body: { name: t.name },
      busy: STRINGS.vpnStarting,
      busyCodes: ['dialing', 'busy'],
      busyLabel: STRINGS.vpnBusy,
      // Optimistic "dialing" for instant feedback; the next sampling round brings the real state.
      onReply: (ok) => { if (ok) ref.t.state = 'dialing'; },
      liveLabel: () => vpnButtonText(ref.t),
    });
  }

  function vpnCard(t) {
    const sec = kit.el('section', 'svc-rt hcard');
    sec.dataset.vpn = '1';
    const hd = kit.el('div', 'rt-hd');
    const nm = kit.el('span', 'rt-nm', STRINGS.vpnName(t.name));
    nm.title = `vpnbox-${t.name}`;
    const meta = vpnMeta(t);
    const st = kit.el('span', `st ${meta.cls}`, meta.t);
    if (t.detail) st.title = t.detail;
    const ref = { shape: vpnShapeSig(t), t, st, btn: null, authMetric: null, l1: null, l2: null, failEl: null };
    ref.btn = kit.button(vpnButtonText(t), '', '', () => vpnRelogin(ref.btn, ref));
    hd.append(nm, st, ref.btn);
    sec.appendChild(hd);

    const body = kit.el('div', 'hbody');
    const now = Date.now() / 1000;
    if (ref.shape === 'up-timed') {
      // The bar spans this authentication window (both ends measured), so it reddens near expiry.
      ref.authMetric = metric(STRINGS.vpnAuth, formatVpnLeft(t.remaining_s),
        now - t.started_at, t.expire_at - t.started_at);
      ref.l1 = kit.el('div', 'hload', vpnExpiryText(t, now));
      body.append(ref.authMetric, ref.l1);
    } else if (ref.shape === 'up-notime') {
      ref.l1 = kit.el('div', 'hload', STRINGS.vpnNoExpiry);
      body.append(ref.l1);
    } else if (t.state === 'dialing') {
      // detail is the daemon's own log line; how long this dial has run tells a stale push apart.
      ref.l1 = kit.el('div', 'hload', t.detail || STRINGS.vpnDialingNow);
      body.append(ref.l1);
      if (num(t.started_at)) {
        ref.l2 = kit.el('div', 'hload', STRINGS.vpnDialingFor(formatUptime(now - t.started_at)));
        body.append(ref.l2);
      }
    } else {
      ref.l1 = kit.el('div', 'hload', vpnDownText(t));
      body.append(ref.l1);
      if (t.detail) {
        ref.failEl = kit.el('div', 'hfail', t.detail);
        body.append(ref.failEl);
      }
    }
    sec.appendChild(body);
    vpnRefs.set(sec, ref);
    return sec;
  }

  function updateVpnCard(sec, t) {
    const ref = vpnRefs.get(sec);
    if (!ref || ref.shape !== vpnShapeSig(t)) return vpnCard(t);
    ref.t = t;
    const meta = vpnMeta(t);
    ref.st.className = `st ${meta.cls}`;
    ref.st.textContent = meta.t;
    ref.st.title = t.detail || '';
    if (!ref.btn.disabled) ref.btn.textContent = vpnButtonText(t);
    const now = Date.now() / 1000;
    if (ref.shape === 'up-timed') {
      updateMetric(ref.authMetric, formatVpnLeft(t.remaining_s), now - t.started_at, t.expire_at - t.started_at);
      ref.l1.textContent = vpnExpiryText(t, now);
    } else if (ref.shape.startsWith('dialing:')) {
      ref.l1.textContent = t.detail || STRINGS.vpnDialingNow;
      if (ref.l2) ref.l2.textContent = STRINGS.vpnDialingFor(formatUptime(now - t.started_at));
    } else if (ref.shape.startsWith('down:')) {
      ref.l1.textContent = vpnDownText(t);
      if (ref.failEl) ref.failEl.textContent = t.detail || '';
    }
    return sec;
  }

  // ── Colab ──────────────────────────────────────────────────────────────────────────────
  const colabMeta = (state) => stateMeta(COLAB_CLASS, STRINGS.colabState, state);
  const ccuText = (v) => (num(v) ? STRINGS.ccu(v.toFixed(2)) : STRINGS.dash);
  const sessionText = (s) => (s.orphan ? STRINGS.unnamed : STRINGS.named(s.name))
    + (s.hardware || STRINGS.unknownHardware) + (s.shape === 'High-RAM' ? STRINGS.highRam : '');
  const accountText = (a) => STRINGS.accountRow(a.slot, ccuText(a.balance),
    num(a.rate_hr) ? STRINGS.rate(a.rate_hr.toFixed(2)) : STRINGS.rate(STRINGS.dash), colabMeta(a.state).t);
  const totalBalanceText = (c) => STRINGS.totalBalance(num(c.balance) ? STRINGS.ccu(c.balance.toFixed(2))
    : STRINGS.balanceIncomplete);
  const multiEmptyText = (c) => (c.state === 'idle' ? STRINGS.noRuntimesIdle : STRINGS.noRuntimesListed);
  const singleEmptyText = (c) => (c.state === 'running'
    ? STRINGS.activeRuntimes(c.assignments_count || 1) : STRINGS.noRuntimesIdle);
  const trendKind = (tr) => {
    if (!isObject(tr)) return 'N';
    return Array.isArray(tr.points) && tr.points.length >= 2 ? 'C' : 'E';
  };

  function singleBalanceText(c) {
    let text = STRINGS.balance(ccuText(c.balance));
    if (num(c.rate_hr) && c.rate_hr > 0 && num(c.balance) && c.balance > 0) {
      text += STRINGS.hoursLeft((c.balance / c.rate_hr).toFixed(1));
    }
    return text;
  }

  async function colabStop(btn, s) {
    const hasSlot = num(s.slot);
    const nameTag = s.orphan ? String(s.endpoint || '').slice(0, 16) : s.name;
    const tag = hasSlot ? `slot ${s.slot} / ${nameTag}` : nameTag;
    if (!(await kit.askInline(btn, STRINGS.colabAskStop(tag)))) {
      host.repaint();
      return;
    }
    host.invalidate(); // drop sampling rounds started before the release: their snapshot is stale
    let body;
    if (s.orphan) body = hasSlot ? { slot: s.slot, endpoint: s.endpoint } : { endpoint: s.endpoint };
    else body = hasSlot ? { slot: s.slot, session: s.name } : { session: s.name };
    await cardAction(btn, {
      path: '/api/colab/stop',
      body,
      busy: STRINGS.colabStopping,
      busyCodes: ['busy'],
      busyLabel: STRINGS.colabBusy,
      onReply: (_ok, data) => { if (data.colab) colabStatus = data.colab; },
      liveLabel: () => STRINGS.release,
    });
  }

  function sessionRow(s, withSlot) {
    const row = kit.el('div', 'cinst');
    if (withSlot) row.dataset.slot = s.slot;
    const info = kit.el('span', 'cinm', (withSlot ? STRINGS.slotPrefix(s.slot) : '') + sessionText(s));
    info.title = s.endpoint || '';
    const btn = kit.button(STRINGS.release, '', '', () => colabStop(btn, s));
    row.append(info, btn);
    return row;
  }

  function colabShapeSig(c) {
    const accounts = Array.isArray(c.accounts) ? c.accounts : [];
    const sessSig = (c.sessions || []).map((s) => `${s.slot ?? ''}:${s.orphan ? 1 : 0}:${s.name || ''}:`
      + `${s.endpoint || ''}:${s.hardware || ''}:${s.shape || ''}`).join(',');
    if (accounts.length) {
      const aSig = accounts.map((a) => `${a.slot}:${a.detail ? 1 : 0}:${trendKind(a.trend)}`).join(',');
      return `multi|${aSig}|${sessSig}`;
    }
    if (c.state === 'running' || c.state === 'idle') return `single|${sessSig}|${trendKind(c.trend)}`;
    return 'fail';
  }

  function colabCard(c) {
    const sec = kit.el('section', 'svc-rt hcard');
    sec.dataset.colab = '1';
    const hd = kit.el('div', 'rt-hd');
    const nm = kit.el('span', 'rt-nm', STRINGS.colabName);
    nm.title = 'colab-account';
    const meta = colabMeta(c.state);
    const st = kit.el('span', `st ${meta.cls}`, meta.t);
    if (c.detail) st.title = c.detail;
    const ms = kit.el('span', 'hms', num(c.rate_hr) ? STRINGS.rate(c.rate_hr.toFixed(2)) : '');
    hd.append(nm, st, ms);
    sec.appendChild(hd);

    const body = kit.el('div', 'hbody');
    const ref = {
      shape: colabShapeSig(c), st, ms, balLine: null, accRows: [], subLine: null, trendBlocks: [], failEl: null,
    };
    const accounts = Array.isArray(c.accounts) ? c.accounts : [];
    const list = c.sessions || [];
    if (accounts.length) {
      ref.balLine = kit.el('div', 'hload', totalBalanceText(c));
      body.appendChild(ref.balLine);
      for (const a of accounts) {
        const row = kit.el('div', 'caccount hload', accountText(a));
        row.dataset.slot = a.slot;
        body.appendChild(row);
        let errEl = null;
        if (a.detail) {
          errEl = kit.el('div', 'hfail', STRINGS.accountError(a.slot, a.detail));
          body.appendChild(errEl);
        }
        ref.accRows.push({ row, errEl });
      }
      for (const s of list) body.appendChild(sessionRow(s, true));
      if (!list.length) {
        ref.subLine = kit.el('div', 'hload', multiEmptyText(c));
        body.appendChild(ref.subLine);
      }
      for (const a of accounts) {
        const tb = trendBlock(a.trend);
        if (tb) {
          tb.dataset.slot = a.slot;
          tb.prepend(kit.el('div', 'ctsub', STRINGS.trendLabel(a.slot)));
          body.appendChild(tb);
        }
        ref.trendBlocks.push(tb);
      }
    } else if (c.state === 'running' || c.state === 'idle') {
      ref.balLine = kit.el('div', 'hload', singleBalanceText(c));
      body.appendChild(ref.balLine);
      if (list.length) {
        for (const s of list) body.appendChild(sessionRow(s, false));
      } else {
        ref.subLine = kit.el('div', 'hload', singleEmptyText(c));
        body.appendChild(ref.subLine);
      }
      const tb = trendBlock(c.trend);
      if (tb) {
        body.appendChild(tb);
        ref.trendBlocks.push(tb);
      }
    } else {
      ref.failEl = kit.el('div', 'hfail', c.detail || meta.t);
      body.appendChild(ref.failEl);
    }
    sec.appendChild(body);
    colabRefs.set(sec, ref);
    return sec;
  }

  function updateColabCard(sec, c) {
    const ref = colabRefs.get(sec);
    if (!ref || ref.shape !== colabShapeSig(c)) return colabCard(c);
    const meta = colabMeta(c.state);
    ref.st.className = `st ${meta.cls}`;
    ref.st.textContent = meta.t;
    ref.st.title = c.detail || '';
    ref.ms.textContent = num(c.rate_hr) ? STRINGS.rate(c.rate_hr.toFixed(2)) : '';
    const accounts = Array.isArray(c.accounts) ? c.accounts : [];
    if (accounts.length) {
      ref.balLine.textContent = totalBalanceText(c);
      accounts.forEach((a, idx) => {
        const ar = ref.accRows[idx];
        if (ar) {
          ar.row.textContent = accountText(a);
          if (ar.errEl) ar.errEl.textContent = STRINGS.accountError(a.slot, a.detail);
        }
        if (ref.trendBlocks[idx]) updateTrendBlock(ref.trendBlocks[idx], a.trend);
      });
      if (ref.subLine) ref.subLine.textContent = multiEmptyText(c);
    } else if (c.state === 'running' || c.state === 'idle') {
      ref.balLine.textContent = singleBalanceText(c);
      if (ref.subLine) ref.subLine.textContent = singleEmptyText(c);
      if (ref.trendBlocks[0]) updateTrendBlock(ref.trendBlocks[0], c.trend);
    } else if (ref.failEl) {
      ref.failEl.textContent = c.detail || meta.t;
    }
    return sec;
  }

  // ── CCU trend ──────────────────────────────────────────────────────────────────────────
  function pointsSig(pts) {
    if (!Array.isArray(pts) || !pts.length) return `${colabRange}:0`;
    const f = pts[0] || [];
    const l = pts[pts.length - 1] || [];
    return `${colabRange}:${pts.length}:${f[0]}:${f[1]}:${l[0]}:${l[1]}:${l[2]}`;
  }

  const emptyTrendText = (pts) => (pts.length === 1 ? STRINGS.collecting : STRINGS.noHistory);

  function formatTrendTime(sec) {
    const d = new Date(sec * 1000);
    const time = d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
    return colabRange === '24h' ? time : `${d.getMonth() + 1}/${d.getDate()} ${time}`;
  }

  // The range switch has its own AbortController: a newer switch or stopping the page aborts it.
  async function switchRange(rk) {
    if (colabRange === rk) return;
    colabRange = rk;
    host.invalidate();
    rangeCtl?.abort();
    const ctl = new AbortController();
    rangeCtl = ctl;
    try {
      const res = await kit.api.getJson(`/api/colab/status?range=${encodeURIComponent(rk)}`,
        { signal: ctl.signal, timeoutMs: SLOW_REQUEST_MS });
      if (ctl.signal.aborted || rangeCtl !== ctl) return;
      if (kit.isAuth(res)) return;
      if (res.ok && isObject(res.data)) colabStatus = res.data;
    } finally {
      if (rangeCtl === ctl) rangeCtl = null;
    }
    host.repaint();
  }

  // SVG line + area over a 280x56 box stretched to the card width (the legacy canvas did the same).
  function trendChart(initialPts) {
    let pts = initialPts;
    const chart = kit.svg('svg', {
      class: 'cchart', viewBox: `0 0 ${TREND_W} ${TREND_H}`, preserveAspectRatio: 'none',
    });
    chart.style.height = `${TREND_H}px`;
    const area = kit.svg('path', { fill: CHART_PALETTE.area, stroke: 'none' });
    const grid = kit.svg('path', {
      d: `M4 5 H${TREND_W - 4} M4 ${TREND_H / 2} H${TREND_W - 4} M4 ${TREND_H - 5} H${TREND_W - 4}`,
      fill: 'none', stroke: 'var(--cp-chart-grid, #737373)', 'vector-effect': 'non-scaling-stroke',
    });
    const line = kit.svg('path', {
      fill: 'none', stroke: CHART_PALETTE.line, 'stroke-width': 1.5, 'vector-effect': 'non-scaling-stroke',
    });
    const cross = kit.svg('line', {
      stroke: CHART_PALETTE.cross, 'stroke-width': 1, 'vector-effect': 'non-scaling-stroke',
      y1: 2, y2: TREND_H - 2, visibility: 'hidden',
    });
    const dot = kit.svg('circle', { r: 3, fill: CHART_PALETTE.dot, visibility: 'hidden' });
    chart.append(area, grid, line, cross, dot);
    const cap = kit.el('div', 'ctsub');

    let t0 = 0;
    let t1 = 1;
    let yMin = 0;
    let yMax = 1;
    let defaultCap = '';
    const xOf = (t) => 4 + ((t - t0) / (t1 - t0)) * (TREND_W - 8);
    const yOf = (v) => TREND_H - 5 - ((v - yMin) / (yMax - yMin)) * (TREND_H - 10);
    const xy = (p) => `${xOf(p[0]).toFixed(2)} ${yOf(p[1]).toFixed(2)}`;

    function recompute(nextPts) {
      pts = nextPts;
      const vals = pts.map((p) => p[1]);
      const lo = Math.min(...vals);
      const hi = Math.max(...vals);
      const last = pts[pts.length - 1];
      defaultCap = STRINGS.capDefault(formatTrendTime(pts[0][0]), pts[0][1].toFixed(1), last[1].toFixed(1));
      cap.textContent = defaultCap;
      t0 = pts[0][0];
      t1 = Math.max(t0 + 1, last[0]);
      const padY = Math.max(0.5, hi - lo) * 0.12;
      yMin = lo - padY;
      yMax = hi + padY;
    }

    function draw(hoverIdx) {
      const path = pts.map((p, idx) => `${idx === 0 ? 'M' : 'L'}${xy(p)}`).join(' ');
      line.setAttribute('d', path);
      const base = (TREND_H - 2).toFixed(2);
      area.setAttribute('d', `${path} L${xOf(pts[pts.length - 1][0]).toFixed(2)} ${base}`
        + ` L${xOf(pts[0][0]).toFixed(2)} ${base} Z`);
      const hp = typeof hoverIdx === 'number' ? pts[hoverIdx] : null;
      if (!hp) {
        cross.setAttribute('visibility', 'hidden');
        dot.setAttribute('visibility', 'hidden');
        return;
      }
      const hx = xOf(hp[0]).toFixed(2);
      cross.setAttribute('x1', hx);
      cross.setAttribute('x2', hx);
      cross.setAttribute('visibility', 'visible');
      dot.setAttribute('cx', hx);
      dot.setAttribute('cy', yOf(hp[1]).toFixed(2));
      dot.setAttribute('visibility', 'visible');
    }

    function onPoint(clientX) {
      const rect = chart.getBoundingClientRect();
      if (!(rect.width > 0)) return;
      const rel = Math.max(0, Math.min(1, (clientX - rect.left) / rect.width));
      const target = t0 + rel * (t1 - t0);
      let best = 0;
      let bestD = Infinity;
      pts.forEach((p, idx) => {
        const d = Math.abs(p[0] - target);
        if (d < bestD) {
          bestD = d;
          best = idx;
        }
      });
      const hp = pts[best];
      cap.textContent = STRINGS.capHover(formatTrendTime(hp[0]), hp[1].toFixed(2))
        + (hp[2] > 0 ? STRINGS.capRate(hp[2].toFixed(2)) : '');
      draw(best);
    }

    const leave = () => {
      cap.textContent = defaultCap;
      draw(null);
    };
    chart.addEventListener('mousemove', (e) => onPoint(e.clientX));
    chart.addEventListener('mouseleave', leave);
    chart.addEventListener('touchmove', (e) => {
      if (e.touches && e.touches[0]) onPoint(e.touches[0].clientX);
    });
    chart.addEventListener('touchend', leave);
    recompute(pts);
    draw(null);
    return { chart, cap, recompute, draw };
  }

  function trendBlock(tr) {
    if (!isObject(tr)) return null;
    const pts = Array.isArray(tr.points) ? tr.points : [];
    const wrap = kit.el('div', 'ctrend');
    const barRow = kit.el('div', 'cthd');
    const sum = kit.el('span', 'ctsum');
    const setSpent = (sp) => {
      const s = isObject(sp) ? sp : {};
      sum.textContent = STRINGS.spent(fixed(s['1h'], 1), fixed(s['24h'], 1), fixed(s['7d'], 1));
      sum.title = num(s['30d']) ? STRINGS.spent30d(s['30d'].toFixed(2)) : '';
    };
    setSpent(tr.spent);
    const tabs = kit.el('div', 'cttabs');
    const tabBtns = {};
    for (const rk of RANGES) {
      tabBtns[rk] = kit.button(rk, colabRange === rk ? 'on' : '', '', () => { switchRange(rk); });
      tabs.appendChild(tabBtns[rk]);
    }
    barRow.append(sum, tabs);
    wrap.appendChild(barRow);
    if (pts.length < 2) {
      const empty = kit.el('div', 'ctsub', emptyTrendText(pts));
      wrap.appendChild(empty);
      trendRefs.set(wrap, { hasChart: false, ptsSig: pointsSig(pts), setSpent, tabBtns, empty });
      return wrap;
    }
    const view = trendChart(pts);
    wrap.append(view.chart, view.cap);
    trendRefs.set(wrap, {
      hasChart: true, ptsSig: pointsSig(pts), setSpent, tabBtns, recompute: view.recompute, draw: view.draw,
    });
    return wrap;
  }

  function updateTrendBlock(wrap, tr) {
    const ref = trendRefs.get(wrap);
    if (!ref || !isObject(tr)) return false;
    const pts = Array.isArray(tr.points) ? tr.points : [];
    const wantChart = pts.length >= 2;
    if (ref.hasChart !== wantChart) return false;
    ref.setSpent(tr.spent);
    for (const rk of Object.keys(ref.tabBtns)) ref.tabBtns[rk].className = colabRange === rk ? 'on' : '';
    const nextSig = pointsSig(pts);
    if (!wantChart) {
      ref.empty.textContent = emptyTrendText(pts);
      ref.ptsSig = nextSig;
      return true;
    }
    // Unchanged data and range keep the chart (and an active hover readout) untouched.
    if (nextSig !== ref.ptsSig) {
      ref.ptsSig = nextSig;
      ref.recompute(pts);
      ref.draw(null);
    }
    return true;
  }

  // ── Page interface ─────────────────────────────────────────────────────────────────────
  return {
    /** Trend window the sampling round must request. */
    get range() { return colabRange; },
    /** Apply one sampling round: a failed VPN reply hides the VPN cards, a failed Colab reply keeps the last card. */
    acceptSample(vpnData, colabData) {
      vpnTunnels = vpnData ? (Array.isArray(vpnData.tunnels) ? vpnData.tunnels : []) : null;
      if (colabData) colabStatus = colabData;
    },
    /** Build or patch the cloud cards; prev is the previous result (null for a fresh build). */
    render(prev) {
      const vpnMap = new Map();
      const nodes = [];
      for (const t of vpnTunnels || []) {
        const old = prev?.vpnMap.get(t.name);
        const card = old ? updateVpnCard(old, t) : vpnCard(t);
        vpnMap.set(t.name, card);
        nodes.push(card);
      }
      let colabEl = null;
      if (colabStatus) {
        colabEl = prev?.colabEl ? updateColabCard(prev.colabEl, colabStatus) : colabCard(colabStatus);
        nodes.push(colabEl);
      }
      return { vpnMap, colabEl, nodes };
    },
    /** Abort an in-flight range switch. */
    abort() {
      rangeCtl?.abort();
      rangeCtl = null;
    },
  };
}
