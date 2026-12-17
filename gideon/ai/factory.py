from gideon.ai.client import AIClient


class AIFactory:
    @staticmethod
    def create_client(
        provider: str,
        model: str,
        api_key: str | None = None,
    ) -> AIClient:
        if not isinstance(provider, str) or not provider.strip():
            raise ValueError("AI provider must be a non-empty string.")
        if not isinstance(model, str) or not model.strip():
            raise ValueError("AI model must be a non-empty string.")

        provider = provider.strip().lower()
        model = model.strip()

        if provider == "ollama":
            from gideon.ai.ollama_client import OllamaClient

            return OllamaClient(model=model)

        raise ValueError(f"Unsupported AI provider: {provider}")
