"""Integration tests for overleaf_tui.realtime against the in-process fake Overleaf (tests/fake_overleaf.py).

Covers: connect + open + edit round trip, two editors converging with the server, reconnect with an
unacknowledged inflight op (applied exactly once), dupIfSource resends, otUpdateError and version gaps,
history-ot refusal, cursors and presence, file tree / setting / review events, rejections and
server-requested reconnects.

Run: .venv/bin/python -m pytest tests/test_realtime.py -q
"""

import asyncio

import pytest

from overleaf_tui import realtime
from overleaf_tui.doc_sync import TextChange
from overleaf_tui.http_api import OverleafHttp
from overleaf_tui.realtime import (
    Collaborator,
    CollaboratorLeft,
    ConnectionRejected,
    ConnectionState,
    CursorEvent,
    DocOutOfSync,
    ProjectConnection,
    ProjectSettingEvent,
    ReviewEvent,
    TreeEvent,
    UnsupportedDocType,
)
from overleaf_tui.text_encoding import to_units
from tests.fake_overleaf import SESSION_COOKIE_NAME, FakeOverleaf

WAIT_S = 5.0  # upper bound for every wait; a passing test never gets near it
# Line 5 of the seeded main.tex is "수학 기호 𝔸는 BMP 밖 문자입니다.": display column 7 is just after
# the non-BMP 𝔸, which is UTF-16 column 8.
NON_BMP_ROW = 5
AFTER_NON_BMP_COLUMN = 7
AFTER_NON_BMP_UNIT_COLUMN = 8


# ── Fixtures and helpers ──────────────────────────────────────────────────


@pytest.fixture(autouse=True)
def fast_reconnects(monkeypatch):
    """Shrink the web's 3-10 s reconnect countdown and the graceful-reconnect idle wait."""
    monkeypatch.setattr(realtime, "RECONNECT_COUNTDOWN_MIN_S", 0.05)
    monkeypatch.setattr(realtime, "RECONNECT_COUNTDOWN_SPREAD_S", 0.0)
    monkeypatch.setattr(realtime, "GRACEFUL_RECONNECT_IDLE_S", 0.05)


@pytest.fixture
async def http(fake_overleaf):
    """HTTP client of the main seeded user (owner of the project)."""
    client = await OverleafHttp.open(fake_overleaf.base_url, fake_overleaf.cookie_file)
    yield client
    await client.close()


@pytest.fixture
async def other_http(fake_overleaf, tmp_path):
    """HTTP client of the second seeded user, i.e. a collaborator in another browser."""
    cookie_file = tmp_path / "other-cookie"
    cookie_file.write_text(f"{SESSION_COOKIE_NAME}={fake_overleaf.other_session_cookie}\n")
    client = await OverleafHttp.open(fake_overleaf.base_url, cookie_file)
    yield client
    await client.close()


@pytest.fixture
async def connection(fake_overleaf, http):
    """Connected ProjectConnection of the main user."""
    project_connection = ProjectConnection(http, fake_overleaf.project_id)
    await project_connection.connect()
    yield project_connection
    await project_connection.close()


@pytest.fixture
async def other_connection(fake_overleaf, other_http):
    """Connected ProjectConnection of the collaborator."""
    project_connection = ProjectConnection(other_http, fake_overleaf.project_id)
    await project_connection.connect()
    yield project_connection
    await project_connection.close()


class EditorText:
    """Stand-in for the TUI editor: a list of lines that TextChanges are applied to."""

    def __init__(self, text: str) -> None:
        self.lines = text.split("\n")

    @property
    def text(self) -> str:
        return "\n".join(self.lines)

    def apply(self, changes: list[TextChange]) -> None:
        """Apply server-driven edits in order (the on_remote_changes callback)."""
        for change in changes:
            self.replace(change)

    def replace(self, change: TextChange) -> None:
        """Replace [start, end) with the change's text."""
        (start_row, start_column), (end_row, end_column) = sorted((change.start, change.end))
        joined = self.lines[start_row][:start_column] + change.text + self.lines[end_row][end_column:]
        self.lines[start_row : end_row + 1] = joined.split("\n")


def type_into(session, editor: EditorText, change: TextChange) -> None:
    """A local edit: the editor applies it first, then reports it to the session."""
    editor.replace(change)
    session.local_change(change)


