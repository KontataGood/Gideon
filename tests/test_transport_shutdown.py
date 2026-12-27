"""Application lifecycle through the real factory, with offline SDK doubles."""
import asyncio
import sys
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from gideon.ai import isolation, ollama_client
from gideon.core import assistant
from gideon.core.request_queue import RequestQueue
from tests.test_assistant import FakeConfig, FakePlatform


@pytest.fixture
def compose(monkeypatch):
    platform = Mock(spec=FakePlatform)
    monkeypatch.setattr(assistant.PlatformFactory, "create", lambda: platform)
    monkeypatch.setattr(assistant, "load_system_prompt", lambda: "offline")

    def create(sdk, **options):
        factory = Mock(return_value=sdk)
        module = SimpleNamespace(AsyncClient=factory) if options else SimpleNamespace(Client=factory)
        monkeypatch.setattr(ollama_client, "Client", None)
        monkeypatch.setitem(sys.modules, "ollama", module)
        host = assistant.Gideon(config=FakeConfig(), **options)
        host.start()
        return host

    yield create
    assert not platform.mock_calls


@pytest.mark.parametrize("owned_queue", [False, True])
def test_legacy_stays_incomplete_until_sdk_returns(compose, owned_queue):
    entered, release = Event(), Event()

    def send(**kwargs):
        entered.set()
        assert release.wait(5)
        return {"message": {"content": "late"}}

    sdk = Mock(chat=Mock(side_effect=send))
    host = compose(sdk)
    cleaned = Mock()
    host.register_cleanup(cleaned)
    with ThreadPoolExecutor(max_workers=1) as caller:
        try:
            if owned_queue:
                host.own_queue(RequestQueue(workers=1))
                pending = host.submit("hold")
            else:
                pending = caller.submit(host.agent.process_result, "hold")
            assert entered.wait(2)
            assert host.stop(timeout=0) is False
            assert not host.running
            assert host.agent.process_result("late")[1].reason == "cancelled"
            assert host.stop() is False
            cleaned.assert_not_called()
            sdk.close.assert_not_called()
            with pytest.raises(RuntimeError):
                host.start()
        finally:
            release.set()
            try:
                assert pending.result(timeout=2)[1].reason == "cancelled"
            finally:
                assert host.stop(timeout=2)
    assert host.agent.process_result("late")[1].reason == "cancelled"
    assert host.stop()
    host.start()
    try:
        assert host.agent.process("calculate 1+1") == "2"
    finally:
        assert host.stop()
    cleaned.assert_called_once()
    sdk.chat.assert_called_once()
    sdk.close.assert_called_once()


def test_async_stops_without_manual_release(compose):
    entered = Event()

    async def send(**kwargs):
        entered.set()
        await asyncio.wait_for(asyncio.Event().wait(), 5)

    sdk = Mock(chat=AsyncMock(side_effect=send), close=AsyncMock())
    host = compose(sdk, queued=True)
    try:
        ticket = host.submit("hold")
        assert entered.wait(2)
        assert host.stop(timeout=2)
        assert ticket.result()[1].reason == "cancelled"
    finally:
        assert host.stop(timeout=2)
    sdk.chat.assert_awaited_once()
    sdk.close.assert_awaited_once()


@pytest.mark.skipif(sys.platform not in ("linux", "win32"), reason="Native supervisor")
def test_guarded_offline_double_is_reaped_before_release(compose, monkeypatch):
    entered = Event()
    children = []
    wait = isolation._wait

    def observe(child, seconds):
        if not children:
            children.append(child)
            entered.set()
        return wait(child, seconds)

    monkeypatch.setattr(isolation, "_wait", observe)

    def send(**kwargs):
        # Only this test double opts in. No message or tool data enters IPC.
        return {"message": {"content": isolation.queued_synthetic(mode="stall", guarded=True)}}

    sdk = Mock(chat=Mock(side_effect=send))
    host = compose(sdk)
    host.own_queue(RequestQueue(workers=1))
    states = []
    host.register_cleanup(lambda: states.append(children[0].poll()))
    try:
        ticket = host.submit("hold")
        assert entered.wait(2)
        assert host.stop(timeout=2)
        assert ticket.result()[1].reason == "cancelled"
        assert len(states) == 1 and states[0] is not None
        assert not isolation.cleanup_pending(ticket.request_id)
        sdk.chat.assert_called_once()
        sdk.close.assert_called_once()
    finally:
        try:
            assert host.stop(timeout=2)
        finally:
            for child in children:
                if child.poll() is None:
                    child.kill()
                    child.wait(timeout=2)


