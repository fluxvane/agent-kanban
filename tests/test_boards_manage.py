"""Board management: create, details, edit (description / lanes / WIP), rename, archive, delete-when-empty.

Core functions (agent_kanban.core.boards) first, then the HTTP routes under a signed-in principal."""

import json
import unittest

from agent_kanban import core as k
from agent_kanban.auth import authz
from agent_kanban.core import boards
from agent_kanban.server import app as server
from agent_kanban.server import caching
from agent_kanban.storage import db
from tests.authz_helpers import AuthzCase
from tests.helpers import TempDBTestCase, WebServer

DETAIL_KEYS = {
    "name",
    "description",
    "lanes",
    "wip_limits",
    "created_at",
    "owner",
    "archived",
    "archived_at",
    "counts",
    "members_count",
    "my_role",
    "agents_live",
    "last_activity",
    "lane_counts",
}


def rows(q, args=None):
    with db.session("write") as c:
        cur = c.execute(q, args)
        return [dict(r) for r in cur.fetchall()] if cur.description else []


def beat(board):
    """A presence row for agent W1 on `board`."""
    with boards.request_board(board):
        k.heartbeat("W1")


class TestMigration(TempDBTestCase):
    def test_boards_gain_description_and_archived_at_additively(self):
        k.list_tasks()
        cols = {
            r["column_name"]: r
            for r in rows(
                "SELECT column_name, data_type, is_nullable, column_default FROM information_schema.columns "
                "WHERE table_schema=current_schema() AND table_name='boards'"
            )
        }
        self.assertEqual(cols["description"]["data_type"], "text")
        self.assertEqual(cols["description"]["is_nullable"], "NO")
        self.assertEqual(cols["archived_at"]["data_type"], "double precision")
        self.assertEqual(cols["archived_at"]["is_nullable"], "YES")
        # the pre-existing board row survives with the defaults
        d = boards.board_details("default")
        self.assertEqual((d["description"], d["archived"], d["archived_at"]), ("", False, None))

    def test_every_table_with_a_board_column_is_known_to_rename_and_delete(self):
        """A new table keyed by board must be added to rename_board and delete_board's dependants check."""
        k.list_tasks()
        tables = {
            r["table_name"]
            for r in rows(
                "SELECT table_name FROM information_schema.columns WHERE table_schema=current_schema() "
                "AND column_name='board' AND table_name <> 'boards'"
            )
        }
        # board_repos, docs and releases follow through their foreign keys (tests/test_repos.py, tests/test_docs.py,
        # tests/test_releases.py)
        self.assertEqual(
            tables, {"tasks", "presence", "task_archive", "board_members", "board_repos", "docs", "releases"}
        )


