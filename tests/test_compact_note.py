"""A compact reply carries the newest event; a very long note in it is cut, and only there."""

import json
import os
import subprocess
import sys
import unittest

from agent_kanban import core as k
from tests.helpers import McpClient, TempDBTestCase

LONG = "progress " * 1000


class TestCompactNote(TempDBTestCase):
    def test_a_long_note_is_cut_in_the_summary_and_whole_in_a_full_read(self):
        tid = k.add_task("t")["id"]
        with McpClient(self.dbpath) as mcp:
            mcp.tool("kanban_claim", agent="W1", id=tid)
            short = mcp.tool("kanban_update", id=tid, agent="W1", note=LONG)["last_event"]
            whole = mcp.tool("kanban_get", id=tid)["events"][0]
            full = mcp.tool("kanban_update", id=tid, agent="W1", note=LONG, full=True)["events"][0]
        self.assertTrue(short["message"].startswith(LONG[:500] + "…"))
        self.assertIn(
            f"9000 characters; all of it: kanban_get id={tid} or `agent-kanban show {tid} --full`", short["message"]
        )
        self.assertLess(len(short["message"]), 650)
        self.assertEqual((short["kind"], short["agent"]), (whole["kind"], "W1"))
        self.assertEqual(whole["message"], LONG)
        self.assertEqual(full["message"], LONG)

    def test_the_command_the_marker_names_prints_all_of_it(self):
        tid = k.add_task("t")["id"]
        k.update(tid, "MAIN", note=LONG)

        def show(*args):
            r = subprocess.run(
                [sys.executable, "-m", "agent_kanban", "show", str(tid), *args],
                capture_output=True,
                text=True,
                env={**os.environ, "KANBAN_DATABASE_URL": self.dbpath},
            )
            self.assertEqual(r.returncode, 0, r.stderr)
            return json.loads(r.stdout)

        self.assertIn("…", show()["last_event"]["message"])
        self.assertEqual(show("--full")["events"][0]["message"], LONG)

    def test_a_note_is_never_made_longer_and_the_task_is_not_changed(self):
        for n in (0, 499, 500, 501, 560):
            with self.subTest(n=n):
                task = {"id": 1, "status": "todo", "lane": "worker", "title": "t"}
                task["events"] = [{"agent": "W1", "kind": "note", "message": "x" * n, "ts": 1.0}]
                self.assertEqual(k.compact(task)["last_event"]["message"], "x" * n)
        task["events"][0]["message"] = LONG
        k.compact(task)
        self.assertEqual(task["events"][0]["message"], LONG)


if __name__ == "__main__":
    unittest.main()
