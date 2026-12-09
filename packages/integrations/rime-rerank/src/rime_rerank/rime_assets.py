"""Upstream Rime asset cache, allowlisted extraction, overlay composition, and staged promotion.

Layout under ``asset_root``: ``cache/`` (downloads plus ``.meta/<name>.json`` records),
``staging/`` (scratch extraction and audit lists), ``vendor/<name>`` with one
``<name>.previous``. The composed Rime tree lives at ``source_dir``; a candidate is built
beside it, verified, and only then rotated into place.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from fnmatch import fnmatchcase
import json
import os
from pathlib import Path, PurePosixPath
import re
from secrets import token_hex
import shutil
import stat
import time
import zipfile

import httpx

from mpcore.fs import remove_path_safe as _remove_path_safe, write_file_locked
from mpcore.http_guard import ResolverFn

from .rime import ConditionalAssetUpdater, github_commit_sha, pinned_sha256
from .rime_config import DictionarySource, FrameworkSource, GrammarSource, Invariant, RimeSettings

PACKAGED_OVERLAY = Path(__file__).with_name("rime_overlay")
MAX_EXTRACT_BYTES = 4 * 1024 * 1024 * 1024
_SYMLINK = 0o120000
_COPY_CHUNK = 1024 * 1024


class RimeAssetError(RuntimeError):
    """An update step could not complete; the active tree is left as it was."""


@dataclass
class StepLog:
    """Actions, warnings and failures collected by one or more steps.

    ``exit_code`` carries a specific nonzero process status (for example the exit status of
    ``launchctl print`` behind ``status``); it also fails a log that has no failure message.
    """

    actions: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    failures: list[str] = field(default_factory=list)
    changed: bool = False
    exit_code: int | None = None

    def act(self, message: str, *, changed: bool = True) -> None:
        self.actions.append(message)
        self.changed |= changed

    def extend(self, other: StepLog) -> None:
        self.actions += other.actions
        self.warnings += other.warnings
        self.failures += other.failures
        self.changed |= other.changed
        self.exit_code = self.exit_code or other.exit_code


@dataclass(frozen=True)
class CacheRecord:
    """Validators recorded with a cached download; the ETag is valid only for ``sha256`` bytes."""

    etag: str | None = None
    sha256: str | None = None
    commit: str | None = None


@dataclass(frozen=True)
class FetchOutcome:
    """Whether the cached bytes changed, why, and their verified digest."""

    changed: bool
    reason: str
    sha256: str | None = None


class AssetFetcher:
    """Conditional downloads into ``cache_dir``: commit gate first, then ETag revalidation.

    Cached bytes are trusted only while they hash to the recorded digest (and to the declared
    pin, when one exists); otherwise they are fetched again without validators.
    """

    def __init__(
        self, cache_dir: Path, *, transport: httpx.BaseTransport | None = None,
        resolver: ResolverFn | None = None, timeout: float = 30.0,
    ) -> None:
        self._cache = Path(cache_dir)
        self._transport = transport
        self._resolver = resolver
        self._timeout = timeout

    def _meta_path(self, name: str) -> Path:
        return self._cache / ".meta" / f"{name}.json"

    def record(self, name: str) -> CacheRecord:
        """Read the validator record; a missing or malformed record means no validators."""
        try:
            data = json.loads(self._meta_path(name).read_text(encoding="utf-8"))
        except (FileNotFoundError, ValueError, UnicodeDecodeError):
            return CacheRecord()
        if not isinstance(data, dict):
            return CacheRecord()
        values = {key: data.get(key) if isinstance(data.get(key), str) else None for key in ("etag", "sha256", "commit")}
        return CacheRecord(**values)

    def _save(self, name: str, record: CacheRecord) -> None:
        path = self._meta_path(name)
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"etag": record.etag, "sha256": record.sha256, "commit": record.commit}
        write_file_locked(path, (json.dumps(payload, sort_keys=True) + "\n").encode("utf-8"), file_mode=0o644)

    def cached_digest(self, source: GrammarSource | FrameworkSource | DictionarySource) -> str | None:
        """Digest of the cached file when it matches the record and the pin, else None."""
        record = self.record(source.cache_name)
        digest = pinned_sha256(self._cache / source.cache_name)
        if digest is None or digest != record.sha256 or (source.sha256 is not None and digest != source.sha256):
            return None
        return digest

    def fetch(
        self, source: GrammarSource | FrameworkSource | DictionarySource, label: str, log: StepLog, *, dry_run: bool,
    ) -> FetchOutcome:
        """Bring the cache up to date; raise RimeAssetError when no verified bytes are available."""
        record = self.record(source.cache_name)
        cached = self.cached_digest(source)
        github = getattr(source, "github", None)
        if dry_run:
            validator = f" (If-None-Match {record.etag})" if cached and record.etag else ""
            log.act(f"{label}: fetch {source.url}{validator}", changed=False)
            return FetchOutcome(False, "planned", cached)
        self._cache.mkdir(parents=True, exist_ok=True)
        remote: str | None = None
        if github is not None:
            remote = github_commit_sha(github.repo, github.branch, transport=self._transport,
                                       resolver=self._resolver, timeout=min(self._timeout, 15.0))
            if remote is None:
                log.warnings.append(f"{label}: upstream commit unavailable; using ETag revalidation")
            elif cached is not None and remote == record.commit:
                log.act(f"{label}: upstream unchanged (commit {remote[:7]}), download skipped", changed=False)
                return FetchOutcome(False, "commit_unchanged", cached)
        updater = ConditionalAssetUpdater(
            self._cache, transport=self._transport, resolver=self._resolver, max_bytes=source.max_bytes,
            max_redirects=5, timeout=self._timeout,
        )
        result = updater.update(
            source.cache_name, source.url, expected_sha256=source.sha256,
            etag=record.etag if cached is not None else None, etag_sha256=record.sha256,
        )
        if result.status == "not_modified":
            self._save(source.cache_name, CacheRecord(result.etag, result.sha256, remote or record.commit))
            log.act(f"{label}: upstream unchanged (HTTP 304), download skipped", changed=False)
            return FetchOutcome(False, "not_modified", result.sha256)
        if result.status != "updated":
            raise RimeAssetError(f"{label}: download rejected ({result.reason}) from {source.url}")
        # The commit is recorded only with bytes that were actually downloaded and verified.
        self._save(source.cache_name, CacheRecord(result.etag, result.sha256, remote))
        log.act(f"{label}: downloaded {source.cache_name} (sha256 {result.sha256[:12]})")
        return FetchOutcome(True, "downloaded", result.sha256)


def _member_parts(name: str) -> tuple[str, ...]:
    if not name or "\x00" in name or "\\" in name:
        raise RimeAssetError(f"Archive member has an unsafe name: {name!r}")
    path = PurePosixPath(name)
    if path.is_absolute() or any(part in ("", ".", "..") for part in name.rstrip("/").split("/")):
        raise RimeAssetError(f"Archive member escapes the extraction root: {name!r}")
    return path.parts


def _archive_relative(name: str) -> str:
    """Path inside the archive's top directory, like the shell expansion ``${entry#*/}``."""
    return name.split("/", 1)[1] if "/" in name else name


