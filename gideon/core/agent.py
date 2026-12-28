import logging
from copy import deepcopy
from threading import Lock

from gideon.config.timeouts import DEFAULT_TIMEOUTS, Timeouts
from gideon.ai.isolation import ChildExitUnconfirmed
from gideon.ai.context import ContextManager
from gideon.ai.async_transport import OfflineProbe
from gideon.ai.tool_call import ToolCall, ToolCallBatch
from gideon.ai.transport import ProviderError, ProviderTimeout
from gideon.core.diagnostics import request_finished
from gideon.core.outcome import Outcome, track_request
from gideon.core.request_control import (
    RequestCancelled, RequestControl, RequestTimedOut, checkpoint, request_scope,
)
from gideon.core.request_router import RequestRouter, RequestType
from gideon.tools.executor import EffectBusy, ToolPermissionDenied
from gideon.tools.limits import MAX_CALLS, ToolLimitError, check_batch


logger = logging.getLogger(__name__)


class ConversationBusy(RuntimeError):
    """Another call currently owns this history."""


class Agent:
    def __init__(
        self,
        ai,
        tool_registry,
        tool_executor,
        context: ContextManager,
        router: RequestRouter,
        *,
        timeouts: Timeouts = DEFAULT_TIMEOUTS,
    ):
        self._ai = ai
        self._tool_registry = tool_registry
        self._tool_executor = tool_executor
        self._context = context
        self._router = router
        self._timeouts = timeouts

        self._lock = Lock()
        self._active: RequestControl | None = None
        self._paused = False

    @property
    def conversation_key(self) -> int:
        return id(self._context)

    @property
    def request_timeout(self) -> float | None:
        limit = self._timeouts.request_seconds
        if type(self._ai) is OfflineProbe:
            return min(self._ai.seconds, limit) if limit is not None else self._ai.seconds
        return limit

    def _resume(self) -> None:
        with self._lock:
            self._paused = False

    def _pause_for_stop(self) -> None:
        """Close admission atomically with observing any direct caller."""
        with self._lock:
            self._paused = True
            active = self._active
        if active is not None:
            active.cancel()

    def _idle(self) -> bool:
        with self._lock:
            return self._active is None

    def cancel_current(self) -> None:
        with self._lock:
            if self._active is not None:
                self._active.cancel()

    def process(self, text: str, *, control: RequestControl | None = None) -> str:
        control = control if control is not None else RequestControl()
        with self._lock:
            if self._paused:
                raise RequestCancelled()
            if self._active is not None:
                raise ConversationBusy("A request is already using this conversation.")
            self._active = control
        try:
            with request_scope(control, self._timeouts):
                reply = self._process(text)
                checkpoint()
                return reply
        finally:
            with self._lock:
                self._active = None

    def process_result(
        self, text: str, *, control: RequestControl | None = None,
    ) -> tuple[str | None, Outcome]:
        """Return display text separately from the metadata-only outcome."""
        with track_request() as progress:
            reply = None
            try:
                reply = self.process(text, control=control)
            except RequestCancelled:
                reason = "cancelled"
            except RequestTimedOut:
                reason = "deadline"
            except ProviderTimeout:
                reason = "provider_timeout"
            except ChildExitUnconfirmed:
                reason = "child_exit_unconfirmed"
            except ProviderError:
                reason = "provider_failure"
            except (ConversationBusy, EffectBusy):
                reason = "busy"
            except ToolPermissionDenied:
                reason = "denied"
            except ToolLimitError:
                reason = "limit"
            except Exception:
                reason = "tool_error" if progress.failed_tool else "request_error"
            else:
                reason = "ok"
            outcome = progress.finish(reason)
            request_finished(outcome, control.request_id if control is not None else None)
            return reply, outcome

    def _process(self, text: str) -> str:
        self._context.add_user_message(text)

        route = self._router.route(text)
        checkpoint()

        if route.type == RequestType.TOOL:
            return self._execute_routed_tool(route)

        return self._process_ai_request()

    def _execute_routed_tool(self, route) -> str:
        if route.tool_name is None:
            raise RuntimeError(
                "Router returned TOOL without tool name."
            )

        if not hasattr(self._tool_executor, "execute_ai_batch"):
            self._check_legacy_tool(route.tool_name)
        arguments = route.arguments or {}

        result = self._tool_executor.execute(
            route.tool_name,
            **arguments,
        )

        self._context.add_assistant_message(str(result))
        return str(result)

    @staticmethod
    def _check_legacy_tool(name: str) -> None:
        if name in {"open_url", "open_application", "process"}:
            raise ToolPermissionDenied("Legacy executor cannot confirm this tool.")
        if name != "calculator":
            raise ValueError(f"Неизвестный инструмент для старого исполнителя: {name}")

    def _process_ai_request(self) -> str:
        max_tool_rounds = 5

        for _ in range(max_tool_rounds):
            checkpoint()
            response = self._ai.chat(
                messages=self._context.get_messages(),
                tools=self._tool_registry.get_schemas(),
                think=True,
            )

            checkpoint()
            if isinstance(response, str):
                self._context.add_assistant_message(response)
                return response

            if not isinstance(response, ToolCallBatch):
                raise TypeError(
                    f"Unsupported AI response type: {type(response).__name__}"
                )
            if not response.calls:
                raise ValueError("AI returned an empty tool call batch.")

            if len(response.calls) > MAX_CALLS:
                raise ToolLimitError("Tool call count limit exceeded.")
            for call in response.calls:
                if not isinstance(call, ToolCall):
                    raise TypeError("AI returned an invalid tool call entry.")
                if not isinstance(call.tool_name, str) or not call.tool_name.strip():
                    raise ValueError("AI returned a tool call with an invalid name.")
                if not isinstance(call.arguments, dict):
                    raise TypeError("AI tool call arguments must be an object.")

            logger.debug("AI requested %d tool call(s).", len(response.calls))
            check_batch((call.tool_name, call.arguments) for call in response.calls)
            calls = deepcopy(response.calls)
            execute_batch = getattr(self._tool_executor, "execute_ai_batch", None)
            if execute_batch is None:
                # Legacy integrations have no batch consent channel.
                for call in calls:
                    self._check_legacy_tool(call.tool_name)
                results = []
                for call in calls:
                    checkpoint()
                    results.append(self._tool_executor.execute(call.tool_name, **call.arguments))
            else:
                results = execute_batch([(call.tool_name, call.arguments) for call in calls])

            self._context.add_tool_calls(calls)
            for call, result in zip(calls, results, strict=True):
                self._context.add_tool_result(call.tool_name, result)

        raise RuntimeError(
            "Maximum number of tool-call rounds exceeded."
        )