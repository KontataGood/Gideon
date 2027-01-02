import json
import sys
from dataclasses import FrozenInstanceError

import pytest

from gideon.core.event import Event
from gideon.core.ingress_bridge import ProcessSignal
from gideon.core.rule_evaluation import (
    Evaluation, EvaluationStatus, SnapshotEvaluation, evaluate_current,
    evaluate_preview, evaluate_snapshot,
)
from gideon.core.preview_repository import (
    AddRule, DeleteRule, PreviewRepository, PreviewSnapshot, ReplaceRule, RevisionConflict,
    SetEnabled, SlotState, StoredPreviews, UnconfirmedWrite,
)
from gideon.core.rule_preview import (
    PreviewEntry, ProcessStartedPreview, decode_preview, decode_preview_set,
    encode_preview, encode_preview_set, parse_process_started,
)


@pytest.fixture
def rule():
    return {
        "name": "Пример",
        "event": "PROCESS_STARTED",
        "conditions": [{"field": "process", "operator": "equals", "value": "demo"}],
        "actions": [],
    }


def encode(rule):
    return json.dumps(rule, ensure_ascii=False).encode()


def test_preview_only(rule):
    assert parse_process_started(encode(rule)) == ProcessStartedPreview("Пример", "demo", True)
    rule["enabled"] = False
    raw = encode(rule)
    preview = parse_process_started(raw + b" " * (4096 - len(raw)))
    assert preview.enabled is False
    with pytest.raises(FrozenInstanceError):
        preview.enabled = True


@pytest.mark.parametrize("change", [
    {"schedule": "daily"}, {"event": "PROCESS_STOPPED"}, {"event": 1},
    {"enabled": 1}, {"enabled": "false"}, {"name": None}, {"name": " "},
    {"actions": [{"type": "START_PROGRAM"}]}, {"actions": {}},
    {"conditions": []}, {"conditions": [None]}, {"conditions": {}},
])
def test_reject_rule(rule, change):
    with pytest.raises(ValueError):
        parse_process_started(encode(rule | change))


@pytest.mark.parametrize("change", [
    {"field": "pid"}, {"operator": "contains"}, {"value": {"windows": "demo"}},
    {"value": False}, {"value": "x\n"}, {"value": "я" * 128}, {"extra": 0},
])
def test_reject_condition(rule, change):
    rule["conditions"][0].update(change)
    with pytest.raises(ValueError):
        parse_process_started(encode(rule))


def test_required_fields_and_single_condition(rule):
    for field in rule:
        with pytest.raises(ValueError):
            parse_process_started(encode({k: v for k, v in rule.items() if k != field}))
    rule["conditions"] *= 2
    with pytest.raises(ValueError):
        parse_process_started(encode(rule))


def test_invalid_frames_are_not_echoed(rule):
    raw = encode(rule)
    for frame in (
        raw.decode(), b"\xff", raw + raw, raw + b" " * (4097 - len(raw)),
        b"[" * 1500 + b"]" * 1500,
        raw.replace(b'"event":', b'"event":"marker","event":'),
        raw.replace(b'"value":', b'"value":"marker","value":'),
        raw.replace(b'"demo"', b'"\\ud800"'),
    ):
        with pytest.raises(ValueError) as exc:
            parse_process_started(frame)
        assert "marker" not in str(exc.value)
        assert exc.value.__context__ is None


def test_portable_v1_exact_bytes_and_round_trip(rule):
    preview = parse_process_started(encode(rule))
    wire = encode_preview(preview)
    assert wire == (
        '{"enabled":true,"kind":"PROCESS_STARTED","name":"Пример","process":"demo","version":1}'
    ).encode()
    assert decode_preview(wire) == preview
    reordered = dict(reversed(list(json.loads(wire).items())))
    assert encode_preview(decode_preview(json.dumps(reordered).encode())) == wire
    with pytest.raises(ValueError):
        parse_process_started(wire)
    with pytest.raises(ValueError):
        decode_preview(encode(rule))


def test_portable_v1_boundaries():
    preview = ProcessStartedPreview('"' * 255, "я" * 127 + "\\", False)
    wire = encode_preview(preview)
    assert decode_preview(wire.ljust(4096)) == preview
    for raw in (wire.ljust(4097), b"\xff", wire.decode(), wire + wire,
                wire.replace(b'"version"', b'"ver\\u0073ion":1,"version"'),
                wire.replace(b'"name"', b'"name":"duplicate","name"')):
        with pytest.raises(ValueError):
            decode_preview(raw)


@pytest.mark.parametrize("change", [
    {"version": 0}, {"version": 2}, {"version": True}, {"version": 1.0},
    {"version": "1"}, {"kind": "PROCESS_STOPPED"}, {"enabled": 0},
    {"name": " "}, {"process": "я" * 128}, {"process": {"command": "marker"}},
    {"actions": []}, {"actions": [{"type": "START_PROGRAM"}]},
    {"schedule": {}}, {"command": "marker"},
])
def test_portable_v1_closed_schema(change):
    fields = json.loads(encode_preview(ProcessStartedPreview("example", "demo", False)))
    with pytest.raises(ValueError) as exc:
        decode_preview(encode(fields | change))
    assert "marker" not in str(exc.value)


def test_portable_v1_requires_all_fields():
    fields = json.loads(encode_preview(ProcessStartedPreview("example", "demo", True)))
    for key in fields:
        with pytest.raises(ValueError):
            decode_preview(encode({k: v for k, v in fields.items() if k != key}))


@pytest.mark.parametrize("invalid", [
    ProcessStartedPreview("demo", "x", 1),
    ProcessStartedPreview("x" * 256, "demo", True),
    ProcessStartedPreview("demo", "\ud800", False),
    {"name": "demo", "actions": []},
])
def test_portable_encoder_rechecks_input(invalid):
    with pytest.raises(ValueError):
        encode_preview(invalid)


def entries(count):
    return tuple(PreviewEntry(f"item-{i}", ProcessStartedPreview("Пример", "demo.exe", False))
                 for i in range(count))


def test_set_round_trip_keeps_order_and_distinct_ids():
    original = entries(16)[::-1]
    raw = encode_preview_set(original)
    assert decode_preview_set(raw.ljust(8192)) == original
    assert encode_preview_set(decode_preview_set(raw)) == raw
    assert encode_preview_set(original[::-1]) != raw
    assert json.loads(raw)["rules"][0]["preview"] == json.loads(encode_preview(original[0].preview))
    with pytest.raises(ValueError):
        decode_preview(raw)
    with pytest.raises(ValueError):
        decode_preview_set(encode_preview(original[0].preview))


def test_set_bounds_and_duplicates():
    raw = encode_preview_set(entries(1))
    item = json.loads(raw)["rules"][0]
    for invalid in (raw.ljust(8193), raw.replace(b'"id":', b'"id":"other","id":'),
                    raw.replace(b'"name":', b'"name":"other","name":'),
                    encode({"version": 1, "rules": [item], "schedule": {}}),
                    encode({"version": 1, "rules": [item | {"actions": []}]}),
                    encode({"version": 1, "rules": [{"preview": item["preview"]}]}),
                    encode({"version": True, "rules": [item]}),
                    encode({"version": 2, "rules": [item]}),
                    encode({"version": 1, "rules": []}),
                    encode({"version": 1, "rules": [item, item]}),
                    encode({"version": 1, "rules": [item | {"id": f"a{i}"} for i in range(17)]})):
        with pytest.raises(ValueError):
            decode_preview_set(invalid)
    large = ProcessStartedPreview("x" * 255, "y" * 255, True)
    for invalid in ((), entries(17), entries(1) * 2, list(entries(1)),
                    (PreviewEntry("../x", large),),
                    (PreviewEntry("x", ProcessStartedPreview("demo", "run()", True)),),
                    tuple(PreviewEntry(f"a{i}", large) for i in range(16))):
        with pytest.raises(ValueError):
            encode_preview_set(invalid)


@pytest.mark.parametrize("field,value", [
    ("actions", []), ("schedule", {}), ("command", "marker"),
    ("name", "../example"), ("process", "C:\\demo"), ("process", "run()"),
    ("version", 2), ("enabled", 1),
])
def test_bad_last_entry_rejects_whole_snapshot(field, value):
    previous = entries(1)
    current = previous
    document = json.loads(encode_preview_set(entries(3)))
    document["rules"][-1]["preview"][field] = value
    with pytest.raises(ValueError):
        current = decode_preview_set(encode(document))
    assert current is previous


@pytest.mark.parametrize("bad_id", [None, 1, "", "X", "a" * 33, "a/b", "item-0"])
def test_set_requires_unique_literal_ids(bad_id):
    document = json.loads(encode_preview_set(entries(2)))
    document["rules"][1]["id"] = bad_id
    with pytest.raises(ValueError):
        decode_preview_set(encode(document))


def test_repository_keeps_immutable_history_for_readers():
    with pytest.raises(ValueError):
        PreviewRepository(b"{}")
    repo = PreviewRepository(encode_preview_set(entries(1)))
    original = repo.snapshot()
    assert original.revision == 0
    updated = repo.replace(encode_preview_set(entries(2)), expected_revision=0)
    assert updated is repo.snapshot()
    assert updated.revision == 1 and updated.entries == entries(2)
    assert original.entries == entries(1)
    with pytest.raises(AttributeError):
        updated.revision = 0
    with pytest.raises(FrozenInstanceError):
        updated.entries[0].preview.enabled = True
    with pytest.raises(RevisionConflict):
        repo.replace(encode_preview_set(original.entries), expected_revision=0)
    assert repo.snapshot() is updated


def test_repository_invalid_replacement_preserves_snapshot():
    raw = encode_preview_set(entries(2))
    repo = PreviewRepository(raw)
    original = repo.snapshot()
    bad_last = json.loads(raw)
    bad_last["rules"][-1]["preview"]["actions"] = []
    for invalid in (raw[:-1], raw.ljust(8193), encode(json.loads(raw) | {"version": 2}),
                    encode(bad_last)):
        with pytest.raises(ValueError):
            repo.replace(invalid, expected_revision=0)
        assert repo.snapshot() is original
    for invalid_revision in (False, 0.0, -1, None):
        with pytest.raises(ValueError):
            repo.replace(raw, expected_revision=invalid_revision)
        assert repo.snapshot() is original
    assert repo.replace(raw, expected_revision=0).revision == 1


