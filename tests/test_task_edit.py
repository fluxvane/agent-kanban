"""Editing an existing card: dependencies (add, remove, no circles), title, description and parent, through core,
CLI, MCP, RPC and the web."""

import contextlib
import io
import json
import threading
import unittest
from pathlib import Path
from unittest import mock

from agent_kanban import core as k
from agent_kanban.auth import authz
from agent_kanban.client import cli, mcp_server
from agent_kanban.core import hierarchy
from tests.helpers import HANG_GUARD_SECS, TempDBTestCase, WebServer
from tests.test_remote_e2e import RemoteCase

STATIC = Path(__file__).resolve().parents[1] / "src/agent_kanban/server/static"


def events(task_id, kind):
    """Messages of the `kind` events of a card, oldest first."""
    return [e["message"] for e in reversed(k.get_task(task_id, 100)["events"]) if e["kind"] == kind]


def run_cli(*argv):
    """Exit code, stdout and stderr of one CLI call in this process."""
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            code = cli.main(list(argv)) or 0
        except SystemExit as e:
            code = e.code
    return code, out.getvalue(), err.getvalue()


def mcp_call(name, **args):
    """(is_error, text) of one tools/call."""
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        mcp_server.handle(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}}
        )
    result = json.loads(buf.getvalue())["result"]
    return bool(result.get("isError")), result["content"][0]["text"]


