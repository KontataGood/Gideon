from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from threading import Event as Signal
from enum import Enum, auto
from unittest.mock import Mock

import pytest

from gideon.core.chain_retention import Denied
from gideon.core.event_ingress import EventIngress, Source


class Kind(Enum):
    PROCESS_STARTED = auto()
    PROCESS_STOPPED = auto()
    SYSTEM_STOPPED = auto()


@pytest.fixture
def host():
    clock = Mock(return_value=100)
    source = Source()
    ingress = EventIngress(source, Kind, clock=clock, capacity=2, ttl_ns=10)
    return ingress, source, clock


def receive(host, data=None, kind=Kind.PROCESS_STARTED):
    ingress, source, _ = host
    return ingress.receive(source, kind, "ProcessWatcher",
                           {"process": "Demo"} if data is None else data)


def test_delivery_identity_and_snapshot(host):
    ingress, source, clock = host
    data = {"process": "Demo"}
    first, second = receive(host, data), receive(host, data)
    data["process"] = "changed"
    clock.return_value = 109
    with pytest.raises(Denied):
        ingress.claim(replace(first))
    event = ingress.claim(first)
    assert event.process == "Demo" and event.received_ns == 100
    assert event.kind == "PROCESS_STARTED" and event.source == "autom-task.ProcessWatcher"
    assert event.receive_id == event.correlation_id == first.event_id
    assert event.receive_id != ingress.claim(second).receive_id
    with pytest.raises(AttributeError):
        event.process = "changed"
    with pytest.raises(Denied, match="claimed"):
        ingress.claim(first)


@pytest.mark.parametrize("key", [
    "receive_id", "correlation_id", "source", "received_ns", "timestamp", "trusted",
])
def test_payload_cannot_assign_metadata(host, key):
    with pytest.raises(Denied):
        receive(host, {"process": "Demo", key: 100})
    receive(host)
    receive(host)


@pytest.mark.parametrize("value", ["", " ", "x\n", "\ud800", "я" * 128, None, {}, 1])
def test_invalid_process(host, value):
    with pytest.raises(Denied):
        receive(host, {"process": value})


def test_source_and_type_are_pinned(host):
    ingress, source, _ = host
    for token, label, kind in [
        (Source(), "ProcessWatcher", Kind.PROCESS_STARTED),
        (source, "other", Kind.PROCESS_STARTED),
        (source, "ProcessWatcher", Kind.SYSTEM_STOPPED),
        (source, "ProcessWatcher", "PROCESS_STARTED"),
    ]:
        with pytest.raises(Denied):
            ingress.receive(token, kind, label, {"process": "Demo"})
    ticket = receive(host, {"process": "x" * 255}, Kind.PROCESS_STOPPED)
    assert ingress.claim(ticket).kind == "PROCESS_STOPPED"


def test_capacity_expiry_and_foreign_receipt(host):
    ingress, source, clock = host
    old = receive(host)
    receive(host)
    with pytest.raises(Denied, match="full"):
        receive(host)
    other = EventIngress(source, Kind, clock=clock, capacity=1, ttl_ns=10)
    with pytest.raises(Denied):
        other.claim(old)
    clock.return_value = 110
    with pytest.raises(Denied, match="inactive"):
        ingress.claim(old)
    assert not ingress._pending
    current = receive(host)
    assert current.event_id != old.event_id
    ingress.stop()
    with pytest.raises(Denied, match="closed"):
        ingress.claim(current)


def test_clock_rollback(host):
    ingress, _, clock = host
    ticket = receive(host)
    clock.return_value = 99
    with pytest.raises(Denied, match="clock"):
        ingress.claim(ticket)
    with pytest.raises(Denied, match="closed"):
        receive(host)


