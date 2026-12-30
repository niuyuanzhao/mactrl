// UCP performance page of the control panel: the UCP request-trace view (GET /api/ucp/perf) and
// the native Bifrost dashboard view (GET /api/ucp/perf/bifrost). Tables are built from DOM nodes;
// nothing polls. A new query, a view switch or close() aborts the request in flight, and a
// superseded response is never painted. A record row can skip its candidate in the route that holds
// it (GET /api/ucp/routes, then POST /api/ucp/routes/enabled after an inline confirmation).

import { mountFields } from '../shared/settings.js';

const PERF_LOCALE = 'zh-CN';

const STRINGS = Object.freeze({
  title: 'UCP 性能',
  intro: '查看 UCP 请求链路，或切换至 Bifrost 原生统计进行核对。',
  viewsLabel: '性能数据来源',
  views: Object.freeze({ ucp: 'UCP 请求追踪', bifrost: 'Bifrost 原生统计' }),
  ucpNote: '客户端请求从进入 UCP 起算，至最后一帧交给 ASGI 为止，不含 frontdoor 排队或客户端接收耗时。上游尝试从实际发出请求时起算。',
  window: '时间窗',
  kind: '统计口径',
  kinds: Object.freeze({ request: '客户端请求', attempt: '上游尝试' }),
  filterPlaceholder: '全部（精确匹配）',
  submit: '查询 / 刷新',
  back: '返回上次查询',
  bifrostNote: '数据来自 Bifrost 原生仪表盘。每个时间分桶的吞吐量为输出 token 数除以计入请求的总耗时，可能包含内部调用和未经过 UCP 的请求。UCP 的路由、角色等筛选条件不适用于此视图。',
  provider: 'Bifrost Provider',
  providerAll: '全部',
  endTime: '结束时间（UTC，可选）',
  endPlaceholder: '留空时使用当前时间',
  endTitle: '格式：YYYY-MM-DDTHH:mm:ssZ',
  pin: '固定本次结束时间',
  requestScope: (id) => `按请求 ID 筛选：${id}`,
  loadingUcp: '正在查询 UCP 持久化记录…',
  busy: '查询池繁忙，请稍后重试。',
  notReady: '查询服务正在启动，请稍后重试。',
  unavailable: (why) => `UCP 性能数据不可用：${why}。`,
  whyAuth: '请重新登录',
  whyBadFilter: '筛选值无效或过长',
  whyTimeout: '查询超时',
  whyNet: '无法连接工作台',
  whyDown: 'UCP 或性能存储暂不可用',
  overview: Object.freeze({ request: '客户端请求汇总', attempt: '上游尝试汇总' }),
  range: (range, since) => `查询时间窗：${range}（本地时间） · 留存记录起点：${since}`,
  queue: (depth, capacity, dropped) => `UCP 写入队列：积压 ${depth} / ${capacity} · 丢弃样本 ${dropped}`,
  summaryNote: 'n 为该指标的有效样本数；「—」表示缺测。「首内容」计入非空思考、工具调用或正文，「首正文」不计思考内容。整窗平均以整个时间窗（含空闲）为分母，与 Bifrost 吞吐量的统计口径不同。SSE 接收速率按 UCP 收到首尾有效内容的时间间隔计算，仅纳入报告了输出用量的完整上游流。用量可能包含思考 token。集中发送会抬高接收速率，因此该指标不能用于推断模型内部解码速度。',
  noSamples: '当前查询未找到持久化样本。',
  samples: Object.freeze({ request: '客户端请求样本', attempt: '上游尝试样本' }),
  outcomes: '成功 / 错误 / 取消 / 部分响应',
  attempts: '实际出站尝试数',
  rate: Object.freeze({ request: '整窗平均 · 请求/秒', attempt: '整窗平均 · 尝试/秒' }),
  outputTokens: '已报告输出 tokens（有用量 / 总样本）',
  outputTokensValue: (tokens, withUsage, all) => `${tokens}（${withUsage} / ${all}）`,
  outputRate: '整窗平均 · 输出 tok/s',
  metricHeader: Object.freeze(['指标', 'n', 'p50', 'p90', 'p95']),
  metricLabel: (label, unit) => `${label} (${unit})`,
  groupsTitle: '按路由、渠道、候选和模型分组',
  groupLabel: (label, n) => `${label} · n=${n}`,
  dimension: (title, value) => `${title}：${value}`,
  groupFilter: '仅查看此分组',
  recent: Object.freeze({ request: '最近客户端请求', attempt: '最近实际出站尝试' }),
  recentNote: (n, limit) => `显示 ${n} 条明细，上限 ${limit} 条；汇总统计不受明细上限影响。`,
  ms: (value) => `${value} ms`,
  ordinal: (n) => ` · 第 ${n} 次`,
  field: Object.freeze({
    requestId: '请求 ID', path: '入口路径', httpStatus: 'HTTP 状态', effort: '强度',
    role: '角色', mode: '模式', transport: '传输', clientStream: '客户端流式',
    upstreamStream: '上游流式', attemptNo: '尝试序号', headersMs: '响应头 (ms)',
    lastContentMs: '末内容 (ms)', terminalMs: '终止 (ms)', attempts: '实际出站尝试数',
    failures: '失败尝试数', outputTokens: '已报告输出 tokens',
  }),
  drill: '查看实际尝试',
  disable: '在路由中停用此候选',
  disableAsk: (route, cand) => `在 ${route} 中停用 ${cand}？此路由将跳过该候选，直至在「模型」页重新启用。`,
  disableGone: '当前路由已不包含此候选',
  disableAmbiguous: (routes) => `该候选在多条路由中（${routes.join('、')}），请在「模型」页逐条停用。`,
  alreadyOff: (route) => `已在 ${route} 停用`,
  disabledLive: (route) => `已在 ${route} 停用（UCP 已生效）`,
  disabledPending: '已写入，UCP 尚未加载',
  routesUnavailable: '读取路由失败',
  yes: '是',
  no: '否',
  loadingBifrost: '正在读取 Bifrost 原生统计…',
  bifrostUnavailable: (why) => `Bifrost 原生统计不可用：${why}。`,
  bifrostBadQuery: '参数无效',
  bifrostTimeout: '查询超时',
  bifrostDown: '服务不可用',
  bifrostWindow: (since, until, width, provider) =>
    `原生时间窗（UTC）：${since} — ${until} · 分桶宽度 ${width} 秒 · Provider：${provider}`,
  bifrostAllEmpty: '当前时间窗没有 Bifrost 样本。下方的 0 是原生统计中无样本分桶的占位值。',
  nativeEmpty: '当前时间窗没有 Bifrost 样本。',
  bucketStart: '分桶起始时间（UTC）',
  throughputTitle: 'Bifrost 原生吞吐',
  throughputCols: Object.freeze(['吞吐 tok/s', '输出 tokens', '计入请求']),
  throughputNote: '直接显示 Bifrost 各时间分桶的原生数值。请按计入请求数区分无样本分桶和有样本但无输出的分桶。',
  latencyTitle: 'Bifrost 原生延迟（ms）',
  latencyCols: Object.freeze(['样本数', '平均', 'p90', 'p95', 'p99']),
  latencyNote: '延迟统计使用自身的样本数，不以吞吐统计的请求数替代。',
});

