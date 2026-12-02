"""ShareJS text OT type, ported function by function from Overleaf's web client.

Source: services/web/frontend/js/vendor/libs/sharejs.js at overleaf/overleaf@e039ad26 (cited as L<n>).
The document updater's copy (services/document-updater/app/js/sharejs/types/text.js) has the same rules but
rebuilds components as bare {i|d|c, p[, t]}, dropping extra keys; this port keeps the web behaviour.

An op is a list of components applied in order. Positions and lengths count UTF-16 code units, so callers
pass unit strings (see text_encoding):
    {"p": 5, "i": "abc"}               insert "abc" at 5
    {"p": 5, "d": "abc"}               delete "abc" at 5 (must match the text there)
    {"p": 5, "c": "abc", "t": thread}  comment `thread` covering "abc" at 5 (text unchanged)
Extra keys such as the web's undo flag "u": True ride along through transform and compose, like the JS
cloneAndModify (L369-L381).

Used by doc_sync (client) and tests/fake_overleaf (server); no CLI.
Tests: .venv/bin/python -m pytest tests/test_ot.py -q
"""

from typing import Literal

Side = Literal["left", "right"]


class OtError(Exception):
    """An op does not fit the document or a concurrent op, e.g. "Delete component ... does not match ..."."""


def _check_valid_component(component: dict) -> None:
    """Reject a malformed component (checkValidComponent, L279-L294)."""
    position = component.get("p")
    if not isinstance(position, int) or isinstance(position, bool):
        raise OtError("component missing position field")
    has_insert = isinstance(component.get("i"), str)
    has_delete = isinstance(component.get("d"), str)
    has_comment = isinstance(component.get("c"), str)
    # The JS XORs the three flags, so exactly one (or all three) text fields pass.
    if not (has_insert ^ has_delete ^ has_comment):
        raise OtError("component needs an i, d or c field")
    if position < 0:
        raise OtError("position cannot be negative")


def _check_valid_op(op: list[dict]) -> None:
    """Reject an op containing a malformed component (checkValidOp, L296-L322)."""
    for component in op:
        _check_valid_component(component)


def apply(snapshot: str, op: list[dict]) -> str:
    """Return `snapshot` with `op` applied (text.apply, L324-L367).

    Raises OtError when a delete or comment component does not match the text at its position; the server
    reports the same condition to clients as "Delete component does not match".
    """
    _check_valid_op(op)
    for component in op:
        position = component["p"]
        if component.get("i") is not None:
            snapshot = snapshot[:position] + component["i"] + snapshot[position:]
        elif component.get("d") is not None:
            deleted = snapshot[position:position + len(component["d"])]
            if component["d"] != deleted:
                raise OtError(f"Delete component '{component['d']}' does not match deleted text '{deleted}'")
            snapshot = snapshot[:position] + snapshot[position + len(component["d"]):]
        else:
            commented = snapshot[position:position + len(component["c"])]
            if component["c"] != commented:
                raise OtError(
                    f"Comment component '{component['c']}' does not match commented text '{commented}'"
                )
    return snapshot


def append(op: list[dict], component: dict) -> None:
    """Append `component` to `op` in place, merging it into the last component when they touch (L383-L405).

    Empty inserts and deletes are dropped. Components with different undo flags ("u") never merge. The
    stored components are never mutated; a merge replaces the last entry with a new dict.
    """
    if component.get("i") == "" or component.get("d") == "":
        return
    if not op:
        op.append(component)
        return
    last = op[-1]
    same_undo_flag = last.get("u") == component.get("u")
    if (
        last.get("i") is not None
        and component.get("i") is not None
        and last["p"] <= component["p"] <= last["p"] + len(last["i"])
        and same_undo_flag
    ):
        offset = component["p"] - last["p"]
        op[-1] = {**last, "i": last["i"][:offset] + component["i"] + last["i"][offset:]}
    elif (
        last.get("d") is not None
        and component.get("d") is not None
        and component["p"] <= last["p"] <= component["p"] + len(component["d"])
        and same_undo_flag
    ):
        offset = last["p"] - component["p"]
        merged_delete = component["d"][:offset] + last["d"] + component["d"][offset:]
        op[-1] = {**last, "d": merged_delete, "p": component["p"]}
    else:
        op.append(component)