@pytest.mark.parametrize("phase", ["receive", "claim", "take", "deliver", "recover"])
def test_host_stop_during_operation(host, phase):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    ingress, source, clock = host
    key = prepare(host)
    waiting = (receive(host) if phase == "deliver"
               else ingress.deliver(source, key).pending)
    entered, release = Event(), Event()
    cleanup = Mock(wraps=ingress._window.stop)
    ingress._window.stop = cleanup
    delivered = []

    def blocked_clock():
        entered.set()
        if not release.wait(5):
            raise AssertionError("test synchronization failed")
        return 101

    def run():
        if phase == "receive":
            receive(host)
        elif phase in ("deliver", "recover"):
            delivered.append(ingress.deliver(source, key))
        else:
            delivered.append(ingress.claim(waiting) if phase == "claim" else ingress.take())

    clock.side_effect = blocked_clock
    with ThreadPoolExecutor(max_workers=1) as pool:
        active = pool.submit(run)
        try:
            assert entered.wait(2)
            with pytest.raises(Denied, match="busy"):
                receive(host)
            with pytest.raises(Denied, match="busy"):
                ingress.deliver(source, key)
            with pytest.raises(Denied, match="busy"):
                ingress.claim(waiting)
            assert ingress.stop() is False
            assert ingress.stop() is False
            with pytest.raises(Denied, match="closed"):
                ingress.deliver(source, key)
            with pytest.raises(Denied, match="closed"):
                receive(host)
            with pytest.raises(Denied, match="closed"):
                ingress.take()
            cleanup.assert_not_called()
        finally:
            release.set()
        with pytest.raises(Denied, match="closed"):
            active.result(timeout=2)
    assert ingress.stop() is True
    assert ingress.stop() is True
    cleanup.assert_called_once_with()
    assert not delivered and not ingress._pending and not ingress._accepted
    with pytest.raises(Denied, match="closed"):
        ingress.claim(waiting)


def test_fifo_without_eviction_or_replay(host):
    ingress, _, clock = host
    assert ingress.take() is None
    first = receive(host)
    second = receive(host)
    with pytest.raises(Denied, match="full"):
        receive(host)
    assert ingress.take().receive_id == first.event_id
    with pytest.raises(Denied, match="claimed"):
        ingress.claim(first)
    assert ingress.take().receive_id == second.event_id
    assert ingress.take() is None
    with pytest.raises(Denied, match="full"):
        receive(host)
    clock.return_value = 110
    assert ingress.take() is None
    receive(host)


def test_stop_is_local_and_expired_head_never_delivered(host):
    ingress, _, clock = host
    independent = EventIngress(Source(), Kind, clock=clock, capacity=1, ttl_ns=10)
    receive(host)
    clock.return_value = 105
    fresh = receive(host)
    clock.return_value = 110
    assert independent.stop() is True
    with pytest.raises(Denied, match="inactive"):
        ingress.take()
    assert ingress.take().receive_id == fresh.event_id
    receive(host)
    assert ingress.stop() is True
    assert not ingress._pending


def test_synthetic_host_closes_before_source_cleanup(host):
    ingress, _, _ = host
    receive(host)
    calls = []

    def detach_source():
        with pytest.raises(Denied, match="closed"):
            receive(host)
        calls.append("detached")

    def stop_host():
        if ingress.stop() and not calls:
            detach_source()

    stop_host()
    stop_host()
    assert calls == ["detached"]
    with pytest.raises(Denied, match="closed"):
        ingress.take()


def test_reentrant_stop_and_clock_error(host):
    ingress, _, clock = host
    receive(host)

    def shutdown():
        assert ingress.stop() is False
        raise RuntimeError("synthetic clock failure")

    clock.side_effect = shutdown
    with pytest.raises(Denied, match="clock"):
        ingress.take()
    assert ingress.stop() is True
    assert not ingress._pending
    with pytest.raises(Denied, match="closed"):
        ingress.take()


def prepare(host, data=None):
    ingress, source, _ = host
    return ingress.prepare(source, Kind.PROCESS_STARTED, "ProcessWatcher",
                           {"process": "demo"} if data is None else data)


def test_lost_ack_two_identical_observations(host):
    ingress, source, clock = host
    data = {"process": "demo"}
    a = prepare(host, data)
    data["process"] = "changed"
    ingress.deliver(source, a)  # first reply lost
    clock.return_value = 103
    b = prepare(host)
    second = ingress.deliver(source, b)
    clock.return_value = 104
    first = ingress.deliver(source, a)
    assert first.pending is ingress.deliver(source, a).pending
    assert first.receive_id != second.receive_id
    assert (first.received_ns, second.received_ns) == (100, 103)
    with pytest.raises(Denied, match="full"):
        ingress.deliver(source, prepare(host))
    event = ingress.take()
    assert (event.receive_id, event.process) == (first.receive_id, "demo")
    assert ingress.deliver(source, a) == first._replace(pending=None)
    assert ingress.claim(second.pending).receive_id == second.receive_id
    assert ingress.deliver(source, b).pending is None
    assert ingress.take() is None
    clock.return_value = 110
    with pytest.raises(Denied, match="inactive"):
        ingress.deliver(source, a)
    assert ingress.deliver(source, b).received_ns == 103
    clock.return_value = 113
    with pytest.raises(Denied, match="inactive"):
        ingress.deliver(source, b)
    assert not ingress._accepted
    with pytest.raises(Denied, match="inactive"):
        ingress.deliver(source, a)
    assert ingress.take() is None