@pytest.mark.parametrize("provider, queued, strict", [
    ("ollama", True, True), ("openai", True, True), ("unknown", True, True),
    ("synthetic", False, True), ("synthetic", True, False),
    ("synthetic", True, 1), ("synthetic", True, "false"),
])
def test_strict_factory_rejects_unproven_transport(monkeypatch, provider, queued, strict):
    sdk = Mock()
    monkeypatch.setitem(sys.modules, "ollama", sdk)
    with pytest.raises(ValueError):
        assistant.AIFactory.create_client(provider, "echo", queued=queued, strict_shutdown=strict)
    assert not sdk.mock_calls


def test_strict_host_rejects_spoofed_capability(tmp_path, monkeypatch):
    path = tmp_path / "policy.json"
    path.write_text('{"ai":{"strict_shutdown":true,"provider":"synthetic","model":"echo"}}')
    config = assistant.ConfigManager(path)
    platform = Mock()
    monkeypatch.setattr(assistant.PlatformFactory, "create", platform)
    forged = Mock(guarded=True, strict_shutdown=True)
    with pytest.raises(ValueError):
        assistant.Gideon(ai=forged, config=config, queued=True)
    for value in (None, 1, "true"):
        config.set("ai.strict_shutdown", value)
        with pytest.raises(ValueError):
            assistant.Gideon(config=config, queued=True)
    platform.assert_not_called()
    assert not forged.mock_calls


@pytest.mark.skipif(sys.platform not in ("linux", "win32"), reason="Native guard")
def test_strict_host_shutdown(tmp_path, monkeypatch):
    from gideon.core.request_control import wait_for_cancellation

    path = tmp_path / "policy.json"
    path.write_text('{"ai":{"strict_shutdown":true,"provider":"synthetic","model":"echo"}}')
    monkeypatch.setattr(assistant.PlatformFactory, "create", FakePlatform)
    monkeypatch.setattr(assistant, "load_system_prompt", lambda: "offline")
    entered = Event()

    def hold(*, mode, guarded):
        assert guarded is True and mode == "echo"
        entered.set()
        wait_for_cancellation(5)

    send = Mock(side_effect=hold)
    monkeypatch.setattr(isolation, "queued_synthetic", send)
    host = assistant.Gideon(config=assistant.ConfigManager(path), queued=True)
    host.start()
    try:
        assert host.agent.process_result("direct")[1].reason == "provider_failure"
        send.assert_not_called()
        ticket = host.submit("hold")
        assert entered.wait(2)
        assert host.stop(timeout=2)
        assert ticket.result()[1].reason == "cancelled"
        send.assert_called_once_with(mode="echo", guarded=True)
    finally:
        assert host.stop(timeout=2)


def test_strict_factory_rejects_other_modes_and_platforms(monkeypatch):
    create = assistant.AIFactory.create_client
    with pytest.raises(ValueError):
        create("synthetic", "stall", queued=True, strict_shutdown=True)
    monkeypatch.setattr(sys, "platform", "unsupported")
    with pytest.raises(ValueError):
        create("synthetic", "echo", queued=True, strict_shutdown=True)


@pytest.mark.skipif(sys.platform not in ("linux", "win32"), reason="Native guard")
def test_strict_guard_failure_has_no_fallback(monkeypatch):
    send = Mock(side_effect=isolation.ProviderError("unavailable"))
    monkeypatch.setattr(isolation, "queued_synthetic", send)
    monkeypatch.setattr(assistant.PlatformFactory, "create", FakePlatform)
    monkeypatch.setattr(assistant, "load_system_prompt", lambda: "offline")
    config = {"ai.strict_shutdown": True, "ai.provider": "synthetic", "ai.model": "echo"}
    host = assistant.Gideon(config=config, queued=True)
    host.start()
    try:
        ticket = host.submit("offline")
        assert ticket.result(timeout=2)[1].reason == "provider_failure"
        send.assert_called_once_with(mode="echo", guarded=True)
    finally:
        assert host.stop(timeout=2)


@pytest.mark.parametrize("source", [
    '{"ai.strict_shutdown":true}',
    '{"ai":{"strict_shutdown":false},"ai.strict_shutdown":true}',
])
def test_file_cannot_silently_ignore_literal_strict_key(tmp_path, source):
    path = tmp_path / "policy.json"
    path.write_text(source, encoding="utf-8")
    with pytest.raises(ValueError, match="strict_shutdown"):
        assistant.ConfigManager(path)
