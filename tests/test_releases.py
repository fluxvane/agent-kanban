"""Releases (the roadmap of a board): dates, counts, membership, the release gate, epics, access, gc and boards,
and the MCP, CLI and remote surfaces."""

import json
import os
import subprocess
import sys
import time
import unittest
from datetime import date, datetime, timedelta
from unittest import mock

from agent_kanban import core as k
from agent_kanban.auth import authz
from agent_kanban.client import remote
from agent_kanban.core import boards, releases
from agent_kanban.storage import gc
from tests.authz_helpers import AuthzCase
from tests.helpers import McpClient, McpToolError, TempDBTestCase, WebServer

NOON = datetime(2026, 3, 10, 12, 0).timestamp()


def day(offset):
    return (date(2026, 3, 10) + timedelta(days=offset)).isoformat()


def add(title="t", **kw):
    return k.add_task(title, **kw)["id"]


def make(release="v1", **kw):
    return k.write_release(release, "MAIN", create=True, **kw)


def change(release="v1", **kw):
    return k.write_release(release, "MAIN", **kw)


class TestDatesAndNames(TempDBTestCase):
    def setUp(self):
        super().setUp()
        self.fake_clock(NOON)

    def test_date_order_with_the_undated_last_and_cancelled_left_out(self):
        for name, target in (("later", day(20)), ("someday", ""), ("sooner", day(1)), ("dropped", day(2))):
            make(name, target_date=target)
        change("dropped", status="cancelled")
        self.assertEqual([r["name"] for r in k.list_releases()["releases"]], ["sooner", "later", "someday"])
        self.assertEqual(
            [r["name"] for r in k.list_releases(status="all")["releases"]], ["sooner", "dropped", "later", "someday"]
        )
        self.assertEqual([r["name"] for r in k.list_releases(status="cancelled")["releases"]], ["dropped"])

    def test_late_means_past_the_date_with_open_cards(self):
        cases = {
            "past-open": (day(-1), "planned", True, True),
            "past-done": (day(-1), "planned", False, False),
            "today": (day(0), "active", True, False),
            "shipped": (day(-1), "released", True, False),
            "dropped": (day(-1), "cancelled", True, False),
            "undated": ("", "active", True, False),
        }
        for name, (target, status, is_open, _) in cases.items():
            tid = add(name)
            if not is_open:
                k.update(tid, "MAIN", "done")
            make(name, target_date=target, status=status, tasks=[tid], force=True)
        got = {r["name"]: r for r in k.list_releases(status="all")["releases"]}
        self.assertEqual({n: r["late"] for n, r in got.items()}, {n: c[3] for n, c in cases.items()})
        self.assertEqual((got["past-open"]["days_left"], got["today"]["days_left"]), (-1, 0))
        self.assertIsNone(got["undated"]["days_left"])

    def test_bad_input(self):
        make("v1")
        for kw, msg in (
            ({"release": "V1", "create": True}, "already exists"),
            ({"release": "  ", "create": True}, "release name"),
            ({"release": "none", "create": True}, "release name"),
            ({"release": "x" * 81, "create": True}, "release name"),
            ({"release": "v2", "create": True, "target_date": "2026-02-30"}, "YYYY-MM-DD"),
            ({"release": "v2", "create": True, "target_date": "20260301"}, "YYYY-MM-DD"),
            ({"release": "v2", "create": True, "status": "shipped"}, "status must be"),
            ({"release": "v2", "create": True, "doc": "nope"}, "doc 'nope' not found"),
            ({"release": "v2", "create": True, "goal": "x" * 501}, "goal"),
            ({"release": "nope", "status": "active"}, "release 'nope' not found"),
            ({"release": "v1"}, "nothing to change"),
            ({"release": "v1", "tasks": [999]}, "task 999 not found"),
        ):
            with self.subTest(kw=kw), self.assertRaisesRegex(ValueError, msg):
                k.write_release(agent="MAIN", **kw)
        self.assertEqual([r["name"] for r in k.list_releases()["releases"]], ["v1"])

    def test_fields_change_and_clear_and_a_rename_keeps_the_cards(self):
        tid = add()
        k.write_doc("plan", "A", body="x")
        make("v1", target_date=day(3), goal="ship it", doc="plan", tasks=[tid])
        change("v1", name="v1.0")
        r = k.get_release("V1.0")
        self.assertEqual((r["goal"], r["doc"], r["target_date"]), ("ship it", "plan", day(3)))
        self.assertEqual([c["id"] for c in r["cards"]], [tid])
        self.assertEqual(k.get_task(tid)["release"], "v1.0")
        change("v1.0", target_date="", goal="", doc="")
        r = k.get_release("v1.0")
        self.assertEqual((r["goal"], r["doc"], r["target_date"], r["days_left"]), ("", None, "", None))
        make("other")
        with self.assertRaisesRegex(ValueError, "already exists"):
            change("other", name="v1.0")

    def test_a_retry_with_the_same_op_id_is_not_a_second_release(self):
        first = k.write_release("v1", "MAIN", create=True, op_id="x")
        self.assertEqual(k.write_release("v1", "MAIN", create=True, op_id="x"), first)