def test_observation_requires_original_key_and_session(host):
    from copy import copy

    ingress, source, clock = host
    replaced = prepare(host)
    key = prepare(host)
    for invalid in (replaced, copy(key)):
        with pytest.raises(Denied, match="inactive"):
            ingress.deliver(source, invalid)
    with pytest.raises(Denied, match="source"):
        ingress.deliver(Source(), key)
    assert ingress.take() is None
    ingress.deliver(source, key)
    assert ingress.stop()
    assert not ingress._accepted
    replacement = EventIngress(source, Kind, clock=clock, capacity=1, ttl_ns=10)
    with pytest.raises(Denied, match="inactive"):
        replacement.deliver(source, key)
    assert replacement.take() is None


def test_observation_binding_failure_closes_ingress(host, monkeypatch):
    ingress, source, _ = host
    original = ingress._open

    def fail(*args):
        original(*args)
        raise RuntimeError("lost binding")

    key = prepare(host)
    monkeypatch.setattr(ingress, "_open", fail)
    with pytest.raises(RuntimeError, match="lost binding"):
        ingress.deliver(source, key)
    with pytest.raises(Denied, match="closed"):
        ingress.take()
    assert not ingress._pending and not ingress._accepted


def test_unclaimed_expiry_releases_capacity_without_reopening(host):
    ingress, source, clock = host
    old = prepare(host)
    ingress.deliver(source, old)
    ingress.deliver(source, prepare(host))
    refused = prepare(host)
    with pytest.raises(Denied, match="full"):
        ingress.deliver(source, refused)
    clock.return_value = 110
    fresh = ingress.deliver(source, prepare(host))
    for key in (old, refused):
        with pytest.raises(Denied, match="inactive"):
            ingress.deliver(source, key)
    assert ingress.take().receive_id == fresh.receive_id
    assert ingress.take() is None


@pytest.mark.parametrize("phase", ["deliver", "recover", "claim"])
def test_receipt_contention_is_local_and_does_not_extend_ttl(host, phase):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    ingress, source, clock = host
    key = prepare(host)
    other = EventIngress(source, Kind, clock=lambda: 100, capacity=1, ttl_ns=10)
    other_key = prepare((other, source, None))
    if phase != "deliver":
        original = ingress.deliver(source, key)
        clock.return_value = 109
    entered, release = Event(), Event()

    def pause():
        entered.set()
        assert release.wait(5)
        return clock.return_value

    clock.side_effect = pause
    with ThreadPoolExecutor(max_workers=1) as pool:
        if phase == "claim":
            active = pool.submit(ingress.claim, original.pending)
        else:
            active = pool.submit(ingress.deliver, source, key)
        try:
            assert entered.wait(2)
            with pytest.raises(Denied, match="busy"):
                ingress.deliver(source, key)
            if phase != "deliver":
                with pytest.raises(Denied, match="busy"):
                    ingress.claim(original.pending)
            with pytest.raises(Denied, match="inactive"):
                other.deliver(source, key)
            peer = other.deliver(source, other_key)
        finally:
            release.set()
        result = active.result(timeout=2)
    clock.side_effect = None
    clock.return_value = 109
    with pytest.raises(Denied, match="source"):
        ingress.deliver(Source(), key)
    with pytest.raises(Denied, match="inactive"):
        ingress.deliver(source, other_key)
    with pytest.raises(Denied, match="inactive"):
        ingress.claim(peer.pending)
    recovered = ingress.deliver(source, key)
    assert recovered.receive_id == result.receive_id != peer.receive_id
    assert recovered.received_ns == 100
    if phase == "deliver":
        original = result
    if phase != "claim":
        assert recovered.pending is original.pending
        assert ingress.claim(recovered.pending).receive_id == original.receive_id
    assert ingress.deliver(source, key).pending is None
    with pytest.raises(Denied, match="claimed"):
        ingress.claim(original.pending)
    assert ingress.take() is None
    assert len(ingress._window.retained_roots()) == 1
    clock.return_value = 110
    with pytest.raises(Denied, match="inactive"):
        ingress.deliver(source, key)
    assert not ingress._accepted and not ingress._window.retained_roots()
    assert ingress.stop()
    assert other.claim(peer.pending).receive_id == peer.receive_id
    assert other.stop()


