"""Tests for overleaf_tui.doc_sync.DocSync.

Covers the web client's ack/version rules, remote transforms, out-of-order delivery, reconnect with catch-up
and dupIfSource, own undo/redo, display <-> UTF-16 conversion, ranges, a seeded convergence fuzz against a
reference server, and the 5,000-line performance target.
Run: .venv/bin/python -m pytest tests/test_doc_sync.py -q
"""

import json
import random
import re
import statistics
import time

import pytest

from overleaf_tui import ot
from overleaf_tui.doc_sync import DocSync, TextChange
from overleaf_tui.text_encoding import decode_joindoc_line, from_units, replace_astral, to_units

DOC_ID = "doc1"
USER_ID = "user1"
START_VERSION = 10
HEX_SEED_LENGTH = 18
SURROGATE_UNIT = re.compile("[\ud800-\udfff]")

FUZZ_SEEDS = [1, 2, 3]
FUZZ_STEPS = 2500
# Non-BMP characters present at load (as in uploaded docs) let undo re-insert surrogates, which the server
# rewrites to U+FFFD.
FUZZ_INITIAL_LINES = ["\\section{Intro} 😀", "안녕하세요 𝔸 world 𝔹", "", "last 😀 line 𝕏"]
FUZZ_INSERTS = ["", "a", "xyz", "한글", "\n", "줄\n바꿈", replace_astral("🎉"), "é"]
QUIESCENCE_ROUNDS = 1000

PERFORMANCE_LINES = 5000
PERFORMANCE_SAMPLES = 300
LOCAL_CHANGE_TARGET_MS = 1.0
ON_REMOTE_TARGET_MS = 2.0


class FakeClock:
    """A settable clock in seconds, standing in for time.monotonic."""

    def __init__(self) -> None:
        self.now_s = 1000.0

    def __call__(self) -> float:
        return self.now_s


def location_index(text: str, location: tuple[int, int]) -> int:
    """Return the index of a display (row, column) location in `text`; fail if it is outside."""
    row, column = location
    lines = text.split("\n")
    assert 0 <= row < len(lines) and 0 <= column <= len(lines[row]), (location, text)
    return sum(len(line) + 1 for line in lines[:row]) + column


def index_location(text: str, index: int) -> tuple[int, int]:
    """Return the display (row, column) location of an index in `text`."""
    before = text[:index]
    return before.count("\n"), index - (before.rfind("\n") + 1)


def apply_text_change(text: str, change: TextChange) -> str:
    """Apply a TextChange the way the editor does."""
    start = location_index(text, change.start)
    end = location_index(text, change.end)
    return text[:start] + change.text + text[end:]


def make_sync(lines: list[str], version: int = START_VERSION, ranges: dict | None = None) -> DocSync:
    sync = DocSync(DOC_ID, lines, version, ranges or {}, USER_ID)
    sync.clock = FakeClock()
    return sync


def remote_update(version: int, op: list[dict], source: str = "P.other", **meta) -> dict:
    """Return an otUpdateApplied payload from a collaborator, after a JSON round trip like the real one."""
    update = {"doc": DOC_ID, "op": op, "v": version, "meta": {"source": source, "user_id": "user2", **meta}}
    return json.loads(json.dumps(update))


def parse_like_javascript(payload: dict) -> dict:
    """Return a sent payload as the JS server sees it: JSON round trip, op texts kept as UTF-16 units.

    Python's json.loads joins a surrogate-pair escape into one character; JSON.parse keeps two units.
    """
    parsed = json.loads(json.dumps(payload))
    for component in parsed["op"]:
        for key in ("i", "d", "c"):
            if key in component:
                component[key] = to_units(component[key])
    return parsed


def sanitize_like_document_updater(op: list[dict]) -> list[dict]:
    """Return `op` with every surrogate code unit of its inserts replaced by U+FFFD, as the server stores it
    (UpdateManager.js _sanitizeUpdate, L344-L360)."""
    sanitized = []
    for component in op:
        if "i" in component:
            component = {**component, "i": SURROGATE_UNIT.sub("\ufffd", component["i"])}
        sanitized.append(component)
    return sanitized


# ── Inflight / pending / ack ──────────────────────────────────────────────