class TestCoreBoardManage(TempDBTestCase):
    def test_board_details_shape_and_stats(self):
        boards.create_board("proj", "the project")
        a = k.add_task("one", board="proj")["id"]
        k.add_task("two", board="proj", lane="owner")
        beat("proj")
        k.update(a, "OWNER", "cancelled")
        d = boards.board_details("proj")
        self.assertEqual(set(d), DETAIL_KEYS)
        self.assertEqual(d["name"], "proj")
        self.assertEqual(d["description"], "the project")
        self.assertEqual(d["lanes"], ["worker", "owner"])
        self.assertEqual(d["wip_limits"], {})
        self.assertEqual(d["counts"], {"cancelled": 1, "todo": 1})
        self.assertEqual(d["lane_counts"], {"worker": 1, "owner": 1})
        self.assertGreaterEqual(d["agents_live"], 1)
        self.assertEqual(d["agents_live"], rows("SELECT COUNT(*) AS n FROM presence WHERE board='proj'")[0]["n"])
        self.assertIsNotNone(d["last_activity"])
        self.assertFalse(d["archived"])
        self.assertIsNone(d["archived_at"])
        self.assertEqual(d["my_role"], "admin")
        self.assertIsInstance(d["created_at"], float)
        self.assertIsNone(d["owner"])  # created by SYSTEM

    def test_board_details_of_an_empty_board_has_zero_lane_counts(self):
        boards.create_board("empty")
        d = boards.board_details("empty")
        self.assertEqual((d["counts"], d["lane_counts"], d["agents_live"]), ({}, {"worker": 0, "owner": 0}, 0))
        self.assertIsNone(d["last_activity"])
        self.assertEqual(d["members_count"], 0)

    def test_missing_or_invalid_board_is_hidden_not_found(self):
        for name in ("nope", "Bad Board!", "*"):
            with self.subTest(name=name), self.assertRaises(authz.PermissionDenied) as cm:
                boards.board_details(name)
            self.assertTrue(cm.exception.hidden)

    def test_create_board_validates(self):
        with self.assertRaisesRegex(ValueError, "invalid board name"):
            boards.create_board("Bad Name!")
        with self.assertRaisesRegex(ValueError, "already exists"):
            boards.create_board("default")
        boards.create_board("dup")
        with self.assertRaisesRegex(ValueError, "already exists"):
            boards.create_board("dup")
        with self.assertRaisesRegex(ValueError, "description"):
            boards.create_board("long", "x" * (boards.DESCRIPTION_MAX + 1))
        with self.assertRaisesRegex(ValueError, "description"):
            boards.create_board("typed", 5)
        self.assertNotIn("long", [b["name"] for b in boards.list_boards()])

    def test_update_description_lanes_and_wip(self):
        boards.create_board("p")
        d = boards.update_board(
            "p", description="  new text ", add_lanes=["review", "qa"], wip_limits={"worker": 2, "review": 1}
        )
        self.assertEqual(d["description"], "new text")
        self.assertEqual(d["lanes"], ["worker", "owner", "review", "qa"])
        self.assertEqual(d["wip_limits"], {"worker": 2, "review": 1})
        d = boards.update_board("p", wip_limits={"worker": None}, add_lanes=["qa"], remove_lanes=["review"])
        self.assertEqual(d["lanes"], ["worker", "owner", "qa"])
        self.assertEqual(d["wip_limits"], {}, "clearing a limit and removing its lane both drop the entry")
        self.assertEqual(boards.update_board("p")["description"], "new text", "an empty edit changes nothing")
        # the new lane is usable
        self.assertEqual(k.add_task("t", board="p", lane="qa")["lane"], "qa")

    def test_update_rejects_bad_input_without_partial_writes(self):
        boards.create_board("p", "keep")
        bad = [
            ({"add_lanes": ["Bad Lane"]}, "invalid lane"),
            ({"add_lanes": "review"}, "add_lanes"),
            ({"remove_lanes": ["ghost"]}, "not a lane"),
            ({"wip_limits": {"ghost": 1}}, "not a lane"),
            ({"wip_limits": {"worker": -1}}, "wip limit"),
            ({"wip_limits": {"worker": True}}, "wip limit"),
            ({"wip_limits": {"worker": "2"}}, "wip limit"),
            ({"wip_limits": [1]}, "wip_limits"),
            ({"add_lanes": ["x"], "remove_lanes": ["x"]}, "both"),
            ({"description": 7}, "description"),
        ]
        for kwargs, msg in bad:
            with self.subTest(kwargs=kwargs), self.assertRaisesRegex(ValueError, msg):
                boards.update_board("p", description=kwargs.pop("description", None), **kwargs)
        d = boards.board_details("p")
        self.assertEqual((d["description"], d["lanes"], d["wip_limits"]), ("keep", ["worker", "owner"], {}))

    def test_remove_lane_refused_while_tasks_use_it_or_when_last(self):
        boards.create_board("p")
        open_id = k.add_task("open", board="p", lane="owner")["id"]
        with self.assertRaisesRegex(ValueError, r"lane 'owner'.*1 task"):
            boards.update_board("p", remove_lanes=["owner"])
        k.update(open_id, "OWNER", "cancelled")  # closed tasks still count
        with self.assertRaisesRegex(ValueError, r"lane 'owner'.*1 task"):
            boards.update_board("p", remove_lanes=["owner"])
        with self.assertRaisesRegex(ValueError, "last lane"):
            boards.update_board("p", remove_lanes=["worker", "owner"])
        self.assertEqual(boards.board_details("p")["lanes"], ["worker", "owner"])
        self.assertEqual(boards.update_board("p", remove_lanes=["worker"])["lanes"], ["owner"])

    def test_archive_hides_from_lists_and_refuses_new_tasks(self):
        boards.create_board("p")
        boards.create_board("q")
        d = boards.archive_board("p", True)
        self.assertTrue(d["archived"])
        self.assertIsInstance(d["archived_at"], float)
        first = d["archived_at"]
        self.assertEqual(boards.archive_board("p", True)["archived_at"], first, "archiving twice keeps the stamp")
        self.assertNotIn("p", [b["name"] for b in boards.list_boards()])
        listed = {b["name"]: b for b in boards.list_boards(include_archived=True)}
        self.assertTrue(listed["p"]["archived"])
        self.assertFalse(listed["q"]["archived"])
        with self.assertRaisesRegex(ValueError, "archived"):
            k.add_task("nope", board="p")
        d = boards.archive_board("p", False)
        self.assertEqual((d["archived"], d["archived_at"]), (False, None))
        self.assertIn("p", [b["name"] for b in boards.list_boards()])
        self.assertEqual(k.add_task("ok", board="p")["board"], "p")

    def test_list_boards_gains_description_and_archived(self):
        boards.create_board("p", "about p")
        row = {b["name"]: b for b in boards.list_boards()}["p"]
        self.assertEqual((row["description"], row["archived"]), ("about p", False))
        self.assertEqual(set(row), {"name", "lanes", "wip_limits", "counts", "description", "archived"})

    def test_default_board_cannot_be_archived_or_deleted(self):
        with self.assertRaisesRegex(ValueError, "default"):
            boards.archive_board("default", True)
        with self.assertRaisesRegex(ValueError, "default"):
            boards.delete_board("default")

    def test_delete_only_when_the_board_has_no_dependants(self):
        boards.create_board("p")
        tid = k.add_task("t", board="p")["id"]
        with self.assertRaisesRegex(ValueError, "task"):
            boards.delete_board("p")
        k.update(tid, "OWNER", "done")
        with self.assertRaisesRegex(ValueError, "task"):
            boards.delete_board("p")
        rows("DELETE FROM tasks WHERE id=%s", (tid,))
        rows("INSERT INTO task_archive(task_id, board, closed_at, payload) VALUES (900, 'p', 1, '{}')")
        with self.assertRaisesRegex(ValueError, "archive"):
            boards.delete_board("p")
        rows("DELETE FROM task_archive WHERE task_id=900")
        beat("p")
        with self.assertRaisesRegex(ValueError, "agent"):
            boards.delete_board("p")
        rows("DELETE FROM presence WHERE board='p'")
        self.assertEqual(boards.delete_board("p"), {"ok": True})
        self.assertNotIn("p", [b["name"] for b in boards.list_boards(include_archived=True)])
        with self.assertRaises(authz.PermissionDenied):
            boards.board_details("p")

    def test_delete_refused_when_any_other_table_keyed_by_board_has_rows(self):
        """Future tables keyed by board are covered by discovery, not by a hard-coded list."""
        boards.create_board("p")
        rows("CREATE TABLE board_extra (board TEXT PRIMARY KEY REFERENCES boards(name) ON UPDATE CASCADE)")
        rows("INSERT INTO board_extra(board) VALUES ('p')")
        with self.assertRaisesRegex(ValueError, "board_extra"):
            boards.delete_board("p")
        self.assertEqual(boards.board_details("p")["name"], "p")
        rows("DELETE FROM board_extra")
        self.assertEqual(boards.delete_board("p"), {"ok": True})

    def test_delete_removes_memberships_of_the_empty_board(self):
        boards.create_board("p")
        from agent_kanban.auth import identity

        u = identity.upsert_user("acme", "https://iam.example", "sub-1", "a@example.com", "A")
        rows("INSERT INTO board_members(board, user_id, role) VALUES ('p', %s, 'admin')", (u["id"],))
        self.assertEqual(boards.board_details("p")["members_count"], 1)
        boards.delete_board("p")
        self.assertEqual(rows("SELECT 1 FROM board_members WHERE board='p'"), [])

    def test_rename_keeps_every_dependant(self):
        boards.create_board("old", "desc")
        tid = k.add_task("t", board="old")["id"]
        beat("old")
        rows("INSERT INTO task_archive(task_id, board, closed_at, payload) VALUES (901, 'old', 1, '{}')")
        boards.rename_board("old", "new", "OWNER")
        self.assertEqual(boards.board_details("new")["description"], "desc")
        for table in ("tasks", "presence", "task_archive"):
            with self.subTest(table=table):
                self.assertEqual(rows(f"SELECT 1 FROM {table} WHERE board='old'"), [])
                self.assertEqual(len(rows(f"SELECT 1 FROM {table} WHERE board='new'")), 1)
        self.assertEqual(k.get_task(tid)["board"], "new")

    def test_board_edits_move_the_etag_change_token(self):
        boards.create_board("p")
        tokens = [caching._data_tag.value()]
        for step in (
            lambda: boards.update_board("p", description="changed"),
            lambda: boards.archive_board("p", True),
            lambda: boards.archive_board("p", False),
            lambda: boards.update_board("p", add_lanes=["extra"]),
        ):
            step()
            tokens.append(caching._data_tag.value())
        for before, after in zip(tokens, tokens[1:]):
            self.assertNotEqual(before, after)