def test_child_lineage_branches_and_independent_expiry():
    source, clock = Source(), Mock(return_value=100)
    ingress = EventIngress(source, Kind, clock=clock, capacity=2, ttl_ns=10, allow_children=True)
    host = ingress, source, clock

    def child(key, parent, name, kind=Kind.PROCESS_STOPPED, actor=source):
        return ingress.append_child(actor, key, parent, kind, "ProcessWatcher", {"process": name})

    a = prepare(host)
    root = ingress.deliver(source, a).pending
    with pytest.raises(Denied, match="unclaimed"):
        child(a, root, "demo")
    ingress.claim(root)
    clock.return_value = 103
    b = prepare(host)
    other = ingress.deliver(source, b).pending
    ingress.claim(other)
    for forged in (other, replace(root)):
        with pytest.raises(Denied, match="cause"):
            child(a, forged, "demo")
    with pytest.raises(Denied, match="source"):
        child(a, root, "demo", actor=Source())
    left = child(a, root, "demo")
    right = child(a, root, "right")
    peer = child(b, other, "demo")
    assert len({root.event_id, left.event_id, right.event_id, other.event_id, peer.event_id}) == 5
    with pytest.raises(Denied, match="full"):
        child(a, root, "overflow")
    event = ingress.claim(left)
    assert (event.receive_id, event.correlation_id, event.received_ns) == (
        left.event_id, root.root_id, 103)
    assert left.cause_id == root.event_id
    ingress.claim(right)
    with pytest.raises(Denied, match="repeat"):
        child(a, left, "demo", Kind.PROCESS_STARTED)
    with pytest.raises(Denied, match="repeat"):
        child(a, right, "demo")
    leaf = child(a, left, "leaf")
    assert leaf.cause_id == left.event_id and leaf.root_id == root.root_id
    ingress.claim(leaf)
    with pytest.raises(Denied, match="depth"):
        child(a, leaf, "deep")
    with pytest.raises(Denied, match="budget"):
        child(a, right, "fifth")
    clock.return_value = 110
    with pytest.raises(Denied, match="inactive"):
        child(a, root, "late")
    assert ingress.claim(peer).correlation_id == other.root_id
    pending = child(b, peer, "leaf")
    clock.return_value = 113
    with pytest.raises(Denied, match="inactive"):
        ingress.claim(pending)
    assert ingress.take() is None
    assert not ingress._accepted
    assert ingress.stop()


def test_children_require_explicit_opt_in(host):
    ingress, source, _ = host
    key = prepare(host)
    root = ingress.deliver(source, key).pending
    ingress.claim(root)
    with pytest.raises(Denied, match="inactive"):
        ingress.append_child(source, key, root, Kind.PROCESS_STOPPED, "ProcessWatcher",
                             {"process": "demo"})
    assert ingress.take() is None


@pytest.fixture
def family():
    source = Source()
    ingress = EventIngress(source, Kind, clock=lambda: 100, capacity=2, ttl_ns=10,
                           allow_children=True)

    def root():
        key = prepare((ingress, source, None))
        return key, ingress.deliver(source, key).pending

    def child(key, parent, name):
        return ingress.append_child(source, key, parent, Kind.PROCESS_STOPPED,
                                    "ProcessWatcher", {"process": name})

    try:
        yield ingress, source, root, child
    finally:
        assert ingress.stop()


@contextmanager
def paused_after(monkeypatch, owner, method, operation):
    """Hold the first successful mutation before its caller receives the result."""
    entered, release = Signal(), Signal()
    original = getattr(owner, method)

    def hold(*args):
        result = original(*args)
        entered.set()
        assert release.wait(5)
        return result

    with monkeypatch.context() as patch, ThreadPoolExecutor(max_workers=1) as pool:
        patch.setattr(owner, method, hold)
        active = pool.submit(operation)
        try:
            assert entered.wait(2)
            yield active
        finally:
            release.set()


