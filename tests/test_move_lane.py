"""move lane — CLI `move` / `update --lane`, MCP kanban_update{lane}.

Only orchestrator (MAIN) / owner (OWNER) roles may move a task to another
lane; a worker (even the assignee) is rejected. A successful move is recorded
as a dedicated `lane` event.
"""

import json
import os
import subprocess
import sys
import unittest

from agent_kanban import core as k
from agent_kanban.core import boards
from tests.helpers import McpClient, TempDBTestCase


class TestMoveLaneCore(TempDBTestCase):
    def setUp(self):
        super().setUp()
        boards.add_lane("default", "standin")

    def test_main_can_move_lane(self):
        t = k.add_task("x", lane="worker")
        u = k.update(t["id"], "MAIN", lane="standin")
        self.assertEqual(u["lane"], "standin")

    def test_owner_can_move_lane(self):
        t = k.add_task("x", lane="worker")
        u = k.update(t["id"], "OWNER", lane="standin")
        self.assertEqual(u["lane"], "standin")

    def test_worker_cannot_move_own_task(self):
        t = k.add_task("x", lane="worker")
        k.claim("W1", t["id"])
        with self.assertRaises(ValueError) as ctx:
            k.update(t["id"], "W1", lane="standin")
        self.assertIn("only MAIN or OWNER", str(ctx.exception))
        self.assertEqual(k.get_task(t["id"])["lane"], "worker")

    def test_move_records_lane_event(self):
        t = k.add_task("x", lane="worker")
        k.update(t["id"], "MAIN", lane="standin")
        after = k.get_task(t["id"], events_limit=10)
        ev = next(e for e in after["events"] if e["kind"] == "lane")
        self.assertEqual(ev["message"], "worker -> standin")

    def test_move_to_unknown_lane_rejected(self):
        t = k.add_task("x", lane="worker")
        with self.assertRaises(ValueError):
            k.update(t["id"], "MAIN", lane="nope")

    def test_bare_move_logs_only_the_lane_event_not_an_empty_note(self):
        t = k.add_task("x", lane="worker")
        k.update(t["id"], "MAIN", lane="standin")
        after = k.get_task(t["id"], events_limit=10)
        kinds = [e["kind"] for e in after["events"]]
        self.assertEqual(kinds.count("lane"), 1)
        self.assertNotIn("note", kinds)

    def test_non_assignee_note_with_unchanged_lane_still_allowed(self):
        # Passing the task's current lane value alongside an unrelated note
        # must not be treated as "changing other fields" and block a
        # non-assignee's note-only update.
        t = k.add_task("x", lane="worker")
        u = k.update(t["id"], "W9", note="just checking in", lane="worker")
        self.assertEqual(u["lane"], "worker")

    def test_noop_move_to_same_lane_records_no_lane_event(self):
        t = k.add_task("x", lane="worker")
        k.update(t["id"], "MAIN", lane="worker", note="unrelated")
        after = k.get_task(t["id"], events_limit=10)
        self.assertFalse(any(e["kind"] == "lane" for e in after["events"]))

    def test_combined_status_and_lane_change_logs_both_lane_is_newest(self):
        t = k.add_task("x", lane="worker")
        k.claim("W1", t["id"])
        u = k.update(t["id"], "MAIN", status="blocked", lane="standin", note="reroute", blocker_kind="decision")
        self.assertEqual(u["lane"], "standin")
        self.assertEqual(u["status"], "blocked")
        after = k.get_task(t["id"], events_limit=10)
        kinds = [e["kind"] for e in after["events"]]
        self.assertIn("lane", kinds)
        self.assertIn("status:blocked", kinds)
        self.assertEqual(after["events"][0]["kind"], "lane")  # newest


class TestMoveLaneMcp(TempDBTestCase):
    def setUp(self):
        super().setUp()
        boards.add_lane("default", "standin")

    def test_kanban_update_lane_param_privileged(self):
        with McpClient(self.dbpath) as mcp:
            t = mcp.tool("kanban_add", title="x")
            u = mcp.tool("kanban_update", id=t["id"], agent="MAIN", lane="standin")
        self.assertEqual(u["lane"], "standin")

    def test_kanban_update_lane_param_worker_rejected(self):
        with McpClient(self.dbpath) as mcp:
            t = mcp.tool("kanban_add", title="x")
            mcp.tool("kanban_claim", agent="W1", id=t["id"])
            with self.assertRaises(Exception):
                mcp.tool("kanban_update", id=t["id"], agent="W1", lane="standin")


class TestMoveLaneCli(TempDBTestCase):
    def _run(self, *args):
        return subprocess.run(
            [sys.executable, "-m", "agent_kanban", *args],
            capture_output=True,
            text=True,
            env={**os.environ, "KANBAN_DATABASE_URL": self.dbpath},
        )

    def setUp(self):
        super().setUp()
        boards.add_lane("default", "standin")

    def test_move_subcommand(self):
        self._run("add", "x")
        r = self._run("move", "1", "MAIN", "--lane", "standin")
        self.assertEqual(r.returncode, 0, r.stderr)
        r = self._run("show", "1", "--compact")
        self.assertEqual(json.loads(r.stdout)["lane"], "standin")

    def test_move_subcommand_worker_rejected(self):
        self._run("add", "x")
        self._run("claim", "W1", "--id", "1")
        r = self._run("move", "1", "W1", "--lane", "standin")
        self.assertEqual(r.returncode, 2)
        self.assertIn("only MAIN or OWNER", r.stderr)

    def test_update_lane_flag(self):
        self._run("add", "x")
        r = self._run("update", "1", "MAIN", "--lane", "standin")
        self.assertEqual(r.returncode, 0, r.stderr)
        r = self._run("show", "1", "--compact")
        self.assertEqual(json.loads(r.stdout)["lane"], "standin")


if __name__ == "__main__":
    unittest.main()
