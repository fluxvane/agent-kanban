"""context() carries event_cursor, the starting point of a `since` monitoring loop."""

import json
import os
import subprocess
import sys
import unittest

from agent_kanban import core as k
from tests.helpers import McpClient, TempDBTestCase


class TestEventCursor(TempDBTestCase):
    def test_cursor_is_the_current_max_event_id(self):
        self.assertEqual(k.context()["event_cursor"], k.last_event_id())
        k.add_task("a")
        first = k.context()["event_cursor"]
        self.assertGreater(first, 0)
        k.add_task("b")
        self.assertGreater(k.context()["event_cursor"], first)

    def test_mcp_and_cli_expose_it(self):
        k.add_task("a")
        cur = k.last_event_id()
        with McpClient(self.dbpath) as mcp:
            self.assertEqual(mcp.tool("kanban_context")["event_cursor"], cur)
        r = subprocess.run(
            [sys.executable, "-m", "agent_kanban", "context", "--json"],
            capture_output=True,
            text=True,
            env={**os.environ, "KANBAN_DATABASE_URL": self.dbpath},
        )
        self.assertEqual(json.loads(r.stdout)["event_cursor"], cur)

    def test_context_cursor_then_since_sees_only_later_changes(self):
        old = k.add_task("old")["id"]
        with McpClient(self.dbpath) as mcp:
            cur = mcp.tool("kanban_context")["event_cursor"]
            self.assertEqual(mcp.tool("kanban_list", since=cur)["tasks"], [])
            fresh = mcp.tool("kanban_add", title="fresh")["id"]
            got = mcp.tool("kanban_list", since=cur)
        self.assertEqual([t["id"] for t in got["tasks"]], [fresh])
        self.assertNotIn(old, [t["id"] for t in got["tasks"]])
        self.assertGreater(got["cursor"], cur)


if __name__ == "__main__":
    unittest.main()
