"""Re-audit fixes on the desktop side: Okular launcher identity, fold on matplotlib SVGs, and Inkscape extension IDs."""

from __future__ import annotations

import importlib.util
from pathlib import Path
import plistlib
import shutil
import subprocess
import sys
import types

from lxml import etree
import pytest

from mpcore.process import ProcessResult
from macos_pdf_tools import inkscape_install, okular
from macos_pdf_tools.inkscape import fold_svg_safe

_SVG = "http://www.w3.org/2000/svg"


def _result(argv, code=0, stdout=b""):
    return ProcessResult(argv=list(argv), returncode=code, stdout=stdout, stderr=b"", timed_out=False, duration_ms=0)


def _launcher_runner(calls, lsregister_code=0):
    def runner(argv, **kwargs):
        calls.append(list(argv))
        if argv[0] == "/usr/bin/clang":
            out = Path(argv[argv.index("-o") + 1])
            out.write_text("binary")
            out.chmod(0o755)
        elif argv[0] == "/usr/bin/ditto":
            shutil.copytree(argv[1], argv[2], symlinks=True)
        elif argv[0] == okular.LSREGISTER:
            return _result(argv, code=lsregister_code)
        return _result(argv)
    return runner


def test_launcher_keeps_the_legacy_bundle_id_and_an_importable_shim(tmp_path):
    app = tmp_path / "OkularLauncher.app"
    okular.build_launcher(app, okular_bin="/Applications/okular.app/Contents/MacOS/okular", ghostscript="/gs",
                          python="/py", runner=_launcher_runner([]), staging_root=tmp_path / "s")
    assert plistlib.loads((app / "Contents" / "Info.plist").read_bytes())["CFBundleIdentifier"] == "com.user.okularlauncher"
    shim = (app / "Contents" / "Resources" / "print-bin" / "lpr-cups").read_text()
    assert "-P -B -m macos_pdf_tools.okular" in shim and "PYTHONPATH=" in shim
    roots = shim.split("PYTHONPATH=", 1)[1].split("\n", 1)[0].strip("'").split(":")
    probe = subprocess.run([sys.executable, "-P", "-c", "import macos_pdf_tools.okular"], env={"PYTHONPATH": ":".join(roots)},
                           capture_output=True, text=True)
    assert probe.returncode == 0, probe.stderr


def test_launcher_fails_when_lsregister_fails(tmp_path):
    with pytest.raises(okular.InstallError, match="lsregister"):
        okular.build_launcher(tmp_path / "L.app", okular_bin="/o", ghostscript="/gs", python="/py",
                              runner=_launcher_runner([], lsregister_code=1), staging_root=tmp_path / "s")


MATPLOTLIB = f'''<svg xmlns="{_SVG}" xmlns:xlink="http://www.w3.org/1999/xlink">
 <defs><style type="text/css">*{{stroke-linejoin: round; stroke-linecap: butt}}</style>
  <clipPath id="p1"><rect x="0" y="0" width="100" height="100"/></clipPath></defs>
 {"".join(f'<path d="M 0 -3 L 3 3 L -3 3 z" transform="translate({i} 5)" clip-path="url(#p1)" style="fill: #1f77b4; fill-opacity: 0.5"/>' for i in range(25))}
</svg>'''


def test_matplotlib_svgs_with_a_universal_style_sheet_fold():
    result = fold_svg_safe(MATPLOTLIB.encode(), min_count=20)
    assert result.fallback_reason is None and result.folded_count == 25
    root = etree.fromstring(result.svg_bytes)
    assert len(root.findall(f".//{{{_SVG}}}use")) == 25
    blocked = MATPLOTLIB.replace("*{stroke", "path{stroke")
    assert fold_svg_safe(blocked.encode(), min_count=20).fallback_reason == "stylesheet_or_dynamic_content"


def test_extension_degrades_when_a_helper_interpreter_is_missing(monkeypatch):
    fake = types.ModuleType("inkex")
    fake.Boolean = bool
    fake.errormsg = lambda message: None
    extensions = types.ModuleType("inkex.extensions")
    extensions.OutputExtension = object
    monkeypatch.setitem(sys.modules, "inkex", fake)
    monkeypatch.setitem(sys.modules, "inkex.extensions", extensions)
    path = Path(okular.__file__).parent / "assets" / "inkscape" / "fast_pdf_export.py"
    spec = importlib.util.spec_from_file_location("mp_fast_pdf_export_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module.run_quietly(["/nonexistent/python3", "-c", "pass"], {}) is None


def _inx_id(path: Path) -> str:
    ns = "{http://www.inkscape.org/namespace/inkscape/extension}"
    return etree.parse(str(path)).getroot().find(f"{ns}id").text


def test_inkscape_extension_id_override_and_idempotence(tmp_path):
    app = tmp_path / "Inkscape.app"
    (app / "Contents" / "MacOS").mkdir(parents=True)
    generic, legacy = tmp_path / "generic", tmp_path / "legacy"
    inkscape_install.sync_inkscape(
        app=app, extensions_dir=generic, managed_python=tmp_path / "py",
        platform_python=Path("/py"), library_path="/lib", cli=None, caskroom=None,
        runner=lambda argv, **kw: _result(argv),
    )
    assert _inx_id(generic / "fast_pdf_export.inx") == "org.macos-platform.output.fast_pdf"
    inkscape_install.sync_inkscape(
        app=app, extensions_dir=legacy, managed_python=tmp_path / "py",
        platform_python=Path("/py"), library_path="/lib", cli=None, caskroom=None,
        runner=lambda argv, **kw: _result(argv),
        extension_id="example.output.fast_pdf",
    )
    custom = (legacy / "fast_pdf_export.inx").read_bytes()
    assert _inx_id(legacy / "fast_pdf_export.inx") == "example.output.fast_pdf"
    assert b"fast_pdf_export.py" in custom and b"Fast PDF (cairosvg)" in custom
    report = inkscape_install.sync_inkscape(
        app=app, extensions_dir=legacy, managed_python=tmp_path / "py",
        platform_python=Path("/py"), library_path="/lib", cli=None, caskroom=None,
        runner=lambda argv, **kw: _result(argv),
        extension_id="example.output.fast_pdf",
    )
    assert not any("fast_pdf_export.inx" in action for action in report.actions)  # idempotent
