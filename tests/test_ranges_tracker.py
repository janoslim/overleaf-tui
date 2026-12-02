"""Tests for overleaf_tui.ranges_tracker.

The first part ports Overleaf's libraries/ranges-tracker/test/unit/ranges-tracker-test.js (main, 2026-12-03)
case by case; upstream sets `rangesTracker.track_changes = true`, which here is a "tc" seed in the metadata.
Upstream passes JS Date objects as timestamps; here they are ISO strings (what Date becomes in JSON).
The second part covers each branch of the port that upstream does not test.

Run: .venv/bin/python -m pytest tests/test_ranges_tracker.py -q
"""

import re

import pytest

from overleaf_tui.ranges_tracker import RangesError, RangesTracker, generate_id, generate_id_seed

SEED = "0123456789abcdef01"
OTHER_SEED = "fedcba987654321001"
TS = "2024-01-01T00:00:00.000Z"


def tracked(user_id: str = "user-1", seed: str = SEED) -> dict:
    """Metadata for a tracked op by `user_id` minting ids from `seed`."""
    return {"user_id": user_id, "ts": TS, "tc": seed}


def ops_of(tracker: RangesTracker) -> list[dict]:
    return [change["op"] for change in tracker.changes]


# ── Upstream: ranges-tracker-test.js ───────────────────────────────────────


class TestDuplicateChangeIds:
    def setup_method(self):
        self.changes = [
            {"id": "id1", "op": {"p": 1, "i": "hello"}},
            {"id": "id2", "op": {"p": 10, "i": "world"}},
            {"id": "id3", "op": {"p": 20, "i": "!!!"}},
            {"id": "id1", "op": {"p": 30, "d": "duplicate"}},
        ]
        self.tracker = RangesTracker(self.changes, [])

    def test_get_changes_returns_all_changes_with_the_given_ids(self):
        assert self.tracker.get_changes(["id1", "id2"]) == [self.changes[0], self.changes[1], self.changes[3]]

    def test_remove_change_ids_removes_all_changes_with_the_given_ids(self):
        self.tracker.remove_change_ids(["id1", "id2"])
        assert self.tracker.changes == [self.changes[2]]


def test_deleting_one_tracked_insert_with_duplicate_id_does_not_delete_the_others():
    changes = [
        {"id": "id1", "op": {"p": 10, "i": "one"}},
        {"id": "id1", "op": {"p": 20, "i": "two"}},
        {"id": "id1", "op": {"p": 30, "d": "three"}},
    ]
    tracker = RangesTracker(list(changes), [])
    tracker.apply_op({"p": 20, "d": "two"})
    assert tracker.changes == [changes[0], changes[2]]


class TestDuplicateTrackedDeleteIds:
    def setup_method(self):
        self.tracker = RangesTracker(
            [
                {"id": "id1", "op": {"p": 10, "d": "one"}},
                {"id": "id1", "op": {"p": 20, "d": "two"}},
                {"id": "id1", "op": {"p": 30, "d": "three"}},
            ],
            [],
        )

    def test_deleting_over_tracked_deletes_removes_the_tracked_deletes_covered(self):
        self.tracker.apply_op({"p": 15, "d": "567890123456789012345"}, tracked())
        assert ops_of(self.tracker) == [
            {"p": 10, "d": "one"},
            {"p": 15, "d": "56789two0123456789three012345"},
        ]

    def test_tracked_delete_between_two_tracked_deletes_joins_them(self):
        self.tracker.apply_op({"p": 20, "d": "0123456789"}, tracked())
        assert ops_of(self.tracker) == [{"p": 10, "d": "one"}, {"p": 20, "d": "two0123456789three"}]

    def test_rejecting_one_tracked_delete_does_not_reject_the_others(self):
        self.tracker.apply_op({"p": 20, "i": "two", "u": True}, tracked())
        assert ops_of(self.tracker) == [{"p": 10, "d": "one"}, {"p": 33, "d": "three"}]

    def test_rejecting_all_tracked_deletes_does_not_introduce_tracked_inserts(self):
        self.tracker.apply_op({"p": 10, "i": "one", "u": True}, tracked())
        self.tracker.apply_op({"p": 23, "i": "two", "u": True}, tracked())
        self.tracker.apply_op({"p": 36, "i": "three", "u": True}, tracked())
        assert ops_of(self.tracker) == []


