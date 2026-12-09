"""Page-furniture analysis: model judges semantics, low-resolution pixels decide where to crop.

Running headers, footers, page numbers, line-number columns, and edge stamps are ink, so a plain ink
bounding box keeps them. The model proposes a body box on two pages; every page is then scanned for
ink outside that box. Edge regions repeating on at least two thirds of the pages are furniture; one-off
regions are asked about individually under a deadline, and anything unanswered is kept. Per-pixel
templates catch repeated rules inside the proposed box. The final box is the union of every page's
remaining ink, padded without stepping back into removed furniture.
"""

from __future__ import annotations

import asyncio
import base64
from collections.abc import Awaitable, Callable, Iterable, Mapping
import json
import math
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from mpcore.process import run_argv
from mpdocuments._artifacts import _Runner
from mpdocuments.figures import FigureCache

FURN_V = 1
INK_DPI = 18
INK_PAD = 0.006
INK_MAX = 245
FURN_REPEAT = 2.0 / 3
FURN_QUANT = 0.02
FURN_MAX_ASK = 5
FURN_BAND = 0.15
JPEG_DPI = 110
ASK_BUDGET_S = 2.5
MAX_PAGES = 400

Gray = tuple[int, int, bytes]
PixelBox = tuple[int, int, int, int]
_INK_TABLE = bytes(1 if value < INK_MAX else 0 for value in range(256))


def parse_pgm_frames(data: bytes) -> list[Gray]:
    """Parse concatenated binary PGM (P5) frames into (width, height, pixels) tuples."""
    frames: list[Gray] = []
    pos, size = 0, len(data)
    while pos < size:
        parts = data[pos:pos + 128].split(b"\n", 3)
        if len(parts) < 4 or not parts[0].startswith(b"P5"):
            break
        try:
            width, height = (int(v) for v in parts[1].split()[:2])
        except ValueError:
            break
        header = len(parts[0]) + len(parts[1]) + len(parts[2]) + 3
        need = width * height
        if width <= 0 or height <= 0 or pos + header + need > size:
            break
        frames.append((width, height, data[pos + header:pos + header + need]))
        pos += header + need
    return frames


def _render_grays(pdf: Path, pages: int, *, runner: _Runner = run_argv, dpi: int = INK_DPI) -> dict[int, Gray]:
    """Render pages 1..pages as grayscale rasters with one pdftoppm call; missing pages are omitted."""
    with TemporaryDirectory(prefix="mpfurn-") as scratch:
        work = Path(scratch).resolve()
        result = runner(["pdftoppm", "-gray", "-r", str(dpi), "-f", "1", "-l", str(pages), str(pdf),
                         str(work / "page")], cwd=work, timeout=max(25.0, pages / 2 + 5))
        if result.timed_out or result.returncode != 0:
            return {}
        out: dict[int, Gray] = {}
        for item in sorted(work.glob("page-*.pgm")):
            try:
                number = int(item.stem.rsplit("-", 1)[1])
            except (IndexError, ValueError):
                continue
            frames = parse_pgm_frames(item.read_bytes())
            if frames:
                out[number] = frames[0]
        return out


def _render_jpeg(pdf: Path, page: int, *, runner: _Runner = run_argv, dpi: int = JPEG_DPI) -> bytes | None:
    """Render one page as JPEG for the model; None when it cannot be rendered."""
    with TemporaryDirectory(prefix="mpfurn-") as scratch:
        work = Path(scratch).resolve()
        result = runner(["pdftoppm", "-jpeg", "-r", str(dpi), "-f", str(page), "-l", str(page), "-singlefile",
                         str(pdf), str(work / "page")], cwd=work, timeout=25.0)
        out = work / "page.jpg"
        if result.timed_out or result.returncode != 0 or not out.is_file():
            return None
        data = out.read_bytes()
        return data or None


def _row_span(body: bytes, width: int, row: int, x0: int, x1: int) -> tuple[int, int] | None:
    if x1 <= x0:
        return None
    segment = body[row * width + x0:row * width + x1].translate(_INK_TABLE)
    first = segment.find(1)
    if first < 0:
        return None
    return x0 + first, x0 + segment.rfind(1)


def _ink_bbox(gray: Gray, region: PixelBox | None = None) -> PixelBox | None:
    """Ink bounding box (inclusive pixel corners) inside region (x0, y0, x1, y1 exclusive), or None if blank."""
    width, height, body = gray
    rx0, ry0, rx1, ry1 = region if region is not None else (0, 0, width, height)
    x0, y0, x1, y1 = width, height, -1, -1
    for row in range(max(0, ry0), min(height, ry1)):
        span = _row_span(body, width, row, max(0, rx0), min(width, rx1))
        if span is None:
            continue
        x0, x1 = min(x0, span[0]), max(x1, span[1])
        y0 = min(y0, row)
        y1 = row
    return None if x1 < 0 else (x0, y0, x1, y1)


