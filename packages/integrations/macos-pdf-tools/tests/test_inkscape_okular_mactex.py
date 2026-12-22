"""Inkscape fold/extension install, Okular lpr shim and launcher, and TeX Live font sync tests."""

from __future__ import annotations

from io import BytesIO
import json
import math
import os
from pathlib import Path
import plistlib

from lxml import etree
import pytest
from pypdf import PdfWriter

import mpcore
from mpcore.paths import stable_path
from mpcore.process import ProcessResult
from mpcli.installers import mactex
from macos_pdf_tools import _paths, inkscape_install, okular
from mpcore.paths import in_versioned_interpreter
from macos_pdf_tools.inkscape import find_redundant_clips, fold_svg_safe, risky_features

_SVG = "http://www.w3.org/2000/svg"
_NS = {"s": _SVG, "x": "http://www.w3.org/1999/xlink"}


def _result(argv, code=0, stdout=b"", timed_out=False):
    return ProcessResult(argv=list(argv), returncode=None if timed_out else code, stdout=stdout, stderr=b"",
                         timed_out=timed_out, duration_ms=0)


def _svg(body: str) -> bytes:
    return f'<svg xmlns="{_SVG}">{body}</svg>'.encode()


CLIPS = ('<defs><clipPath id="a"><rect width="10" height="10"/></clipPath>'
         '<clipPath id="b"><rect width="10" height="10"/></clipPath>'
         '<clipPath id="c" clipPathUnits="objectBoundingBox"><rect width="10" height="10"/></clipPath></defs>')


def test_identical_clips_merge_and_references_follow():
    body = CLIPS + ('<path d="M0 0L1 1" clip-path="url(#a)"/><path d="M0 0L1 1" clip-path="url(#b)"/>'
                    '<path d="M5 5L6 6" clip-path="url(#c)"/>')
    result = fold_svg_safe(_svg(body))
    root = etree.fromstring(result.svg_bytes)
    assert result.merged_clips == 1 and result.folded_count == 2
    assert root.xpath("//s:clipPath/@id", namespaces=_NS) == ["a", "c"]
    assert root.xpath("//s:use/@clip-path", namespaces=_NS) == ["url(#a)", "url(#a)"]
    assert root.xpath("//s:path[@d='M5 5L6 6']/@clip-path", namespaces=_NS) == ["url(#c)"]


def test_only_proven_redundant_clips_are_removed():
    body = CLIPS + '<rect width="1" height="1" clip-path="url(#a)"/><rect width="1" height="1" clip-path="url(#c)"/>'
    result = fold_svg_safe(_svg(body), merge_clips=False, redundant_clips={"a"})
    root = etree.fromstring(result.svg_bytes)
    assert result.dropped_clips == 1
    assert root.xpath("//s:clipPath/@id", namespaces=_NS) == ["b", "c"]
    assert root.xpath("//s:rect[@clip-path]/@clip-path", namespaces=_NS) == ["url(#c)"]


def test_clip_referenced_elsewhere_is_never_removed_or_merged():
    body = CLIPS + '<rect clip-path="url(#b)"/><use href="#b"/>'
    result = fold_svg_safe(_svg(body), redundant_clips={"b"})
    root = etree.fromstring(result.svg_bytes)
    assert "b" in root.xpath("//s:clipPath/@id", namespaces=_NS) and result.dropped_clips == 0


def test_min_count_threshold_matches_the_legacy_default():
    body = "".join('<path d="M0 0L1 1"/>' for _ in range(19))
    assert fold_svg_safe(_svg(body), min_count=20).folded_count == 0
    assert fold_svg_safe(_svg(body + '<path d="M0 0L1 1"/>'), min_count=20).folded_count == 20


def test_styled_paths_fold_only_with_plain_paint_properties():
    plain = '<path d="M0 0L1 1" style="fill:#1f77b4;fill-opacity:0.5"/>'
    risky = '<path d="M2 2L3 3" style="opacity:0.5"/>'
    result = fold_svg_safe(_svg(plain * 2 + risky * 2))
    root = etree.fromstring(result.svg_bytes)
    assert result.folded_count == 2 and len(root.xpath("//s:path[@style='opacity:0.5']", namespaces=_NS)) == 2


def test_risky_features_are_reported():
    body = ('<filter id="f"/><rect filter="url(#f)"/><rect mask="url(#m)"/>'
            '<rect style="mix-blend-mode:multiply"/>')
    assert risky_features(_svg(body)) == ["filters (blur and similar)", "masks", "mix-blend-mode"]
    assert risky_features(_svg("<rect/>")) == []


