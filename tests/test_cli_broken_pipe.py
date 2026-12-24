"""`agent-kanban show 1 | head`: the reader going away is no error message and no traceback."""

import os
import subprocess
import sys
import unittest

from agent_kanban import core as k
from tests.helpers import HANG_GUARD_SECS, TempDBTestCase


class TestBrokenPipe(TempDBTestCase):
    def run_without_reader(self, *args):
        """Run the CLI with a stdout whose read end is already closed."""
        r, w = os.pipe()
        os.close(r)
        try:
            return subprocess.run(
                [sys.executable, "-m", "agent_kanban", *args],
                stdout=w,
                stderr=subprocess.PIPE,
                text=True,
                env={**os.environ, "KANBAN_DATABASE_URL": self.dbpath},
                timeout=HANG_GUARD_SECS,
            )
        finally:
            os.close(w)

    def test_long_output_ends_quietly(self):
        tid = k.add_task("t", "x" * 300_000)["id"]
        for args in (("show", str(tid), "--full"), ("list", "--json", "--full", "--with-description")):
            r = self.run_without_reader(*args)
            self.assertEqual((r.returncode, r.stderr), (141, ""), args)

    def test_output_still_buffered_at_exit_ends_quietly(self):
        k.add_task("t")
        for args in (("show", "1"), ("list",), ("--version",)):
            r = self.run_without_reader(*args)
            self.assertEqual((r.returncode, r.stderr), (141, ""), args)

    def test_a_real_error_keeps_its_message_and_code(self):
        r = self.run_without_reader("claim", "W1", "--id", "999")
        self.assertEqual(r.returncode, 2)
        self.assertEqual(r.stderr, "error: task 999 not found\n")


if __name__ == "__main__":
    unittest.main()