def to_fraction(box: PixelBox, width: int, height: int, pad: float = INK_PAD) -> list[float]:
    """Pixel box to [x, y, w, h] page fractions, padded on every side and clamped to the page."""
    x0, y0, x1, y1 = box
    fx = max(0.0, x0 / width - pad)
    fy = max(0.0, y0 / height - pad)
    fx1 = min(1.0, (x1 + 1) / width + pad)
    fy1 = min(1.0, (y1 + 1) / height + pad)
    return [round(fx, 5), round(fy, 5), round(fx1 - fx, 5), round(fy1 - fy, 5)]


def union(a: list[float], b: list[float]) -> list[float]:
    """Smallest [x, y, w, h] box covering both boxes."""
    x0, y0 = min(a[0], b[0]), min(a[1], b[1])
    x1, y1 = max(a[0] + a[2], b[0] + b[2]), max(a[1] + a[3], b[1] + b[3])
    return [round(x0, 5), round(y0, 5), round(x1 - x0, 5), round(y1 - y0, 5)]


def _sides_outside(gray: Gray, cand: list[float]) -> dict[str, PixelBox]:
    """Ink outside the candidate box, one pixel box per page edge (corners may appear on two edges)."""
    width, height, _ = gray
    cx0 = max(0, int(cand[0] * width))
    cy0 = max(0, int(cand[1] * height))
    cx1 = min(width, int(round((cand[0] + cand[2]) * width)))
    cy1 = min(height, int(round((cand[1] + cand[3]) * height)))
    regions = {
        "left": (0, 0, cx0, height),
        "right": (cx1, 0, width, height),
        "top": (0, 0, width, cy0),
        "bottom": (0, cy1, width, height),
    }
    out: dict[str, PixelBox] = {}
    for side, region in regions.items():
        if region[2] <= region[0] or region[3] <= region[1]:
            continue
        box = _ink_bbox(gray, region)
        if box is not None:
            out[side] = box
    return out


def _signature(side: str, box: PixelBox, width: int, height: int) -> tuple[Any, ...]:
    """Quantized edge-region signature shared by the same furniture on different pages."""
    q = FURN_QUANT
    return (side, round(box[0] / width / q), round(box[1] / height / q),
            round((box[2] + 1) / width / q), round((box[3] + 1) / height / q))


def furniture_scan(grays: Mapping[int, Gray], pages: int, cand: list[float]) -> dict[str, Any]:
    """Split ink outside the candidate into repeated regions and one-off regions to ask about (largest first)."""
    seen: dict[tuple[Any, ...], list[tuple[int, str, PixelBox, int, int]]] = {}
    for page in range(1, pages + 1):
        gray = grays.get(page)
        if gray is None:
            continue
        width, height, _ = gray
        for side, box in _sides_outside(gray, cand).items():
            seen.setdefault(_signature(side, box, width, height), []).append((page, side, box, width, height))
    need = max(2, int(round(pages * FURN_REPEAT)))
    repeat: list[dict[str, Any]] = []
    ask: list[dict[str, Any]] = []
    for hits in seen.values():
        page, side, box, width, height = hits[0]
        item = {"page": page, "side": side, "box": to_fraction(box, width, height, pad=0), "n": len(hits)}
        (repeat if len(hits) >= need else ask).append(item)
    ask.sort(key=lambda item: -(item["box"][2] * item["box"][3]))
    return {"repeat": repeat, "ask": ask[:FURN_MAX_ASK], "capped": len(ask) > FURN_MAX_ASK,
            "over": ask[FURN_MAX_ASK:]}


def furniture_pick(scan: Mapping[str, Any], verdicts: Mapping[str, str]) -> list[tuple[int | None, list[float]]]:
    """Regions to remove: repeated ones (page None = every page) and one-offs the model called decoration."""
    furn: list[tuple[int | None, list[float]]] = [(None, item["box"]) for item in scan.get("repeat", [])]
    for item in scan.get("ask", []):
        if verdicts.get(f"{item['page']}:{item['side']}") == "decor":
            furn.append((item["page"], item["box"]))
    return furn


