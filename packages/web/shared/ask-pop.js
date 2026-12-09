// Selection hand-off popover: after selecting text in the terminal or the preview, a small bar
// offers "Ask explainer" and "Copy". The ask callback resolves true when the explainer accepted
// the context; the bar stays (re-enabled) otherwise so the click is never silently lost.

const STRINGS = Object.freeze({
  ask: '问讲解',
  copy: '复制',
  copied: '已复制',
  copyFailed: '复制失败',
});

/** Preview reference for a docs-relative file, or null for absolute/unsafe paths. */
export function previewRefForRel(rel) {
  const valid = typeof rel === 'string' && rel.length > 0 && rel.length <= 4096
    && !rel.startsWith('/') && !rel.startsWith('~') && !rel.includes('\0') && !rel.split('/').includes('..');
  return valid ? { kind: 'workspace_file', rel_path: rel } : null;
}

export function createAskPopover({ document: doc, window: win, notify = () => {} } = {}) {
  let el = null;

  function hide() {
    el?.remove?.();
    el = null;
  }

  function show(x, y, { onAsk, onCopy = null }) {
    hide();
    const bar = doc.createElement('div');
    bar.className = 'ws-ask-pop';
    const ask = doc.createElement('button');
    ask.setAttribute('type', 'button');
    ask.setAttribute('data-action', 'ask-explainer');
    ask.textContent = STRINGS.ask;
    ask.addEventListener('click', async (event) => {
      event.preventDefault?.();
      event.stopPropagation?.();
      if (ask.disabled) return;
      ask.disabled = true;
      let accepted = false;
      try { accepted = (await onAsk()) === true; } catch { accepted = false; }
      if (accepted && el === bar) hide();
      else ask.disabled = false;
    });
    bar.appendChild(ask);
    if (typeof onCopy === 'function') {
      const copy = doc.createElement('button');
      copy.setAttribute('type', 'button');
      copy.setAttribute('data-action', 'ask-copy');
      copy.textContent = STRINGS.copy;
      copy.addEventListener('click', async (event) => {
        event.preventDefault?.();
        event.stopPropagation?.();
        let ok = false;
        try { ok = (await onCopy()) !== false; } catch { ok = false; }
        hide();
        notify(ok ? STRINGS.copied : STRINGS.copyFailed);
      });
      bar.appendChild(copy);
    }
    doc.body.appendChild(bar);
    const w = bar.offsetWidth || 96;
    const h = bar.offsetHeight || 32;
    const vw = win?.innerWidth ?? 1024;
    bar.style.left = `${Math.max(8, Math.min(vw - w - 8, x - w / 2))}px`;
    bar.style.top = `${Math.max(8, y - h - 8)}px`;
    el = bar;
    return bar;
  }

  const onPointerDown = (event) => {
    if (el && !el.contains(event.target)) hide();
  };
  doc.addEventListener('pointerdown', onPointerDown, true);

  return {
    show,
    hide,
    get element() { return el; },
    dispose() {
      hide();
      doc.removeEventListener('pointerdown', onPointerDown, true);
    },
  };
}
