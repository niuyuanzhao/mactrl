// Route editor of the UCP models page: two-line candidate rows (order, model, move/remove, caps
// badge, inline per-tier effort cells), the per-route effort matrix, and the grouped add/swap
// pickers. Every choice cycles through buttons (no <select>: native pickers fail to open inside
// user-select:none ancestors on iOS). Edits only touch the local draft; saving is the page's job.
import { splitCandidate, swapCandidate } from './models-catalog.js';
import { formatCompactTokens } from './panel.js';

export const EDIT_STRINGS = Object.freeze({
  missingTitle: (up) => `${up}：CPA 的模型列表中没有此模型，调用将返回 502`,
  swapTitle: '\n更换模型',
  moveUp: '上移一位（order 即尝试顺序）',
  moveDown: '下移一位',
  remove: '从此路由中移除',
  effortClamped: '强度 ⚠',
  effortTable: '强度 ⋯',
  effortClampNote: (tiers) => `\n⚠ ${tiers} 档将被 CPA 静默钳位`,
  effortOpenMatrix: '\n打开对齐强度矩阵',
  noThinking: '不思考',
  noThinkingTitle: '此模型不支持思考，强度值将被 CPA 丢弃',
  unset: '未设置 ⚠',
  unsetTitle: '此候选尚无强度表：将以无强度方式运行，保存将被拒绝。\n逐格设置',
  cellNoThinkingTitle: '此模型不支持思考，该值将被 CPA 丢弃',
  cellTitle: (tier, label) => `${tier} 档 → 发送 ${label}`,
  cellUnset: '（未设置）',
  cellClampTitle: (hit) => `\n⚠ 此模型上限为 ${hit},CPA 将静默钳位至该值`,
  back: '← 返回',
  matrixTitle: (route) => `${route} 的强度表`,
  matrixCorner: '候选 / 能力',
  matrixTip: '单元格的取值按顺序循环切换。有离散档位的模型显示档名，'
    + '仅支持预算的模型显示数字，均以该模型的能力为准。',
  noCatalog: '无法获取 CPA 模型列表',
  currentModel: '当前正在使用此模型\n',
  pickTitle: (id, text, title, provider, image) => `${id} (${text})\n${title}\nprovider=${provider} image=${image}`,
  swapHead: (n, base) => `更换第 ${n} 个候选：${base}`,
  keep: '不更换',
  offTag: '已停用',
  offTagTitle: '本路由已停用此候选（保存路由时原样保留；退出编辑后点「启用」恢复）',
});

