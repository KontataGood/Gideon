"""Run the same synthetic probes against Gideon or the pinned Autom Task bus."""

import os
from collections import deque
from dataclasses import FrozenInstanceError, dataclass
from uuid import UUID, uuid4
from enum import Enum
from hashlib import sha256
from pathlib import Path

import pytest

from gideon.core.event import Event
from gideon.core.event_bus import EventBus
from gideon.core.ingress_bridge import BridgeReceipt, IngressBridge, ProcessSignal, Publication


class ProcessKind(Enum):
    """Test-only routing keys. Gideon has no native process event types."""
    PROCESS_STARTED = "process_started"
    PROCESS_STOPPED = "process_stopped"


# KontataGood/autom-task 55e8bc8529e759a86ff24388906ef62c20ee02cd
PINNED = {
    "event.py": "17de4311fed38fadfb9f8a9a87ff651cfa0f84cd751276eee6797048fa52ce54",
    "event_bus.py": "344202cfa9f592d01ffad6eb75cf62be6a1257e0a208395cc3499b245ba9a410",
    "event_type.py": "a6dcf504b6b843a3cf6e0fb95989b44ff07cae3eabc916f8c4d9b7c31514ccfe",
}


@pytest.fixture(scope="module")
def backend(tmp_path_factory):
    root = os.environ.get("AUTOM_TASK_ROOT")
    if root is None:
        yield EventBus, Event, ProcessKind
        return

    # Stage only checked bytes, never the application or its tracked environment.
    import sys
    if "app" in sys.modules:
        pytest.fail("Run the Autom Task contract in an isolated interpreter")
    base = tmp_path_factory.mktemp("event_contract")
    core = base / "app" / "core"
    core.mkdir(parents=True)
    for package in (core, core.parent):
        (package / "__init__.py").touch()
    for name, digest in PINNED.items():
        source = (Path(root) / "app" / "core" / name).read_bytes()
        if sha256(source).hexdigest() != digest:
            pytest.fail(f"Unexpected Autom Task revision for {name}")
        (core / name).write_bytes(source)

    with pytest.MonkeyPatch.context() as patch:
        patch.syspath_prepend(str(base))
        try:
            from app.core.event import Event as ExternalEvent
            from app.core.event_bus import EventBus as ExternalBus
            from app.core.event_type import EventType as ExternalKind
            yield ExternalBus, ExternalEvent, ExternalKind
        finally:
            for module in ("app.core.event_bus", "app.core.event", "app.core.event_type",
                           "app.core", "app"):
                sys.modules.pop(module, None)


@pytest.fixture
def scenario(backend):
    bus, event, kind = backend

    def make(key, process="Synthetic.exe"):
        fields = {} if event is Event else {"source": "ProcessWatcher"}
        return event(type=key, data={"process": process}, **fields)

    return bus(), make(kind.PROCESS_STARTED), make(kind.PROCESS_STOPPED)


def test_empty_queue_and_no_replay(scenario):
    bus, start, stop = scenario
    pending = deque()
    bus.publish(start)
    bus.subscribe_all(pending.append)
    assert not pending
    bus.publish(stop)
    assert pending.popleft() is stop
    assert not pending


def test_order_filter_and_payload(scenario):
    bus, start, stop = scenario
    seen = []
    bus.subscribe_all(lambda e: seen.append(("all", e)))
    bus.subscribe(start.type, lambda e: seen.append(("typed", e)))
    for event in (start, stop):
        bus.publish(event)
        assert event.data == {"process": "Synthetic.exe"}
        if type(event) is not Event:
            assert event.source == "ProcessWatcher"
            assert event.timestamp.tzinfo is None
    assert seen == [("typed", start), ("all", start), ("all", stop)]


def test_duplicate_and_absent_unsubscribe(scenario):
    bus, start, _ = scenario
    seen = []
    callback = seen.append
    bus.subscribe(start.type, callback)
    bus.subscribe(start.type, callback)
    bus.unsubscribe(start.type, callback)
    bus.publish(start)
    bus.unsubscribe(start.type, callback)
    bus.unsubscribe(start.type, callback)
    bus.publish(start)
    assert seen == [start]


def test_mutation_during_delivery_is_a_known_difference(scenario):
    bus, start, _ = scenario
    seen = []

    def first(event):
        bus.unsubscribe(event.type, first)
        seen.append("first")

    bus.subscribe(start.type, first)
    bus.subscribe(start.type, lambda _: seen.append("next"))
    bus.publish(start)
    bus.publish(start)
    if type(bus) is EventBus:
        assert seen == ["first", "next", "next"]
        assert callable(bus.unsubscribe_all)
    else:
        assert seen == ["first", "next"]
        assert not hasattr(bus, "unsubscribe_all")


