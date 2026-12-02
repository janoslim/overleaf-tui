"""Client-side OT state machine for one Overleaf document (sharejs-text-ot), as the web editor runs it.

Mirrors, at overleaf/overleaf@e039ad26:
- services/web/frontend/js/vendor/libs/sharejs.js, class Doc (L908-L1502): one inflight op per doc, later
  edits composed into one pending op, acknowledgement by an otUpdateApplied without "op", remote ops
  transformed against inflight then pending (L1274-L1332);
- services/web/frontend/js/features/ide-react/editor/share-js-doc.ts: in-order delivery queue (L218-L290),
  catch-up after a reconnect (L334-L340), resend with dupIfSource (L483-L520), meta.tc (L114-L121),
  carriage-return clean-up (L201-L208);
- services/web/frontend/js/features/ide-react/editor/document-container.ts: track-changes id seeds
  (L939-L951) and range updates (L971-L1025).
Undo/redo work like CodeMirror 6's history in the web editor: only own edits, edits less than 500 ms apart
undo together, and stored steps are transformed through collaborators' edits.

Inputs : joinDoc lines (display strings), version and ranges; editor edits (TextChange); server updates.
Outputs: applyOtUpdate payloads, and TextChange lists the editor applies without reporting them back.
Pure state machine: no I/O, no asyncio, no timers; the caller owns flush timing and the 5 s gap timeout.
Server positions are UTF-16 code units (unit strings, see text_encoding); the editor sees display
(row, column) locations, rows separated by "\n" only.
Tests: .venv/bin/python -m pytest tests/test_doc_sync.py -q
"""

import bisect
import itertools
import re
import time
from dataclasses import dataclass, field
from typing import Literal

from overleaf_tui import ot
from overleaf_tui.ranges_tracker import RangesTracker, generate_id_seed
from overleaf_tui.text_encoding import REPLACEMENT_CHARACTER, from_units, replace_astral, to_units

UNDO_GROUP_DELAY_S = 0.5  # CodeMirror 6 history newGroupDelay: own edits closer than this undo together
UNDO_DEPTH_LIMIT = 100  # CodeMirror 6 history minDepth: undo steps kept
SURROGATE = re.compile("[\ud800-\udfff]")

Location = tuple[int, int]


@dataclass(frozen=True)
class TextChange:
    """Replace display text [start, end) with `text`; locations are (row, column) display coordinates."""

    start: Location
    end: Location
    text: str


@dataclass(frozen=True)
class CommentRange:
    """A comment thread anchored on `text`, in display coordinates."""

    id: str
    thread_id: str
    start: Location
    end: Location
    text: str


@dataclass(frozen=True)
class TrackedChange:
    """A tracked insert (covering `text`) or delete (zero-width at start; `text` is what was deleted)."""

    id: str
    kind: Literal["insert", "delete"]
    start: Location
    end: Location
    text: str
    user_id: str | None
    timestamp: str | None