class TestMembership(TempDBTestCase):
    def test_a_card_is_in_one_release_and_the_timeline_says_which(self):
        tid = add()
        make("v1", tasks=[tid])
        make("v2")
        out = change("v2", tasks=[tid])
        self.assertEqual(out["added"], [tid])
        self.assertEqual(k.get_release("v1")["cards"], [])
        self.assertEqual([c["id"] for c in k.get_release("v2")["cards"]], [tid])
        self.assertEqual(change("v2", tasks=[tid])["added"], [], "already there")
        self.assertEqual(change("v1", remove_tasks=[tid])["removed"], [], "not in v1")
        self.assertEqual(k.get_task(tid)["release"], "v2")
        k.update(tid, "MAIN", release="v1")
        k.update(tid, "MAIN", release="")
        self.assertEqual(k.get_task(tid)["release"], "")
        messages = [e["message"] for e in k.get_task(tid)["events"] if e["kind"] == "release"]
        self.assertEqual(
            list(reversed(messages)), ["added to v1", "moved from v1 to v2", "moved from v2 to v1", "removed from v1"]
        )

    def test_add_and_list_by_release(self):
        make("v1")
        inside = k.add_task("inside", release="v1")
        parked = k.add_task("parked", release="V1", status="backlog")
        add("outside")
        self.assertEqual(inside["release"], "v1")
        self.assertEqual([t["id"] for t in k.list_tasks(release="v1")], [inside["id"]])
        self.assertEqual(
            [t["id"] for t in k.list_tasks(release="v1", include_backlog=True)], [inside["id"], parked["id"]]
        )
        self.assertEqual(k.count_tasks(release="v1"), 1)
        rows = [k.compact_list_item(t) for t in k.list_tasks()]
        self.assertEqual([r.get("release") for r in rows], ["v1", None])
        with self.assertRaisesRegex(ValueError, "release 'nope' not found"):
            k.add_task("x", release="nope")
        self.assertEqual(len(k.list_tasks(include_backlog=True)), 3, "a refused add creates nothing")

    def test_a_worker_moves_only_its_own_card(self):
        make("v1")
        tid = add()
        with self.assertRaisesRegex(ValueError, "not the assignee"):
            k.update(tid, "W1", release="v1")

    def test_show_counts_blocked_cards_and_waits_that_leave_the_release(self):
        outside, finished = add("outside"), add("finished")
        k.update(finished, "MAIN", "done")
        first = add("first")
        stuck = add("stuck", depends_on=[first, outside, finished])
        k.update(stuck, "MAIN", "blocked", blocker_kind="decision", note="?")
        infra = add("infra")
        k.update(infra, "MAIN", "blocked", blocker_kind="infra", note="!")
        make("v1", tasks=[first, stuck, infra, finished])
        r = k.get_release("v1")
        self.assertEqual(r["counts"], {"todo": 1, "blocked": 2, "done": 1})
        cards = {c["id"]: c for c in r["cards"]}
        self.assertEqual((cards[stuck]["blocker_kind"], cards[infra]["blocker_kind"]), ("decision", "infra"))
        self.assertEqual(cards[stuck]["waits_for"], [outside])
        self.assertNotIn("waits_for", cards[first])
        self.assertEqual((r["progress"], r["open"]), ({"done": 1, "total": 4}, 3))
        self.assertEqual((r["blocked"], r["decisions"]), (2, 1))
        listed = k.list_releases()["releases"][0]
        self.assertEqual((listed["blocked"], listed["decisions"], listed["progress"]), (2, 1, r["progress"]))

    def test_releasing_with_open_cards_needs_force_and_names_them(self):
        done, blocked, todo = add(), add(), add()
        k.update(done, "MAIN", "done")
        k.update(blocked, "MAIN", "blocked", blocker_kind="credential", note="key")
        make("v1", tasks=[done, blocked])
        with self.assertRaisesRegex(
            ValueError, rf"2 open card\(s\): #{blocked} \(blocked: credential\), #{todo} \(todo\).*--force"
        ):
            change("v1", status="released", tasks=[todo])
        r = k.get_release("v1")
        self.assertEqual((r["status"], r["progress"]["total"]), ("planned", 2), "nothing was written")
        self.assertEqual(change("v1", status="released", force=True)["status"], "released")
        self.assertEqual(change("v1", goal="after the fact")["status"], "released", "no second confirmation")
        with self.assertRaisesRegex(ValueError, "open card"):
            make("born-released", status="released", tasks=[todo])
        self.assertEqual([r["name"] for r in k.list_releases(status="all")["releases"]], ["v1"])

    def test_releasing_a_finished_release_needs_no_force(self):
        tid = add()
        k.update(tid, "MAIN", "cancelled")
        make("v1", tasks=[tid])
        self.assertEqual(change("v1", status="released")["status"], "released")


