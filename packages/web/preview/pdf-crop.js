// PDF margin crop: one body box per document (from GET /api/furniture), applied to every page.
// Text outside the box is page furniture (line numbers, running heads) and is made unselectable.

const copy = Object.freeze({
  noBody: '未能识别本文的正文范围，无法裁剪',
  noMargins: '本文没有可裁剪的空白边距',
});

const FULL_PAGE = Object.freeze([0, 0, 1, 1]);

/** GET /api/furniture query for a document path and its page count. */
export function furnitureUrl(rel, pages) {
  return `/api/furniture?path=${encodeURIComponent(String(rel ?? ''))}&pages=${pages}`;
}

function validBox(box) {
  return Array.isArray(box) && box.length === 4 && box.every((v) => Number.isFinite(v) && v >= 0 && v <= 1)
    && box[2] > 0 && box[3] > 0 ? box.slice() : null;
}

/**
 * Per-document crop state. `cropBox()` returns the active box or the full page, so layout math
 * has a single path. `toggle()` fetches the box on first use only (the analysis costs model calls).
 */
export function createCropState() {
  let crop = false;
  let box = null;
  let furniture = null;

  function reset() {
    crop = false;
    box = null;
    furniture = null;
  }

  async function toggle({ fetch: fetchImpl, rel, pages, isCurrent = () => true, notify, onBusy, onDetail } = {}) {
    if (!crop && !box) {
      onBusy?.(true);
      let result = null;
      try {
        const response = await fetchImpl(furnitureUrl(rel, pages), { credentials: 'same-origin' });
        result = response.ok ? await response.json() : null;
      } catch {
        result = null;
      } finally {
        onBusy?.(false);
      }
      if (!isCurrent()) return false;
      box = validBox(result?.box);
      if (box) furniture = box;
      if (result?.detail) onDetail?.(result.why, result.detail);
      if (!box) {
        notify?.(copy.noBody);
        return false;
      }
    }
    if (!crop && box[2] > 0.985 && box[3] > 0.985) {
      notify?.(copy.noMargins);
      return false;
    }
    crop = !crop;
    return true;
  }

  return {
    get crop() { return crop; },
    get box() { return box; },
    get furniture() { return furniture; },
    cropBox: () => (crop && box) || FULL_PAGE,
    reset,
    toggle,
  };
}