async def next_event(connection: ProjectConnection, event_type: type, **fields):
    """Return the next queued event of `event_type` whose attributes equal `fields`, skipping others."""

    async def find():
        while True:
            event = await connection.events.get()
            if isinstance(event, event_type) and all(getattr(event, name) == value for name, value in fields.items()):
                return event

    return await asyncio.wait_for(find(), WAIT_S)


async def wait_until(predicate) -> None:
    """Poll `predicate` until it holds (fails the test after WAIT_S)."""

    async def poll():
        while not predicate():
            await asyncio.sleep(0.01)

    await asyncio.wait_for(poll(), WAIT_S)


def queued_events(connection: ProjectConnection) -> list:
    """Take every event queued right now."""
    events = []
    while not connection.events.empty():
        events.append(connection.events.get_nowait())
    return events


# ── Connect, open, edit ───────────────────────────────────────────────────


async def test_connect_open_and_edit_round_trip(fake_overleaf, http, connection):
    project_id = fake_overleaf.project_id
    doc_id = fake_overleaf.doc_ids["main.tex"]
    info = connection.info
    assert (info.permissions_level, info.protocol_version) == ("owner", 2)
    assert info.public_id.startswith("P.")
    assert connection.tree.find_by_path("sections/intro.tex")["_id"] == fake_overleaf.doc_ids["sections/intro.tex"]
    await next_event(connection, ConnectionState, state="connected")

    session = await connection.open_doc(doc_id)
    # Lines and range texts arrive Latin-1-packed; Korean text and the non-BMP character must survive.
    assert session.sync.text == fake_overleaf.doc_text(doc_id)
    assert [change.text for change in session.sync.tracked_changes] == ["Overleaf TUI"]
    assert [comment.text for comment in session.sync.comments] == ["안녕하세요"]

    states = []
    session.on_state_changed = states.append
    start_version = session.sync.version
    session.local_change(TextChange((NON_BMP_ROW, AFTER_NON_BMP_COLUMN), (NON_BMP_ROW, AFTER_NON_BMP_COLUMN), "★"))
    await session.flush()

    assert states == ["pending", "inflight", "saved"]
    assert session.sync.version == start_version + 1
    assert "𝔸★는" in fake_overleaf.doc_text(doc_id)
    assert fake_overleaf.doc_text(doc_id) == session.sync.text
    assert await http.download_doc(project_id, doc_id) == session.sync.text


async def test_remote_edits_reach_the_editor(fake_overleaf, connection):
    doc_id = fake_overleaf.doc_ids["main.tex"]
    session = await connection.open_doc(doc_id)
    editor = EditorText(session.sync.text)
    session.on_remote_changes = editor.apply

    # Another browser inserts right after 𝔸 (server positions are UTF-16 offsets) while we type on line 0.
    units = to_units(fake_overleaf.doc_text(doc_id))
    position = units.index(to_units("𝔸")) + 2
    type_into(session, editor, TextChange((0, 0), (0, 0), "% mine\n"))
    await fake_overleaf.inject_edit(doc_id, [{"p": position, "i": "!"}])
    await session.flush()

    await wait_until(lambda: fake_overleaf.doc_text(doc_id) == session.sync.text)
    assert "𝔸!는" in session.sync.text and session.sync.text.startswith("% mine\n")
    assert editor.text == session.sync.text


async def test_two_editors_converge_with_the_server(fake_overleaf, http, connection, other_connection):
    doc_id = fake_overleaf.doc_ids["main.tex"]
    mine = await connection.open_doc(doc_id)
    theirs = await other_connection.open_doc(doc_id)
    my_editor = EditorText(mine.sync.text)
    their_editor = EditorText(theirs.sync.text)
    mine.on_remote_changes = my_editor.apply
    theirs.on_remote_changes = their_editor.apply

    # Each round both sides edit the same spots before either sees the other's edit.
    for round_number in range(4):
        type_into(mine, my_editor, TextChange((1, 0), (1, 0), f"[m{round_number}]"))
        type_into(theirs, their_editor, TextChange((1, 0), (1, 1), f"<t{round_number}>"))
        type_into(mine, my_editor, TextChange((NON_BMP_ROW, 0), (NON_BMP_ROW, 1), ""))
        type_into(theirs, their_editor, TextChange((NON_BMP_ROW, AFTER_NON_BMP_COLUMN), (NON_BMP_ROW, AFTER_NON_BMP_COLUMN), "#"))
        await asyncio.gather(mine.flush(), theirs.flush())

    server_text = fake_overleaf.doc_text(doc_id)
    await wait_until(lambda: mine.sync.text == theirs.sync.text == server_text)
    assert my_editor.text == mine.sync.text
    assert their_editor.text == theirs.sync.text
    assert await http.download_doc(fake_overleaf.project_id, doc_id) == server_text
    # Their inserts right of 𝔸 are never touched by our deletions at the start of that line.
    assert server_text.count("#") == 4


