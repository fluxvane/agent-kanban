"""The backlog: a first-class status for planned work. A backlog task is open but parked: claim never hands
it out, the default list and the owner inbox leave it out, and only a privileged role parks or promotes it."""

import json
import os
import subprocess
import sys
import unittest

from agent_kanban import core as k
from tests.helpers import McpClient, McpToolError, TempDBTestCase, WebServer


class TestBacklogModel(TempDBTestCase):
    def test_backlog_is_open_but_not_active_and_comes_before_todo(self):
        self.assertEqual(k.STATUSES[:2], ["backlog", "todo"])
        self.assertIn("backlog", k.OPEN)
        self.assertNotIn("backlog", k.ACTIVE)
        self.assertEqual(set(k.OPEN) - set(k.ACTIVE), {"backlog"})

    def test_add_straight_into_the_backlog(self):
        t = k.add_task("someday", status="backlog", board="b1")
        self.assertEqual(t["status"], "backlog")
        self.assertEqual(k.get_task(t["id"])["status"], "backlog")

    def test_claim_next_never_hands_out_the_backlog(self):
        parked = k.add_task("urgent but parked", priority=1, status="backlog", board="b1")
        ready = k.add_task("ready", priority=3, board="b1")
        self.assertEqual(k.claim("W1", board="b1")["id"], ready["id"])  # not the higher-priority backlog task
        self.assertIsNone(k.claim("W2", board="b1"))
        self.assertIsNone(k.claim("W2", lane="worker", board="b1"))
        self.assertEqual(k.get_task(parked["id"])["status"], "backlog")

    def test_claim_by_id_is_refused_until_promoted(self):
        t = k.add_task("someday", status="backlog", board="b1")
        for agent in ("W1", "MAIN"):
            with self.assertRaisesRegex(ValueError, "in the backlog"):
                k.claim(agent, task_id=t["id"])
        k.update(t["id"], "MAIN", status="todo")
        self.assertEqual(k.claim("W1", task_id=t["id"])["status"], "claimed")

    def test_only_a_privileged_role_parks_or_promotes(self):
        parked = k.add_task("someday", status="backlog", board="b1")
        with self.assertRaises(ValueError):
            k.update(parked["id"], "W1", status="todo")
        mine = k.add_task("mine", board="b1")
        k.claim("W1", task_id=mine["id"])
        with self.assertRaisesRegex(ValueError, "not allowed for role worker"):
            k.update(mine["id"], "W1", status="backlog")
        self.assertEqual(k.update(parked["id"], "OWNER", status="todo")["status"], "todo")
        self.assertEqual(k.update(mine["id"], "MAIN", status="backlog")["status"], "backlog")

    def test_parking_a_held_task_releases_it(self):
        t = k.add_task("started too early", board="b1")
        k.claim("W1", task_id=t["id"])
        k.update(t["id"], "MAIN", status="backlog", note="not this quarter")
        row = k.get_task(t["id"])
        self.assertEqual((row["status"], row["assignee"], row["lease_expires_at"]), ("backlog", "", None))
        self.assertIn("status:backlog", [e["kind"] for e in row["events"]])
        # and it is not claimable again until someone promotes it
        self.assertIsNone(k.claim("W2", board="b1"))

    def test_default_list_and_count_leave_the_backlog_out(self):
        parked = k.add_task("someday", status="backlog", board="b1")
        ready = k.add_task("ready", board="b1")
        closed = k.add_task("old", status="done", board="b1")
        ids = lambda rows: sorted(t["id"] for t in rows)  # noqa: E731
        self.assertEqual(ids(k.list_tasks(board="b1")), [ready["id"]])
        self.assertEqual(k.count_tasks(board="b1"), 1)
        self.assertEqual(ids(k.list_tasks(status="backlog", board="b1")), [parked["id"]])
        self.assertEqual(k.count_tasks(status="backlog", board="b1"), 1)
        self.assertEqual(ids(k.list_tasks(include_backlog=True, board="b1")), [parked["id"], ready["id"]])
        self.assertEqual(
            ids(k.list_tasks(include_closed=True, board="b1")), sorted([parked["id"], ready["id"], closed["id"]])
        )

    def test_owner_inbox_ignores_parked_decisions(self):
        t = k.add_task("decide later", lane="owner", status="backlog", board="b1")
        self.assertEqual(k.needs_me(board="b1")["total"], 0)
        k.update(t["id"], "OWNER", status="todo")
        self.assertEqual([x["id"] for x in k.needs_me(board="b1")["owner_todo"]], [t["id"]])

    def test_a_parked_task_is_not_held_by_its_assignee(self):
        k.add_task("for W9 one day", assignee="W9", status="backlog", board="b1")
        held = k.add_task("for W9 now", board="b1")
        k.claim("W9", task_id=held["id"])
        (agent,) = [a for a in k.agents(board="b1") if a["name"] == "W9"]
        self.assertEqual(agent["open_task_ids"], [held["id"]])


