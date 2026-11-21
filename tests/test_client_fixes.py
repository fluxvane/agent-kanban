"""The last client findings of the 2026-10-22 review.

* a saved token belongs to the server it was saved for: KANBAN_URL pointing somewhere else must
  not hand the saved credential to that other server
* the mutating commands honour --json (they printed a plain line whatever was asked for)
* a heartbeat for a task that does not exist says so (with the auth off it used to answer "ok")
"""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from agent_kanban import config
from agent_kanban import core as k
from agent_kanban.client import remote
from tests.helpers import TempDBTestCase

ENV = ("KANBAN_HOME", "KANBAN_URL", "KANBAN_TOKEN")


class TestCredentialsStayWithTheirServer(unittest.TestCase):
    """A saved token is a credential for one server; another URL must not receive it."""

    def setUp(self):
        self.home = tempfile.mkdtemp(prefix="ak_creds_")
        self._saved = {v: os.environ.get(v) for v in ENV}
        for v in ENV:
            os.environ.pop(v, None)
        os.environ["KANBAN_HOME"] = self.home
        config._reset_cache()
        self.addCleanup(self._restore)

    def _restore(self):
        for v, old in self._saved.items():
            if old is None:
                os.environ.pop(v, None)
            else:
                os.environ[v] = old
        config._reset_cache()

    def write_config(self, text):
        path = Path(self.home) / "config.toml"
        path.write_text(text, encoding="utf-8")
        os.chmod(path, 0o600)  # a file that holds a token must be private
        config._reset_cache()

    def test_the_saved_token_is_not_handed_to_another_server(self):
        self.write_config('[remote]\nurl = "https://a.example.com"\ntoken = "saved-secret"\n')
        os.environ["KANBAN_URL"] = "https://b.example.com"
        url, token = remote.settings()
        self.assertEqual(url, "https://b.example.com")
        self.assertIsNone(token, "the saved token belongs to a.example.com, not to b.example.com")

    def test_the_saved_token_is_used_for_its_own_server(self):
        self.write_config('[remote]\nurl = "https://a.example.com"\ntoken = "saved-secret"\n')
        url, token = remote.settings()
        self.assertEqual(url, "https://a.example.com")
        self.assertEqual(token, "saved-secret")

    def test_the_same_server_with_another_spelling_still_gets_the_token(self):
        self.write_config('[remote]\nurl = "https://a.example.com"\ntoken = "saved-secret"\n')
        os.environ["KANBAN_URL"] = "https://a.example.com/"  # a trailing slash is the same server
        _, token = remote.settings()
        self.assertEqual(token, "saved-secret")

    def test_an_explicit_env_token_wins(self):
        self.write_config('[remote]\nurl = "https://a.example.com"\ntoken = "saved-secret"\n')
        os.environ["KANBAN_URL"] = "https://b.example.com"
        os.environ["KANBAN_TOKEN"] = "env-token"
        _, token = remote.settings()
        self.assertEqual(token, "env-token")

    def test_the_saved_refresh_token_stays_behind_too(self):
        self.write_config(
            '[remote]\nurl = "https://a.example.com"\ntoken = "saved-secret"\n'
            'refresh_token = "refresh-secret"\noauth_client_id = "cid"\n'
        )
        os.environ["KANBAN_URL"] = "https://b.example.com"
        core = remote.from_config()
        self.assertIsNone(core._session, "the saved sign-in belongs to a.example.com")


class TestMutatingCommandsHonourJson(TempDBTestCase):
    def run_cli(self, *args):
        return subprocess.run(
            [sys.executable, "-m", "agent_kanban", *args],
            capture_output=True,
            text=True,
            env={**os.environ},
            timeout=60,
        )

    def test_add_prints_json_when_asked(self):
        r = self.run_cli("add", "a task", "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        out = json.loads(r.stdout)
        self.assertEqual(out["title"], "a task")
        self.assertEqual(out["id"], 1)

    def test_update_prints_json_when_asked(self):
        tid = json.loads(self.run_cli("add", "a task", "--json").stdout)["id"]
        r = self.run_cli("update", str(tid), "MAIN", "--status", "in_progress", "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout)["status"], "in_progress")

    def test_the_plain_output_is_unchanged(self):
        r = self.run_cli("add", "a task")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.strip(), "created #1")
        r = self.run_cli("update", "1", "MAIN", "--status", "in_progress")
        self.assertEqual(r.stdout.strip(), "ok")

    def test_login_and_logout_accept_the_global_flags(self):
        from agent_kanban.client import cli

        for args in (["login", "--url", "https://x.example.com"], ["logout"]):
            parsed = cli._parser().parse_args([*args, "--json", "--board", "x"])
            self.assertTrue(parsed.json)


class TestHeartbeatNeedsTheTask(TempDBTestCase):
    def test_a_heartbeat_for_a_task_that_does_not_exist_fails(self):
        with self.assertRaises(ValueError) as e:
            k.heartbeat("W1", 999999)
        self.assertIn("not found", str(e.exception))

    def test_a_heartbeat_for_a_task_that_exists_still_works(self):
        t = k.add_task("here")
        out = k.heartbeat("W1", t["id"])
        self.assertTrue(out["ok"])


if __name__ == "__main__":
    unittest.main()
