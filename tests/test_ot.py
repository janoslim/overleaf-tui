"""Tests for overleaf_tui.ot, the port of the ShareJS text type.

The expected values in the vector tables were produced by running the same calls through the text type
inside Overleaf's services/web/frontend/js/vendor/libs/sharejs.js (overleaf/overleaf@e039ad26) under node.
Run: .venv/bin/python -m pytest tests/test_ot.py -q
"""

import random

import pytest

from overleaf_tui import ot

RANDOM_SEED = 20261203
RANDOM_CASES = 3000
# Unit-string tokens: the emoji is stored as its two surrogate units, as in a real unit string.
UNIT_TOKENS = ["a", "b", "\n", "가", "\ud83d\ude00"]

# (left, right, expected left', expected right') from sharejs.js transformX.
TRANSFORM_X_VECTORS = [
    # Inserts at the same position: the left (client) text goes first.
    ([{"p": 1, "i": "a"}], [{"p": 1, "i": "b"}], [{"p": 1, "i": "a"}], [{"p": 2, "i": "b"}]),
    # A delete is split around text inserted inside it.
    (
        [{"p": 1, "d": "bcde"}],
        [{"p": 3, "i": "XY"}],
        [{"p": 1, "d": "bc"}, {"p": 3, "d": "de"}],
        [{"p": 1, "i": "XY"}],
    ),
    # Overlapping deletes keep only what the other side left.
    ([{"p": 1, "d": "bcd"}], [{"p": 2, "d": "cde"}], [{"p": 1, "d": "b"}], [{"p": 1, "d": "e"}]),
    ([{"p": 1, "d": "bc"}], [{"p": 0, "d": "abcd"}], [], [{"p": 0, "d": "ad"}]),
    # A comment grows with text typed inside it, moves for text typed at its start, survives full deletion.
    (
        [{"p": 2, "c": "cdef", "t": "t1"}],
        [{"p": 4, "i": "XX"}],
        [{"p": 2, "c": "cdXXef", "t": "t1"}],
        [{"p": 4, "i": "XX"}],
    ),
    (
        [{"p": 2, "c": "cdef", "t": "t1"}],
        [{"p": 2, "i": "XX"}],
        [{"p": 4, "c": "cdef", "t": "t1"}],
        [{"p": 2, "i": "XX"}],
    ),
    (
        [{"p": 2, "c": "cdef", "t": "t1"}],
        [{"p": 0, "d": "abcdefg"}],
        [{"p": 0, "c": "", "t": "t1"}],
        [{"p": 0, "d": "abcdefg"}],
    ),
    (
        [{"p": 2, "c": "cdef", "t": "t1"}],
        [{"p": 4, "d": "efgh"}],
        [{"p": 2, "c": "cd", "t": "t1"}],
        [{"p": 4, "d": "efgh"}],
    ),
    # Multi-component ops where a right component splits and transformX recurses.
    (
        [{"p": 2, "i": "X"}, {"p": 6, "i": "Y"}],
        [{"p": 0, "d": "abcdefgh"}, {"p": 0, "i": "Z"}],
        [{"p": 0, "i": "XY"}],
        [{"p": 0, "d": "ab"}, {"p": 1, "d": "cde"}, {"p": 2, "d": "fgh"}, {"p": 2, "i": "Z"}],
    ),
    (
        [{"p": 0, "d": "ab"}, {"p": 3, "i": "Q"}],
        [{"p": 1, "i": "M"}, {"p": 4, "d": "e"}],
        [{"p": 0, "d": "a"}, {"p": 1, "d": "b"}, {"p": 3, "i": "Q"}],
        [{"p": 0, "i": "M"}, {"p": 2, "d": "e"}],
    ),
]

# (first, second, expected) from sharejs.js compose; the undo flag "u" blocks merging.
COMPOSE_VECTORS = [
    ([{"p": 0, "i": "ab"}], [{"p": 2, "i": "c"}], [{"p": 0, "i": "abc"}]),
    ([{"p": 0, "i": "ab"}], [{"p": 2, "i": "c", "u": True}], [{"p": 0, "i": "ab"}, {"p": 2, "i": "c", "u": True}]),
    ([{"p": 3, "d": "d"}], [{"p": 2, "d": "c"}], [{"p": 2, "d": "cd"}]),
    ([{"p": 3, "d": "d"}], [{"p": 2, "d": "c", "u": True}], [{"p": 3, "d": "d"}, {"p": 2, "d": "c", "u": True}]),
    ([{"p": 0, "i": "abc"}], [{"p": 1, "d": "b"}], [{"p": 0, "i": "abc"}, {"p": 1, "d": "b"}]),
]


@pytest.mark.parametrize(("left", "right", "expected_left", "expected_right"), TRANSFORM_X_VECTORS)
def test_transform_x_matches_sharejs(left, right, expected_left, expected_right):
    assert ot.transform_x(left, right) == (expected_left, expected_right)


