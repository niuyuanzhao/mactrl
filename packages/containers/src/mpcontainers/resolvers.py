"""External build evidence: base image digests, Git refs, Go module versions and pip resolutions."""

from __future__ import annotations

import json
import os
import posixpath
import re
import shlex
import tempfile
import time
import tomllib
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

import httpx

from mpcore.fs import file_lock, sha256_hex, write_file_locked
from mpcore.process import ProcessResult

EVIDENCE_TTL_SECONDS = 3600.0
_MANIFEST_ACCEPT = ", ".join((
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.docker.distribution.manifest.v2+json",
))
_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
_SHA = re.compile(r"[0-9a-f]{40}")
_CONTINUATION = re.compile(r"\\\s*\n\s*")
_DISTRIBUTION = re.compile(r"[A-Za-z0-9_.-]+(?:\[[A-Za-z0-9_,.-]+\])?(?:[!<>=~].*)?")
_ARCHIVE_URL_BODY = r"https://[A-Za-z0-9._:-]+/[^\s\"'`;|&<>\\$()?#]+(?:\.tar\.gz|\.tgz|\.zip|\.whl)"
_ARCHIVE_URL = re.compile(_ARCHIVE_URL_BODY)
_NAMED_ARCHIVE_URL = re.compile(
    rf"[A-Za-z0-9_.-]+(?:\[[A-Za-z0-9_,.-]+\])?\s*@\s*{_ARCHIVE_URL_BODY}"
)
_GIT_URL_BODY = (
    r"git\+https://[A-Za-z0-9._:-]+/[^\s\"'`;|&<>\\$()?#]+"
    r"(?:@[A-Za-z0-9._/\-]+)?(?:#(?:subdirectory|egg)=[A-Za-z0-9._/\-]+)?"
)
_GIT_URL = re.compile(_GIT_URL_BODY)
_NAMED_GIT_URL = re.compile(
    rf"[A-Za-z0-9_.-]+(?:\[[A-Za-z0-9_,.-]+\])?\s*@\s*{_GIT_URL_BODY}"
)
_LOCAL_PATH_SPEC = re.compile(r"^(\.(?:/[^\s\[\]]*)?|\.\./[^\s\[\]]*|/[^\s\[\]]*)(?:\[([A-Za-z0-9_,.-]+)\])?$")

Runner = Callable[..., ProcessResult]


class EvidenceCache:
    """Persistent TTL cache of external identities with stale fallback when a fresh probe fails."""

    def __init__(self, path: Path, *, ttl_seconds: float = EVIDENCE_TTL_SECONDS,
                 clock: Callable[[], float] = time.time) -> None:
        self._path = path
        self._ttl = ttl_seconds
        self._clock = clock

    def _read(self) -> dict[str, Any]:
        try:
            data = json.loads(self._path.read_bytes())
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def get(self, key: str, probe: Callable[[], str | None]) -> str | None:
        """Return a fresh cached value, else probe; on probe failure return the last known value."""
        entry = self._read().get(key)
        entry = entry if isinstance(entry, dict) else {}
        now = self._clock()
        value = entry.get("value")
        if isinstance(value, str) and value and now - float(entry.get("at", 0)) < self._ttl:
            return value
        found = probe()
        if found:
            with file_lock(self._path.with_name(self._path.name + ".lock")):
                data = self._read()
                data[key] = {"value": found, "at": now}
                write_file_locked(self._path, json.dumps(data, sort_keys=True).encode(), file_mode=0o600,
                                  already_locked=True)
            return found
        return value if isinstance(value, str) and value else None


def _retrying(probe: Callable[[], str | None], *, attempts: int = 3, backoff: float = 1.5,
              sleep: Callable[[float], None] = time.sleep) -> str | None:
    for attempt in range(attempts):
        found = probe()
        if found is not None:
            return found
        if attempt + 1 < attempts:
            sleep(backoff * (attempt + 1))
    return None


def split_docker_hub_ref(image: str) -> tuple[str, str] | None:
    """Return (repository, tag) for Docker Hub references; None for digests and other registries."""
    if "@" in image:
        return None
    name, _, tag = image.rpartition(":") if ":" in image.rsplit("/", 1)[-1] else (image, "", "latest")
    if "/" not in name:
        return f"library/{name}", tag
    head = name.split("/", 1)[0]
    if "." in head or ":" in head or head == "localhost":
        return None
    return name, tag


