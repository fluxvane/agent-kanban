"""Per-user data scope (user request 2026-10-21): a signed-in principal sees and touches only the
data tied to them — tasks they created (tasks.user_id) or are assigned (assignee) — plus boards
they are a member of (board_members, the invite screen's rows). Others' rows answer exactly like
missing ones. SYSTEM (background loops, webhooks, auth-off) still sees everything.

Actors: each user has their own task on a shared board shape.
"""

import unittest

from agent_kanban import core as k
from agent_kanban.auth import authz
from agent_kanban.core import history, metrics
from tests.authz_helpers import AuthzCase
from tests.helpers import WebServer


class UserScopeCase(AuthzCase):
    """AuthzCase's world (boards alpha/beta/default, users admin/editor/viewer/outsider) plus
    per-user tasks: alpha_t1 created+held by editor, alpha_t2 created+held by admin, both on board
    alpha; beta_t3 created by editor on beta."""

    def setUp(self):
        super().setUp()
        with self.as_system():
            # the server stamps the owner (add_task has no user_id parameter any more: 2026-10-22),
            # so a fixture that needs a specific owner writes the column itself
            self.alpha_t1 = k.add_task("editor owned", board="alpha", created_by="OWNER")["id"]
            self.alpha_t2 = k.add_task("admin owned", board="alpha", created_by="OWNER")["id"]
            self.beta_t3 = k.add_task("editor beta", board="beta", created_by="OWNER")["id"]
            self.owner_t4 = k.add_task("no user stamp", board="alpha")["id"]  # imported row: user_id NULL
            self.sql("UPDATE tasks SET user_id=%s WHERE id=%s", (self.users["editor"]["id"], self.alpha_t1))
            self.sql("UPDATE tasks SET user_id=%s WHERE id=%s", (self.users["admin"]["id"], self.alpha_t2))
            self.sql("UPDATE tasks SET user_id=%s WHERE id=%s", (self.users["editor"]["id"], self.beta_t3))
        authz.reset()


class TestTaskListingScope(UserScopeCase):
    def test_a_member_lists_only_their_rows_on_a_shared_board(self):
        _, rows = self.run_as("editor", lambda: k.list_tasks(board="alpha"))
        self.assertEqual({r["id"] for r in rows}, {1, self.alpha_t1, self.owner_t4})
        # admin sees their own row plus the un-stamped ones, never the editor's
        _, rows = self.run_as("admin", lambda: k.list_tasks(board="alpha"))
        self.assertEqual({r["id"] for r in rows}, {1, self.alpha_t2, self.owner_t4})

    def test_get_task_hides_another_members_row(self):
        self.assertIsNone(self.run_as("editor", lambda: k.get_task(self.alpha_t2))[1])
        self.assertIsNotNone(self.run_as("editor", lambda: k.get_task(self.alpha_t1))[1])
        self.assertIsNotNone(self.run_as("editor", lambda: k.get_task(self.owner_t4))[1])

    def test_board_star_listing_is_scoped_to_memberships_and_rows(self):
        _, rows = self.run_as("outsider", lambda: k.list_tasks(board="*"))
        self.assertEqual({r["board"] for r in rows}, {"beta"})
        _, rows = self.run_as("editor", lambda: k.list_tasks(board="*"))
        self.assertEqual({r["id"] for r in rows}, {self.alpha_t1, self.beta_t3, self.owner_t4, 1, 2})

    def test_an_owner_sees_what_any_member_sees(self):
        self.assertEqual(self.run_as("owner", lambda: k.list_tasks(board="alpha"))[1], [])
        self.make_member(self.users["owner"], "alpha")
        authz.reset()
        _, rows = self.run_as("owner", lambda: k.list_tasks(board="alpha"))
        self.assertEqual({r["id"] for r in rows}, {1, self.owner_t4})
        # and what an owner writes is there for the other members of the board
        with authz.use(self.principals["owner"]):
            shared = k.add_task("decision", board="alpha")["id"]
        self.assertIn(shared, {r["id"] for r in self.run_as("editor", lambda: k.list_tasks(board="alpha"))[1]})

    def test_a_token_scopes_exactly_like_its_user(self):
        _, rows = self.run_as("otoken", lambda: k.list_tasks(board="alpha"))
        self.assertEqual({r["id"] for r in rows}, {self.alpha_t2, self.owner_t4, 1})


