"""Conservative SVG path folding and transactional PDF export."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from io import BytesIO
import math
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from typing import Literal

from lxml import etree

from mpcore.fs import write_file_locked
from mpcore.process import ProcessResult, run_argv

from ._pdf import _pdf_problem

_SVG = "http://www.w3.org/2000/svg"
_XLINK_HREF = "{http://www.w3.org/1999/xlink}href"
_XML_BASE = "{http://www.w3.org/XML/1998/namespace}base"
_USE_FRAGMENT = re.compile(r"#[\w.:-]+")
# Element opacity is not inherited by the referenced path.
_PATH_ATTRS = frozenset({
    "d", "fill", "fill-opacity", "fill-rule", "stroke", "stroke-width",
    "stroke-linecap", "stroke-linejoin", "stroke-miterlimit", "stroke-opacity",
    "stroke-dasharray", "stroke-dashoffset", "transform",
})
_NATIVE_FEATURES = frozenset({"filter", "mask", "clip-path", "clippath"})
_Runner = Callable[[Sequence[str]], ProcessResult]


@dataclass(frozen=True)
class FoldResult:
    svg_bytes: bytes
    folded_count: int
    fallback_reason: str | None
    merged_clips: int = 0
    dropped_clips: int = 0


@dataclass(frozen=True)
class PdfExportResult:
    engine: Literal["cairosvg", "inkscape"]
    fallback_reason: str | None


def _parse_svg(data: bytes) -> etree._Element:
    parser = etree.XMLParser(resolve_entities=False, load_dtd=False, no_network=True)
    try:
        root = etree.fromstring(data, parser)
    except etree.XMLSyntaxError:
        raise ValueError("Malformed or unsafe SVG XML.") from None
    if root.getroottree().docinfo.doctype:
        raise ValueError("SVG document types and entity declarations are not allowed.")
    if root.tag not in ("svg", f"{{{_SVG}}}svg"):
        raise ValueError("Expected an SVG root element.")
    return root


def _native_reason(root: etree._Element) -> str | None:
    if root.getroottree().xpath("//processing-instruction()"):
        return "processing_instruction"
    for element in root.iter():
        if not isinstance(element.tag, str):
            continue
        names = {etree.QName(element).localname.lower(), *(name.lower() for name in element.attrib)}
        features = names & _NATIVE_FEATURES
        if features:
            return min(features)
        if names & {"style", "script", "foreignobject"}:
            return "stylesheet_or_dynamic_content"
        if element.tag in ("use", f"{{{_SVG}}}use"):
            references = [element.attrib[name] for name in ("href", _XLINK_HREF) if name in element.attrib]
            if (len(references) != 1 or not _USE_FRAGMENT.fullmatch(references[0])
                    or any(_XML_BASE in node.attrib for node in (element, *element.iterancestors()))):
                return "unsupported_use_reference"
    return None


_CLIP_REF = re.compile(r"url\(#([\w.:-]+)\)")
_CLIP_SHAPES = frozenset({"path", "rect", "circle", "ellipse", "polygon", "polyline", "line"})
_NO_FOLD_SCOPES = frozenset({"defs", "clippath", "mask", "pattern", "marker", "symbol"})
_STYLE_PROPERTIES = _PATH_ATTRS - {"d", "transform"}
_FOLD_ATTRS = _PATH_ATTRS | {"id", "style", "clip-path"}
RISKY_LABELS = {"filter": "filters (blur and similar)", "mask": "masks", "blend": "mix-blend-mode"}


def _local(element: etree._Element) -> str:
    return etree.QName(element).localname.lower() if isinstance(element.tag, str) else ""


def _fold_blocker(root: etree._Element) -> str | None:
    """Reasons that make any folding unsafe; clips are allowed but must be fully tracked."""
    if root.getroottree().xpath("//processing-instruction()"):
        return "processing_instruction"
    clip_ids = {element.get("id") for element in root.iter() if _local(element) == "clippath"}
    for element in root.iter():
        name = _local(element)
        if not name:
            continue
        if name in ("script", "foreignobject"):
            return "stylesheet_or_dynamic_content"
        if name == "style" and _style_targets_folded_elements(element.text or ""):
            # Element-agnostic sheets (matplotlib's `*{...}`) apply to <use> and <path> alike.
            return "stylesheet_or_dynamic_content"
        if name in ("filter", "mask") or {"filter", "mask"} & set(element.attrib):
            return name if name in ("filter", "mask") else min({"filter", "mask"} & set(element.attrib))
        if _XML_BASE in element.attrib:
            return "unsupported_fold_context"
        if "url(" in element.get("style", ""):
            return "untracked_style_reference"
        if name == "use":
            references = [element.attrib[key] for key in ("href", _XLINK_HREF) if key in element.attrib]
            if len(references) != 1 or not _USE_FRAGMENT.fullmatch(references[0]):
                return "unsupported_use_reference"
        if name == "clippath" and any(_local(child) not in _CLIP_SHAPES or len(child)
                                      or "clip-path" in child.attrib for child in element):
            return "unsupported_clip_content"
        if "clip-path" in element.attrib:
            match = _CLIP_REF.fullmatch(element.attrib["clip-path"].strip())
            if match is None or match[1] not in clip_ids:
                return "missing_clip_reference"
    return None


def _style_targets_folded_elements(css: str) -> bool:
    """Conservative guard, not a CSS parser: any mention of path/use, ids, attributes, or url() blocks folding."""
    lowered = css.lower()
    return any(token in lowered for token in ("path", "use", "#", "[", "url("))


def _style_ok(style: str) -> bool:
    for declaration in filter(None, (item.strip() for item in style.split(";"))):
        prop, _, value = declaration.partition(":")
        if prop.strip().lower() not in _STYLE_PROPERTIES or not value.strip():
            return False
    return True


def _foldable(element: etree._Element) -> bool:
    if _local(element) != "path" or not element.get("d") or len(element):
        return False
    if any(_local(node) in _NO_FOLD_SCOPES for node in element.iterancestors()):
        return False
    for key in element.attrib:
        if key.startswith("{"):
            if key.startswith(f"{{{_SVG}}}"):
                return False
            continue  # editor metadata such as inkscape:label stays on the <use>
        if key not in _FOLD_ATTRS:
            return False
    return _style_ok(element.get("style", ""))


def _clip_references(root: etree._Element) -> dict[str, list[etree._Element]]:
    references: dict[str, list[etree._Element]] = defaultdict(list)
    for element in root.iter():
        if isinstance(element.tag, str) and "clip-path" in element.attrib:
            match = _CLIP_REF.fullmatch(element.attrib["clip-path"].strip())
            if match:
                references[match[1]].append(element)
    return references


def _other_references(root: etree._Element, identifier: str) -> bool:
    needles = (f"#{identifier}", f"url(#{identifier})")
    for element in root.iter():
        if not isinstance(element.tag, str):
            continue
        for key, value in element.attrib.items():
            if key != "clip-path" and any(needle in value for needle in needles):
                return True
    return False


def _drop_clips(root: etree._Element, redundant: frozenset[str]) -> int:
    dropped = 0
    references = _clip_references(root)
    for identifier in sorted(redundant):
        if identifier not in references or _other_references(root, identifier):
            continue
        for element in references[identifier]:
            del element.attrib["clip-path"]
            dropped += 1
        for clip in root.iter():
            if _local(clip) == "clippath" and clip.get("id") == identifier:
                clip.getparent().remove(clip)
    return dropped


def _merge_clips(root: etree._Element) -> int:
    canonical: dict[tuple[object, ...], str] = {}
    remap: dict[str, str] = {}
    clips = [element for element in root.iter() if _local(element) == "clippath" and element.get("id")]
    for clip in clips:
        attributes = tuple(sorted((key, value) for key, value in clip.attrib.items() if key != "id"))
        body = tuple(etree.tostring(child, method="c14n") for child in clip)
        key = (attributes, body)
        identifier = clip.get("id")
        if key in canonical and not _other_references(root, identifier):
            remap[identifier] = canonical[key]
        else:
            canonical.setdefault(key, identifier)
    if not remap:
        return 0
    for clip in clips:
        if clip.get("id") in remap:
            clip.getparent().remove(clip)
    for identifier, elements in _clip_references(root).items():
        if identifier in remap:
            for element in elements:
                element.set("clip-path", f"url(#{remap[identifier]})")
    return len(remap)


def fold_svg_safe(svg_bytes: bytes, *, min_count: int = 2, merge_clips: bool = True,
                  redundant_clips: frozenset[str] | set[str] = frozenset()) -> FoldResult:
    """Fold duplicate path geometry into <use>, drop given redundant clips, merge identical clips.

    Redundant clip ids must be proven by the caller (clip box contains the clipped shape box,
    see find_redundant_clips). Untracked references or unsupported content return the input.
    """
    root = _parse_svg(svg_bytes)
    reason = _fold_blocker(root)
    if reason is not None:
        return FoldResult(svg_bytes, 0, reason)
    namespace = f"{{{_SVG}}}" if root.tag.startswith("{") else ""
    groups: dict[str, list[etree._Element]] = defaultdict(list)
    ids = {element.get("id") for element in root.iter() if isinstance(element.tag, str) and element.get("id")}
    for element in root.iter():
        if isinstance(element.tag, str) and _foldable(element):
            groups[element.attrib["d"]].append(element)
    defs = etree.Element(namespace + "defs")
    folded = 0
    serial = 0
    for geometry, elements in groups.items():
        if len(elements) < max(2, min_count):
            continue
        while (identifier := f"mp-fold-{serial}") in ids:
            serial += 1
        serial += 1
        etree.SubElement(defs, namespace + "path", id=identifier, d=geometry)
        for element in elements:
            element.tag = namespace + "use"
            del element.attrib["d"]
            element.set(_XLINK_HREF, f"#{identifier}")
            folded += 1
    dropped = _drop_clips(root, frozenset(redundant_clips))
    merged = _merge_clips(root) if merge_clips else 0
    if folded:
        root.insert(0, defs)
    if not (folded or dropped or merged):
        return FoldResult(svg_bytes, 0, None)
    return FoldResult(etree.tostring(root.getroottree()), folded, None, merged, dropped)


def risky_features(svg_bytes: bytes) -> list[str]:
    """Features cairosvg drops silently: filters, masks, and mix-blend-mode."""
    root = _parse_svg(svg_bytes)
    found: set[str] = set()
    for element in root.iter():
        name = _local(element)
        if not name:
            continue
        style = element.get("style", "")
        text = (element.text or "") if name == "style" else ""
        if name == "filter" or "url(" in element.get("filter", "") or "filter:url(" in style.replace(" ", ""):
            found.add("filter")
        if "url(" in element.get("mask", "") or "mask:url(" in style.replace(" ", ""):
            found.add("mask")
        if "mix-blend-mode" in style or "mix-blend-mode" in element.attrib or "mix-blend-mode" in text:
            found.add("blend")
    return [RISKY_LABELS[key] for key in ("filter", "mask", "blend") if key in found]


def load_inkex(extensions_dir: Path):
    """Import Inkscape's inkex without writing bytecode into the signed app; return (module, reason)."""
    import importlib
    import sys

    if str(extensions_dir) not in sys.path:
        sys.path.append(str(extensions_dir))
    previous = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        return importlib.import_module("inkex"), None
    except ModuleNotFoundError as exc:
        return None, f"missing {exc.name}"
    except Exception as exc:  # noqa: BLE001 - any import failure only disables clip pruning
        return None, f"{type(exc).__name__}: {exc}"
    finally:
        sys.dont_write_bytecode = previous