@pytest.mark.parametrize("descendant", [False, True])
def test_family_single_claim_with_lost_response(family, monkeypatch, descendant):
    ingress, source, root, child = family
    key, parent = root()
    ticket = parent
    if descendant:
        ingress.claim(parent)
        ticket = child(key, parent, "one")

    with paused_after(monkeypatch, ingress._window, "claim", lambda: ingress.claim(ticket)) as active:
        with pytest.raises(Denied, match="busy"):
            ingress.claim(ticket)
        with pytest.raises(Denied, match="busy"):
            ingress.take()
    active.result(timeout=2)  # drop the response
    with pytest.raises(Denied, match="claimed"):
        ingress.claim(ticket)
    assert ingress.deliver(source, key).pending is None
    assert ingress.take() is None


def test_family_final_slot_and_lost_child_receipt(family, monkeypatch):
    ingress, _, root, child = family
    a, first = root()
    b, second = root()
    ingress.claim(first)
    ingress.claim(second)
    left = child(a, first, "left")
    right = child(a, first, "right")
    ingress.claim(left)
    ingress.claim(right)

    with paused_after(monkeypatch, ingress._window, "append_received",
                      lambda: child(a, left, "leaf")) as active:
        with pytest.raises(Denied, match="busy"):
            child(a, right, "other")
        with pytest.raises(Denied, match="busy"):
            child(b, second, "leaf")
    active.result(timeout=2)  # receipt lost before claim
    with pytest.raises(Denied, match="repeat"):
        child(a, left, "leaf")
    with pytest.raises(Denied, match="budget"):
        child(a, right, "other")
    peer = child(b, second, "leaf")
    one = ingress.take()
    two = ingress.take()
    assert (one.correlation_id, two.correlation_id) == (first.root_id, second.root_id)
    assert one.receive_id != two.receive_id == peer.event_id
    assert ingress.take() is None


@pytest.mark.parametrize("method", ["append_received", "claim"])
def test_family_stop_before_handoff(family, monkeypatch, method):
    ingress, _, root, child = family
    key, parent = root()
    ingress.claim(parent)
    if method == "claim":
        ticket = child(key, parent, "one")
        operation = lambda: ingress.claim(ticket)
    else:
        operation = lambda: child(key, parent, "one")
    with paused_after(monkeypatch, ingress._window, method, operation) as active:
        assert ingress.stop() is False
    with pytest.raises(Denied, match="closed"):
        active.result(timeout=2)
    assert ingress.stop()
    with pytest.raises(Denied, match="closed"):
        ingress.take()


def test_family_bridge_revocation_drops_child_before_root_publish(family, monkeypatch):
    from gideon.core.event_bus import EventBus
    from gideon.core.ingress_bridge import IngressBridge

    ingress, source, root, child = family
    key, parent = root()
    bus, seen = EventBus(), []
    bus.subscribe_all(seen.append)
    bridge = IngressBridge(ingress, bus)
    with paused_after(monkeypatch, ingress, "claim", lambda: bridge.forward(source, key)) as active:
        pending = child(key, parent, "one")
        assert bridge.stop() is False
    with pytest.raises(Denied, match="closed"):
        active.result(timeout=2)
    assert bridge.stop()
    with pytest.raises(Denied, match="closed"):
        ingress.claim(pending)
    assert not seen


def test_bridge_child_original_route_and_lost_reply(family):
    from gideon.core.event_bus import EventBus
    from gideon.core.ingress_bridge import BridgeReceipt, IngressBridge, Publication

    ingress, source, root, child = family
    bus, seen = EventBus(), []
    bus.subscribe_all(lambda event: seen.append(event.data["process"]))
    bridge = IngressBridge(ingress, bus)
    key, parent = root()
    other_key, other = root()
    bridge.forward(source, key)
    bridge.forward(source, other_key)
    first = child(key, parent, "first")
    with pytest.raises(Denied, match="bound"):
        IngressBridge(ingress, EventBus())
    for args in [(Source(), key, parent, first), (source, other_key, parent, first),
                 (source, key, other, first), (source, key, replace(parent), first),
                 (source, key, parent, replace(first))]:
        with pytest.raises(Denied):
            bridge.forward_child(*args)
    bridge.forward_child(source, key, parent, first)  # acknowledgement lost
    assert bridge.forward_child(source, key, parent, first) == BridgeReceipt(
        first.event_id, Publication.PUBLISHED)
    leaf = child(key, first, "leaf")
    with pytest.raises(Denied, match="cause"):
        bridge.forward_child(source, key, parent, leaf)
    assert bridge.forward_child(source, key, first, leaf).publication is Publication.PUBLISHED
    assert seen == ["demo", "demo", "first", "leaf"]
    assert ingress.take() is None


