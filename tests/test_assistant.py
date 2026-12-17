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
