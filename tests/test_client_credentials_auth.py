from __future__ import annotations

import asyncio
import base64
import json
import unittest

import httpx

from src.raidhub_client import RaidHubClient
from src.token_provider import ClientCredentialsTokenProvider

AUTH_URL = "https://auth.example"
API_URL = "https://api.example"


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class FakeAuthServer:
    """Issues numbered tokens (token-1, token-2, ...) and records each /token request."""

    def __init__(self, *, expires_in: int = 900, delay: asyncio.Event | None = None) -> None:
        self.requests: list[httpx.Request] = []
        self.expires_in = expires_in
        self.delay = delay

    async def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.delay is not None:
            await self.delay.wait()
        return httpx.Response(
            200,
            json={
                "access_token": f"token-{len(self.requests)}",
                "token_type": "Bearer",
                "expires_in": self.expires_in,
            },
        )


def make_provider(
    server: FakeAuthServer, clock: FakeClock | None = None
) -> ClientCredentialsTokenProvider:
    return ClientCredentialsTokenProvider(
        AUTH_URL,
        "bot-id",
        "bot-secret",
        transport=httpx.MockTransport(server.handle),
        clock=clock or FakeClock(),
    )


class ClientCredentialsTokenProviderTests(unittest.IsolatedAsyncioTestCase):
    async def test_token_request_uses_basic_auth_and_client_credentials_grant(self) -> None:
        server = FakeAuthServer()
        await make_provider(server).get_token()

        request = server.requests[0]
        self.assertEqual(str(request.url), f"{AUTH_URL}/token")
        expected = base64.b64encode(b"bot-id:bot-secret").decode()
        self.assertEqual(request.headers["authorization"], f"Basic {expected}")
        self.assertEqual(
            request.content, b"grant_type=client_credentials&scope=raidhub%3Aread+raidhub%3Abot"
        )

    async def test_cached_token_is_reused_until_refresh_window(self) -> None:
        server = FakeAuthServer(expires_in=900)
        clock = FakeClock()
        provider = make_provider(server, clock)

        first = await provider.get_token()
        clock.now += 800
        self.assertEqual(await provider.get_token(), first)
        self.assertEqual(len(server.requests), 1)

    async def test_expired_token_is_not_reused(self) -> None:
        server = FakeAuthServer(expires_in=900)
        clock = FakeClock()
        provider = make_provider(server, clock)

        first = await provider.get_token()
        clock.now += 900
        second = await provider.get_token()

        self.assertNotEqual(first, second)
        self.assertEqual(len(server.requests), 2)

    async def test_token_inside_refresh_skew_is_refreshed_before_it_expires(self) -> None:
        server = FakeAuthServer(expires_in=900)
        clock = FakeClock()
        provider = make_provider(server, clock)

        await provider.get_token()
        clock.now += 850
        await provider.get_token()

        self.assertEqual(len(server.requests), 2)

    async def test_concurrent_callers_share_one_token_request(self) -> None:
        release = asyncio.Event()
        server = FakeAuthServer(delay=release)
        provider = make_provider(server)

        pending = [asyncio.create_task(provider.get_token()) for _ in range(10)]
        await asyncio.sleep(0)
        release.set()
        tokens = await asyncio.gather(*pending)

        self.assertEqual(len(server.requests), 1)
        self.assertEqual(set(tokens), {"token-1"})

    async def test_failed_fetch_is_not_cached(self) -> None:
        calls = 0

        async def handle(request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            if calls == 1:
                return httpx.Response(401, json={"error": "invalid_client"})
            return httpx.Response(200, json={"access_token": "ok", "expires_in": 900})

        provider = ClientCredentialsTokenProvider(
            AUTH_URL, "id", "secret", transport=httpx.MockTransport(handle), clock=FakeClock()
        )

        with self.assertRaises(httpx.HTTPStatusError):
            await provider.get_token()
        self.assertEqual(await provider.get_token(), "ok")

    async def test_response_without_expires_in_is_rejected(self) -> None:
        async def handle(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"access_token": "no-expiry"})

        provider = ClientCredentialsTokenProvider(
            AUTH_URL, "id", "secret", transport=httpx.MockTransport(handle), clock=FakeClock()
        )

        with self.assertRaises(ValueError):
            await provider.get_token()


