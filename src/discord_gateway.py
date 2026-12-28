"""Minimal Discord Gateway v10 client (JSON encoding, asyncio)."""

from __future__ import annotations

import asyncio
import json
import random
from collections.abc import Awaitable, Callable
from typing import Any

import httpx
import websockets
from websockets.exceptions import ConnectionClosed

from .log import grok_support

DISCORD_API_BASE = "https://discord.com/api/v10"
DEFAULT_GATEWAY_URL = "wss://gateway.discord.gg/?v=10&encoding=json"
GATEWAY_QUERY = "v=10&encoding=json"

# GUILDS | GUILD_MESSAGES | MESSAGE_CONTENT
SUPPORT_INTENTS = (1 << 0) | (1 << 9) | (1 << 15)

OP_DISPATCH = 0
OP_HEARTBEAT = 1
OP_IDENTIFY = 2
OP_RESUME = 6
OP_RECONNECT = 7
OP_INVALID_SESSION = 9
OP_HELLO = 10
OP_HEARTBEAT_ACK = 11

# Close codes that will not succeed on retry (auth / intents / API version).
FATAL_CLOSE_CODES = frozenset({4004, 4010, 4011, 4012, 4013, 4014})

DispatchHandler = Callable[[str, dict[str, Any]], Awaitable[None]]
ConnectFn = Callable[[str], Any]
SleepFn = Callable[[float], Awaitable[None]]
RandomFn = Callable[[], float]


class FatalGatewayError(Exception):
    """Gateway closed with a code that should not be retried."""


class ReconnectRequested(Exception):
    """Drop the socket and resume or re-identify."""


def gateway_url_with_query(url: str) -> str:
    base = (url.strip() or DEFAULT_GATEWAY_URL).rstrip("/")
    if "v=10" in base and "encoding=json" in base:
        return base
    separator = "&" if "?" in base else "/?"
    return f"{base}{separator}{GATEWAY_QUERY}"


