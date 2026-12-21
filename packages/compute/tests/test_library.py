from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import stat
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

import pytest
from pydantic import ValidationError

from mpcompute import library as catalog
from mpcompute.library import ComputeLibrary, ReceiptStore, default_compute_root
from mpcompute.models import ComputeArtifactSpec, ComputeResult, EngineRun
from mpcore.fs import write_file_locked
from mpcore.paths import plugin_state_dir


@pytest.fixture
def library(tmp_path: Path) -> Iterator[ComputeLibrary]:
    store = ComputeLibrary(tmp_path / "compute")
    try:
        yield store
    finally:
        store.close()


def commutator() -> ComputeArtifactSpec:
    return ComputeArtifactSpec.model_validate({
        "id": "matrix-commutator",
        "title": "Matrix commutator",
        "category": "algebra",
        "math_spec": "A*B - B*A",
        "summary": "Measures noncommutativity.",
        "engine": "sage",
        "tags": ["matrix", "linear algebra"],
        "code": "def run(A, B):\n    return A*B - B*A\n",
        "cases": [{"inputs": {"A": 1, "B": 2}, "expected": 0}],
    })


def result_ids(rows: list[dict]) -> list[str]:
    return [row["id"] for row in rows]


def test_compute_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    env = {"MACTRL_STATE_DIR": str(tmp_path / "state"), "MP_COMPUTE_STATE_DIR": "~/custom"}
    assert default_compute_root(env) == tmp_path / "custom"
    del env["MP_COMPUTE_STATE_DIR"]
    assert default_compute_root(env) == tmp_path / "state" / "compute"
    assert default_compute_root({"HOME": str(tmp_path)}) == plugin_state_dir("compute", env={"HOME": str(tmp_path)})


def test_register_get_and_search(library: ComputeLibrary) -> None:
    spec = commutator()
    registered = library.register_artifact(spec)
    path = library.artifacts_dir / f"{spec.id}.json"
    payload = path.read_bytes()
    digest = hashlib.sha256(payload).hexdigest()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert json.loads(payload) == spec.model_dump(mode="json")
    assert registered == {
        "id": spec.id, "title": spec.title, "category": spec.category, "engine": spec.engine,
        "spec_sha256": digest, "cases_count": 1, "last_verified_ok": None, "path": str(path),
    }
    loaded = library.get_artifact(spec.id)
    assert loaded is not None
    assert all(loaded[key] == value for key, value in registered.items())
    assert loaded["spec"] == spec.model_dump(mode="json")
    assert loaded["verification_history"] == []
    assert library.get_artifact("not-found") is None

    quadratic = library.register_artifact({
        "id": "quadratic", "title": "Quadratic", "category": "algebra", "math_spec": "x^2 + 1 = 0",
        "tags": ["matrix-free"], "code": "def run(x):\n    return x**2 + 1\n",
    })
    assert result_ids(library.search_artifacts("commutator noncommutativity")) == [spec.id]
    assert result_ids(library.search_artifacts('"noncommutativity"')) == [spec.id]
    assert result_ids(library.search_artifacts("A*B - B*A")) == [spec.id]
    assert result_ids(library.search_artifacts("x^2")) == [quadratic["id"]]
    assert result_ids(library.search_artifacts("^")) == [quadratic["id"]]
    assert library.search_artifacts("%") == []
    assert library.search_artifacts("unknown: OR (") == []
    assert library.search_artifacts("x\0y") == []
    assert set(result_ids(library.list_artifacts(category="algebra"))) == {spec.id, quadratic["id"]}
    assert result_ids(library.list_artifacts(tag="matrix")) == [spec.id]
    assert result_ids(library.list_artifacts(tag="linear algebra", engine="sage")) == [spec.id]
    assert library.search_artifacts("commutator", engine="python") == []
    assert library.search_artifacts("commutator", category="calculus") == []
    assert library.search_artifacts("commutator", tag="matrix-free") == []
    assert result_ids(library.search_artifacts("A*B - B*A", category="algebra", engine="sage", tag="matrix")) == [spec.id]
    assert len(library.list_artifacts(limit=1)) == 1
    assert library.list_artifacts(limit=0) == []


def test_literal_formula_disambiguates_same_fts_tokens(library: ComputeLibrary) -> None:
    for artifact_id, formula in [("power", "x^2"), ("product", "x*2")]:
        library.register_artifact({"id": artifact_id, "title": artifact_id, "math_spec": formula, "code": "pass"})
    assert result_ids(library.search_artifacts("x^2")) == ["power"]
    assert result_ids(library.search_artifacts("x*2")) == ["product"]


