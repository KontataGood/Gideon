"""Decode one inert Autom Task rule. No registration, persistence or dispatch."""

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


def parse_process_started(raw: bytes) -> ProcessStartedPreview:
    """Accept one UTF-8 object with a single literal equality and no actions."""
    if type(raw) is not bytes or len(raw) > 4096:
        raise ValueError("Invalid rule frame")
    try:
        rule = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique)
    except (ValueError, RecursionError):
        rule = None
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
