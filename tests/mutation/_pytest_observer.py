"""Collect pytest assertion and source-provenance evidence inside the child."""

import json
import os
from pathlib import Path
import sys

import pytest

_TARGET = Path(os.environ["MUTATION_TARGET"])
_LIVE = Path(os.environ["MUTATION_LIVE"])
_MODULE = os.environ["MUTATION_MODULE"]
_REPORT = {"assertions": 0, "passed": 0, "invalid": False, "provenance": False}
_MODULE_PATHS = set()


def _observe_imports():
    target_module = sys.modules.get(_MODULE)
    filename = getattr(target_module, "__file__", None)
    if filename:
        if Path(filename).resolve() == _TARGET:
            _REPORT["provenance"] = True
        else:
            _REPORT["invalid"] = True
    for module in tuple(sys.modules.values()):
        filename = getattr(module, "__file__", None)
        if isinstance(filename, str) and filename not in _MODULE_PATHS:
            _MODULE_PATHS.add(filename)
            if Path(filename).resolve().is_relative_to(_LIVE):
                _REPORT["invalid"] = True


def pytest_collectreport(report):
    if report.failed:
        _REPORT["invalid"] = True


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(item, call):
    report = yield
    _observe_imports()
    if report.failed:
        if report.when == "call" and call.excinfo and call.excinfo.errisinstance((AssertionError, pytest.fail.Exception)):
            _REPORT["assertions"] += 1
        else:
            _REPORT["invalid"] = True
    elif report.passed and report.when == "call":
        _REPORT["passed"] += 1
    return report


def pytest_sessionfinish(session, exitstatus):
    _observe_imports()
    Path(os.environ["MUTATION_REPORT"]).write_text(json.dumps(_REPORT), encoding="utf-8")
