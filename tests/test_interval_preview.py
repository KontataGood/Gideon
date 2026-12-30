import pytest

from gideon.core.interval_preview import IntervalPreview, IntervalSample, SessionPreview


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
