"""Overleaf real-time project connection: join, live document sync, presence and project events.

Input : an authenticated OverleafHttp (shared aiohttp session, base URL, our user id) and a project id.
Output: ProjectConnection (`info`, `tree`, and `events`, a queue of the UI event dataclasses below) and
        DocSession objects whose DocSync stays consistent with the server and with concurrent editors.
Run   : imported by the TUI; integration tests against tests/fake_overleaf.py in tests/test_realtime.py.

Behaviour follows the Overleaf web editor at overleaf/overleaf e039ad2 (paths under services/):
- auto-join, connectionRejected handling and reconnect timing:
  web/frontend/js/features/ide-react/connection/connection-manager.ts
- one inflight op per doc, flush delays, 5 s resend with dupIfSource, 5 s version-gap queue:
  web/frontend/js/vendor/libs/sharejs.js (Doc) and web/frontend/js/features/ide-react/editor/share-js-doc.ts
- joinDoc, rejoin with fromVersion, catch-up, otUpdateError:
  web/frontend/js/features/ide-react/editor/document-container.ts
- the strict argument schemas the server enforces (an unknown key gets us disconnected):
  real-time/app/js/Router.js L22-L87
"""

import asyncio
import random
import time
from dataclasses import dataclass
from typing import Callable

import aiohttp

from overleaf_tui.doc_sync import DocSync, TextChange
from overleaf_tui.file_tree import TREE_EVENTS, FileTree
from overleaf_tui.http_api import OverleafHttp
from overleaf_tui.ot import OtError
from overleaf_tui.ranges_tracker import RangesError
from overleaf_tui.socketio import DISCONNECT_EVENT, SocketIoClient
from overleaf_tui.text_encoding import decode_joindoc_line, to_units

# ── Timing (seconds), values of the web editor ────────────────────────────
SINGLE_USER_FLUSH_DELAY_S = 2.0  # share-js-doc.ts L54
MULTI_USER_FLUSH_DELAY_S = 0.5  # share-js-doc.ts L55, used once others are around (L159-L164)
INFLIGHT_OP_TIMEOUT_S = 5.0  # share-js-doc.ts L56: resend an unacknowledged op with dupIfSource
GAP_TIMEOUT_S = 5.0  # share-js-doc.ts L225-L232: how long a future version may wait for the missing one
RECONNECT_COUNTDOWN_MIN_S = 3.0  # connection-manager.ts L404: reconnect after 3 + random 0..7 s
RECONNECT_COUNTDOWN_SPREAD_S = 7.0
RATE_LIMITED_RECONNECT_DELAY_S = 15.0  # connection-manager.ts L20 JOIN_PROJECT_RATE_LIMITED_DELAY
GRACEFUL_RECONNECT_IDLE_S = 5.0  # connection-manager.ts L23, L476-L486: switch once typing paused this long
JOIN_PROJECT_TIMEOUT_S = 30.0  # same budget as the socket.io connect timeout (connection-manager.ts L97)

# ── Protocol values ───────────────────────────────────────────────────────
SHAREJS_TEXT_TYPE = "sharejs-text-ot"
# We only implement ShareJS text OT, so history-ot docs make the server refuse joinDoc
# (WebsocketController.js L297-L302). Router.js L27-L31 accepts exactly these option keys (+ age).
JOIN_DOC_OPTIONS = {"encodeRanges": True, "supportsHistoryOT": False}
HISTORY_OT_REJECTION = "client does not support history-ot"
# connectionRejected messages after which the web stops reconnecting (connection-manager.ts L193-L226).
FATAL_REJECTIONS = {"invalid session", "not authorized", "project not found"}
RATE_LIMITED_REJECTION = "rate-limit hit when joining project"

# Project setting events -> the joinProjectResponse project field they replace
# (EditorController.mjs L437-L688, ProjectEditorHandler.mjs L16-L70, CollaboratorsHandler.mjs L171-L175).
PUBLIC_ACCESS_EVENT = "project:publicAccessLevel:changed"  # payload {newAccessLevel}
PROJECT_FIELD_BY_SETTING_EVENT = {
    "projectNameUpdated": "name",
    "compilerUpdated": "compiler",
    "imageNameUpdated": "imageName",
    "png2pdfUpdated": "png2pdf",
    "spellCheckLanguageUpdated": "spellCheckLanguage",
    "rootDocUpdated": "rootDoc_id",
    "mainBibliographyDocUpdated": "mainBibliographyDoc_id",
    "referenceFormatUpdated": "referenceFormat",
    "projectDescriptionUpdated": "description",
    PUBLIC_ACCESS_EVENT: "publicAccesLevel",
    "toggle-track-changes": "trackChangesState",
}
# Review panel socket listeners (review-panel/context/threads-context.tsx L99-L268, ranges-context.tsx L173-L187).
REVIEW_EVENTS = {
    "new-comment",
    "edit-message",
    "delete-message",
    "resolve-thread",
    "reopen-thread",
    "delete-thread",
    "new-comment-threads",
    "accept-changes",
}


# ── Errors and data passed to the UI ──────────────────────────────────────