class TestMultipleTrackedDeletesAtSamePosition:
    def setup_method(self):
        self.tracker = RangesTracker(
            [
                {"id": "id1", "op": {"p": 33, "d": "before"}},
                {"id": "id2", "op": {"p": 50, "d": "right before"}},
                {"id": "id3", "op": {"p": 50, "d": "this one"}},
                {"id": "id4", "op": {"p": 50, "d": "right after"}},
                {"id": "id5", "op": {"p": 75, "d": "long after"}},
            ],
            [],
        )

    def test_preserves_the_text_order_when_rejecting_changes(self):
        self.tracker.apply_op({"p": 50, "i": "this one", "u": True}, {"user_id": "user-id"})
        assert self.tracker.changes == [
            {"id": "id1", "op": {"p": 33, "d": "before"}},
            {"id": "id2", "op": {"p": 50, "d": "right before"}},
            {"id": "id4", "op": {"p": 58, "d": "right after"}},
            {"id": "id5", "op": {"p": 83, "d": "long after"}},
        ]

    def test_moves_all_tracked_deletes_after_the_insert_if_not_rejecting(self):
        self.tracker.apply_op(
            {"p": 50, "i": "some other text", "u": True, "orderedRejections": True}, {"user_id": "user-id"}
        )
        assert self.tracker.changes == [
            {"id": "id1", "op": {"p": 33, "d": "before"}},
            {"id": "id2", "op": {"p": 65, "d": "right before"}},
            {"id": "id3", "op": {"p": 65, "d": "this one"}},
            {"id": "id4", "op": {"p": 65, "d": "right after"}},
            {"id": "id5", "op": {"p": 90, "d": "long after"}},
        ]


def test_rejection_removes_only_the_first_matching_tracked_delete():
    tracker = RangesTracker(
        [
            {"id": "id1", "op": {"p": 10, "d": "cat"}},
            {"id": "id2", "op": {"p": 10, "d": "giraffe"}},
            {"id": "id3", "op": {"p": 10, "d": "cat"}},
            {"id": "id4", "op": {"p": 10, "d": "giraffe"}},
        ],
        [],
    )
    tracker.apply_op({"p": 10, "i": "giraffe", "u": True}, {"user_id": "user-id"})
    assert tracker.changes == [
        {"id": "id1", "op": {"p": 10, "d": "cat"}},
        {"id": "id3", "op": {"p": 17, "d": "cat"}},
        {"id": "id4", "op": {"p": 17, "d": "giraffe"}},
    ]


def test_tracked_insert_at_a_tracked_delete_goes_before_both_delete_and_insert():
    tracker = RangesTracker(
        [
            {"id": "id1", "op": {"p": 5, "d": "before"}, "metadata": {"user_id": "user-id"}},
            {"id": "id2", "op": {"p": 10, "d": "delete"}, "metadata": {"user_id": "user-id"}},
            {"id": "id3", "op": {"p": 10, "i": "insert"}, "metadata": {"user_id": "user-id"}},
        ],
        [],
    )
    tracker.apply_op({"p": 10, "i": "incoming"}, tracked("user-id"))
    assert ops_of(tracker) == [
        {"p": 5, "d": "before"},
        {"p": 10, "i": "incoming"},
        {"p": 18, "d": "delete"},
        {"p": 18, "i": "insert"},
    ]


