"""Optional Sentry: off unless SENTRY_DSN is set; never talks to a real SDK."""

import builtins
import os
import sys
import unittest
from types import SimpleNamespace

from agent_kanban.server import sentry_init

_DSN = "https://public@example.invalid/1"
_KEYS = ("SENTRY_DSN", "SENTRY_ENVIRONMENT", "SENTRY_TRACES_SAMPLE_RATE", "SENTRY_RELEASE", "SENTRY_LOGS_LEVEL")


def _fake_logger():
    """A sentry_sdk.logger stand-in: records (level, template, attrs) per call."""
    calls = []

    def make(level):
        def send(template, **kwargs):
            calls.append((level, template, kwargs))

        return send

    return SimpleNamespace(
        trace=make("trace"),
        debug=make("debug"),
        info=make("info"),
        warning=make("warning"),
        error=make("error"),
        fatal=make("fatal"),
    ), calls


class TestSentryInit(unittest.TestCase):
    def setUp(self):
        self._env = {k: os.environ.get(k) for k in _KEYS}
        for k in _KEYS:
            os.environ.pop(k, None)
        self._sdk = sys.modules.get("sentry_sdk")
        sentry_init._client = None
        sentry_init._logger = None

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
        sentry_init._logger = None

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


class TestSentryLogs(unittest.TestCase):
    def setUp(self):
        self._env = {k: os.environ.get(k) for k in _KEYS}
        for k in _KEYS:
            os.environ.pop(k, None)
        self._sdk = sys.modules.get("sentry_sdk")
        sentry_init._client = None
        sentry_init._logger = None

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
        sentry_init._logger = None

    def _init_with_fake(self):
        os.environ["SENTRY_DSN"] = _DSN
        init_calls = []
        logger, log_calls = _fake_logger()
        fake = SimpleNamespace(
            init=lambda **kwargs: init_calls.append(kwargs),
            capture_exception=lambda exc: None,
            logger=logger,
        )
        sys.modules["sentry_sdk"] = fake
        self.assertTrue(sentry_init.init())
        return init_calls, log_calls

    def test_init_enables_logs_and_hook(self):
        init_calls, _ = self._init_with_fake()
        self.assertIs(init_calls[0]["enable_logs"], True)
        self.assertIs(init_calls[0]["before_send_log"], sentry_init._scrub_log)

    def test_forward_off_is_noop(self):
        sentry_init.forward("error", "never sent")
        # nothing to assert against but the absence of a crash; with the fake sdk it stays empty:
        init_calls, log_calls = self._init_with_fake()
        sentry_init._client = None  # simulate "off" while the logger global is set
        sentry_init.forward("error", "never sent")
        self.assertEqual(log_calls, [])

    def test_forward_info_ships_with_attributes(self):
        _, log_calls = self._init_with_fake()
        sentry_init.forward("info", "leadership acquired", delay=1.5, count=3, obj={"a": 1})
        self.assertEqual(len(log_calls), 1)
        level, template, attrs = log_calls[0]
        self.assertEqual(level, "info")
        self.assertEqual(template, "leadership acquired")
        self.assertEqual(attrs["delay"], 1.5)
        self.assertEqual(attrs["count"], 3)
        self.assertEqual(attrs["obj"], "{'a': 1}")  # non-scalar stringified

    def test_forward_below_min_level_dropped(self):
        _, log_calls = self._init_with_fake()
        sentry_init.forward("debug", "access", path="/x")  # access lines forward at debug
        self.assertEqual(log_calls, [])
        sentry_init.forward("warning", "kept")
        self.assertEqual(len(log_calls), 1)
        self.assertEqual(log_calls[0][0], "warning")

    def test_forward_debug_ships_when_level_lowered(self):
        os.environ["SENTRY_LOGS_LEVEL"] = "debug"
        _, log_calls = self._init_with_fake()
        sentry_init.forward("debug", "access", path="/x")
        self.assertEqual(len(log_calls), 1)
        self.assertEqual(log_calls[0][0], "debug")

    def test_forward_bogus_level_defaults_info(self):
        _, log_calls = self._init_with_fake()
        sentry_init.forward("not-a-level", "still ships at default gate")
        self.assertEqual(len(log_calls), 1)
        self.assertEqual(log_calls[0][0], "info")  # unknown level falls back to logger.info

    def test_forward_redacts_sensitive_attribute_keys(self):
        _, log_calls = self._init_with_fake()
        sentry_init.forward("info", "m", token="abc", client_secret="x", api_key="k", board="b1")
        attrs = log_calls[0][2]
        self.assertEqual(attrs["token"], "[redacted]")
        self.assertEqual(attrs["client_secret"], "[redacted]")
        self.assertEqual(attrs["api_key"], "[redacted]")
        self.assertEqual(attrs["board"], "b1")

    def test_forward_never_raises(self):
        _, _ = self._init_with_fake()

        def boom(template, **kwargs):
            raise RuntimeError("sdk exploded")

        sentry_init._logger = SimpleNamespace(info=boom)
        sentry_init.forward("info", "must not propagate")  # no exception

    def test_scrub_log_redacts_attributes(self):
        log = {"body": "m", "attributes": {"password": "hunter2", "path": "/x"}}
        out = sentry_init._scrub_log(log, {})
        self.assertEqual(out["attributes"]["password"], "[redacted]")
        self.assertEqual(out["attributes"]["path"], "/x")
        self.assertEqual(sentry_init._scrub_log({"body": "no attrs"}, {}), {"body": "no attrs"})


class TestRuntimeLogBridge(unittest.TestCase):
    """runtime.log()/access() mirror their lines into sentry_init.forward (no-op when off)."""

    def setUp(self):
        self._env = {k: os.environ.get(k) for k in _KEYS + ("LOG_FORMAT",)}
        for k in _KEYS + ("LOG_FORMAT",):
            os.environ.pop(k, None)
        self._sdk = sys.modules.get("sentry_sdk")
        sentry_init._client = None
        sentry_init._logger = None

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
        sentry_init._logger = None

    def _on(self):
        os.environ["SENTRY_DSN"] = _DSN
        logger, log_calls = _fake_logger()
        fake = SimpleNamespace(init=lambda **kwargs: None, capture_exception=lambda exc: None, logger=logger)
        sys.modules["sentry_sdk"] = fake
        self.assertTrue(sentry_init.init())
        return log_calls

    def test_log_line_mirrored(self):
        log_calls = self._on()
        from agent_kanban.server import runtime

        runtime.log("hello-board", task=42)
        self.assertIn(("info", "hello-board", {"task": 42}), log_calls)

    def test_access_line_is_debug_and_gated_by_default(self):
        log_calls = self._on()
        from agent_kanban.server import runtime

        runtime.access("GET", "/api/tasks?secret=1", 200, 3.2, "rid1")
        self.assertEqual(log_calls, [])  # debug < default min level info
        os.environ["SENTRY_LOGS_LEVEL"] = "debug"
        runtime.access("GET", "/api/tasks", 200, 3.2, "rid1")
        self.assertEqual(len(log_calls), 1)
        level, template, attrs = log_calls[0]
        self.assertEqual((level, template), ("debug", "access"))
        self.assertEqual(attrs["path"], "/api/tasks")  # query string never leaves the process
        self.assertEqual(attrs["status"], 200)


if __name__ == "__main__":
    unittest.main()
