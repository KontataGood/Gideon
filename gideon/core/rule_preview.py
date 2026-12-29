"""Preview one inert process rule and exchange its metadata. No registration, persistence or dispatch."""

import json
import re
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


def _decode(raw: bytes, limit: int = 4096):
    if type(raw) is not bytes or len(raw) > limit:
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
    return _dump(_preview_frame(preview))


def _preview_frame(preview):
    _validate_preview(preview)
    return {"version": 1, "kind": "PROCESS_STARTED", "name": preview.name,
             "process": preview.process, "enabled": preview.enabled}


def _dump(frame):
    return json.dumps(frame, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def decode_preview(raw: bytes) -> ProcessStartedPreview:
    """Accept only the closed v1 schema. Never infer a legacy format."""
    return _parse_frame(_decode(raw))


def _parse_frame(frame):
    if (type(frame) is not dict
            or set(frame) != {"version", "kind", "name", "process", "enabled"}
            or type(frame["version"]) is not int or frame["version"] != 1
            or frame["kind"] != "PROCESS_STARTED"):
        raise ValueError("Unsupported preview")
    preview = ProcessStartedPreview(frame["name"], frame["process"], frame["enabled"])
    _validate_preview(preview)
    return preview


_MAX_ENTRIES = 16
_MAX_SET_BYTES = 8192


@dataclass(frozen=True, slots=True)
class PreviewEntry:
    id: str
    preview: ProcessStartedPreview


def _check_set(entries):
    if type(entries) is not tuple or not 1 <= len(entries) <= _MAX_ENTRIES:
        raise ValueError("Invalid preview count")
    seen = set()
    for entry in entries:
        if (type(entry) is not PreviewEntry or type(entry.id) is not str
                or not re.fullmatch("[a-z][a-z0-9_-]{0,31}", entry.id)
                or entry.id in seen):
            raise ValueError("Invalid preview ID")
        seen.add(entry.id)
        _validate_preview(entry.preview)
        for label in (entry.preview.name, entry.preview.process):
            if (not label[0].isalnum() or ".." in label
                    or any(not c.isalnum() and c not in " ._-" for c in label)):
                raise ValueError("Unsupported set label")


def encode_preview_set(entries: tuple[PreviewEntry, ...]) -> bytes:
    """Serialize a complete ordered snapshot or raise without yielding a prefix."""
    _check_set(entries)
    items = [{"id": e.id, "preview": _preview_frame(e.preview)} for e in entries]
    raw = _dump({"version": 1, "rules": items})
    if len(raw) > _MAX_SET_BYTES:
        raise ValueError("Oversized preview set")
    return raw


def decode_preview_set(raw: bytes) -> tuple[PreviewEntry, ...]:
    """Return immutable entries only after the entire document validates."""
    frame = _decode(raw, _MAX_SET_BYTES)
    if (type(frame) is not dict or set(frame) != {"version", "rules"}
            or type(frame["version"]) is not int or frame["version"] != 1
            or type(frame["rules"]) is not list or not 1 <= len(frame["rules"]) <= _MAX_ENTRIES):
        raise ValueError("Invalid preview set")
    entries = []
    for item in frame["rules"]:
        if type(item) is not dict or set(item) != {"id", "preview"}:
            raise ValueError("Invalid preview entry")
        entries.append(PreviewEntry(item["id"], _parse_frame(item["preview"])))
    result = tuple(entries)
    _check_set(result)
    return result
