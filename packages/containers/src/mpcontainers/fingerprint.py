"""Deterministic Compose build identity with explicit external evidence."""

from __future__ import annotations

import asyncio
import json
import os
import posixpath
import re
import stat
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from hashlib import file_digest
from pathlib import Path
from threading import Lock
from typing import Any, Literal
from urllib.parse import urlsplit

import yaml
from pydantic import BaseModel

from mpcore.cache import ObservedSource
from mpcore.fs import sha256_hex

from .compose import _ArgvRunner, _compose_argv, _read_argv, _read_command
from .resolvers import copy_sources
from .specs import StackSpec


_DIR_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY
_FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
_DOCKERFILE_LIMIT = 1_048_576
_PINNED_IMAGE = re.compile(r"[^@\s]+@sha256:[0-9a-f]{64}")
_DIRECTIVE = re.compile(r"#\s*(syntax|escape|check)\s*=\s*(.*?)\s*$", re.IGNORECASE)
_FRONTEND = re.compile(r"(?:docker\.io/)?docker/dockerfile:1(?:\.\d+){0,2}(?:-labs)?")
_STAGE_ALIAS = re.compile(r"[A-Za-z][A-Za-z0-9_.-]*")


class BuildFingerprintResult(BaseModel):
    stack: str
    digest: str | None
    status: Literal["verified", "unverified_offline", "error"]
    inputs: dict[str, str]
    unresolved: list[str]
    error: str | None = None
    build_args: dict[str, dict[str, str]] = {}


AnchorResolver = Callable[[str, Path, bytes], "Mapping[str, object] | None"]