def test_error_stops_delivery_without_retry(scenario):
    bus, start, _ = scenario
    seen = []

    def reject(event):
        seen.append("failed")
        raise RuntimeError("synthetic")

    bus.subscribe(start.type, reject)
    bus.subscribe_all(seen.append)
    with pytest.raises(RuntimeError, match="synthetic"):
        bus.publish(start)
    assert seen == ["failed"]
    bus.unsubscribe(start.type, reject)
    bus.publish(start)
    assert seen == ["failed", start]


def test_native_reentry_needs_an_external_guard(scenario):
    bus, start, _ = scenario
    seen = []

    def reenter(event):
        seen.append(event)
        if len(seen) == 1:
            bus.publish(event)

    bus.subscribe_all(reenter)
    bus.publish(start)
    assert seen == [start, start]


@pytest.mark.parametrize("mode, expected", [
    ("self", 1), ("pair", 2), ("fresh", 4),
])
def test_candidate_guard_bounds_one_synthetic_chain(scenario, mode, expected):
    # Test harness only. No automation rules, threads, or native event sources.
    bus, start, stop = scenario
    pending = deque([start])
    delivered = []

    def enqueue(event):
        if mode == "fresh":
            pending.append(type(start)(
                type=start.type, data={"process": f"Fake{len(delivered)}"},
                **({} if type(start) is Event else {"source": "ProcessWatcher"}),
            ))
        else:
            pending.append(stop if mode == "pair" and event is start else start)

    bus.subscribe_all(enqueue)
    seen = set()
    while pending:
        event = pending.popleft()
        key = (event.type.name, event.data["process"])
        if key in seen or len(seen) >= 4:
            break
        seen.add(key)
        delivered.append(event)
        bus.publish(event)
    assert len(delivered) == expected
    assert not pending


def test_subscribers_share_mutable_data(scenario):
    bus, start, _ = scenario
    seen = []
    bus.subscribe(start.type, lambda event: event.data.update(process="Changed.exe"))
    bus.subscribe_all(lambda event: seen.append(event.data["process"]))
    bus.publish(start)
    assert seen == ["Changed.exe"]


def test_missing_process_is_not_validated_by_either_bus(scenario):
    bus, start, _ = scenario
    start.data.clear()
    seen = []
    bus.subscribe_all(lambda event: seen.append(event.data.copy()))
    bus.publish(start)
    assert seen == [{}]


# Candidate v1, deliberately confined to the synthetic contract suite.
@dataclass(frozen=True)
class Snapshot:
    event_id: UUID
    root_id: UUID
    cause_id: UUID | None
    depth: int
    kind: str
    process: str
    source: str = "autom-task.ProcessWatcher"


class Chain:
    def __init__(self, kinds):
        self.kinds = kinds
        self.pending = deque()
        self.delivered = {}
        self.seen = set()
        self.closed = False

    def accept(self, kind, source, data, *, trusted, parent=None):
        if self.closed or trusted is not True or type(source) is not str or source != "ProcessWatcher":
            return "denied"
        if type(kind) is not self.kinds or kind.name not in ("PROCESS_STARTED", "PROCESS_STOPPED"):
            return "kind"
        if type(data) is not dict or data.keys() != {"process"}:
            return "shape"
        name = data["process"]
        if (type(name) is not str or not name.strip() or not name.isprintable()
                or len(name) > 255 or len(name.encode()) > 255):
            return "name"
        if parent is None:
            if self.seen:
                return "root"
        elif type(parent) is not Snapshot or self.delivered.get(parent.event_id) is not parent:
            return "cause"
        depth = 0 if parent is None else parent.depth + 1
        key = kind.name, name
        if key in self.seen:
            return "repeat"
        if depth > 2:
            return "depth"
        if len(self.seen) >= 4:
            return "budget"
        if len(self.pending) >= 2:
            return "full"
        uid = uuid4()
        item = Snapshot(uid, uid if parent is None else parent.root_id,
                        None if parent is None else parent.event_id, depth, *key)
        self.seen.add(key)
        self.pending.append(item)
        return item

    def take(self):
        item = self.pending.popleft()
        self.delivered[item.event_id] = item
        return item

    def stop(self):
        self.closed = True
        self.pending.clear()
        self.delivered.clear()
        self.seen.clear()


def offer(chain, event, parent=None):
    return chain.accept(event.type, getattr(event, "source", "ProcessWatcher"),
                        event.data, trusted=True, parent=parent)