class TestEpics(TempDBTestCase):
    def setUp(self):
        super().setUp()
        self.epic = add("epic", type="epic")
        self.open, self.parked, self.done, self.planned = (add(t, parent_id=self.epic) for t in "abcd")
        k.update(self.parked, "MAIN", "backlog")
        k.update(self.done, "MAIN", "done")
        make("v2", tasks=[self.planned])
        make("v1")

    def in_release(self, name="v1"):
        return [c["id"] for c in k.get_release(name)["cards"]]

    def test_an_epic_comes_alone_and_offers_its_open_unplanned_children(self):
        out = change("v1", tasks=[self.epic])
        self.assertEqual(out["release_offer"], [self.open, self.parked])
        self.assertEqual(self.in_release(), [self.epic])
        again = k.update(self.epic, "MAIN", release="v1")
        self.assertEqual(again["release_offer"], [self.open, self.parked])
        self.assertEqual(self.in_release(), [self.epic])

    def test_with_children_adds_them_and_leaves_a_card_planned_elsewhere(self):
        out = k.update(self.epic, "MAIN", release="v1", with_children=True)
        self.assertNotIn("release_offer", out)
        self.assertEqual(self.in_release(), [self.epic, self.open, self.parked])
        self.assertEqual(self.in_release("v2"), [self.planned])

    def test_confirming_an_offer_leaves_a_child_planned_elsewhere_meanwhile(self):
        out = change("v1", tasks=[self.epic])
        self.assertEqual(out["release_offer_of"], [self.epic])
        change("v2", tasks=[self.open])  # a teammate, while the confirmation is open
        change("v1", tasks=out["release_offer_of"], with_children=True)
        self.assertEqual(self.in_release(), [self.epic, self.parked])
        self.assertIn(self.open, self.in_release("v2"))

    def test_a_child_planned_between_the_pick_and_the_insert_stays_there(self):
        adopt = releases._adopt_stmt

        def planned_first(ids, *rest):
            change("v2", tasks=[self.open])
            return adopt(ids, *rest)

        with mock.patch.object(releases, "_adopt_stmt", planned_first):
            out = change("v1", tasks=[self.epic], with_children=True)
        self.assertEqual(out["added"], [self.epic, self.parked])
        self.assertIn(self.open, self.in_release("v2"))

    def test_a_rename_is_seen_by_task_polling(self):
        change("v1", tasks=[self.open])
        cursor = k.last_event_id()
        change("v1", name="spring")
        self.assertEqual([t["id"] for t in k.list_tasks(since=cursor)], [self.open])

    def test_with_children_through_the_release_write(self):
        out = change("v1", tasks=[self.epic], with_children=True)
        self.assertEqual(out["added"], [self.epic, self.open, self.parked])
        self.assertNotIn("release_offer", out)

    def test_a_story_offers_nothing(self):
        story = add("story", type="story")
        add("sub", parent_id=story)
        self.assertNotIn("release_offer", change("v1", tasks=[story]))


