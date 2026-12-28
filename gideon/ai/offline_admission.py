"""Host-side check for one fixed synthetic profile. No grant or transport API."""

from dataclasses import dataclass, field

from gideon.ai._offline_ollama import MOCK_BODY, MOCK_ENDPOINT
from gideon.permissions import Permit


@dataclass(frozen=True, slots=True, repr=False)
class ProbeAdmission:
    """The trusted host supplies an already call- and session-bound Permit."""

    permit: Permit | None = field(repr=False)
    recipient: str
    model: str
    digest: str
    body: bytes

    def consume(self) -> bool:
        if (type(self.permit) is not Permit
                or type(self.recipient) is not str or self.recipient != MOCK_ENDPOINT
                or type(self.model) is not str or self.model != "fixture"
                or type(self.digest) is not str or self.digest != "a" * 64
                or type(self.body) is not bytes or self.body != MOCK_BODY):
            return False
        # The issuer rechecks expiry and revocation atomically at consumption.
        return self.permit.valid() is True and self.permit.consume() is True
