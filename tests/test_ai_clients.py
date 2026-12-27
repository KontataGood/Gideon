from types import SimpleNamespace

import pytest

from gideon.ai.mock_client import MockAIClient
from gideon.ai.openai_client import OpenAIClient
from gideon.ai.tool_call import ToolCall, ToolCallBatch


def test_mock_client_returns_text_for_regular_message():
    client = MockAIClient()

    result = client.chat([{"role": "user", "content": "Привет"}], think=True)

    assert result == "Mock AI received: Привет"


def test_mock_client_returns_tool_call_batch():
    client = MockAIClient()

    result = client.chat([{"role": "user", "content": "test_tool"}])

    assert result == ToolCallBatch(calls=[
        ToolCall("test", {"message": "Hello from Mock AI"})
    ])


def test_mock_client_handles_empty_messages():
    assert MockAIClient().chat([]) == "No messages received."


def test_openai_client_returns_all_function_calls():
    client = OpenAIClient.__new__(OpenAIClient)
    client._model = "test-model"
    client._client = SimpleNamespace(
        responses=SimpleNamespace(
            create=lambda **kwargs: SimpleNamespace(
                output=[
                    SimpleNamespace(type="function_call", name="first", arguments='{"x": 1}'),
                    SimpleNamespace(type="message"),
                    SimpleNamespace(type="function_call", name="second", arguments='{"y": 2}'),
                ],
                output_text="",
            )
        )
    )

    result = client.chat([{"role": "user", "content": "go"}], think=True)

    assert result == ToolCallBatch(calls=[
        ToolCall("first", {"x": 1}),
        ToolCall("second", {"y": 2}),
    ])


def test_openai_client_returns_text_when_no_tool_calls():
    client = OpenAIClient.__new__(OpenAIClient)
    client._model = "test-model"
    client._client = SimpleNamespace(
        responses=SimpleNamespace(
            create=lambda **kwargs: SimpleNamespace(output=[], output_text="Ответ")
        )
    )

    assert client.chat([{"role": "user", "content": "go"}]) == "Ответ"


@pytest.mark.parametrize("arguments", ['[]', '"text"', 'null'])
def test_openai_client_rejects_non_object_tool_arguments(arguments):
    with pytest.raises(ValueError, match="expected an object"):
        OpenAIClient._parse_arguments(arguments)


def test_openai_rejects_incomplete_or_mismatched_history():
    calls = {"role": "assistant", "tool_calls": [
        {"id": "one", "function": {"name": "calculator", "arguments": {}}},
    ]}
    wrong = {"role": "tool", "tool_name": "other", "content": "fake"}
    for messages in ([calls], [wrong], [calls, wrong], [calls, {"role": "user"}]):
        with pytest.raises(ValueError):
            OpenAIClient._inputs(messages)


def test_openai_queued_option_requires_boolean():
    with pytest.raises(ValueError, match="boolean"):
        OpenAIClient("synthetic", "fake", queued="false")
