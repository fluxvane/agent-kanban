"""Optional Sentry: off unless SENTRY_DSN is set; never talks to a real SDK."""

import builtins
import os
import sys
import unittest
from types import SimpleNamespace

from agent_kanban.server import sentry_init

_DSN = "https://public@example.invalid/1"
_KEYS = ("SENTRY_DSN", "SENTRY_ENVIRONMENT", "SENTRY_TRACES_SAMPLE_RATE", "SENTRY_RELEASE")


class TestSentryInit(unittest.TestCase):
    def setUp(self):
        self._env = {k: os.environ.get(k) for k in _KEYS}
        for k in _KEYS:
            os.environ.pop(k, None)
        self._sdk = sys.modules.get("sentry_sdk")
        sentry_init._client = None

    def tearDown(self):
        for k, v in self._env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        if self._sdk is None:
            sys.modules.pop("sentry_sdk", None)
        else:
            sys.modules["sentry_sdk"] = self._sdk
        sentry_init._client = None

    def test_no_dsn_is_off(self):
        self.assertFalse(sentry_init.init())
        sentry_init.capture(RuntimeError("ignored"))
        self.assertFalse(sentry_init.enabled())

    def test_missing_sdk_is_off(self):
        os.environ["SENTRY_DSN"] = _DSN
        sys.modules.pop("sentry_sdk", None)
        real = builtins.__import__

        def blocked(name, *args, **kwargs):
            if name == "sentry_sdk":
                raise ImportError("sentry-sdk is not installed")
            return real(name, *args, **kwargs)

        builtins.__import__ = blocked
        try:
            self.assertFalse(sentry_init.init())
        finally:
            builtins.__import__ = real
        self.assertFalse(sentry_init.enabled())

    def test_fake_sdk_init_capture_and_idempotent(self):
        os.environ["SENTRY_DSN"] = _DSN
        calls = []

        def init(**kwargs):
            calls.append(kwargs)

        captured = []
        fake = SimpleNamespace(init=init, capture_exception=captured.append)
        sys.modules["sentry_sdk"] = fake

        self.assertTrue(sentry_init.init())
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["dsn"], _DSN)
        self.assertIs(calls[0]["send_default_pii"], True)
        self.assertIs(calls[0]["include_local_variables"], False)
        self.assertEqual(calls[0]["max_request_body_size"], "never")
        self.assertIs(calls[0]["before_send"], sentry_init._scrub_event)
        self.assertEqual(calls[0]["traces_sample_rate"], 0.1)
        self.assertTrue(calls[0]["release"].startswith("agent-kanban@"))
        self.assertTrue(sentry_init.enabled())

        err = RuntimeError("boom")
        sentry_init.capture(err)
        self.assertEqual(captured, [err])

        self.assertTrue(sentry_init.init())
        self.assertEqual(len(calls), 1)

    def test_bogus_sample_rate_falls_back(self):
        os.environ["SENTRY_DSN"] = _DSN
        os.environ["SENTRY_TRACES_SAMPLE_RATE"] = "bogus"
        calls = []
        fake = SimpleNamespace(init=lambda **kwargs: calls.append(kwargs), capture_exception=lambda exc: None)
        sys.modules["sentry_sdk"] = fake
        self.assertTrue(sentry_init.init())
        self.assertEqual(calls[0]["traces_sample_rate"], 0.1)

    def test_scrub_event_redacts_request_credentials(self):
        event = {
            "request": {
                "headers": {
                    "Authorization": "Bearer tok",
                    "Cookie": "sid=abc",
                    "X-Api-Key": "k",
                    "Accept": "application/json",
                },
                "cookies": {"sid": "abc"},
                "data": {"password": "hunter2"},
                "url": "http://x/",
            },
            "exception": {"values": []},
        }
        out = sentry_init._scrub_event(event, {})
        headers = out["request"]["headers"]
        self.assertEqual(headers["Authorization"], "[redacted]")
        self.assertEqual(headers["Cookie"], "[redacted]")
        self.assertEqual(headers["X-Api-Key"], "[redacted]")
        self.assertEqual(headers["Accept"], "application/json")
        self.assertNotIn("cookies", out["request"])
        self.assertNotIn("data", out["request"])
        self.assertEqual(out["request"]["url"], "http://x/")

    def test_scrub_event_tolerates_missing_request(self):
        self.assertEqual(sentry_init._scrub_event({"event_id": "1"}, {}), {"event_id": "1"})
        event = {"request": {"headers": "not-a-dict", "data": "x"}}
        out = sentry_init._scrub_event(event, {})
        self.assertEqual(out["request"]["headers"], "not-a-dict")
        self.assertNotIn("data", out["request"])


if __name__ == "__main__":
    unittest.main()
