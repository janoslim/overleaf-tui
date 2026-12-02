"""Live check of overleaf-tui against a real Overleaf project: real-time editing, convergence, compile.

Overleaf's protocol is not a public API and can change without notice; this script tells whether the
client still works with the live server. It writes to the project, so it only runs on a throwaway
project whose name starts with TEST_PROJECT_NAME_PREFIX and refuses every other project.

Steps:
  1. Sign in with the cookie file and open two real-time connections to the project, like two
     browser tabs of the same user.
  2. Report the project name, our permission level and the root document's type (history-ot
     documents are not supported yet).
  3. Create a scratch document, then edit it from both connections at the same spots for several
     rounds before either side has seen the other's edits (Korean text, ASCII, line breaks, deletes).
  4. Check that both clients' text and the text the server returns over HTTP are identical.
  5. Compile the project once and report the status, the parsed log entries and the output sizes.
  6. Delete the scratch document.

Input : --project PROJECT_URL_OR_ID; cookie file holding the browser's Cookie header.
Output: report on stdout; exit status 0 only when every check passed.
Run   : .venv/bin/python scripts/live_check.py --project https://www.overleaf.com/project/<id>
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import time
from pathlib import Path

from overleaf_tui.__main__ import DEFAULT_COOKIE_FILE, DEFAULT_SERVER_URL, project_id_from_argument
from overleaf_tui.compile_log import parse_latex_log
from overleaf_tui.doc_sync import TextChange
from overleaf_tui.http_api import OverleafHttp
from overleaf_tui.realtime import DocSession, ProjectConnection, UnsupportedDocType

# Safety: the script creates, edits and deletes a document, so it only touches projects named like this.
TEST_PROJECT_NAME_PREFIX = "overleaf-tui-test"
SCRATCH_DOC_NAME = "overleaf-tui-live-check.tex"
CONCURRENT_EDIT_ROUNDS = 5
CONVERGENCE_TIMEOUT_S = 30.0
POLL_INTERVAL_S = 0.05
BASE_TEXT = "base line 0123456789\n둘째 줄 한글 텍스트\n"
EXIT_CHECK_FAILED = 1
EXIT_REFUSED = 2


class EditorText:
    """Stand-in for the TUI editor: the text a client shows, updated by local and remote edits."""

    def __init__(self, text: str) -> None:
        self.lines = text.split("\n")

    @property
    def text(self) -> str:
        return "\n".join(self.lines)

    def replace(self, change: TextChange) -> None:
        """Replace the display range [start, end) with the change's text."""
        (start_row, start_column), (end_row, end_column) = sorted((change.start, change.end))
        joined = self.lines[start_row][:start_column] + change.text + self.lines[end_row][end_column:]
        self.lines[start_row : end_row + 1] = joined.split("\n")

    def apply(self, changes: list[TextChange]) -> None:
        """Apply server-driven edits in order (DocSession.on_remote_changes)."""
        for change in changes:
            self.replace(change)


def parse_arguments() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--project", required=True, help="URL or id of a project named overleaf-tui-test...")
    parser.add_argument("--server", default=DEFAULT_SERVER_URL)
    parser.add_argument("--cookie-file", default=DEFAULT_COOKIE_FILE)
    return parser.parse_args()


def type_into(session: DocSession, editor: EditorText, change: TextChange) -> None:
    """A local edit as the TUI makes it: the editor applies it first, then reports it."""
    editor.replace(change)
    session.local_change(change)


async def wait_for(predicate, what: str) -> None:
    """Poll `predicate` until it holds; raise TimeoutError naming `what` after CONVERGENCE_TIMEOUT_S."""
    deadline_s = time.monotonic() + CONVERGENCE_TIMEOUT_S
    while not predicate():
        if time.monotonic() > deadline_s:
            raise TimeoutError(f"timed out waiting for {what}")
        await asyncio.sleep(POLL_INTERVAL_S)


async def report_root_doc_type(connection: ProjectConnection) -> bool:
    """Join and leave the root document to learn its type; return False for unsupported history-ot."""
    root_doc_id = connection.info.project.get("rootDoc_id")
    if root_doc_id is None:
        print("root document: none set")
        return True
    try:
        session = await connection.open_doc(root_doc_id)
    except UnsupportedDocType:
        print("root document type: history-ot (NOT supported by overleaf-tui yet)")
        return False
    print(f"root document type: sharejs-text-ot, {len(session.sync.text)} characters, version {session.sync.version}")
    await session.close()
    return True


async def edit_concurrently(first: DocSession, second: DocSession) -> tuple[EditorText, EditorText]:
    """Edit the same spots from both sessions each round, before either sees the other's edits."""
    first_editor = EditorText(first.sync.text)
    second_editor = EditorText(second.sync.text)
    first.on_remote_changes = first_editor.apply
    second.on_remote_changes = second_editor.apply

    # Shared starting text, so the rounds below have characters to delete.
    type_into(first, first_editor, TextChange((0, 0), (0, 0), BASE_TEXT))
    await first.flush()
    await wait_for(lambda: second.sync.text == first.sync.text, "the base text to reach the second client")

    for round_number in range(CONCURRENT_EDIT_ROUNDS):
        # Same insert position on both sides (tie-break), plus a delete on line 1 that overlaps the spot
        # where the other client splits that line. Ranges are clamped because line 1 shrinks over rounds.
        type_into(first, first_editor, TextChange((0, 0), (0, 0), f"A{round_number}가 "))
        type_into(second, second_editor, TextChange((0, 0), (0, 0), f"B{round_number}나 "))
        delete_end_column = min(2, len(second_editor.lines[1]))
        if delete_end_column > 0:
            type_into(second, second_editor, TextChange((1, 0), (1, delete_end_column), ""))
        split_column = min(1, len(first_editor.lines[1]))
        type_into(first, first_editor, TextChange((1, split_column), (1, split_column), f"[{round_number}]\n"))
        await asyncio.gather(first.flush(), second.flush())
    return first_editor, second_editor


