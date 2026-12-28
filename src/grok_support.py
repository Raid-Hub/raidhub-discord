"""Forward watched Discord support-forum events to the Grok support webhook."""

from __future__ import annotations

import asyncio
import os
from collections import OrderedDict
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import httpx

from .config import Settings
from .discord_gateway import DISCORD_API_BASE, SUPPORT_INTENTS, DiscordGatewayClient
from .log import grok_support

WEBHOOK_TIMEOUT_SECONDS = 10.0
WEBHOOK_MAX_ATTEMPTS = 3
THREAD_CACHE_MAX = 2048

# DEFAULT and REPLY. Other types are system / starter-link messages.
FORWARDABLE_MESSAGE_TYPES = frozenset({0, 19})


@dataclass(frozen=True)
class ThreadRecord:
    parent_id: str | None
    name: str | None
    watched: bool


class BoundedThreadCache:
    """LRU map of thread/channel id -> metadata, including negative lookups."""

    def __init__(self, maxsize: int = THREAD_CACHE_MAX) -> None:
        self._maxsize = maxsize
        self._data: OrderedDict[str, ThreadRecord] = OrderedDict()

    def get(self, key: str) -> ThreadRecord | None:
        record = self._data.get(key)
        if record is None:
            return None
        self._data.move_to_end(key)
        return record

    def put(self, key: str, record: ThreadRecord) -> None:
        self._data[key] = record
        self._data.move_to_end(key)
        while len(self._data) > self._maxsize:
            self._data.popitem(last=False)

    def drop(self, key: str) -> None:
        self._data.pop(key, None)

    def __len__(self) -> int:
        return len(self._data)


def support_listener_configured(settings: Settings) -> bool:
    return bool(
        settings.grok_support_webhook_url
        and settings.grok_support_webhook_secret
        and settings.discord_bot_token
    )