def test_candidate_ingress(backend, scenario):
    _, start, stop = scenario
    chain = Chain(backend[2])
    for kind, source, data, trusted in [
        (start.type, "ProcessWatcher", start.data, False),
        (start.type, "unknown", start.data, True),
        (start.type.value, "ProcessWatcher", start.data, True),
        (stop.type, "ProcessWatcher", {}, True),
        (stop.type, "ProcessWatcher", dict(stop.data, root_id="override"), True),
    ]:
        assert isinstance(chain.accept(kind, source, data, trusted=trusted), str)
    for name in (None, [], " ", "x\n", "я" * 128):
        assert chain.accept(start.type, "ProcessWatcher", {"process": name}, trusted=True) == "name"
    assert not chain.pending
    root = offer(chain, start)
    start.data.clear()
    assert chain.take() is root
    assert root.event_id == root.root_id and root.cause_id is None
    assert (root.source, root.kind, root.process) == (
        "autom-task.ProcessWatcher", "PROCESS_STARTED", "Synthetic.exe",
    )
    with pytest.raises(FrozenInstanceError):
        root.process = "changed"


def test_candidate_interleaved_roots_and_delayed_cycle(backend, scenario):
    _, start, stop = scenario
    a, b = Chain(backend[2]), Chain(backend[2])
    first, second = offer(a, start), offer(b, start)
    assert first.root_id != second.root_id
    assert offer(a, stop, first) == "cause"
    assert a.take() is first and b.take() is second
    assert offer(a, stop, second) == "cause"
    assert offer(a, start) == "root"
    child = offer(a, stop, first)
    assert child.kind == "PROCESS_STOPPED"
    assert child.root_id == child.cause_id == first.event_id != child.event_id
    assert offer(a, stop, first) == "repeat"
    assert a.take() is child
    other = offer(b, stop, second)
    assert offer(a, start, child) == "repeat"
    a.stop()
    assert offer(a, stop, first) == "denied"
    assert b.take() is other and other.root_id == second.root_id


def test_candidate_branch_budgets_and_stop(backend, scenario):
    _, start, _ = scenario
    chain = Chain(backend[2])
    root = offer(chain, start)
    assert chain.take() is root

    def branch(name, parent=root):
        start.data["process"] = name
        return offer(chain, start, parent)

    left, right = branch("L"), branch("R")
    assert branch("C") == "full"
    assert chain.take() is left
    leaf = branch("C", left)
    assert chain.take() is right and chain.take() is leaf
    assert leaf.depth == 2 and leaf.cause_id == left.event_id
    assert branch("D", leaf) == "depth"
    assert branch("D", right) == "budget"
    assert not chain.pending
    fresh = Chain(backend[2])
    offer(fresh, start)
    fresh.stop()
    assert not fresh.pending and offer(fresh, start) == "denied"


def test_global_subscription_added_during_targeted_delivery(scenario):
    bus, start, _ = scenario
    calls = []

    def install(event):
        bus.subscribe_all(calls.append)

    bus.subscribe(start.type, install)
    bus.publish(start)
    bus.unsubscribe(start.type, install)
    bus.publish(start)
    assert calls == ([start] if isinstance(bus, EventBus) else [start, start])


def test_local_ingress_with_pinned_event_types(backend, scenario):
    from gideon.core.event_ingress import EventIngress, Source

    source = Source()
    ingress = EventIngress(source, backend[2], clock=lambda: 17, capacity=2, ttl_ns=5)
    for event in scenario[1:]:
        ticket = ingress.receive(source, event.type, getattr(event, "source", "ProcessWatcher"),
                                 event.data)
        snapshot = ingress.claim(ticket)
        assert snapshot.kind == event.type.name
        assert snapshot.process == event.data["process"]
        assert snapshot.received_ns == 17


def test_snapshot_boundary_after_claim(backend, scenario):
    from gideon.core.event_ingress import EventIngress, Source

    source = Source()
    ingress = EventIngress(source, backend[2], clock=lambda: 17, capacity=3, ttl_ns=5)
    local = EventBus()
    bridge = IngressBridge(ingress, local)
    kind = ProcessSignal.PROCESS_STARTED
    calls = []

    def late(event):
        calls.append(("L", event.data["process"]))

    def install(event):
        local.unsubscribe(kind, install)
        local.subscribe_all(late)

    def next_listener(event):
        calls.append(("next", event.data["process"]))

    def forward(name):
        incoming = scenario[1]
        incoming.data["process"] = name
        key = ingress.prepare(source, incoming.type,
                              getattr(incoming, "source", "ProcessWatcher"),
                              incoming.data)
        bridge.forward(source, key)

    local.subscribe(kind, install)
    local.subscribe(kind, next_listener)
    forward("A")
    assert calls == [("next", "A")]
    forward("B")
    assert calls == [("next", "A"), ("next", "B"), ("L", "B")]
    local.unsubscribe_all(late)
    forward("C")
    assert calls == [("next", "A"), ("next", "B"), ("L", "B"), ("next", "C")]
    assert bridge.stop()


