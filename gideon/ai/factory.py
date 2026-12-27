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


class AIFactory:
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