class TestMergingTrackedInsertsFromSameUser:
    def merge_foo_bar(self, existing_ts, incoming_ts) -> dict:
        """Append 'bar' to user-1's tracked 'foo' and return the single resulting change."""
        tracker = RangesTracker(
            [{"id": "id1", "op": {"p": 10, "i": "foo"}, "metadata": {"user_id": "user-1", "ts": existing_ts}}], []
        )
        tracker.apply_op({"p": 13, "i": "bar"}, {"user_id": "user-1", "ts": incoming_ts, "tc": SEED})
        assert len(tracker.changes) == 1
        return tracker.changes[0]

    def test_keeps_the_earlier_timestamp_when_the_existing_insert_is_older(self):
        change = self.merge_foo_bar("2024-01-01T00:00:00.000Z", "2024-06-01T00:00:00.000Z")
        assert change["op"] == {"p": 10, "i": "foobar"}
        assert change["metadata"]["user_id"] == "user-1"
        assert change["metadata"]["ts"] == "2024-01-01T00:00:00.000Z"

    def test_keeps_the_earlier_timestamp_when_the_incoming_insert_is_older(self):
        change = self.merge_foo_bar("2024-06-01T00:00:00.000Z", "2024-01-01T00:00:00.000Z")
        assert change["op"] == {"p": 10, "i": "foobar"}
        assert change["metadata"]["ts"] == "2024-01-01T00:00:00.000Z"

    def test_uses_the_defined_timestamp_when_the_existing_insert_has_none(self):
        change = self.merge_foo_bar(None, "2024-01-01T00:00:00.000Z")
        assert change["metadata"]["ts"] == "2024-01-01T00:00:00.000Z"

    def test_keeps_the_earlier_timestamp_when_re_merging_inserts_after_a_deletion(self):
        tracker = RangesTracker(
            [
                {"id": "id1", "op": {"p": 10, "i": "aaa"}, "metadata": {"user_id": "user-1", "ts": "2024-03-01T00:00:00.000Z"}},
                {"id": "id2", "op": {"p": 13, "i": "bb"}, "metadata": {"user_id": "user-2", "ts": "2024-02-01T00:00:00.000Z"}},
                {"id": "id3", "op": {"p": 15, "i": "ccc"}, "metadata": {"user_id": "user-1", "ts": "2024-01-01T00:00:00.000Z"}},
            ],
            [],
        )
        tracker.apply_op({"p": 13, "d": "bb"})
        assert len(tracker.changes) == 1
        change = tracker.changes[0]
        assert change["op"] == {"p": 10, "i": "aaaccc"}
        assert change["metadata"]["user_id"] == "user-1"
        assert change["metadata"]["ts"] == "2024-01-01T00:00:00.000Z"


# ── Ids ────────────────────────────────────────────────────────────────────


def test_generated_ids_have_the_mongo_object_id_shape():
    assert re.fullmatch(r"[0-9a-f]{18}", generate_id_seed())
    assert re.fullmatch(r"[0-9a-f]{18}000001", generate_id())


def test_components_with_the_same_seed_count_up_and_a_new_seed_restarts():
    tracker = RangesTracker([], [])
    tracker.apply_op({"p": 0, "i": "a"}, tracked("user-1"))
    tracker.apply_op({"p": 10, "i": "b"}, tracked("user-2"))
    tracker.apply_op({"p": 20, "i": "c"}, tracked("user-1", OTHER_SEED))
    assert [change["id"] for change in tracker.changes] == [SEED + "000001", SEED + "000002", OTHER_SEED + "000001"]
    # The seed only selects ids; it is not stored with the change.
    assert tracker.changes[0]["metadata"] == {"user_id": "user-1", "ts": TS}


def test_new_id_pads_the_counter_to_six_hex_digits():
    tracker = RangesTracker()
    tracker.set_id_seed(SEED)
    for _ in range(15):
        tracker.new_id()
    assert tracker.new_id() == SEED + "000010"


def test_untracked_ops_mint_no_ids_and_missing_ts_becomes_now():
    tracker = RangesTracker()
    tracker.apply_op({"p": 0, "i": "plain"}, {"user_id": "user-1"})
    assert tracker.changes == []
    tracker.apply_op({"p": 0, "i": "x"}, {"user_id": "user-1", "tc": SEED})
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z", tracker.changes[0]["metadata"]["ts"])


# ── Tracked inserts ────────────────────────────────────────────────────────


def insert_tracker(user_id: str = "user-1") -> RangesTracker:
    """Tracker holding one tracked insert 'hello' at 10 by `user_id`."""
    change = {"id": "ins", "op": {"p": 10, "i": "hello"}, "metadata": {"user_id": user_id, "ts": TS}}
    return RangesTracker([change], [])


def test_tracked_insert_in_plain_text_creates_a_change():
    tracker = RangesTracker()
    tracker.apply_op({"p": 3, "i": "new"}, tracked())
    assert tracker.changes == [{"id": SEED + "000001", "op": {"p": 3, "i": "new"}, "metadata": {"user_id": "user-1", "ts": TS}}]