def test_one_inflight_op_and_lastV():
    sync = make_sync(["hello"])
    sync.local_change(TextChange((0, 5), (0, 5), " world"))
    assert sync.state == "pending"
    assert sync.take_update() == {"doc": DOC_ID, "op": [{"p": 5, "i": " world"}], "v": START_VERSION}
    assert sync.state == "inflight"

    sync.local_change(TextChange((0, 0), (0, 0), ">"))
    assert sync.take_update() is None  # one inflight op per doc
    assert sync.on_ack(START_VERSION) == []
    assert sync.version == START_VERSION + 1
    assert sync.state == "pending"

    second = sync.take_update()
    expected = {"doc": DOC_ID, "op": [{"p": 0, "i": ">"}], "v": START_VERSION + 1, "lastV": START_VERSION}
    assert second == expected
    sync.on_ack(START_VERSION + 1)
    assert sync.state == "saved"
    assert sync.text == ">hello world"


def test_outdated_ack_is_ignored_and_bad_version_raises():
    sync = make_sync(["hello"])
    sync.local_change(TextChange((0, 0), (0, 0), "a"))
    sync.take_update()
    sync.on_ack(START_VERSION)
    sync.on_ack(START_VERSION)  # repeated ack after a resend
    assert sync.version == START_VERSION + 1

    # At version 0 nothing is buffered (share-js-doc.ts isAheadOfExpectedVersion), so the mismatch surfaces.
    fresh = make_sync(["hello"], version=0)
    with pytest.raises(ot.OtError, match="Invalid version from server"):
        fresh.on_ack(3)
    with pytest.raises(ot.OtError, match="Expected version 0 but got 2"):
        fresh.on_remote(remote_update(2, [{"p": 0, "i": "x"}]))


def test_remote_op_is_transformed_past_inflight_and_pending():
    sync = make_sync(["abc"])
    sync.local_change(TextChange((0, 1), (0, 1), "X"))
    sync.take_update()
    sync.local_change(TextChange((0, 4), (0, 4), "Y"))
    assert sync.text == "aXbcY"

    # The server applied "Z" at the end of "abc" before our ops.
    changes = sync.on_remote(remote_update(START_VERSION, [{"p": 3, "i": "Z"}]))
    assert changes == [TextChange((0, 5), (0, 5), "Z")]
    assert sync.text == "aXbcYZ"

    # The server transforms our inflight op past "Z" and applies it; then our pending op goes out.
    sync.on_ack(START_VERSION + 1)
    assert sync.take_update()["op"] == [{"p": 4, "i": "Y"}]
    server_text = ot.apply(ot.apply("abc", [{"p": 3, "i": "Z"}]), [{"p": 1, "i": "X"}])
    assert ot.apply(server_text, [{"p": 4, "i": "Y"}]) == sync.text


def test_pending_op_cancelled_by_remote_delete_is_dropped():
    sync = make_sync(["abcdef"])
    sync.local_change(TextChange((0, 2), (0, 4), ""))
    changes = sync.on_remote(remote_update(START_VERSION, [{"p": 1, "d": "bcde"}]))
    assert changes == [TextChange((0, 1), (0, 3), "")]
    assert sync.text == "af"
    assert sync.state == "saved"
    assert sync.take_update() is None


# ── Out-of-order delivery ─────────────────────────────────────────────────


def test_future_versions_wait_until_the_gap_fills():
    sync = make_sync(["abc"])
    sync.clock.now_s = 1234.0
    assert sync.on_remote(remote_update(START_VERSION + 1, [{"p": 0, "i": "2"}])) == []
    assert sync.gap_started_at == 1234.0
    assert sync.text == "abc"

    changes = sync.on_remote(remote_update(START_VERSION, [{"p": 0, "i": "1"}]))
    assert changes == [TextChange((0, 0), (0, 0), "1"), TextChange((0, 0), (0, 0), "2")]
    assert sync.text == "21abc"
    assert sync.gap_started_at is None
    assert sync.version == START_VERSION + 2


def test_ack_ahead_of_a_remote_op_is_buffered():
    sync = make_sync(["abc"])
    sync.local_change(TextChange((0, 3), (0, 3), "!"))
    sync.take_update()
    # Our op was applied at v+1 after a collaborator's op at v, but the ack arrives first.
    assert sync.on_ack(START_VERSION + 1) == []
    assert sync.state == "inflight"
    changes = sync.on_remote(remote_update(START_VERSION, [{"p": 0, "i": ">"}]))
    assert changes == [TextChange((0, 0), (0, 0), ">")]
    assert sync.state == "saved"
    assert sync.version == START_VERSION + 2


