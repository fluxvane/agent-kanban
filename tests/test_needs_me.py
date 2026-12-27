"""/api/needs-me — four ordered groups: owner_todo, blocked, reaped, stale_holders."""

import time
import unittest

from agent_kanban import core as k
from tests.helpers import TempDBTestCase, WebServer


class TestNeedsMe(TempDBTestCase):
    def _seed(self):
        # owner_todo: two owner-lane tasks, p1 must sort before p2
        k.add_task("owner low", lane="owner", priority=2, board="b1")
        k.add_task("owner high", lane="owner", priority=1, board="b1")
        k.add_task("owner done", lane="owner", status="done", board="b1")
        # blocked with a reason note
        tb = k.add_task("blocked task", board="b1")
        k.update(tb["id"], "OWNER", status="blocked", note="waiting on API key", blocker_kind="decision")
        # reaped: simulate a fresh lease expiry (status/assignee kept, as designed
        # "lease expiry keeps the assignee" — reaped_at set, lease in the past)
        tr = k.add_task("reaped task", board="b1")
        k.claim("W_REAPED", task_id=tr["id"])
        with k._session(write=True) as c:
            c.execute(
                "UPDATE tasks SET reaped_at=%s, lease_expires_at=%s WHERE id=%s",
                (time.time(), time.time() - 10, tr["id"]),
            )
        # stale holder: agent with an old heartbeat holding an open task
        ts = k.add_task("held by stale", board="b1")
        k.claim("W_STALE", task_id=ts["id"])
        with k._session(write=True) as c:
            c.execute("UPDATE presence SET last_seen=%s WHERE name='W_STALE'", (time.time() - 2000,))
        return {"blocked": tb["id"], "reaped": tr["id"], "held": ts["id"]}

    def test_groups_and_order(self):
        ids = self._seed()
        with WebServer() as web:
            status, _, body = web.request("GET", "/api/needs-me?board=b1")
        self.assertEqual(status, 200)
        self.assertEqual([t["title"] for t in body["owner_todo"]], ["owner high", "owner low"])
        self.assertEqual([t["id"] for t in body["blocked"]], [ids["blocked"]])
        self.assertEqual(body["blocked"][0]["last_note"], "waiting on API key")
        self.assertEqual([t["id"] for t in body["reaped"]], [ids["reaped"]])
        self.assertEqual(len(body["stale_holders"]), 1)
        self.assertEqual(body["stale_holders"][0]["agent"], "W_STALE")
        self.assertEqual([t["id"] for t in body["stale_holders"][0]["tasks"]], [ids["held"]])
        self.assertEqual(body["total"], 2 + 1 + 1 + 1)

    def test_blocked_last_note_ignores_card_bookkeeping(self):
        ids = self._seed()
        k.write_release("v1", "OWNER", board="b1", create=True, tasks=[ids["blocked"]])
        k.set_blocker_kind([ids["blocked"]], "OWNER", "upstream")
        with WebServer() as web:
            _, _, body = web.request("GET", "/api/needs-me?board=b1")
        self.assertEqual(body["blocked"][0]["last_note"], "waiting on API key")

    def test_reaped_excludes_reclaimed(self):
        ids = self._seed()
        # a different agent has to force-steal a stale lease now; either way
        # reaped_at is cleared -> the task leaves the group
        k.claim("W2", task_id=ids["reaped"], force=True, note="stale holder replaced")
        with WebServer() as web:
            status, _, body = web.request("GET", "/api/needs-me?board=b1")
        self.assertEqual(status, 200)
        self.assertEqual(body["reaped"], [])

    def test_board_filter(self):
        self._seed()
        k.add_task("other board owner", lane="owner", board="b2")
        with WebServer() as web:
            status, _, body = web.request("GET", "/api/needs-me?board=b2")
        self.assertEqual(status, 200)
        self.assertEqual([t["title"] for t in body["owner_todo"]], ["other board owner"])
        self.assertEqual(body["blocked"], [])
        self.assertEqual(body["stale_holders"], [])


if __name__ == "__main__":
    unittest.main()
