"""Review fixes (2026-10-22): the confirmed defects of the code + UI review, as regression tests.

[high] membership: the product dropped board roles (2026-10-07, "login is enough") but the members API
    still stored and displayed viewer/editor/admin. A "viewer" member was a full board admin while the
    API said otherwise, and the invite screen promised a restriction that did not exist.
[medium] add_task(user_id=...): a client could stamp a task with another user's id (or with none) and take
    the row out of that user's scope. The stamp is the server's job.
[medium] lease: with KANBAN_AUTH=required every claim stored lease_expires_at=NULL - no stale flag, no
    force-steal, no reaper, no "LEASE 17m left" in the UI. The lease follows the agent NAME's role,
    exactly as it does with the auth off.
[medium] holder: the per-user scope matched the agent NAME, so two users running agents with the same
    name on one board shared rows: the last user to use that name saw the other's tasks. A row
    belongs to the user that holds it (tasks.assignee_user_id).
"""

import inspect
import unittest

from agent_kanban import core as k
from agent_kanban.auth import authz
from agent_kanban.server import rpc
from tests.authz_helpers import AuthzCase


class TestMembershipHasNoRoles(AuthzCase):
    """Membership is flat: one role (admin), enforced and reported the same way."""

    def test_a_legacy_viewer_row_is_a_full_member_and_is_reported_as_one(self):
        uid = self.users["outsider"]["id"]
        self.sql("INSERT INTO board_members(board,user_id,role) VALUES('alpha',%s,'viewer')", (uid,))
        outcome, members = self.run_as("admin", lambda: authz.list_members("alpha"))
        self.assertEqual(outcome, "ok")
        rows = {m["email"]: m for m in members}
        self.assertEqual(rows["outsider@example.com"]["role"], "admin")
        self.assertEqual(rows["admin@example.com"]["role"], "admin")

    def test_set_member_stores_admin_and_refuses_a_role(self):
        uid = self.users["outsider"]["id"]
        outcome, _ = self.run_as("admin", lambda: authz.set_member("alpha", uid))
        self.assertEqual(outcome, "ok")
        row = self.sql("SELECT role FROM board_members WHERE board='alpha' AND user_id=%s", (uid,))
        self.assertEqual(row[0]["role"], "admin")
        outcome, msg = self.run_as("admin", lambda: authz.set_member("alpha", uid, "viewer"))
        self.assertEqual(outcome, "error")
        self.assertIn("board roles were removed", msg)

    def test_the_last_member_of_a_board_cannot_be_removed(self):
        for key in ("viewer", "editor", "ghost"):
            uid = self.users[key]["id"]
            outcome, _ = self.run_as("admin", lambda uid=uid: authz.remove_member("alpha", uid))
            self.assertEqual(outcome, "ok")
        outcome, msg = self.run_as("admin", lambda: authz.remove_member("alpha", self.users["admin"]["id"]))
        self.assertEqual(outcome, "error")
        self.assertIn("last member", msg)


class TestAddTaskCannotForgeTheOwner(AuthzCase):
    """The user stamp is the server's job: a client cannot put a task in someone else's scope."""

    def test_add_task_has_no_user_id_parameter(self):
        self.assertNotIn("user_id", inspect.signature(k.add_task).parameters)

    def test_a_remote_client_cannot_stamp_another_user(self):
        other = self.users["outsider"]["id"]
        outcome, _ = self.run_as(
            "editor",
            lambda: rpc.invoke("add_task", ["forged"], {"user_id": other}, "alpha"),
        )
        self.assertEqual(outcome, "error")
        self.assertEqual(self.sql("SELECT count(*) AS n FROM tasks WHERE user_id=%s", (other,))[0]["n"], 0)

    def test_a_task_is_stamped_with_the_caller(self):
        outcome, task = self.run_as("editor", lambda: k.add_task("mine", board="alpha"))
        self.assertEqual(outcome, "ok")
        row = self.sql("SELECT user_id FROM tasks WHERE id=%s", (task["id"],))[0]
        self.assertEqual(row["user_id"], self.users["editor"]["id"])


