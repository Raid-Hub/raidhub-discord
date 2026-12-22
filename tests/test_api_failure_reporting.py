from __future__ import annotations

import asyncio
import json
import unittest
from typing import Any
from unittest.mock import patch

import httpx
import sentry_sdk
from sentry_sdk.transport import Transport

from src.commands.subscription_helpers import subscription_envelope_error_message
from src.raidhub_client import RaidHubClient

SECRET_TOKEN = "interaction-token-must-not-leak"
SECRET_JWT = "jwt-secret-must-not-leak"


class RecordingTransport(Transport):
    def __init__(self, options: dict[str, Any]) -> None:
        super().__init__(options)
        self.events: list[dict[str, Any]] = []

    def capture_envelope(self, envelope: Any) -> None:
        event = envelope.get_event()
        if event is not None:
            self.events.append(event)


def _client() -> RaidHubClient:
    return RaidHubClient("http://api.test", SECRET_JWT, api_key="api-key-must-not-leak")


def _stub_http(*, status: int = 200, text: str = "", raises: Exception | None = None):
    async def fake_request(self: httpx.AsyncClient, method: str, url: str, **kwargs: Any):
        if raises is not None:
            raise raises
        return httpx.Response(status, text=text, request=httpx.Request(method, url))

    return patch.object(httpx.AsyncClient, "request", fake_request)


class ApiFailureReportingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.transport: RecordingTransport | None = None
        sentry_sdk.init(
            dsn="https://key@o0.ingest.sentry.io/1",
            transport=RecordingTransport,
            default_integrations=False,
        )
        self.transport = sentry_sdk.get_client().transport  # type: ignore[assignment]
        self.addCleanup(sentry_sdk.get_client().close)

    def _request(self, **stub: Any) -> dict[str, Any]:
        with _stub_http(**stub):
            return asyncio.run(
                _client().request_envelope(
                    "GET",
                    "/player/123/basic",
                    discord_context={"userId": "42", "interactionId": "9"},
                )
            )

    def _events(self) -> list[dict[str, Any]]:
        sentry_sdk.flush()
        assert self.transport is not None
        return self.transport.events

    def test_server_error_reaches_sentry_and_user_message_carries_matching_id(self) -> None:
        env = self._request(status=503, text="upstream down")

        events = self._events()
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["tags"]["error_id"], env["errorId"])
        self.assertIn(env["errorId"], subscription_envelope_error_message(env))

    def test_unreachable_api_reaches_sentry_with_matching_id(self) -> None:
        env = self._request(raises=httpx.ConnectError("connection refused"))

        events = self._events()
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["tags"]["error_id"], env["errorId"])
        self.assertIn(env["errorId"], subscription_envelope_error_message(env))

    def test_non_json_success_and_unexpected_client_error_are_reported(self) -> None:
        ok = self._request(status=200, text="<html>")
        bad = self._request(status=404, text="Cannot GET")

        ids = {e["tags"]["error_id"] for e in self._events()}
        self.assertEqual(ids, {ok["errorId"], bad["errorId"]})

    def test_api_reported_business_error_is_not_sent_to_sentry(self) -> None:
        env = self._request(
            status=403,
            text=json.dumps(
                {"success": False, "code": "InsufficientPermissionsError", "error": {}}
            ),
        )

        self.assertEqual(self._events(), [])
        self.assertNotIn("errorId", env)
        self.assertNotIn("Error ID", subscription_envelope_error_message(env))

    def test_event_carries_no_credentials_or_discord_user_data(self) -> None:
        with sentry_sdk.new_scope() as scope:
            scope.set_user({"id": "42", "ip_address": "1.2.3.4"})
            scope.set_extra("interaction_token", SECRET_TOKEN)
            sentry_sdk.add_breadcrumb(message=SECRET_TOKEN)
            self._request(status=503, text="down")

        payload = json.dumps(self._events()[0])
        for secret in (SECRET_TOKEN, SECRET_JWT, "api-key-must-not-leak", "1.2.3.4"):
            self.assertNotIn(secret, payload)
        self.assertNotIn("user", self._events()[0])

    def test_user_message_without_sentry_still_carries_an_id(self) -> None:
        sentry_sdk.get_client().close()
        sentry_sdk.init()
        env = self._request(status=503, text="down")

        self.assertRegex(env["errorId"], r"^[0-9a-f]{8}$")
        self.assertIn(env["errorId"], subscription_envelope_error_message(env))


if __name__ == "__main__":
    unittest.main()
