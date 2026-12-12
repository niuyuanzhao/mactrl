// Hosts page of the control panel: one card per monitored host (CPU sparkline, load, memory,
// swap, disk, GPUs, uptime), the VPN and Colab cards from hosts-cloud.js, and the monitored-list
// editor. Sampling runs only while the page is open and the document is visible: every round is
// real ssh traffic to each host, so closing the page or hiding the document stops it.
import { CHART_PALETTE, SLOW_REQUEST_MS, createCloudCards } from './hosts-cloud.js';

const HOST_EVERY_MS = 3000; // pause between the end of one round and the start of the next
const HOST_KEEP = 100; // sparkline history points per host (memory only)
const SPARK_W = 120;
const SPARK_H = 22;

const STRINGS = Object.freeze({
  dash: '—',
  unknown: '未知',
  hostState: Object.freeze({
    ok: '正常',
    sampling: '采样中…',
    off: '仅列出',
    refused: '端口不可达',
    denied: '认证被拒绝',
    truncated: '输出不完整',
    probe_failed: '探针失败',
    unresolved: '别名未解析',
    unreachable: '无法连接',
    timeout: '超时',
    failed: '失败',
  }),
  days: (n) => `${n}天`,
  hours: (n) => `${n}小时`,
  minutes: (n) => `${n}分钟`,
  ms: (n) => `${n}ms`,
  cpu: 'CPU',
  gpu: 'GPU',
  mem: '内存',
  swap: '交换',
  disk: '磁盘',
  vram: '显存',
  load: (values, ncpu) => `负载 ${values}${ncpu ? `  共 ${ncpu} 核` : ''}`,
  uptime: (text) => `已运行 ${text}`,
  temp: (c) => `${c}°C`,
  sampling: '正在采样…',
  hostCount: (n, bad) => (bad ? `${n} 台，${bad} 台未采集到数据` : `${n} 台`),
  unresolved: (aliases) => `${aliases.join('、')} 在 ~/.ssh/config 中没有 Host 块：可能经 DNS/MagicDNS 连接到其他主机，或使用默认 22 端口`,
  sampleFailed: (why) => `采样失败：${why}`,
  invalidReply: '响应无效',
  editList: '编辑列表',
  editHint: '编辑监控列表。仅填写 ~/.ssh/config 中的别名；「local」为保留字，表示本机。',
  aliasPlaceholder: '别名',
  labelPlaceholder: '显示名（可留空）',
  moveUp: '↑',
  remove: '×',
  removeTitle: '从监控中移除（不修改 ~/.ssh/config）',
  addHost: '+ 添加主机',
  addHostLabel: '添加主机',
  save: '保存',
  saving: '保存中…',
  saved: '已保存',
  cancel: '取消',
});

const HOST_CLASS = Object.freeze({
  ok: 'ok',
  sampling: 'wait', // first-frame placeholder, never sent by the server
  off: 'wait', // listed but not sampled (no ssh route): not a fault
  refused: 'half', // half: the machine answered, only the port or the auth is wrong
  denied: 'half',
  truncated: 'half',
  probe_failed: 'half',
  unresolved: 'cool',
  unreachable: 'cool',
  timeout: 'cool',
  failed: 'cool',
});

const num = (v) => typeof v === 'number';
const isObject = (v) => Boolean(v) && typeof v === 'object';

/** Human size for a kB count (meminfo/df units): 512 -> "512K", 2048 -> "2M", 1572864 -> "1.5G". */
export function formatKB(kb) {
  if (!(kb >= 0)) return STRINGS.dash;
  if (kb < 1024) return `${kb}K`;
  if (kb < 1048576) return `${(kb / 1024).toFixed(0)}M`;
  if (kb < 1073741824) return `${(kb / 1048576).toFixed(1)}G`;
  return `${(kb / 1073741824).toFixed(1)}T`;
}

/** Coarse duration for seconds: whole days, else whole hours, else whole minutes; "—" when not positive. */
export function formatUptime(s) {
  if (!(s > 0)) return STRINGS.dash;
  const d = Math.floor(s / 86400);
  if (d >= 1) return STRINGS.days(d);
  const h = Math.floor(s / 3600);
  return h >= 1 ? STRINGS.hours(h) : STRINGS.minutes(Math.floor(s / 60));
}

