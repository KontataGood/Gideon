import logging

from gideon.ai.context import ContextManager
from gideon.ai.tool_call import ToolCall, ToolCallBatch
from gideon.core.request_router import RequestRouter, RequestType


logger = logging.getLogger(__name__)


class Agent:
    def __init__(
        self,
        ai,
        tool_registry,
        tool_executor,
        context: ContextManager,
        router: RequestRouter,
    ):
        self._ai = ai
        self._tool_registry = tool_registry
        self._tool_executor = tool_executor
        self._context = context
        self._router = router

    def process(self, text: str) -> str:
        self._context.add_user_message(text)

        route = self._router.route(text)

        if route.type == RequestType.TOOL:
            return self._execute_routed_tool(route)

        return self._process_ai_request()

    def _execute_routed_tool(self, route) -> str:
        if route.tool_name is None:
            raise RuntimeError(
                "Router returned TOOL without tool name."
            )

        arguments = route.arguments or {}

        result = self._tool_executor.execute(
            route.tool_name,
            **arguments,
        )

        self._context.add_assistant_message(str(result))
        return str(result)

    def _process_ai_request(self) -> str:
        max_tool_rounds = 5

        for _ in range(max_tool_rounds):
            response = self._ai.chat(
                messages=self._context.get_messages(),
                tools=self._tool_registry.get_schemas(),
                think=True,
            )

            if isinstance(response, str):
                self._context.add_assistant_message(response)
                return response

            if not isinstance(response, ToolCallBatch):
                raise TypeError(
                    f"Unsupported AI response type: {type(response).__name__}"
                )
            if not response.calls:
                raise ValueError("AI returned an empty tool call batch.")

            for call in response.calls:
                if not isinstance(call, ToolCall):
                    raise TypeError("AI returned an invalid tool call entry.")
                if not isinstance(call.tool_name, str) or not call.tool_name.strip():
                    raise ValueError("AI returned a tool call with an invalid name.")
                if not isinstance(call.arguments, dict):
                    raise TypeError("AI tool call arguments must be an object.")

            logger.debug("AI requested %d tool call(s).", len(response.calls))
            self._context.add_tool_calls(response.calls)

            for call in response.calls:
                result = self._tool_executor.execute(
                    call.tool_name,
                    **call.arguments,
                )

                self._context.add_tool_result(
                    call.tool_name,
                    result,
                )

        raise RuntimeError(
            "Maximum number of tool-call rounds exceeded."
        )