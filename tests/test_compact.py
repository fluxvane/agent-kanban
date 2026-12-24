"""Compact responses.

kanban_add/kanban_claim/kanban_update (MCP) and CLI `claim` return a compact
summary by default ({id,status,lane,title,stale,last_event} plus assignee/mrs/worktree/blocker_kind/
lease_expires_at when set); pass
full=true / --full for the old full-task shape. kanban_get/CLI `show` keep the
old full-task shape by default (see tests/test_compat_mcp.py::test_worker_happy_path,
which relies on it) and grow an opt-in compact=true / --compact instead.
"""

import json
import os
import subprocess
import sys
import unittest

from agent_kanban import core as k
from tests.helpers import McpClient, TempDBTestCase

# Compact summaries only carry these keys; empty ones (assignee, mrs, worktree, blocker_kind,
# lease_expires_at, last_event) drop out.
COMPACT_KEYS = {
    "id",
    "status",
    "lane",
    "title",
    "stale",
    "assignee",
    "mrs",
    "worktree",
    "blocker_kind",
    "docs",
    "lease_expires_at",
    "last_event",
}
COMPACT_REQUIRED = {"id", "status", "lane", "title", "stale"}


class TestCompactMcp(TempDBTestCase):
    def test_add_is_compact_by_default(self):
        with McpClient(self.dbpath) as mcp:
            t = mcp.tool("kanban_add", title="x")
        self.assertLessEqual(set(t.keys()), COMPACT_KEYS)
        self.assertLessEqual(COMPACT_REQUIRED, set(t.keys()))
        self.assertEqual(t["last_event"]["kind"], "created")

    def test_add_full_opt_out(self):
        with McpClient(self.dbpath) as mcp:
            t = mcp.tool("kanban_add", title="x", full=True)
        self.assertIn("events", t)
        self.assertIn("description", t)

    def test_claim_is_compact_by_default(self):
        with McpClient(self.dbpath) as mcp:
            added = mcp.tool("kanban_add", title="x")
            t = mcp.tool("kanban_claim", agent="W1", id=added["id"])
        self.assertLessEqual(set(t.keys()), COMPACT_KEYS)
        self.assertLessEqual(COMPACT_REQUIRED, set(t.keys()))
        self.assertEqual(t["status"], "claimed")
        self.assertEqual(t["last_event"]["kind"], "claimed")

    def test_claim_full_opt_out(self):
        with McpClient(self.dbpath) as mcp:
            added = mcp.tool("kanban_add", title="x")
            t = mcp.tool("kanban_claim", agent="W1", id=added["id"], full=True)
        self.assertIn("events", t)

    def test_claim_none_available_stays_null(self):
        with McpClient(self.dbpath) as mcp:
            self.assertIsNone(mcp.tool("kanban_claim", agent="W1", lane="worker"))

    def test_update_is_compact_by_default(self):
        with McpClient(self.dbpath) as mcp:
            added = mcp.tool("kanban_add", title="x")
            mcp.tool("kanban_claim", agent="W1", id=added["id"])
            t = mcp.tool("kanban_update", id=added["id"], agent="W1", status="in_progress", note="working")
        self.assertLessEqual(set(t.keys()), COMPACT_KEYS)
        self.assertLessEqual(COMPACT_REQUIRED, set(t.keys()))
        self.assertEqual(t["status"], "in_progress")
        self.assertEqual(t["last_event"]["message"], "working")

    def test_update_full_opt_out(self):
        with McpClient(self.dbpath) as mcp:
            added = mcp.tool("kanban_add", title="x")
            mcp.tool("kanban_claim", agent="W1", id=added["id"])
            t = mcp.tool("kanban_update", id=added["id"], agent="W1", status="in_progress", full=True)
        self.assertIn("events", t)

    def test_get_stays_full_by_default(self):
        with McpClient(self.dbpath) as mcp:
            added = mcp.tool("kanban_add", title="x", full=True)
            got = mcp.tool("kanban_get", id=added["id"])
        self.assertIn("events", got)
        self.assertIn("report", got)

    def test_get_compact_opt_in(self):
        with McpClient(self.dbpath) as mcp:
            added = mcp.tool("kanban_add", title="x", full=True)
            got = mcp.tool("kanban_get", id=added["id"], compact=True)
        self.assertLessEqual(set(got.keys()), COMPACT_KEYS)
        self.assertLessEqual(COMPACT_REQUIRED, set(got.keys()))

    def test_get_events_limit_still_honored(self):
        t = k.add_task("many events")
        for i in range(40):
            k.update(t["id"], "MAIN", note=f"n{i}")
        with McpClient(self.dbpath) as mcp:
            got = mcp.tool("kanban_get", id=t["id"], events_limit=3)
        self.assertEqual(len(got["events"]), 3)

    def test_last_event_skips_redacted_marker(self):
        # A secret in the note gets scrubbed and logged as a separate
        # `redacted` event right after it, which must not shadow the real
        # status-change event in the compact summary.
        with McpClient(self.dbpath) as mcp:
            added = mcp.tool("kanban_add", title="x")
            mcp.tool("kanban_claim", agent="W1", id=added["id"])
            t = mcp.tool(
                "kanban_update",
                id=added["id"],
                agent="W1",
                status="in_progress",
                note="Authorization: Bearer abcdefgh12345678",
            )
        self.assertEqual(t["last_event"]["kind"], "status:in_progress")

    def test_full_flag_accepts_stringified_false(self):
        # Some MCP client stacks stringify booleans; bare truthiness would
        # wrongly treat "false" as full=True.
        with McpClient(self.dbpath) as mcp:
            t = mcp.tool("kanban_add", title="x", full="false")
        self.assertLessEqual(set(t.keys()), COMPACT_KEYS)
        self.assertLessEqual(COMPACT_REQUIRED, set(t.keys()))

    def test_full_flag_accepts_stringified_true(self):
        with McpClient(self.dbpath) as mcp:
            t = mcp.tool("kanban_add", title="x", full="true")
        self.assertIn("events", t)