async def test_history_ot_document_is_refused(fake_overleaf, connection):
    with pytest.raises(UnsupportedDocType):
        await connection.open_doc(fake_overleaf.doc_ids["legacy-history.tex"])
    session = await connection.open_doc(fake_overleaf.doc_ids["main.tex"])
    assert session.sync.text == fake_overleaf.doc_text(fake_overleaf.doc_ids["main.tex"])


async def test_edits_flush_after_the_single_user_delay(fake_overleaf, connection, monkeypatch):
    monkeypatch.setattr(realtime, "SINGLE_USER_FLUSH_DELAY_S", 0.2)
    doc_id = fake_overleaf.doc_ids["main.tex"]
    session = await connection.open_doc(doc_id)
    session.local_change(TextChange((0, 0), (0, 0), "a"))
    await asyncio.sleep(0.05)
    assert session.sync.state == "pending"  # still inside the flush delay
    await wait_until(lambda: session.sync.state == "saved")
    assert fake_overleaf.doc_text(doc_id) == session.sync.text


async def test_edits_flush_sooner_once_a_collaborator_is_around(fake_overleaf, connection, other_connection, monkeypatch):
    monkeypatch.setattr(realtime, "SINGLE_USER_FLUSH_DELAY_S", 30.0)
    monkeypatch.setattr(realtime, "MULTI_USER_FLUSH_DELAY_S", 0.05)
    doc_id = fake_overleaf.doc_ids["main.tex"]
    session = await connection.open_doc(doc_id)
    await other_connection.open_doc(doc_id)
    await other_connection.send_cursor(doc_id, (0, 0))
    await next_event(connection, CursorEvent)

    session.local_change(TextChange((0, 0), (0, 0), "b"))
    await wait_until(lambda: session.sync.state == "saved")
    assert fake_overleaf.doc_text(doc_id) == session.sync.text


# ── Reconnects and resends ────────────────────────────────────────────────


async def test_reconnect_applies_an_unacknowledged_inflight_op_once(fake_overleaf, http, connection):
    doc_id = fake_overleaf.doc_ids["main.tex"]
    session = await connection.open_doc(doc_id)
    await next_event(connection, ConnectionState, state="connected")
    first_public_id = connection.info.public_id
    start_version = fake_overleaf.doc_version(doc_id)

    # The server applies the op but the ack never reaches us before the transport dies.
    fake_overleaf.hold_acks = True
    session.local_change(TextChange((0, 0), (0, 0), "% once\n"))
    flush_task = asyncio.create_task(session.flush())
    await wait_until(lambda: fake_overleaf.doc_version(doc_id) == start_version + 1)
    assert session.sync.state == "inflight"
    fake_overleaf.hold_acks = False
    await fake_overleaf.disconnect_all()

    await next_event(connection, ConnectionState, state="reconnecting")
    await next_event(connection, ConnectionState, state="connected")
    await asyncio.wait_for(flush_task, WAIT_S)
    assert connection.info.public_id != first_public_id
    assert fake_overleaf.doc_text(doc_id).count("% once") == 1
    assert fake_overleaf.doc_version(doc_id) == start_version + 1
    assert session.sync.version == start_version + 1
    assert session.sync.text == await http.download_doc(fake_overleaf.project_id, doc_id)


async def test_reconnect_sends_edits_made_while_disconnected(fake_overleaf, connection):
    doc_id = fake_overleaf.doc_ids["main.tex"]
    session = await connection.open_doc(doc_id)
    states = []
    session.on_state_changed = states.append
    fake_overleaf.reject_connections_with = "retry"  # keep us out while the others edit
    await fake_overleaf.disconnect_all()
    await next_event(connection, ConnectionState, state="reconnecting")

    session.local_change(TextChange((0, 0), (0, 0), "offline "))
    await fake_overleaf.inject_edit(fake_overleaf.doc_ids["main.tex"], [{"p": 0, "i": "% remote\n"}])
    fake_overleaf.reject_connections_with = None
    await asyncio.wait_for(session.flush(), WAIT_S)

    assert "reconnecting" in states and states[-1] == "saved"
    assert session.sync.text == fake_overleaf.doc_text(doc_id)
    # Same-position inserts: the op the server receives later (ours, sent after the reconnect) goes first.
    assert session.sync.text.startswith("offline % remote\n")