@pytest.fixture
def bridge_host():
    from gideon.core.event_ingress import EventIngress, Source

    now = [10]
    source = Source()
    ingress = EventIngress(source, ProcessKind, clock=lambda: now[0], capacity=1, ttl_ns=5)
    bus = EventBus()
    bridge = IngressBridge(ingress, bus)
    try:
        yield bridge, ingress, source, bus, now
    finally:
        assert bridge.stop()


def test_bridge_recovers_without_republishing(bridge_host):
    from gideon.core.chain_retention import Denied
    from gideon.core.event_ingress import Source

    bridge, ingress, source, bus, now = bridge_host
    seen = []
    bus.subscribe(ProcessSignal.PROCESS_STOPPED, seen.append)
    data = {"process": "demo"}
    key = ingress.prepare(source, ProcessKind.PROCESS_STOPPED, "ProcessWatcher", data)
    data["process"] = "changed"
    with pytest.raises(Denied, match="source"):
        bridge.forward(Source(), key)
    assert not seen
    receipt = ingress.deliver(source, key)  # acknowledgement lost before claim
    assert bridge.receipt(source, key) == BridgeReceipt(receipt.receive_id, Publication.ACCEPTED)
    assert not seen
    assert bridge.forward(source, key) == receipt.receive_id
    now[0] = 14
    assert bridge.receipt(source, key) == BridgeReceipt(receipt.receive_id, Publication.PUBLISHED)
    with pytest.raises(Denied, match="source"):
        bridge.receipt(Source(), key)
    assert bridge.forward(source, key) == receipt.receive_id
    extra = ingress.prepare(source, ProcessKind.PROCESS_STARTED, "ProcessWatcher", data)
    with pytest.raises(Denied, match="full"):
        bridge.forward(source, extra)
    now[0] = 15
    with pytest.raises(Denied, match="inactive"):
        bridge.receipt(source, key)
    with pytest.raises(Denied, match="inactive"):
        bridge.forward(source, key)
    assert [event.data for event in seen] == [{"process": "demo"}]


def test_bridge_listener_failure_is_terminal(bridge_host, monkeypatch):
    from unittest.mock import Mock
    from gideon.core.chain_retention import Denied

    bridge, ingress, source, bus, _ = bridge_host
    key = ingress.prepare(source, ProcessKind.PROCESS_STARTED, "ProcessWatcher", {"process": "a"})
    calls = []

    claim = Mock(wraps=ingress.claim)
    monkeypatch.setattr(ingress, "claim", claim)

    def fail(event):
        calls.append(event)
        with pytest.raises(Denied, match="busy"):
            bridge.forward(source, key)
        raise RuntimeError("listener")

    bus.subscribe_all(fail)
    bus.subscribe_all(calls.append)
    with pytest.raises(RuntimeError, match="listener"):
        bridge.forward(source, key)
    recovered = bridge.forward(source, key)
    assert isinstance(recovered, UUID) and bridge.forward(source, key) == recovered
    assert bridge.receipt(source, key) == BridgeReceipt(recovered, Publication.UNKNOWN)
    claim.assert_called_once()
    assert len(calls) == 1


@pytest.mark.parametrize("before", [True, False])
def test_bridge_revoke_at_claim_or_in_listener(bridge_host, before, monkeypatch):
    from gideon.core.chain_retention import Denied

    bridge, ingress, source, bus, _ = bridge_host
    key = ingress.prepare(source, ProcessKind.PROCESS_STARTED, "ProcessWatcher", {"process": "a"})
    claim = ingress.claim
    calls = []

    def revoke(ticket):
        snapshot = claim(ticket)
        assert bridge.stop() is False
        return snapshot

    def listener(event):
        calls.append(event)
        assert bridge.stop() is False

    bus.subscribe_all(listener)
    if before:
        monkeypatch.setattr(ingress, "claim", revoke)
        with pytest.raises(Denied, match="closed"):
            bridge.forward(source, key)
    else:
        bridge.forward(source, key)
    assert bridge.stop()
    with pytest.raises(Denied, match="closed"):
        bridge.forward(source, key)
    assert len(calls) == int(not before)