class TestBoards(TempDBTestCase):
    def test_a_release_of_another_board_is_refused(self):
        mine = add(board="one")
        theirs = add(board="two")
        make("v1", board="two", tasks=[theirs])
        with self.assertRaisesRegex(ValueError, "release 'v1' not found on board 'one'"):
            k.update(mine, "MAIN", release="v1")
        with self.assertRaisesRegex(ValueError, "release 'v1' not found on board 'one'"):
            k.add_task("x", board="one", release="v1")
        make("v1", board="one")
        with self.assertRaisesRegex(ValueError, f"task {theirs} not found on board 'one'"):
            change("v1", board="one", tasks=[theirs])
        self.assertEqual(k.get_task(theirs)["release"], "v1")
        self.assertEqual(k.get_release("v1", board="one")["cards"], [])
        self.assertEqual([r["board"] for r in k.list_releases(board="*")["releases"]], ["one", "two"])
        with self.assertRaisesRegex(ValueError, "one board"):
            k.get_release("v1", board="*")

    def test_archived_cards_still_count(self):
        epic = add("epic", type="epic")
        done, dropped, left = add("done"), add("dropped"), add("left")
        k.update(done, "MAIN", "done")
        k.update(dropped, "MAIN", "cancelled")
        make("v1", tasks=[done, dropped, left, epic])
        gc.run(now=time.time() + 30 * 86400)
        self.assertIsNone(k.get_task(done))
        r = k.get_release("v1")
        self.assertEqual(r["progress"], {"done": 1, "total": 4})
        self.assertEqual(r["counts"], {"done": 1, "cancelled": 1, "todo": 2})
        self.assertEqual(change("v1", remove_tasks=[done])["removed"], [done])
        self.assertEqual(change("v1", tasks=[done])["added"], [done], "an archived card can still be planned")

    def test_rename_keeps_the_releases_and_delete_takes_empty_ones_along(self):
        tid = add(board="old")
        make("v1", board="old", tasks=[tid])
        boards.rename_board("old", "new", "OWNER")
        self.assertEqual([c["id"] for c in k.get_release("v1", board="new")["cards"]], [tid])
        boards.create_board("bare")
        make("plan", board="bare")
        self.assertEqual(boards.delete_board("bare"), {"ok": True})
        boards.create_board("bare")
        self.assertEqual(k.list_releases(board="bare")["releases"], [])

    def test_an_archived_board_takes_no_new_release(self):
        add(board="a")
        boards.archive_board("a")
        with self.assertRaisesRegex(ValueError, "archived"):
            make("v1", board="a")


