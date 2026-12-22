#!/usr/bin/env python3
"""Tracked privacy, secret, and public-repo hygiene scanner for the MaCtrl monorepo.

Replaces ephemeral release-time diff scanners with a deterministic, offline scanner that checks
text files in a directory tree for:
  - Personal macOS home paths and iCloud/personal document paths
  - Private Tailscale MagicDNS hostnames and iCloud nosync markers
  - Credential/token patterns (Anthropic, OpenAI, Google API, GitHub, Overleaf, Slack, PEM keys)
  - Unreplaced repository owner template placeholders
  - Unexpected CJK characters outside explicitly allowed locale/catalog/vendor/test paths
"""

from __future__ import annotations

import argparse
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import sys

_SKIP_DIRS: frozenset[str] = frozenset({
    ".git",
    "__pycache__",
    ".pytest_cache",
    ".venv",
    "node_modules",
    ".build",
    "dist",
    "build",
    "vendor",
})

_BINARY_SUFFIXES: frozenset[str] = frozenset({
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".ico",
    ".icns",
    ".pdf",
    ".woff",
    ".woff2",
    ".ttf",
    ".otf",
    ".zip",
    ".gz",
    ".tgz",
    ".whl",
    ".pyc",
    ".so",
    ".dylib",
    ".sqlite",
    ".sqlite3",
    ".db",
})

# Paths where localized UI copy, linguistic dictionaries, or test fixtures legitimately contain CJK.
_CJK_ALLOWED_SEGMENTS: tuple[str, ...] = (
    "/locales/",
    "/rime_catalog/",
    "/rime_overlay/",
    "/prompts/",
    "/tests/",
    "/messages.json",
    "/packages/web/",
    "/packages/ios/",
)

_SECRET_AND_PII_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("personal_home_path", re.compile(r"/Users/[A-Za-z0-9._-]+")),
    ("personal_documents_path", re.compile(r"~/Documents/")),
    ("tailnet_hostname", re.compile(r"\b[A-Za-z0-9-]+\.[A-Za-z0-9-]+\.ts\.net\b")),
    ("icloud_nosync", re.compile(r"\.nosync\b")),
    ("anthropic_key", re.compile(r"\bsk-ant-[A-Za-z0-9_-]{16,}")),
    ("openai_key", re.compile(r"\bsk-(?:proj|live|test)-[A-Za-z0-9_-]{16,}")),
    ("google_api_key", re.compile(r"\bAIzaSy[0-9A-Za-z_-]{20,}")),
    ("github_token", re.compile(r"\b(?:ghp_[0-9A-Za-z]{20,}|github_pat_[0-9A-Za-z_]{20,})")),
    ("overleaf_token", re.compile(r"\bolp_[0-9A-Za-z]{20,}")),
    ("slack_token", re.compile(r"\bxox[baprs]-[0-9A-Za-z-]{16,}")),
    ("pem_private_key", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")),
    ("owner_placeholder", re.compile(r"<OWNER>")),
)

_CJK_RE = re.compile(r"[㐀-䶿一-鿿豈-﫿]")


@dataclass(frozen=True)
class Finding:
    """One privacy/secret hygiene violation discovered during a scan."""

    path: str
    lineno: int
    rule: str
    excerpt: str

    def to_dict(self) -> dict[str, object]:
        return {
            "path": self.path,
            "lineno": self.lineno,
            "rule": self.rule,
            "excerpt": self.excerpt,
        }


def _is_cjk_allowed(rel_posix: str) -> bool:
    padded = "/" + rel_posix.lstrip("/")
    return any(seg in padded for seg in _CJK_ALLOWED_SEGMENTS)


def _compile_custom_patterns(identifiers: Sequence[str]) -> tuple[re.Pattern[str], ...]:
    return tuple(re.compile(re.escape(tok.strip()), re.IGNORECASE) for tok in identifiers if tok and tok.strip())


