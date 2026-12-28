from __future__ import annotations

import asyncio
import json
import os
import unittest
from typing import Any, ClassVar
from unittest import mock

import httpx
from fastapi.testclient import TestClient

from src.app_factory import create_app
from src.config import (
    DEFAULT_GROK_SUPPORT_FORUM_CHANNEL_IDS,
    DEFAULT_GROK_SUPPORT_GUILD_ID,
    Settings,
    get_settings,
)
from src.grok_support import (
    SupportEventForwarder,
    discord_message_link,
    start_support_listener,
    support_listener_configured,
)

GUILD_ID = DEFAULT_GROK_SUPPORT_GUILD_ID
BUG_FORUM_ID = DEFAULT_GROK_SUPPORT_FORUM_CHANNEL_IDS[0]
FEATURE_FORUM_ID = DEFAULT_GROK_SUPPORT_FORUM_CHANNEL_IDS[1]
THREAD_ID = "2231583519878037524"
MESSAGE_ID = "3231583519878037524"
WEBHOOK_URL = "https://hooks.example.test/grok-support"
WEBHOOK_SECRET = "webhook-secret-must-not-leak"
BOT_TOKEN = "bot-token-must-not-leak"


def _settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "port": 8787,
        "discord_public_key": "",
        "discord_application_id": "",
        "discord_bot_token": BOT_TOKEN,
        "discord_guild_id": "",
        "discord_sync_dry_run": False,
        "raidhub_api_base_url": "http://localhost:8000",
        "raidhub_api_key": "",
        "raidhub_jwt_secret": "",
        "raidhub_auth_mode": get_settings().raidhub_auth_mode,
        "auth_url": "",
        "auth_client_id": "",
        "auth_client_secret": "",
        "sentry_dsn": "",
        "sentry_environment": "development",
        "sentry_release": "",
        "sentry_send_default_pii": False,
        "sentry_traces_sample_rate": 0.1,
        "grok_support_webhook_url": WEBHOOK_URL,
        "grok_support_webhook_secret": WEBHOOK_SECRET,
        "grok_support_guild_id": GUILD_ID,
        "grok_support_forum_channel_ids": DEFAULT_GROK_SUPPORT_FORUM_CHANNEL_IDS,
    }
    values.update(overrides)
    return Settings(**values)


class RecordingTransport(httpx.AsyncBaseTransport):
    def __init__(self, handler: Any) -> None:
        self.handler = handler
        self.requests: list[httpx.Request] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return await self.handler(request)


def _json_response(status: int, payload: Any) -> httpx.Response:
    return httpx.Response(status, json=payload)


class ConfigAndNoOpTests(unittest.TestCase):
    def test_defaults_when_optional_overrides_unset(self) -> None:
        env = {
            "GROK_SUPPORT_GUILD_ID": "",
            "GROK_SUPPORT_FORUM_CHANNEL_IDS": "",
        }
        with mock.patch.dict(os.environ, env, clear=False):
            settings = get_settings()
        self.assertEqual(settings.grok_support_guild_id, DEFAULT_GROK_SUPPORT_GUILD_ID)
        self.assertEqual(
            settings.grok_support_forum_channel_ids, DEFAULT_GROK_SUPPORT_FORUM_CHANNEL_IDS
        )

    def test_optional_overrides(self) -> None:
        env = {
            "GROK_SUPPORT_GUILD_ID": "111",
            "GROK_SUPPORT_FORUM_CHANNEL_IDS": "222, 333",
        }
        with mock.patch.dict(os.environ, env, clear=False):
            settings = get_settings()
        self.assertEqual(settings.grok_support_guild_id, "111")
        self.assertEqual(settings.grok_support_forum_channel_ids, ("222", "333"))

    def test_listener_disabled_when_any_required_value_missing(self) -> None:
        self.assertFalse(support_listener_configured(_settings(grok_support_webhook_url="")))
        self.assertFalse(support_listener_configured(_settings(grok_support_webhook_secret="")))
        self.assertFalse(support_listener_configured(_settings(discord_bot_token="")))
        self.assertTrue(support_listener_configured(_settings()))

    def test_start_support_listener_noop_without_env(self) -> None:
        async def _run() -> None:
            task = start_support_listener(_settings(grok_support_webhook_url=""))
            self.assertIsNone(task)
            task = start_support_listener(_settings(grok_support_webhook_secret=""))
            self.assertIsNone(task)
            task = start_support_listener(_settings(discord_bot_token=""))
            self.assertIsNone(task)

        asyncio.run(_run())


class PayloadAndFilterTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.webhook_bodies: list[dict[str, Any]] = []
        self.channel_lookups = 0

        async def handler(request: httpx.Request) -> httpx.Response:
            if request.url.host == "hooks.example.test":
                self.webhook_bodies.append(json.loads(request.content.decode("utf-8")))
                self.last_webhook_headers = request.headers
                return httpx.Response(204)
            if request.url.path.startswith("/api/v10/channels/"):
                self.channel_lookups += 1
                channel_id = request.url.path.rsplit("/", 1)[-1]
                if channel_id == THREAD_ID:
                    return _json_response(
                        200,
                        {
                            "id": THREAD_ID,
                            "guild_id": GUILD_ID,
                            "parent_id": BUG_FORUM_ID,
                            "name": "Pre-existing bug",
                            "type": 11,
                        },
                    )
                if channel_id == "999000111":
                    return _json_response(
                        200,
                        {
                            "id": "999000111",
                            "guild_id": GUILD_ID,
                            "parent_id": "000111222",
                            "name": "not-support",
                            "type": 11,
                        },
                    )
                return httpx.Response(404, json={"message": "Unknown Channel"})
            return httpx.Response(500, json={"error": "unexpected"})

        self.transport = RecordingTransport(handler)
        self.http = httpx.AsyncClient(transport=self.transport)
        self.forwarder = SupportEventForwarder(_settings(), http_client=self.http)
        self.last_webhook_headers = httpx.Headers()

    async def asyncTearDown(self) -> None:
        await self.http.aclose()

    async def test_thread_create_payload(self) -> None:
        await self.forwarder.handle_dispatch(
            "THREAD_CREATE",
            {
                "id": THREAD_ID,
                "guild_id": GUILD_ID,
                "parent_id": BUG_FORUM_ID,
                "name": "Search is broken",
                "owner_id": "42",
                "last_message_id": MESSAGE_ID,
                "thread_metadata": {"create_timestamp": "2026-12-28T12:00:00.000000+00:00"},
            },
        )
        self.assertEqual(len(self.webhook_bodies), 1)
        payload = self.webhook_bodies[0]
        self.assertEqual(payload["event_type"], "THREAD_CREATE")
        self.assertEqual(payload["channel_id"], THREAD_ID)
        self.assertEqual(payload["parent_id"], BUG_FORUM_ID)
        self.assertEqual(payload["thread_id"], THREAD_ID)
        self.assertEqual(payload["thread_name"], "Search is broken")
        self.assertEqual(payload["message_id"], MESSAGE_ID)
        self.assertEqual(payload["author"]["id"], "42")
        self.assertEqual(payload["content"], "")
        self.assertEqual(
            payload["link"],
            discord_message_link(GUILD_ID, THREAD_ID, MESSAGE_ID),
        )
        self.assertEqual(payload["timestamp"], "2026-12-28T12:00:00.000000+00:00")
        self.assertEqual(
            self.last_webhook_headers.get("Authorization"),
            f"Bearer {WEBHOOK_SECRET}",
        )

    async def test_thread_create_without_message_id_uses_thread_link(self) -> None:
        await self.forwarder.handle_dispatch(
            "THREAD_CREATE",
            {
                "id": THREAD_ID,
                "guild_id": GUILD_ID,
                "parent_id": FEATURE_FORUM_ID,
                "name": "Add dark mode",
                "owner_id": "7",
            },
        )
        payload = self.webhook_bodies[0]
        self.assertIsNone(payload["message_id"])
        self.assertEqual(payload["link"], discord_message_link(GUILD_ID, THREAD_ID, None))
        self.assertEqual(payload["parent_id"], FEATURE_FORUM_ID)

    async def test_ignores_other_guild_and_unwatched_parent(self) -> None:
        await self.forwarder.handle_dispatch(
            "THREAD_CREATE",
            {
                "id": THREAD_ID,
                "guild_id": "1",
                "parent_id": BUG_FORUM_ID,
                "name": "nope",
                "owner_id": "42",
            },
        )
        await self.forwarder.handle_dispatch(
            "THREAD_CREATE",
            {
                "id": THREAD_ID,
                "guild_id": GUILD_ID,
                "parent_id": "000",
                "name": "nope",
                "owner_id": "42",
            },
        )
        self.assertEqual(self.webhook_bodies, [])

    async def test_message_create_uses_cached_thread_from_guild_create(self) -> None:
        await self.forwarder.handle_dispatch(
            "GUILD_CREATE",
            {
                "id": GUILD_ID,
                "threads": [
                    {
                        "id": THREAD_ID,
                        "guild_id": GUILD_ID,
                        "parent_id": BUG_FORUM_ID,
                        "name": "Cached thread",
                    }
                ],
            },
        )
        await self.forwarder.handle_dispatch(
            "MESSAGE_CREATE",
            {
                "id": MESSAGE_ID,
                "guild_id": GUILD_ID,
                "channel_id": THREAD_ID,
                "content": "still broken",
                "timestamp": "2026-12-28T13:00:00.000000+00:00",
                "type": 0,
                "author": {
                    "id": "42",
                    "username": "raider",
                    "global_name": "Raider",
                    "bot": False,
                },
                "member": {"nick": "Raid Nick"},
            },
        )
        self.assertEqual(self.channel_lookups, 0)
        payload = self.webhook_bodies[0]
        self.assertEqual(payload["event_type"], "MESSAGE_CREATE")
        self.assertEqual(payload["thread_name"], "Cached thread")
        self.assertEqual(payload["parent_id"], BUG_FORUM_ID)
        self.assertEqual(payload["content"], "still broken")
        self.assertEqual(payload["author"]["username"], "raider")
        self.assertEqual(payload["author"]["global_name"], "Raider")
        self.assertEqual(payload["author"]["display_name"], "Raid Nick")
        self.assertEqual(
            payload["link"],
            f"https://discord.com/channels/{GUILD_ID}/{THREAD_ID}/{MESSAGE_ID}",
        )

    async def test_message_create_rest_fallback_for_preexisting_thread(self) -> None:
        await self.forwarder.handle_dispatch(
            "MESSAGE_CREATE",
            {
                "id": MESSAGE_ID,
                "guild_id": GUILD_ID,
                "channel_id": THREAD_ID,
                "content": "reply in old thread",
                "timestamp": "2026-12-28T14:00:00.000000+00:00",
                "author": {"id": "9", "username": "ops", "global_name": None},
            },
        )
        self.assertEqual(self.channel_lookups, 1)
        self.assertEqual(self.webhook_bodies[0]["thread_name"], "Pre-existing bug")
        self.assertEqual(self.webhook_bodies[0]["parent_id"], BUG_FORUM_ID)

        await self.forwarder.handle_dispatch(
            "MESSAGE_CREATE",
            {
                "id": "3231583519878037525",
                "guild_id": GUILD_ID,
                "channel_id": THREAD_ID,
                "content": "second reply",
                "author": {"id": "9", "username": "ops"},
            },
        )
        self.assertEqual(self.channel_lookups, 1)
        self.assertEqual(len(self.webhook_bodies), 2)

    async def test_negative_cache_skips_repeat_rest_for_non_forum_channels(self) -> None:
        message = {
            "id": MESSAGE_ID,
            "guild_id": GUILD_ID,
            "channel_id": "999000111",
            "content": "general chat",
            "author": {"id": "9", "username": "ops"},
        }
        await self.forwarder.handle_dispatch("MESSAGE_CREATE", message)
        await self.forwarder.handle_dispatch("MESSAGE_CREATE", message)
        self.assertEqual(self.channel_lookups, 1)
        self.assertEqual(self.webhook_bodies, [])

    async def test_ignores_bot_authors_and_webhooks(self) -> None:
        await self.forwarder.handle_dispatch(
            "GUILD_CREATE",
            {
                "id": GUILD_ID,
                "threads": [
                    {
                        "id": THREAD_ID,
                        "parent_id": BUG_FORUM_ID,
                        "name": "Cached thread",
                    }
                ],
            },
        )
        await self.forwarder.handle_dispatch(
            "MESSAGE_CREATE",
            {
                "id": MESSAGE_ID,
                "guild_id": GUILD_ID,
                "channel_id": THREAD_ID,
                "content": "bot says hi",
                "author": {"id": "1", "username": "bot", "bot": True},
            },
        )
        await self.forwarder.handle_dispatch(
            "MESSAGE_CREATE",
            {
                "id": MESSAGE_ID,
                "guild_id": GUILD_ID,
                "channel_id": THREAD_ID,
                "content": "hook",
                "webhook_id": "555",
                "author": {"id": "1", "username": "hook"},
            },
        )
        self.assertEqual(self.webhook_bodies, [])

    async def test_thread_update_refreshes_cached_name(self) -> None:
        await self.forwarder.handle_dispatch(
            "THREAD_CREATE",
            {
                "id": THREAD_ID,
                "guild_id": GUILD_ID,
                "parent_id": BUG_FORUM_ID,
                "name": "Old title",
                "owner_id": "42",
            },
        )
        await self.forwarder.handle_dispatch(
            "THREAD_UPDATE",
            {
                "id": THREAD_ID,
                "guild_id": GUILD_ID,
                "parent_id": BUG_FORUM_ID,
                "name": "New title",
            },
        )
        await self.forwarder.handle_dispatch(
            "MESSAGE_CREATE",
            {
                "id": MESSAGE_ID,
                "guild_id": GUILD_ID,
                "channel_id": THREAD_ID,
                "content": "rename check",
                "author": {"id": "42", "username": "raider"},
            },
        )
        self.assertEqual(self.webhook_bodies[-1]["thread_name"], "New title")


