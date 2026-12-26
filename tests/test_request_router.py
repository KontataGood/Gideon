import pytest

from gideon.core.request_router import RequestRouter, RequestType, RouteResult


@pytest.mark.parametrize("text, tool, arguments", [
    ("  СКОЛЬКО БУДЕТ 2 + 3 ", "calculator", {"expression": "2 + 3"}),
    ("посчитай 1.5", "calculator", {"expression": "1.5"}),
    ("вычисли (8%3)", "calculator", {"expression": "(8%3)"}),
    ("Calculate 2**3", "calculator", {"expression": "2**3"}),
    ("Открой https://example.invalid/Ab", "open_url", {"url": "https://example.invalid/Ab"}),
    ("OPEN  http://example.invalid", "open_url", {"url": "http://example.invalid"}),
    ("открой приложение  Ab ", "open_application", {"application": "Ab"}),
    ("запусти приложение Б", "open_application", {"application": "Б"}),
    ("Open application My App", "open_application", {"application": "My App"}),
])
def test_direct_route(text, tool, arguments):
    assert RequestRouter().route(text) == RouteResult(RequestType.TOOL, tool, arguments)


@pytest.mark.parametrize("text", [
    "", "привет", "вычисли ()", "calculate abc", "open application ",
    "open file:///example", "open HTTPS://example.invalid", "сколько будет 2+2?",
])
def test_ai_fallback(text):
    assert RequestRouter().route(text) == RouteResult(RequestType.AI)