def _digest_records(records: Mapping[str, object]) -> str:
    return sha256_hex(json.dumps(records, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8"))


@contextmanager
def _open_context(root: Path) -> Iterator[int]:
    # Open each component separately, including those preceding the context root.
    fd = os.open(root.anchor, _DIR_FLAGS)
    try:
        for part in root.parts[1:]:
            child = os.open(part, _DIR_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def _ignore_regex(pattern: str) -> str:
    # moby/patternmatcher: `**/` spans directories, a trailing `**` matches everything, `*` and `?` stay within one
    # path component, `[...]` is a character class and a backslash escapes the next character.
    out, index = [], 0
    while index < len(pattern):
        char = pattern[index]
        index += 1
        if char == "*" and pattern[index:index + 1] == "*":
            index += 1
            if pattern[index:index + 1] == "/":
                index += 1
            out.append(".*" if index >= len(pattern) else "(?:.*/)?")
        elif char == "*":
            out.append("[^/]*")
        elif char == "?":
            out.append("[^/]")
        elif char in "[]":
            out.append(char)
        elif char == "\\" and index < len(pattern):
            out.append(re.escape(pattern[index]))
            index += 1
        else:
            out.append(re.escape(char))
    return "".join(out)


def dockerignore_matcher(text: str) -> tuple[Callable[[str], bool], bool]:
    """Return (ignored(path), has_exceptions) for .dockerignore text, with Docker's matching rules.

    Paths are context-relative POSIX paths. The last matching rule wins, `!` re-includes, and a rule matching a
    directory matches everything below it. `has_exceptions` reports whether any `!` rule exists.
    """
    rules: list[tuple[bool, re.Pattern[str]]] = []
    for number, raw in enumerate(text.splitlines()):
        line = raw.removeprefix("\ufeff") if number == 0 else raw
        if line.startswith("#"):
            continue
        line = line.strip()
        negate = line.startswith("!")
        line = line[1:].strip() if negate else line
        if not line:
            continue
        line = posixpath.normpath(line)
        line = line[1:] if len(line) > 1 and line.startswith("/") else line
        rules.append((negate, re.compile(_ignore_regex(line))))

    def ignored(path: str) -> bool:
        parts = path.split("/")
        candidates = [path, *("/".join(parts[:end]) for end in range(1, len(parts)))]
        matched = False
        for negate, regex in rules:
            if negate != matched:
                continue
            if any(regex.fullmatch(candidate) for candidate in candidates):
                matched = not negate
        return matched

    return ignored, any(negate for negate, _ in rules)


def _read_relative(fd: int, parts: tuple[str, ...], limit: int) -> bytes | None:
    """Read a regular file below an open directory without following symlinks; None when it does not exist."""
    current = fd
    try:
        for part in parts[:-1]:
            child = os.open(part, _DIR_FLAGS, dir_fd=current)
            if current != fd:
                os.close(current)
            current = child
        handle = os.open(parts[-1], _FILE_FLAGS, dir_fd=current)
    except FileNotFoundError:
        return None
    finally:
        if current != fd:
            os.close(current)
    try:
        if not stat.S_ISREG(os.fstat(handle).st_mode):
            raise ValueError("Build input is not a regular file.")
        with os.fdopen(handle, "rb", closefd=False) as stream:
            data = stream.read(limit + 1)
    finally:
        os.close(handle)
    if len(data) > limit:
        raise ValueError("Build input exceeds the inspection limit.")
    return data


def _source_parts(source: str) -> tuple[str, ...]:
    # COPY sources are context-relative even when written absolute; Docker refuses paths leaving the context.
    parts = tuple(part for part in source.strip("/").split("/") if part not in ("", "."))
    if ".." in parts:
        raise ValueError("A COPY source leaves the build context.")
    return parts


def build_context_sources(dockerfile: bytes) -> tuple[list[str], bool]:
    """Context paths a Dockerfile reads: COPY/ADD sources (not from stages), or whole=True when undecidable.

    `.`, wildcards, JSON-array sources and bind mounts from the context select the whole context, as the legacy
    fingerprint did, so no input is ever missed.
    """
    text = dockerfile.decode("utf-8", "replace")
    files, whole = copy_sources(text)
    if re.search(r"(?im)^\s*(?:COPY|ADD)\s+(?:--\S+\s+)*\[", text):
        whole = True
    for mount in re.finditer(r"--mount=(\S+)", text):
        options = dict(item.partition("=")[::2] for item in mount.group(1).split(","))
        if options.get("type") == "bind" and "from" not in options:
            whole = True
    sources = sorted({"/".join(_source_parts(item)) for item in files})
    return sources, whole or "" in sources


def _installed_location(parent: Path, location: str) -> Path:
    """Resolve an absolute build context root once (e.g. macOS `/tmp` or symlinked `MACTRL_SOURCE_DIR`).

    Relative locations stay anchored under the already-resolved compose directory so symlinks declared
    relative to the Compose file (and all interior context entries) remain strictly ``O_NOFOLLOW``.
    """
    raw = Path(location)
    return Path(os.path.realpath(raw)) if raw.is_absolute() else parent / raw


def _context_digest(root: Path, dockerfile: str | None, ignore_dirs: frozenset[str], *,
                    inline: bytes | None = None) -> tuple[str, bytes | None]:
    """Digest of the build inputs Docker would read from one context, and the Dockerfile bytes found there.

    Only COPY/ADD sources are hashed (the whole context when undecidable), minus `.dockerignore` matches and
    `ignore_dirs`. The Dockerfile and the ignore file are always part of the digest. Components are opened with
    O_NOFOLLOW; symlinks inside hashed inputs are refused.
    """
    dockerfile_parts: tuple[str, ...] = ()
    if dockerfile is not None:
        path = Path(dockerfile)
        if path.is_absolute():
            try:
                path = path.relative_to(root)
            except ValueError:
                path = (Path(os.path.realpath(path.parent)) / path.name).relative_to(root)
        dockerfile_parts = path.parts
        if not dockerfile_parts or ".." in dockerfile_parts:
            raise ValueError("Dockerfile must be inside the local build context.")

    records: dict[str, str] = {}

    def walk(fd: int, prefix: tuple[str, ...]) -> None:
        for name in sorted(os.listdir(fd)):
            visit(fd, (*prefix, name))

    def visit(fd: int, parts: tuple[str, ...]) -> None:
        name, key = parts[-1], "/".join(parts)
        try:
            before = os.stat(name, dir_fd=fd, follow_symlinks=False).st_mode
        except FileNotFoundError:
            records[key] = "missing"
            return
        if stat.S_ISDIR(before):
            if name in ignore_dirs or (ignored(key) and not exceptions):
                return
            child = os.open(name, _DIR_FLAGS, dir_fd=fd)
            try:
                if not ignored(key):
                    records[key] = f"directory:{stat.S_IMODE(os.fstat(child).st_mode):o}"
                walk(child, parts)
            finally:
                os.close(child)
        elif stat.S_ISREG(before):
            if ignored(key):
                return
            child = os.open(name, _FILE_FLAGS, dir_fd=fd)
            try:
                mode = os.fstat(child).st_mode
                if not stat.S_ISREG(mode):
                    raise ValueError("Build context contains a nonregular file.")
                with os.fdopen(child, "rb", closefd=False) as stream:
                    records[key] = f"file:{stat.S_IMODE(mode):o}:{file_digest(stream, 'sha256').hexdigest()}"
            finally:
                os.close(child)
        else:
            raise ValueError("Build context contains a symlink or unsupported file type.")

    def visit_source(fd: int, parts: tuple[str, ...]) -> None:
        if any(part in ignore_dirs for part in parts[:-1]):
            return
        current = fd
        try:
            for part in parts[:-1]:
                try:
                    child = os.open(part, _DIR_FLAGS, dir_fd=current)
                except FileNotFoundError:
                    records["/".join(parts)] = "missing"
                    return
                if current != fd:
                    os.close(current)
                current = child
            visit(current, parts)
        finally:
            if current != fd:
                os.close(current)

    with _open_context(root) as fd:
        contents = _read_relative(fd, dockerfile_parts, _DOCKERFILE_LIMIT) if dockerfile_parts else None
        if dockerfile is not None and contents is None:
            raise ValueError("Dockerfile is missing from the local build context.")
        ignore_text = None
        if dockerfile_parts:
            specific = (*dockerfile_parts[:-1], dockerfile_parts[-1] + ".dockerignore")
            ignore_text = _read_relative(fd, specific, _DOCKERFILE_LIMIT)
        if ignore_text is None:
            ignore_text = _read_relative(fd, (".dockerignore",), _DOCKERFILE_LIMIT)
        ignored, exceptions = dockerignore_matcher((ignore_text or b"").decode("utf-8", "replace"))
        selection = contents if contents is not None else inline
        sources, whole = build_context_sources(selection) if selection is not None else ([], True)
        records["\0selection"] = "whole" if whole else json.dumps(sources)
        if selection is not None:
            records["\0dockerfile"] = sha256_hex(selection)
        if ignore_text is not None:
            records["\0dockerignore"] = sha256_hex(ignore_text)
        if whole:
            walk(fd, ())
        else:
            for source in sources:
                visit_source(fd, tuple(source.split("/")))
    return _digest_records(records), contents


def _dockerfile_instructions(text: str) -> Iterator[str]:
    escape = "\\"
    preamble = True
    pending: str | None = None
    for line in text.removeprefix("﻿").split("\n"):
        trimmed = line.lstrip()
        directive = _DIRECTIVE.fullmatch(trimmed) if preamble else None
        if directive:
            if directive[1].lower() == "escape":
                escape = directive[2]
                if escape not in ("`", "\\"):
                    raise ValueError("Invalid Dockerfile escape directive.")
            elif directive[1].lower() == "syntax" and not _FRONTEND.fullmatch(directive[2].split("@", 1)[0]):
                raise ValueError("Cannot verify FROM coverage with an unknown Dockerfile frontend.")
            continue
        preamble = False
        if not trimmed or trimmed.startswith("#"):
            continue
        # The upstream parser trims only the first physical line's leading space;
        # continuation indentation can separate FROM arguments.
        if pending is None:
            line = trimmed
        line = line.rstrip("\r")
        tail = line.rstrip(" \t")
        if tail.endswith(escape) and not tail.endswith(escape * 2):
            pending = (pending or "") + tail[:-1]
        else:
            yield (pending or "") + line
            pending = None
    if pending is not None:
        raise ValueError("Unterminated Dockerfile instruction.")


def _base_images(dockerfile: bytes) -> set[str]:
    aliases = set()
    images = set()
    found = False
    for line in _dockerfile_instructions(dockerfile.decode("utf-8")):
        command, *args = line.split()
        if command.lower() in ("run", "copy", "add") and "<<" in line:
            # Do not mistake a heredoc body for Dockerfile instructions or stage aliases.
            raise ValueError("Cannot verify FROM coverage in a Dockerfile with a potential heredoc.")
        if command.lower() != "from":
            continue
        found = True
        if args and args[0].startswith("--platform="):
            args = args[1:]
        if not args or args[0].startswith("-") or "\0" in args[0]:
            raise ValueError("Invalid Dockerfile FROM instruction.")
        image, *stage = args
        if image != "scratch" and ("$" in image or (image.lower() not in aliases and not _PINNED_IMAGE.fullmatch(image))):
            images.add(image)
        if stage:
            if len(stage) != 2 or stage[0].lower() != "as" or not _STAGE_ALIAS.fullmatch(stage[1]):
                raise ValueError("Invalid Dockerfile stage alias.")
            aliases.add(stage[1].lower())
    if not found:
        raise ValueError("Dockerfile contains no FROM instruction.")
    return images


def _build_identity(config: Mapping[str, object], builds: Mapping[str, dict]) -> dict[str, object]:
    # Only build declarations shape an image; runtime fields (ports, env, generations) must not force rebuilds.
    services = config["services"]
    return {name: {"build": build, "image": services[name].get("image")} for name, build in builds.items()}


def _compose_builds(raw: bytes) -> tuple[dict[str, object], dict[str, dict]]:
    try:
        config = yaml.safe_load(raw)
    except yaml.YAMLError:
        raise ValueError("Invalid resolved Compose YAML.") from None
    if not isinstance(config, dict) or not isinstance(config.get("services"), dict):
        raise ValueError("Resolved Compose YAML must contain a services mapping.")
    builds = {}
    for name, service in config["services"].items():
        if not isinstance(name, str) or not isinstance(service, dict):
            raise ValueError("Invalid resolved Compose service.")
        build = service.get("build")
        if isinstance(build, str):
            build = {"context": build}
        if build is not None:
            if not isinstance(build, dict):
                raise ValueError("Invalid resolved Compose build declaration.")
            builds[name] = build
    return config, builds


_ARG_LINE = re.compile(r"^(\s*ARG\s+)([A-Za-z_][A-Za-z0-9_]*)(?:=.*)?(\r?)$", re.IGNORECASE)


def _normalize_compose_build_args(raw: Any) -> dict[str, str]:
    """Normalize Compose `build.args` (mapping or `KEY=VALUE` sequence) into a string mapping."""
    if not raw:
        return {}
    out: dict[str, str] = {}
    if isinstance(raw, Mapping):
        for key, value in raw.items():
            if isinstance(key, str) and key and value is not None:
                out[key] = str(value)
    elif isinstance(raw, (list, tuple)):
        for item in raw:
            if isinstance(item, str) and "=" in item:
                key, value = item.split("=", 1)
                if key:
                    out[key] = value
    return out


def _apply_compose_build_args(contents: bytes, compose_args: Mapping[str, str]) -> bytes:
    """Return Dockerfile bytes with matching `ARG <name>` defaults overridden by Compose `build.args`.

    Only applied to the copy sent into anchor resolution so the local file digest stays authentic.
    """
    if not compose_args:
        return contents
    text = contents.decode("utf-8", errors="replace")
    lines: list[str] = []
    changed = False
    for line in text.splitlines():
        match = _ARG_LINE.match(line)
        if match and match.group(2) in compose_args:
            name = match.group(2)
            value = compose_args[name].replace("\\", "\\\\").replace('"', '\\"')
            lines.append(f'{match.group(1)}{name}="{value}"{match.group(3)}')
            changed = True
        else:
            lines.append(line)
    if not changed:
        return contents
    trailing = "\n" if text.endswith("\n") else ""
    return ("\n".join(lines) + trailing).encode("utf-8")


def _call_anchor_resolver(
    resolver: AnchorResolver,
    service: str,
    context: Path,
    contents: bytes,
    compose_args: Mapping[str, str],
) -> Mapping[str, object] | None:
    """Invoke `anchor_resolver`, forwarding `compose_build_args` if accepted and applying ARG overrides."""
    import inspect

    effective_contents = _apply_compose_build_args(contents, compose_args)
    try:
        params = inspect.signature(resolver).parameters
    except (TypeError, ValueError):
        params = {}
    if "compose_build_args" in params or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return resolver(service, context, effective_contents, compose_build_args=dict(compose_args))  # type: ignore[call-arg]
    return resolver(service, context, effective_contents)


class BuildFingerprintPlanner:
    """Hash local build inputs and fresh or unexpired external identities."""

    def __init__(
        self, *, runner: _ArgvRunner = _read_argv,
        resolvers: Mapping[str, Callable[[str], str | None]] | None = None,
        ignore_dirs: frozenset[str] = frozenset(),
        anchor_resolver: AnchorResolver | None = None,
    ) -> None:
        self._runner = runner
        self._resolvers = dict(resolvers or {})
        self._ignore_dirs = frozenset(ignore_dirs)
        self._anchor_resolver = anchor_resolver
        self._source = ObservedSource(self._resolve, ttl_seconds=3600.0)
        self._resolver_loop_guard = Lock()

    async def _resolve(self, key: str) -> str:
        _, name, source_key = json.loads(key)
        value = await asyncio.to_thread(self._resolvers[name], source_key)
        if not isinstance(value, str) or not value.strip():
            raise ValueError("External identity is unavailable.")
        return value

    async def _external_evidence(
        self, stack_name: str, requests: Mapping[str, tuple[str, str]], inputs: dict[str, str], unresolved: set[str],
    ) -> None:
        for label, (name, source_key) in sorted(requests.items()):
            try:
                observation = await self._source.get(json.dumps([stack_name, name, source_key]))
            except Exception:
                unresolved.add(label)
            else:
                inputs[f"resolver:{label}"] = observation.value

    def _anchors(
        self,
        service: str,
        context: Path,
        contents: bytes,
        inputs: dict[str, str],
        unresolved: set[str],
        build_args: dict[str, dict[str, str]],
        compose_args: Mapping[str, str] = (),  # type: ignore[assignment]
    ) -> None:
        try:
            found = (
                _call_anchor_resolver(self._anchor_resolver, service, context, contents, compose_args or {})
                if self._anchor_resolver
                else {}
            )
        except (OSError, ValueError):
            found = None
        if found is None:
            unresolved.add(f"anchors:{service}")
            return
        if found:
            evidence = found.get("evidence", {})
            args = found.get("build_args", {})
            inputs[f"anchors:{service}"] = _digest_records({"evidence": evidence, "build_args": args})
            if args:
                build_args[service] = dict(args)

    def _collect_build_inputs(
        self, parent: Path, builds: Mapping[str, dict], inputs: dict[str, str],
        unresolved: set[str], requests: dict[str, tuple[str, str]],
        build_args: dict[str, dict[str, str]] | None = None,
    ) -> None:
        for service, build in sorted(builds.items()):
            additional = build.get("additional_contexts", {})
            if not isinstance(additional, dict) or not all(isinstance(key, str) and key for key in additional):
                raise ValueError("Invalid Compose additional contexts.")
            key = f"context:{service}"
            inline = build.get("dockerfile_inline")
            dockerfile = build.get("dockerfile", "Dockerfile")
            if "dockerfile_inline" in build and (not isinstance(inline, str) or "dockerfile" in build):
                raise ValueError("Invalid inline Dockerfile declaration.")
            if not isinstance(dockerfile, str) or not dockerfile or "\0" in dockerfile:
                raise ValueError("Invalid Compose Dockerfile path.")
            contents = inline.encode("utf-8") if inline is not None else None
            contexts = {key: build.get("context", "."), **{f"{key}:{n}": v for n, v in additional.items()}}
            for label, location in sorted(contexts.items()):
                if not isinstance(location, str) or not location or "\0" in location:
                    raise ValueError("Invalid Compose build context location.")
                if location.startswith("service:") and label != key and location[8:] in builds:
                    continue  # Its build inputs are included in the same Compose model.
                if urlsplit(location).scheme or location.startswith("git@"):
                    if label in self._resolvers:
                        requests[label] = (label, location)
                    else:
                        unresolved.add(label)
                    continue
                context_root = _installed_location(parent, location)
                digest, file_contents = _context_digest(
                    context_root, dockerfile if label == key and contents is None else None, self._ignore_dirs,
                    inline=contents if label == key else None,
                )
                inputs[label] = digest
                if file_contents is not None:
                    contents = file_contents
            if contents is None:
                unresolved.add(f"dockerfile:{service}")
                continue
            compose_args = _normalize_compose_build_args(build.get("args"))
            main = contexts[key]
            if not (urlsplit(main).scheme or main.startswith("git@")):
                self._anchors(
                    service,
                    _installed_location(parent, main),
                    contents,
                    inputs,
                    unresolved,
                    {} if build_args is None else build_args,
                    compose_args=compose_args,
                )
            for image in sorted(_base_images(contents)):
                label = f"base:{service}:{image}"
                resolver = next((name for name in (f"base:{image}", f"base:{service}", "base")
                                 if name in self._resolvers), None)
                if resolver is None or "$" in image:
                    unresolved.add(label)
                else:
                    requests[label] = (resolver, image)

    def compute(self, stack: StackSpec) -> BuildFingerprintResult:
        """Compute identity synchronously; call outside an async event loop."""
        if not stack.enabled:
            return BuildFingerprintResult(
                stack=stack.name, digest=None, status="error", inputs={}, unresolved=[], error="Stack is disabled.",
            )

        def collect() -> tuple[Path, dict[str, dict], dict[str, object]]:
            raw = _read_command(self._runner, _compose_argv(stack, ["config"]), "Compose config")
            config, builds = _compose_builds(raw)
            # Resolve the installed location once; components inside the context stay O_NOFOLLOW.
            return Path(os.path.realpath(stack.compose_file.absolute().parent)), builds, _build_identity(config, builds)

        return self._compute(stack.name, collect)

    def compute_build(self, name: str, context: Path, dockerfile: str = "Dockerfile") -> BuildFingerprintResult:
        """Identity of a standalone image built with docker build from a local context."""
        def collect() -> tuple[Path, dict[str, dict], dict[str, object]]:
            root = Path(os.path.realpath(context))
            build = {"context": ".", "dockerfile": dockerfile}
            return root, {name: build}, {name: {"build": build, "image": None}}

        return self._compute(name, collect)

    def _compute(self, name: str, collect: Callable[[], tuple[Path, dict[str, dict], dict[str, object]]]
                 ) -> BuildFingerprintResult:
        inputs: dict[str, str] = {}
        unresolved: set[str] = set()
        requests: dict[str, tuple[str, str]] = {}
        build_args: dict[str, dict[str, str]] = {}
        try:
            parent, builds, identity = collect()
            inputs["compose_builds"] = _digest_records(identity)
            self._collect_build_inputs(parent, builds, inputs, unresolved, requests, build_args)
        except (OSError, RuntimeError, ValueError, TypeError) as exc:
            error = f"Could not read local build inputs (errno {exc.errno})." if isinstance(exc, OSError) else str(exc)
            return BuildFingerprintResult(stack=name, digest=None, status="error", inputs=inputs,
                                          unresolved=sorted(unresolved), error=error)

        source_key = _digest_records(inputs)
        for resolver in self._resolvers:
            if resolver != "base" and not resolver.startswith(("base:", "context:")):
                requests[resolver] = (resolver, source_key)
        if requests:
            # ObservedSource is loop-local; synchronous callers cannot share pending tasks across loops.
            with self._resolver_loop_guard, asyncio.Runner() as loop:
                loop.run(self._external_evidence(name, requests, inputs, unresolved))
        return BuildFingerprintResult(
            stack=name, digest=None if unresolved else _digest_records(inputs),
            status="unverified_offline" if unresolved else "verified", inputs=inputs, unresolved=sorted(unresolved),
            build_args=build_args,
        )
