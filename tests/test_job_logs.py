"""Errors of the notify and merge-poller jobs reach the server's log, and never carry a secret."""

import json
import os
import subprocess
import tempfile
import unittest
import urllib.error
from unittest import mock

from agent_kanban import config
from agent_kanban.integrations import merge_poller, notify
from agent_kanban.server import runtime

HOOK = "https://hooks.slack.com/services/" + "T0/B0/" + "x" * 24
PR = "https://github.com/acme/widgets/pull/42"


class JobLogCase(unittest.TestCase):
    def setUp(self):
        self.home = self.enterContext(tempfile.TemporaryDirectory())
        self.lines = []
        env = {"KANBAN_HOME": self.home, "KANBAN_SLACK_WEBHOOK_URL": HOOK, "LOG_FORMAT": "json"}
        self.enterContext(mock.patch.dict(os.environ, env))
        self.enterContext(mock.patch.object(runtime, "_write_line", self.lines.append))
        self.enterContext(mock.patch.dict(merge_poller._gh, missing=False))
        config._reset_cache()
        self.addCleanup(config._reset_cache)

    def web_log(self):
        try:
            with open(os.path.join(self.home, "web.log")) as f:
                return f.read()
        except FileNotFoundError:
            return None

    def slack_fails(self, error):
        with mock.patch.object(notify.urllib.request, "urlopen", side_effect=error):
            with mock.patch.object(notify.sys, "platform", "linux"):
                notify.send("Task blocked", "#7 private title")

    def gh(self, **kw):
        with mock.patch.object(merge_poller.subprocess, "run", **kw):
            self.assertIsNone(merge_poller._gh_state(PR))


class TestHosted(JobLogCase):
    def test_a_failed_slack_notification_is_a_json_line_without_the_webhook_url(self):
        self.slack_fails(urllib.error.HTTPError(HOOK, 404, "no_service " + HOOK, {}, None))
        self.slack_fails(ValueError(f"unknown url type: {HOOK!r}"))
        self.slack_fails(urllib.error.URLError(TimeoutError("timed out")))
        recs = [json.loads(x) for x in self.lines]
        self.assertEqual([r["error"] for r in recs], ["HTTPError", "ValueError", "TimeoutError"])
        self.assertEqual((recs[0]["level"], recs[0]["channel"], recs[0]["status"]), ("error", "slack", 404))
        for part in ("hooks.slack.com", "x" * 24, "private title"):
            self.assertNotIn(part, "".join(self.lines))
        self.assertIsNone(self.web_log(), "a pod has no use for the file")

    def test_a_failed_check_is_a_json_line_without_tokens(self):
        token = "gh" + "p_" + "a" * 36
        self.gh(return_value=subprocess.CompletedProcess([], 1, "", "x" * 180 + f" bad credentials {token}"))
        [rec] = [json.loads(x) for x in self.lines]
        self.assertEqual((rec["url"], rec["error"], rec["level"]), (PR, "exit 1", "warning"))
        self.assertNotIn("gh" + "p_", self.lines[0])

    def test_a_missing_gh_is_reported_once(self):
        self.gh(side_effect=FileNotFoundError("gh"))
        self.gh(side_effect=FileNotFoundError("gh"))
        self.assertEqual(len(self.lines), 1)
        self.assertIn("gh is not installed", self.lines[0])


class TestLocal(JobLogCase):
    def setUp(self):
        super().setUp()
        os.environ["LOG_FORMAT"] = ""

    def test_the_line_also_goes_to_web_log(self):
        self.slack_fails(TimeoutError())
        self.assertIn("notification failed channel=slack error=TimeoutError", self.lines[0])
        self.assertEqual(self.web_log().count("notification failed channel=slack error=TimeoutError\n"), 1)

    def test_it_is_not_written_twice_when_stdout_is_web_log(self):
        with open(os.path.join(self.home, "web.log"), "a") as out:  # the installed service
            with mock.patch.object(runtime.sys, "stdout", out):
                self.slack_fails(TimeoutError())
        self.assertEqual((len(self.lines), self.web_log()), (1, ""))

    def test_an_unwritable_home_does_not_break_the_job(self):
        with mock.patch.dict(os.environ, {"KANBAN_HOME": os.path.join(self.home, "file", "x")}):
            open(os.path.join(self.home, "file"), "w").close()
            self.slack_fails(TimeoutError())
        self.assertEqual(len(self.lines), 1)


if __name__ == "__main__":
    unittest.main()