def _furniture_template(grays: Mapping[int, Gray], pages: int) -> set[tuple[int, int]]:
    """Pixels inked at the same outer-band position on at least two thirds of equally sized pages."""
    counts: dict[tuple[int, int], int] = {}
    dims: tuple[int, int] | None = None
    seen = 0
    for page in range(1, pages + 1):
        gray = grays.get(page)
        if gray is None:
            continue
        width, height, body = gray
        if dims is None:
            dims = (width, height)
        elif dims != (width, height):
            continue
        seen += 1
        bx, by = int(width * FURN_BAND), int(height * FURN_BAND)
        for row in range(height):
            line = body[row * width:row * width + width].translate(_INK_TABLE)
            spans = ((0, width),) if not (by <= row < height - by) else ((0, bx), (width - bx, width))
            for start, stop in spans:
                col = line.find(1, start, stop)
                while col >= 0:
                    counts[(col, row)] = counts.get((col, row), 0) + 1
                    col = line.find(1, col + 1, stop)
    if seen < 3:
        return set()
    need = max(2, int(round(seen * FURN_REPEAT)))
    return {pixel for pixel, count in counts.items() if count >= need}


def _rect_pixels(rects: Iterable[list[float]], width: int, height: int) -> list[PixelBox]:
    # One pixel of slack: boxes went pixel -> fraction -> pixel and an edge column can otherwise be missed.
    return [(math.floor(r[0] * width) - 1, math.floor(r[1] * height) - 1,
             math.ceil((r[0] + r[2]) * width) + 1, math.ceil((r[1] + r[3]) * height) + 1) for r in rects]


def _masked(gray: Gray, px: list[PixelBox], template: set[tuple[int, int]]) -> Gray:
    width, height, body = gray
    if not px and not template:
        return gray
    data = bytearray(body)
    for a, b, c, d in px:
        for row in range(max(0, b), min(height, d + 1)):
            lo, hi = max(0, a), min(width, c + 1)
            if lo < hi:
                data[row * width + lo:row * width + hi] = b"\xff" * (hi - lo)
    for x, y in template:
        if 0 <= x < width and 0 <= y < height:
            data[y * width + x] = 255
    return width, height, bytes(data)


def _pad_clear_of(box: list[float], gray: Gray | None, skip: Callable[[int, int], bool] | None) -> list[float]:
    if gray is None:
        return [round(v, 5) for v in box]
    width, height, body = gray
    x, y, bw, bh = box
    x0, y0 = int(round(x * width)), int(round(y * height))
    x1, y1 = int(round((x + bw) * width)), int(round((y + bh) * height))
    px, py = max(1, int(round(INK_PAD * width))), max(1, int(round(INK_PAD * height)))

    def blocked_row(r: int) -> bool:
        line = body[r * width:r * width + width]
        return any(line[c] < INK_MAX and skip is not None and skip(c, r)
                   for c in range(max(0, x0), min(width, x1 + 1)))

    def blocked_col(c: int) -> bool:
        return any(body[r * width + c] < INK_MAX and skip is not None and skip(c, r)
                   for r in range(max(0, y0), min(height, y1 + 1)))

    top = y0
    for r in range(y0 - 1, max(-1, y0 - py - 1), -1):
        if r < 0 or blocked_row(r):
            break
        top = r
    bottom = y1
    for r in range(y1 + 1, min(height, y1 + py + 1)):
        if blocked_row(r):
            break
        bottom = r
    left = x0
    for c in range(x0 - 1, max(-1, x0 - px - 1), -1):
        if c < 0 or blocked_col(c):
            break
        left = c
    right = x1
    for c in range(x1 + 1, min(width, x1 + px + 1)):
        if blocked_col(c):
            break
        right = c
    return [round(left / width, 5), round(top / height, 5),
            round(max(0.0, (right - left) / width), 5), round(max(0.0, (bottom - top) / height), 5)]


def _furniture_tighten(
    grays: Mapping[int, Gray], pages: int, furn: list[tuple[int | None, list[float]]],
    template: set[tuple[int, int]] | None = None,
) -> list[float] | None:
    """Union of every page's ink box with furniture removed, padded once without re-entering furniture."""
    template = template or set()
    boxes: list[list[float]] = []
    first: tuple[Gray, Callable[[int, int], bool] | None] | None = None
    for page in range(1, pages + 1):
        gray = grays.get(page)
        if gray is None:
            continue
        width, height, _ = gray
        px = _rect_pixels([r for (pg, r) in furn if pg is None or pg == page], width, height)

        def skip(x: int, y: int, px: list[PixelBox] = px) -> bool:
            if (x, y) in template:
                return True
            return any(a <= x <= c and b <= y <= d for (a, b, c, d) in px)

        box = _ink_bbox(_masked(gray, px, template))
        if box:
            boxes.append(to_fraction(box, width, height, pad=0))
            if first is None:
                first = (gray, skip if (px or template) else None)
    if not boxes:
        return None
    out = boxes[0]
    for box in boxes[1:]:
        out = union(out, box)
    return _pad_clear_of(out, first[0] if first else None, first[1] if first else None)