# ── Reconnect ─────────────────────────────────────────────────────────────


def test_catch_up_acknowledges_inflight_op_by_source():
    sync = make_sync(["abc"])
    sync.local_change(TextChange((0, 3), (0, 3), "!"))
    sent = sync.take_update()
    sync.mark_disconnected("P.old")
    sync.local_change(TextChange((0, 0), (0, 0), "#"))
    assert sync.take_update() is None  # nothing goes out before the rejoin

    caught_up = [
        remote_update(START_VERSION, [{"p": 0, "i": ">"}]),
        remote_update(START_VERSION + 1, ot.transform(sent["op"], [{"p": 0, "i": ">"}], "left"), source="P.old"),
    ]
    changes = sync.catch_up(caught_up)
    assert changes == [TextChange((0, 1), (0, 1), ">")]
    assert sync.text == "#>abc!"
    assert sync.version == START_VERSION + 2
    assert sync.retry_payload("P.new") is None
    expected = {"doc": DOC_ID, "op": [{"p": 0, "i": "#"}], "v": START_VERSION + 2, "lastV": START_VERSION}
    assert sync.take_update() == expected


def test_unacknowledged_op_is_resent_unchanged_with_dup_if_source():
    sync = make_sync(["abc"])
    sync.local_change(TextChange((0, 0), (0, 0), "X"))
    sync.take_update()
    sync.on_remote(remote_update(START_VERSION, [{"p": 0, "i": "Z"}]))
    sync.mark_disconnected("P.old")
    sync.catch_up([remote_update(START_VERSION, [{"p": 0, "i": "Z"}])])  # already applied live: skipped
    assert sync.text == "XZabc"
    assert sync.retry_payload("P.new") == {
        "doc": DOC_ID,
        "op": [{"p": 0, "i": "X"}],
        "v": START_VERSION,
        "dupIfSource": ["P.new", "P.old"],
    }


def test_catch_up_replaces_ranges_and_reapplies_own_ops():
    sync = make_sync(["hello world"])
    sync.local_change(TextChange((0, 0), (0, 0), "> "))
    sync.mark_disconnected("P.old")
    server_ranges = {"comments": [{"id": "t9", "op": {"p": 6, "c": "world", "t": "t9"}}]}
    sync.catch_up([], ranges=server_ranges)
    assert [(comment.thread_id, comment.start, comment.text) for comment in sync.comments] == [
        ("t9", (0, 8), "world")
    ]


# ── Undo / redo ───────────────────────────────────────────────────────────


def test_undo_reverts_own_edit_and_keeps_collaborator_text():
    sync = make_sync(["hello world"])
    editor = sync.text
    change = TextChange((0, 6), (0, 6), "big ")
    editor = apply_text_change(editor, change)
    sync.local_change(change)
    sync.take_update()
    sync.on_ack(START_VERSION)

    # Collaborators append, prepend, and type inside our insertion.
    for version, op in [
        (START_VERSION + 1, [{"p": 15, "i": "!!"}]),
        (START_VERSION + 2, [{"p": 0, "i": ">>"}]),
        (START_VERSION + 3, [{"p": 9, "i": "X"}]),
    ]:
        for remote_change in sync.on_remote(remote_update(version, op)):
            editor = apply_text_change(editor, remote_change)
    assert sync.text == editor == ">>hello bXig world!!"

    for undo_change in sync.undo():
        editor = apply_text_change(editor, undo_change)
    assert sync.text == editor == ">>hello Xworld!!"
    assert all(component.get("u") is True for component in sync.take_update()["op"])

    for redo_change in sync.redo():
        editor = apply_text_change(editor, redo_change)
    assert sync.text == editor == ">>hello bXig world!!"


def test_edits_less_than_500_ms_apart_undo_together():
    sync = make_sync([""])
    for at_s, column, letter in [(0.0, 0, "a"), (0.2, 1, "b"), (0.9, 2, "c")]:
        sync.clock.now_s = 1000.0 + at_s
        sync.local_change(TextChange((0, column), (0, column), letter))
    sync.undo()
    assert sync.text == "ab"
    sync.undo()
    assert sync.text == ""
    assert sync.undo() == []
    sync.redo()
    assert sync.text == "ab"
    sync.local_change(TextChange((0, 2), (0, 2), "!"))  # a new edit clears the redo history
    assert sync.redo() == []
    assert sync.text == "ab!"