class _Document:
    """The document's unit string kept as a list of lines, plus the unit offset where each line starts.

    An edit rewrites only the lines it touches, so a keystroke does not copy the whole document. Line
    starts after the edited row all shift; instead of updating them each time, the entries from index
    `stale_from` on are stored `stale_delta` too small, and an edit only fixes up the entries between the
    previous edit's row and its own, so typing in one place costs O(1) per edit.
    """

    def __init__(self, lines: list[str]):
        self.lines = lines
        self.starts = list(itertools.accumulate((len(line) + 1 for line in lines[:-1]), initial=0))
        self.stale_from = len(self.starts)
        self.stale_delta = 0

    def text(self) -> str:
        """Return the whole unit string (O(length))."""
        return "\n".join(self.lines)

    def length(self) -> int:
        """Return the length of the unit string."""
        last_row = len(self.lines) - 1
        return self.line_start(last_row) + len(self.lines[last_row])

    def line_start(self, row: int) -> int:
        """Return the unit offset at which `row` starts."""
        if row >= self.stale_from:
            return self.starts[row] + self.stale_delta
        return self.starts[row]

    def position(self, offset: int) -> tuple[int, int]:
        """Return the (row, unit column) of a unit offset; an offset at a line start belongs to that line."""
        boundary = self.stale_from
        if boundary < len(self.starts) and offset >= self.starts[boundary] + self.stale_delta:
            row = bisect.bisect_right(self.starts, offset - self.stale_delta, boundary) - 1
        else:
            row = bisect.bisect_right(self.starts, offset, 0, boundary) - 1
        return row, offset - self.line_start(row)

    def slice(self, start: int, end: int) -> str:
        """Return the units in [start, end), lines joined with "\\n"."""
        start_row, start_column = self.position(start)
        end_row, end_column = self.position(end)
        if start_row == end_row:
            return self.lines[start_row][start_column:end_column]
        pieces = [self.lines[start_row][start_column:], *self.lines[start_row + 1:end_row]]
        pieces.append(self.lines[end_row][:end_column])
        return "\n".join(pieces)

    def insert(self, offset: int, text: str) -> None:
        """Insert `text` at unit `offset`."""
        row, column = self.position(offset)
        line = self.lines[row]
        new_lines = (line[:column] + text + line[column:]).split("\n")
        self.lines[row:row + 1] = new_lines
        self._shift_after(row, len(text))
        new_starts = []
        line_start = offset - column
        for new_line in new_lines[:-1]:
            line_start += len(new_line) + 1
            new_starts.append(line_start)
        # _shift_after left the stale region starting at row + 1; the new exact entries go in front of it.
        self.starts[row + 1:row + 1] = new_starts
        self.stale_from += len(new_starts)

    def delete(self, offset: int, length: int) -> None:
        """Delete `length` units at unit `offset`."""
        start_row, start_column = self.position(offset)
        end_row, end_column = self.position(offset + length)
        merged_line = self.lines[start_row][:start_column] + self.lines[end_row][end_column:]
        self.lines[start_row:end_row + 1] = [merged_line]
        self._shift_after(start_row, -length)
        # The lines that started inside the deleted text are the first entries of the stale region.
        del self.starts[start_row + 1:end_row + 1]

    def _shift_after(self, row: int, delta: int) -> None:
        """Add `delta` to the start of every line after `row`; leaves the stale region starting at row + 1."""
        first = row + 1
        starts = self.starts
        if first > self.stale_from:
            # Entries between the old boundary and this row become exact.
            exact = [start + self.stale_delta for start in starts[self.stale_from:first]]
            starts[self.stale_from:first] = exact
        elif first < self.stale_from:
            # Entries between this row and the old boundary join the stale region.
            stale = [start - self.stale_delta for start in starts[first:self.stale_from]]
            starts[first:self.stale_from] = stale
        self.stale_from = first
        self.stale_delta += delta


@dataclass
class _HistoryStep:
    """One undo (or redo) step.

    `op` undoes the step on the document it was last brought up to date with; `lag` holds collaborators'
    edits made on that same document since then. Only the top step of a stack is kept current; a deeper
    step catches up through its lag when it reaches the top, so a remote op costs one transform.
    """

    op: list[dict]
    lag: list[dict] = field(default_factory=list)


def _extend_op(op: list[dict], components: list[dict]) -> None:
    """Compose `components` onto `op` in place (ot.compose without copying `op`)."""
    for component in components:
        ot.append(op, component)


def _push_step(stack: list[_HistoryStep], op: list[dict]) -> None:
    """Push a step that applies to the current document, dropping the oldest beyond the depth limit."""
    stack.append(_HistoryStep(op))
    if len(stack) > UNDO_DEPTH_LIMIT:
        del stack[0]


def _pop_step(stack: list[_HistoryStep]) -> list[dict] | None:
    """Remove and return the top step's op (current by invariant), or None when the stack is empty."""
    if not stack:
        return None
    op = stack.pop().op
    _catch_up_top(stack)
    return op


def _transform_history(stack: list[_HistoryStep], remote_op: list[dict]) -> None:
    """Keep the top step applicable after `remote_op`; the step below receives the rest as lag."""
    if not stack:
        return
    top = stack[-1]
    top.op, remote_op_below = ot.transform_x(top.op, remote_op)
    if len(stack) > 1:
        _extend_op(stack[-2].lag, remote_op_below)
    if not top.op:
        # Collaborators removed everything this step would change; nothing is left to undo.
        stack.pop()
        _catch_up_top(stack)


