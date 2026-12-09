"""Furniture detection, figure vector crops, and whole-page SVG on generated PDFs (real Poppler tools)."""

from __future__ import annotations

import asyncio
import functools
import gzip
import shutil
from pathlib import Path

import pytest

from documents_testkit import build_pdf, paper_pdf
from mpdocuments import figvec, furniture
from mpdocuments.figures import FigureCache

needs_poppler = pytest.mark.skipif(
    shutil.which("pdftoppm") is None or shutil.which("pdftocairo") is None, reason="Poppler tools not installed",
)

# True body region of paper_pdf (fractions): header at y~0.05, footer at y~0.95, stamp at x~0.02.
_BODY_PROBE = [0.1, 0.12, 0.85, 0.80]


async def _blocking(fn, *args, **kwargs):
    return await asyncio.to_thread(functools.partial(fn, *args, **kwargs))


def _cache(tmp_path: Path, pdf: bytes, name: str = "paper.pdf") -> FigureCache:
    root = tmp_path / "docs"
    root.mkdir(exist_ok=True)
    (root / name).write_bytes(pdf)
    return FigureCache(root.resolve(), tmp_path / "cache")


@needs_poppler
def test_furniture_finds_real_header_footer_and_asks_about_one_offs(tmp_path: Path) -> None:
    figures = _cache(tmp_path, paper_pdf(6))
    probes: list[str] = []
    asks: list[tuple[str, list[float]]] = []

    async def body_probe(b64: str) -> list[float] | None:
        probes.append(b64)
        return list(_BODY_PROBE)

    async def blob_probe(b64: str, box: list[float]) -> str | None:
        asks.append((b64, box))
        # The narrow left-edge stamp is furniture; the wide drawing on page 3 is content.
        return "furniture" if box[0] < 0.05 and box[2] < 0.15 else "content"

    result, state = asyncio.run(furniture.analyze_furniture(
        figures, "paper.pdf", 6, body_probe=body_probe, blob_probe=blob_probe, run_blocking=_blocking,
    ))
    assert state == "miss"
    assert result["why"] == "ok"
    assert len(probes) == 2                    # page 1 and the middle page
    assert result["repeat"] >= 2               # header and footer repeat on every page
    assert result["asked"] == len(asks) >= 2   # the stamp and the wide figure are one-offs
    x, y, w, h = result["box"]
    # Header baseline is at 750/792 from the bottom (top ~0.04-0.06); footer at 40/792 (~0.95).
    assert y > 0.06, result
    assert y + h < 0.93, result
    # The stamp (x~0.02) was cut away; the wide figure (to x~0.965) kept the right edge wide.
    assert x > 0.05, result
    assert x + w > 0.95, result

    # Second call reads back the stored analysis without any model call.
    probes.clear()
    asks.clear()
    again, state2 = asyncio.run(furniture.analyze_furniture(
        figures, "paper.pdf", 6, body_probe=body_probe, blob_probe=blob_probe, run_blocking=_blocking,
    ))
    assert state2 == "hit" and again == result and probes == [] and asks == []


@needs_poppler
def test_furniture_unanswered_blobs_are_kept_and_no_body_is_not_cached(tmp_path: Path) -> None:
    figures = _cache(tmp_path, paper_pdf(6))

    async def body_probe(b64: str) -> list[float] | None:
        return list(_BODY_PROBE)

    async def slow_probe(b64: str, box: list[float]) -> str | None:
        await asyncio.sleep(1.0)
        return "furniture"

    result, _ = asyncio.run(furniture.analyze_furniture(
        figures, "paper.pdf", 6, body_probe=body_probe, blob_probe=slow_probe, run_blocking=_blocking,
        ask_budget_s=0.05,
    ))
    assert any("timeout -> kept" in item for item in result["detail"])
    # Kept stamp: the box reaches the left edge where the stamp sits.
    assert result["box"][0] < 0.05

    async def no_body(b64: str) -> list[float] | None:
        return None

    other = _cache(tmp_path, paper_pdf(4, stamp_page=None), name="other.pdf")
    empty, state = asyncio.run(furniture.analyze_furniture(
        other, "other.pdf", 4, body_probe=no_body, blob_probe=slow_probe, run_blocking=_blocking,
    ))
    assert empty == {"box": None, "why": "model_no_body", "asked": 0} and state == "miss"
    assert other.lookup("other.pdf", "furniture", 1, "furniture-v1-p4") is None


def test_pure_furniture_helpers_match_legacy_rules() -> None:
    assert furniture.union([0.1, 0.1, 0.2, 0.2], [0.2, 0.05, 0.3, 0.1]) == [0.1, 0.05, 0.4, 0.25]
    scan = {"repeat": [{"box": [0, 0, 1, 0.05]}],
            "ask": [{"page": 1, "side": "left", "box": [0, 0.4, 0.03, 0.2]},
                    {"page": 3, "side": "right", "box": [0.9, 0.5, 0.08, 0.1]}]}
    picked = furniture.furniture_pick(scan, {"1:left": "decor", "3:right": "content"})
    assert picked == [(None, [0, 0, 1, 0.05]), (1, [0, 0.4, 0.03, 0.2])]
    assert furniture.to_fraction((10, 20, 29, 39), 100, 200, pad=0) == [0.1, 0.1, 0.2, 0.1]
    frames = furniture.parse_pgm_frames(b"P5\n2 1\n255\n\x00\xff" + b"P5\n1 1\n255\n\x10")
    assert frames == [(2, 1, b"\x00\xff"), (1, 1, b"\x10")]
    # A blob outside the candidate on a minority of pages is asked about, never silently removed.
    page = (10, 10, bytes([255] * 100))
    marked = bytearray(page[2])
    marked[5 * 10 + 0] = 0
    grays = {1: (10, 10, bytes(marked)), 2: page, 3: page}
    result = furniture.furniture_scan(grays, 3, [0.2, 0.2, 0.6, 0.6])
    assert result["repeat"] == [] and [item["side"] for item in result["ask"]] == ["left"]


