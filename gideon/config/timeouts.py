"""Validated timeout policy for a single assistant instance."""

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class Timeouts:
    request_seconds: float | None = None
    transport_seconds: float = 60.0

    def __post_init__(self):
        for name, value, maximum in (
            ("request_seconds", self.request_seconds, 3600),
            ("transport_seconds", self.transport_seconds, 60),
        ):
            if name == "request_seconds" and value is None:
                continue
            if type(value) not in (int, float) or not 0 < value <= maximum:
                raise ValueError(f"timeouts.{name} must be positive and at most {maximum}.")

    @classmethod
    def from_config(cls, config) -> "Timeouts":
        section = config.get("timeouts", {})
        if not isinstance(section, dict) or set(section) - {"request_seconds", "transport_seconds"}:
            raise ValueError("Invalid timeouts section.")
        return cls(**section)


DEFAULT_TIMEOUTS = Timeouts()
