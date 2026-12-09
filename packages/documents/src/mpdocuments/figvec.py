"""True-vector figure crops and whole-page SVG from pdftocairo output.

A figure crop renders the whole page as SVG (cairo keeps transparency vector), checks the region has
ink in pixels, prunes leaves that lie completely outside the crop, folds paths that differ only by
position into ``<use>`` references, namespaces ids so several inline SVGs never collide, and finally
sets the viewBox to the crop. The regex surgery targets pdftocairo's machine-generated SVG only and
always fails open (keeps an element) when geometry cannot be determined.
"""

from __future__ import annotations

import collections
import gzip
import hashlib
import math
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from typing import Any

from mpcore.process import run_argv
from mpdocuments._artifacts import _Runner
from mpdocuments.figures import FigureCache

GZIP_LEVEL = 3
QUANT = 3
MIN_COUNT = 3
KEEP_MARGIN = 16
GLYPH_MARGIN = 24
FIGVEC_V = 3
PAGESVG_V = 1
_MAX_SVG_BYTES = 64 * 1024 * 1024

PATH_RE = re.compile(r"<path\b[^>]*?/>", re.S)
D_RE = re.compile(r'\sd="([^"]*)"', re.S)
ID_RE = re.compile(r'\sid="([^"]*)"')
NUM_RE = r"-?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?"
TOK_RE = re.compile(r"[MmLlHhVvCcSsQqTtAaZz]|" + NUM_RE)
SVG_OPEN = re.compile(r"<svg\b[^>]*?>", re.S)
_PROT_RE = re.compile(r"<(defs|symbol|mask|pattern|filter|clipPath|marker)\b.*?</\1>", re.S)
_LEAF_TAG_RE = re.compile(r"<(?:path|use|image)\b")
_G_TRANSFORM_RE = re.compile(r"<g\b[^>]*\btransform=")
_REF_RE = re.compile(r'href="#([^"]+)"|url\(#([^)]+)\)')
_URL_RE = re.compile(r"url\(#([^)]+)\)")
_XLINK_HREF_RE = re.compile(r'((?:xlink:)?)href="#([^"]+)"')
_USE_HREF_RE = re.compile(r'href="#([^"]+)"')
_NON_MLCZ_RE = re.compile(r"[A-DF-Za-df-z]")
_TRANSFORM_ATTR_RE = re.compile(r'\btransform="([^"]*)"')
_IMG_ID_RE = re.compile(r'<image\b[^>]*?\sid="([^"]+)"')
_XY_RE = re.compile(r'\sx="(-?[\d.eE]+)"[^>]*\sy="(-?[\d.eE]+)"')
_IMG_ATTR_RE = {k: re.compile(r'\s%s="(-?[\d.eE]+)"' % k) for k in ("x", "y", "width", "height")}
_USE_TAG_RE = re.compile(r"<use\b[^>]*?/>")
_IMAGE_TAG_RE = re.compile(r"<image\b[^>]*?/>")
_EMPTY_G_RE = re.compile(r"<g\b[^>]*>\s*</g>")
_MASK_BLK_RE = re.compile(r'<mask\b[^>]*\sid="([^"]+)"[^>]*>.*?</mask>', re.S)
_DEFS_BLK_RE = re.compile(r"<defs\b.*?</defs>", re.S)
_DEFS_G_RE = re.compile(r'<g\b[^>]*\sid="[^"]+"[^>]*>(?:(?!<g\b|</g>).)*?</g>', re.S)
_SYMBOL_BLK_RE = re.compile(r"<symbol\b[^>]*>.*?</symbol>", re.S)
_SVG_W_PT_RE = re.compile(r'\bwidth="([\d.]+)pt"')
_SVG_H_PT_RE = re.compile(r'\bheight="([\d.]+)pt"')
_SVG_W_RE = re.compile(r'width="[^"]*"')
_SVG_H_RE = re.compile(r'height="[^"]*"')
_SVG_VB_RE = re.compile(r'viewBox="[^"]*"')
_TF_MAT = re.compile(r"matrix\(\s*(-?[\d.eE]+)[,\s]+(-?[\d.eE]+)[,\s]+(-?[\d.eE]+)[,\s]+(-?[\d.eE]+)[,\s]+"
                     r"(-?[\d.eE]+)[,\s]+(-?[\d.eE]+)\s*\)")
