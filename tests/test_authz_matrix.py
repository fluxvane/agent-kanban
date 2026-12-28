"""Login plus membership is the gate: a signed-in user and their token can read and write the
boards they belong to, and inside a board only rows they created or are assigned (rows stamped
by an owner, or un-stamped system rows, stay shared).

Disabled users and callers with no principal cannot. Members have no viewer/editor/admin split
and no worker/orchestrator token split; non-members get a hidden 'not found'.
"""

import os

from agent_kanban import core as k
from agent_kanban.auth import authz, identity
from agent_kanban.core import boards as b
from tests.authz_helpers import NO_PRINCIPAL, SIGNED_IN, AuthzCase


class TestLoginIsEnough(AuthzCase):
    def test_signed_in_members_and_tokens_can_read_and_write_their_boards(self):
        tid = self.fresh_task()
        owner_lane = self.fresh_task(lane="owner")
        for actor in SIGNED_IN:
            with self.subTest(actor=actor):
                if actor in ("outsider", "owner"):
                    continue  # not a member of alpha: covered below
                self.assertEqual(self.run_as(actor, lambda: k.list_tasks(board="*"))[0], "ok")
                self.assertIsNotNone(self.run_as(actor, lambda: k.get_task(tid))[1])
                self.assertEqual(self.run_as(actor, lambda: k.update(tid, "W1", note="same"))[0], "ok")
                self.assertEqual(self.run_as(actor, lambda: k.update(owner_lane, "W1", status="done"))[0], "ok")
                self.assertEqual(self.run_as(actor, lambda: k.add_task("new", board="alpha"))[0], "ok")
                self.assertEqual(self.run_as(actor, lambda: b.add_lane("alpha", "qa-" + actor))[0], "ok")

    def test_a_non_member_sees_nothing_of_a_board(self):
        tid = self.fresh_task()
        btask = self.fresh_task(board="beta")
        self.assertIsNone(self.run_as("outsider", lambda: k.get_task(tid))[1])
        self.assertEqual(self.run_as("outsider", lambda: k.list_tasks(board="*"))[0], "ok")
        self.assertEqual(self.run_as("outsider", lambda: k.update(tid, "W1", note="no"))[0], "hidden")
        self.assertEqual(self.run_as("outsider", lambda: k.add_task("no", board="alpha"))[0], "hidden")
        self.assertEqual(self.run_as("outsider", lambda: b.add_lane("alpha", "qa-out"))[0], "hidden")
        # the same actor works on a member board
        self.assertIsNotNone(self.run_as("outsider", lambda: k.get_task(btask))[1])
        self.assertEqual(self.run_as("outsider", lambda: k.update(btask, "W1", note="ok"))[0], "ok")

    def test_a_token_can_create_a_board_and_reassign(self):
        self.assertEqual(self.run_as("wtoken", lambda: k.add_task("from token", board="made-by-token"))[0], "ok")
        self.assertEqual(
            self.sql("SELECT owner_user_id FROM boards WHERE name='made-by-token'")[0]["owner_user_id"],
            self.users["editor"]["id"],
        )
        tid = self.fresh_task(claimed_by="W1")
        self.assertEqual(self.run_as("wtoken", lambda: k.update(tid, "W1", assignee="W2", lane="owner"))[0], "ok")

    def test_disabled_and_anonymous_cannot(self):
        tid = self.fresh_task()
        self.assertIsNone(self.run_as("disabled", lambda: k.get_task(tid))[1])
        self.assertEqual(self.run_as("disabled", lambda: k.update(tid, "W1", note="no"))[0], "hidden")
        for actor in NO_PRINCIPAL:
            self.assertEqual(self.run_as(actor, lambda: k.list_tasks())[0], "auth")

    def test_me_lists_member_boards_for_every_signed_in_principal(self):
        _, me = self.run_as("editor", authz.me)
        self.assertEqual(me["kind"], "user")
        self.assertFalse(me["is_owner"])
        self.assertEqual(set(me["boards"]), {"alpha", "beta", "default"})
        _, outsider_me = self.run_as("outsider", authz.me)
        self.assertEqual(set(outsider_me["boards"]), {"beta", "default"})
        _, token_me = self.run_as("wtoken", authz.me)
        self.assertEqual(token_me["kind"], "token")
        self.assertEqual(token_me["token_role"], "worker")
        self.assertEqual(set(token_me["boards"]), {"alpha", "beta", "default"})
        _, owner_me = self.run_as("owner", authz.me)
        self.assertTrue(owner_me["is_owner"])
        self.assertEqual(set(owner_me["boards"]), {"beta", "default"}, "an owner has no access beyond their boards")
        self.assertEqual(self.run_as("anonymous", authz.me)[0], "auth")

    def test_rename_moves_the_archive_row(self):
        self.sql("INSERT INTO task_archive(task_id, board, closed_at, payload) VALUES(5,'alpha',1,'{}')")
        self.assertEqual(self.run_as("editor", lambda: b.rename_board("alpha", "alpha2", "x"))[0], "ok")
        self.assertEqual(self.sql("SELECT board FROM task_archive WHERE task_id=5")[0]["board"], "alpha2")

    def test_bootstrap_admins_are_recorded_but_do_not_gate_access(self):
        os.environ["KANBAN_AUTH_BOOTSTRAP_ADMINS"] = "boot@example.com"
        boot = authz.apply_bootstrap(
            identity.upsert_user("p", "https://iam.example", "sub-boot", "Boot@Example.com", "Boot")
        )
        roles = {
            r["board"]: r["role"]
            for r in self.sql("SELECT board, role FROM board_members WHERE user_id=%s", (boot["id"],))
        }
        self.assertEqual(roles, {"alpha": "admin", "beta": "admin", "default": "admin"})

    def test_the_last_member_of_a_board_cannot_be_removed(self):
        # membership is flat (2026-10-22): the board keeps at least one member
        for key in ("viewer", "editor", "ghost"):
            uid = self.users[key]["id"]
            outcome, _ = self.run_as("admin", lambda uid=uid: authz.remove_member("alpha", uid))
            self.assertEqual(outcome, "ok")
        admin = self.users["admin"]["id"]
        outcome, msg = self.run_as("admin", lambda: authz.remove_member("alpha", admin))
        self.assertEqual(outcome, "error")
        self.assertIn("last member", msg)

    def test_only_the_admin_role_is_accepted(self):
        outcome, msg = self.run_as("editor", lambda: authz.set_member("alpha", 1, "god"))
        self.assertEqual(outcome, "error")
        self.assertIn("board roles were removed", msg)
