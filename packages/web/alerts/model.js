export function alertBadge(active) {
  return {
    count: active.length,
    severity: active.some((alert) => alert.severity === 'critical') ? 'critical' : active.length ? 'warning' : 'neutral',
    acknowledged: active.filter((alert) => alert.acked_at != null).length,
  };
}

export function sortAlerts(alerts, resolved = false) {
  if (resolved) return [...alerts].sort((a, b) => b.resolved_at - a.resolved_at);
  return [...alerts].sort((a, b) => Number(b.severity === 'critical') - Number(a.severity === 'critical') || b.since - a.since);
}
