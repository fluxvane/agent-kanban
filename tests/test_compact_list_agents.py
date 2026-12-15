"""compact kanban_list / kanban_agents by default (unfiltered
list/agents responses were ~31k/~3.3k tokens on a real board). Same pattern
as the compact-responses PR: additive full=true/--full opt-out, and
kanban_agents additionally hides agents idle >24h with no open task unless
all=true/--all.
"""

import json
import os
import subprocess
import sys
import time
import unittest

from agent_kanban import core as k
from tests.helpers import McpClient, TempDBTestCase

# Compact rows only carry these keys; empty ones (assignee, mrs, repo, open_task_ids) drop out.
LIST_COMPACT_KEYS = {"id", "status", "priority", "lane", "title", "assignee", "mrs", "repo", "updated_at"}
AGENT_COMPACT_KEYS = {"name", "role", "last_seen", "stale", "open_task_ids"}


class TestCompactListMcp(TempDBTestCase):
    def test_list_is_compact_by_default(self):
        with McpClient(self.dbpath) as mcp:
            mcp.tool("kanban_add", title="x", description="a very long description " * 20, repo="be-app")
            rows = mcp.tool("kanban_list")
        self.assertEqual(len(rows), 1)
        self.assertLessEqual(set(rows[0].keys()), LIST_COMPACT_KEYS)  # assignee/mrs empty -> dropped
        self.assertEqual(rows[0]["repo"], "be-app")

    def test_list_full_pages_and_previews(self):
        # A full list pages and previews (#8050); with_description is the way back to full text.
        with McpClient(self.dbpath) as mcp:
            mcp.tool("kanban_add", title="x")
            env = mcp.tool("kanban_list", full=True)
            full = mcp.tool("kanban_list", full=True, with_description=True)
        self.assertNotIn("description", env["tasks"][0])
        self.assertIn("description_preview", env["tasks"][0])
        self.assertIn("created_at", env["tasks"][0])
        self.assertIn("description", full["tasks"][0])

    def test_compat_list_still_has_id_and_board_scoping(self):
        # test_compat_mcp.py / test_mcp_v2.py only ever check `id` on list items.
        with McpClient(self.dbpath) as mcp:
            t = mcp.tool("kanban_add", title="x")
            rows = mcp.tool("kanban_list", include_closed=True)
        self.assertTrue(any(r["id"] == t["id"] for r in rows))


class TestCompactAgentsMcp(TempDBTestCase):
    def test_agents_is_compact_by_default(self):
        with McpClient(self.dbpath) as mcp:
            t = mcp.tool("kanban_add", title="x")
            mcp.tool("kanban_claim", agent="W1", id=t["id"])
            rows = mcp.tool("kanban_agents")
        self.assertEqual(len(rows), 1)
        self.assertEqual(set(rows[0].keys()), AGENT_COMPACT_KEYS)
        self.assertEqual(rows[0]["open_task_ids"], [t["id"]])

    def test_agents_full_opt_out(self):
        with McpClient(self.dbpath) as mcp:
            mcp.tool("kanban_add", title="x")
            mcp.tool("kanban_claim", agent="W1")
            rows = mcp.tool("kanban_agents", full=True)
        self.assertIn("board", rows[0])
        self.assertIn("note", rows[0])

    def test_idle_agent_hidden_by_default(self):
        t = k.add_task("x")
        k.claim("W1", t["id"])
        k.update(t["id"], "W1", status="done", report="shipped")  # releases the open task
        with k._session(write=True) as c:
            old_ts = time.time() - 2 * 86400
            c.execute("UPDATE presence SET last_seen=%s WHERE name='W1'", (old_ts,))
        with McpClient(self.dbpath) as mcp:
            rows = mcp.tool("kanban_agents")
        self.assertEqual(rows, [])

    def test_idle_agent_shown_with_all(self):
        t = k.add_task("x")
        k.claim("W1", t["id"])
        k.update(t["id"], "W1", status="done", report="shipped")
        with k._session(write=True) as c:
            old_ts = time.time() - 2 * 86400
            c.execute("UPDATE presence SET last_seen=%s WHERE name='W1'", (old_ts,))
        with McpClient(self.dbpath) as mcp:
            rows = mcp.tool("kanban_agents", all=True)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["name"], "W1")

    def test_idle_agent_with_open_task_not_hidden(self):
        t = k.add_task("x")
        k.claim("W1", t["id"])  # still open (claimed), never done
        with k._session(write=True) as c:
            old_ts = time.time() - 2 * 86400
            c.execute("UPDATE presence SET last_seen=%s WHERE name='W1'", (old_ts,))
        with McpClient(self.dbpath) as mcp:
            rows = mcp.tool("kanban_agents")
        self.assertEqual(len(rows), 1)

    def test_compat_worker_happy_path_agent_still_visible(self):
        # test_compat_mcp.py claims+works a task with W1 and expects W1 in
        # kanban_agents right after — W1 is fresh (not idle), must stay visible.
        with McpClient(self.dbpath) as mcp:
            t = mcp.tool("kanban_add", title="x")
            mcp.tool("kanban_claim", agent="W1", id=t["id"])
            rows = mcp.tool("kanban_agents")
        self.assertTrue(any(a["name"] == "W1" for a in rows))


class TestCompactListAgentsCli(TempDBTestCase):
    def _run(self, *args):
        return subprocess.run(
            [sys.executable, "-m", "agent_kanban", *args],
            capture_output=True,
            text=True,
            env={**os.environ, "KANBAN_DATABASE_URL": self.dbpath},
        )

    def test_list_json_is_compact_by_default(self):
        self._run("add", "x", "--repo", "be-app")
        r = self._run("list", "--json")
        rows = json.loads(r.stdout)
        self.assertLessEqual(set(rows[0].keys()), LIST_COMPACT_KEYS)

    def test_list_json_full_flag(self):
        self._run("add", "x")
        r = self._run("list", "--json", "--full")
        env = json.loads(r.stdout)
        self.assertEqual(env["total"], 1)
        self.assertNotIn("description", env["tasks"][0])
        self.assertIn("description_preview", env["tasks"][0])

    def test_list_text_mode_unaffected(self):
        self._run("add", "x")
        r = self._run("list")
        self.assertTrue(r.stdout.startswith("#1"))

    def test_agents_text_mode_also_hides_idle_by_default(self):
        self._run("add", "x")
        self._run("claim", "W1", "--id", "1")
        self._run("done", "1", "W1", "--report", "shipped")
        old_ts = time.time() - 2 * 86400
        with k._session(write=True) as c:
            c.execute("UPDATE presence SET last_seen=%s WHERE name='W1'", (old_ts,))
        r = self._run("agents")
        self.assertNotIn("W1", r.stdout)
        r = self._run("agents", "--all")
        self.assertIn("W1", r.stdout)

    def test_agents_json_compact_and_hides_idle(self):
        self._run("add", "x")
        self._run("claim", "W1", "--id", "1")
        self._run("done", "1", "W1", "--report", "shipped")
        old_ts = time.time() - 2 * 86400
        with k._session(write=True) as c:
            c.execute("UPDATE presence SET last_seen=%s WHERE name='W1'", (old_ts,))
        r = self._run("agents", "--json")
        self.assertEqual(json.loads(r.stdout), [])
        r = self._run("agents", "--json", "--all")
        rows = json.loads(r.stdout)
        self.assertLessEqual(set(rows[0].keys()), AGENT_COMPACT_KEYS)  # no open task -> open_task_ids dropped


if __name__ == "__main__":
    unittest.main()
