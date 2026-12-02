"""Parse a LaTeX ``output.log`` into error, warning and typesetting entries.

This is a Python port of the essential rules of Overleaf's log parser,
``services/web/frontend/js/ide/log-parser/latex-log-parser.ts`` (overleaf/overleaf main), plus the two
post-processing steps the web editor applies before showing the entries
(``services/web/frontend/js/features/pdf-preview/util/output-files.ts``: ``ignoreDuplicates`` and
``normalizeFilePath``). The human-readable message rewrites (HumanReadableLogsRules) are not ported.

Input : the text of ``output.log`` as returned by the compile output download.
Output: ``list[LogEntry]``: errors first, then warnings, then typesetting boxes (the web's "all" order).
Run   : ``from overleaf_tui.compile_log import parse_latex_log``.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

# TeX wraps log lines at this many characters (latex-log-parser.ts LOG_WRAP_LIMIT).
LOG_WRAP_LIMIT = 79
LATEX_WARNING_REGEX = re.compile(r"^LaTeX(?:3| Font)? Warning: (.*)$")
HBOX_WARNING_REGEX = re.compile(r"^(Over|Under)full \\(v|h)box")
PACKAGE_WARNING_REGEX = re.compile(r"^((?:Package|Class|Module) \b.+\b Warning:.*)$")
# Picks the line number out of "... on input line 12." or "... in paragraph at lines 3--4".
LINES_REGEX = re.compile(r"lines? ([0-9]+)")
PACKAGE_NAME_REGEX = re.compile(r"^(?:Package|Class|Module) (\b.+\b) Warning")
# "-file-line-error" style: "./main.tex:12: Undefined control sequence."
FILE_LINE_ERROR_REGEX = re.compile(r"^([./].*):(\d+): (.*)")
ERROR_LINE_NUMBER_REGEX = re.compile(r"l\.([0-9]+)")
ERROR_CONTEXT_END_REGEX = re.compile(r"^l\.[0-9]+")
WHITESPACE_LINE_REGEX = re.compile(r"^ *$")
# pdfTeX prints this after a fatal error; it is a summary, not a separate error.
FATAL_ERROR_SUMMARY = "!  ==> Fatal error occurred, no output PDF file produced!"
# CLSI compile directory prefixes that the web strips from file names (output-files.ts normalizeFilePath).
COMPILE_DIRECTORY_REGEX = re.compile(r"^.*/compiles/[0-9a-f]{24}(-[0-9a-f]{24})?/(\./)?")
LEVEL_ORDER = ("error", "warning", "typesetting")


@dataclass
class LogEntry:
    """One problem reported by LaTeX; ``file`` is project-relative and ``line`` 1-based when known."""

    level: Literal["error", "warning", "typesetting"]
    file: str | None
    line: int | None
    message: str


@dataclass
class _RawEntry:
    """Parser-internal entry; ``raw`` is the duplicate-detection key, as in the web parser."""

    level: Literal["error", "warning", "typesetting"]
    file: str | None
    line: int | None
    message: str
    raw: str


class _LogLines:
    """Line cursor over the log with TeX's hard line wrapping undone (latex-log-parser.ts LogText)."""

    def __init__(self, text: str):
        text = text.replace("\r\n", "\n").replace("\r", "\n")
        wrapped_lines = text.split("\n")
        self.lines = [wrapped_lines[0]]
        # A line exactly LOG_WRAP_LIMIT long was cut by TeX, so the next line continues it, unless TeX
        # ended it with "..." itself or the next line starts an error.
        for previous_line, current_line in zip(wrapped_lines, wrapped_lines[1:]):
            is_wrapped = (
                len(previous_line) == LOG_WRAP_LIMIT
                and not previous_line.endswith("...")
                and not current_line.startswith("!")
            )
            if is_wrapped:
                self.lines[-1] += current_line
            else:
                self.lines.append(current_line)
        # The web cursor pre-increments, so the first line (the "This is pdfTeX" banner) is never parsed.
        self.row = 0

    def next_line(self) -> str | None:
        """Return the next line, or None at the end of the log."""
        self.row += 1
        if self.row >= len(self.lines):
            return None
        return self.lines[self.row]

    def rewind_line(self) -> None:
        """Step back one line so the next call to next_line returns it again."""
        self.row -= 1

    def lines_up_to_next_matching_line(self, pattern: re.Pattern, stop_at_error: bool = False) -> list[str]:
        """Consume lines up to and including the first one matching pattern; optionally stop before '! '."""
        lines = []
        while True:
            line = self.next_line()
            if line is None:
                break
            if stop_at_error and line.startswith("! "):
                self.rewind_line()
                break
            lines.append(line)
            if pattern.search(line):
                break
        return lines

    def lines_up_to_next_whitespace_line(self, stop_at_error: bool = False) -> list[str]:
        """Consume lines up to and including the next blank line."""
        return self.lines_up_to_next_matching_line(WHITESPACE_LINE_REGEX, stop_at_error)


