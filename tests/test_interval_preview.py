import pytest

from gideon.core.interval_preview import IntervalPreview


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
