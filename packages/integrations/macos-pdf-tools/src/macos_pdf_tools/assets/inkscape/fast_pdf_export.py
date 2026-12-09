"""Inkscape output extension: write PDF with cairosvg instead of Inkscape's PDF writer.

Runs in Inkscape's bundled Python (it has inkex but not cairosvg). The conversion runs in
the managed Python (`cairosvg`), optional folding in the platform Python (`macos_pdf_tools`);
both interpreters are recorded in fast_pdf_export.json by `mactrl inkscape`.
"""
import json
import math
import os
import re
import subprocess
import sys

import inkex
from inkex import Boolean
from inkex.extensions import OutputExtension

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG = os.path.join(HERE, "fast_pdf_export.json")
PT_PER_PX = 0.75
CONVERT = (
    "import cairosvg, sys\n"
    "cairosvg.svg2pdf(url=sys.argv[1], write_to=sys.argv[2],\n"
    "                 output_width=float(sys.argv[3]), output_height=float(sys.argv[4]))\n"
)


def page_size_pt(svg):
    """Page size Inkscape itself would write: px * 0.75, rounded up when <inkscape:page> exists."""
    page = svg.findone(".//inkscape:page")

    def number(value):
        match = re.match(r"\s*(-?[\d.]+)", str(value)) if value is not None else None
        return float(match.group(1)) if match else None

    if page is not None:
        width, height = number(page.get("width")), number(page.get("height"))
        if width and height:
            return math.ceil(width * PT_PER_PX), math.ceil(height * PT_PER_PX)
    width, height = number(svg.get("width")), number(svg.get("height"))
    if not (width and height):
        box = (svg.get("viewBox") or "").split()
        if len(box) == 4:
            width, height = float(box[2]), float(box[3])
    if not (width and height):
        return None, None
    return width * PT_PER_PX, height * PT_PER_PX


def run_quietly(argv, env):
    """Run a helper interpreter; None when it cannot start (missing or broken interpreter)."""
    try:
        return subprocess.run(argv, capture_output=True, text=True, env=env)
    except OSError:
        return None


class FastPdfExport(OutputExtension):
    """Convert the current document with cairosvg.

    preprocess() is deliberately not called: it converts text to paths and unlinks clones,
    which are exactly what this export preserves.
    """

    def add_arguments(self, pars):
        pars.add_argument("--fold", type=Boolean, default=False)
        pars.add_argument("--tab", default="options")

    def save(self, stream):
        try:
            with open(CONFIG, encoding="utf-8") as handle:
                config = json.load(handle)
        except (OSError, ValueError):
            inkex.errormsg("fast_pdf_export.json is missing; run `mactrl inkscape`.")
            sys.exit(1)
        managed = os.path.expanduser(config["managed_python"])
        env = dict(os.environ)
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["DYLD_FALLBACK_LIBRARY_PATH"] = os.pathsep.join(
            item for item in (config["library_path"], env.get("DYLD_FALLBACK_LIBRARY_PATH", "")) if item)
        source = os.path.join(self.tempdir, "in.svg")
        target = os.path.join(self.tempdir, "out.pdf")
        with open(source, "wb") as handle:
            handle.write(self.svg.tostring())
        fold_env = dict(env)
        fold_env["PYTHONPATH"] = os.pathsep.join(config.get("fold_pythonpath") or [])
        # The managed Python has inkex's dependencies (redundant-clip removal works there);
        # the platform Python is the fallback. A missing interpreter only costs the optional steps.
        helpers = [(managed, fold_env), (config["platform_python"], env)]
        labels = []
        for python, helper_env in helpers:
            risky = run_quietly([python, "-P", "-B", "-m", "macos_pdf_tools.inkscape", "check", source], helper_env)
            if risky is not None and risky.returncode == 0:
                labels = [line for line in risky.stdout.splitlines() if line.strip()]
                break
        else:
            inkex.errormsg("Could not check for unsupported features (no helper interpreter answered).")
        if labels:
            inkex.errormsg("cairosvg does not support these features; they will be missing from the PDF:\n"
                           + "".join(f"  - {label}\n" for label in labels)
                           + "Use File > Save a Copy > Portable Document Format to keep them.")
        width, height = page_size_pt(self.svg)
        if not width or not height:
            inkex.errormsg("Cannot read the page size; export aborted.")
            sys.exit(1)
        if not os.path.exists(managed):
            inkex.errormsg(f"{managed} not found; run `mactrl sync-python`.")
            sys.exit(1)
        if self.options.fold:
            folded = os.path.join(self.tempdir, "folded.svg")
            errors = []
            for python, helper_env in helpers:
                result = run_quietly([python, "-P", "-B", "-m", "macos_pdf_tools.inkscape", "fold", source, folded,
                                      "--inkex-path", config["inkex_path"]], helper_env)
                if result is not None and result.returncode == 0 and os.path.exists(folded):
                    source = folded
                    if result.stderr.strip():
                        inkex.errormsg("Folding:\n" + result.stderr.strip())
                    break
                errors.append(f"{python}: " + ((result.stderr or "")[:300] if result is not None else "not runnable"))
            else:
                # Folding only saves space; its failure must not block the export.
                inkex.errormsg("Folding failed and was skipped:\n" + "\n".join(errors))
        result = subprocess.run(
            [managed, "-B", "-c", CONVERT, source, target, str(width / PT_PER_PX), str(height / PT_PER_PX)],
            capture_output=True, text=True, env=env)
        if result.returncode != 0 or not os.path.exists(target) or os.path.getsize(target) == 0:
            message = (result.stderr or "").strip() or "cairosvg produced no PDF"
            if "No module named" in message and "cairosvg" in message:
                message += "\n\nRun `mactrl sync-python` (cairosvg is a declared requirement)."
            inkex.errormsg("Export failed:\n" + message[-1500:])
            sys.exit(1)
        with open(target, "rb") as handle:
            stream.write(handle.read())


if __name__ == "__main__":
    FastPdfExport().run()