class WebhookResilienceTests(unittest.IsolatedAsyncioTestCase):
    async def test_retries_transient_5xx_then_succeeds(self) -> None:
        attempts = {"n": 0}

        async def handler(request: httpx.Request) -> httpx.Response:
            attempts["n"] += 1
            if attempts["n"] < 3:
                return httpx.Response(503, json={"error": "unavailable"})
            return httpx.Response(200, json={"ok": True})

        http = httpx.AsyncClient(transport=RecordingTransport(handler))
        forwarder = SupportEventForwarder(_settings(), http_client=http)
        with mock.patch("src.grok_support.asyncio.sleep", new=mock.AsyncMock()):
            await forwarder.post_webhook({"event_type": "MESSAGE_CREATE", "thread_id": THREAD_ID})
        self.assertEqual(attempts["n"], 3)
        await http.aclose()

    async def test_logs_client_error_without_raising(self) -> None:
        async def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(401, json={"error": "nope"})

        http = httpx.AsyncClient(transport=RecordingTransport(handler))
        forwarder = SupportEventForwarder(_settings(), http_client=http)
        await forwarder.post_webhook({"event_type": "THREAD_CREATE", "thread_id": THREAD_ID})
        await http.aclose()

    async def test_network_error_does_not_raise(self) -> None:
        async def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("boom", request=request)

        http = httpx.AsyncClient(transport=RecordingTransport(handler))
        forwarder = SupportEventForwarder(_settings(), http_client=http)
        with mock.patch("src.grok_support.asyncio.sleep", new=mock.AsyncMock()):
            await forwarder.post_webhook({"event_type": "MESSAGE_CREATE", "thread_id": THREAD_ID})
        await http.aclose()