class TestEditDeps(TempDBTestCase):
    def setUp(self):
        super().setUp()
        self.a, self.b, self.c = (k.add_task(n)["id"] for n in "abc")

    def add(self, task, *deps, agent="MAIN"):
        return k.update(task, agent, add_depends_on=list(deps))

    def deps(self, task):
        return k.get_task(task)["depends_on"]

    def test_add_and_remove_are_events_on_the_card(self):
        out = self.add(self.a, self.b, self.c)
        self.assertEqual(out["depends_on"], [self.b, self.c])
        out = k.update(self.a, "MAIN", remove_depends_on=[self.b])
        self.assertEqual(out["depends_on"], [self.c])
        self.assertEqual(events(self.a, "deps"), [f"added=#{self.b},#{self.c}", f"removed=#{self.b}"])
        self.assertEqual(events(self.a, "note"), [])

    def test_adding_what_is_already_there_records_nothing(self):
        self.add(self.a, self.b)
        self.add(self.a, self.b, self.b)
        self.assertEqual(self.deps(self.a), [self.b])
        self.assertEqual(events(self.a, "deps"), [f"added=#{self.b}"])

    def test_bad_edits_are_refused_and_change_nothing(self):
        self.add(self.a, self.b)
        for kwargs, message in (
            ({"add_depends_on": [999]}, "task #999 not found"),
            ({"remove_depends_on": [self.c]}, f"task #{self.a} does not depend on #{self.c}"),
            ({"add_depends_on": [self.c], "remove_depends_on": [self.c]}, "is in both"),
            ({"add_depends_on": str(self.c)}, "must be a list"),
            ({"add_depends_on": ["x"]}, "task id must be an integer"),
        ):
            with self.subTest(kwargs=kwargs), self.assertRaisesRegex(ValueError, message):
                k.update(self.a, "MAIN", note="must not land", **kwargs)
        self.assertEqual(self.deps(self.a), [self.b])
        self.assertEqual(events(self.a, "note"), [])

    def test_circles_are_refused_and_named(self):
        with self.assertRaisesRegex(ValueError, f"circular dependency: #{self.a} -> #{self.a} "):
            self.add(self.a, self.a)
        self.add(self.a, self.b)
        with self.assertRaisesRegex(ValueError, f"circular dependency: #{self.b} -> #{self.a} -> #{self.b} "):
            self.add(self.b, self.a)
        self.add(self.b, self.c)
        with self.assertRaisesRegex(
            ValueError, f"circular dependency: #{self.c} -> #{self.a} -> #{self.b} -> #{self.c} "
        ):
            self.add(self.c, self.a)
        self.assertEqual(self.deps(self.c), [])

    def test_concurrent_additions_cannot_create_a_circle(self):
        for _ in range(5):
            x, y = k.add_task("x")["id"], k.add_task("y")["id"]
            barrier, outcomes = threading.Barrier(2, timeout=HANG_GUARD_SECS), []

            def link(task, dep):
                barrier.wait()
                try:
                    self.add(task, dep)
                    outcomes.append("ok")
                except ValueError as e:
                    outcomes.append(str(e).split(":")[0])

            threads = [threading.Thread(target=link, args=pair) for pair in ((x, y), (y, x))]
            for t in threads:
                t.start()
            for t in threads:
                t.join(HANG_GUARD_SECS)
            self.assertEqual(sorted(outcomes), ["circular dependency", "ok"])

    def test_a_new_dependency_blocks_the_claim_until_removed(self):
        self.add(self.a, self.b)
        with self.assertRaisesRegex(ValueError, f"task #{self.a} is blocked by #{self.b}"):
            k.claim("W1", self.a)
        self.assertEqual(k.claim("W1")["id"], self.b)  # claim-next skips the blocked one too
        k.update(self.a, "MAIN", remove_depends_on=[self.b])
        self.assertEqual(k.claim("W1", self.a)["status"], "claimed")

    def test_only_the_assignee_or_a_privileged_role_may_edit(self):
        with self.assertRaisesRegex(ValueError, "W2 is not the assignee"):
            self.add(self.a, self.b, agent="W2")
        k.claim("W1", self.a)
        self.assertEqual(self.add(self.a, self.b, agent="W1")["depends_on"], [self.b])
        with self.assertRaisesRegex(ValueError, "W2 is not the assignee"):
            k.update(self.a, "W2", remove_depends_on=[self.b])

    def test_cli(self):
        code, _, err = run_cli("update", str(self.a), "MAIN", "--depends-on", str(self.b), "--depends-on", str(self.c))
        self.assertEqual(code, 0, err)
        self.assertEqual(self.deps(self.a), [self.b, self.c])
        code, _, err = run_cli("update", str(self.a), "MAIN", "--remove-depends-on", f"{self.b},{self.c}")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.deps(self.a), [])
        self.add(self.b, self.a)
        code, _, err = run_cli("update", str(self.a), "MAIN", "--depends-on", str(self.b))
        self.assertNotEqual(code, 0)
        self.assertIn(f"circular dependency: #{self.a} -> #{self.b} -> #{self.a}", err)

    def test_mcp(self):
        failed, text = mcp_call("kanban_update", id=self.a, agent="MAIN", add_depends_on=[self.b], full=True)
        self.assertFalse(failed, text)
        self.assertEqual(json.loads(text)["depends_on"], [self.b])
        failed, text = mcp_call("kanban_update", id=self.b, agent="MAIN", add_depends_on=[self.a])
        self.assertTrue(failed)
        self.assertIn(f"circular dependency: #{self.b} -> #{self.a} -> #{self.b}", text)
        failed, text = mcp_call("kanban_update", id=self.a, agent="MAIN", remove_depends_on=[self.b], full=True)
        self.assertFalse(failed, text)
        self.assertEqual(json.loads(text)["depends_on"], [])

    def test_web_route(self):
        with WebServer() as web:
            status, _, out = web.request("POST", "/api/update", {"id": self.a, "add_depends_on": [self.b]})
            self.assertEqual((status, out["depends_on"]), (200, [self.b]))
            status, _, out = web.request("POST", "/api/update", {"id": self.b, "add_depends_on": [self.a]})
            self.assertEqual(status, 400)
            self.assertIn("circular dependency", out["error"])
            status, _, out = web.request("POST", "/api/update", {"id": self.a, "remove_depends_on": [self.b]})
            self.assertEqual((status, out["depends_on"]), (200, []))


