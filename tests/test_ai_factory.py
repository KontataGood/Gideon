import pytest

from gideon.ai.factory import AIFactory


def test_ai_factory_rejects_empty_provider():
    with pytest.raises(ValueError, match="provider"):
        AIFactory.create_client(" ", "qwen3:4b")


def test_ai_factory_rejects_empty_model():
    with pytest.raises(ValueError, match="model"):
        AIFactory.create_client("ollama", " ")


def test_ollama_factory_keeps_sync_default(monkeypatch):
    from unittest.mock import Mock
    from gideon.ai import ollama_client

    sdk = Mock()
    sdk.chat.return_value = {"message": {"content": "ok"}}
    monkeypatch.setattr(ollama_client, "Client", Mock(return_value=sdk))
    assert AIFactory.create_client("ollama", "fake").chat([]) == "ok"
    sdk.close.assert_called_once_with()
    with pytest.raises(ValueError, match="boolean"):
        AIFactory.create_client("ollama", "fake", queued="false")