class TestCoreUnderPrincipals(AuthzCase):
    def test_creator_becomes_owner_and_admin_member(self):
        with authz.use(self.principals["editor"]):
            d = boards.create_board("mine", "hello")
        self.assertEqual(d["owner"], {"id": self.users["editor"]["id"], "email": "editor@example.com"})
        self.assertEqual(d["members_count"], 1)
        self.assertEqual(d["my_role"], "admin")
        members = {r["user_id"]: r["role"] for r in self.sql("SELECT * FROM board_members WHERE board='mine'")}
        self.assertEqual(members, {self.users["editor"]["id"]: "admin"})

    def test_actors_and_admin_rights(self):
        for actor in ("anonymous", "revoked"):
            with self.subTest(actor=actor), self.assertRaises(authz.AuthRequired):
                self.run_as_raise(actor, lambda: boards.create_board("x1"))
        # a disabled user keeps a stale principal: boards are hidden from it and it cannot create any
        with authz.use(self.principals["disabled"]):
            for fn in (
                lambda: boards.update_board("alpha", description="x"),
                lambda: boards.archive_board("alpha", True),
                lambda: boards.delete_board("alpha"),
                lambda: boards.board_details("alpha"),
            ):
                with self.assertRaises(authz.PermissionDenied) as cm:
                    fn()
                self.assertTrue(cm.exception.hidden)
            with self.assertRaises(authz.PermissionDenied) as cm:
                boards.create_board("x2")
            self.assertFalse(cm.exception.hidden)
        with authz.use(self.principals["admin"]):
            self.assertEqual(boards.update_board("alpha", description="ok")["description"], "ok")
        with authz.use(self.principals["otoken"]):
            self.assertEqual(boards.board_details("alpha")["my_role"], "admin")

    def run_as_raise(self, actor, fn):
        with authz.use(self.principals[actor]):
            return fn()


