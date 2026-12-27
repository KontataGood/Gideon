"""Best-effort JSON diagnostics, separate from mandatory authorization records."""

import json
import logging
from enum import Enum
from uuid import uuid4

from gideon.core.outcome import Outcome


_logger = logging.getLogger("gideon.diagnostics")
_REASONS = frozenset({
    "ok", "cancelled", "deadline", "provider_timeout", "provider_failure", "child_exit_unconfirmed",
    "denied", "limit", "tool_error", "request_error", "busy",
})


class Failure(Enum):
    START = "start_error"
    RUN = "run_error"
    STOP = "stop_error"
    ROLLBACK = "rollback_error"


def _write(level: int, row: dict) -> None:
    try:
        if row["event"] == "request_finished" and not row.get("request_id"):
            row["request_id"] = uuid4().hex
        _logger.log(level, json.dumps(row, separators=(",", ":")))
    except Exception:
        # A broken optional sink must never trigger replay or prevent cleanup.
        pass


def lifecycle_failure(reason: Failure) -> None:
    if type(reason) is Failure:
        _write(logging.ERROR, {"event": "lifecycle", "reason": reason.value})


def request_finished(outcome: Outcome, request_id: str | None = None) -> None:
    if type(request_id) is not str or len(request_id) != 32 or any(
        c not in "0123456789abcdef" for c in request_id
    ):
        request_id = None
    if (
        type(outcome) is not Outcome
        or type(outcome.reason) is not str or outcome.reason not in _REASONS
        or type(outcome.status) is not str
        or outcome.status not in {"success", "failed", "partial", "uncertain"}
        or type(outcome.completed) is not int or type(outcome.uncertain) is not int
    ):
        return
    _write(logging.INFO if outcome.status == "success" else logging.WARNING, {
        "event": "request_finished",
        "request_id": request_id,
        "status": outcome.status,
        "reason": outcome.reason,
        "completed": outcome.completed,
        "uncertain": outcome.uncertain,
    })
