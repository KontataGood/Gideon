from collections.abc import Callable
from threading import Lock

from gideon.core.diagnostics import Failure, lifecycle_failure
from gideon.core.event import Event
from gideon.core.event_bus import EventBus
from gideon.core.event_type import EventType

from gideon.permissions import LocalPermissions
from gideon.tools.executor import ConfirmTool, ToolExecutor
from gideon.tools.registry import ToolRegistry

from gideon.ai.factory import AIFactory
from gideon.ai.manager import AIManager
from gideon.ai.context import ContextManager

from gideon.core.agent import Agent
from gideon.core.request_queue import RequestQueue, Ticket, validate_wait_limit
from gideon.core.request_router import RequestRouter

from gideon.config.manager import ConfigManager
from gideon.config.timeouts import Timeouts
from gideon.platforms.factory import PlatformFactory

from gideon.tools.builtin.calculator import CalculatorTool
from gideon.tools.builtin.open_url import OpenUrlTool
from gideon.tools.builtin.open_application import OpenApplicationTool

from gideon.tools.builtin.process import ProcessTool

from pathlib import Path

def load_system_prompt() -> str:
    project_root = Path(__file__).resolve().parents[2]
    prompt_path = project_root / "config" / "system_prompt"

    if not prompt_path.is_file():
        raise FileNotFoundError(
            f"System prompt file not found: {prompt_path}"
        )

    prompt = prompt_path.read_text(encoding="utf-8").strip()

    if not prompt:
        raise ValueError("System prompt file is empty.")

    return prompt