async def test_unacknowledged_op_is_resent_with_dup_if_source(fake_overleaf, connection, monkeypatch):
    monkeypatch.setattr(realtime, "INFLIGHT_OP_TIMEOUT_S", 0.1)
    doc_id = fake_overleaf.doc_ids["main.tex"]
    session = await connection.open_doc(doc_id)
    start_version = fake_overleaf.doc_version(doc_id)

    fake_overleaf.hold_acks = True
    session.local_change(TextChange((0, 0), (0, 0), "% twice?\n"))
    flush_task = asyncio.create_task(session.flush())
    await wait_until(lambda: fake_overleaf.doc_version(doc_id) == start_version + 1)
    await asyncio.sleep(0.35)  # a few resends, each recognised by the server as already applied
    fake_overleaf.hold_acks = False
    await asyncio.wait_for(flush_task, WAIT_S)

    assert fake_overleaf.doc_text(doc_id).count("% twice?") == 1
    assert fake_overleaf.doc_version(doc_id) == start_version + 1
    assert session.sync.text == fake_overleaf.doc_text(doc_id)


async def test_rejoin_too_far_behind_puts_the_doc_out_of_sync(fake_overleaf, connection):
    doc_id = fake_overleaf.doc_ids["main.tex"]
    await connection.open_doc(doc_id)
    fake_overleaf.reject_connections_with = "retry"
    await fake_overleaf.disconnect_all()
    await next_event(connection, ConnectionState, state="reconnecting")
    # More missed ops than the server keeps for catch-up (100, RedisManager.js).
    for _ in range(101):
        await fake_overleaf.inject_edit(doc_id, [{"p": 0, "i": "z"}])
    fake_overleaf.reject_connections_with = None

    out_of_sync = await next_event(connection, DocOutOfSync)
    assert out_of_sync.doc_id == doc_id and "could not load requested ops" in out_of_sync.reason
    reopened = await connection.open_doc(doc_id)
    assert reopened.sync.text == fake_overleaf.doc_text(doc_id)


async def test_version_gap_waits_for_the_rejoin_catch_up(fake_overleaf, connection, monkeypatch):
    monkeypatch.setattr(realtime, "GAP_TIMEOUT_S", 0.2)
    doc_id = fake_overleaf.doc_ids["main.tex"]
    session = await connection.open_doc(doc_id)
    start_version = fake_overleaf.doc_version(doc_id)

    # Our op is applied but its ack is held; a collaborator's op lands right after it, so that one
    # arrives a version ahead of us and waits in the gap queue.
    fake_overleaf.hold_acks = True
    session.local_change(TextChange((0, 0), (0, 0), "% mine\n"))
    flush_task = asyncio.create_task(session.flush())
    await wait_until(lambda: fake_overleaf.doc_version(doc_id) == start_version + 1)
    await fake_overleaf.inject_edit(doc_id, [{"p": 0, "i": "% theirs\n"}])
    await wait_until(lambda: session.sync.gap_started_at is not None)

    # The connection drops and stays down for longer than the gap timeout.
    fake_overleaf.hold_acks = False
    fake_overleaf.reject_connections_with = "retry"
    await fake_overleaf.disconnect_all()
    await next_event(connection, ConnectionState, state="reconnecting")
    await asyncio.sleep(0.4)
    fake_overleaf.reject_connections_with = None

    # The rejoin's catch-up brings the missing version: no out-of-sync, our op applied once.
    await asyncio.wait_for(flush_task, WAIT_S)
    assert session.sync.gap_started_at is None
    assert session.sync.text == fake_overleaf.doc_text(doc_id)
    assert fake_overleaf.doc_text(doc_id).count("% mine") == 1
    assert not [event for event in queued_events(connection) if isinstance(event, DocOutOfSync)]


