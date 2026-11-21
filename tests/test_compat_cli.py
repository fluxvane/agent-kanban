"""Compat contract: every CLI subcommand and flag from the v0 baseline survives.

Baseline: tests/fixtures/cli_help_v0.txt. Never edit this file to make a change
pass — fix the code instead.
"""

import json
import os
import subprocess
import sys
import unittest

from tests.helpers import TempDBTestCase

EXPECTED_FLAGS = {
    "list": ["--lane", "--status", "--assignee", "--all"],
    "add": ["--desc", "--lane", "--repo", "--prio", "--by", "--assignee", "--status", "--op-id"],
    "claim": ["--id", "--lane", "--lease", "--op-id"],
    "update": ["--status", "--note", "--mr", "--report", "--assignee", "--prio", "--op-id"],
    "done": ["--note", "--report", "--mr", "--op-id"],
    "block": ["--note", "--report", "--mr", "--op-id"],
    "pause": ["--until", "--note", "--op-id"],
    "hb": ["--task", "--note"],
    "show": [],
    "agents": [],
}


class TestCliCompat(TempDBTestCase):
    def _run(self, *args):
        return subprocess.run(
            [sys.executable, "-m", "agent_kanban", *args],
            capture_output=True,
            text=True,
            env={**os.environ, "KANBAN_DB": self.dbpath},
        )

    def test_flags_present(self):
        for sub, flags in EXPECTED_FLAGS.items():
            r = self._run(sub, "--help")
            self.assertEqual(r.returncode, 0, f"{sub} --help failed: {r.stderr}")
            for flag in flags:
                self.assertIn(flag, r.stdout, f"{sub} is missing {flag}")

    def test_cli_end_to_end(self):
        r = self._run("add", "t1", "--lane", "worker", "--prio", "1")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertRegex(r.stdout.strip(), r"^created #1$")

        r = self._run("claim", "W1", "--id", "1")
        self.assertEqual(r.returncode, 0, r.stderr)
        for args in (
            ("update", "1", "W1", "--status", "in_progress", "--note", "x"),
            ("done", "1", "W1", "--report", "r"),
        ):
            r = self._run(*args)
            self.assertEqual(r.returncode, 0, f"{args}: {r.stderr}")
            self.assertEqual(r.stdout.strip(), "ok")

        r = self._run("list", "--all")
        self.assertRegex(r.stdout, r"^#1\s+\[done\s*\]", r.stdout)

        r = self._run("show", "1")
        self.assertEqual(r.returncode, 0, r.stderr)
        parsed = json.loads(r.stdout)
        self.assertEqual(parsed["id"], 1)

        r = self._run("agents")
        self.assertIn("W1", r.stdout)

        r = self._run("claim", "W2", "--id", "999")
        self.assertEqual(r.returncode, 2)
        self.assertTrue(r.stderr.startswith("error:"), r.stderr)


if __name__ == "__main__":
    unittest.main()
