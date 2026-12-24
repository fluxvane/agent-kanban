"""Hermetic test for the Claude Code plugin's SessionStart hook
(plugin/scripts/session_start.py).

A fake `agent-kanban` binary on a temp PATH answers `context`/`list`; the real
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

STUB_OK = """#!/bin/sh
case "$1" in
  context) echo '{"version":"9.9.9","db":"/tmp/x.db","schema_version":5,"board":"myrepo","board_source":"git","lanes":["worker","owner"],"event_cursor":1234,"roles":{"orchestrator":["MAIN"],"owner":["OWNER"]}}' ;;
  list) echo '[{"id":1},{"id":2},{"id":3}]' ;;
  *) exit 1 ;;
esac
"""

STUB_BAD_JSON = """#!/bin/sh
echo 'this is not json'
"""

STUB_LIST_FAILS = """#!/bin/sh
case "$1" in
  context) echo '{"version":"9.9.9","db":"/tmp/x.db","schema_version":5,"board":"myrepo","board_source":"git","lanes":["worker"],"roles":{}}' ;;
  *) exit 1 ;;
esac
"""

STUB_SLOW = """#!/bin/sh
sleep 10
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

    def test_injects_board_and_open_count(self):
        self._stub(STUB_OK)
        r = self._run('{"cwd": "/tmp/proj", "source": "startup"}')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("myrepo", r.stdout)
        self.assertIn("worker", r.stdout)
        self.assertIn("3 open tasks", r.stdout)

    def test_open_count_of_a_capped_list_is_its_total(self):
        # Above one page `list --json` answers {tasks,total,limit,offset}, not a bare list.
        capped = '{"tasks":[{"id":1}],"total":769,"limit":100,"offset":0}'
        self._stub(STUB_OK.replace('[{"id":1},{"id":2},{"id":3}]', capped))
        r = self._run('{"cwd": "/tmp/proj"}')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("769 open tasks", r.stdout)

    def test_line_carries_cursor_and_polling_hint_in_under_300_bytes(self):
        self._stub(STUB_OK)
        r = self._run('{"cwd": "/tmp/proj"}')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(len(r.stdout.strip().splitlines()), 1)
        self.assertIn("cursor=1234", r.stdout)
        self.assertIn("kanban_list since=1234 include_closed=true", r.stdout)
        self.assertLess(len(r.stdout.encode()), 300)

    def test_no_cursor_from_older_cli_means_no_hint(self):
        self._stub(STUB_LIST_FAILS)  # its context has no event_cursor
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

    def test_list_failure_keeps_context_line(self):
        self._stub(STUB_LIST_FAILS)
        r = self._run()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("myrepo", r.stdout)
        self.assertIn("unknown open tasks", r.stdout)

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
        self.assertLess(elapsed, 8, f"hook took {elapsed:.1f}s; must stay under its time budget")


if __name__ == "__main__":
    unittest.main()
