import json

import pytest

from gideon.config.manager import ConfigManager


def test_config_manager_loads_and_reads_nested_values(tmp_path):
    path = tmp_path / "config.json"
    path.write_text('{"ai": {"model": "qwen3:4b"}}', encoding="utf-8")

    config = ConfigManager(path)

    assert config.get("ai.model") == "qwen3:4b"
    assert config.get("ai.provider", "ollama") == "ollama"


def test_config_manager_rejects_invalid_json_with_location(tmp_path):
    path = tmp_path / "config.json"
    path.write_text('{"ai": }', encoding="utf-8")

    with pytest.raises(ValueError, match=r"line 1, column"):
        ConfigManager(path)


def test_config_manager_requires_object_root(tmp_path):
    path = tmp_path / "config.json"
    path.write_text('["not", "an", "object"]', encoding="utf-8")

    with pytest.raises(ValueError, match="root must be a JSON object"):
        ConfigManager(path)


def test_config_manager_set_and_atomic_save(tmp_path):
    path = tmp_path / "nested" / "config.json"
    path.parent.mkdir()
    path.write_text('{}', encoding="utf-8")
    config = ConfigManager(path)

    config.set("assistant.language", "ru")
    config.save()

    assert json.loads(path.read_text(encoding="utf-8")) == {
        "assistant": {"language": "ru"}
    }
    assert list(path.parent.glob("*.tmp")) == []


def test_config_manager_rejects_conflicting_nested_path(tmp_path):
    path = tmp_path / "config.json"
    path.write_text('{"ai": "ollama"}', encoding="utf-8")
    config = ConfigManager(path)

    with pytest.raises(ValueError, match="is not an object"):
        config.set("ai.model", "qwen3:4b")


def test_config_manager_rejects_empty_key():
    config = ConfigManager
    with pytest.raises(ValueError):
        object.__new__(config).get("")
