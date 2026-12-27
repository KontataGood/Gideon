from dataclasses import replace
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