class BaseImageResolver:
    """Resolve a mutable base image to its manifest digest: registry first, then buildx, then stale cache."""

    def __init__(self, cache: EvidenceCache, *, docker: Runner, http: httpx.Client,
                 sleep: Callable[[float], None] = time.sleep) -> None:
        self._cache = cache
        self._docker = docker
        self._http = http
        self._sleep = sleep

    def _registry(self, image: str) -> str | None:
        parts = split_docker_hub_ref(image)
        if parts is None:
            return None
        repository, tag = parts
        try:
            token = self._http.get("https://auth.docker.io/token", params={
                "service": "registry.docker.io", "scope": f"repository:{repository}:pull"}, timeout=20).json()["token"]
            response = self._http.head(f"https://registry-1.docker.io/v2/{repository}/manifests/{tag}", timeout=20,
                                       headers={"Authorization": f"Bearer {token}", "Accept": _MANIFEST_ACCEPT})
        except (httpx.HTTPError, ValueError, KeyError, TypeError):
            return None
        digest = response.headers.get("Docker-Content-Digest", "")
        return digest if response.status_code == 200 and _DIGEST.fullmatch(digest) else None

    def _buildx(self, image: str) -> str | None:
        for attempt in range(3):
            try:
                result = self._docker(["docker", "buildx", "imagetools", "inspect", image, "--format",
                                       "{{.Manifest.Digest}}"], timeout=60)
            except OSError:
                result = None
            if result is not None and not result.timed_out and result.returncode == 0:
                digest = result.stdout.decode("utf-8", "replace").strip()
                if _DIGEST.fullmatch(digest):
                    return digest
            if result is not None and b"429" in result.stderr:
                break  # Rate limited: retrying only spends more quota.
            if attempt < 2:
                self._sleep(1.5 * (attempt + 1))
        return None

    def __call__(self, image: str) -> str | None:
        return self._cache.get(f"image:{image}", lambda: self._registry(image) or self._buildx(image))


def dockerfile_env(text: str) -> dict[str, str]:
    """Static ENV assignments, used to expand variables in RUN git clone arguments."""
    env = {}
    for line in _CONTINUATION.sub(" ", text).splitlines():
        match = re.match(r"(?i)^\s*ENV\s+(.*)$", line)
        if not match:
            continue
        rest = match.group(1).strip()
        if "=" in rest:
            for pair in re.finditer(r"([A-Za-z_][A-Za-z0-9_]*)=(\"[^\"]*\"|'[^']*'|\S+)", rest):
                value = pair.group(2)
                env[pair.group(1)] = value[1:-1] if value[:1] in "\"'" and value[-1:] == value[:1] else value
        else:
            parts = rest.split(None, 1)
            if len(parts) == 2:
                env[parts[0]] = parts[1].strip("\"'")
    return env


def _expand(token: str, env: Mapping[str, str]) -> str:
    return re.sub(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}|\$([A-Za-z_][A-Za-z0-9_]*)",
                  lambda m: env.get(m.group(1) or m.group(2), m.group(0)), token)


def git_clone_refs(text: str) -> list[tuple[str, str]]:
    """(repository URL, branch or HEAD) pairs cloned by RUN git clone, after static ENV expansion."""
    env = dockerfile_env(text)
    found: list[tuple[str, str]] = []
    for match in re.finditer(r"\bgit\s+clone\b([^;&|]*)", _CONTINUATION.sub(" ", text)):
        tokens = [token.strip("\"'") for token in match.group(1).split()]
        branch, urls, index = "HEAD", [], 0
        while index < len(tokens):
            token = tokens[index]
            if token in ("-b", "--branch") and index + 1 < len(tokens):
                branch = _expand(tokens[index + 1], env)
                index += 2
                continue
            if token in ("--depth", "--origin", "-c") and index + 1 < len(tokens):
                index += 2
                continue
            if not token.startswith("-"):
                expanded = _expand(token, env)
                if expanded.startswith(("https://", "http://", "git@")):
                    urls.append(expanded)
            index += 1
        for url in urls:
            if "$" not in url and "$" not in branch and (url, branch) not in found:
                found.append((url, branch))
    return found


def dockerfile_arg_defaults(text: str) -> dict[str, str | None]:
    """ARG declarations: name to its default value, or None when declared without one."""
    found: dict[str, str | None] = {}
    for line in _CONTINUATION.sub(" ", text).splitlines():
        match = re.match(r"(?i)^\s*ARG\s+(.*)$", line)
        if not match:
            continue
        for item in re.finditer(r"([A-Za-z_][A-Za-z0-9_]*)(?:=(\"[^\"]*\"|'[^']*'|\S*))?", match.group(1)):
            value = item.group(2)
            if value is not None and value[:1] in "\"'" and value[-1:] == value[:1] and len(value) >= 2:
                value = value[1:-1]
            found[item.group(1)] = value
    return found


