"""task dependencies via task_deps — claim gating, add params, MCP schema."""

import json
import os
import re
import subprocess
import sys
import unittest

from agent_kanban import core as k
from agent_kanban.client import mcp_server
from tests.helpers import McpClient, TempDBTestCase


class TestDepsSchema(TempDBTestCase):
    def test_task_deps_table_created(self):
        k.list_tasks()  # trigger migrations
        with k._session(write=False) as c:
            cols = {
                r["column_name"]
                for r in c.execute(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_schema=current_schema() AND table_name='task_deps'"
                )
            }
            idx = {
                r["indexname"]
                for r in c.execute(
                    "SELECT indexname FROM pg_indexes WHERE schemaname=current_schema() AND tablename='task_deps'"
                )
            }
        self.assertEqual(cols, {"task_id", "depends_on"})
        self.assertIn("idx_task_deps_dep", idx)


class TestDeps(TempDBTestCase):
    def test_add_with_depends_on(self):
        a = k.add_task("first")
        b = k.add_task("second", depends_on=[a["id"]])
        self.assertEqual(b["depends_on"], [a["id"]])
        self.assertEqual(b["blocking"], [])
        got = k.get_task(b["id"])
        self.assertEqual(got["depends_on"], [a["id"]])
        a_got = k.get_task(a["id"])
        self.assertEqual(a_got["blocking"], [b["id"]])
        self.assertEqual(a_got["depends_on"], [])

    def test_add_depends_on_unknown_task_rejected(self):
        with self.assertRaisesRegex(ValueError, "task #999 not found"):
            k.add_task("bad dep", depends_on=[999])

    def test_depends_on_deduped(self):
        a = k.add_task("first")
        b = k.add_task("second", depends_on=[a["id"], a["id"]])
        self.assertEqual(b["depends_on"], [a["id"]])

    def test_claim_next_skips_blocked_and_picks_next(self):
        dep = k.add_task("dep", priority=1, status="blocked", assignee="MAIN")
        blocked = k.add_task("blocked", priority=1, depends_on=[dep["id"]])
        free = k.add_task("free", priority=3)
        got = k.claim("W1")
        self.assertEqual(got["id"], free["id"])
        # still blocked: nothing else todo -> None
        self.assertIsNone(k.claim("W2"))
        k.update(dep["id"], "MAIN", "done")
        got = k.claim("W2")
        self.assertEqual(got["id"], blocked["id"])

    def test_claim_next_respects_lane_and_deps(self):
        dep = k.add_task("dep", status="blocked", assignee="MAIN")
        k.add_task("blocked", lane="worker", depends_on=[dep["id"]])
        self.assertIsNone(k.claim("W1", lane="worker"))

    def test_claim_by_id_raises_when_blocked(self):
        dep = k.add_task("dep")
        blocked = k.add_task("blocked", depends_on=[dep["id"]])
        with self.assertRaisesRegex(ValueError, f"task #{blocked['id']} is blocked by #{dep['id']}"):
            k.claim("W1", blocked["id"])
        k.update(dep["id"], "MAIN", "done")
        got = k.claim("W1", blocked["id"])
        self.assertEqual(got["status"], "claimed")

    def test_claim_by_id_multiple_unfinished_deps(self):
        d1 = k.add_task("d1")
        d2 = k.add_task("d2")
        blocked = k.add_task("blocked", depends_on=[d1["id"], d2["id"]])
        with self.assertRaises(ValueError) as cm:
            k.claim("W1", blocked["id"])
        msg = str(cm.exception)
        self.assertIn(f"#{d1['id']}", msg)
        self.assertIn(f"#{d2['id']}", msg)

    def test_blocked_by_in_payloads(self):
        dep = k.add_task("dep")
        blocked = k.add_task("blocked", depends_on=[dep["id"]])
        self.assertEqual(k.get_task(blocked["id"])["blocked_by"], [dep["id"]])
        row = next(t for t in k.list_tasks() if t["id"] == blocked["id"])
        self.assertEqual(row["blocked_by"], [dep["id"]])
        self.assertEqual(row["depends_on"], [dep["id"]])
        dep_row = next(t for t in k.list_tasks() if t["id"] == dep["id"])
        self.assertEqual(dep_row["blocking"], [blocked["id"]])
        k.update(dep["id"], "MAIN", "done")
        self.assertEqual(k.get_task(blocked["id"])["blocked_by"], [])

    def test_dep_chain(self):
        a = k.add_task("a")
        b = k.add_task("b", depends_on=[a["id"]])
        c = k.add_task("c", depends_on=[b["id"]])
        k.update(a["id"], "MAIN", "done")
        with self.assertRaisesRegex(ValueError, "is blocked by"):
            k.claim("W1", c["id"])
        k.update(b["id"], "MAIN", "done")
        self.assertEqual(k.claim("W1", c["id"])["id"], c["id"])


class TestDepsCli(TempDBTestCase):
    def _run(self, *args):
        return subprocess.run(
            [sys.executable, "-m", "agent_kanban", *args],
            capture_output=True,
            text=True,
            env={**os.environ, "KANBAN_DATABASE_URL": self.dbpath},
        )

    def test_add_depends_on_flag(self):
        r1 = self._run("add", "first")
        self.assertEqual(r1.returncode, 0, r1.stderr)
        tid = int(re.search(r"#(\d+)", r1.stdout).group(1))
        r2 = self._run("add", "second", "--depends-on", str(tid))
        self.assertEqual(r2.returncode, 0, r2.stderr)
        tid2 = int(re.search(r"#(\d+)", r2.stdout).group(1))
        shown = json.loads(self._run("show", str(tid2), "--full").stdout)
        self.assertEqual(shown["depends_on"], [tid])


class TestDepsMcp(TempDBTestCase):
    def test_depends_on_schema_optional_array_of_int(self):
        schema = mcp_server.TOOLS["kanban_add"][1]
        prop = schema["properties"]["depends_on"]
        self.assertEqual(prop["type"], "array")
        self.assertEqual(prop["items"]["type"], "integer")
        self.assertNotIn("depends_on", schema.get("required") or [])

    def test_mcp_add_and_claim_with_dep(self):
        with McpClient(self.dbpath) as mcp:
            dep = mcp.tool("kanban_add", title="dep")
            blocked = mcp.tool("kanban_add", title="blocked", depends_on=[dep["id"]], full=True)
            self.assertEqual(blocked["depends_on"], [dep["id"]])
            first = mcp.tool("kanban_claim", agent="W1")
            self.assertEqual(first["id"], dep["id"])
            self.assertIsNone(mcp.tool("kanban_claim", agent="W2"))
            mcp.tool("kanban_update", id=dep["id"], agent="MAIN", status="done")
            claimed = mcp.tool("kanban_claim", agent="W1")
            self.assertEqual(claimed["id"], blocked["id"])


if __name__ == "__main__":
    unittest.main()
