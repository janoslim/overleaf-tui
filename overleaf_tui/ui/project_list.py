"""Project list screen: the user's projects like the web dashboard, filtered as you type.

Input : app.http (OverleafHttp); POST /api/project through ``list_projects``.
Output: opens the chosen project in an EditorScreen (``app.open_project``).
"""

from __future__ import annotations

from rich.text import Text
from textual import work
from textual.app import ComposeResult
from textual.binding import Binding
from textual.screen import Screen
from textual.widgets import DataTable, Footer, Header, Input, Static
from textual.worker import Worker

from overleaf_tui.http_api import ProjectSummary
from overleaf_tui.ui.errors import handle_worker_failure
from overleaf_tui.ui.panels import format_millis

ACCESS_LEVEL_LABELS = {
    "owner": "Owner",
    "readAndWrite": "Editor",
    "readWrite": "Editor",
    "review": "Reviewer",
    "readOnly": "Viewer",
}


class ProjectListScreen(Screen):
    """Table of projects; typing filters by name, Enter opens the highlighted project."""

    DEFAULT_CSS = """
    #project-filter { margin: 0 1; }
    #project-summary { height: 1; padding: 0 1; color: $text-muted; }
    """

    BINDINGS = [
        Binding("enter", "open_project", "Open"),
        Binding("ctrl+r", "refresh", "Refresh"),
        Binding("ctrl+t", "toggle_hidden", "Archived/trashed"),
        # The filter input keeps focus, so the table's movement keys are forwarded from here.
        Binding("down", "table_action('cursor_down')", "Down", show=False),
        Binding("up", "table_action('cursor_up')", "Up", show=False),
        Binding("pagedown", "table_action('page_down')", "Page down", show=False),
        Binding("pageup", "table_action('page_up')", "Page up", show=False),
    ]

    def __init__(self) -> None:
        super().__init__()
        self.projects: list[ProjectSummary] = []
        # Like the web's default "All projects" view, archived and trashed projects are hidden.
        self.show_hidden_projects = False

    def compose(self) -> ComposeResult:
        yield Header()
        yield Input(placeholder="Type to filter projects by name; Enter opens the highlighted one", id="project-filter")
        yield DataTable(cursor_type="row", zebra_stripes=True, id="projects")
        yield Static(id="project-summary")
        yield Footer()

    def on_mount(self) -> None:
        self.title = "Projects"
        table = self.query_one("#projects", DataTable)
        table.add_columns("Name", "Owner", "Last updated", "Access")
        self.query_one("#project-filter", Input).focus()
        self.load_projects()

    def on_worker_state_changed(self, event: Worker.StateChanged) -> None:
        handle_worker_failure(self.app, event)

    @work(exit_on_error=False, exclusive=True, name="Loading projects")
    async def load_projects(self) -> None:
        self.query_one("#project-summary", Static).update(Text("Loading projects\u2026"))
        self.projects = await self.app.http.list_projects()
        self.show_projects()

    def show_projects(self) -> None:
        """Fill the table with the projects that match the filter (newest first, as the server sends)."""
        query = self.query_one("#project-filter", Input).value.strip().lower()
        table = self.query_one("#projects", DataTable)
        table.clear()
        hidden_count = 0
        for project in self.projects:
            if (project.archived or project.trashed) and not self.show_hidden_projects:
                hidden_count += 1
                continue
            if query not in project.name.lower():
                continue
            table.add_row(
                project_name_cell(project),
                Text(project.owner_name),
                Text(format_millis(project.last_updated)),
                Text(ACCESS_LEVEL_LABELS.get(project.access_level, project.access_level)),
                key=project.id,
            )
        summary = f"{table.row_count} of {len(self.projects)} projects"
        if hidden_count:
            summary += f" ({hidden_count} archived or trashed hidden: ctrl+t)"
        self.query_one("#project-summary", Static).update(Text(summary))

    def on_input_changed(self, event: Input.Changed) -> None:
        self.show_projects()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        self.action_open_project()

    def on_data_table_row_selected(self, event: DataTable.RowSelected) -> None:
        self.app.open_project(event.row_key.value)

    def action_open_project(self) -> None:
        """Open the highlighted project."""
        table = self.query_one("#projects", DataTable)
        if table.row_count == 0:
            return
        row_key, _ = table.coordinate_to_cell_key(table.cursor_coordinate)
        self.app.open_project(row_key.value)

    def action_table_action(self, action_name: str) -> None:
        table = self.query_one("#projects", DataTable)
        getattr(table, f"action_{action_name}")()

    def action_refresh(self) -> None:
        self.load_projects()

    def action_toggle_hidden(self) -> None:
        self.show_hidden_projects = not self.show_hidden_projects
        self.show_projects()


def project_name_cell(project: ProjectSummary) -> Text:
    """Project name, with a dim marker for archived or trashed projects."""
    name = Text(project.name)
    if project.trashed:
        name.append("  trashed", style="dim red")
    elif project.archived:
        name.append("  archived", style="dim")
    return name