def compose(first: list[dict], second: list[dict]) -> list[dict]:
    """Return one op equivalent to applying `first` then `second` (text.compose, L407-L437)."""
    _check_valid_op(first)
    _check_valid_op(second)
    composed = list(first)
    for component in second:
        append(composed, component)
    return composed


def _transform_position_by_component(position: int, component: dict, insert_after: bool = False) -> int:
    """Return `position` moved by one component (transformPosition, L488-L517).

    An insert exactly at `position` pushes it right only when `insert_after` is true; a delete covering it
    collapses it to the delete's start.
    """
    if component.get("i") is not None:
        if component["p"] < position or (component["p"] == position and insert_after):
            return position + len(component["i"])
        return position
    if component.get("d") is not None:
        if position <= component["p"]:
            return position
        if position <= component["p"] + len(component["d"]):
            return component["p"]
        return position - len(component["d"])
    if component.get("c") is not None:
        return position
    raise OtError("unknown op type")


def transform_position(position: int, op: list[dict], insert_after: bool = False) -> int:
    """Return `position` moved through every component of `op` (text.transformCursor, L519-L550).

    The JS takes a side; insert_after=True is side "right" (stay after text inserted at the position).
    """
    for component in op:
        position = _transform_position_by_component(position, component, insert_after)
    return position


def _remove_overlap(text: str, position: int, other: dict) -> str:
    """Return `text` (located at `position`) without the part the concurrent delete `other` removes.

    Raises OtError when both claim different text in the overlap: the consistency check of the JS
    delete/delete overlap (L585-L610) and comment/delete overlap (L631-L654).
    """
    other_end = other["p"] + len(other["d"])
    remaining = ""
    if position < other["p"]:
        remaining = text[:other["p"] - position]
    if position + len(text) > other_end:
        remaining += text[other_end - position:]
    overlap_start = max(position, other["p"])
    overlap_end = min(position + len(text), other_end)
    ours = text[overlap_start - position:overlap_end - position]
    theirs = other["d"][overlap_start - other["p"]:overlap_end - other["p"]]
    if ours != theirs:
        raise OtError("Delete ops delete different text in the same region of the document")
    return remaining


def _transform_delete(destination: list[dict], component: dict, other: dict) -> None:
    """Append delete `component` transformed against the concurrent `other` (delete branch, L567-L615)."""
    deleted = component["d"]
    position = component["p"]
    if other.get("i") is not None:
        # Split the delete around the inserted text, which must survive.
        if position < other["p"]:
            append(destination, {**component, "d": deleted[:other["p"] - position]})
            deleted = deleted[other["p"] - position:]
        if deleted != "":
            append(destination, {**component, "d": deleted, "p": position + len(other["i"])})
    elif other.get("d") is not None:
        if position >= other["p"] + len(other["d"]):
            append(destination, {**component, "p": position - len(other["d"])})
        elif position + len(deleted) <= other["p"]:
            append(destination, component)
        else:
            # Overlapping deletes: delete only what `other` left behind.
            remaining = _remove_overlap(deleted, position, other)
            if remaining != "":
                new_position = _transform_position_by_component(position, other)
                append(destination, {**component, "d": remaining, "p": new_position})
    elif other.get("c") is not None:
        append(destination, component)
    else:
        raise OtError("unknown op type")


