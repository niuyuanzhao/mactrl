"""Runtime composition: explainer gets optional providers, bells reach voice, transcripts warm up."""

from __future__ import annotations

import inspect
import json
from pathlib import Path

from mpworkspace import __main__ as main_mod
from mpworkspace.background import core_background_jobs
from mpworkspace.config import WorkspaceConfig

_SID = "12345678-1234-1234-1234-123456789abc"


class _Fake:
    """Records the keyword arguments each bundle factory received."""

    created: dict[str, dict] = {}
    name = "fake"

    def __init__(self, name: str) -> None:
        self.name = name

    @classmethod
    def make(cls, name: str, **extra):
        def factory(config, **kwargs):
            cls.created[name] = kwargs
            bundle = cls(name)
            for key, value in extra.items():
                setattr(bundle, key, value)
            return bundle

        return factory

    def routes(self, context):
        return []

    def close(self) -> None:
        return None


def _install(monkeypatch, **classes) -> None:
    import types

    module = types.ModuleType("fake_bundles")
    for name, factory in classes.items():
        setattr(module, name, type(name, (), {"from_workspace_config": staticmethod(factory)}))
        monkeypatch.setitem(main_mod._BUNDLE_FACTORIES, name.lower(), ("fake_bundles", name))
    monkeypatch.setitem(__import__("sys").modules, "fake_bundles", module)


def _config(tmp_path: Path, **settings) -> WorkspaceConfig:
    return WorkspaceConfig(docs_root=tmp_path, state_dir=tmp_path / "state", cache_dir=tmp_path / "cache",
                           bundle_settings=settings)


def test_explainer_receives_knowledge_services_and_transcript_store_only_when_enabled(tmp_path, monkeypatch):
    services, store = object(), object()
    _Fake.created.clear()
    _install(monkeypatch, Knowledge=_Fake.make("knowledge", services=services),
             Transcripts=_Fake.make("transcripts", store=store), Explainer=_Fake.make("explainer"))
    loaded = main_mod.load_optional_bundles(["explainer", "knowledge", "transcripts"], _config(tmp_path))
    assert [b.name for b in loaded] == ["transcripts", "knowledge", "explainer"], "providers load first"
    assert _Fake.created["explainer"] == {"transcript_port": store, "knowledge_services": services}
    _Fake.created.clear()
    compute_svc = object()
    _install(monkeypatch, Compute=_Fake.make("compute", service=compute_svc), Explainer=_Fake.make("explainer"))
    cfg_with_port = _config(tmp_path)
    cfg_with_port.public_port = 8850
    loaded_cmp = main_mod.load_optional_bundles(["explainer", "compute"], cfg_with_port)
    assert [b.name for b in loaded_cmp] == ["compute", "explainer"], "compute provider loads first"
    assert _Fake.created["explainer"] == {
        "compute_service": compute_svc,
        "compute_mcp_url": "http://127.0.0.1:8850/mcp/compute",
    }
    _Fake.created.clear()
    main_mod.load_optional_bundles(["explainer"], _config(tmp_path))
    assert _Fake.created["explainer"] == {}, "disabled providers are skipped, not passed as None"
    # The real classes still expose the hooks this wiring relies on.
    from mpexplainer.bundle import ExplainerBundle
    from mpknowledge.bundle import KnowledgeBundle

    assert "knowledge_services" in inspect.signature(ExplainerBundle.from_workspace_config).parameters
    assert isinstance(inspect.getattr_static(KnowledgeBundle, "services"), property)


def test_icloud_prefetch_is_wired_only_when_documents_is_enabled(tmp_path, monkeypatch):
    from mpdocuments.bundle import DocumentsBundle
    from mpdocuments.icloud import format_hook_context
    from mpexplainer.bundle import ExplainerBundle

    config = _config(tmp_path, explainer={
        "tools_mcp": False,
        "pin_binary": False,
        "concept_hook_key_file": str(tmp_path / "hook.key"),
    })
    loaded = main_mod.load_optional_bundles(["explainer", "documents"], config)
    try:
        assert [b.name for b in loaded] == ["documents", "explainer"]
        documents, explainer = loaded
        assert isinstance(documents, DocumentsBundle)
        assert isinstance(explainer, ExplainerBundle)
        assert explainer.runtime is not None
        assert explainer.runtime._icloud_materializer is documents.fetcher
        assert explainer.runtime._icloud_context_formatter is format_hook_context
    finally:
        for bundle in reversed(loaded):
            bundle.close()

    import_module = main_mod.import_module

    def import_without_documents(name):
        assert not name.startswith("mpdocuments"), "disabled documents must not be loaded"
        return import_module(name)

    monkeypatch.setattr(main_mod, "import_module", import_without_documents)
    (explainer,) = main_mod.load_optional_bundles(["explainer"], config)
    try:
        assert isinstance(explainer, ExplainerBundle)
        assert explainer.runtime is not None
        assert explainer.runtime._icloud_materializer is None
        assert explainer.runtime._icloud_context_formatter is None
    finally:
        explainer.close()


