"""Single-attempt transport on the host's running asyncio loop."""

import asyncio
from collections.abc import Awaitable, Callable
from typing import Generic, Protocol, TypeVar

import httpx

from gideon.ai.transport import ProviderError, ProviderTimeout
from gideon.config.timeouts import DEFAULT_TIMEOUTS
from gideon.core.request_control import (
    RequestCancelled, RequestTimedOut, bind_transport_task, checkpoint, transport_timeout,
)


class AsyncClient(Protocol):
    async def close(self) -> None: ...


C = TypeVar("C", bound=AsyncClient)
T = TypeVar("T")


async def _close(client: AsyncClient) -> None:
    # Keep ownership through cancellation. Never detach a close task.
    closing = asyncio.create_task(client.close())
    interrupted = False
    while not closing.done():
        try:
            await asyncio.shield(closing)
        except asyncio.CancelledError:
            interrupted = True
        except Exception:
            break
    try:
        closing.result()
    finally:
        if interrupted:
            raise asyncio.CancelledError()


class AsyncTransport(Generic[C]):
    """The host owns the loop and call task. Each factory call transfers a fresh client."""

    def __init__(self, factory: Callable[[float], C]):
        self._loop = asyncio.get_running_loop()
        self._factory = factory

    async def call(self, send: Callable[[C], Awaitable[T]]) -> T:
        if asyncio.get_running_loop() is not self._loop:
            raise RuntimeError("Transport belongs to another event loop.")
        task = asyncio.current_task()
        if task is not None and task.cancelling():
            raise asyncio.CancelledError()
        budget = transport_timeout(DEFAULT_TIMEOUTS.transport_seconds)
        deadline = self._loop.time() + budget
        failure = None
        try:
            client = self._factory(budget)
            try:
                async with asyncio.timeout_at(deadline):
                    checkpoint()
                    if self._loop.time() >= deadline:
                        raise TimeoutError()
                    result = await send(client)
            finally:
                await _close(client)
        except (RequestCancelled, RequestTimedOut):
            raise
        except (TimeoutError, httpx.TimeoutException):
            failure = ProviderTimeout("Provider timeout.")
        except Exception:
            failure = ProviderError("Provider request failed.")

        task = asyncio.current_task()
        if task is not None and task.cancelling():
            raise asyncio.CancelledError()
        checkpoint()
        if self._loop.time() >= deadline:
            raise ProviderTimeout("Provider timeout.")
        if failure is not None:
            raise failure
        return result


def run_queued_call(factory: Callable[[float], C], send: Callable[[C], Awaitable[T]]) -> T:
    """Opt-in synchronous bridge for a queue worker, with one loop per attempt."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        pass
    else:
        raise RuntimeError("A synchronous worker cannot nest an event loop.")

    async def invoke() -> T:
        with bind_transport_task():
            return await AsyncTransport(factory).call(send)

    checkpoint()
    with asyncio.Runner() as owner:
        try:
            result = owner.run(invoke())
        except asyncio.CancelledError:
            # Never let task cancellation look like a worker interruption.
            checkpoint()
            raise RequestCancelled() from None
    checkpoint()
    return result
