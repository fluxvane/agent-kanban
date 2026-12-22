"""parent/child tasks (epics) — parent_id column, progress, CLI/MCP params.

Progress convention: `done` children count toward done; `cancelled` children
count toward total but not done.
"""

import json
import os
import re
import subprocess
import sys
import unittest

from agent_kanban import core as k
from agent_kanban.client import mcp_server
from tests.helpers import McpClient, TempDBTestCase


class TestEpicSchema(TempDBTestCase):
    def test_parent_id_column_created(self):
        k.list_tasks()  # trigger migrations
        with k._session(write=False) as c:
            cols = {
                r["column_name"]
                for r in c.execute(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_schema=current_schema() AND table_name='tasks'"
                )
            }
        self.assertIn("parent_id", cols)


class TestEpics(TempDBTestCase):
    def test_add_child_with_parent(self):
        epic = k.add_task("epic")
        child = k.add_task("child", parent_id=epic["id"])
        self.assertEqual(child["parent_id"], epic["id"])
        self.assertEqual(k.get_task(child["id"])["parent_id"], epic["id"])

    def test_parent_unknown_rejected(self):
        with self.assertRaisesRegex(ValueError, "task #999 not found"):
            k.add_task("orphan", parent_id=999)

    def test_epics_cannot_nest(self):
        epic = k.add_task("epic")
        child = k.add_task("child", parent_id=epic["id"])
        with self.assertRaisesRegex(ValueError, "epics cannot nest"):
            k.add_task("grandchild", parent_id=child["id"])

    def test_children_and_progress(self):
        epic = k.add_task("epic")
        c1 = k.add_task("c1", parent_id=epic["id"])
        c2 = k.add_task("c2", parent_id=epic["id"])
        got = k.get_task(epic["id"])
        self.assertEqual([x["id"] for x in got["children"]], [c1["id"], c2["id"]])
        self.assertEqual(got["children"][0]["title"], "c1")
        self.assertEqual(got["progress"], {"done": 0, "total": 2})
        k.update(c1["id"], "MAIN", "done")
        got = k.get_task(epic["id"])
        self.assertEqual(got["progress"], {"done": 1, "total": 2})
        k.update(c2["id"], "MAIN", "done")
        got = k.get_task(epic["id"])
        self.assertEqual(got["progress"], {"done": 2, "total": 2})

    def test_cancelled_counts_in_total_not_done(self):
        epic = k.add_task("epic")
        c1 = k.add_task("c1", parent_id=epic["id"])
        k.add_task("c2", parent_id=epic["id"])
        k.update(c1["id"], "MAIN", "cancelled")
        got = k.get_task(epic["id"])
        self.assertEqual(got["progress"], {"done": 0, "total": 2})

    def test_task_without_children_has_no_progress(self):
        t = k.add_task("plain")
        got = k.get_task(t["id"])
        self.assertEqual(got.get("children"), [])
        self.assertIsNone(got.get("progress"))
        self.assertIsNone(got["parent_id"])

    def test_list_tasks_progress_batched(self):
        epic = k.add_task("epic")
        c1 = k.add_task("c1", parent_id=epic["id"])
        k.update(c1["id"], "MAIN", "done")
        rows = {t["id"]: t for t in k.list_tasks(include_closed=True)}
        self.assertEqual(rows[epic["id"]]["progress"], {"done": 1, "total": 1})
        self.assertIsNone(rows[c1["id"]]["progress"])

    def test_claim_unaffected_by_epics(self):
        epic = k.add_task("epic")
        child = k.add_task("child", parent_id=epic["id"], priority=1)
        got = k.claim("W1")
        self.assertEqual(got["id"], child["id"])


class TestEpicsCli(TempDBTestCase):
    def _run(self, *args):
        return subprocess.run(
            [sys.executable, "-m", "agent_kanban", *args],
            capture_output=True,
            text=True,
            env={**os.environ, "KANBAN_DATABASE_URL": self.dbpath},
        )

    def test_add_parent_flag(self):
        r1 = self._run("add", "epic")
        self.assertEqual(r1.returncode, 0, r1.stderr)
        pid = int(re.search(r"#(\d+)", r1.stdout).group(1))
        r2 = self._run("add", "child", "--parent", str(pid))
        self.assertEqual(r2.returncode, 0, r2.stderr)
        cid = int(re.search(r"#(\d+)", r2.stdout).group(1))
        shown = json.loads(self._run("show", str(cid), "--full").stdout)
        self.assertEqual(shown["parent_id"], pid)
        epic = json.loads(self._run("show", str(pid), "--full").stdout)
        self.assertEqual(epic["progress"], {"done": 0, "total": 1})


class TestEpicsMcp(TempDBTestCase):
    def test_parent_id_schema_optional_int(self):
        schema = mcp_server.TOOLS["kanban_add"][1]
        self.assertEqual(schema["properties"]["parent_id"]["type"], "integer")
        self.assertNotIn("parent_id", schema.get("required") or [])

    def test_mcp_add_child(self):
        with McpClient(self.dbpath) as mcp:
            epic = mcp.tool("kanban_add", title="epic")
            child = mcp.tool("kanban_add", title="child", parent_id=epic["id"], full=True)
            self.assertEqual(child["parent_id"], epic["id"])
            got = mcp.tool("kanban_get", id=epic["id"])
            self.assertEqual(got["progress"], {"done": 0, "total": 1})


if __name__ == "__main__":
    unittest.main()
