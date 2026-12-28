from __future__ import annotations

import asyncio
import json
import unittest
from typing import Any, Self

import httpx

from src.discord_gateway import (
    OP_HEARTBEAT,
    OP_HEARTBEAT_ACK,
    OP_HELLO,
    OP_IDENTIFY,
    OP_INVALID_SESSION,
    OP_RECONNECT,
    OP_RESUME,
    SUPPORT_INTENTS,
    DiscordGatewayClient,
    FatalGatewayError,
    gateway_url_with_query,
)


class FakeWebSocket:
    def __init__(self, incoming: list[Any]) -> None:
        self.incoming: asyncio.Queue[Any] = asyncio.Queue()
        for item in incoming:
            self.incoming.put_nowait(item)
        self.sent: list[dict[str, Any]] = []
        self.closed = False

    async def send(self, data: str) -> None:
        self.sent.append(json.loads(data))

    async def recv(self) -> str:
        item = await self.incoming.get()
        if isinstance(item, BaseException):
            raise item
        if item is None:
            await asyncio.Event().wait()
        if isinstance(item, dict):
            return json.dumps(item)
        return str(item)

    async def close(self) -> None:
        self.closed = True
        self.incoming.put_nowait(None)

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *args: object) -> None:
        self.closed = True


class FakeConnector:
    def __init__(self, sockets: list[FakeWebSocket]) -> None:
        self.sockets = list(sockets)
        self.urls: list[str] = []

    def __call__(self, url: str) -> FakeWebSocket:
        self.urls.append(url)
        if not self.sockets:
            raise AssertionError("no fake sockets left")
        return self.sockets.pop(0)


async def _instant_sleep(_delay: float) -> None:
    await asyncio.sleep(0)


def _gateway_http() -> httpx.AsyncClient:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"url": "wss://gateway.discord.gg"},
            request=request,
        )

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


