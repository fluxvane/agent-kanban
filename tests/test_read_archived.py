"""An agent can read a task gc moved to `task_archive`: MCP kanban_get, `agent-kanban show`, /api/rpc."""

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

from agent_kanban import core as k
from agent_kanban.client import remote, worktree
from agent_kanban.core import boards
from agent_kanban.server import rpc
from agent_kanban.storage import db, gc
from tests.helpers import McpClient, TempDBTestCase, WebServer
from tests.test_remote_e2e import RemoteCase

DAY = 86400


def archive(tid, status="done"):
    """Close the task, back-date it and let gc move it to the archive."""
    k.update(tid, "MAIN", status=status, report="shipped")
    now = time.time()
    with k._session(write=True) as c:
        c.execute("UPDATE tasks SET updated_at=%s WHERE id=%s", (now - 30 * DAY, tid))
    gc.run(now=now)
    assert k.get_task(tid) is None


class TestReadTask(TempDBTestCase):
    def test_an_archived_task_has_the_shape_of_a_live_one_and_says_so(self):
        tid = k.add_task("old work", "the description")["id"]
        k.update(tid, "MAIN", mr="be-app!1")
        k.sync_mr_state(tid, "be-app!1", "merged", "success")
        k.write_doc("plan", "MAIN", title="Plan", kind="plan", body="x", tasks=[tid])
        live = k.read_task(tid)
        self.assertNotIn("archived", live)
        archive(tid)
        got = k.read_task(tid)
        self.assertIs(got["archived"], True)
        self.assertEqual(set(got) - {"archived"}, set(live))
        self.assertEqual((got["status"], got["report"], got["description"]), ("done", "shipped", "the description"))
        self.assertEqual(got["links"][0], live["links"][0])
        self.assertEqual(got["links"][0]["state"], "merged")
        self.assertEqual([d["slug"] for d in got["docs"]], ["plan"])
        self.assertEqual({tuple(sorted(e)) for e in got["events"]}, {("agent", "kind", "message", "ts")})
        self.assertEqual(got["events"][-1]["kind"], "created")  # newest first, like a live task
        self.assertEqual(got["events"][-1]["message"], "old work")

    def test_events_limit_applies_to_the_archive(self):
        tid = k.add_task("chatty")["id"]
        for i in range(5):
            k.update(tid, "MAIN", note=f"n{i}")
        archive(tid, "cancelled")
        self.assertEqual(len(k.read_task(tid, 2)["events"]), 2)

    def test_compact_keeps_the_mark(self):
        tid = k.add_task("old")["id"]
        self.assertNotIn("archived", k.compact(k.read_task(tid)))
        archive(tid)
        out = k.compact(k.read_task(tid))
        self.assertIs(out["archived"], True)
        self.assertEqual((out["id"], out["status"], out["stale"]), (tid, "done", False))

    def test_the_board_is_the_current_one_after_a_rename(self):
        tid = k.add_task("old", board="before")["id"]
        archive(tid)
        boards.rename_board("before", "after", "OWNER")
        self.assertEqual(k.read_task(tid)["board"], "after")

    def test_a_live_read_stays_one_round_trip(self):
        tid = k.add_task("live")["id"]
        patcher = mock.patch.object(k, "REAP_THROTTLE_SECS", 3600)
        patcher.start()
        self.addCleanup(patcher.stop)
        k.reap()
        with db.count_round_trips() as n:
            k.read_task(tid)
        self.assertEqual(n["round_trips"], 1)
        archive(tid)
        with db.count_round_trips() as n:
            k.read_task(tid)
        self.assertEqual(n["round_trips"], 2)

    def test_an_id_that_never_existed_is_still_none(self):
        self.assertIsNone(k.read_task(999999))
        with McpClient(self.dbpath) as mcp:
            self.assertIsNone(mcp.tool("kanban_get", id=999999))

    def test_mcp_and_cli_read_the_archive(self):
        tid = k.add_task("old")["id"]
        archive(tid)
        with McpClient(self.dbpath) as mcp:
            full, short = mcp.tool("kanban_get", id=tid), mcp.tool("kanban_get", id=tid, compact=True)
        self.assertEqual((full["report"], full["archived"]), ("shipped", True))
        self.assertEqual((short["id"], short["archived"]), (tid, True))
        for args in ((), ("--full",)):
            r = subprocess.run(
                [sys.executable, "-m", "agent_kanban", "show", str(tid), *args],
                capture_output=True,
                text=True,
                env={**os.environ, "KANBAN_DATABASE_URL": self.dbpath},
            )
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIs(json.loads(r.stdout)["archived"], True)

    def test_nothing_takes_an_archived_task_for_a_live_one(self):
        tid = k.add_task("old")["id"]
        k.claim("W1", tid)
        archive(tid)
        for write in (
            lambda: k.claim("W1", tid),
            lambda: k.update(tid, "MAIN", status="todo"),
            lambda: k.update(tid, "MAIN", note="hi"),
            lambda: k.pause(tid, "MAIN", "+30m"),
            lambda: k.heartbeat("W1", tid),
            lambda: k.add_event(tid, "W1", "session_end"),
            lambda: k.add_task("dependent", depends_on=[tid]),
        ):
            with self.assertRaisesRegex(ValueError, "not found"):
                write()
        self.assertEqual(rpc.hook_touch("W1", tid), {"held": False, "done": []})
        self.assertEqual(rpc.hook_session_end("W1", tid), {"held": False})

    def test_the_web_route_keeps_its_own_flag(self):
        tid = k.add_task("old")["id"]
        archive(tid)
        with WebServer() as web:
            status, _, body = web.request("GET", f"/api/task/{tid}")
        self.assertEqual((status, body["_archived"], body["stale"]), (200, True, False))


