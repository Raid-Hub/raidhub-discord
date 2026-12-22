"""
Structured logging aligned with RaidHub-Services (Go) and RaidHub-API (TypeScript).

Format: ``{RFC3339Nano} [{LEVEL}][{prefix}] -- {LOG_KEY}`` or with fields:
``... {LOG_KEY} >> field=value ...`` (keys sorted, logfmt-style quoting).
"""

from __future__ import annotations

import json
import os
import sys
import uuid
from datetime import UTC, datetime
from typing import Any, TextIO

import sentry_sdk

_LOG_LEVEL_PRIORITY = {"debug": 0, "info": 1, "warn": 2, "error": 3}

_LEVEL_DEBUG = "DEBUG"
_LEVEL_INFO = "INFO"
_LEVEL_WARN = "WARN"
_LEVEL_ERROR = "ERROR"
_LEVEL_FATAL = "FATAL"


def _env_log_level() -> str:
    raw = (os.getenv("LOG_LEVEL") or "info").strip().lower()
    return raw if raw in _LOG_LEVEL_PRIORITY else "info"


def _should_log(level: str) -> bool:
    current = _LOG_LEVEL_PRIORITY.get(_env_log_level(), 1)
    return _LOG_LEVEL_PRIORITY.get(level.lower(), 1) >= current


def _format_logfmt_key(key: str) -> str:
    if key.startswith("$"):
        return key[1:]
    return key


def _format_logfmt_value(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (str, int, float)):
        s = str(value)
    elif isinstance(value, (dict, list, tuple)):
        s = json.dumps(value, separators=(",", ":"), default=str)
    else:
        s = str(value)

    needs_quoting = any(r <= " " or r in "=\"\\" for r in s)
    if needs_quoting:
        return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'
    return s


def _timestamp_utc() -> str:
    # Match Go RFC3339Nano-style UTC (microsecond precision; Python has no true ns in datetime).
    return (
        datetime.now(UTC)
        .isoformat(timespec="microseconds")
        .replace("+00:00", "Z")
    )


class Logger:
    """Namespaced logger; construct only via ``src.log`` (``ingress``, ``raidhub_api``, …)."""

    def __init__(self, prefix: str) -> None:
        self.prefix = prefix

    def _emit(self, level: str, stream: TextIO, key: str, fields: dict[str, Any]) -> None:
        ts = _timestamp_utc()
        prefix = f"{ts} [{level}][{self.prefix}] -- "
        if not fields:
            line = f"{prefix}{key}\n"
        else:
            parts = [f"{_format_logfmt_key(k)}={_format_logfmt_value(fields[k])}" for k in sorted(fields)]
            line = f"{prefix}{key} >> " + " ".join(parts) + "\n"
        stream.write(line)
        stream.flush()

    def _capture_sentry(
        self, *, log_key: str, err: BaseException, fields: dict[str, Any], error_id: str
    ) -> None:
        if not sentry_sdk.get_client().is_active():
            return
        with sentry_sdk.isolation_scope() as isolation, sentry_sdk.new_scope() as scope:
            # Drop the inherited request, user, and breadcrumbs so an interaction payload
            # (user ids, interaction token) cannot ride along on the event.
            isolation.clear()
            scope.clear()
            scope.set_tag("error_id", error_id)
            scope.set_tag("logger", self.prefix)
            scope.set_tag("log_key", log_key)
            for k, v in fields.items():
                if k.startswith("$"):
                    scope.set_tag(k[1:], str(v))
                else:
                    scope.set_extra(k, v)
            sentry_sdk.capture_exception(err)

    def debug(self, key: str, fields: dict[str, Any] | None = None) -> None:
        if not _should_log("debug"):
            return
        self._emit(_LEVEL_DEBUG, sys.stdout, key, dict(fields or {}))

    def info(self, key: str, fields: dict[str, Any] | None = None) -> None:
        if not _should_log("info"):
            return
        self._emit(_LEVEL_INFO, sys.stdout, key, dict(fields or {}))

    def warn(self, key: str, err: BaseException | None, fields: dict[str, Any] | None = None) -> None:
        if not _should_log("warn"):
            return
        merged = dict(fields or {})
        merged["error"] = str(err) if err else "<nil>"
        self._emit(_LEVEL_WARN, sys.stderr, key, merged)

    def error(self, key: str, err: BaseException, fields: dict[str, Any] | None = None) -> str:
        """Log and report to Sentry; returns the short error id shown to users and tagged on the event."""
        error_id = uuid.uuid4().hex[:8]
        merged = dict(fields or {})
        merged["error"] = str(err)
        merged["error_id"] = error_id
        if _should_log("error"):
            self._emit(_LEVEL_ERROR, sys.stderr, key, merged)
        self._capture_sentry(log_key=key, err=err, fields=merged, error_id=error_id)
        return error_id

    def fatal(self, key: str, err: BaseException | None, fields: dict[str, Any] | None = None) -> None:
        merged = dict(fields or {})
        merged["error"] = str(err) if err else "<nil>"
        self._emit(_LEVEL_FATAL, sys.stderr, key, merged)
        raise SystemExit(1)
