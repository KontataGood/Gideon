import pytest

from gideon.ai.factory import AIFactory


def test_ai_factory_rejects_empty_provider():
    with pytest.raises(ValueError, match="provider"):
        AIFactory.create_client(" ", "qwen3:4b")


def test_ai_factory_rejects_empty_model():
    with pytest.raises(ValueError, match="model"):
        AIFactory.create_client("ollama", " ")
