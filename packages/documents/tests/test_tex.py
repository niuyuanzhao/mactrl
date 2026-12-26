"""TeX builds: legacy result shape, argv, pretex fingerprint, .aux parsing, fallbacks, and cache sweep."""

from __future__ import annotations

import hashlib
import os
import time
from pathlib import Path

import pytest

from mpcore.process import ProcessResult
from mpdocuments import tex
from mpdocuments.tex import TexBuilder, texbuild_cache_sweep

_AUX = r"""\relax
\providecommand\hyper@newdestlabel[2]{}
\newlabel{sec:intro}{{1}{1}{Introduction}{section.1}{}}
\newlabel{sec:intro@cref}{{[section][1][]1}{[1][1][]1}}
\newlabel{fig:plot}{{2}{3}{A plot}{figure.caption.4}{}}
\newlabel{eq:main}{{3}{2}}
\bibcite{hsu2019}{{1}{2019}{{Hsu et~al.}}{{Hsu, M{\"u}ller}}}
\bibcite{plain}{4}
\@writefile{toc}{\contentsline {section}{\numberline {1}Introduction}{1}{section.1}\protected@file@percent }
\@writefile{toc}{\contentsline {subsection}{\numberline {1.1}Setting $x$ up}{2}{subsection.1.1}}
\@writefile{toc}{\contentsline {section}{Acknowledgments}{9}{section*.9}}
\@input{chapter.aux}
"""


class FakeLatexmk:
    def __init__(self, *, aux: str = _AUX, timed_out: bool = False, rc: int = 0, probe_text: str = "") -> None:
        self.calls: list[list[str]] = []
        self.aux, self.timed_out, self.rc, self.probe_text = aux, timed_out, rc, probe_text

    def __call__(self, argv, *, cwd, timeout):
        self.calls.append(list(argv))
        if "latexmk" in " ".join(argv):
            outdir = Path(next(a for a in argv if a.startswith("-outdir=")).split("=", 1)[1])
            stem = Path(argv[-1]).stem
            if not self.timed_out:
                (outdir / f"{stem}.aux").write_text(self.aux, encoding="utf-8")
                (outdir / "chapter.aux").write_text(r"\newlabel{thm:a}{{2.1}{5}{}{theorem.2.1}{}}", encoding="utf-8")
                (outdir / f"{stem}.bbl").write_text("\\begin{thebibliography}{1}\\end{thebibliography}",
                                                    encoding="utf-8")
                (outdir / f"{stem}.pdf").write_bytes(b"%PDF-1.4\n")
            (outdir / f"{stem}.log").write_text("! Undefined control sequence.\nmain.tex:12: oops\nok\n",
                                                encoding="utf-8")
            return ProcessResult(argv=list(argv), returncode=None if self.timed_out else self.rc, stdout=b"",
                                 stderr=b"", timed_out=self.timed_out, duration_ms=1.0)
        if argv[0].endswith("pdftotext"):
            Path(argv[-1]).write_text(self.probe_text, encoding="utf-8")
        return ProcessResult(argv=list(argv), returncode=0, stdout=b"Pages: 2\n", stderr=b"", timed_out=False,
                             duration_ms=1.0)


def _builder(tmp_path: Path, runner, **kwargs) -> TexBuilder:
    tool = tmp_path / "bin"
    tool.mkdir(exist_ok=True)
    for name in ("latexmk", "pdftotext"):
        exe = tool / name
        exe.write_text("#!/bin/sh\n", encoding="utf-8")
        exe.chmod(0o755)
    return TexBuilder(tmp_path / "docs", tmp_path / "cache", runner=runner, latexmk=str(tool / "latexmk"),
                      pdftotext=str(tool / "pdftotext"), **kwargs)


def _docs(tmp_path: Path, source: str = "\\documentclass{article}\\usepackage[numbers]{natbib}\n") -> Path:
    docs = tmp_path / "docs" / "paper"
    docs.mkdir(parents=True, exist_ok=True)
    (docs / "main.tex").write_text(source, encoding="utf-8")
    return docs