def _catch_up_top(stack: list[_HistoryStep]) -> None:
    """Transform the top step through its lag, dropping steps that end up empty."""
    while stack:
        top = stack[-1]
        if top.lag:
            top.op, lag_below = ot.transform_x(top.op, top.lag)
            top.lag = []
            if len(stack) > 1:
                _extend_op(stack[-2].lag, lag_below)
        if top.op:
            return
        stack.pop()


def _op_to_units(op: list[dict]) -> list[dict]:
    """Return a copy of a server op with its texts as unit strings (json.loads joined surrogate pairs)."""
    converted = []
    for component in op:
        component = dict(component)
        for key in ("i", "d", "c"):
            if isinstance(component.get(key), str):
                component[key] = to_units(component[key])
        converted.append(component)
    return converted


def _range_in_units(entry: dict) -> dict:
    """Return a copy of a joinDoc change or comment with unit-string text (the tracker edits it in place)."""
    op = dict(entry["op"])
    for key in ("i", "d", "c"):
        if key in op:
            op[key] = to_units(op[key])
    copied = {**entry, "op": op}
    if "metadata" in entry:
        copied["metadata"] = dict(entry["metadata"])
    return copied


def _count_surrogates(units: str) -> int:
    """Return how many surrogate code units `units` contains."""
    if units.isascii():
        return 0
    return len(SURROGATE.findall(units))


def _is_high_surrogate(unit: str) -> bool:
    return "\ud800" <= unit <= "\udbff"


def _is_low_surrogate(unit: str) -> bool:
    return "\udc00" <= unit <= "\udfff"


def _splits_surrogate_pair(two_units: str) -> bool:
    """Return True when an offset between these two units would cut a surrogate pair in half."""
    return len(two_units) == 2 and _is_high_surrogate(two_units[0]) and _is_low_surrogate(two_units[1])


def _replace_surrogates_in_inserts(op: list[dict]) -> list[dict]:
    """Return `op` with every surrogate code unit of its inserted text replaced by U+FFFD.

    The document updater stores inserted surrogates that way, paired or not (UpdateManager.js
    _sanitizeUpdate, L344-L360). Undo and redo can re-insert text that held a non-BMP character, so they
    must apply the same rewrite or our text would differ from the server's. One unit becomes one unit,
    so positions and the stored history stay valid.
    """
    replaced = []
    for component in op:
        if component.get("i") is not None and SURROGATE.search(component["i"]):
            component = {**component, "i": SURROGATE.sub(REPLACEMENT_CHARACTER, component["i"])}
        replaced.append(component)
    return replaced


