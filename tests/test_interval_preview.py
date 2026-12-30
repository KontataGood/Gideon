from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from gideon.core.interval_preview import (
    IntervalPreview, IntervalSample, SessionPreview, StagedPreview, preview_intervals,
)


def test_exact_boundaries_duplicates_and_gaps():
    cursor = IntervalPreview(first_ns=10, period_ns=5)
    for now, due, skipped in [
        (9, None, 0), (10, 10, 0), (10, None, 0), (14, None, 0),
        (15, 15, 0), (31, 30, 2), (31, None, 0), (34, None, 0), (35, 35, 0),
    ]:
        result = cursor.advance(now)
        assert (result.latest_ns, result.skipped) == (due, skipped)
        cursor = result.cursor
        assert cursor.through_ns == now


def test_late_first_sample_and_independent_timelines():
    start = IntervalPreview(0, 3)
    result = start.advance(8)
    assert (result.latest_ns, result.skipped) == (6, 2)
    assert result.cursor.advance(8).latest_ns is None
    assert start.through_ns is None and start.advance(8) == result
    assert IntervalPreview(0, 3).advance(0).latest_ns == 0


def test_large_gap_does_not_materialize_missed_ticks():
    limit = (1 << 63) - 1
    result = IntervalPreview(0, 1).advance(limit)
    assert result.latest_ns == result.skipped == limit
    assert result.cursor.advance(limit).latest_ns is None
    assert IntervalPreview(limit, limit).advance(limit).latest_ns == limit


def test_clock_rollback_does_not_revive_an_interval():
    cursor = IntervalPreview(5, 10).advance(15).cursor
    with pytest.raises(ValueError):
        cursor.advance(14)
    assert cursor.advance(15).latest_ns is None
    assert cursor.advance(25).latest_ns == 25


@pytest.mark.parametrize("bad", [True, False, -1, 1 << 63, 1.0, "1", None])
def test_strict_virtual_time(bad):
    with pytest.raises(ValueError):
        IntervalPreview(bad, 1)
    with pytest.raises(ValueError):
        IntervalPreview(0, bad)
    with pytest.raises(ValueError):
        IntervalPreview(0, 1).advance(bad)
    if bad is not None:
        with pytest.raises(ValueError):
            IntervalPreview(0, 1, bad)


def test_zero_period_is_invalid():
    with pytest.raises(ValueError):
        IntervalPreview(0, 0)


@pytest.mark.parametrize("now,latest,skipped", [
    (100, None, 0), (109, None, 0), (110, 110, 0), (129, 120, 1),
    (155, 150, 4), (10**15 + 1, 10**15, 10**14 - 11),
])
def test_session_coalesces_once(now, latest, skipped):
    preview = SessionPreview(10)
    session = preview.begin(base_ns=100)
    assert preview.advance(session, now) == IntervalSample(latest, skipped)
    assert preview.advance(session, now) == IntervalSample(None, 0)


def test_restore_discards_backlog_and_requires_fresh_anchor():
    preview = SessionPreview(5)
    old = preview.begin(base_ns=100)
    assert preview.advance(old, 110) == IntervalSample(110, 1)
    with pytest.raises(RuntimeError):
        preview.begin(base_ns=0)
    preview.restore()
    preview.restore()
    for token in (old, None, object()):
        with pytest.raises(RuntimeError):
            preview.advance(token, 10000)
    fresh = preview.begin(base_ns=2)
    assert fresh is not old
    with pytest.raises(RuntimeError):
        preview.advance(old, 999)
    assert preview.advance(fresh, 2) == IntervalSample(None, 0)
    assert preview.advance(fresh, 7) == IntervalSample(7, 0)
    with pytest.raises(ValueError):
        preview.advance(fresh, 6)
    assert preview.advance(fresh, 7) == IntervalSample(None, 0)
    assert preview.advance(fresh, 12) == IntervalSample(12, 0)


def test_invalid_anchor_never_activates_session():
    for period in (False, 0, -1):
        with pytest.raises(ValueError):
            SessionPreview(period)
    preview = SessionPreview(1)
    limit = (1 << 63) - 1
    for base in (True, -1, limit):
        with pytest.raises(ValueError):
            preview.begin(base_ns=base)
    session = preview.begin(base_ns=limit - 1)
    assert preview.advance(session, limit) == IntervalSample(limit, 0)