def test_build_returns_legacy_result_shape(tmp_path: Path) -> None:
    _docs(tmp_path)
    runner = FakeLatexmk(probe_text="x TPRB0 Section 1 TPRE0 y TPRB1 ?? TPRE1")
    result = _builder(tmp_path, runner, wrap=lambda argv: ["WRAP", *argv]).build(
        "paper/main.tex", calls=["cref:sec:intro", "autoref:fig:plot", "bad call \\x"])
    assert result["ok"] is True and result["source"] == "compiled" and result["engine"] == "pdf"
    assert result["citestyle"] == "numeric" and result["errors"] == 2
    assert result["first_error"] == "! Undefined control sequence."
    assert result["labels"]["sec:intro"] == {"n": "1", "t": "section"}
    assert result["labels"]["fig:plot"] == {"n": "2", "t": "figure"}
    assert result["labels"]["eq:main"] == {"n": "3", "t": ""}
    assert result["labels"]["thm:a"] == {"n": "2.1", "t": "theorem"}
    assert "sec:intro@cref" not in result["labels"]
    assert result["cites"] == {"hsu2019": {"n": "1", "y": "2019", "s": "Hsu et al."}, "plain": {"n": "4"}}
    assert result["toc"] == [{"k": "section", "n": "1", "t": "Introduction"},
                             {"k": "subsection", "n": "1.1", "t": "Setting up"}]
    assert result["calls"] == {"cref:sec:intro": "Section 1"}
    assert result["bbl"].startswith("\\begin{thebibliography}") and isinstance(result["ms"], int)
    argv = next(call for call in runner.calls if "latexmk" in " ".join(call))
    assert argv[0] == "WRAP" and "/usr/bin/env" in argv and "openin_any=p" in argv and "openout_any=p" in argv
    assert "-norc" in argv and "-no-shell-escape" in argv and "-interaction=nonstopmode" in argv
    assert argv[-2:] == ["--", "main.tex"]
    assert any(a.startswith("-usepretex=\\AtEndDocument") for a in argv) and "-g" in argv


def test_pretex_fingerprint_forces_rebuild_only_when_changed(tmp_path: Path) -> None:
    _docs(tmp_path)
    runner = FakeLatexmk()
    builder = _builder(tmp_path, runner)
    builder.build("paper/main.tex", calls=["cref:sec:intro"])
    builder.build("paper/main.tex", calls=["cref:sec:intro"])
    builder.build("paper/main.tex", calls=["Cref:sec:intro"])
    flags = ["-g" in call for call in runner.calls if "latexmk" in " ".join(call)]
    assert flags == [True, False, True]


def test_negative_control_scratch_copy_without_fingerprint_never_forces(tmp_path: Path) -> None:
    """Mutation check on a scratch copy: without the fingerprint comparison a changed probe list is not rebuilt."""
    source = Path(tex.__file__).read_text(encoding="utf-8")
    guard = "if previous != fingerprint:"
    assert guard in source
    namespace: dict[str, object] = {"__name__": "mpdocuments.mutated_tex", "__package__": "mpdocuments"}
    exec(compile(source.replace(guard, "if previous is None:"), "mutated_tex", "exec"), namespace)
    _docs(tmp_path)
    runner = FakeLatexmk()
    tool = tmp_path / "bin"
    tool.mkdir()
    (tool / "latexmk").write_text("#!/bin/sh\n", encoding="utf-8")
    (tool / "latexmk").chmod(0o755)
    mutated = namespace["TexBuilder"](tmp_path / "docs", tmp_path / "cache", runner=runner,
                                      latexmk=str(tool / "latexmk"))
    mutated.build("paper/main.tex", calls=["cref:sec:intro"])
    mutated.build("paper/main.tex", calls=["Cref:sec:intro"])
    flags = ["-g" in call for call in runner.calls if "latexmk" in " ".join(call)]
    assert flags == [True, False]   # the real builder yields [True, True] for this sequence


