"""Exercise the mutation harness using disposable source and test fixtures."""

from dataclasses import replace
from hashlib import sha256
from pathlib import Path
import shutil

import pytest

from runner import Manifest, MutationCase, MutationError, run_manifest


@pytest.fixture
def project(tmp_path):
    root = tmp_path / "project"
    src = root / "src"
    src.mkdir(parents=True)
    (src / "probe.py").write_text("ANSWER = 7\n", encoding="utf-8")
    (src / "untouched.txt").write_bytes(b"unrelated source\n")
    (root / "test_probe.py").write_text(
        "import os\nfrom pathlib import Path\nimport probe\n\n"
        "def test_answer():\n"
        "    path = Path(probe.__file__).resolve()\n"
        "    assert path.is_relative_to(Path.cwd())\n"
        "    text = path.read_text()\n"
        "    if 'ANSWER = 7' in text:\n"
        "        assert text == 'ANSWER = 7\\n\\n# mutation negative control\\n'\n"
        "    assert os.environ['PROBE_FIXTURE_FLAG'] == 'fixture'\n"
        "    assert probe.ANSWER == 7\n",
        encoding="utf-8",
    )
    case = MutationCase("wrong answer", "src/probe.py", "ANSWER = 7", "ANSWER = 8", ("test_probe.py",),
                        env={"PROBE_FIXTURE_FLAG": "fixture"})
    return root, case


def _hashes(path: Path) -> dict[Path, bytes]:
    return {item.relative_to(path): sha256(item.read_bytes()).digest() for item in path.rglob("*") if item.is_file()}


def test_control_passes_mutants_are_killed_and_live_sha256_is_preserved(project):
    root, case = project
    # Both edits use the same anchor and command: the second kill proves restoration and control reuse.
    original = _hashes(root)
    result = run_manifest(Manifest("python", ("src",), (case, replace(case, name="other answer", replacement="ANSWER = 9"))), root)
    assert (result.killed, result.controls) == (2, 1)
    assert _hashes(root) == original


@pytest.mark.parametrize(("source", "count"), [("ANSWER = 9\n", 0), ("ANSWER = 7\n# ANSWER = 7\n", 2)])
def test_anchor_must_be_unique(project, source, count):
    root, case = project
    (root / case.rel_path).write_text(source, encoding="utf-8")
    before = _hashes(root)
    with pytest.raises(MutationError, match=f"anchor occurs {count} times; expected exactly once"):
        run_manifest(Manifest("anchor", ("src",), (case,)), root)
    assert _hashes(root) == before


@pytest.mark.parametrize("replacement", ["ANSWER = (", "import missing_mutation_fixture_module\nANSWER = 8"])
def test_python_collection_error_is_not_a_kill(project, replacement):
    root, case = project
    before = _hashes(root)
    with pytest.raises(MutationError, match="invalid mutant.*infrastructure"):
        run_manifest(Manifest("collection", ("src",), (replace(case, replacement=replacement),)), root)
    assert _hashes(root) == before


def test_pytest_import_error_during_test_is_not_a_kill(project):
    root, case = project
    (root / "test_probe.py").write_text(
        "import probe\n\ndef test_answer():\n    if probe.ANSWER != 7:\n        import missing_mutation_fixture_module\n",
        encoding="utf-8",
    )
    before = _hashes(root)
    with pytest.raises(MutationError, match="invalid mutant.*infrastructure"):
        run_manifest(Manifest("runtime", ("src",), (case,)), root)
    assert _hashes(root) == before


def test_negative_control_must_pass(project):
    root, case = project
    (root / "test_probe.py").write_text("import probe\n\ndef test_answer():\n    assert probe.ANSWER == 42\n", encoding="utf-8")
    with pytest.raises(MutationError, match="negative control must pass"):
        run_manifest(Manifest("broken", ("src",), (case,)), root)


def test_surviving_mutant_is_an_error(project):
    root, case = project
    (root / "test_probe.py").write_text("import probe\n\ndef test_answer():\n    assert isinstance(probe.ANSWER, int)\n", encoding="utf-8")
    with pytest.raises(MutationError, match="mutant survived"):
        run_manifest(Manifest("survivor", ("src",), (case,)), root)


def test_importing_live_module_is_rejected(project):
    root, case = project
    (root / "test_probe.py").write_text(
        f"import sys\nsys.path.insert(0, {str(root / 'src')!r})\nimport probe\n"
        "def test_answer():\n    assert probe.ANSWER == 7\n", encoding="utf-8",
    )
    with pytest.raises(MutationError, match="invalid negative control.*provenance"):
        run_manifest(Manifest("bad origin", ("src",), (case,)), root)


def test_restoration_never_writes_through_symlink(project):
    root, case = project
    target = root / case.rel_path
    original = _hashes(root)
    (root / "test_probe.py").write_text(
        "from pathlib import Path\nimport probe\n\ndef test_answer():\n"
        "    if probe.ANSWER != 7:\n"
        "        target = Path(probe.__file__)\n"
        "        target.unlink()\n"
        f"        target.symlink_to({str(target)!r})\n"
        "        assert probe.ANSWER == 7\n",
        encoding="utf-8",
    )
    with pytest.raises(MutationError, match="invalid mutant.*provenance"):
        run_manifest(Manifest("restore", ("src",), (case,)), root)
    assert _hashes(root)[Path(case.rel_path)] == original[Path(case.rel_path)]


def test_no_edit_may_target_symlink(project):
    root, case = project
    victim = root.parent / "victim.py"
    victim.write_bytes(b"ANSWER = 7\n")
    target = root / case.rel_path
    target.unlink()
    target.symlink_to(victim)
    with pytest.raises(MutationError, match="cannot contain symlinks"):
        run_manifest(Manifest("symlink", ("src",), (case,)), root)
    assert victim.read_bytes() == b"ANSWER = 7\n"


@pytest.mark.skipif(shutil.which("node") is None, reason="Node is not installed")
@pytest.mark.parametrize(("replacement", "invalid"), [
    ("export const answer = 8;", False),
    ("export const answer = (", True),
    ("import './missing-fixture.mjs';\nexport const answer = 8;", True),
])
def test_node_requires_a_real_assertion(tmp_path, replacement, invalid):
    src = tmp_path / "src"
    src.mkdir()
    (src / "probe.mjs").write_text("export const answer = 7;\n", encoding="utf-8")
    (tmp_path / "probe.test.mjs").write_text(
        "import assert from 'node:assert/strict';\nimport test from 'node:test';\n"
        "import { answer } from './src/probe.mjs';\n"
        "test('answer', () => assert.equal(answer, 7));\n", encoding="utf-8",
    )
    case = MutationCase("wrong answer", "src/probe.mjs", "export const answer = 7;", replacement,
                        ("probe.test.mjs",), runner="node")
    manifest = Manifest("node", ("src",), (case,))
    before = _hashes(tmp_path)
    if invalid:
        with pytest.raises(MutationError, match="invalid mutant.*infrastructure"):
            run_manifest(manifest, tmp_path)
    else:
        result = run_manifest(manifest, tmp_path)
        assert (result.killed, result.controls) == (1, 1)
    assert _hashes(tmp_path) == before
