"""Python port of Overleaf's track-changes / comment range tracker.

Source: github.com/overleaf/overleaf `libraries/ranges-tracker/index.cjs` (branch main, fetched 2026-12-03).
"index.cjs:L-M" in docstrings refers to lines of that file. Behaviour is kept identical so that change ids,
positions and merge decisions match what the browser and the document-updater compute for the same ops.

Inputs : joinDoc ranges (`changes`, `comments`) already decoded to unit strings, then every op component
         applied to the document, in order, through `RangesTracker.apply_op`.
Outputs: the updated `changes` / `comments` lists (mutated in place, like upstream).
All positions (`p`) and lengths are unit-string indices (UTF-16 code units), see the interface contract.

Data shapes (same as Overleaf JSON):
    change  = {"id": str, "op": {"p": int, "i": str} | {"p": int, "d": str}, "metadata": {"user_id", "ts"}}
    comment = {"id": str, "op": {"p": int, "c": str, "t": str}, "metadata"?: {...}}
Timestamps (`metadata["ts"]`) are ISO-8601 strings, which is what JS `Date` values become in JSON.

Track-changes rules (index.cjs:1-35, consistent with Word):
  * text inserted at a tracked delete goes to the left of the delete;
  * deleting tracked-inserted text only shrinks the insert, it creates no delete marker;
  * deletes touching or overlapping other tracked deletes are merged;
  * an insert by another user inside a tracked insert splits that insert in two.

Run the tests: .venv/bin/python -m pytest tests/test_ranges_tracker.py -q
"""

import random
import time
from datetime import datetime, timezone

# Id layout (index.cjs:73-99): 18 hex chars of a Mongo-ObjectId-like seed + 6 hex chars of a per-seed counter.
TIMESTAMP_HEX_DIGITS = 8
MACHINE_HEX_DIGITS = 6
PROCESS_HEX_DIGITS = 4
INCREMENT_HEX_DIGITS = 6
MACHINE_ID_LIMIT = 16777216  # 2**24, index.cjs:77
PROCESS_ID_LIMIT = 32767  # index.cjs:76


class RangesError(Exception):
    """Ranges no longer match the document text (upstream throws a plain Error)."""


def generate_id_seed() -> str:
    """Return a fresh 18-hex-char id seed: seconds timestamp + random machine + random pid (index.cjs:73-87)."""
    process_id = random.randrange(PROCESS_ID_LIMIT)
    machine_id = random.randrange(MACHINE_ID_LIMIT)
    timestamp_s = int(time.time())
    # Zero-padding mirrors the '00000000'.substr(...) padding upstream; neither side truncates.
    return (
        f"{timestamp_s:0{TIMESTAMP_HEX_DIGITS}x}"
        f"{machine_id:0{MACHINE_HEX_DIGITS}x}"
        f"{process_id:0{PROCESS_HEX_DIGITS}x}"
    )


def generate_id() -> str:
    """Return a one-off id: a fresh seed with increment 1 (index.cjs:89-91)."""
    return generate_id_seed() + "000001"


def current_timestamp() -> str:
    """Return now as a JS `Date.toISOString()` string, e.g. 2024-01-01T00:00:00.000Z."""
    now = datetime.now(timezone.utc)
    return now.strftime("%Y-%m-%dT%H:%M:%S.") + f"{now.microsecond // 1000:03d}Z"


def pick_timestamp(old_metadata: dict, new_metadata: dict) -> str | None:
    """Return the earlier of two metadata timestamps, ignoring missing ones (index.cjs:797-806)."""
    old_ts = old_metadata.get("ts")
    new_ts = new_metadata.get("ts")
    # Missing values must not count as 1970-01-01 in the comparison.
    if old_ts is None:
        return new_ts
    if new_ts is None:
        return old_ts
    if datetime.fromisoformat(old_ts) < datetime.fromisoformat(new_ts):
        return old_ts
    return new_ts


def is_insert(op: dict) -> bool:
    return "i" in op


def is_delete(op: dict) -> bool:
    return "d" in op


