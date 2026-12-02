"""Text and lookups for the editor screen's side panels and status bar.

Pure functions: they take plain data (collaborators, compile log entries, review ranges, project
settings) and return option prompts with jump targets, colours or decisions, so the editor screen
stays a thin layer of event handling and they can be tested without a running app.
"""

from __future__ import annotations

import datetime
import posixpath
import zlib

from rich.style import Style
from rich.text import Text

from overleaf_tui.compile_log import LogEntry
from overleaf_tui.file_tree import FileTree

# Background colours for other users' cursors; a user keeps the same colour (hash of the user id),
# like the web's getHueForUserId.
COLLABORATOR_COLOURS = ("#d55e00", "#0072b2", "#009e73", "#cc79a7", "#e69f00", "#56b4e9", "#f0e442")
LOG_LEVEL_TAGS = {"error": ("E", "bold red"), "warning": ("W", "yellow"), "typesetting": ("T", "cyan")}
# Longest piece of commented or tracked text quoted in the review list.
QUOTE_MAX_CHARS = 40


def collaborator_style(user_id: str) -> Style:
    """Return the cursor style of one collaborator (stable across runs, unlike hash())."""
    colour = COLLABORATOR_COLOURS[zlib.crc32(user_id.encode()) % len(COLLABORATOR_COLOURS)]
    return Style(color="black", bgcolor=colour)


def person_name(first_name: str | None, last_name: str | None, email: str | None) -> str:
    """Display name like the web: "First Last", else the email, else "Anonymous"."""
    full_name = f"{first_name or ''} {last_name or ''}".strip()
    return full_name or email or "Anonymous"


def project_user_names(project: dict) -> dict[str, str]:
    """Return {user_id: display name} for the owner and members listed in joinProjectResponse."""
    users = [project.get("owner") or {}, *project.get("members", [])]
    names = {}
    for user in users:
        if "_id" in user:
            names[user["_id"]] = person_name(user.get("first_name"), user.get("last_name"), user.get("email"))
    return names


def person_prompt(name: str, user_id: str, location_text: str) -> Text:
    """Option text for one connected user: colour swatch, name, where their cursor is."""
    return Text.assemble(("  ", collaborator_style(user_id)), " ", (name, "bold"), "  ", location_text)


def log_entry_prompt(entry: LogEntry) -> Text:
    """Option text for one compile log entry: level tag, file:line, first line of the message."""
    tag, tag_style = LOG_LEVEL_TAGS[entry.level]
    place = entry.file or "?"
    if entry.line is not None:
        place = f"{place}:{entry.line}"
    first_message_line = entry.message.splitlines()[0] if entry.message else ""
    return Text.assemble((tag, tag_style), " ", (place, "bold"), "\n  ", first_message_line)


def resolve_log_path(log_path: str, tree: FileTree, root_doc_id: str | None) -> dict | None:
    """Find the project entity a compile log path refers to, or None.

    parse_latex_log already strips "./" and the CLSI /compiles/<id>/ prefix. LaTeX runs in the root
    document's folder, and the web prefixes that folder to "./" paths (output-files.ts
    normalizeFilePath L270-L286), so try the path relative to the root document's folder first and
    then from the project root.
    """
    candidates = []
    if root_doc_id is not None:
        root_doc_folder = posixpath.dirname(tree.path_of(root_doc_id))
        if root_doc_folder:
            candidates.append(posixpath.join(root_doc_folder, log_path))
    candidates.append(log_path)
    for candidate in candidates:
        entity = tree.find_by_path(posixpath.normpath(candidate))
        if entity is not None:
            return entity
    return None


def quote(text: str) -> str:
    """Shorten text to one quoted line for the review list."""
    one_line = " ".join(text.split())
    if len(one_line) > QUOTE_MAX_CHARS:
        one_line = one_line[: QUOTE_MAX_CHARS - 1] + "\u2026"
    return f'"{one_line}"'


def format_millis(timestamp_ms: int | float | str | None) -> str:
    """Format an epoch-milliseconds or ISO timestamp as local "YYYY-MM-DD HH:MM" ("" when missing)."""
    if timestamp_ms is None:
        return ""
    if isinstance(timestamp_ms, str):
        moment = datetime.datetime.fromisoformat(timestamp_ms.replace("Z", "+00:00"))
    else:
        moment = datetime.datetime.fromtimestamp(timestamp_ms / 1000, tz=datetime.timezone.utc)
    return moment.astimezone().strftime("%Y-%m-%d %H:%M")


def comment_prompt(comment, thread: dict | None, user_names: dict[str, str]) -> Text:
    """Option text for one comment range and its thread messages (from GET /project/:id/threads)."""
    row, _ = comment.start
    header = Text.assemble(("C", "bold magenta"), f" line {row + 1} ", (quote(comment.text), "italic"))
    if thread is None:
        header.append("\n  (thread not loaded)", style="dim")
        return header
    if thread.get("resolved"):
        header.append("  resolved", style="green")
    for message in thread.get("messages", []):
        user = message.get("user") or {}
        author = person_name(user.get("first_name"), user.get("last_name"), user.get("email"))
        if not user:
            author = user_names.get(message.get("user_id", ""), "Unknown")
        header.append(f"\n  {author}: ", style="bold")
        header.append(message.get("content", ""))
        header.append(f"  {format_millis(message.get('timestamp'))}", style="dim")
    return header


def tracked_change_prompt(change, user_names: dict[str, str]) -> Text:
    """Option text for one tracked insertion or deletion."""
    row, _ = change.start
    if change.kind == "insert":
        marker = ("+", "bold green")
        verb = "Added"
    else:
        marker = ("-", "bold red")
        verb = "Deleted"
    author = user_names.get(change.user_id, "Unknown")
    return Text.assemble(
        marker,
        f" line {row + 1} {verb} ",
        (quote(change.text), "italic"),
        f"\n  {author}  ",
        (format_millis(change.timestamp), "dim"),
    )


def review_items(comments, tracked_changes, threads: dict, user_names: dict[str, str]) -> list[tuple[Text, tuple[int, int]]]:
    """Return (prompt, start location) for every comment and tracked change, in document order."""
    items = []
    for comment in comments:
        items.append((comment.start, 0, comment_prompt(comment, threads.get(comment.thread_id), user_names)))
    for change in tracked_changes:
        items.append((change.start, 1, tracked_change_prompt(change, user_names)))
    # Sort by position; at the same position comments come before changes, like the web margin.
    items.sort(key=lambda item: (item[0], item[1]))
    return [(prompt, start) for start, _, prompt in items]


def compile_status_text(status: str, entries: list[LogEntry], pdf_path) -> Text:
    """Summary shown above the compile log: server status, entry counts, where the PDF was saved."""
    counts = {level: 0 for level in LOG_LEVEL_TAGS}
    for entry in entries:
        counts[entry.level] += 1
    status_style = "bold green" if status == "success" else "bold red"
    text = Text.assemble("Compile: ", (status, status_style))
    text.append(f"\n{counts['error']} errors, {counts['warning']} warnings, {counts['typesetting']} typesetting")
    if pdf_path is None:
        text.append("\nNo PDF was produced.")
    else:
        text.append(f"\nPDF: {pdf_path}\n(ctrl+o opens it)")
    return text
