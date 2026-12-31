from dataclasses import replace
from unittest.mock import Mock

import pytest

from gideon.permissions import LocalPermissions, Operation, Origin, Scope, ToolName
from gideon.resource_identity import (
    Application, FileIdentity, LocalSession, Process, ResourceGuard, Window,
)


FILE = FileIdentity("/apps/Demo", "volume-1", "file-1", 1, symlink_free=True)
APP = Application("org.demo", 1, FILE)
PROCESS = Process(15, 101, APP)
WINDOW = Window(30, 7, PROCESS)
STOP = Scope(Origin.DIRECT, ToolName.PROCESS, Operation.STOP, "Demo")
OPEN = Scope(Origin.DIRECT, ToolName.APPLICATION, Operation.OPEN, "Demo")


class FakePlatform:
    def __init__(self):
        self.target = WINDOW
        self.effects = []

    def resolve(self, scope):
        return self.target

    def apply(self, approval):
        # Single-threaded substitute for a pinned native object.
        pinned = self.target
        if approval is not None and approval.consume(approval.scope, pinned):
            self.effects.append(pinned)


@pytest.fixture
def rig():
    clock = Mock(return_value=1)
    grants = LocalPermissions(clock=clock)
    platform = FakePlatform()
    channel = Mock()
    channel.session.return_value = LocalSession()
    channel.confirm.return_value = True
    guard = ResourceGuard(grants, platform, channel)
    return grants, platform, channel, guard, clock


@pytest.mark.parametrize("path", [
    "", "/", "Demo", "./Demo", "/apps/../Demo", "/apps/./Demo", "//apps/Demo",
    "/apps//Demo", "/apps/Demo/", "/apps/De\x00mo", "/apps/De\nmo", "/apps/*",
    "C:\\Demo",
])
def test_paths_must_already_be_canonical(path):
    with pytest.raises(ValueError):
        replace(FILE, path=path)


@pytest.mark.parametrize("change", [
    {"symlink_free": False}, {"symlink_free": None}, {"symlink_free": 1},
    {"volume": ""}, {"object_id": "*"}, {"revision": True}, {"revision": 0},
])
def test_unknown_path_provenance_or_identity(change):
    with pytest.raises(ValueError):
        replace(FILE, **change)


@pytest.mark.parametrize("target, change", [
    (APP, {"app_id": ""}), (APP, {"revision": -1}), (APP, {"file": None}),
    (PROCESS, {"pid": True}), (PROCESS, {"started": 0}), (PROCESS, {"app": "Demo"}),
    (WINDOW, {"handle": 0}), (WINDOW, {"generation": None}), (WINDOW, {"owner": None}),
])
def test_reject_partial_identity(target, change):
    with pytest.raises(ValueError):
        replace(target, **change)


@pytest.mark.parametrize("new_target", [
    None, "Demo", APP, PROCESS, replace(WINDOW, generation=8), replace(WINDOW, handle=31),
    replace(WINDOW, owner=replace(PROCESS, pid=16)),
    replace(WINDOW, owner=replace(PROCESS, started=102)),
])
def test_reject_reused_or_missing_process_and_window(rig, new_target):
    grants, platform, _, guard, _ = rig
    grants.grant(STOP, 10)
    approval = guard.prepare(STOP)
    platform.target = new_target
    platform.apply(approval)
    platform.target = WINDOW
    platform.apply(approval)
    assert not platform.effects


@pytest.mark.parametrize("replacement", [
    replace(APP, revision=2), replace(APP, app_id="org.other"),
    replace(APP, file=replace(FILE, volume="other")),
    replace(APP, file=replace(FILE, object_id="other")),
    replace(APP, file=replace(FILE, path="/other/Demo")),
    replace(APP, file=replace(FILE, revision=2)),
])
def test_reject_replaced_application(rig, replacement):
    grants, platform, _, guard, _ = rig
    platform.target = APP
    grants.grant(OPEN, 10)
    approval = guard.prepare(OPEN)
    platform.target = replacement
    platform.apply(approval)
    assert not platform.effects


@pytest.mark.parametrize("target", [None, APP, "unknown", [PROCESS, PROCESS]])
def test_no_prompt_for_unknown_ambiguous_or_wrong_kind(rig, target):
    grants, platform, channel, guard, _ = rig
    grants.grant(STOP, 10)
    platform.target = target
    assert guard.prepare(STOP) is None
    channel.confirm.assert_not_called()