// GPU memory arrives in MiB (nvidia-smi) and is deliberately not normalised to kB.
const formatMiB = (m) => (m >= 1024 ? `${(m / 1024).toFixed(1)}G` : `${m}M`);
// A missing number is "—", never "0%": unknown and idle are different claims.
const formatPercent = (v) => (num(v) ? `${v.toFixed(1)}%` : STRINGS.dash);
const loadText = (h) => STRINGS.load(h.load.map((x) => x.toFixed(2)).join(' / '), h.ncpu);

function stateMeta(classes, labels, state) {
  return Object.hasOwn(classes, state)
    ? { t: labels[state], cls: classes[state] }
    : { t: state || STRINGS.unknown, cls: 'cool' };
}

function hostShapeSig(h) {
  if (h.state !== 'ok') return `fail:${h.state === 'off' ? 'off' : 'err'}`;
  const gSig = (h.gpus || []).map((gp) => {
    const hasTotal = num(gp.mem_total_mib);
    const hasMem = (num(gp.mem_used_mib) && hasTotal) || num(gp.mem_used_bytes);
    return `${gp.name || ''}:${num(gp.temp) ? 1 : 0}:${hasTotal ? 1 : 0}:${hasMem ? 1 : 0}`;
  }).join(',');
  const hasSwap = h.swap && h.swap.total_kb > 0;
  return `ok:${h.load ? 1 : 0}:${h.mem ? 1 : 0}:${hasSwap ? 1 : 0}:${h.disk ? 1 : 0}:${h.uptime ? 1 : 0}:${gSig}`;
}

// Two shapes: remote NVIDIA (used/total MiB) and local Apple (used bytes, no total, no temperature).
function gpuMemory(gp) {
  const hasTotal = num(gp.mem_total_mib);
  let text = '';
  if (num(gp.mem_used_mib) && hasTotal) text = `${formatMiB(gp.mem_used_mib)} / ${formatMiB(gp.mem_total_mib)}`;
  else if (num(gp.mem_used_bytes)) text = formatKB(Math.round(gp.mem_used_bytes / 1024));
  return { text, used: hasTotal ? gp.mem_used_mib : 0, total: hasTotal ? gp.mem_total_mib : 0 };
}

const usage = (part) => `${formatKB(part.used_kb)} / ${formatKB(part.total_kb)}`;