class Gideon:
    """
    Центральный объект ассистента.
    """

    def __init__(
        self,
        ai=None,
        memory=None,
        voice=None,
        config=None,
        *,
        queued: bool = False,
        confirm_tool: ConfirmTool | None = None,
        permissions: LocalPermissions | None = None,
    ):
        if type(queued) is not bool:
            raise ValueError("Expected a boolean queued option.")
        self._queued = queued
        self.memory = memory
        self.voice = voice

        self.config = config or ConfigManager(
            "config/config.json"
        )

        # Read the section too: ConfigManager.get treats explicit null as missing.
        section = self.config.get("ai", {})
        strict = self.config.get("ai.strict_shutdown", False)
        if isinstance(section, dict) and "strict_shutdown" in section:
            if section["strict_shutdown"] is not strict:
                raise ValueError("Invalid or conflicting ai.strict_shutdown.")
        if type(strict) is not bool:
            raise ValueError("Expected a boolean ai.strict_shutdown.")
        if strict and (not queued or ai is not None):
            raise ValueError("Strict shutdown requires the queued factory client.")

        timeouts = Timeouts.from_config(self.config)
        provider = self.config.get("ai.provider", "ollama")
        model = self.config.get("ai.model", "qwen3:4b")
        max_context_messages = self.config.get("assistant.max_context_messages", 50)

        if not isinstance(provider, str) or not provider.strip():
            raise ValueError("Configuration 'ai.provider' must be a non-empty string.")
        if not isinstance(model, str) or not model.strip():
            raise ValueError("Configuration 'ai.model' must be a non-empty string.")
        if (
            not isinstance(max_context_messages, int)
            or isinstance(max_context_messages, bool)
            or max_context_messages < 2
        ):
            raise ValueError(
                "Configuration 'assistant.max_context_messages' "
                "must be an integer greater than or equal to 2."
            )

        AIFactory.preflight(self.config, section, provider, model, queued, strict, ai)
        # Platform
        self.platform = PlatformFactory.create()

        # Events
        self.event_bus = EventBus()

        # Request router
        self.router = RequestRouter()

        # Tools
        self.tools = ToolRegistry()

        self.tools.register(
            CalculatorTool()
        )

        self.tools.register(
            OpenUrlTool(self.platform)
        )

        self.tools.register(
            OpenApplicationTool(self.platform)
        )

        self.tools.register(
            ProcessTool(self.platform)
        )

        # AI
        # Позволяем передать готовый AI-клиент или AIManager
        # (например, в тестах или при программной настройке ассистента).
        self.ai = ai if ai is not None else AIManager(
            AIFactory.create_client(
                provider=provider,
                model=model,
                queued=queued,
                strict_shutdown=strict,
            )
        )

        # Tool executor
        self.tool_executor = ToolExecutor(
            registry=self.tools,
            confirm_tool=confirm_tool,
            permissions=permissions,
            event_bus=self.event_bus,
        )

        # Context
        self.context = ContextManager(
            system_prompt=load_system_prompt(),
            max_messages=max_context_messages,
        )

        # Agent
        self.agent = Agent(
            ai=self.ai,
            tool_registry=self.tools,
            tool_executor=self.tool_executor,
            context=self.context,
            router=self.router,
            timeouts=timeouts,
        )

        self._state = Lock()
        self._transition = False
        self._running = False

        self._stopping = False
        self._cleanup: list[Callable[[], None]] = []
        self._queue: RequestQueue | None = None

    def submit(self, text: str, *, timeout: float | None = None) -> Ticket:
        """Submit to the current lifecycle's queue only."""
        queue = self._queue
        if not self._running or queue is None:
            raise RuntimeError("No active request queue.")
        return queue.submit(self.agent, text, timeout=timeout)

    def cancel(self, request_id: str) -> bool:
        queue = self._queue
        return queue is not None and queue.cancel(request_id)

    def own_queue(self, queue: RequestQueue) -> None:
        """The lifecycle owner transfers one exclusive queue per active cycle."""
        with self._state:
            if not self._running or self._queue is not None:
                raise RuntimeError("Expected an active cycle without a queue.")
            if not isinstance(queue, RequestQueue):
                raise TypeError("Expected a RequestQueue.")
            queue.claim_owner()
            self._queue = queue

    def register_cleanup(self, release: Callable[[], None]) -> None:
        """Register a synchronous release for the current startup cycle."""
        with self._state:
            if not self._running:
                raise RuntimeError("No active lifecycle.")
            if not callable(release):
                raise TypeError("Expected a cleanup callback.")
            self._cleanup.append(release)

    def start(self):
        """Запускает ассистента."""

        with self._state:
            if self._transition:
                raise RuntimeError("Lifecycle transition in progress.")
            self._transition = True
        try:
            self._start()
        finally:
            with self._state:
                self._transition = False

    def _start(self):
        with self._state:
            if self._stopping:
                raise RuntimeError("Shutdown in progress.")
            if self._running:
                return

            if self._queued:
                self._queue = RequestQueue(workers=1, capacity=0)
                self._queue.claim_owner()
            self.agent._resume()
            self._running = True

        try:
            self.event_bus.publish(Event(type=EventType.SYSTEM_STARTED, data={}))
        except BaseException as startup_error:
            # A start listener may already have submitted work to the owned queue.
            try:
                if not self._stop(timeout=1 if self._queued else 0):
                    startup_error.add_note(
                        "Shutdown incomplete. Retry stop(timeout=...) before restarting."
                    )
            except Exception:
                lifecycle_failure(Failure.ROLLBACK)
            raise

        if self._running:
            print("Gideon started.")

    def stop(self, *, timeout: float = 0) -> bool:
        """False means retry after the current transition or worker returns."""
        with self._state:
            if self._transition:
                return False
            self._transition = True
        try:
            return self._stop(timeout=timeout)
        finally:
            with self._state:
                self._transition = False

    def _stop(self, *, timeout: float) -> bool:
        with self._state:
            if not self._running and not self._stopping and self._queue is None:
                return True
            queue = self._queue
            if queue is not None:
                validate_wait_limit(timeout)
            self._running = False
            self._stopping = True

        self.agent._pause_for_stop()
        if queue is not None and not queue.stop(timeout=timeout):
            return False
        if not self.agent._idle():
            return False
        with self._state:
            self._queue = None
            releases, self._cleanup = self._cleanup, []

        def notify():
            self.event_bus.publish(Event(type=EventType.SYSTEM_STOPPED, data={}))

        first_error = None
        try:
            for release in (self.agent.cancel_current, notify, *reversed(releases)):
                try:
                    release()
                except Exception as error:
                    if first_error is None:
                        first_error = error
        finally:
            with self._state:
                self._stopping = False
        if first_error is not None:
            raise first_error
        print("Gideon stopped.")
        return True

    @property
    def running(self) -> bool:
        """Возвращает состояние ассистента."""

        return self._running