const PERF_DIMENSIONS = Object.freeze([
  ['route', '路由'], ['channel', '渠道'], ['candidate', '候选'], ['model', '实际模型'],
]);
const PERF_FILTERS = Object.freeze([...PERF_DIMENSIONS, ['role', '角色'], ['request_id', '请求 ID']]);
const PERF_METRICS = Object.freeze([
  ['total_ms', '总耗时', 'ms'], ['first_content_ms', '首内容', 'ms'], ['first_text_ms', '首正文', 'ms'],
  ['output_tps', 'SSE 接收速率', 'tok/s'],
]);
const PERF_STATUS = Object.freeze({ success: '成功', error: '错误', cancelled: '取消', partial: '部分响应' });
const PERF_WINDOWS = Object.freeze([['1h', '1 小时'], ['24h', '24 小时'], ['7d', '7 天']]);
const PERF_KINDS = Object.freeze([['request', STRINGS.kinds.request], ['attempt', STRINGS.kinds.attempt]]);
const BIFROST_PROVIDERS = Object.freeze([['all', STRINGS.providerAll], ['cpa', 'cpa']]);
const PERF_ROWS = 40;
const PERF_DRILL_ROWS = 100;
const PERF_TIMEOUT_MS = 120000;

const perfInt = new Intl.NumberFormat(PERF_LOCALE, { maximumFractionDigits: 0 });
const perfDecimal = new Intl.NumberFormat(PERF_LOCALE, { maximumFractionDigits: 2 });
const perfThroughput = new Intl.NumberFormat(PERF_LOCALE, { maximumFractionDigits: 4 });