def scan_file(
    path: Path, *, root: Path, check_cjk: bool = True, forbid_identifiers: Sequence[str] = (),
    _compiled_custom: Sequence[re.Pattern[str]] | None = None,
) -> list[Finding]:
    """Scan one text file for PII, secrets, placeholder leaks, disallowed CJK, and custom identifiers."""
    if path.suffix.lower() in _BINARY_SUFFIXES:
        return []
    try:
        raw = path.read_bytes()
    except OSError:
        return []
    if b"\x00" in raw[:4096]:
        return []
    rel = path.relative_to(root).as_posix()
    findings: list[Finding] = []
    allow_cjk = (not check_cjk) or _is_cjk_allowed(rel) or _is_cjk_allowed(path.as_posix())
    custom_patterns = _compile_custom_patterns(forbid_identifiers) if _compiled_custom is None else _compiled_custom
    for lineno, line in enumerate(raw.decode("utf-8", errors="replace").splitlines(), 1):
        excerpt = line.strip()[:120]
        for rule_name, pattern in _SECRET_AND_PII_RULES:
            if pattern.search(line):
                findings.append(Finding(rel, lineno, rule_name, excerpt))
        for custom in custom_patterns:
            if custom.search(line):
                findings.append(Finding(rel, lineno, "personal_identifier", excerpt))
        if not allow_cjk and _CJK_RE.search(line):
            findings.append(Finding(rel, lineno, "unexpected_cjk", excerpt))
    return findings


def _iter_target_files(root: Path, *, ignore_paths: Iterable[str] = ()) -> Iterable[Path]:
    ignored = {p.strip("/") for p in ignore_paths if p.strip("/")}
    is_ignored = lambda rel: any(rel == ig or rel.startswith(ig + "/") for ig in ignored)  # noqa: E731
    for dirpath, dirnames, filenames in os.walk(root, topdown=True, followlinks=False):
        current = Path(dirpath)
        rel_dir = current.relative_to(root)
        prefix = "" if rel_dir == Path(".") else f"{rel_dir.as_posix()}/"
        dirnames[:] = [
            name for name in sorted(dirnames)
            if name not in _SKIP_DIRS and not (current / name).is_symlink() and not is_ignored(prefix + name)
        ]
        for name in sorted(filenames):
            entry = current / name
            if not entry.is_symlink() and entry.is_file() and not is_ignored(prefix + name):
                yield entry


def scan_tree(
    root: Path, *, check_cjk: bool = True, ignore_paths: Sequence[str] = (), forbid_identifiers: Sequence[str] = (),
) -> list[Finding]:
    """Recursively scan ``root`` and return all privacy/secret findings."""
    resolved = root.resolve()
    compiled = _compile_custom_patterns(forbid_identifiers)
    return [
        finding
        for path in _iter_target_files(resolved, ignore_paths=ignore_paths)
        for finding in scan_file(path, root=resolved, check_cjk=check_cjk, _compiled_custom=compiled)
    ]


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Scan a tree for personal paths, secrets, and placeholder leaks.")
    parser.add_argument("root", type=Path, help="Directory to scan.")
    parser.add_argument("--no-cjk", action="store_true", help="Skip the disallowed-CJK check.")
    parser.add_argument(
        "--ignore",
        action="append",
        default=[],
        help="Relative path prefix to skip (may be repeated).",
    )
    parser.add_argument(
        "--forbid-identifier",
        action="append",
        default=[],
        help="Personal handle/host/bundle token to flag case-insensitively (also reads MACTRL_PRIVACY_FORBID).",
    )
    parser.add_argument("--json", dest="as_json", action="store_true", help="Emit findings as JSON.")
    args = parser.parse_args(argv)

    env_forbid = [tok.strip() for tok in os.environ.get("MACTRL_PRIVACY_FORBID", "").split(",") if tok.strip()]
    forbid = [*env_forbid, *args.forbid_identifier]
    findings = scan_tree(
        args.root,
        check_cjk=not args.no_cjk,
        ignore_paths=args.ignore,
        forbid_identifiers=forbid,
    )
    if args.as_json:
        print(json.dumps([f.to_dict() for f in findings], indent=2))
    else:
        for f in findings:
            print(f"{f.path}:{f.lineno}: [{f.rule}] {f.excerpt}")
    return 1 if findings else 0


if __name__ == "__main__":
    raise SystemExit(main())