class HangingGateway:
    instances: ClassVar[list[HangingGateway]] = []

    def __init__(self, token: str, **kwargs: Any) -> None:
        self.token = token
        self.kwargs = kwargs
        self.closed = False
        HangingGateway.instances.append(self)

    async def run(self) -> None:
        await asyncio.Event().wait()

    async def aclose(self) -> None:
        self.closed = True


class LifespanTests(unittest.TestCase):
    def setUp(self) -> None:
        HangingGateway.instances = []

    def test_lifespan_noop_when_unconfigured(self) -> None:
        env = {
            "GROK_SUPPORT_WEBHOOK_URL": "",
            "GROK_SUPPORT_WEBHOOK_SECRET": "",
            "DISCORD_BOT_TOKEN": "",
        }
        with mock.patch.dict(os.environ, env, clear=False):
            app = create_app()
            with TestClient(app) as client:
                response = client.get("/metrics")
                self.assertEqual(response.status_code, 200)
        self.assertEqual(HangingGateway.instances, [])

    def test_lifespan_starts_and_cancels_listener(self) -> None:
        env = {
            "GROK_SUPPORT_WEBHOOK_URL": WEBHOOK_URL,
            "GROK_SUPPORT_WEBHOOK_SECRET": WEBHOOK_SECRET,
            "DISCORD_BOT_TOKEN": BOT_TOKEN,
        }
        with (
            mock.patch.dict(os.environ, env, clear=False),
            mock.patch("src.grok_support.DiscordGatewayClient", HangingGateway),
        ):
            app = create_app()
            with TestClient(app) as client:
                response = client.get("/metrics")
                self.assertEqual(response.status_code, 200)
                self.assertEqual(len(HangingGateway.instances), 1)
                self.assertEqual(HangingGateway.instances[0].token, BOT_TOKEN)
            self.assertTrue(HangingGateway.instances[0].closed)

    def test_lifespan_start_failure_does_not_block_app(self) -> None:
        env = {
            "GROK_SUPPORT_WEBHOOK_URL": WEBHOOK_URL,
            "GROK_SUPPORT_WEBHOOK_SECRET": WEBHOOK_SECRET,
            "DISCORD_BOT_TOKEN": BOT_TOKEN,
        }
        with (
            mock.patch.dict(os.environ, env, clear=False),
            mock.patch(
                "src.app_factory.start_support_listener",
                side_effect=RuntimeError("listener boom"),
            ),
        ):
            app = create_app()
            with TestClient(app) as client:
                response = client.get("/metrics")
                self.assertEqual(response.status_code, 200)