class TestEditText(TempDBTestCase):
    def setUp(self):
        super().setUp()
        self.tid = k.add_task("Old title", "old text")["id"]

    def test_the_old_text_stays_in_the_history(self):
        out = k.update(self.tid, "MAIN", title="New title", description="new text")
        self.assertEqual((out["title"], out["description"]), ("New title", "new text"))
        k.update(self.tid, "MAIN", description="")
        self.assertEqual(events(self.tid, "title"), ["Old title"])
        self.assertEqual(events(self.tid, "description"), ["old text", "new text"])
        self.assertEqual(k.get_task(self.tid)["description"], "")

    def test_unchanged_text_records_nothing(self):
        k.update(self.tid, "MAIN", title="Old title", description="old text")
        self.assertEqual(events(self.tid, "title") + events(self.tid, "description"), [])

    def test_new_text_is_redacted(self):
        secret = "gh" + "p_" + "a" * 36
        out = k.update(self.tid, "MAIN", title=f"use {secret}", description=f"token {secret}")
        self.assertNotIn(secret, json.dumps(out))
        self.assertEqual(events(self.tid, "redacted"), ["fields=title,description"])

    def test_an_empty_title_is_refused(self):
        for title in ("", "   "):
            with self.assertRaisesRegex(ValueError, "title must not be empty"):
                k.update(self.tid, "MAIN", title=title)

    def test_only_the_assignee_or_a_privileged_role_may_edit(self):
        epic = k.add_task("epic", type="epic")["id"]
        for kwargs in ({"title": "x"}, {"description": "x"}, {"parent_id": epic}):
            with self.subTest(kwargs=kwargs), self.assertRaisesRegex(ValueError, "W2 is not the assignee"):
                k.update(self.tid, "W2", **kwargs)
        k.claim("W1", self.tid)
        self.assertEqual(k.update(self.tid, "W1", title="mine now")["title"], "mine now")

    def test_an_old_description_is_not_reported_as_the_latest_news(self):
        k.update(self.tid, "MAIN", "blocked", "waiting for the key", blocker_kind="credential")
        k.update(self.tid, "MAIN", description="clearer text")
        self.assertNotEqual(k.compact(k.get_task(self.tid))["last_event"]["message"], "old text")
        self.assertEqual(k.needs_me()["blocked"][0]["last_note"], "waiting for the key")


class TestEditParent(TempDBTestCase):
    def setUp(self):
        super().setUp()
        self.epic = k.add_task("epic", type="epic")["id"]
        self.story = k.add_task("story", type="story")["id"]
        self.task = k.add_task("task")["id"]

    def move(self, task, parent, **kwargs):
        return k.update(task, "MAIN", parent_id=parent, **kwargs)

    def test_set_change_and_detach(self):
        self.assertEqual(self.move(self.task, self.epic)["parent_id"], self.epic)
        self.assertEqual(self.move(self.task, self.story, type="subtask")["parent_id"], self.story)
        self.assertIsNone(self.move(self.task, 0, type="task")["parent_id"])
        self.move(self.task, 0)  # already detached: nothing to record
        self.assertEqual(
            events(self.task, "parent"),
            [f"none -> #{self.epic}", f"#{self.epic} -> #{self.story}", f"#{self.story} -> none"],
        )

    def test_hierarchy_rules(self):
        sub = k.add_task("sub", parent_id=self.story)["id"]
        for task, kwargs, message in (
            (self.task, {"parent_id": self.story}, "a task can only sit under an epic"),
            (self.task, {"parent_id": self.task}, "cannot be its own parent"),
            (self.task, {"parent_id": self.task, "type": "subtask"}, "cannot be its own parent"),
            (self.epic, {"parent_id": self.story}, "an epic cannot have a parent"),
            (self.story, {"parent_id": sub, "type": "subtask"}, "cannot have children|cannot nest|cannot have a child"),
            (sub, {"parent_id": 0}, "a subtask needs a parent"),
            (self.task, {"parent_id": 999}, "task #999 not found"),
        ):
            with self.subTest(task=task, kwargs=kwargs), self.assertRaisesRegex(ValueError, message):
                k.update(task, "MAIN", **kwargs)
        self.assertEqual(k.get_task(sub)["parent_id"], self.story)
        self.assertIsNone(k.get_task(self.task)["parent_id"])

    def test_cli(self):
        code, _, err = run_cli(
            "update", str(self.task), "MAIN", "--title", "T2", "--desc", "D2", "--parent", str(self.epic)
        )
        self.assertEqual(code, 0, err)
        t = k.get_task(self.task)
        self.assertEqual((t["title"], t["description"], t["parent_id"]), ("T2", "D2", self.epic))
        code, _, err = run_cli("update", str(self.task), "MAIN", "--clear-parent")
        self.assertEqual(code, 0, err)
        self.assertIsNone(k.get_task(self.task)["parent_id"])
        code, _, err = run_cli("update", str(self.task), "MAIN", "--clear-parent", "--parent", str(self.epic))
        self.assertNotEqual(code, 0)
        self.assertIn("not both", err)

    def test_mcp(self):
        args = {"id": self.task, "agent": "MAIN", "full": True}
        failed, text = mcp_call("kanban_update", **args, title="T2", description="D2", parent_id=self.epic)
        self.assertFalse(failed, text)
        t = json.loads(text)
        self.assertEqual((t["title"], t["description"], t["parent_id"]), ("T2", "D2", self.epic))
        failed, text = mcp_call("kanban_update", **args, parent_id=0)
        self.assertFalse(failed, text)
        self.assertIsNone(json.loads(text)["parent_id"])