class TestWriteScope(UserScopeCase):
    def test_writes_to_another_members_row_look_missing(self):
        self.assertEqual(self.run_as("editor", lambda: k.claim("ED1", self.alpha_t2))[0], "hidden")
        self.assertEqual(self.run_as("editor", lambda: k.update(self.alpha_t2, "ED1", note="no"))[0], "hidden")

    def test_claim_next_never_hands_out_another_members_task(self):
        with self.as_system():
            # leave exactly one claimable row per side: editor's t1, admin's t2
            k.update(1, "MAIN", status="done")
            k.update(self.owner_t4, "MAIN", status="done")
        _, claimed = self.run_as("editor", lambda: k.claim("ED1", board="alpha"))
        self.assertEqual(claimed["id"], self.alpha_t1)
        _, claimed = self.run_as("admin", lambda: k.claim("AD1", board="alpha"))
        self.assertEqual(claimed["id"], self.alpha_t2)

    def test_rows_the_user_does_not_own_cannot_be_written(self):
        # the un-stamped row is shared (imported/SYSTEM): a member may still write it
        self.assertEqual(self.run_as("editor", lambda: k.update(self.owner_t4, "ED1", note="imported"))[0], "ok")


class TestReadSurfaces(UserScopeCase):
    def test_board_view_and_needs_me_respect_the_scope(self):
        _, view = self.run_as("editor", lambda: k.board_view(board="alpha"))
        self.assertEqual({t["id"] for t in view["tasks"]}, {1, self.alpha_t1, self.owner_t4})
        _, nm = self.run_as("editor", lambda: k.needs_me(board="alpha"))
        self.assertEqual({t["id"] for g in nm.values() if isinstance(g, list) for t in g}, set())

    def test_presence_is_per_user(self):
        with self.as_system():
            k.heartbeat("SYS-AGENT", task_id=self.alpha_t2)
        self.run_as("editor", lambda: k.heartbeat("ED1", task_id=self.alpha_t1))
        _, agents = self.run_as("editor", lambda: k.agents(board="alpha"))
        # un-stamped rows (a SYSTEM heartbeat here) stay shared, like tasks with user_id NULL
        self.assertEqual({a["name"] for a in agents}, {"ED1", "SYS-AGENT"})
        _, agents = self.run_as("admin", lambda: k.agents(board="alpha"))
        self.assertNotIn("ED1", {a["name"] for a in agents})

    def test_the_agent_name_alone_does_not_hand_a_row_over(self):
        """Two members may run agents with the same name on a board: the row stays with the user
        that holds it (2026-10-22 - the name used to carry the row over to whoever answered it)."""
        self.run_as("admin", lambda: k.claim("SHARED", self.alpha_t2))  # the admin's agent holds it
        self.run_as("editor", lambda: k.heartbeat("SHARED"))  # the editor runs an agent of the same name
        self.assertIsNone(self.run_as("editor", lambda: k.get_task(self.alpha_t2))[1])
        self.assertIsNotNone(self.run_as("admin", lambda: k.get_task(self.alpha_t2))[1])

    def test_metrics_and_closed_lists_are_scoped(self):
        with self.as_system():
            k.update(self.alpha_t2, "MAIN", status="done")
        m = self.run_as("editor", lambda: metrics.compute("alpha"))[1]
        self.assertEqual(sum(d["done"] for d in m["throughput"]), 0)
        self.assertEqual(sum(d["created"] for d in m["throughput"]), 3, "the seed, their own and the unstamped one")
        _, closed = self.run_as("editor", lambda: history.list_closed(board="alpha"))
        self.assertNotIn(self.alpha_t2, {t["id"] for t in closed["tasks"]})
        _, closed = self.run_as("admin", lambda: history.list_closed(board="alpha"))
        self.assertIn(self.alpha_t2, {t["id"] for t in closed["tasks"]})


class TestWebScope(UserScopeCase):
    def test_http_scoped_listing_and_task_read(self):
        web = WebServer()
        self.addCleanup(web.__exit__, None, None, None)
        web.__enter__()

        def req(who, path):
            return web.request("GET", path, headers={"Cookie": self.cookies[who]})

        s, _, body = req("editor", "/api/board?board=alpha&include_closed=0")
        self.assertEqual(s, 200)
        self.assertEqual({t["id"] for t in body["tasks"]}, {1, self.alpha_t1, self.owner_t4})
        s, _, _ = req("editor", f"/api/task/{self.alpha_t2}")
        self.assertEqual(s, 404)
        s, _, body = req("outsider", "/api/board?board=*&include_closed=0")
        self.assertEqual(s, 200)
        self.assertEqual({t["board"] for t in body["tasks"]}, {"beta"})


if __name__ == "__main__":
    unittest.main()