class TestBoardRoutes(AuthzCase):
    def setUp(self):
        super().setUp()
        self.web = WebServer()
        self.web.__enter__()
        self.addCleanup(self.web.__exit__, None, None, None)

    def call(self, method, path, who="admin", body=None, headers=None):
        h = dict(headers or {})
        if who in self.cookies:
            h["Cookie"] = self.cookies[who]
        elif who in self.bearers:
            h["Authorization"] = f"Bearer {self.bearers[who]}"
        return self.web.request(method, path, body=body, headers=h)

    def test_route_table_has_every_new_route(self):
        for method, path, cls in (
            ("POST", "/api/boards", "write"),
            ("GET", "/api/boards/alpha", "read"),
            ("PUT", "/api/boards/alpha", "admin"),
            ("DELETE", "/api/boards/alpha", "admin"),
            ("POST", "/api/boards/alpha/rename", "admin"),
            ("POST", "/api/boards/alpha/archive", "admin"),
            ("GET", "/api/boards/alpha/members", "admin"),
            ("PUT", "/api/boards/alpha/members/3", "admin"),
            ("POST", "/api/boards/alpha/invites", "admin"),
        ):
            with self.subTest(route=f"{method} {path}"):
                self.assertEqual(server.route_class(method, path), cls)

    def test_anonymous_gets_401_everywhere(self):
        for method, path, body in (
            ("POST", "/api/boards", {"name": "z"}),
            ("GET", "/api/boards/alpha", None),
            ("PUT", "/api/boards/alpha", {"description": "x"}),
            ("DELETE", "/api/boards/alpha", None),
            ("POST", "/api/boards/alpha/rename", {"new_name": "z"}),
            ("POST", "/api/boards/alpha/archive", {"archived": True}),
        ):
            with self.subTest(route=f"{method} {path}"):
                self.assertEqual(self.call(method, path, who=None, body=body)[0], 401)

    def test_full_lifecycle(self):
        s, _, d = self.call("POST", "/api/boards", "editor", {"name": "proj", "description": "d1"})
        self.assertEqual(s, 200, d)
        self.assertEqual(set(d), DETAIL_KEYS)
        self.assertEqual((d["name"], d["description"], d["my_role"]), ("proj", "d1", "admin"))
        self.assertEqual(d["owner"]["email"], "editor@example.com")

        s, _, got = self.call("GET", "/api/boards/proj", "editor")
        self.assertEqual(s, 200, got)
        self.assertEqual(got["name"], "proj")
        # a board is invisible to non-members: same answer as a missing one
        self.assertEqual(self.call("GET", "/api/boards/proj", "viewer")[0], 404)

        s, _, d = self.call(
            "PUT",
            "/api/boards/proj",
            "editor",
            {"description": "d2", "add_lanes": ["review"], "wip_limits": {"review": 3}},
        )
        self.assertEqual(s, 200, d)
        self.assertEqual(
            (d["description"], d["lanes"], d["wip_limits"]), ("d2", ["worker", "owner", "review"], {"review": 3})
        )

        s, _, d = self.call("POST", "/api/boards/proj/archive", "editor", {"archived": True})
        self.assertEqual((s, d["archived"]), (200, True))
        _, _, listing = self.call("GET", "/api/boards", "editor")
        self.assertNotIn("proj", [b["name"] for b in listing])
        _, _, listing = self.call("GET", "/api/boards?archived=1", "editor")
        self.assertIn("proj", [b["name"] for b in listing])
        s, _, d = self.call("POST", "/api/add", "editor", {"title": "t", "board": "proj"})
        self.assertEqual(s, 400)
        self.assertIn("archived", d["error"])
        s, _, d = self.call("POST", "/api/boards/proj/archive", "editor", {"archived": False})
        self.assertEqual((s, d["archived"]), (200, False))

        s, _, d = self.call("POST", "/api/boards/proj/rename", "editor", {"new_name": "proj2"})
        self.assertEqual((s, d["name"]), (200, "proj2"), d)
        self.assertEqual(self.call("GET", "/api/boards/proj", "editor")[0], 404)

        s, _, d = self.call("DELETE", "/api/boards/proj2", "editor")
        self.assertEqual((s, d), (200, {"ok": True}))
        self.assertEqual(self.call("GET", "/api/boards/proj2", "editor")[0], 404)

    def test_errors(self):
        c = self.call
        self.assertEqual(c("GET", "/api/boards/nope", "admin")[0], 404)
        self.assertEqual(c("GET", "/api/boards/Bad%20Name", "admin")[0], 404)
        for method, path, body in (
            ("PUT", "/api/boards/nope", {"description": "x"}),
            ("DELETE", "/api/boards/nope", None),
            ("POST", "/api/boards/nope/archive", {"archived": True}),
            ("POST", "/api/boards/nope/rename", {"new_name": "zz"}),
        ):
            with self.subTest(route=f"{method} {path}"):
                self.assertEqual(c(method, path, "admin", body)[0], 404)
        s, _, d = c("POST", "/api/boards", "admin", {"name": "alpha"})
        self.assertEqual(s, 400)
        self.assertIn("already exists", d["error"])
        self.assertEqual(c("POST", "/api/boards", "admin", {"description": "no name"})[0], 400)
        self.assertEqual(c("POST", "/api/boards", "admin", {"name": "Bad Name"})[0], 400)
        self.assertEqual(c("PUT", "/api/boards/alpha", "admin", {"remove_lanes": ["nope"]})[0], 400)
        self.assertEqual(c("POST", "/api/boards/alpha/archive", "admin", {"archived": "yes"})[0], 400)
        self.assertEqual(c("POST", "/api/boards/alpha/archive", "admin", {})[0], 400)
        self.assertEqual(c("POST", "/api/boards/alpha/rename", "admin", {})[0], 400)
        s, _, d = c("POST", "/api/boards/alpha/rename", "admin", {"new_name": "beta"})
        self.assertEqual(s, 400)
        self.assertIn("already exists", d["error"])
        s, _, d = c("POST", "/api/boards/default/rename", "admin", {"new_name": "main"})
        self.assertEqual(s, 400)
        self.assertIn("default", d["error"])
        s, _, d = c("DELETE", "/api/boards/default", "admin")
        self.assertEqual(s, 400)
        s, _, d = c("DELETE", "/api/boards/alpha", "admin")
        self.assertEqual(s, 400)
        self.assertIn("task", d["error"])
        s, _, d = c("PUT", "/api/boards/alpha", "admin", {"remove_lanes": ["worker"]})
        self.assertEqual(s, 400)
        self.assertIn("task", d["error"])
        self.assertEqual(c("PUT", "/api/boards/alpha", "admin", "[1]", {"Content-Type": "application/json"})[0], 400)

    def test_details_json_is_plain_json(self):
        _, _, d = self.call("GET", "/api/boards/alpha", "viewer")
        json.dumps(d)
        self.assertEqual(d["counts"], {"todo": 1})
        self.assertEqual(d["lane_counts"], {"worker": 1, "owner": 0})


if __name__ == "__main__":
    unittest.main()