class Box:
    def __init__(self, left, right, top, bottom):
        self.left, self.right, self.top, self.bottom = left, right, top, bottom

    def __add__(self, other):
        return Box(min(self.left, other.left), max(self.right, other.right),
                   min(self.top, other.top), max(self.bottom, other.bottom))


class FakeElement:
    def __init__(self, attrs, box=None, children=()):
        self.attrs, self.box, self.children, self.tag = attrs, box, list(children), "x"

    def get(self, key, default=None):
        return self.attrs.get(key, default)

    def composed_transform(self):
        return None

    def shape_box(self, transform=None):
        return self.box

    def __iter__(self):
        return iter(self.children)


class FakeInkex:
    def __init__(self, elements, clips):
        self.elements, self.clips = elements, clips

    def load_svg(self, data):
        outer = self

        class Doc:
            def getroot(self):
                class Root:
                    def iter(self):
                        return iter(outer.elements)

                    def getElementById(self, identifier):
                        return outer.clips.get(identifier)
                return Root()
        return Doc()


def test_redundant_clip_detection_requires_containment_and_finite_boxes():
    inf = math.inf
    clips = {
        "panel": FakeElement({}, children=[FakeElement({}, Box(0, 100, 0, 100))]),
        "tight": FakeElement({}, children=[FakeElement({}, Box(0, 8, 0, 8))]),
        "empty": FakeElement({}, children=[FakeElement({}, Box(inf, -inf, inf, -inf))]),
        "relative": FakeElement({"clipPathUnits": "objectBoundingBox"}, children=[FakeElement({}, Box(0, 1, 0, 1))]),
    }
    elements = [
        FakeElement({"clip-path": "url(#panel)"}, Box(10, 20, 10, 20)),
        FakeElement({"clip-path": "url(#tight)"}, Box(0, 80, 0, 50)),
        FakeElement({"clip-path": "url(#empty)"}, Box(1, 2, 1, 2)),
        FakeElement({"clip-path": "url(#relative)"}, Box(0, 1, 0, 1)),
    ]
    assert find_redundant_clips(b"<svg/>", FakeInkex(elements, clips)) == {"panel"}


def _app(path: Path) -> Path:
    executable = path / "Contents" / "MacOS" / "inkscape"
    executable.parent.mkdir(parents=True)
    executable.write_text("#!/bin/sh\n")
    executable.chmod(0o755)
    cache = inkscape_install.bundle_extensions_dir(path) / "inkex" / "__pycache__"
    cache.mkdir(parents=True)
    (cache / "x.pyc").write_bytes(b"pyc")
    return path


def _inkscape_args(tmp_path, runner, cli="/fake/inkscape"):
    return dict(app=tmp_path / "Applications" / "Inkscape.app", extensions_dir=tmp_path / "ext",
                managed_python=tmp_path / "python3", platform_python=Path("/opt/prefix/opt/tool/bin/python"),
                library_path="/opt/prefix/lib", cli=cli, caskroom=tmp_path / "Caskroom" / "inkscape", runner=runner)


def test_inkscape_sync_installs_real_files_and_cleans_bundle_bytecode(tmp_path):
    app = _app(tmp_path / "Applications" / "Inkscape.app")
    calls = []

    def runner(argv, **kwargs):
        calls.append(argv)
        return _result(argv)

    report = inkscape_install.sync_inkscape(**_inkscape_args(tmp_path, runner))
    assert report.status == "changed" and not list(app.rglob("__pycache__"))
    installed = sorted(path.name for path in (tmp_path / "ext").iterdir() if not path.name.startswith("."))
    assert installed == ["fast_pdf_export.inx", "fast_pdf_export.json", "fast_pdf_export.py"]
    config = json.loads((tmp_path / "ext" / "fast_pdf_export.json").read_text())
    assert config["platform_python"] == "/opt/prefix/opt/tool/bin/python"
    assert not any(argv[0] == "/bin/cp" for argv in calls)
    assert inkscape_install.sync_inkscape(**_inkscape_args(tmp_path, runner)).status == "ok"