def extract_allowlisted(archive: Path, allowlist: Iterable[str], staging: Path, audit_stem: Path) -> Path:
    """Extract regular files whose in-archive path matches the allowlist; return the extracted root.

    ``audit_stem.entries`` and ``audit_stem.allowlist`` record every member and the selected
    ones. Symlink members, traversal, and unexpected archive layouts are rejected; member CRCs
    are verified by ``zipfile`` while reading.
    """
    patterns = list(allowlist)
    try:
        with zipfile.ZipFile(archive) as bundle:
            infos = bundle.infolist()
            audit_stem.parent.mkdir(parents=True, exist_ok=True)
            Path(f"{audit_stem}.entries").write_text("".join(f"{i.filename}\n" for i in infos), encoding="utf-8")
            selected = [i for i in infos if not i.is_dir()
                        and any(fnmatchcase(_archive_relative(i.filename), p) for p in patterns)]
            Path(f"{audit_stem}.allowlist").write_text("".join(f"{i.filename}\n" for i in selected), encoding="utf-8")
            if not selected:
                raise RimeAssetError(f"{archive.name} did not contain allowlisted files")
            roots = {_member_parts(i.filename)[0] for i in selected}
            if len(roots) != 1 or any(len(_member_parts(i.filename)) < 2 for i in selected):
                raise RimeAssetError(f"{archive.name} does not have a single top-level directory")
            for info in selected:
                if (info.external_attr >> 16) & 0o170000 == _SYMLINK:
                    raise RimeAssetError(f"Archive member is a symlink: {info.filename!r}")
            _remove_path_safe(staging)
            staging.mkdir(parents=True)
            total = 0
            for info in selected:
                target = staging.joinpath(*_member_parts(info.filename))
                target.parent.mkdir(parents=True, exist_ok=True)
                fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644)
                with os.fdopen(fd, "wb") as out, bundle.open(info) as member:
                    while chunk := member.read(_COPY_CHUNK):
                        total += len(chunk)
                        if total > MAX_EXTRACT_BYTES:
                            raise RimeAssetError(f"{archive.name} expands beyond {MAX_EXTRACT_BYTES} bytes")
                        out.write(chunk)
                stamp = time.mktime((*info.date_time, 0, 0, -1))
                os.utime(target, (stamp, stamp))
    except (zipfile.BadZipFile, zipfile.LargeZipFile, EOFError) as exc:
        raise RimeAssetError(f"{archive.name} is not a valid zip archive: {exc}") from None
    return staging / roots.pop()