class TestEditDepsRemote(RemoteCase):
    def test_rpc_and_hidden_tasks(self):
        rc = self.rc()  # the editor's token
        mine = rc.add_task("mine", board="alpha")["id"]
        other = rc.add_task("other", board="alpha")["id"]
        with authz.use(self.principals["admin"]):
            hidden = k.add_task("admin only", board="alpha")["id"]
        for ref in (hidden, 987654):  # hidden answers exactly like missing
            with self.assertRaisesRegex(ValueError, f"^task #{ref} not found$"):
                rc.update(mine, "MAIN", add_depends_on=[ref])
        self.assertEqual(rc.update(mine, "MAIN", add_depends_on=[other])["depends_on"], [other])
        self.assertEqual(rc.update(mine, "MAIN", remove_depends_on=[other])["depends_on"], [])

    def test_rpc_edits_text_and_parent_under_the_same_visibility(self):
        rc = self.rc()
        mine = rc.add_task("mine", board="alpha")["id"]
        epic = rc.add_task("epic", board="alpha", type="epic")["id"]
        with authz.use(self.principals["admin"]):
            hidden = k.add_task("admin only", board="alpha", type="epic")["id"]
        with self.assertRaisesRegex(ValueError, f"^task #{hidden} not found$"):
            rc.update(mine, "MAIN", parent_id=hidden)
        out = rc.update(mine, "MAIN", title="renamed", description="d", parent_id=epic)
        self.assertEqual((out["title"], out["description"], out["parent_id"]), ("renamed", "d", epic))
        # a parent the caller cannot see stays put when only the type changes, and can be detached
        with self.as_system():
            k.update(mine, "MAIN", parent_id=hidden)
        self.assertEqual(rc.update(mine, "MAIN", type="story")["type"], "story")
        self.assertIsNone(rc.update(mine, "MAIN", parent_id=0)["parent_id"])

    def test_a_circle_through_a_hidden_task_does_not_name_it(self):
        rc = self.rc()
        first = rc.add_task("first", board="alpha")["id"]
        last = rc.add_task("last", board="alpha")["id"]
        with authz.use(self.principals["admin"]):
            hidden = k.add_task("admin only", board="alpha")["id"]
        with self.as_system():
            k.update(last, "MAIN", add_depends_on=[hidden])
            k.update(hidden, "MAIN", add_depends_on=[first])
        with self.assertRaises(ValueError) as caught:
            rc.update(first, "MAIN", add_depends_on=[last])
        self.assertIn(f"#{first} -> #{last} -> (hidden task) -> #{first}", str(caught.exception))
        self.assertNotIn(f"#{hidden}", str(caught.exception))