class TestCompactCli(TempDBTestCase):
    def _run(self, *args):
        return subprocess.run(
            [sys.executable, "-m", "agent_kanban", *args],
            capture_output=True,
            text=True,
            env={**os.environ, "KANBAN_DATABASE_URL": self.dbpath},
        )

    def test_claim_is_compact_by_default(self):
        self._run("add", "t1")
        r = self._run("claim", "W1", "--id", "1")
        self.assertEqual(r.returncode, 0, r.stderr)
        t = json.loads(r.stdout)
        self.assertLessEqual(set(t.keys()), COMPACT_KEYS)
        self.assertLessEqual(COMPACT_REQUIRED, set(t.keys()))

    def test_claim_full_flag(self):
        self._run("add", "t1")
        r = self._run("claim", "W1", "--id", "1", "--full")
        self.assertEqual(r.returncode, 0, r.stderr)
        t = json.loads(r.stdout)
        self.assertIn("events", t)

    def test_show_is_compact_by_default(self):
        self._run("add", "t1")
        r = self._run("show", "1")
        t = json.loads(r.stdout)
        self.assertLessEqual(set(t.keys()), COMPACT_KEYS)
        self.assertLessEqual(COMPACT_REQUIRED, set(t.keys()))

    def test_show_full_flag(self):
        self._run("add", "t1")
        r = self._run("show", "1", "--full")
        t = json.loads(r.stdout)
        self.assertIn("events", t)
        self.assertIn("report", t)

    def test_show_compact_flag_still_accepted(self):
        self._run("add", "t1")
        r = self._run("show", "1", "--compact")
        t = json.loads(r.stdout)
        self.assertLessEqual(set(t.keys()), COMPACT_KEYS)
        self.assertLessEqual(COMPACT_REQUIRED, set(t.keys()))

    def test_show_events_limit_flag(self):
        self._run("add", "t1")
        for i in range(5):
            self._run("update", "1", "MAIN", "--note", f"n{i}")
        r = self._run("show", "1", "--full", "--events-limit", "2")
        t = json.loads(r.stdout)
        self.assertEqual(len(t["events"]), 2)


if __name__ == "__main__":
    unittest.main()
