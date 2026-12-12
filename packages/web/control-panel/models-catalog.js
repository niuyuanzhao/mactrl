// Route-editor catalog logic for the UCP models page: candidate name parsing, the per-cell effort
// table codec (byte-stable round trip with the routes file), and capability-aware effort choices
// and clamping. Every tier, effort level, budget and capability comes from GET /api/ucp/catalog;
// nothing here hardcodes a level name or a budget.
import { formatCompactTokens } from './panel.js';

export const CATALOG_STRINGS = Object.freeze({
  defaultEffort: '默认',
  capUnknown: '能力未知',
  capUnknownTitle: 'CPA 注册表无此模型，可选全部档位',
  capNoThinking: '不思考',
  capNoThinkingTitle: '此模型不支持思考，强度值将被 CPA 丢弃',
  capAll: (top) => `全档 ${top}`,
  capMax: (top) => `上限 ${top}`,
  capLevelsTitle: (levels) => `支持离散档位：${levels}`,
  capClampTitle: (top) => `\n超出 ${top} 的档位将被 CPA 静默钳位至最近支持档`,
  capBudget: (lo, hi) => `预算 ${lo}–${hi}`,
  capBudgetTitle: (lo, hi) => `仅接受数字预算 token（${lo}–${hi}）`,
  unlimited: '不限',
  effortSummary: (text) => `强度 ${text}`,
});

/** Split a routes-file candidate "prefix/model(level)" into its base name and effort suffix. */
export function splitCandidate(up) {
  const m = /^(.*?)\(([^()]*)\)$/.exec(up || '');
  return m ? { base: m[1], effort: m[2] } : { base: up || '', effort: '' };
}

/** Serialize an effort table as the single-line flow mapping the routes file uses, key order preserved. */
export function formatEffortTable(eff) {
  if (!eff || typeof eff !== 'object') return '';
  const parts = Object.keys(eff).map((k) => `${k}: ${eff[k]}`);
  return parts.length ? `{${parts.join(', ')}}` : '';
}

/** Inverse of formatEffortTable for tables this page serialized itself (digits come back as numbers). */
export function parseEffortTable(s) {
  if (!s) return null;
  const out = {};
  s.replace(/^\{|\}$/g, '').split(',').forEach((p) => {
    const at = p.indexOf(':');
    if (at < 0) return;
    const v = p.slice(at + 1).trim();
    out[p.slice(0, at).trim()] = /^\d+$/.test(v) ? Number(v) : v;
  });
  return out;
}

/** True when the gateway's raw route equals what this page just saved (order, upstream, provider, efforts, input_budget). */
export function sameSavedRoute(raw, models) {
  if (!Array.isArray(raw) || !Array.isArray(models) || raw.length !== models.length) return false;
  return raw.every((c, i) => c.upstream === models[i].upstream
    && c.provider === models[i].provider
    && formatEffortTable(c.efforts) === models[i].efforts
    && (c.input_budget ?? null) === (models[i].input_budget ?? null)
    && (c.enabled === false) === (models[i].enabled === false));
}

/** Compact countdown: "m:ss" under an hour, then "4h21m", then "5d6h" (seconds stop mattering). */
export function formatCountdown(sec) {
  const total = Math.max(0, Math.floor(sec));
  if (total < 3600) return `${Math.floor(total / 60)}:${String(total % 60).padStart(2, '0')}`;
  const hours = Math.floor(total / 3600);
  if (hours < 24) return `${hours}h${String(Math.floor((total % 3600) / 60)).padStart(2, '0')}m`;
  return `${Math.floor(hours / 24)}d${hours % 24}h`;
}

/** Read-only effort summary: one value, or "low..max" in tier order rather than insertion order. */
export function effortSummary(eff) {
  if (!eff || typeof eff !== 'object') return '';
  const keys = Object.keys(eff);
  if (!keys.length) return '';
  const vals = keys.map((k) => String(eff[k]));
  const uniq = Array.from(new Set(vals));
  if (uniq.length === 1) return CATALOG_STRINGS.effortSummary(uniq[0]);
  const first = eff.low !== undefined ? String(eff.low) : vals[0];
  const last = eff.max !== undefined ? String(eff.max) : vals[vals.length - 1];
  return CATALOG_STRINGS.effortSummary(`${first}..${last}`);
}

/**
 * Replace candidate idx in place (position kept). The effort table survives unless the new model
 * cannot think, in which case CPA would drop every value, so the table is removed.
 */
export function swapCandidate(list, idx, m, caps) {
  const cur = list[idx] || {};
  const next = { upstream: m.id, provider: m.provider, image: m.image };
  if (cur.efforts && !(caps && caps.thinking === false)) next.efforts = cur.efforts;
  const out = list.slice();
  out[idx] = next;
  return out;
}

/**
 * Index over one /api/ucp/catalog reply. Capabilities are tri-state: {thinking:false} means no
 * thinking, {thinking:true, levels?} means supported (levels null = numeric budgets only), and a
 * missing entry means unknown, which must allow every level rather than none.
 */