def test_repository_two_validated_writers_one_winner(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from gideon.core import preview_repository

    repo = PreviewRepository(encode_preview_set(entries(1)))
    original = repo.snapshot()
    validated = Barrier(3, timeout=5)
    commit = Barrier(3, timeout=5)

    def decode(raw):
        result = decode_preview_set(raw)
        validated.wait()
        commit.wait()
        return result

    monkeypatch.setattr(preview_repository, "decode_preview_set", decode)

    def write(count):
        try:
            return repo.replace(encode_preview_set(entries(count)), expected_revision=original.revision)
        except RevisionConflict:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        writers = [pool.submit(write, count) for count in (2, 3)]
        validated.wait()
        assert repo.snapshot() is original
        commit.wait()
        results = [writer.result(timeout=5) for writer in writers]

    assert results.count(None) == 1
    winner = 1 - results.index(None)
    assert repo.snapshot() is results[winner]
    assert repo.snapshot().revision == 1
    assert repo.snapshot().entries == entries(winner + 2)



@pytest.fixture
def slot(tmp_path):
    """Private synthetic directory, one shared lock. Not a production path policy."""
    from threading import Lock

    path = tmp_path / "slot"
    stage = tmp_path / "stage"
    path.write_bytes(b"0\n" + encode_preview_set(entries(1)))
    lock = Lock()

    class Slot:
        fault = None
        attempts = 0

        def read(self):
            revision, raw = path.read_bytes().split(b"\n", 1)
            return int(revision), raw

        def compare_exchange(self, expected, replacement):
            with lock:
                if self.read() != expected:
                    return False
                self.attempts += 1
                revision, raw = replacement
                stream = stage.open("xb")
                try:
                    with stream:
                        stream.write(str(revision).encode() + b"\n")
                        if self.fault == "partial":
                            raise OSError("partial")
                        stream.write(raw)
                    if self.fault == "replace":
                        raise OSError("replace")
                    stage.replace(path)
                    if self.fault == "ack":
                        raise OSError("ack")
                    return True
                finally:
                    stage.unlink(missing_ok=True)

    return Slot()


@pytest.mark.parametrize("fault", ["partial", "replace", "ack"])
def test_slot_fault_does_not_replay(slot, tmp_path, fault):
    repo = StoredPreviews(slot)
    before = repo.snapshot()
    slot.fault = fault
    with pytest.raises(UnconfirmedWrite) as error:
        repo.replace(encode_preview_set(entries(2)) + b" ", expected_revision=0)
    assert slot.attempts == 1 and not (tmp_path / "stage").exists()
    after = StoredPreviews(slot).snapshot()
    check = error.value.reconcile()
    assert check.state is (SlotState.EXPECTED if fault == "ack" else SlotState.PREVIOUS)
    assert check.snapshot == after and slot.attempts == 1
    if fault == "ack":
        assert after.revision == 1 and after.entries == entries(2)
        with pytest.raises(RevisionConflict):
            repo.replace(encode_preview_set(entries(3)), expected_revision=0)
        assert slot.attempts == 1
    else:
        assert after == before


def test_slot_rejects_bad_candidate_and_corrupt_base(slot, tmp_path):
    repo = StoredPreviews(slot)
    before = slot.read()
    for invalid in (b"{", b"x" * 8193, encode(json.loads(before[1]) | {"version": 2})):
        with pytest.raises(ValueError):
            repo.replace(invalid, expected_revision=0)
        assert slot.read() == before
    (tmp_path / "slot").write_bytes(b"0\n{")
    with pytest.raises(ValueError):
        repo.replace(before[1], expected_revision=0)
    assert slot.attempts == 0


def test_slot_two_clients_same_revision(slot, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    ready = Barrier(2, timeout=5)
    commit = slot.compare_exchange

    def synchronized(expected, replacement):
        ready.wait()
        return commit(expected, replacement)

    monkeypatch.setattr(slot, "compare_exchange", synchronized)

    def write(count):
        try:
            return StoredPreviews(slot).replace(encode_preview_set(entries(count)) + b" ",
                                                expected_revision=0)
        except RevisionConflict:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(write, (2, 3)))
    assert results.count(None) == 1
    winner = results[1 - results.index(None)]
    assert StoredPreviews(slot).snapshot() == winner
    assert slot.read() == (1, encode_preview_set(winner.entries))
    assert slot.attempts == 1


@pytest.mark.parametrize("observed", ["missing", "bad", "large", "conflict", "drift", "later", "old"])
def test_explicit_reconciliation_never_replays_or_installs(observed):
    from unittest.mock import Mock

    old = encode_preview_set(entries(1))
    new = encode_preview_set(entries(2))
    live = PreviewRepository(old)
    before = live.snapshot()
    slot = Mock()
    slot.read.return_value = (4, encode_preview_set(before.entries))
    slot.compare_exchange.side_effect = OSError("lost ack")
    repo = StoredPreviews(slot)
    with pytest.raises(UnconfirmedWrite) as error:
        repo.replace(new, expected_revision=4)
    slot.read.assert_called_once_with()
    if observed == "missing":
        slot.read.side_effect = FileNotFoundError()
        with pytest.raises(FileNotFoundError):
            error.value.reconcile()
    elif observed in ("bad", "large"):
        slot.read.return_value = (5, b"{" if observed == "bad" else new.ljust(8193))
        with pytest.raises(ValueError):
            error.value.reconcile()
    else:
        slot.read.return_value = {
            "conflict": (5, old), "drift": (5, new + b" "),
            "later": (6, new), "old": (4, new),
        }[observed]
        result = error.value.reconcile()
        assert result.state is SlotState.UNEXPECTED and result.snapshot is None
    assert slot.read.call_count == 2
    slot.compare_exchange.assert_called_once_with((4, old), (5, new))
    assert live.snapshot() is before


def test_bridge_preview_matches_enabled_exact_rules_in_source_order():
    from gideon.core.event_bus import EventBus
    from gideon.core.event_ingress import EventIngress, Source
    from gideon.core.ingress_bridge import IngressBridge

    raw = encode_preview_set(tuple(
        PreviewEntry(uid, ProcessStartedPreview("demo", name, enabled))
        for uid, name, enabled in [
            ("z", "demo", True), ("off", "demo", False),
            ("case", "Demo", True), ("a", "demo", True),
        ]
    ))
    results = []
    source, bus = Source(), EventBus()
    ingress = EventIngress(source, ProcessSignal, clock=lambda: 1, capacity=1, ttl_ns=5)
    bridge = IngressBridge(ingress, bus)
    bus.subscribe_all(lambda event: results.append(evaluate_preview(raw, event)))
    try:
        key = ingress.prepare(source, ProcessSignal.PROCESS_STARTED, "ProcessWatcher",
                              {"process": "demo"})
        uid = bridge.forward(source, key)
        assert bridge.forward(source, key) == uid
        assert results == [Evaluation(EvaluationStatus.EVALUATED, ("z", "a"))]
    finally:
        assert bridge.stop()


def test_preview_empty_match_is_distinct_from_unsupported_event():
    raw = encode_preview_set(entries(1))
    data = {"process": "demo.exe"}
    assert evaluate_preview(raw, Event(ProcessSignal.PROCESS_STARTED, data)) == Evaluation(
        EvaluationStatus.EVALUATED)
    for kind in (ProcessSignal.PROCESS_STOPPED, "PROCESS_STARTED", None):
        assert evaluate_preview(raw, Event(kind, data)) == Evaluation(
            EvaluationStatus.UNSUPPORTED_EVENT)


@pytest.mark.parametrize("data", [
    {}, {"process": "demo", "extra": True}, {"process": 1}, {"process": " "},
    {"process": "я" * 128}, {"process": "\ud800"},
])
def test_preview_bad_event(data):
    event = Event(ProcessSignal.PROCESS_STARTED, data)
    assert evaluate_preview(encode_preview_set(entries(1)), event) == Evaluation(
        EvaluationStatus.INVALID_EVENT)


def test_preview_bounded_results_and_no_partial_match():
    rules = tuple(PreviewEntry(f"r{i}", ProcessStartedPreview("demo", "demo", True))
                  for i in range(16))
    event = Event(ProcessSignal.PROCESS_STARTED, {"process": "demo"})
    raw = encode_preview_set(rules)
    expected = Evaluation(EvaluationStatus.EVALUATED, tuple(rule.id for rule in rules))
    assert evaluate_preview(raw, event) == evaluate_preview(raw, event) == expected
    bad = json.loads(raw)
    bad["rules"][-1]["preview"]["actions"] = []
    for invalid in (encode(bad), raw.ljust(8193)):
        assert evaluate_preview(invalid, event) == Evaluation(EvaluationStatus.INVALID_RULES)


def test_edit_keeps_ids_order_and_evaluation():
    repo = PreviewRepository(encode_preview_set(entries(2)))
    original = repo.snapshot()
    demo = ProcessStartedPreview("new", "demo", True)
    repo.edit(AddRule("a", demo), expected_revision=0)
    updated = repo.edit(ReplaceRule("item-1", demo), expected_revision=1)
    assert [entry.id for entry in updated.entries] == ["item-0", "item-1", "a"]
    event = Event(ProcessSignal.PROCESS_STARTED, {"process": "demo"})
    assert evaluate_preview(encode_preview_set(updated.entries), event).matched_ids == ("item-1", "a")
    disabled = repo.edit(SetEnabled("item-1", False), expected_revision=2)
    assert evaluate_preview(encode_preview_set(disabled.entries), event).matched_ids == ("a",)
    enabled = repo.edit(SetEnabled("item-1", True), expected_revision=3)
    assert enabled.entries == updated.entries
    final = repo.edit(DeleteRule("item-0"), expected_revision=4)
    assert final.revision == 5 and final.entries == updated.entries[1:]
    assert original.entries == entries(2)


def test_edit_invalid_or_out_of_bounds_keeps_snapshot():
    demo = entries(1)[0].preview
    repo = PreviewRepository(encode_preview_set(entries(1)))
    before = repo.snapshot()
    for change in (
        AddRule("item-0", demo), AddRule("../a", demo), DeleteRule("item-0"),
        DeleteRule("missing"), ReplaceRule("missing", demo), SetEnabled("missing", True),
        SetEnabled("item-0", 1), ReplaceRule("item-0", {"actions": []}), ("delete", "item-0"),
    ):
        with pytest.raises(ValueError):
            repo.edit(change, expected_revision=0)
        assert repo.snapshot() is before
    with pytest.raises(ValueError):
        repo.edit(AddRule("a", demo), expected_revision=False)
    with pytest.raises(RevisionConflict):
        repo.edit(AddRule("a", demo), expected_revision=1)
    assert repo.snapshot() is before
    full = repo.replace(encode_preview_set(entries(16)), expected_revision=0)
    with pytest.raises(ValueError):
        repo.edit(AddRule("a", demo), expected_revision=1)
    assert repo.snapshot() is full


def test_edit_rechecks_revision_after_validation(monkeypatch):
    repo = PreviewRepository(encode_preview_set(entries(2)))
    commit = repo.replace
    winner = encode_preview_set(entries(3))

    def interleave(raw, *, expected_revision):
        commit(winner, expected_revision=0)
        return commit(raw, expected_revision=expected_revision)

    monkeypatch.setattr(repo, "replace", interleave)
    with pytest.raises(RevisionConflict):
        repo.edit(DeleteRule("item-0"), expected_revision=0)
    assert repo.snapshot().revision == 1 and repo.snapshot().entries == entries(3)


def test_edit_checks_total_bytes_before_commit():
    large = ProcessStartedPreview("x" * 230, "y" * 230, True)
    initial = tuple(PreviewEntry(f"r{i}", large) for i in range(14))
    repo = PreviewRepository(encode_preview_set(initial))
    before = repo.snapshot()
    with pytest.raises(ValueError, match="Oversized"):
        repo.edit(AddRule("extra", large), expected_revision=0)
    assert repo.snapshot() is before


def test_preview_edit_lost_ack_and_inflight_evaluation(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event as Signal
    from unittest.mock import Mock
    from gideon.core import rule_evaluation

    slot = Mock()
    slot.read.return_value = (7, encode_preview_set(entries(1)))
    saved = StoredPreviews(slot)
    base = saved.snapshot()
    drafts = PreviewRepository(encode_preview_set(base.entries))
    edited = drafts.edit(SetEnabled("item-0", True), expected_revision=0)
    candidate = encode_preview_set(edited.entries)

    def commit_then_lose_ack(expected, replacement):
        assert expected == slot.read.return_value
        slot.read.return_value = replacement
        raise OSError("synthetic lost acknowledgement")

    slot.compare_exchange.side_effect = commit_then_lose_ack
    with pytest.raises(UnconfirmedWrite) as error:
        saved.replace(candidate, expected_revision=base.revision)
    check = error.value.reconcile()
    assert check.state is SlotState.EXPECTED
    selected = check.snapshot
    assert selected.revision == 8 and selected.entries == edited.entries
    assert drafts.snapshot() is edited and edited.revision == 1

    event = Event(ProcessSignal.PROCESS_STARTED, {"process": "demo.exe"})
    entered, release = Signal(), Signal()

    def hold_decoded(raw):
        decoded = decode_preview_set(raw)
        entered.set()
        assert release.wait(5)
        return decoded

    def evaluate(snapshot):
        return evaluate_snapshot(snapshot, event, expected_revision=snapshot.revision)

    with monkeypatch.context() as patch, ThreadPoolExecutor(max_workers=1) as pool:
        patch.setattr(rule_evaluation, "decode_preview_set", hold_decoded)
        active = pool.submit(evaluate, selected)
        try:
            assert entered.wait(2)
            newer = drafts.edit(SetEnabled("item-0", False), expected_revision=edited.revision)
            # A separate writer advances the slot while the selected bytes are in use.
            slot.read.return_value = (9, encode_preview_set(newer.entries))
        finally:
            release.set()
        assert active.result(timeout=2) == SnapshotEvaluation(8, EvaluationStatus.EVALUATED, ("item-0",))

    assert evaluate(newer) == SnapshotEvaluation(2, EvaluationStatus.EVALUATED)
    assert evaluate(saved.snapshot()) == SnapshotEvaluation(9, EvaluationStatus.EVALUATED)
    assert selected.revision == 8 and selected.entries == edited.entries
    assert not base.entries[0].preview.enabled
    slot.compare_exchange.assert_called_once_with((7, encode_preview_set(base.entries)), (8, candidate))


@pytest.fixture
def sqlite_slots(tmp_path):
    import sqlite3
    from contextlib import closing
    from tests._preview_sqlite import SQLiteSlot

    path = tmp_path / "synthetic.sqlite"
    with closing(sqlite3.connect(path)) as a, closing(sqlite3.connect(path)) as b:
        first, second = SQLiteSlot(a), SQLiteSlot(b)
        first.initialize(encode_preview_set(entries(1)))
        yield first, second


def test_sqlite_exact_bytes_and_revision(sqlite_slots):
    first, second = sqlite_slots
    rev, raw = first.read()
    assert not first.compare_exchange((rev, raw + b" "), (1, raw))
    assert second.read() == (0, raw)
    assert second.compare_exchange((0, raw), (1, raw))
    assert not first.compare_exchange((0, raw), (1, encode_preview_set(entries(2))))
    assert first.read() == (1, raw)


def test_sqlite_competing_client_commits_between_read_and_cas(sqlite_slots, monkeypatch):
    first, second = sqlite_slots
    commit = first.compare_exchange
    winner = encode_preview_set(entries(3))

    def interleave(expected, replacement):
        StoredPreviews(second).replace(winner, expected_revision=0)
        return commit(expected, replacement)

    monkeypatch.setattr(first, "compare_exchange", interleave)
    with pytest.raises(RevisionConflict):
        StoredPreviews(first).replace(encode_preview_set(entries(2)), expected_revision=0)
    assert first.read() == second.read() == (1, winner)


def test_sqlite_rollback_after_update(sqlite_slots):
    first, second = sqlite_slots
    before = first.read()
    # FAIL preserves the changed row inside the transaction until rollback.
    first.db.execute("""
        CREATE TEMP TRIGGER fail_after_update AFTER UPDATE ON preview
        BEGIN SELECT RAISE(FAIL, 'synthetic'); END
    """)
    changes = first.db.total_changes
    candidate = encode_preview_set(entries(2))
    with pytest.raises(UnconfirmedWrite) as error:
        StoredPreviews(first).replace(candidate, expected_revision=0)
    assert first.db.total_changes == changes + 1
    assert not first.db.in_transaction
    assert first.read() == second.read() == before
    assert error.value.reconcile().state is SlotState.PREVIOUS
    StoredPreviews(second).replace(candidate, expected_revision=0)
    assert first.read() == (1, candidate)


@pytest.mark.parametrize("commit", [False, True])
def test_sqlite_spawn_transaction_boundary(tmp_path, commit):
    import multiprocessing
    import sqlite3
    from contextlib import closing
    from tests._preview_sqlite import SQLiteSlot, held_writer

    path = tmp_path / "preview.sqlite"
    old, new = encode_preview_set(entries(1)), encode_preview_set(entries(2))
    with closing(sqlite3.connect(path, timeout=0)) as db:
        SQLiteSlot(db).initialize(old)

    ctx = multiprocessing.get_context("spawn")
    parent, child = ctx.Pipe()
    worker = ctx.Process(target=held_writer, args=(path, new, child))
    with parent, child:
        worker.start()
        try:
            child.close()
            assert parent.poll(10) and parent.recv_bytes(16) == b"held"
            with closing(sqlite3.connect(path, timeout=0)) as db:
                slot = SQLiteSlot(db)
                assert slot.read() == (0, old)
                statements = []
                db.set_trace_callback(statements.append)
                with pytest.raises(OSError) as error:
                    slot.compare_exchange((0, old), (1, encode_preview_set(entries(3))))
                assert error.value.__context__.sqlite_errorcode == sqlite3.SQLITE_BUSY
                assert statements == ["BEGIN IMMEDIATE"]
                assert not db.in_transaction
            parent.send_bytes(b"commit" if commit else b"exit")
            if commit:
                assert parent.poll(5) and parent.recv_bytes(16) == b"committed"
            worker.join(5)
            assert worker.exitcode == (0 if commit else 23)
        finally:
            if worker.is_alive():
                worker.terminate()
                worker.join(2)
            if worker.is_alive():
                worker.kill()
                worker.join(2)
            assert not worker.is_alive()
            worker.close()

    with closing(sqlite3.connect(path, timeout=0)) as db:
        slot = SQLiteSlot(db)
        assert slot.read() == ((1, new) if commit else (0, old))
        assert StoredPreviews(slot).snapshot().entries == entries(2 if commit else 1)


@pytest.mark.parametrize("fault", [
    "missing", "missing_table", "view", "duplicate", "extra", "wrong_slot", "unversioned", "future",
    "fraction", "negative", "text_revision", "null_revision", "text_payload",
    "oversize", "bad_json",
])
def test_sqlite_refuses_invalid_slot_before_read_or_cas(fault):
    import sqlite3
    from contextlib import closing
    from tests._preview_sqlite import SQLiteSlot

    raw = encode_preview_set(entries(1))
    with closing(sqlite3.connect(":memory:")) as db:
        # Deliberately omit constraints and affinities to model invalid stored values.
        db.execute("CREATE TABLE preview(slot, revision, payload)")
        db.execute("PRAGMA user_version = 1")
        with db:
            if fault == "future":
                db.execute("PRAGMA user_version = 2")
            if fault == "unversioned":
                db.execute("PRAGMA user_version = 0")
            revision = {"fraction": 0.5, "negative": -1, "text_revision": "0",
                        "null_revision": None}.get(fault, 0)
            payload = {"text_payload": raw.decode(), "bad_json": b"{"}.get(fault, raw)
            if fault == "oversize":
                db.execute("INSERT INTO preview VALUES (1, 0, zeroblob(8193))")
            elif fault != "missing":
                db.execute("INSERT INTO preview VALUES (?, ?, ?)",
                           (2 if fault == "wrong_slot" else 1, revision, payload))
            if fault in ("duplicate", "extra"):
                db.execute("INSERT INTO preview VALUES (?, 0, ?)",
                           (1 if fault == "duplicate" else 2, raw))

        if fault in ("missing_table", "view"):
            db.execute("ALTER TABLE preview RENAME TO other")
            if fault == "view":
                db.execute("CREATE VIEW preview AS SELECT * FROM other")
        slot = SQLiteSlot(db)
        changes = db.total_changes
        statements = []
        db.set_trace_callback(statements.append)
        error = FileNotFoundError if fault == "missing" else ValueError
        with pytest.raises(error):
            StoredPreviews(slot).snapshot()
        with pytest.raises(error):
            slot.compare_exchange((0, raw), (1, encode_preview_set(entries(2))))
        assert db.total_changes == changes and not db.in_transaction
        assert not any(sql.startswith("UPDATE") for sql in statements)
        reads = [sql for sql in statements if sql.startswith("SELECT payload")]
        assert len(reads) == (2 if fault == "bad_json" else 0)


@pytest.mark.parametrize("name", [
    "../preview.sqlite", "sub/preview.sqlite", "/preview.sqlite", r"C:\preview.sqlite",
    r"\\server\share\preview.sqlite", r"\\?\C:\preview.sqlite", r"\\.\NUL",
    "NUL", "preview.sqlite:stream", "preview.sqlite.", "PREVIEW.SQLITE",
    "file:preview.sqlite?mode=rw", b"preview.sqlite", None,
])
def test_location_rejects_external_names_before_lookup(tmp_path, monkeypatch, name):
    from tests._preview_location import Location, new_preflight

    inspect = new_preflight(tmp_path)
    with monkeypatch.context() as patch:
        patch.setattr(type(tmp_path), "lstat", lambda *_: pytest.fail("unexpected lookup"))
        assert inspect(name) is Location.DENIED


@pytest.mark.parametrize("suffix", ["", "-journal", "-wal", "-shm", ".other"])
def test_location_denies_preexisting_objects(tmp_path, suffix):
    from tests._preview_location import Location, new_preflight

    inspect = new_preflight(tmp_path)
    path = tmp_path / "preview-zone" / ("preview.sqlite" + suffix)
    assert inspect("preview.sqlite") is Location.UNVERIFIED
    path.write_bytes(b"synthetic")
    assert inspect("preview.sqlite") is Location.DENIED
    assert path.read_bytes() == b"synthetic"


def test_location_directory_swap_and_missing_root(tmp_path):
    from tests._preview_location import Location, new_preflight

    inspect = new_preflight(tmp_path)
    root = tmp_path / "preview-zone"
    root.rename(tmp_path / "original")
    assert inspect("preview.sqlite") is Location.DENIED
    root.mkdir()
    assert inspect("preview.sqlite") is Location.DENIED


def test_location_hard_link_and_directory(tmp_path):
    from tests._preview_location import Location, new_preflight

    inspect = new_preflight(tmp_path)
    entry = tmp_path / "preview-zone" / "preview.sqlite"
    target = tmp_path / "synthetic"
    target.write_bytes(b"fixture")
    entry.hardlink_to(target)
    assert inspect(entry.name) is Location.DENIED
    entry.unlink()
    entry.mkdir()
    assert inspect(entry.name) is Location.DENIED


def test_location_reparse_attribute():
    import stat
    from types import SimpleNamespace
    from tests._preview_location import _plain_directory

    info = SimpleNamespace(st_mode=stat.S_IFDIR, st_ino=1,
                           st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT)
    assert not _plain_directory(info)


def test_location_symlinks_inside_fixture(tmp_path):
    from tests._preview_location import Location, new_preflight

    inspect = new_preflight(tmp_path)
    root = tmp_path / "preview-zone"
    dangling = root / "preview.sqlite"
    try:
        dangling.symlink_to(tmp_path / "missing")
    except OSError as error:
        if getattr(error, "winerror", None) == 1314:
            pytest.skip("Windows runner lacks symbolic link privilege")
        raise
    assert inspect(dangling.name) is Location.DENIED
    dangling.unlink()
    target = root.rename(tmp_path / "original")
    root.symlink_to(target, target_is_directory=True)
    assert inspect("preview.sqlite") is Location.DENIED


def test_location_swap_after_listing_does_not_grant_access(tmp_path, monkeypatch):
    from tests._preview_location import Location, new_preflight

    inspect = new_preflight(tmp_path)
    root = tmp_path / "preview-zone"
    original = type(root).iterdir

    def swap(path):
        assert path == root
        listing = list(original(path))
        path.rename(tmp_path / "previous")
        path.mkdir()
        (path / "preview.sqlite-wal").write_bytes(b"fixture")
        return iter(listing)

    with monkeypatch.context() as patch:
        patch.setattr(type(root), "iterdir", swap)
        assert inspect("preview.sqlite") is Location.UNVERIFIED
    assert inspect("preview.sqlite") is Location.DENIED
    assert not (root / "preview.sqlite").exists()
    with pytest.raises(FileExistsError):
        new_preflight(tmp_path)


def test_snapshot_conflict_precedes_evaluation(monkeypatch):
    from gideon.core import rule_evaluation

    def unexpected(*args):
        pytest.fail("conflicting request reached evaluator")

    monkeypatch.setattr(rule_evaluation, "evaluate_preview", unexpected)
    event = Event(ProcessSignal.PROCESS_STARTED, {"process": "marker"})
    selected = PreviewSnapshot(1, entries(1))
    assert evaluate_snapshot(selected, event, expected_revision=0) == SnapshotEvaluation(
        1, EvaluationStatus.REVISION_CONFLICT)
    for invalid in (True, -1, "marker"):
        assert evaluate_snapshot(selected, event, expected_revision=invalid) == SnapshotEvaluation(
            1, EvaluationStatus.INVALID_REVISION)
        assert evaluate_snapshot(PreviewSnapshot(invalid, entries(1)), event,
                                 expected_revision=1) == SnapshotEvaluation(
            None, EvaluationStatus.INVALID_REVISION)


def test_snapshot_contract_limits_and_redaction(caplog):
    event = Event(ProcessSignal.PROCESS_STARTED, {"process": "marker"})
    rule = ProcessStartedPreview("private", "marker", True)
    items = tuple(PreviewEntry(f"id{i}", rule) for i in range(16))
    selected = PreviewSnapshot(3, items)
    result = evaluate_snapshot(selected, event, expected_revision=3)
    assert result == SnapshotEvaluation(3, EvaluationStatus.EVALUATED, tuple(e.id for e in items))
    assert "marker" not in repr(result) and "private" not in repr(result)
    oversized = ProcessStartedPreview("x" * 255, "y" * 255, True)
    for invalid in (items + (PreviewEntry("extra", rule),), items[:1] * 2,
                    tuple(PreviewEntry(e.id, oversized) for e in items)):
        assert evaluate_snapshot(PreviewSnapshot(3, invalid), event, expected_revision=3) == (
            SnapshotEvaluation(3, EvaluationStatus.INVALID_RULES))
    assert evaluate_snapshot({"version": 2}, event, expected_revision=3) == SnapshotEvaluation(
        None, EvaluationStatus.INVALID_RULES)
    for kind, status in (("marker", EvaluationStatus.UNSUPPORTED_EVENT),
                         (ProcessSignal.PROCESS_STARTED, EvaluationStatus.INVALID_EVENT)):
        bad = Event(kind, {"unexpected": "marker"})
        assert evaluate_snapshot(selected, bad, expected_revision=3) == SnapshotEvaluation(3, status)
    assert "private" not in caplog.text and "marker" not in caplog.text


def test_current_selection_rejects_equal_revision_from_another_source():
    event = Event(ProcessSignal.PROCESS_STARTED, {"process": "demo.exe"})
    raw = encode_preview_set((PreviewEntry("match", ProcessStartedPreview("demo", "demo.exe", True)),))
    origin = PreviewRepository(raw)
    selected = origin.snapshot()
    other = PreviewRepository(encode_preview_set(entries(1)))
    # A numeric expectation alone accepts a different source and different result.
    assert evaluate_snapshot(other.snapshot(), event, expected_revision=selected.revision) == (
        SnapshotEvaluation(0, EvaluationStatus.EVALUATED))
    conflict = SnapshotEvaluation(0, EvaluationStatus.SELECTION_CONFLICT)
    assert evaluate_current(origin, other.snapshot(), event) == conflict
    recreated = PreviewRepository(raw)
    assert recreated.snapshot() == selected
    assert evaluate_current(recreated, selected, event) == conflict
    assert evaluate_current(origin, PreviewSnapshot(*selected), event) == conflict
    assert evaluate_current(origin, selected, event) == SnapshotEvaluation(
        0, EvaluationStatus.EVALUATED, ("match",))


def test_current_selection_requires_reselection_after_identical_replace():
    raw = encode_preview_set(entries(1))
    repo = PreviewRepository(raw)
    old = repo.snapshot()
    fresh = repo.replace(raw, expected_revision=0)
    event = Event(ProcessSignal.PROCESS_STARTED, {"process": "demo.exe"})
    assert evaluate_current(repo, old, object()) == SnapshotEvaluation(
        1, EvaluationStatus.SELECTION_CONFLICT)
    assert evaluate_current(repo, fresh, event) == SnapshotEvaluation(1, EvaluationStatus.EVALUATED)
    assert evaluate_current(object(), fresh, event) == SnapshotEvaluation(
        None, EvaluationStatus.SELECTION_CONFLICT)


def test_maximum_preview_retention_and_sample(capsys):
    from time import perf_counter_ns

    process = "p" * 200

    def document(width, extra):
        return encode_preview_set(tuple(
            PreviewEntry(f"id{i}", ProcessStartedPreview("n" * (width + (i < extra)), process, True))
            for i in range(16)
        ))

    width, extra = divmod(8192 - len(document(1, 0)), 16)
    raw = document(1 + width, extra)
    assert len(raw) == 8192
    repo = PreviewRepository(raw)
    event = Event(ProcessSignal.PROCESS_STARTED, {"process": process})
    ids = tuple(f"id{i}" for i in range(16))
    elapsed = 0
    for revision in range(10):
        selected = repo.snapshot()
        expected = SnapshotEvaluation(revision, EvaluationStatus.EVALUATED, ids)
        start = perf_counter_ns()
        for _ in range(10):
            assert evaluate_current(repo, selected, event) == expected
        elapsed += perf_counter_ns() - start
        # White-box retention guard: no repository history or results cache.
        assert set(vars(repo)) == {"_lock", "_current"}
        assert repo._current is selected and len(selected.entries) == 16
        if revision < 9:
            repo.replace(raw, expected_revision=revision)
            assert evaluate_current(repo, selected, event).status is EvaluationStatus.SELECTION_CONFLICT
    with capsys.disabled():
        print(f"\nPreview sample 100 evaluations: {elapsed / 1e6:.3f} ms", flush=True)


def test_explicit_fragment_to_set_is_stricter_than_single_preview(rule):
    # A host supplies the set ID, never inferred from the Autom Task name.
    rule["enabled"] = False
    source = encode(rule)
    candidate = PreviewEntry("chosen", parse_process_started(source))
    wire = encode_preview_set((candidate,))
    assert decode_preview_set(wire) == (candidate,)
    assert not candidate.preview.enabled
    repo = PreviewRepository(wire)
    before = repo.snapshot()

    unsupported = encode(dict(rule, name="Demo: second"))
    second = PreviewEntry("second", parse_process_started(unsupported))
    assert decode_preview(encode_preview(second.preview)) == second.preview
    with pytest.raises(ValueError):
        repo.replace(encode_preview_set((candidate, second)), expected_revision=0)
    assert repo.snapshot() is before
    assert unsupported == encode(dict(rule, name="Demo: second"))
    with pytest.raises(ValueError):
        parse_process_started(encode({"rules": [rule]}))


def test_owned_sqlite_memory_image(capsys):
    """Only images created below, never an importer for external SQLite data."""
    import sqlite3
    import sys
    from contextlib import closing
    from tests._preview_sqlite import SQLiteSlot

    page = 4096
    limit = 8 * page

    def read_candidate(image):
        if (type(image) is not bytes or not page <= len(image) <= limit
                or len(image) % page or image[:16] != b"SQLite format 3\x00"
                or image[16:20] != b"\x10\x00\x01\x01"
                or int.from_bytes(image[28:32], "big") * page != len(image)):
            raise ValueError("Invalid fixture image")
        with closing(sqlite3.connect(":memory:")) as candidate:
            candidate.deserialize(image)
            candidate.execute("PRAGMA temp_store=MEMORY")
            candidate.execute("PRAGMA query_only=ON")
            candidate.execute("PRAGMA trusted_schema=OFF")
            return SQLiteSlot(candidate).read()

    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("PRAGMA page_size=4096")
        db.execute("PRAGMA temp_store=MEMORY")
        assert db.execute("PRAGMA max_page_count=8").fetchone() == (8,)
        slot = SQLiteSlot(db)
        old = encode_preview_set(entries(1))
        new = encode_preview_set(entries(16))
        slot.initialize(old)
        assert slot.compare_exchange((0, old), (1, new))
        assert not db.in_transaction
        image = db.serialize()
        assert read_candidate(image) == (1, new)
        with capsys.disabled():
            print(f"\nSQLite memory {sys.version.split()[0]} SQLite {sqlite3.sqlite_version} "
                  f"image={len(image)} revision=1", flush=True)

        with closing(sqlite3.connect(":memory:")) as bad:
            bad.execute("PRAGMA page_size=4096")
            SQLiteSlot(bad).initialize(old)
            with bad:
                bad.execute("UPDATE preview SET payload=?", (b"{}",))
            invalid_json = bad.serialize()
            bad.execute("PRAGMA user_version=2")
            wrong_version = bad.serialize()
        for invalid in (b"", image[:-page], b"!" + image[1:], bytes(limit + 1)):
            with pytest.raises(ValueError, match="Invalid fixture image"):
                read_candidate(invalid)
        with pytest.raises(ValueError, match="Unsupported preview schema"):
            read_candidate(wrong_version)
        with pytest.raises(ValueError) as error:
            read_candidate(invalid_json)
        assert str(error.value) != "Invalid fixture image"
        assert slot.read() == (1, new)


@pytest.mark.skipif(sys.platform != "linux", reason="Linux dir_fd experiment only")
@pytest.mark.parametrize("case", [
    "replace", "conflict", "occupied", "stage_link", "target_link",
    "swap_stage", "swap_directory", "redirect_directory", "oversized",
])
def test_pinned_preview_directory(tmp_path, case):
    import os
    import stat

    zone = tmp_path / "zone"
    zone.mkdir(mode=0o700)
    initial = zone.lstat()
    decoy = tmp_path / "decoy"
    decoy.mkdir()
    target, stage = "preview.json", "pending.json"
    sentinel = decoy / target
    sentinel.write_bytes(b"untouched")
    old, new = (encode_preview_set(entries(n)) for n in (1, 2))
    (zone / target).write_bytes(old)
    directory = os.open(zone, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY)

    def same_directory():
        if not os.path.samestat(initial, os.fstat(directory)) or not os.path.samestat(
                initial, zone.lstat()):
            raise RevisionConflict

    def checked_file(name, stream):
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or not os.path.samestat(info, os.stat(name, dir_fd=directory, follow_symlinks=False))):
            raise RevisionConflict

    def update():
        same_directory()
        fd = os.open(stage, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                     0o600, dir_fd=directory)
        with os.fdopen(fd, "wb") as pending:
            if pending.write(new) != len(new):
                raise OSError("Incomplete fixture write")
            pending.flush()
            if case == "swap_stage":
                (zone / stage).unlink()
                (zone / stage).symlink_to(sentinel)
            if case in ("swap_directory", "redirect_directory"):
                zone.rename(tmp_path / "original")
                if case == "swap_directory":
                    zone.mkdir()
                    (zone / target).write_bytes(old)
                else:
                    zone.symlink_to(decoy, target_is_directory=True)
            current = os.open(target, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                              dir_fd=directory)
            with os.fdopen(current, "rb", buffering=0) as source:
                checked_file(target, source)
                raw = source.read(8193)
                if len(raw) != os.fstat(current).st_size:
                    raise ValueError("Incomplete or oversized fixture")
                decode_preview_set(raw)
                if raw != old:
                    raise RevisionConflict
                checked_file(stage, pending)
                same_directory()
                os.replace(stage, target, src_dir_fd=directory, dst_dir_fd=directory)

    try:
        if case == "occupied":
            (zone / stage).write_bytes(b"occupied")
        elif case == "stage_link":
            (zone / stage).symlink_to(sentinel)
        elif case == "target_link":
            (zone / target).unlink()
            (zone / target).symlink_to(sentinel)
        elif case == "conflict":
            (zone / target).write_bytes(encode_preview_set(entries(3)))
        elif case == "oversized":
            (zone / target).write_bytes(old.ljust(8193))
        previous = (zone / target).lstat()
        if case == "replace":
            update()
            assert (zone / target).read_bytes() == new
            assert not os.path.samestat(previous, (zone / target).lstat())
            assert not (zone / stage).exists()
        else:
            expected = {"occupied": FileExistsError, "stage_link": FileExistsError,
                        "target_link": OSError, "oversized": ValueError}
            with pytest.raises(expected.get(case, RevisionConflict)) as caught:
                update()
            if case == "target_link":
                import errno
                assert caught.value.errno == errno.ELOOP
            assert os.path.samestat(previous, os.stat(target, dir_fd=directory, follow_symlinks=False))
            if case == "occupied":
                assert (zone / stage).read_bytes() == b"occupied"
            if case == "swap_directory":
                assert (zone / target).read_bytes() == old
        assert list(decoy.iterdir()) == [sentinel]
        assert sentinel.read_bytes() == b"untouched"
    finally:
        os.close(directory)


@pytest.fixture
def windows_pin():
    from tests._preview_location import make_windows_pin
    return make_windows_pin()


@pytest.mark.skipif(sys.platform != "win32", reason="Win32 handle experiment only")
@pytest.mark.parametrize("case", ["directory", "file", "both", "directory_link", "file_link"])
def test_windows_preview_handles(tmp_path, case, capsys, windows_pin):
    pin = windows_pin
    zone = tmp_path / "zone"
    target = zone / "preview.json"
    neighbor = tmp_path / "neighbor"
    neighbor.mkdir()
    marker = neighbor / "preview.json"
    marker.write_bytes(b"unchanged")
    if case != "directory_link":
        zone.mkdir()
    if case.endswith("_link"):
        directory = case == "directory_link"
        link = zone if directory else target
        try:
            link.symlink_to(neighbor if directory else marker, target_is_directory=directory)
        except OSError as error:
            if error.winerror not in (50, 1314):
                raise
            with capsys.disabled():
                print(f"\nWin32 {case} unavailable {error.winerror}", flush=True)
            pytest.skip("No unprivileged symlink support")
        with pytest.raises(ValueError, match="Reparse point"):
            with pin(link, directory):
                pytest.fail("Link admitted")
        if directory:
            link.rmdir()
        else:
            link.unlink()
    elif case == "directory":
        moved = tmp_path / "moved"
        with pin(zone, True):
            with pytest.raises(OSError) as denied:
                zone.rename(moved)
            assert denied.value.winerror in (5, 32)
        zone.rename(moved)
    else:
        pending = zone / "pending.json"
        target.write_bytes(b"old")
        pending.write_bytes(b"new")
        from contextlib import nullcontext
        with pin(zone, True) if case == "both" else nullcontext():
            with pin(target, False):
                with pytest.raises(OSError) as denied:
                    pending.replace(target)
                assert denied.value.winerror in (5, 32)
            assert target.read_bytes() == b"old"
        pending.replace(target)
        assert target.read_bytes() == b"new"
    assert marker.read_bytes() == b"unchanged"
    with capsys.disabled():
        print(f"\nWin32 {case} rejected and released", flush=True)


@pytest.mark.skipif(sys.platform != "win32", reason="Win32 sharing matrix only")
@pytest.mark.parametrize("directory_share,file_share,release", [
    (0, 0, "none"), (0, 1, "none"), (0, 5, "none"),
    (1, 0, "none"), (3, 0, "none"), (5, 0, "none"), (7, 0, "none"),
    (1, 1, "file"), (3, 1, "file"), (5, 1, "file"), (7, 1, "file"),
    (1, 1, "directory"),
])
def test_windows_share_matrix(tmp_path, windows_pin, capsys, directory_share, file_share, release):
    from contextlib import ExitStack

    root = tmp_path / "owned"
    root.mkdir()
    zone = root / "zone"
    zone.mkdir()
    marker = root / "neighbor"
    marker.write_bytes(b"unchanged")
    target, pending = zone / "preview.json", zone / "pending.json"
    target.write_bytes(b"old")
    pending.write_bytes(b"new")

    def probe(step, guarded=False):
        try:
            pending.replace(target)
        except OSError as exc:
            code = exc.winerror
        else:
            code = 0
        with capsys.disabled():
            print(f"\nShareProbe d={directory_share} f={file_share} release={release} "
                  f"step={step} code={code}", flush=True)
        assert code in (5, 32) if guarded else code in (0, 5, 32)
        assert target.read_bytes() == (b"old" if code else b"new")
        assert pending.exists() == bool(code)
        assert marker.read_bytes() == b"unchanged"
        return code

    # The outer directory stays pinned with share-read even in the control case.
    with windows_pin(root, True):
        with ExitStack() as directory, ExitStack() as file:
            if directory_share:
                directory.enter_context(windows_pin(zone, True, directory_share))
            if file_share:
                file.enter_context(windows_pin(target, False, file_share))
            if release != "none":
                probe("both", guarded=True)
                if release == "file":
                    file.close()
                else:
                    directory.close()
            code = probe("sample", guarded=file_share == 1 and release != "file")
            if not directory_share and not file_share:
                assert code == 0
        # Distinct control pair. Never retry the original operation.
        control = zone / "control.json"
        replacement = zone / "control-new.json"
        control.write_bytes(b"before")
        replacement.write_bytes(b"after")
        replacement.replace(control)
        assert control.read_bytes() == b"after"
        assert marker.read_bytes() == b"unchanged"


def test_owner_turnover_fences_inflight_cas():
    """One shared port. Even identical bytes cannot transfer an old epoch."""
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event as Signal, Lock
    from gideon.core.preview_repository import EpochBinding, PreviewEpoch

    lock = Lock()
    owner = PreviewEpoch()
    record = (0, encode_preview_set(entries(1)))
    pending, resume = Signal(), Signal()
    writes = []

    class Port:
        def read_for(self, epoch):
            with lock:
                if epoch is not owner:
                    raise PermissionError("Retired session")
                return record

        def compare_exchange_for(self, epoch, expected, replacement):
            nonlocal record
            if not resume.is_set():
                pending.set()
                assert resume.wait(5)
            with lock:
                if epoch is not owner or record != expected:
                    return False
                record = replacement
                writes.append(record[0])
                if record[0] == 1:
                    raise OSError("lost acknowledgement")
                return True

    port = Port()
    with pytest.raises(ValueError):
        EpochBinding(port, None)
    retired = StoredPreviews(EpochBinding(port, owner))
    selection = retired.select()
    with ThreadPoolExecutor(max_workers=1) as pool:
        stale = pool.submit(retired.replace_selected, encode_preview_set(entries(2)), selected=selection)
        try:
            assert pending.wait(2)
            with lock:
                owner = PreviewEpoch()
            current = StoredPreviews(EpochBinding(port, owner))
            assert current.snapshot() == PreviewSnapshot(0, entries(1))
        finally:
            resume.set()
        with pytest.raises(RevisionConflict):
            stale.result(timeout=2)
    assert writes == []
    with pytest.raises(PermissionError):
        retired.snapshot()

    with pytest.raises(UnconfirmedWrite) as lost:
        current.replace(encode_preview_set(entries(3)), expected_revision=0)
    assert current.reconcile_current(lost.value).state is SlotState.EXPECTED
    with lock:
        owner = PreviewEpoch()
    successor = StoredPreviews(EpochBinding(port, owner))
    assert successor.snapshot() == PreviewSnapshot(1, entries(3))
    with pytest.raises(PermissionError):
        current.reconcile_current(lost.value)
    with pytest.raises(PermissionError):
        lost.value.reconcile()
    with pytest.raises(RevisionConflict):
        successor.reconcile_current(lost.value)
    assert writes == [1]
    assert successor.replace_selected(encode_preview_set(entries(2)),
                                      selected=successor.select()).revision == 2
    assert writes == [1, 2]


@pytest.mark.parametrize("enabled", [True, False])
def test_import_single_is_disabled_and_requires_fresh_revision(enabled):
    original = ProcessStartedPreview("Example", "demo", enabled)
    source = encode_preview(original) + b" "
    repo = PreviewRepository(encode_preview_set(entries(1)))
    added = repo.import_single(source, entry_id="chosen", expected_revision=0)
    assert added == PreviewSnapshot(1, entries(1) + (
        PreviewEntry("chosen", ProcessStartedPreview("Example", "demo", False)),))
    assert source == encode_preview(original) + b" "
    event = Event(ProcessSignal.PROCESS_STARTED, {"process": "demo"})
    assert evaluate_current(repo, added, event) == SnapshotEvaluation(1, EvaluationStatus.EVALUATED)
    with pytest.raises(RevisionConflict):
        repo.import_single(source, entry_id="other", expected_revision=0)
    with pytest.raises(ValueError):
        repo.import_single(source, entry_id="chosen", expected_revision=1)
    assert repo.snapshot() is added
    explicit = repo.edit(SetEnabled("chosen", True), expected_revision=1)
    assert evaluate_current(repo, explicit, event).matched_ids == ("chosen",)


def test_import_single_rejects_incompatible_or_overflowing_candidate(rule):
    valid = encode_preview(ProcessStartedPreview("Example", "demo", True))
    large = ProcessStartedPreview("x" * 230, "y" * 230, True)
    initial = tuple(PreviewEntry(f"r{i}", large) for i in range(14))
    for base, source, identifier in (
        (entries(1), encode(rule), "chosen"),
        (entries(1), encode_preview_set(entries(1)), "chosen"),
        (entries(1), encode_preview(ProcessStartedPreview("Demo: second", "demo", True)), "chosen"),
        (entries(1), valid, "../path"),
        (entries(16), valid, "chosen"),
        (initial, encode_preview(large), "chosen"),
    ):
        repo = PreviewRepository(encode_preview_set(base))
        before = repo.snapshot()
        with pytest.raises(ValueError):
            repo.import_single(source, entry_id=identifier, expected_revision=0)
        assert repo.snapshot() is before


def test_import_set_keeps_ids_order_and_existing_flags_in_one_revision():
    enabled = ProcessStartedPreview("Same", "demo", True)
    disabled = ProcessStartedPreview("Same", "demo", False)
    base = (PreviewEntry("original", enabled),)
    incoming = (PreviewEntry("z", enabled), PreviewEntry("a", disabled))
    raw = encode_preview_set(incoming)
    repo = PreviewRepository(encode_preview_set(base))
    added = repo.import_set(raw, expected_revision=0)
    assert added == PreviewSnapshot(1, base + (
        PreviewEntry("z", disabled), PreviewEntry("a", disabled)))
    assert decode_preview_set(raw) == incoming
    event = Event(ProcessSignal.PROCESS_STARTED, {"process": "demo"})
    assert evaluate_current(repo, added, event).matched_ids == ("original",)
    with pytest.raises(RevisionConflict):
        repo.import_set(raw, expected_revision=0)
    with pytest.raises(ValueError):
        repo.import_set(raw, expected_revision=1)
    assert repo.snapshot() is added


def test_import_set_rejects_whole_batch_on_late_collision_or_overflow():
    rule = ProcessStartedPreview("Example", "demo", True)
    pair = (PreviewEntry("fresh", rule), PreviewEntry("last", rule))
    large = ProcessStartedPreview("x" * 230, "y" * 230, True)
    heavy = tuple(PreviewEntry(f"r{i}", large) for i in range(15))
    for base, raw in (
        (entries(1), b'{"version":1,"rules":['),
        (entries(1), encode_preview(rule)),
        (entries(1), encode_preview_set((pair[0], PreviewEntry("item-0", rule)))),
        (entries(15), encode_preview_set(pair)),
        (heavy[:13], encode_preview_set(heavy[13:])),
    ):
        repo = PreviewRepository(encode_preview_set(base))
        before = repo.snapshot()
        with pytest.raises(ValueError):
            repo.import_set(raw, expected_revision=0)
        assert repo.snapshot() is before


def test_import_set_rechecks_revision_at_commit(monkeypatch):
    repo = PreviewRepository(encode_preview_set(entries(1)))
    commit = repo.replace
    winner = encode_preview_set(entries(2))

    def interleave(raw, *, expected_revision):
        commit(winner, expected_revision=0)
        return commit(raw, expected_revision=expected_revision)

    monkeypatch.setattr(repo, "replace", interleave)
    with pytest.raises(RevisionConflict):
        repo.import_set(encode_preview_set(entries(4)[2:]), expected_revision=0)
    assert repo.snapshot() == PreviewSnapshot(1, entries(2))


def test_preview_selection_import_edit_export_and_evaluate():
    initial = encode_preview_set(entries(1))
    repo = PreviewRepository(initial)
    other = PreviewRepository(initial)
    base = repo.snapshot()
    foreign = other.snapshot()
    event = Event(ProcessSignal.PROCESS_STARTED, {"process": "demo"})
    assert foreign == base
    with pytest.raises(RevisionConflict):
        repo.export_current(foreign)
    assert evaluate_current(repo, foreign, event).status is EvaluationStatus.SELECTION_CONFLICT

    incoming = PreviewEntry("chosen", ProcessStartedPreview("Example", "demo", True))
    raw = encode_preview_set((incoming,)) + b" "
    added = repo.import_set(raw, expected_revision=base.revision)
    assert not added.entries[-1].preview.enabled
    assert evaluate_current(repo, added, event).matched_ids == ()
    selected = repo.edit(SetEnabled("chosen", True), expected_revision=added.revision)
    with pytest.raises(RevisionConflict):
        repo.export_current(added)
    assert evaluate_current(repo, added, event).status is EvaluationStatus.SELECTION_CONFLICT
    exported = repo.export_current(selected)
    assert exported == encode_preview_set(base.entries + (incoming,))
    assert decode_preview_set(exported) == selected.entries
    assert repo.snapshot() is selected
    assert evaluate_current(repo, selected, event) == SnapshotEvaluation(
        2, EvaluationStatus.EVALUATED, ("chosen",))


def test_export_rejects_change_during_encoding(monkeypatch):
    from gideon.core import preview_repository

    repo = PreviewRepository(encode_preview_set(entries(1)))
    selected = repo.snapshot()
    replacement = encode_preview_set(entries(2))

    def interleave(items):
        payload = encode_preview_set(items)
        repo.replace(replacement, expected_revision=selected.revision)
        return payload

    monkeypatch.setattr(preview_repository, "encode_preview_set", interleave)
    with pytest.raises(RevisionConflict):
        repo.export_current(selected)
    assert repo.snapshot() == PreviewSnapshot(1, entries(2))


@pytest.mark.skipif(sys.platform not in ("linux", "win32"), reason="Native lock probes")
@pytest.mark.parametrize("shutdown", ["close", "terminate", "swap"])
def test_preview_owner_process_lock(tmp_path, shutdown, capsys):
    import errno
    import multiprocessing
    from tests._preview_location import acquire_once, hold_preview_lock, lock_identity

    path = tmp_path / "preview.lock"
    path.write_bytes(b"L")
    with path.open("r+b", buffering=0) as initial:
        expected = lock_identity(initial)
    ctx = multiprocessing.get_context("spawn")
    parent, child = ctx.Pipe()
    worker = ctx.Process(target=hold_preview_lock, args=(tmp_path, expected, child))
    result = "original"
    with parent, child:
        worker.start()
        try:
            child.close()
            assert parent.poll(10) and parent.recv_bytes(8) == b"held"
            with path.open("r+b", buffering=0) as contender:
                with pytest.raises(OSError) as busy:
                    acquire_once(contender, expected)
                assert busy.value.errno in (errno.EAGAIN, errno.EACCES)
            if shutdown == "swap":
                candidate = tmp_path / "candidate.lock"
                candidate.write_bytes(b"L")
                try:
                    candidate.replace(path)
                except PermissionError as error:
                    assert sys.platform == "win32" and error.winerror in (5, 32)
                    result = f"blocked-{error.winerror}"
                else:
                    result = "changed"
                    with path.open("r+b", buffering=0) as changed:
                        with pytest.raises(ValueError, match="Changed lock object"):
                            acquire_once(changed, expected)
            if shutdown == "terminate":
                worker.terminate()
            else:
                parent.send_bytes(b"close")
            worker.join(5)
            assert worker.exitcode is not None
            assert (worker.exitcode != 0) == (shutdown == "terminate")
        finally:
            if worker.is_alive():
                worker.terminate()
                worker.join(2)
            if worker.is_alive():
                worker.kill()
                worker.join(2)
            assert not worker.is_alive()
            worker.close()

    if shutdown == "swap":
        if result != "changed":
            candidate.replace(path)
        with path.open("r+b", buffering=0) as changed:
            with pytest.raises(ValueError, match="Changed lock object"):
                acquire_once(changed, expected)
    else:
        with path.open("r+b", buffering=0) as successor:
            acquire_once(successor, expected)
    assert path.read_bytes() == b"L"
    with capsys.disabled():
        print(f"\nOwnerLock {shutdown} busy={busy.value.errno} path={result}", flush=True)


@pytest.mark.skipif(sys.platform not in ("linux", "win32"), reason="Native owner lock")
def test_preview_owner_handoff_cas(tmp_path):
    import errno
    import multiprocessing
    from tests._preview_location import commit_under_lease, lock_identity, owned_slot

    ctx = multiprocessing.get_context("spawn")
    root = tmp_path / "owned"
    root.mkdir(mode=0o700)
    info = root.lstat()
    with (root / "preview.lock").open("xb") as stream:
        stream.write(b"L")
        identity = lock_identity(stream)
    old, new, stale = (encode_preview_set(entries(n)) for n in (1, 2, 3))
    initial = bytes(8) + old
    memory = None
    if sys.platform == "linux":
        (root / "preview.bin").write_bytes(initial)
    else:
        memory = ctx.RawArray("B", initial.ljust(8200, b"\0"))
    args = root, (info.st_dev, info.st_ino), identity, memory
    with owned_slot(*args) as reader:
        assert reader.read() == (0, old)
    parent, child = ctx.Pipe()
    worker = ctx.Process(target=commit_under_lease, args=(args, new, child))
    with parent, child:
        worker.start()
        try:
            child.close()
            for stage in (b"held", b"committed"):
                assert parent.poll(10) and parent.recv_bytes(16) == stage
                with pytest.raises(OSError) as denied:
                    with owned_slot(*args):
                        pytest.fail("Second writer admitted")
                assert denied.value.errno in (errno.EAGAIN, errno.EACCES)
                parent.send_bytes(b"next")
            worker.join(5)
            assert worker.exitcode == 0
        finally:
            if worker.is_alive():
                worker.terminate()
                worker.join(2)
            if worker.is_alive():
                worker.kill()
                worker.join(2)
            assert not worker.is_alive()
            worker.close()

    with owned_slot(*args) as slot:
        successor = StoredPreviews(slot)
        assert successor.snapshot() == PreviewSnapshot(1, entries(2))
        assert slot.compare_exchange((0, old), (1, stale)) is False
        with pytest.raises(RevisionConflict):
            successor.replace(stale, expected_revision=0)
        assert slot.read() == (1, new)
    with pytest.raises(PermissionError):
        successor.snapshot()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows cooperative replacement only")
@pytest.mark.parametrize("case", ["commit", "changed_bytes", "changed_file", "reparse"])
def test_windows_cooperative_replace(tmp_path, windows_pin, capsys, case):
    import multiprocessing
    from tests._preview_location import acquire_once, expect_busy_owner, lock_identity

    outer = tmp_path / "owned"
    zone = outer / "slot"
    zone.mkdir(parents=True)
    marker = outer / "neighbor.json"
    marker.write_bytes(b"untouched")
    lock = zone / "preview.lock"
    lock.write_bytes(b"L")
    target, pending = zone / "preview.json", zone / "pending.json"
    old, new = encode_preview_set(entries(1)), encode_preview_set(entries(2))
    target.write_bytes(old)

    def inspect(path):
        with windows_pin(path, False), path.open("rb", buffering=0) as stream:
            identity = lock_identity(stream)
            raw = stream.read(8193)
            decode_preview_set(raw)
            return identity, raw

    with windows_pin(outer, True, 1), windows_pin(zone, True, 3):
        for directory in (outer, zone):
            with pytest.raises(PermissionError) as denied:
                directory.rename(directory.with_name("renamed"))
            assert denied.value.winerror in (5, 32)
        with lock.open("r+b", buffering=0) as initial:
            expected = lock_identity(initial)
        with lock.open("r+b", buffering=0) as owner:
            acquire_once(owner, expected)
            before = inspect(target)
            with pending.open("xb") as stream:
                stream.write(new)
                staged = lock_identity(stream), new

            if case == "commit":
                worker = multiprocessing.get_context("spawn").Process(
                    target=expect_busy_owner, args=(zone, expected))
                worker.start()
                try:
                    worker.join(10)
                    assert worker.exitcode == 0
                finally:
                    if worker.is_alive():
                        worker.terminate()
                        worker.join(2)
                    if worker.is_alive():
                        worker.kill()
                        worker.join(2)
                    assert not worker.is_alive()
                    worker.close()
            elif case == "changed_bytes":
                target.write_bytes(encode_preview_set(entries(3)))
            elif case == "changed_file":
                other = zone / "other.json"
                other.write_bytes(old)
                other.replace(target)
            else:
                pending.unlink()
                try:
                    pending.symlink_to(marker)
                except OSError as error:
                    if error.winerror in (50, 1314):
                        pytest.skip("No unprivileged symlink support")
                    raise

            def commit():
                if (inspect(target) != before or inspect(pending) != staged
                        or lock_identity(owner) != expected):
                    raise RevisionConflict("Fixture changed")
                pending.replace(target)
                assert inspect(target) == staged
                assert lock_identity(owner) == expected

            if case == "commit":
                commit()
                assert not pending.exists()
            else:
                prior = inspect(target)
                with pytest.raises(ValueError if case == "reparse" else RevisionConflict) as error:
                    commit()
                if case == "reparse":
                    assert str(error.value) == "Reparse point"
                assert inspect(target) == prior
        assert marker.read_bytes() == b"untouched"
    with capsys.disabled():
        print(f"\nCooperativeWin {case} checked", flush=True)


@pytest.mark.skipif(sys.platform not in ("linux", "win32"), reason="Native fixture lock")
@pytest.mark.parametrize("cut", ["before", "after"])
def test_json_owner_exit_at_replace(tmp_path, cut, capsys):
    import multiprocessing
    from tests._preview_location import exit_at_replace, lock_identity, owned_slot

    root = tmp_path / "owned" / "slot"
    root.mkdir(parents=True, mode=0o700)
    info = root.lstat()
    with (root / "preview.lock").open("xb") as stream:
        stream.write(b"L")
        identity = lock_identity(stream)
    old, new = encode_preview_set(entries(1)), encode_preview_set(entries(2))
    (root / "preview.bin").write_bytes(bytes(8) + old)
    args = root, (info.st_dev, info.st_ino), identity, None
    worker = multiprocessing.get_context("spawn").Process(
        target=exit_at_replace, args=(args, new, cut))
    worker.start()
    try:
        worker.join(10)
        assert worker.exitcode == 23
    finally:
        if worker.is_alive():
            worker.terminate()
            worker.join(2)
        if worker.is_alive():
            worker.kill()
            worker.join(2)
        assert not worker.is_alive()
        worker.close()

    # Identical exit codes carry no commit information. Reconcile by reading only.
    with owned_slot(*args) as successor:
        state = UnconfirmedWrite(successor, (0, old), (1, new)).reconcile()
        if cut == "before":
            assert state.state is SlotState.PREVIOUS
            candidate = root / "pending.bin"
            original = candidate.lstat()
            with pytest.raises(FileExistsError):
                successor.require_clean_stage()
            assert candidate.lstat() == original
            assert successor.read() == (0, old)
        else:
            assert state.state is SlotState.EXPECTED
            successor.require_clean_stage()
            assert successor.read() == (1, new)
    with capsys.disabled():
        print(f"\nOwnerExit {cut} reconciled={state.state.value}", flush=True)


def _inspect_without_intent(root, directory_id, identity):
    """Test-only recovery policy. No original port, intent or comparison pairs."""
    from tests._preview_location import owned_slot

    with owned_slot(root, directory_id, identity, None) as slot:
        try:
            slot.require_clean_stage()
        except FileExistsError:
            return "UNKNOWN", "pending"
        try:
            StoredPreviews(slot).snapshot()
        except ValueError:
            return "UNKNOWN", "invalid"
        return "UNKNOWN", "readable"


@pytest.mark.skipif(sys.platform not in ("linux", "win32"), reason="Native fixture lock")
def test_new_owner_without_intent(tmp_path):
    from tests._preview_location import lock_identity

    for case in ("previous", "expected", "corrupt", "pending"):
        root = tmp_path / case
        root.mkdir(mode=0o700)
        info = root.lstat()
        with (root / "preview.lock").open("xb") as stream:
            stream.write(b"L")
            identity = lock_identity(stream)
        revision = int(case == "expected")
        raw = b"{" if case == "corrupt" else encode_preview_set(entries(1 + revision))
        (root / "preview.bin").write_bytes(revision.to_bytes(8, "big") + raw)
        if case == "pending":
            (root / "pending.bin").write_bytes(b"unidentified")

        def evidence():
            return {p.name: (p.stat().st_ino, p.stat().st_mtime_ns, p.read_bytes())
                    for p in root.iterdir()}

        before = evidence()
        reason = {"pending": "pending", "corrupt": "invalid"}.get(case, "readable")
        assert _inspect_without_intent(root, (info.st_dev, info.st_ino), identity) == (
            "UNKNOWN", reason)
        assert evidence() == before


def test_selected_write_compares_original_bytes_and_session():
    original = encode_preview_set(entries(1))
    replacement = encode_preview_set(entries(2))

    class Slot:
        record = (7, original)
        attempts = 0

        def read(self):
            return self.record

        def compare_exchange(self, expected, proposed):
            self.attempts += 1
            if self.record != expected:
                return False
            self.record = proposed
            return True

    slot = Slot()
    owner = StoredPreviews(slot)
    selected = owner.select()
    assert selected.snapshot == PreviewSnapshot(7, entries(1))
    with pytest.raises(RevisionConflict):
        StoredPreviews(slot).replace_selected(replacement, selected=selected)
    with pytest.raises(ValueError):
        owner.replace_selected(b"{", selected=selected)
    assert slot.attempts == 0

    # Even a semantically equivalent re-encoding changes the trusted pair.
    for changed in (encode_preview_set(entries(3)), original + b" "):
        slot.record = (7, original)
        selected = owner.select()
        slot.record = (7, changed)
        with pytest.raises(RevisionConflict):
            owner.replace_selected(replacement, selected=selected)
        assert slot.record == (7, changed)

    fresh = owner.select()
    assert owner.replace_selected(replacement, selected=fresh) == PreviewSnapshot(8, entries(2))
    with pytest.raises(RevisionConflict):
        owner.replace_selected(original, selected=fresh)
    assert slot.record == (8, replacement)
    assert slot.attempts == 3  # stale reuse never reaches the port


@pytest.mark.parametrize("lost_ack", [False, True])
def test_owner_write_fences_restored_pair_and_overlapping_read(lost_ack):
    original = (7, encode_preview_set(entries(1)))
    replacement = encode_preview_set(entries(2))

    class Slot:
        record = original
        attempts = 0
        on_read = None

        def read(self):
            observed = self.record
            if self.on_read:
                callback, self.on_read = self.on_read, None
                callback()
            return observed

        def compare_exchange(self, expected, proposed):
            self.attempts += 1
            assert self.record == expected
            self.record = proposed
            if self.attempts == 1:
                with pytest.raises(RevisionConflict):
                    owner.select()
                if lost_ack:
                    raise OSError
            return True

    slot = Slot()
    owner = StoredPreviews(slot)
    stale = owner.select()

    def write_and_restore():
        if lost_ack:
            with pytest.raises(UnconfirmedWrite):
                owner.replace_selected(replacement, selected=owner.select())
        else:
            owner.replace(replacement, expected_revision=7)
        assert slot.record == (8, replacement)
        slot.record = original  # synthetic rollback, same revision AND bytes

    slot.on_read = write_and_restore
    with pytest.raises(RevisionConflict):
        owner.select()
    with pytest.raises(RevisionConflict):
        owner.replace_selected(replacement, selected=stale)
    assert slot.attempts == 1 and slot.record == original
    assert owner.replace_selected(replacement, selected=owner.select()).revision == 8
    assert slot.attempts == 2


def test_selection_cannot_adopt_a_later_revision_with_identical_bytes():
    from dataclasses import replace
    from unittest.mock import Mock

    payload = encode_preview_set(entries(1))
    slot = Mock()
    slot.read.return_value = (4, payload)
    slot.compare_exchange.return_value = True
    owner = StoredPreviews(slot)
    selected = owner.select()
    slot.read.return_value = (5, payload)
    newer = owner.snapshot()
    altered = replace(selected, snapshot=newer)
    with pytest.raises(RevisionConflict):
        owner.replace_selected(encode_preview_set(entries(2)), selected=altered)
    slot.compare_exchange.assert_not_called()
    assert owner.replace_selected(payload, selected=owner.select()).revision == 6


def test_identical_selected_writers_during_lost_ack():
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event as Signal

    committed, release = Signal(), Signal()
    payload = encode_preview_set(entries(2))

    class Slot:
        record = (7, encode_preview_set(entries(1)))
        attempts = 0

        def read(self):
            return self.record

        def compare_exchange(self, expected, proposed):
            self.attempts += 1
            assert self.record == expected
            self.record = proposed
            committed.set()
            assert release.wait(5)
            raise OSError("lost acknowledgement")

    slot = Slot()
    owner = StoredPreviews(slot)
    first, second = owner.select(), owner.select()
    with ThreadPoolExecutor(max_workers=2) as pool:
        writer = pool.submit(owner.replace_selected, payload, selected=first)
        try:
            assert committed.wait(3)
            loser = pool.submit(owner.replace_selected, payload, selected=second)
            with pytest.raises(RevisionConflict):
                loser.result(timeout=3)
            with pytest.raises(RevisionConflict):
                pool.submit(owner.select).result(timeout=3)
        finally:
            release.set()
        with pytest.raises(UnconfirmedWrite) as lost:
            writer.result(timeout=3)
    assert lost.value.reconcile().state is SlotState.EXPECTED
    assert slot.attempts == 1


@pytest.mark.parametrize("committed", [False, True])
def test_port_exception_preserves_reconciliation_without_replay(committed):
    from unittest.mock import Mock

    slot = Mock()
    old = (1, encode_preview_set(entries(1)))
    candidate = encode_preview_set(entries(2))
    slot.read.return_value = old

    def fail(expected, replacement):
        if committed:
            slot.read.return_value = replacement
        raise RuntimeError("synthetic adapter detail")

    slot.compare_exchange.side_effect = fail
    owner = StoredPreviews(slot)
    selection = owner.select()
    with pytest.raises(UnconfirmedWrite) as lost:
        owner.replace_selected(candidate, selected=selection)
    assert "synthetic adapter detail" not in str(lost.value)
    assert lost.value.__context__ is None
    assert slot.read.call_count == 1
    observation = lost.value.reconcile()
    assert observation.state is (SlotState.EXPECTED if committed else SlotState.PREVIOUS)
    assert observation.snapshot == owner.snapshot()
    with pytest.raises(RevisionConflict):
        owner.replace_selected(candidate, selected=selection)
    slot.compare_exchange.assert_called_once_with(old, (2, candidate))


def test_discard_edit_bases_without_touching_the_slot():
    from unittest.mock import Mock

    slot = Mock()
    original = (2, encode_preview_set(entries(1)))
    slot.read.return_value = original
    owner = StoredPreviews(slot)
    independent = StoredPreviews(slot)
    other = independent.select()
    a, b = owner.select(), owner.select()
    slot.reset_mock()
    owner.invalidate_selections()
    owner.invalidate_selections()
    for stale in (a, b):
        with pytest.raises(RevisionConflict):
            owner.replace_selected(original[1], selected=stale)
    assert slot.mock_calls == []
    assert a.snapshot == PreviewSnapshot(2, entries(1))

    def invalidate_during_read():
        owner.invalidate_selections()
        return original

    slot.read.side_effect = invalidate_during_read
    with pytest.raises(RevisionConflict):
        owner.select()
    slot.read.side_effect = None
    fresh = owner.select()
    assert fresh.snapshot == other.snapshot
    slot.compare_exchange.return_value = False
    with pytest.raises(RevisionConflict):
        independent.replace_selected(original[1], selected=other)
    slot.compare_exchange.assert_called_once_with(original, (3, original[1]))

    def invalidate_after_admission(expected, proposed):
        owner.invalidate_selections()
        slot.read.return_value = proposed
        return True

    slot.compare_exchange.side_effect = invalidate_after_admission
    saved = owner.replace_selected(encode_preview_set(entries(2)), selected=fresh)
    assert saved == owner.select().snapshot == PreviewSnapshot(3, entries(2))
    assert slot.compare_exchange.call_count == 2


def test_malformed_record_never_becomes_a_snapshot_or_write_base():
    from unittest.mock import Mock

    raw = encode_preview_set(entries(1))
    slot = Mock()
    owner = StoredPreviews(slot)
    slot.read.return_value = (1, raw)
    slot.compare_exchange.return_value = None
    with pytest.raises(UnconfirmedWrite) as lost:
        owner.replace(raw, expected_revision=1)
    slot.reset_mock()

    class Trap:
        def __iter__(self):
            raise AssertionError("Do not unpack arbitrary port results")

    for record in (Trap(), None, [1, raw], {1: None, raw: None}, (1,), (1, raw, 0),
                   (True, raw), (1.0, raw), (-1, raw), (1, bytearray(raw))):
        slot.read.return_value = record
        for read in (owner.snapshot, owner.select, lost.value.reconcile):
            with pytest.raises(ValueError):
                read()
        with pytest.raises(ValueError):
            owner.replace(raw, expected_revision=1)
    slot.compare_exchange.assert_not_called()


@pytest.mark.parametrize("limit", [2**63 - 1, 2**64 - 1])
def test_explicit_revision_ceiling_precedes_cas_and_survives_lost_ack(limit):
    from unittest.mock import Mock

    raw = encode_preview_set(entries(1))
    slot = Mock()
    for invalid in (True, -1, 1.0):
        with pytest.raises(ValueError):
            StoredPreviews(slot, max_revision=invalid)
    owner = StoredPreviews(slot, max_revision=limit)
    with pytest.raises(ValueError):
        owner.replace(raw, expected_revision=limit + 1)
    assert slot.mock_calls == []

    slot.read.return_value = (limit - 1, raw)
    slot.compare_exchange.return_value = 1  # not a boolean acknowledgement
    with pytest.raises(UnconfirmedWrite) as lost:
        owner.replace_selected(raw, selected=owner.select())
    slot.read.return_value = (limit + 1, raw)
    for read in (owner.snapshot, owner.select, lost.value.reconcile):
        with pytest.raises(ValueError):
            read()

    slot.read.return_value = (limit, raw)
    assert lost.value.reconcile().state is SlotState.EXPECTED
    selected = owner.select()
    assert selected.snapshot.revision == limit
    with pytest.raises(ValueError):
        owner.replace(raw, expected_revision=limit)
    with pytest.raises(ValueError):
        owner.replace_selected(raw, selected=selected)
    slot.compare_exchange.assert_called_once_with((limit - 1, raw), (limit, raw))


def test_recovery_requires_two_valid_adjacent_records_before_read():
    from unittest.mock import Mock

    slot = Mock()
    raw = encode_preview_set(entries(1))
    old, new = (0, raw), (1, raw)
    slot.read.return_value = new
    for previous, expected in (
        (old, (True, raw)), ((False, raw), new), (old, (1, bytearray(raw))),
        (old, [1, raw]), (old, old), (new, old), (old, (2, raw)),
        ((0, b"{"), new), (old, (1, raw.ljust(8193))),
    ):
        with pytest.raises(ValueError):
            UnconfirmedWrite(slot, previous, expected)
    with pytest.raises(ValueError):
        UnconfirmedWrite(slot, old, new, max_revision=0)
    assert slot.mock_calls == []

    # A valid noncanonical previous record is compared byte for byte.
    previous = (0, raw + b" ")
    slot.read.return_value = previous
    recovery = UnconfirmedWrite(slot, previous, new)
    assert recovery.reconcile().state is SlotState.PREVIOUS
    slot.read.assert_called_once_with()
    slot.compare_exchange.assert_not_called()


def test_current_recovery_requires_exact_owner_and_issued_pair():
    from copy import copy
    from unittest.mock import Mock

    old = (2, encode_preview_set(entries(1)))
    new = (3, encode_preview_set(entries(2)))
    slot = Mock()
    slot.read.return_value = old
    slot.compare_exchange.return_value = None
    owner = StoredPreviews(slot)
    with pytest.raises(UnconfirmedWrite) as lost:
        owner.replace_selected(new[1], selected=owner.select())
    slot.read.return_value = new
    error = lost.value
    for foreign in (StoredPreviews(slot), copy(owner)):
        with pytest.raises(RevisionConflict):
            foreign.reconcile_current(error)
    with pytest.raises(RevisionConflict):
        owner.reconcile_current(UnconfirmedWrite(slot, old, new))
    assert slot.read.call_count == 1
    assert owner.reconcile_current(error).state is SlotState.EXPECTED
    error._expected = (3, old[1])
    with pytest.raises(RevisionConflict):
        owner.reconcile_current(error)
    assert slot.read.call_count == 2
    slot.compare_exchange.assert_called_once_with(old, new)


@pytest.mark.parametrize("cut", ["write", "read", "superseded"])
def test_late_recovery_never_revives_retired_generation(cut):
    from unittest.mock import Mock

    raw = encode_preview_set(entries(1))
    slot = Mock()
    slot.read.return_value = (0, raw)
    owner = StoredPreviews(slot)

    def lose_ack(previous, expected):
        if cut == "write":
            owner.invalidate_selections()
        raise OSError

    slot.compare_exchange.side_effect = lose_ack
    with pytest.raises(UnconfirmedWrite) as lost:
        owner.replace(raw, expected_revision=0)
    if cut == "read":
        def retire():
            owner.invalidate_selections()
            return (0, raw)
        slot.read.side_effect = retire
    elif cut == "superseded":
        with pytest.raises(UnconfirmedWrite) as newer:
            owner.replace(raw, expected_revision=0)
        assert owner.reconcile_current(newer.value).state is SlotState.PREVIOUS
    reads = slot.read.call_count
    with pytest.raises(RevisionConflict):
        owner.reconcile_current(lost.value)
    assert slot.read.call_count == reads + (cut == "read")
    assert slot.compare_exchange.call_count == (2 if cut == "superseded" else 1)


def test_shallow_copy_cannot_reuse_retired_owner_selection():
    from copy import copy
    from unittest.mock import Mock

    raw = encode_preview_set(entries(1))
    slot = Mock()
    slot.read.return_value = (7, raw)
    slot.compare_exchange.return_value = True
    owner = StoredPreviews(slot)
    selected = owner.select()
    duplicate = copy(owner)
    owner.invalidate_selections()
    with pytest.raises(RevisionConflict):
        duplicate.replace_selected(raw, selected=selected)
    slot.compare_exchange.assert_not_called()
    assert owner.replace_selected(raw, selected=owner.select()).revision == 8


@pytest.mark.parametrize("single", [True, False])
def test_first_import_starts_disabled_without_seed_rule(single):
    first = PreviewEntry("first", ProcessStartedPreview("Example", "demo", True))
    second = PreviewEntry("second", first.preview)
    if single:
        raw = encode_preview(first.preview)
        repo = PreviewRepository.draft_from_single(raw, entry_id=first.id)
    else:
        raw = encode_preview_set((second, first))
        repo = PreviewRepository.draft_from_set(raw)
        assert PreviewRepository(raw).snapshot().entries == (second, first)
    base = repo.snapshot()
    assert base.revision == 0
    assert tuple(e.id for e in base.entries) == (("first",) if single else ("second", "first"))
    assert all(not e.preview.enabled for e in base.entries)
    assert decode_preview_set(repo.export_current(base)) == base.entries
    event = Event(ProcessSignal.PROCESS_STARTED, {"process": "demo"})
    assert evaluate_current(repo, base, event).matched_ids == ()
    enabled = repo.edit(SetEnabled("first", True), expected_revision=0)
    assert evaluate_current(repo, enabled, event).matched_ids == ("first",)


def test_first_import_does_not_guess_format_or_accept_invalid_id():
    preview = ProcessStartedPreview("Example", "demo", True)
    single = encode_preview(preview)
    with pytest.raises(ValueError):
        PreviewRepository.draft_from_single(single, entry_id="../first")
    with pytest.raises(ValueError):
        PreviewRepository.draft_from_set(single)
    with pytest.raises(ValueError):
        PreviewRepository.draft_from_single(encode_preview_set(entries(1)), entry_id="first")


def test_compare_edit_matches_before_explicit_apply_to_selected_draft():
    raw = encode_preview(ProcessStartedPreview("Demo", "demo", True))
    repo = PreviewRepository.draft_from_single(raw, entry_id="first")
    other = PreviewRepository.draft_from_single(raw, entry_id="first")
    base = repo.snapshot()
    foreign = other.snapshot()
    assert base == foreign and base is not foreign
    event = Event(ProcessSignal.PROCESS_STARTED, {"process": "demo"})
    change = SetEnabled("first", True)
    candidate = repo.preview_edit(change, selected=base)
    assert evaluate_current(repo, base, event) == SnapshotEvaluation(
        0, EvaluationStatus.EVALUATED, ())
    assert evaluate_preview(candidate, event) == Evaluation(EvaluationStatus.EVALUATED, ("first",))
    assert repo.snapshot() is base
    with pytest.raises(RevisionConflict):
        other.edit_selected(change, selected=base)
    assert other.snapshot() is foreign
    with pytest.raises(ValueError):
        repo.preview_edit(DeleteRule("first"), selected=base)
    assert repo.snapshot() is base
    applied = repo.edit_selected(change, selected=base)
    assert applied.revision == 1 and repo.export_current(applied) == candidate
    with pytest.raises(RevisionConflict):
        repo.edit_selected(change, selected=base)


@pytest.mark.parametrize("phase", ["preview", "apply"])
def test_selected_edit_conflict_preserves_intervening_winner(monkeypatch, phase):
    from gideon.core import preview_repository

    repo = PreviewRepository(encode_preview_set(entries(1)))
    base = repo.snapshot()
    winner = encode_preview_set(entries(2))
    commit = repo.replace
    edit = preview_repository._edited

    def during_preview(items, change):
        commit(winner, expected_revision=0)
        return edit(items, change)

    def during_apply(raw, *, expected_revision):
        commit(winner, expected_revision=0)
        return commit(raw, expected_revision=expected_revision)

    if phase == "preview":
        monkeypatch.setattr(preview_repository, "_edited", during_preview)
    else:
        monkeypatch.setattr(repo, "replace", during_apply)
    with pytest.raises(RevisionConflict):
        repo.edit_selected(SetEnabled("item-0", True), selected=base)
    assert repo.snapshot() == PreviewSnapshot(1, entries(2))


def test_preview_batch_import_requires_selected_draft_before_commit():
    rule = ProcessStartedPreview("Example", "demo", True)
    seed = encode_preview_set((PreviewEntry("original", rule),))
    repo = PreviewRepository(seed)
    other = PreviewRepository(seed)
    base = repo.snapshot()
    from dataclasses import replace
    from gideon.core.batch_review import review_import

    batch = encode_preview_set((PreviewEntry("z", rule), PreviewEntry("a", rule)))
    review = review_import(repo, batch, selected=base)
    candidate = review.candidate
    event = Event(ProcessSignal.PROCESS_STARTED, {"process": "demo"})
    assert evaluate_preview(candidate, event).matched_ids == ("original",)
    assert [(item.id, item.preview.enabled) for item in decode_preview_set(candidate)] == [
        ("original", True), ("z", False), ("a", False)]
    assert repo.snapshot() is base
    with pytest.raises(RevisionConflict):
        review.apply(other)
    assert other.export_current(other.snapshot()) == seed
    with pytest.raises(ValueError):
        review_import(repo, seed, selected=base)
    with pytest.raises(ValueError):
        replace(review, candidate=seed).apply(repo)
    assert repo.snapshot() is base
    applied = review.apply(repo)
    assert applied.revision == 1 and repo.export_current(applied) == candidate
    with pytest.raises(RevisionConflict):
        review.apply(repo)


def test_batch_review_invalidated_even_if_winner_restores_same_bytes(monkeypatch):
    from gideon.core.batch_review import review_import
    from gideon.core import preview_repository

    seed = encode_preview_set(entries(1))
    repo = PreviewRepository(seed)
    base = repo.snapshot()
    decode = preview_repository._disabled_set

    def interleave(raw):
        repo.replace(seed, expected_revision=0)
        return decode(raw)

    monkeypatch.setattr(preview_repository, "_disabled_set", interleave)
    with pytest.raises(RevisionConflict):
        review_import(repo, encode_preview_set(entries(2)[1:]), selected=base)
    assert repo.snapshot() == PreviewSnapshot(1, base.entries)


def test_undo_reviewed_batch_restores_order_and_flags_once():
    from gideon.core.batch_review import review_import
    from gideon.core.batch_undo import apply_with_undo

    seed = encode_preview_set((
        PreviewEntry("z", ProcessStartedPreview("Keep", "demo.exe", True)),
        PreviewEntry("a", ProcessStartedPreview("Also keep", "other.exe", False)),
    ))
    repo = PreviewRepository(seed)
    review = review_import(repo, encode_preview_set(entries(2)), selected=repo.snapshot())
    applied = apply_with_undo(repo, review)
    assert applied.snapshot.revision == 1 and len(applied.snapshot.entries) == 4
    restored = applied.undo()
    assert restored.revision == 2 and repo.export_current(restored) == seed
    with pytest.raises(RevisionConflict):
        applied.undo()
    with pytest.raises(RevisionConflict):
        review.apply(repo)
    assert repo.snapshot() is restored


@pytest.mark.parametrize("during_cas", [False, True])
def test_batch_undo_never_replaces_a_later_edit(monkeypatch, during_cas):
    from gideon.core.batch_review import review_import
    from gideon.core.batch_undo import apply_with_undo

    repo = PreviewRepository(encode_preview_set(entries(1)))
    incoming = encode_preview_set(entries(3)[1:])
    applied = apply_with_undo(repo, review_import(repo, incoming, selected=repo.snapshot()))
    commit = repo.replace
    winner = encode_preview_set(entries(4))

    def interleave(raw, *, expected_revision):
        commit(winner, expected_revision=1)
        return commit(raw, expected_revision=expected_revision)

    if during_cas:
        monkeypatch.setattr(repo, "replace", interleave)
    else:
        commit(winner, expected_revision=1)
    with pytest.raises(RevisionConflict):
        applied.undo()
    assert repo.snapshot() == PreviewSnapshot(2, entries(4))


def test_toggle_review_exact_selection_one_commit_and_undo():
    from gideon.core.toggle_review import review_toggles

    seed = encode_preview_set((
        PreviewEntry("a", ProcessStartedPreview("A", "demo", True)),
        PreviewEntry("b", ProcessStartedPreview("B", "demo", False)),
        PreviewEntry("c", ProcessStartedPreview("C", "demo", True)),
    ))
    repo = PreviewRepository(seed)
    base = repo.snapshot()
    event = Event(ProcessSignal.PROCESS_STARTED, {"process": "demo"})
    changes = (SetEnabled("b", True), SetEnabled("a", False))
    review = review_toggles(repo, changes, event, selected=base)
    assert (review.before.matched_ids, review.after.matched_ids) == (("a", "c"), ("b", "c"))
    for wrong in (changes[:1], changes[::-1], (SetEnabled("b", 1), changes[1])):
        with pytest.raises(ValueError):
            review.confirm(wrong)
        assert repo.snapshot() is base
    applied = review.confirm(changes)
    assert applied.snapshot.revision == 1 and review.cancel() is False
    assert evaluate_current(repo, applied.snapshot, event).matched_ids == review.after.matched_ids
    with pytest.raises(RevisionConflict):
        review.confirm(changes)
    restored = applied.undo()
    assert restored.revision == 2 and repo.export_current(restored) == seed


def test_toggle_review_cancel_foreign_invalid_and_stale():
    from gideon.core.toggle_review import review_toggles

    seed = encode_preview_set(entries(2))
    repo = PreviewRepository(seed)
    base = repo.snapshot()
    changes = (SetEnabled("item-0", True), SetEnabled("item-1", True))
    event = Event(ProcessSignal.PROCESS_STARTED, {"process": "demo.exe"})
    with pytest.raises(RevisionConflict):
        review_toggles(repo, changes, event, selected=PreviewRepository(seed).snapshot())
    for bad in ((), changes * 2, (changes[0], changes[0]), (changes[0], SetEnabled("x", True)),
                (SetEnabled("item-0", False),), (SetEnabled("item-0", 1),)):
        with pytest.raises(ValueError):
            review_toggles(repo, bad, event, selected=base)
    with pytest.raises(ValueError):
        review_toggles(repo, changes, None, selected=base)
    cancelled = review_toggles(repo, changes, event, selected=base)
    assert cancelled.cancel() and not cancelled.cancel()
    with pytest.raises(RevisionConflict):
        cancelled.confirm(changes)
    assert repo.snapshot() is base
    stale = review_toggles(repo, changes, event, selected=base)
    winner = repo.edit_selected(changes[0], selected=base)
    with pytest.raises(RevisionConflict):
        stale.confirm(changes)
    assert repo.snapshot() is winner
    assert evaluate_current(repo, winner, event).matched_ids == ("item-0",)


def test_preview_bus_keeps_observed_process_across_listeners_and_retry():
    from gideon.core.event_ingress import EventIngress, Source
    from gideon.core.ingress_bridge import IngressBridge
    from gideon.core.preview_bus import PreviewEventBus

    source, bus = Source(), PreviewEventBus()
    ingress = EventIngress(source, ProcessSignal, clock=lambda: 1, capacity=2, ttl_ns=5)
    bridge = IngressBridge(ingress, bus)
    raw = encode_preview_set((PreviewEntry("demo", ProcessStartedPreview("Test", "demo.exe", True)),))
    seen = []
    signal = ProcessSignal.PROCESS_STARTED

    def mutate(event):
        event.data["process"] = "demo.exe"
        bus.unsubscribe(signal, mutate)
        bus.subscribe_all(lambda e: seen.append(("late", e.data["process"])))

    bus.subscribe(signal, mutate)
    bus.subscribe_all(lambda e: seen.append(("match", evaluate_preview(raw, e).matched_ids)))
    try:
        for name in ("other.exe", "demo.exe"):
            key = ingress.prepare(source, signal, "ProcessWatcher", {"process": name})
            receipt = bridge.forward(source, key)
            assert bridge.forward(source, key) == receipt
        assert seen == [("match", ()), ("match", ("demo",)), ("late", "demo.exe")]
        with pytest.raises(ValueError):
            bus.publish(Event(signal, {"process": ["demo.exe"]}))
        assert len(seen) == 3
    finally:
        assert bridge.stop()


@pytest.mark.parametrize("cross_thread", [False, True])
def test_preview_bus_cannot_bypass_bridge_by_recursive_publish(cross_thread):
    from concurrent.futures import ThreadPoolExecutor

    from gideon.core.chain_retention import Denied
    from gideon.core.event_ingress import EventIngress, Source
    from gideon.core.ingress_bridge import IngressBridge, Publication
    from gideon.core.preview_bus import PreviewEventBus

    source, bus = Source(), PreviewEventBus()
    signal = ProcessSignal.PROCESS_STARTED
    ingress = EventIngress(source, ProcessSignal, clock=lambda: 1, capacity=2, ttl_ns=5)
    bridge = IngressBridge(ingress, bus)
    seen = []

    def reenter(event):
        seen.append(event.data["process"])
        bus.unsubscribe(signal, reenter)  # Bound the reproduction to one nested call.
        nested = Event(signal, {"process": "unclaimed.exe"})
        if cross_thread:
            executor.submit(bus.publish, nested).result(timeout=5)
        else:
            bus.publish(nested)

    executor = ThreadPoolExecutor(max_workers=1)
    bus.subscribe(signal, reenter)
    bus.subscribe_all(lambda event: seen.append(event.data["process"]))
    try:
        key = ingress.prepare(source, signal, "ProcessWatcher", {"process": "first.exe"})
        with pytest.raises(Denied, match="busy"):
            bridge.forward(source, key)
        receipt = bridge.receipt(source, key)
        assert receipt.publication is Publication.UNKNOWN
        assert bridge.forward(source, key) == receipt.receive_id
        assert seen == ["first.exe"]
        fresh = ingress.prepare(source, signal, "ProcessWatcher", {"process": "next.exe"})
        bridge.forward(source, fresh)
        assert seen == ["first.exe", "next.exe"]
        assert bridge.receipt(source, fresh).publication is Publication.PUBLISHED
    finally:
        executor.shutdown()
        assert bridge.stop()


def test_preview_bus_busy_rejects_independent_publish_without_queueing():
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event as Barrier

    from gideon.core.chain_retention import Denied
    from gideon.core.preview_bus import PreviewEventBus

    bus, other = PreviewEventBus(), PreviewEventBus()
    entered, release = Barrier(), Barrier()
    seen = []
    signal = ProcessSignal.PROCESS_STARTED

    def listener(event):
        name = event.data["process"]
        seen.append(name)
        if name == "held.exe":
            entered.set()
            assert release.wait(10)

    bus.subscribe_all(listener)
    other.subscribe_all(listener)
    with ThreadPoolExecutor(max_workers=2) as workers:
        active = workers.submit(bus.publish, Event(signal, {"process": "held.exe"}))
        try:
            assert entered.wait(5)
            workers.submit(other.publish, Event(signal, {"process": "other.exe"})).result(5)
            pending = workers.submit(bus.publish, Event(signal, {"process": "busy.exe"}))
            with pytest.raises(Denied, match="busy"):
                pending.result(5)
            assert not active.done()
        finally:
            release.set()
            active.result(5)
    bus.publish(Event(signal, {"process": "fresh.exe"}))
    assert seen == ["held.exe", "other.exe", "fresh.exe"]