def _transform_comment(destination: list[dict], component: dict, other: dict) -> None:
    """Append comment `component` transformed against the concurrent `other` (comment branch, L616-L660)."""
    commented = component["c"]
    position = component["p"]
    if other.get("i") is not None:
        if position < other["p"] < position + len(commented):
            # Text typed strictly inside the comment becomes part of it.
            offset = other["p"] - position
            grown = commented[:offset] + other["i"] + commented[offset:]
            append(destination, {**component, "c": grown})
        else:
            new_position = _transform_position_by_component(position, other, True)
            append(destination, {**component, "p": new_position})
    elif other.get("d") is not None:
        if position >= other["p"] + len(other["d"]):
            append(destination, {**component, "p": position - len(other["d"])})
        elif position + len(commented) <= other["p"]:
            append(destination, component)
        else:
            # Unlike a delete, a comment survives even when all of its text is gone.
            remaining = _remove_overlap(commented, position, other)
            new_position = _transform_position_by_component(position, other)
            append(destination, {**component, "c": remaining, "p": new_position})
    elif other.get("c") is not None:
        append(destination, component)
    else:
        raise OtError("unknown op type")


def _transform_component(destination: list[dict], component: dict, other: dict, side: Side) -> list[dict]:
    """Append `component` transformed against the concurrent component `other` (transformComponent, L552-L663).

    `side` breaks ties between inserts at the same position: "left" stays before the other insert.
    """
    _check_valid_component(component)
    _check_valid_component(other)
    if component.get("i") is not None:
        new_position = _transform_position_by_component(component["p"], other, side == "right")
        append(destination, {**component, "p": new_position})
    elif component.get("d") is not None:
        _transform_delete(destination, component, other)
    else:
        _transform_comment(destination, component, other)
    return destination


def transform_x(left: list[dict], right: list[dict]) -> tuple[list[dict], list[dict]]:
    """Transform two concurrent ops against each other (bootstrapTransform's transformX, L61-L203).

    Returns (left', right'): left' applies after `right`, right' applies after `left`, and both orders give
    the same text. Inserts at the same position put `left`'s text first. Clients call it as
    (own unacknowledged op, server op), exactly like the web Doc._xf (L956-L963).
    """
    _check_valid_op(left)
    _check_valid_op(right)
    new_right = []
    for right_component in right:
        new_left = []
        index = 0
        while index < len(left):
            next_right = []
            _transform_component(new_left, left[index], right_component, "left")
            _transform_component(next_right, right_component, left[index], "right")
            index += 1
            if len(next_right) == 1:
                right_component = next_right[0]
            elif len(next_right) == 0:
                # `right_component` vanished: the rest of `left` passes through unchanged.
                for left_component in left[index:]:
                    append(new_left, left_component)
                right_component = None
                break
            else:
                # `right_component` was split in two: transform the rest of `left` against both pieces.
                left_rest, right_rest = transform_x(left[index:], next_right)
                for left_component in left_rest:
                    append(new_left, left_component)
                for piece in right_rest:
                    append(new_right, piece)
                right_component = None
                break
        if right_component is not None:
            append(new_right, right_component)
        left = new_left
    return left, new_right


def transform(op: list[dict], other: list[dict], side: Side) -> list[dict]:
    """Return `op` transformed to apply after the concurrent `other` (bootstrapTransform's transform, L205-L244).

    The server transforms an incoming op with side "left" against every op applied since its version
    (services/document-updater/app/js/sharejs/server/model.js L187).
    """
    if side not in ("left", "right"):
        raise ValueError("side must be 'left' or 'right'")
    if not other:
        return op
    if len(op) == 1 and len(other) == 1:
        return _transform_component([], op[0], other[0], side)
    if side == "left":
        return transform_x(op, other)[0]
    return transform_x(other, op)[1]


def invert(op: list[dict]) -> list[dict]:
    """Return the op that undoes `op` (text.invert, L665-L679).

    Like the JS, the result carries only "p" and "i"/"d" (no undo flag). The JS turns a comment into an
    invalid component; here a comment raises OtError instead.
    """
    inverted = []
    for component in reversed(op):
        if component.get("i") is not None:
            inverted.append({"d": component["i"], "p": component["p"]})
        elif component.get("d") is not None:
            inverted.append({"i": component["d"], "p": component["p"]})
        else:
            raise OtError("comment components cannot be inverted")
    return inverted
