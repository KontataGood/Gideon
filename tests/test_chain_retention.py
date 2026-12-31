from dataclasses import replace
from unittest.mock import Mock
from uuid import uuid4

import pytest

from gideon.core.chain_retention import ChainWindow, Denied


@pytest.fixture
def window():
    clock = Mock(return_value=100)
    return ChainWindow(clock=clock, capacity=2, ttl_ns=10), clock


def test_absolute_expiry_and_no_eviction(window):
    pool, clock = window
    one = pool.open(uuid4(), 100)
    clock.return_value = 105
    two = pool.open(uuid4(), 105)
    with pytest.raises(Denied, match="full"):
        pool.open(uuid4(), 105)
    clock.return_value = 109
    pool.claim(one)
    late = pool.append(one, one, uuid4())
    clock.return_value = 110
    for item in (one, late):
        with pytest.raises(Denied, match="inactive"):
            pool.check(item)
    with pytest.raises(Denied, match="stale"):
        pool.open(one.event_id, 100)
    pool.check(two)
    pool.open(uuid4(), 110)


def test_replay_cross_root_and_foreign_handles(window):
    pool, clock = window
    a, b = pool.open(uuid4(), 100), pool.open(uuid4(), 100)
    pool.claim(a)
    pool.claim(b)
    child = pool.append(a, a, uuid4())
    for parent in (b, replace(child), object()):
        with pytest.raises(Denied, match="cause"):
            pool.append(a, parent, uuid4())
    for uid in (a.event_id, child.event_id):
        with pytest.raises(Denied, match="repeat"):
            pool.append(b, b, uid)
        with pytest.raises(Denied, match="repeat"):
            pool.open(uid, 100)
    pool.finish(a)
    with pytest.raises(Denied, match="inactive"):
        pool.check(child)
    with pytest.raises(Denied, match="repeat"):
        pool.open(a.event_id, 100)
    with pytest.raises(Denied, match="full"):
        pool.open(uuid4(), 100)
    pool.check(b)
    clock.return_value = 110
    assert pool.sweep() == 2
    assert pool.sweep() == 0


def test_event_budget_and_stop(window):
    pool, _ = window
    root = pool.open(uuid4(), 100)
    pool.claim(root)
    for _ in range(3):
        pool.append(root, root, uuid4())
    with pytest.raises(Denied, match="budget"):
        pool.append(root, root, uuid4())
    pool.stop()
    pool.stop()
    with pytest.raises(Denied, match="closed"):
        pool.open(uuid4(), 100)
    with pytest.raises(Denied, match="closed"):
        pool.check(root)


@pytest.mark.parametrize("stamp", [True, -1, 90, 101, 100.0])
def test_bad_timestamp_consumes_no_slot(window, stamp):
    pool, _ = window
    with pytest.raises(Denied):
        pool.open(uuid4(), stamp)
    pool.open(uuid4(), 91)
    pool.open(uuid4(), 100)


@pytest.mark.parametrize("bad", [99, None, True, float("nan")])
def test_clock_fault_closes_window(window, bad):
    pool, clock = window
    root = pool.open(uuid4(), 100)
    clock.return_value = bad
    with pytest.raises(Denied, match="clock"):
        pool.check(root)
    clock.return_value = 100
    with pytest.raises(Denied, match="closed"):
        pool.check(root)


def test_claim_once_and_recheck_before_delivery(window):
    pool, clock = window
    root = pool.open(uuid4(), 91)
    with pytest.raises(Denied, match="unclaimed"):
        pool.append(root, root, uuid4())
    pool.claim(root)
    with pytest.raises(Denied, match="claimed"):
        pool.claim(root)
    child = pool.append(root, root, uuid4())
    with pytest.raises(Denied, match="root"):
        pool.finish(child)
    clock.return_value = 101
    with pytest.raises(Denied, match="inactive"):
        pool.claim(child)


def test_raising_clock_and_invalid_id(window):
    pool, clock = window
    with pytest.raises(Denied, match="id"):
        pool.open("fake", 100)
    clock.side_effect = RuntimeError("synthetic")
    with pytest.raises(Denied, match="clock"):
        pool.sweep()
    with pytest.raises(Denied, match="closed"):
        pool.sweep()


@pytest.mark.parametrize("capacity, ttl", [(0, 1), (4097, 1), (True, 1), (1, 0), (1, 1.0)])
def test_invalid_limits(capacity, ttl):
    with pytest.raises(ValueError):
        ChainWindow(clock=lambda: 0, capacity=capacity, ttl_ns=ttl)


@pytest.mark.parametrize("received", [False, True])
def test_clock_stop_cannot_repopulate_closed_window(window, received):
    pool, clock = window
    pool.open_received(uuid4())

    def retire():
        pool.stop()
        return 101

    clock.side_effect = retire
    with pytest.raises(Denied, match="closed"):
        if received:
            pool.open_received(uuid4())
        else:
            pool.open(uuid4(), 100)
    assert pool.closed and not pool.retained_roots()
    with pytest.raises(Denied, match="closed"):
        pool.sweep()
    assert clock.call_count == 2