_TF_TRA = re.compile(r"translate\(\s*(-?[\d.eE]+)(?:[,\s]+(-?[\d.eE]+))?\s*\)")
_NUMS = re.compile(NUM_RE)


def _fmt(value: float) -> str:
    return (f"{value:.6f}".rstrip("0").rstrip(".")) or "0"


def _normalize_d(d: str, quant: int = QUANT) -> tuple[str | None, str | None, tuple[float, float] | None]:
    """Translate a path to its first point: (quantized signature, exact shape, origin) or Nones."""
    tokens = TOK_RE.findall(d)
    x0 = y0 = None
    for token in tokens:
        if token[0] <= "9":
            if x0 is None:
                x0 = float(token)
            else:
                y0 = float(token)
                break
    if x0 is None or y0 is None:
        return None, None, None
    sig: list[str] = []
    exact: list[str] = []
    index = 0
    spec = f".{quant}f"
    for token in tokens:
        if token[0] <= "9":
            value = float(token) - (x0 if (index & 1) == 0 else y0)
            sig.append(format(value, spec))
            exact.append(_fmt(value))
            index += 1
        else:
            sig.append(token)
            exact.append(token)
            if token in "MmZz":
                index = 0
    return " ".join(sig), " ".join(exact), (x0, y0)


def _attrs_except_d_and_id(tag: str) -> str:
    inner = tag[len("<path"):-len("/>")]
    inner = D_RE.sub(" ", inner, count=1)
    inner = ID_RE.sub(" ", inner, count=1)
    return " ".join(inner.split())


def _leaves(svg: str) -> int:
    """Count drawable leaves (path/use/image) outside protected definition blocks."""
    return len(_LEAF_TAG_RE.findall(_PROT_RE.sub("", svg)))


def _tf_apply(transform: str, points: list[tuple[float, float]]) -> list[tuple[float, float]] | None:
    if not transform:
        return points
    match = _TF_MAT.fullmatch(transform.strip())
    if match:
        a, b, c, d, e, f = (float(g) for g in match.groups())
        return [(a * x + c * y + e, b * x + d * y + f) for x, y in points]
    match = _TF_TRA.fullmatch(transform.strip())
    if match:
        tx, ty = float(match.group(1)), float(match.group(2) or 0)
        return [(x + tx, y + ty) for x, y in points]
    return None


def _collect_refs(svg: str) -> set[str]:
    return {a or b for a, b in _REF_RE.findall(svg)}