class TestTheHolderIsTheUserNotTheName(AuthzCase):
    """Two users may run agents with the same name on a shared board. The row belongs to the user
    that holds it, not to whoever answers to that name."""

    def test_the_same_agent_name_does_not_carry_a_row_to_another_user(self):
        _, task = self.run_as("editor", lambda: k.add_task("editor row", board="alpha"))
        self.run_as("editor", lambda: k.claim("W1", task["id"]))
        # the admin runs an agent with the same name on the same board
        self.run_as("admin", lambda: k.claim("W1", self.fresh_task(board="alpha")))
        self.assertIsNone(self.run_as("admin", lambda: k.get_task(task["id"]))[1])
        self.assertIsNotNone(self.run_as("editor", lambda: k.get_task(task["id"]))[1])

    def test_the_holder_sees_the_row_it_holds(self):
        _, task = self.run_as("editor", lambda: k.add_task("editor row", board="alpha"))
        self.run_as("editor", lambda: k.claim("W1", task["id"]))
        row = self.sql("SELECT assignee, assignee_user_id FROM tasks WHERE id=%s", (task["id"],))[0]
        self.assertEqual((row["assignee"], row["assignee_user_id"]), ("W1", self.users["editor"]["id"]))


class TestPresenceIsPerUser(AuthzCase):
    """Two users may run agents with the same name on one board: each keeps its own row."""

    def test_two_users_with_the_same_agent_name_keep_their_own_row(self):
        for actor in ("editor", "admin"):
            outcome, _ = self.run_as(actor, lambda: k.heartbeat("W1"))
            self.assertEqual(outcome, "ok")
        rows = self.sql("SELECT user_id FROM presence WHERE name='W1'")
        self.assertEqual(len(rows), 2, "one presence row per user, not one per name")
        _, mine = self.run_as("editor", lambda: k.agents(board="*"))
        self.assertEqual([a["name"] for a in mine], ["W1"])
        self.assertEqual(mine[0]["user"], "editor@example.com")
        with self.as_system():
            every = k.agents(board="*")
        self.assertEqual(
            sorted(a["user"] for a in every if a["name"] == "W1"),
            ["admin@example.com", "editor@example.com"],
        )


class TestLeaseFollowsTheAgentName(AuthzCase):
    """The lease is a liveness mechanism: it follows the agent's name, not the caller's authority."""

    def test_a_worker_claim_gets_a_lease(self):
        tid = self.fresh_task()
        outcome, _ = self.run_as("editor", lambda: k.claim("W1", tid))
        self.assertEqual(outcome, "ok")
        row = self.sql("SELECT lease_expires_at FROM tasks WHERE id=%s", (tid,))[0]
        self.assertIsNotNone(row["lease_expires_at"])

    def test_the_heartbeat_extends_the_lease(self):
        clock = self.fake_clock()
        tid = self.fresh_task()
        self.run_as("editor", lambda: k.claim("W1", tid))
        first = self.sql("SELECT lease_expires_at FROM tasks WHERE id=%s", (tid,))[0]["lease_expires_at"]
        clock.advance(60)
        outcome, _ = self.run_as("editor", lambda: k.heartbeat("W1", tid))
        self.assertEqual(outcome, "ok")
        after = self.sql("SELECT lease_expires_at FROM tasks WHERE id=%s", (tid,))[0]["lease_expires_at"]
        self.assertGreater(after, first)

    def test_an_orchestrator_claim_holds_the_task_without_a_lease(self):
        tid = self.fresh_task()
        outcome, _ = self.run_as("editor", lambda: k.claim("MAIN", tid))
        self.assertEqual(outcome, "ok")
        row = self.sql("SELECT lease_expires_at FROM tasks WHERE id=%s", (tid,))[0]
        self.assertIsNone(row["lease_expires_at"])

    def test_an_expired_lease_can_be_stolen(self):
        clock = self.fake_clock()
        tid = self.fresh_task()
        self.run_as("editor", lambda: k.claim("W1", tid, lease_secs=1))
        clock.advance(1.3)
        outcome, _ = self.run_as("editor", lambda: k.claim("W2", tid))
        self.assertEqual(outcome, "error")
        outcome, _ = self.run_as("editor", lambda: k.claim("W2", tid, force=True, note="W1 gone"))
        self.assertEqual(outcome, "ok")
        row = self.sql("SELECT assignee, status FROM tasks WHERE id=%s", (tid,))[0]
        self.assertEqual((row["assignee"], row["status"]), ("W2", "claimed"))


if __name__ == "__main__":
    unittest.main()