_GO_INSTALL = re.compile(r"\bgo\s+install\s+(?:-\S+\s+)*([A-Za-z0-9._/\-]+)@"
                         r"(latest\b|\$\{[A-Za-z_][A-Za-z0-9_]*\}|\$[A-Za-z_][A-Za-z0-9_]*)")


def go_latest_installs(text: str) -> list[tuple[str, str | None]]:
    """Floating `RUN go install` modules as (module path, version ARG or None).

    `<module>@latest` floats with no ARG. `<module>@${NAME}` floats when the ARG NAME has no default, an empty one
    or `latest`; the host then passes the resolved version as NAME. A pinned default (or an ENV pin) is not
    floating. A version variable that is neither an ARG nor an ENV raises ValueError.
    """
    args = dockerfile_arg_defaults(text)
    env = dockerfile_env(text)
    found: list[tuple[str, str | None]] = []
    for match in _GO_INSTALL.finditer(_CONTINUATION.sub(" ", text)):
        module, ref = match.group(1), match.group(2)
        install: tuple[str, str | None] | None = (module, None)
        if ref != "latest":
            name = ref.strip("${}")
            if name in args:
                install = (module, name) if args[name] in (None, "", "latest") else None
            elif name in env:
                install = (module, None) if env[name] == "latest" else None
            else:
                raise ValueError(f"go install version variable {name} is not declared.")
        if install is not None and install not in found:
            found.append(install)
    return found


def copy_sources(text: str) -> tuple[list[str], bool]:
    """Host sources of COPY/ADD (excluding --from stages) and whether a whole-context source appears."""
    files, whole = [], False
    for line in _CONTINUATION.sub(" ", text).splitlines():
        stripped = line.strip()
        if not re.match(r"(?i)^(COPY|ADD)\s", stripped):
            continue
        parts = stripped.split()[1:]
        if any(part.startswith("--from=") for part in parts):
            continue
        parts = [part for part in parts if not part.startswith("--")]
        for source in parts[:-1]:
            if source == "." or any(c in source for c in "*?["):
                whole = True
            else:
                files.append(source)
    return files, whole


def _normalize_dist_name(spec: str) -> str:
    return re.split(r"[\s\[<>=!~;@]", spec.strip(), maxsplit=1)[0].lower().replace("_", "-")


def _is_pip_requirement_token(token: str) -> bool:
    return bool(
        _DISTRIBUTION.fullmatch(token)
        or _ARCHIVE_URL.fullmatch(token)
        or _NAMED_ARCHIVE_URL.fullmatch(token)
        or _GIT_URL.fullmatch(token)
        or _NAMED_GIT_URL.fullmatch(token)
    )


def _expand_local_package_requirements(
    local_specs: list[tuple[str, list[str]]],
    context: Path,
) -> list[str]:
    """Read pyproject.toml runtime deps + requested extras for local path installs inside ``context``."""
    resolved_root = context.resolve()
    local_dist_names: set[str] = set()
    collected: list[str] = []

    parsed: list[tuple[dict[str, Any], list[str]]] = []
    for raw_path, extras in local_specs:
        candidate = (resolved_root / raw_path).resolve()
        try:
            candidate.relative_to(resolved_root)
        except ValueError:
            continue
        pyproject = candidate / "pyproject.toml"
        if not pyproject.is_file():
            continue
        try:
            data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
        except (OSError, tomllib.TOMLDecodeError):
            continue
        project = data.get("project")
        if not isinstance(project, dict):
            continue
        dist_name = str(project.get("name") or "").strip()
        if dist_name:
            local_dist_names.add(_normalize_dist_name(dist_name))
        parsed.append((project, extras))

    for project, extras in parsed:
        raw_reqs = list(project.get("dependencies") or [])
        opt = project.get("optional-dependencies") or {}
        if isinstance(opt, dict):
            for extra in extras:
                extra_reqs = opt.get(extra)
                if isinstance(extra_reqs, list):
                    raw_reqs.extend(extra_reqs)
        for req in raw_reqs:
            spec = str(req).strip()
            if not spec:
                continue
            if _normalize_dist_name(spec) in local_dist_names:
                continue
            if spec not in collected:
                collected.append(spec)
    return collected