def change_sort_key(change: dict) -> tuple[int, int]:
    """Order changes by offset, deletes before inserts at the same offset (comparator at index.cjs:651-662).

    Python's sort is stable like JS Array.sort, and this key ties exactly where the upstream comparator
    returns 0, so the resulting order is the same.
    """
    kind_rank = 1 if is_insert(change["op"]) else 0
    return (change["op"]["p"], kind_rank)


def modification_sort_key(modification: dict) -> tuple[int, int]:
    """Order delete-op modifications by descending offset, deletes first at equal offset (index.cjs:675-686).

    Deleting first matters: inserting first would change the text the delete must match.
    """
    kind_rank = 1 if is_insert(modification) else 0
    return (-modification["p"], kind_rank)


def apply_op_modifications(content: str, modifications: list[dict]) -> str:
    """Apply in-op inserts/deletes (offsets relative to `content`) from right to left (index.cjs:672-709)."""
    modifications.sort(key=modification_sort_key)
    for modification in modifications:
        position = modification["p"]
        if is_insert(modification):
            content = content[:position] + modification["i"] + content[position:]
            continue
        deleted_text = modification["d"]
        if content[position : position + len(deleted_text)] != deleted_text:
            raise RangesError("deletion does not match text in document")
        content = content[:position] + content[position + len(deleted_text) :]
    return content