def _as_str(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _now_iso() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def discord_message_link(guild_id: str, thread_id: str, message_id: str | None) -> str:
    if message_id:
        return f"https://discord.com/channels/{guild_id}/{thread_id}/{message_id}"
    return f"https://discord.com/channels/{guild_id}/{thread_id}"


def author_from_user(
    user: dict[str, Any] | None,
    *,
    member: dict[str, Any] | None = None,
    fallback_id: str | None = None,
) -> dict[str, Any]:
    user = user or {}
    member = member or {}
    user_id = _as_str(user.get("id")) or fallback_id
    username = user.get("username")
    global_name = user.get("global_name")
    nick = member.get("nick") if isinstance(member, dict) else None
    display_name = nick or global_name or username
    return {
        "id": user_id,
        "username": username if isinstance(username, str) else None,
        "global_name": global_name if isinstance(global_name, str) else None,
        "display_name": display_name if isinstance(display_name, str) else None,
    }


def build_support_payload(
    *,
    event_type: str,
    guild_id: str,
    channel_id: str,
    parent_id: str,
    thread_id: str,
    thread_name: str | None,
    message_id: str | None,
    author: dict[str, Any],
    content: str,
    timestamp: str,
) -> dict[str, Any]:
    return {
        "event_type": event_type,
        "channel_id": channel_id,
        "parent_id": parent_id,
        "thread_id": thread_id,
        "thread_name": thread_name,
        "message_id": message_id,
        "author": author,
        "content": content,
        "link": discord_message_link(guild_id, thread_id, message_id),
        "timestamp": timestamp,
    }


class SupportEventForwarder:
    def __init__(
        self,
        settings: Settings,
        *,
        http_client: httpx.AsyncClient | None = None,
        cache: BoundedThreadCache | None = None,
    ) -> None:
        self._settings = settings
        self._guild_id = settings.grok_support_guild_id
        self._watched_parents = frozenset(settings.grok_support_forum_channel_ids)
        self._http_client = http_client
        self._owns_http = http_client is None
        self._cache = cache or BoundedThreadCache()
        self._inflight: dict[str, asyncio.Future[ThreadRecord | None]] = {}

    async def aclose(self) -> None:
        if self._owns_http and self._http_client is not None:
            await self._http_client.aclose()
            self._http_client = None

    async def handle_dispatch(self, event_name: str, data: dict[str, Any]) -> None:
        if event_name == "GUILD_CREATE":
            self._seed_guild_threads(data)
            return
        if event_name == "THREAD_LIST_SYNC":
            self._seed_thread_list(data)
            return
        if event_name == "THREAD_CREATE":
            await self._handle_thread_create(data)
            return
        if event_name == "THREAD_UPDATE":
            self._remember_channel(data)
            return
        if event_name == "THREAD_DELETE":
            thread_id = _as_str(data.get("id"))
            if thread_id:
                self._cache.drop(thread_id)
            return
        if event_name == "MESSAGE_CREATE":
            await self._handle_message_create(data)

    def _seed_guild_threads(self, data: dict[str, Any]) -> None:
        guild_id = _as_str(data.get("id"))
        if guild_id != self._guild_id:
            return
        threads = data.get("threads")
        if isinstance(threads, list):
            for thread in threads:
                if isinstance(thread, dict):
                    self._remember_channel(thread)

    def _seed_thread_list(self, data: dict[str, Any]) -> None:
        guild_id = _as_str(data.get("guild_id"))
        if guild_id != self._guild_id:
            return
        threads = data.get("threads")
        if isinstance(threads, list):
            for thread in threads:
                if isinstance(thread, dict):
                    self._remember_channel(thread)

    def _remember_channel(self, channel: dict[str, Any]) -> ThreadRecord | None:
        thread_id = _as_str(channel.get("id"))
        if not thread_id:
            return None
        guild_id = _as_str(channel.get("guild_id"))
        if guild_id and guild_id != self._guild_id:
            return None
        parent_id = _as_str(channel.get("parent_id"))
        name = channel.get("name")
        thread_name = name if isinstance(name, str) else None
        watched = bool(parent_id and parent_id in self._watched_parents)
        record = ThreadRecord(parent_id=parent_id, name=thread_name, watched=watched)
        self._cache.put(thread_id, record)
        return record

    async def _handle_thread_create(self, data: dict[str, Any]) -> None:
        guild_id = _as_str(data.get("guild_id"))
        if guild_id != self._guild_id:
            return
        record = self._remember_channel(data)
        if record is None or not record.watched or not record.parent_id:
            return
        thread_id = _as_str(data.get("id"))
        if not thread_id:
            return
        owner_id = _as_str(data.get("owner_id"))
        member = data.get("member") if isinstance(data.get("member"), dict) else None
        user = None
        if isinstance(member, dict) and isinstance(member.get("user"), dict):
            user = member.get("user")
        raw_metadata = data.get("thread_metadata")
        metadata = raw_metadata if isinstance(raw_metadata, dict) else {}
        timestamp = (
            _as_str(metadata.get("create_timestamp"))
            or _as_str(data.get("timestamp"))
            or _now_iso()
        )
        payload = build_support_payload(
            event_type="THREAD_CREATE",
            guild_id=self._guild_id,
            channel_id=thread_id,
            parent_id=record.parent_id,
            thread_id=thread_id,
            thread_name=record.name,
            message_id=_as_str(data.get("last_message_id")),
            author=author_from_user(user, member=member, fallback_id=owner_id),
            content="",
            timestamp=timestamp,
        )
        await self.post_webhook(payload)

    async def _handle_message_create(self, data: dict[str, Any]) -> None:
        guild_id = _as_str(data.get("guild_id"))
        if guild_id != self._guild_id:
            return
        if data.get("webhook_id"):
            return
        raw_author = data.get("author")
        author = raw_author if isinstance(raw_author, dict) else {}
        if author.get("bot") is True:
            return
        message_type = data.get("type", 0)
        if message_type not in FORWARDABLE_MESSAGE_TYPES:
            return
        channel_id = _as_str(data.get("channel_id"))
        if not channel_id:
            return
        record = await self._resolve_thread(channel_id, data)
        if record is None or not record.watched or not record.parent_id:
            return
        message_id = _as_str(data.get("id"))
        member = data.get("member") if isinstance(data.get("member"), dict) else None
        content = data.get("content")
        payload = build_support_payload(
            event_type="MESSAGE_CREATE",
            guild_id=self._guild_id,
            channel_id=channel_id,
            parent_id=record.parent_id,
            thread_id=channel_id,
            thread_name=record.name,
            message_id=message_id,
            author=author_from_user(author, member=member),
            content=content if isinstance(content, str) else "",
            timestamp=_as_str(data.get("timestamp")) or _now_iso(),
        )
        await self.post_webhook(payload)

    async def _resolve_thread(
        self, channel_id: str, message: dict[str, Any]
    ) -> ThreadRecord | None:
        cached = self._cache.get(channel_id)
        if cached is not None:
            return cached
        parent_id = _as_str(message.get("parent_id"))
        if parent_id:
            name = None
            thread_meta = message.get("thread")
            if isinstance(thread_meta, dict) and isinstance(thread_meta.get("name"), str):
                name = thread_meta.get("name")
            record = ThreadRecord(
                parent_id=parent_id,
                name=name,
                watched=parent_id in self._watched_parents,
            )
            self._cache.put(channel_id, record)
            return record
        return await self._lookup_channel(channel_id)

    async def _lookup_channel(self, channel_id: str) -> ThreadRecord | None:
        existing = self._inflight.get(channel_id)
        if existing is not None:
            return await existing
        loop = asyncio.get_running_loop()
        future: asyncio.Future[ThreadRecord | None] = loop.create_future()
        self._inflight[channel_id] = future
        try:
            record = await self._fetch_channel(channel_id)
            future.set_result(record)
            return record
        except Exception as err:  # noqa: BLE001
            future.set_result(None)
            grok_support.warn(
                "GROK_SUPPORT_CHANNEL_LOOKUP_FAILED",
                err,
                {"channel_id": channel_id},
            )
            return None
        finally:
            self._inflight.pop(channel_id, None)

    async def _fetch_channel(self, channel_id: str) -> ThreadRecord | None:
        client = await self._http()
        headers = {
            "Authorization": f"Bot {self._settings.discord_bot_token}",
            "User-Agent": "DiscordBot (https://github.com/Raid-Hub/raidhub-discord, 0.1.0)",
        }
        url = f"{DISCORD_API_BASE}/channels/{channel_id}"
        response = await client.get(url, headers=headers)
        if response.status_code == 429:
            retry_after = _retry_after_seconds(response)
            grok_support.warn(
                "GROK_SUPPORT_CHANNEL_LOOKUP_RATE_LIMITED",
                None,
                {"channel_id": channel_id, "retry_after": retry_after},
            )
            await asyncio.sleep(retry_after)
            response = await client.get(url, headers=headers)
        if response.status_code in {403, 404}:
            record = ThreadRecord(parent_id=None, name=None, watched=False)
            self._cache.put(channel_id, record)
            return record
        if response.status_code >= 400:
            grok_support.warn(
                "GROK_SUPPORT_CHANNEL_LOOKUP_HTTP_ERROR",
                None,
                {"channel_id": channel_id, "status": response.status_code},
            )
            return None
        body = response.json()
        if not isinstance(body, dict):
            return None
        guild_id = _as_str(body.get("guild_id"))
        if guild_id and guild_id != self._guild_id:
            record = ThreadRecord(parent_id=None, name=None, watched=False)
            self._cache.put(channel_id, record)
            return record
        remembered = self._remember_channel(body)
        if remembered is None:
            remembered = ThreadRecord(parent_id=None, name=None, watched=False)
            self._cache.put(channel_id, remembered)
        return remembered

    async def post_webhook(self, payload: dict[str, Any]) -> None:
        url = self._settings.grok_support_webhook_url
        headers = {
            "Authorization": f"Bearer {self._settings.grok_support_webhook_secret}",
            "Content-Type": "application/json",
        }
        client = await self._http()
        last_error: str | None = None
        for attempt in range(1, WEBHOOK_MAX_ATTEMPTS + 1):
            try:
                response = await client.post(
                    url,
                    headers=headers,
                    json=payload,
                    timeout=WEBHOOK_TIMEOUT_SECONDS,
                )
            except httpx.HTTPError as err:
                last_error = type(err).__name__
                grok_support.warn(
                    "GROK_SUPPORT_WEBHOOK_NETWORK_ERROR",
                    err,
                    {
                        "attempt": attempt,
                        "event_type": payload.get("event_type"),
                        "thread_id": payload.get("thread_id"),
                    },
                )
                if attempt < WEBHOOK_MAX_ATTEMPTS:
                    await asyncio.sleep(0.4 * attempt)
                    continue
                return
            if 200 <= response.status_code < 300:
                grok_support.info(
                    "GROK_SUPPORT_WEBHOOK_DELIVERED",
                    {
                        "event_type": payload.get("event_type"),
                        "thread_id": payload.get("thread_id"),
                        "status": response.status_code,
                    },
                )
                return
            last_error = f"status={response.status_code}"
            grok_support.warn(
                "GROK_SUPPORT_WEBHOOK_HTTP_ERROR",
                None,
                {
                    "attempt": attempt,
                    "status": response.status_code,
                    "event_type": payload.get("event_type"),
                    "thread_id": payload.get("thread_id"),
                },
            )
            if response.status_code >= 500 and attempt < WEBHOOK_MAX_ATTEMPTS:
                await asyncio.sleep(0.4 * attempt)
                continue
            return
        if last_error:
            grok_support.warn(
                "GROK_SUPPORT_WEBHOOK_GAVE_UP",
                None,
                {"error": last_error, "event_type": payload.get("event_type")},
            )

    async def _http(self) -> httpx.AsyncClient:
        if self._http_client is None:
            self._http_client = httpx.AsyncClient(timeout=WEBHOOK_TIMEOUT_SECONDS)
            self._owns_http = True
        return self._http_client


def _retry_after_seconds(response: httpx.Response) -> float:
    header = response.headers.get("Retry-After") or response.headers.get("X-RateLimit-Reset-After")
    if header:
        try:
            return min(max(float(header), 0.0), 5.0)
        except ValueError:
            pass
    try:
        body = response.json()
        if isinstance(body, dict) and body.get("retry_after") is not None:
            return min(max(float(body["retry_after"]), 0.0), 5.0)
    except ValueError:
        pass
    return 1.0


def _warn_if_multi_worker() -> None:
    raw = (os.getenv("WEB_CONCURRENCY") or os.getenv("UVICORN_WORKERS") or "").strip()
    if not raw:
        return
    try:
        workers = int(raw)
    except ValueError:
        return
    if workers > 1:
        grok_support.warn(
            "GROK_SUPPORT_MULTI_WORKER",
            None,
            {"workers": workers},
        )


async def run_support_listener(
    settings: Settings,
    *,
    gateway_client: DiscordGatewayClient | None = None,
    forwarder: SupportEventForwarder | None = None,
) -> None:
    """Run until cancelled. Never raises except CancelledError."""
    owns_forwarder = forwarder is None
    owns_gateway = gateway_client is None
    forwarder = forwarder or SupportEventForwarder(settings)
    gateway_client = gateway_client or DiscordGatewayClient(
        settings.discord_bot_token,
        intents=SUPPORT_INTENTS,
        on_dispatch=forwarder.handle_dispatch,
    )
    try:
        await gateway_client.run()
    except asyncio.CancelledError:
        raise
    except Exception as err:  # noqa: BLE001
        grok_support.error("GROK_SUPPORT_LISTENER_CRASHED", err, {})
    finally:
        if owns_gateway:
            await gateway_client.aclose()
        if owns_forwarder:
            await forwarder.aclose()


def start_support_listener(settings: Settings) -> asyncio.Task[None] | None:
    if not support_listener_configured(settings):
        grok_support.info(
            "GROK_SUPPORT_LISTENER_DISABLED",
            {
                "has_webhook_url": bool(settings.grok_support_webhook_url),
                "has_webhook_secret": bool(settings.grok_support_webhook_secret),
                "has_bot_token": bool(settings.discord_bot_token),
            },
        )
        return None
    _warn_if_multi_worker()
    grok_support.info(
        "GROK_SUPPORT_LISTENER_STARTING",
        {
            "guild_id": settings.grok_support_guild_id,
            "forum_channel_count": len(settings.grok_support_forum_channel_ids),
        },
    )
    return asyncio.create_task(run_support_listener(settings), name="grok-support-gateway")


async def stop_support_listener(task: asyncio.Task[None] | None) -> None:
    if task is None:
        return
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    except Exception as err:  # noqa: BLE001
        grok_support.warn("GROK_SUPPORT_LISTENER_STOP_FAILED", err, {})
    grok_support.info("GROK_SUPPORT_LISTENER_STOPPED", {})