def test_negative_control_scratch_copy_without_repeat_guard_removes_one_offs() -> None:
    """Mutation check on a scratch copy: dropping the repeat threshold reclassifies a one-off as furniture."""
    source = Path(furniture.__file__).read_text(encoding="utf-8")
    guard = "need = max(2, int(round(pages * FURN_REPEAT)))"
    assert guard in source
    namespace: dict[str, object] = {"__name__": "mutated_furniture"}
    exec(compile(source.replace(guard, "need = 1"), "mutated_furniture", "exec"), namespace)
    page = (10, 10, bytes([255] * 100))
    marked = bytearray(page[2])
    marked[5 * 10] = 0
    grays = {1: (10, 10, bytes(marked)), 2: page, 3: page}
    mutated = namespace["furniture_scan"](grays, 3, [0.2, 0.2, 0.6, 0.6])
    original = furniture.furniture_scan(grays, 3, [0.2, 0.2, 0.6, 0.6])
    assert original["repeat"] == [] and len(original["ask"]) == 1
    assert len(mutated["repeat"]) == 1 and mutated["ask"] == []


@needs_poppler
def test_page_svg_cached_by_content_and_out_of_range_page(tmp_path: Path) -> None:
    figures = _cache(tmp_path, paper_pdf(2))
    gz, hit = figvec.page_svg(figures, "paper.pdf", 1)
    assert gz is not None and hit is False
    svg = gzip.decompress(gz)
    assert b"<svg" in svg[:400] and b'width="612pt"' in svg[:400]
    gz2, hit2 = figvec.page_svg(figures, "paper.pdf", 1)
    assert gz2 == gz and hit2 is True
    # Byte-identical copy under another name shares the derivative.
    (figures.root / "copy.pdf").write_bytes((figures.root / "paper.pdf").read_bytes())
    assert figvec.page_svg(figures, "copy.pdf", 1)[1] is True
    assert figvec.page_svg(figures, "paper.pdf", 9) == (None, False)


@needs_poppler
def test_figvec_crop_reframes_folds_and_rejects_empty_regions(tmp_path: Path) -> None:
    marks = "".join(f"0 0 0 rg {100 + 12 * i} 300 m {106 + 12 * i} 300 l {103 + 12 * i} 306 l h f\n" for i in range(20))
    pdf = build_pdf([[(72, 700, 12, "Figure page")]], drawings={1: marks})
    figures = _cache(tmp_path, pdf)
    # Region around the marks: x 90..360pt, y from top (792-320)..(792-290).
    box = (90 / 612 * 100, (792 - 320) / 792 * 100, 270 / 612 * 100, 40 / 792 * 100)
    result, hit = figvec.build_figvec(figures, "paper.pdf", 1, *box)
    assert result["ok"] is True and hit is False
    svg = gzip.decompress(result["gz"]).decode()
    x, y, w, h = figvec.crop_rect((612.0, 792.0), *box)
    assert f'viewBox="{x} {y} {w} {h}"' in svg
    assert '-figvec-defs"' in svg and "<use" in svg       # 20 identical triangles folded, ids namespaced
    assert "<clipPath" not in svg or "<clipPath><g" not in svg
    cached, hit2 = figvec.build_figvec(figures, "paper.pdf", 1, *box)
    assert hit2 is True and cached["gz"] == result["gz"]
    empty, _ = figvec.build_figvec(figures, "paper.pdf", 1, 60.0, 80.0, 10.0, 5.0)
    assert empty == {"ok": False, "why": "empty"}
    assert figvec.build_figvec(figures, "paper.pdf", 1, 60.0, 80.0, 10.0, 5.0) == (empty, True)


def test_fold_namespace_and_prune_pure_rules() -> None:
    paths = "".join(f'<path d="M {10 + i} 20 L {12 + i} 20 L {11 + i} 22 Z" fill="black"/>' for i in range(3))
    svg = f'<svg xmlns="http://www.w3.org/2000/svg" width="100pt" height="100pt" viewBox="0 0 100 100">{paths}</svg>'
    folded, count, shapes = figvec.fold(svg)
    assert (count, shapes) == (3, 1)
    assert folded.count("<use ") == 3 and 'xmlns:xlink="http://www.w3.org/1999/xlink"' in folded
    assert 'transform="translate(10,20)"' in folded
    # Paths with clip-path are never folded (not an equivalent rewrite).
    clipped = svg.replace('fill="black"', 'clip-path="url(#c)"')
    assert figvec.fold(clipped)[1] == 0
    spaced = figvec.namespace_ids('<svg><clipPath id="clip-1"/><g clip-path="url(#clip-1)"/><use xlink:href="#x"/></svg>',
                                  "fvabc")
    assert 'id="fvabc-clip-1"' in spaced and "url(#fvabc-clip-1)" in spaced and 'href="#x"' in spaced
    far = '<svg width="100pt" height="100pt"><path d="M 500 500 L 510 510 Z"/><path d="M 10 10 L 20 20 Z"/></svg>'
    pruned, removed = figvec.prune(far, (0, 0, 50, 50))
    assert removed == 1 and "M 10 10" in pruned and "M 500 500" not in pruned
    assert figvec.prune('<svg><g transform="scale(2)"><path d="M 900 900 Z"/></g></svg>', (0, 0, 1, 1))[1] == 0
    assert figvec.crop_rect((612.0, 792.0), 10.0, 10.0, 10.0, 10.0) == (61, 79, 62, 80)
