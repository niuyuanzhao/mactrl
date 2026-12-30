"""Opt-in control-panel bundle: UCP models/perf, policy cards, Claude settings/MCP, hosts, VPN and Colab."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping, Sequence
import concurrent.futures
from dataclasses import dataclass, field
from functools import partial
import importlib
from pathlib import Path
import pkgutil
from typing import Any

from mpcore.credentials import CredentialBroker
from mpworkspace.background import BackgroundJob
from mpworkspace.bundles import BundleContext
from mpworkspace.config import WorkspaceConfig
from mpworkspace.control_panel.alerts import AlertCenter, AlertSink
from mpworkspace.control_panel.alert_probes import AlertProbes, ServiceAlerts
from mpworkspace.control_panel.apps import AppsHandler
from mpworkspace.control_panel.claude import ClaudePanel
from mpworkspace.control_panel.colab import ColabService, open_ccu_store
from mpworkspace.control_panel.common import MSG, PanelReply, bad_request, make_handler
from mpworkspace.control_panel.gateway import UcpPanel
from mpworkspace.control_panel.gcp_credits import DEFAULT_RELAY_DIRNAME, GcpCreditReconciler
from mpworkspace.control_panel.hosts import HostsService, migrate_legacy_hosts_file, short_mux_dir
from mpworkspace.control_panel.memory import CHANGES as MEMORY_CHANGES, MemoryPanel
from mpworkspace.control_panel.policies import PolicyPanel, PolicyValidators
from mpworkspace.control_panel.policy_io import RoutesFile
from mpworkspace.control_panel.settings import BUNDLE_NAME, ControlPanelSettings, settings_from_config
from mpworkspace.control_panel.upstream import AdminClient, ClientFactory, default_client_factory
from mpworkspace.control_panel.validators import Validator, gateway_routes_validator
from mpworkspace.control_panel.vpn import VpnService
from mpworkspace.control_panel.web_bridges import BridgeLogin, BridgeSpec, WebBridge, WebBridges
from mpworkspace.proxy import SubPortSettings, default_subport_specs

__all__ = [
    "ControlPanelBundle",
    "ControlPanelOverrides",
    "ControlPanelService",
    "ControlPanelSettings",
    "build_control_panel_service",
]

_CCU_INITIAL_DELAY_S = 15.0
_ALERTS_INITIAL_DELAY_S = 30.0
_CCU_TIMEOUT_S = 120.0
_DEFAULT_LIVE_CACHE_TTL_S = 3.0


@dataclass
class ControlPanelService:
    """The composed card backends served by the bundle."""

    ucp: UcpPanel
    policies: PolicyPanel
    claude: ClaudePanel
    hosts: HostsService
    vpn: VpnService
    colab: ColabService
    ccu_interval_s: float
    web_bridges: WebBridges
    alerts: ServiceAlerts
    memory: MemoryPanel = field(default_factory=lambda: MemoryPanel(None))
    gcp: GcpCreditReconciler | None = None
    gcp_interval_s: float = 600.0
    gcp_initial_delay_s: float = 45.0
    gcp_timeout_s: float = 1800.0
    _http_clients: tuple[AdminClient, ...] = field(default=(), repr=False)

    def close(self) -> None:
        """Release owned resources (HTTP client pools, Colab CCU database and GCP reconciler worker)."""
        for client in self._http_clients:
            client.close()
        self.web_bridges.close()
        self.colab.close()
        if self.gcp is not None and hasattr(self.gcp, "close"):
            self.gcp.close()


@dataclass(frozen=True)
class ControlPanelOverrides:
    """Injectable runtimes for isolated tests; every default performs the real action."""

    client_factory: ClientFactory = default_client_factory
    broker: CredentialBroker | None = None
    validators: PolicyValidators | None = None
    routes_validator: Validator = gateway_routes_validator
    colab: ColabService | None = None
    gcp: GcpCreditReconciler | None = None
    ucp: Mapping[str, Any] = field(default_factory=dict)
    claude: Mapping[str, Any] = field(default_factory=dict)
    hosts: Mapping[str, Any] = field(default_factory=dict)
    vpn: Mapping[str, Any] = field(default_factory=dict)


def _build_bridges(cfg: ControlPanelSettings, proxies: SubPortSettings, ov: ControlPanelOverrides,
                   broker: CredentialBroker) -> WebBridges:
    defaults = {spec.name: spec for spec in default_subport_specs()}
    opt = cfg.web_bridges
    bridges = []
    for name, label, url, id_key, label_key in (
        ("gw", "Gemini Web", opt.gw_url, "account_id", "email"),
        ("a2a", "AI Studio", opt.a2a_url, "id", "label"),
    ):
        spec = defaults[name]
        assert spec.admin_profile is not None
        bridges.append(WebBridge(BridgeSpec(name, label, url or spec.upstream_url, spec.admin_profile, id_key, label_key),
                                 broker, refs=proxies.admin_credential_refs(name), client_factory=ov.client_factory,
                                 timeout_s=opt.status_timeout_s))
    dock = cfg.gateway
    argv = None
    if dock.docker_bin is not None:
        config = ["--config", str(dock.docker_config)] if dock.docker_config is not None else []
        argv = [dock.docker_bin, *config, "gemini-web", "login"]
    return WebBridges(bridges, BridgeLogin(argv, timeout_s=opt.login_timeout_s))


def _bifrost_url(settings: ControlPanelSettings) -> str:
    if settings.gateway.bifrost_url is not None:
        return settings.gateway.bifrost_url
    return next(spec.upstream_url for spec in default_subport_specs() if spec.name == "bifrost")


def _build_colab(settings: ControlPanelSettings, state_dir: Path) -> ColabService:
    colab = settings.colab
    if colab.slots_file is None or not colab.worker_factory:
        reason = ("colab.slots_file is not configured" if colab.slots_file is None
                  else "colab.worker_factory is not configured")
        return ColabService(colab, registry=None, dispatcher=None, ccu=None, unavailable_reason=reason)
    try:
        slots = importlib.import_module("mpcolab.slots")
        dispatch = importlib.import_module("mpcolab.dispatch")
        evidence = importlib.import_module("mpcore.evidence")
        factory = pkgutil.resolve_name(colab.worker_factory)
    except (ImportError, AttributeError, ValueError) as exc:
        return ColabService(colab, registry=None, dispatcher=None, ccu=None,
                            unavailable_reason=f"Colab integration is unavailable: {exc}"[:300])
    registry = slots.SlotRegistry(colab.slots_file)
    dispatcher = dispatch.ColabDispatcher(registry, factory, evidence.EvidenceStore())
    ccu = open_ccu_store(colab.ccu_db or state_dir / "colab-ccu.sqlite3")
    return ColabService(colab, registry=registry, dispatcher=dispatcher, ccu=ccu)


def build_control_panel_service(
    config: WorkspaceConfig,
    *,
    settings: ControlPanelSettings | None = None,
    overrides: ControlPanelOverrides | None = None,
) -> ControlPanelService:
    """Compose every card backend from the validated `bundle_settings["control-panel"]` section."""
    cfg = settings if settings is not None else settings_from_config(config)
    ov = overrides or ControlPanelOverrides()
    proxies = SubPortSettings.model_validate(cfg.proxies)
    broker = ov.broker if ov.broker is not None else CredentialBroker()
    admin = AdminClient(cfg.gateway.admin_url, client_factory=ov.client_factory)
    bifrost = AdminClient(_bifrost_url(cfg), client_factory=ov.client_factory)
    routes_file = RoutesFile(cfg.policies.routes_file, ov.routes_validator)
    status_url = cfg.policies.searxng_rag_status_url
    status_client = AdminClient(status_url, client_factory=ov.client_factory) if status_url else None
    http_clients = tuple(c for c in (admin, bifrost, status_client) if c is not None)
    ucp = UcpPanel(
        admin, routes_file, bifrost=bifrost,
        bifrost_token=proxies.bifrost_setup_token, restart_targets=cfg.restart_targets(), broker=broker, **ov.ucp,
    )
    policies = PolicyPanel(
        cfg.policies, admin, routes_file, validators=ov.validators or PolicyValidators.real(),
        status_client=status_client,
    )
    claude = ClaudePanel(cfg.claude, routes_file, **ov.claude)
    memory = MemoryPanel(cfg.claude.memory_operations)
    colab = ov.colab if ov.colab is not None else _build_colab(cfg, config.state_dir)
    mux_dir = cfg.hosts.mux_dir or short_mux_dir(config.cache_dir, Path.home())
    hosts_settings = cfg.hosts if cfg.hosts.hosts_file is not None else cfg.hosts.model_copy(
        update={"hosts_file": config.state_dir / "hosts.yaml"})
    if hosts_settings.legacy_hosts_file is not None and hosts_settings.hosts_file is not None:
        migrate_legacy_hosts_file(hosts_settings.legacy_hosts_file, hosts_settings.hosts_file)
    hosts_kwargs: dict[str, Any] = {"stats_ttl_s": _DEFAULT_LIVE_CACHE_TTL_S, **ov.hosts}
    hosts = HostsService(hosts_settings, mux_dir=mux_dir,
                         colab_rows=colab.host_rows if colab.configured else None, **hosts_kwargs)

    async def colab_sampler(row: dict[str, Any]) -> dict[str, Any]:
        if not row.get("session"):
            return {"state": "off", "detail": MSG.message("colab.no_ssh_channel"), "ms": 0}
        argv = await asyncio.to_thread(
            colab.ssh_argv, row, ssh_bin=cfg.hosts.ssh_bin, connect_timeout=cfg.hosts.connect_timeout_s,
            mux_dir=mux_dir, persist=cfg.hosts.mux_persist_s)
        return await hosts.sample_argv(argv)

    hosts.set_colab_sampler(colab_sampler)
    vpn_kwargs: dict[str, Any] = {"status_ttl_s": _DEFAULT_LIVE_CACHE_TTL_S, **ov.vpn}
    vpn = VpnService(cfg.vpn, **vpn_kwargs)
    gcp = ov.gcp
    if gcp is None:
        relay_root = cfg.gcp_credits.relay_root
        if relay_root is None:
            candidate = config.docs_root / DEFAULT_RELAY_DIRNAME
            if candidate.is_dir():
                relay_root = candidate
        if relay_root is not None:
            gcp = GcpCreditReconciler(relay_root, slot=cfg.gcp_credits.slot)
    web_bridges = _build_bridges(cfg, proxies, ov, broker)
    shared_state_dir = config.state_dir.parent
    alerts = ServiceAlerts(
        AlertCenter(config.state_dir / cfg.alerts.state_file),
        AlertProbes(admin, routes_file, web_bridges, timeout_s=cfg.alerts.probe_timeout_s,
                    account_key_path=config.state_dir / cfg.alerts.account_key_file, broker=broker,
                    memory_health=shared_state_dir / "memory" / "health.json",
                    daemon_health_dir=shared_state_dir / "daemon-health"),
        interval_s=cfg.alerts.interval_s, timeout_s=cfg.alerts.probe_timeout_s + 2.0,
    )
    return ControlPanelService(ucp=ucp, policies=policies, claude=claude, memory=memory, hosts=hosts, vpn=vpn, colab=colab,
                               ccu_interval_s=cfg.colab.ccu_sample_interval_s, web_bridges=web_bridges,
                               alerts=alerts, gcp=gcp,
                               gcp_interval_s=cfg.gcp_credits.interval_s,
                               gcp_initial_delay_s=cfg.gcp_credits.initial_delay_s,
                               gcp_timeout_s=cfg.gcp_credits.timeout_s,
                               _http_clients=http_clients)


class ControlPanelBundle:
    """Opt-in OptionalBundle mounting the legacy control-panel routes.

    Periodic work (Colab CCU sampling, GCP credit reconciliation) is contributed through
    ``background_jobs(config)``, which the server calls only when background loops are enabled,
    so ``--no-background`` starts no sampler and runs no Colab CLI or relay code.
    """

    name = BUNDLE_NAME

    def __init__(self, service: ControlPanelService, *, background: bool = True) -> None:
        self._service = service
        self._background = background

    @classmethod
    def from_workspace_config(cls, config: WorkspaceConfig) -> ControlPanelBundle:
        """Build the bundle with real runtimes from `bundle_settings["control-panel"]`."""
        return cls(build_control_panel_service(config))

    @property
    def service(self) -> ControlPanelService:
        """Return the composed card backends."""
        return self._service

    def set_alert_sink(self, sink: AlertSink) -> None:
        """Attach the optional notification peer; monitoring and acknowledgement do not need it."""
        self._service.alerts.sink = sink

    def background_jobs(self, _config: WorkspaceConfig) -> list[BackgroundJob]:
        """Return service alert polling and any configured CCU and GCP jobs from the serving loop."""
        if not self._background:
            return []
        s = self._service
        jobs: list[BackgroundJob] = []
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        if loop is not None:
            budget = s.alerts.timeout_s + 5.0
            jobs.append(BackgroundJob(
                "service-alerts", partial(run_on_loop, loop, s.alerts.poll, budget),
                interval_s=s.alerts.interval_s, initial_delay_s=_ALERTS_INITIAL_DELAY_S, timeout_s=budget + 5.0,
            ))
        if loop is not None and s.colab.configured:
            jobs.append(BackgroundJob(
                "colab-ccu-sampler", partial(run_on_loop, loop, s.colab.sample_ccu, _CCU_TIMEOUT_S),
                interval_s=s.ccu_interval_s, initial_delay_s=_CCU_INITIAL_DELAY_S, timeout_s=_CCU_TIMEOUT_S + 5.0,
            ))
        if s.gcp is not None:
            jobs.append(BackgroundJob(
                "gcp-credits-reconcile", s.gcp.run_once, interval_s=s.gcp_interval_s,
                initial_delay_s=s.gcp_initial_delay_s, timeout_s=s.gcp_timeout_s,
            ))
        return jobs

    def routes(self, context: BundleContext) -> Sequence[tuple]:
        """Return authenticated legacy control-panel routes subclassing context.base_handler."""
        s = self._service
        base = context.base_handler
        object_only = bad_request("invalid json object")

        def route(pattern: str, get: Callable[..., Any] | None = None, post: Callable[..., Any] | None = None,
                  **replies: Any) -> tuple:
            return (pattern, make_handler(base, get=get, post=post, **replies))

        return (
            (r"/api/apps/?", AppsHandler),
            route(r"/api/web-bridges/?", get=_no_query(s.web_bridges.status)),
            route(r"/api/web-bridges/gw/login/?", post=s.web_bridges.login.start),
            route(r"/api/web-bridges/gw/login/cancel/?", post=s.web_bridges.login.cancel),
            route(r"/api/alerts/?", get=_no_query(s.alerts.status)),
            route(r"/api/alerts/ack/?", post=s.alerts.ack),
            route(r"/api/ucp/routes/save/?", post=s.policies.routes_save),
            route(r"/api/ucp/routes/enabled/?", post=s.policies.routes_enabled),
            route(r"/api/ucp/context/override/?", post=s.policies.context_override),
            route(r"/api/ucp/compaction/?", get=s.policies.compaction_get, post=s.policies.compaction_post),
            route(r"/api/ucp/decision-policy/?", get=s.policies.policy_get["decision"], post=s.policies.policy_post["decision"],
                  invalid_json=object_only),
            route(r"/api/ucp/subagent-policy/?", get=s.policies.policy_get["subagent"], post=s.policies.policy_post["subagent"],
                  invalid_json=object_only),
            route(r"/api/ucp/agy-safety-policy/?", get=s.policies.agy_safety_get, post=s.policies.agy_safety_post,
                  invalid_json=object_only),
            route(r"/api/searxng-rag/policy/?", get=s.policies.rag_get, post=s.policies.policy_post["rag"],
                  invalid_json=object_only),
            route(r"/api/cpa/overrides/?", get=s.policies.cpa_get, post=s.policies.cpa_post),
            route(r"/api/ucp/catalog/?", get=_no_query(s.ucp.catalog)),
            route(r"/api/ucp/perf/bifrost/?", get=s.ucp.bifrost_perf),
            route(r"/api/ucp/perf/?", get=s.ucp.perf),
            route(r"/api/ucp/routes/?", get=_no_query(s.ucp.routes_view)),
            route(r"/api/ucp/clear/?", post=s.ucp.clear, not_object=bad_request("expected JSON object")),
            route(r"/api/svc/restart/?", post=s.ucp.restart),
            route(r"/api/claude/settings/save/?", post=s.claude.settings_save),
            route(r"/api/claude/settings/?", get=s.claude.settings_get),
            route(r"/api/claude/mcp/health/?", get=s.claude.mcp_health),
            route(r"/api/claude/mcp/?", get=s.claude.mcp_get, post=s.claude.mcp_post),
            route(r"/api/memory/?", get=_no_query(s.memory.overview)),
            route(r"/api/memory/item/?", get=s.memory.item),
            *(route(rf"/api/memory/{name}/?", post=s.memory.change(name)) for name in MEMORY_CHANGES),
            route(r"/api/vpnbox/status/?", get=s.vpn.status),
            route(r"/api/vpnbox/relogin/?", post=s.vpn.relogin),
            route(r"/api/colab/status/?", get=s.colab.status),
            route(r"/api/colab/stop/?", post=s.colab.stop, invalid_json=lambda exc: bad_request(str(exc)[:200])),
            route(r"/api/hosts/stats/?", get=s.hosts.stats),
            route(r"/api/hosts/save/?", post=s.hosts.hosts_save),
            route(r"/api/hosts/?", get=s.hosts.hosts_get),
        )

    def close(self) -> None:
        """Close owned resources."""
        self._service.close()


def run_on_loop(loop: asyncio.AbstractEventLoop, operation: Callable[[], Awaitable[Any]], timeout_s: float) -> Any:
    """Run a coroutine factory on `loop` from a worker thread and wait (bounded); cancel it on timeout."""
    future = asyncio.run_coroutine_threadsafe(operation(), loop)
    try:
        return future.result(timeout=timeout_s)
    except concurrent.futures.TimeoutError:
        future.cancel()
        raise TimeoutError(f"background coroutine exceeded {timeout_s:g} s") from None


def _no_query(operation: Callable[[], Any]) -> Callable[[Any], Any]:
    async def call(_query: Any) -> PanelReply:
        return await operation()

    return call