async def test_rejoin_skips_a_document_closed_meanwhile(fake_overleaf, connection):
    main_id = fake_overleaf.doc_ids["main.tex"]
    intro_id = fake_overleaf.doc_ids["sections/intro.tex"]
    main_session = await connection.open_doc(main_id)
    intro_session = await connection.open_doc(intro_id)
    fake_overleaf.reject_connections_with = "retry"
    await fake_overleaf.disconnect_all()
    await next_event(connection, ConnectionState, state="reconnecting")
    # Both docs change while we are away, so both rejoin catch-ups carry an edit.
    await fake_overleaf.inject_edit(main_id, [{"p": 0, "i": "% a\n"}])
    await fake_overleaf.inject_edit(intro_id, [{"p": 0, "i": "% b\n"}])
    intro_version = intro_session.sync.version

    # main.tex is rejoined first; while intro.tex's joinDoc is in flight the UI closes intro.tex.
    close_tasks = []

    def close_intro_once(_changes):
        if not close_tasks:
            close_tasks.append(asyncio.create_task(intro_session.close()))

    late_calls = []
    main_session.on_remote_changes = close_intro_once
    intro_session.on_remote_changes = late_calls.append
    intro_session.on_state_changed = late_calls.append
    fake_overleaf.reject_connections_with = None

    await next_event(connection, ConnectionState, state="connected")
    await asyncio.gather(*close_tasks)
    assert late_calls == []  # the closed doc got no edits or states after its close
    assert intro_session.sync.version == intro_version
    assert main_session.sync.text == fake_overleaf.doc_text(main_id)


async def test_server_requested_reconnects(fake_overleaf, connection):
    doc_id = fake_overleaf.doc_ids["main.tex"]
    session = await connection.open_doc(doc_id)
    await next_event(connection, ConnectionState, state="connected")
    first_public_id = connection.info.public_id

    await fake_overleaf.emit_to_all("reconnectGracefully")
    await next_event(connection, ConnectionState, state="reconnecting")
    await next_event(connection, ConnectionState, state="connected")
    second_public_id = connection.info.public_id
    assert second_public_id != first_public_id

    await fake_overleaf.emit_to_all("forceDisconnect", "maintenance", 0)
    await next_event(connection, ConnectionState, state="reconnecting")
    await next_event(connection, ConnectionState, state="connected")
    assert connection.info.public_id not in (first_public_id, second_public_id)

    session.local_change(TextChange((0, 0), (0, 0), "still editable "))
    await session.flush()
    assert session.sync.text == fake_overleaf.doc_text(doc_id)


async def test_heartbeats_keep_the_connection_alive(tmp_path):
    fake = FakeOverleaf(tmp_path, heartbeat_interval_s=0.05, heartbeat_timeout_s=0.3)
    await fake.start()
    http = await OverleafHttp.open(fake.base_url, fake.cookie_file)
    connection = ProjectConnection(http, fake.project_id)
    await connection.connect()
    try:
        # The server drops a client that leaves a heartbeat unanswered for 0.3 s.
        await asyncio.sleep(1.0)
        assert fake.connected_public_ids() == [connection.info.public_id]
        states = [event.state for event in queued_events(connection) if isinstance(event, ConnectionState)]
        assert states == ["connected"]
    finally:
        await connection.close()
        await http.close()
        await fake.stop()


# ── Failures ──────────────────────────────────────────────────────────────


async def test_ot_update_error_puts_the_doc_out_of_sync(fake_overleaf, connection):
    doc_id = fake_overleaf.doc_ids["main.tex"]
    session = await connection.open_doc(doc_id)
    states = []
    session.on_state_changed = states.append

    await fake_overleaf.emit_ot_update_error(doc_id, "Delete component does not match")

    assert await next_event(connection, DocOutOfSync) == DocOutOfSync(doc_id, "Delete component does not match")
    assert states[-1] == "out_of_sync"
    with pytest.raises(ConnectionError):
        await session.flush()
    # The server dropped the socket after the error; the connection returns and the doc reopens.
    reopened = await connection.open_doc(doc_id)
    assert reopened.sync.text == fake_overleaf.doc_text(doc_id)


async def test_missing_server_update_puts_the_doc_out_of_sync(fake_overleaf, connection, monkeypatch):
    monkeypatch.setattr(realtime, "GAP_TIMEOUT_S", 0.1)
    doc_id = fake_overleaf.doc_ids["main.tex"]
    session = await connection.open_doc(doc_id)
    # An update one version ahead arrives; the one before it never does.
    future_update = {
        "doc": doc_id,
        "op": [{"p": 0, "i": "x"}],
        "v": session.sync.version + 1,
        "meta": {"source": "P.ghost", "user_id": fake_overleaf.other_user_id, "ts": 0},
    }
    await fake_overleaf.emit_to_all("otUpdateApplied", future_update)

    out_of_sync = await next_event(connection, DocOutOfSync)
    assert out_of_sync.doc_id == doc_id