def _place(source: Path, target: Path) -> None:
    """Hard-link (or copy, across devices) one immutable vendor file into the candidate tree."""
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.is_symlink() or target.exists():
        target.unlink()
    try:
        os.link(source, target, follow_symlinks=False)
    except OSError:
        shutil.copy2(source, target, follow_symlinks=False)


def _regular_files(root: Path) -> Iterator[Path]:
    for directory, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames.sort()
        for name in sorted(filenames):
            path = Path(directory, name)
            if stat.S_ISREG(os.lstat(path).st_mode):
                yield path


def compose_source(
    settings: RimeSettings, framework_root: Path, dictionary_root: Path | None, overlays: Iterable[Path],
    candidate: Path, log: StepLog,
) -> None:
    """Build the Rime source tree: framework files, dictionary tables, then the protected overlays."""
    protected = set(settings.protected_overlay)
    framework = settings.framework
    for directory in framework.mirror_dirs:
        if (framework_root / directory).is_dir():
            for path in _regular_files(framework_root / directory):
                _place(path, candidate / path.relative_to(framework_root))

    def upstream(path: Path, relative: str) -> None:
        if relative in protected:
            log.act(f"skip protected overlay: {relative}", changed=False)
        elif path.is_file() and not path.is_symlink():
            _place(path, candidate / relative)

    for relative in framework.copy_files:
        upstream(framework_root / relative, relative)
    for directory, patterns in framework.copy_dir_files.items():
        if (framework_root / directory).is_dir():
            for path in sorted((framework_root / directory).iterdir()):
                if any(fnmatchcase(path.name, pattern) for pattern in patterns):
                    upstream(path, f"{directory}/{path.name}")
    source = settings.dictionaries
    if source is not None and dictionary_root is not None:
        tables = dictionary_root / source.target_dir
        if not tables.is_dir():
            raise RimeAssetError(f"dictionary vendor has no {source.target_dir}/ directory")
        count = 0
        for path in sorted(tables.iterdir()):
            if fnmatchcase(path.name, source.file_glob) and path.is_file() and not path.is_symlink():
                _place(path, candidate / source.target_dir / path.name)
                count += 1
        log.act(f"dictionary tables overlaid into {source.target_dir}/ ({count} files)", changed=False)
        if source.license_as:
            upstream(dictionary_root / "LICENSE", source.license_as)
    for overlay in overlays:
        if not overlay.is_dir():
            raise RimeAssetError(f"overlay directory is missing: {overlay}")
        for path in _regular_files(overlay):
            target = candidate / path.relative_to(overlay)
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.exists() or target.is_symlink():
                target.unlink()
            shutil.copy2(path, target)