class TestConcurrentMove(TempDBTestCase):
    def test_removing_a_card_that_just_moved_leaves_it_where_it_went(self):
        card = add()
        make("v1", tasks=[card])
        make("v2")
        leave = releases._leave_stmt

        def moved_first(ids, release_id):
            change("v2", tasks=[card])  # commits on its own connection, after the removal read the membership
            return leave(ids, release_id)

        with mock.patch.object(releases, "_leave_stmt", moved_first):
            out = change("v1", remove_tasks=[card])
        self.assertEqual(out["removed"], [])
        self.assertEqual([c["id"] for c in k.get_release("v2")["cards"]], [card])
        events = [e["message"] for e in k.get_task(card)["events"] if e["kind"] == "release"]
        self.assertNotIn("removed from v1", events)


class TestAccess(AuthzCase):
    def setUp(self):
        super().setUp()
        with self.as_system():
            make("v1", board="alpha")

    def test_a_hidden_board_answers_like_a_missing_one(self):
        calls = (
            lambda b: k.list_releases(board=b),
            lambda b: k.get_release("v1", board=b),
            lambda b: k.write_release("v1", "W", board=b, goal="x"),
        )
        with authz.use(self.principals["outsider"]):
            for call in calls:
                with self.assertRaises(authz.PermissionDenied) as hidden:
                    call("alpha")
                with self.assertRaises(authz.PermissionDenied) as missing:
                    call("nowhere")
                self.assertTrue(hidden.exception.hidden)
                self.assertEqual(str(hidden.exception).replace("alpha", "nowhere"), str(missing.exception))
            with self.assertRaisesRegex(authz.PermissionDenied, "board 'alpha' not found"):
                k.write_release("v2", "W", board="alpha", create=True)
            self.assertEqual(k.list_releases(board="*")["releases"], [])
        with self.assertRaises(authz.AuthRequired):
            k.list_releases(board="alpha")

    def test_a_hidden_dependency_does_not_tell_whether_it_is_in_the_release(self):
        with authz.use(self.principals["viewer"]):
            inside = k.add_task("private, in the release", board="alpha")["id"]
            outside = k.add_task("private, not in it", board="alpha")["id"]
            k.write_release("v1", "W1", board="alpha", tasks=[inside])
        with self.as_system():
            card = k.add_task("shared", board="alpha")["id"]
            k.update(card, "OWNER", add_depends_on=[inside, outside])
            self.sql("UPDATE tasks SET user_id=%s WHERE id=%s", (self.users["editor"]["id"], card))
            k.write_release("v1", "OWNER", board="alpha", tasks=[card])
        with authz.use(self.principals["editor"]):
            (row,) = k.get_release("v1", board="alpha")["cards"]
        self.assertEqual(row["waits_for"], [inside, outside])

    def test_cards_another_user_may_not_see_are_left_out(self):
        with authz.use(self.principals["viewer"]):
            secret = k.add_task("private", board="alpha")["id"]
            k.write_release("v1", "W1", board="alpha", tasks=[secret])
            self.assertEqual(k.get_release("v1", board="alpha")["progress"]["total"], 1)
        with authz.use(self.principals["editor"]):
            r = k.get_release("v1", board="alpha")
            self.assertEqual((r["cards"], r["progress"]["total"]), ([], 0))
            self.assertEqual(k.list_releases(board="alpha")["releases"][0]["open"], 0)
            with self.assertRaisesRegex(ValueError, f"task {secret} not found"):
                k.write_release("v1", "W2", board="alpha", remove_tasks=[secret])