async def check_convergence(http: OverleafHttp, project_id: str, doc_id: str, sessions, editors) -> bool:
    """Wait until both clients agree, then compare them with the server's copy over HTTP."""
    first, second = sessions
    await wait_for(
        lambda: first.sync.version == second.sync.version and first.sync.text == second.sync.text,
        "both clients to reach the same version",
    )
    server_text = await http.download_doc(project_id, doc_id)
    checks = {
        "client A == client B": first.sync.text == second.sync.text,
        "client A == server": first.sync.text == server_text,
        "editor A == client A": editors[0].text == first.sync.text,
        "editor B == client B": editors[1].text == second.sync.text,
    }
    for name, passed in checks.items():
        print(f"  {'ok  ' if passed else 'FAIL'} {name}")
    print(f"  final version {first.sync.version}, {len(server_text.splitlines())} lines")
    return all(checks.values())


async def check_compile(http: OverleafHttp, project_id: str, root_doc_id: str | None) -> bool:
    """Compile once and report status, log entries and output sizes; True when output.log was fetched."""
    result = await http.compile(project_id, root_doc_id)
    print(f"compile status: {result.status}")
    output_paths = [output_file["path"] for output_file in result.output_files]
    if "output.log" not in output_paths:
        print(f"  FAIL no output.log among {output_paths}")
        return False
    log_text = (await http.fetch_output(project_id, result, "output.log")).decode("utf-8", errors="replace")
    entries = parse_latex_log(log_text)
    print(f"  output.log {len(log_text)} characters, {len(entries)} log entries")
    for entry in entries[:5]:
        print(f"    {entry.level} {entry.file}:{entry.line} {entry.message}")
    if "output.pdf" in output_paths:
        pdf_bytes = await http.fetch_output(project_id, result, "output.pdf")
        print(f"  output.pdf {len(pdf_bytes)} bytes, starts with {pdf_bytes[:5]!r}")
    return True


async def run(server_url: str, cookie_file: Path, project_id: str) -> int:
    """Run every check in order and return the process exit status."""
    http = await OverleafHttp.open(server_url, cookie_file)
    print(f"signed in as {http.email}")
    first = ProjectConnection(http, project_id)
    second = ProjectConnection(http, project_id)
    scratch_doc_id = None
    try:
        info = await first.connect()
        project_name = info.project["name"]
        print(f"project: {project_name!r}, permission {info.permissions_level}, our id {info.public_id}")
        # Refuse before writing anything: this script must never edit a real project.
        if not project_name.startswith(TEST_PROJECT_NAME_PREFIX):
            print(f"REFUSED: the project name must start with {TEST_PROJECT_NAME_PREFIX!r}")
            return EXIT_REFUSED
        await second.connect()

        root_doc_supported = await report_root_doc_type(first)

        scratch_doc = await http.create_doc(project_id, first.tree.root_folder["_id"], SCRATCH_DOC_NAME)
        scratch_doc_id = scratch_doc["_id"]
        print(f"created {SCRATCH_DOC_NAME} ({scratch_doc_id}); editing it from two clients")
        try:
            sessions = (await first.open_doc(scratch_doc_id), await second.open_doc(scratch_doc_id))
        except UnsupportedDocType:
            print("  FAIL new documents in this project are history-ot; real-time editing is not supported yet")
            return EXIT_CHECK_FAILED
        editors = await edit_concurrently(*sessions)
        converged = await check_convergence(http, project_id, scratch_doc_id, sessions, editors)
        for session in sessions:
            await session.close()

        compiled = await check_compile(http, project_id, info.project.get("rootDoc_id"))
        all_passed = converged and compiled and root_doc_supported
        print("RESULT:", "all checks passed" if all_passed else "some checks FAILED")
        return 0 if all_passed else EXIT_CHECK_FAILED
    finally:
        # Clean up the scratch document even when a check failed half-way.
        if scratch_doc_id is not None:
            await http.delete_entity(project_id, "doc", scratch_doc_id)
            print(f"deleted {SCRATCH_DOC_NAME}")
        await first.close()
        await second.close()
        await http.close()


def main() -> None:
    arguments = parse_arguments()
    project_id = project_id_from_argument(arguments.project)
    if project_id is None:
        sys.exit(f"not an Overleaf project URL or id: {arguments.project}")
    cookie_file = Path(arguments.cookie_file).expanduser()
    sys.exit(asyncio.run(run(arguments.server.rstrip("/"), cookie_file, project_id)))


if __name__ == "__main__":
    main()
