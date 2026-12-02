"""End-to-end tests of the Textual UI against the fake Overleaf server (tests/fake_overleaf.py).

Each test starts the app with Textual's pilot, opens the seeded project, and checks what a user
would see or what the server ends up storing.
Run: .venv/bin/python -m pytest tests/test_ui.py -q
"""

import contextlib
import time

from textual import events
from textual.keys import _character_to_key
from textual.widgets import ContentSwitcher, Input, OptionList

from overleaf_tui import realtime
from overleaf_tui.http_api import OverleafHttp
from overleaf_tui.text_encoding import to_units
from overleaf_tui.ui import local_files
from overleaf_tui.ui.app import OverleafApp
from overleaf_tui.ui.dialogs import MessageScreen
from overleaf_tui.ui.editor_screen import EditorScreen
from overleaf_tui.ui.file_tree_view import ProjectTree

TERMINAL_SIZE = (160, 45)
WAIT_TIMEOUT_S = 5.0
POLL_INTERVAL_S = 0.02


async def wait_until(pilot, condition, timeout_s: float = WAIT_TIMEOUT_S) -> None:
    """Let the app run until condition() holds; fail the test after timeout_s."""
    deadline = time.monotonic() + timeout_s
    while not condition():
        assert time.monotonic() < deadline, "condition not reached in time"
        await pilot.pause(POLL_INTERVAL_S)


@contextlib.asynccontextmanager
async def open_editor(fake_overleaf, tmp_path, monkeypatch):
    """Run the app on the seeded project until main.tex is shown; yield (pilot, editor screen)."""
    # PDFs and backups go to the test's directory instead of ~/.cache.
    monkeypatch.setattr(local_files, "CACHE_DIR", tmp_path / "cache")
    http = await OverleafHttp.open(fake_overleaf.base_url, fake_overleaf.cookie_file)
    app = OverleafApp(http, fake_overleaf.project_id)
    main_id = fake_overleaf.doc_ids["main.tex"]
    try:
        async with app.run_test(size=TERMINAL_SIZE) as pilot:
            await wait_until(pilot, lambda: isinstance(app.screen, EditorScreen))
            screen = app.screen
            await wait_until(pilot, lambda: screen.editor.session is not None and screen.editor.session.doc_id == main_id)
            yield pilot, screen
    finally:
        await http.close()


def unit_position(text: str, needle: str) -> int:
    """JavaScript index (UTF-16 units) of the first occurrence of needle in text."""
    return to_units(text).index(to_units(needle))


def tree_labels(screen: EditorScreen) -> list[str]:
    """Plain labels of every node in the file tree, depth-first."""
    labels = []
    pending = [screen.query_one(ProjectTree).root]
    while pending:
        node = pending.pop()
        labels.append(node.label.plain)
        pending.extend(reversed(node.children))
    return labels


async def submit_prompt(pilot, answer: str) -> None:
    """Answer the open text prompt (typing key by key is slow and already covered by the editor tests)."""
    pilot.app.screen.query_one(Input).value = answer
    await pilot.press("enter")


async def test_typing_reaches_server(fake_overleaf, tmp_path, monkeypatch):
    main_id = fake_overleaf.doc_ids["main.tex"]
    async with open_editor(fake_overleaf, tmp_path, monkeypatch) as (pilot, screen):
        editor = screen.editor
        editor.move_cursor((2, 0))
        await pilot.press(*"한글 ok ")
        # A non-BMP character, which the server would store as U+FFFD. Pilot cannot synthesise it
        # (unicodedata has no name "grinning_face"), so post the Key event the terminal driver makes.
        editor.post_message(events.Key(_character_to_key("😀"), "😀"))
        await pilot.pause()
        assert editor.document.get_line(2) == "한글 ok \ufffd\\begin{document}"
        await screen.sessions[main_id].flush()
        assert fake_overleaf.doc_text(main_id) == editor.text


async def test_remote_edit_keeps_local_cursor_on_same_character(fake_overleaf, tmp_path, monkeypatch):
    main_id = fake_overleaf.doc_ids["main.tex"]
    async with open_editor(fake_overleaf, tmp_path, monkeypatch) as (pilot, screen):
        editor = screen.editor
        # Cursor before "세" in "안녕하세요, Overleaf TUI 클라이언트입니다." (row 4).
        editor.move_cursor((4, 3))
        assert editor.document.get_line(4)[3] == "세"

        server_text = fake_overleaf.doc_text(main_id)
        await fake_overleaf.inject_edit(main_id, [{"p": unit_position(server_text, "안녕하세요"), "i": "XY"}])
        await fake_overleaf.inject_edit(main_id, [{"p": 0, "i": "% remote line\n"}])
        await wait_until(pilot, lambda: editor.text == fake_overleaf.doc_text(main_id))

        row, column = editor.cursor_location
        assert (row, column) == (5, 5)
        assert editor.document.get_line(row)[column] == "세"


