"""The Textual application: starts on the project list (or straight in a project) and quits safely.

Input : an opened OverleafHttp (cookie session) and an optional project id.
Output: the running TUI; quitting flushes every open document before the app exits.
Run   : ``await OverleafApp(http, project_id).run_async()`` (see overleaf_tui/__main__.py).
"""

from __future__ import annotations

from rich.text import Text
from textual.app import App
from textual.binding import Binding
from textual.worker import Worker

from overleaf_tui.http_api import OverleafHttp
from overleaf_tui.ui.editor_screen import EditorScreen
from overleaf_tui.ui.errors import handle_worker_failure
from overleaf_tui.ui.project_list import ProjectListScreen


class OverleafApp(App):
    """overleaf-tui: project list, then one EditorScreen per opened project."""

    TITLE = "overleaf-tui"
    # ctrl+p is "open file by path" in the editor, so Textual's command palette is off.
    ENABLE_COMMAND_PALETTE = False
    BINDINGS = [Binding("ctrl+q", "quit", "Quit", priority=True)]

    def __init__(self, http: OverleafHttp, project_id: str | None) -> None:
        super().__init__()
        self.http = http
        self.initial_project_id = project_id
        self.quitting = False

    def on_mount(self) -> None:
        if self.initial_project_id is None:
            self.push_screen(ProjectListScreen())
        else:
            self.open_project(self.initial_project_id)

    def open_project(self, project_id: str) -> None:
        self.push_screen(EditorScreen(project_id))

    def on_worker_state_changed(self, event: Worker.StateChanged) -> None:
        handle_worker_failure(self, event)

    def action_quit(self) -> None:
        """First ctrl+q: send unsent edits, then exit. Second ctrl+q: back up unsent text and exit now."""
        editor = self.editor_screen()
        if editor is None or editor.connection is None:
            self.exit()
            return
        if self.quitting:
            self.exit_with_backup_message(editor.backup_unsent_documents())
            return
        self.quitting = True
        self.notify("Saving changes before quitting\u2026 (ctrl+q again quits at once and backs up unsent text)")
        # A worker, so that a second ctrl+q is still handled while the flush waits for the server.
        self.run_worker(self.save_and_exit(editor), name="Saving before quitting", exit_on_error=False)

    async def save_and_exit(self, editor: EditorScreen) -> None:
        """Flush and leave the project, then exit; the app exits even when a flush fails.

        close_connection backs up every document that is still unsent (failed flush, connection down),
        so the app never stays half-closed with an editor that has stopped syncing.
        """
        try:
            await editor.close_connection()
        finally:
            self.exit_with_backup_message(editor.close_backup_paths)

    def exit_with_backup_message(self, backup_paths: list) -> None:
        message = None
        if backup_paths:
            message = Text("Unsent text was saved to:\n" + "\n".join(str(path) for path in backup_paths))
        self.exit(message=message)

    def editor_screen(self) -> EditorScreen | None:
        for screen in self.screen_stack:
            if isinstance(screen, EditorScreen):
                return screen
        return None
