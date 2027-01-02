import sys

from gideon.ai.client import AIClient


class _GuardedEcho(AIClient):
    """Host-selected test transport. Never forward messages or tools."""

    def chat(self, messages, tools=None, think=False):
        from gideon.ai import isolation
        from gideon.core.request_queue import in_queue_request

        if not in_queue_request():
            raise isolation.ProviderError("Owned request queue required.")
        return isolation.queued_synthetic(mode="echo", guarded=True)


class MarkerUnavailable(ValueError):
    """Valid opt-in, but no executable marker composition is installed."""


def _marker_selected(provider, model):
    return (isinstance(provider, str) and provider.strip().lower() == "synthetic"
            and isinstance(model, str) and model.strip().lower() == "marker")


def _require_marker(provider, model, queued, strict, api_key):
    if (type(provider) is not str or provider != "synthetic"
            or type(model) is not str or model != "marker"
            or queued is not True or strict is not True or api_key is not None
            or sys.platform not in ("linux", "win32")):
        raise ValueError("Invalid synthetic marker profile.")
    raise MarkerUnavailable("Guarded marker execution is not available.")


class AIFactory:
    @staticmethod
    def preflight(config, section, provider, model, queued, strict, ai):
        """Reject marker attempts before platform or tools, including injected AI."""
        nested = isinstance(section, dict) and _marker_selected(
            section.get("provider", provider), section.get("model", model))
        if not nested and not _marker_selected(provider, model):
            if provider.strip().lower() == "synthetic" and model.strip() != "echo":
                raise ValueError("Unsupported synthetic profile.")
            return
        if (ai is not None or type(section) is not dict
                or (section and section != {"provider": "synthetic", "model": "marker",
                                            "strict_shutdown": True})):
            raise ValueError("Conflicting synthetic marker configuration.")
        _require_marker(provider, model, queued, strict, config.get("ai.api_key", None))

    @staticmethod
    def create_client(
        provider: str,
        model: str,
        api_key: str | None = None,
        *, queued: bool = False, strict_shutdown: bool = False,
    ) -> AIClient:
        if not isinstance(provider, str) or not provider.strip():
            raise ValueError("AI provider must be a non-empty string.")
        if not isinstance(model, str) or not model.strip():
            raise ValueError("AI model must be a non-empty string.")

        if _marker_selected(provider, model):
            _require_marker(provider, model, queued, strict_shutdown, api_key)

        provider = provider.strip().lower()
        model = model.strip()

        if type(strict_shutdown) is not bool:
            raise ValueError("Expected a boolean strict_shutdown option.")
        if strict_shutdown:
            if (queued is not True or provider != "synthetic" or model != "echo"
                    or api_key is not None or sys.platform not in ("linux", "win32")):
                raise ValueError("Transport not admitted for strict shutdown.")
            return _GuardedEcho()

        if provider == "ollama":
            from gideon.ai.ollama_client import OllamaClient

            return OllamaClient(model=model, queued=queued)

        raise ValueError(f"Unsupported AI provider: {provider}")