async def test_remote_edits_above_and_below_keep_the_viewport(fake_overleaf, tmp_path, monkeypatch):
    main_id = fake_overleaf.doc_ids["main.tex"]
    async with open_editor(fake_overleaf, tmp_path, monkeypatch) as (pilot, screen):
        editor = screen.editor
        # Make the document long enough to scroll (short lines: one visual line per row).
        long_tail = "".join(f"\nfiller line {number}" for number in range(200))
        await fake_overleaf.inject_edit(main_id, [{"p": len(to_units(fake_overleaf.doc_text(main_id))), "i": long_tail}])
        await wait_until(pilot, lambda: editor.text == fake_overleaf.doc_text(main_id))

        # Cursor stays at the top while the view shows the middle of the document.
        editor.move_cursor((0, 0))
        editor.scroll_to(y=100, animate=False, immediate=True)
        await pilot.pause()
        first_visible_text = editor.document.get_line(editor.scroll_offset.y)

        await fake_overleaf.inject_edit(main_id, [{"p": 0, "i": "% above 1\n% above 2\n"}])
        server_text = fake_overleaf.doc_text(main_id)
        await fake_overleaf.inject_edit(main_id, [{"p": len(to_units(server_text)), "i": "\n% below"}])
        await wait_until(pilot, lambda: editor.text == fake_overleaf.doc_text(main_id))
        await pilot.pause()

        assert editor.scroll_offset.y == 102
        assert editor.document.get_line(editor.scroll_offset.y) == first_visible_text
        # The cursor moved with its text but the view did not jump to it.
        assert editor.cursor_location == (2, 0)


async def test_undo_removes_own_edit_and_keeps_remote_edit(fake_overleaf, tmp_path, monkeypatch):
    main_id = fake_overleaf.doc_ids["main.tex"]
    async with open_editor(fake_overleaf, tmp_path, monkeypatch) as (pilot, screen):
        editor = screen.editor
        session = screen.sessions[main_id]
        editor.move_cursor((2, 0))
        await pilot.press("A", "B", "C")
        await session.flush()

        await fake_overleaf.inject_edit(main_id, [{"p": 0, "i": "REMOTE "}])
        await wait_until(pilot, lambda: editor.text.startswith("REMOTE "))

        await pilot.press("ctrl+z")
        assert "ABC" not in editor.text
        await session.flush()
        server_text = fake_overleaf.doc_text(main_id)
        assert server_text == editor.text
        assert server_text.startswith("REMOTE \\documentclass")
        assert "ABC" not in server_text


async def test_compile_error_entry_jumps_to_intro_line_3(fake_overleaf, tmp_path, monkeypatch):
    intro_id = fake_overleaf.doc_ids["sections/intro.tex"]
    async with open_editor(fake_overleaf, tmp_path, monkeypatch) as (pilot, screen):
        await pilot.press("ctrl+s")
        compile_log = screen.query_one("#compile-log", OptionList)
        await wait_until(pilot, lambda: compile_log.option_count > 0)

        error_index = None
        for index, entry in enumerate(screen.log_entries):
            if entry.level == "error" and entry.file == "sections/intro.tex" and entry.line == 3:
                error_index = index
        assert error_index is not None
        assert screen.pdf_path == tmp_path / "cache" / fake_overleaf.project_id / "output.pdf"
        assert screen.pdf_path.read_bytes().startswith(b"%PDF")

        compile_log.focus()
        compile_log.highlighted = error_index
        await pilot.press("enter")
        editor = screen.editor
        await wait_until(pilot, lambda: editor.session is not None and editor.session.doc_id == intro_id)
        assert editor.cursor_location == (2, 0)
        assert editor.document.get_line(2).startswith("\\badcommand")


async def test_create_rename_delete_doc_updates_tree(fake_overleaf, tmp_path, monkeypatch):
    async with open_editor(fake_overleaf, tmp_path, monkeypatch) as (pilot, screen):
        tree = screen.query_one(ProjectTree)
        await pilot.press("f2")
        tree.move_cursor(tree.root)

        await pilot.press("n")
        await submit_prompt(pilot, "a.tex")
        await wait_until(pilot, lambda: "a.tex" in tree_labels(screen))
        # Let the rebuilt tree render (it restores its own cursor then) before moving the cursor.
        await pilot.pause()

        tree.move_cursor(next(node for node in tree.root.children if node.label.plain == "a.tex"))
        await pilot.press("r")
        # The prompt starts with the old name.
        assert pilot.app.screen.query_one(Input).value == "a.tex"
        await submit_prompt(pilot, "b.tex")
        await wait_until(pilot, lambda: "b.tex" in tree_labels(screen) and "a.tex" not in tree_labels(screen))
        await pilot.pause()

        tree.move_cursor(next(node for node in tree.root.children if node.label.plain == "b.tex"))
        await pilot.press("delete")
        await pilot.press("y")
        await wait_until(pilot, lambda: "b.tex" not in tree_labels(screen))


