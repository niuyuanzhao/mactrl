import { formatRelativeTime } from '../files/sessions.js';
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

export function mountServiceAlerts({
  trigger, document: doc, window: win, api, listen, position, openPanel, notify,
  setTimer, clearTimer, now = Date.now,
}) {
  function el(tag, className, text = '') {
    const node = doc.createElement(tag);
    node.className = className;
    node.textContent = text;
    return node;
  }
  function button(text, className = '') {
    const node = el('button', `ws-btn ctl-sm ${className}`, text);
    node.type = 'button';
    return node;
  }

  const count = trigger.querySelector('[data-alert-count]');
  const menu = el('section', 'ws-menu svc-alert-menu');
  menu.id = 'service-alert-center';
  menu.hidden = true;
  menu.setAttribute('role', 'dialog');
  menu.setAttribute('aria-labelledby', 'service-alert-title');
  const header = el('header', 'svc-alert-header');
  const heading = el('h2', '', T.title);
  heading.id = 'service-alert-title';
  const close = button('×', 'ws-icon-btn');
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
    api, isVisible: () => !doc.hidden, onState: paint, onCritical: (alerts) => notify(T.newCritical(alerts)),
    setTimer, clearTimer, now,
  });

  function hide(returnFocus = false) {
    menu.hidden = true;
    trigger.setAttribute('aria-expanded', 'false');
    if (returnFocus) trigger.focus();
  }

  function row(alert, when, resolved) {
    const node = el('li', 'svc-alert-row');
    node.dataset.alertId = alert.id;
    node.dataset.severity = alert.severity;
    const acknowledged = !resolved && alert.acked_at != null;
    const mark = el('span', 'svc-alert-mark', T[alert.severity]);
    if (acknowledged) {
      node.classList.add('svc-alert-acknowledged');
      mark.setAttribute('aria-label', `${T[alert.severity]}，${T.acknowledged}`);
      mark.title = T.acknowledged;
    }
    const top = el('div', 'svc-alert-row-heading');
    top.append(mark, el('strong', '', alert.title), el('span', 'svc-alert-age', when));
    node.append(top, el('p', 'svc-alert-detail', alert.detail));
    if (resolved) return node;
    const actions = el('div', 'svc-alert-actions');
    const { action } = alert;
    if (action?.kind === 'panel' && typeof action.tab === 'string' && action.tab
        && typeof action.label === 'string' && action.label) {
      const open = button(action.label);
      open.dataset.alertControl = 'panel';
      open.addEventListener('click', () => {
        if (openPanel(action.tab)) hide();
        else notify(T.actionFailed);
      });
      actions.appendChild(open);
    }
    if (!acknowledged) {
      const ack = button(T.ack, 'svc-alert-ack');
      ack.dataset.alertControl = 'ack';
      ack.addEventListener('click', async () => {
        if (ack.disabled) return;
        const restoreFocus = doc.activeElement === ack;
        ack.disabled = true;
        const ok = await controller.acknowledge(alert.id, alert.since);
        ack.disabled = false;
        if (!ok) notify(T.ackFailed);
        if (restoreFocus && !menu.hidden && doc.activeElement === doc.body && ack.isConnected) ack.focus();
      });
      actions.appendChild(ack);
    }
    if (actions.childNodes.length) node.appendChild(actions);
    return node;
  }

  function paintList(list, alerts, resolved) {
    const at = now();
    const rows = alerts.map((alert) => {
      const time = formatRelativeTime(resolved ? alert.resolved_at : alert.since, at);
      return [alert, time ? (resolved ? T.recovered(time) : T.since(time)) : ''];
    });
    // Ignore heartbeat-only fields so the keyboard target and scroll position survive polls.
    const key = JSON.stringify(rows.map(([a, time]) => [a.id, a.since, a.severity, a.title, a.detail, a.acked_at != null, a.action, time]));
    if (key === list.dataset.rendered) return;
    const focused = doc.activeElement;
    const focusedRow = focused?.closest('[data-alert-id]');
    const restore = focusedRow && list.contains(focusedRow);
    const next = rows.map(([alert, time]) => row(alert, time, resolved));
    list.replaceChildren(...next);
    list.dataset.rendered = key;
    if (restore) {
      const item = next.find((node) => node.dataset.alertId === focusedRow.dataset.alertId);
      const target = item?.querySelector(`[data-alert-control="${focused.dataset.alertControl}"]`)
        ?? item?.querySelector('button') ?? close;
      target.focus();
    }
  }

  function paint(next) {
    snapshot = next;
    const badge = alertBadge(next.active);
    const dimmed = badge.count > 0 && badge.acknowledged === badge.count;
    trigger.dataset.severity = badge.severity;
    trigger.classList.toggle('svc-alert-acknowledged', dimmed);
    trigger.classList.toggle('svc-alert-stale', next.stale);
    const badgeText = badge.count ? String(badge.count) : '';
    if (count.textContent !== badgeText) count.textContent = badgeText;
    // The shell observes header `hidden` mutations for layout; avoid a relayout on every poll.
    if (count.hidden !== !badge.count) count.hidden = !badge.count;
    const tip = next.stale ? `${T.badge(badge)} · ${next.loaded ? T.stale : T.unavailable}` : T.badge(badge);
    trigger.title = tip;
    trigger.setAttribute('aria-label', tip);
    if (menu.hidden) return;
    const message = next.stale ? (next.loaded ? T.stale : T.unavailable)
      : !next.loaded ? T.loading : badge.count ? '' : T.empty;
    if (status.textContent !== message) status.textContent = message;
    status.hidden = !message;
    paintList(activeList, next.active, false);
    history.hidden = !next.history.length;
    historyLabel.textContent = `${T.history} · ${next.history.length}`;
    paintList(historyList, next.history, true);
  }

  function open() {
    if (menu.hidden) {
      menu.hidden = false;
      history.open = false;
      trigger.setAttribute('aria-expanded', 'true');
    }
    paint(snapshot);
    position(trigger, menu);
    close.focus();
    // A just-raised alert may predate the next poll; share any GET already in flight.
    void controller.refresh();
  }

  trigger.hidden = false;
  paint(snapshot);
  listen(trigger, 'click', () => { if (menu.hidden) open(); else hide(true); });
  listen(close, 'click', () => hide(true));
  listen(doc, 'pointerdown', (event) => {
    if (!menu.hidden && !trigger.contains(event.target) && !menu.contains(event.target)) hide();
  }, true);
  listen(doc, 'keydown', (event) => {
    if (menu.hidden || event.key !== 'Escape') return;
    event.preventDefault();
    hide(true);
  }, true);
  listen(win, 'resize', () => position(trigger, menu));
  // Phone panes can move the trigger between headers; capture any header scroll.
  listen(doc, 'scroll', (event) => {
    if (!menu.hidden && event.target?.contains?.(trigger)) position(trigger, menu);
  }, true);
  listen(win, 'focus', controller.refresh);
  listen(doc, 'visibilitychange', controller.refresh);
  void controller.refresh();
  return {
    open,
    dispose() {
      controller.dispose();
      menu.remove();
      trigger.hidden = true;
    },
  };
}