async def test_rejected_connect_raises(fake_overleaf, http):
    fake_overleaf.reject_connections_with = "not authorized"
    with pytest.raises(ConnectionRejected) as rejection:
        await ProjectConnection(http, fake_overleaf.project_id).connect()
    assert rejection.value.message == "not authorized"


async def test_fatal_rejection_while_reconnecting_ends_the_connection(fake_overleaf, connection):
    session = await connection.open_doc(fake_overleaf.doc_ids["main.tex"])
    states = []
    session.on_state_changed = states.append
    fake_overleaf.reject_connections_with = "project not found"
    await fake_overleaf.disconnect_all()

    await next_event(connection, ConnectionState, state="reconnecting")
    assert await next_event(connection, ConnectionState, state="disconnected") == ConnectionState("disconnected", "project not found")
    assert states[-1] == "out_of_sync"
    with pytest.raises(ConnectionError):
        await connection.open_doc(fake_overleaf.doc_ids["sections/intro.tex"])


async def test_non_fatal_rejection_keeps_reconnecting(fake_overleaf, connection):
    fake_overleaf.reject_connections_with = "retry"  # real-time is shutting down (Router.js L232-L236)
    await fake_overleaf.disconnect_all()
    await next_event(connection, ConnectionState, state="reconnecting")
    await asyncio.sleep(0.2)  # a few refused attempts
    fake_overleaf.reject_connections_with = None
    await next_event(connection, ConnectionState, state="connected")
    assert fake_overleaf.connected_public_ids() == [connection.info.public_id]


async def test_revoked_access_ends_the_connection(fake_overleaf, connection):
    await next_event(connection, ConnectionState, state="connected")
    # WebsocketLoadBalancer sends project:access:revoked, then disconnects the client.
    await fake_overleaf.emit_to_all("project:access:revoked")
    await fake_overleaf.disconnect_client(connection.info.public_id)
    state = await next_event(connection, ConnectionState)
    assert state == ConnectionState("disconnected", "your access to this project was removed")
    assert fake_overleaf.connected_public_ids() == []


# ── Closing ───────────────────────────────────────────────────────────────


async def test_close_flushes_every_document_even_if_ui_callbacks_fail(fake_overleaf, connection, monkeypatch):
    monkeypatch.setattr(realtime, "SINGLE_USER_FLUSH_DELAY_S", 30.0)  # edits stay unsent until close()
    main_session = await connection.open_doc(fake_overleaf.doc_ids["main.tex"])
    intro_session = await connection.open_doc(fake_overleaf.doc_ids["sections/intro.tex"])

    def unmounted_editor(*_args):
        raise LookupError("the editor widget is already unmounted")

    for session, marker in ((main_session, "MAIN-UNSENT "), (intro_session, "INTRO-UNSENT ")):
        session.local_change(TextChange((0, 0), (0, 0), marker))
        session.on_state_changed = unmounted_editor
        session.on_remote_changes = unmounted_editor

    await connection.close()

    assert fake_overleaf.doc_text(fake_overleaf.doc_ids["main.tex"]).startswith("MAIN-UNSENT ")
    assert fake_overleaf.doc_text(fake_overleaf.doc_ids["sections/intro.tex"]).startswith("INTRO-UNSENT ")
    assert main_session.sync.state == intro_session.sync.state == "saved"


async def test_close_while_reconnecting_keeps_unsent_edits_identifiable(fake_overleaf, connection):
    doc_id = fake_overleaf.doc_ids["main.tex"]
    session = await connection.open_doc(doc_id)
    fake_overleaf.reject_connections_with = "retry"
    await fake_overleaf.disconnect_all()
    await next_event(connection, ConnectionState, state="reconnecting")
    session.local_change(TextChange((0, 0), (0, 0), "OFFLINE "))

    await asyncio.wait_for(connection.close(), WAIT_S)

    # Nothing could be sent: the UI sees the unsaved state and backs up sync.text.
    assert session.sync.state == "pending"
    assert session.sync.text.startswith("OFFLINE ")
    assert "OFFLINE" not in fake_overleaf.doc_text(doc_id)