@pytest.fixture
def synthetic_zone():
    from io import BytesIO
    from struct import pack

    # In-memory TZif v1: UTC+1 -> UTC+2 -> UTC+1, both switches at 01:00 UTC.
    transitions = [int(datetime(2025, month, day, 1, tzinfo=timezone.utc).timestamp())
                   for month, day in ((3, 30), (10, 26))]
    header = b"TZif" + bytes(16) + pack(">6I", 0, 0, 0, 2, 2, 8)
    types = pack(">iBBiBB", 3600, 0, 0, 7200, 1, 4)
    data = header + pack(">iiBB", *transitions, 1, 0) + types + b"STD\0DST\0"
    return ZoneInfo.from_file(BytesIO(data), key="Synthetic/Preview")


def _calendar_candidate(local, zone, instant):
    if (type(local) is not datetime or local.tzinfo is not None or local.fold
            or type(zone) is not ZoneInfo or type(instant) is not datetime
            or instant.tzinfo is not timezone.utc or instant.fold):
        raise ValueError("Explicit calendar inputs required")
    candidates = set()
    for fold in (0, 1):
        utc = local.replace(tzinfo=zone, fold=fold).astimezone(timezone.utc)
        if utc.astimezone(zone).replace(tzinfo=None) == local:
            candidates.add(utc)
    if candidates != {instant}:
        raise ValueError("Missing, ambiguous or mismatched time")
    return instant


@pytest.mark.parametrize("month,day,hour,offset", [
    (3, 30, 1, 1), (3, 30, 3, 2), (10, 26, 1, 2), (10, 26, 3, 1),
])
def test_calendar_unique_instant(synthetic_zone, month, day, hour, offset):
    local = datetime(2025, month, day, hour, 30)
    instant = (local - timedelta(hours=offset)).replace(tzinfo=timezone.utc)
    assert _calendar_candidate(local, synthetic_zone, instant) == instant
    with pytest.raises(ValueError):
        _calendar_candidate(local, synthetic_zone, instant + timedelta(hours=1))


@pytest.mark.parametrize("month,day", [(3, 30), (10, 26)])
def test_calendar_rejects_gap_and_overlap_even_with_suggested_utc(synthetic_zone, month, day):
    local = datetime(2025, month, day, 2, 30)
    for hour in (0, 1):
        with pytest.raises(ValueError):
            _calendar_candidate(local, synthetic_zone, datetime(
                2025, month, day, hour, 30, tzinfo=timezone.utc))


def test_calendar_preview_cannot_reactivate_interval(synthetic_zone):
    preview = SessionPreview(10)
    old = preview.begin(base_ns=0)
    assert preview.advance(old, 10) == IntervalSample(10, 0)
    preview.restore()
    local = datetime(2025, 3, 30, 3)
    utc = datetime(2025, 3, 30, 1, tzinfo=timezone.utc)
    for zone, instant in ((None, utc), (synthetic_zone, 10), (synthetic_zone, local),
                          (synthetic_zone, utc.astimezone(synthetic_zone))):
        with pytest.raises(ValueError):
            _calendar_candidate(local, zone, instant)
    candidate = _calendar_candidate(local, synthetic_zone, utc)
    with pytest.raises(RuntimeError):
        preview.advance(old, 10)
    fresh = preview.begin(base_ns=5)
    with pytest.raises(ValueError):
        preview.advance(fresh, candidate)
    assert preview.advance(fresh, 5) == IntervalSample(None, 0)


def test_period_cas_invalidates_pending_sample_and_requires_new_anchor():
    preview = StagedPreview(5)
    old = preview.begin(base_ns=100, expected_revision=0)
    token = preview.prepare(old, 110)
    assert token is not None
    assert preview.replace_period(old, 7, expected_revision=0) == 1
    with pytest.raises(RuntimeError):
        preview.issue(old, token)
    with pytest.raises(RuntimeError, match="Revision conflict"):
        preview.begin(base_ns=0, expected_revision=0)
    fresh = preview.begin(base_ns=2, expected_revision=1)
    assert preview.prepare(fresh, 8) is None
    current = preview.prepare(fresh, 9)
    with pytest.raises(RuntimeError):
        preview.issue(fresh, token)
    with pytest.raises(RuntimeError, match="Revision conflict"):
        preview.replace_period(fresh, 3, expected_revision=0)
    issued = preview.issue(fresh, current)
    assert issued == IntervalSample(9, 0)
    with pytest.raises(RuntimeError):
        preview.issue(fresh, current)
    assert preview.prepare(fresh, 9) is None
    preview.replace_period(fresh, 3, expected_revision=1)
    assert issued == IntervalSample(9, 0)


