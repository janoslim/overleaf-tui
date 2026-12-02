"""Editor screen: file tree, synced editor, People/Compile/Review panels and a status bar for one project.

Input : app.http (OverleafHttp) and a project id.
Output: a live editing session: local edits leave through DocSession (SyncedTextArea), server events
        arrive through ProjectConnection.events and update the tree, panels, editor and status bar.
Run   : pushed by OverleafApp when a project is opened.
"""

from __future__ import annotations

import asyncio
import posixpath
from pathlib import Path

import aiohttp
from rich.text import Text
from textual import work
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal
from textual.screen import Screen
from textual.timer import Timer
from textual.widgets import ContentSwitcher, Footer, Header, OptionList, Static, TabbedContent, TabPane, TextArea, Tree
from textual.widgets.option_list import Option
from textual.worker import Worker

from overleaf_tui.compile_log import LogEntry, parse_latex_log
from overleaf_tui.file_tree import FileTree
from overleaf_tui.realtime import (
    Collaborator,
    CollaboratorLeft,
    ConnectionRejected,
    ConnectionState,
    CursorEvent,
    DocOutOfSync,
    DocSession,
    ProjectConnection,
    ProjectSettingEvent,
    ReviewEvent,
    TreeEvent,
    UnsupportedDocType,
    track_changes_enabled,
)
from overleaf_tui.ui import local_files
from overleaf_tui.ui.dialogs import ConfirmScreen, MessageScreen, PickerScreen, TextPromptScreen
from overleaf_tui.ui.errors import handle_worker_failure
from overleaf_tui.ui.file_tree_view import ProjectTree
from overleaf_tui.ui.panels import (
    collaborator_style,
    compile_status_text,
    log_entry_prompt,
    person_prompt,
    project_user_names,
    resolve_log_path,
    review_items,
)
from overleaf_tui.ui.synced_text_area import SyncedTextArea

# Position updates are debounced like the web: 500 ms when others are online, 5 minutes alone
# (online-users-context.tsx L132-L133 and the timer effect L213-L225).
CURSOR_DEBOUNCE_WITH_OTHERS_S = 0.5
CURSOR_DEBOUNCE_ALONE_S = 300.0
# The web waits at most 10 s for buffered ops before compiling (compiler.ts PENDING_OP_MAX_WAIT).
PENDING_OP_MAX_WAIT_S = 10.0
# Comments and tracked changes move with every edit; redraw the Review list once edits pause.
REVIEW_REFRESH_DELAY_S = 0.3
# Access levels that may create, rename, move and delete files (the web shows the file tree toolbar
# only with `write` permission: permissions-context.tsx L38-L57).
FILE_WRITE_LEVELS = ("readAndWrite", "owner")
SAVE_STATE_LABELS = {
    "saved": ("saved", "green"),
    "pending": ("saving\u2026", "yellow"),
    "inflight": ("saving\u2026", "yellow"),
    "reconnecting": ("waiting for the connection\u2026", "yellow"),
    "out_of_sync": ("out of sync", "bold red"),
}
CONNECTION_LABELS = {
    "connecting": ("connecting\u2026", "yellow"),
    "connected": ("connected", "green"),
    "reconnecting": ("reconnecting\u2026", "yellow"),
    "disconnected": ("disconnected", "bold red"),
}
# Side panel tabs in F4 order, with the list that takes focus in each.
SIDE_PANEL_LISTS = {"people-tab": "#people", "compile-tab": "#compile-log", "review-tab": "#review"}


def fill_option_list(option_list: OptionList, prompts: list[Text]) -> None:
    """Replace the options and keep a row highlighted (the same one, or the first) so Enter has a target."""
    highlighted = option_list.highlighted or 0
    option_list.set_options(Option(prompt) for prompt in prompts)
    if prompts:
        option_list.highlighted = min(highlighted, len(prompts) - 1)