class _LatexLogParser:
    """State machine that walks the log once and tracks the current input file from parentheses."""

    def __init__(self, text: str):
        self.log = _LogLines(text)
        self.entries: list[_RawEntry] = []
        self.file_stack: list[str] = []
        self.current_file: str | None = None
        # Parentheses that did not open a file; their ')' must not pop the file stack.
        self.open_parens = 0
        self.current_line = ""

    def parse(self) -> list[_RawEntry]:
        """Classify every line; error lines also consume their context lines."""
        while (line := self.log.next_line()) is not None:
            self.current_line = line
            if self.current_line.startswith("!") and self.current_line != FATAL_ERROR_SUMMARY:
                self.parse_error(file=self.current_file, line_number=None, message=self.current_line[2:])
            elif FILE_LINE_ERROR_REGEX.match(self.current_line):
                match = FILE_LINE_ERROR_REGEX.match(self.current_line)
                self.parse_error(file=match.group(1), line_number=int(match.group(2)), message=match.group(3))
            elif self.current_line.startswith("Runaway argument"):
                self.parse_runaway_argument()
            elif LATEX_WARNING_REGEX.match(self.current_line):
                self.parse_single_warning_line()
            elif HBOX_WARNING_REGEX.match(self.current_line):
                self.parse_hbox_line()
            elif PACKAGE_WARNING_REGEX.match(self.current_line):
                self.parse_multiple_warning_line()
            else:
                self.parse_parens_for_filenames()
        return self.entries

    def parse_error(self, file: str | None, line_number: int | None, message: str) -> None:
        """Record an error with its context: up to the 'l.<n>' line, then two blank-line-terminated blocks."""
        raw = self.current_line + "\n"
        content = "\n".join(self.log.lines_up_to_next_matching_line(ERROR_CONTEXT_END_REGEX)) + "\n"
        content += "\n".join(self.log.lines_up_to_next_whitespace_line(stop_at_error=True)) + "\n"
        content += "\n".join(self.log.lines_up_to_next_whitespace_line(stop_at_error=True))
        raw += content
        # "l.12 \foo" names the source line of a "! ..." error; file:line errors already carry one.
        line_match = ERROR_LINE_NUMBER_REGEX.search(raw)
        if line_match and line_number is None:
            line_number = int(line_match.group(1))
        self.entries.append(_RawEntry("error", file, line_number, message, raw))

    def parse_runaway_argument(self) -> None:
        """Record a 'Runaway argument?' error, whose context is two blank-line-terminated blocks."""
        raw = self.current_line + "\n"
        raw += "\n".join(self.log.lines_up_to_next_whitespace_line()) + "\n"
        raw += "\n".join(self.log.lines_up_to_next_whitespace_line())
        line_match = ERROR_LINE_NUMBER_REGEX.search(raw)
        line_number = int(line_match.group(1)) if line_match else None
        self.entries.append(_RawEntry("error", self.current_file, line_number, self.current_line, raw))

    def parse_single_warning_line(self) -> None:
        """Record a one-line 'LaTeX Warning: ...' (references, citations, fonts)."""
        warning = LATEX_WARNING_REGEX.match(self.current_line).group(1)
        line_match = LINES_REGEX.search(warning)
        line_number = int(line_match.group(1)) if line_match else None
        self.entries.append(_RawEntry("warning", self.current_file, line_number, warning, warning))

    def parse_multiple_warning_line(self) -> None:
        """Record a package/class warning, joining its continuation lines up to the next blank line."""
        first_line = PACKAGE_WARNING_REGEX.match(self.current_line).group(1)
        warning_lines = [first_line]
        line_match = LINES_REGEX.search(self.current_line)
        line_number = int(line_match.group(1)) if line_match else None
        package_name = PACKAGE_NAME_REGEX.match(self.current_line).group(1)
        # Continuation lines start with "(natbib)" padding that only repeats the package name.
        continuation_regex = re.compile(r"(?:\(" + re.escape(package_name) + r"\))*\s*(.*)", re.IGNORECASE)
        while line := self.log.next_line():
            self.current_line = line
            line_match = LINES_REGEX.search(self.current_line)
            if line_match:
                line_number = int(line_match.group(1))
            warning_lines.append(continuation_regex.match(self.current_line).group(1))
        message = " ".join(warning_lines)
        self.entries.append(_RawEntry("warning", self.current_file, line_number, message, message))

    def parse_hbox_line(self) -> None:
        """Record an over/underfull box as a typesetting entry."""
        line_match = LINES_REGEX.search(self.current_line)
        line_number = int(line_match.group(1)) if line_match else None
        self.entries.append(
            _RawEntry("typesetting", self.current_file, line_number, self.current_line, self.current_line)
        )

    def parse_parens_for_filenames(self) -> None:
        """Track the current input file: '(path' pushes a file, a matching ')' pops it."""
        while (position := _first_paren_position(self.current_line)) != -1:
            token = self.current_line[position]
            self.current_line = self.current_line[position + 1 :]
            if token == "(":
                file_path = self.consume_file_path()
                if file_path is None:
                    self.open_parens += 1
                else:
                    self.current_file = file_path
                    self.file_stack.append(file_path)
            elif self.open_parens > 0:
                self.open_parens -= 1
            elif len(self.file_stack) > 1:
                # The root file is never popped, as in the web parser.
                self.file_stack.pop()
                self.current_file = self.file_stack[-1]

    def consume_file_path(self) -> str | None:
        """Cut a file path off the start of current_line, or return None if it does not start with one."""
        # Crude heuristic from the web: a path has at least one '/' before any '(', ')', '\' or space.
        if not re.match(r"^/?([^ ()\\]+/)+", self.current_line):
            return None
        end_of_path = _search(r"[ ()\\]", self.current_line)
        # A space may be part of the file name unless the text before it already ends in an extension.
        while end_of_path != -1 and self.current_line[end_of_path] == " ":
            partial_path = self.current_line[:end_of_path]
            if re.search(r"\.\w+$", partial_path):
                break
            remaining_path = self.current_line[end_of_path + 1 :]
            if re.match(r"^\s*[\"()[\]]", remaining_path):
                break
            next_end = _search(r"[ \"()[\]]", remaining_path)
            if next_end == -1:
                end_of_path = -1
            else:
                end_of_path += next_end + 1
        if end_of_path == -1:
            path = self.current_line
            self.current_line = ""
        else:
            path = self.current_line[:end_of_path]
            self.current_line = self.current_line[end_of_path:]
        return path