@pytest.mark.parametrize("session", [None, True, "local", LocalSession()])
def test_channel_disconnected_or_replaced(rig, session):
    grants, platform, channel, guard, _ = rig
    grants.grant(STOP, 10)
    approval = guard.prepare(STOP)
    channel.session.return_value = session
    platform.apply(approval)
    assert not platform.effects


@pytest.mark.parametrize("change", ["session", "resource", "revoke", "expiry"])
def test_changes_during_confirmation(rig, change):
    grants, platform, channel, guard, clock = rig
    grants.grant(STOP, 10)

    def confirm(scope, target):
        if change == "session":
            channel.session.return_value = LocalSession()
        elif change == "resource":
            platform.target = replace(WINDOW, generation=9)
        elif change == "revoke":
            grants.revoke(STOP)
        else:
            clock.return_value = 11
        return True

    channel.confirm.side_effect = confirm
    assert guard.prepare(STOP) is None


def test_no_grant_no_ai_and_no_replay(rig):
    grants, platform, channel, guard, _ = rig
    assert guard.prepare(STOP) is None
    ai_scope = replace(STOP, origin=Origin.AI)
    grants.grant(ai_scope, 10)
    assert guard.prepare(ai_scope) is None
    channel.confirm.assert_not_called()
    grants.grant(STOP, 10)
    approval = guard.prepare(STOP)
    channel.confirm.assert_called_once_with(STOP, WINDOW)
    platform.apply(approval)
    platform.apply(approval)
    assert platform.effects == [WINDOW]


@pytest.mark.parametrize("target, scope", [(APP, OPEN), (PROCESS, STOP), (WINDOW, STOP)])
def test_exact_pinned_target(rig, target, scope):
    grants, platform, _, guard, _ = rig
    platform.target = target
    grants.grant(scope, 10)
    platform.apply(guard.prepare(scope))
    assert platform.effects == [target]


@pytest.mark.parametrize("failure", ["resolver", "session", "confirm", "lost", "truthy"])
def test_adapter_failures_deny(rig, failure):
    grants, platform, channel, guard, _ = rig
    grants.grant(STOP, 10)
    if failure == "resolver":
        platform.resolve = Mock(side_effect=OSError())
    elif failure == "session":
        channel.session.side_effect = OSError()
    elif failure == "confirm":
        channel.confirm.side_effect = EOFError()
    elif failure == "lost":
        channel.session.return_value = None
    else:
        channel.confirm.return_value = 1
    assert guard.prepare(STOP) is None
    assert not platform.effects


@pytest.mark.parametrize("change", ["target", "scope", "revoke", "expiry", "error"])
def test_failed_final_check_burns_approval(rig, change):
    from copy import deepcopy

    grants, platform, _, guard, clock = rig
    grants.grant(STOP, 10)
    approval = guard.prepare(STOP)
    duplicate = deepcopy(approval)
    scope, pinned = STOP, WINDOW
    if change == "target":
        pinned = replace(WINDOW, handle=33)
    elif change == "scope":
        scope = replace(STOP, operation=Operation.CHECK)
    elif change == "revoke":
        grants.revoke(STOP)
    elif change == "expiry":
        clock.return_value = 11
    else:
        platform.resolve = Mock(side_effect=OSError())
    assert not approval.consume(scope, pinned)
    assert not duplicate.consume(STOP, WINDOW)


def test_absent_grant_does_not_query_platform(rig):
    _, platform, channel, guard, _ = rig
    platform.resolve = Mock()
    assert guard.prepare(STOP) is None
    platform.resolve.assert_not_called()
    channel.session.assert_not_called()


@pytest.mark.parametrize("change", ["revoked", "expired", "reissued"])
def test_retired_approval_skips_final_resource_lookup(rig, change):
    grants, platform, channel, guard, clock = rig
    grants.grant(STOP, 10)
    approval = guard.prepare(STOP)
    if change == "expired":
        clock.return_value = 11
    else:
        grants.revoke(STOP)
        if change == "reissued":
            grants.grant(STOP, 10)
    platform.resolve = Mock(return_value=WINDOW)
    channel.session.reset_mock()
    assert not approval.consume(STOP, WINDOW)
    platform.resolve.assert_not_called()
    channel.session.assert_not_called()


def test_revocation_inside_final_lookup_still_denies(rig):
    grants, platform, _, guard, _ = rig
    grants.grant(STOP, 10)
    approval = guard.prepare(STOP)

    def resolve(scope):
        grants.revoke(scope)
        return WINDOW

    platform.resolve = Mock(side_effect=resolve)
    assert not approval.consume(STOP, WINDOW)
    platform.resolve.assert_called_once_with(STOP)
