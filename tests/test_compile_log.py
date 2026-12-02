"""Tests for overleaf_tui.compile_log.parse_latex_log on realistic pdfTeX log excerpts.

Run: .venv/bin/python -m pytest tests/test_compile_log.py -q
"""

from overleaf_tui.compile_log import LogEntry, parse_latex_log

BANNER = "This is pdfTeX, Version 3.141592653-2.6-1.40.25 (TeX Live 2023) (preloaded format=pdflatex 2023.5.1)\n"

UNDEFINED_CONTROL_SEQUENCE_LOG = BANNER + r"""entering extended mode
(/compile/main.tex
LaTeX2e <2022-11-01> patch level 1
(/usr/local/texlive/2023/texmf-dist/tex/latex/base/article.cls
Document Class: article 2022/07/02 v1.4n Standard LaTeX document class
(/usr/local/texlive/2023/texmf-dist/tex/latex/base/size10.clo))
(./output.aux)
(./sections/intro.tex
! Undefined control sequence.
l.3 Some text \foo
                  {bar}
The control sequence at the end of the top line
of your error message was never \def'ed.

File: figure.png Graphic file (type png)

)
! LaTeX Error: Environment itemz undefined.

See the LaTeX manual or LaTeX Companion for explanation.
Type  H <return>  for immediate help.
 ...

l.12 \begin{itemz}

Your command was ignored.

[1{/usr/local/texlive/2023/texmf-var/fonts/map/pdftex/updmap/pdftex.map}] (./output.aux) )
"""

WARNINGS_LOG = BANNER + r"""(/compile/main.tex
(/usr/local/texlive/2023/texmf-dist/tex/latex/natbib/natbib.sty)

LaTeX Warning: Reference `fig:missing' on page 1 undefined on input line 21.


LaTeX Warning: Citation `knuth84' on page 1 undefined on input line 25.


Package natbib Warning: Citation `lamport9' on page 1 undefined on input line 2
7.


Package hyperref Warning: Token not allowed in a PDF string (Unicode):
(hyperref)                removing `math shift' on input line 30.

Overfull \hbox (12.3456pt too wide) in paragraph at lines 40--42
[]\OT1/cmr/m/n/10 A very long unbreakable word|
 []

Underfull \vbox (badness 10000) has occurred while \output is active []

LaTeX Warning: Reference `fig:missing' on page 1 undefined on input line 21.

)
"""

FILE_LINE_ERROR_LOG = BANNER + r"""(/compile/main.tex
./main.tex:7: Undefined control sequence.
l.7 \bad
        
)
"""


def test_tex_error_uses_file_stack_and_l_line():
    entries = parse_latex_log(UNDEFINED_CONTROL_SEQUENCE_LOG)
    assert entries[0] == LogEntry("error", "sections/intro.tex", 3, "Undefined control sequence.")


def test_latex_error_after_file_closes_belongs_to_parent_file():
    entries = parse_latex_log(UNDEFINED_CONTROL_SEQUENCE_LOG)
    assert entries[1] == LogEntry("error", "main.tex", 12, "LaTeX Error: Environment itemz undefined.")
    assert len(entries) == 2


def test_file_line_error_style():
    entries = parse_latex_log(FILE_LINE_ERROR_LOG)
    assert entries == [LogEntry("error", "main.tex", 7, "Undefined control sequence.")]


def test_warnings_typesetting_and_order():
    entries = parse_latex_log(WARNINGS_LOG)
    levels = [entry.level for entry in entries]
    # Errors, then warnings, then typesetting; the repeated reference warning is dropped.
    assert levels == ["warning", "warning", "warning", "warning", "typesetting", "typesetting"]
    reference, citation, natbib, hyperref, overfull, underfull = entries
    assert reference == LogEntry(
        "warning", "main.tex", 21, "Reference `fig:missing' on page 1 undefined on input line 21."
    )
    assert citation.line == 25
    # The 79-character line wrapped by TeX is joined back before parsing.
    assert natbib.message == "Package natbib Warning: Citation `lamport9' on page 1 undefined on input line 27."
    assert natbib.line == 27
    assert natbib.file == "main.tex"
    assert hyperref.message == (
        "Package hyperref Warning: Token not allowed in a PDF string (Unicode): "
        "removing `math shift' on input line 30."
    )
    assert hyperref.line == 30
    assert overfull == LogEntry(
        "typesetting", "main.tex", 40, r"Overfull \hbox (12.3456pt too wide) in paragraph at lines 40--42"
    )
    assert underfull.line is None


def test_clsi_compile_directory_prefix_is_stripped():
    log = BANNER + (
        "(/var/lib/overleaf/data/compiles/0123456789abcdef01234567-89abcdef0123456789abcdef/./chapter/a.tex\n"
        "! Missing $ inserted.\n"
        "<inserted text> \n"
        "                $\n"
        "l.5 x^\n"
        "      2\n"
        "\n"
        ")\n"
    )
    assert parse_latex_log(log) == [LogEntry("error", "chapter/a.tex", 5, "Missing $ inserted.")]


def test_fatal_error_summary_is_not_an_error_and_crlf_is_handled():
    log = BANNER.replace("\n", "\r\n") + "(./main.tex\r\n!  ==> Fatal error occurred, no output PDF file produced!\r\n)\r\n"
    assert parse_latex_log(log) == []