@pytest.mark.parametrize("phase", ["before_claim", "after_claim", "publish", "listener", "error"])
def test_bridge_stop_during_forward(bridge_host, monkeypatch, phase):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event as BarrierEvent
    from gideon.core.chain_retention import Denied

    bridge, ingress, source, bus, _ = bridge_host
    key = ingress.prepare(source, ProcessKind.PROCESS_STARTED, "ProcessWatcher", {"process": "a"})
    entered, release = BarrierEvent(), BarrierEvent()
    claim, publish = ingress.claim, bus.publish
    trace = []

    def pause():
        entered.set()
        assert release.wait(5)

    def observe_claim(ticket):
        if phase == "before_claim":
            pause()
        snapshot = claim(ticket)
        trace.append("claimed")
        if phase == "after_claim":
            pause()
        return snapshot

    def observe_publish(event):
        if phase == "publish":  # admitted, before the bus snapshots subscribers
            pause()
        trace.append("published")
        publish(event)

    def listener(event):
        trace.append("listener")
        if phase in ("listener", "error"):
            pause()
            assert bridge.stop() is False
            with pytest.raises(Denied, match="closed"):
                bridge.forward(source, key)
            if phase == "error":
                raise RuntimeError("listener")

    monkeypatch.setattr(ingress, "claim", observe_claim)
    monkeypatch.setattr(bus, "publish", observe_publish)
    bus.subscribe_all(listener)
    bus.subscribe_all(lambda event: trace.append("next"))
    with ThreadPoolExecutor(max_workers=1) as pool:
        active = pool.submit(bridge.forward, source, key)
        try:
            assert entered.wait(2)
            with pytest.raises(Denied, match="busy"):
                bridge.forward(source, key)
            assert bridge.stop() is False
            with pytest.raises(Denied, match="closed"):
                bridge.forward(source, key)
            assert bridge.stop() is False
        finally:
            release.set()
        if phase in ("before_claim", "after_claim"):
            with pytest.raises(Denied, match="closed"):
                active.result(timeout=2)
        elif phase == "error":
            with pytest.raises(RuntimeError, match="listener"):
                active.result(timeout=2)
        else:
            assert isinstance(active.result(timeout=2), UUID)

    assert bridge.stop() is True
    with pytest.raises(Denied, match="closed"):
        bridge.receipt(source, key)
    with pytest.raises(Denied, match="closed"):
        bridge.forward(source, key)
    with pytest.raises(Denied, match="closed"):
        ingress.prepare(source, ProcessKind.PROCESS_STARTED, "ProcessWatcher", {"process": "b"})
    if phase == "before_claim":
        assert trace == []
    elif phase == "after_claim":
        assert trace == ["claimed"]
    else:
        expected = ["claimed", "published", "listener"]
        assert trace == (expected if phase == "error" else expected + ["next"])


def test_bridge_receipt_never_admits_or_replays_a_claim(bridge_host):
    from gideon.core.chain_retention import Denied

    bridge, ingress, source, bus, _ = bridge_host
    seen = []
    bus.subscribe_all(seen.append)
    key = ingress.prepare(source, ProcessKind.PROCESS_STARTED, "ProcessWatcher", {"process": "a"})
    with pytest.raises(Denied, match="inactive"):
        bridge.receipt(source, key)
    assert ingress.take() is None
    status = ingress.deliver(source, key)
    ingress.claim(status.pending)
    assert bridge.receipt(source, key) == BridgeReceipt(status.receive_id, Publication.UNKNOWN)
    assert bridge.forward(source, key) == status.receive_id
    assert not seen


def test_bridge_publication_with_no_listeners_is_local(bridge_host):
    from gideon.core.chain_retention import Denied

    bridge, ingress, source, _, _ = bridge_host
    key = ingress.prepare(source, ProcessKind.PROCESS_STARTED, "ProcessWatcher", {"process": "a"})
    bridge.forward(source, key)  # lost response
    receipt = bridge.receipt(source, key)
    assert receipt.publication is Publication.PUBLISHED

    with pytest.raises(Denied, match="bound"):
        IngressBridge(ingress, EventBus())
    assert bridge.receipt(source, key) == receipt


def test_only_one_bus_can_bind_and_publish():
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from gideon.core.chain_retention import Denied
    from gideon.core.event_ingress import EventIngress, Source

    source = Source()
    ingress = EventIngress(source, ProcessKind, clock=lambda: 10, capacity=1, ttl_ns=5)
    buses = [EventBus(), EventBus()]
    calls = []
    start = Barrier(2)

    def bind(index):
        buses[index].subscribe_all(lambda event: calls.append(index))
        start.wait(timeout=5)
        try:
            return IngressBridge(ingress, buses[index])
        except Denied as error:
            assert str(error) == "bound"
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        bridges = list(pool.map(bind, range(2)))
    (winner,) = [i for i, item in enumerate(bridges) if item is not None]
    bridge = bridges[winner]
    key = ingress.prepare(source, ProcessKind.PROCESS_STARTED, "ProcessWatcher", {"process": "a"})
    uid = bridge.forward(source, key)
    assert bridge.receipt(source, key) == BridgeReceipt(uid, Publication.PUBLISHED)
    assert bridge.forward(source, key) == uid
    assert calls == [winner]
    assert bridge.stop()
    with pytest.raises(Denied, match="closed"):
        IngressBridge(ingress, buses[1 - winner])


