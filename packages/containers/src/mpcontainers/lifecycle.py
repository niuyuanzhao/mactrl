"""Container runtime setup, image policy, drain-safe replacement and maintenance commands."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import Any, Literal

import httpx
from pydantic import BaseModel, ConfigDict

from mpcore.credentials import CredentialBroker
from mpcore.fs import write_file_locked
from mpcore.process import ProcessResult, run_argv

from . import prune
from .buildpolicy import BuildRecord, BuildRecordStore, decide_build
from .catalog import default_assets_dir
from .compose import ComposeRunner, OrbStackAdapter, _compose_argv, _host_name, _succeeded as _ok
from .datadirs import (MigrationPlan, apply_legacy_migration, data_root_bind_sources, plan_legacy_migration,
                       prepare_data_dirs)
from .fingerprint import BuildFingerprintPlanner, BuildFingerprintResult
from .projection import project_file, project_secret
from .resolvers import (BaseImageResolver, BuildAnchorResolver, EvidenceCache, build_arg_flags, default_http,
                        merge_build_args)
from .runtime import (DockerConfigChooser, base_path, docker_environment, link_orbstack_cli, orbstack_installed,
                      orbstack_vm_owner, sync_docker_config, write_completions)
from .settings import ResolvedContainers, ResolvedImage
from .specs import StackSpec

StepStatus = Literal["ok", "changed", "skipped", "planned", "warning", "failed"]
_FINGERPRINT_IGNORE = frozenset({".git", "__pycache__", ".pytest_cache", ".venv", "node_modules"})
_GATEWAY_SETTINGS_SEEDS: dict[str, bytes] = {
    "routes.yaml": b"routes:\n  default:\n    - upstream: claude/claude-sonnet-4-5\n      provider: anthropic\n",
    "claude-baseline.json": b"{}\n",
    "claude-code-features.json": b"{}\n",
    "agy-features.json": b"{}\n",
    "agy-safety-policy.json": b"{}\n",
    "codex-features.json": b"{}\n",
    "model-context.json": b"{}\n",
    "model-context-overrides.json": b"{}\n",
    "compaction.json": b"{}\n",
    "decision-policy.json": b"{}\n",
    "subagent-policy.json": b"{}\n",
    "pricing-aliases.json": b"{}\n",
    "trusted-remote.json": b"{}\n",
}
_TIMEOUTS = {"probe": 30.0, "config": 120.0, "build": 3600.0, "pull": 1800.0, "up": 900.0, "down": 600.0,
             "hook": 3600.0, "hook_status": 120.0, "recover": 600.0, "logs": 120.0}
_OUTPUT_LIMIT = 4 * 1_048_576


class ContainersError(RuntimeError):
    """A container operation failed; the message states the failing step and its cause."""


class StepResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    name: str
    status: StepStatus
    detail: str = ""


def _http_status(url: str, timeout: float) -> int:
    try:
        return httpx.get(url, timeout=timeout, follow_redirects=False).status_code
    except httpx.HTTPError:
        return 0


@dataclass
class Ports:
    """Injectable effects: process execution, HTTP, clock, host identity, credentials and logging."""

    run: Callable[..., ProcessResult] = run_argv
    http_status: Callable[[str, float], int] = _http_status
    http_client: Callable[[], httpx.Client] = default_http
    clock: Callable[[], float] = time.time
    sleep: Callable[[float], None] = time.sleep
    host: Callable[[], str] = _host_name
    broker: CredentialBroker = field(default_factory=CredentialBroker)
    environ: Mapping[str, str] = field(default_factory=lambda: dict(os.environ))
    log: Callable[[str], None] = lambda message: None
    owner_probe: Callable[[], str | None] | None = None


INPUTS_LABEL = "org.macos-platform.inputs"


def inputs_digest(directory: Path, names: Iterable[str]) -> str:
    """SHA-256 over the bytes of the named files in order; recorded as an image label at build time."""
    digest = hashlib.sha256()
    for name in names:
        digest.update((directory / name).read_bytes())
    return digest.hexdigest()


def _tail(data: bytes, limit: int = 1500) -> str:
    text = data.decode("utf-8", "replace").strip()
    return text[-limit:]


def _hook_unchanged(stdout: bytes) -> bool:
    """Return True when a deploy hook explicitly reported a no-op unchanged outcome."""
    saw_unchanged = False
    for raw_line in stdout.decode("utf-8", "replace").splitlines():
        line = raw_line.strip()
        if not line.startswith("{"):
            continue
        try:
            payload = json.loads(line)
        except ValueError:
            continue
        if not isinstance(payload, dict):
            continue
        if payload.get("event") == "deployment_result":
            return payload.get("phase") == "unchanged"
        if payload.get("event") == "deployment_unchanged":
            saw_unchanged = True
    return saw_unchanged


class ContainerManager:
    """One run of container management for a resolved profile; use as a context manager."""

    def __init__(
        self,
        resolved: ResolvedContainers,
        ports: Ports | None = None,
        *,
        dry_run: bool = False,
        offline: bool | None = None,
    ) -> None:
        self.resolved = resolved
        self.settings = resolved.settings
        self.ports = ports or Ports()
        self.dry_run = dry_run
        self.offline = (self.ports.environ.get("MACTRL_OFFLINE") == "1") if offline is None else offline
        self.steps: list[StepResult] = []
        self._path = base_path(resolved.home, self.settings.orbstack_app, self.ports.environ.get("PATH", ""))
        self._chooser = DockerConfigChooser(resolved.home, path=self._path, runner=self.ports.run)
        self._models: dict[str, dict[str, Any]] = {}
        self._daemon_ready = False
        self._records = BuildRecordStore(resolved.build_record_dir)
        self._http: httpx.Client | None = None
        self._evidence = EvidenceCache(resolved.cache_dir / "build-evidence.json", clock=self.ports.clock)

    # ----- plumbing -------------------------------------------------------------------------------

    def __enter__(self) -> ContainerManager:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def close(self) -> None:
        self._chooser.close()
        if self._http is not None:
            self._http.close()
            self._http = None

    def _step(self, name: str, status: StepStatus, detail: str = "") -> StepResult:
        step = StepResult(name=name, status=status, detail=detail)
        self.steps.append(step)
        self.ports.log(f"[{status}] {name}{': ' + detail if detail else ''}")
        return step

    @property
    def context(self) -> str:
        return self.settings.docker_context

    def _discover_source_dir(self) -> str | None:
        def _is_monorepo(path: Path) -> bool:
            return (
                path.is_dir()
                and (path / "packages" / "core" / "pyproject.toml").is_file()
                and (path / "packages" / "gateway" / "Dockerfile").is_file()
            )

        # 1. Cached monorepo checkouts under `<cache_dir>/plugins/*` and `<cache_dir>/source/*`
        #    (`self.resolved.cache_dir` is `<cache_root>/containers`, so check both parent and self).
        search_roots: list[Path] = []
        for base in (self.resolved.cache_dir.parent, self.resolved.cache_dir):
            for sub in ("plugins", "source"):
                root = base / sub
                if root not in search_roots:
                    search_roots.append(root)
        for root in search_roots:
            if not root.is_dir():
                continue
            try:
                for entry in sorted(root.iterdir(), key=lambda p: p.name, reverse=True):
                    if _is_monorepo(entry):
                        return str(entry.resolve())
            except OSError:
                continue

        # 2. Checked-out dev monorepo root (`platform/packages/containers/src/mpcontainers/lifecycle.py` -> parents[4]).
        try:
            candidate = Path(__file__).resolve().parents[4]
            if _is_monorepo(candidate):
                return str(candidate)
        except (IndexError, OSError):
            pass
        return None

    def _env(self, stack: StackSpec | None = None, *, client: bool = True) -> dict[str, str]:
        data_root_str = str(self.resolved.data_root)
        extra: dict[str, str] = {
            "PLATFORM_DATA_ROOT": data_root_str,
            "DOCKER_DATA_ROOT": data_root_str,
            "HOST_TZ": self.resolved.host_tz,
        }
        merged_source = {**self.ports.environ, **(stack.env if stack is not None else self.settings.env)}
        source_dir = merged_source.get("MACTRL_SOURCE_DIR", "").strip() or (self._discover_source_dir() or "")
        if source_dir:
            extra.setdefault("MACTRL_SOURCE_DIR", source_dir)
        extra.update(stack.env if stack is not None else self.settings.env)
        return docker_environment(home=self.resolved.home, path=self._path,
                                  client=self._chooser.select() if client else None,
                                  inherited=self.ports.environ, extra=extra)

    def _runner(self, stack: StackSpec | None, timeout: float, *, cwd: Path | None = None,
                client: bool = True) -> Callable[[Sequence[str]], ProcessResult]:
        return partial(self.ports.run, env=self._env(stack, client=client), timeout=timeout,
                       cwd=cwd, max_output_bytes=_OUTPUT_LIMIT)

    def _docker(self, argv: Sequence[str], timeout: float) -> ProcessResult:
        return self._runner(None, timeout)(list(argv))

    def _compose(self, stack: StackSpec, timeout: float) -> ComposeRunner:
        return ComposeRunner(self.resolved.lock_dir, runner=self._runner(stack, timeout,
                                                                         cwd=stack.compose_file.parent),
                             host=self.ports.host, clock=self.ports.clock, data_root=self.resolved.data_root)

    def _compose_run(self, stack: StackSpec, subcommand: Sequence[str], kind: str, *,
                     release_after_down: bool = False) -> ProcessResult:
        try:
            result = self._compose(stack, _TIMEOUTS[kind])._run(stack, list(subcommand),
                                                                release_lock_after_down=release_after_down)
        except OSError as exc:
            raise ContainersError(f"docker compose {subcommand[0]} for {stack.name} could not run "
                                  f"(errno {exc.errno}).") from None
        if not _ok(result):
            reason = "timed out" if result.timed_out else f"failed (exit {result.returncode})"
            raise ContainersError(f"docker compose {' '.join(subcommand)} for {stack.name} {reason}: "
                                  f"{_tail(result.stderr)}")
        return result

    def _select(self, names: Sequence[str]) -> list[StackSpec]:
        if not names:
            return list(self.resolved.enabled_stacks)
        selected = []
        for name in names:
            try:
                stack = self.resolved.stack(name)
            except KeyError:
                raise ContainersError(f"Unknown container stack: {name}.") from None
            if not stack.enabled:
                raise ContainersError(f"Container stack {name} is not enabled in the profile.")
            if not stack.compose_file.is_file():
                raise ContainersError(f"Compose file for {name} is missing: {stack.compose_file}.")
            selected.append(stack)
        return selected

    def model(self, stack: StackSpec) -> dict[str, Any]:
        """Resolved Compose model (docker compose config --format json), cached for this run."""
        if stack.name not in self._models:
            runner = self._runner(stack, _TIMEOUTS["config"], cwd=stack.compose_file.parent, client=False)
            result = runner(_compose_argv(stack, ["config", "--format", "json"]))
            if not _ok(result):
                raise ContainersError(f"Compose configuration for {stack.name} is invalid: {_tail(result.stderr)}")
            try:
                model = json.loads(result.stdout)
                if not isinstance(model, dict) or not isinstance(model.get("services"), dict):
                    raise ValueError
            except ValueError:
                raise ContainersError(f"Compose configuration for {stack.name} is not a JSON model.") from None
            self._models[stack.name] = model
        return self._models[stack.name]

    # ----- runtime setup --------------------------------------------------------------------------

    def _link_cli(self) -> tuple[list[str], str | None]:
        """Refresh the OrbStack CLI links; a missing OrbStack is reported, never raised (the cask is optional)."""
        app = self.settings.orbstack_app
        if not orbstack_installed(app):
            return [], f"OrbStack is not installed at {app}; CLI links skipped (install the orbstack cask)"
        try:
            return link_orbstack_cli(app, self.resolved.home), None
        except FileNotFoundError as exc:
            return [], f"{exc} CLI links skipped"

    def ensure_cli(self) -> StepResult:
        """Link the OrbStack CLI tools; the OrbStack cask itself is installed by the package phase."""
        if self.dry_run:
            present = orbstack_installed(self.settings.orbstack_app)
            return self._step("orbstack-cli", "planned" if present else "warning",
                              "would refresh CLI links" if present else "OrbStack is not installed")
        changed, problem = self._link_cli()
        if problem:
            return self._step("orbstack-cli", "warning", problem)
        return self._step("orbstack-cli", "changed" if changed else "ok", ", ".join(changed))

    def sync_config(self) -> StepResult:
        """Docker engine/client configuration, CLI links and optional zsh completions."""
        if self.dry_run:
            return self._step("docker-config", "planned", "would sync ~/.docker configuration")
        changed = sync_docker_config(self.resolved.home, self.settings.daemon_config, self.settings.cli_config_patch)
        _, problem = self._link_cli()
        failures: list[str] = [problem] if problem else []
        if self.settings.completions_dir:
            raw = self.settings.completions_dir
            target = self.resolved.home / raw[2:] if raw.startswith("~/") else Path(raw)
            written, failures = write_completions(target, self._runner(None, _TIMEOUTS["probe"], client=False))
            changed += written
        if failures:
            return self._step("docker-config", "warning", "; ".join(failures))
        return self._step("docker-config", "changed" if changed else "ok", ", ".join(changed))

    def project_secrets(self, name: str, *, allow_missing: bool = False) -> StepResult:
        """Publish a stack's declared secret projections into its data directories."""
        stack = self._select([name])[0]
        if not stack.secret_projections:
            raise ContainersError(f"Stack {name} declares no secret projections.")
        if self.dry_run:
            return self._step(f"secrets:{name}", "planned", f"{len(stack.secret_projections)} projection(s)")
        outcomes = []
        required_missing = False
        for projection in stack.secret_projections:
            outcome = project_secret(projection, self.resolved.data_root, broker=self.ports.broker,
                                     allow_missing=allow_missing or projection.allow_missing)
            label = projection.secret.name if projection.secret is not None else (
                projection.dotenv_key or projection.filename)
            outcomes.append(f"{label}={outcome}")
            if outcome == "missing" and not projection.allow_missing:
                required_missing = True
        status: StepStatus = "warning" if required_missing else (
            "changed" if any(o.endswith("=written") for o in outcomes) else "ok")
        return self._step(f"secrets:{name}", status, ", ".join(outcomes))

    def _project_path_for(self, stack: StackSpec) -> list[str]:
        return [p.target_rel for p in stack.file_projections]

    def _assets_dir(self) -> Path:
        candidate = self.resolved.compose_dir.parent
        if (candidate / "compose").is_dir() or (candidate / "images").is_dir():
            return candidate
        return default_assets_dir()

    def project_files(self, name: str, *, allow_missing: bool = False) -> StepResult:
        """Publish a stack's declared static file projections into ``{data_root}/...``."""
        from .projection import project_stack_files

        stack = self._select([name])[0]
        if not stack.file_projections:
            return self._step(f"files:{name}", "ok", "no file projections")
        assets_dir = self._assets_dir()
        results = project_stack_files(
            stack.file_projections,
            self.resolved.data_root,
            config_dir=self.resolved.config_dir,
            assets_dir=assets_dir,
            home=self.resolved.home,
            dry_run=self.dry_run,
            allow_missing=allow_missing,
        )
        outcomes = [f"{target_rel}={outcome}" for target_rel, outcome in results.items()]
        if self.dry_run:
            status: StepStatus = "planned" if any(o.endswith("=written") for o in outcomes) else "ok"
        elif any(o.endswith("=missing") for o in outcomes):
            status = "warning"
        elif any(o.endswith("=written") for o in outcomes):
            status = "changed"
        else:
            status = "ok"
        return self._step(f"files:{name}", status, ", ".join(outcomes))

    def _seed_bind_mounts(self, stack: StackSpec) -> StepResult | None:
        """Seed missing ``create_host_path: false`` bind mounts with minimal valid defaults (never overwrites)."""
        if stack.name != "gateway":
            return None
        env = self._env(stack, client=False)
        seeded: list[str] = []
        raw_settings_dir = env.get("GATEWAY_SETTINGS_DIR", "").strip()
        if raw_settings_dir:
            settings_dir = Path(raw_settings_dir).expanduser()
            override_files = {
                "pricing-aliases.json": env.get("GATEWAY_PRICING_ALIASES_FILE", "").strip(),
                "trusted-remote.json": env.get("GATEWAY_TRUSTED_REMOTE_FILE", "").strip(),
            }
            for filename, payload in _GATEWAY_SETTINGS_SEEDS.items():
                target = Path(override_files[filename]).expanduser() if override_files.get(filename) else (settings_dir / filename)
                if target.exists() or target.is_symlink():
                    continue
                seeded.append(str(target))
                if not self.dry_run:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    write_file_locked(target, payload, mode="atomic", file_mode=0o644)
        raw_cpa_logs = env.get("CPA_LOGS_DIR", "").strip()
        cpa_logs_dir = Path(raw_cpa_logs).expanduser() if raw_cpa_logs else (self.resolved.home / ".cli-proxy-api" / "logs")
        if not cpa_logs_dir.exists() and not cpa_logs_dir.is_symlink():
            seeded.append(str(cpa_logs_dir))
            if not self.dry_run:
                cpa_logs_dir.mkdir(parents=True, exist_ok=True)
        if not seeded:
            return None
        return self._step(
            f"seed-mounts:{stack.name}",
            "planned" if self.dry_run else "changed",
            ", ".join(seeded),
        )

    def sync_stacks(self, names: Sequence[str] = ()) -> StepResult:
        """Create the data root, the reservation directory, data-root bind dirs and projections for stacks."""
        selected = self._select(names)
        projected_files = {
            proj.target_rel
            for stack in selected
            for proj in stack.file_projections
        }
        relative: list[str] = []
        for stack in selected:
            for path in data_root_bind_sources(self.model(stack), self.resolved.data_root):
                if path in projected_files:
                    # Single-file projected bind source: ensure parent directory exists instead of creating a directory at the file path.
                    parent_rel = Path(path).parent.as_posix()
                    if parent_rel not in ("", ".") and parent_rel not in relative:
                        relative.append(parent_rel)
                    continue
                if path not in relative:
                    relative.append(path)
        created = prepare_data_dirs(self.resolved.data_root, relative, dry_run=self.dry_run)
        step = self._step("data-dirs", ("planned" if self.dry_run else "changed") if created else "ok",
                          ", ".join(created))
        for stack in selected:
            if stack.file_projections:
                self.project_files(stack.name, allow_missing=True)
            if stack.secret_projections:
                self.project_secrets(stack.name, allow_missing=True)
            self._seed_bind_mounts(stack)
        return step

    def sync(self, names: Sequence[str] = ()) -> list[StepResult]:
        """Runtime setup without starting containers: CLI links, configuration, data dirs, projections."""
        return [self.ensure_cli(), self.sync_config(), self.sync_stacks(names)]

    def _probe_daemon(self) -> bool:
        try:
            result = self._runner(None, _TIMEOUTS["probe"], client=False)(
                ["docker", "--context", self.context, "info", "--format", "{{.ServerVersion}}"])
        except OSError:
            return False
        return _ok(result) and bool(result.stdout.strip())

    def owner_probe(self) -> Callable[[], str | None]:
        """The injected VM owner probe, else the responsible-process check of the OrbStack VM manager."""
        if self.ports.owner_probe is not None:
            return self.ports.owner_probe
        return partial(orbstack_vm_owner, self.settings.orbstack_app,
                       runner=self._runner(None, _TIMEOUTS["probe"], client=False))

    def ensure_daemon(self) -> StepResult:
        """Start OrbStack GUI-first (CLI fallback after the GUI wait) and wait for the Docker daemon."""
        if self._daemon_ready or self._probe_daemon():
            self._daemon_ready = True
            return self._step("docker-daemon", "ok", "ready")
        app = self.settings.orbstack_app
        installed = orbstack_installed(app)
        if self.dry_run:
            return self._step("docker-daemon", "planned" if installed else "warning",
                              "would start OrbStack" if installed else f"OrbStack is not installed at {app}")
        if not installed:
            raise ContainersError(f"Docker daemon is not ready and OrbStack is not installed at {app}; "
                                  "install the orbstack cask.")
        adapter = OrbStackAdapter(
            runner=self._runner(None, 15.0, client=False), docker_context=self.context,
            deadline_seconds=self.settings.start_timeout_seconds,
            gui_wait_seconds=self.settings.gui_start_wait_seconds,
            allow_cli_fallback=self.settings.orbstack_cli_fallback, owner_probe=self.owner_probe(),
            app_path=app,
        )
        status = adapter.ensure_started()
        deadline = time.monotonic() + self.settings.ready_timeout_seconds
        while status.app_running and not status.docker_ready and time.monotonic() < deadline:
            self.ports.sleep(2.0)
            status.docker_ready = self._probe_daemon()
        if not (status.app_running and status.docker_ready):
            raise ContainersError(f"Docker daemon is not ready after starting OrbStack: {status.detail}")
        self._daemon_ready = True
        owner = f"; VM owner {status.vm_owner}" if status.vm_owner else ""
        foreign = bool(status.vm_owner) and "NOT-ORBSTACK-APP" in status.vm_owner
        return self._step("docker-daemon", "warning" if foreign else "changed", f"OrbStack started{owner}")

    # ----- image policy ---------------------------------------------------------------------------

    def _planner(self, stack: StackSpec | None) -> BuildFingerprintPlanner:
        if self._http is None:
            self._http = self.ports.http_client()
        docker = partial(self.ports.run, env=self._env(stack), max_output_bytes=_OUTPUT_LIMIT)
        plain = partial(self.ports.run, max_output_bytes=_OUTPUT_LIMIT)
        return BuildFingerprintPlanner(
            runner=self._runner(stack, _TIMEOUTS["config"], cwd=stack.compose_file.parent if stack else None,
                                client=False),
            resolvers={"base": BaseImageResolver(self._evidence, docker=docker, http=self._http,
                                                 sleep=self.ports.sleep)},
            ignore_dirs=_FINGERPRINT_IGNORE,
            anchor_resolver=BuildAnchorResolver(self._evidence, runner=plain, http=self._http,
                                                sleep=self.ports.sleep, goproxy=self.ports.environ.get("GOPROXY")),
        )

    def fingerprint(self, stack: StackSpec) -> BuildFingerprintResult:
        return self._planner(stack).compute(stack)

    def _images_present(self, ids: Iterable[str]) -> bool:
        return all(_ok(self._docker(["docker", "--context", self.context, "image", "inspect", "--format",
                                     "{{.Id}}", image], _TIMEOUTS["probe"])) for image in ids)

    def _build_flags(self, name: str, result: BuildFingerprintResult) -> list[str]:
        blocked = [label for label in result.unresolved if label.startswith("anchors:")]
        if result.status == "error" or blocked:
            raise ContainersError(f"Build arguments for {name} are unresolved; build blocked "
                                  f"({result.error or ', '.join(blocked)}).")
        try:
            return build_arg_flags(merge_build_args(result.build_args))
        except ValueError as exc:
            raise ContainersError(f"{name}: {exc}") from None

    def _record_build(self, stack: StackSpec, before: str | None) -> str:
        if before is None:
            return "no record (fingerprint unavailable)"
        after = self.fingerprint(stack)
        if after.digest != before:
            return "no record (inputs changed during build)"
        ids = []
        for ref in prune.compose_image_refs(stack.project_name or stack.name, self.model(stack), built_only=True):
            result = self._docker(["docker", "--context", self.context, "image", "inspect", "--format", "{{.Id}}",
                                   ref], _TIMEOUTS["probe"])
            image = result.stdout.decode("utf-8", "replace").strip()
            if not _ok(result) or not image:
                return f"no record (image {ref} not found)"
            ids.append(image)
        if not ids:
            return "no record (no built images)"
        self._records.write(stack.name, BuildRecord(fingerprint=before, image_ids=ids, built_at=self.ports.clock()))
        return "recorded"

    def build_if_needed(self, stack: StackSpec) -> StepResult:
        """Skip when the record is younger than the age limit, its images exist and inputs are unchanged."""
        computed: list[BuildFingerprintResult] = []

        def current() -> str | None:
            computed.append(self.fingerprint(stack))
            return computed[-1].digest

        decision = decide_build(self._records.read(stack.name), now=self.ports.clock(),
                                max_age_days=self.settings.build_max_age_days,
                                images_present=self._images_present, fingerprint=current)
        if not decision.build:
            return self._step(f"build:{stack.name}", "warning" if decision.fingerprint_unverified else "skipped",
                              decision.reason)
        result = computed[-1] if computed else self.fingerprint(stack)
        flags = self._build_flags(stack.name, result)
        if self.dry_run:
            return self._step(f"build:{stack.name}", "planned", decision.reason)
        self._compose_run(stack, ["build", "--pull", *flags], "build")
        return self._step(f"build:{stack.name}", "changed", f"{decision.reason}; {self._record_build(stack, result.digest)}")

    def force_build(self, stack: StackSpec) -> StepResult:
        """Explicit build: always rebuild, then record so the next routine update does not rebuild again."""
        result = self.fingerprint(stack)
        flags = self._build_flags(stack.name, result)
        if self.dry_run:
            return self._step(f"build:{stack.name}", "planned", "explicit build")
        self._compose_run(stack, ["build", *flags], "build")
        return self._step(f"build:{stack.name}", "changed", self._record_build(stack, result.digest))

    def pull_images(self, stack: StackSpec) -> StepResult:
        if self.offline:
            return self._step(f"pull:{stack.name}", "skipped", "offline mode")
        if self.dry_run:
            return self._step(f"pull:{stack.name}", "planned")
        self._compose_run(stack, ["pull", "--ignore-buildable"], "pull")
        return self._step(f"pull:{stack.name}", "ok")

    def prepare_images(self, stack: StackSpec) -> list[StepResult]:
        """Apply the stack policy: build if needed then pull, pull only, or nothing."""
        if stack.policy in ("build", "manual-build"):
            build_step = self.build_if_needed(stack)
            if self.offline:
                return [build_step, self._step(f"pull:{stack.name}", "skipped", "offline mode")]
            if build_step.status == "warning":
                return [build_step, self._step(f"pull:{stack.name}", "skipped", "offline fingerprint unverified")]
            return [build_step, self.pull_images(stack)]
        if stack.policy == "pull":
            return [self.pull_images(stack)]
        return [self._step(f"images:{stack.name}", "skipped", "policy none")]

    def image_fingerprint(self, image: ResolvedImage) -> BuildFingerprintResult:
        return self._planner(None).compute_build(image.name, image.context, image.dockerfile)

    def build_image_if_needed(self, image: ResolvedImage, *, force: bool = False) -> StepResult:
        """Standalone image under the same policy: skip when current, rebuild after 14 days or on change."""
        key = f"image-{image.name}"
        computed: list[BuildFingerprintResult] = []

        def current() -> str | None:
            computed.append(self.image_fingerprint(image))
            return computed[-1].digest

        if not force:
            decision = decide_build(self._records.read(key), now=self.ports.clock(),
                                    max_age_days=self.settings.build_max_age_days,
                                    images_present=self._images_present, fingerprint=current)
            if not decision.build:
                return self._step(f"image:{image.name}", "warning" if decision.fingerprint_unverified else "skipped",
                                  decision.reason)
            reason = decision.reason
        else:
            reason = "explicit build"
        result = computed[-1] if computed else self.image_fingerprint(image)
        flags = self._build_flags(image.name, result)
        if self.dry_run:
            return self._step(f"image:{image.name}", "planned", reason)
        if image.build_command:
            argv = list(image.build_command)
        else:
            labels = [f"{self.settings.owner_labels[0]}={image.owner}"] if self.settings.owner_labels else []
            if image.input_files:
                labels.append(f"{INPUTS_LABEL}={inputs_digest(image.context, image.input_files)}")
            argv = ["docker", "--context", self.context, "build", "--pull", "--tag", image.tag,
                    *[item for label in labels for item in ("--label", label)], *flags,
                    "--file", str(image.context / image.dockerfile), str(image.context)]
        built = self._docker(argv, _TIMEOUTS["build"])
        if not _ok(built):
            raise ContainersError(f"Image build for {image.name} failed: {_tail(built.stderr)}")
        inspected = self._docker(["docker", "--context", self.context, "image", "inspect", "--format", "{{.Id}}",
                                  image.tag], _TIMEOUTS["probe"])
        image_id = inspected.stdout.decode("utf-8", "replace").strip()
        after = self.image_fingerprint(image).digest if result.digest else None
        if _ok(inspected) and image_id and result.digest and after == result.digest:
            self._records.write(key, BuildRecord(fingerprint=result.digest, image_ids=[image_id],
                                                 built_at=self.ports.clock()))
            note = "recorded"
        else:
            note = "no record"
        return self._step(f"image:{image.name}", "changed", f"{reason}; {note}")

    def _image(self, name: str) -> ResolvedImage | None:
        return next((image for image in self.resolved.images if image.name == name), None)

    # ----- replacement and deploy hook ------------------------------------------------------------

    def _deploy_state_dir(self, stack: StackSpec) -> Path:
        return self.resolved.deploy_state_root / stack.name

    def run_hook(self, stack: StackSpec, action: str, *options: str) -> ProcessResult:
        """Invoke the stack's release controller.

        argv: <hook> <action> --state-dir <data root>/.deploy/<stack> --docker-context <ctx> [options]
        -- <compose selection args>; the controller appends its own compose subcommands.
        """
        if not stack.deploy_hook:
            raise ContainersError(f"Stack {stack.name} has no deploy hook.")
        selection = _compose_argv(stack, [])[4:]  # Drop "docker --context <ctx> compose".
        argv = [*stack.deploy_hook, action, "--state-dir", str(self._deploy_state_dir(stack)),
                "--docker-context", self.context, *options, "--", *selection]
        kind = "hook_status" if action == "status" else ("recover" if action == "recover" else "hook")
        env = {**self._env(stack), "DOCKER_CONTEXT": self.context}
        try:
            result = self.ports.run(argv, env=env, timeout=_TIMEOUTS[kind], cwd=stack.compose_file.parent,
                                    max_output_bytes=_OUTPUT_LIMIT)
        except OSError as exc:
            raise ContainersError(f"Deploy hook {action} for {stack.name} could not run (errno {exc.errno}).") from None
        if not _ok(result):
            reason = "timed out" if result.timed_out else f"exit {result.returncode}"
            raise ContainersError(f"Deploy hook {action} for {stack.name} failed ({reason}): "
                                  f"{_tail(result.stdout + b' ' + result.stderr)}")
        return result

    def reserve(self, stack: StackSpec) -> None:
        self._compose(stack, _TIMEOUTS["probe"]).acquire(stack)

    def replace(self, stack: StackSpec) -> StepResult:
        """Start or update a stack; stacks with a deploy controller are replaced only through it."""
        if stack.requires_deploy_hook and not stack.deploy_hook:
            raise ContainersError(f"Stack {stack.name} requires a drain-safe deploy hook; refusing a plain "
                                  "compose up that would cut in-flight requests.")
        if self.dry_run:
            return self._step(f"replace:{stack.name}", "planned", "deploy hook" if stack.deploy_hook else "up -d")
        if stack.file_projections:
            self.project_files(stack.name, allow_missing=True)
        if stack.secret_projections:
            self.project_secrets(stack.name, allow_missing=True)
        self._seed_bind_mounts(stack)
        if stack.deploy_hook:
            self.reserve(stack)
            result = self.run_hook(stack, "drain-update")
            status: StepStatus = "ok" if _hook_unchanged(result.stdout) else "changed"
            return self._step(f"replace:{stack.name}", status, _tail(result.stdout, 400))
        self._compose_run(stack, ["up", "-d"], "up")
        return self._step(f"replace:{stack.name}", "changed", "up -d")

    def is_running(self, stack: StackSpec) -> bool:
        result = self._runner(stack, _TIMEOUTS["probe"], cwd=stack.compose_file.parent)(
            _compose_argv(stack, ["ps", "--services", "--filter", "status=running"]))
        if not _ok(result):
            raise ContainersError(f"Could not observe running services of {stack.name}: {_tail(result.stderr)}")
        return bool(result.stdout.strip())

    def is_deployed(self, stack: StackSpec) -> bool:
        try:
            return bool(prune.project_containers(self._docker, self.context, stack.project_name or stack.name))
        except RuntimeError as exc:
            raise ContainersError(str(exc)) from None

    # ----- commands -------------------------------------------------------------------------------

    def list_stacks(self) -> list[dict[str, object]]:
        """Catalog rows with the resolved policy, enablement and compose file state; no Docker calls."""
        return [{"name": stack.name, "policy": stack.policy, "enabled": bool(stack.enabled),
                 "status": "ok" if stack.compose_file.is_file() else "missing-compose",
                 "compose_file": str(stack.compose_file), "description": stack.description}
                for stack in self.resolved.stacks]

    def doctor(self) -> dict[str, object]:
        """Read-only report of the CLI, daemon, Compose, data root and OrbStack state."""
        def output(argv: Sequence[str]) -> str | None:
            try:
                result = self._runner(None, _TIMEOUTS["probe"], client=False)(list(argv))
            except OSError:
                return None
            return result.stdout.decode("utf-8", "replace").strip() if _ok(result) else None

        docker = shutil.which("docker", path=self._path)
        orbctl = shutil.which("orbctl", path=self._path)
        return {
            "docker_cli": docker, "docker_version": output(["docker", "--version"]) if docker else None,
            "daemon_ready": bool(docker) and self._probe_daemon(), "docker_context": self.context,
            "compose_version": output(["docker", "compose", "version"]) if docker else None,
            "data_root": str(self.resolved.data_root), "data_root_exists": self.resolved.data_root.is_dir(),
            "orbstack_version": next(iter((output(["orbctl", "version"]) or "").splitlines()), None) if orbctl else None,
            "orbstack_status": output(["orbctl", "status"]) if orbctl else "not installed",
            "orbstack_vm_owner": self.owner_probe()() if orbctl else None,
            "host_tz": self.resolved.host_tz,
        }

    def build(self, names: Sequence[str] = ()) -> list[StepResult]:
        """Explicit build of named stacks or standalone images (all enabled stacks and images when none named)."""
        images = [self._image(name) for name in names if self._image(name) is not None]
        stack_names = [name for name in names if self._image(name) is None]
        stacks = self._select(stack_names) if stack_names or not names else []
        if not names:
            images = list(self.resolved.enabled_images)
        self.ensure_daemon()
        steps = [self.force_build(stack) for stack in stacks]
        return steps + [self.build_image_if_needed(image, force=True) for image in images if image is not None]

    def pull(self, names: Sequence[str] = ()) -> list[StepResult]:
        self.ensure_daemon()
        return [self.pull_images(stack) for stack in self._select(names)]

    def up(self, names: Sequence[str] = ()) -> list[StepResult]:
        """Prepare images per policy and start or replace the named stacks (all enabled when none named)."""
        stacks = self._select(names)
        if len(names) > 1 and any(stack.policy == "manual-build" for stack in stacks):
            raise ContainersError("Manually maintained stacks must be started on their own.")
        self.ensure_daemon()
        steps = []
        for stack in stacks:
            if stack.policy == "manual-build" and len(names) != 1:
                steps.append(self._step(f"up:{stack.name}", "skipped", "manually maintained stack"))
                continue
            if not self.dry_run:
                self.reserve(stack)
            steps += self.prepare_images(stack)
            steps.append(self.replace(stack))
        return steps

    def down(self, names: Sequence[str] = ()) -> list[StepResult]:
        """Stop stacks; the host reservation is released only after the project is verified empty."""
        self.ensure_daemon()
        steps = []
        for stack in self._select(names):
            if self.dry_run:
                steps.append(self._step(f"down:{stack.name}", "planned"))
                continue
            self._compose_run(stack, ["down"], "down", release_after_down=True)
            steps.append(self._step(f"down:{stack.name}", "changed"))
        return steps

    def uninstall(self) -> list[StepResult]:
        """Stop every managed platform stack cleanly when disabling ``mactrl-docker``."""
        if not self._daemon_ready and not self._probe_daemon():
            return [self._step("uninstall", "skipped", "docker daemon is not running")]
        self._daemon_ready = True
        prefix = self.settings.project_prefix
        steps: list[StepResult] = []
        handled_projects: set[str] = set()
        for stack in self.resolved.stacks:
            if not stack.compose_file.is_file():
                continue
            project = stack.project_name or stack.name
            if not self.is_deployed(stack):
                continue
            handled_projects.add(project)
            if self.dry_run:
                steps.append(self._step(f"down:{stack.name}", "planned"))
                continue
            self._compose_run(stack, ["down"], "down", release_after_down=True)
            steps.append(self._step(f"down:{stack.name}", "changed"))
        try:
            projects = prune.compose_projects(self._docker, self.context)
        except RuntimeError as exc:
            raise ContainersError(str(exc)) from None
        remaining = sorted(p for p in projects if p.startswith(prefix) and p not in handled_projects)
        if remaining:
            if self.dry_run:
                steps.append(self._step("uninstall:projects", "planned", ", ".join(remaining)))
            else:
                try:
                    removed = prune.down_projects(self._docker, self.context, remaining, remove_volumes=False)
                except RuntimeError as exc:
                    raise ContainersError(str(exc)) from None
                for project in removed:
                    ComposeRunner(self.resolved.lock_dir).release_deployment(self.context, project)
                steps.append(self._step("uninstall:projects", "changed" if removed else "ok", ", ".join(removed)))
        if not steps:
            steps.append(self._step("uninstall", "ok", "no managed stacks running"))
        return steps

    def logs_command(self, name: str, *, follow: bool = True, tail: int | None = None) -> tuple[list[str], dict[str, str], Path]:
        """argv, environment and working directory for an interactive `compose logs` the CLI executes."""
        stack = self._select([name])[0]
        subcommand = ["logs", *(["--follow"] if follow else []), *(["--tail", str(tail)] if tail else [])]
        return _compose_argv(stack, subcommand), self._env(stack, client=False), stack.compose_file.parent

    def ps(self) -> str:
        self.ensure_daemon()
        result = self._docker(["docker", "--context", self.context, "ps"], _TIMEOUTS["probe"])
        if not _ok(result):
            raise ContainersError(f"docker ps failed: {_tail(result.stderr)}")
        return result.stdout.decode("utf-8", "replace")

    def locks(self) -> list[dict[str, object]]:
        return ComposeRunner(self.resolved.lock_dir).reservations()

    def unlock(self, names: Sequence[str]) -> list[StepResult]:
        if not names:
            raise ContainersError("unlock needs at least one stack name.")
        steps = []
        for name in names:
            try:
                stack = self.resolved.stack(name)
            except KeyError:
                raise ContainersError(f"Unknown container stack: {name}.") from None
            released = ComposeRunner(self.resolved.lock_dir).release(stack)
            steps.append(self._step(f"unlock:{name}", "changed" if released else "ok",
                                    "released" if released else "no reservation"))
        return steps

    def _hook_stack(self, name: str) -> StackSpec:
        stack = self._select([name])[0]
        if not stack.deploy_hook:
            raise ContainersError(f"Stack {name} has no deploy controller.")
        return stack

    def deploy_control(self, action: Literal["status", "continue", "cancel", "rollback"], name: str) -> StepResult:
        """Inspect, resume or cancel the stack's drain-safe deployment transaction."""
        stack = self._hook_stack(name)
        self.ensure_daemon()
        if self.dry_run and action != "status":
            return self._step(f"deploy-{action}:{name}", "planned")
        result = self.run_hook(stack, action)
        return self._step(f"deploy-{action}:{name}", "ok", _tail(result.stdout, 2000))

    def bootstrap(self, name: str, incumbent: str | None = None, *, fresh: bool = False) -> StepResult:
        """First, explicitly authorized deployment of a drain-controlled stack (from ``incumbent`` or ``--fresh``)."""
        stack = self._hook_stack(name)
        if not stack.requires_deploy_hook:
            raise ContainersError(f"bootstrap applies only to drain-controlled stacks, not {name}.")
        if fresh and incumbent:
            raise ContainersError("bootstrap accepts either --incumbent or --fresh, not both.")
        if not fresh and (not incumbent or not incumbent.replace("-", "").replace("_", "").replace(".", "").isalnum()):
            raise ContainersError("bootstrap needs the name of the container that currently publishes the port.")
        self.ensure_daemon()
        if self.dry_run:
            return self._step(f"bootstrap:{name}", "planned")
        self.reserve(stack)
        if stack.file_projections:
            self.project_files(stack.name, allow_missing=True)
        if stack.secret_projections:
            self.project_secrets(stack.name, allow_missing=True)
        self._seed_bind_mounts(stack)
        hook_opts = ("--fresh",) if fresh else ("--incumbent", str(incumbent))
        result = self.run_hook(stack, "bootstrap", *hook_opts)
        return self._step(f"bootstrap:{name}", "changed", _tail(result.stdout, 400))

    def frontdoor_stack(self) -> StackSpec | None:
        for stack in self.resolved.enabled_stacks:
            if self.resolved.frontdoor_service(stack.name) and stack.deploy_hook:
                return stack
        return None

    def frontdoor_recover(self, *, release_orphan: bool = False) -> StepResult:
        """Bind a holding frontdoor to the verified worker without recreating it."""
        stack = self.frontdoor_stack()
        if stack is None:
            raise ContainersError("No enabled frontdoor stack with a deploy controller.")
        self.ensure_daemon()
        if self.dry_run:
            return self._step("frontdoor-recover", "planned")
        self.reserve(stack)
        options = ("--start", "--release-orphan") if release_orphan else ("--start",)
        result = self.run_hook(stack, "recover", *options)
        return self._step("frontdoor-recover", "ok", _tail(result.stdout, 400))

    def up_service(self, name: str, service: str) -> StepResult:
        """Refresh one service from local images without touching dependencies; never for drain-controlled stacks."""
        stack = self._select([name])[0]
        if stack.deploy_hook or stack.requires_deploy_hook:
            raise ContainersError(f"Single-service refresh would bypass the deploy controller of {name}.")
        if service not in self.model(stack)["services"]:
            raise ContainersError(f"Stack {name} has no service {service}.")
        self.ensure_daemon()
        if self.dry_run:
            return self._step(f"up-service:{name}:{service}", "planned")
        self.reserve(stack)
        if stack.file_projections:
            self.project_files(name, allow_missing=False)
        if stack.secret_projections:
            self.project_secrets(name, allow_missing=False)
        self._compose_run(stack, ["up", "-d", "--no-deps", "--no-build", "--pull", "never", service], "up")
        return self._step(f"up-service:{name}:{service}", "changed")

    def frontdoor_status(self, stack: StackSpec) -> str:
        """Frontdoor control status for diagnostics, found by Compose labels rather than container name."""
        service = self.resolved.frontdoor_service(stack.name)
        found = self._docker(["docker", "--context", self.context, "ps", "--quiet", "--filter",
                              f"label={prune.PROJECT_LABEL}={stack.project_name}", "--filter",
                              f"label=com.docker.compose.service={service}"], _TIMEOUTS["probe"])
        ids = found.stdout.decode("utf-8", "replace").split() if _ok(found) else []
        if not ids:
            return "frontdoor container not found"
        status = self._docker(["docker", "--context", self.context, "exec", ids[0], "/frontdoor", "ctl", "status"],
                              _TIMEOUTS["probe"])
        return _tail(status.stdout + status.stderr, 400)

    def verify_health(self) -> list[StepResult]:
        """Request each deployed stack's client health URL from the host side; anything but 200 fails."""
        steps = []
        for stack in self.resolved.enabled_stacks:
            if not stack.health_url:
                continue
            if not self._daemon_ready or not self.is_deployed(stack):
                steps.append(self._step(f"health:{stack.name}", "skipped", "not deployed"))
                continue
            code = self.ports.http_status(stack.health_url, 15.0)
            if code != 200:
                diagnostic = self.frontdoor_status(stack) if self.resolved.frontdoor_service(stack.name) else ""
                raise ContainersError(f"{stack.health_url} answered HTTP {code or '000'} although {stack.name} "
                                      f"is running; frontdoor status: {diagnostic}")
            steps.append(self._step(f"health:{stack.name}", "ok", stack.health_url))
        return steps

    def image_keep_policy(self) -> prune.ImageKeepPolicy:
        """Label rules protecting undeclared images: current owners, unmigrated legacy owners, rollback images."""
        legacy = self.settings.legacy
        return prune.ImageKeepPolicy(
            owner_labels=tuple(self.settings.owner_labels), legacy_owner_labels=tuple(legacy.owner_labels),
            migrated_owners=frozenset(legacy.migrated_owners), legacy_project_prefix=legacy.project_prefix,
            keep_legacy_project_images=legacy.keep_project_images)

    def cleanup(self, mode: Literal["light", "deep"] = "deep") -> list[StepResult]:
        """Remove undeclared platform projects, orphan images and unused resources."""
        if not self._daemon_ready and not self._probe_daemon():
            raise ContainersError("Docker daemon is not running.")
        self._daemon_ready = True
        steps = []
        declared = {stack.project_name for stack in self.resolved.enabled_stacks}
        try:
            stray = {p for p in prune.compose_projects(self._docker, self.context)
                     if p.startswith(self.settings.project_prefix) and p not in declared}
        except RuntimeError as exc:
            raise ContainersError(str(exc)) from None
        if self.dry_run:
            steps.append(self._step("cleanup:projects", "planned" if stray else "ok", ", ".join(sorted(stray))))
            steps.append(self._step(f"cleanup:{mode}", "planned"))
            return steps
        try:
            removed = prune.down_projects(self._docker, self.context, stray, remove_volumes=True)
        except RuntimeError as exc:
            raise ContainersError(str(exc)) from None
        for project in removed:
            ComposeRunner(self.resolved.lock_dir).release_deployment(self.context, project)
        steps.append(self._step("cleanup:projects", "changed" if removed else "ok", ", ".join(removed)))
        try:
            whitelist = [ref for stack in self.resolved.enabled_stacks
                         for ref in prune.compose_image_refs(stack.project_name or stack.name, self.model(stack))]
            whitelist += [image.tag for image in self.resolved.enabled_images]
            whitelist += list(self.settings.keep_images)
        except (ContainersError, ValueError) as exc:
            steps.append(self._step("cleanup:images", "warning", f"skipped image pruning: {exc}"))
            whitelist = []
        if whitelist:
            try:
                deleted, kept, failures = prune.prune_orphan_images(self._docker, self.context, whitelist,
                                                                   self.image_keep_policy())
            except RuntimeError as exc:
                raise ContainersError(str(exc)) from None
            detail = "; ".join(filter(None, [f"removed {', '.join(deleted)}" if deleted else "",
                                             f"kept {', '.join(kept)}" if kept else "", "; ".join(failures)]))
            steps.append(self._step("cleanup:images", "warning" if failures else ("changed" if deleted else "ok"),
                                    detail))
        elif not any(step.name == "cleanup:images" for step in steps):
            steps.append(self._step("cleanup:images", "warning", "no declared images; skipped image pruning"))
        failed = prune.prune_unused(self._docker, self.context, mode)
        steps.append(self._step(f"cleanup:{mode}", "warning" if failed else "ok", "; ".join(failed)))
        return steps

    def upgrade(self, names: Sequence[str] = ()) -> list[StepResult]:
        """Routine update: setup, daemon, frontdoor recovery, policy images, replace running stacks, prune, health."""
        selected = self._select(names)
        steps = self.sync(names)
        steps.append(self.ensure_daemon())
        if not self._daemon_ready:
            steps.append(self._step("stacks", "planned", "remaining steps need a running Docker daemon"))
            return steps
        front = self.frontdoor_stack()
        if front is not None and (not names or front in selected):
            if self.is_deployed(front):
                steps.append(self.frontdoor_recover())
            else:
                steps.append(self._step("frontdoor-recover", "skipped", f"{front.name} not deployed; run bootstrap"))
        running = []
        for stack in selected:
            if stack.policy == "manual-build":
                steps.append(self._step(f"images:{stack.name}", "skipped", "manually maintained stack"))
                continue
            steps += self.prepare_images(stack)
            if self.is_running(stack):
                running.append(stack)
        if not names:
            for image in self.resolved.enabled_images:
                steps.append(self.build_image_if_needed(image))
        if not running:
            steps.append(self._step("replace", "skipped", "no running stacks"))
        for stack in running:
            if not self.dry_run:
                self.reserve(stack)
            steps.append(self.replace(stack))
        if not names:
            steps += self.cleanup("light")
        steps += self.verify_health()
        return steps

    # ----- cutover only ---------------------------------------------------------------------------

    def _legacy_projects(self) -> set[str]:
        prefix = self.settings.legacy.project_prefix
        if not prefix:
            raise ContainersError("The profile declares no legacy project prefix.")
        try:
            return {p for p in prune.compose_projects(self._docker, self.context) if p.startswith(prefix)}
        except RuntimeError as exc:
            raise ContainersError(str(exc)) from None

    def shutdown_legacy_projects(self) -> StepResult:
        """Cutover only: stop every legacy-prefixed Compose project so new stacks can bind their ports."""
        self.ensure_daemon()
        projects = self._legacy_projects()
        if self.dry_run:
            return self._step("legacy-shutdown", "planned" if projects else "ok", ", ".join(sorted(projects)))
        try:
            removed = prune.down_projects(self._docker, self.context, projects, remove_volumes=False)
        except RuntimeError as exc:
            raise ContainersError(str(exc)) from None
        return self._step("legacy-shutdown", "changed" if removed else "ok", ", ".join(removed))

    def _legacy_root(self) -> Path:
        if self.resolved.legacy_root is not None:
            return self.resolved.legacy_root
        root = self.settings.legacy.data_root
        if not root:
            raise ContainersError("The profile declares no legacy data root.")
        return self.resolved.home / root[2:] if root.startswith("~/") else Path(root)

    def migration_plan(self, *, clone: bool = False) -> MigrationPlan:
        """Cutover only: classify each declared legacy move (or APFS CoW clone) using metadata."""
        return plan_legacy_migration(
            self._legacy_root(), self.resolved.data_root, self.settings.legacy.moves, clone=clone,
        )

    def migrate_legacy_data(self, *, clone: bool = False) -> MigrationPlan:
        """Cutover only: move or APFS-clone legacy data directories after confirming no legacy container is running."""
        def ensure_stopped() -> None:
            running = [p for p in self._legacy_projects()
                       if prune.project_containers(self._docker, self.context, p, running_only=True)]
            if running:
                raise ContainersError(f"Legacy projects are still running: {', '.join(sorted(running))}.")

        if self.dry_run:
            plan = self.migration_plan(clone=clone)
            self._step("legacy-migration", "planned" if plan.pending else "ok",
                       ", ".join(f"{s.source} -> {s.target}" for s in plan.pending))
            return plan
        plan = apply_legacy_migration(
            self._legacy_root(), self.resolved.data_root, self.settings.legacy.moves,
            ensure_stopped=ensure_stopped, clock=self.ports.clock, clone=clone,
        )
        noun = "clone(s)" if clone else "move(s)"
        self._step("legacy-migration", "ok", f"{len(plan.steps)} declared {noun} settled")
        return plan
