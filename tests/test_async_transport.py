import asyncio
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from gideon.ai.async_transport import AsyncTransport
from gideon.ai.transport import ProviderError, ProviderTimeout
from gideon.config.timeouts import Timeouts
from gideon.core.request_control import RequestCancelled, RequestControl, request_scope


@pytest.mark.parametrize("mode", ["success", "cancel", "deadline", "read_timeout", "failure"])
def test_async_ollama_offline(monkeypatch, mode):
    monkeypatch.delenv("OLLAMA_API_KEY", raising=False)
    import ollama

    events = []

    async def scenario():
        entered = asyncio.Event()

        async def respond(request):
            events.append(request.url.path)
            entered.set()
            if mode in ("cancel", "deadline"):
                await asyncio.Event().wait()
            if mode == "read_timeout":
                raise httpx.ReadTimeout("private")
            if mode == "failure":
                raise RuntimeError("private")
            return httpx.Response(200, json={"message": {"role": "assistant", "content": "ok"}})

        class Local(httpx.MockTransport):
            async def aclose(self):
                await asyncio.sleep(0)
                events.append("closed")
                await super().aclose()

        def factory(timeout):
            return ollama.AsyncClient(host="http://mock.invalid", timeout=timeout,
                                      transport=Local(respond), follow_redirects=False,
                                      trust_env=False)

        transport = AsyncTransport(factory)
        policy = Timeouts(transport_seconds=0.1 if mode == "deadline" else 2)
        with request_scope(RequestControl(), policy):
            task = asyncio.create_task(transport.call(lambda client: client.chat(
                model="synthetic", messages=[{"role": "user", "content": "test"}],
            )))
            await asyncio.wait_for(entered.wait(), 3)
            if mode == "cancel":
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            elif mode == "success":
                assert (await task).message.content == "ok"
            else:
                expected = ProviderError if mode == "failure" else ProviderTimeout
                with pytest.raises(expected) as failure:
                    await asyncio.wait_for(task, 3)
                assert "private" not in str(failure.value)
                assert failure.value.__context__ is None
        assert events == ["/api/chat", "closed"]
        assert asyncio.all_tasks() == {asyncio.current_task()}

    with asyncio.Runner() as owner:
        owner.run(scenario())


def test_pre_cancelled_request_and_foreign_loop_never_open_client():
    factory = Mock()

    async def setup():
        transport = AsyncTransport(factory)
        control = RequestControl()
        with request_scope(control):
            control.cancel()
            with pytest.raises(RequestCancelled):
                await transport.call(AsyncMock())
        return transport

    transport = asyncio.run(setup())
    with pytest.raises(RuntimeError, match="loop"):
        asyncio.run(transport.call(AsyncMock()))
    factory.assert_not_called()


@pytest.mark.parametrize("cancel", [True, False])
def test_close_failure_and_cancellation_during_cleanup(cancel):
    async def scenario():
        entered, release = asyncio.Event(), asyncio.Event()

        async def close():
            entered.set()
            await release.wait()
            raise RuntimeError("private")

        client = Mock(close=AsyncMock(side_effect=close))
        send = AsyncMock(return_value="discard")
        transport = AsyncTransport(lambda _: client)
        task = asyncio.create_task(transport.call(send))
        await asyncio.wait_for(entered.wait(), 2)
        if cancel:
            task.cancel()
            await asyncio.sleep(0)
            assert not task.done()
        release.set()
        with pytest.raises(asyncio.CancelledError if cancel else ProviderError):
            await asyncio.wait_for(task, 2)
        client.close.assert_awaited_once()
        send.assert_awaited_once_with(client)
        assert asyncio.all_tasks() == {asyncio.current_task()}

    asyncio.run(scenario())


def test_request_deadline_caps_factory_and_discards_late_result():
    from gideon.core.request_control import RequestTimedOut

    async def scenario():
        clock = Mock(return_value=0)
        client = Mock(close=AsyncMock())
        factory = Mock(return_value=client)

        async def send(_):
            clock.return_value = 1
            return "late"

        with request_scope(RequestControl(timeout=1, clock=clock)):
            with pytest.raises(RequestTimedOut):
                await AsyncTransport(factory).call(send)
        factory.assert_called_once_with(1)
        client.close.assert_awaited_once()

    asyncio.run(scenario())