class TestBacklogWeb(TempDBTestCase):
    def test_board_payload_carries_the_backlog(self):
        parked = k.add_task("someday", status="backlog", board="b1")
        ready = k.add_task("ready", board="b1")
        with WebServer() as web:
            for qs in ("board=b1&include_closed=0", "board=b1&include_closed=1"):
                status, _, body = web.request("GET", "/api/board?" + qs)
                self.assertEqual(status, 200)
                self.assertEqual(body["statuses"][0], "backlog")
                self.assertEqual(
                    {t["id"]: t["status"] for t in body["tasks"]}, {parked["id"]: "backlog", ready["id"]: "todo"}
                )

    def test_add_into_the_backlog_and_move_both_ways(self):
        with WebServer() as web:
            status, _, t = web.request("POST", "/api/add", {"title": "someday", "board": "b1", "status": "backlog"})
            self.assertEqual((status, t["status"]), (200, "backlog"))
            self.assertIsNone(k.claim("W1", board="b1"))
            status, _, moved = web.request("POST", "/api/update", {"id": t["id"], "status": "todo"})
            self.assertEqual((status, moved["status"]), (200, "todo"))
            status, _, moved = web.request("POST", "/api/update", {"id": t["id"], "status": "backlog"})
            self.assertEqual((status, moved["status"]), (200, "backlog"))

    def test_add_defaults_to_todo_and_refuses_other_statuses(self):
        with WebServer() as web:
            status, _, t = web.request("POST", "/api/add", {"title": "now", "board": "b1"})
            self.assertEqual((status, t["status"]), (200, "todo"))
            status, _, body = web.request("POST", "/api/add", {"title": "x", "board": "b1", "status": "done"})
            self.assertEqual(status, 400)
            self.assertIn("todo or backlog", body["error"])


class TestBacklogCli(TempDBTestCase):
    def _run(self, *args):
        return subprocess.run(
            [sys.executable, "-m", "agent_kanban", *args, "--board", "b1"],
            capture_output=True,
            text=True,
            env={**os.environ, "KANBAN_DATABASE_URL": self.dbpath},
        )

    def test_add_list_claim_and_promote(self):
        r = self._run("add", "someday", "--status", "backlog", "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        tid = json.loads(r.stdout)["id"]
        self.assertEqual(json.loads(self._run("list", "--json").stdout), [])
        self.assertEqual(
            [t["id"] for t in json.loads(self._run("list", "--status", "backlog", "--json").stdout)], [tid]
        )
        self.assertIn("no todo task available", self._run("claim", "W1").stdout)
        r = self._run("claim", "W1", "--id", str(tid))
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("in the backlog", r.stdout + r.stderr)
        self.assertEqual(self._run("update", str(tid), "MAIN", "--status", "todo").returncode, 0)
        r = self._run("claim", "W1", "--id", str(tid))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout)["status"], "claimed")


class TestBacklogMcp(TempDBTestCase):
    def test_add_list_claim_and_promote(self):
        with McpClient(self.dbpath) as mcp:
            tools = {t["name"]: t for t in mcp.request("tools/list")["result"]["tools"]}
            self.assertIn("backlog", tools["kanban_add"]["inputSchema"]["properties"]["status"]["enum"])
            for name in ("kanban_list", "kanban_update"):
                self.assertIn("backlog", tools[name]["inputSchema"]["properties"]["status"]["enum"])
            t = mcp.tool("kanban_add", title="someday", status="backlog", board="b1")
            self.assertEqual(t["status"], "backlog")
            self.assertEqual(mcp.tool("kanban_list", board="b1"), [])
            self.assertEqual([x["id"] for x in mcp.tool("kanban_list", board="b1", status="backlog")], [t["id"]])
            self.assertIsNone(mcp.tool("kanban_claim", agent="W1", board="b1"))
            with self.assertRaisesRegex(McpToolError, "in the backlog"):
                mcp.tool("kanban_claim", agent="W1", id=t["id"])
            self.assertEqual(mcp.tool("kanban_update", id=t["id"], agent="MAIN", status="todo")["status"], "todo")
            self.assertEqual(mcp.tool("kanban_claim", agent="W1", id=t["id"])["status"], "claimed")
            self.assertEqual(mcp.tool("kanban_add", title="now", board="b1")["status"], "todo")


if __name__ == "__main__":
    unittest.main()