@pytest.mark.parametrize("phase", ["external_claim", "expiry", "stop"])
def test_bridge_confirmation_race(bridge_host, monkeypatch, phase):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event as Signal
    from gideon.core.chain_retention import Denied

    bridge, ingress, source, bus, clock = bridge_host
    key = ingress.prepare(source, ProcessKind.PROCESS_STARTED, "ProcessWatcher", {"process": "a"})
    status = ingress.deliver(source, key)
    entered, release = Signal(), Signal()
    original = ingress.claim
    calls = []

    def pause():
        entered.set()
        assert release.wait(5)

    def delayed_claim(ticket):
        pause()
        return original(ticket)

    def listener(event):
        calls.append(event)
        if phase != "external_claim":
            pause()

    bus.subscribe_all(listener)
    if phase == "external_claim":
        monkeypatch.setattr(ingress, "claim", delayed_claim)
    with ThreadPoolExecutor(max_workers=1) as pool:
        active = pool.submit(bridge.forward, source, key)
        try:
            assert entered.wait(2)
            with pytest.raises(Denied, match="busy"):
                bridge.receipt(source, key)
            if phase == "external_claim":
                original(status.pending)
            else:
                with pytest.raises(Denied, match="claimed"):
                    original(status.pending)
                if phase == "expiry":
                    clock[0] = 15
                    with pytest.raises(Denied, match="inactive"):
                        ingress.deliver(source, key)
                else:
                    assert bridge.stop() is False
        finally:
            release.set()
        if phase == "external_claim":
            with pytest.raises(Denied, match="claimed"):
                active.result(timeout=2)
            assert bridge.receipt(source, key).publication is Publication.UNKNOWN
            assert bridge.forward(source, key) == status.receive_id
            assert not calls
        else:
            assert active.result(timeout=2) == status.receive_id
            reason = "inactive" if phase == "expiry" else "closed"
            with pytest.raises(Denied, match=reason):
                bridge.receipt(source, key)
            with pytest.raises(Denied, match=reason):
                bridge.forward(source, key)
            assert len(calls) == 1


@dataclass(frozen=True)
class SourceOffer:
    source_id: str
    epoch: int
    event_id: str
    issued: int
    ttl: int
    process: str = "demo"


class Delivery(Enum):
    FIRST = "first"
    REPLAY = "replay"
    UNKNOWN = "unknown"
    DENIED = "denied"


class SourceFixture:
    """Two authenticated peers and a fixed, trusted issuance ledger. No dispatch."""

    def __init__(self):
        self.peers = {object(): "a" * 32, object(): "b" * 32}
        self.issued = {
            (source, 7, event): SourceOffer(source, 7, event, 100, 10)
            for source in self.peers.values() for event in ("1" * 32, "2" * 32)
        }
        self.receipts = {}
        self.last = 0
        self.read_only = False

    def receive(self, peer, offer, now):
        import re

        denied = (Delivery.DENIED, None)
        if type(now) is not int or now < self.last:
            self.read_only = True
            return denied
        self.last = now
        if (type(peer) is not object or type(offer) is not SourceOffer
                or any(type(uid) is not str or not re.fullmatch("[0-9a-f]{32}", uid)
                       for uid in (offer.source_id, offer.event_id))
                or self.peers.get(peer) != offer.source_id
                or type(offer.epoch) is not int or not 1 <= offer.epoch < 2**63
                or type(offer.ttl) is not int or not 1 <= offer.ttl <= 10
                or type(offer.issued) is not int or not 0 <= offer.issued <= now < offer.issued + offer.ttl
                or type(offer.process) is not str):
            return denied
        key = (offer.source_id, offer.epoch, offer.event_id)
        if self.issued.get(key) != offer:
            return denied
        if key in self.receipts:
            original = self.receipts[key]
            return (Delivery.REPLAY if original is not None else Delivery.UNKNOWN, original)
        if self.read_only:
            return Delivery.UNKNOWN, None
        self.receipts[key] = uuid4()  # Receipt only. Sender identity precedes delivery.
        return Delivery.FIRST, self.receipts[key]


def test_source_receipt_recovery_is_read_only():
    host = SourceFixture()
    a, b = host.peers
    first, other, independent, unseen = host.issued.values()
    status, original = host.receive(a, first, 100)
    assert status is Delivery.FIRST
    assert host.receive(a, first, 101) == (Delivery.REPLAY, original)
    assert host.receive(b, first, 101) == (Delivery.DENIED, None)
    for peer, offer in ((b, independent), (a, other)):
        assert host.receive(peer, offer, 101)[0] is Delivery.FIRST
    assert len(set(host.receipts.values())) == 3
    host.receipts[(other.source_id, other.epoch, other.event_id)] = None
    assert host.receive(a, other, 102) == (Delivery.UNKNOWN, None)

    # Simulate only trusted recovery evidence, never infer rollback from absence.
    recovered = SourceFixture()
    recovered.read_only = True
    recovered.receipts = host.receipts.copy()
    new_a, new_b = recovered.peers
    assert recovered.receive(a, first, 103) == (Delivery.DENIED, None)
    assert recovered.receive(new_a, first, 103) == (Delivery.REPLAY, original)
    assert recovered.receive(new_a, other, 103) == (Delivery.UNKNOWN, None)
    assert recovered.receive(new_b, unseen, 103) == (Delivery.UNKNOWN, None)
    assert recovered.receive(new_a, first, 110) == (Delivery.DENIED, None)
    assert recovered.receipts == host.receipts


