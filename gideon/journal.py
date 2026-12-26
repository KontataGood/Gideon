"""A per-executor, in-memory record of authorization decisions only."""

import json
from collections import deque
from datetime import datetime, timezone
from enum import Enum
from threading import Lock


class Action(Enum):
    APPLICATION = "open_application"
    URL = "open_url"
    CHECK = "process.check"
    STOP = "process.stop"
    OTHER = "other"


class Reason(Enum):
    CONFIRMED = "confirmed"
    NO_CONFIRMATION = "no_confirmation"
    DENIED = "denied"
    UNSUPPORTED = "unsupported"
    STALE = "stale"
    ERROR = "decision_error"


class DecisionJournal:
    def __init__(self, capacity: int = 128):
        if type(capacity) is not int or not 1 <= capacity <= 1024:
            raise ValueError("Expected capacity from 1 to 1024.")
        self._rows = deque(maxlen=capacity)
        self._lock = Lock()

    def record(self, action: Action, reason: Reason) -> bool:
        if type(action) is not Action or type(reason) is not Reason:
            raise TypeError("Only known action and reason codes are accepted.")
        with self._lock:
            self._rows.append({
                "time": datetime.now(timezone.utc).isoformat(),
                "action": action.value,
                "reason": reason.value,
                "decision": "allow" if reason is Reason.CONFIRMED else "deny",
            })
        return True

    def export(self) -> str:
        with self._lock:
            return json.dumps(list(self._rows))

    def clear(self) -> None:
        with self._lock:
            self._rows.clear()