class UnsupportedDocType(Exception):
    """The document uses the history-ot type, which this client does not implement."""


class ConnectionRejected(Exception):
    """The server answered the connection with connectionRejected {message}."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


@dataclass
class ProjectInfo:
    """joinProjectResponse (Router.js L710-L716)."""

    project: dict  # ProjectEditorHandler.buildProjectModelView; setting events update it in place
    permissions_level: str  # "owner" | "readAndWrite" | "review" | "readOnly"
    public_id: str  # our connection id as the other clients see it ("P.…")
    protocol_version: int


@dataclass
class Collaborator:
    """Another connected client; row/column are server units (UTF-16 columns)."""

    public_id: str
    user_id: str  # "" for anonymous link-sharing users
    name: str
    email: str
    doc_id: str | None
    row: int | None
    column: int | None


@dataclass
class ConnectionState:
    """Connection status: "connected" | "reconnecting" | "disconnected" (fatal: no more attempts)."""

    state: str
    detail: str


@dataclass
class TreeEvent:
    """A file tree event, already applied to ProjectConnection.tree."""

    name: str
    args: list


@dataclass
class ProjectSettingEvent:
    """A project setting changed (already stored in ProjectConnection.info.project)."""

    name: str
    value: object


@dataclass
class CursorEvent:
    """Another client moved its cursor (or opened a doc)."""

    collaborator: Collaborator


@dataclass
class CollaboratorLeft:
    """Another client disconnected."""

    public_id: str


@dataclass
class ReviewEvent:
    """A comment-thread or tracked-change event; range removals are already applied to open docs."""

    name: str
    args: list


@dataclass
class DocOutOfSync:
    """The document can no longer be kept in sync; its DocSession is dead (re-open it)."""

    doc_id: str
    reason: str


# ── Pure helpers ──────────────────────────────────────────────────────────


def decode_joindoc_ranges(ranges: dict) -> dict:
    """Undo joinDoc's encodeRanges packing and return the ranges with unit-string texts.

    With encodeRanges the server packs `changes[].op.i/d` and `comments[].op.c` as Latin-1 characters
    like the lines (WebsocketController.js L318-L339); RangesTracker works in UTF-16 units.
    """
    changes = ranges.get("changes", [])
    comments = ranges.get("comments", [])
    for change in changes:
        for key in ("i", "d"):
            if key in change["op"]:
                change["op"][key] = to_units(decode_joindoc_line(change["op"][key]))
    for comment in comments:
        comment["op"]["c"] = to_units(decode_joindoc_line(comment["op"]["c"]))
    return {"changes": changes, "comments": comments}


def track_changes_enabled(project: dict, permissions_level: str, user_id: str) -> bool:
    """Whether our edits must be tracked.

    Reviewers always: the server only accepts their edits with meta.tc (WebsocketController.js
    L622-L641). Otherwise ProjectHelper.isTrackChangesEnabledForUser (ProjectHelper.mjs L75-L80):
    `trackChangesState` true means on for everyone, a dict maps user ids to on/off.
    """
    if permissions_level == "review":
        return True
    state = project.get("trackChangesState", False)
    if state is True:
        return True
    return isinstance(state, dict) and state.get(user_id) is True


def reconnect_countdown_s() -> float:
    """Random 3-10 s wait before reconnecting, so clients do not reconnect in lockstep."""
    return RECONNECT_COUNTDOWN_MIN_S + random.random() * RECONNECT_COUNTDOWN_SPREAD_S


def clamp_location(text: str, location: tuple[int, int]) -> tuple[int, int]:
    """Return the display `location` moved inside `text` (last row, or the end of the row, when past them).

    A cursor the UI captured before a remote edit shortened the text can point outside it by now.
    """
    lines = text.split("\n")
    row = min(max(location[0], 0), len(lines) - 1)
    column = min(max(location[1], 0), len(lines[row]))
    return row, column


# ── Document session ──────────────────────────────────────────────────────


class DocSession:
    """One open document: feeds its server events into DocSync and sends its edits.

    Create through ProjectConnection.open_doc. The editor shows `sync.text`, reports its own edits
    with `local_change`, and applies `on_remote_changes` edits without reporting them back.
    `on_remote_changes` runs after every server-driven change of the text or the ranges (the list is
    empty when only ranges changed).
    """

    def __init__(self, connection: "ProjectConnection", sync: DocSync) -> None:
        self.doc_id = sync.doc_id
        self.sync = sync
        self.on_remote_changes: Callable[[list[TextChange]], None] | None = None
        self.on_state_changed: Callable[[str], None] | None = None
        self._connection = connection
        self._joined = True  # False between a connection drop and the rejoin's catch-up
        self._failure: str | None = None  # set once the session is dead: out of sync, closed, connection gone
        self._flush_timer: asyncio.TimerHandle | None = None
        self._retry_timer: asyncio.TimerHandle | None = None
        self._gap_timer: asyncio.TimerHandle | None = None
        self._flush_waiters = 0
        self._state_changed = asyncio.Event()
        self._reported_state = sync.state
        self._wanted_track_changes = sync.track_changes
        self._seen_remote_edit = False
        self._last_server_activity_s = time.monotonic()
        # DocSync deletes stray "\r" at load as an own edit (share-js-doc.ts L201-L208); send it like one.
        if sync.state == "pending":
            self._schedule_flush()

    # ── Editor API ────────────────────────────────────────────────────────

    def local_change(self, change: TextChange) -> None:
        """Record an edit the editor already applied; it is sent after the flush delay."""
        self.sync.local_change(change)
        self._after_local_edit()

    def undo(self) -> list[TextChange]:
        """Undo our latest edit; returns the edits the editor must apply (already queued for sending)."""
        changes = self.sync.undo()
        self._after_local_edit()
        return changes

    def redo(self) -> list[TextChange]:
        """Redo the latest undone edit; returns the edits the editor must apply."""
        changes = self.sync.redo()
        self._after_local_edit()
        return changes

    async def flush(self) -> None:
        """Send buffered edits now and return once the server acknowledged all of them.

        Waits through reconnects; raises ConnectionError when the session dies (out of sync,
        closed, or the connection was lost for good).
        """
        self._flush_waiters += 1
        try:
            self._flush_now()
            while True:
                if self._failure is not None:
                    raise ConnectionError(f"cannot save document {self.doc_id}: {self._failure}")
                if self.sync.state == "saved":
                    return
                self._state_changed.clear()
                await self._state_changed.wait()
        finally:
            self._flush_waiters -= 1

    async def close(self) -> None:
        """Flush, then stop handling this document (the server no longer needs leaveDoc,
        WebsocketController.js L366-L374)."""
        if self._failure is None:
            await self.flush()
        self._stop("document closed")

    # ── Sending ───────────────────────────────────────────────────────────

    def _after_local_edit(self) -> None:
        """Schedule the flush for a new local edit and report the state."""
        self._connection._last_local_edit_s = time.monotonic()
        self._schedule_flush()
        self._report_state()

    def _schedule_flush(self) -> None:
        """Arm one delayed flush, like ShareJS delayedFlush (sharejs.js L1423-L1428)."""
        if self._flush_timer is not None or self._failure is not None:
            return
        delay_s = 0.0 if self._flush_waiters else self._flush_delay_s()
        self._flush_timer = asyncio.get_running_loop().call_later(delay_s, self._flush_now)

    def _flush_delay_s(self) -> float:
        """2 s alone; 0.5 s once another editor's op arrived or another client is connected."""
        if self._seen_remote_edit or self._connection._collaborators:
            return MULTI_USER_FLUSH_DELAY_S
        return SINGLE_USER_FLUSH_DELAY_S

    def _flush_now(self) -> None:
        """Turn pending edits into the inflight update and send it (no-op while one is inflight)."""
        self._cancel_flush_timer()
        if not self._joined or self._failure is not None:
            return
        payload = self.sync.take_update()
        if payload is None:
            return
        self._send_update(payload)
        self._report_state()

    def _send_update(self, payload: dict) -> None:
        """Emit applyOtUpdate on the current socket and arm the resend timer."""
        socket = self._connection._socket
        self._connection._spawn(self._emit_update(socket, payload))
        self._arm_retry_timer()

    async def _emit_update(self, socket: SocketIoClient, payload: dict) -> None:
        """Send one update; its socket.io ack only means "queued", the real ack is otUpdateApplied."""
        try:
            reply = await socket.emit("applyOtUpdate", self.doc_id, payload)
        except (ConnectionError, TimeoutError):
            return  # the op stays inflight: the rejoin or the retry timer resends it
        if reply and reply[0] is not None:
            # Validation or permission errors (Router.js L679-L700); the server disconnects us next.
            self._go_out_of_sync(f"server rejected the update: {reply[0]['message']}")

    def _arm_retry_timer(self) -> None:
        """(Re)start the 5 s timer that resends an unacknowledged op."""
        self._cancel_retry_timer()
        self._retry_timer = asyncio.get_running_loop().call_later(INFLIGHT_OP_TIMEOUT_S, self._retry_inflight)

    def _retry_inflight(self) -> None:
        """Resend the inflight op with dupIfSource so the server applies it at most once
        (share-js-doc.ts L483-L522; deduplication in document-updater sharejs model.js)."""
        self._retry_timer = None
        if not self._joined or self._failure is not None:
            return  # the rejoin resends it
        payload = self.sync.retry_payload(self._connection.info.public_id)
        if payload is not None:
            self._send_update(payload)

    # ── Server events (called by ProjectConnection) ───────────────────────

    def _handle_update(self, update: dict) -> None:
        """otUpdateApplied for this doc: our ack ({v, doc} without "op") or another editor's edit."""
        is_remote_edit = "op" in update
        try:
            if is_remote_edit:
                changes = self.sync.on_remote(update)
            else:
                changes = self.sync.on_ack(update["v"])
        except (OtError, RangesError) as error:
            self._go_out_of_sync(str(error))
            return
        self._last_server_activity_s = time.monotonic()
        if changes:
            self._seen_remote_edit = True
        if is_remote_edit or changes:
            self._notify_remote_changes(changes)
        self._after_server_message()

    def _after_server_message(self) -> None:
        """Stop the resend timer once acked, flush what became sendable, watch version gaps."""
        if self.sync.state != "inflight":
            self._cancel_retry_timer()
        self._apply_wanted_track_changes()
        if self.sync.state == "pending":
            if self._flush_waiters:
                self._flush_now()
            else:
                self._schedule_flush()
        self._watch_gap()
        self._report_state()

    def _watch_gap(self) -> None:
        """Declare the doc out of sync once a buffered future version waited 5 s for the missing one."""
        self._cancel_gap_timer()
        gap_started_at = self.sync.gap_started_at
        if gap_started_at is None or self._failure is not None:
            return
        # gap_started_at comes from DocSync's clock (time.monotonic unless a test replaced it).
        remaining_s = gap_started_at + GAP_TIMEOUT_S - self.sync.clock()
        if remaining_s <= 0:
            self._go_out_of_sync(f"an update from the server went missing for {GAP_TIMEOUT_S:g} s")
            return
        self._gap_timer = asyncio.get_running_loop().call_later(remaining_s, self._watch_gap)

    def _on_disconnected(self, old_public_id: str) -> None:
        """The socket dropped: remember who sent the inflight op and stop sending until the rejoin."""
        self._joined = False
        self.sync.mark_disconnected(old_public_id)
        self._cancel_flush_timer()
        self._cancel_retry_timer()
        # The missing version may come with the rejoin's catch-up; _on_rejoined re-arms the check
        # (through _after_server_message) if a gap is still open afterwards.
        self._cancel_gap_timer()
        self._report_state()

    def _rejoin_options(self) -> dict:
        """joinDoc options of a rejoin; `age` (ms since the last server message) only feeds server metrics."""
        age_ms = int((time.monotonic() - self._last_server_activity_s) * 1000)
        return {**JOIN_DOC_OPTIONS, "age": age_ms}

    def _on_rejoined(self, reply: list, public_id: str) -> None:
        """Apply the rejoin answer: catch up, take the server's ranges, resend or flush (document-container.ts L503-L571)."""
        if self._failure is not None:
            return  # stopped while its joinDoc was in flight (e.g. closed by the UI): leave it dead
        error = reply[0]
        if error is not None:
            # e.g. "doc updater could not load requested ops": our version left the server's op window.
            self._go_out_of_sync(f"rejoining failed: {error['message']}")
            return
        updates, ranges = reply[3], reply[4]
        try:
            changes = self.sync.catch_up(updates, ranges=decode_joindoc_ranges(ranges))
        except (OtError, RangesError) as error:
            self._go_out_of_sync(str(error))
            return
        self._joined = True
        self._last_server_activity_s = time.monotonic()
        self._notify_remote_changes(changes)
        # Resend the unacknowledged op at once, as ShareJS does on reopen (sharejs.js L1082-L1092);
        # retry_payload is None when the catch-up showed that the server had applied it.
        payload = self.sync.retry_payload(public_id)
        if payload is not None:
            self._send_update(payload)
        else:
            self._flush_now()
        self._after_server_message()

    def _set_track_changes(self, enabled: bool) -> None:
        """Ask for tracked (or untracked) editing; takes effect once nothing is pending or inflight."""
        self._wanted_track_changes = enabled
        self._apply_wanted_track_changes()

    def _apply_wanted_track_changes(self) -> None:
        """Switch only while saved, like editor-manager-context.tsx L293-L303: buffered ops keep their mode."""
        if self.sync.state == "saved":
            self.sync.track_changes = self._wanted_track_changes

    def _remove_tracked_changes(self, change_ids: list[str]) -> None:
        """accept-changes from the server (ranges-context.tsx L173-L187)."""
        self.sync.remove_tracked_changes(change_ids)
        self._notify_remote_changes([])

    def _remove_comment(self, thread_id: str) -> None:
        """delete-thread: the server already dropped the comment range (document-updater DocumentManager.js L499-L509)."""
        if not any(comment.thread_id == thread_id for comment in self.sync.comments):
            return
        self.sync.remove_comment(thread_id)
        self._notify_remote_changes([])

    def _go_out_of_sync(self, reason: str) -> None:
        """Give up on this doc like the web's out-of-sync handling (document-container.ts L304-L313)."""
        if self._failure is not None:
            return
        self._stop(reason)
        self._connection.events.put_nowait(DocOutOfSync(self.doc_id, reason))
        self._report_state()

    def _on_connection_lost(self, detail: str) -> None:
        """The connection ended for good: nothing buffered can be sent any more."""
        if self._failure is not None:
            return
        self._stop(detail)
        self._report_state()

    # ── Small helpers ─────────────────────────────────────────────────────

    def _notify_remote_changes(self, changes: list[TextChange]) -> None:
        """Hand server-driven edits (possibly none, when only ranges changed) to the editor."""
        if self.on_remote_changes is not None:
            self.on_remote_changes(changes)

    def _stop(self, reason: str) -> None:
        """Make the session inert: no more sends or server events, flush() raises from now on."""
        if self._failure is None:
            self._failure = reason
        self._cancel_flush_timer()
        self._cancel_retry_timer()
        self._cancel_gap_timer()
        self._connection._forget(self)
        self._state_changed.set()

    def _report_state(self) -> None:
        """Wake flush() waiters and call on_state_changed when the visible state changed."""
        if self._failure is not None:
            state = "out_of_sync"
        elif not self._joined:
            state = "reconnecting"
        else:
            state = self.sync.state
        self._state_changed.set()
        if state == self._reported_state:
            return
        self._reported_state = state
        if self.on_state_changed is not None:
            self.on_state_changed(state)

    def _cancel_flush_timer(self) -> None:
        """Drop the scheduled delayed flush, if any."""
        if self._flush_timer is not None:
            self._flush_timer.cancel()
            self._flush_timer = None

    def _cancel_retry_timer(self) -> None:
        """Drop the scheduled inflight resend, if any."""
        if self._retry_timer is not None:
            self._retry_timer.cancel()
            self._retry_timer = None

    def _cancel_gap_timer(self) -> None:
        """Drop the scheduled version-gap check, if any."""
        if self._gap_timer is not None:
            self._gap_timer.cancel()
            self._gap_timer = None


