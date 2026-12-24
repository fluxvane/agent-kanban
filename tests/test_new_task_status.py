"""An agent creates a task as todo or backlog (or hands it out with an assignee); every other status is reached
by an update, which asks for what belongs to it."""

import json
import os
import subprocess
import sys
import unittest

from agent_kanban import core as k
from agent_kanban.client import remote
from tests.helpers import McpClient, McpToolError, TempDBTestCase, WebServer

REFUSED = ("blocked", "review", "waiting_ci", "paused", "done", "cancelled", "nonsense")
HANDED_OUT = ("claimed", "in_progress")


class TestNewTaskStatus(TempDBTestCase):
    def _run(self, *args):
        return subprocess.run(
            [sys.executable, "-m", "agent_kanban", *args],
            capture_output=True,
            text=True,
            env={**os.environ, "KANBAN_DATABASE_URL": self.dbpath},
        )

    def none_created(self):
        self.assertEqual(k.list_tasks(include_closed=True, board="*"), [])

    def test_mcp(self):
        with McpClient(self.dbpath) as mcp:
            for status in (*REFUSED, *HANDED_OUT):
                with self.subTest(status=status), self.assertRaisesRegex(McpToolError, "use todo or backlog, then"):
                    mcp.tool("kanban_add", title="t", status=status, assignee="W1")
            self.none_created()
            self.assertEqual(mcp.tool("kanban_add", title="t")["status"], "todo")
            self.assertEqual(mcp.tool("kanban_add", title="t", status="todo")["status"], "todo")
            self.assertEqual(mcp.tool("kanban_add", title="t", status="backlog")["status"], "backlog")

    def test_cli(self):
        for status in ("blocked", "done"):
            with self.subTest(status=status):
                r = self._run("add", "t", "--status", status, "--assignee", "W1")
                self.assertEqual(r.returncode, 2)
                self.assertTrue(r.stderr.startswith(f"error: a task cannot be created as '{status}'"), r.stderr)
        r = self._run("add", "t", "--status", "in_progress")
        self.assertEqual(r.returncode, 2)
        self.assertIn("status in_progress requires an assignee", r.stderr)
        self.none_created()
        # how an orchestrator hands work out when it spawns a worker (skills/agent-kanban/reference.md)
        r = self._run("add", "t", "--assignee", "W1", "--status", "in_progress", "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        t = json.loads(r.stdout)
        self.assertEqual((t["status"], t["assignee"]), ("in_progress", "W1"))
        self.assertIsNotNone(t["lease_expires_at"])

    def test_rpc(self):
        with WebServer() as web:

            def add(*args, **kwargs):
                body = {"fn": "add_task", "args": list(args), "kwargs": kwargs, "board": "default"}
                return web.request("POST", "/api/rpc", body=body)

            for status in REFUSED:
                with self.subTest(status=status):
                    for call in (
                        lambda s=status: add("t", status=s, assignee="W1"),
                        lambda s=status: add("t", "", "worker", "", 2, "MAIN", "W1", s),
                    ):
                        code, _, out = call()
                        self.assertEqual(code, 400)
                        self.assertIn("cannot be created as", out["error"])
            self.assertEqual(add("t", status="claimed")[0], 400)
            self.none_created()
            self.assertEqual(add("t")[2]["status"], "todo")
            self.assertEqual(add("t", status="backlog")[2]["status"], "backlog")
            self.assertEqual(add("t", status="in_progress", assignee="W1")[2]["status"], "in_progress")
            rc = remote.RemoteCore(f"http://127.0.0.1:{web.port}")
            self.addCleanup(rc.close)
            with self.assertRaisesRegex(ValueError, "cannot be created as 'blocked'"):
                rc.add_task("t", status="blocked", board="default")


if __name__ == "__main__":
    unittest.main()
