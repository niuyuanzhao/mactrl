// UCP performance page of the control panel: the UCP request-trace view (GET /api/ucp/perf) and
// the native Bifrost dashboard view (GET /api/ucp/perf/bifrost). Tables are built from DOM nodes;
// nothing polls. A new query, a view switch or close() aborts the request in flight, and a
// superseded response is never painted. A record row can skip its candidate in the route that holds
// it (GET /api/ucp/routes, then POST /api/ucp/routes/enabled after an inline confirmation).

const PERF_LOCALE = 'zh-CN';

const STRINGS = Object.freeze({
  title: 'UCP 性能',
  intro: '查 UCP 的请求链路，或切换到 Bifrost 原生口径对账。',
  viewsLabel: '性能数据来源',
  views: Object.freeze({ ucp: 'UCP 请求追踪', bifrost: 'Bifrost 同口径' }),
  ucpNote: '客户端计时从进入 UCP 到交给 ASGI 的最后一帧，不含 frontdoor 排队和客户端收取；上游尝试从实际发出计时。',
  window: '时间窗',
  kind: '统计口径',
  kinds: Object.freeze({ request: '客户端请求', attempt: '上游尝试' }),
  filterPlaceholder: '全部（精确匹配）',
  submit: '查询 / 刷新',
  back: '返回上次查询',
  bifrostNote: '直接读取 Bifrost 原生 Dashboard。每桶吞吐＝输出 token ÷ 计入请求的耗时之和；可能包含内部调用和未经过 UCP 的请求。UCP 的路由、角色等筛选在这里不生效。',
  provider: 'Bifrost Provider',
  providerAll: '全部',
  endTime: '结束时间（UTC，可选）',
  endPlaceholder: '留空＝现在',
  endTitle: '格式：YYYY-MM-DDTHH:mm:ssZ',
  pin: '固定本次结束时间',
  requestScope: (id) => `仅查请求 ID：${id}`,
  loadingUcp: '正在查询 UCP 已落盘的记录…',
  busy: '查询池忙，请稍后重试。',
  notReady: '查询服务正在启动，请稍后重试。',
  unavailable: (why) => `UCP 性能数据不可用：${why}。`,
  whyAuth: '请重新登录',
  whyBadFilter: '筛选值无效或过长',
  whyTimeout: '查询超时',
  whyNet: '无法连接工作台',
  whyDown: 'UCP 或性能存储暂不可用',
  overview: Object.freeze({ request: '客户端请求汇总', attempt: '上游尝试汇总' }),
  range: (range, since) => `查询窗：${range}（本地时间） · 留存记录起点：${since}`,
  queue: (depth, capacity, dropped) => `UCP 写入队列：积压 ${depth} / ${capacity} · 丢样 ${dropped}`,
  summaryNote: 'n 为该指标的有效样本数；「—」表示缺测。首内容包括非空思考、工具调用或正文；首正文不算思考。整窗平均除以整个时间窗（包含空闲），不等于 Bifrost 吞吐。SSE 接收速率从 UCP 实际收到的首至末有效内容计算，只纳入有输出用量的完整上游流。用量可能包含思考 token；集中送出会推高接收速率，不能用它推断模型内部解码速度。',
  noSamples: '当前查询没有已落盘的样本。',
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
  groupFilter: '仅查此分组',
  recent: Object.freeze({ request: '最近客户端请求', attempt: '最近实际出站尝试' }),
  recentNote: (n, limit) => `显示 ${n} 条，明细最多 ${limit} 条；不限制上述汇总。`,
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
  disableAsk: (route, cand) => `在 ${route} 中停用 ${cand}？之后路由时直接跳过，直到在「模型」页点启用`,
  disableGone: '当前路由里已没有这个候选',
  disableAmbiguous: (routes) => `该候选在多条路由中（${routes.join('、')}），请到「模型」页逐条停用`,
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
    `原生 UTC 窗：${since} — ${until} · 每桶 ${width}s · Provider：${provider}`,
  bifrostAllEmpty: '当前时间窗没有 Bifrost 样本；下方 0 是原生空桶占位。',
  nativeEmpty: '当前时间窗没有 Bifrost 样本。',
  bucketStart: 'UTC 桶起点',
  throughputTitle: 'Bifrost 原生吞吐',
  throughputCols: Object.freeze(['吞吐 tok/s', '输出 tokens', '计入请求']),
  throughputNote: '按桶直接显示原生数值。计入请求为 0 的桶和有样本但输出为 0 的桶，可以用请求数区分。',
  latencyTitle: 'Bifrost 原生延迟（ms）',
  latencyCols: Object.freeze(['样本数', '平均', 'p90', 'p95', 'p99']),
  latencyNote: '这是延迟图自己的样本范围，不用吞吐图的请求数替代。',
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

  let perfQuery = { window: '1h', kind: 'request' };
  let perfView = 'ucp';
  let perfReturn = null;
  let perfFetch = null;
  let pinUntil = null;

  function section(title) {
    const node = el('section', 'svc-rt');
    node.append(el('h2', '', title));
    return node;
  }

  function field(form, key, title, choices, placeholder = STRINGS.filterPlaceholder) {
    const label = el('label');
    label.append(el('span', '', title));
    const input = el(choices ? 'select' : 'input');
    input.name = key;
    input.setAttribute('name', key);
    if (choices) {
      for (const [value, text] of choices) {
        const option = el('option', '', text);
        option.value = value;
        input.append(option);
      }
      input.value = choices[0][0];
    } else {
      input.type = 'text';
      input.maxLength = 256;
      input.placeholder = placeholder;
      input.autocomplete = 'off';
      input.spellcheck = false;
    }
    label.append(input);
    form.append(label);
    return input;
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
  const ucpControls = [
    field(ucpForm, 'window', STRINGS.window, PERF_WINDOWS),
    field(ucpForm, 'kind', STRINGS.kind, PERF_KINDS),
    ...PERF_FILTERS.map(([key, title]) => field(ucpForm, key, title)),
  ];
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
  const bifrostControls = [
    field(bifrostForm, 'window', STRINGS.window, PERF_WINDOWS),
    field(bifrostForm, 'provider', STRINGS.provider, BIFROST_PROVIDERS),
    field(bifrostForm, 'end_time', STRINGS.endTime, null, STRINGS.endPlaceholder),
  ];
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

  function perfApply(query) {
    perfQuery = query;
    for (const control of ucpControls) control.value = query[control.name] || '';
    perfBack.hidden = !perfReturn;
    root.scrollTop = 0;
    loadPerf();
  }

  function stopPerf() {
    if (perfFetch) perfFetch.abort();
    perfFetch = null;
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

  function headCell(text, scope) {
    const th = el('th', '', text);
    th.setAttribute('scope', scope);
    return th;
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
    const table = el('table', 'perf-metrics');
    const thead = el('thead');
    const header = el('tr');
    for (const name of STRINGS.metricHeader) header.append(headCell(name, 'col'));
    thead.append(header);
    const tbody = el('tbody');
    for (const [key, label, unit] of PERF_METRICS) {
      const m = s.metrics?.[key] || {};
      const tr = el('tr');
      tr.append(headCell(STRINGS.metricLabel(label, unit), 'row'), el('td', '', perfNumber(m.n, perfInt)));
      for (const p of ['p50', 'p90', 'p95']) tr.append(el('td', '', perfNumber(m[p])));
      tbody.append(tr);
    }
    table.append(thead, tbody);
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
    if (!await kit.askInline(btn, STRINGS.disableAsk(target, row.candidate))) return;
    const data = await kit.postAction('/api/ucp/routes/enabled', { route: target, model: row.candidate, enabled: false },
      btn, { busy: '…' });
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

  // The single in-flight query of the page: starting one aborts the previous one, and a reply
  // that is no longer current (switched away, closed or superseded) resolves to null.
  async function currentJson(path, status, results) {
    stopPerf();
    const ctl = new AbortController();
    perfFetch = ctl;
    status.classList.remove('err');
    results.replaceChildren();
    const res = await api.getJson(path, { cache: 'no-store', signal: ctl.signal, timeoutMs: PERF_TIMEOUT_MS });
    if (perfFetch !== ctl) return null;
    perfFetch = null;
    return { res, d: res.data && typeof res.data === 'object' ? res.data : null };
  }

  async function loadPerf() {
    const limit = perfQuery.request_id ? PERF_DRILL_ROWS : PERF_ROWS;
    const params = new URLSearchParams({ ...perfQuery, limit: String(limit) });
    perfDetail.hidden = !perfQuery.request_id;
    perfDetail.textContent = perfQuery.request_id ? STRINGS.requestScope(perfQuery.request_id) : '';
    perfStatus.textContent = STRINGS.loadingUcp;
    const got = await currentJson(`/api/ucp/perf?${params}`, perfStatus, perfResults);
    if (!got) return;
    const { res, d } = got;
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
    const table = el('table', 'perf-metrics perf-native-table');
    table.setAttribute('aria-label', title);
    const thead = el('thead');
    const head = el('tr');
    for (const label of [STRINGS.bucketStart, ...columns.map(([, label]) => label)]) head.append(headCell(label, 'col'));
    thead.append(head);
    const tbody = el('tbody');
    for (const bucket of buckets) {
      const row = el('tr');
      const stamp = isoOrNull(bucket.timestamp);
      const time = headCell('', 'row');
      const tag = el('time', '', stamp ? `${stamp.slice(5, 10)} ${stamp.slice(11, 16)}` : '—');
      if (stamp) {
        tag.setAttribute('datetime', stamp);
        time.title = stamp;
      }
      time.append(tag);
      row.append(time);
      for (const [key, , format] of columns) {
        const value = bucket[key];
        const noLatency = key.endsWith('_latency') && bucket.total_requests === 0;
        const cell = el('td', '', noLatency ? '—' : perfNumber(value, format));
        if (Number.isFinite(value)) cell.title = String(value);
        row.append(cell);
      }
      tbody.append(row);
    }
    table.append(thead, tbody);
    node.append(table);
    return node;
  }

  async function loadBifrostPerf() {
    const params = new URLSearchParams(formValues(bifrostControls));
    bifrostStatus.textContent = STRINGS.loadingBifrost;
    perfPin.disabled = true;
    pinUntil = null;
    const got = await currentJson(`/api/ucp/perf/bifrost?${params}`, bifrostStatus, bifrostResults);
    if (!got) return;
    const { res, d } = got;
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
    },
  };
}