class RangesTracker:
    """Tracked changes and comments of one document, kept in step with every op applied to it.

    Port of the `RangesTracker` class (index.cjs:37-795). Differences from upstream, all at the API edge:
      * tracking is chosen per `apply_op` call by the "tc" seed in its metadata instead of a mutable
        `track_changes` flag (see `apply_op`);
      * the dirty-state bookkeeping (`_markAsDirty`, `getDirtyState`, `resetDirtyState`) is not ported:
        it only feeds Overleaf's UI diffing; callers here re-read `changes` / `comments`;
      * `applyOps`, `removeChangeId` and `getTrackedDeletesLength` are not ported (no caller).
    """

    def __init__(self, changes: list[dict] | None = None, comments: list[dict] | None = None):
        """Wrap the joinDoc ranges; the lists are used (and mutated) in place, as upstream (index.cjs:38-62)."""
        self.changes: list[dict] = changes if changes is not None else []
        self.comments: list[dict] = comments if comments is not None else []
        self.id_seed = generate_id_seed()
        self.id_increment = 0

    # ── Ids ────────────────────────────────────────────────────────────────

    def set_id_seed(self, seed: str) -> None:
        """Mint subsequent ids from `seed`, restarting the counter (index.cjs:68-71)."""
        self.id_seed = seed
        self.id_increment = 0

    def new_id(self) -> str:
        """Return the next id from the current seed: seed + 6-hex-digit counter, starting at 1 (index.cjs:93-99)."""
        self.id_increment += 1
        return f"{self.id_seed}{self.id_increment:0{INCREMENT_HEX_DIGITS}x}"

    # ── Lookups and removal ────────────────────────────────────────────────

    def get_comment(self, comment_id: str | None) -> dict | None:
        """Return the first comment with this id, or None (index.cjs:101-110)."""
        for comment in self.comments:
            if comment["id"] == comment_id:
                return comment
        return None

    def remove_comment_id(self, comment_id: str) -> None:
        """Drop every comment with this id (resolve/delete thread); no-op when absent (index.cjs:112-119)."""
        self.comments = [comment for comment in self.comments if comment["id"] != comment_id]

    def move_comment_id(self, comment_id: str, position: int, text: str) -> None:
        """Re-anchor every comment with this id to `text` at `position` (index.cjs:121-129)."""
        for comment in self.comments:
            if comment["id"] == comment_id:
                comment["op"]["p"] = position
                comment["op"]["c"] = text

    def get_change(self, change_id: str) -> dict | None:
        """Return the first change with this id, or None (index.cjs:131-140)."""
        for change in self.changes:
            if change["id"] == change_id:
                return change
        return None

    def get_changes(self, change_ids: list[str]) -> list[dict]:
        """Return all changes whose id is listed, in document order (index.cjs:142-145)."""
        wanted_ids = set(change_ids)
        return [change for change in self.changes if change["id"] in wanted_ids]

    def remove_change_ids(self, change_ids: list[str]) -> None:
        """Drop every change whose id is listed (accept/reject), duplicated ids included (index.cjs:151-167)."""
        removed_ids = set(change_ids)
        self.changes = [change for change in self.changes if change["id"] not in removed_ids]

    def validate(self, text: str) -> None:
        """Raise RangesError unless every tracked insert and comment matches `text` (index.cjs:169-185).

        `text` is the whole document as a unit string (lines joined with "\\n").
        """
        for change in self.changes:
            op = change["op"]
            if is_insert(op) and text[op["p"] : op["p"] + len(op["i"])] != op["i"]:
                raise RangesError("insertion does not match text in document")
        for comment in self.comments:
            op = comment["op"]
            if text[op["p"] : op["p"] + len(op["c"])] != op["c"]:
                raise RangesError("comment does not match text in document")

    # ── Applying ops ───────────────────────────────────────────────────────

    def apply_op(self, component: dict, metadata: dict | None = None) -> None:
        """Update ranges for one op component that was just applied to the text (index.cjs:187-206).

        `metadata`: {"user_id", "ts"?: ISO string, "tc"?: 18-hex seed}. A missing ts becomes "now", like
        upstream's `new Date()`. The component is tracked iff "tc" is present; this replaces upstream's
        `track_changes` flag, which the document-updater (RangesManager.js:52-56) and the browser
        (document-container.ts:971-982) both set from `meta.tc` per update. When the seed differs from
        the current one the counter restarts (`setIdSeed`); a repeated seed keeps counting, so the
        components of one update get seed+000001, seed+000002, ... "tc" is not stored in change metadata.
        A component may carry "u": True (undo), which lets an insert reject a tracked delete.
        """
        # Upstream mutates the caller's metadata object; copy so callers can reuse theirs.
        metadata = dict(metadata) if metadata is not None else {}
        tracking = "tc" in metadata
        if tracking:
            seed = metadata.pop("tc")
            if seed != self.id_seed:
                self.set_id_seed(seed)
        if metadata.get("ts") is None:
            metadata["ts"] = current_timestamp()

        if is_insert(component):
            self._apply_insert_to_changes(component, metadata, tracking)
            self._apply_insert_to_comments(component)
        elif is_delete(component):
            self._apply_delete_to_changes(component, metadata, tracking)
            self._apply_delete_to_comments(component)
        elif "c" in component:
            self._add_comment(component, metadata)
        else:
            raise RangesError(f"unknown op type: {component!r}")

    # ── Comments ───────────────────────────────────────────────────────────

    def _add_comment(self, op: dict, metadata: dict) -> None:
        """Add a comment range, or move it if a comment with this thread id exists (index.cjs:217-237)."""
        if self.get_comment(op.get("t")) is not None:
            self.move_comment_id(op["t"], op["p"], op["c"])
            return
        comment = {
            "id": op.get("t") or self.new_id(),
            # Copy the fields because the stored op is modified in place by later ops.
            "op": {"c": op["c"], "p": op["p"], "t": op.get("t")},
            "metadata": metadata,
        }
        self.comments.append(comment)

    def _apply_insert_to_comments(self, op: dict) -> None:
        """Shift comments after the insert; grow comments the insert lands strictly inside (index.cjs:239-253)."""
        for comment in self.comments:
            comment_op = comment["op"]
            if op["p"] <= comment_op["p"]:
                # Inserting at the comment start pushes the comment right rather than growing it.
                comment_op["p"] += len(op["i"])
            elif op["p"] < comment_op["p"] + len(comment_op["c"]):
                offset = op["p"] - comment_op["p"]
                comment_op["c"] = comment_op["c"][:offset] + op["i"] + comment_op["c"][offset:]

    def _apply_delete_to_comments(self, op: dict) -> None:
        """Shift comments after the delete; cut the deleted part out of overlapping comments (index.cjs:255-301)."""
        op_start = op["p"]
        op_length = len(op["d"])
        op_end = op_start + op_length
        for comment in self.comments:
            comment_op = comment["op"]
            comment_start = comment_op["p"]
            comment_end = comment_start + len(comment_op["c"])

            # Delete fully before the comment: shift it left.
            if op_end <= comment_start:
                comment_op["p"] -= op_length
                continue
            # Delete fully after the comment: nothing to do.
            if op_start >= comment_end:
                continue

            # Overlap: keep the comment text outside the deleted span.
            remaining_before = ""
            if op_start > comment_start:
                remaining_before = comment_op["c"][: op_start - comment_start]
            remaining_after = ""
            if op_end < comment_end:
                remaining_after = comment_op["c"][op_end - comment_start :]

            # The deleted text must equal the comment text it overlaps, else ranges are out of sync.
            deleted_comment = comment_op["c"][len(remaining_before) : len(comment_op["c"]) - len(remaining_after)]
            offset = max(0, comment_start - op_start)
            deleted_op_content = op["d"][offset : offset + len(deleted_comment)]
            if deleted_comment != deleted_op_content:
                raise RangesError("deleted content does not match comment content")

            comment_op["p"] = min(comment_start, op_start)
            comment_op["c"] = remaining_before + remaining_after

    # ── Tracked changes: inserts ───────────────────────────────────────────

    def _apply_insert_to_changes(self, op: dict, metadata: dict, tracking: bool) -> None:
        """Shift, reject, merge into, or split existing changes for an insert (index.cjs:303-480).

        An undo insert ("u") whose text starts a tracked delete at the same position rejects that much
        of the delete instead of becoming a tracked insert.
        """
        op_start = op["p"]
        op_length = len(op["i"])
        undoing = bool(op.get("u"))

        already_merged = False
        previous_change = None
        remove_changes: list[dict] = []
        new_changes: list[dict] = []
        tracked_deletes_at_op_position: list[dict] = []

        for index, change in enumerate(self.changes):
            change_op = change["op"]

            if is_delete(change_op) and op_start < change_op["p"]:
                # Delete after the insert: shift it right.
                change_op["p"] += op_length
            elif is_delete(change_op) and op_start == change_op["p"]:
                deleted_text = change_op["d"]
                can_reject = (
                    not already_merged
                    and undoing
                    and len(deleted_text) >= op_length
                    and deleted_text[:op_length] == op["i"]
                )
                if can_reject:
                    # The undo re-inserts deleted text: shrink the tracked delete from its start.
                    change_op["d"] = deleted_text[op_length:]
                    change_op["p"] += op_length
                    if change_op["d"] == "":
                        remove_changes.append(change)
                    already_merged = True
                    # Deletes at this position seen earlier were moved past the insert; move them back
                    # so they stay before the rejected text (index.cjs:344-349).
                    for tracked_delete in tracked_deletes_at_op_position:
                        tracked_delete["op"]["p"] -= op_length
                else:
                    # Not rejecting: the insert goes to the left of the delete.
                    change_op["p"] += op_length
                    if not already_merged:
                        tracked_deletes_at_op_position.append(change)
            elif is_insert(change_op):
                next_change = self.changes[index + 1] if index + 1 < len(self.changes) else None
                merged = self._apply_insert_to_tracked_insert(
                    op, metadata, tracking, change, previous_change, next_change, already_merged, new_changes
                )
                already_merged = already_merged or merged

            previous_change = change

        # Record the insert itself unless it was merged into an existing insert or rejected a delete.
        if tracking and not already_merged:
            self._add_op(op, metadata)
        for new_change in new_changes:
            self._add_op(new_change["op"], new_change["metadata"])
        for change in remove_changes:
            self._remove_change(change)

    def _apply_insert_to_tracked_insert(
        self,
        op: dict,
        metadata: dict,
        tracking: bool,
        change: dict,
        previous_change: dict | None,
        next_change: dict | None,
        already_merged: bool,
        new_changes: list[dict],
    ) -> bool:
        """Merge the insert into, shift, or split one existing tracked insert (index.cjs:364-460).

        Returns True when the insert was merged into `change`. A split appends the right half to
        `new_changes` (added after the scan so list indexes stay valid).
        """
        op_start = op["p"]
        op_length = len(op["i"])
        op_end = op_start + op_length
        undoing = bool(op.get("u"))
        change_start = change["op"]["p"]
        change_end = change_start + len(change["op"]["i"])
        is_change_overlapping = change_start <= op_start <= change_end
        # Only merge inserts from the same user. `.get` mirrors JS `undefined === undefined`.
        is_same_user = metadata.get("user_id") == change["metadata"].get("user_id")

        # An undo insert right at the end of this insert that cancels the next tracked delete must
        # only cancel that delete, not extend this insert (index.cjs:373-388).
        is_op_adjacent_to_next_delete = (
            next_change is not None
            and is_delete(next_change["op"])
            and op_start == change_end
            and next_change["op"]["p"] == op_start
        )
        will_op_cancel_next_delete = (
            undoing and is_op_adjacent_to_next_delete and next_change["op"]["d"][:op_length] == op["i"]
        )
        # A tracked delete at the start of this insert (already shifted to op_end) partitions the two
        # inserts, so they must not merge (index.cjs:390-408).
        is_insert_blocked_by_delete = (
            previous_change is not None and is_delete(previous_change["op"]) and previous_change["op"]["p"] == op_end
        )

        can_merge = (
            tracking
            and is_change_overlapping
            and not is_insert_blocked_by_delete
            and not already_merged
            and not will_op_cancel_next_delete
            and is_same_user
        )
        if can_merge:
            # Overlapping or touching an insert by the same user: grow that insert.
            offset = op_start - change_start
            change["op"]["i"] = change["op"]["i"][:offset] + op["i"] + change["op"]["i"][offset:]
            change["metadata"]["ts"] = pick_timestamp(change["metadata"], metadata)
            return True

        if op_start <= change_start:
            # Fully before (or touching but blocked by a delete): shift the insert right.
            change["op"]["p"] += op_length
            return False

        if (not is_same_user or not tracking) and change_start < op_start < change_end:
            # Inside another user's insert (or untracked): split it around the new text.
            offset = op_start - change_start
            after_content = change["op"]["i"][offset:]
            change["op"]["i"] = change["op"]["i"][:offset]
            new_changes.append(
                {
                    "op": {"i": after_content, "p": change_start + offset + op_length},
                    "metadata": dict(change["metadata"]),
                }
            )
        return False

    # ── Tracked changes: deletes ───────────────────────────────────────────

    def _apply_delete_to_changes(self, op: dict, metadata: dict, tracking: bool) -> None:
        """Shift, shrink, or absorb existing changes for a delete; track what is left of it (index.cjs:482-638).

        Where the delete overlaps tracked inserts the two cancel out; when tracking, tracked deletes it
        touches are folded into the new delete. Edits to the delete text are collected first and applied
        after the scan so offsets stay valid.
        """
        op_start = op["p"]
        op_length = len(op["d"])
        op_end = op_start + op_length
        remove_changes: list[dict] = []
        op_modifications: list[dict] = []

        for change in self.changes:
            change_op = change["op"]
            if is_insert(change_op):
                modification = self._apply_delete_to_tracked_insert(op, change, remove_changes)
                if modification is not None:
                    op_modifications.append(modification)
                continue

            change_start = change_op["p"]
            # When tracking, a delete touching this one is merged below, so only shift strictly-after ones.
            if op_end < change_start or (not tracking and op_end == change_start):
                change_op["p"] -= op_length
            elif op_start <= change_start <= op_end:
                if tracking:
                    # Fold the old deleted text into the new delete and drop the old change.
                    op_modifications.append({"i": change_op["d"], "p": change_start - op_start})
                    remove_changes.append(change)
                else:
                    change_op["p"] = op_start

        # Copy rather than modify: the original op is still applied to comments.
        new_op = {"p": op_start, "d": apply_op_modifications(op["d"], op_modifications)}

        for change in remove_changes:
            # Reuse a removed tracked delete for the merged delete instead of replacing it, which
            # upstream does to avoid UI flicker; it keeps that change's id (index.cjs:599-616).
            can_reuse = (
                len(new_op["d"]) > 0
                and is_delete(change["op"])
                and new_op["p"] <= change["op"]["p"] <= new_op["p"] + len(new_op["d"])
            )
            if can_reuse:
                change["op"]["p"] = new_op["p"]
                change["op"]["d"] = new_op["d"]
                change["metadata"] = metadata
                new_op["d"] = ""
            else:
                self._remove_change(change)

        if tracking and len(new_op["d"]) > 0:
            self._add_op(new_op, metadata)
        else:
            # Deleting an insert between two inserts of one user leaves them adjacent: re-merge them.
            for change in self._scan_and_merge_adjacent_updates():
                self._remove_change(change)

    def _apply_delete_to_tracked_insert(self, op: dict, change: dict, remove_changes: list[dict]) -> dict | None:
        """Shift or cut one tracked insert for a delete (index.cjs:496-563).

        Returns the in-op modification ({"d", "p"} relative to the delete text) that removes the
        overlapped part from the delete, or None when nothing overlaps.
        """
        op_start = op["p"]
        op_length = len(op["d"])
        op_end = op_start + op_length
        change_start = change["op"]["p"]
        change_end = change_start + len(change["op"]["i"])

        if op_end <= change_start:
            # Insert after the delete: shift it left.
            change["op"]["p"] -= op_length
            return None
        if op_start >= change_end:
            # Insert before the delete: nothing to do.
            return None

        # Overlap: the insert keeps what lies outside the delete, the delete keeps what lies outside the insert.
        if op_start >= change_start:
            delete_remaining_before = ""
            insert_remaining_before = change["op"]["i"][: op_start - change_start]
        else:
            delete_remaining_before = op["d"][: change_start - op_start]
            insert_remaining_before = ""
        if op_end <= change_end:
            delete_remaining_after = ""
            insert_remaining_after = change["op"]["i"][op_end - change_start :]
        else:
            delete_remaining_after = op["d"][change_end - op_start :]
            insert_remaining_after = ""

        insert_remaining = insert_remaining_before + insert_remaining_after
        if len(insert_remaining) > 0:
            change["op"]["i"] = insert_remaining
            change["op"]["p"] = min(change_start, op_start)
        else:
            remove_changes.append(change)

        # Remove the middle of the delete text that cancelled against the insert.
        removed_start = len(delete_remaining_before)
        removed_length = op_length - len(delete_remaining_before) - len(delete_remaining_after)
        removed_text = op["d"][removed_start : removed_start + removed_length]
        if len(removed_text) == 0:
            return None
        return {"d": removed_text, "p": removed_start}

    # ── Change list maintenance ────────────────────────────────────────────

    def _add_op(self, op: dict, metadata: dict) -> None:
        """Store a new tracked change with a fresh id and keep the list sorted (index.cjs:640-665)."""
        # Shallow copies, as upstream `_clone`: the stored op is modified in place by later ops.
        change = {"id": self.new_id(), "op": dict(op), "metadata": dict(metadata)}
        self.changes.append(change)
        self.changes.sort(key=change_sort_key)

    def _remove_change(self, change: dict) -> None:
        """Remove this exact change object; other changes with the same id stay (index.cjs:667-670)."""
        self.changes = [existing for existing in self.changes if existing is not change]

    def _scan_and_merge_adjacent_updates(self) -> list[dict]:
        """Merge adjacent same-user inserts and same-position deletes; return the absorbed changes (index.cjs:711-752).

        Quirk kept from upstream: `previous_change` only advances in the final branch, so after two
        inserts that cannot merge it stays on the earlier one.
        """
        previous_change = None
        absorbed_changes: list[dict] = []
        for change in self.changes:
            both_inserts = previous_change is not None and is_insert(previous_change["op"]) and is_insert(change["op"])
            same_position_deletes = (
                previous_change is not None
                and is_delete(previous_change["op"])
                and is_delete(change["op"])
                and previous_change["op"]["p"] == change["op"]["p"]
            )
            if both_inserts:
                previous_end = previous_change["op"]["p"] + len(previous_change["op"]["i"])
                same_user = previous_change["metadata"].get("user_id") == change["metadata"].get("user_id")
                if previous_end == change["op"]["p"] and same_user:
                    absorbed_changes.append(change)
                    previous_change["op"]["i"] += change["op"]["i"]
                    previous_change["metadata"]["ts"] = pick_timestamp(previous_change["metadata"], change["metadata"])
            elif same_position_deletes:
                previous_change["op"]["d"] += change["op"]["d"]
                absorbed_changes.append(change)
            else:
                previous_change = change
        return absorbed_changes