def inline_pip_requirements(
    text: str,
    *,
    context: Path | None = None,
    compose_build_args: Mapping[str, str] | None = None,
) -> list[str] | None:
    """Literal distributions in RUN pip install; handles Compose build args, git+https://, and local pyproject extras."""
    args = dockerfile_arg_defaults(text)
    env = dockerfile_env(text)
    vars_map: dict[str, str] = {
        **{k: v for k, v in args.items() if v is not None},
        **env,
        **(dict(compose_build_args) if compose_build_args else {}),
    }
    found: list[str] = []
    local_specs: list[tuple[str, list[str]]] = []
    for line in _CONTINUATION.sub(" ", text).splitlines():
        if not re.match(r"(?i)^\s*RUN\s", line):
            continue
        for match in re.finditer(r"\bpip3?\s+install\s+([^;&|]+)", line):
            try:
                tokens = shlex.split(match.group(1))
            except ValueError:
                return None
            index = 0
            while index < len(tokens):
                token = tokens[index]
                if token in ("-r", "--requirement", "-c", "--constraint", "--prefix", "--target", "--root",
                             "--cache-dir"):
                    index += 2
                    continue
                if token.startswith(("--requirement=", "--constraint=", "--prefix=", "--target=", "--root=",
                                     "--cache-dir=")) or token in ("--no-cache-dir", "--upgrade", "-U",
                                                                   "--prefer-binary", "--no-deps", "-e", "--editable"):
                    index += 1
                    continue
                if "$" in token:
                    expanded = _expand(token, vars_map)
                    if expanded != token and "$" not in expanded:
                        token = expanded
                    else:
                        return None
                local_match = _LOCAL_PATH_SPEC.fullmatch(token)
                if local_match is not None:
                    raw_path = local_match.group(1)
                    extras_str = local_match.group(2) or ""
                    extras = [e.strip() for e in extras_str.split(",") if e.strip()]
                    local_specs.append((raw_path, extras))
                    index += 1
                    continue
                if (token.startswith("-") or any(c in token for c in "$`\n")
                        or not _is_pip_requirement_token(token)):
                    return None
                if token not in found:
                    found.append(token)
                index += 1
    if context is not None and local_specs:
        for req in _expand_local_package_requirements(local_specs, context):
            if req not in found:
                found.append(req)
    return found


def python_version(text: str) -> str | None:
    match = re.search(r"(?im)^\s*FROM\s+(?:[\w.\-/]*/)?python:(\d+\.\d+)", text)
    return match.group(1) if match else None


def requirement_files(context: Path, text: str) -> list[tuple[str, Path]]:
    """requirements*.txt files the Dockerfile copies from the build context."""
    files, whole = copy_sources(text)
    candidates = set(files)
    if whole:
        for root, dirs, names in os.walk(context):
            dirs[:] = sorted(d for d in dirs if d not in ("__pycache__", ".git"))
            candidates.update(os.path.relpath(os.path.join(root, n), context) for n in names)
    found = []
    for relative in sorted(candidates):
        if not re.fullmatch(r"requirements[\w.-]*\.txt", posixpath.basename(relative)):
            continue
        path = context / relative
        if path.is_file():
            found.append((relative, path))
    return found