@pytest.mark.parametrize("external", [True, False])
def test_child_unknown_cannot_publish_next_generation(family, external):
    from gideon.core.event_bus import EventBus
    from gideon.core.ingress_bridge import IngressBridge, Publication

    ingress, source, root, child = family
    bus, calls = EventBus(), []
    bridge = IngressBridge(ingress, bus)
    key, parent = root()
    bridge.forward(source, key)
    first = child(key, parent, "first")

    def fail(event):
        calls.append(event)
        raise RuntimeError("listener")

    bus.subscribe_all(fail)
    if external:
        ingress.claim(first)
    else:
        with pytest.raises(RuntimeError, match="listener"):
            bridge.forward_child(source, key, parent, first)
    assert bridge.forward_child(source, key, parent, first).publication is Publication.UNKNOWN
    leaf = child(key, first, "leaf")
    with pytest.raises(Denied, match="unpublished parent"):
        bridge.forward_child(source, key, first, leaf)
    assert len(calls) == int(not external)


def test_stop_after_child_claim_prevents_publish_and_next_child(family, monkeypatch):
    from gideon.core.event_bus import EventBus
    from gideon.core.ingress_bridge import IngressBridge

    ingress, source, root, child = family
    bus, seen = EventBus(), []
    bridge = IngressBridge(ingress, bus)
    key, parent = root()
    bridge.forward(source, key)
    bus.subscribe_all(seen.append)
    first = child(key, parent, "first")
    with paused_after(monkeypatch, ingress, "claim",
                      lambda: bridge.forward_child(source, key, parent, first)) as active:
        assert bridge.stop() is False
    with pytest.raises(Denied, match="closed"):
        active.result(timeout=2)
    assert bridge.stop()
    with pytest.raises(Denied, match="closed"):
        child(key, first, "leaf")
    with pytest.raises(Denied, match="closed"):
        bridge.forward_child(source, key, parent, first)
    assert not seen


def test_ingress_ttl_retention_and_sample(capsys):
    from time import perf_counter_ns

    source = Source()
    now = 100
    ingress = EventIngress(source, Kind, clock=lambda: now, capacity=4, ttl_ns=10,
                           allow_children=True)
    data = {"process": "demo"}
    start = perf_counter_ns()
    for _ in range(20):
        roots = set()
        for count in range(1, 5):
            key = ingress.prepare(source, Kind.PROCESS_STARTED, "ProcessWatcher", data)
            root = ingress.deliver(source, key).pending
            ingress.claim(root)
            roots.add(root.root_id)
            for name in ("one", "two"):
                ingress.append_child(source, key, root, Kind.PROCESS_STOPPED,
                                     "ProcessWatcher", {"process": name})
            # Leave both children pending across expiry to exercise lazy pruning.
            assert ingress._window.retained_roots() == roots
            assert len(ingress._accepted) == count
            assert len(ingress._pending) == count * 2
            assert all(len(a.lineage) == 3 for a in ingress._accepted.values())
            assert all(len(e.events) == 3 for e in ingress._window._entries.values())
        now += 10
    elapsed = perf_counter_ns() - start
    assert ingress.stop()
    assert not ingress._pending and not ingress._accepted and not ingress._window._entries
    with capsys.disabled():
        print(f"\nIngress sample 80 roots 160 children: {elapsed / 1e6:.3f} ms", flush=True)


@pytest.mark.parametrize("boundary", ["expiry", "ingress_stop"])
def test_root_handoff_rechecks_admission(host, monkeypatch, boundary):
    from gideon.core.event_bus import EventBus
    from gideon.core.ingress_bridge import IngressBridge

    ingress, source, clock = host
    bus, seen = EventBus(), []
    bus.subscribe_all(seen.append)
    bridge = IngressBridge(ingress, bus)
    key = prepare(host)
    try:
        with paused_after(monkeypatch, ingress, "claim",
                          lambda: bridge.forward(source, key)) as active:
            if boundary == "expiry":
                clock.return_value += 10
            else:
                assert ingress.stop()
        with pytest.raises(Denied):
            active.result(timeout=2)
        with pytest.raises(Denied):
            bridge.forward(source, key)
        assert not seen
    finally:
        assert bridge.stop()


