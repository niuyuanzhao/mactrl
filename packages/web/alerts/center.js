import { formatRelativeTime } from '../files/sessions.js';
import { bindAnchoredPanel, reconcileKeyed } from '../shared/ui.js';
import { createAlertsController } from './controller.js';
import { alertBadge } from './model.js';

const T = Object.freeze({
  title: '服务通知', close: '关闭', warning: '预警', critical: '严重',
  empty: '当前没有服务通知', loading: '正在读取服务通知…', unavailable: '无法读取服务通知，将自动重试',
  stale: '暂时无法刷新，以下为上次结果', history: '最近已恢复',
  ack: '知道了', acknowledged: '已知晓', ackFailed: '未能确认此通知，请重试',
  actionFailed: '无法打开对应的服务页面',
  badge: ({ count, severity, acknowledged }) => count
    ? `服务通知：${count} 条未恢复${severity === 'critical' ? '，含严重告警' : ''}${acknowledged ? `，${acknowledged} 条已知晓` : ''}`
    : '服务通知',
  since: (when) => `${when}出现`, recovered: (when) => `${when}恢复`,
  newCritical: ([first, ...others]) => `${T.critical}服务告警：${first.title}${others.length ? `，另有 ${others.length} 条` : ''}`,
});

/** Mount the service alert center dialog with keyed alert lists and anchored panel lifecycle. */
export function mountServiceAlerts({
  trigger, document: doc, window: win, api, listen, position, openPanel, notify,
  setTimer, clearTimer, now = Date.now,
}) {
  const el = (tag, cls, text = '') => Object.assign(doc.createElement(tag), { className: cls, textContent: text });
  const btn = (text, cls = '') => Object.assign(el('button', `ws-btn ctl-sm ${cls}`, text), { type: 'button' });

  const count = trigger.querySelector('[data-alert-count]');
  const menu = el('section', 'ws-menu svc-alert-menu');
  menu.id = 'service-alert-center';
  menu.hidden = true;
  menu.setAttribute('role', 'dialog');
  menu.setAttribute('aria-labelledby', 'service-alert-title');
  const header = el('header', 'svc-alert-header');
  const heading = Object.assign(el('h2', '', T.title), { id: 'service-alert-title' });
  const close = btn('×', 'ws-icon-btn');
  close.setAttribute('aria-label', T.close);
  header.append(heading, close);
  const status = el('p', 'svc-alert-status', T.loading);
  status.setAttribute('role', 'status');
  const activeList = el('ul', 'svc-alert-list');
  const history = el('details', 'svc-alert-history');
  const historyLabel = el('summary', '', T.history);
  const historyList = el('ul', 'svc-alert-list');
  history.append(historyLabel, historyList);
  menu.append(header, status, activeList, history);
  doc.getElementById('workspace-root').appendChild(menu);

  let snapshot = { active: [], history: [], loaded: false, stale: false };
  const controller = createAlertsController({
    api, isVisible: () => !doc.hidden, onState: paint, onCritical: (a) => notify(T.newCritical(a)),
    setTimer, clearTimer, now,
  });

  if (!doc.defaultView && win) doc.defaultView = win;
  const panel = bindAnchoredPanel({
    trigger, panel: menu,
    placement: typeof position === 'function' ? () => { position(trigger, menu); return {}; } : undefined,
    onShow: () => { history.open = false; paint(snapshot); position?.(trigger, menu); close.focus(); void controller.refresh(); },
    returnFocus: (b) => b.focus(),
  });

  const slots = new WeakMap();
  const cols = { active: null, history: null };

  function createRow(entry) {
    const node = el('li', 'svc-alert-row');
    const mark = el('span', 'svc-alert-mark');
    const title = el('strong', '');
    const age = el('span', 'svc-alert-age');
    const top = el('div', 'svc-alert-row-heading');
    top.append(mark, title, age);
    const detail = el('p', 'svc-alert-detail');
    const actions = el('div', 'svc-alert-actions');
    node.append(top, detail);
    slots.set(node, { mark, title, age, detail, actions, openBtn: null, ackBtn: null, entry });
    return node;
  }

  function patchRow(node, entry) {
    const { alert, when, resolved } = entry;
    const s = slots.get(node);
    s.entry = entry;
    node.dataset.alertId = alert.id;
    node.dataset.severity = alert.severity;
    const acked = !resolved && alert.acked_at != null;
    node.classList.toggle('svc-alert-acknowledged', acked);
    const sev = T[alert.severity];
    if (s.mark.textContent !== sev) s.mark.textContent = sev;
    if (acked) { s.mark.setAttribute('aria-label', `${sev}，${T.acknowledged}`); s.mark.title = T.acknowledged; }
    else { s.mark.removeAttribute('aria-label'); s.mark.title = ''; }
    if (s.title.textContent !== alert.title) s.title.textContent = alert.title;
    if (s.age.textContent !== when) s.age.textContent = when;
    if (s.detail.textContent !== alert.detail) s.detail.textContent = alert.detail;
    if (resolved) { s.actions.remove(); return; }
    const { action } = alert;
    const hasPanel = Boolean(action?.kind === 'panel' && action.tab && action.label);
    if (hasPanel) {
      if (!s.openBtn) {
        const b = btn(action.label);
        b.dataset.alertControl = 'panel';
        b.addEventListener('click', () => { if (openPanel(s.entry.alert.action.tab)) panel.hide(); else notify(T.actionFailed); });
        s.openBtn = b;
        s.actions.prepend(b);
      } else if (s.openBtn.textContent !== action.label) s.openBtn.textContent = action.label;
    } else if (s.openBtn) { s.openBtn.remove(); s.openBtn = null; }
    if (!acked) {
      if (!s.ackBtn) {
        const b = btn(T.ack, 'svc-alert-ack');
        b.dataset.alertControl = 'ack';
        b.addEventListener('click', async () => {
          if (b.disabled) return;
          const restore = doc.activeElement === b;
          b.disabled = true;
          const ok = await controller.acknowledge(s.entry.alert.id, s.entry.alert.since);
          b.disabled = false;
          if (!ok) notify(T.ackFailed);
          if (restore && !menu.hidden && doc.activeElement === doc.body && b.isConnected) b.focus();
        });
        s.ackBtn = b;
        s.actions.appendChild(b);
      }
    } else if (s.ackBtn) {
      const wasFocused = doc.activeElement === s.ackBtn;
      s.ackBtn.remove(); s.ackBtn = null;
      if (wasFocused && !menu.hidden) (s.openBtn ?? close).focus();
    }
    if (s.actions.childNodes.length) { if (s.actions.parentNode !== node) node.appendChild(s.actions); }
    else s.actions.remove();
  }

  function paintList(list, alerts, resolved) {
    const at = now();
    const focused = doc.activeElement;
    const fRow = focused?.closest?.('[data-alert-id]');
    const restore = Boolean(fRow && list.contains(fRow));
    const entries = alerts.map((a) => {
      const t = formatRelativeTime(resolved ? a.resolved_at : a.since, at);
      return { id: `${a.id}\0${a.since}`, alert: a, when: t ? (resolved ? T.recovered(t) : T.since(t)) : '', resolved };
    });
    cols[resolved ? 'history' : 'active'] = reconcileKeyed(list, entries, { create: createRow, patch: patchRow });
    if (restore && (!focused?.isConnected || doc.activeElement === doc.body)) {
      const item = [...list.children].find((n) => n.dataset?.alertId === fRow.dataset.alertId);
      (item?.querySelector(`[data-alert-control="${focused.dataset.alertControl}"]`) ?? item?.querySelector('button') ?? close).focus();
    }
  }

  function paint(next) {
    snapshot = next;
    const badge = alertBadge(next.active);
    trigger.dataset.severity = badge.severity;
    trigger.classList.toggle('svc-alert-acknowledged', badge.count > 0 && badge.acknowledged === badge.count);
    trigger.classList.toggle('svc-alert-stale', next.stale);
    const badgeText = badge.count ? String(badge.count) : '';
    if (count.textContent !== badgeText) count.textContent = badgeText;
    if (count.hidden !== !badge.count) count.hidden = !badge.count;
    const tip = next.stale ? `${T.badge(badge)} · ${next.loaded ? T.stale : T.unavailable}` : T.badge(badge);
    trigger.title = tip;
    trigger.setAttribute('aria-label', tip);
    if (menu.hidden) return;
    const msg = next.stale ? (next.loaded ? T.stale : T.unavailable) : !next.loaded ? T.loading : badge.count ? '' : T.empty;
    if (status.textContent !== msg) status.textContent = msg;
    status.hidden = !msg;
    paintList(activeList, next.active, false);
    history.hidden = !next.history.length;
    historyLabel.textContent = `${T.history} · ${next.history.length}`;
    paintList(historyList, next.history, true);
  }

  function open() {
    if (!panel.open) panel.show();
    else { paint(snapshot); position?.(trigger, menu); close.focus(); void controller.refresh(); }
  }

  trigger.hidden = false;
  paint(snapshot);
  listen(close, 'click', () => panel.hide());
  listen(win, 'focus', controller.refresh);
  listen(doc, 'visibilitychange', controller.refresh);
  void controller.refresh();
  return {
    open,
    dispose() { panel.dispose(); cols.active?.dispose(); cols.history?.dispose(); controller.dispose(); menu.remove(); trigger.hidden = true; },
  };
}