def test_undo_of_text_removed_by_collaborator_is_dropped():
    sync = make_sync(["abc"])
    sync.local_change(TextChange((0, 3), (0, 3), "XYZ"))
    sync.take_update()
    sync.on_ack(START_VERSION)
    sync.on_remote(remote_update(START_VERSION + 1, [{"p": 2, "d": "cXYZ"}]))
    assert sync.undo() == []
    assert sync.text == "ab"


# ── Display / unit conversion ─────────────────────────────────────────────


def test_text_encoding_conversions():
    """joinDoc unpacking, display <-> unit strings, and the U+FFFD rules DocSync builds on."""
    for display in ["café", "안녕하세요", "x 😀 y", ""]:
        packed = display.encode("utf-8").decode("latin-1")  # the server's unescape(encodeURIComponent())
        assert decode_joindoc_line(packed) == display
        assert from_units(to_units(display)) == display
    assert to_units("a😀b") == "a\ud83d\ude00b"
    assert to_units("a\ud83d\ude00b") == "a\ud83d\ude00b"  # idempotent
    assert json.dumps(to_units("😀")) == '"\\ud83d\\ude00"'  # what JS JSON.stringify sends
    assert from_units("a\ud83db\ude00") == "a\ufffdb\ufffd"  # lone surrogates show as U+FFFD
    assert replace_astral("a😀b\ud83d") == "a\ufffdb\ufffd"


def test_non_bmp_characters_count_two_units_on_the_server():
    sync = make_sync(["😀 안녕 world", "x"])
    sync.local_change(TextChange((0, 0), (0, 1), ""))
    assert sync.take_update()["op"] == [{"p": 0, "d": "\ud83d\ude00"}]
    sync.on_ack(START_VERSION)

    sync = make_sync(["😀 안녕 world", "x"])
    assert sync.to_server_position((0, 2)) == (0, 3)
    assert sync.from_server_position(0, 3) == (0, 2)
    assert sync.from_server_position(7, 99) == (1, 1)  # stale collaborator cursor is clamped
    changes = sync.on_remote(remote_update(START_VERSION, [{"p": 3, "d": "안녕 "}, {"p": 0, "i": "🎉"}]))
    assert changes == [TextChange((0, 2), (0, 5), ""), TextChange((0, 0), (0, 0), "🎉")]
    assert sync.text == "🎉😀 world\nx"


def test_local_text_with_non_bmp_characters_is_rejected():
    sync = make_sync(["abc"])
    with pytest.raises(ValueError):
        sync.local_change(TextChange((0, 0), (0, 0), "🎉"))
    with pytest.raises(ValueError):
        sync.local_change(TextChange((0, 9), (0, 9), "x"))


def test_carriage_returns_are_deleted_at_load_like_the_web():
    sync = make_sync(["a\rb", "c"])
    assert sync.text == "ab\nc"
    assert sync.take_update()["op"] == [{"p": 1, "d": "\r"}]


# ── Ranges ────────────────────────────────────────────────────────────────


def test_ranges_are_reported_in_display_coordinates():
    ranges = {
        "comments": [{"id": "t1", "op": {"p": 6, "c": "world", "t": "t1"}}],
        "changes": [
            {"id": "c1", "op": {"p": 0, "i": "😀"}, "metadata": {"user_id": "user2", "ts": "2026-01-01T00:00:00.000Z"}},
            {"id": "c2", "op": {"p": 11, "d": "gone"}, "metadata": {"user_id": "user2", "ts": "2026-01-01T00:00:00.000Z"}},
        ],
    }
    sync = make_sync(["😀 안녕 world"], ranges=ranges)
    [comment] = sync.comments
    assert (comment.id, comment.thread_id, comment.start, comment.end, comment.text) == (
        "t1", "t1", (0, 5), (0, 10), "world",
    )
    insert, delete = sync.tracked_changes
    assert (insert.kind, insert.start, insert.end, insert.text, insert.user_id) == (
        "insert", (0, 0), (0, 1), "😀", "user2",
    )
    assert (delete.kind, delete.start, delete.end, delete.text) == ("delete", (0, 10), (0, 10), "gone")

    sync.remove_tracked_changes(["c1"])
    sync.remove_comment("t1")
    assert [change.id for change in sync.tracked_changes] == ["c2"]
    assert sync.comments == []


