import json
from dataclasses import FrozenInstanceError

import pytest

from gideon.core.rule_preview import (
    ProcessStartedPreview, decode_preview, encode_preview, parse_process_started,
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