def test_hung_inkscape_is_moved_to_a_clean_caskroom_copy(tmp_path):
    app = _app(tmp_path / "Applications" / "Inkscape.app")
    version = tmp_path / "Caskroom" / "inkscape" / "1.4"
    (version / ".homebrew-command-wrappers").mkdir(parents=True)
    probes = []

    def runner(argv, **kwargs):
        if argv[-1] == "--version":
            probes.append(argv[0])
            return _result(argv, timed_out=len(probes) == 1)
        if argv[0] == "/bin/cp":
            Path(argv[-1]).mkdir(parents=True)
        return _result(argv)

    report = inkscape_install.sync_inkscape(**_inkscape_args(tmp_path, runner))
    clean = version / "Inkscape.clean.app"
    assert app.is_symlink() and os.readlink(app) == str(clean) and clean.is_dir()
    wrapper = version / ".homebrew-command-wrappers" / "inkscape"
    assert str(clean) in wrapper.read_text() and os.access(wrapper, os.X_OK)
    assert probes == ["/fake/inkscape", "/fake/inkscape"] and report.status == "changed"


def test_non_hang_probe_failure_never_moves_inkscape(tmp_path):
    app = _app(tmp_path / "Applications" / "Inkscape.app")
    (tmp_path / "Caskroom" / "inkscape" / "1.4").mkdir(parents=True)

    def runner(argv, **kwargs):
        assert argv[0] != "/bin/cp"
        return _result(argv, code=1)

    report = inkscape_install.sync_inkscape(**_inkscape_args(tmp_path, runner))
    assert app.is_dir() and not app.is_symlink() and any("not a hang" in w for w in report.warnings)


def test_inkscape_absent_is_skipped(tmp_path):
    report = inkscape_install.sync_inkscape(**_inkscape_args(tmp_path, lambda argv, **kw: pytest.fail("no calls")))
    assert report.status == "skipped"


@pytest.mark.parametrize(("args", "expected"), [
    (["-P", "queue", "-#", "2", "-o", "sides=two", "job.ps"], ([6], False)),
    (["-Pqueue", "-#2", "-osides=two-sided", "a.ps", "b.pdf"], ([3, 4], False)),
    (["-r", "-J", "title.ps", "doc.ps"], ([3], True)),
    (["--", "-weird.ps", "-"], ([1], False)),
    (["-Z", "doc.ps"], None),
    (["-P"], None),
])
def test_lpr_arguments_never_treat_option_values_as_files(args, expected):
    assert okular.parse_lpr_arguments(args) == expected


def _gs(tmp_path) -> str:
    gs = tmp_path / "gs"
    gs.write_text("#!/bin/sh\n")
    gs.chmod(0o755)
    return str(gs)


@pytest.fixture
def valid_pdf():
    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)
    output = BytesIO()
    writer.write(output)
    return output.getvalue()


def test_postscript_jobs_are_converted_and_options_forwarded(tmp_path, valid_pdf):
    job = tmp_path / "job.ps"
    job.write_bytes(b"%!PS-Adobe-3.0\n")
    calls = []

    def run(argv, *, quiet):
        calls.append((list(argv), quiet))
        if argv[0].endswith("gs"):
            Path(next(a for a in argv if a.startswith("-sOutputFile=")).split("=", 1)[1]).write_bytes(valid_pdf)
        return 0

    code = okular.lpr_shim(["-P", "q", "-#", "2", "-r", str(job)], ghostscript=_gs(tmp_path), run=run,
                           execv=lambda *a: pytest.fail("PostScript must not exec lpr directly"))
    assert code == 0 and not job.exists()
    (gs, gs_quiet), (lpr, lpr_quiet) = calls
    assert gs_quiet and not lpr_quiet  # lpr keeps its stderr; gs output is discarded
    assert lpr[:6] == ["/usr/bin/lpr", "-P", "q", "-#", "2", "-r"] and lpr[6].endswith("page-set-0.pdf")


def test_non_postscript_jobs_exec_lpr_unchanged(tmp_path):
    pdf = tmp_path / "doc.pdf"
    pdf.write_bytes(b"%PDF-1.7")
    seen = []
    okular.lpr_shim(["-P", "q", str(pdf)], ghostscript=None, execv=lambda path, argv: seen.append(argv),
                    run=lambda argv, **kw: pytest.fail("no conversion"))
    assert seen == [["/usr/bin/lpr", "-P", "q", str(pdf)]]


def test_conversion_failure_or_missing_ghostscript_submits_nothing(tmp_path):
    job = tmp_path / "job.ps"
    job.write_bytes(b"%!PS\n")

    def run(argv, *, quiet):
        assert argv[0] != "/usr/bin/lpr"
        return 1

    assert okular.lpr_shim([str(job)], ghostscript=_gs(tmp_path), run=run) == 70
    assert okular.lpr_shim([str(job)], ghostscript="relative/gs", run=run) == 69
    assert job.exists()


