"""context() carries event_cursor, the starting point of a `since` monitoring loop, and the open-task count."""

import json
import os
import subprocess
import sys
import unittest

from agent_kanban import core as k
from agent_kanban.auth import authz
from tests.authz_helpers import AuthzCase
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


class TestOpenTaskCount(TempDBTestCase):
    def test_counts_what_the_default_list_shows(self):
        for status in ("todo", "blocked", "review", "backlog", "done", "cancelled"):
            k.add_task(status, status=status, board="b1")
        k.add_task("elsewhere", board="b2")
        self.assertEqual(k.context("b1")["open_tasks"], len(k.list_tasks(board="b1")))
        self.assertEqual(k.context("b1")["open_tasks"], 3)
        self.assertEqual(k.context("*")["open_tasks"], 4)

    def test_several_hundred_open_cards_are_counted_without_listing_them(self):
        k.add_task("seed", board="big")
        with k._session(write=True) as c:
            c.execute(
                "INSERT INTO tasks(title, board, status, created_at, updated_at) "
                "SELECT 'bulk ' || n, 'big', 'todo', 0, 0 FROM generate_series(1, 499) AS n"
            )
        self.assertEqual(k.context("big")["open_tasks"], 500)

    def test_cli_context_reports_it(self):
        k.add_task("a")
        r = subprocess.run(
            [sys.executable, "-m", "agent_kanban", "context", "--json"],
            capture_output=True,
            text=True,
            env={**os.environ, "KANBAN_DATABASE_URL": self.dbpath},
        )
        self.assertEqual(json.loads(r.stdout)["open_tasks"], 1, r.stderr)


class TestOpenTaskCountScope(AuthzCase):
    def test_a_member_counts_only_the_rows_they_can_list(self):
        def count():
            with authz.use(self.principals["viewer"]):
                n = k.context("alpha")["open_tasks"]
                self.assertEqual(n, len(k.list_tasks(board="alpha")))
                return n

        before = count()
        with authz.use(self.principals["editor"]):
            k.add_task("theirs", board="alpha")
        self.assertEqual(count(), before)
        with authz.use(self.principals["viewer"]):
            k.add_task("mine", board="alpha")
        self.assertEqual(count(), before + 1)


if __name__ == "__main__":
    unittest.main()