@pytest.mark.parametrize("boundary", ["expiry", "ingress_stop"])
def test_child_handoff_rechecks_admission(monkeypatch, boundary):
    from gideon.core.event_bus import EventBus
    from gideon.core.ingress_bridge import BridgeReceipt, IngressBridge, Publication

    source, clock = Source(), Mock(return_value=100)
    ingress = EventIngress(source, Kind, clock=clock, capacity=2, ttl_ns=10, allow_children=True)
    bus, seen = EventBus(), []
    bus.subscribe_all(lambda event: seen.append(event.data["process"]))
    bridge = IngressBridge(ingress, bus)
    try:
        key = prepare((ingress, source, clock))
        root = ingress.deliver(source, key).pending
        bridge.forward(source, key)
        receipt = bridge.receipt(source, key)
        clock.return_value = 109
        child = ingress.append_child(source, key, root, Kind.PROCESS_STOPPED,
                                     "ProcessWatcher", {"process": "first"})

        def forward():
            return bridge.forward_child(source, key, root, child)

        with paused_after(monkeypatch, ingress, "claim", forward) as active:
            if boundary == "expiry":
                clock.return_value = 110  # original root expires, child is only one tick old
            else:
                assert ingress.stop()
        with pytest.raises(Denied):
            active.result(timeout=2)
        with pytest.raises(Denied):
            forward()
        with pytest.raises(Denied):
            bridge.receipt(source, key)
        assert receipt == BridgeReceipt(root.event_id, Publication.PUBLISHED)
        assert seen == ["demo"]
    finally:
        assert bridge.stop()


def test_child_stop_waits_for_admitted_listener(family):
    from gideon.core.event_bus import EventBus
    from gideon.core.ingress_bridge import BridgeReceipt, IngressBridge, Publication

    ingress, source, root, child = family
    bus, seen = EventBus(), []
    bridge = IngressBridge(ingress, bus)
    key, parent = root()
    bridge.forward(source, key)
    first = child(key, parent, "first")
    entered, release = Signal(), Signal()

    def listen(event):
        seen.append(event.data["process"])
        entered.set()
        assert release.wait(5)

    bus.subscribe_all(listen)
    with ThreadPoolExecutor(max_workers=1) as pool:
        active = pool.submit(bridge.forward_child, source, key, parent, first)
        try:
            assert entered.wait(2)
            assert bridge.stop() is False
            assert bridge.stop() is False
            assert not active.done()
        finally:
            release.set()
        assert active.result(timeout=2) == BridgeReceipt(first.event_id, Publication.PUBLISHED)
    assert bridge.stop() is True
    with pytest.raises(Denied, match="closed"):
        bridge.forward_child(source, key, parent, first)
    assert seen == ["first"]


def test_ingress_freezes_verified_kind_across_staging_and_child_clock():
    reported = "PROCESS_STARTED"

    class AdapterKind(Enum):
        PROCESS_STARTED = 1
        PROCESS_STOPPED = 2
        OTHER = 3

        @property
        def name(self):
            return reported

    def tick():
        nonlocal reported
        reported = "PROCESS_STOPPED"
        return 100

    source = Source()
    ingress = EventIngress(source, AdapterKind, clock=tick, capacity=2, ttl_ns=10,
                           allow_children=True)
    with pytest.raises(Denied, match="kind"):
        ingress.prepare(source, AdapterKind.OTHER, "ProcessWatcher", {"process": "X"})
    args = source, AdapterKind.PROCESS_STARTED, "ProcessWatcher", {"process": "A"}
    key = ingress.prepare(*args)
    reported = "PROCESS_STOPPED"
    root = ingress.deliver(source, key).pending
    assert ingress.claim(root).kind == "PROCESS_STARTED"
    reported = "PROCESS_STARTED"
    child = ingress.append_child(source, key, root, AdapterKind.PROCESS_STARTED,
                                 "ProcessWatcher", {"process": "B"})
    assert ingress.claim(child).kind == "PROCESS_STARTED"
    reported = "PROCESS_STARTED"
    with pytest.raises(Denied, match="repeat"):
        ingress.append_child(source, key, root, AdapterKind.PROCESS_STARTED,
                             "ProcessWatcher", {"process": "B"})
    reported = "PROCESS_STARTED"
    assert ingress.claim(ingress.receive(*args)).kind == "PROCESS_STARTED"