class RaidHubClientBearerTests(unittest.IsolatedAsyncioTestCase):
    def make_client(self, auth: FakeAuthServer, api_handler: httpx.MockTransport) -> RaidHubClient:
        return RaidHubClient(
            API_URL,
            "unused-secret",
            api_key="the-key",
            token_provider=make_provider(auth),
            transport=api_handler,
        )

    async def test_sends_api_key_and_bearer_token(self) -> None:
        seen: list[httpx.Request] = []

        async def api(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(200, json={"success": True})

        client = self.make_client(FakeAuthServer(), httpx.MockTransport(api))
        await client.request_envelope("GET", "/x")

        self.assertEqual(seen[0].headers["x-api-key"], "the-key")
        self.assertEqual(seen[0].headers["authorization"], "Bearer token-1")

    async def test_401_triggers_one_refresh_and_one_retry_with_new_token(self) -> None:
        auth = FakeAuthServer()
        seen: list[str] = []

        async def api(request: httpx.Request) -> httpx.Response:
            seen.append(request.headers["authorization"])
            status = 401 if request.headers["authorization"] == "Bearer token-1" else 200
            return httpx.Response(status, json={"success": status == 200})

        client = self.make_client(auth, httpx.MockTransport(api))
        result = await client.request_envelope("GET", "/x")

        self.assertTrue(result["success"])
        self.assertEqual(seen, ["Bearer token-1", "Bearer token-2"])
        self.assertEqual(len(auth.requests), 2)

    async def test_repeated_401_is_not_retried_more_than_once(self) -> None:
        auth = FakeAuthServer()
        calls = 0

        async def api(request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            return httpx.Response(401, json={"success": False})

        client = self.make_client(auth, httpx.MockTransport(api))
        result = await client.request_envelope("GET", "/x")

        self.assertFalse(result["success"])
        self.assertEqual(calls, 2)
        self.assertEqual(len(auth.requests), 2)

    async def test_concurrent_401s_on_the_same_token_refresh_once(self) -> None:
        auth = FakeAuthServer()

        async def api(request: httpx.Request) -> httpx.Response:
            if request.headers["authorization"] == "Bearer token-1":
                return httpx.Response(401, json={"success": False})
            return httpx.Response(200, json={"success": True})

        client = self.make_client(auth, httpx.MockTransport(api))
        results = await asyncio.gather(*(client.request_envelope("GET", "/x") for _ in range(5)))

        self.assertTrue(all(r["success"] for r in results))
        self.assertEqual(len(auth.requests), 2)

    async def test_token_service_outage_returns_unreachable_envelope(self) -> None:
        async def auth_down(request: httpx.Request) -> httpx.Response:
            return httpx.Response(503)

        async def api(request: httpx.Request) -> httpx.Response:
            raise AssertionError("API must not be called without a token")

        client = RaidHubClient(
            API_URL,
            "",
            token_provider=ClientCredentialsTokenProvider(
                AUTH_URL, "id", "secret", transport=httpx.MockTransport(auth_down)
            ),
            transport=httpx.MockTransport(api),
        )
        result = await client.request_envelope("GET", "/x")

        self.assertFalse(result["success"])
        self.assertEqual(result["code"], "RaidHubApiUnreachable")

    async def test_discord_context_is_sent_in_its_own_header_beside_the_bearer(self) -> None:
        seen: list[httpx.Request] = []

        async def api(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(200, json={"success": True})

        context = {
            "interactionId": "1",
            "commandName": "subscribe",
            "userId": "2",
            "guildId": "3",
            "channelId": "4",
            "routeId": "PUT x",
        }
        client = self.make_client(FakeAuthServer(), httpx.MockTransport(api))
        await client.request_envelope("PUT", "/x", discord_context=context)

        headers = seen[0].headers
        self.assertEqual(headers["authorization"], "Bearer token-1")
        encoded = headers["x-raidhub-discord-context"]
        self.assertNotIn("=", encoded)
        decoded = json.loads(base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)))
        self.assertEqual(decoded, context)

    async def test_no_context_header_without_discord_context(self) -> None:
        seen: list[httpx.Request] = []

        async def api(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(200, json={"success": True})

        client = self.make_client(FakeAuthServer(), httpx.MockTransport(api))
        await client.request_envelope("GET", "/x")

        self.assertNotIn("x-raidhub-discord-context", seen[0].headers)

    async def test_legacy_mode_still_signs_discord_context(self) -> None:
        seen: list[httpx.Request] = []

        async def api(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(200, json={"success": True})

        client = RaidHubClient(
            API_URL, "legacy-secret", api_key="k", transport=httpx.MockTransport(api)
        )
        await client.request_envelope("GET", "/x", discord_context={"userId": "1"})

        self.assertTrue(seen[0].headers["authorization"].startswith("Discord "))
        self.assertNotIn("x-raidhub-discord-context", seen[0].headers)


if __name__ == "__main__":
    unittest.main()
