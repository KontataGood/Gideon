import json
from dataclasses import FrozenInstanceError

import pytest

from gideon.core.rule_preview import ProcessStartedPreview, parse_process_started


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
