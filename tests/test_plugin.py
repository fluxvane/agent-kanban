"""Hermetic test for the Claude Code plugin's SessionStart hook
(plugin/scripts/session_start.py).

A fake `agent-kanban` binary on a temp PATH answers `context`; the real
board is never touched (KANBAN_DATABASE_URL/KANBAN_HOME point into the tempdir and the
real binary is not on PATH).
"""

import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
HOOK = REPO / "plugin" / "scripts" / "session_start.py"

# Every stub logs its subcommand, so a test can tell which calls the hook made.
STUB_OK = """#!/bin/sh
echo "$1" >> "$0.calls"
case "$1" in
  context) echo '{"version":"9.9.9","db":"/tmp/x.db","schema_version":5,"board":"myrepo","board_source":"git","lanes":["worker","owner"],"event_cursor":1234,"open_tasks":3,"roles":{"orchestrator":["MAIN"],"owner":["OWNER"]}}' ;;
  *) exec sleep 10 ;;
esac
"""

# A server from before `open_tasks` (and before `event_cursor`).
STUB_OLD_SERVER = """#!/bin/sh
echo "$1" >> "$0.calls"
case "$1" in
  context) echo '{"version":"0.8.0","db":"/tmp/x.db","schema_version":5,"board":"myrepo","board_source":"git","lanes":["worker"],"roles":{}}' ;;
  *) exec sleep 10 ;;
esac
"""

STUB_BAD_JSON = """#!/bin/sh
echo 'this is not json'
"""

STUB_SLOW = """#!/bin/sh
exec sleep 10
"""


class SessionStartHookTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ak_plugin_test_")
        self.bindir = Path(self.tmp) / "bin"
        self.bindir.mkdir()

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def _stub(self, body):
        p = self.bindir / "agent-kanban"
        p.write_text(body)
        p.chmod(p.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

    def _run(self, stdin="{", env_extra=None):
        env = {
            "PATH": str(self.bindir),
            "KANBAN_DATABASE_URL": "postgresql://invalid.invalid:1/none",
            "KANBAN_HOME": str(Path(self.tmp) / "home"),
        }
        env.update(env_extra or {})
        return subprocess.run(
            [sys.executable, str(HOOK)],
            input=stdin,
            capture_output=True,
            text=True,
            env=env,
            timeout=15,
        )

    def _calls(self):
        return (self.bindir / "agent-kanban.calls").read_text().split()

    def test_injects_board_and_open_count(self):
        self._stub(STUB_OK)
        r = self._run('{"cwd": "/tmp/proj", "source": "startup"}')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("myrepo", r.stdout)
        self.assertIn("worker", r.stdout)
        self.assertIn("3 open tasks", r.stdout)
        self.assertEqual(self._calls(), ["context"])  # the count needs no card list

    def test_non_integer_count_is_not_injected(self):
        self._stub(STUB_OK.replace('"open_tasks":3', '"open_tasks":"3; rm -rf /"'))
        r = self._run()
        self.assertIn("myrepo", r.stdout)
        self.assertNotIn("open tasks", r.stdout)

    def test_line_carries_cursor_and_polling_hint_in_under_300_bytes(self):
        self._stub(STUB_OK)
        r = self._run('{"cwd": "/tmp/proj"}')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(len(r.stdout.strip().splitlines()), 1)
        self.assertIn("cursor=1234", r.stdout)
        self.assertIn("kanban_list since=1234 include_closed=true", r.stdout)
        self.assertLess(len(r.stdout.encode()), 300)

    def test_no_cursor_from_older_cli_means_no_hint(self):
        self._stub(STUB_OLD_SERVER)  # its context has no event_cursor
        r = self._run()
        self.assertIn("myrepo", r.stdout)
        self.assertNotIn("cursor", r.stdout)
        self.assertNotIn("since=", r.stdout)

    def test_non_integer_cursor_is_not_injected(self):
        self._stub(STUB_OK.replace('"event_cursor":1234', '"event_cursor":"1; rm -rf /"'))
        r = self._run()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("myrepo", r.stdout)
        self.assertNotIn("cursor", r.stdout)

    def test_hook_script_is_executable(self):
        # hooks.json execs the script directly, so the +x bit must survive git.
        self.assertTrue(os.access(HOOK, os.X_OK), f"{HOOK} is not executable")

    def test_no_binary_exits_zero(self):
        r = self._run()
        self.assertEqual(r.returncode, 0)
        self.assertEqual(r.stdout.strip(), "")

    def test_bad_json_exits_zero(self):
        self._stub(STUB_BAD_JSON)
        r = self._run()
        self.assertEqual(r.returncode, 0)

    def test_old_server_gets_a_line_without_a_count_and_no_second_request(self):
        self._stub(STUB_OLD_SERVER)
        r = self._run()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.strip(), "agent-kanban board 'myrepo' (lanes: worker)")
        self.assertEqual(self._calls(), ["context"])

    def test_binary_env_override(self):
        self._stub(STUB_OK)
        # PATH has no agent-kanban; AGENT_KANBAN_BIN points at the stub.
        empty = Path(self.tmp) / "empty"
        empty.mkdir()
        r = self._run(env_extra={"PATH": str(empty), "AGENT_KANBAN_BIN": str(self.bindir / "agent-kanban")})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("myrepo", r.stdout)

    def test_slow_binary_times_out_fast(self):
        self._stub(STUB_SLOW)
        t0 = time.monotonic()
        r = self._run()
        elapsed = time.monotonic() - t0
        self.assertEqual(r.returncode, 0)
        self.assertEqual(r.stdout, "")
        self.assertLess(elapsed, 8, f"hook took {elapsed:.1f}s; must stay under its time budget")


if __name__ == "__main__":
    unittest.main()