def test_overwrite_and_delete(library: ComputeLibrary) -> None:
    spec = commutator()
    original = library.register_artifact(spec, overwrite=False)
    replacement = spec.model_copy(update={"title": "Updated catalog entry", "summary": ""})
    with pytest.raises(FileExistsError):
        library.register_artifact(replacement, overwrite=False)
    assert library.get_artifact(spec.id)["spec_sha256"] == original["spec_sha256"]
    assert result_ids(library.search_artifacts("noncommutativity")) == [spec.id]
    assert library.search_artifacts("updated") == []

    changed = library.register_artifact(replacement)
    assert changed["spec_sha256"] != original["spec_sha256"]
    assert library.search_artifacts("noncommutativity") == []
    assert result_ids(library.search_artifacts("updated")) == [spec.id]
    assert library.delete_artifact(spec.id) is True
    assert not Path(changed["path"]).exists()
    assert library.get_artifact(spec.id) is None
    assert library.list_artifacts() == []
    assert library.search_artifacts("updated") == []
    assert library.delete_artifact(spec.id) is False


def test_concurrent_no_overwrite_has_one_winner(library: ComputeLibrary) -> None:
    spec = commutator()
    second = ComputeLibrary(library.root)

    def try_register(store: ComputeLibrary, title: str) -> str | None:
        try:
            return store.register_artifact(spec.model_copy(update={"title": title}), overwrite=False)["title"]
        except FileExistsError:
            return None

    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(try_register, store, title)
                       for store, title in [(library, "First"), (second, "Second")]]
            outcomes = [future.result(timeout=10) for future in futures]
        assert outcomes.count(None) == 1
        assert library.get_artifact(spec.id)["spec"]["title"] == next(title for title in outcomes if title)
    finally:
        second.close()


def test_validation_and_containment(library: ComputeLibrary, tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="Invalid artifact id"):
        library.get_artifact("../etc/passwd")
    with pytest.raises(ValueError):
        library.delete_artifact("/outside")
    with pytest.raises(ValidationError):
        library.register_artifact(commutator().model_copy(update={"code": " "}))
    outside = tmp_path / "outside.json"
    write_file_locked(outside, commutator().model_dump_json().encode(), file_mode=0o600)
    (library.artifacts_dir / "matrix-commutator.json").symlink_to(outside)
    with pytest.raises(ValueError):
        library.get_artifact("matrix-commutator")
    with pytest.raises(ValueError):
        library.register_artifact(commutator())
    assert outside.is_file()
    (library.artifacts_dir / "directory.json").mkdir()
    with pytest.raises(ValueError, match="regular files"):
        library.get_artifact("directory")


def test_verification_history_and_revision(library: ComputeLibrary) -> None:
    spec = commutator()
    registered = library.register_artifact(spec, verification={
        "ok": True, "engine_version": "1.0", "summary": "Initial check", "details": {"cases": 1},
    })
    assert registered["last_verified_ok"] is True
    assert library.stats()["verified_artifact_count"] == 1
    library.record_verification(spec.id, passed=False, engine_version="1.1", details={"summary": "Mismatch"})
    loaded = library.get_artifact(spec.id)
    assert loaded is not None
    assert loaded["last_verified_ok"] is False
    assert loaded["last_verified_summary"] == "Mismatch"
    first, second = loaded["verification_history"]
    assert first == {
        "checked_at": loaded["last_verified_at"], "passed": False,
        "engine_version": "1.1", "details": {"summary": "Mismatch"},
    }
    assert second["passed"] is True
    assert second["details"] == {"cases": 1, "summary": "Initial check"}
    assert library.stats()["verified_artifact_count"] == 0
    assert library.register_artifact(spec)["last_verified_ok"] is False
    assert library.register_artifact(spec.model_copy(update={"code": "def run(A, B): return 0"}))["last_verified_ok"] is None
    assert len(library.get_artifact(spec.id)["verification_history"]) == 2
    assert library.delete_artifact(spec.id)
    library.register_artifact(spec)
    assert library.get_artifact(spec.id)["verification_history"] == []
    with pytest.raises(KeyError):
        library.record_verification("not-found", passed=True)


