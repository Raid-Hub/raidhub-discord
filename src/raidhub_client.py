from __future__ import annotations

import base64
import json as json_codec
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import jwt

from .log import raidhub_api
from .raidhub_client_envelope import normalize_envelope_response
from .raidhub_client_types import RaidHubEnvelopeCode
from .token_provider import ClientCredentialsTokenProvider

DISCORD_AUTH_SCHEME = "Discord"
DISCORD_CONTEXT_HEADER = "x-raidhub-discord-context"


def discord_invocation_context(
    interaction: dict[str, Any],
    *,
    route_id: str,
) -> dict[str, Any]:
    """
    Payload for ``Authorization: Discord <jwt>`` (matches RaidHub API
    ``zDiscordInvocationContext``).
    """
    member = interaction.get("member") or {}
    user = member.get("user") if isinstance(member, dict) else None
    if not user:
        user = interaction.get("user") or {}
    data = interaction.get("data") or {}
    payload: dict[str, Any] = {
        "interactionId": str(interaction.get("id") or ""),
        "commandName": str(data.get("name") or ""),
        "userId": str((user or {}).get("id") or ""),
        "routeId": route_id,
    }
    gid = interaction.get("guild_id")
    cid = interaction.get("channel_id")
    if gid is not None:
        payload["guildId"] = str(gid)
    if cid is not None:
        payload["channelId"] = str(cid)
    return payload


class RaidHubClient:
    """
    Calls the RaidHub API with an API key plus either a short Discord-context JWT signed
    with a shared secret (``jwt_secret``) or a bearer token from ``token_provider``. When
    a token provider is set it takes precedence and the secret is unused.
    """

    def __init__(
        self,
        base_url: str,
        jwt_secret: str,
        *,
        api_key: str = "",
        token_provider: ClientCredentialsTokenProvider | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._jwt_secret = jwt_secret
        self._api_key = api_key
        self._token_provider = token_provider
        self._transport = transport

    def _sign_discord_jwt(self, discord_context: dict[str, Any]) -> str:
        now = datetime.now(tz=UTC)
        payload = {
            **discord_context,
            "iat": int(now.timestamp()),
            "exp": int((now + timedelta(seconds=120)).timestamp()),
        }
        return jwt.encode(payload, self._jwt_secret, algorithm="HS256")

    def _headers(
        self,
        discord_context: dict[str, Any] | None = None,
        *,
        bearer_token: str | None = None,
    ) -> dict[str, str]:
        headers: dict[str, str] = {}
        if self._api_key:
            headers["x-api-key"] = self._api_key
        if bearer_token is not None:
            headers["authorization"] = f"Bearer {bearer_token}"
            if discord_context:
                encoded = json_codec.dumps(discord_context, separators=(",", ":"))
                headers[DISCORD_CONTEXT_HEADER] = (
                    base64.urlsafe_b64encode(encoded.encode()).decode().rstrip("=")
                )
        elif discord_context:
            headers["authorization"] = (
                f"{DISCORD_AUTH_SCHEME} {self._sign_discord_jwt(discord_context)}"
            )
        return headers

    async def _send(
        self,
        method: str,
        path: str,
        *,
        timeout: float,
        params: dict[str, Any] | None = None,
        json: dict[str, Any] | list[Any] | None = None,
        discord_context: dict[str, Any] | None = None,
    ) -> httpx.Response:
        async with httpx.AsyncClient(
            base_url=self._base_url, timeout=timeout, transport=self._transport
        ) as client:
            token = await self._token_provider.get_token() if self._token_provider else None
            response = await client.request(
                method,
                path,
                params=params,
                json=json,
                headers=self._headers(discord_context, bearer_token=token),
            )
            if response.status_code == 401 and self._token_provider and token is not None:
                self._token_provider.invalidate(token)
                token = await self._token_provider.get_token()
                response = await client.request(
                    method,
                    path,
                    params=params,
                    json=json,
                    headers=self._headers(discord_context, bearer_token=token),
                )
            return response

    async def request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        discord_context: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        response = await self._send(
            method, path, timeout=15, params=params, discord_context=discord_context
        )
        response.raise_for_status()
        return response.json()

    async def request_envelope(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json: dict[str, Any] | list[Any] | None = None,
        discord_context: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Normalize RaidHub JSON envelopes and HTTP status without raising on transport/HTTP errors."""
        try:
            response = await self._send(
                method,
                path,
                timeout=30,
                params=params,
                json=json,
                discord_context=discord_context,
            )
        except (httpx.HTTPError, ValueError) as e:
            error_id = raidhub_api.error(
                "RAIDHUB_API_REQUEST_FAILED",
                e,
                {"base_url": self._base_url, "method": method, "path": path},
            )
            return {
                "success": False,
                "code": RaidHubEnvelopeCode.RAIDHUB_API_UNREACHABLE.value,
                "errorId": error_id,
                "error": {
                    "message": str(e),
                    "base_url": self._base_url,
                    "method": method,
                    "path": path,
                },
            }

        try:
            data: Any = response.json()
        except ValueError:
            data = None

        return normalize_envelope_response(
            base_url=self._base_url,
            method=method,
            path=path,
            status=response.status_code,
            response_text=response.text,
            data=data,
        )
