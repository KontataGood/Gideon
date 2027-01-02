"""Single synthetic action model. No production permission mappings or effects."""

from dataclasses import dataclass
from threading import Lock

from gideon.ai.tool_call import ToolCall, ToolCallBatch
from gideon.core.request_control import current_request_id
from gideon.core.rule_preview import _decode
from gideon.permissions import Permit
from gideon.tools.base import Tool
from gideon.tools.executor import ToolExecutor, ToolPermissionDenied
from gideon.tools.registry import ToolRegistry
from tests._grant_model import PLANS, frame


def expected_operation(command: str) -> int | None:
    """Host policy after AI routing. Never extract a partial match or inline consent."""
    if type(command) is str:
        return {"demo note": 1, "demo star": 2}.get(command)
    return None


class Marker(Tool):
    name = "fixture_marker"
    description = "Mark this test in memory once"
    parameters = {"type": "object", "properties": {"step": {"type": "string"}},
                  "required": ["step"], "additionalProperties": False}

    def __init__(self):
        self.effects = []

    def execute(self, *, step):
        if step not in ("mark", "flag") or self.effects:
            raise AssertionError("Unexpected marker invocation")
        self.effects.append(step)
        return "marked"


class MarkerRegistry(ToolRegistry):
    def register(self, tool):
        if type(tool) is Marker:
            super().register(tool)


@dataclass(frozen=True)
class Plan:
    request: str
    binding: bytes
    operation: int
    canonical: bytes
    expires: float
    tool: str
    step: str

    @classmethod
    def parse(cls, raw, request, binding, operation, expires):
        # Only the host supplies identity. No optional fields or coercion.
        try:
            doc = _decode(raw, limit=256)
        except ValueError:
            doc = None
        if (type(doc) is dict and set(doc) == {"version", "steps"}
                and type(doc["version"]) is int and doc["version"] == 1
                and type(doc["steps"]) is list and len(doc["steps"]) == 1):
            item = doc["steps"][0]
            if type(operation) is int and raw == PLANS.get(operation):
                return cls(request, binding, operation, raw, expires,
                           item["tool"], item["arguments"]["step"])
        raise ToolPermissionDenied("Invalid fixture plan")

    def batch(self):
        return ToolCallBatch([ToolCall(self.tool, {"step": self.step})])


class PlanExecutor(ToolExecutor):
    """One host proposal per fixture, on top of normal AI batch confirmation."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.plan = None
        self._lock = Lock()
        self._issued = self._spent = self._revoked = False

    def propose(self, host, clock):
        uid = current_request_id()
        if (self.plan is not None or host.outcome() != "CONFIRMED"
                or type(host.identity) is not bytes or len(host.identity) != 24
                or host.identity[:16] != bytes.fromhex(uid)
                or type(host.operation) is not int or host.operation not in PLANS
                or host.record(b"=") != frame(b"=", request=host.identity[:16],
                                              call=host.identity[16:], operation=host.operation)):
            raise ToolPermissionDenied("Missing confirmed result")
        self._clock = clock
        self._issued_at = clock()
        self._host = host
        self._proposal = self.plan = Plan.parse(
            host.confirmed_plan, uid, host.identity, host.operation, self._issued_at + 5
        )
        return self.plan.batch()

    def _matches(self, plan, now):
        return (self.plan is plan is self._proposal
                and current_request_id() == plan.request
                and self._host.identity == plan.binding
                and type(self._host.operation) is int and self._host.operation == plan.operation
                and self._host.confirmed_plan == plan.canonical
                and self._issued_at <= now < plan.expires)

    def revoke(self):
        with self._lock:
            self._revoked = True

    def _authorize(self, source, tool, name, snapshot):
        plan = self.plan
        now = self._clock() if plan is not None else None
        with self._lock:
            if (self._issued or self._revoked or plan is None or type(tool) is not Marker
                    or source != "ai" or not self._matches(plan, now)
                    or name != plan.tool or snapshot != {"step": plan.step}):
                raise ToolPermissionDenied("Unreviewed step")
            self._issued = True
        # The existing executor requires a literal True from the host callback.
        super()._authorize(source, tool, name, snapshot)

        def check(consume=False):
            now = self._clock()
            with self._lock:
                if self._revoked or self._spent or not self._matches(plan, now):
                    return False
                self._spent = consume
                return True

        return Permit(check, lambda: check(True))