class TestEditUiSource(unittest.TestCase):
    def test_drawer_adds_and_removes_dependencies(self):
        drawer = (STATIC / "app-drawer.js").read_text(encoding="utf-8")
        self.assertIn("save(id, { add_depends_on: ids }", drawer)
        self.assertIn("save(id, { remove_depends_on: [d] }", drawer)


class TestOlderServer(TempDBTestCase):
    """A client must not send an argument the user did not set: an older server refuses unknown ones."""

    def test_plain_update_sends_no_new_arguments(self):
        tid = k.add_task("t")["id"]
        real = k.update
        new = {"add_depends_on", "remove_depends_on", "parent_id"}

        def old_update(*args, **kwargs):
            unknown = new & set(kwargs)
            if unknown:
                raise TypeError(f"unknown arguments {unknown}")
            return real(*args, **kwargs)

        with mock.patch.object(k, "update", old_update):
            code, _, err = run_cli("update", str(tid), "MAIN", "--note", "hi")
            self.assertEqual(code, 0, err)
            failed, text = mcp_call("kanban_update", id=tid, agent="MAIN", note="hi")
            self.assertFalse(failed, text)


class TestParentRaces(TempDBTestCase):
    def test_a_child_added_while_its_parent_becomes_a_subtask_is_refused(self):
        story = k.add_task("story")["id"]
        card = k.add_task("card")["id"]
        refused = []

        def add_child():
            try:
                k.add_task("child", parent_id=card)
            except ValueError as e:
                refused.append(str(e))

        other = threading.Thread(target=add_child)
        check = hierarchy.check_children

        def with_a_concurrent_add(kind, child_types):
            check(kind, child_types)  # the edit has read the children; it has not committed yet
            other.start()
            other.join(1)  # without the lock the child is in by now

        with mock.patch.object(hierarchy, "check_children", with_a_concurrent_add):
            k.update(card, "OWNER", type="subtask", parent_id=story)
        other.join(HANG_GUARD_SECS)
        self.assertEqual(k.get_task(card)["children"], [])
        self.assertEqual(len(refused), 1)

    def test_a_fractional_id_names_no_task(self):
        first = k.add_task("first")["id"]
        card = k.add_task("card")["id"]
        with self.assertRaisesRegex(ValueError, "must be an integer"):
            k.update(card, "OWNER", add_depends_on=[first + 0.5])
        self.assertEqual(k.get_task(card)["depends_on"], [])


class TestEditWithRelease(TempDBTestCase):
    """One update() carries both features: their query results are read by position."""

    def test_release_dependencies_parent_and_lane_in_one_update(self):
        k.write_release("v1", "OWNER", board="b1", create=True)
        epic = k.add_task("epic", type="epic", board="b1")["id"]
        first = k.add_task("first", board="b1")["id"]
        second = k.add_task("second", board="b1")["id"]
        card = k.add_task("card", board="b1", depends_on=[first])["id"]
        k.update(
            card,
            "OWNER",
            release="v1",
            add_depends_on=[second],
            remove_depends_on=[first],
            parent_id=epic,
            type="task",
            lane="owner",
        )
        task = k.get_task(card)
        self.assertEqual(task["depends_on"], [second])
        self.assertEqual((task["parent_id"], task["lane"]), (epic, "owner"))
        release = k.get_release("v1", board="b1")
        self.assertEqual([(c["id"], c["waits_for"]) for c in release["cards"]], [(card, [second])])
        self.assertEqual(events(card, "release"), ["added to v1"])
        self.assertEqual(events(card, "deps")[-1], f"added=#{second}; removed=#{first}")


if __name__ == "__main__":
    unittest.main()