class TestSurfaces(TempDBTestCase):
    def cli(self, *args, code=0):
        r = subprocess.run([sys.executable, "-m", "agent_kanban", *args], capture_output=True, text=True)
        self.assertEqual(r.returncode, code, r.stderr)
        return r

    def test_mcp_tools(self):
        with McpClient(self.dbpath) as mcp:
            epic = mcp.tool("kanban_add", title="epic", type="epic")["id"]
            child = mcp.tool("kanban_add", title="child", parent_id=epic)["id"]
            mcp.tool("kanban_release_write", release="v1", agent="MAIN", create=True, target_date="2030-01-01")
            got = mcp.tool("kanban_update", id=epic, agent="MAIN", release="v1")
            self.assertEqual((got["release"], got["release_offer"]), ("v1", [child]))
            mcp.tool("kanban_update", id=epic, agent="MAIN", release="v1", with_children="true")
            self.assertEqual(len(mcp.tool("kanban_list", release="v1")), 2)
            born = mcp.tool("kanban_add", title="born inside", release="v1")
            self.assertEqual(born["release"], "v1")
            mcp.tool("kanban_update", id=child, agent="MAIN", status="done")
            self.assertEqual(
                [c["id"] for c in mcp.tool("kanban_release_show", release="v1")["cards"]], [epic, born["id"]]
            )
            self.assertEqual(len(mcp.tool("kanban_release_show", release="v1", full=True)["cards"]), 3)
            with self.assertRaisesRegex(McpToolError, "force=true"):
                mcp.tool("kanban_release_write", release="v1", agent="MAIN", status="released")
            out = mcp.tool("kanban_release_write", release="v1", agent="MAIN", status="released", force=True)
            self.assertEqual(out["status"], "released")
            self.assertEqual(mcp.tool("kanban_release_list")["releases"][0]["progress"], {"done": 1, "total": 3})
            mcp.tool("kanban_update", id=born["id"], agent="MAIN", release="")
            self.assertNotIn("release", mcp.tool("kanban_get", id=born["id"], compact=True))

    def test_cli(self):
        epic = add("epic", type="epic")
        child = add("child", parent_id=epic)
        self.cli("release", "add", "v1", "--date", "2030-01-31", "--goal", "Sharing")
        r = self.cli("update", str(epic), "MAIN", "--release", "v1")
        self.assertIn(f"#{child}", r.stderr)
        self.assertIn("--with-children", r.stderr)
        self.cli("release", "update", "v1", "--task", str(epic), "--with-children")
        self.assertIn(f"created #{child + 1}", self.cli("add", "born", "--release", "v1").stdout)
        listed = self.cli("list", "--release", "v1").stdout
        self.assertIn("3 task(s)", listed)
        self.assertIn("v1  [planned]  2030-01-31", self.cli("release", "list").stdout)
        k.update(child, "MAIN", "blocked", blocker_kind="external", note="vendor")
        shown = self.cli("release", "show", "v1").stdout
        self.assertIn(f"blocked:\n  #{child}    [blocked: external] child", shown)
        r = self.cli("release", "update", "v1", "--status", "released", code=2)
        self.assertIn("3 open card(s)", r.stderr)
        self.assertIn("released", self.cli("release", "update", "v1", "--status", "released", "--force").stdout)
        self.cli("release", "update", "v1", "--name", "v1.0", "--remove-task", str(child))
        data = json.loads(self.cli("release", "show", "v1.0", "--json").stdout)
        self.assertEqual(data["progress"]["total"], 2)
        self.cli("update", str(epic), "MAIN", "--release", "")
        self.assertEqual(k.get_task(epic)["release"], "")

    def test_remote_mode_uses_the_board_the_client_resolved(self):
        with WebServer() as web:
            os.environ["KANBAN_BOARD"] = "mine"
            rc = remote.RemoteCore(f"http://127.0.0.1:{web.port}")
            self.addCleanup(rc.close)
            tid = rc.add_task("t")["id"]
            rc.write_release("v1", "W1", create=True, tasks=[tid])
            self.assertEqual(rc.get_release("v1")["board"], "mine")
            self.assertEqual([r["name"] for r in rc.list_releases()["releases"]], ["v1"])
            self.assertEqual(rc.list_tasks(release="v1")[0]["id"], tid)


if __name__ == "__main__":
    unittest.main()