class GatewayLifecycleTests(unittest.IsolatedAsyncioTestCase):
    def test_intents_and_gateway_query(self) -> None:
        self.assertEqual(SUPPORT_INTENTS, (1 << 0) | (1 << 9) | (1 << 15))
        self.assertEqual(
            gateway_url_with_query("wss://gateway.discord.gg"),
            "wss://gateway.discord.gg/?v=10&encoding=json",
        )

    async def test_hello_identify_heartbeat_and_dispatch(self) -> None:
        dispatched: list[tuple[str, dict[str, Any]]] = []

        async def on_dispatch(name: str, data: dict[str, Any]) -> None:
            dispatched.append((name, data))

        socket = FakeWebSocket(
            [
                {"op": OP_HELLO, "d": {"heartbeat_interval": 1000}},
                {
                    "op": 0,
                    "s": 1,
                    "t": "READY",
                    "d": {
                        "session_id": "sess-1",
                        "resume_gateway_url": "wss://resume.discord.gg",
                    },
                },
                {"op": OP_HEARTBEAT_ACK},
                {
                    "op": 0,
                    "s": 2,
                    "t": "MESSAGE_CREATE",
                    "d": {"id": "m1"},
                },
            ]
        )
        connector = FakeConnector([socket])
        http = _gateway_http()
        client = DiscordGatewayClient(
            "bot-token",
            on_dispatch=on_dispatch,
            http_client=http,
            connect=connector,
            sleep=_instant_sleep,
            rng=lambda: 0.0,
        )
        task = asyncio.create_task(client.run())
        for _ in range(50):
            if any(name == "MESSAGE_CREATE" for name, _ in dispatched) and any(
                payload.get("op") == OP_HEARTBEAT for payload in socket.sent
            ):
                break
            await asyncio.sleep(0.01)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        await http.aclose()

        identify = next(payload for payload in socket.sent if payload.get("op") == OP_IDENTIFY)
        self.assertEqual(identify["d"]["token"], "bot-token")
        self.assertEqual(identify["d"]["intents"], SUPPORT_INTENTS)
        self.assertTrue(any(payload.get("op") == OP_HEARTBEAT for payload in socket.sent))
        self.assertEqual(client.sequence, 2)
        self.assertEqual(client.session_id, "sess-1")
        self.assertEqual(
            dispatched[0][0],
            "READY",
        )
        self.assertEqual(dispatched[1], ("MESSAGE_CREATE", {"id": "m1"}))
        self.assertIn("v=10", connector.urls[0])
        self.assertIn("encoding=json", connector.urls[0])

    async def test_resume_after_reconnect_opcode(self) -> None:
        first = FakeWebSocket(
            [
                {"op": OP_HELLO, "d": {"heartbeat_interval": 1000}},
                {
                    "op": 0,
                    "s": 7,
                    "t": "READY",
                    "d": {
                        "session_id": "sess-9",
                        "resume_gateway_url": "wss://resume.discord.gg",
                    },
                },
                {"op": OP_HEARTBEAT_ACK},
                {"op": OP_RECONNECT, "d": None},
            ]
        )
        second = FakeWebSocket(
            [
                {"op": OP_HELLO, "d": {"heartbeat_interval": 1000}},
                {"op": 0, "s": 8, "t": "RESUMED", "d": {}},
                {"op": OP_HEARTBEAT_ACK},
            ]
        )
        connector = FakeConnector([first, second])
        http = _gateway_http()
        client = DiscordGatewayClient(
            "bot-token",
            http_client=http,
            connect=connector,
            sleep=_instant_sleep,
            rng=lambda: 0.0,
        )
        task = asyncio.create_task(client.run())
        for _ in range(80):
            if any(payload.get("op") == OP_RESUME for payload in second.sent):
                break
            await asyncio.sleep(0.01)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        await http.aclose()

        resume = next(payload for payload in second.sent if payload.get("op") == OP_RESUME)
        self.assertEqual(resume["d"]["session_id"], "sess-9")
        self.assertEqual(resume["d"]["seq"], 7)
        self.assertTrue(connector.urls[1].startswith("wss://resume.discord.gg"))

    async def test_invalid_session_reidentifies_when_not_resumable(self) -> None:
        first = FakeWebSocket(
            [
                {"op": OP_HELLO, "d": {"heartbeat_interval": 1000}},
                {
                    "op": 0,
                    "s": 3,
                    "t": "READY",
                    "d": {
                        "session_id": "sess-3",
                        "resume_gateway_url": "wss://resume.discord.gg",
                    },
                },
                {"op": OP_INVALID_SESSION, "d": False},
            ]
        )
        second = FakeWebSocket(
            [
                {"op": OP_HELLO, "d": {"heartbeat_interval": 1000}},
                {
                    "op": 0,
                    "s": 1,
                    "t": "READY",
                    "d": {"session_id": "sess-4", "resume_gateway_url": "wss://resume.discord.gg"},
                },
                {"op": OP_HEARTBEAT_ACK},
            ]
        )
        connector = FakeConnector([first, second])
        http = _gateway_http()
        client = DiscordGatewayClient(
            "bot-token",
            http_client=http,
            connect=connector,
            sleep=_instant_sleep,
            rng=lambda: 0.0,
        )
        task = asyncio.create_task(client.run())
        for _ in range(80):
            if any(payload.get("op") == OP_IDENTIFY for payload in second.sent):
                break
            await asyncio.sleep(0.01)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        await http.aclose()
        self.assertTrue(any(payload.get("op") == OP_IDENTIFY for payload in second.sent))
        self.assertFalse(any(payload.get("op") == OP_RESUME for payload in second.sent))

    async def test_fatal_close_stops_without_raising(self) -> None:
        from websockets.exceptions import ConnectionClosedError
        from websockets.frames import Close

        closed = ConnectionClosedError(Close(4014, "disallowed intents"), None)
        socket = FakeWebSocket(
            [
                {"op": OP_HELLO, "d": {"heartbeat_interval": 1000}},
                closed,
            ]
        )
        connector = FakeConnector([socket])
        http = _gateway_http()
        client = DiscordGatewayClient(
            "bot-token",
            http_client=http,
            connect=connector,
            sleep=_instant_sleep,
            rng=lambda: 0.0,
        )
        await asyncio.wait_for(client.run(), timeout=2)
        await http.aclose()
        self.assertEqual(len(connector.urls), 1)

    async def test_unauthorized_gateway_bot_is_fatal(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(401, json={"message": "401: Unauthorized"}, request=request)

        http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        client = DiscordGatewayClient(
            "bad-token",
            http_client=http,
            connect=FakeConnector([]),
            sleep=_instant_sleep,
            rng=lambda: 0.0,
        )
        await asyncio.wait_for(client.run(), timeout=2)
        await http.aclose()


class FatalGatewayErrorTests(unittest.TestCase):
    def test_fatal_error_is_exception(self) -> None:
        self.assertTrue(issubclass(FatalGatewayError, Exception))