def test_write_failure_rolls_back_search_and_verification(library: ComputeLibrary, monkeypatch: pytest.MonkeyPatch) -> None:
    spec = commutator()
    original = library.register_artifact(spec)

    def fail_write(*args, **kwargs):
        raise OSError("Simulated write failure")

    monkeypatch.setattr(catalog, "write_file_locked", fail_write)
    with pytest.raises(OSError, match="Simulated write failure"):
        library.register_artifact(spec.model_copy(update={"title": "Replacement"}), verification={"passed": True})
    assert library.search_artifacts("replacement") == []
    assert result_ids(library.search_artifacts("commutator")) == [spec.id]
    loaded = library.get_artifact(spec.id)
    assert loaded["spec_sha256"] == original["spec_sha256"]
    assert loaded["verification_history"] == []


def test_receipts_are_immutable_snapshots(library: ComputeLibrary) -> None:
    spec = commutator()
    library.register_artifact(spec)
    request = {"values": {"B": 5, "A": 3}, "op": "commutator"}
    result = ComputeResult(ok=True, kind="compute", runs=[EngineRun(engine="sage", ok=True, result="0")])
    first = library.record_receipt(kind="run", request=request, result=result, artifact_id=spec.id)
    second = library.record_receipt(kind="verify", request={"op": "commutator", "values": {"A": 3, "B": 5}}, result=result)
    assert re.fullmatch(r"rcpt_[0-9a-f]{16}", first)
    assert second != first
    assert result.receipt_id == ""
    saved = library.get_receipt(first)
    assert saved is not None
    expected_json = json.dumps(request, sort_keys=True, separators=(",", ":"))
    assert saved.input_hash == library.get_receipt(second).input_hash == hashlib.sha256(expected_json.encode()).hexdigest()
    assert saved.result.receipt_id == first
    assert saved.request == request
    request["values"]["A"] = 99
    result.runs[0].result = "altered input"
    saved.request["values"]["B"] = 99
    saved.result.runs[0].result = "altered snapshot"
    saved_again = library.get_receipt(first)
    assert saved_again.request["values"] == {"A": 3, "B": 5}
    assert saved_again.result.runs[0].result == "0"
    assert library.get_receipt("rcpt_missing") is None
    assert [r.receipt_id for r in library.list_receipts()] == [second, first]
    assert [r.receipt_id for r in library.list_receipts(limit=1)] == [second]
    assert library.list_receipts(kind="run", artifact_id=spec.id) == [saved_again]
    assert library.list_receipts(kind="verify", artifact_id=spec.id) == []
    assert library.delete_artifact(spec.id)
    assert library.stats() == {
        "root": str(library.root), "artifact_count": 0, "verified_artifact_count": 0, "receipt_count": 2,
    }
    reopened = ReceiptStore(library.root)
    try:
        assert reopened.get_receipt(first) == saved_again
    finally:
        reopened.close()


def test_receipt_table_rejects_mutations(library: ComputeLibrary, monkeypatch: pytest.MonkeyPatch) -> None:
    tokens = iter(["1" * 16, "1" * 16, "2" * 16])
    monkeypatch.setattr(catalog.secrets, "token_hex", lambda _: next(tokens))
    result = ComputeResult(ok=True, kind="compute")
    receipt_id = library.record_receipt(kind="run", request={}, result=result)
    next_id = library.record_receipt(kind="verify", request={}, result=result)
    assert receipt_id == "rcpt_" + "1" * 16
    assert next_id == "rcpt_" + "2" * 16
    with closing(sqlite3.connect(library.root / "compute.sqlite3")) as conn:
        for statement in (
            "UPDATE receipts SET kind = 'changed' WHERE receipt_id = ?",
            "DELETE FROM receipts WHERE receipt_id = ?",
            "INSERT OR REPLACE INTO receipts SELECT * FROM receipts WHERE receipt_id = ?",
        ):
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(statement, (receipt_id,))
    assert [r.kind for r in library.list_receipts()] == ["verify", "run"]


def test_sync_rebuilds_index_from_canonical_files(library: ComputeLibrary) -> None:
    spec = commutator()
    registered = library.register_artifact(spec, verification={"passed": True})
    library.close()
    (library.root / "compute.sqlite3").unlink()
    restored = ComputeLibrary(library.root)
    try:
        assert restored.list_artifacts() == []
        assert restored.sync_from_disk() == 1
        assert restored.sync_from_disk() == 1
        assert result_ids(restored.search_artifacts("A*B - B*A", tag="matrix")) == [spec.id]
        loaded = restored.get_artifact(spec.id)
        assert loaded["spec"] == spec.model_dump(mode="json")
        assert loaded["spec_sha256"] == registered["spec_sha256"]
        assert loaded["last_verified_ok"] is None
        Path(registered["path"]).unlink()
        assert restored.sync_from_disk() == 0
        assert restored.list_artifacts() == []
        assert restored.search_artifacts("commutator") == []
    finally:
        restored.close()