def _search(pattern: str, text: str) -> int:
    """Return the index of the first match like JavaScript's String.search (-1 when absent)."""
    match = re.search(pattern, text)
    return match.start() if match else -1


def _first_paren_position(text: str) -> int:
    """Index of the first '(' or ')' in text, or -1."""
    return _search(r"[()]", text)


def _normalize_file_path(path: str) -> str:
    """Turn a CLSI path into a project-relative path (output-files.ts normalizeFilePath).

    The web replaces a leading './' with the root document's folder; we strip it, which assumes the
    root document sits in the project's top folder (the usual layout).
    """
    path = path.replace("//", "/")
    path = COMPILE_DIRECTORY_REGEX.sub("", path, count=1)
    path = re.sub(r"^/compile/", "", path)
    path = re.sub(r"^\./", "", path)
    return path


def parse_latex_log(text: str) -> list[LogEntry]:
    """Return the log's entries, errors first, duplicates (same raw text) dropped like the web editor."""
    raw_entries = _LatexLogParser(text).parse()

    # Drop exact repeats (the web calls the parser with ignoreDuplicates: true).
    seen_raw_texts = set()
    unique_entries = []
    for entry in raw_entries:
        if entry.raw in seen_raw_texts:
            continue
        seen_raw_texts.add(entry.raw)
        unique_entries.append(entry)

    # Order by level the way output-files.ts builds logEntries.all.
    log_entries = []
    for level in LEVEL_ORDER:
        for entry in unique_entries:
            if entry.level != level:
                continue
            file = _normalize_file_path(entry.file) if entry.file else None
            log_entries.append(LogEntry(entry.level, file, entry.line, entry.message))
    return log_entries