def _finite(box) -> bool:
    if box is None:
        return False
    try:
        values = (box.left, box.right, box.top, box.bottom)
    except Exception:  # noqa: BLE001 - inkex raises various errors for empty boxes
        return False
    return all(math.isfinite(value) for value in values) and box.right >= box.left and box.bottom >= box.top


def _contains(outer, inner, epsilon: float = 1e-6) -> bool:
    return (outer.left <= inner.left + epsilon and outer.right >= inner.right - epsilon
            and outer.top <= inner.top + epsilon and outer.bottom >= inner.bottom - epsilon)


def find_redundant_clips(svg_bytes: bytes, inkex) -> set[str]:
    """Clip ids whose box contains every referencing element's unclipped shape box.

    Uses shape_box (not bounding_box, which already applies the clip) in the referencing
    element's own user space; unknown or infinite boxes keep the clip.
    """
    svg = inkex.load_svg(svg_bytes).getroot()
    verdict: dict[str, bool] = {}
    for element in svg.iter():
        reference = element.get("clip-path") if isinstance(element.tag, str) else None
        if not reference or not reference.startswith("url(#"):
            continue
        identifier = reference[5:-1]
        clip = svg.getElementById(identifier)
        if clip is None:
            continue
        if (clip.get("clipPathUnits") or "userSpaceOnUse") != "userSpaceOnUse":
            verdict[identifier] = False
            continue
        try:
            own = element.composed_transform()
            clip_box = None
            for child in clip:
                box = child.shape_box(transform=own)
                clip_box = box if clip_box is None else clip_box + box
            element_box = element.shape_box()
        except Exception:  # noqa: BLE001 - unknown geometry keeps the clip
            verdict[identifier] = False
            continue
        ok = _finite(clip_box) and _finite(element_box) and _contains(clip_box, element_box)
        verdict[identifier] = verdict.get(identifier, True) and ok
    return {identifier for identifier, ok in verdict.items() if ok}


