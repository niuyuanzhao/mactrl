"""Obsidian note conventions: YAML frontmatter, wikilinks, metadata and RAG chunking."""

from __future__ import annotations

import os
import re
from typing import Any

import yaml

_FRONTMATTER_RE = re.compile(r"\A---\s*\n(.*?)\n---\s*(?:\n|\Z)", re.S)
_WIKILINK_RE = re.compile(r"(!)?\[\[([^\]\n]+)\]\]")
_HEADING_SPLIT_RE = re.compile(r"(?m)(?=^#{1,4}\s+)")
UNCATEGORIZED = "Uncategorized"


def parse_frontmatter(md_text: str) -> tuple[dict[str, Any], str]:
    """Split ``---`` YAML frontmatter from the body; malformed YAML yields an empty mapping."""
    match = _FRONTMATTER_RE.match(md_text or "")
    if not match:
        return {}, md_text or ""
    try:
        meta = yaml.safe_load(match.group(1))
    except yaml.YAMLError:
        meta = {}
    return (meta if isinstance(meta, dict) else {}), md_text[match.end():]


def render_frontmatter(meta: dict[str, Any], body: str) -> str:
    """Render frontmatter plus body in the vault's canonical layout."""
    header = yaml.safe_dump({k: v for k, v in meta.items() if v is not None}, allow_unicode=True,
                            sort_keys=False).strip()
    return f"---\n{header}\n---\n\n{(body or '').lstrip(chr(10))}"


def extract_wikilinks(md_text: str) -> tuple[list[tuple[str, str]], list[str]]:
    """Return ``([(target, alias)], [embedded asset refs])`` from ``[[...]]`` and ``![[...]]`` links."""
    links: list[tuple[str, str]] = []
    embeds: list[str] = []
    for match in _WIKILINK_RE.finditer(md_text or ""):
        inner = match.group(2).strip()
        if not inner:
            continue
        if match.group(1):
            embeds.append(inner.split("|", 1)[0].strip())
            continue
        target, alias = inner.split("|", 1) if "|" in inner else (inner, inner)
        target = target.split("#", 1)[0].strip()
        if target:
            links.append((target, alias.strip() or target))
    return links, embeds


def note_meta(rel_path: str, md_text: str) -> dict[str, Any]:
    """Derive title, category, domain and tags of a note from its frontmatter and path."""
    meta, _ = parse_frontmatter(md_text)
    stem = rel_path[:-3] if rel_path.lower().endswith(".md") else rel_path
    title = str(meta.get("title") or os.path.basename(stem)).strip()
    category = str(meta.get("category") or (os.path.dirname(rel_path) or UNCATEGORIZED)).strip()
    domain = str(meta.get("domain") or category.split("/", 1)[0]).strip()
    tags = meta.get("tags") if isinstance(meta.get("tags"), list) else []
    return {"title": title, "category": category, "domain": domain, "tags": [str(t) for t in tags],
            "frontmatter": meta}


def chunk_note_markdown(md_text: str, title: str, max_chars: int = 900) -> list[str]:
    """Split a note body by headings, then paragraphs, into title-prefixed chunks of bounded size."""
    _, body = parse_frontmatter(md_text)
    body = body.strip()
    if not body:
        return []

    def labeled(text: str) -> str:
        return f"{title}\n{text}" if title else text

    out: list[str] = []
    for section in _HEADING_SPLIT_RE.split(body):
        section = section.strip()
        if not section:
            continue
        if len(section) <= max_chars:
            out.append(labeled(section))
            continue
        current = ""
        for para in (p.strip() for p in section.split("\n\n")):
            if not para:
                continue
            if len(current) + len(para) + 2 <= max_chars:
                current = (current + "\n\n" + para).strip()
                continue
            if current:
                out.append(labeled(current))
            if len(para) <= max_chars:
                current = para
            else:
                out.extend(labeled(para[i : i + max_chars - 120]) for i in range(0, len(para), max_chars - 120))
                current = ""
        if current:
            out.append(labeled(current))
    return out