@pytest.mark.parametrize(
    ("position", "expected_text"),
    [(10, "XXhello"), (12, "heXXllo"), (15, "helloXX")],
    ids=["at start", "inside", "touching end"],
)
def test_same_user_insert_touching_a_tracked_insert_merges(position, expected_text):
    tracker = insert_tracker()
    tracker.apply_op({"p": position, "i": "XX"}, tracked())
    assert tracker.changes == [{"id": "ins", "op": {"p": 10, "i": expected_text}, "metadata": {"user_id": "user-1", "ts": TS}}]


def test_other_user_insert_inside_a_tracked_insert_splits_it():
    tracker = insert_tracker()
    tracker.apply_op({"p": 12, "i": "XX"}, tracked("user-2"))
    assert [(change["id"], change["op"], change["metadata"]["user_id"]) for change in tracker.changes] == [
        ("ins", {"p": 10, "i": "he"}, "user-1"),
        (SEED + "000001", {"p": 12, "i": "XX"}, "user-2"),
        (SEED + "000002", {"p": 14, "i": "llo"}, "user-1"),
    ]


def test_other_user_insert_at_end_of_a_tracked_insert_stays_separate():
    tracker = insert_tracker()
    tracker.apply_op({"p": 15, "i": "XX"}, tracked("user-2"))
    assert ops_of(tracker) == [{"p": 10, "i": "hello"}, {"p": 15, "i": "XX"}]


def test_untracked_insert_inside_a_tracked_insert_splits_it_without_tracking():
    tracker = insert_tracker()
    tracker.set_id_seed(SEED)
    tracker.apply_op({"p": 12, "i": "XX"}, {"user_id": "user-1"})
    assert [(change["id"], change["op"]) for change in tracker.changes] == [
        ("ins", {"p": 10, "i": "he"}),
        (SEED + "000001", {"p": 14, "i": "llo"}),
    ]


def test_untracked_insert_shifts_later_changes_only():
    tracker = RangesTracker(
        [
            {"id": "d1", "op": {"p": 2, "d": "gone"}},
            {"id": "i1", "op": {"p": 5, "i": "abc"}, "metadata": {"user_id": "user-1"}},
            {"id": "d2", "op": {"p": 20, "d": "later"}},
        ],
        [],
    )
    tracker.apply_op({"p": 5, "i": "123"}, {"user_id": "user-2"})
    assert ops_of(tracker) == [{"p": 2, "d": "gone"}, {"p": 8, "i": "abc"}, {"p": 23, "d": "later"}]


def test_tracked_insert_at_a_tracked_delete_goes_to_its_left():
    tracker = RangesTracker([{"id": "d1", "op": {"p": 4, "d": "old"}, "metadata": {"user_id": "user-1"}}], [])
    tracker.apply_op({"p": 4, "i": "new"}, tracked())
    assert ops_of(tracker) == [{"p": 4, "i": "new"}, {"p": 7, "d": "old"}]


def test_undo_insert_after_tracked_insert_cancels_the_next_delete_instead_of_growing_the_insert():
    # "foo|" with tracked insert 'foo' and tracked delete 'bar' at 3; undo re-inserts 'b' (index.cjs:373-378).
    tracker = RangesTracker(
        [
            {"id": "i1", "op": {"p": 0, "i": "foo"}, "metadata": {"user_id": "user-1"}},
            {"id": "d1", "op": {"p": 3, "d": "bar"}, "metadata": {"user_id": "user-1"}},
        ],
        [],
    )
    tracker.apply_op({"p": 3, "i": "b", "u": True}, tracked())
    assert ops_of(tracker) == [{"p": 0, "i": "foo"}, {"p": 4, "d": "ar"}]


# ── Tracked deletes ────────────────────────────────────────────────────────


def test_tracked_delete_of_plain_text_creates_a_delete_change():
    tracker = RangesTracker()
    tracker.apply_op({"p": 7, "d": "word"}, tracked())
    assert tracker.changes == [{"id": SEED + "000001", "op": {"p": 7, "d": "word"}, "metadata": {"user_id": "user-1", "ts": TS}}]


