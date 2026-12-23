from __future__ import annotations

import gzip
import http.server
import json
import os
import threading
import unittest
from typing import Any
from unittest import mock

import sentry_sdk
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.config import get_settings
from src.sentry_init import init_sentry


class SentryPiiDefaultTests(unittest.TestCase):
    def test_pii_is_off_unless_explicitly_enabled(self) -> None:
        with mock.patch.dict(os.environ, clear=False):
            os.environ.pop("SENTRY_SEND_DEFAULT_PII", None)
            self.assertFalse(get_settings().sentry_send_default_pii)

    def test_pii_can_be_enabled_explicitly(self) -> None:
        with mock.patch.dict(os.environ, {"SENTRY_SEND_DEFAULT_PII": "true"}):
            self.assertTrue(get_settings().sentry_send_default_pii)


class IngestHandler(http.server.BaseHTTPRequestHandler):
    events: list[dict[str, Any]]

    def do_POST(self) -> None:
        body = self.rfile.read(int(self.headers["Content-Length"]))
        if self.headers.get("Content-Encoding") == "gzip":
            body = gzip.decompress(body)
        for line in body.split(b"\n")[1:]:
            try:
                item = json.loads(line)
            except ValueError:
                continue
            if isinstance(item, dict) and "exception" in item:
                self.events.append(item)
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"{}")

    def log_message(self, *args: Any) -> None:
        pass


class SentryClientIpScrubbingTests(unittest.TestCase):
    CLIENT_IP = "203.0.113.9"

    def _capture_event(self, pii: bool) -> dict[str, Any]:
        events: list[dict[str, Any]] = []
        handler = type("Handler", (IngestHandler,), {"events": events})
        server = http.server.HTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        env = {
            "SENTRY_DSN": f"http://key@127.0.0.1:{server.server_port}/1",
            "SENTRY_SEND_DEFAULT_PII": "true" if pii else "false",
            "SENTRY_TRACES_SAMPLE_RATE": "0",
        }
        with mock.patch.dict(os.environ, env):
            init_sentry(get_settings())
        self.addCleanup(sentry_sdk.get_client().close)

        app = FastAPI()

        @app.get("/boom")
        def boom() -> None:
            raise RuntimeError("boom")

        client = TestClient(app, client=(self.CLIENT_IP, 1234), raise_server_exceptions=False)
        client.get(
            "/boom",
            headers={
                "X-Forwarded-For": self.CLIENT_IP,
                "X-Real-IP": self.CLIENT_IP,
                "CF-Connecting-IP": self.CLIENT_IP,
                "Authorization": "Bearer secret-token",
            },
        )
        sentry_sdk.flush(5)
        self.assertEqual(len(events), 1)
        return events[0]

    def test_client_ip_does_not_reach_sentry_by_default(self) -> None:
        event = self._capture_event(pii=False)
        self.assertNotIn(self.CLIENT_IP, json.dumps(event))

    def test_client_ip_headers_are_sent_when_pii_is_enabled(self) -> None:
        event = self._capture_event(pii=True)
        self.assertEqual(event["request"]["headers"]["x-forwarded-for"], self.CLIENT_IP)