function perfNumber(n, format = perfDecimal) {
  if (!Number.isFinite(n)) return '—';
  if (n > 0 && format === perfThroughput && n < 0.0001) return '<0.0001';
  return format.format(n);
}

function perfTime(iso) {
  const millis = typeof iso === 'string' ? Date.parse(iso) : NaN;
  return Number.isFinite(millis) ? new Date(millis).toLocaleString(PERF_LOCALE, { hour12: false }) : '—';
}

function perfValue(x) {
  if (typeof x === 'boolean') return x ? STRINGS.yes : STRINGS.no;
  return (typeof x === 'string' && x) || (Number.isFinite(x) ? perfNumber(x) : '—');
}

function isoOrNull(value) {
  const date = new Date(value);
  return Number.isFinite(date.getTime()) ? date.toISOString() : null;
}

/** Build the UCP / Bifrost performance page over the shared control-panel kit. */
export function createPerfPage(kit) {
  const { api, el } = kit;
  const root = el('div', 'cp-pane cp-perf');

  const OBS_KEY = 'perf:query';
  let perfQuery = { window: '1h', kind: 'request' };
  let perfView = 'ucp';
  let perfReturn = null;
  let pinUntil = null;

  function section(title) {
    const node = el('section', 'svc-rt');
    node.append(el('h2', '', title));
    return node;
  }

  function buildFilterForm(form, specs, draft) {
    const schema = Object.fromEntries(specs.map(([key, label, choices]) => [key, choices
      ? { type: 'enum', label, values: choices.map(([v]) => v), optionLabel: (v) => choices.find(([x]) => x === v)?.[1] ?? v, default: choices[0][0] }
      : { type: 'string', label, required: false, maxLength: 256, default: '' }]));
    const mounted = mountFields(form, schema, draft);
    const inputs = Array.from(form.children).map((l) => l.children?.[1]).filter(Boolean);
    const controls = specs.map(([key, , choices, placeholder = STRINGS.filterPlaceholder], idx) => {
      const input = inputs[idx];
      input.setAttribute('name', key);
      if (choices) {
        const opts = Array.from(input.children).filter((o) => o.tagName === 'OPTION');
        choices.forEach(([v], i) => { if (opts[i]) opts[i].value = v; });
        opts[choices.length]?.remove();
        input.value = draft[key] ?? choices[0][0];
      } else Object.assign(input, { maxLength: 256, placeholder, autocomplete: 'off', spellcheck: false });
      return input;
    });
    return { controls, mounted };
  }

  function submitButton() {
    const button = el('button', '', STRINGS.submit);
    button.type = 'submit';
    button.setAttribute('type', 'submit');
    return button;
  }

  // Non-empty trimmed values in DOM order (the FormData order of the legacy form).
  function formValues(controls) {
    return Object.fromEntries(controls.map((c) => [c.name, String(c.value ?? '').trim()]).filter(([, v]) => v));
  }

  // ── static structure (built once at creation) ──
  const intro = el('div', 'svc-hd');
  intro.append(el('h1', '', STRINGS.title), el('p', '', STRINGS.intro));
  const views = el('div', 'svc-ft perf-views');
  views.setAttribute('role', 'group');
  views.setAttribute('aria-label', STRINGS.viewsLabel);
  const viewButtons = ['ucp', 'bifrost'].map((key) => {
    const button = kit.button(STRINGS.views[key], '', '', () => perfSelect(key));
    button.dataset.perfView = key;
    button.setAttribute('aria-controls', `perf-${key}-body`);
    views.append(button);
    return button;
  });

  const ucpBody = el('div', 'perf-view');
  ucpBody.id = 'perf-ucp-body';
  ucpBody.append(el('p', 'perf-note', STRINGS.ucpNote));
  const ucpForm = el('form', 'svc-rt perf-form');
  const ucpDraft = { window: '1h', kind: 'request' };
  const { controls: ucpControls, mounted: ucpFields } = buildFilterForm(ucpForm, [
    ['window', STRINGS.window, PERF_WINDOWS],
    ['kind', STRINGS.kind, PERF_KINDS],
    ...PERF_FILTERS.map(([key, title]) => [key, title, null]),
  ], ucpDraft);
  const ucpActions = el('div', 'svc-ft');
  const perfBack = kit.button(STRINGS.back, '', '', () => {
    const before = perfReturn;
    perfReturn = null;
    perfApply(before);
  });
  ucpActions.append(submitButton(), perfBack);
  ucpForm.append(ucpActions);
  ucpForm.addEventListener('submit', (e) => {
    e.preventDefault();
    perfApply(formValues(ucpControls));
  });
  const perfDetail = el('div', 'svc-hd perf-scope');
  const perfStatus = el('div', 'svc-hd');
  perfStatus.setAttribute('role', 'status');
  const perfResults = el('div', 'perf-results');
  ucpBody.append(ucpForm, perfDetail, perfStatus, perfResults);

  const bifrostBody = el('div', 'perf-view');
  bifrostBody.id = 'perf-bifrost-body';
  bifrostBody.append(el('p', 'perf-note', STRINGS.bifrostNote));
  const bifrostForm = el('form', 'svc-rt perf-form');
  bifrostForm.id = 'perf-bifrost-form';
  const bifrostDraft = { window: '1h', provider: 'all', end_time: '' };
  const { controls: bifrostControls, mounted: bifrostFields } = buildFilterForm(bifrostForm, [
    ['window', STRINGS.window, PERF_WINDOWS],
    ['provider', STRINGS.provider, BIFROST_PROVIDERS],
    ['end_time', STRINGS.endTime, null, STRINGS.endPlaceholder],
  ], bifrostDraft);
  const endTime = bifrostControls[2];
  endTime.maxLength = 20;
  endTime.title = STRINGS.endTitle;
  endTime.setAttribute('pattern', '[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z');
  const bifrostActions = el('div', 'svc-ft');
  const perfPin = kit.button(STRINGS.pin, '', '', () => {
    if (!pinUntil) return;
    endTime.value = pinUntil;
    loadBifrostPerf();
  });
  perfPin.disabled = true;
  bifrostActions.append(submitButton(), perfPin);
  bifrostForm.append(bifrostActions);
  bifrostForm.addEventListener('submit', (e) => {
    e.preventDefault();
    loadBifrostPerf();
  });
  const bifrostStatus = el('div', 'svc-hd');
  bifrostStatus.setAttribute('role', 'status');
  const bifrostResults = el('div', 'perf-results');
  bifrostResults.id = 'perf-bifrost-results';
  bifrostBody.append(bifrostForm, bifrostStatus, bifrostResults);
  root.append(intro, views, ucpBody, bifrostBody);

  // ── view switching and queries ──
  function perfSelect(key) {
    perfView = key;
    ucpBody.hidden = key !== 'ucp';
    bifrostBody.hidden = key !== 'bifrost';
    for (const b of viewButtons) b.setAttribute('aria-pressed', String(b.dataset.perfView === key));
    root.scrollTop = 0;
    if (key === 'bifrost') loadBifrostPerf();
    else perfApply(perfQuery);
  }

  function perfApply(next) {
    perfQuery = next;
    for (const control of ucpControls) control.value = next[control.name] || '';
    perfBack.hidden = !perfReturn;
    root.scrollTop = 0;
    perfDetail.hidden = !next.request_id;
    perfDetail.textContent = next.request_id ? STRINGS.requestScope(next.request_id) : '';
    const limit = next.request_id ? PERF_DRILL_ROWS : PERF_ROWS;
    return query('ucp', { ...next, limit: String(limit) }, limit);
  }

  function stopPerf() {
    kit.cancelObservation(OBS_KEY);
  }

  // ── UCP view rendering ──
  function pairs(items) {
    const list = el('dl', 'perf-pairs');
    for (const [label, value] of items) {
      const pair = el('div');
      pair.append(el('dt', '', label), el('dd', '', value));
      list.append(pair);
    }
    return list;
  }

  function summary(s, kind) {
    const n = (key) => perfNumber(s[key], perfInt);
    const rate = (key) => perfNumber(s[key], perfThroughput);
    const basis = kind === 'request' ? 'request' : 'attempt';
    const totals = pairs([
      [STRINGS.samples[basis], n('samples')],
      [STRINGS.outcomes, ['success', 'error', 'cancelled', 'partial'].map(n).join(' / ')],
      ...(basis === 'request' ? [[STRINGS.attempts, n('attempts')]] : []),
      [STRINGS.rate[basis], rate('requests_per_s')],
      [STRINGS.outputTokens, STRINGS.outputTokensValue(n('output_tokens'), n('output_samples'), n('samples'))],
      [STRINGS.outputRate, rate('output_tokens_per_s')],
    ]);
    const table = kit.renderGrid({
      kind: 'table',
      className: 'perf-metrics',
      corner: STRINGS.metricHeader[0],
      columns: STRINGS.metricHeader.slice(1),
      rows: PERF_METRICS,
      rowHeader: ([, label, unit]) => STRINGS.metricLabel(label, unit),
      cell: ([key], col) => {
        const m = s.metrics?.[key] || {};
        return col === 'n' ? perfNumber(m.n, perfInt) : perfNumber(m[col]);
      },
    });
    const body = el('div', 'perf-summary');
    body.append(totals, table);
    return body;
  }

  // A <details> whose body is built on first expansion only.
  function lazyDetails(title, fill) {
    const node = el('details');
    node.append(el('summary', '', title));
    let filled = false;
    node.addEventListener('toggle', () => {
      if (!node.open || filled) return;
      filled = true;
      fill(node);
    });
    return node;
  }

  function groups(rows, kind) {
    const node = section(STRINGS.groupsTitle);
    const list = el('div', 'perf-groups');
    for (const row of rows) {
      const label = PERF_DIMENSIONS.map(([k, title]) => STRINGS.dimension(title, perfValue(row[k]))).join(' · ');
      list.append(lazyDetails(STRINGS.groupLabel(label, perfNumber(row.samples, perfInt)), (group) => {
        group.append(summary(row, kind));
        const dims = PERF_DIMENSIONS.filter(([k]) => typeof row[k] === 'string' && row[k]);
        if (dims.length) {
          group.append(kit.button(STRINGS.groupFilter, '', '', () => perfApply({
            ...perfQuery, ...Object.fromEntries(dims.map(([k]) => [k, row[k]])),
          })));
        }
      }));
    }
    node.append(list);
    return node;
  }

  function rowFields(row, attempts) {
    const f = STRINGS.field;
    return [
      [f.requestId, row.request_id], [f.path, row.path], [f.httpStatus, row.http_status],
      ...PERF_DIMENSIONS.map(([key, label]) => [label, row[key]]),
      [f.effort, row.effort], [f.role, row.role], [f.mode, row.mode], [f.transport, row.transport],
      [f.clientStream, row.client_stream], [f.upstreamStream, row.upstream_stream],
      ...(attempts
        ? [[f.attemptNo, row.attempt_no], [f.headersMs, row.headers_ms],
          [f.lastContentMs, row.last_content_ms], [f.terminalMs, row.terminal_ms]]
        : [[f.attempts, row.attempts], [f.failures, row.failures]]),
      ...PERF_METRICS.map(([key, label, unit]) => [STRINGS.metricLabel(label, unit), row[key]]),
      [f.outputTokens, row.output_tokens],
    ];
  }

  function recent(rows, kind, limit) {
    const attempts = kind === 'attempt';
    const node = section(attempts ? STRINGS.recent.attempt : STRINGS.recent.request);
    node.append(el('p', 'perf-note', STRINGS.recentNote(perfNumber(rows.length, perfInt), limit)));
    for (const row of rows) {
      const context = [row.route, row.channel, row.candidate, row.model].filter(Boolean).join(' · ');
      const status = PERF_STATUS[row.status] || perfValue(row.status);
      const time = Number.isFinite(row.total_ms) ? STRINGS.ms(perfNumber(row.total_ms)) : '—';
      const ordinal = attempts && Number.isFinite(row.attempt_no) ? STRINGS.ordinal(perfNumber(row.attempt_no, perfInt)) : '';
      const tail = context ? ` · ${context}` : '';
      node.append(lazyDetails(`${perfTime(row.at)} · ${status} · ${time}${ordinal}${tail}`, (detail) => {
        detail.append(pairs(rowFields(row, attempts).map(([label, x]) => [label, perfValue(x)])));
        if (typeof row.route === 'string' && row.route && typeof row.candidate === 'string' && row.candidate) {
          const off = kit.button(STRINGS.disable, '', '', () => { void disableFromRecord(row, off); });
          detail.append(off);
        }
        if (!attempts && typeof row.request_id === 'string' && row.request_id) {
          detail.append(kit.button(STRINGS.drill, '', '', () => {
            perfReturn = { ...perfQuery };
            // Failed candidates must stay visible: keep only the window and the request ID.
            perfApply({ window: perfQuery.window, kind: 'attempt', request_id: row.request_id });
          }));
        }
      }));
    }
    return node;
  }

  // A record names the requested route; a fallback attempt's candidate lives in another route, so
  // the route that actually holds the candidate is looked up before anything is written.
  async function disableFromRecord(row, btn) {
    const res = await api.getJson('/api/ucp/routes');
    if (kit.isAuth(res)) return;
    const groups = res.ok && Array.isArray(res.data?.routes) ? res.data.routes : null;
    if (!groups) {
      kit.flash(btn, STRINGS.routesUnavailable, 2500);
      return;
    }
    const holders = groups.filter((g) => (g.models || []).some((m) => m.model === row.candidate)).map((g) => g.route);
    const target = holders.includes(row.route) ? row.route : holders.length === 1 ? holders[0] : null;
    if (!target) {
      kit.flash(btn, holders.length ? STRINGS.disableAmbiguous(holders) : STRINGS.disableGone, 4000);
      return;
    }
    const held = groups.find((g) => g.route === target).models.find((m) => m.model === row.candidate);
    if (held.enabled === false) {
      kit.flash(btn, STRINGS.alreadyOff(target), 3000);
      return;
    }
    const data = await kit.postAction('/api/ucp/routes/enabled', { route: target, model: row.candidate, enabled: false },
      btn, { confirm: STRINGS.disableAsk(target, row.candidate) });
    if (!data) return;
    btn.textContent = data.live === true ? STRINGS.disabledLive(target) : STRINGS.disabledPending;
    btn.disabled = true;
  }

  function ucpFailure(res, d) {
    if (res.status === 503 && d?.error === 'busy') return [STRINGS.busy, false];
    if (res.status === 503 && d?.error === 'not_ready') return [STRINGS.notReady, false];
    const why = kit.isAuth(res) ? STRINGS.whyAuth
      : res.status === 400 ? STRINGS.whyBadFilter
        : res.status === 504 ? STRINGS.whyTimeout
          : res.kind === 'network' ? STRINGS.whyNet
            : STRINGS.whyDown;
    return [STRINGS.unavailable(why), true];
  }

  const queries = {
    ucp: { path: '/api/ucp/perf', status: perfStatus, results: perfResults, loading: STRINGS.loadingUcp, paint: paintUcp },
    bifrost: { path: '/api/ucp/perf/bifrost', status: bifrostStatus, results: bifrostResults, loading: STRINGS.loadingBifrost, paint: paintBifrost },
  };

  function query(key, values, limit) {
    const { path, status, results, loading, paint } = queries[key];
    status.classList.remove('err');
    status.textContent = loading;
    results.replaceChildren();
    return kit.observe(OBS_KEY, ({ signal }) => api.getJson(`${path}?${new URLSearchParams(values)}`,
      { cache: 'no-store', signal, timeoutMs: PERF_TIMEOUT_MS }), (res) => paint(res, res.data, limit));
  }

  function paintUcp(res, d, limit) {
    if (!res.ok || d?.available !== true) {
      const [text, isError] = ucpFailure(res, d);
      if (isError) perfStatus.classList.add('err');
      perfStatus.textContent = text;
      return;
    }
    const kind = d.kind === 'attempt' ? 'attempt' : 'request';
    const overview = section(STRINGS.overview[kind]);
    const queue = d.queue || {};
    const q = (k) => perfNumber(queue[k], perfInt);
    perfStatus.textContent = STRINGS.range(`${perfTime(d.since)} — ${perfTime(d.until)}`, perfTime(d.recording_since));
    overview.append(el('p', 'perf-note', STRINGS.queue(q('depth'), q('capacity'), q('dropped'))));
    overview.append(summary(d.summary, d.kind), el('p', 'perf-note', STRINGS.summaryNote));
    if (d.summary.samples === 0) overview.append(el('p', 'perf-empty', STRINGS.noSamples));
    perfResults.append(overview);
    if (d.groups?.length) perfResults.append(groups(d.groups, d.kind));
    if (d.rows?.length) perfResults.append(recent(d.rows, d.kind, limit));
  }

  // ── Bifrost view ──
  function nativeTable(title, buckets, columns, note) {
    const node = section(title);
    node.append(el('p', 'perf-note', note));
    if (!buckets.length) {
      node.append(el('p', 'perf-empty', STRINGS.nativeEmpty));
      return node;
    }
    const table = kit.renderGrid({
      kind: 'table',
      className: 'perf-metrics perf-native-table',
      ariaLabel: title,
      corner: STRINGS.bucketStart,
      columns: columns.map(([key, label, format]) => ({ key, label, format })),
      rows: buckets,
      rowHeader: (bucket, th) => {
        const stamp = isoOrNull(bucket.timestamp);
        const tag = el('time', '', stamp ? `${stamp.slice(5, 10)} ${stamp.slice(11, 16)}` : '—');
        if (stamp) {
          tag.setAttribute('datetime', stamp);
          th.title = stamp;
        }
        return tag;
      },
      cell: (bucket, { key, format }, td) => {
        const value = bucket[key];
        const noLatency = key.endsWith('_latency') && bucket.total_requests === 0;
        if (Number.isFinite(value)) td.title = String(value);
        return noLatency ? '—' : perfNumber(value, format);
      },
    });
    node.append(table);
    return node;
  }

  function loadBifrostPerf() {
    perfPin.disabled = true;
    pinUntil = null;
    return query('bifrost', formValues(bifrostControls));
  }

  function paintBifrost(res, d) {
    if (!res.ok || d?.available !== true) {
      bifrostStatus.classList.add('err');
      bifrostStatus.textContent = STRINGS.bifrostUnavailable(res.status === 400 ? STRINGS.bifrostBadQuery
        : res.status === 504 ? STRINGS.bifrostTimeout : STRINGS.bifrostDown);
      return;
    }
    const throughput = Array.isArray(d.throughput) ? d.throughput : [];
    const latency = Array.isArray(d.latency) ? d.latency : [];
    bifrostStatus.textContent = STRINGS.bifrostWindow(d.since, d.until, perfNumber(d.bucket_size_seconds, perfInt),
      d.provider === 'all' ? STRINGS.providerAll : d.provider);
    if ((throughput.length || latency.length)
        && !throughput.some((b) => b.total_requests > 0) && !latency.some((b) => b.total_requests > 0)) {
      bifrostResults.append(el('p', 'perf-empty', STRINGS.bifrostAllEmpty));
    }
    const [tps, completion, requests] = STRINGS.throughputCols;
    const [samples, avg, p90, p95, p99] = STRINGS.latencyCols;
    bifrostResults.append(
      nativeTable(STRINGS.throughputTitle, throughput, [
        ['tokens_per_second', tps, perfThroughput], ['total_completion_tokens', completion, perfInt],
        ['total_requests', requests, perfInt],
      ], STRINGS.throughputNote),
      nativeTable(STRINGS.latencyTitle, latency, [
        ['total_requests', samples, perfInt], ['avg_latency', avg], ['p90_latency', p90],
        ['p95_latency', p95], ['p99_latency', p99],
      ], STRINGS.latencyNote),
    );
    const until = isoOrNull(d.until)?.replace('.000Z', 'Z');
    if (until && until.length === 20) {
      pinUntil = until;
      perfPin.disabled = false;
    }
  }

  return {
    root,
    open() {
      stopPerf();
      perfSelect(perfView);
    },
    close() {
      stopPerf();
    },
    refresh() {
      perfSelect(perfView);
    },
    onVisibility() {},
    dispose() {
      stopPerf();
      ucpFields.dispose();
      bifrostFields.dispose();
    },
  };
}