def test_source_offer_cannot_refresh_or_rebind():
    from dataclasses import replace

    host = SourceFixture()
    peer = next(iter(host.peers))
    offer = next(iter(host.issued.values()))
    for patch in ({"source_id": "A" * 32}, {"event_id": "unknown"}, {"event_id": "3" * 32},
                  {"epoch": True}, {"epoch": 8}, {"issued": 101}, {"ttl": 11},
                  {"ttl": True}, {"ttl": 9}, {"process": "different"}):
        assert host.receive(peer, replace(offer, **patch), 101) == (Delivery.DENIED, None)
    assert host.receive(peer, offer, 100) == (Delivery.DENIED, None)
    assert host.receive(peer, offer, 102) == (Delivery.UNKNOWN, None)
    assert not host.receipts


class JournalStep(Enum):
    ACCEPTED = "accepted"
    CLAIMED = "claimed"
    ACKNOWLEDGED = "acknowledged"


class DeliveryJournal(SourceFixture):
    """Sequential fault model. Only a first admission may cross the claim boundary."""

    def __init__(self):
        super().__init__()
        self.steps = {}

    def restart(self):
        recovered = DeliveryJournal()
        recovered.read_only = True
        recovered.last = self.last
        recovered.receipts = self.receipts.copy()
        recovered.steps = self.steps.copy()
        return recovered

    def handle(self, peer, offer, clock, publish):
        status, uid = self.receive(peer, offer, clock())

        def live(stage):
            if self.receipts.get((offer.source_id, offer.epoch, offer.event_id)) != uid:
                return False
            observed = self.receive(peer, offer, clock())
            return (not self.read_only and observed == (Delivery.REPLAY, uid)
                    and self.steps.get(uid) is stage)

        if status is Delivery.DENIED:
            return status, None
        if status is Delivery.FIRST:
            self.steps[uid] = JournalStep.ACCEPTED
            yield "before_claim"
            if not live(JournalStep.ACCEPTED):
                return Delivery.DENIED, None
            self.steps[uid] = JournalStep.CLAIMED
            yield "before_publish"
            if not live(JournalStep.CLAIMED):
                return Delivery.DENIED, None
            publish(uid)
            yield "before_ack"
            self.steps[uid] = JournalStep.ACKNOWLEDGED
            yield "after_ack"
        if uid is None:
            return Delivery.UNKNOWN, None
        publication = {
            JournalStep.ACCEPTED: Publication.ACCEPTED,
            JournalStep.ACKNOWLEDGED: Publication.PUBLISHED,
        }.get(self.steps.get(uid), Publication.UNKNOWN)
        return status, BridgeReceipt(uid, publication)


@pytest.mark.parametrize("cut, calls, expected", [
    ("before_claim", 0, Publication.ACCEPTED),
    ("before_publish", 0, Publication.UNKNOWN),
    ("before_ack", 1, Publication.UNKNOWN),
    ("after_ack", 1, Publication.PUBLISHED),
])
def test_journal_crash_never_resumes_dispatch(cut, calls, expected):
    journal = DeliveryJournal()
    peer = next(iter(journal.peers))
    offer = next(iter(journal.issued.values()))
    published = []

    def publish(uid):
        assert journal.steps[uid] is JournalStep.CLAIMED
        published.append(uid)

    operation = journal.handle(peer, offer, lambda: 100, publish)
    for checkpoint in operation:
        if checkpoint == cut:
            break
    else:
        pytest.fail("Missing crash boundary")
    operation.close()  # Discard the original continuation, including the reply.
    uid, = journal.receipts.values()
    assert published == [uid] * calls
    recovered = journal.restart()
    fresh_peer = next(iter(recovered.peers))

    def retry(actor, tick):
        with pytest.raises(StopIteration) as done:
            next(recovered.handle(actor, offer, lambda: tick, publish))
        return done.value.value

    assert retry(peer, 101) == (Delivery.DENIED, None)
    for tick in (102, 103):
        assert retry(fresh_peer, tick) == (Delivery.REPLAY, BridgeReceipt(uid, expected))
    recovered.steps.clear()  # Missing claim evidence cannot establish safe rollback.
    assert retry(fresh_peer, 104) == (Delivery.REPLAY, BridgeReceipt(uid, Publication.UNKNOWN))
    assert retry(fresh_peer, 110) == (Delivery.DENIED, None)
    assert not recovered.steps and recovered.receipts == journal.receipts
    assert published == [uid] * calls