class DocSync:
    """One open document: snapshot, inflight/pending ops, ranges, and own undo history."""

    def __init__(self, doc_id: str, lines: list[str], version: int, ranges: dict, user_id: str):
        """Load a joinDoc response; `lines` are display strings, `ranges` has display texts (unpacked)."""
        self.doc_id = doc_id
        self.version = version
        self.user_id = user_id
        self.track_changes = False
        self.gap_started_at: float | None = None
        # Seconds since an arbitrary epoch; tests replace it to control undo grouping and gap timing.
        self.clock = time.monotonic
        # Join and split again, as the web joins lines with "\n": an empty `lines` is one empty line.
        unit_lines = to_units("\n".join(lines)).split("\n")
        self._document = _Document(unit_lines)
        self._surrogate_count = sum(_count_surrogates(line) for line in unit_lines)
        self._inflight_op: list[dict] | None = None
        self._inflight_payload: dict | None = None
        self._inflight_submitted_ids: list[str] = []
        self._pending_op: list[dict] | None = None
        self._last_sent_version: int | None = None
        self._connected = True
        self._queued_updates: list[dict] = []
        self._ranges = RangesTracker(
            [_range_in_units(change) for change in ranges.get("changes") or []],
            [_range_in_units(comment) for comment in ranges.get("comments") or []],
        )
        # document-container.ts rotateTrackChangesIdSeeds at bind time: own edits mint ids from the pending seed
        self._inflight_seed = self._ranges.id_seed
        self._pending_seed = generate_id_seed()
        self._ranges.set_id_seed(self._pending_seed)
        self._undo_stack: list[_HistoryStep] = []
        self._redo_stack: list[_HistoryStep] = []
        self._open_group: _HistoryStep | None = None
        self._last_edit_at: float | None = None
        # share-js-doc.ts L201-L208: delete stray carriage returns at load (sent to the server like any edit).
        for row in range(len(self._document.lines)):
            column = self._document.lines[row].find("\r")
            while column != -1:
                self._submit_local_op([{"p": self._document.line_start(row) + column, "d": "\r"}])
                column = self._document.lines[row].find("\r", column)

    # ── Public state ───────────────────────────────────────────────────────

    @property
    def text(self) -> str:
        """Return the display text; the editor must show exactly this."""
        units = self._document.text()
        if self._surrogate_count == 0:
            return units
        return from_units(units)

    @property
    def state(self) -> Literal["saved", "pending", "inflight"]:
        """Return "inflight" while an op awaits its ack, else "pending" if edits wait to be sent, else "saved"."""
        if self._inflight_op is not None:
            return "inflight"
        if self._pending_op is not None:
            return "pending"
        return "saved"

    # ── Local edits ────────────────────────────────────────────────────────

    def local_change(self, change: TextChange) -> None:
        """Record an edit the editor already applied: it joins the pending op and the undo history.

        `change.text` must already have gone through text_encoding.replace_astral (the editor has to show
        what we send); start/end may come in either order, like Textual's replace_range.
        """
        if replace_astral(change.text) != change.text:
            raise ValueError("TextChange.text has a non-BMP character or lone surrogate; apply replace_astral first")
        start, end = sorted((self._offset_of(change.start), self._offset_of(change.end)))
        # The web turns one editor change into a delete then an insert (realtime.ts L281-L299).
        op = []
        if end > start:
            op.append({"p": start, "d": self._document.slice(start, end)})
        if change.text:
            op.append({"p": start, "i": change.text})
        if not op:
            return
        self._submit_local_op(op)
        self._record_undo_step(op)

    def undo(self) -> list[TextChange]:
        """Undo the latest own edit group (transformed through others' edits); return the editor edits."""
        op = _pop_step(self._undo_stack)
        if op is None:
            return []
        # The web marks undo edits with "u" (realtime.ts L283-L298); the ranges tracker uses it.
        undo_op = [{**component, "u": True} for component in _replace_surrogates_in_inserts(op)]
        changes = self._submit_local_op(undo_op)
        _push_step(self._redo_stack, ot.invert(undo_op))
        self._open_group = None
        return changes

    def redo(self) -> list[TextChange]:
        """Redo the latest undone group; return the editor edits."""
        op = _pop_step(self._redo_stack)
        if op is None:
            return []
        redo_op = _replace_surrogates_in_inserts(op)
        changes = self._submit_local_op(redo_op)
        _push_step(self._undo_stack, ot.invert(redo_op))
        self._open_group = None
        return changes

    def take_update(self) -> dict | None:
        """Move the pending op inflight and return its applyOtUpdate payload (Doc.flush, L1356-L1394).

        Returns None while an op is inflight, when nothing is pending, or between mark_disconnected and
        catch_up: one inflight op per doc, as the web.
        """
        if not self._connected or self._inflight_op is not None or self._pending_op is None:
            return None
        self._inflight_op = self._pending_op
        self._pending_op = None
        # The seed our edits minted change ids from travels with them as meta.tc; new edits get a fresh one.
        self._inflight_seed = self._pending_seed
        self._pending_seed = generate_id_seed()
        self._ranges.set_id_seed(self._pending_seed)
        payload = {"doc": self.doc_id, "op": self._inflight_op, "v": self.version}
        if self._last_sent_version is not None:
            payload["lastV"] = self._last_sent_version
        self._last_sent_version = self.version
        if self.track_changes:
            payload["meta"] = {"tc": self._inflight_seed}
        self._inflight_payload = payload
        return dict(payload)

    # ── Server updates ─────────────────────────────────────────────────────

    def on_ack(self, version: int) -> list[TextChange]:
        """Handle otUpdateApplied {v, doc} without "op": our inflight op was applied at `version`.

        Returns editor edits because an ack can fill a version gap and release buffered remote updates.
        Raises ot.OtError("Invalid version from server") on a version mismatch.
        """
        return self._receive({"v": version, "doc": self.doc_id})

    def on_remote(self, update: dict) -> list[TextChange]:
        """Handle otUpdateApplied with "op"; return the editor edits in order (empty while buffered)."""
        return self._receive(update)

    def mark_disconnected(self, old_public_id: str) -> None:
        """Remember a connection id the inflight op may have reached the server from (sharejs.js L982-L992)."""
        self._connected = False
        if self._inflight_op is not None:
            self._inflight_submitted_ids.append(old_public_id)

    def catch_up(self, updates: list[dict], ranges: dict | None = None) -> list[TextChange]:
        """Apply the ops of joinDoc(docId, version) after a reconnect; return the editor edits.

        Like share-js-doc.ts catchUp (L334-L340) each update is processed at our current version, so an op
        whose meta.source is a remembered id acknowledges our inflight op. Unlike it, an update whose own
        "v" is already behind us is skipped: ops are broadcast project-wide, so one can arrive live before
        the joinDoc reply and would otherwise be applied twice. `ranges` (the reply's ranges, texts
        unpacked) replaces ours like document-container.ts catchUpRanges (L998-L1025).
        """
        changes = []
        for update in updates:
            if update.get("v", self.version) < self.version:
                continue
            changes.extend(self._process_update({**update, "v": self.version, "doc": self.doc_id}))
        if ranges is not None:
            self._reset_ranges(ranges)
        self._connected = True
        changes.extend(self._drain_queue())
        return changes

    def retry_payload(self, current_public_id: str) -> dict | None:
        """Return the inflight op's original payload plus dupIfSource (share-js-doc.ts L483-L520), or None.

        The op and v are the ones first sent, so the server transforms it from there; dupIfSource lists
        every connection id it may already have arrived from, so the server acknowledges instead of
        applying it twice.
        """
        if self._inflight_payload is None:
            return None
        return {**self._inflight_payload, "dupIfSource": [current_public_id, *self._inflight_submitted_ids]}

    # ── Positions and ranges for the UI ────────────────────────────────────

    def to_server_position(self, location: Location) -> tuple[int, int]:
        """Return (row, unit column) of a display location, for clientTracking.updatePosition."""
        row = location[0]
        return row, self._offset_of(location) - self._document.line_start(row)

    def from_server_position(self, row: int, unit_column: int) -> Location:
        """Return the display location of a collaborator cursor, clamped into the document (it may be stale)."""
        row = min(max(row, 0), len(self._document.lines) - 1)
        line = self._document.lines[row]
        unit_column = min(max(unit_column, 0), len(line))
        return row, len(from_units(line[:unit_column]))

    @property
    def comments(self) -> list[CommentRange]:
        """Return the comment ranges in display coordinates."""
        result = []
        for comment in self._ranges.comments:
            op = comment["op"]
            result.append(
                CommentRange(
                    id=comment["id"],
                    thread_id=op["t"],
                    start=self._location_of(op["p"]),
                    end=self._location_of(op["p"] + len(op["c"])),
                    text=from_units(op["c"]),
                )
            )
        return result

    @property
    def tracked_changes(self) -> list[TrackedChange]:
        """Return the tracked changes in display coordinates (a delete is zero-width)."""
        result = []
        for change in self._ranges.changes:
            op = change["op"]
            metadata = change.get("metadata") or {}
            if "i" in op:
                kind, text, covered_length = "insert", op["i"], len(op["i"])
            else:
                kind, text, covered_length = "delete", op["d"], 0
            result.append(
                TrackedChange(
                    id=change["id"],
                    kind=kind,
                    start=self._location_of(op["p"]),
                    end=self._location_of(op["p"] + covered_length),
                    text=from_units(text),
                    user_id=metadata.get("user_id"),
                    timestamp=metadata.get("ts"),
                )
            )
        return result

    def remove_tracked_changes(self, change_ids: list[str]) -> None:
        """Drop accepted/rejected tracked changes (accept-changes event)."""
        self._ranges.remove_change_ids(change_ids)

    def remove_comment(self, thread_id: str) -> None:
        """Drop the comments of a deleted thread (delete-thread event)."""
        comments = self._ranges.comments
        comment_ids = [comment["id"] for comment in comments if comment["op"].get("t") == thread_id]
        for comment_id in comment_ids:
            self._ranges.remove_comment_id(comment_id)

    # ── Update processing (sharejs.js Doc._onMessage) ──────────────────────

    def _receive(self, update: dict) -> list[TextChange]:
        """Process an update in version order, buffering one that is ahead (share-js-doc.ts L218-L290)."""
        if self.version > 0 and update["v"] > self.version:
            if not self._queued_updates:
                self.gap_started_at = self.clock()
            self._queued_updates.append(update)
            self._queued_updates.sort(key=lambda queued: queued["v"])
            return []
        changes = self._process_update(update)
        changes.extend(self._drain_queue())
        return changes

    def _drain_queue(self) -> list[TextChange]:
        """Process buffered updates that are no longer ahead of our version."""
        changes = []
        while self._queued_updates and self._queued_updates[0]["v"] <= self.version:
            changes.extend(self._process_update(self._queued_updates.pop(0)))
        if not self._queued_updates:
            self.gap_started_at = None
        return changes

    def _process_update(self, update: dict) -> list[TextChange]:
        """Handle one update at our version: an ack (no op, or our own op echoed) or a remote op (L1125-L1332)."""
        meta = update.get("meta") or {}
        if update.get("op") is None or meta.get("source") in self._inflight_submitted_ids:
            self._acknowledge(update["v"], echoed=update.get("op") is not None)
            return []
        return self._apply_remote_update(update)

    def _acknowledge(self, version: int, echoed: bool) -> None:
        """Retire the inflight op (sharejs.js L1125-L1273)."""
        if not echoed and version < self.version:
            return  # a repeated ack after a resend
        self._inflight_op = None
        self._inflight_payload = None
        self._inflight_submitted_ids.clear()
        if version < self.version:
            return
        if version != self.version:
            raise ot.OtError("Invalid version from server")
        self.version += 1

    def _apply_remote_update(self, update: dict) -> list[TextChange]:
        """Transform a collaborator's op past our unacknowledged ops and apply it (sharejs.js L1274-L1332)."""
        if update["v"] < self.version:
            return []  # duplicate delivery
        if update["doc"] != self.doc_id:
            raise ot.OtError(f"Expected docName '{self.doc_id}' but got {update['doc']}")
        if update["v"] != self.version:
            raise ot.OtError(f"Expected version {self.version} but got {update['v']}")
        op = _op_to_units(update["op"])
        if self._inflight_op is not None:
            self._inflight_op, op = ot.transform_x(self._inflight_op, op)
        if self._pending_op is not None:
            self._pending_op, op = ot.transform_x(self._pending_op, op)
            if not self._pending_op:
                self._pending_op = None  # cancelled out entirely (Overleaf patch, L1311-L1326)
        self.version += 1
        changes = self._apply_op(op)
        self._apply_remote_ranges(op, update.get("meta") or {})
        _transform_history(self._undo_stack, op)
        _transform_history(self._redo_stack, op)
        return changes

    # ── Applying ops ───────────────────────────────────────────────────────

    def _submit_local_op(self, op: list[dict]) -> list[TextChange]:
        """Apply an own op like Doc.submitOp (L1398-L1421): text, pending op, then ranges."""
        changes = self._apply_op(op)
        if self._pending_op is None:
            self._pending_op = op
        else:
            self._pending_op = ot.compose(self._pending_op, op)
        metadata = {"user_id": self.user_id}
        if self.track_changes:
            metadata["tc"] = self._pending_seed
        self._apply_ranges(op, metadata)
        return changes

    def _record_undo_step(self, op: list[dict]) -> None:
        """Push the inverse of a local edit, merging it into the open group when less than 500 ms passed."""
        now = self.clock()
        inverse = ot.invert(op)
        top = self._undo_stack[-1] if self._undo_stack else None
        if top is not None and top is self._open_group and now - self._last_edit_at < UNDO_GROUP_DELAY_S:
            top.op = ot.compose(inverse, top.op)
        else:
            _push_step(self._undo_stack, inverse)
            self._open_group = self._undo_stack[-1]
        self._last_edit_at = now
        self._redo_stack.clear()

    def _apply_op(self, op: list[dict]) -> list[TextChange]:
        """Apply `op` to the snapshot; return the editor edits, each relative to the text after the previous."""
        changes = []
        for component in op:
            change = self._apply_component(component)
            if change is not None:
                changes.append(change)
        return changes

    def _apply_component(self, component: dict) -> TextChange | None:
        """Apply one component and return its editor edit (None for a comment, which leaves text alone).

        Deletes and comments must match the text, with text.apply's error messages (sharejs.js L334-L346).
        """
        position = component["p"]
        if component.get("c") is not None:
            commented = self._document.slice(position, position + len(component["c"]))
            if commented != component["c"]:
                raise ot.OtError(
                    f"Comment component '{component['c']}' does not match commented text '{commented}'"
                )
            return None
        inserted = component.get("i") or ""
        deleted = component.get("d") or ""
        if deleted:
            actual = self._document.slice(position, position + len(deleted))
            if actual != deleted:
                raise ot.OtError(f"Delete component '{deleted}' does not match deleted text '{actual}'")
        elif position > self._document.length():
            # JS would append at the end, but no editor location exists there (CodeMirror throws too).
            raise ot.OtError(f"Insert position {position} is past the end of the document")
        # Locations are taken on the text before the edit, which is what the editor still shows.
        start, end = self._widen_to_whole_characters(position, position + len(deleted))
        start_location = self._location_of(start)
        end_location = self._location_of(end)
        if inserted:
            self._document.insert(position, inserted)
        else:
            self._document.delete(position, len(deleted))
        self._surrogate_count += _count_surrogates(inserted) - _count_surrogates(deleted)
        new_end = end - len(deleted) + len(inserted)
        return TextChange(start_location, end_location, from_units(self._document.slice(start, new_end)))

    def _widen_to_whole_characters(self, start: int, end: int) -> tuple[int, int]:
        """Return [start, end) widened so it does not cut a surrogate pair (the editor shows a pair as one char)."""
        if self._surrogate_count == 0:
            return start, end
        if start > 0 and _splits_surrogate_pair(self._document.slice(start - 1, start + 1)):
            start -= 1
        if end > 0 and _splits_surrogate_pair(self._document.slice(end - 1, end + 1)):
            end += 1
        return start, end

    def _apply_ranges(self, op: list[dict], metadata: dict) -> None:
        """Update tracked changes and comments for every component of an applied op."""
        for component in op:
            self._ranges.apply_op(component, metadata)

    def _apply_remote_ranges(self, op: list[dict], meta: dict) -> None:
        """Update ranges for a collaborator's op, tracked under its meta.tc seed (document-container.ts L971-L996)."""
        metadata = {"user_id": meta.get("user_id")}
        if meta.get("tc") is not None:
            metadata["tc"] = meta["tc"]
        self._apply_ranges(op, metadata)
        if "tc" in metadata:
            # The web restores the pending seed afterwards (L986-L988), which restarts its counter.
            self._ranges.set_id_seed(self._pending_seed)

    def _reset_ranges(self, ranges: dict) -> None:
        """Take the server's ranges and re-apply our unacknowledged ops to them (catchUpRanges, L998-L1025).

        Each batch keeps counting from its own seed; the web re-seeds per component, which would give every
        re-applied tracked change of a batch the same id.
        """
        self._ranges = RangesTracker(
            [_range_in_units(change) for change in ranges.get("changes") or []],
            [_range_in_units(comment) for comment in ranges.get("comments") or []],
        )
        if self._inflight_op is not None:
            metadata = {"user_id": self.user_id}
            if "meta" in self._inflight_payload:
                metadata["tc"] = self._inflight_seed
            self._apply_ranges(self._inflight_op, metadata)
        if self._pending_op is not None:
            metadata = {"user_id": self.user_id}
            if self.track_changes:
                metadata["tc"] = self._pending_seed
            self._apply_ranges(self._pending_op, metadata)
        if self._ranges.id_seed != self._pending_seed:
            self._ranges.set_id_seed(self._pending_seed)

    # ── Location conversion ────────────────────────────────────────────────

    def _offset_of(self, location: Location) -> int:
        """Return the unit offset of a display location; raise ValueError when it is outside the text."""
        row, column = location
        if not 0 <= row < len(self._document.lines):
            raise ValueError(f"row {row} is outside the document")
        line = self._document.lines[row]
        if self._surrogate_count == 0:
            display_length = len(line)
            unit_column = column
        else:
            display_line = from_units(line)
            display_length = len(display_line)
            unit_column = len(to_units(display_line[:column]))
        if not 0 <= column <= display_length:
            raise ValueError(f"column {column} is outside row {row}")
        return self._document.line_start(row) + unit_column

    def _location_of(self, offset: int) -> Location:
        """Return the display location of a unit offset that does not split a surrogate pair."""
        row, unit_column = self._document.position(offset)
        if self._surrogate_count == 0:
            return row, unit_column
        return row, len(from_units(self._document.lines[row][:unit_column]))