@pytest.mark.parametrize("invalid_pdf", [b"%PDF-1.4\n", b"%PDF-1.4\nstartxref\n9\n%%EOF\n"])
def test_truncated_converted_pdf_is_not_submitted(tmp_path, invalid_pdf):
    job = tmp_path / "job.ps"
    original = b"%!PS-Adobe-3.0\n"
    job.write_bytes(original)
    gs = _gs(tmp_path)
    staged = []

    def run(argv, *, quiet):
        assert argv[0] == gs and quiet, "CUPS must not receive the truncated output"
        out = Path(next(a.split("=", 1)[1] for a in argv if a.startswith("-sOutputFile=")))
        out.write_bytes(invalid_pdf)
        staged.append(out)
        return 0  # A successful Ghostscript exit alone must not allow submission.

    assert okular.lpr_shim(["-r", str(job)], ghostscript=gs, run=run) == 70
    assert staged and not staged[0].exists()
    assert job.read_bytes() == original


def test_signal_killed_lpr_maps_to_shell_status_and_cleans_up(tmp_path, valid_pdf):
    job = tmp_path / "job.ps"
    job.write_bytes(b"%!PS\n")
    staged = []

    def run(argv, *, quiet):
        if quiet:
            out = Path(next(a for a in argv if a.startswith("-sOutputFile=")).split("=", 1)[1])
            out.write_bytes(valid_pdf)
            staged.append(out)
            return 0
        return -15

    assert okular.lpr_shim([str(job)], ghostscript=_gs(tmp_path), run=run) == 143
    assert staged and not staged[0].exists() and job.exists()


def test_supervised_child_runs_without_a_timeout_and_reports_its_code(tmp_path):
    assert okular.run_supervised(["/bin/sh", "-c", "exit 3"], quiet=True) == 3


def _launcher_runner(calls):
    def runner(argv, **kwargs):
        calls.append(list(argv))
        if argv[0] == "/usr/bin/clang":
            out = Path(argv[argv.index("-o") + 1])
            out.write_text("binary")
            out.chmod(0o755)
        elif argv[0] == "/usr/bin/ditto":
            import shutil
            shutil.copytree(argv[1], argv[2], symlinks=True)
        return _result(argv)
    return runner


def test_launcher_builds_once_per_input_set(tmp_path):
    app = tmp_path / "Applications" / "OkularLauncher.app"
    calls = []
    kwargs = dict(okular_bin="/Applications/okular.app/Contents/MacOS/okular", ghostscript="/opt/prefix/bin/gs",
                  python="/opt/prefix/opt/tool/bin/python", runner=_launcher_runner(calls), staging_root=tmp_path / "s")
    assert okular.build_launcher(app, **kwargs).status == "built"
    info = plistlib.loads((app / "Contents" / "Info.plist").read_bytes())
    assert info["CFBundleDocumentTypes"][0]["LSItemContentTypes"] == ["com.adobe.pdf"] and info["LSUIElement"]
    bin_dir = app / "Contents" / "Resources" / "print-bin"
    assert os.readlink(bin_dir / "lpr") == "lpr-cups" and "macos_pdf_tools.okular" in (bin_dir / "lpr-cups").read_text()
    assert (bin_dir / "ghostscript-path").read_text().strip() == "/opt/prefix/bin/gs"
    clang = next(argv for argv in calls if argv[0] == "/usr/bin/clang")
    assert '-DOKULAR_BIN="/Applications/okular.app/Contents/MacOS/okular"' in clang
    assert any(argv[:4] == ["/usr/bin/codesign", "--force", "--deep", "--sign"] for argv in calls)
    calls.clear()
    assert okular.build_launcher(app, **kwargs).status == "current" and calls == []
    assert okular.build_launcher(app, **{**kwargs, "ghostscript": "/other/gs"}).status == "built"


def test_launcher_rejects_paths_that_would_break_the_define(tmp_path):
    with pytest.raises(okular.InstallError):
        okular.build_launcher(tmp_path / "L.app", okular_bin='/x"y', ghostscript="/gs", python="/py",
                              runner=lambda argv, **kw: pytest.fail("nothing runs"))


class FakeFonts:
    def __init__(self, registered, unreadable=()):
        self.registry = set(registered)
        self.unreadable_paths = set(unreadable)
        self.added, self.dropped = [], []

    def registered(self, prefix):
        return sorted(path for path in self.registry if path.startswith(str(prefix) + "/"))

    def unreadable(self, paths):
        return [path for path in paths if path in self.unreadable_paths]

    def add(self, paths):
        self.added += paths
        self.registry |= set(paths)
        return []

    def drop(self, paths):
        self.dropped += paths
        self.registry -= set(paths)
        return []


def _font(path: Path) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"font")
    return str(path)