def test_tracked_local_insert_uses_the_seed_sent_as_meta_tc():
    sync = make_sync(["abc"])
    sync.track_changes = True
    sync.local_change(TextChange((0, 3), (0, 3), "def"))
    payload = sync.take_update()
    seed = payload["meta"]["tc"]
    assert len(seed) == HEX_SEED_LENGTH and int(seed, 16) >= 0
    [change] = sync.tracked_changes
    assert (change.id, change.kind, change.text, change.user_id) == (seed + "000001", "insert", "def", USER_ID)


def test_remote_tracked_insert_mints_ids_from_its_seed():
    sync = make_sync(["abc"])
    seed = "abcdef0123456789ab"
    sync.on_remote(remote_update(START_VERSION, [{"p": 1, "i": "X"}], tc=seed))
    [change] = sync.tracked_changes
    assert (change.id, change.start, change.user_id) == (seed + "000001", (0, 1), "user2")


def test_remote_comment_op_adds_a_comment_without_editing_text():
    sync = make_sync(["안녕 world"])
    sync.local_change(TextChange((0, 0), (0, 0), ">> "))
    sync.take_update()
    # A collaborator comments on "world" (unit 3) concurrently with our inflight insert.
    changes = sync.on_remote(remote_update(START_VERSION, [{"p": 3, "c": "world", "t": "thread7"}]))
    assert changes == []
    assert sync.text == ">> 안녕 world"
    [comment] = sync.comments
    assert (comment.thread_id, comment.start, comment.end, comment.text) == ("thread7", (0, 6), (0, 11), "world")


def test_remote_op_that_does_not_match_the_text_raises():
    sync = make_sync(["abc"])
    with pytest.raises(ot.OtError, match="Delete component 'xy' does not match deleted text 'bc'"):
        sync.on_remote(remote_update(START_VERSION, [{"p": 1, "d": "xy"}]))
    with pytest.raises(ot.OtError, match="Comment component 'zz' does not match"):
        make_sync(["abc"]).on_remote(remote_update(START_VERSION, [{"p": 0, "c": "zz", "t": "t"}]))


# ── Convergence fuzz ──────────────────────────────────────────────────────


class ReferenceServer:
    """The document updater's ShareJS model plus real-time's broadcast, reduced to what DocSync relies on.

    Ops queue up in arrival order. Each has every surrogate code unit of its inserts replaced by U+FFFD
    (UpdateManager.js _sanitizeUpdate, L344-L360), is transformed against every op applied since its
    version with side "left", and a resend whose dupIfSource names an applied op's source is only
    acknowledged (sharejs/server/model.js L172-L190). The sender's connection gets {v, doc}, every other
    connected client the full update (DocumentUpdaterController.js L72-L103). joinDoc answers at once with
    the ops since the requested version, without waiting for queued ops, like real-time.
    """

    def __init__(self, units: str, version: int):
        self.text = units
        self.base_version = version
        self.history: list[dict] = []
        self.queue: list[tuple[str, str, dict]] = []  # (connection id, user id, payload)
        self.duplicates = 0

    @property
    def version(self) -> int:
        return self.base_version + len(self.history)

    def process_next(self, clients: list["FuzzClient"]) -> None:
        """Apply the oldest queued op and deliver the acknowledgement and broadcast."""
        connection_id, user_id, payload = self.queue.pop(0)
        op = sanitize_like_document_updater(payload["op"])
        version = payload["v"]
        assert version <= self.version
        for record in self.history[version - self.base_version:]:
            if record["meta"]["source"] in payload.get("dupIfSource", []):
                self.duplicates += 1
                ack = {"v": record["v"], "doc": DOC_ID}
                for client in clients:
                    if client.connection_id == connection_id:
                        client.inbox.append(("update", ack))
                return
            op = ot.transform(op, record["op"], "left")
            version += 1
        self.text = ot.apply(self.text, op)
        meta = {"source": connection_id, "user_id": user_id, **payload.get("meta", {})}
        record = {"doc": DOC_ID, "op": op, "v": self.version, "meta": meta}
        self.history.append(record)
        for client in clients:
            if client.connection_id is None:
                continue
            if client.connection_id == connection_id:
                client.inbox.append(("update", {"v": record["v"], "doc": DOC_ID}))
            else:
                client.inbox.append(("update", json.loads(json.dumps(record))))

    def join_doc(self, from_version: int) -> list[dict]:
        """Return the ops since `from_version` as the joinDoc reply carries them."""
        return json.loads(json.dumps(self.history[from_version - self.base_version:]))