export function createRouteEditor(kit, st, repaint) {
  const { el, button } = kit;

  function effCell(c, base, tier, inline) {
    const ix = st.index;
    const b = button('', inline ? 'ec ec-in' : 'ec');
    const val = c.efforts ? String(c.efforts[tier] || '') : '';
    const hit = ix.clampedTo(base, val);
    b.textContent = inline
      ? `${tier}:${hit ? `${val}→${hit}` : (val || '—')}`
      : (hit ? `${val} → ${hit}` : (val ? ix.effortLabel(val) : '—'));
    if (hit) b.classList.add('clamp');
    const caps = ix.capsOf(base);
    if (caps && caps.thinking === false) {
      b.disabled = true;
      b.title = EDIT_STRINGS.cellNoThinkingTitle;
      return b;
    }
    b.title = EDIT_STRINGS.cellTitle(tier, val ? ix.effortLabel(val) : EDIT_STRINGS.cellUnset)
      + (hit ? EDIT_STRINGS.cellClampTitle(hit) : '');
    b.addEventListener('click', () => {
      const list = ix.cellValues(base);
      if (!list.length) return;
      if (!c.efforts) c.efforts = {};
      const at = list.findIndex((x) => String(x.id) === val);
      c.efforts[tier] = list[(at + 1) % list.length].id;
      repaint();
    });
    return b;
  }

  function editRow(c, i) {
    const ix = st.index;
    const draft = st.draft;
    const li = el('li', 'r1e');
    const top = el('div', 'r1');
    top.appendChild(el('span', 'ord', String(i + 1)));

    const sp = splitCandidate(c.upstream);
    const nm = el('span', 'nm', sp.base);
    nm.title = c.upstream;
    if (!ix.known(sp.base)) {
      // Flag but never block saving: a flaky CPA list must not lock the route editor.
      nm.classList.add('gone');
      nm.title = EDIT_STRINGS.missingTitle(c.upstream);
    }
    nm.classList.add('sw');
    nm.title += EDIT_STRINGS.swapTitle;
    nm.addEventListener('click', () => {
      st.swapIdx = i;
      st.effRoute = null;
      repaint();
    });
    top.appendChild(nm);

    const up = button('↑', '', EDIT_STRINGS.moveUp, () => {
      draft.splice(i - 1, 0, draft.splice(i, 1)[0]);
      repaint();
    });
    up.disabled = i === 0;
    const dn = button('↓', '', EDIT_STRINGS.moveDown, () => {
      draft.splice(i + 1, 0, draft.splice(i, 1)[0]);
      repaint();
    });
    dn.disabled = i === draft.length - 1;
    // A route without candidates would vanish (and the server rejects it).
    const rm = button('×', '', EDIT_STRINGS.remove, () => {
      draft.splice(i, 1);
      repaint();
    });
    rm.disabled = draft.length <= 1;

    const bot = el('div', 'r2 r2e');
    const caps = ix.capsOf(sp.base);
    const cm = ix.capMeta(caps);
    const capSpan = el('span', `cap-tag ${cm.cls}`, cm.text);
    capSpan.title = cm.title;
    bot.appendChild(capSpan);

    // Exactly one .eff per row: the matrix entry and its summary.
    const eb = button('', 'eff');
    if (c.efforts) {
      const clamped = ix.tiers().filter((t) => ix.clampedTo(sp.base, String(c.efforts[t])));
      eb.textContent = clamped.length ? EDIT_STRINGS.effortClamped : EDIT_STRINGS.effortTable;
      if (clamped.length) eb.classList.add('clamp');
      eb.title = ix.tiers().map((t) => `${t} → ${c.efforts[t]}`).join('\n')
        + (clamped.length ? EDIT_STRINGS.effortClampNote(clamped.join('/')) : '')
        + EDIT_STRINGS.effortOpenMatrix;
      eb.addEventListener('click', () => {
        st.effRoute = st.editing;
        repaint();
      });
    } else if (caps && caps.thinking === false) {
      eb.textContent = EDIT_STRINGS.noThinking;
      eb.disabled = true;
      eb.title = EDIT_STRINGS.noThinkingTitle;
      eb.classList.add('noth');
    } else {
      eb.textContent = EDIT_STRINGS.unset;
      eb.classList.add('warn');
      eb.title = EDIT_STRINGS.unsetTitle;
      eb.addEventListener('click', () => {
        st.effRoute = st.editing;
        repaint();
      });
    }
    top.append(up, dn, rm);
    if (Number.isInteger(c.input_budget) && c.input_budget > 0) {
      const bt = el('span', 'edit-ctx-tag', `窗口 ${formatCompactTokens(c.input_budget)}`);
      bt.title = `本路由独立窗口：${c.input_budget} token（保存路由时将原样保留；退出编辑后点击窗口芯片可修改或清除）`;
      bot.appendChild(bt);
    }
    if (c.enabled === false) {
      const offTag = el('span', 'edit-ctx-tag', EDIT_STRINGS.offTag);
      offTag.title = EDIT_STRINGS.offTagTitle;
      bot.appendChild(offTag);
    }
    bot.appendChild(eb);
    if (!(caps && caps.thinking === false)) {
      ix.tiers().forEach((tier) => bot.appendChild(effCell(c, sp.base, tier, true)));
    }
    li.append(top, bot);
    return li;
  }

  function effMatrix(sec, route) {
    const ix = st.index;
    const wrap = el('div', 'svc-eff');
    const hd = el('div', 'eff-hd');
    hd.appendChild(button(EDIT_STRINGS.back, 'eff-back', '', () => {
      st.effRoute = null;
      repaint();
    }));
    hd.appendChild(el('span', 'eff-t', EDIT_STRINGS.matrixTitle(route)));
    wrap.appendChild(hd);

    const head = el('div', 'er eh');
    head.appendChild(el('span', 'en', EDIT_STRINGS.matrixCorner));
    ix.tiers().forEach((tier) => head.appendChild(el('span', 'eh-col', tier)));
    wrap.appendChild(head);

    st.draft.forEach((c) => {
      const r = el('div', 'er');
      const base = splitCandidate(c.upstream).base;
      const nm = el('span', 'en', base);
      const cm = ix.capMeta(ix.capsOf(base));
      nm.dataset.cap = cm.text;
      nm.title = `${c.upstream}\n${cm.text}: ${cm.title}`;
      if (!ix.known(base)) nm.classList.add('gone');
      r.appendChild(nm);
      ix.tiers().forEach((tier) => r.appendChild(effCell(c, base, tier, false)));
      wrap.appendChild(r);
    });
    wrap.appendChild(el('div', 'eff-tip', EDIT_STRINGS.matrixTip));
    sec.appendChild(wrap);
  }

  function decoratePickBtn(b, m, isCur) {
    const cm = st.index.capMeta(m.caps);
    b.className = `pick-m ${cm.cls}${isCur ? ' cur' : ''}`;
    b.dataset.cap = cm.text;
    b.title = (isCur ? EDIT_STRINGS.currentModel : '')
      + EDIT_STRINGS.pickTitle(m.id, cm.text, cm.title, m.provider, m.image);
  }

  // Catalog grouped by channel prefix; provider/image defaults always come from the server.
  function fillPicker(pick, skip, onPick, currentBase) {
    let lastPfx = null;
    st.index.models.forEach((m) => {
      if (skip.has(m.id)) return;
      const pfx = m.prefix || m.id.split('/')[0] || 'other';
      if (pfx !== lastPfx) {
        lastPfx = pfx;
        pick.appendChild(el('div', 'pick-grp', `${pfx} · ${m.provider || '?'}`));
      }
      const isCur = currentBase !== undefined && m.id === currentBase;
      const b = button(isCur ? `● ${m.id}` : m.id, '', '', () => onPick(m));
      decoratePickBtn(b, m, isCur);
      pick.appendChild(b);
    });
  }

  function addPicker(sec) {
    const pick = el('div', 'svc-pick');
    if (!st.index.hasModels) {
      pick.appendChild(el('span', '', EDIT_STRINGS.noCatalog));
      sec.appendChild(pick);
      return;
    }
    const have = new Set(st.draft.map((c) => splitCandidate(c.upstream).base));
    fillPicker(pick, have, (m) => {
      st.draft.push({ upstream: m.id, provider: m.provider, image: m.image });
      repaint();
    });
    sec.appendChild(pick);
  }

  function swapPicker(sec, idx) {
    const cur = st.draft[idx] || {};
    const curBase = splitCandidate(cur.upstream).base;
    const head = el('div', 'svc-eff-h');
    head.appendChild(el('span', '', EDIT_STRINGS.swapHead(idx + 1, curBase)));
    head.appendChild(button(EDIT_STRINGS.keep, '', '', () => {
      st.swapIdx = null;
      repaint();
    }));
    sec.appendChild(head);

    const pick = el('div', 'svc-pick');
    if (!st.index.hasModels) {
      pick.appendChild(el('span', '', EDIT_STRINGS.noCatalog));
      sec.appendChild(pick);
      return;
    }
    // Other candidates of this route are excluded (duplicates); the current one stays visible.
    const others = new Set(st.draft.filter((_, j) => j !== idx).map((c) => splitCandidate(c.upstream).base));
    fillPicker(pick, others, (m) => {
      st.draft = swapCandidate(st.draft, idx, m, st.index.capsOf(m.id));
      st.swapIdx = null;
      repaint();
    }, curBase);
    sec.appendChild(pick);
  }

  return { editRow, effMatrix, addPicker, swapPicker };
}