def _export(runner: _Runner, argv: list[str], draft: Path) -> bytes | None:
    try:
        result = runner(argv)
        if result.timed_out or result.returncode != 0:
            return None
        output = draft.read_bytes()
    except FileNotFoundError:
        return None
    problem = _pdf_problem(BytesIO(output))
    if problem == "pdf_validator_unavailable":
        raise RuntimeError("PDF validation requires pypdf in the runtime Python environment.")
    return output if problem is None else None


def _require_distinct(source: Path, destination: Path) -> None:
    try:
        same = destination.samefile(source)
    except FileNotFoundError:
        return
    if same:
        raise ValueError("PDF destination must differ from the source SVG.")


def export_pdf_with_fallback(
    svg_path: Path, out_pdf: Path, *, runner: _Runner = run_argv,
) -> PdfExportResult:
    """Export a trusted local SVG, routing unsupported features to native Inkscape."""
    source = svg_path.resolve(strict=True)
    _require_distinct(source, out_pdf)
    root = _parse_svg(source.read_bytes())
    reason = _native_reason(root)
    with TemporaryDirectory(prefix="mp-svg-export-") as staging:
        pdf = None
        if reason is None:
            draft = Path(staging) / "fast.pdf"
            pdf = _export(runner, ["cairosvg", "-f", "pdf", "-o", str(draft), str(source)], draft)
            if pdf is None:
                reason = "fast_export_failed"
        if pdf is None:
            draft = Path(staging) / "native.pdf"
            pdf = _export(runner, ["inkscape", "--export-type=pdf", f"--export-filename={draft}", str(source)], draft)
            if pdf is None:
                raise RuntimeError("Native Inkscape export failed or did not produce a valid PDF.")
        write_file_locked(out_pdf, pdf, mode="atomic", validate=lambda _: _require_distinct(source, out_pdf))
    return PdfExportResult("inkscape" if reason is not None else "cairosvg", reason)