def test_bells_reach_voice_only_when_both_bundles_are_enabled(tmp_path, monkeypatch):
    listeners: list = []
    bridge_events: list = []
    _install(monkeypatch,
             Notifications=_Fake.make("notifications", add_ring_listener=listeners.append),
             Voice=_Fake.make("voice", ingest_push_bridge=bridge_events.append))
    main_mod.load_optional_bundles(["notifications", "voice"], _config(tmp_path))
    assert len(listeners) == 1
    listeners[0]({"source": "bell", "title": "t"})
    assert bridge_events == [{"source": "bell", "title": "t"}]
    listeners.clear()
    main_mod.load_optional_bundles(["notifications"], _config(tmp_path))
    main_mod.load_optional_bundles(["voice"], _config(tmp_path))
    assert listeners == [] and main_mod.wire_bundle_peers({"voice": object()}) == []
    from mpnotifications.bundle import NotificationsBundle
    from mpvoice.bundle import VoiceBundle

    assert callable(getattr(NotificationsBundle, "add_ring_listener", None))
    assert callable(getattr(VoiceBundle, "ingest_push_bridge", None))


def test_knowledge_mcp_toggle_follows_the_explain_config_only_when_both_bundles_are_enabled(tmp_path, monkeypatch):
    states: list[bool] = []
    listeners: list = []

    def register(callback):
        listeners.append(callback)
        callback(True)  # the persisted explain-config value is delivered at registration

    _install(monkeypatch,
             Explainer=_Fake.make("explainer", set_knowledge_mcp_listener=register),
             Knowledge=_Fake.make("knowledge", set_knowledge_mcp_enabled=states.append))
    main_mod.load_optional_bundles(["explainer", "knowledge"], _config(tmp_path))
    assert states == [True], "the persisted toggle reaches the knowledge bundle at startup"
    listeners[0](False)
    assert states == [True, False], "later explain-config changes keep flowing"
    listeners.clear()
    main_mod.load_optional_bundles(["explainer"], _config(tmp_path))
    assert listeners == [] and main_mod.wire_bundle_peers({"knowledge": object()}) == []
    from mpexplainer.bundle import ExplainerBundle
    from mpknowledge.bundle import KnowledgeBundle

    assert callable(getattr(ExplainerBundle, "set_knowledge_mcp_listener", None))
    assert callable(getattr(KnowledgeBundle, "set_knowledge_mcp_enabled", None))


def test_transcript_index_warm_up_runs_in_the_background_loop(tmp_path):
    claude_dir = tmp_path / "claude"
    project = claude_dir / "projects" / "-tmp-proj"
    project.mkdir(parents=True)
    (project / f"{_SID}.jsonl").write_text(
        json.dumps({"type": "user", "sessionId": _SID, "cwd": "/tmp/proj",
                    "message": {"role": "user", "content": "hello"}}) + "\n", encoding="utf-8")
    config = _config(tmp_path, transcripts={"claude_config_dir": str(claude_dir)})
    bundles = main_mod.load_optional_bundles(["transcripts"], config)
    try:
        jobs = {job.name: job for job in core_background_jobs(config=config, bundles=bundles)}
        warmup = jobs["transcript-warmup"]
        assert warmup.interval_s == 300.0 and 0 < warmup.initial_delay_s < 10
        assert warmup.run() == {"indexed": 1, "failed": 0}
        (project / "11111111-2222-4333-8444-555555555555.jsonl").write_text("{}\n", encoding="utf-8")
        assert warmup.run() == {"indexed": 2, "failed": 0}
    finally:
        for bundle in bundles:
            bundle.close()
    without = {job.name for job in core_background_jobs(config=_config(tmp_path), bundles=[])}
    assert "transcript-warmup" not in without


def test_reading_sweep_rides_the_cache_sweeper_schedule(tmp_path):
    class _Reading:
        def __init__(self) -> None:
            self.calls = 0

        def sweep_missing(self) -> int:
            self.calls += 1
            return 3

    reading = _Reading()
    jobs = {job.name: job for job in core_background_jobs(config=_config(tmp_path), bundles=[], reading=reading)}
    sweep = jobs["reading-sweep"]
    assert (sweep.interval_s, sweep.initial_delay_s) == (jobs["cache-sweeper"].interval_s,
                                                         jobs["cache-sweeper"].initial_delay_s)
    assert sweep.run() == 3 and reading.calls == 1
    assert "reading-sweep" not in {job.name for job in core_background_jobs(config=_config(tmp_path), bundles=[])}