def test_newest_texlive_fonts_replace_older_years_and_honor_excludes(tmp_path):
    parent = tmp_path / "texlive"
    old = _font(parent / "2025" / "texmf-dist" / "fonts" / "opentype" / "a.otf")
    keep = _font(parent / "2026" / "texmf-dist" / "fonts" / "opentype" / "public" / "lm" / "lm.otf")
    bad = _font(parent / "2026" / "texmf-dist" / "fonts" / "truetype" / "bad.ttf")
    skip = _font(parent / "2026" / "texmf-dist" / "fonts" / "opentype" / "skip" / "x.otf")
    foreign = str(tmp_path / "Library" / "Fonts" / "user.otf")
    fonts = FakeFonts({old, foreign}, unreadable={bad})
    result = mactex.sync_texlive_fonts(parent, fonts, excludes=["opentype/skip/*"])
    assert fonts.dropped == [old] and fonts.added == [keep] and foreign in fonts.registry
    assert (result.status, result.added, result.dropped, result.excluded) == ("changed", 1, 1, 1)
    assert result.unreadable == (bad,) and skip not in fonts.registry


def test_removed_texlive_drops_every_registration_under_its_parent(tmp_path):
    parent = tmp_path / "texlive"
    parent.mkdir()
    stale = str(parent / "2024" / "texmf-dist" / "fonts" / "x.otf")
    fonts = FakeFonts({stale})
    assert mactex.sync_texlive_fonts(parent, fonts).status == "changed" and fonts.dropped == [stale]
    assert mactex.sync_texlive_fonts(parent, FakeFonts(set())).status == "skipped"


def test_coretext_actuator_batches_through_the_swift_helper(tmp_path):
    calls = []

    def runner(argv, **kwargs):
        calls.append(argv)
        return _result(argv, stdout=b"/usr/local/texlive/2026/a.otf\n")

    fonts = mactex.CoreTextFonts(runner=runner, helper=tmp_path / "helper.swift")
    assert fonts.registered(Path("/usr/local/texlive")) == ["/usr/local/texlive/2026/a.otf"]
    fonts.add([f"/f/{n}.otf" for n in range(501)])
    assert calls[0][2:] == ["list", "/usr/local/texlive"]
    assert [len(argv) - 3 for argv in calls[1:]] == [500, 1]