def main(argv: Sequence[str] | None = None) -> int:
    """`python -m macos_pdf_tools.inkscape check SRC` or `fold SRC DST [--min-count N] [--inkex-path DIR]`."""
    import argparse
    import sys

    parser = argparse.ArgumentParser(prog="python -m macos_pdf_tools.inkscape")
    commands = parser.add_subparsers(dest="command", required=True)
    check = commands.add_parser("check", help="List features cairosvg would drop.")
    check.add_argument("src", type=Path)
    fold = commands.add_parser("fold", help="Fold duplicate paths and clips into a new SVG.")
    fold.add_argument("src", type=Path)
    fold.add_argument("dst", type=Path)
    fold.add_argument("--min-count", type=int, default=20)
    fold.add_argument("--no-drop-self-clips", action="store_true")
    fold.add_argument("--inkex-path", type=Path)
    args = parser.parse_args(argv)
    data = args.src.read_bytes()
    if args.command == "check":
        for label in risky_features(data):
            print(label)
        return 0
    redundant: set[str] = set()
    if not args.no_drop_self_clips:
        inkex, why = load_inkex(args.inkex_path) if args.inkex_path else (None, "no inkex path given")
        if inkex is None:
            print(f"  redundant clip removal skipped: {why}", file=sys.stderr)
        else:
            try:
                redundant = find_redundant_clips(data, inkex)
            except Exception as exc:  # noqa: BLE001 - analysis failure only skips this optional step
                print(f"  redundant clip removal skipped: {type(exc).__name__}", file=sys.stderr)
    result = fold_svg_safe(data, min_count=args.min_count, redundant_clips=redundant)
    write_file_locked(args.dst, result.svg_bytes)
    if result.fallback_reason:
        print(f"  folding skipped: {result.fallback_reason}", file=sys.stderr)
    for count, label in ((result.folded_count, "paths folded into shared shapes"),
                         (result.dropped_clips, "redundant clips removed"),
                         (result.merged_clips, "duplicate clipPaths merged")):
        if count:
            print(f"  {count} {label}", file=sys.stderr)
    print(f"  {len(data) / 1048576:.2f} MB -> {len(result.svg_bytes) / 1048576:.2f} MB", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
