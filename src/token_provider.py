from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import httpx


@dataclass(frozen=True)
class AccessToken:
    value: str
    expires_at: float


class ClientCredentialsTokenProvider:
    """
    Fetches and caches an OAuth client-credentials access token from the RaidHub Auth
    service. Concurrent callers share one in-flight ``/token`` request.
    """

    def __init__(
        self,
        auth_url: str,
        client_id: str,
        client_secret: str,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        clock: Callable[[], float] = time.monotonic,
        refresh_skew_seconds: float = 60.0,
        scope: str = "raidhub:read raidhub:bot",
    ) -> None:
        self._token_url = f"{auth_url.rstrip('/')}/token"
        self._client_id = client_id
        self._client_secret = client_secret
        self._scope = scope
        self._transport = transport
        self._clock = clock
        self._refresh_skew_seconds = refresh_skew_seconds
        self._cached: AccessToken | None = None
        self._inflight: asyncio.Task[AccessToken] | None = None

    async def get_token(self) -> str:
        cached = self._cached
        if cached is not None and self._clock() < cached.expires_at - self._refresh_skew_seconds:
            return cached.value
        if self._inflight is None:
            self._inflight = asyncio.ensure_future(self._fetch())
        # Shielded so one caller being cancelled does not cancel the fetch the others await.
        return (await asyncio.shield(self._inflight)).value

    def invalidate(self, rejected_token: str) -> None:
        """
        Drop the cached token after the API rejected it. A no-op when a newer token is
        already cached, so concurrent 401s on the same stale token trigger one refresh.
        """
        if self._cached is not None and self._cached.value == rejected_token:
            self._cached = None

    async def _fetch(self) -> AccessToken:
        try:
            async with httpx.AsyncClient(timeout=15, transport=self._transport) as client:
                response = await client.post(
                    self._token_url,
                    data={"grant_type": "client_credentials", "scope": self._scope},
                    auth=(self._client_id, self._client_secret),
                )
            response.raise_for_status()
            token = self._parse(response.json())
            self._cached = token
            return token
        finally:
            self._inflight = None

    def _parse(self, body: Any) -> AccessToken:
        access_token = body.get("access_token") if isinstance(body, dict) else None
        expires_in = body.get("expires_in") if isinstance(body, dict) else None
        if (
            not isinstance(access_token, str)
            or not access_token
            or isinstance(expires_in, bool)
            or not isinstance(expires_in, (int, float))
            or expires_in <= 0
        ):
            raise ValueError("token response needs a non-empty access_token and positive expires_in")
        return AccessToken(value=access_token, expires_at=self._clock() + expires_in)
