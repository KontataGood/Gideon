import json
import os
import tempfile
from pathlib import Path
from typing import Any


class ConfigManager:
    """Loads, validates structurally, and persists Gideon's JSON config."""

    def __init__(self, path: str | Path):
        self._path = Path(path).expanduser()
        self._data: dict[str, Any] = {}
        self.load()

    def load(self) -> None:
        if not self._path.is_file():
            raise FileNotFoundError(f"Configuration file not found: {self._path}")

        try:
            with self._path.open("r", encoding="utf-8") as file:
                data = json.load(file)
        except json.JSONDecodeError as error:
            raise ValueError(
                f"Invalid JSON in configuration file '{self._path}' "
                f"(line {error.lineno}, column {error.colno}): {error.msg}"
            ) from error
        except UnicodeDecodeError as error:
            raise ValueError(
                f"Configuration file is not valid UTF-8: {self._path}"
            ) from error

        if not isinstance(data, dict):
            raise ValueError("Configuration root must be a JSON object.")
        if "ai.strict_shutdown" in data:
            raise ValueError("Place strict_shutdown inside the ai object.")
        self._data = data

    def get(self, key: str, default: Any = None) -> Any:
        if not isinstance(key, str) or not key or any(not part for part in key.split(".")):
            raise ValueError("Configuration key must be a non-empty dotted path.")

        value: Any = self._data
        for part in key.split("."):
            if not isinstance(value, dict) or part not in value:
                return default
            value = value[part]
        return default if value is None else value

    def set(self, key: str, value: Any) -> None:
        if not isinstance(key, str) or not key or any(not part for part in key.split(".")):
            raise ValueError("Configuration key must be a non-empty dotted path.")

        parts = key.split(".")
        current = self._data
        for part in parts[:-1]:
            child = current.get(part)
            if child is None:
                child = {}
                current[part] = child
            if not isinstance(child, dict):
                raise ValueError(f"Cannot set '{key}': '{part}' is not an object.")
            current = child
        current[parts[-1]] = value

    def save(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        temporary_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=self._path.parent,
                prefix=f".{self._path.name}.", suffix=".tmp", delete=False,
            ) as file:
                temporary_path = Path(file.name)
                json.dump(self._data, file, indent=4, ensure_ascii=False)
                file.write("\n")
                file.flush()
                os.fsync(file.fileno())
            temporary_path.replace(self._path)
        finally:
            if temporary_path is not None and temporary_path.exists():
                temporary_path.unlink()
