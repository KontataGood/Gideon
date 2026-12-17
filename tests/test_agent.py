import pytest

from gideon.ai.context import ContextManager
from gideon.ai.tool_call import ToolCall, ToolCallBatch
from gideon.core.agent import Agent
from gideon.core.request_router import RequestRouter, RequestType


class FakeAI:
    """Имитация AI-клиента без обращения к Ollama."""

    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def chat(self, messages, tools=None, think=False):
        self.calls.append({
            "messages": messages,
            "tools": tools,
            "think": think,
        })

        if not self.responses:
            raise RuntimeError("FakeAI: закончились подготовленные ответы.")

        return self.responses.pop(0)


class FakeToolRegistry:
    def get_schemas(self):
        return [
            {
                "type": "function",
                "function": {
                    "name": "calculator",
                    "description": "Вычисляет выражение.",
                    "parameters": {
                        "type": "object",
                        "properties": {},
                    },
                },
            }
        ]


class FakeToolExecutor:
    def __init__(self, results=None):
        self.results = results or {}
        self.executed = []

    def execute(self, tool_name, **arguments):
        self.executed.append((tool_name, arguments))

        if tool_name not in self.results:
            raise ValueError(f"Неизвестный инструмент: {tool_name}")

        result = self.results[tool_name]

        if isinstance(result, Exception):
            raise result

        return result


class FakeRouter:
    def route(self, text):
        # Для этих тестов всегда передаём запрос AI.
        return type("Route", (), {"type": RequestType.AI})()


@pytest.fixture
def context():
    return ContextManager(system_prompt="Ты — Gideon.")


def create_agent(ai, executor, context):
    return Agent(
        ai=ai,
        tool_registry=FakeToolRegistry(),
        tool_executor=executor,
        context=context,
        router=FakeRouter(),
    )


def test_agent_returns_ai_text(context):
    ai = FakeAI(["Привет! Я Gideon."])
    executor = FakeToolExecutor()
    agent = create_agent(ai, executor, context)

    result = agent.process("Привет")

    assert result == "Привет! Я Gideon."
    assert len(ai.calls) == 1
    assert executor.executed == []


def test_agent_executes_one_tool_call(context):
    ai = FakeAI([
        ToolCallBatch(calls=[
            ToolCall(
                tool_name="calculator",
                arguments={"expression": "2 + 2"},
            )
        ]),
        "Результат вычисления: 4.",
    ])
    executor = FakeToolExecutor(results={"calculator": 4})
    agent = create_agent(ai, executor, context)

    result = agent.process("Сколько будет 2 + 2?")

    assert result == "Результат вычисления: 4."
    assert executor.executed == [
        ("calculator", {"expression": "2 + 2"})
    ]
    assert len(ai.calls) == 2


def test_agent_executes_multiple_tool_calls(context):
    ai = FakeAI([
        ToolCallBatch(calls=[
            ToolCall("calculator", {"expression": "2 + 2"}),
            ToolCall("calculator", {"expression": "3 * 3"}),
        ]),
        "Первый результат — 4, второй — 9.",
    ])
    executor = FakeToolExecutor(results={"calculator": 4})
    agent = create_agent(ai, executor, context)

    result = agent.process("Вычисли два выражения.")

    assert result == "Первый результат — 4, второй — 9."
    assert executor.executed == [
        ("calculator", {"expression": "2 + 2"}),
        ("calculator", {"expression": "3 * 3"}),
    ]


def test_agent_passes_tool_schemas_to_ai(context):
    ai = FakeAI(["Готово."])
    agent = create_agent(ai, FakeToolExecutor(), context)

    agent.process("Расскажи что-нибудь.")

    assert ai.calls[0]["tools"] == FakeToolRegistry().get_schemas()
    assert ai.calls[0]["think"] is True


def test_agent_rejects_empty_tool_batch(context):
    ai = FakeAI([
        ToolCallBatch(calls=[]),
    ])
    agent = create_agent(ai, FakeToolExecutor(), context)

    with pytest.raises(ValueError, match="empty tool call batch"):
        agent.process("Выполни инструмент.")

def test_agent_propagates_unknown_tool_error(context):
    ai = FakeAI([
        ToolCallBatch(calls=[
            ToolCall(
                tool_name="unknown_tool",
                arguments={},
            )
        ]),
    ])
    executor = FakeToolExecutor()
    agent = create_agent(ai, executor, context)

    with pytest.raises(ValueError, match="Неизвестный инструмент"):
        agent.process("Вызови неизвестный инструмент.")


def test_agent_propagates_tool_execution_error(context):
    ai = FakeAI([
        ToolCallBatch(calls=[
            ToolCall(
                tool_name="calculator",
                arguments={"expression": "1 / 0"},
            )
        ]),
    ])
    executor = FakeToolExecutor(
        results={
            "calculator": ZeroDivisionError("Деление на ноль"),
        }
    )
    agent = create_agent(ai, executor, context)

    with pytest.raises(ZeroDivisionError, match="Деление на ноль"):
        agent.process("Раздели 1 на 0.")


def test_agent_stops_after_max_tool_rounds(context):
    repeated_tool_call = ToolCallBatch(calls=[
        ToolCall(
            tool_name="calculator",
            arguments={"expression": "2 + 2"},
        )
    ])

    ai = FakeAI([repeated_tool_call] * 5)
    executor = FakeToolExecutor(results={"calculator": 4})
    agent = create_agent(ai, executor, context)

    with pytest.raises(
        RuntimeError,
        match="Maximum number of tool-call rounds exceeded",
    ):
        agent.process("Вычисли 2 + 2.")

    assert len(ai.calls) == 5

def test_agent_rejects_invalid_tool_call_entry(context):
    ai = FakeAI([ToolCallBatch(calls=[object()])])
    agent = create_agent(ai, FakeToolExecutor(), context)

    with pytest.raises(TypeError, match="invalid tool call entry"):
        agent.process("Вызови инструмент.")


def test_agent_rejects_non_object_tool_arguments(context):
    invalid_call = ToolCall(tool_name="calculator", arguments=None)
    ai = FakeAI([ToolCallBatch(calls=[invalid_call])])
    agent = create_agent(ai, FakeToolExecutor(), context)

    with pytest.raises(TypeError, match="arguments must be an object"):
        agent.process("Вызови инструмент.")
