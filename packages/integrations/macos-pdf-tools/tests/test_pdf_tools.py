"""Unit tests for conservative SVG path folding."""

from __future__ import annotations

from lxml import etree
import pytest

from macos_pdf_tools.inkscape import fold_svg_safe

_SVG = "http://www.w3.org/2000/svg"


def test_fold_svg_preserves_path_styles_and_avoids_existing_ids() -> None:
    original = f'''<svg xmlns="{_SVG}"><g id="mp-fold-0">
        <path d="M0 0L1 1" fill="red"/><path d="M0 0L1 1" transform="translate(10,0)"/>
        <path d="M9 9L8 8"/></g></svg>'''.encode()
    result = fold_svg_safe(original)
    root = etree.fromstring(result.svg_bytes)
    ns = {"s": _SVG, "x": "http://www.w3.org/1999/xlink"}
    assert result.folded_count == 2 and result.fallback_reason is None
    assert root.xpath("s:defs/s:path/@d", namespaces=ns) == ["M0 0L1 1"]
    assert root.xpath("s:g/s:use/@x:href", namespaces=ns) == ["#mp-fold-1"] * 2
    assert root.xpath("s:g/s:use/@fill", namespaces=ns) == ["red"]
    assert root.xpath("s:g/s:use/@transform", namespaces=ns) == ["translate(10,0)"]
    assert root.xpath("s:g/s:path/@d", namespaces=ns) == ["M9 9L8 8"]


@pytest.mark.parametrize("body", [
    '<path clip-path="url(#missing)" d="M0 0L1 1"/>',
    '<defs><clipPath id="clip"><use href="#shape"/></clipPath></defs><path id="shape" clip-path="url(#clip)"/>',
    '<path style="clip-path:url(#clip)" d="M0 0L1 1"/>',
    '<style>path {display:none}</style>',
])
def test_fold_svg_returns_exact_original_for_unsafe_contexts(body: str) -> None:
    source = f'<svg xmlns="{_SVG}">{body}<path d="M0 0L1 1"/><path d="M0 0L1 1"/></svg>'.encode()
    result = fold_svg_safe(source)
    assert result.svg_bytes == source and result.folded_count == 0
    assert result.fallback_reason


@pytest.mark.parametrize("data", [
    b'<!DOCTYPE svg [<!ENTITY ext SYSTEM "file:///nonexistent">]><svg>&ext;</svg>',
    '<!DOCTYPE svg SYSTEM "https://example.invalid/svg.dtd"><svg/>'.encode("utf-16"),
    b'<!ENTITY ext "unsafe"><svg/>',
    b'<svg><path></svg>',
])
def test_fold_svg_rejects_unsafe_xml(data: bytes) -> None:
    with pytest.raises(ValueError):
        fold_svg_safe(data)


def test_fold_does_not_merge_overlapping_translucent_paths() -> None:
    path = '<path d="M0 0H10V10H0Z" opacity="0.5"/>'
    source = f'<svg xmlns="{_SVG}">{path}{path}</svg>'.encode()
    result = fold_svg_safe(source)
    assert result.svg_bytes == source and result.folded_count == 0