def test_delete_inside_a_tracked_insert_only_shrinks_it():
    tracker = insert_tracker()
    tracker.apply_op({"p": 11, "d": "ell"}, tracked())
    assert ops_of(tracker) == [{"p": 10, "i": "ho"}]


def test_delete_of_a_whole_tracked_insert_removes_it():
    tracker = insert_tracker()
    tracker.apply_op({"p": 10, "d": "hello"}, tracked())
    assert tracker.changes == []


def test_delete_over_tracked_insert_and_plain_text_tracks_only_the_plain_part():
    # Example from index.cjs:21-27: "abcdefghijkl", 'bcdefg' inserted, delete 'fghi'.
    tracker = RangesTracker([{"id": "i1", "op": {"p": 1, "i": "bcdefg"}, "metadata": {"user_id": "user-1"}}], [])
    tracker.apply_op({"p": 5, "d": "fghi"}, tracked())
    assert ops_of(tracker) == [{"p": 1, "i": "bcde"}, {"p": 5, "d": "hi"}]


def test_delete_covering_a_tracked_insert_tracks_both_sides():
    tracker = insert_tracker()
    tracker.apply_op({"p": 8, "d": "ABhelloCD"}, tracked())
    assert ops_of(tracker) == [{"p": 8, "d": "ABCD"}]


def test_tracked_delete_merges_with_overlapping_tracked_delete():
    # Example from index.cjs:28-30: "abcghijkl" with 'def' deleted at 3, then 'bcg' deleted.
    tracker = RangesTracker([{"id": "d1", "op": {"p": 3, "d": "def"}, "metadata": {"user_id": "user-1"}}], [])
    tracker.apply_op({"p": 1, "d": "bcg"}, tracked("user-2"))
    # The existing change is reused (keeps its id) and takes the new metadata.
    assert tracker.changes == [{"id": "d1", "op": {"p": 1, "d": "bcdefg"}, "metadata": {"user_id": "user-2", "ts": TS}}]


def test_tracked_delete_touching_the_start_of_a_tracked_delete_merges():
    tracker = RangesTracker([{"id": "d1", "op": {"p": 5, "d": "abc"}, "metadata": {"user_id": "user-1"}}], [])
    tracker.apply_op({"p": 3, "d": "xy"}, tracked())
    assert ops_of(tracker) == [{"p": 3, "d": "xyabc"}]


def test_untracked_delete_shifts_and_collapses_tracked_deletes():
    tracker = RangesTracker(
        [
            {"id": "d1", "op": {"p": 5, "d": "inside"}},
            {"id": "d2", "op": {"p": 8, "d": "touching"}},
            {"id": "d3", "op": {"p": 20, "d": "after"}},
        ],
        [],
    )
    tracker.apply_op({"p": 4, "d": "1234"}, {"user_id": "user-1"})
    # 'inside' lies within the deleted span and moves to its start; 'touching' (at the end) shifts back;
    # both then sit at 4 and the adjacent-delete scan merges them.
    assert ops_of(tracker) == [{"p": 4, "d": "insidetouching"}, {"p": 16, "d": "after"}]


def test_untracked_delete_inside_tracked_insert_does_not_merge_different_users():
    tracker = RangesTracker(
        [
            {"id": "i1", "op": {"p": 0, "i": "aaa"}, "metadata": {"user_id": "user-1"}},
            {"id": "i2", "op": {"p": 3, "i": "bb"}, "metadata": {"user_id": "user-2"}},
            {"id": "i3", "op": {"p": 5, "i": "ccc"}, "metadata": {"user_id": "user-3"}},
        ],
        [],
    )
    tracker.apply_op({"p": 3, "d": "bb"})
    assert ops_of(tracker) == [{"p": 0, "i": "aaa"}, {"p": 3, "i": "ccc"}]


# ── Comments ───────────────────────────────────────────────────────────────


def comment_tracker() -> RangesTracker:
    """Tracker holding one comment on 'hello' at 10 (thread t1)."""
    return RangesTracker([], [{"id": "t1", "op": {"p": 10, "c": "hello", "t": "t1"}}])