def prune(svg: str, rect: tuple[float, float, float, float]) -> tuple[str, int]:
    """Remove leaves completely outside rect (page points) and orphaned definitions; fail open otherwise."""
    if _G_TRANSFORM_RE.search(svg):
        return svg, 0
    x, y, w, h = rect
    lo_x, hi_x, lo_y, hi_y = x - KEEP_MARGIN, x + w + KEEP_MARGIN, y - KEEP_MARGIN, y + h + KEEP_MARGIN
    removed = [0]
    refs0 = _collect_refs(svg)
    img_ids = set(_IMG_ID_RE.findall(svg))
    mlcz = frozenset("MLCZ")

    def is_def(tag: str) -> bool:
        match = ID_RE.search(tag)
        return bool(match and match.group(1) in refs0)

    def outside(points: list[tuple[float, float]], extra: float = 0) -> bool:
        xs = [p[0] for p in points]
        ys = [p[1] for p in points]
        return (max(xs) < lo_x - extra or min(xs) > hi_x + extra
                or max(ys) < lo_y - extra or min(ys) > hi_y + extra)

    def path(match: re.Match[str]) -> str:
        tag = match.group(0)
        if is_def(tag):
            return tag
        md = D_RE.search(tag)
        if not md:
            return tag
        d = md.group(1)
        if not mlcz.issuperset(_NON_MLCZ_RE.findall(d)):
            return tag
        nums = [float(t) for t in _NUMS.findall(d)]
        if len(nums) < 2:
            return tag
        points: list[tuple[float, float]] | None = list(zip(nums[0::2], nums[1::2]))
        mt = _TRANSFORM_ATTR_RE.search(tag)
        if mt:
            points = _tf_apply(mt.group(1), points)
            if points is None:
                return tag
        if outside(points):
            removed[0] += 1
            return ""
        return tag

    def use(match: re.Match[str]) -> str:
        tag = match.group(0)
        mh = _USE_HREF_RE.search(tag)
        if mh and mh.group(1) in img_ids:
            return tag
        pxy = _XY_RE.search(tag)
        if pxy:
            point: list[tuple[float, float]] | None = [(float(pxy.group(1)), float(pxy.group(2)))]
        else:
            mt = _TRANSFORM_ATTR_RE.search(tag)
            point = _tf_apply(mt.group(1), [(0.0, 0.0)]) if mt else None
            if point is None:
                return tag
        if outside(point, GLYPH_MARGIN):
            removed[0] += 1
            return ""
        return tag

    def image(match: re.Match[str]) -> str:
        tag = match.group(0)
        if is_def(tag):
            return tag
        attrs: dict[str, float] = {}
        for key, rx in _IMG_ATTR_RE.items():
            mv = rx.search(tag)
            if not mv:
                return tag
            attrs[key] = float(mv.group(1))
        points: list[tuple[float, float]] | None = [
            (attrs["x"], attrs["y"]), (attrs["x"] + attrs["width"], attrs["y"]),
            (attrs["x"], attrs["y"] + attrs["height"]), (attrs["x"] + attrs["width"], attrs["y"] + attrs["height"]),
        ]
        mt = _TRANSFORM_ATTR_RE.search(tag)
        if mt:
            points = _tf_apply(mt.group(1), points)
            if points is None:
                return tag
        if outside(points):
            removed[0] += 1
            return ""
        return tag

    def leaf_pass(segment: str) -> str:
        segment = PATH_RE.sub(path, segment)
        segment = _USE_TAG_RE.sub(use, segment)
        return _IMAGE_TAG_RE.sub(image, segment)

    parts: list[str] = []
    last = 0
    for block in _PROT_RE.finditer(svg):
        parts.append(leaf_pass(svg[last:block.start()]))
        parts.append(block.group(0))
        last = block.end()
    parts.append(leaf_pass(svg[last:]))
    out = "".join(parts)

    refs: set[str] | None = None
    for _ in range(4):
        before = len(out)
        out = _EMPTY_G_RE.sub("", out)
        refs = _collect_refs(out)
        after_groups = len(out)
        out = _MASK_BLK_RE.sub(lambda m: "" if m.group(1) not in refs else m.group(0), out)
        if len(out) == before:
            break
        if len(out) != after_groups:
            refs = None
    if refs is None:
        refs = _collect_refs(out)
    live_refs = refs

    def orphan(match: re.Match[str]) -> str:
        tag = match.group(0)
        mid = ID_RE.search(tag)
        if mid and mid.group(1) in refs0 and mid.group(1) not in live_refs:
            removed[0] += 1
            return ""
        return tag

    out = _IMAGE_TAG_RE.sub(orphan, out)

    def dead(match: re.Match[str]) -> str:
        mid = ID_RE.search(match.group(0))
        if mid and mid.group(1) not in live_refs:
            removed[0] += 1
            return ""
        return match.group(0)

    out = _DEFS_BLK_RE.sub(lambda m: _SYMBOL_BLK_RE.sub(dead, _DEFS_G_RE.sub(dead, m.group(0))), out)
    out = _SYMBOL_BLK_RE.sub(dead, out)
    return out, removed[0]