def test_inkscape_install_wrapper_manifest_and_sync_cli(tmp_path, capsys):
    assert inkscape_install.main(["--wrapper-manifest"]) == 0
    manifest = json.loads(capsys.readouterr().out)
    assert manifest == inkscape_install.wrapper_manifest()
    assert manifest["schema_version"] == 1
    assert manifest["name"] == "inkscape-fast-pdf"

    app = _app(tmp_path / "Applications" / "Inkscape.app")
    ext = tmp_path / "ext"
    rc = inkscape_install.main(
        [
            "sync", "--app", str(app), "--extensions-dir", str(ext),
            "--managed-python", str(tmp_path / "py"), "--platform-python", "/opt/py",
            "--library-path", "/opt/lib", "--cli", "/fake/inkscape",
            "--dry-run", "--json",
        ],
        runner=lambda argv, **kw: _result(argv),
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "changed" and not ext.exists()


def test_okular_wrapper_manifest_update_and_launcher_cli(tmp_path, capsys):
    import httpx

    assert okular.main(["--wrapper-manifest"]) == 0
    manifest = json.loads(capsys.readouterr().out)
    assert manifest == okular.wrapper_manifest()
    assert manifest["schema_version"] == 1
    assert manifest["name"] == "okular-launcher"

    # update --dry-run --json uses mpcore.http_guard + httpx without writing
    seen_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_urls.append(str(request.url))
        if request.url.path.endswith("/master/"):
            return httpx.Response(
                200,
                text='<a href="macos-arm64/">macos-arm64/</a><a href="macos-x86_64/">macos-x86_64/</a>',
            )
        if request.url.path.endswith("/macos-arm64/"):
            return httpx.Response(200, text='<a href="okular-master-4210-macos-clang-arm64.dmg">dmg</a>')
        if request.url.path.endswith("/macos-x86_64/"):
            return httpx.Response(200, text='<a href="okular-master-4209-macos-clang-x86_64.dmg">dmg</a>')
        if request.url.path.endswith("/flat/"):
            return httpx.Response(200, text='<a href="okular-master-4300-macos-arm64.dmg">dmg</a>')
        return httpx.Response(404, text="not found")

    transport = httpx.MockTransport(handler)
    resolver = lambda host: ["93.184.216.34"]  # noqa: E731
    target_app = tmp_path / "Applications" / "okular.app"
    receipt = tmp_path / "okular.json"

    def sysctl_runner(argv, **kw):
        if argv[0] == "/usr/sbin/sysctl":
            return _result(argv, stdout=b"1\n")
        return _result(argv)

    rc = okular.main(
        [
            "update", "--target", str(target_app), "--receipt", str(receipt),
            "--dry-run", "--json",
        ],
        runner=sysctl_runner,
        transport=transport,
        resolver=resolver,
    )
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "changed" and out["outcome"] == "planned" and out["version"] == "4210"
    assert out["url"] == "https://cdn.kde.org/ci-builds/graphics/okular/master/macos-arm64/okular-master-4210-macos-clang-arm64.dmg"
    assert seen_urls == ["https://cdn.kde.org/ci-builds/graphics/okular/master/macos-arm64/"]
    assert not target_app.exists() and not receipt.exists()

    # launcher --dry-run --json
    launcher_app = tmp_path / "Applications" / "OkularLauncher.app"
    rc = okular.main(
        [
            "launcher", "--app", str(launcher_app),
            "--okular-bin", "/Applications/okular.app/Contents/MacOS/okular",
            "--ghostscript", "/opt/homebrew/bin/gs", "--python", "/usr/bin/python3",
            "--dry-run", "--json",
        ],
        runner=lambda argv, **kw: pytest.fail("dry-run must not compile"),
    )
    assert rc == 0
    lout = json.loads(capsys.readouterr().out)
    assert lout["dry_run"] is True and lout["current"] is False and lout["status"] == "changed"

    # manifest passes --config "{okular_config}" and CLI handles present, missing, and unexpanded values
    phases = {p["name"]: p for p in manifest["phases"]}
    assert phases["okular-update"]["argv"] == ["okular-launcher", "update", "--config", "{okular_config}"]
    assert manifest["commands"]["okular-update"]["argv"] == ["okular-launcher", "update", "--config", "{okular_config}"]

    custom_target = tmp_path / "CustomApps" / "okular.app"
    okular_toml = tmp_path / "okular.toml"
    okular_toml.write_text(
        f'target = "{custom_target}"\nindex_url = "https://cdn.kde.org/ci-builds/graphics/okular/master/"\n',
        encoding="utf-8",
    )
    seen_urls.clear()
    rc = okular.main(
        ["update", "--config", str(okular_toml), "--receipt", str(receipt), "--dry-run", "--json"],
        runner=sysctl_runner,
        transport=transport,
        resolver=resolver,
    )
    assert rc == 0
    cfg_out = json.loads(capsys.readouterr().out)
    assert cfg_out["target"] == str(custom_target) and cfg_out["version"] == "4210"
    assert cfg_out["url"] == "https://cdn.kde.org/ci-builds/graphics/okular/master/macos-arm64/okular-master-4210-macos-clang-arm64.dmg"
    assert seen_urls == [
        "https://cdn.kde.org/ci-builds/graphics/okular/master/",
        "https://cdn.kde.org/ci-builds/graphics/okular/master/macos-arm64/",
    ]

    # Top-level --config before subcommand works too, and missing/unexpanded placeholders fall back cleanly
    rc = okular.main(
        ["--config", str(okular_toml), "update", "--receipt", str(receipt), "--dry-run", "--json"],
        runner=sysctl_runner,
        transport=transport,
        resolver=resolver,
    )
    assert rc == 0
    assert json.loads(capsys.readouterr().out)["target"] == str(custom_target)

    for ignored in ("{okular_config}", str(tmp_path / "missing.toml")):
        rc = okular.main(
            ["update", "--config", ignored, "--receipt", str(receipt), "--dry-run", "--json"],
            runner=sysctl_runner,
            transport=transport,
            resolver=resolver,
        )
        assert rc == 0
        assert json.loads(capsys.readouterr().out)["target"] == str(okular.DEFAULT_OKULAR_APP)


def test_okular_resolve_index_url_arch_placeholder_and_overrides():
    import httpx

    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        if request.url.path.endswith("/macos-arm64/"):
            return httpx.Response(
                200,
                text=(
                    '<a href="okular-master-8357-macos-clang-arm64.dmg">old</a>'
                    '<a href="okular-master-8358-macos-clang-arm64.dmg">new</a>'
                ),
            )
        if request.url.path.endswith("/macos-x86_64/"):
            return httpx.Response(200, text='<a href="okular-master-8356-macos-clang-x86_64.dmg">x86</a>')
        if request.url.path.endswith("/custom-flat/"):
            return httpx.Response(200, text='<a href="okular-master-9001-macos-arm64.dmg">flat</a>')
        if request.url.path.endswith("/master/"):
            return httpx.Response(200, text='<a href="macos-arm64/">arm64</a><a href="macos-x86_64/">x86</a>')
        return httpx.Response(200, text="<html>empty</html>")

    transport = httpx.MockTransport(handler)
    resolver = lambda host: ["93.184.216.34"]  # noqa: E731

    # Default URL uses {arch} placeholder for both arm64 and x86_64.
    assert "{arch}" in okular.DEFAULT_OKULAR_INDEX_URL
    ver, url = okular.resolve_latest_okular_dmg(arch="arm64", transport=transport, resolver=resolver)
    assert (ver, url) == (
        "8358",
        "https://cdn.kde.org/ci-builds/graphics/okular/master/macos-arm64/okular-master-8358-macos-clang-arm64.dmg",
    )
    ver_x, url_x = okular.resolve_latest_okular_dmg(arch="x86_64", transport=transport, resolver=resolver)
    assert (ver_x, url_x) == (
        "8356",
        "https://cdn.kde.org/ci-builds/graphics/okular/master/macos-x86_64/okular-master-8356-macos-clang-x86_64.dmg",
    )

    # Direct flat override URL without {arch} lists DMGs directly without descending.
    seen.clear()
    ver_flat, url_flat = okular.resolve_latest_okular_dmg(
        "https://cdn.kde.org/custom-flat/", arch="arm64", transport=transport, resolver=resolver,
    )
    assert (ver_flat, url_flat) == ("9001", "https://cdn.kde.org/custom-flat/okular-master-9001-macos-arm64.dmg")
    assert seen == ["https://cdn.kde.org/custom-flat/"]

    # Parent override URL without {arch} (like legacy okular.toml) descends into macos-<arch>/.
    seen.clear()
    ver_parent, url_parent = okular.resolve_latest_okular_dmg(
        "https://cdn.kde.org/ci-builds/graphics/okular/master/", arch="x86_64", transport=transport, resolver=resolver,
    )
    assert (ver_parent, url_parent) == (
        "8356",
        "https://cdn.kde.org/ci-builds/graphics/okular/master/macos-x86_64/okular-master-8356-macos-clang-x86_64.dmg",
    )
    assert seen == [
        "https://cdn.kde.org/ci-builds/graphics/okular/master/",
        "https://cdn.kde.org/ci-builds/graphics/okular/master/macos-x86_64/",
    ]

    # Non-HTTPS URL is still rejected by egress policy.
    with pytest.raises(okular.InstallError, match="Blocked Okular egress URL"):
        okular.resolve_latest_okular_dmg(
            "http://cdn.kde.org/ci-builds/graphics/okular/master/macos-{arch}/",
            arch="arm64",
            transport=transport,
            resolver=resolver,
        )


def test_okular_config_calls_ensure_local_before_reading(tmp_path: Path, monkeypatch) -> None:
    """S-59: _load_okular_config hydrates iCloud dataless config before reading."""
    cfg = tmp_path / "okular.toml"
    cfg.write_text('target = "/Applications/okular.app"\n', encoding="utf-8")
    hydrated: list[Path] = []
    monkeypatch.setattr(okular, "ensure_local", lambda path: hydrated.append(Path(path)) or False)
    data = okular._load_okular_config(str(cfg))
    assert hydrated == [cfg]
    assert data == {"target": "/Applications/okular.app"}


def test_okular_receipt_uses_profile_state_dir_and_legacy_version_fallback(tmp_path, monkeypatch):
    import httpx

    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))

    # Without MACTRL_PROFILE or MACTRL_STATE_DIR, default state_dir is ~/Library/Application Support/mactrl.
    monkeypatch.delenv("MACTRL_PROFILE", raising=False)
    monkeypatch.delenv("MACCTL_PROFILE", raising=False)
    monkeypatch.delenv("MACTRL_STATE_DIR", raising=False)
    assert okular._default_receipt_path() == (
        fake_home / "Library" / "Application Support" / "mactrl" / "okular" / "okular.json"
    )

    # With MACTRL_PROFILE pointing to a profile YAML, state_dir comes from the profile.
    custom_state = tmp_path / "profile-state"
    profile_yaml = tmp_path / "workstation.yaml"
    profile_yaml.write_text(f'state_dir: "{custom_state}"\nservices: []\n', encoding="utf-8")
    monkeypatch.setenv("MACTRL_PROFILE", str(profile_yaml))
    assert okular._default_receipt_path() == custom_state / "okular" / "okular.json"

    # Receipt stored under <state_dir>/okular/okular.json marks the build current.
    target_app = tmp_path / "Applications" / "okular.app"
    target_app.mkdir(parents=True)
    receipt = custom_state / "okular" / "okular.json"
    receipt.parent.mkdir(parents=True)
    receipt.write_text(json.dumps({"path": str(target_app), "version": "8358"}), encoding="utf-8")

    transport = httpx.MockTransport(
        lambda req: httpx.Response(200, text='<a href="okular-master-8358-macos-clang-arm64.dmg">dmg</a>')
    )
    resolver = lambda host: ["93.184.216.34"]  # noqa: E731
    sysctl_arm64 = lambda argv, **kw: _result(argv, stdout=b"1\n")  # noqa: E731

    outcome = okular.update_okular(
        target=target_app, dry_run=True, runner=sysctl_arm64, transport=transport, resolver=resolver,
    )
    assert outcome.status == "current" and outcome.version == "8358"

    # Explicit state_dir overrides profile state_dir, and explicit receipt_path overrides both.
    other_state = tmp_path / "other-state"
    outcome_planned = okular.update_okular(
        target=target_app, state_dir=other_state, dry_run=True,
        runner=sysctl_arm64, transport=transport, resolver=resolver,
    )
    assert outcome_planned.status == "planned"
    outcome_explicit = okular.update_okular(
        target=target_app, state_dir=other_state, receipt_path=receipt, dry_run=True,
        runner=sysctl_arm64, transport=transport, resolver=resolver,
    )
    assert outcome_explicit.status == "current"

    # Legacy shell updater version file (~/.local/share/macosconfigs/okular/version) acts as fallback
    # only for DEFAULT_OKULAR_APP when no receipt exists yet.
    legacy_file = fake_home / ".local" / "share" / "macosconfigs" / "okular" / "version"
    legacy_file.parent.mkdir(parents=True)
    legacy_file.write_text("8358\n", encoding="utf-8")
    monkeypatch.setattr(okular, "DEFAULT_OKULAR_APP", target_app)
    assert okular._read_receipt_version(
        other_state / "okular" / "okular.json", target_app, legacy_version_path=legacy_file,
    ) == "8358"
    outcome_legacy = okular.update_okular(
        target=target_app, state_dir=other_state, dry_run=True,
        runner=sysctl_arm64, transport=transport, resolver=resolver,
    )
    assert outcome_legacy.status == "current"
    # Non-default target does NOT read the legacy version file.
    other_target = tmp_path / "Other" / "okular.app"
    other_target.mkdir(parents=True)
    assert okular._read_receipt_version(
        other_state / "okular" / "okular.json", other_target, legacy_version_path=legacy_file,
    ) is None