# ── Project connection ────────────────────────────────────────────────────


class ProjectConnection:
    """Real-time connection to one project. Create it, `await connect()`, then read `events`.

    After a reconnect (ConnectionState "connected" again), `info` and `tree` are replaced with fresh
    objects from the new joinProjectResponse.
    """

    def __init__(self, http: OverleafHttp, project_id: str) -> None:
        self.http = http
        self.project_id = project_id
        self.info: ProjectInfo | None = None
        self.tree: FileTree | None = None
        self.events: asyncio.Queue = asyncio.Queue()
        self._socket: SocketIoClient | None = None
        self._docs: dict[str, DocSession] = {}
        self._join_buffers: dict[str, list[dict]] = {}  # otUpdateApplied of docs whose joinDoc is in flight
        self._collaborators: dict[str, Collaborator] = {}  # by public id, us excluded
        self._supervisor: asyncio.Task | None = None
        self._background_tasks: set[asyncio.Task] = set()
        # Set while joined; also set when the connection gave up, so waiters wake and see `_gave_up`.
        self._joined = asyncio.Event()
        # Set from the moment the supervisor saw a drop (or gave up) until the next join.
        self._dropped = asyncio.Event()
        self._gave_up: str | None = None
        self._fatal_detail: str | None = None  # an event said the coming disconnect is final
        self._closing = False
        self._reconnect_immediately = False
        self._graceful_reconnect_started = False
        self._last_local_edit_s = 0.0

    # ── Public API ────────────────────────────────────────────────────────

    async def connect(self) -> ProjectInfo:
        """Open the socket, wait for joinProjectResponse and start handling events in the background.

        Raises ConnectionRejected when the server refuses us ("invalid session", "not authorized",
        "project not found", ...), aiohttp.ClientError / ConnectionError / TimeoutError on network failures.
        """
        socket, response, early_events = await self._open_socket()
        self._adopt(socket, response)
        self._supervisor = asyncio.create_task(self._supervise(socket, early_events))
        self._supervisor.add_done_callback(self._on_supervisor_done)
        return self.info

    async def open_doc(self, doc_id: str) -> DocSession:
        """Join a document and return its session; waits while the connection is being re-established.

        Raises UnsupportedDocType for history-ot documents, RuntimeError for other joinDoc errors and
        ConnectionError once the connection is over for good.
        """
        if doc_id in self._docs:
            raise RuntimeError(f"document {doc_id} is already open")
        while True:
            await self._wait_until_joined()
            try:
                reply, buffered_updates = await self._emit_join_doc(doc_id)
                break
            except ConnectionError:
                # The socket dropped under us: wait until the supervisor noticed, then join again.
                await self._dropped.wait()
        session = DocSession(self, self._create_doc_sync(doc_id, reply))
        self._docs[doc_id] = session
        for update in buffered_updates:
            session._handle_update(update)
        return session

    async def send_cursor(self, doc_id: str, location: tuple[int, int]) -> None:
        """Share our cursor (display location in an open doc) with the other clients.

        Positions are best effort: a doc that is not open (closed, or just gone out of sync) is
        skipped, and a location the UI captured before a remote edit is clamped to the current text.
        """
        session = self._docs.get(doc_id)
        if session is None or not self._is_joined():
            return  # the next cursor move after reopening or reconnecting sends a fresh position
        row, column = session.sync.to_server_position(clamp_location(session.sync.text, location))
        try:
            # Exactly {row, column, doc_id}: cursorDataSchema is strict (Router.js L83-L87).
            await self._socket.emit_no_ack("clientTracking.updatePosition", {"row": row, "column": column, "doc_id": doc_id})
        except ConnectionError:
            pass  # the socket dropped just now; the reconnect is already under way

    async def connected_users(self) -> list[Collaborator]:
        """Ask the server who is connected (us excluded, online-users-context.tsx L163-L192)."""
        reply = await self._socket.emit("clientTracking.getConnectedUsers")
        error = reply[0]
        if error is not None:
            raise RuntimeError(f"getConnectedUsers failed: {error['message']}")
        collaborators = []
        for user in reply[1]:
            if user["client_id"] == self.info.public_id:
                continue
            cursor = user.get("cursorData", {})  # absent until that client sent a position
            collaborator = Collaborator(
                public_id=user["client_id"],
                user_id=user["user_id"],
                # ConnectedUsersManager.js L62-L74 stores names and email as strings, possibly empty.
                name=f"{user['first_name']} {user['last_name']}".strip(),
                email=user["email"],
                doc_id=cursor.get("doc_id"),
                row=cursor.get("row"),
                column=cursor.get("column"),
            )
            collaborators.append(collaborator)
        self._collaborators = {collaborator.public_id: collaborator for collaborator in collaborators}
        return collaborators

    async def close(self) -> None:
        """Flush every open document (while connected), then disconnect for good.

        UI callbacks are detached first and a document that cannot be saved does not stop the others,
        so every document gets its flush. A connection drop during close ends the connection instead
        of reconnecting. Afterwards a session whose `sync.state` is not "saved" holds edits the server
        has not confirmed: the UI should back up its `sync.text`.
        """
        if self._supervisor is None:
            return  # never connected: connect() already closed its socket when it failed
        # From here a drop ends the connection (see _supervise), so a waiting flush fails instead of hanging.
        self._closing = True
        sessions = list(self._docs.values())
        # The UI may already be tearing its widgets down; its callbacks must not interrupt the flushes.
        for session in sessions:
            session.on_remote_changes = None
            session.on_state_changed = None
        try:
            if self._is_joined():
                for session in sessions:
                    try:
                        await session.close()
                    except ConnectionError:
                        pass  # this doc died (out of sync, connection lost): its edits stay unsaved
        finally:
            # From now on waiters (open_doc) and new calls fail instead of waiting for a reconnect.
            self._gave_up = self._gave_up or "connection closed"
            self._joined.set()
            self._dropped.set()
            for session in list(self._docs.values()):
                session._stop("connection closed")
            self._supervisor.cancel()
            # Wait without re-raising: a crash was already reported as ConnectionState "disconnected".
            await asyncio.wait([self._supervisor])
            await self._socket.close()
            for task in list(self._background_tasks):
                task.cancel()
            if self._background_tasks:
                await asyncio.wait(list(self._background_tasks))

    # ── Connection lifecycle ──────────────────────────────────────────────

    async def _open_socket(self) -> tuple[SocketIoClient, dict, list]:
        """Connect a new socket and wait for joinProjectResponse; events that came first are returned too.

        The server joins us to the project on connect (Router.js L703-L717; the legacy joinProject RPC is gone).
        """
        socket = SocketIoClient()
        await socket.connect(self.http.session, self.http.base_url, {"projectId": self.project_id})
        try:
            early_events = []
            while True:
                name, args = await asyncio.wait_for(socket.events.get(), JOIN_PROJECT_TIMEOUT_S)
                if name == "joinProjectResponse":
                    return socket, args[0], early_events
                if name == "connectionRejected":
                    raise ConnectionRejected(args[0]["message"])
                if name == DISCONNECT_EVENT:
                    raise ConnectionError(f"disconnected before joining the project: {args[0]}")
                early_events.append((name, args))
        except BaseException:
            await socket.close()
            raise

    def _adopt(self, socket: SocketIoClient, response: dict) -> None:
        """Make a freshly joined socket current and take info and tree from its joinProjectResponse."""
        self._socket = socket
        project = response["project"]
        self.info = ProjectInfo(project, response["permissionsLevel"], response["publicId"], response["protocolVersion"])
        self.tree = FileTree(project["rootFolder"][0])
        enabled = track_changes_enabled(project, self.info.permissions_level, self.http.user_id)
        for session in self._docs.values():
            session._set_track_changes(enabled)

    async def _supervise(self, socket: SocketIoClient, early_events: list) -> None:
        """Handle the current socket's events; when it drops, reconnect, rejoin open docs and go on."""
        while True:
            reason = await self._run_socket(socket, early_events)
            if self._closing:
                # close() is flushing: end here so its waiting flush fails and close() moves on.
                self._give_up(f"connection lost while closing: {reason}")
                return
            if self._fatal_detail is not None:
                self._give_up(self._fatal_detail)
                return
            self._enter_reconnecting(reason)
            reconnected = await self._reconnect()
            if reconnected is None:
                return
            socket, early_events = reconnected

    async def _run_socket(self, socket: SocketIoClient, early_events: list) -> str:
        """Rejoin open docs on this socket, then dispatch its events until it drops; return the reason."""
        try:
            for session in list(self._docs.values()):
                if self._docs.get(session.doc_id) is not session:
                    continue  # stopped (and forgotten) while an earlier doc was being rejoined
                reply = await socket.emit("joinDoc", session.doc_id, session.sync.version, session._rejoin_options())
                session._on_rejoined(reply, self.info.public_id)
        except (ConnectionError, TimeoutError) as error:
            await socket.close()
            return f"rejoining documents failed: {error}"
        self._dropped.clear()
        self._joined.set()
        self.events.put_nowait(ConnectionState("connected", ""))
        for name, args in early_events:
            self._handle_event(name, args)
        while True:
            name, args = await socket.events.get()
            if name == DISCONNECT_EVENT:
                return args[0]
            self._handle_event(name, args)

    def _enter_reconnecting(self, reason: str) -> None:
        """Mark everything disconnected after a drop (document-container.ts L494-L501)."""
        self._joined.clear()
        self._dropped.set()
        self._graceful_reconnect_started = False
        self._collaborators.clear()
        for session in list(self._docs.values()):
            session._on_disconnected(self.info.public_id)
        self.events.put_nowait(ConnectionState("reconnecting", reason))

    async def _reconnect(self) -> tuple[SocketIoClient, list] | None:
        """Open a new socket after the web's countdown; None when the connection is over for good."""
        delay_s = 0.0 if self._reconnect_immediately else reconnect_countdown_s()
        self._reconnect_immediately = False
        while True:
            await asyncio.sleep(delay_s)
            try:
                socket, response, early_events = await self._open_socket()
            except ConnectionRejected as rejection:
                if rejection.message in FATAL_REJECTIONS:
                    self._give_up(rejection.message)
                    return None
                is_rate_limited = rejection.message == RATE_LIMITED_REJECTION
                delay_s = RATE_LIMITED_RECONNECT_DELAY_S if is_rate_limited else reconnect_countdown_s()
                continue
            except (aiohttp.ClientError, OSError, TimeoutError):
                delay_s = reconnect_countdown_s()
                continue
            if response["protocolVersion"] != self.info.protocol_version:
                # The web forces a page reload here (connection-manager.ts L320-L326).
                await socket.close()
                self._give_up("the Overleaf real-time protocol changed; restart overleaf-tui")
                return None
            self._adopt(socket, response)
            return socket, early_events

    def _give_up(self, detail: str) -> None:
        """End the connection for good and tell the UI."""
        self._gave_up = detail
        # Wake waiters (open_doc); they raise because _gave_up is set.
        self._joined.set()
        self._dropped.set()
        for session in list(self._docs.values()):
            session._on_connection_lost(detail)
        self.events.put_nowait(ConnectionState("disconnected", detail))

    def _on_supervisor_done(self, task: asyncio.Task) -> None:
        """Report a crashed event loop to the UI instead of letting the connection die silently."""
        if task.cancelled() or task.exception() is None:
            return
        self._give_up(f"internal error: {task.exception()!r}")

    # ── Server events ─────────────────────────────────────────────────────

    def _handle_event(self, name: str, args: list) -> None:
        """Route one server event; events outside v1 (chat, metadata, references) are ignored."""
        if name == "otUpdateApplied":
            self._route_update(args[0])
        elif name == "otUpdateError":
            self._on_update_error(args[0], args[1])
        elif name == "clientTracking.clientUpdated":
            self._on_client_updated(args[0])
        elif name == "clientTracking.clientDisconnected":
            self._on_client_disconnected(args[0])
        elif name in TREE_EVENTS:
            self.tree.apply_event(name, args)
            self.events.put_nowait(TreeEvent(name, args))
        elif name in PROJECT_FIELD_BY_SETTING_EVENT:
            self._on_project_setting(name, args[0])
        elif name in REVIEW_EVENTS:
            self._on_review_event(name, args)
        elif name == "reconnectGracefully":
            self._start_graceful_reconnect()
        elif name == "forceDisconnect":
            # forceDisconnect(message, delaySeconds) (connection-manager.ts L124, L295-L311).
            delay_s = args[1] if len(args) > 1 else 0
            self._spawn(self._reconnect_after(self._socket, delay_s))
        elif name == "project:access:revoked":
            # The server disconnects us right after (WebsocketLoadBalancer.js L202-L216).
            self._fatal_detail = "your access to this project was removed"

    def _route_update(self, update: dict) -> None:
        """Give an otUpdateApplied to its doc's session.

        Since per-doc rooms were retired, every doc's ops reach the whole project; like
        document-container.ts L483-L491 we keep only those of open docs.
        """
        doc_id = update["doc"]
        session = self._docs.get(doc_id)
        if session is not None:
            session._handle_update(update)
        elif doc_id in self._join_buffers:
            self._join_buffers[doc_id].append(update)

    def _on_update_error(self, error: str, message: dict) -> None:
        """otUpdateError(error, {doc_id, ...}); the server disconnects us right after it."""
        session = self._docs.get(message["doc_id"])
        if session is not None:
            session._go_out_of_sync(error)

    def _on_client_updated(self, cursor_update: dict) -> None:
        """clientTracking.clientUpdated {row, column, doc_id, id, user_id?, email?, name}; ours is skipped.

        Anonymous clients carry no user_id/email (WebsocketController.js L407-L423).
        """
        if cursor_update["id"] == self.info.public_id:
            return
        collaborator = Collaborator(
            public_id=cursor_update["id"],
            user_id=cursor_update.get("user_id", ""),
            name=cursor_update["name"],
            email=cursor_update.get("email", ""),
            doc_id=cursor_update.get("doc_id"),
            row=cursor_update.get("row"),
            column=cursor_update.get("column"),
        )
        self._collaborators[collaborator.public_id] = collaborator
        self.events.put_nowait(CursorEvent(collaborator))

    def _on_client_disconnected(self, public_id: str) -> None:
        """clientTracking.clientDisconnected(publicId) for a client we knew about."""
        if self._collaborators.pop(public_id, None) is not None:
            self.events.put_nowait(CollaboratorLeft(public_id))

    def _on_project_setting(self, name: str, value: object) -> None:
        """Store a changed project setting; toggle-track-changes also switches tracking in open docs."""
        field = PROJECT_FIELD_BY_SETTING_EVENT[name]
        self.info.project[field] = value["newAccessLevel"] if name == PUBLIC_ACCESS_EVENT else value
        if name == "toggle-track-changes":
            enabled = track_changes_enabled(self.info.project, self.info.permissions_level, self.http.user_id)
            for session in self._docs.values():
                session._set_track_changes(enabled)
        self.events.put_nowait(ProjectSettingEvent(name, value))

    def _on_review_event(self, name: str, args: list) -> None:
        """Apply range removals to open docs, then pass the event on."""
        if name == "accept-changes":
            session = self._docs.get(args[0])
            if session is not None:
                session._remove_tracked_changes(args[1])
        elif name == "delete-thread":
            for session in list(self._docs.values()):
                session._remove_comment(args[0])
        self.events.put_nowait(ReviewEvent(name, args))

    def _start_graceful_reconnect(self) -> None:
        """reconnectGracefully: the server is draining (DrainManager.js); move once typing pauses."""
        if self._graceful_reconnect_started:
            return
        self._graceful_reconnect_started = True
        self._spawn(self._reconnect_when_idle(self._socket))

    async def _reconnect_when_idle(self, socket: SocketIoClient) -> None:
        """Wait until no local edit for GRACEFUL_RECONNECT_IDLE_S (connection-manager.ts L470-L487), then switch."""
        while time.monotonic() - self._last_local_edit_s < GRACEFUL_RECONNECT_IDLE_S:
            await asyncio.sleep(GRACEFUL_RECONNECT_IDLE_S)
        await self._reconnect_now(socket)

    async def _reconnect_after(self, socket: SocketIoClient, delay_s: float) -> None:
        """forceDisconnect: the server goes away after delay_s; reconnect then (the web reloads the page)."""
        await asyncio.sleep(delay_s)
        await self._reconnect_now(socket)

    async def _reconnect_now(self, socket: SocketIoClient) -> None:
        """Close `socket` (if still current) so the supervisor reconnects without a countdown."""
        if socket is not self._socket:
            return
        self._reconnect_immediately = True
        await socket.close()

    # ── Helpers ───────────────────────────────────────────────────────────

    async def _emit_join_doc(self, doc_id: str) -> tuple[list, list[dict]]:
        """joinDoc on the current socket; also return the doc's ops broadcast while the call was in flight.

        Those ops may already be at the version joinDoc returns, so they are replayed into the new
        session (DocSync drops the ones the snapshot already contains).
        """
        self._join_buffers[doc_id] = []
        try:
            reply = await self._socket.emit("joinDoc", doc_id, JOIN_DOC_OPTIONS)
        finally:
            buffered_updates = self._join_buffers.pop(doc_id)
        return reply, buffered_updates

    def _create_doc_sync(self, doc_id: str, reply: list) -> DocSync:
        """Build the DocSync from a joinDoc answer [error, lines, version, ops, ranges, type, options]."""
        error = reply[0]
        if error is not None:
            if error["message"] == HISTORY_OT_REJECTION:
                raise UnsupportedDocType(f"document {doc_id} uses the history-ot type")
            raise RuntimeError(f"joinDoc {doc_id} failed: {error['message']}")
        packed_lines, version, ranges, doc_type = reply[1], reply[2], reply[4], reply[5]
        if doc_type != SHAREJS_TEXT_TYPE:
            raise UnsupportedDocType(f"document {doc_id} uses the {doc_type} type")
        lines = [decode_joindoc_line(line) for line in packed_lines]
        sync = DocSync(doc_id, lines, version, decode_joindoc_ranges(ranges), self.http.user_id)
        sync.track_changes = track_changes_enabled(self.info.project, self.info.permissions_level, self.http.user_id)
        return sync

    def _is_joined(self) -> bool:
        """True while the project and every open doc are joined on a live socket."""
        return self._joined.is_set() and self._gave_up is None

    async def _wait_until_joined(self) -> None:
        """Return once joined; ConnectionError when the connection gave up."""
        await self._joined.wait()
        if self._gave_up is not None:
            raise ConnectionError(f"Overleaf connection lost: {self._gave_up}")

    def _forget(self, session: DocSession) -> None:
        """Stop routing server events to `session` (a re-opened doc has a new session under the same id)."""
        if self._docs.get(session.doc_id) is session:
            del self._docs[session.doc_id]

    def _spawn(self, coroutine) -> None:
        """Run a background coroutine, keeping a reference until it finishes."""
        task = asyncio.create_task(coroutine)
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)