def fold(svg: str, min_count: int = MIN_COUNT, quant: int = QUANT) -> tuple[str, int, int]:
    """Fold paths identical up to translation into bare ``<use>`` elements; returns (svg, folded, shapes)."""
    counts: collections.Counter[str] = collections.Counter()
    canon: dict[str, str] = {}
    cache: dict[str, tuple[str | None, tuple[float, float] | None]] = {}
    for tag in PATH_RE.findall(svg):
        md = D_RE.search(tag)
        if not md:
            continue
        d = md.group(1)
        known = cache.get(d)
        if known is not None:
            if known[0] is not None:
                counts[known[0]] += 1
            continue
        sig, exact, origin = _normalize_d(d, quant)
        cache[d] = (sig, origin)
        if sig is None or exact is None:
            continue
        counts[sig] += 1
        canon.setdefault(sig, exact)
    shared = {sig: f"fv{i}" for i, (sig, count) in enumerate(counts.most_common()) if count >= min_count}
    if not shared:
        return svg, 0, 0
    folded = [0]

    def repl(match: re.Match[str]) -> str:
        tag = match.group(0)
        md = D_RE.search(tag)
        if not md:
            return tag
        sig, origin = cache.get(md.group(1)) or _normalize_d(md.group(1), quant)[::2]
        if sig not in shared or origin is None:
            return tag
        rest = _attrs_except_d_and_id(tag)
        # clip-path on the element would apply after the added translate: not an equivalent rewrite.
        if "clip-path" in rest:
            return tag
        folded[0] += 1
        mt = _TRANSFORM_ATTR_RE.search(rest)
        pre = (mt.group(1).strip() + " ") if mt else ""
        rest = _TRANSFORM_ATTR_RE.sub("", rest).strip() if mt else rest
        attrs = (rest + " ") if rest else ""
        return (f'<use {attrs}xlink:href="#{shared[sig]}" '
                f'transform="{pre}translate({_fmt(origin[0])},{_fmt(origin[1])})" />')

    out = PATH_RE.sub(repl, svg)
    defs = "".join(f'<path id="{name}" d="{canon[sig]}"/>' for sig, name in shared.items())
    head = SVG_OPEN.search(out)
    if not head:
        return svg, 0, 0
    out = out[:head.end()] + f'<defs id="figvec-defs">{defs}</defs>' + out[head.end():]
    if "xmlns:xlink" not in out:
        opening = head.group(0)
        out = out.replace(opening, opening[:-1] + ' xmlns:xlink="http://www.w3.org/1999/xlink">', 1)
    return out, folded[0], len(shared)


def namespace_ids(svg: str, tag: str) -> str:
    """Prefix every id defined in the SVG (and its url()/href references) deterministically with tag."""
    ids = set(ID_RE.findall(svg))
    if not ids:
        return svg
    out = ID_RE.sub(lambda m: f' id="{tag}-{m.group(1)}"' if m.group(1) in ids else m.group(0), svg)
    out = _URL_RE.sub(lambda m: f"url(#{tag}-{m.group(1)})" if m.group(1) in ids else m.group(0), out)
    return _XLINK_HREF_RE.sub(
        lambda m: f'{m.group(1)}href="#{tag}-{m.group(2)}"' if m.group(2) in ids else m.group(0), out)


def _reframe(svg: str, rect: tuple[float, float, float, float]) -> str:
    """Set width/height/viewBox to the crop (page points) and paint a white background rectangle."""
    head = SVG_OPEN.search(svg)
    if not head:
        return svg
    x, y, w, h = rect
    opening = head.group(0)
    updated = _SVG_W_RE.sub(f'width="{w}pt"', opening, count=1)
    updated = _SVG_H_RE.sub(f'height="{h}pt"', updated, count=1)
    updated = _SVG_VB_RE.sub(f'viewBox="{x} {y} {w} {h}"', updated, count=1)
    background = f'<rect x="{x}" y="{y}" width="{w}" height="{h}" fill="#ffffff"/>'
    return svg.replace(opening, updated + background, 1)


