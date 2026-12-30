"""Upstream Rime asset downloads, allowlisted extraction, overlay composition, and staged promotion.

Layout under ``asset_root``: ``cache/.meta/<name>.json`` (validator records; downloaded archives are
removed after promotion and the grammar is updated directly in ``rime_dir``), ``staging/`` (scratch
extraction and audit lists), ``vendor/<name>`` with one ``<name>.previous``. The composed Rime tree
lives at ``source_dir``; a candidate is built beside it, verified, and only then rotated into place.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from fnmatch import fnmatchcase
import hashlib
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
    """Validators recorded with a download; validators hold only for matching target/vendor digests."""

    etag: str | None = None
    sha256: str | None = None
    commit: str | None = None
    vendor_sha256: str | None = None


@dataclass(frozen=True)
class FetchOutcome:
    """Whether the target bytes changed, why, their verified digest, and validator record."""

    changed: bool
    reason: str
    sha256: str | None = None
    record: CacheRecord | None = None


class AssetFetcher:
    """Conditional downloads with commit gate first, then ETag revalidation.

    Validator metadata is stored under ``cache_dir/.meta/``. Targets are updated directly in
    ``target_dir`` (default ``cache_dir``), and validators are trusted only when the target matches
    its recorded digest (and declared pin) or when the caller confirms the derived tree is intact
    and no corrupt download remains on disk.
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
        values = {
            key: data.get(key) if isinstance(data.get(key), str) else None
            for key in ("etag", "sha256", "commit", "vendor_sha256")
        }
        return CacheRecord(**values)

    def save_record(self, name: str, record: CacheRecord) -> None:
        """Atomically persist one validator record under ``cache_dir/.meta``."""
        path = self._meta_path(name)
        path.parent.mkdir(parents=True, exist_ok=True)
        payload: dict[str, str | None] = {"etag": record.etag, "sha256": record.sha256, "commit": record.commit}
        if record.vendor_sha256 is not None:
            payload["vendor_sha256"] = record.vendor_sha256
        write_file_locked(path, (json.dumps(payload, sort_keys=True) + "\n").encode("utf-8"), file_mode=0o644)

    def cached_digest(
        self, source: GrammarSource | FrameworkSource | DictionarySource, *,
        target_dir: Path | None = None, target_name: str | None = None,
    ) -> str | None:
        """Digest of the target file when it matches the record and the pin, else None."""
        record = self.record(source.cache_name)
        digest = pinned_sha256((target_dir or self._cache) / (target_name or source.cache_name))
        if digest is None or digest != record.sha256 or (source.sha256 is not None and digest != source.sha256):
            return None
        return digest

    def fetch(
        self, source: GrammarSource | FrameworkSource | DictionarySource, label: str, log: StepLog, *, dry_run: bool,
        target_dir: Path | None = None, target_name: str | None = None,
        derived_ready: bool = False, commit_record: bool = True,
    ) -> FetchOutcome:
        """Bring the target up to date; raise RimeAssetError when no verified bytes are available."""
        dest_dir = Path(target_dir) if target_dir is not None else self._cache
        dest_name = target_name or source.cache_name
        dest_path = dest_dir / dest_name
        record = self.record(source.cache_name)
        cached = self.cached_digest(source, target_dir=dest_dir, target_name=dest_name)
        pin_ok = record.sha256 is not None and (source.sha256 is None or record.sha256 == source.sha256)
        dest_absent = not dest_path.is_symlink() and not dest_path.exists()
        revalidate_absent = cached is None and derived_ready and pin_ok and dest_absent
        trusted = cached if cached is not None else (record.sha256 if revalidate_absent else None)
        github = getattr(source, "github", None)
        if dry_run:
            validator = f" (If-None-Match {record.etag})" if trusted and record.etag else ""
            log.act(f"{label}: fetch {source.url}{validator}", changed=False)
            return FetchOutcome(False, "planned", trusted, record if trusted is not None else None)
        dest_dir.mkdir(parents=True, exist_ok=True)
        remote: str | None = None
        if github is not None:
            remote = github_commit_sha(github.repo, github.branch, transport=self._transport,
                                       resolver=self._resolver, timeout=min(self._timeout, 15.0))
            if remote is None:
                log.warnings.append(f"{label}: upstream commit unavailable; using ETag revalidation")
            elif trusted is not None and remote == record.commit:
                log.act(f"{label}: upstream unchanged (commit {remote[:7]}), download skipped", changed=False)
                return FetchOutcome(False, "commit_unchanged", trusted, record)
        updater = ConditionalAssetUpdater(
            dest_dir, transport=self._transport, resolver=self._resolver, max_bytes=source.max_bytes,
            max_redirects=5, timeout=self._timeout,
        )
        result = updater.update(
            dest_name, source.url, expected_sha256=source.sha256,
            etag=record.etag if trusted is not None else None, etag_sha256=record.sha256,
            revalidate_absent=revalidate_absent,
        )
        if result.status == "not_modified":
            updated_record = CacheRecord(result.etag, result.sha256, remote or record.commit)
            if commit_record:
                self.save_record(source.cache_name, updated_record)
            log.act(f"{label}: upstream unchanged (HTTP 304), download skipped", changed=False)
            return FetchOutcome(False, "not_modified", result.sha256, updated_record)
        if result.status != "updated":
            raise RimeAssetError(f"{label}: download rejected ({result.reason}) from {source.url}")
        # The commit is recorded only with bytes that were actually downloaded and verified.
        updated_record = CacheRecord(result.etag, result.sha256, remote)
        if commit_record:
            self.save_record(source.cache_name, updated_record)
        log.act(f"{label}: downloaded {dest_name} (sha256 {result.sha256[:12]})")
        return FetchOutcome(True, "downloaded", result.sha256, updated_record)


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


