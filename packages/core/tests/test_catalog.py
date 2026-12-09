"""MessageCatalog loads a package's messages.json once, renders templates, and rejects bad catalogs."""

from __future__ import annotations

import json
from pathlib import Path
import sys

import pytest

from mpcore.catalog import MessageCatalog


def _package(tmp_path: Path, name: str, payload: object) -> str:
    pkg = tmp_path / name
    pkg.mkdir()
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "messages.json").write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return name


@pytest.fixture
def on_path(tmp_path: Path):
    sys.path.insert(0, str(tmp_path))
    try:
        yield tmp_path
    finally:
        sys.path.remove(str(tmp_path))
        for mod in [m for m in sys.modules if m.startswith("mpcat_")]:
            del sys.modules[mod]


def test_renders_templates_and_lists_keys(on_path: Path) -> None:
    name = _package(on_path, "mpcat_ok", {"messages": {"paste.none": "终端未连接", "err": "失败：{reason}"}})
    catalog = MessageCatalog(name)
    assert catalog.message("paste.none") == "终端未连接"
    assert catalog.message("err", reason="超时") == "失败：超时"
    assert catalog.keys() == frozenset({"paste.none", "err"})


def test_unknown_key_and_missing_field_raise_key_error(on_path: Path) -> None:
    catalog = MessageCatalog(_package(on_path, "mpcat_keys", {"messages": {"err": "失败：{reason}"}}))
    with pytest.raises(KeyError):
        catalog.message("nope")
    with pytest.raises(KeyError):
        catalog.message("err")


def test_malformed_catalog_is_rejected(on_path: Path) -> None:
    catalog = MessageCatalog(_package(on_path, "mpcat_bad", {"messages": {"k": 1}}))
    with pytest.raises(ValueError):
        catalog.message("k")


def test_empty_names_are_rejected() -> None:
    with pytest.raises(ValueError):
        MessageCatalog("")