def _page_size(svg: str) -> tuple[float, float] | None:
    """Read the page size in points from pdftocairo's ``<svg width="..pt" height="..pt">`` header."""
    head = SVG_OPEN.search(svg)
    if not head:
        return None
    mw, mh = _SVG_W_PT_RE.search(head.group(0)), _SVG_H_PT_RE.search(head.group(0))
    if not (mw and mh):
        return None
    width, height = float(mw.group(1)), float(mh.group(1))
    return (width, height) if width > 0 and height > 0 else None


_PDFINFO_SIZE_RE = re.compile(r"Page\s+\d+\s+size:\s*([\d.]+)\s*x\s*([\d.]+)")


def _page_size_pdfinfo(pdf: Path, page: int, *, runner: _Runner = run_argv, timeout: float = 20.0) -> tuple[float, float] | None:
    """Fallback page size lookup via pdfinfo when the SVG header lacks pt dimensions."""
    result = runner(["pdfinfo", "-f", str(page), "-l", str(page), str(pdf)], cwd=pdf.parent, timeout=timeout)
    if result.timed_out or result.returncode != 0:
        return None
    match = _PDFINFO_SIZE_RE.search(result.stdout.decode("utf-8", "replace"))
    if not match:
        return None
    width, height = float(match.group(1)), float(match.group(2))
    return (width, height) if width > 0 and height > 0 else None


def crop_rect(size: tuple[float, float], left: float, top: float, width: float, height: float) -> tuple[int, int, int, int]:
    """Page-percentage box to an outward-rounded integer point rectangle (x, y, w, h)."""
    pw, ph = size
    x = max(0, math.floor(pw * left / 100))
    y = max(0, math.floor(ph * top / 100))
    x1 = min(pw, math.ceil(pw * (left + width) / 100))
    y1 = min(ph, math.ceil(ph * (top + height) / 100))
    return x, y, max(1, int(x1 - x)), max(1, int(y1 - y))


def _render_page_svg(pdf: Path, page: int, *, runner: _Runner = run_argv, timeout: float = 20.0) -> bytes | None:
    """Render one page to SVG bytes with pdftocairo; None when the page cannot be rendered."""
    with TemporaryDirectory(prefix="mpfigvec-") as scratch:
        work = Path(scratch).resolve()
        result = runner(["pdftocairo", "-svg", "-f", str(page), "-l", str(page), str(pdf), str(work / "page.svg")],
                        cwd=work, timeout=timeout)
        out = work / "page.svg"
        if result.timed_out or result.returncode != 0 or not out.is_file():
            return None
        data = out.read_bytes()
        if not data or len(data) > _MAX_SVG_BYTES or b"<svg" not in data[:4096]:
            return None
        return data


