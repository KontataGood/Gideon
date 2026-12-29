"""Preview one inert process rule and exchange its metadata. No registration, persistence or dispatch."""

import json
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class ProcessStartedPreview:
    name: str
    process: str
    enabled: bool


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError
        result[key] = value
    return result


def _label(value):
    return (type(value) is str and value.isprintable() and value.strip() == value
            and 0 < len(value.encode("utf-8")) <= 255)


def _decode(raw: bytes):
    if type(raw) is not bytes or len(raw) > 4096:
        raise ValueError("Invalid rule frame")
    try:
        return json.loads(raw.decode("utf-8"), object_pairs_hook=_unique)
    except (ValueError, RecursionError):
        pass
    raise ValueError("Invalid rule frame")


def parse_process_started(raw: bytes) -> ProcessStartedPreview:
    """Accept one UTF-8 object with a single literal equality and no actions."""
    rule = _decode(raw)
    required = {"name", "event", "conditions", "actions"}
    if (type(rule) is not dict or set(rule) not in (required, required | {"enabled"})
            or not _label(rule["name"]) or rule["event"] != "PROCESS_STARTED"
            or type(rule.get("enabled", True)) is not bool or rule["actions"] != []
            or type(rule["conditions"]) is not list or len(rule["conditions"]) != 1):
        raise ValueError("Unsupported rule")
    condition = rule["conditions"][0]
    if (type(condition) is not dict or set(condition) != {"field", "operator", "value"}
            or condition["field"] != "process" or condition["operator"] != "equals"
            or not _label(condition["value"])):
        raise ValueError("Unsupported condition")
    return ProcessStartedPreview(rule["name"], condition["value"], rule.get("enabled", True))


def _validate_preview(preview: ProcessStartedPreview) -> None:
    if (type(preview) is not ProcessStartedPreview or type(preview.enabled) is not bool
            or not _label(preview.name) or not _label(preview.process)):
        raise ValueError("Invalid preview fields")


def encode_preview(preview: ProcessStartedPreview) -> bytes:
    """Emit deterministic Gideon v1 bytes, never an executable rule."""
    _validate_preview(preview)
    frame = {"version": 1, "kind": "PROCESS_STARTED", "name": preview.name,
             "process": preview.process, "enabled": preview.enabled}
    return json.dumps(frame, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def decode_preview(raw: bytes) -> ProcessStartedPreview:
    """Accept only the closed v1 schema. Never infer a legacy format."""
    frame = _decode(raw)
    if (type(frame) is not dict
            or set(frame) != {"version", "kind", "name", "process", "enabled"}
            or type(frame["version"]) is not int or frame["version"] != 1
            or frame["kind"] != "PROCESS_STARTED"):
        raise ValueError("Unsupported preview")
    preview = ProcessStartedPreview(frame["name"], frame["process"], frame["enabled"])
    _validate_preview(preview)
    return preview