def test_transform_side_breaks_insert_ties():
    op = [{"p": 1, "i": "a"}]
    other = [{"p": 1, "i": "b"}]
    assert ot.transform(op, other, "left") == [{"p": 1, "i": "a"}]
    assert ot.transform(op, other, "right") == [{"p": 2, "i": "a"}]
    with pytest.raises(ValueError):
        ot.transform(op, other, "middle")


def test_overlapping_deletes_of_different_text_raise():
    with pytest.raises(ot.OtError, match="Delete ops delete different text in the same region"):
        ot.transform_x([{"p": 1, "d": "bcd"}], [{"p": 2, "d": "XYZ"}])


@pytest.mark.parametrize(("first", "second", "expected"), COMPOSE_VECTORS)
def test_compose_matches_sharejs(first, second, expected):
    assert ot.compose(first, second) == expected


def test_apply_and_mismatch_errors_match_sharejs():
    op = [{"p": 1, "d": "bc"}, {"p": 1, "i": "XY"}, {"p": 0, "c": "aX", "t": "t"}]
    assert ot.apply("abcdef", op) == "aXYdef"
    with pytest.raises(ot.OtError, match="^Delete component 'bd' does not match deleted text 'bc'$"):
        ot.apply("abcdef", [{"p": 1, "d": "bd"}])
    with pytest.raises(ot.OtError, match="^Comment component 'bd' does not match commented text 'bc'$"):
        ot.apply("abcdef", [{"p": 1, "c": "bd", "t": "t"}])


@pytest.mark.parametrize(
    ("op", "message"),
    [
        ([{"p": -1, "i": "x"}], "position cannot be negative"),
        ([{"i": "x"}], "component missing position field"),
        ([{"p": 0}], "component needs an i, d or c field"),
    ],
)
def test_malformed_components_are_rejected(op, message):
    with pytest.raises(ot.OtError, match=message):
        ot.apply("abc", op)


def test_invert_drops_undo_flag_and_rejects_comments():
    assert ot.invert([{"p": 1, "i": "ab", "u": True}, {"p": 0, "d": "x"}]) == [
        {"i": "x", "p": 0},
        {"d": "ab", "p": 1},
    ]
    with pytest.raises(ot.OtError):
        ot.invert([{"p": 0, "c": "a", "t": "t"}])


def test_transform_position_matches_sharejs_transform_cursor():
    assert ot.transform_position(3, [{"p": 3, "i": "ab"}]) == 3
    assert ot.transform_position(3, [{"p": 3, "i": "ab"}], insert_after=True) == 5
    assert ot.transform_position(3, [{"p": 1, "d": "bcd"}]) == 1
    assert ot.transform_position(6, [{"p": 1, "d": "bcd"}]) == 3


def random_text(rng: random.Random) -> str:
    """Return 1-4 random tokens as a unit string."""
    return "".join(rng.choice(UNIT_TOKENS) for _ in range(rng.randint(1, 4)))


def random_op(rng: random.Random, snapshot: str, with_comments: bool) -> list[dict]:
    """Return an op of 1-3 random components valid on `snapshot`."""
    op = []
    for _ in range(rng.randint(1, 3)):
        kinds = ["i", "d", "c"] if with_comments else ["i", "d"]
        kind = rng.choice(kinds)
        if kind == "i" or not snapshot:
            component = {"p": rng.randint(0, len(snapshot)), "i": random_text(rng)}
        else:
            position = rng.randint(0, len(snapshot) - 1)
            length = rng.randint(1, min(5, len(snapshot) - position))
            text = snapshot[position:position + length]
            component = {"p": position, "d": text} if kind == "d" else {"p": position, "c": text, "t": "t"}
        snapshot = ot.apply(snapshot, [component])
        op.append(component)
    return op


def test_random_concurrent_ops_converge():
    """TP1: applying a then b' gives the same text as b then a', for random concurrent ops."""
    rng = random.Random(RANDOM_SEED)
    for _ in range(RANDOM_CASES):
        snapshot = "".join(random_text(rng) for _ in range(4))
        left = random_op(rng, snapshot, with_comments=True)
        right = random_op(rng, snapshot, with_comments=True)
        left_after, right_after = ot.transform_x(left, right)
        assert ot.apply(ot.apply(snapshot, left), right_after) == ot.apply(ot.apply(snapshot, right), left_after)
        assert ot.transform(left, right, "left") == left_after
        assert ot.transform(right, left, "right") == right_after


def test_random_compose_and_invert_round_trip():
    rng = random.Random(RANDOM_SEED + 1)
    for _ in range(RANDOM_CASES):
        snapshot = "".join(random_text(rng) for _ in range(4))
        first = random_op(rng, snapshot, with_comments=False)
        middle = ot.apply(snapshot, first)
        second = random_op(rng, middle, with_comments=False)
        assert ot.apply(snapshot, ot.compose(first, second)) == ot.apply(middle, second)
        assert ot.apply(middle, ot.invert(first)) == snapshot
