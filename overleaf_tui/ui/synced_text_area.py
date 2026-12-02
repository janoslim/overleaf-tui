"""Editor widget that keeps a Textual TextArea and an Overleaf DocSession in lockstep.

Input : a DocSession (overleaf_tui.realtime) whose DocSync holds the document as Overleaf stores it.
Output: every local mutation is reported once to DocSession.local_change, synchronously, right after
        it is applied; changes produced by the session (remote edits, undo, redo) are shown without
        being reported back.
Run   : created by the editor screen; ``attach(session, read_only)`` shows a document.

Where the hook sits (Textual 8.2.8, textual/widgets/_text_area.py):
- Every forward edit ends in ``TextArea.edit()`` (L1671-L1704): ``insert/delete/replace/clear``
  (L2465-L2543), typing, Enter and Tab (``_on_key`` L1818-L1849), bracketed paste (``_on_paste``
  L1982-L1988), ctrl+v (``action_paste`` L2661-L2667), cut (``action_cut`` L2640-L2651) and every delete
  action (L2583-L2758) go through ``_replace_via_keyboard``/``_delete_via_keyboard`` (L2545-L2581).
- The only other writer is TextArea's own undo/redo: ``_undo_batch``/``_redo_batch`` (L1724-L1816) call
  ``Edit.undo``/``Edit.do`` directly. That history is switched off (``max_checkpoints=0`` makes the
  undo deque of EditHistory keep nothing) and ``undo()``/``redo()`` ask the DocSession instead, because
  only the session can transform the user's own edits through remote ones.
- ``load_text`` (L1204-L1215) swaps the whole document; it is used only to show a freshly joined doc.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from rich.cells import cell_len
from rich.segment import Segment
from rich.style import Style
from textual.binding import Binding
from textual.geometry import Offset
from textual.strip import Strip
from textual.widgets import TextArea
from textual.widgets.text_area import Edit, EditResult, Location

from overleaf_tui.doc_sync import TextChange
from overleaf_tui.text_encoding import REPLACEMENT_CHARACTER, replace_astral

if TYPE_CHECKING:
    from overleaf_tui.realtime import DocSession

# Characters that Python's str.splitlines(), and therefore Textual's Document, treats as line breaks,
# apart from "\n". Overleaf rows are split on "\n" only, so the widget shows each of them as one
# control-picture character: rows and columns stay identical in the widget and in DocSync.
LINE_BREAK_STAND_INS = str.maketrans(
    {
        "\r": "\u240d",
        "\x0b": "\u240b",
        "\x0c": "\u240c",
        "\x1c": "\u241c",
        "\x1d": "\u241d",
        "\x1e": "\u241e",
        "\x85": "\u2424",
        "\u2028": "\u2424",
        "\u2029": "\u00b6",
    }
)


def display_text(server_text: str) -> str:
    """Return the text the widget shows for DocSync display text (same length, same rows)."""
    return server_text.translate(LINE_BREAK_STAND_INS)


def normalize_local_text(typed_text: str) -> str:
    """Turn typed or pasted text into what Overleaf will store.

    - Windows/old-Mac newlines become "\\n" (CodeMirror on the web inserts them as line breaks too).
    - NUL becomes U+FFFD: real-time rejects updates containing NUL (DocumentUpdaterManager.js L140).
    - Non-BMP characters become U+FFFD, as document-updater does to inserted text
      (UpdateManager.js L344-L360), so the editor shows what the server keeps.
    """
    text = typed_text.replace("\r\n", "\n").replace("\r", "\n")
    text = text.replace("\0", REPLACEMENT_CHARACTER)
    return replace_astral(text)


def paint_cells(strip: Strip, start_x: int, width: int, style: Style) -> Strip:
    """Return strip with the cells [start_x, start_x + width) restyled on top of their own style."""
    left, middle, right = strip.divide([start_x, start_x + width, strip.cell_length])
    painted_middle = Strip(Segment.apply_style(list(middle), post_style=style), middle.cell_length)
    return Strip.join([left, painted_middle, right])


def location_after_change(location: Location, change: TextChange) -> Location:
    """Return where the text at location is after change (display coordinates).

    Text inserted exactly at location counts as before it, so the anchored text moves past it; a
    location inside the replaced range moves to the range start.
    """
    if change.end <= location:
        inserted_lines = change.text.split("\n")
        start_row, start_column = change.start
        end_row, end_column = change.end
        new_end_row = start_row + len(inserted_lines) - 1
        new_end_column = len(inserted_lines[-1])
        if len(inserted_lines) == 1:
            new_end_column += start_column
        row, column = location
        if row == end_row:
            return new_end_row, new_end_column + (column - end_column)
        return row + (new_end_row - end_row), column
    if change.start < location:
        return change.start
    return location


class SyncedTextArea(TextArea):
    """TextArea whose content always equals ``display_text(session.sync.text)``."""

    # Same keys as TextArea's undo/redo bindings, shown in the footer; the actions call undo()/redo() below.
    BINDINGS = [
        Binding("ctrl+z", "undo", "Undo"),
        Binding("ctrl+y", "redo", "Redo"),
    ]

    def __init__(self, **kwargs) -> None:
        super().__init__(
            soft_wrap=True,
            tab_behavior="indent",
            show_line_numbers=True,
            read_only=True,
            # Keep TextArea's own undo stack empty: undo/redo belong to the DocSession.
            max_checkpoints=0,
            **kwargs,
        )
        self.session: DocSession | None = None
        self._applying_session_changes = False
        # (display location, style) of other users' cursors in this document.
        self.collaborator_cursors: list[tuple[Location, Style]] = []

    def attach(self, session: DocSession, read_only: bool) -> None:
        """Show the session's document; loading it is not an edit, so nothing is reported."""
        self.session = session
        self.collaborator_cursors = []
        self.load_text(display_text(session.sync.text))
        self.read_only = read_only

    def detach(self) -> None:
        """Forget the session and show nothing; the widget stays read-only until the next attach."""
        self.session = None
        self.collaborator_cursors = []
        self.read_only = True
        self.load_text("")

    def edit(self, edit: Edit) -> EditResult:
        """Apply an edit; a local edit is reported to the session right after it is applied."""
        if self._applying_session_changes:
            return super().edit(edit)
        server_text = normalize_local_text(edit.text)
        edit.text = display_text(server_text)
        # The replaced range as Document.replace_range will see it (it clamps a bottom past the end).
        start = self.document_location(edit.top)
        end = self.document_location(edit.bottom)
        result = super().edit(edit)
        if start != end or server_text:
            self.session.local_change(TextChange(start, end, server_text))
        return result

    def apply_session_changes(self, changes: list[TextChange]) -> None:
        """Show changes made by the session (remote edits, undo, redo) without reporting them back.

        maintain_selection_offset=True keeps the user's cursor and selection on the same characters.
        The view keeps showing the same text, like CodeMirror on the web: the location at the top of
        the view is carried through the changes and scrolled back to the top, and the cursor is not
        scrolled into view (see scroll_cursor_visible).
        """
        if not changes:
            return
        scroll_x, scroll_y = self.scroll_offset
        top_location = self.wrapped_document.offset_to_location(Offset(0, scroll_y))
        self._applying_session_changes = True
        try:
            for change in changes:
                self.replace(display_text(change.text), change.start, change.end, maintain_selection_offset=True)
                top_location = location_after_change(top_location, change)
        finally:
            self._applying_session_changes = False
        _, top_y = self.wrapped_document.location_to_offset(self.document_location(top_location))
        self.scroll_to(scroll_x, top_y, animate=False, immediate=True)

    def scroll_cursor_visible(self, center: bool = False, animate: bool = False) -> Offset:
        """Follow the cursor after local edits and moves, but not while applying session changes.

        TextArea calls this from its selection watcher (_watch_selection L865-L896), which every edit
        triggers through Edit.after; remote edits must leave the view where the user put it.
        """
        if self._applying_session_changes:
            return Offset(0, 0)
        return super().scroll_cursor_visible(center=center, animate=animate)

    def undo(self) -> None:
        """Undo the user's own last change through the session (ctrl+z)."""
        if self.read_only:
            return
        self.apply_session_changes(self.session.undo())

    def redo(self) -> None:
        """Redo the user's own last undone change through the session (ctrl+y)."""
        if self.read_only:
            return
        self.apply_session_changes(self.session.redo())

    def document_location(self, location: Location) -> Location:
        """Clamp a location to the document the way Document.replace_range treats it."""
        row, column = location
        if row >= self.document.line_count:
            return self.document.end
        return row, min(column, len(self.document[row]))

    def set_collaborator_cursors(self, cursors: list[tuple[Location, Style]]) -> None:
        """Replace the drawn cursors of other users and repaint."""
        self.collaborator_cursors = cursors
        self.refresh()

    def render_line(self, y: int) -> Strip:
        """Render one visual line, then paint other users' cursors on top of it.

        TextArea caches rendered lines by a key that does not know about collaborators
        (render_line L1364-L1399), so the cursors are painted after the cached line is fetched.
        """
        strip = super().render_line(y)
        _, scroll_y = self.scroll_offset
        for location, style in self.collaborator_cursors:
            # A collaborator's last reported position may be past the end of a shorter document.
            location = self.document_location(location)
            x_offset, y_offset = self.wrapped_document.location_to_offset(location)
            if y_offset == scroll_y + y:
                strip = paint_cells(strip, self.gutter_width + x_offset, self.cell_width_at(location), style)
        return strip

    def cell_width_at(self, location: Location) -> int:
        """Return how many cells the character at location occupies (1 at the end of a line)."""
        row, column = location
        line = self.document[row]
        if column >= len(line):
            return 1
        # Tabs and other zero-width characters still get one painted cell.
        return max(1, cell_len(line[column]))
