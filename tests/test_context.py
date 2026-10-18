from gideon.ai.context import ContextManager
from gideon.ai.tool_call import ToolCall


def test_context_starts_with_system_prompt():
    context = ContextManager("Ты — Gideon.")

    assert context.get_messages() == [
        {
            "role": "system",
            "content": "Ты — Gideon.",
        }
    ]


def test_context_adds_user_and_assistant_messages():
    context = ContextManager("Ты — Gideon.")

    context.add_user_message("Привет")
    context.add_assistant_message("Привет! Чем помочь?")

    messages = context.get_messages()

    assert messages[1] == {
        "role": "user",
        "content": "Привет",
    }
    assert messages[2] == {
        "role": "assistant",
        "content": "Привет! Чем помочь?",
    }


def test_context_adds_tool_calls():
    context = ContextManager("Ты — Gideon.")
    calls = [
        ToolCall(
            tool_name="calculator",
            arguments={"expression": "2 + 2"},
        )
    ]

    context.add_tool_calls(calls)

    assert context.get_messages()[-1] == {
        "role": "assistant",
        "content": "",
        "tool_calls": [
            {
                "function": {
                    "name": "calculator",
                    "arguments": {"expression": "2 + 2"},
                }
            }
        ],
    }


def test_context_adds_tool_result():
    context = ContextManager("Ты — Gideon.")

    context.add_tool_result("calculator", 4)

    assert context.get_messages()[-1] == {
        "role": "tool",
        "tool_name": "calculator",
        "content": "4",
    }


def test_context_clear_restores_system_prompt():
    context = ContextManager("Ты — Gideon.")

    context.add_user_message("Привет")
    context.add_assistant_message("Здравствуйте!")

    context.clear()

    assert context.get_messages() == [
        {
            "role": "system",
            "content": "Ты — Gideon.",
        }
    ]