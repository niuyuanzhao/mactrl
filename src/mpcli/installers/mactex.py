"""TeX Live font registration: plan file-URL diffs and apply them through CoreText."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
import fnmatch
from importlib import resources
from pathlib import Path
import re
from urllib.parse import unquote_to_bytes, urlsplit

from mpcore.fs import resolve_within_root
from mpcore.process import ProcessResult, run_argv

_FONT_EXTENSIONS = frozenset({".otf", ".ttf", ".ttc"})
_BAD_PERCENT_ESCAPE = re.compile(r"%(?![0-9a-fA-F]{2})")


@dataclass(frozen=True)
class FontRegistrationPlan:
    register: tuple[str, ...]
    unchanged: tuple[str, ...]
    unregister: tuple[str, ...]


def _registered_in_root(urls: Iterable[str], root: Path) -> set[str]:
    selected = set()
    for url in urls:
        # urlsplit strips raw controls instead of rejecting them.
        if any(ord(char) < 32 or ord(char) == 127 for char in url) or "?" in url or "#" in url:
            continue
        try:
            parsed = urlsplit(url)
            if (parsed.scheme != "file" or parsed.netloc not in ("", "localhost")
                    or _BAD_PERCENT_ESCAPE.search(parsed.path)):
                continue
            decoded = unquote_to_bytes(parsed.path).decode("utf-8", errors="strict")
        except ValueError:
            continue
        if "\x00" in decoded:
            continue
        path = Path(decoded)
        if (path.is_absolute() and path.is_relative_to(root) and ".." not in path.parts
                and path.suffix.lower() in _FONT_EXTENSIONS):
            selected.add(path.as_uri())
    return selected


def plan_font_registration(
    font_root: Path, *, registered_urls: Iterable[str] = (), managed_root: Path | None = None,
    excludes: Sequence[str] = (),
) -> FontRegistrationPlan:
    """Diff regular fonts under font_root with registered URLs under managed_root (default font_root).

    `managed_root` lets fonts of earlier TeX Live years (siblings of the current root) be
    unregistered; `excludes` are globs matched against paths relative to font_root.
    """
    absolute = font_root.absolute()
    if not absolute.is_dir():
        raise ValueError("Font root must be an existing directory.")
    desired = set()
    # Like `find ROOT -type f`: symlinked ancestors resolve and paths keep the given spelling; a
    # symlinked root itself or symlinks inside the tree are not followed.
    if not absolute.is_symlink():
        resolved = absolute.resolve(strict=True)

        def fail_on_scan_error(error: OSError) -> None:
            raise error

        for directory, _, files in absolute.walk(on_error=fail_on_scan_error, follow_symlinks=False):
            for name in files:
                path = directory / name
                if path.suffix.lower() not in _FONT_EXTENSIONS or path.is_symlink() or not path.is_file():
                    continue
                relative = str(path.relative_to(absolute))
                if any(fnmatch.fnmatchcase(relative, pattern) for pattern in excludes):
                    continue
                if resolve_within_root(resolved, relative) == resolved / relative:
                    desired.add(path.as_uri())
    managed = absolute if managed_root is None else managed_root.absolute()
    if not absolute.is_relative_to(managed):
        raise ValueError("The managed root must contain the font root.")
    registered = _registered_in_root(registered_urls, managed)
    return FontRegistrationPlan(
        register=tuple(sorted(desired - registered)),
        unchanged=tuple(sorted(desired & registered)),
        unregister=tuple(sorted(registered - desired)),
    )


HELPER_ASSET = ("assets", "mactex", "register-fonts.swift")
_BATCH = 500
_Runner = Callable[..., ProcessResult]


@dataclass(frozen=True)
class FontSyncResult:
    status: str
    registered: int = 0
    added: int = 0
    dropped: int = 0
    excluded: int = 0
    unreadable: tuple[str, ...] = ()
    missing_after: int = 0
    message: str = ""
    warnings: tuple[str, ...] = ()


def latest_texlive_root(parent: Path) -> Path | None:
    """The highest `<parent>/<YYYY>` that contains `texmf-dist/fonts`."""
    if not parent.is_dir():
        return None
    years = sorted(entry for entry in parent.iterdir()
                   if re.fullmatch(r"\d{4}", entry.name) and (entry / "texmf-dist" / "fonts").is_dir())
    return years[-1] if years else None


def helper_path() -> Path:
    """Location of the bundled CoreText helper script."""
    return Path(str(resources.files("mpcli").joinpath(*HELPER_ASSET)))


class CoreTextFonts:
    """Thin actuator over the Swift CoreText helper (`swift register-fonts.swift MODE ...`)."""

    def __init__(self, *, runner: _Runner = run_argv, swift: str = "/usr/bin/swift", helper: Path | None = None) -> None:
        self._runner = runner
        self._swift = swift
        self._helper = helper or helper_path()

    def _call(self, mode: str, arguments: Sequence[str]) -> ProcessResult:
        return self._runner([self._swift, str(self._helper), mode, *arguments], timeout=600)

    def registered(self, prefix: Path) -> list[str]:
        """Registered font paths under prefix."""
        result = self._call("list", [str(prefix)])
        if result.timed_out or result.returncode != 0:
            raise RuntimeError("Listing registered fonts failed.")
        return [line for line in result.stdout.decode("utf-8", errors="replace").splitlines() if line]

    def _batched(self, mode: str, paths: Sequence[str]) -> tuple[list[str], list[str]]:
        output: list[str] = []
        errors: list[str] = []
        for start in range(0, len(paths), _BATCH):
            result = self._call(mode, paths[start:start + _BATCH])
            output += [line for line in result.stdout.decode("utf-8", errors="replace").splitlines() if line]
            if result.timed_out or result.returncode != 0:
                errors.append(result.stderr.decode("utf-8", errors="replace").strip() or f"{mode} failed")
        return output, errors

    def unreadable(self, paths: Sequence[str]) -> list[str]:
        """Paths CoreText cannot read."""
        return self._batched("unreadable", paths)[0]

    def add(self, paths: Sequence[str]) -> list[str]:
        """Register paths; returns error summaries."""
        return self._batched("add", paths)[1]

    def drop(self, paths: Sequence[str]) -> list[str]:
        """Unregister paths; returns error summaries."""
        return self._batched("drop", paths)[1]


def _url_path(url: str) -> str:
    return unquote_to_bytes(urlsplit(url).path).decode("utf-8")


def sync_texlive_fonts(parent: Path, fonts: CoreTextFonts, *, excludes: Sequence[str] = (),
                       dry_run: bool = False) -> FontSyncResult:
    """Register the newest TeX Live year's fonts in place and drop every other registration under parent."""
    root = latest_texlive_root(parent)
    current = fonts.registered(parent)
    if root is None:
        if not current:
            return FontSyncResult("skipped", message="TeX Live is not installed.")
        errors = [] if dry_run else fonts.drop(current)
        return FontSyncResult("changed", dropped=len(current), message="TeX Live is gone; dropped its fonts.",
                              warnings=tuple(f"unregister: {error}" for error in errors))
    source = root / "texmf-dist" / "fonts"
    plan = plan_font_registration(source, registered_urls=[Path(path).as_uri() for path in current],
                                  managed_root=parent, excludes=excludes)
    everything = plan_font_registration(source, managed_root=parent)
    excluded = len(everything.register) - len(plan.register) - len(plan.unchanged)
    to_add = [_url_path(url) for url in plan.register]
    to_drop = [_url_path(url) for url in plan.unregister]
    unreadable = fonts.unreadable(to_add) if to_add else []
    to_add = [path for path in to_add if path not in set(unreadable)]
    if dry_run:
        return FontSyncResult("changed" if to_add or to_drop else "ok", registered=len(plan.unchanged),
                              added=len(to_add), dropped=len(to_drop), excluded=excluded,
                              unreadable=tuple(unreadable))
    # Unregistering is best effort (stale paths may already be gone); registering must succeed.
    warnings = [f"unregister: {error}" for error in (fonts.drop(to_drop) if to_drop else [])]
    errors = fonts.add(to_add) if to_add else []
    after = set(fonts.registered(parent)) if (to_add or to_drop) else {_url_path(url) for url in plan.unchanged}
    wanted = {_url_path(url) for url in (*plan.register, *plan.unchanged)} - set(unreadable)
    registered = len(wanted & after)
    missing = len(wanted) - registered
    if missing:
        warnings.append(f"{missing} font(s) that should be registered are not in the registry.")
    status = "failed" if errors else ("changed" if to_add or to_drop else "ok")
    return FontSyncResult(status, registered=registered, added=len(to_add), dropped=len(to_drop),
                          excluded=excluded, unreadable=tuple(unreadable), missing_after=missing,
                          message=" ".join(errors), warnings=tuple(warnings))