async def test_connection_lost_during_close_ends_it_without_waiting_for_a_reconnect(fake_overleaf, connection, monkeypatch):
    monkeypatch.setattr(realtime, "SINGLE_USER_FLUSH_DELAY_S", 30.0)
    main_id = fake_overleaf.doc_ids["main.tex"]
    main_session = await connection.open_doc(main_id)
    intro_session = await connection.open_doc(fake_overleaf.doc_ids["sections/intro.tex"])
    main_session.local_change(TextChange((0, 0), (0, 0), "MAIN "))
    intro_session.local_change(TextChange((0, 0), (0, 0), "INTRO "))
    start_version = fake_overleaf.doc_version(main_id)

    # main.tex's update reaches the server but its ack never comes back before the drop.
    fake_overleaf.hold_acks = True
    close_task = asyncio.create_task(connection.close())
    await wait_until(lambda: fake_overleaf.doc_version(main_id) == start_version + 1)
    await fake_overleaf.disconnect_all()

    await asyncio.wait_for(close_task, WAIT_S)
    # Neither doc was confirmed by the server, so both stay identifiable for a backup.
    assert main_session.sync.state == "inflight"
    assert intro_session.sync.state == "pending"
    assert intro_session.sync.text.startswith("INTRO ")


# ── Presence, tree, settings, review ──────────────────────────────────────


async def test_cursor_positions_and_presence(fake_overleaf, connection, other_connection):
    doc_id = fake_overleaf.doc_ids["main.tex"]
    await connection.open_doc(doc_id)
    await other_connection.open_doc(doc_id)
    my_public_id = connection.info.public_id

    await connection.send_cursor(doc_id, (NON_BMP_ROW, AFTER_NON_BMP_COLUMN))
    cursor = await next_event(other_connection, CursorEvent)
    assert cursor.collaborator == Collaborator(
        public_id=my_public_id,
        user_id=fake_overleaf.user_id,
        name="Chaemin Lim",
        email="chaemin@example.com",
        doc_id=doc_id,
        row=NON_BMP_ROW,
        column=AFTER_NON_BMP_UNIT_COLUMN,
    )
    assert [user.public_id for user in await other_connection.connected_users()] == [my_public_id]
    their_view = await connection.connected_users()
    assert [user.name for user in their_view] == ["Jiwoo Park"]
    await asyncio.sleep(0.1)  # our own clientUpdated echo has arrived by now
    assert not [event for event in queued_events(connection) if isinstance(event, CursorEvent)]

    other_public_id = other_connection.info.public_id
    await other_connection.close()
    assert await next_event(connection, CollaboratorLeft) == CollaboratorLeft(other_public_id)


async def test_cursor_captured_before_a_remote_edit_is_clamped(fake_overleaf, connection, other_connection):
    doc_id = fake_overleaf.doc_ids["main.tex"]
    session = await connection.open_doc(doc_id)
    await other_connection.open_doc(doc_id)
    stale_location = (1, 18)  # end of "\usepackage{kotex}", captured by the UI earlier
    # A collaborator shortens that line to "{kotex}" before our cursor update goes out.
    line_start = to_units(fake_overleaf.doc_text(doc_id)).index("\\usepackage")
    await fake_overleaf.inject_edit(doc_id, [{"p": line_start, "d": "\\usepackage"}])
    await wait_until(lambda: session.sync.text == fake_overleaf.doc_text(doc_id))

    await connection.send_cursor(fake_overleaf.doc_ids["sections/intro.tex"], (0, 0))  # not open: skipped
    await connection.send_cursor(doc_id, stale_location)
    await connection.send_cursor(doc_id, (99, 5))  # rows past the end go to the last row

    clamped = await next_event(other_connection, CursorEvent)
    assert (clamped.collaborator.doc_id, clamped.collaborator.row, clamped.collaborator.column) == (doc_id, 1, 7)
    last_row = session.sync.text.count("\n")
    past_the_end = await next_event(other_connection, CursorEvent)
    assert (past_the_end.collaborator.row, past_the_end.collaborator.column) == (last_row, 5)


async def test_file_operations_arrive_as_tree_events(fake_overleaf, http, connection):
    project_id = fake_overleaf.project_id
    created = await http.create_doc(project_id, fake_overleaf.folder_ids["sections"], "notes.tex")
    assert (await next_event(connection, TreeEvent)).name == "reciveNewDoc"
    assert connection.tree.path_of(created["_id"]) == "sections/notes.tex"

    await http.rename_entity(project_id, "doc", created["_id"], "ideas.tex")
    assert (await next_event(connection, TreeEvent)).name == "reciveEntityRename"
    await http.move_entity(project_id, "doc", created["_id"], fake_overleaf.folder_ids[""])
    assert (await next_event(connection, TreeEvent)).name == "reciveEntityMove"
    assert connection.tree.path_of(created["_id"]) == "ideas.tex"

    await http.delete_entity(project_id, "doc", created["_id"])
    assert (await next_event(connection, TreeEvent)).name == "removeEntity"
    assert created["_id"] not in connection.tree