def _vendor_tree_digest(root: Path) -> str | None:
    """Deterministic SHA-256 over all regular files in a real vendor directory, else None."""
    if root.is_symlink() or not root.is_dir():
        return None
    hasher = hashlib.sha256()
    count = 0
    for path in _regular_files(root):
        rel = path.relative_to(root).as_posix().encode("utf-8")
        info = os.lstat(path)
        hasher.update(rel + b"\0" + str(info.st_size).encode("ascii") + b"\0")
        with path.open("rb") as handle:
            while chunk := handle.read(_COPY_CHUNK):
                hasher.update(chunk)
        count += 1
    return hasher.hexdigest() if count else None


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

    def _remove_cached_download(self, cache_name: str) -> bool:
        removed = _remove_path_safe(self.cache_dir / cache_name)
        _remove_path_safe(self.cache_dir / f".{cache_name}.lock")
        return removed

    def _stage_archive(
        self, source: FrameworkSource | DictionarySource, label: str, log: StepLog, *, fetch: bool, dry_run: bool,
    ) -> tuple[Path | None, CacheRecord | None]:
        """Return ``(extracted_root, pending_record)`` to promote, or ``(None, None)`` to reuse vendor."""
        vendor = self.vendor_dir / source.vendor
        vendor_digest = _vendor_tree_digest(vendor)
        if not fetch:
            if vendor_digest is None:
                raise RimeAssetError(f"{label}: vendor copy {vendor} is missing; run a full update first")
            return None, None
        record = self.fetcher.record(source.cache_name)
        vendor_ready = vendor_digest is not None and (
            record.vendor_sha256 is None or record.vendor_sha256 == vendor_digest
        )
        outcome = self.fetcher.fetch(
            source, label, log, dry_run=dry_run, derived_ready=vendor_ready, commit_record=False,
        )
        if dry_run:
            log.act(f"{label}: extract allowlisted files and compose if upstream changed", changed=False)
            return None, None
        if not outcome.changed and vendor_ready:
            if outcome.record is not None and (outcome.reason == "not_modified" or record.vendor_sha256 is None):
                self.fetcher.save_record(
                    source.cache_name,
                    CacheRecord(outcome.record.etag, outcome.record.sha256, outcome.record.commit, vendor_digest),
                )
            self._remove_cached_download(source.cache_name)
            log.act(f"{label}: reusing vendor copy, extraction and rotation skipped", changed=False)
            return None, None
        try:
            root = extract_allowlisted(self.cache_dir / source.cache_name, source.allowlist,
                                       self.staging_dir / f"{source.vendor}.extract", self.staging_dir / source.vendor)
        finally:
            self._remove_cached_download(source.cache_name)
        log.act(f"{label}: extracted allowlisted files into staging")
        return root, outcome.record

    def update_sources(self, log: StepLog, *, dry_run: bool, fetch_framework: bool = True,
                       fetch_dictionaries: bool = True) -> None:
        """Fetch, extract, compose, verify, and promote; any failure leaves vendors and source intact."""
        settings = self.settings
        framework_new, framework_record = self._stage_archive(
            settings.framework, "framework", log, fetch=fetch_framework, dry_run=dry_run,
        )
        dictionary_new, dictionary_record = None, None
        if settings.dictionaries is not None:
            dictionary_new, dictionary_record = self._stage_archive(
                settings.dictionaries, "dictionaries", log, fetch=fetch_dictionaries, dry_run=dry_run,
            )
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
            if framework_record is not None:
                vendor_digest = _vendor_tree_digest(self.vendor_dir / settings.framework.vendor)
                self.fetcher.save_record(
                    settings.framework.cache_name,
                    CacheRecord(framework_record.etag, framework_record.sha256, framework_record.commit, vendor_digest),
                )
            log.act(f"framework: vendor rotated ({settings.framework.vendor}.previous kept)")
        if dictionary_new is not None and settings.dictionaries is not None:
            if dictionary_record is not None:
                vendor_digest = _vendor_tree_digest(self.vendor_dir / settings.dictionaries.vendor)
                self.fetcher.save_record(
                    settings.dictionaries.cache_name,
                    CacheRecord(dictionary_record.etag, dictionary_record.sha256, dictionary_record.commit, vendor_digest),
                )
            log.act(f"dictionaries: vendor rotated ({settings.dictionaries.vendor}.previous kept)")
        if source_changed:
            log.act(f"source tree updated: {self.source_dir}")
        else:
            log.act("source tree unchanged", changed=False)

    def update_grammar(self, log: StepLog, *, dry_run: bool) -> None:
        """Revalidate or download the grammar directly into ``rime_dir`` without keeping a cache copy."""
        grammar = self.settings.grammar
        if grammar is None:
            return
        target = Path(self.settings.rime_dir) / grammar.install_name
        outcome = self.fetcher.fetch(
            grammar, "grammar", log, dry_run=dry_run, target_dir=target.parent, target_name=target.name,
        )
        if dry_run:
            log.act(f"grammar: install into {target} if changed", changed=False)
            return
        self._remove_cached_download(grammar.cache_name)
        if outcome.changed:
            log.act(f"grammar: installed {target}")
        else:
            log.act(f"grammar: current and installed ({target})", changed=False)

    def housekeep(self, log: StepLog, *, dry_run: bool) -> None:
        """Remove staging scratch and any leftover cached downloads; keep ``.meta`` validator records."""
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
        downloads = [
            source.cache_name
            for source in (self.settings.framework, self.settings.dictionaries, self.settings.grammar)
            if source is not None and ((self.cache_dir / source.cache_name).is_symlink()
                                       or (self.cache_dir / source.cache_name).exists())
        ]
        if not dry_run:
            for source in (self.settings.framework, self.settings.dictionaries, self.settings.grammar):
                if source is not None:
                    self._remove_cached_download(source.cache_name)
        if downloads:
            log.act(f"housekeep: removed cached downloads {', '.join(downloads)}", changed=not dry_run)
