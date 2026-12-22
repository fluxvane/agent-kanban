"""notifications — trigger detection, dedup, config gating, senders."""

import json
import os
import time
import unittest
from unittest import mock

from agent_kanban import config
from agent_kanban import core as k
from agent_kanban.integrations import notify
from tests.helpers import TempDBTestCase


class TestEnabled(TempDBTestCase):
    def tearDown(self):
        os.environ.pop("KANBAN_NOTIFY", None)
        os.environ.pop("KANBAN_SLACK_WEBHOOK_URL", None)
        config._reset_cache()
        super().tearDown()

    def test_disabled_by_default(self):
        self.assertFalse(notify.enabled())

    def test_enabled_via_env(self):
        os.environ["KANBAN_NOTIFY"] = "1"
        self.assertTrue(notify.enabled())
        os.environ["KANBAN_NOTIFY"] = "0"
        self.assertFalse(notify.enabled())

    def test_enabled_via_config_toml(self):
        os.makedirs(config.home(), exist_ok=True)
        with open(os.path.join(config.home(), "config.toml"), "w") as f:
            f.write("[notify]\nenabled = true\n")
        config._reset_cache()
        self.assertTrue(notify.enabled())

    def test_enabled_via_slack_webhook_target(self):
        os.environ["KANBAN_SLACK_WEBHOOK_URL"] = "https://hooks.slack.invalid/x"
        self.assertTrue(notify.enabled())


class TestPoll(TempDBTestCase):
    def setUp(self):
        super().setUp()
        notify._reset()
        self.addCleanup(notify._reset)
        self.sent = []
        patcher = mock.patch.object(notify, "send", lambda title, body: self.sent.append((title, body)))
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_new_owner_task(self):
        notify.poll()  # baseline: nothing pre-existing fires
        k.add_task("decide colors", lane="owner")
        notify.poll()
        self.assertEqual(len(self.sent), 1)
        self.assertIn("decide colors", self.sent[0][1])

    def test_worker_task_not_notified(self):
        notify.poll()
        k.add_task("grind", lane="worker")
        notify.poll()
        self.assertEqual(self.sent, [])

    def test_blocked_task(self):
        t = k.add_task("stuck thing", lane="worker")
        notify.poll()
        k.update(t["id"], "OWNER", status="blocked", note="need creds", blocker_kind="decision")
        notify.poll()
        self.assertEqual(len(self.sent), 1)
        self.assertIn("blocked", self.sent[0][0])

    def test_lease_expired(self):
        t = k.add_task("wip", lane="worker")
        notify.poll()
        k.add_event(t["id"], "SYSTEM", "lease_expired", "agent=W1; last_note=x")
        notify.poll()
        self.assertEqual(len(self.sent), 1)
        self.assertIn("W1", self.sent[0][1])

    def test_dedup_same_kind_task_within_window(self):
        t = k.add_task("flap", lane="worker")
        notify.poll()
        k.add_event(t["id"], "SYSTEM", "lease_expired", "agent=W1")
        notify.poll()
        k.add_event(t["id"], "SYSTEM", "lease_expired", "agent=W1")
        notify.poll()
        self.assertEqual(len(self.sent), 1)

    def test_stale_agent_holding_task(self):
        t = k.add_task("held", lane="worker")
        k.claim("W1", t["id"])
        notify.poll()
        self.assertEqual(self.sent, [])  # fresh heartbeat: not stale yet
        old = time.time() - 2 * 3600
        with k._session(write=True) as c:
            c.execute("UPDATE presence SET last_seen=%s WHERE name='W1'", (old,))
        notify.poll()
        self.assertEqual(len(self.sent), 1)
        self.assertIn("W1", self.sent[0][0] + self.sent[0][1])


class TestSenders(TempDBTestCase):
    def tearDown(self):
        os.environ.pop("KANBAN_SLACK_WEBHOOK_URL", None)
        config._reset_cache()
        super().tearDown()

    def test_macos_osascript_escapes_quotes(self):
        with mock.patch.object(notify.subprocess, "run") as run:
            notify._send_macos('Title "q"', "body")
        args = run.call_args[0][0]
        self.assertEqual(args[0], "osascript")
        script = args[-1]
        self.assertIn('Title \\"q\\"', script)
        self.assertIn("body", script)

    def test_slack_posts_text_json(self):
        seen = {}

        def fake_urlopen(r, **kw):
            seen["r"] = r
            return mock.MagicMock()

        with mock.patch.object(notify.urllib.request, "urlopen", fake_urlopen):
            notify._send_slack("https://hooks.slack.invalid/x", "the title", "the body")
        self.assertEqual(seen["r"].full_url, "https://hooks.slack.invalid/x")
        payload = json.loads(seen["r"].data.decode())
        self.assertIn("the title", payload["text"])
        self.assertIn("the body", payload["text"])

    def test_send_best_effort_on_macos_failure(self):
        # A failing sender must not propagate — the caller (daemon loop) logs and moves on.
        with mock.patch.object(notify.sys, "platform", "darwin"):
            with mock.patch.object(notify, "_send_macos", side_effect=OSError("no osascript")):
                notify.send("t", "b")  # must not raise


if __name__ == "__main__":
    unittest.main()
