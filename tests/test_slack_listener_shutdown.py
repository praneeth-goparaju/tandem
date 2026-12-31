from __future__ import annotations

import asyncio

from src.brain.plugins.listeners import slack as module


def test_listener_closes_socket_mode_client_on_cancellation(monkeypatch) -> None:
    import slack_sdk.socket_mode.aiohttp as socket_module
    import slack_sdk.web.async_client as web_module

    connected = asyncio.Event()
    instances = []

    class FakeWebClient:
        def __init__(self, *, token: str) -> None:
            self.token = token

    class FakeSocketModeClient:
        def __init__(self, *, app_token: str, web_client) -> None:
            self.app_token = app_token
            self.web_client = web_client
            self.socket_mode_request_listeners = []
            self.closed = False
            instances.append(self)

        async def connect(self) -> None:
            connected.set()

        async def close(self) -> None:
            self.closed = True

    monkeypatch.setattr(web_module, "AsyncWebClient", FakeWebClient)
    monkeypatch.setattr(socket_module, "SocketModeClient", FakeSocketModeClient)
    monkeypatch.setattr(module, "_stamp_heartbeat", lambda: None)

    async def scenario() -> None:
        task = asyncio.create_task(
            module.SlackListener(bot_token="xoxb-test", app_token="xapp-test").run(
                lambda _envelope: None
            )
        )
        await asyncio.wait_for(connected.wait(), timeout=1)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    asyncio.run(scenario())

    assert len(instances) == 1
    assert instances[0].closed is True


def test_the_heartbeat_stops_while_the_socket_is_down_and_the_listener_connects_again(
    monkeypatch, caplog
) -> None:
    import slack_sdk.socket_mode.aiohttp as socket_module
    import slack_sdk.web.async_client as web_module

    # connected, then down for as long as it takes, then connected again after a new connect()
    connects: list[int] = []
    beats: list[int] = []
    waits: list[int] = []
    checks = {"left": 2}

    class FakeSocketModeClient:
        def __init__(self, **_kwargs) -> None:
            self.socket_mode_request_listeners = []

        async def connect(self) -> None:
            connects.append(1)

        async def is_connected(self) -> bool:
            if len(connects) == 1:
                checks["left"] -= 1
                return checks["left"] >= 0
            return True

        async def close(self) -> None:
            pass

    async def no_wait(_seconds) -> None:
        waits.append(1)
        if len(waits) == 20 or (len(connects) == 2 and len(beats) >= 3):
            raise asyncio.CancelledError

    monkeypatch.setattr(web_module, "AsyncWebClient", lambda **_: type("Web", (), {})())
    monkeypatch.setattr(socket_module, "SocketModeClient", FakeSocketModeClient)
    monkeypatch.setattr(module, "_stamp_heartbeat", lambda: beats.append(len(connects)))
    monkeypatch.setattr(module.asyncio, "sleep", no_wait)

    try:
        asyncio.run(module.SlackListener(bot_token="xoxb-test", app_token="xapp-test").run(None))
    except asyncio.CancelledError:
        pass

    assert beats == [1, 1, 2]
    assert len(connects) == 2
    assert "not connected" in caplog.text
