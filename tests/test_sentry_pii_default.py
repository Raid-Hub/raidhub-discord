from __future__ import annotations

import os
import unittest
from unittest import mock

from src.config import get_settings


class SentryPiiDefaultTests(unittest.TestCase):
    def test_pii_is_off_unless_explicitly_enabled(self) -> None:
        with mock.patch.dict(os.environ, clear=False):
            os.environ.pop("SENTRY_SEND_DEFAULT_PII", None)
            self.assertFalse(get_settings().sentry_send_default_pii)

    def test_pii_can_be_enabled_explicitly(self) -> None:
        with mock.patch.dict(os.environ, {"SENTRY_SEND_DEFAULT_PII": "true"}):
            self.assertTrue(get_settings().sentry_send_default_pii)