def test_pending_sample_is_local_and_revocable_without_revision_change():
    left, right = StagedPreview(5), StagedPreview(5)
    a, b = (p.begin(base_ns=0, expected_revision=0) for p in (left, right))
    x, y = left.prepare(a, 5), right.prepare(b, 5)
    with pytest.raises(RuntimeError):
        left.issue(a, y)
    with pytest.raises(RuntimeError):
        right.revoke(a)
    with pytest.raises(RuntimeError):
        right.prepare(b, 10)
    with pytest.raises(ValueError):
        right.replace_period(b, 0, expected_revision=0)
    with pytest.raises(ValueError):
        right.replace_period(b, 1, expected_revision=False)
    left.revoke(a)
    with pytest.raises(RuntimeError):
        left.issue(a, x)
    fresh = left.begin(base_ns=0, expected_revision=0)
    z = left.prepare(fresh, 5)
    with pytest.raises(RuntimeError):
        left.issue(fresh, x)
    assert left.issue(fresh, z) == right.issue(b, y) == IntervalSample(5, 0)
    assert left.revision == right.revision == 0


def test_batch_drains_ties_in_slot_order_without_replaying():
    slots = tuple((i, IntervalPreview(5, 5)) for i in reversed(range(16)))
    batch = preview_intervals(slots, 15, budget=3)
    assert batch == preview_intervals(tuple(reversed(slots)), 15, budget=3)
    assert batch.issued == tuple((i, IntervalSample(15, 2)) for i in range(3))
    assert batch.deferred == 13
    tail = preview_intervals(batch.cursors, 15, budget=16)
    assert tail.issued == tuple((i, IntervalSample(15, 2)) for i in range(3, 16))
    assert tail.deferred == 0
    assert preview_intervals(tail.cursors, 15, budget=1).issued == ()
    assert all(cursor.through_ns is None for _, cursor in slots)


def test_batch_independent_grids_and_atomic_rejection():
    slots = ((0, IntervalPreview(5, 5)), (2, IntervalPreview(4, 4)), (1, IntervalPreview(11, 1)))
    first = preview_intervals(slots, 10, budget=1)
    assert first.issued == ((2, IntervalSample(8, 1)),)
    assert first.deferred == 1
    with pytest.raises(ValueError):
        preview_intervals(first.cursors, 9, budget=1)
    second = preview_intervals(first.cursors, 10, budget=1)
    assert second.issued == ((0, IntervalSample(10, 1)),)
    assert preview_intervals(second.cursors, 11, budget=1).issued == ((1, IntervalSample(11, 0)),)
    for bad in (0, -1, True, 1.5):
        with pytest.raises(ValueError):
            IntervalPreview(1, bad)
    for invalid in ((), slots + (slots[0],), ((True, slots[0][1]),), ((0, None),),
                    tuple((i, slots[0][1]) for i in range(17))):
        with pytest.raises(ValueError):
            preview_intervals(invalid, 10, budget=1)
    for budget in (0, True, 17, 1.5):
        with pytest.raises(ValueError):
            preview_intervals(slots, 10, budget=budget)


def test_batch_cannot_starve_tied_slots_by_advancing_early():
    cursors = tuple((i, IntervalPreview(1, 1)) for i in range(16))
    for slot in range(16):
        batch = preview_intervals(cursors, 1, budget=1)
        assert batch.issued == ((slot, IntervalSample(1, 0)),)
        assert len(batch.cursors) == 16 and batch.deferred == 15 - slot
        cursors = batch.cursors
        if batch.deferred:
            with pytest.raises(ValueError, match="Drain"):
                preview_intervals(cursors, 2, budget=1)
    assert preview_intervals(cursors, 1, budget=1).issued == ()
    assert preview_intervals(cursors, 2, budget=1).deferred == 15


def test_batch_fast_and_slow_keep_due_tick_before_large_jump():
    limit = (1 << 63) - 1
    slots = ((0, IntervalPreview(1, 1)), (1, IntervalPreview(10, 10)))
    first = preview_intervals(slots, 10, budget=1)
    assert first.issued == ((0, IntervalSample(10, 9)),)
    with pytest.raises(ValueError, match="Drain"):
        preview_intervals(first.cursors, limit, budget=2)
    second = preview_intervals(first.cursors, 10, budget=1)
    assert second.issued == ((1, IntervalSample(10, 0)),)
    jumped = preview_intervals(second.cursors, limit, budget=2)
    assert jumped.issued == (
        (1, IntervalSample(limit - limit % 10, limit // 10 - 2)),
        (0, IntervalSample(limit, limit - 11)),
    )
    assert jumped.deferred == 0
    assert preview_intervals(jumped.cursors, limit, budget=2).issued == ()