class TestRemoteReadTask(RemoteCase):
    def archived(self, **kw):
        with self.as_system():
            tid = k.add_task("old", board="alpha", **kw)["id"]
            archive(tid)
        return tid

    def test_an_old_client_reads_the_archive_through_get_task(self):
        tid = self.archived()
        for fn in ("get_task", "read_task"):
            status, out = self.rpc("wtoken", fn, tid)
            self.assertEqual((status, out["id"], out["archived"]), (200, tid, True), fn)

    def test_cli_and_remote_client(self):
        tid = self.archived()
        r = self.cli("show", str(tid))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIs(json.loads(r.stdout)["archived"], True)
        rc = self.rc()
        self.assertEqual(len(rc.read_task(tid, 1)["events"]), 1)
        self.assertIsNone(rc.read_task(999999))

    def test_the_client_asks_for_a_name_an_older_server_knows(self):
        rc = remote.RemoteCore(self.url, self.bearers["wtoken"])
        sent = []
        rc._json = lambda method, path, body: sent.append(body)
        rc.read_task(7, 3)
        self.assertEqual((sent[0]["fn"], sent[0]["args"]), ("get_task", [7, 3]))

    def test_a_hidden_archived_task_answers_like_a_missing_one(self):
        tid = self.archived()  # board alpha: the outsider is no member
        missing = self.rpc("xtoken", "get_task", 999999)
        self.assertEqual(self.rpc("xtoken", "get_task", tid), missing)
        self.assertEqual(self.run_as("outsider", lambda: k.read_task(tid)), ("ok", None))
        self.assertIsNotNone(self.run_as("editor", lambda: k.read_task(tid))[1])

    def test_another_members_archived_task_stays_hidden(self):
        _, mine = self.run_as("editor", lambda: k.add_task("mine", board="alpha"))
        with self.as_system():
            archive(mine["id"])
        self.assertIsNone(self.run_as("viewer", lambda: k.read_task(mine["id"]))[1])
        self.assertIsNotNone(self.run_as("editor", lambda: k.read_task(mine["id"]))[1])
        self.assertIsNotNone(self.run_as("owner", lambda: k.read_task(mine["id"]))[1])

    def test_no_principal_no_answer(self):
        tid = self.archived()
        self.assertEqual(self.run_as("anonymous", lambda: k.read_task(tid))[0], "auth")

    def test_a_worktree_is_not_bound_to_an_archived_task(self):
        tid = self.archived()
        with tempfile.TemporaryDirectory() as d, self.assertRaisesRegex(ValueError, "not found"):
            worktree.bind(d, "W1", tid, core=self.rc())


if __name__ == "__main__":
    unittest.main()
