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

def test_context_keeps_system_prompt_when_history_is_limited():
    context = ContextManager("Ты — Gideon.", max_messages=2)

    context.add_user_message("Первый вопрос")
    context.add_assistant_message("Первый ответ")
    context.add_user_message("Второй вопрос")
    context.add_assistant_message("Второй ответ")

    assert context.get_messages() == [
        {"role": "system", "content": "Ты — Gideon."},
        {"role": "user", "content": "Второй вопрос"},
        {"role": "assistant", "content": "Второй ответ"},
    ]


def test_context_does_not_split_tool_turn_when_trimming():
    context = ContextManager("Ты — Gideon.", max_messages=3)

    context.add_user_message("Первый вопрос")
    context.add_assistant_message("Первый ответ")
    context.add_user_message("Второй вопрос")
    context.add_tool_calls([ToolCall("calculator", {"expression": "2+2"})])
    context.add_tool_result("calculator", 4)
    context.add_assistant_message("Ответ: 4")

    messages = context.get_messages()
    assert messages[0] == {"role": "system", "content": "Ты — Gideon."}
    assert messages[1]["role"] == "user"
    assert messages[1]["content"] == "Второй вопрос"
    assert messages[2]["role"] == "assistant"
    assert messages[2]["tool_calls"]
    assert messages[3]["role"] == "tool"
    assert messages[4]["content"] == "Ответ: 4"


def test_context_rejects_invalid_message_limit():
    import pytest

    with pytest.raises(ValueError, match="max_messages"):
        ContextManager("Ты — Gideon.", max_messages=1)