class FuzzClient:
    """One editor + DocSync + socket, driven by random actions."""

    def __init__(self, name: str, server: ReferenceServer, clock: FakeClock, rng: random.Random):
        self.name = name
        self.user_id = f"user-{name}"
        self.server = server
        self.rng = rng
        self.connections = 1
        self.connection_id: str | None = f"P.{name}.1"
        self.sync = DocSync(DOC_ID, FUZZ_INITIAL_LINES, server.version, fuzz_ranges(), self.user_id)
        self.sync.clock = clock
        self.editor = self.sync.text
        self.outbox: list[tuple[str, str, object]] = []  # socket messages not yet at the server
        self.inbox: list[tuple[str, object]] = []  # server messages not yet at the client
        self.resends = 0

    def apply_changes(self, changes: list[TextChange]) -> None:
        for change in changes:
            self.editor = apply_text_change(self.editor, change)
        assert self.editor == self.sync.text

    def edit(self) -> None:
        """Make a random insert/delete/replace in the editor and report it."""
        start = self.rng.randint(0, len(self.editor))
        end = min(len(self.editor), start + self.rng.choice([0, 0, 1, 2, 5]))
        inserted = self.rng.choice(FUZZ_INSERTS)
        if start == end and not inserted:
            return
        change = TextChange(index_location(self.editor, start), index_location(self.editor, end), inserted)
        self.editor = apply_text_change(self.editor, change)
        self.sync.local_change(change)
        assert self.editor == self.sync.text

    def flush(self) -> bool:
        """Send the pending op if DocSync lets it go; return whether something was sent."""
        payload = self.sync.take_update()
        if payload is None:
            return False
        self.outbox.append(("applyOtUpdate", self.connection_id, payload))
        return True

    def deliver_outgoing(self) -> None:
        """The socket hands the oldest message to the server (real-time)."""
        kind, connection_id, payload = self.outbox.pop(0)
        if kind == "applyOtUpdate":
            self.server.queue.append((connection_id, self.user_id, parse_like_javascript(payload)))
        elif connection_id == self.connection_id:
            self.inbox.append(("catch_up", self.server.join_doc(payload)))

    def deliver_incoming(self) -> None:
        """Take the next server message; adjacent updates sometimes swap, like Redis cluster delays."""
        index = 0
        if len(self.inbox) > 1 and self.inbox[0][0] == self.inbox[1][0] == "update" and self.rng.random() < 0.3:
            index = 1
        kind, message = self.inbox.pop(index)
        if kind == "catch_up":
            self.apply_changes(self.sync.catch_up(message))
            resend = self.sync.retry_payload(self.connection_id)
            if resend is not None:
                self.resends += 1
                self.outbox.append(("applyOtUpdate", self.connection_id, resend))
        elif "op" in message:
            self.apply_changes(self.sync.on_remote(message))
        else:
            self.apply_changes(self.sync.on_ack(message["v"]))

    def disconnect(self) -> None:
        """Lose the socket: unsent and undelivered messages vanish; ops already queued at the server stay."""
        self.sync.mark_disconnected(self.connection_id)
        self.connection_id = None
        self.outbox.clear()
        self.inbox.clear()

    def reconnect(self) -> None:
        """Open a new socket and rejoin the doc from our version."""
        self.connections += 1
        self.connection_id = f"P.{self.name}.{self.connections}"
        self.outbox.append(("joinDoc", self.connection_id, self.sync.version))


def fuzz_ranges() -> dict:
    """Return joinDoc ranges for the fuzz document: one comment and one tracked insert."""
    tracked_insert = {"p": 19, "i": "안녕"}  # start of line 1; the emoji on line 0 counts two units
    return {
        "comments": [{"id": "thread1", "op": {"p": 0, "c": "\\section", "t": "thread1"}}],
        "changes": [{"id": "change1", "op": tracked_insert, "metadata": {"user_id": "user-a", "ts": "2026-01-01T00:00:00.000Z"}}],
    }