async def analyze_furniture(
    figure_cache: FigureCache,
    source: str,
    pages: int,
    *,
    body_probe: Callable[[str], Awaitable[list[float] | None]],
    blob_probe: Callable[[str, list[float]], Awaitable[str | None]],
    run_blocking: Callable[..., Awaitable[Any]],
    runner: _Runner = run_argv,
    ask_budget_s: float = ASK_BUDGET_S,
) -> tuple[dict[str, Any], str]:
    """Compute (or read back) the document body box; returns (result, "hit" | "miss")."""
    if type(pages) is not int or not 1 <= pages <= MAX_PAGES:
        raise ValueError("pages must be an integer in 1..400")
    variant = f"furniture-v{FURN_V}-p{pages}"
    cached = await run_blocking(figure_cache.lookup, source, "furniture", 1, variant)
    if cached is not None:
        return json.loads(Path(cached.path).read_bytes()), "hit"

    staged = TemporaryDirectory(prefix="mpfurn-src-")
    try:
        pdf = Path(staged.name).resolve() / "input.pdf"
        digest = await run_blocking(figure_cache.stage_copy, source, pdf)
        result = await _analyze(pdf, pages, body_probe=body_probe, blob_probe=blob_probe,
                                run_blocking=run_blocking, runner=runner, ask_budget_s=ask_budget_s)
    finally:
        staged.cleanup()
    if result.get("box"):
        payload = json.dumps(result, separators=(",", ":")).encode("utf-8")
        await run_blocking(figure_cache.publish_digest, digest, "furniture", 1, variant, payload)
    return result, "miss"


async def _analyze(
    pdf: Path, pages: int, *, body_probe: Callable[[str], Awaitable[list[float] | None]],
    blob_probe: Callable[[str, list[float]], Awaitable[str | None]], run_blocking: Callable[..., Awaitable[Any]],
    runner: _Runner, ask_budget_s: float,
) -> dict[str, Any]:
    jpeg_tasks: dict[int, asyncio.Task[str | None]] = {}

    async def page_b64(page: int) -> str | None:
        if page not in jpeg_tasks:
            async def load() -> str | None:
                data = await run_blocking(_render_jpeg, pdf, page, runner=runner)
                return base64.b64encode(data).decode("ascii") if data else None
            jpeg_tasks[page] = asyncio.ensure_future(load())
        return await jpeg_tasks[page]

    async def probe(page: int) -> list[float] | None:
        b64 = await page_b64(page)
        return await body_probe(b64) if b64 else None

    probe_pages = [1] if pages < 3 else [1, (pages + 1) // 2]
    cand: list[float] | None = None
    for box in await asyncio.gather(*(probe(page) for page in probe_pages)):
        if box:
            cand = box if cand is None else union(cand, box)
    if cand is None:
        return {"box": None, "why": "model_no_body", "asked": 0}

    grays = await run_blocking(_render_grays, pdf, pages, runner=runner)
    scan = furniture_scan(grays, pages, cand)
    detail = [f"repeat x{item['n']} {item['side']}" for item in scan["repeat"]]

    async def ask(item: dict[str, Any]) -> tuple[bool, str | None]:
        b64 = await page_b64(item["page"])
        if not b64:
            return False, None
        return True, await blob_probe(b64, item["box"])

    tasks = [asyncio.ensure_future(ask(item)) for item in scan["ask"]]
    if tasks:
        await asyncio.wait(tasks, timeout=ask_budget_s)
    answers: list[tuple[bool, str | None]] = []
    for task in tasks:
        if task.done() and not task.cancelled():
            answers.append((True, "error") if task.exception() is not None else task.result())
        else:
            task.cancel()
            answers.append((True, "timeout"))
    verdicts: dict[str, str] = {}
    asked = 0
    for item, (got_image, verdict) in zip(scan["ask"], answers):
        where = f"p{item['page']} {item['side']}"
        if not got_image:
            detail.append(f"{where} no page image -> kept")
            continue
        asked += 1
        if verdict in ("timeout", "error"):
            detail.append(f"{where} {verdict} -> kept")
            continue
        if verdict:
            verdicts[f"{item['page']}:{item['side']}"] = "decor" if verdict == "furniture" else "content"
        detail.append(f"{where} -> {verdict or 'no answer -> kept'}")
    for item in scan["over"]:
        detail.append(f"p{item['page']} {item['side']} over limit -> kept")

    furn = furniture_pick(scan, verdicts)
    template = _furniture_template(grays, pages)
    box = _furniture_tighten(grays, pages, furn, template)
    if box is None:
        return {"box": None, "why": "no_ink", "asked": asked}
    why = f"capped:{len(scan['over'])}" if scan["capped"] else "ok"
    return {"box": box, "why": why, "asked": asked, "detail": detail, "furn": len(furn),
            "repeat": len(scan["repeat"]), "pages": pages}
