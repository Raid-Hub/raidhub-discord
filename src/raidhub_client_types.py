from enum import StrEnum


class RaidHubEnvelopeCode(StrEnum):
    RAIDHUB_API_UNREACHABLE = "RaidHubApiUnreachable"
    NON_JSON_RESPONSE = "NonJsonResponse"
    RAIDHUB_API_SERVER_ERROR = "RaidHubApiServerError"
    RAIDHUB_API_CLIENT_ERROR = "RaidHubApiClientError"


class RaidHubApiFailure(Exception):
    """Reported to Sentry when the RaidHub API responds in a way the bot cannot handle."""

    def __init__(self, code: RaidHubEnvelopeCode) -> None:
        super().__init__(code.value)
        self.code = code
