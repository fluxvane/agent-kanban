"""Needs-me `jira_pending` lists anchors whose Jira push is waiting_user or failed."""

import time
import unittest

from agent_kanban import core as k
from agent_kanban.storage import db
from tests.authz_helpers import AuthzCase
from tests.helpers import TempDBTestCase


def _anchor(task_id, state, code="", key="PROJ-1"):
    with db.session("write") as c:
        c.execute(
            "INSERT INTO jira_sync(task_id, issue_key, state, last_error_code, updated_at) VALUES(%s,%s,%s,%s,%s)",
            (task_id, key, state, code, time.time()),
        )


class TestJiraPending(TempDBTestCase):
    def test_lists_waiting_and_failed_only(self):
        waiting = k.add_task("waiting", board="b1")
        failed = k.add_task("failed", board="b1")
        idle = k.add_task("idle", board="b1")
        queued = k.add_task("queued", board="b1")
        plain = k.add_task("plain", board="b1")
        _anchor(waiting["id"], "waiting_user", key="PROJ-1")
        _anchor(failed["id"], "failed", code="no_transition", key="PROJ-2")
        _anchor(idle["id"], "idle", key="PROJ-3")
        _anchor(queued["id"], "queued", key="PROJ-4")
        out = k.needs_me("b1")
        by_id = {t["id"]: t for t in out["jira_pending"]}
        self.assertEqual(set(by_id), {waiting["id"], failed["id"]})
        self.assertNotIn(plain["id"], by_id)
        self.assertEqual(
            by_id[failed["id"]]["jira"],
            {"state": "failed", "last_error_code": "no_transition", "issue_key": "PROJ-2"},
        )
        self.assertEqual(by_id[waiting["id"]]["jira"]["state"], "waiting_user")
        self.assertNotIn("_jira_state", by_id[waiting["id"]])
        self.assertIn("links", by_id[waiting["id"]])  # hydrated
        self.assertEqual(out["total"], 2)

    def test_existing_keys_unchanged(self):
        out = k.needs_me("b1")
        for key in ("owner_todo", "blocked", "reaped", "stale_holders", "total", "jira_pending"):
            self.assertIn(key, out)
        self.assertEqual(out["jira_pending"], [])

    def test_total_counts_jira_pending(self):
        k.add_task("owner", lane="owner", board="b1")
        t = k.add_task("anchor", board="b1")
        _anchor(t["id"], "failed", code="http_500")
        self.assertEqual(k.needs_me("b1")["total"], 2)

    def test_board_scoped(self):
        t = k.add_task("other board", board="b2")
        _anchor(t["id"], "failed")
        self.assertEqual(k.needs_me("b1")["jira_pending"], [])
        self.assertEqual(len(k.needs_me("*")["jira_pending"]), 1)

    def test_round_trips(self):
        t = k.add_task("anchor", board="b1")
        with db.count_round_trips() as before:
            k.needs_me("b1")
        _anchor(t["id"], "waiting_user")
        with db.count_round_trips() as after:
            k.needs_me("b1")
        self.assertEqual(after["round_trips"], before["round_trips"], "jira_pending rides in round trip 1")


class TestJiraPendingHiddenBoards(AuthzCase):
    def test_read_filter_scopes_jira_pending(self):
        a = self.fresh_task(board="alpha", title="alpha anchor")
        b = self.fresh_task(board="beta", title="beta anchor")
        _anchor(a, "failed", key="PROJ-1")
        _anchor(b, "failed", key="PROJ-2")
        # outsider is a beta/default member only: the alpha anchor stays hidden
        outcome, out = self.run_as("outsider", lambda: k.needs_me("*"))
        self.assertEqual(outcome, "ok")
        self.assertEqual([t["id"] for t in out["jira_pending"]], [b])
        outcome, out = self.run_as("viewer", lambda: k.needs_me("alpha"))
        self.assertEqual([t["id"] for t in out["jira_pending"]], [a])
        self.assertEqual(self.run_as("anonymous", lambda: k.needs_me("*"))[0], "auth")
        outcome, out = self.run_as("disabled", lambda: k.needs_me("*"))
        self.assertEqual(out["jira_pending"], [], "a disabled user sees no board")


if __name__ == "__main__":
    unittest.main()
