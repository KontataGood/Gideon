"""Run the same synthetic probes against Gideon or the pinned Autom Task bus."""

import os
from collections import deque
from enum import Enum
from hashlib import sha256
from pathlib import Path

import pytest

from gideon.core.event import Event
from gideon.core.event_bus import EventBus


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