def run_random_step(rng: random.Random, server: ReferenceServer, clients: list[FuzzClient]) -> None:
    """Perform one random action somewhere in the system.

    The document updater drains its queue in bursts, so an op can sit there across a reconnect: the
    rejoin then misses it and the client resends it with dupIfSource.
    """
    client = rng.choice(clients)
    if client.connection_id is None and rng.random() < 0.3:
        client.reconnect()
        return
    roll = rng.random()
    if roll < 0.28:
        client.edit()
    elif roll < 0.32:
        client.apply_changes(client.sync.undo())
    elif roll < 0.34:
        client.apply_changes(client.sync.redo())
    elif roll < 0.46:
        if client.connection_id is not None:
            client.flush()
    elif roll < 0.62:
        if client.outbox:
            client.deliver_outgoing()
    elif roll < 0.68:
        while server.queue:
            server.process_next(clients)
    elif roll < 0.99:
        if client.inbox:
            client.deliver_incoming()
    elif client.connection_id is not None:
        client.disconnect()


def run_until_quiet(server: ReferenceServer, clients: list[FuzzClient]) -> None:
    """Reconnect everyone and deliver everything until no message moves and every doc is saved."""
    for client in clients:
        if client.connection_id is None:
            client.reconnect()
    for _ in range(QUIESCENCE_ROUNDS):
        moved = False
        for client in clients:
            while client.outbox:
                client.deliver_outgoing()
                moved = True
        while server.queue:
            server.process_next(clients)
            moved = True
        for client in clients:
            while client.inbox:
                client.deliver_incoming()
                moved = True
            if client.connection_id is not None and client.flush():
                moved = True
        if not moved:
            break
    assert not moved, "system did not quiesce"


def text_between(text: str, start: tuple[int, int], end: tuple[int, int]) -> str:
    """Return the display text between two locations."""
    return text[location_index(text, start):location_index(text, end)]


@pytest.mark.parametrize("seed", FUZZ_SEEDS)
def test_random_collaboration_converges(seed):
    """3 clients, random edits/undo/redo, random delivery order, disconnects; all end on the server text."""
    rng = random.Random(seed)
    clock = FakeClock()
    server = ReferenceServer(to_units("\n".join(FUZZ_INITIAL_LINES)), START_VERSION)
    clients = [FuzzClient(name, server, clock, rng) for name in "abc"]
    clients[1].sync.track_changes = True

    for _ in range(FUZZ_STEPS):
        clock.now_s += rng.choice([0.05, 0.2, 0.7])
        run_random_step(rng, server, clients)
    run_until_quiet(server, clients)

    server_text = from_units(server.text)
    for client in clients:
        assert client.sync.state == "saved"
        assert client.sync.text == server_text
        assert client.editor == server_text
        assert client.sync.gap_started_at is None
        # Ranges stay anchored on the text they cover.
        for comment in client.sync.comments:
            assert text_between(server_text, comment.start, comment.end) == comment.text
        for change in client.sync.tracked_changes:
            if change.kind == "insert":
                assert text_between(server_text, change.start, change.end) == change.text
    # The run must have exercised reconnects, resends with dupIfSource, and their deduplication.
    assert sum(client.connections for client in clients) > len(clients)
    assert sum(client.resends for client in clients) > 0
    assert server.duplicates > 0


def test_resend_after_reconnect_is_deduplicated_by_the_server():
    """Scripted: our op reaches the server queue, the socket drops, the rejoin answers before the op is
    applied, so we resend it with dupIfSource; the server applies the original once and only acks the copy."""
    rng = random.Random(0)
    clock = FakeClock()
    server = ReferenceServer(to_units("\n".join(FUZZ_INITIAL_LINES)), START_VERSION)
    alice, bob = (FuzzClient(name, server, clock, rng) for name in "ab")
    clients = [alice, bob]

    change = TextChange((3, 0), (3, 0), "edited ")
    alice.editor = apply_text_change(alice.editor, change)
    alice.sync.local_change(change)
    alice.flush()
    alice.deliver_outgoing()  # queued at the server, not applied yet
    alice.disconnect()
    alice.reconnect()
    alice.deliver_outgoing()  # joinDoc reply: no ops yet
    alice.deliver_incoming()  # catch_up -> resend with dupIfSource
    assert alice.resends == 1
    assert alice.outbox[0][2]["dupIfSource"] == ["P.a.2", "P.a.1"]
    alice.deliver_outgoing()
    run_until_quiet(server, clients)

    assert server.duplicates == 1
    assert len(server.history) == 1
    assert alice.sync.text == bob.sync.text == from_units(server.text)
    assert from_units(server.text).count("edited ") == 1


