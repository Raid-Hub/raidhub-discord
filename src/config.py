from __future__ import annotations

import os
from dataclasses import dataclass
from enum import StrEnum

from dotenv import load_dotenv

load_dotenv()


class AuthMode(StrEnum):
    LEGACY_JWT = "legacy_jwt"
    CLIENT_CREDENTIALS = "client_credentials"


@dataclass(frozen=True)
class Settings:
    port: int
    discord_public_key: str
    discord_application_id: str
    discord_bot_token: str
    discord_guild_id: str
    discord_sync_dry_run: bool
    raidhub_api_base_url: str
    raidhub_api_key: str
    raidhub_jwt_secret: str
    raidhub_auth_mode: AuthMode
    auth_url: str
    auth_client_id: str
    auth_client_secret: str
    sentry_dsn: str
    sentry_environment: str
    sentry_release: str
    sentry_send_default_pii: bool
    sentry_traces_sample_rate: float
    grok_support_webhook_url: str
    grok_support_webhook_secret: str
    grok_support_guild_id: str
    grok_support_forum_channel_ids: tuple[str, ...]


DEFAULT_GROK_SUPPORT_GUILD_ID = "1073017226988376235"
DEFAULT_GROK_SUPPORT_FORUM_CHANNEL_IDS = (
    "1131583519878037524",  # #bug-reports
    "1131582720217194506",  # #feature-requests
)


def _parse_id_list(raw: str, default: tuple[str, ...]) -> tuple[str, ...]:
    text = raw.strip()
    if not text:
        return default
    parsed = tuple(part.strip() for part in text.split(",") if part.strip())
    return parsed or default


def get_settings() -> Settings:
    return Settings(
        port=int(os.getenv("PORT", "8787")),
        discord_public_key=os.getenv("DISCORD_PUBLIC_KEY", "").strip(),
        discord_application_id=os.getenv("DISCORD_APPLICATION_ID", "").strip(),
        discord_bot_token=os.getenv("DISCORD_BOT_TOKEN", "").strip(),
        discord_guild_id=os.getenv("DISCORD_GUILD_ID", "").strip(),
        discord_sync_dry_run=os.getenv("DISCORD_SYNC_DRY_RUN", "false").strip().lower() == "true",
        raidhub_api_base_url=os.getenv("RAIDHUB_API_BASE_URL", "http://localhost:8000").strip(),
        raidhub_api_key=os.getenv("RAIDHUB_API_KEY", "").strip(),
        raidhub_jwt_secret=os.getenv("RAIDHUB_JWT_SECRET", "").strip(),
        raidhub_auth_mode=AuthMode(
            os.getenv("RAIDHUB_AUTH_MODE", AuthMode.LEGACY_JWT.value).strip().lower()
        ),
        auth_url=os.getenv("AUTH_URL", "").strip(),
        auth_client_id=os.getenv("AUTH_CLIENT_ID", "").strip(),
        auth_client_secret=os.getenv("AUTH_CLIENT_SECRET", "").strip(),
        sentry_dsn=os.getenv("SENTRY_DSN", "").strip(),
        sentry_environment=os.getenv("SENTRY_ENVIRONMENT", "development").strip(),
        sentry_release=os.getenv("SENTRY_RELEASE", "").strip(),
        sentry_send_default_pii=os.getenv("SENTRY_SEND_DEFAULT_PII", "false").strip().lower()
        == "true",
        sentry_traces_sample_rate=float(os.getenv("SENTRY_TRACES_SAMPLE_RATE", "0.1").strip()),
        grok_support_webhook_url=os.getenv("GROK_SUPPORT_WEBHOOK_URL", "").strip(),
        grok_support_webhook_secret=os.getenv("GROK_SUPPORT_WEBHOOK_SECRET", "").strip(),
        grok_support_guild_id=os.getenv("GROK_SUPPORT_GUILD_ID", "").strip()
        or DEFAULT_GROK_SUPPORT_GUILD_ID,
        grok_support_forum_channel_ids=_parse_id_list(
            os.getenv("GROK_SUPPORT_FORUM_CHANNEL_IDS", ""),
            DEFAULT_GROK_SUPPORT_FORUM_CHANNEL_IDS,
        ),
    )