def test_engine_and_cite_style_detection() -> None:
    assert tex.engine_flag("% !TEX program = xelatex\n") == "-xelatex"
    assert tex.engine_flag("\\usepackage{fontspec}") == "-xelatex"
    assert tex.engine_flag("% \\usepackage{fontspec}\n") == "-pdf"
    assert tex.engine_flag("\\documentclass{ctexart}") == "-xelatex"
    assert tex.cite_style("\\setcitestyle{authoryear}") == "authoryear"
    assert tex.cite_style("\\usepackage[super]{natbib}") == "numeric"
    assert tex.clean("M{\\\"u}ller~and \\'{e}t\\'e") == "Müller and été"
    pretex, used = tex.pretex_for(["crefrange:a,b", "crefrange:a", "autoref:x,y", "cref:a,b", "cref:a,b"])
    assert used == ["crefrange:a,b", "cref:a,b"] and "TPRB1 \\ifdefined\\cref\\cref{a,b}\\fi{} TPRE1" in pretex


def test_timeout_failure_existing_aux_and_missing_latexmk(tmp_path: Path) -> None:
    docs = _docs(tmp_path)
    timed = _builder(tmp_path, FakeLatexmk(timed_out=True)).build("paper/main.tex", calls=["cref:a"])
    assert timed["ok"] is False and timed["why"] == "timeout" and timed["rc"] is None
    out_dirs = list((tmp_path / "cache" / "texbuild").iterdir())
    assert not (out_dirs[0] / ".tp-pretex").exists()

    # A fresh user-built .aux beside the source is used when compilation produced nothing.
    (docs / "main.aux").write_text(_AUX.replace("\\@input{chapter.aux}", ""), encoding="utf-8")
    newer = time.time() + 5
    os.utime(docs / "main.aux", (newer, newer))
    fallback = _builder(tmp_path, FakeLatexmk(timed_out=True)).build("paper/main.tex")
    assert fallback["ok"] is True and fallback["source"] == "existing" and "sec:intro" in fallback["labels"]
    # A stale .aux (older than a source file) is ignored.
    os.utime(docs / "main.aux", (newer - 3600, newer - 3600))
    assert _builder(tmp_path, FakeLatexmk(timed_out=True)).build("paper/main.tex")["ok"] is False

    missing = TexBuilder(tmp_path / "docs", tmp_path / "cache", runner=FakeLatexmk(),
                         latexmk=str(tmp_path / "nope")).build("paper/main.tex")
    assert missing["why"] == "no-latexmk" and missing["engine"] is None


def test_path_validation_raises_value_error(tmp_path: Path) -> None:
    docs = _docs(tmp_path)
    (tmp_path / "docs" / "notes.txt").write_text("x", encoding="utf-8")
    (docs / "-e=evil.tex").write_text("\\documentclass{article}", encoding="utf-8")
    builder = _builder(tmp_path, FakeLatexmk())
    for bad in ("", "../main.tex", "notes.txt", "paper/missing.tex", "paper/-e=evil.tex"):
        with pytest.raises(ValueError):
            builder.build(bad)


def test_parse_aux_contains_at_input_within_aux_root(tmp_path: Path) -> None:
    secret = tmp_path / "secret.aux"
    secret.write_text(r"\newlabel{leaked}{{9}{9}}", encoding="utf-8")
    sub = tmp_path / "sub"
    sub.mkdir()
    main_aux = sub / "main.aux"
    main_aux.write_text(
        f"\\@input{{{secret}}}\n\\@input{{../secret.aux}}\n\\newlabel{{ok}}{{{{1}}{{1}}}}\n",
        encoding="utf-8",
    )
    parsed = tex.parse_aux(main_aux)
    assert "ok" in parsed["labels"] and "leaked" not in parsed["labels"]


def test_cache_sweep_removes_oldest_but_not_busy(tmp_path: Path) -> None:
    root = tmp_path / "texbuild"
    for name, age in (("old", 4000), ("mid", 2000), ("busy", 10)):
        folder = root / name
        folder.mkdir(parents=True)
        (folder / "main.pdf").write_bytes(b"x" * 1000)
        stamp = time.time() - age
        os.utime(folder / "main.pdf", (stamp, stamp))
        os.utime(folder, (stamp, stamp))
    fresh_empty = root / "fresh-empty"
    fresh_empty.mkdir(parents=True)
    assert texbuild_cache_sweep(tmp_path, max_bytes=1500, busy_s=600) == 2
    assert sorted(p.name for p in root.iterdir()) == ["busy", "fresh-empty"]