class EditorScreen(Screen):
    """One open project: what the web editor shows except chat, history and the PDF preview."""

    DEFAULT_CSS = """
    #file-tree { width: 32; border-right: solid $panel; }
    #center { width: 1fr; }
    #info { padding: 1 2; }
    #side { width: 48; }
    #compile-status { height: auto; padding: 0 1; }
    #status-bar { height: 1; background: $panel; padding: 0 1; }
    """

    BINDINGS = [
        Binding("ctrl+s", "compile", "Compile", key_display="^s/F5"),
        Binding("f5", "compile", "Compile", show=False),
        Binding("ctrl+o", "open_pdf", "Open PDF"),
        Binding("ctrl+p", "quick_open", "Open file"),
        Binding("f2", "focus_tree", "Files"),
        Binding("f3", "focus_editor", "Editor"),
        Binding("f4", "focus_side_panel", "Panels"),
    ]

    def __init__(self, project_id: str) -> None:
        super().__init__()
        self.project_id = project_id
        self.connection: ProjectConnection | None = None
        self.connection_state = "connecting"
        self.event_pump: Worker | None = None
        self.closed = False
        self.close_backup_paths: list[Path] = []
        # Every document joined in this session stays joined, so switching back is instant.
        self.sessions: dict[str, DocSession] = {}
        # Last state each DocSession reported: saved | pending | inflight | reconnecting | out_of_sync.
        self.session_states: dict[str, str] = {}
        self.joining_doc_ids: set[str] = set()
        # The document the user asked for last, and a server (row, unit column) to put the cursor on.
        self.requested_doc_id: str | None = None
        self.requested_server_position: tuple[int, int] | None = None
        self.collaborators: dict[str, Collaborator] = {}
        self.people_targets: list[Collaborator] = []
        self.threads: dict = {}
        self.review_targets: list[tuple[int, int]] = []
        self.compiling = False
        self.log_entries: list[LogEntry] = []
        self.pdf_path: Path | None = None
        self.cursor_timer: Timer | None = None
        self.review_timer: Timer | None = None

    # ── Layout and shortcuts to connection state ──────────────────────────────────────────

    def compose(self) -> ComposeResult:
        yield Header()
        with Horizontal():
            yield ProjectTree(id="file-tree")
            with ContentSwitcher(initial="info", id="center"):
                yield SyncedTextArea(id="editor")
                yield Static(Text("Connecting to Overleaf\u2026"), id="info")
            with TabbedContent(id="side"):
                with TabPane("People", id="people-tab"):
                    yield OptionList(id="people")
                with TabPane("Compile", id="compile-tab"):
                    yield Static(Text("Not compiled yet: press ctrl+s or F5."), id="compile-status")
                    yield OptionList(id="compile-log")
                with TabPane("Review", id="review-tab"):
                    yield OptionList(id="review")
        yield Static(id="status-bar")
        yield Footer()

    @property
    def editor(self) -> SyncedTextArea:
        return self.query_one("#editor", SyncedTextArea)

    @property
    def tree(self) -> FileTree:
        # Always read through the connection: a reconnect replaces the FileTree object.
        return self.connection.tree

    @property
    def project(self) -> dict:
        """joinProjectResponse project; Transport stores setting events (root doc, name, ...) in it."""
        return self.connection.info.project

    @property
    def permissions_level(self) -> str:
        return self.connection.info.permissions_level

    @property
    def root_doc_id(self) -> str | None:
        return self.project.get("rootDoc_id")

    def live_session(self, doc_id: str) -> DocSession | None:
        """The open, in-sync session of a document (None once it went out of sync or was deleted)."""
        return self.sessions.get(doc_id)

    def on_mount(self) -> None:
        self.query_one("#file-tree", ProjectTree).focus()
        self.update_status_bar()
        self.connect_project()

    async def on_unmount(self) -> None:
        """Leave the project when the app ends some other way than ctrl+q (expired session, crash).

        The widgets are already gone here; backup paths are added to the message printed on exit,
        keeping the exit status the app was given.
        """
        if self.connection is None or self.closed:
            return
        backup_paths = await self.close_connection()
        if backup_paths:
            message = "Unsent text was saved to:\n" + "\n".join(str(path) for path in backup_paths)
            self.app.exit(return_code=self.app.return_code or 0, message=Text(message))

    def on_worker_state_changed(self, event: Worker.StateChanged) -> None:
        handle_worker_failure(self.app, event)

    # ── Connecting and project events ─────────────────────────────────────────────────────

    @work(exit_on_error=False, name="Connecting to the project")
    async def connect_project(self) -> None:
        """Join the project over socket.io, show the tree, then open the main document."""
        connection = ProjectConnection(self.app.http, self.project_id)
        try:
            await connection.connect()
        except ConnectionRejected as error:
            self.app.exit(return_code=1, message=Text(f"Overleaf refused project {self.project_id}: {error.message}"))
            return
        except (aiohttp.ClientError, OSError) as error:
            self.app.exit(return_code=1, message=Text(f"Cannot connect to {self.app.http.base_url}: {error}"))
            return
        self.connection = connection
        self.connection_state = "connected"
        self.show_project()
        self.event_pump = self.pump_events()
        self.load_collaborators()
        self.load_threads()
        if self.root_doc_id is not None and self.root_doc_id in self.tree:
            self.open_entity(self.root_doc_id)
        else:
            self.show_info(Text("This project has no main document. Pick a file in the tree (F2) or press ctrl+p."))

    def show_project(self) -> None:
        """Redraw what comes from joinProjectResponse: title, tree, status bar."""
        self.title = self.project["name"]
        self.query_one("#file-tree", ProjectTree).rebuild(self.tree, self.project["name"], self.root_doc_id)
        self.update_status_bar()

    @work(name="Receiving project events")
    async def pump_events(self) -> None:
        """Handle server events for the whole life of the connection (cancelled by close_connection)."""
        events = self.connection.events
        while True:
            event = await events.get()
            self.handle_event(event)

    def handle_event(self, event) -> None:
        match event:
            case ConnectionState():
                self.on_connection_state(event)
            case TreeEvent():
                self.on_tree_event()
            case ProjectSettingEvent():
                # Transport already stored the new value in project; root doc, name or tracking changed.
                self.show_project()
            case CursorEvent():
                self.on_collaborator_moved(event.collaborator)
            case CollaboratorLeft():
                self.on_collaborator_left(event.public_id)
            case ReviewEvent():
                self.load_threads()
            case DocOutOfSync():
                self.on_doc_out_of_sync(event)
            case _:
                raise TypeError(f"unexpected project event {event!r}")

    def on_connection_state(self, event: ConnectionState) -> None:
        """Track the socket; after a reconnect project info and tree are fresh objects (re-read them)."""
        self.connection_state = event.state
        if event.state == "connected":
            self.show_project()
            self.load_collaborators()
            self.load_threads()
            shown = self.editor.session
            if shown is not None and self.live_session(shown.doc_id) is shown:
                self.editor.read_only = not self.can_edit_text()
        elif event.state == "reconnecting":
            # Transport forgets the other clients on a drop; the list is reloaded once connected.
            self.collaborators = {}
            self.after_collaborators_changed(was_alone=False)
        elif event.state == "disconnected":
            self.on_fatal_disconnect(event.detail)
        self.update_status_bar()

    def on_tree_event(self) -> None:
        """FileTree already applied the event: drop documents that no longer exist, then redraw."""
        for doc_id in list(self.sessions):
            if doc_id not in self.tree:
                self.forget_deleted_document(doc_id)
        shown = self.editor.session
        # Also covers a dead (out-of-sync) session that is still on screen but no longer in self.sessions.
        if shown is not None and shown.doc_id not in self.tree:
            self.show_info(Text("This document was deleted from the project."))
        self.show_project()
        if self.editor.session is not None:
            self.editor.border_title = self.tree.path_of(self.editor.session.doc_id)
        self.refresh_people()

    def forget_deleted_document(self, doc_id: str) -> None:
        """Someone deleted an open document: stop routing it to the screen and leave it."""
        session = self.sessions.pop(doc_id)
        self.session_states.pop(doc_id)
        self.run_worker(session.close(), name="Leaving a deleted document", exit_on_error=False)

    def doc_label(self, doc_id: str) -> str:
        """Path of a document for messages; a document gone from the tree (deleted) is named as such."""
        if doc_id in self.tree:
            return self.tree.path_of(doc_id)
        return "(deleted document)"

    # ── Opening documents and files ───────────────────────────────────────────────────────

    def on_tree_node_selected(self, event: Tree.NodeSelected) -> None:
        entity_type, entity_id = event.node.data
        if entity_type != "folder":
            self.open_entity(entity_id)

    def open_entity(self, entity_id: str, server_position: tuple[int, int] | None = None) -> None:
        """Show a document in the editor (joining it if needed) or describe a binary file."""
        entity_type = self.tree.entity_type_of(entity_id)
        if entity_type == "folder":
            return
        if entity_type == "file":
            self.requested_doc_id = None
            self.show_info(
                Text(
                    f"{self.tree.path_of(entity_id)} is a binary file. overleaf-tui edits text documents only;\n"
                    "use the file tree keys to rename (r), move (m) or delete it."
                )
            )
            return
        self.requested_doc_id = entity_id
        self.requested_server_position = server_position
        session = self.live_session(entity_id)
        if session is not None:
            self.show_session(session)
        elif entity_id not in self.joining_doc_ids:
            self.join_doc(entity_id)

    @work(exit_on_error=False, name="Opening the document")
    async def join_doc(self, doc_id: str) -> None:
        """joinDoc once per document; show it if the user still wants it when the join finishes."""
        self.joining_doc_ids.add(doc_id)
        try:
            session = await self.connection.open_doc(doc_id)
        except UnsupportedDocType:
            self.show_join_failure(doc_id, "uses Overleaf's history-ot document format, which overleaf-tui cannot edit.")
            return
        except RuntimeError as error:
            # joinDoc answered with an error (e.g. the doc was deleted meanwhile).
            self.show_join_failure(doc_id, f"could not be opened: {error}")
            return
        finally:
            self.joining_doc_ids.discard(doc_id)
        if doc_id not in self.tree:
            # Deleted while joinDoc was in flight: the tree event that would forget it has already passed.
            self.run_worker(session.close(), name="Leaving a deleted document", exit_on_error=False)
            return
        self.adopt_session(session)
        if self.requested_doc_id == doc_id:
            self.show_session(session)

    def show_join_failure(self, doc_id: str, problem: str) -> None:
        if self.requested_doc_id == doc_id:
            self.show_info(Text(f"{self.doc_label(doc_id)} {problem}"))

    def adopt_session(self, session: DocSession) -> None:
        """Wire a freshly joined document to the screen."""
        self.sessions[session.doc_id] = session
        self.session_states[session.doc_id] = session.sync.state
        session.on_remote_changes = lambda changes: self.on_remote_changes(session, changes)
        session.on_state_changed = lambda state: self.on_doc_state_changed(session, state)

    def show_session(self, session: DocSession) -> None:
        """Put a joined document into the editor and move the cursor to a requested position."""
        editor = self.editor
        if editor.session is not session:
            editor.attach(session, read_only=not self.can_edit_text())
            editor.border_title = self.tree.path_of(session.doc_id)
        self.query_one("#center", ContentSwitcher).current = "editor"
        if self.requested_server_position is not None:
            row, unit_column = self.requested_server_position
            editor.move_cursor(session.sync.from_server_position(row, unit_column))
            # The editor may have been hidden until now: scroll once it has its size.
            self.call_after_refresh(editor.scroll_cursor_visible, center=True)
            self.requested_server_position = None
        editor.focus()
        self.refresh_collaborator_cursors()
        self.refresh_review()
        self.update_status_bar()
        self.schedule_cursor_update()

    def show_info(self, message: Text) -> None:
        """Replace the editor with a message (binary file, unsupported or deleted document)."""
        self.editor.detach()
        self.query_one("#info", Static).update(message)
        self.query_one("#center", ContentSwitcher).current = "info"
        self.refresh_review()
        self.update_status_bar()

    def on_remote_changes(self, session: DocSession, changes) -> None:
        """Server-driven change of a document's text or ranges (empty list when only ranges changed)."""
        if self.editor.session is session:
            self.editor.apply_session_changes(changes)
            self.schedule_review_refresh()

    def on_doc_state_changed(self, session: DocSession, state: str) -> None:
        if self.live_session(session.doc_id) is not session:
            return
        self.session_states[session.doc_id] = state
        if self.editor.session is session:
            self.update_status_bar()

    def can_edit_text(self) -> bool:
        """Every level but readOnly may type (reviewers' edits are tracked), while the project is joined."""
        return self.permissions_level != "readOnly" and self.connection_state != "disconnected"

    # ── Local cursor ──────────────────────────────────────────────────────────────────────

    def on_text_area_selection_changed(self, event: TextArea.SelectionChanged) -> None:
        self.schedule_cursor_update()

    def schedule_cursor_update(self) -> None:
        """Send our cursor once it rests (web debounce: 500 ms with others online, 5 min alone)."""
        if self.cursor_timer is not None:
            self.cursor_timer.stop()
        delay_s = CURSOR_DEBOUNCE_WITH_OTHERS_S if self.collaborators else CURSOR_DEBOUNCE_ALONE_S
        self.cursor_timer = self.set_timer(delay_s, self.send_cursor_position)

    @work(exit_on_error=False, group="cursor", exclusive=True, name="Sending the cursor position")
    async def send_cursor_position(self) -> None:
        """Share the cursor of the shown document once it rested.

        The session and cursor are read when the worker runs, right before send_cursor converts the
        location to server units without awaiting, so no remote edit can make the position stale; a
        session that went out of sync or was deleted meanwhile is skipped.
        """
        session = self.editor.session
        if session is None or self.live_session(session.doc_id) is not session or self.connection_state != "connected":
            return
        await self.connection.send_cursor(session.doc_id, self.editor.cursor_location)

    # ── Collaborators (People tab) ────────────────────────────────────────────────────────

    @work(exit_on_error=False, group="collaborators", exclusive=True, name="Loading connected users")
    async def load_collaborators(self) -> None:
        try:
            users = await self.connection.connected_users()
        except RuntimeError as error:
            # The server answered getConnectedUsers with an error; the web only logs it.
            self.notify(str(error), severity="warning", markup=False)
            return
        was_alone = not self.collaborators
        self.collaborators = {user.public_id: user for user in users}
        self.after_collaborators_changed(was_alone)

    def on_collaborator_moved(self, collaborator: Collaborator) -> None:
        was_alone = not self.collaborators
        self.collaborators[collaborator.public_id] = collaborator
        self.after_collaborators_changed(was_alone)

    def on_collaborator_left(self, public_id: str) -> None:
        was_alone = not self.collaborators
        self.collaborators.pop(public_id, None)
        self.after_collaborators_changed(was_alone)

    def after_collaborators_changed(self, was_alone: bool) -> None:
        self.refresh_people()
        self.refresh_collaborator_cursors()
        self.update_status_bar()
        # The web re-arms its position timer when the debounce interval changes.
        if was_alone != (not self.collaborators):
            self.schedule_cursor_update()

    def refresh_people(self) -> None:
        """List connected users with the file and line their cursor is on."""
        self.people_targets = sorted(self.collaborators.values(), key=lambda user: user.name.lower())
        prompts = []
        for user in self.people_targets:
            if user.doc_id is not None and user.row is not None and user.doc_id in self.tree:
                where = f"{self.tree.path_of(user.doc_id)}:{user.row + 1}"
            else:
                where = "no file open"
            prompts.append(person_prompt(user.name or user.email, user.user_id, where))
        fill_option_list(self.query_one("#people", OptionList), prompts)

    def refresh_collaborator_cursors(self) -> None:
        """Paint the cursors of the users who are in the document shown in the editor."""
        session = self.editor.session
        if session is None:
            return
        cursors = []
        for user in self.collaborators.values():
            if user.doc_id == session.doc_id and user.row is not None:
                location = session.sync.from_server_position(user.row, user.column)
                cursors.append((location, collaborator_style(user.user_id)))
        self.editor.set_collaborator_cursors(cursors)

    # ── Review tab ────────────────────────────────────────────────────────────────────────

    @work(exit_on_error=False, group="threads", exclusive=True, name="Loading comment threads")
    async def load_threads(self) -> None:
        self.threads = await self.app.http.get_threads(self.project_id)
        self.refresh_review()

    def schedule_review_refresh(self) -> None:
        if self.review_timer is not None:
            self.review_timer.stop()
        self.review_timer = self.set_timer(REVIEW_REFRESH_DELAY_S, self.refresh_review)

    def refresh_review(self) -> None:
        """List comments (with their threads) and tracked changes of the shown document by position."""
        session = self.editor.session
        option_list = self.query_one("#review", OptionList)
        if session is None:
            self.review_targets = []
            fill_option_list(option_list, [])
            return
        user_names = project_user_names(self.project)
        items = review_items(session.sync.comments, session.sync.tracked_changes, self.threads, user_names)
        self.review_targets = [location for _, location in items]
        fill_option_list(option_list, [prompt for prompt, _ in items])

    # ── Jumps from the side panels ────────────────────────────────────────────────────────

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        """Enter on a People, Compile or Review entry moves the editor there."""
        index = event.option_index
        if event.option_list.id == "people":
            user = self.people_targets[index]
            if user.doc_id is not None and user.row is not None and user.doc_id in self.tree:
                self.open_entity(user.doc_id, server_position=(user.row, user.column))
        elif event.option_list.id == "compile-log":
            self.jump_to_log_entry(self.log_entries[index])
        elif event.option_list.id == "review":
            self.editor.move_cursor(self.review_targets[index], center=True)
            self.editor.focus()

    def jump_to_log_entry(self, entry: LogEntry) -> None:
        if entry.file is None:
            self.notify("This log entry names no file.", severity="warning")
            return
        entity = resolve_log_path(entry.file, self.tree, self.root_doc_id)
        if entity is None:
            self.notify(f"{entry.file} is not a file of this project.", severity="warning", markup=False)
            return
        line_row = (entry.line or 1) - 1
        self.open_entity(entity["_id"], server_position=(line_row, 0))

    # ── Compile and PDF ───────────────────────────────────────────────────────────────────

    def action_compile(self) -> None:
        if self.connection is None:
            return
        if self.compiling:
            self.notify("A compile is already running.")
            return
        self.compile_project()

    @work(exit_on_error=False, name="Compiling")
    async def compile_project(self) -> None:
        """Send unsent edits, compile like the web's Recompile, then fetch the log and the PDF."""
        self.compiling = True
        status = self.query_one("#compile-status", Static)
        status.update(Text("Compiling\u2026"))
        self.query_one("#side", TabbedContent).active = "compile-tab"
        try:
            await self.flush_open_documents()
            result = await self.app.http.compile(self.project_id, self.root_doc_id)
            output_paths = {output_file["path"] for output_file in result.output_files}
            log_text = ""
            if "output.log" in output_paths:
                log_bytes = await self.app.http.fetch_output(self.project_id, result, "output.log")
                log_text = log_bytes.decode("utf-8", "replace")
            self.pdf_path = None
            if "output.pdf" in output_paths:
                pdf_bytes = await self.app.http.fetch_output(self.project_id, result, "output.pdf")
                self.pdf_path = local_files.save_pdf(self.project_id, pdf_bytes)
        except Exception:
            # The worker failure handler reports the error; keep the panel from saying "Compiling".
            status.update(Text("The compile request failed."))
            raise
        finally:
            self.compiling = False
        self.log_entries = parse_latex_log(log_text)
        status.update(compile_status_text(result.status, self.log_entries, self.pdf_path))
        fill_option_list(self.query_one("#compile-log", OptionList), [log_entry_prompt(entry) for entry in self.log_entries])

    async def flush_open_documents(self) -> None:
        """Wait, at most PENDING_OP_MAX_WAIT_S like the web, until every open document is acknowledged."""
        try:
            await asyncio.wait_for(asyncio.gather(*(session.flush() for session in self.sessions.values())), PENDING_OP_MAX_WAIT_S)
        except TimeoutError:
            self.notify("Some edits are not saved yet; compiling what the server has.", severity="warning")

    def action_open_pdf(self) -> None:
        """Open the last compiled PDF with xdg-open when a display exists, otherwise show its path."""
        if self.pdf_path is None:
            self.notify("No PDF yet: compile first (ctrl+s).", severity="warning")
        elif local_files.open_in_viewer(self.pdf_path):
            self.notify(f"Opening {self.pdf_path}", markup=False)
        else:
            self.notify(f"PDF saved to {self.pdf_path} (no DISPLAY to open a viewer)", markup=False, timeout=10)

    # ── Focus keys and quick open ─────────────────────────────────────────────────────────

    def action_focus_tree(self) -> None:
        self.query_one("#file-tree", ProjectTree).focus()

    def action_focus_editor(self) -> None:
        if self.editor.session is not None:
            self.editor.focus()

    def action_focus_side_panel(self) -> None:
        """Focus the side panel; pressing again moves to the next tab (People, Compile, Review)."""
        tabs = self.query_one("#side", TabbedContent)
        tab_ids = list(SIDE_PANEL_LISTS)
        if self.focused is not None and tabs in self.focused.ancestors:
            tabs.active = tab_ids[(tab_ids.index(tabs.active) + 1) % len(tab_ids)]
        self.query_one(SIDE_PANEL_LISTS[tabs.active], OptionList).focus()

    def action_quick_open(self) -> None:
        """ctrl+p: pick a document or file by its path."""
        if self.connection is None:
            return
        items = []
        for path, entity_type, entity in self.tree.walk():
            if entity_type != "folder":
                items.append((path, entity["_id"]))
        items.sort()
        self.app.push_screen(PickerScreen("Open file", items), callback=self.open_picked_entity)

    def open_picked_entity(self, entity_id: str | None) -> None:
        if entity_id is not None:
            self.open_entity(entity_id)

    # ── File operations (tree keys) ───────────────────────────────────────────────────────

    def selected_tree_entry(self) -> tuple[str, str]:
        """(entity_type, entity_id) under the tree cursor; the project root when nothing is selected."""
        node = self.query_one("#file-tree", ProjectTree).cursor_node
        if node is None or node.data is None:
            return "folder", self.tree.root_folder["_id"]
        return node.data

    def target_folder_id(self) -> str:
        """Folder for new files: the selected folder, or the folder of the selected file."""
        entity_type, entity_id = self.selected_tree_entry()
        if entity_type == "folder":
            return entity_id
        parent_path = posixpath.dirname(self.tree.path_of(entity_id))
        return self.tree.find_by_path(parent_path)["_id"]

    def folder_label(self, folder_id: str) -> str:
        return self.tree.path_of(folder_id) + "/"

    def check_file_write_access(self) -> bool:
        if self.connection is None:
            return False
        if self.permissions_level in FILE_WRITE_LEVELS:
            return True
        self.notify(f"Your access level ({self.permissions_level}) cannot change files.", severity="warning")
        return False

    def selected_entity_to_change(self) -> tuple[str, str] | None:
        """The selected entity for rename/move/delete, or None (no access, or the project root)."""
        if not self.check_file_write_access():
            return None
        entity_type, entity_id = self.selected_tree_entry()
        if entity_id == self.tree.root_folder["_id"]:
            self.notify("Select a file or folder first.", severity="warning")
            return None
        return entity_type, entity_id

    @work(exit_on_error=False, name="Creating a file")
    async def action_new_doc(self) -> None:
        if not self.check_file_write_access():
            return
        folder_id = self.target_folder_id()
        name = await self.app.push_screen_wait(TextPromptScreen(f"New file in {self.folder_label(folder_id)}"))
        if name is not None:
            await self.app.http.create_doc(self.project_id, folder_id, name)

    @work(exit_on_error=False, name="Creating a folder")
    async def action_new_folder(self) -> None:
        if not self.check_file_write_access():
            return
        folder_id = self.target_folder_id()
        name = await self.app.push_screen_wait(TextPromptScreen(f"New folder in {self.folder_label(folder_id)}"))
        if name is not None:
            await self.app.http.create_folder(self.project_id, folder_id, name)

    @work(exit_on_error=False, name="Uploading")
    async def action_upload(self) -> None:
        if not self.check_file_write_access():
            return
        folder_id = self.target_folder_id()
        typed_path = await self.app.push_screen_wait(
            TextPromptScreen(f"Upload a local file into {self.folder_label(folder_id)} (path on this machine)")
        )
        if typed_path is None:
            return
        local_path = Path(typed_path).expanduser()
        try:
            await self.app.http.upload_file(self.project_id, folder_id, local_path)
        except RuntimeError as error:
            # The server answered {"success": false, "error": ...}.
            self.notify(str(error), severity="error", markup=False)
            return
        self.notify(f"Uploaded {local_path.name}", markup=False)

    @work(exit_on_error=False, name="Renaming")
    async def action_rename(self) -> None:
        selected = self.selected_entity_to_change()
        if selected is None:
            return
        entity_type, entity_id = selected
        old_path = self.tree.path_of(entity_id)
        old_name = posixpath.basename(old_path)
        new_name = await self.app.push_screen_wait(TextPromptScreen(f"Rename {old_path} to", old_name))
        if new_name is not None and new_name != old_name:
            await self.app.http.rename_entity(self.project_id, entity_type, entity_id, new_name)

    @work(exit_on_error=False, name="Moving")
    async def action_move(self) -> None:
        selected = self.selected_entity_to_change()
        if selected is None:
            return
        entity_type, entity_id = selected
        moved_path = self.tree.path_of(entity_id)
        folders = [("/ (project root)", self.tree.root_folder["_id"])]
        for path, walked_type, entity in self.tree.walk():
            # A folder cannot move into itself or one of its sub-folders.
            inside_moved_folder = path == moved_path or path.startswith(moved_path + "/")
            if walked_type == "folder" and not inside_moved_folder:
                folders.append((path + "/", entity["_id"]))
        folder_id = await self.app.push_screen_wait(PickerScreen(f"Move {moved_path} to", folders))
        if folder_id is not None:
            await self.app.http.move_entity(self.project_id, entity_type, entity_id, folder_id)

    @work(exit_on_error=False, name="Deleting")
    async def action_delete_entity(self) -> None:
        selected = self.selected_entity_to_change()
        if selected is None:
            return
        entity_type, entity_id = selected
        path = self.tree.path_of(entity_id)
        question = f"Delete {path}?"
        if entity_type == "folder":
            question = f"Delete the folder {path} and everything in it?"
        if await self.app.push_screen_wait(ConfirmScreen(question)):
            await self.app.http.delete_entity(self.project_id, entity_type, entity_id)

    # ── Out of sync, fatal disconnect, quitting ───────────────────────────────────────────

    def on_doc_out_of_sync(self, event: DocOutOfSync) -> None:
        """The server rejected an update: keep the user's text in a backup, then reload the document."""
        session = self.sessions.pop(event.doc_id, None)
        if session is None:
            # The document was deleted (and left) while its rejected update was in flight.
            return
        # The editor keeps showing the dead session, read-only, until the reload.
        self.session_states[event.doc_id] = "out_of_sync"
        backup_path = self.write_backup(session)
        was_shown = self.editor.session is session
        if was_shown:
            self.editor.read_only = True
            self.update_status_bar()
        self.recover_out_of_sync_doc(event.doc_id, event.reason, backup_path, was_shown)

    @work(exit_on_error=False, name="Reloading the document")
    async def recover_out_of_sync_doc(self, doc_id: str, reason: str, backup_path: Path, was_shown: bool) -> None:
        message = (
            f"Overleaf rejected an edit of {self.doc_label(doc_id)} ({reason}).\n"
            f"Your text, including unsent edits, was saved to\n{backup_path}\n\n"
            "Press Enter to reload the document from Overleaf."
        )
        await self.app.push_screen_wait(MessageScreen("Document out of sync", message))
        if was_shown and doc_id in self.tree:
            self.open_entity(doc_id)

    def on_fatal_disconnect(self, detail: str) -> None:
        """The connection is gone for good: back up unsent text and stop editing."""
        backup_paths = self.backup_unsent_documents()
        self.editor.read_only = True
        message = f"The connection to Overleaf was closed: {detail}\n"
        if backup_paths:
            message += "Unsent text was saved to:\n" + "\n".join(str(path) for path in backup_paths) + "\n"
        message += "Quit with ctrl+q and start overleaf-tui again."
        self.app.push_screen(MessageScreen("Disconnected", message))

    def backup_unsent_documents(self) -> list[Path]:
        """Write a backup of every open document that still has unsent edits."""
        backup_paths = []
        for session in self.sessions.values():
            if session.sync.state != "saved":
                backup_paths.append(self.write_backup(session))
        return backup_paths

    def write_backup(self, session: DocSession) -> Path:
        return local_files.write_backup(self.project_id, session.doc_id, self.doc_label(session.doc_id), session.sync.text)

    async def close_connection(self) -> list[Path]:
        """Leave the project: stop event handling, flush open documents (when connected), close, and back
        up whatever is still unsent; returns the backup paths.

        It also runs from on_unmount, after the widgets are gone, so the session callbacks (which touch
        the editor and status bar) are detached first and nothing here touches a widget.
        """
        self.closed = True
        if self.event_pump is not None:
            self.event_pump.cancel()
        for session in self.sessions.values():
            session.on_remote_changes = None
            session.on_state_changed = None
        try:
            await self.connection.close()
        finally:
            # A failed flush or a connection that was down leaves sessions unsaved; keep their text.
            self.close_backup_paths = self.backup_unsent_documents()
        return self.close_backup_paths

    # ── Status bar ────────────────────────────────────────────────────────────────────────

    def update_status_bar(self) -> None:
        """Connection, save state of the shown document, access level, track changes, others online."""
        connection_label, connection_style = CONNECTION_LABELS[self.connection_state]
        status = Text.assemble(("\u25cf ", connection_style), (connection_label, connection_style))
        if self.connection is not None:
            session = self.editor.session
            if session is not None:
                state_label, state_style = SAVE_STATE_LABELS[self.session_states[session.doc_id]]
                status.append(f"  \u2502  {self.doc_label(session.doc_id)}: ")
                status.append(state_label, style=state_style)
            tracking = track_changes_enabled(self.project, self.permissions_level, self.app.http.user_id)
            status.append(f"  \u2502  access: {self.permissions_level}")
            status.append(f"  \u2502  track changes: {'on' if tracking else 'off'}")
            status.append(f"  \u2502  {len(self.collaborators)} other(s) online")
        self.query_one("#status-bar", Static).update(status)