@pytest.mark.parametrize("cut", ["before_claim", "before_publish", "live"])
def test_source_deadline_before_bridge_admission(cut):
    from gideon.core.event_ingress import EventIngress, Source

    journal = DeliveryJournal()
    peer = next(iter(journal.peers))
    offer = next(iter(journal.issued.values()))
    now = 100
    source, bus = Source(), EventBus()
    ingress = EventIngress(source, ProcessKind, clock=lambda: now, capacity=1, ttl_ns=10)
    bridge = IngressBridge(ingress, bus)
    calls, routes = [], []
    bus.subscribe_all(calls.append)

    def publish(uid):
        key = ingress.prepare(source, ProcessKind.PROCESS_STARTED, "ProcessWatcher",
                              {"process": offer.process})
        routes.append((uid, bridge.forward(source, key)))
        assert bridge.receipt(source, key).publication is Publication.PUBLISHED

    try:
        op = journal.handle(peer, offer, lambda: now, publish)
        assert next(op) == "before_claim"
        if cut != "before_claim":
            assert next(op) == "before_publish"
        now = 109 if cut == "live" else 110
        assert list(op) == (["before_ack", "after_ack"] if cut == "live" else [])
        uid, = journal.receipts.values()
        assert journal.steps[uid] is {
            "before_claim": JournalStep.ACCEPTED,
            "before_publish": JournalStep.CLAIMED,
            "live": JournalStep.ACKNOWLEDGED,
        }[cut]
        retry = journal.handle(peer, offer, lambda: now, publish)
        with pytest.raises(StopIteration) as result:
            next(retry)
        if cut == "live":
            assert result.value.value == (Delivery.REPLAY, BridgeReceipt(uid, Publication.PUBLISHED))
            assert routes[0][0] == uid
        else:
            assert result.value.value == (Delivery.DENIED, None)
        assert len(routes) == len(calls) == int(cut == "live")
    finally:
        assert bridge.stop()


# Autom Task 55e8bc85: event_bus.py:171-175, process_watcher.py:167-207.
# Only the started delta. The upstream bus ignores callback return values.
class StartedDelta:
    def __init__(self):
        self.previous = set()

    def poll(self, current, typed, global_listeners):
        for name in current - self.previous:
            for callback in typed:
                callback(name)
            for callback in global_listeners:
                callback(name)
        self.previous = current


class SubscriberStatus(Enum):
    PUBLISHED = "published"
    UNKNOWN = "unknown"


def test_unguarded_failure_prevents_upstream_snapshot_commit():
    delta, later = StartedDelta(), []

    def fail(name):
        raise RuntimeError("synthetic")

    try:
        delta.poll({"demo"}, [fail], [later.append])
    except RuntimeError as error:
        assert str(error) == "synthetic"
    else:
        raise AssertionError("Expected unguarded callback failure")
    assert not later and not delta.previous


def test_isolated_subscriber_preserves_delta_and_never_replays_unknown():
    from gideon.core.event_ingress import EventIngress, Source

    source, bus = Source(), EventBus()
    ingress = EventIngress(source, ProcessKind, clock=lambda: 100, capacity=2, ttl_ns=10)
    bridge = IngressBridge(ingress, bus)
    delta, later, attempts, reports = StartedDelta(), [], [], []

    def listener(event):
        name = event.data["process"]
        attempts.append(name)
        if name == "demo":
            raise RuntimeError("private synthetic detail")

    def subscriber(name):
        # Local status channel. Never retry prepare or forward on failure.
        status = SubscriberStatus.UNKNOWN
        try:
            key = ingress.prepare(source, ProcessKind.PROCESS_STARTED,
                                  "ProcessWatcher", {"process": name})
            bridge.forward(source, key)
            if bridge.receipt(source, key).publication is Publication.PUBLISHED:
                status = SubscriberStatus.PUBLISHED
        except Exception:
            status = SubscriberStatus.UNKNOWN
        reports.append(status)

    bus.subscribe_all(listener)
    try:
        delta.poll({"demo"}, [subscriber], [later.append])
        assert delta.previous == {"demo"}
        assert reports == [SubscriberStatus.UNKNOWN]
        delta.poll({"demo"}, [subscriber], [later.append])
        delta.poll({"demo", "next"}, [subscriber], [later.append])
        assert attempts == later == ["demo", "next"]
        assert reports == [SubscriberStatus.UNKNOWN, SubscriberStatus.PUBLISHED]
        assert delta.previous == {"demo", "next"}
    finally:
        assert bridge.stop()
