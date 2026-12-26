import pytest
from gideon.core import assistant as assistant_module
from gideon.core.assistant import Gideon


class FakeConfig:
    def get(self, key, default=None):
        values = {
            "ai.provider": "ollama",
            "ai.model": "qwen3:4b",
            "assistant.max_context_messages": 20,
        }
        return values.get(key, default)


class FakePlatform:
    def open_application(self, application):
        pass

    def is_process_running(self, process):
        return False

    def stop_process(self, process):
        pass

    def open_url(self, url):
        pass


class FakeAI:
    def chat(self, messages, tools=None, think=False):
        return "test"


def test_gideon_uses_injected_ai_without_creating_factory_client(monkeypatch):
    injected_ai = FakeAI()
    monkeypatch.setattr(assistant_module.PlatformFactory, "create", FakePlatform)
    monkeypatch.setattr(assistant_module, "load_system_prompt", lambda: "Ты — Gideon.")

    def fail_if_called(**kwargs):
        raise AssertionError("AIFactory must not be used when AI is injected")

    monkeypatch.setattr(assistant_module.AIFactory, "create_client", fail_if_called)

    gideon = Gideon(ai=injected_ai, config=FakeConfig())

    assert gideon.ai is injected_ai
    assert gideon.context.get_messages() == [
        {"role": "system", "content": "Ты — Gideon."}
    ]


def test_gideon_builds_ai_manager_when_ai_is_not_injected(monkeypatch):
    from gideon.ai.manager import AIManager

    client = FakeAI()
    monkeypatch.setattr(assistant_module.PlatformFactory, "create", FakePlatform)
    monkeypatch.setattr(assistant_module, "load_system_prompt", lambda: "Ты — Gideon.")
    monkeypatch.setattr(assistant_module.AIFactory, "create_client", lambda **kwargs: client)

    gideon = Gideon(config=FakeConfig())

    assert isinstance(gideon.ai, AIManager)


def test_gideon_rejects_invalid_context_limit(monkeypatch):
    class InvalidConfig(FakeConfig):
        def get(self, key, default=None):
            if key == "assistant.max_context_messages":
                return True
            return super().get(key, default)

    monkeypatch.setattr(assistant_module.PlatformFactory, "create", FakePlatform)
    with pytest.raises(ValueError, match="max_context_messages"):
        Gideon(ai=FakeAI(), config=InvalidConfig())


def test_gideon_rejects_empty_model_name(monkeypatch):
    class InvalidConfig(FakeConfig):
        def get(self, key, default=None):
            if key == "ai.model":
                return "  "
            return super().get(key, default)

    monkeypatch.setattr(assistant_module.PlatformFactory, "create", FakePlatform)
    with pytest.raises(ValueError, match="ai.model"):
        Gideon(ai=FakeAI(), config=InvalidConfig())


def test_cli_routes_with_fake_platform_and_ai(monkeypatch, capsys):
    import main

    calls = []

    class RecordingPlatform(FakePlatform):
        def open_application(self, application):
            calls.append(("app", application))

        def open_url(self, url):
            calls.append(("url", url))

    class RecordingAI(FakeAI):
        def chat(self, messages, tools=None, think=False):
            calls.append(("ai", messages[-1]["content"]))
            return "fake response"

    monkeypatch.setattr(main, "load_dotenv", lambda: None)
    monkeypatch.setattr(assistant_module.PlatformFactory, "create", RecordingPlatform)
    monkeypatch.setattr(assistant_module, "load_system_prompt", lambda: "Test")
    def confirm_fake(source, name, arguments):
        return source == "direct" and (name, arguments) in [
            ("open_application", {"application": "Fake"}),
            ("open_url", {"url": "https://example.invalid"}),
        ]

    monkeypatch.setattr(main, "Gideon", lambda: Gideon(
        ai=RecordingAI(), config=FakeConfig(), confirm_tool=confirm_fake,
    ))
    lines = iter(["", "посчитай 2+2", "open application Fake", "открой https://example.invalid", "Привет", "exit"])
    monkeypatch.setattr("builtins.input", lambda prompt: next(lines))

    assert main.main() == 0
    assert calls == [("app", "Fake"), ("url", "https://example.invalid"), ("ai", "Привет")]
    output = capsys.readouterr().out
    assert "Gideon: 4\n" in output
    assert "Gideon: fake response" in output
    assert "Gideon stopped." in output