async def test_track_changes_follow_the_project_setting(fake_overleaf, connection, other_connection):
    doc_id = fake_overleaf.doc_ids["main.tex"]
    user_id = fake_overleaf.user_id
    session = await connection.open_doc(doc_id)
    assert session.sync.track_changes is False

    # Switched on while an edit is pending: like the web, the switch waits until the doc is saved.
    session.local_change(TextChange((0, 0), (0, 0), "untracked "))
    await fake_overleaf.emit_to_all("toggle-track-changes", {user_id: True})
    assert await next_event(connection, ProjectSettingEvent) == ProjectSettingEvent("toggle-track-changes", {user_id: True})
    assert connection.info.project["trackChangesState"] == {user_id: True}
    assert session.sync.track_changes is False
    await session.flush()
    assert session.sync.track_changes is True

    session.local_change(TextChange((0, 0), (0, 0), "tracked "))
    await session.flush()
    # A fresh join by the collaborator sees the tracked insert stored on the server.
    their_session = await other_connection.open_doc(doc_id)
    tracked = [(change.kind, change.text, change.user_id) for change in their_session.sync.tracked_changes]
    assert ("insert", "tracked ", user_id) in tracked
    assert not any(text == "untracked " for _kind, text, _user in tracked)

    # The legacy boolean form switches tracking for everyone.
    await fake_overleaf.emit_to_all("toggle-track-changes", False)
    await next_event(connection, ProjectSettingEvent)
    assert session.sync.track_changes is False
    await fake_overleaf.emit_to_all("toggle-track-changes", True)
    await next_event(connection, ProjectSettingEvent)
    assert session.sync.track_changes is True


async def test_review_events_remove_ranges_from_open_docs(fake_overleaf, connection):
    doc_id = fake_overleaf.doc_ids["main.tex"]
    session = await connection.open_doc(doc_id)
    redraws = []
    session.on_remote_changes = redraws.append
    change_id = session.sync.tracked_changes[0].id

    await fake_overleaf.emit_to_all("accept-changes", doc_id, [change_id])
    assert await next_event(connection, ReviewEvent) == ReviewEvent("accept-changes", [doc_id, [change_id]])
    assert session.sync.tracked_changes == []

    await fake_overleaf.emit_to_all("delete-thread", fake_overleaf.thread_id)
    assert await next_event(connection, ReviewEvent) == ReviewEvent("delete-thread", [fake_overleaf.thread_id])
    assert session.sync.comments == []
    assert redraws == [[], []]

    await fake_overleaf.emit_to_all("resolve-thread", fake_overleaf.thread_id, {"id": fake_overleaf.other_user_id})
    resolved = await next_event(connection, ReviewEvent)
    assert resolved.name == "resolve-thread"


async def test_project_settings_update_the_project_info(fake_overleaf, connection):
    await fake_overleaf.emit_to_all("compilerUpdated", "xelatex")
    assert await next_event(connection, ProjectSettingEvent) == ProjectSettingEvent("compilerUpdated", "xelatex")
    assert connection.info.project["compiler"] == "xelatex"
    await fake_overleaf.emit_to_all("project:publicAccessLevel:changed", {"newAccessLevel": "tokenBased"})
    await next_event(connection, ProjectSettingEvent)
    assert connection.info.project["publicAccesLevel"] == "tokenBased"


@pytest.mark.parametrize(
    ("track_changes_state", "permissions_level", "expected"),
    [
        (False, "owner", False),
        (True, "readAndWrite", True),  # legacy boolean: on for everyone
        ({"me": True}, "owner", True),
        ({"me": False, "someone": True}, "owner", False),
        ({}, "review", True),  # reviewers can only make tracked edits
        (None, "review", True),
    ],
)
def test_track_changes_rule(track_changes_state, permissions_level, expected):
    project = {} if track_changes_state is None else {"trackChangesState": track_changes_state}
    assert realtime.track_changes_enabled(project, permissions_level, "me") is expected