def check_invariants(root: Path, invariants: Iterable[Invariant]) -> list[str]:
    """Return one message per failed text check on the composed tree (empty means all pass)."""
    failures: list[str] = []
    for invariant in invariants:
        path = root / invariant.path
        try:
            text = path.read_text(encoding="utf-8")
        except (FileNotFoundError, IsADirectoryError, UnicodeDecodeError):
            failures.append(f"missing or unreadable: {invariant.path}")
            continue
        failures += [f"{invariant.path} must contain {needle!r}" for needle in invariant.contains if needle not in text]
        if invariant.min_int is not None:
            key, minimum = invariant.min_int.key, invariant.min_int.minimum
            match = re.search(rf"^[ \t]*{re.escape(key)}:[ \t]*([0-9]+)", text, flags=re.MULTILINE)
            if match is None or int(match.group(1)) < minimum:
                found = match.group(1) if match else "none"
                failures.append(f"{key} in {invariant.path} must be >= {minimum} (found: {found})")
    return failures


def _tree_signature(root: Path) -> dict[str, tuple[int, int]]:
    if not root.is_dir():
        return {}
    return {
        path.relative_to(root).as_posix(): (info.st_size, info.st_mtime_ns)
        for path in _regular_files(root) for info in (os.lstat(path),)
    }


class Promotion:
    """Rotate verified candidates into place, keeping one ``.previous``; undo all on failure."""

    def __init__(self) -> None:
        self._done: list[tuple[Path, Path, bool]] = []

    def promote(self, candidate: Path, target: Path) -> None:
        target.parent.mkdir(parents=True, exist_ok=True)
        previous = target.with_name(f"{target.name}.previous")
        if previous.is_symlink():
            previous.unlink()
        elif previous.exists():
            shutil.rmtree(previous)
        had = target.exists() or target.is_symlink()
        if had:
            os.rename(target, previous)
        try:
            os.rename(candidate, target)
        except OSError:
            if had:
                os.rename(previous, target)
            raise
        self._done.append((target, previous, had))

    def rollback(self) -> list[str]:
        """Restore every promoted target from its ``.previous``; report what could not be restored."""
        problems: list[str] = []
        for target, previous, had in reversed(self._done):
            discard = target.with_name(f".{target.name}.rollback-{token_hex(4)}")
            try:
                os.rename(target, discard)
                if had:
                    os.rename(previous, target)
                shutil.rmtree(discard)
            except OSError as exc:
                problems.append(f"could not restore {target}: {exc.strerror or exc}")
        self._done.clear()
        return problems