def test_undo_of_deleting_a_non_bmp_char_matches_the_server():
    """Undoing the deletion of an emoji loaded with the doc re-inserts U+FFFD U+FFFD, as the server stores it."""
    rng = random.Random(0)
    server = ReferenceServer(to_units("\n".join(FUZZ_INITIAL_LINES)), START_VERSION)
    alice, bob = (FuzzClient(name, server, FakeClock(), rng) for name in "ab")
    clients = [alice, bob]

    change = TextChange((0, 16), (0, 17), "")  # the 😀 ending "\section{Intro} 😀"
    alice.editor = apply_text_change(alice.editor, change)
    alice.sync.local_change(change)
    run_until_quiet(server, clients)

    alice.apply_changes(alice.sync.undo())
    assert alice.editor.split("\n")[0] == "\\section{Intro} \ufffd\ufffd"
    run_until_quiet(server, clients)
    assert alice.sync.text == bob.sync.text == from_units(server.text)

    # Redo deletes exactly what the server now holds.
    alice.apply_changes(alice.sync.redo())
    run_until_quiet(server, clients)
    assert alice.sync.text == bob.sync.text == from_units(server.text)
    assert alice.sync.text.split("\n")[0] == "\\section{Intro} "


# ── Performance ───────────────────────────────────────────────────────────


def test_performance_on_a_5000_line_document():
    """local_change < 1 ms and on_remote < 2 ms on a 5,000-line document.

    Asserted on the median of many calls, so other processes loading the machine do not make it flaky;
    p90 and max are printed (pytest -s) for the record.
    """
    lines = [
        f"Line {number}: \\textbf{{가나다}} some LaTeX text with words {number % 97}"
        for number in range(PERFORMANCE_LINES)
    ]
    # Comments anchored mid-document and on the last line check absolute offsets at the end.
    comments = []
    for row in (PERFORMANCE_LINES // 2, PERFORMANCE_LINES - 1):
        offset = sum(len(line) + 1 for line in lines[:row])
        comments.append({"id": f"t{row}", "op": {"p": offset, "c": lines[row][:9], "t": f"t{row}"}})
    sync = make_sync(lines, ranges={"comments": comments})
    rng = random.Random(7)

    local_ms = []
    for sample in range(PERFORMANCE_SAMPLES):
        sync.clock.now_s += 1.0  # every edit is its own undo step, so the history is full
        row = rng.randrange(PERFORMANCE_LINES)
        change = TextChange((row, 3), (row, 5), "xy") if sample % 2 else TextChange((row, 0), (row, 0), "x")
        started = time.perf_counter()
        sync.local_change(change)
        local_ms.append((time.perf_counter() - started) * 1000)
        if sample % 10 == 0 and sync.state == "pending":
            sync.on_ack(sync.take_update()["v"])

    # Keep an inflight and a pending op so every remote op is transformed against both.
    if sync.state == "pending":
        sync.on_ack(sync.take_update()["v"])
    sync.local_change(TextChange((0, 0), (0, 0), "a"))
    sync.take_update()
    sync.local_change(TextChange((1, 0), (1, 0), "b"))
    server_length = len(to_units(sync.text)) - 2

    remote_ms = []
    for _ in range(PERFORMANCE_SAMPLES):
        inserted = rng.choice(["z", "z\n"])
        update = remote_update(sync.version, [{"p": rng.randint(0, server_length), "i": inserted}])
        started = time.perf_counter()
        sync.on_remote(update)
        remote_ms.append((time.perf_counter() - started) * 1000)
        server_length += len(inserted)

    local_p90_ms = statistics.quantiles(local_ms, n=10)[-1]
    remote_p90_ms = statistics.quantiles(remote_ms, n=10)[-1]
    print(
        f"\nlocal_change ms: median {statistics.median(local_ms):.3f} p90 {local_p90_ms:.3f} max {max(local_ms):.3f}; "
        f"on_remote ms: median {statistics.median(remote_ms):.3f} p90 {remote_p90_ms:.3f} max {max(remote_ms):.3f}"
    )
    assert statistics.median(local_ms) < LOCAL_CHANGE_TARGET_MS
    assert statistics.median(remote_ms) < ON_REMOTE_TARGET_MS

    # The incremental line index still matches the text: every row ends where the text says, and the
    # comments (absolute offsets) still sit on their text.
    text = sync.text
    for row, line in enumerate(text.split("\n")):
        assert sync.from_server_position(row, len(line) + 1) == (row, len(line))
    for comment in sync.comments:
        assert text_between(text, comment.start, comment.end) == comment.text
