// Read the bridge/job snapshot only while visible. Starting or cancelling a job invalidates
// older reads; closing the tab does not cancel the server-owned job.
const STATUS_PATH = '/api/web-bridges';
const LOGIN_PATH = `${STATUS_PATH}/gw/login`;
const IDLE_POLL_MS = 15_000;
const STATUS_TIMEOUT_MS = 20_000;
const LOGIN_POLL_MS = 2_000;
// Cancellation can wait for the login child and then for the cleanup command.
const CANCEL_TIMEOUT_MS = 80_000;

const STRINGS = Object.freeze({
  login: '用 Camoufox 重新登录',
  cancel: '取消登录',
  loading: '正在读取账号状态…',
  unavailable: '暂时无法读取账号状态',
  unreachable: 'Gemini Web 无法连接',
  empty: '没有账号',
  unknown: '账号',
  failed: '登录操作失败',
  done: '登录已完成',
  jobFailed: '登录未完成',
  cancelling: '正在取消…',
  cleanupPending: '清理未完成',
  hint: '在下方点击「账号」→「添加账号」→「浏览器登录」，再在实时画面中登录 Google；面板会自动导入并关闭助手。',
});
const ACCOUNT_STATES = Object.freeze({
  ready: ['就绪', 'ok'],
  initializing: ['初始化中', 'wait'],
  cooldown: ['冷却中', 'half'],
  auth_required: ['需重新登录', 'warn'],
  unavailable: ['不可用', 'warn'],
  disabled: ['已停用', 'wait'],
});
const PHASES = Object.freeze({
  starting: '正在启动登录助手',
  helper_ready: '登录助手已就绪',
  waiting_login: '等待登录',
  importing: '正在导入会话',
  verifying: '正在验证',
  cleanup: '正在关闭登录助手',
});

export function createWebBridgeStatus(kit, { onHelperView }) {
  const { el, button, clipped } = kit;
  const root = el('section', 'cp-web-bridge');
  const row = el('div', 'cp-bridge-row');
  const accounts = el('div', 'cp-bridge-accounts');
  const job = el('span', 'cp-bridge-job');
  const hint = el('div', 'cp-bridge-hint', STRINGS.hint);
  job.setAttribute('role', 'status');
  const start = button(STRINGS.login, '', '', () => void action(false));
  const cancel = button(STRINGS.cancel, '', '', () => void action(true));
  root.append(row, hint);
  row.append(accounts, job, start, cancel);
  root.hidden = true;

  let opened = false;
  let visible = false;
  let disposed = false;
  let read = null;
  let timer = null;
  let writing = false;
  let bridge = null;
  let login = null;
  let error = '';
  let fresh = false;
  let actionError = '';

  function paint() {
    if (!opened) return;
    accounts.textContent = '';
    const states = Array.isArray(bridge?.accounts) ? bridge.accounts : [];
    if (!fresh || error || !bridge?.reachable || !states.length) {
      const text = error || (!fresh ? STRINGS.loading : bridge.reachable ? STRINGS.empty : STRINGS.unreachable);
      accounts.appendChild(clipped('span', `cp-bridge-badge ${error || bridge?.reachable === false ? 'warn' : 'wait'}`,
        text, bridge?.error));
    }
    if (fresh && !error) {
      for (const account of states) {
        const key = account.needs_login ? 'auth_required' : account.state;
        const [state, tone] = Object.hasOwn(ACCOUNT_STATES, key) ? ACCOUNT_STATES[key] : ACCOUNT_STATES.unavailable;
        accounts.appendChild(clipped('span', `cp-bridge-badge ${tone}`,
          `${account.label || account.id || STRINGS.unknown} · ${state}`, account.detail));
      }
    }
    const running = login?.state === 'running';
    const cleanup = login?.cleanup_pending === true;
    const helper = fresh && running && login.url_hint === 'gwlogin' &&
      (login.phase === 'helper_ready' || login.phase === 'waiting_login');
    // A finished job's own message already states the outcome; the generic label is a fallback.
    const phase = running ? PHASES[login.phase] ?? PHASES.starting : cleanup ? STRINGS.cleanupPending :
      login?.message ? '' : login?.state === 'done' ? STRINGS.done : login?.state === 'failed' ? STRINGS.jobFailed : '';
    const text = [phase, login?.message].filter(Boolean).join(' · ');
    const message = writing ? (running || cleanup ? STRINGS.cancelling : PHASES.starting) : actionError || text;
    if (job.textContent !== message) job.textContent = message;
    job.hidden = !message;
    job.classList.toggle('warn', !!actionError || cleanup || login?.state === 'failed');
    start.hidden = running || cleanup || bridge?.login_supported === false;
    start.disabled = writing || !bridge?.login_supported;
    cancel.hidden = !running && !cleanup;
    cancel.disabled = writing;
    hint.hidden = !helper;
    onHelperView(helper);
  }

  function stopRead() {
    kit.cancel(timer);
    timer = null;
    read?.abort();
    read = null;
  }

  async function poll() {
    if (!visible || writing || read) return;
    kit.cancel(timer);
    timer = null;
    const ctl = new AbortController();
    read = ctl;
    try {
      const res = await kit.api.getJson(STATUS_PATH, { signal: ctl.signal, cache: 'no-store', timeoutMs: STATUS_TIMEOUT_MS });
      if (ctl.signal.aborted || kit.isAuth(res)) return;
      const current = res.ok && Array.isArray(res.data?.bridges) && res.data.bridges.find((b) => b?.id === 'gw');
      if (current) {
        bridge = current;
        login = current.login;
        fresh = true;
        error = '';
      } else {
        error = kit.replyText(res, STRINGS.unavailable);
      }
      paint();
    } finally {
      if (read === ctl) {
        read = null;
        if (visible && !writing) timer = kit.later(poll, login?.state === 'running' ? LOGIN_POLL_MS : IDLE_POLL_MS);
      }
    }
  }

  async function action(cancelling) {
    if (!visible || (cancelling ? cancel.hidden || cancel.disabled : start.hidden || start.disabled)) return;
    writing = true;
    actionError = '';
    stopRead();
    paint();
    try {
      const res = cancelling
        ? await kit.api.postJson(`${LOGIN_PATH}/cancel`, {}, { timeoutMs: CANCEL_TIMEOUT_MS })
        : await kit.api.postJson(LOGIN_PATH, {});
      if (disposed) return;
      if (res.data?.login) {
        login = res.data.login;
        fresh = true;
      }
      // If another window started a job, the next GET supplies its authoritative phase.
      if (!res.ok && !res.data?.login?.cleanup_pending && res.status !== 409 && !kit.isAuth(res)) {
        actionError = res.data?.login?.message || kit.replyText(res, STRINGS.failed);
      }
    } finally {
      writing = false;
      if (!disposed) {
        paint();
        void poll();
      }
    }
  }

  function onVisibility(showing) {
    visible = opened && showing;
    if (visible) void poll();
    else stopRead();
  }

  function close() {
    if (!opened) return;
    opened = false;
    root.hidden = true;
    onVisibility(false);
    // Keep the known controls while refreshing, but do not reopen a cached helper iframe.
    fresh = false;
    error = actionError = '';
  }

  return {
    root,
    open() {
      if (opened || disposed) return;
      opened = true;
      root.hidden = false;
      paint();
      onVisibility(!kit.pageHidden());
    },
    close,
    refresh: poll,
    onVisibility,
    dispose() {
      close();
      disposed = true;
    },
  };
}