@pytest.mark.parametrize(
    ("insert", "expected_op"),
    [
        ({"p": 3, "i": "XX"}, {"p": 12, "c": "hello", "t": "t1"}),
        ({"p": 10, "i": "XX"}, {"p": 12, "c": "hello", "t": "t1"}),
        ({"p": 12, "i": "XX"}, {"p": 10, "c": "heXXllo", "t": "t1"}),
        ({"p": 15, "i": "XX"}, {"p": 10, "c": "hello", "t": "t1"}),
    ],
    ids=["before", "at start", "inside", "at end"],
)
def test_insert_moves_or_grows_comments(insert, expected_op):
    tracker = comment_tracker()
    tracker.apply_op(insert, {"user_id": "user-1"})
    assert tracker.comments[0]["op"] == expected_op


@pytest.mark.parametrize(
    ("delete", "expected_op"),
    [
        ({"p": 3, "d": "1234567"}, {"p": 3, "c": "hello", "t": "t1"}),
        ({"p": 8, "d": "12he"}, {"p": 8, "c": "llo", "t": "t1"}),
        ({"p": 11, "d": "ell"}, {"p": 10, "c": "ho", "t": "t1"}),
        ({"p": 13, "d": "lo!!"}, {"p": 10, "c": "hel", "t": "t1"}),
        ({"p": 9, "d": "_hello_"}, {"p": 9, "c": "", "t": "t1"}),
        ({"p": 15, "d": "after"}, {"p": 10, "c": "hello", "t": "t1"}),
    ],
    ids=["before", "over start", "inside", "over end", "whole", "after"],
)
def test_delete_moves_or_shrinks_comments(delete, expected_op):
    tracker = comment_tracker()
    tracker.apply_op(delete, {"user_id": "user-1"})
    assert tracker.comments[0]["op"] == expected_op


def test_delete_not_matching_comment_text_raises():
    tracker = comment_tracker()
    with pytest.raises(RangesError, match="deleted content does not match comment content"):
        tracker.apply_op({"p": 11, "d": "xxx"}, {"user_id": "user-1"})


def test_comment_op_adds_a_comment_or_moves_an_existing_thread():
    tracker = comment_tracker()
    tracker.apply_op({"p": 0, "c": "abc", "t": "t2"}, {"user_id": "user-1", "ts": TS})
    tracker.apply_op({"p": 20, "c": "xyz", "t": "t1"}, {"user_id": "user-1", "ts": TS})
    assert tracker.comments == [
        {"id": "t1", "op": {"p": 20, "c": "xyz", "t": "t1"}},
        {"id": "t2", "op": {"p": 0, "c": "abc", "t": "t2"}, "metadata": {"user_id": "user-1", "ts": TS}},
    ]
    assert tracker.changes == []


def test_lookup_and_removal_by_id():
    tracker = comment_tracker()
    tracker.apply_op({"p": 0, "i": "new"}, tracked())
    assert tracker.get_change(SEED + "000001")["op"] == {"p": 0, "i": "new"}
    assert tracker.get_change("missing") is None
    assert tracker.get_comment("t1")["op"]["p"] == 13
    tracker.remove_comment_id("t1")
    tracker.remove_comment_id("missing")
    tracker.remove_change_ids([SEED + "000001"])
    assert tracker.comments == []
    assert tracker.changes == []


# ── Validation and errors ──────────────────────────────────────────────────


def test_validate_checks_inserts_and_comments_against_the_text():
    tracker = RangesTracker(
        [{"id": "i1", "op": {"p": 0, "i": "ab"}}, {"id": "d1", "op": {"p": 1, "d": "zzz"}}],
        [{"id": "t1", "op": {"p": 2, "c": "cd", "t": "t1"}}],
    )
    tracker.validate("abcde")
    with pytest.raises(RangesError, match="insertion"):
        tracker.validate("xbcde")
    with pytest.raises(RangesError, match="comment"):
        tracker.validate("abxde")


def test_unknown_op_type_raises():
    with pytest.raises(RangesError, match="unknown op type"):
        RangesTracker().apply_op({"p": 0}, {})


def test_positions_are_utf16_units():
    # A non-BMP character occupies two units (a surrogate pair) in a unit string.
    tracker = RangesTracker([], [{"id": "t1", "op": {"p": 4, "c": "x", "t": "t1"}}])
    tracker.apply_op({"p": 0, "i": "\ud83d\ude00"}, {"user_id": "user-1"})
    assert tracker.comments[0]["op"]["p"] == 6
