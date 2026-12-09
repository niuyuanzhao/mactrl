"""Gate test enforcing single path authority (`mpcore.paths`) across production source.

Production code under ``platform/packages/**/src/**/*.py`` must NOT contain hardcoded
``Application Support`` or ``Library/Caches`` path literals or retired per-app default
directory names (``mpclaude``, ``mpgateway``, ``macos-platform``) outside:

- ``mpcore/paths.py`` (the single canonical path resolver),
- explicitly allowlisted legacy-migration / legacy-fallback modules that read old user data,
- OS / third-party fixed macOS directories (Apple TCC database, Inkscape extensions dir).
"""

from __future__ import annotations

import ast
from pathlib import Path
import re

PLATFORM_ROOT = Path(__file__).resolve().parents[2]
PACKAGES_ROOT = PLATFORM_ROOT / "packages"

# Canonical authority module: the only place allowed to define platform state/cache defaults.
AUTHORITY_FILES = frozenset({
    "packages/core/src/mpcore/paths.py",
})

# Legacy-migration / legacy-fallback modules that legitimately read pre-consolidation paths.
LEGACY_MIGRATION_ALLOWLIST = frozenset({
    "packages/integrations/claude/src/mpclaude/migrate_legacy.py",
    "packages/integrations/claude/src/mpclaude/explain_hook.py",
    "packages/integrations/claude/src/mpclaude/select_rows.py",
})

# Fixed macOS / third-party OS paths that are not mactrl state/cache roots.
OS_FIXED_PATH_ALLOWLIST: dict[str, tuple[str, ...]] = {
    "packages/host/src/mphost/settings.py": ("com.apple.TCC",),
    "packages/integrations/macos-pdf-tools/src/macos_pdf_tools/inkscape_install.py": ("org.inkscape.Inkscape",),
    "packages/workspace/src/mpworkspace/control_panel/hosts.py": ("mpws-mux",),
}

# Zero tracked path-authority debt: every production module uses mpcore.paths.
OUT_OF_SCOPE_TRACKED_DEBT: frozenset[str] = frozenset()

_FORBIDDEN_STRING_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("Application Support literal", re.compile(r"Application Support")),
    ("Library/Caches literal", re.compile(r"Library/Caches")),
    ("split app default dir", re.compile(r"(?:Application Support|Caches)/(?:mpclaude|mpgateway|macos-platform)\b")),
)


def _iter_string_literals(path: Path) -> list[tuple[int, str]]:
    """Return ``(lineno, value)`` for every non-docstring string constant in a Python module."""
    source = path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(path))
    docstring_ids: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            if (
                node.body
                and isinstance(node.body[0], ast.Expr)
                and isinstance(node.body[0].value, ast.Constant)
                and isinstance(node.body[0].value.value, str)
            ):
                docstring_ids.add(id(node.body[0].value))
    hits: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docstring_ids:
            hits.append((node.lineno, node.value))
    return hits


def _has_caches_path_join(path: Path) -> list[tuple[int, str]]:
    """Detect ``... / 'Library' / 'Caches'`` or ``('Library', 'Caches', ...)`` constructs."""
    source = path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(path))
    hits: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
            right = node.right
            if isinstance(right, ast.Constant) and right.value in ("Application Support", "Caches"):
                hits.append((node.lineno, f"/ {right.value!r}"))
        elif isinstance(node, (ast.Tuple, ast.List)):
            vals = [el.value for el in node.elts if isinstance(el, ast.Constant) and isinstance(el.value, str)]
            if "Library" in vals and ("Application Support" in vals or "Caches" in vals):
                hits.append((node.lineno, repr(tuple(vals))))
    return hits


def _scan_violations(root: Path, *, allow_debt: bool = True) -> list[str]:
    violations: list[str] = []
    for py_file in sorted(root.glob("**/src/**/*.py")):
        rel = py_file.relative_to(PLATFORM_ROOT).as_posix()
        if rel in AUTHORITY_FILES or rel in LEGACY_MIGRATION_ALLOWLIST:
            continue
        if allow_debt and rel in OUT_OF_SCOPE_TRACKED_DEBT:
            continue
        os_allowed_tokens = OS_FIXED_PATH_ALLOWLIST.get(rel, ())
        source_lines = py_file.read_text(encoding="utf-8").splitlines()
        for lineno, text in _iter_string_literals(py_file):
            line_text = source_lines[lineno - 1]
            if any(tok in text or tok in line_text for tok in os_allowed_tokens):
                continue
            for label, pattern in _FORBIDDEN_STRING_PATTERNS:
                if pattern.search(text):
                    violations.append(f"{rel}:{lineno}: {label}: {text!r}")
                    break
        for lineno, snippet in _has_caches_path_join(py_file):
            line_text = source_lines[lineno - 1]
            if any(tok in line_text for tok in os_allowed_tokens):
                continue
            violations.append(f"{rel}:{lineno}: Library path join: {snippet}")
    return violations


def test_no_unmanaged_application_support_or_caches_literals() -> None:
    """Every production module outside mpcore.paths and legacy-migration must use mpcore.paths."""
    assert OUT_OF_SCOPE_TRACKED_DEBT == frozenset()
    violations = _scan_violations(PACKAGES_ROOT, allow_debt=False)
    assert violations == [], "Path authority gate violations:\n" + "\n".join(violations)


def test_path_authority_gate_negative_control(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Prove the gate catches both string literals and Path-join Application Support / Caches violations."""
    fake_pkg = tmp_path / "packages" / "demo" / "src" / "mpdemo"
    fake_pkg.mkdir(parents=True)
    bad_file = fake_pkg / "bad.py"
    bad_file.write_text(
        'DEFAULT_A = "~/Library/Application Support/mpdemo"\n'
        'DEFAULT_B = "~/Library/Caches/macos-platform/demo"\n'
        'DEFAULT_C = Path.home() / "Library" / "Caches" / "demo"\n',
        encoding="utf-8",
    )
    monkeypatch.setattr("test_path_authority.PLATFORM_ROOT", tmp_path)
    hits = _scan_violations(tmp_path / "packages", allow_debt=False)
    assert any("bad.py:1:" in h for h in hits), hits
    assert any("bad.py:2:" in h for h in hits), hits
    assert any("bad.py:3:" in h for h in hits), hits


import pytest  # noqa: E402