def _region_has_ink(pdf: Path, page: int, rect: tuple[int, int, int, int], *, runner: _Runner = run_argv) -> bool:
    """Pixel check that a point rectangle has ink (72 dpi so pixels equal points); errors count as ink."""
    x, y, w, h = rect
    with TemporaryDirectory(prefix="mpfigvec-") as scratch:
        work = Path(scratch).resolve()
        result = runner(["pdftoppm", "-gray", "-r", "72", "-f", str(page), "-l", str(page), "-x", str(x),
                         "-y", str(y), "-W", str(w), "-H", str(h), "-singlefile", str(pdf), str(work / "region")],
                        cwd=work, timeout=25.0)
        out = work / "region.pgm"
        if result.timed_out or result.returncode != 0 or not out.is_file():
            return True
        data = out.read_bytes()
    parts = data.split(b"\n", 3)
    if len(parts) < 4 or not parts[0].startswith(b"P5"):
        return True
    body = parts[3]
    dark = sum(1 for value in body[:512 * 1024] if value < 245)
    return dark > max(8, len(body) // 5000)


def _build_figvec_svg(pdf: Path, page: int, left: float, top: float, width: float, height: float, *,
                     runner: _Runner = run_argv, page_svg_bytes: bytes | None = None) -> dict[str, Any]:
    """Crop one page region to an inline-ready gzipped SVG; {"ok": False, "why"} when it must not be used."""
    raw = page_svg_bytes if page_svg_bytes is not None else _render_page_svg(pdf, page, runner=runner)
    if raw is None:
        return {"ok": False, "why": "crop_failed"}
    svg = raw.decode("utf-8", "replace")
    size = _page_size(svg) or _page_size_pdfinfo(pdf, page, runner=runner)
    if size is None:
        return {"ok": False, "why": "crop_failed"}
    rect = crop_rect(size, left, top, width, height)
    if not _region_has_ink(pdf, page, rect, runner=runner):
        return {"ok": False, "why": "empty"}
    before = _leaves(svg)
    svg, pruned = prune(svg, rect)
    if before and not _leaves(svg):
        return {"ok": False, "why": "pruned_empty"}
    folded, nfold, nshape = fold(svg)
    tag = "fv" + hashlib.sha1(f"{page}:{rect}".encode()).hexdigest()[:8]
    folded = _reframe(namespace_ids(folded, tag), rect)
    gz = gzip.compress(folded.encode("utf-8"), GZIP_LEVEL)
    return {"ok": True, "gz": gz, "raw": len(folded), "gzip": len(gz), "folded": nfold, "shapes": nshape,
            "before": len(svg), "pruned": pruned, "rect": list(rect)}


def page_svg(figure_cache: FigureCache, source: str, page: int, *, runner: _Runner = run_argv) -> tuple[bytes | None, bool]:
    """Gzipped whole-page SVG (unfolded, unpruned) cached by content; returns (gzip or None, cache_hit)."""
    built = [False]
    failed = [False]

    def produce(pdf: Path) -> bytes:
        built[0] = True
        data = _render_page_svg(pdf, page, runner=runner)
        if data is None:
            failed[0] = True
            raise _RenderFailed("page SVG render failed")
        return gzip.compress(data, GZIP_LEVEL)

    try:
        entry = figure_cache.get_or_build(source, "pagesvg", version=PAGESVG_V, variant=f"p{page}", producer=produce)
    except _RenderFailed:
        return None, False
    return Path(entry.path).read_bytes(), not built[0]


class _RenderFailed(RuntimeError):
    pass


def build_figvec(figure_cache: FigureCache, source: str, page: int, left: float, top: float, width: float,
                 height: float, *, runner: _Runner = run_argv) -> tuple[dict[str, Any], bool]:
    """Cached figure crop; ok/empty/pruned_empty outcomes are cached, transient failures are not."""
    variant = f"p{page}-{round(left, 4)}-{round(top, 4)}-{round(width, 4)}-{round(height, 4)}-{MIN_COUNT}-{QUANT}"
    cached = figure_cache.lookup(source, "figvec", FIGVEC_V, variant)
    if cached is not None:
        data = Path(cached.path).read_bytes()
        if data.startswith(b"!"):
            return {"ok": False, "why": data[1:].decode("ascii", "replace")}, True
        return {"ok": True, "gz": data, "gzip": len(data)}, True
    gz_page, _ = page_svg(figure_cache, source, page, runner=runner)
    if gz_page is None:
        return {"ok": False, "why": "crop_failed"}, False
    result: dict[str, Any] = {}

    def produce(pdf: Path) -> bytes:
        result.update(_build_figvec_svg(pdf, page, left, top, width, height, runner=runner,
                                       page_svg_bytes=gzip.decompress(gz_page)))
        if result.get("ok"):
            return result["gz"]
        if result.get("why") in ("empty", "pruned_empty"):
            return b"!" + str(result["why"]).encode("ascii")
        raise _RenderFailed(str(result.get("why")))

    try:
        figure_cache.get_or_build(source, "figvec", version=FIGVEC_V, variant=variant, producer=produce)
    except _RenderFailed:
        return result or {"ok": False, "why": "crop_failed"}, False
    return result, False