/** Hosts page (legacy tab "hosts"): host cards, VPN/Colab cards, list editor and the sampling loop. */
export function createHostsPage(kit) {
  const root = kit.el('div', 'cp-pane cp-hosts');

  let isOpen = false; // the shell shows this page
  let disposed = false;
  let on = false; // sampling loop wanted; independent of timer (null while a round is in flight)
  let timer = null; // pending next-round timer, null when none is pending
  let busy = false; // re-entrancy lock: one round at a time
  let gen = 0; // generation: stop/close and Colab actions drop late rounds
  let ctl = null; // AbortController of the in-flight round
  let listCtl = null; // AbortController of the in-flight /api/hosts read
  let rows = []; // last sampled hosts
  let list = null; // /api/hosts inventory with resolution pre-checks
  let hist = {}; // alias -> [{cpu, gpus}] for sparklines
  let editing = false;
  let draft = null;
  let dom = null; // patchable layout of the card view; null forces a full rebuild

  const metricRefs = new WeakMap();
  const hostRefs = new WeakMap();

  // ── Card primitives ────────────────────────────────────────────────────────────────────
  function setBar(fill, used, total) {
    const pct = total > 0 ? Math.max(0, Math.min(100, (100 * used) / total)) : 0;
    fill.style.width = `${pct.toFixed(1)}%`;
    fill.className = pct >= 90 ? 'hot' : pct >= 75 ? 'warm' : '';
  }

  // One "label - bar - value" row; the bar is drawn only when a total is known.
  function metric(label, text, used, total) {
    const row = kit.el('div', 'hm');
    row.appendChild(kit.el('span', 'hk', label));
    let fill = null;
    if (total > 0) {
      const wrap = kit.el('div', 'hbar');
      fill = kit.el('i');
      setBar(fill, used, total);
      wrap.appendChild(fill);
      row.appendChild(wrap);
    } else {
      row.appendChild(kit.el('span'));
    }
    const v = kit.el('span', 'hv', text);
    row.appendChild(v);
    metricRefs.set(row, { fill, v });
    return row;
  }

  function updateMetric(row, text, used, total) {
    const m = metricRefs.get(row);
    if (!m) return;
    if (m.fill && total > 0) setBar(m.fill, used, total);
    m.v.textContent = text;
  }

  // Sparkline over a fixed 100-point x axis; fewer than two numbers draw nothing (no fake line).
  function drawSpark(chart, series) {
    const pts = (series || []).filter(num);
    const points = pts.length < 2 ? '' : pts.map((y, i) => {
      const x = (i / (HOST_KEEP - 1)) * SPARK_W;
      const yy = SPARK_H - (Math.max(0, Math.min(100, y)) / 100) * SPARK_H;
      return `${x.toFixed(1)},${yy.toFixed(1)}`;
    }).join(' ');
    chart.firstChild.setAttribute('points', points);
  }

  function spark(series) {
    const chart = kit.svg('svg', {
      class: 'hspark', width: SPARK_W, height: SPARK_H, viewBox: `0 0 ${SPARK_W} ${SPARK_H}`,
    });
    chart.appendChild(kit.svg('polyline', { fill: 'none', stroke: CHART_PALETTE.line, 'stroke-width': 1 }));
    drawSpark(chart, series);
    return chart;
  }

  const cloud = createCloudCards(kit, {
    metric,
    updateMetric,
    formatUptime,
    stateMeta,
    repaint: () => { if (isOpen) paint(); },
    invalidate: () => { gen += 1; },
  });

  // ── Host card ──────────────────────────────────────────────────────────────────────────
  function hostCard(h) {
    const sec = kit.el('section', 'svc-rt hcard');
    const hd = kit.el('div', 'rt-hd');
    const name = h.label || h.alias;
    const nm = kit.clipped('span', 'rt-nm', name, h.alias !== name ? h.alias : '');
    // The state cell always has text: blank reads as "no information", not "fine".
    const meta = stateMeta(HOST_CLASS, STRINGS.hostState, h.state);
    const st = kit.el('span', `st ${meta.cls}`, meta.t);
    if (h.detail) st.title = h.detail;
    const ms = kit.el('span', 'hms', h.ms != null ? STRINGS.ms(h.ms) : '');
    hd.append(nm, st, ms);
    sec.appendChild(hd);

    const shape = hostShapeSig(h);
    if (h.state !== 'ok') {
      // No invented numbers on failure: show the classified reason instead.
      const failEl = kit.el('div', h.state === 'off' ? 'hload' : 'hfail', h.detail || meta.t);
      sec.appendChild(failEl);
      hostRefs.set(sec, { shape, nm, st, ms, failEl });
      return sec;
    }

    const body = kit.el('div', 'hbody');
    const series = hist[h.alias] || [];
    const cpuLine = kit.el('div', 'hm hcpu');
    const cpuSpark = spark(series.map((x) => x.cpu));
    const cv = kit.el('span', 'hv', formatPercent(h.cpu));
    cpuLine.append(kit.el('span', 'hk', STRINGS.cpu), cpuSpark, cv);
    body.appendChild(cpuLine);

    // Load and CPU% differ (tasks blocked on I/O raise load, not CPU), so both are shown.
    const loadEl = h.load ? kit.el('div', 'hload', loadText(h)) : null;
    const memEl = h.mem ? metric(STRINGS.mem, usage(h.mem), h.mem.used_kb, h.mem.total_kb) : null;
    const swapEl = h.swap && h.swap.total_kb > 0
      ? metric(STRINGS.swap, usage(h.swap), h.swap.used_kb, h.swap.total_kb) : null;
    const diskEl = h.disk ? metric(STRINGS.disk, usage(h.disk), h.disk.used_kb, h.disk.total_kb) : null;
    for (const el of [loadEl, memEl, swapEl, diskEl]) if (el) body.appendChild(el);

    // A GPU gets its own two-line block: its name is far wider than the metric label column.
    const gpuRefs = [];
    (h.gpus || []).forEach((gp, gi) => {
      const blk = kit.el('div', 'hgpu');
      const top = kit.el('div', 'hgn');
      const name = String(gp.name || '');
      const nm2 = kit.el('span', 'hgnm', name.replace(/^NVIDIA\s+/, ''));
      nm2.title = name;
      top.appendChild(nm2);
      let tp = null;
      if (num(gp.temp)) {
        tp = kit.el('span', 'hgt', STRINGS.temp(gp.temp));
        top.appendChild(tp);
      }
      blk.appendChild(top);
      const uLine = kit.el('div', 'hm hgpu-u');
      const gSpark = spark(series.map((x) => (x.gpus || [])[gi]));
      const uv = kit.el('span', 'hv', num(gp.util) ? `${gp.util}%` : STRINGS.dash);
      uLine.append(kit.el('span', 'hk', STRINGS.gpu), gSpark, uv);
      blk.appendChild(uLine);
      const mem = gpuMemory(gp);
      let gMem = null;
      if (mem.text) {
        gMem = metric(STRINGS.vram, mem.text, mem.used, mem.total);
        blk.appendChild(gMem);
      }
      body.appendChild(blk);
      gpuRefs.push({ tp, spark: gSpark, uv, mem: gMem });
    });
    let uptimeEl = null;
    if (h.uptime) {
      uptimeEl = kit.el('div', 'hload', STRINGS.uptime(formatUptime(h.uptime)));
      body.appendChild(uptimeEl);
    }
    sec.appendChild(body);
    hostRefs.set(sec, { shape, nm, st, ms, cpuSpark, cv, loadEl, memEl, swapEl, diskEl, gpuRefs, uptimeEl });
    return sec;
  }

  function updateHostCard(sec, h) {
    const ref = hostRefs.get(sec);
    if (!ref || ref.shape !== hostShapeSig(h)) return hostCard(h);
    const meta = stateMeta(HOST_CLASS, STRINGS.hostState, h.state);
    const name = h.label || h.alias;
    ref.nm.textContent = name;
    kit.clipTitle(ref.nm, name, h.alias !== name ? h.alias : '');
    ref.st.className = `st ${meta.cls}`;
    ref.st.textContent = meta.t;
    ref.st.title = h.detail || '';
    ref.ms.textContent = h.ms != null ? STRINGS.ms(h.ms) : '';
    if (h.state !== 'ok') {
      ref.failEl.textContent = h.detail || meta.t;
      return sec;
    }
    const series = hist[h.alias] || [];
    drawSpark(ref.cpuSpark, series.map((x) => x.cpu));
    ref.cv.textContent = formatPercent(h.cpu);
    if (ref.loadEl && h.load) ref.loadEl.textContent = loadText(h);
    if (ref.memEl && h.mem) updateMetric(ref.memEl, usage(h.mem), h.mem.used_kb, h.mem.total_kb);
    if (ref.swapEl && h.swap && h.swap.total_kb > 0) {
      updateMetric(ref.swapEl, usage(h.swap), h.swap.used_kb, h.swap.total_kb);
    }
    if (ref.diskEl && h.disk) updateMetric(ref.diskEl, usage(h.disk), h.disk.used_kb, h.disk.total_kb);
    (h.gpus || []).forEach((gp, gi) => {
      const gr = ref.gpuRefs[gi];
      if (!gr) return;
      if (gr.tp && num(gp.temp)) gr.tp.textContent = STRINGS.temp(gp.temp);
      drawSpark(gr.spark, series.map((x) => (x.gpus || [])[gi]));
      gr.uv.textContent = num(gp.util) ? `${gp.util}%` : STRINGS.dash;
      if (gr.mem) {
        const mem = gpuMemory(gp);
        updateMetric(gr.mem, mem.text, mem.used, mem.total);
      }
    });
    if (ref.uptimeEl && h.uptime) ref.uptimeEl.textContent = STRINGS.uptime(formatUptime(h.uptime));
    return sec;
  }

  // ── Paint ──────────────────────────────────────────────────────────────────────────────
  function footer() {
    const ft = kit.el('div', 'svc-ft');
    ft.appendChild(kit.button(STRINGS.editList, '', '', startEdit));
    return ft;
  }

  // Cards are patched in place by key so sparklines and an active Colab hover survive a round.
  function paint() {
    if (editing) {
      dom = null;
      root.textContent = '';
      paintEditor();
      return;
    }
    const bad = rows.filter((h) => h.state !== 'ok' && h.state !== 'off').length;
    const unresolved = (list || []).filter((h) => !h.local && !h.resolved);
    const errText = unresolved.length ? STRINGS.unresolved(unresolved.map((h) => h.alias)) : '';
    const rowsToDraw = rows.length
      ? rows
      : (list || []).map((h) => ({ alias: h.alias, label: h.label, state: 'sampling' }));

    if (!dom || dom.hd.parentNode !== root) {
      root.textContent = '';
      dom = { hd: kit.el('div', 'svc-hd'), errEl: null, cloud: null, hostMap: new Map(), ft: footer() };
    }
    dom.hd.textContent = rows.length ? STRINGS.hostCount(rows.length, bad) : STRINGS.sampling;
    const desired = [dom.hd];
    if (errText) {
      dom.errEl = dom.errEl || kit.el('div', 'err');
      dom.errEl.textContent = errText;
      desired.push(dom.errEl);
    } else {
      dom.errEl = null;
    }
    dom.cloud = cloud.render(dom.cloud);
    desired.push(...dom.cloud.nodes);
    const nextHost = new Map();
    for (const h of rowsToDraw) {
      const prev = dom.hostMap.get(h.alias);
      const card = prev ? updateHostCard(prev, h) : hostCard(h);
      nextHost.set(h.alias, card);
      desired.push(card);
    }
    dom.hostMap = nextHost;
    desired.push(dom.ft);

    const keep = new Set(desired);
    for (let ch = root.firstChild; ch;) {
      const next = ch.nextSibling;
      if (!keep.has(ch)) ch.remove();
      ch = next;
    }
    let cursor = root.firstChild;
    for (const node of desired) {
      if (cursor === node) cursor = cursor.nextSibling;
      else root.insertBefore(node, cursor);
    }
  }

  function failHosts(message) {
    dom = null;
    kit.failIn(root, message);
  }

  // ── List editor: local draft; Cancel drops it, Save writes it and re-reads the list ───────
  function startEdit() {
    draft = (list || []).map((h) => ({ alias: h.alias, label: h.label }));
    editing = true;
    kit.cancel(timer);
    timer = null;
    ctl?.abort();
    ctl = null;
    paint();
  }

  function textInput(value, placeholder, onInput) {
    const input = kit.el('input', 'hin');
    input.value = value;
    input.setAttribute('placeholder', placeholder);
    input.addEventListener('input', () => onInput(input.value));
    return input;
  }

  // Aliases and labels only: HostName/Port/User stay in ~/.ssh/config, the single source of truth.
  function paintEditor() {
    root.appendChild(kit.el('div', 'svc-hd', STRINGS.editHint));
    const sec = kit.el('section', 'svc-rt');
    const ul = kit.el('ul');
    draft.forEach((h, i) => {
      const li = kit.el('li');
      const r = kit.el('div', 'r1 r1h');
      const up = kit.button(STRINGS.moveUp, '', '', () => {
        draft.splice(i - 1, 0, draft.splice(i, 1)[0]);
        paint();
      });
      up.disabled = i === 0;
      r.append(
        textInput(h.alias, STRINGS.aliasPlaceholder, (v) => { h.alias = v.trim(); }),
        textInput(h.label || '', STRINGS.labelPlaceholder, (v) => { h.label = v; }),
        up,
        kit.button(STRINGS.remove, '', STRINGS.removeTitle, () => {
          draft.splice(i, 1);
          paint();
        }),
      );
      li.appendChild(r);
      ul.appendChild(li);
    });
    sec.appendChild(ul);
    const add = kit.el('div', 'svc-pick');
    const addBtn = kit.button(STRINGS.addHost, '', '', () => {
      draft.push({ alias: '', label: '' });
      paint();
    });
    addBtn.setAttribute('aria-label', STRINGS.addHostLabel);
    add.appendChild(addBtn);
    sec.appendChild(add);
    root.appendChild(sec);

    const ft = kit.el('div', 'svc-ft');
    const save = kit.button(STRINGS.save, '', '', () => saveHosts(save));
    const cancel = kit.button(STRINGS.cancel, 'ghost', '', () => {
      editing = false;
      draft = null;
      paint();
      if (on && !busy && timer === null) tick();
    });
    ft.append(save, cancel);
    root.appendChild(ft);
  }

  // No optimistic UI: after a successful save the list is re-read from the server.
  // A rejected save shows the server's reason, which names the offending entry (hosts[i].alias).
  async function saveHosts(btn) {
    const data = await kit.postAction('/api/hosts/save', { hosts: draft }, btn,
      { busy: STRINGS.saving, timeoutMs: SLOW_REQUEST_MS });
    if (!data) return;
    editing = false;
    draft = null;
    rows = [];
    hist = {}; // the hosts changed: old curves no longer belong to the same machines
    btn.textContent = STRINGS.saved;
    await loadHostList();
    if (isOpen) paint();
    if (on && !busy && timer === null) tick();
  }

  // ── Sampling loop: a self-rescheduling timer, never an interval, so rounds cannot overlap ──
  async function tick() {
    if (busy || editing) return;
    busy = true;
    const myGen = gen;
    const round = new AbortController();
    ctl = round;
    const opts = { signal: round.signal, timeoutMs: SLOW_REQUEST_MS };
    try {
      // VPN and Colab ride the same round; their failures never break the host view.
      const [r, rv, rc] = await Promise.all([
        kit.api.getJson('/api/hosts/stats', opts),
        kit.api.getJson('/api/vpnbox/status', opts),
        kit.api.getJson(`/api/colab/status?range=${encodeURIComponent(cloud.range)}`, opts),
      ]);
      if (round.signal.aborted || myGen !== gen) return;
      if (kit.isAuth(r)) return;
      if (!r.ok) throw new Error(kit.replyText(r, `HTTP ${r.status}`));
      if (!isObject(r.data)) throw new Error(STRINGS.invalidReply);
      cloud.acceptSample(rv.ok && isObject(rv.data) ? rv.data : null, rc.ok && isObject(rc.data) ? rc.data : null);
      rows = Array.isArray(r.data.hosts) ? r.data.hosts : [];
      for (const h of rows) {
        const series = hist[h.alias] || (hist[h.alias] = []);
        series.push({
          cpu: num(h.cpu) ? h.cpu : null,
          gpus: (h.gpus || []).map((g) => (num(g.util) ? g.util : null)),
        });
        if (series.length > HOST_KEEP) series.shift();
      }
      // An open editor or inline confirmation must not be wiped by a repaint.
      if (!editing && !root.querySelector('.svc-ask')) paint();
    } catch (e) {
      if (!round.signal.aborted && myGen === gen && !editing && !rows.length) failHosts(STRINGS.sampleFailed(e.message));
    } finally {
      if (ctl === round) ctl = null;
      busy = false;
      // A stale round must not schedule the next one, but if a restart happened while it was in
      // flight (its tick bounced off the lock) the loop is resumed here instead of left dead.
      if (on && !editing && myGen === gen) {
        timer = kit.later(() => {
          timer = null;
          tick();
        }, HOST_EVERY_MS);
      } else if (on && !editing && timer === null) {
        tick();
      }
    }
  }

  function start() {
    if (on) return;
    on = true;
    // Paint before the first round: sampling takes seconds and a blank page reads as broken.
    paint();
    if (!editing) tick();
  }

  function stop() {
    on = false;
    kit.cancel(timer);
    timer = null;
    gen += 1;
    ctl?.abort();
    ctl = null;
    cloud.abort();
  }

  async function loadHostList() {
    listCtl?.abort();
    const read = new AbortController();
    listCtl = read;
    const res = await kit.api.getJson('/api/hosts', { signal: read.signal, timeoutMs: SLOW_REQUEST_MS });
    if (listCtl === read) listCtl = null;
    if (read.signal.aborted || !isOpen) return;
    if (!res.ok || !isObject(res.data)) return; // the inventory is optional for reading samples
    list = Array.isArray(res.data.hosts) ? res.data.hosts : [];
    // The list usually lands before the first round: repaint so the skeleton cards appear.
    if (!editing && !rows.length) paint();
  }

  function close() {
    isOpen = false;
    stop();
    listCtl?.abort();
    listCtl = null;
  }

  return {
    root,
    open() {
      if (disposed) return;
      isOpen = true;
      stop();
      loadHostList();
      if (kit.pageHidden()) paint();
      else start();
    },
    close,
    refresh() {
      if (!isOpen) return;
      loadHostList();
      if (!editing) paint();
    },
    onVisibility(visible) {
      if (!visible) stop();
      else if (isOpen && !disposed) start();
    },
    dispose() {
      close();
      disposed = true;
      dom = null;
    },
  };
}