export function createCatalogIndex(catalog) {
  const cat = catalog && typeof catalog === 'object' ? catalog : null;
  const models = cat && Array.isArray(cat.models) ? cat.models : null;
  const byId = models ? new Map(models.map((m) => [m.id, m])) : null;
  const efforts = cat && Array.isArray(cat.efforts) ? cat.efforts : [];
  const effortById = new Map(efforts.map((e) => [e.id, e]));
  const effortOrder = efforts.map((e) => e.id);

  const tiers = () => (cat && Array.isArray(cat.tiers) ? cat.tiers : []);
  const allEfforts = () => efforts;

  // An unavailable list never marks a candidate as missing: false alarms would train people to ignore red.
  const known = (base) => (!byId ? true : byId.has(base));
  const model = (base) => (byId ? byId.get(base) ?? null : null);
  const capsOf = (base) => model(base)?.caps ?? null;

  function effortsFor(base) {
    const c = capsOf(base);
    if (!c || !c.thinking || !c.levels || !c.levels.length) return efforts;
    const ok = new Set(c.levels);
    const keep = efforts.filter((e) => ok.has(e.id) || e.id === 'none' || e.id === 'auto');
    return keep.length ? keep : efforts;
  }

  // Values one matrix cell cycles through: level names, numeric budgets clamped to [min,max], or none.
  function cellValues(base) {
    const c = capsOf(base);
    if (c && c.thinking === false) return [];
    if (c && c.thinking && !c.levels) {
      const lo = c.min || 1;
      const hi = c.max || 0;
      const out = [];
      efforts.forEach((e) => {
        const b = e.budget;
        if (typeof b !== 'number' || b <= 0) return;
        const v = hi ? Math.min(Math.max(b, lo), hi) : Math.max(b, lo);
        if (out.indexOf(v) < 0) out.push(v);
      });
      if (hi && out.indexOf(hi) < 0) out.push(hi);
      return out.map((v) => ({ id: String(v), budget: v }));
    }
    return effortsFor(base);
  }

  // null when the level takes effect; otherwise the supported level CPA clamps to (nearest by the
  // server-provided order). Levels missing from the order return null rather than a guess.
  function clampedTo(base, eff) {
    const c = capsOf(base);
    if (!c || !c.thinking || !c.levels || !c.levels.length) return null;
    if (!eff || c.levels.indexOf(eff) >= 0) return null;
    if (eff === 'none' || eff === 'auto') return null;
    const at = effortOrder.indexOf(eff);
    if (at < 0) return null;
    let best = null;
    let dist = 1e9;
    c.levels.forEach((l) => {
      const i = effortOrder.indexOf(l);
      if (i < 0) return;
      const d = Math.abs(at - i);
      if (d < dist) {
        dist = d;
        best = l;
      }
    });
    return best;
  }

  function effortLabel(id) {
    const e = effortById.get(id);
    if (!e) return id || CATALOG_STRINGS.defaultEffort;
    if (e.budget === null || e.budget === undefined || e.budget < 0) return `${e.id}`;
    return `${e.id} · ${e.budget}`;
  }

  function capMeta(caps) {
    if (!caps) return { text: CATALOG_STRINGS.capUnknown, cls: 'cap-unk', title: CATALOG_STRINGS.capUnknownTitle };
    if (caps.thinking === false) {
      return { text: CATALOG_STRINGS.capNoThinking, cls: 'cap-noth', title: CATALOG_STRINGS.capNoThinkingTitle };
    }
    if (caps.levels && caps.levels.length) {
      const ts = tiers();
      const top = caps.levels[caps.levels.length - 1];
      const full = ts.length > 0 && ts.every((t) => caps.levels.indexOf(t) >= 0);
      return {
        text: full ? CATALOG_STRINGS.capAll(top) : CATALOG_STRINGS.capMax(top),
        cls: full ? 'cap-ok' : 'cap-lim',
        title: CATALOG_STRINGS.capLevelsTitle(caps.levels.join(' / ')) + (full ? '' : CATALOG_STRINGS.capClampTitle(top)),
      };
    }
    const lo = caps.min ? formatCompactTokens(caps.min) : '1';
    const hi = caps.max ? formatCompactTokens(caps.max) : '∞';
    return {
      text: CATALOG_STRINGS.capBudget(lo, hi),
      cls: 'cap-num',
      title: CATALOG_STRINGS.capBudgetTitle(caps.min || 1, caps.max || CATALOG_STRINGS.unlimited),
    };
  }

  return {
    catalog: cat,
    models: models ?? [],
    hasModels: Boolean(models),
    rawRoutes: (cat && cat.raw_routes && typeof cat.raw_routes === 'object') ? cat.raw_routes : {},
    tiers,
    allEfforts,
    known,
    model,
    capsOf,
    effortsFor,
    cellValues,
    clampedTo,
    effortLabel,
    capMeta,
  };
}
