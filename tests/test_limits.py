import ast
from unittest.mock import Mock

import pytest

import main
from gideon.ai.tool_call import ToolCall, ToolCallBatch
from gideon.core import assistant
from gideon.tools.builtin.calculator import CalculatorTool
from tests.test_assistant import FakeConfig, FakePlatform


@pytest.fixture
def system(monkeypatch):
    ai, confirm, platform = Mock(), Mock(return_value=True), Mock(spec=FakePlatform)
    monkeypatch.setattr(assistant.PlatformFactory, "create", lambda: platform)
    monkeypatch.setattr(assistant, "load_system_prompt", lambda: "test")
    app = assistant.Gideon(ai=ai, config=FakeConfig(), confirm_tool=confirm)
    events = []
    app.event_bus.subscribe_all(events.append)
    return app, ai, confirm, platform, events


@pytest.mark.parametrize("expression", [
    "1" + " " * 256, "+".join(["1"] * 23), "2**1025", "2**-1025",
    "2**(2**11)", "1e999", "1e300*1e300", "(-1)**0.5", "(2**1024)**4",
])
def test_reject_excessive_or_non_real_calculations(expression):
    with pytest.raises(ValueError, match="limit"):
        CalculatorTool().execute(expression=expression)


def test_exact_boundaries():
    calc = CalculatorTool()
    assert calc.execute(expression="1" + " " * 255) == 1
    assert calc.execute(expression="2**1024") == 1 << 1024
    assert calc.execute(expression="2**-2") == 0.25
    assert calc.execute(expression="+".join(["1"] * 22)) == 22


def test_power_guard_precedes_operation(monkeypatch):
    power = Mock(return_value=0)
    monkeypatch.setitem(CalculatorTool._operators, ast.Pow, power)
    with pytest.raises(ValueError, match="limit"):
        CalculatorTool().execute(expression="2**1025")
    power.assert_not_called()


@pytest.mark.parametrize("case", ["count", "text", "depth", "calculator"])
def test_reject_before_consent_or_events(system, case):
    app, ai, confirm, platform, events = system
    first = ToolCall("open_application", {"application": "Fake"})
    calls = {
        "count": [first] * 17,
        "text": [first, ToolCall("open_application", {"application": "x" * 16384})],
        "depth": [first, ToolCall("calculator", {"expression": [[[[[[[[[1]]]]]]]]]})],
        "calculator": [first, ToolCall("calculator", {"expression": "2**1025"})],
    }[case]
    ai.chat.side_effect = [ToolCallBatch(calls), "done"]
    with pytest.raises(ValueError, match="limit"):
        app.agent.process("test")
    confirm.assert_not_called()
    assert not platform.mock_calls and not events


def test_executor_count_boundary(system):
    app, _, _, _, events = system
    call = ("calculator", {"expression": "2+2"})
    assert app.tool_executor.execute_ai_batch([call] * 16) == [4] * 16
    events.clear()
    with pytest.raises(ValueError, match="limit"):
        app.tool_executor.execute_ai_batch([call] * 17)
    assert not events


def test_cli_recovers_after_limit(system, monkeypatch, capsys):
    app, ai, confirm, platform, _ = system
    monkeypatch.setattr(main, "Gideon", lambda: app)
    monkeypatch.setattr(main, "load_dotenv", lambda: None)
    lines = iter(["calculate 2**1025", "calculate 3+4", "exit"])
    monkeypatch.setattr("builtins.input", lambda prompt: next(lines))
    assert main.main() == 0
    output = capsys.readouterr().out
    assert "лимит" in output and "Gideon: 7" in output
    ai.chat.assert_not_called()
    confirm.assert_not_called()
    assert not platform.mock_calls


def test_text_budget_is_shared_between_calls(system):
    app, _, confirm, platform, events = system
    # 2 * (16 name + 11 key + 8165 argument) = 16384 characters.
    call = ("open_application", {"application": "x" * 8165})
    extra = ("open_application", {"application": "x" * 8166})
    with pytest.raises(ValueError, match="limit"):
        app.tool_executor.execute_ai_batch([call, extra])
    assert not platform.mock_calls and not events
    confirm.assert_not_called()
    app.tool_executor.execute_ai_batch([call, call])
    assert platform.open_application.call_count == 2


def test_ast_guard_precedes_evaluation(monkeypatch):
    evaluate = Mock(return_value=0)
    monkeypatch.setattr(CalculatorTool, "_evaluate", evaluate)
    with pytest.raises(ValueError, match="limit"):
        CalculatorTool().execute(expression="+".join(["1"] * 23))
    evaluate.assert_not_called()


def test_payload_guard_precedes_agent_copy(system, monkeypatch):
    app, ai, _, _, _ = system
    copy = Mock(side_effect=AssertionError("oversized request copied"))
    monkeypatch.setattr("gideon.core.agent.deepcopy", copy)
    ai.chat.return_value = ToolCallBatch([ToolCall("calculator", {"expression": ["1"] * 513})])
    with pytest.raises(ValueError, match="limit"):
        app.agent.process("test")
    copy.assert_not_called()