def test_uv_python_path_stabilization_and_site_packages_omission(tmp_path, monkeypatch):
    home = tmp_path / "home"
    uv_root = home / ".local" / "share" / "uv" / "python" / "cpython-3.15.2-macos-aarch64-none"
    uv_bin = uv_root / "bin" / "python3"
    uv_bin.parent.mkdir(parents=True)
    uv_bin.write_text("#!/bin/sh\n")
    uv_bin.chmod(0o755)
    stable_bin = home / ".local" / "bin" / "python3"
    stable_bin.parent.mkdir(parents=True)
    stable_bin.symlink_to(uv_bin)

    uv_site = uv_root / "lib" / "python3.15" / "site-packages"
    uv_pkg_file = uv_site / "macos_pdf_tools" / "okular.py"
    uv_ink_file = uv_site / "macos_pdf_tools" / "inkscape_install.py"
    uv_core_file = uv_site / "mpcore" / "__init__.py"
    for f in (uv_pkg_file, uv_ink_file, uv_core_file):
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text("# stub\n")

    assert stable_path(uv_bin) == stable_bin
    assert stable_path(uv_root / "bin" / "python3.15") == stable_bin
    assert in_versioned_interpreter(uv_site) is True
    assert in_versioned_interpreter(tmp_path / "src") is False

    monkeypatch.setattr(mpcore, "__file__", str(uv_core_file))
    for pkg_file in (uv_pkg_file, uv_ink_file):
        assert _paths._standalone_import_roots_for(pkg_file) == []

    shim = okular._shim_script(str(stable_bin), _paths._standalone_import_roots_for(uv_pkg_file)).decode("utf-8")
    assert "PYTHONPATH=" not in shim
    assert f"exec '{stable_bin}' -P -B -m macos_pdf_tools.okular" in shim