class DiscordGatewayClient:
    """
    Maintains a Gateway session: Hello/heartbeat, Identify, sequence tracking,
    Resume, and exponential backoff with jitter after disconnects.
    """

    def __init__(
        self,
        token: str,
        *,
        intents: int = SUPPORT_INTENTS,
        on_dispatch: DispatchHandler | None = None,
        http_client: httpx.AsyncClient | None = None,
        connect: ConnectFn | None = None,
        sleep: SleepFn = asyncio.sleep,
        rng: RandomFn = random.random,
        user_agent: str = "DiscordBot (https://github.com/Raid-Hub/raidhub-discord, 0.1.0)",
    ) -> None:
        self._token = token
        self._intents = intents
        self._on_dispatch = on_dispatch
        self._http_client = http_client
        self._owns_http = http_client is None
        self._connect = connect or self._default_connect
        self._sleep = sleep
        self._rng = rng
        self._user_agent = user_agent

        self.sequence: int | None = None
        self.session_id: str | None = None
        self.resume_gateway_url: str | None = None
        self._heartbeat_acked = True
        self._identified = False

    async def aclose(self) -> None:
        if self._owns_http and self._http_client is not None:
            await self._http_client.aclose()
            self._http_client = None

    async def run(self) -> None:
        backoff = 1.0
        try:
            while True:
                try:
                    await self._run_session()
                    backoff = 1.0
                except asyncio.CancelledError:
                    raise
                except FatalGatewayError as err:
                    grok_support.error("GROK_SUPPORT_GATEWAY_FATAL", err, {})
                    return
                except ReconnectRequested as err:
                    grok_support.warn(
                        "GROK_SUPPORT_GATEWAY_RECONNECT",
                        err,
                        {"resume": bool(self.session_id and self.sequence is not None)},
                    )
                    await self._sleep(self._rng())
                    backoff = 1.0
                except Exception as err:  # noqa: BLE001
                    grok_support.warn(
                        "GROK_SUPPORT_GATEWAY_DISCONNECTED",
                        err,
                        {"backoff_seconds": round(backoff, 3)},
                    )
                    delay = backoff + self._rng()
                    await self._sleep(delay)
                    backoff = min(backoff * 2.0, 60.0)
        finally:
            await self.aclose()

    async def _run_session(self) -> None:
        url = await self._resolve_gateway_url()
        grok_support.info(
            "GROK_SUPPORT_GATEWAY_CONNECTING",
            {"resume": bool(self.session_id and self.sequence is not None)},
        )
        async with self._connect(url) as ws:
            heartbeat_task: asyncio.Task[None] | None = None
            try:
                hello = await self._recv_payload(ws)
                if hello.get("op") != OP_HELLO:
                    raise ReconnectRequested("expected Hello")
                interval_ms = float((hello.get("d") or {}).get("heartbeat_interval") or 41250)
                interval = max(interval_ms / 1000.0, 1.0)
                self._heartbeat_acked = True
                heartbeat_task = asyncio.create_task(
                    self._heartbeat_loop(ws, interval),
                    name="discord-gateway-heartbeat",
                )
                if self.session_id and self.sequence is not None:
                    await self._send_resume(ws)
                else:
                    await self._send_identify(ws)
                await self._event_loop(ws)
            finally:
                if heartbeat_task is not None:
                    heartbeat_task.cancel()
                    try:
                        await heartbeat_task
                    except asyncio.CancelledError:
                        pass
                    except Exception as err:  # noqa: BLE001
                        grok_support.warn("GROK_SUPPORT_HEARTBEAT_STOPPED", err, {})

    async def _event_loop(self, ws: Any) -> None:
        while True:
            payload = await self._recv_payload(ws)
            op = payload.get("op")
            if payload.get("s") is not None:
                self.sequence = int(payload["s"])
            if op == OP_DISPATCH:
                await self._handle_dispatch(payload)
            elif op == OP_HEARTBEAT:
                await self._send_heartbeat(ws)
            elif op == OP_HEARTBEAT_ACK:
                self._heartbeat_acked = True
            elif op == OP_RECONNECT:
                raise ReconnectRequested("server requested reconnect")
            elif op == OP_INVALID_SESSION:
                resumable = bool(payload.get("d"))
                grok_support.warn(
                    "GROK_SUPPORT_INVALID_SESSION",
                    None,
                    {"resumable": resumable},
                )
                if not resumable:
                    self._clear_session()
                    await self._sleep(1.0 + self._rng() * 4.0)
                raise ReconnectRequested("invalid session")
            elif op == OP_HELLO:
                continue

    async def _handle_dispatch(self, payload: dict[str, Any]) -> None:
        event_name = str(payload.get("t") or "")
        data = payload.get("d")
        if not isinstance(data, dict):
            data = {}
        if event_name == "READY":
            self.session_id = str(data.get("session_id") or "") or None
            resume_url = data.get("resume_gateway_url")
            if isinstance(resume_url, str) and resume_url.strip():
                self.resume_gateway_url = gateway_url_with_query(resume_url)
            self._identified = True
            grok_support.info("GROK_SUPPORT_GATEWAY_READY", {"has_session": bool(self.session_id)})
        elif event_name == "RESUMED":
            self._identified = True
            grok_support.info("GROK_SUPPORT_GATEWAY_RESUMED", {})
        if self._on_dispatch is not None and event_name:
            try:
                await self._on_dispatch(event_name, data)
            except asyncio.CancelledError:
                raise
            except Exception as err:  # noqa: BLE001
                grok_support.warn(
                    "GROK_SUPPORT_DISPATCH_HANDLER_FAILED",
                    err,
                    {"event": event_name},
                )

    async def _heartbeat_loop(self, ws: Any, interval: float) -> None:
        await self._sleep(interval * self._rng())
        while True:
            if not self._heartbeat_acked:
                grok_support.warn("GROK_SUPPORT_HEARTBEAT_ACK_MISSED", None, {})
                await ws.close()
                return
            await self._send_heartbeat(ws)
            await self._sleep(interval)

    async def _send_heartbeat(self, ws: Any) -> None:
        self._heartbeat_acked = False
        await self._send(ws, {"op": OP_HEARTBEAT, "d": self.sequence})

    async def _send_identify(self, ws: Any) -> None:
        await self._send(
            ws,
            {
                "op": OP_IDENTIFY,
                "d": {
                    "token": self._token,
                    "intents": self._intents,
                    "properties": {
                        "os": "linux",
                        "browser": "raidhub-discord",
                        "device": "raidhub-discord",
                    },
                },
            },
        )
        grok_support.info("GROK_SUPPORT_GATEWAY_IDENTIFY", {"intents": self._intents})

    async def _send_resume(self, ws: Any) -> None:
        await self._send(
            ws,
            {
                "op": OP_RESUME,
                "d": {
                    "token": self._token,
                    "session_id": self.session_id,
                    "seq": self.sequence,
                },
            },
        )
        grok_support.info("GROK_SUPPORT_GATEWAY_RESUME", {"seq": self.sequence})

    async def _send(self, ws: Any, payload: dict[str, Any]) -> None:
        await ws.send(json.dumps(payload, separators=(",", ":")))

    async def _recv_payload(self, ws: Any) -> dict[str, Any]:
        try:
            raw = await ws.recv()
        except ConnectionClosed as err:
            received = getattr(err, "rcvd", None)
            code = getattr(received, "code", None)
            if code in FATAL_CLOSE_CODES:
                raise FatalGatewayError(f"gateway closed with {code}") from err
            raise ReconnectRequested(f"gateway closed with {code}") from err
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8")
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError as err:
            raise ReconnectRequested("invalid gateway json") from err
        if not isinstance(payload, dict):
            raise ReconnectRequested("gateway payload was not an object")
        return payload

    async def _resolve_gateway_url(self) -> str:
        if self.session_id and self.resume_gateway_url:
            return self.resume_gateway_url
        client = await self._http()
        try:
            response = await client.get(
                f"{DISCORD_API_BASE}/gateway/bot",
                headers=self._rest_headers(),
            )
            if response.status_code == 401:
                raise FatalGatewayError("gateway/bot unauthorized")
            response.raise_for_status()
            body = response.json()
            url = body.get("url") if isinstance(body, dict) else None
            if isinstance(url, str) and url.strip():
                return gateway_url_with_query(url)
        except FatalGatewayError:
            raise
        except Exception as err:  # noqa: BLE001
            grok_support.warn("GROK_SUPPORT_GATEWAY_BOT_LOOKUP_FAILED", err, {})
        return DEFAULT_GATEWAY_URL

    async def _http(self) -> httpx.AsyncClient:
        if self._http_client is None:
            self._http_client = httpx.AsyncClient(timeout=10.0)
            self._owns_http = True
        return self._http_client

    def _rest_headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bot {self._token}",
            "User-Agent": self._user_agent,
        }

    def _clear_session(self) -> None:
        self.session_id = None
        self.sequence = None
        self.resume_gateway_url = None
        self._identified = False

    def _default_connect(self, url: str) -> Any:
        return websockets.connect(url, max_size=2**23, ping_interval=None)