@pytest.mark.parametrize("cut", ["claim", "handoff"])
def test_interrupted_clock_retires_bridge_receipts_without_swallowing_cancel(host, cut):
    from asyncio import CancelledError
    from gideon.core.event_bus import EventBus
    from gideon.core.ingress_bridge import IngressBridge

    ingress, source, clock = host
    seen = []
    bus = EventBus()
    bus.subscribe_all(seen.append)
    bridge = IngressBridge(ingress, bus)
    key = prepare(host)
    ticket = ingress.deliver(source, key).pending
    other = prepare(host)
    ingress.deliver(source, other)
    interruption = CancelledError()
    # Read the accepted record, then claim, then recheck before publication.
    clock.side_effect = [100] * (1 if cut == "claim" else 2) + [interruption]
    try:
        with pytest.raises(CancelledError) as caught:
            bridge.forward(source, key)
        assert caught.value is interruption
        clock.side_effect = None
        with pytest.raises(Denied, match="closed"):
            ingress.claim(ticket)
        for observation in (key, other):
            with pytest.raises(Denied, match="closed"):
                bridge.receipt(source, observation)
            with pytest.raises(Denied, match="closed"):
                bridge.forward(source, observation)
        assert not seen
    finally:
        assert bridge.stop()


@pytest.mark.parametrize("listener_fails", [False, True])
def test_preview_deferred_cycle_stays_in_original_window(listener_fails):
    from collections import deque

    from gideon.core.ingress_bridge import IngressBridge, ProcessSignal, Publication
    from gideon.core.preview_bus import PreviewEventBus

    source, bus = Source(), PreviewEventBus()
    clock = Mock(return_value=100)
    ingress = EventIngress(source, ProcessSignal, clock=clock, capacity=2,
                           ttl_ns=10, allow_children=True)
    bridge = IngressBridge(ingress, bus)
    kind = ProcessSignal.PROCESS_STARTED
    later, seen = deque(maxlen=2), []

    def listen(event):
        name = event.data["process"]
        seen.append(name)
        if name == "branch" and listener_fails:
            raise RuntimeError("synthetic")
        if name in ("A", "B"):
            later.append("B" if name == "A" else "A")

    def start():
        key = ingress.prepare(source, kind, "ProcessWatcher", {"process": "A"})
        root = ingress.deliver(source, key).pending
        assert bridge.forward(source, key) == root.event_id
        return key, root

    def append(key, parent, name):
        return ingress.append_child(source, key, parent, kind, "ProcessWatcher", {"process": name})

    bus.subscribe_all(listen)
    try:
        key, root = start()
        # The listener only proposes names. The host retains original receipts
        # and processes each suggestion after synchronous dispatch has returned.
        child = append(key, root, later.popleft())
        assert child.root_id == root.root_id and child.cause_id == root.event_id
        result = bridge.forward_child(source, key, root, child)
        assert result.publication is Publication.PUBLISHED
        assert bridge.forward_child(source, key, root, child) == result
        with pytest.raises(Denied, match="repeat"):
            append(key, child, later.popleft())
        with pytest.raises(Denied, match="inactive"):
            bridge.forward_child(source, key, root, replace(child))
        assert seen == ["A", "B"] and not later

        clock.return_value = 103
        second, parent = start()
        peer = append(second, parent, later.popleft())
        with pytest.raises(Denied, match="cause"):
            bridge.forward_child(source, second, root, peer)
        assert bridge.forward_child(source, second, parent, peer).publication is Publication.PUBLISHED
        clock.return_value = 110
        with pytest.raises(Denied, match="inactive"):
            bridge.forward_child(source, key, root, child)
        assert seen == ["A", "B", "A", "B"]
        with pytest.raises(Denied, match="repeat"):
            append(second, peer, later.popleft())

        branch = append(second, parent, "branch")
        if listener_fails:
            with pytest.raises(RuntimeError, match="synthetic"):
                bridge.forward_child(source, second, parent, branch)
        else:
            bridge.forward_child(source, second, parent, branch)
        status = bridge.forward_child(source, second, parent, branch)
        assert status.publication is (Publication.UNKNOWN if listener_fails else Publication.PUBLISHED)
        leaf = append(second, branch, "leaf")
        if listener_fails:
            with pytest.raises(Denied, match="unpublished parent"):
                bridge.forward_child(source, second, branch, leaf)
        else:
            bridge.forward_child(source, second, branch, leaf)
        assert seen == ["A", "B", "A", "B", "branch"] + ([] if listener_fails else ["leaf"])
    finally:
        assert bridge.stop()
