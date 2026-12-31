from dataclasses import replace
from unittest.mock import Mock

import pytest

from gideon.permissions import LocalPermissions, Operation, Origin, Scope, ToolName


CHECK = Scope(Origin.DIRECT, ToolName.PROCESS, Operation.CHECK, "Demo")
STOP = replace(CHECK, operation=Operation.STOP)
OPEN = Scope(Origin.DIRECT, ToolName.APPLICATION, Operation.OPEN, "Demo")


@pytest.fixture
def clock():
    return Mock(return_value=100.0)


@pytest.fixture
def manager(clock):
    return LocalPermissions(clock=clock)


@pytest.mark.parametrize("resource", [
    "", " ", "*", "Demo*", "Demo?", "Demo[12]", " Demo", "Demo ", "-Demo",
    "../Demo", "a\\b", "a\nb", "https://example.invalid", "x" * 129, None,
])
def test_invalid_resource(resource):
    with pytest.raises(ValueError):
        replace(CHECK, resource=resource)


@pytest.mark.parametrize("change", [
    {"origin": "direct"}, {"tool": "process"}, {"operation": "stop"},
    {"operation": Operation.OPEN}, {"tool": ToolName.APPLICATION},
])
def test_invalid_scope(change):
    with pytest.raises(ValueError):
        replace(CHECK, **change)


@pytest.mark.parametrize("ttl", [0, -1, True, 0.5, 301, None, float("nan"), float("inf")])
def test_invalid_lifetime(manager, ttl):
    with pytest.raises(ValueError):
        manager.grant(CHECK, ttl)
    assert manager.prepare(CHECK) is None


@pytest.mark.parametrize("other", [
    STOP, OPEN, replace(CHECK, resource="demo"), replace(CHECK, origin=Origin.AI),
])
def test_exact_match_only(manager, other):
    manager.grant(CHECK, 10)
    assert manager.prepare(other, lambda: True) is None


def test_default_deny_and_no_persistence(manager):
    confirm = Mock(return_value=True)
    assert manager.prepare(STOP, confirm) is None
    confirm.assert_not_called()
    manager.grant(CHECK, 300)
    assert LocalPermissions().prepare(CHECK) is None
    assert "Demo" not in repr(CHECK)


@pytest.mark.parametrize("scope", [STOP, OPEN])
@pytest.mark.parametrize("answer", [False, None, 1, "yes"])
def test_high_risk_needs_explicit_confirmation(manager, scope, answer):
    manager.grant(scope, 10)
    assert manager.prepare(scope) is None
    assert manager.prepare(scope, lambda: answer) is None


def test_one_use_confirmation(manager):
    manager.grant(STOP, 10)
    permit = manager.prepare(STOP, lambda: True)
    assert permit.consume()
    assert not permit.consume()
    assert manager.prepare(STOP) is None


def test_expiry_boundary(manager, clock):
    manager.grant(CHECK, 10)
    permit = manager.prepare(CHECK)
    clock.return_value = 109.999
    assert permit.valid()
    clock.return_value = 110
    assert not permit.consume()
    assert manager.prepare(CHECK) is None


def test_replacement_never_revives_old_permit(manager):
    manager.grant(CHECK, 10)
    old = manager.prepare(CHECK)
    manager.grant(CHECK, 20)
    assert not old.consume()
    current = manager.prepare(CHECK)
    manager.revoke(CHECK)
    manager.revoke(CHECK)
    assert not current.consume()
    assert manager.prepare(CHECK) is None


def test_revoke_while_confirming(manager):
    manager.grant(STOP, 10)

    def confirm():
        manager.revoke(STOP)
        manager.grant(STOP, 10)
        return True

    assert manager.prepare(STOP, confirm) is None


def test_expiry_while_confirming(manager, clock):
    manager.grant(OPEN, 1)

    def confirm():
        clock.return_value += 1
        return True

    assert manager.prepare(OPEN, confirm) is None


def test_permit_copy_shares_consumption_state(manager):
    from copy import deepcopy

    manager.grant(STOP, 10)
    permit = manager.prepare(STOP, lambda: True)
    copy = deepcopy(permit)
    assert copy.consume()
    assert not permit.valid()
    assert not permit.consume()


def test_non_scope_and_invalid_clock_fail_closed(manager, clock):
    assert manager.prepare("*") is None
    with pytest.raises(ValueError):
        manager.grant("*", 10)
    clock.return_value = float("nan")
    with pytest.raises(ValueError):
        manager.grant(CHECK, 10)


def test_expired_permit_cannot_revive_after_clock_rollback(manager, clock):
    manager.grant(STOP, 10)
    permit = manager.prepare(STOP, lambda: True)
    clock.return_value = 110
    assert not permit.valid()
    clock.return_value = 105
    assert not permit.consume()
    assert manager.active() == ()


@pytest.mark.parametrize("bad", [float("-inf"), float("nan"), False, 99, RuntimeError()])
def test_clock_fault_retires_grants_during_confirmation(manager, clock, bad):
    manager.grant(STOP, 10)
    manager.grant(CHECK, 10)
    prior = manager.prepare(CHECK)

    def confirm():
        clock.side_effect = [bad]
        return True

    assert manager.prepare(STOP, confirm) is None
    clock.side_effect = None
    assert not prior.consume()
    assert manager.active() == ()
    manager.grant(CHECK, 1)
    assert manager.prepare(CHECK).consume()


def test_clock_interrupt_during_consume_retires_confirmed_permit(manager, clock):
    from asyncio import CancelledError

    manager.grant(CHECK, 10)
    manager.grant(STOP, 10)
    other = manager.prepare(CHECK)
    confirmed = manager.prepare(STOP, lambda: True)
    interrupted = CancelledError()
    clock.side_effect = interrupted
    with pytest.raises(CancelledError) as caught:
        confirmed.consume()
    assert caught.value is interrupted
    clock.side_effect = None
    assert not confirmed.consume()
    assert not other.valid()
    assert manager.active() == ()
    manager.grant(STOP, 10)
    assert not confirmed.consume()
    assert manager.prepare(STOP) is None
    assert manager.prepare(STOP, lambda: True).consume()