class BuildAnchorResolver:
    """Compute external identities and Dockerfile cache-anchor build arguments for one build service."""

    def __init__(self, cache: EvidenceCache, *, runner: Runner, http: httpx.Client,
                 sleep: Callable[[float], None] = time.sleep, goproxy: str | None = None) -> None:
        self._cache = cache
        self._runner = runner
        self._http = http
        self._sleep = sleep
        proxy = (goproxy or "https://proxy.golang.org").split(",")[0].strip()
        self._goproxy = "https://proxy.golang.org" if proxy in ("", "direct", "off") else proxy.rstrip("/")

    def git_commit(self, repository: str, ref: str) -> str | None:
        def probe() -> str | None:
            targets = [ref] if ref == "HEAD" else [f"refs/heads/{ref}", f"refs/tags/{ref}", ref]
            try:
                result = self._runner(["git", "ls-remote", repository, *targets], timeout=20,
                                      env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})
            except OSError:
                return None
            if result.timed_out or result.returncode != 0:
                return None
            first = result.stdout.decode("utf-8", "replace").strip().splitlines()[:1]
            sha = first[0].split()[0] if first and first[0].split() else ""
            return sha if _SHA.fullmatch(sha) else None

        return self._cache.get(f"git:{repository}#{ref}", lambda: _retrying(probe, sleep=self._sleep))

    def go_latest(self, module: str) -> str | None:
        escaped = "".join(f"!{c.lower()}" if "A" <= c <= "Z" else c for c in module)

        def probe() -> str | None:
            try:
                version = self._http.get(f"{self._goproxy}/{escaped}/@latest", timeout=20).json().get("Version")
            except (httpx.HTTPError, ValueError, AttributeError):
                return None
            return str(version) if version else None

        return self._cache.get(f"go:{module}@latest", lambda: _retrying(probe, sleep=self._sleep))

    def pip_resolution(self, requirements: Path, version: str | None) -> str | None:
        """Resolve requirements to concrete versions for the image platform (not the host)."""
        argv = ["uv", "pip", "compile", str(requirements), "--quiet", "--python-platform", "linux"]
        if version:
            argv += ["--python-version", version]
        try:
            result = self._runner(argv, timeout=180, env={**os.environ, "UV_PYTHON_DOWNLOADS": "never"})
        except OSError:
            return None
        if result.timed_out or result.returncode != 0:
            return None
        lines = sorted(line.rstrip() for line in result.stdout.decode("utf-8", "replace").splitlines()
                       if line.strip() and not line.lstrip().startswith("#"))
        if not lines:
            wanted = any(line.strip() and not line.lstrip().startswith("#")
                         for line in requirements.read_text(encoding="utf-8", errors="replace").splitlines())
            if wanted:
                return None
        return "\n".join(lines)

    def _pip_inputs(
        self,
        context: Path,
        text: str,
        *,
        compose_build_args: Mapping[str, str] | None = None,
    ) -> list[tuple[str, str]] | None:
        version = python_version(text)
        resolutions = []
        for relative, path in requirement_files(context, text):
            resolved = _retrying(lambda path=path: self.pip_resolution(path, version), sleep=self._sleep)
            if resolved is None:
                return None
            resolutions.append((relative, resolved))
        inline = inline_pip_requirements(text, context=context, compose_build_args=compose_build_args)
        if inline is None:
            return None
        if inline:
            with tempfile.TemporaryDirectory(prefix="mpcontainers-pip-") as directory:
                path = Path(directory) / "requirements.txt"
                path.write_text("\n".join(inline) + "\n", encoding="utf-8")
                resolved = _retrying(lambda: self.pip_resolution(path, version), sleep=self._sleep)
            if resolved is None:
                return None
            resolutions.append(("inline", resolved))
        return resolutions

    def __call__(
        self,
        service: str,
        context: Path,
        dockerfile: bytes,
        *,
        compose_build_args: Mapping[str, str] | None = None,
    ) -> dict[str, Any] | None:
        """Return {"evidence": {...}, "build_args": {...}} or None when any declared input is unresolved."""
        text = dockerfile.decode("utf-8", "replace")
        declared = {m.group(1) for m in re.finditer(r"(?im)^\s*ARG\s+([A-Za-z_][A-Za-z0-9_]*)", text)}
        evidence: dict[str, str] = {}
        refs = git_clone_refs(text)
        for repository, ref in refs:
            sha = self.git_commit(repository, ref)
            if not sha:
                return None
            evidence[f"git:{repository}#{ref}"] = sha
        build_args: dict[str, str] = {}
        modules: list[str] = []
        for module, version_arg in go_latest_installs(text):
            version = self.go_latest(module)
            if not version:
                return None
            evidence[f"go:{module}"] = version
            if module not in modules:
                modules.append(module)
            if version_arg is not None:
                if build_args.setdefault(version_arg, version) != version:
                    raise ValueError(f"Build argument {version_arg} selects two different Go modules.")
        pip = self._pip_inputs(context, text, compose_build_args=compose_build_args)
        if pip is None:
            return None
        if pip:
            evidence["pip"] = json.dumps(pip, sort_keys=True)
        if "PIP_RESOLUTION_FINGERPRINT" in declared:
            if not pip:
                return None
            build_args["PIP_RESOLUTION_FINGERPRINT"] = sha256_hex(evidence["pip"].encode())
        for name in sorted(declared):
            if name.endswith("_UPSTREAM_SHA") and refs:
                build_args[name] = evidence[f"git:{refs[0][0]}#{refs[0][1]}"]
            elif name.endswith("_LATEST_VER") and modules and name not in build_args:
                build_args[name] = evidence[f"go:{modules[0]}"]
        return {"evidence": evidence, "build_args": build_args}


def merge_build_args(per_service: Mapping[str, Mapping[str, str]]) -> dict[str, str]:
    """Union per-service anchor arguments; Compose applies --build-arg to every service."""
    merged: dict[str, str] = {}
    for service in sorted(per_service):
        for key, value in per_service[service].items():
            if merged.setdefault(key, value) != value:
                raise ValueError(f"Build argument {key} resolves differently across services.")
    return merged


def build_arg_flags(args: Mapping[str, str]) -> list[str]:
    flags: list[str] = []
    for key in sorted(args):
        flags += ["--build-arg", f"{key}={args[key]}"]
    return flags


def default_http() -> httpx.Client:
    return httpx.Client(follow_redirects=False)