class RimeAssets:
    """Update flow for the framework archive, the dictionary overlay, and the grammar file."""

    def __init__(
        self, settings: RimeSettings, *, transport: httpx.BaseTransport | None = None,
        resolver: ResolverFn | None = None, packaged_overlay: Path = PACKAGED_OVERLAY,
        promotion_factory: Callable[[], Promotion] = Promotion,
    ) -> None:
        self.settings = settings
        root = Path(settings.asset_root)
        self.cache_dir, self.staging_dir, self.vendor_dir = root / "cache", root / "staging", root / "vendor"
        self.source_dir = Path(settings.source_dir)
        self.fetcher = AssetFetcher(self.cache_dir, transport=transport, resolver=resolver,
                                    timeout=settings.http_timeout_s)
        self._overlays = [packaged_overlay, *(Path(p) for p in settings.overlay_dirs)]
        self._promotion_factory = promotion_factory

    def _stage_archive(
        self, source: FrameworkSource | DictionarySource, label: str, log: StepLog, *, fetch: bool, dry_run: bool,
    ) -> Path | None:
        """Return a freshly extracted root to promote, or None to reuse the current vendor copy."""
        vendor = self.vendor_dir / source.vendor
        if not fetch:
            if not vendor.is_dir():
                raise RimeAssetError(f"{label}: vendor copy {vendor} is missing; run a full update first")
            return None
        outcome = self.fetcher.fetch(source, label, log, dry_run=dry_run)
        if dry_run:
            log.act(f"{label}: extract allowlisted files and compose if upstream changed", changed=False)
            return None
        if not outcome.changed and vendor.is_dir():
            log.act(f"{label}: reusing vendor copy, extraction and rotation skipped", changed=False)
            return None
        root = extract_allowlisted(self.cache_dir / source.cache_name, source.allowlist,
                                   self.staging_dir / f"{source.vendor}.extract", self.staging_dir / source.vendor)
        log.act(f"{label}: extracted allowlisted files into staging")
        return root

    def update_sources(self, log: StepLog, *, dry_run: bool, fetch_framework: bool = True,
                       fetch_dictionaries: bool = True) -> None:
        """Fetch, extract, compose, verify, and promote; any failure leaves vendors and source intact."""
        settings = self.settings
        framework_new = self._stage_archive(settings.framework, "framework", log,
                                            fetch=fetch_framework, dry_run=dry_run)
        dictionary_new = None
        if settings.dictionaries is not None:
            dictionary_new = self._stage_archive(settings.dictionaries, "dictionaries", log,
                                                 fetch=fetch_dictionaries, dry_run=dry_run)
        else:
            log.act("dictionaries: no overlay declared; framework tables are used as shipped", changed=False)
        if dry_run:
            return
        framework_root = framework_new or self.vendor_dir / settings.framework.vendor
        dictionary_root = None
        if settings.dictionaries is not None:
            dictionary_root = dictionary_new or self.vendor_dir / settings.dictionaries.vendor
        candidate = self.source_dir.with_name(f"{self.source_dir.name}.candidate")
        _remove_path_safe(candidate)
        candidate.mkdir(parents=True)
        try:
            compose_source(settings, framework_root, dictionary_root, self._overlays, candidate, log)
            failures = check_invariants(candidate, settings.invariants)
            if failures:
                raise RimeAssetError("composed tree fails invariants: " + "; ".join(failures))
            promotion = self._promotion_factory()
            source_changed = _tree_signature(candidate) != _tree_signature(self.source_dir)
            try:
                if framework_new is not None:
                    promotion.promote(framework_new, self.vendor_dir / settings.framework.vendor)
                if dictionary_new is not None and settings.dictionaries is not None:
                    promotion.promote(dictionary_new, self.vendor_dir / settings.dictionaries.vendor)
                if source_changed:
                    promotion.promote(candidate, self.source_dir)
            except OSError as exc:
                problems = promotion.rollback()
                raise RimeAssetError(
                    f"promotion failed ({exc.strerror or exc}); rolled back"
                    + (f" with problems: {'; '.join(problems)}" if problems else "")) from None
        finally:
            _remove_path_safe(candidate)
        if framework_new is not None:
            log.act(f"framework: vendor rotated ({settings.framework.vendor}.previous kept)")
        if dictionary_new is not None and settings.dictionaries is not None:
            log.act(f"dictionaries: vendor rotated ({settings.dictionaries.vendor}.previous kept)")
        if source_changed:
            log.act(f"source tree updated: {self.source_dir}")
        else:
            log.act("source tree unchanged", changed=False)

    def update_grammar(self, log: StepLog, *, dry_run: bool) -> None:
        """Fetch the grammar and install it into the Rime directory when new or missing there."""
        grammar = self.settings.grammar
        if grammar is None:
            return
        target = Path(self.settings.rime_dir) / grammar.install_name
        outcome = self.fetcher.fetch(grammar, "grammar", log, dry_run=dry_run)
        if dry_run:
            log.act(f"grammar: install into {target} if changed", changed=False)
            return
        if not outcome.changed and pinned_sha256(target) == outcome.sha256:
            log.act(f"grammar: current and installed ({target})", changed=False)
            return
        target.parent.mkdir(parents=True, exist_ok=True)
        staged = target.with_name(f".{target.name}.{token_hex(8)}.tmp")
        try:
            shutil.copyfile(self.cache_dir / grammar.cache_name, staged, follow_symlinks=False)
            if pinned_sha256(staged) != outcome.sha256:
                raise RimeAssetError("grammar: installed copy does not match the verified cache digest")
            os.replace(staged, target)
        finally:
            if staged.exists():
                staged.unlink()
        log.act(f"grammar: installed {target}")

    def housekeep(self, log: StepLog, *, dry_run: bool) -> None:
        """Remove extraction and smoke scratch; the download cache is kept (it backs the validators)."""
        names = [f"{source.vendor}.extract" for source in (self.settings.framework, self.settings.dictionaries)
                 if source is not None] + ["rime-build-smoke"]
        removed = [
            name
            for name in names
            if (self.staging_dir / name).is_symlink() or (self.staging_dir / name).exists()
        ]
        for name in removed:
            if not dry_run:
                _remove_path_safe(self.staging_dir / name)
        log.act(f"housekeep: removed staging scratch {', '.join(removed)}" if removed
                else "housekeep: no staging scratch", changed=False)