async def test_deleting_the_open_document_keeps_the_app_running(fake_overleaf, tmp_path, monkeypatch):
    main_id = fake_overleaf.doc_ids["main.tex"]
    async with open_editor(fake_overleaf, tmp_path, monkeypatch) as (pilot, screen):
        tree = screen.query_one(ProjectTree)
        await pilot.press("f2")
        tree.move_cursor(next(node for node in tree.root.children if node.label.plain.startswith("main.tex")))
        await pilot.press("delete")
        await pilot.press("y")
        await wait_until(pilot, lambda: not any(label.startswith("main.tex") for label in tree_labels(screen)))
        await pilot.pause()

        # The editor let go of the deleted document instead of the status bar crashing on its path.
        assert pilot.app.screen is screen
        assert screen.editor.session is None
        assert main_id not in screen.sessions
        assert screen.query_one("#center", ContentSwitcher).current == "info"


async def test_exit_without_ctrl_q_still_sends_every_open_document(fake_overleaf, tmp_path, monkeypatch):
    main_id = fake_overleaf.doc_ids["main.tex"]
    intro_id = fake_overleaf.doc_ids["sections/intro.tex"]
    async with open_editor(fake_overleaf, tmp_path, monkeypatch) as (pilot, screen):
        editor = screen.editor
        editor.move_cursor((0, 0))
        # Both edits stay unsent: the flush delay alone is 2 s.
        await pilot.press(*"M1 ")
        screen.open_entity(intro_id)
        await wait_until(pilot, lambda: editor.session is not None and editor.session.doc_id == intro_id)
        editor.move_cursor((0, 0))
        await pilot.press(*"I1 ")
        # Leave the way a worker hitting SessionExpired does (app.exit), not through ctrl+q.
        pilot.app.exit(return_code=2)
    # on_unmount ran after the widgets were gone and still flushed both documents.
    assert fake_overleaf.doc_text(main_id).startswith("M1 \\documentclass")
    assert fake_overleaf.doc_text(intro_id).startswith("I1 \\section")


async def test_collaborator_is_listed_painted_and_sees_our_cursor(fake_overleaf, tmp_path, monkeypatch):
    main_id = fake_overleaf.doc_ids["main.tex"]
    async with open_editor(fake_overleaf, tmp_path, monkeypatch) as (pilot, screen):
        other_cursor = {
            "row": 4,
            "column": 2,
            "doc_id": main_id,
            "id": "P.other-browser",
            "user_id": fake_overleaf.other_user_id,
            "email": "jiwoo@example.com",
            "name": "Jiwoo Park",
        }
        # getConnectedUsers replaces the whole list, so let the initial load finish first.
        await wait_until(pilot, lambda: all(worker.is_finished for worker in pilot.app.workers if worker.group == "collaborators"))
        await fake_overleaf.emit_to_all("clientTracking.clientUpdated", other_cursor)
        people = screen.query_one("#people", OptionList)
        await wait_until(pilot, lambda: people.option_count == 1)
        assert "Jiwoo Park" in str(people.get_option_at_index(0).prompt)
        assert "main.tex:5" in str(people.get_option_at_index(0).prompt)
        assert [location for location, _ in screen.editor.collaborator_cursors] == [(4, 2)]

        # With someone online our own cursor goes out 500 ms after it rests.
        screen.editor.move_cursor((3, 1))
        our_connection = fake_overleaf.connections[screen.connection.info.public_id]
        await wait_until(pilot, lambda: our_connection.cursor == {"row": 3, "column": 1, "doc_id": main_id})

        people.focus()
        await pilot.press("enter")
        await wait_until(pilot, lambda: screen.editor.cursor_location == (4, 2))


async def test_out_of_sync_backs_up_unsent_text_and_reloads(fake_overleaf, tmp_path, monkeypatch):
    # The fake drops the socket after otUpdateError; reconnect at once instead of the web's 3-10 s countdown.
    monkeypatch.setattr(realtime, "reconnect_countdown_s", lambda: 0.0)
    main_id = fake_overleaf.doc_ids["main.tex"]
    async with open_editor(fake_overleaf, tmp_path, monkeypatch) as (pilot, screen):
        editor = screen.editor
        editor.move_cursor((0, 0))
        # Typed text stays unsent for the 2 s flush delay.
        await pilot.press(*"unsent ")
        await fake_overleaf.emit_ot_update_error(main_id)
        await wait_until(pilot, lambda: isinstance(pilot.app.screen, MessageScreen))
        assert editor.read_only
        backups = list((tmp_path / "cache" / "backups" / fake_overleaf.project_id).iterdir())
        assert [backup.read_text() for backup in backups] == ["unsent " + fake_overleaf.doc_text(main_id)]
        # Backups hold manuscript text: private like the cookie file.
        assert backups[0].stat().st_mode & 0o777 == 0o600

        await pilot.press("enter")
        await wait_until(pilot, lambda: editor.session is not None and editor.session is screen.sessions.get(main_id))
        assert not editor.read_only
        assert editor.text == fake_overleaf.doc_text(main_id)
