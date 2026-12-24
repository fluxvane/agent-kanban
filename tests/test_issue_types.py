"""Issue types and the three-level hierarchy: epic > story/task/bug > subtask.

Rules (core/hierarchy.py):
- an epic has no parent;
- a story, task or bug sits at the top or under an epic;
- a subtask always has a parent, which is a story, task or bug, and has no children.
An omitted type is inferred from the parent (none or epic -> task; story/task/bug -> subtask), so callers
that predate types keep working.
"""

import json
import os
import re
import subprocess
import sys
import unittest

from agent_kanban import core as k
from agent_kanban.client import mcp_server
from tests.helpers import McpClient, TempDBTestCase, WebServer


class TestTypeOnAdd(TempDBTestCase):
    def test_default_type_is_task(self):
        self.assertEqual(k.add_task("plain")["type"], "task")

    def test_explicit_types(self):
        for t in ("epic", "story", "task", "bug"):
            self.assertEqual(k.add_task(t, type=t)["type"], t)

    def test_unknown_type_rejected(self):
        with self.assertRaisesRegex(ValueError, "bad type"):
            k.add_task("x", type="initiative")

    def test_three_levels(self):
        epic = k.add_task("epic", type="epic")
        story = k.add_task("story", type="story", parent_id=epic["id"])
        sub = k.add_task("sub", type="subtask", parent_id=story["id"])
        self.assertEqual(sub["parent_id"], story["id"])
        self.assertEqual([c["id"] for c in k.get_task(story["id"])["children"]], [sub["id"]])

    def test_inferred_type_from_parent(self):
        epic = k.add_task("epic", type="epic")
        child = k.add_task("child", parent_id=epic["id"])
        self.assertEqual(child["type"], "task")
        grandchild = k.add_task("grandchild", parent_id=child["id"])
        self.assertEqual(grandchild["type"], "subtask")

    def test_legacy_parent_makes_subtasks(self):
        # Before types, any top-level task could be a parent; its children now default to subtasks.
        parent = k.add_task("parent")
        child = k.add_task("child", parent_id=parent["id"])
        self.assertEqual(child["type"], "subtask")

    def test_epic_cannot_have_parent(self):
        epic = k.add_task("epic", type="epic")
        with self.assertRaisesRegex(ValueError, "an epic cannot have a parent"):
            k.add_task("inner", type="epic", parent_id=epic["id"])

    def test_story_parent_must_be_epic(self):
        story = k.add_task("story", type="story")
        with self.assertRaisesRegex(ValueError, "a bug can only sit under an epic"):
            k.add_task("bug", type="bug", parent_id=story["id"])

    def test_subtask_needs_parent(self):
        with self.assertRaisesRegex(ValueError, "a subtask needs a parent"):
            k.add_task("sub", type="subtask")

    def test_subtask_cannot_sit_under_epic(self):
        epic = k.add_task("epic", type="epic")
        with self.assertRaisesRegex(ValueError, "a subtask must sit under a story, task or bug"):
            k.add_task("sub", type="subtask", parent_id=epic["id"])

    def test_subtask_cannot_have_children(self):
        story = k.add_task("story", type="story")
        sub = k.add_task("sub", type="subtask", parent_id=story["id"])
        with self.assertRaisesRegex(ValueError, "epics cannot nest"):
            k.add_task("deeper", parent_id=sub["id"])

    def test_created_event_carries_type(self):
        story = k.add_task("story", type="story")
        kinds = [e["kind"] for e in k.get_task(story["id"])["events"]]
        self.assertIn("created", kinds)


class TestAncestorsAndChildren(TempDBTestCase):
    def test_ancestors_root_first(self):
        epic = k.add_task("Login", type="epic")
        story = k.add_task("SSO", type="story", parent_id=epic["id"])
        sub = k.add_task("button", type="subtask", parent_id=story["id"])
        got = k.get_task(sub["id"])
        self.assertEqual(
            [(a["id"], a["type"], a["title"]) for a in got["ancestors"]],
            [(epic["id"], "epic", "Login"), (story["id"], "story", "SSO")],
        )
        self.assertEqual(k.get_task(epic["id"])["ancestors"], [])

    def test_list_rows_carry_ancestors(self):
        epic = k.add_task("Login", type="epic")
        story = k.add_task("SSO", type="story", parent_id=epic["id"])
        rows = {t["id"]: t for t in k.list_tasks()}
        self.assertEqual([a["id"] for a in rows[story["id"]]["ancestors"]], [epic["id"]])
        self.assertEqual(rows[epic["id"]]["ancestors"], [])

    def test_children_carry_type(self):
        story = k.add_task("story", type="story")
        k.add_task("sub", type="subtask", parent_id=story["id"])
        self.assertEqual(k.get_task(story["id"])["children"][0]["type"], "subtask")


class TestTypeOnUpdate(TempDBTestCase):
    def test_change_type(self):
        t = k.add_task("t")
        got = k.update(t["id"], "MAIN", type="bug")
        self.assertEqual(got["type"], "bug")
        ev = next(e for e in got["events"] if e["kind"] == "type")
        self.assertEqual(ev["message"], "task -> bug")

    def test_same_type_is_a_no_op_event(self):
        t = k.add_task("t")
        got = k.update(t["id"], "MAIN", type="task")
        self.assertNotIn("type", [e["kind"] for e in got["events"]])

    def test_bad_type_rejected(self):
        t = k.add_task("t")
        with self.assertRaisesRegex(ValueError, "bad type"):
            k.update(t["id"], "MAIN", type="initiative")

    def test_cannot_become_epic_under_a_parent(self):
        epic = k.add_task("epic", type="epic")
        t = k.add_task("t", parent_id=epic["id"])
        with self.assertRaisesRegex(ValueError, "an epic cannot have a parent"):
            k.update(t["id"], "MAIN", type="epic")

    def test_cannot_become_epic_with_subtasks(self):
        t = k.add_task("t")
        k.add_task("sub", type="subtask", parent_id=t["id"])
        with self.assertRaisesRegex(ValueError, "children of an epic"):
            k.update(t["id"], "MAIN", type="epic")

    def test_epic_with_tasks_cannot_become_story(self):
        epic = k.add_task("epic", type="epic")
        k.add_task("t", parent_id=epic["id"])
        with self.assertRaisesRegex(ValueError, "children of a story"):
            k.update(epic["id"], "MAIN", type="story")

    def test_subtask_with_story_parent_can_become_nothing_else_top_level(self):
        story = k.add_task("story", type="story")
        sub = k.add_task("sub", type="subtask", parent_id=story["id"])
        with self.assertRaisesRegex(ValueError, "a task can only sit under an epic"):
            k.update(sub["id"], "MAIN", type="task")

    def test_worker_needs_to_hold_the_task(self):
        t = k.add_task("t")
        with self.assertRaisesRegex(ValueError, "not the assignee"):
            k.update(t["id"], "W1", type="bug")


class TestTypeStaysOutOfCompactList(TempDBTestCase):
    def test_compact_item_has_no_type_or_parent(self):
        # The compact list is on a token budget (test_payload_budget): types and parents stay in kanban_get.
        epic = k.add_task("epic", type="epic")
        k.add_task("bug", type="bug", parent_id=epic["id"])
        for t in k.list_tasks():
            item = k.compact_list_item(t)
            self.assertNotIn("type", item)
            self.assertNotIn("parent_id", item)


class TestMigration(TempDBTestCase):
    def test_existing_parents_become_epics(self):
        parent = k.add_task("parent")
        child = k.add_task("child", parent_id=parent["id"])
        with k._session(write=True) as c:
            c.execute("UPDATE tasks SET type='task' WHERE id = ANY(%s::bigint[])", ([parent["id"], child["id"]],))
        from agent_kanban.storage import db

        self.assertIn(db._V20_TYPES_BACKFILL, dict(db.MIGRATIONS)[20])
        with k._session(write=True) as c:
            c.execute(db._V20_TYPES_BACKFILL)
        self.assertEqual(k.get_task(parent["id"])["type"], "epic")
        self.assertEqual(k.get_task(child["id"])["type"], "task")


class TestTypeCliMcp(TempDBTestCase):
    def _run(self, *args):
        return subprocess.run(
            [sys.executable, "-m", "agent_kanban", *args],
            capture_output=True,
            text=True,
            env={**os.environ, "KANBAN_DATABASE_URL": self.dbpath},
        )

    def test_cli_add_and_update_type(self):
        r = self._run("add", "Login", "--type", "epic")
        self.assertEqual(r.returncode, 0, r.stderr)
        eid = int(re.search(r"#(\d+)", r.stdout).group(1))
        r = self._run("add", "SSO", "--type", "story", "--parent", str(eid))
        self.assertEqual(r.returncode, 0, r.stderr)
        sid = int(re.search(r"#(\d+)", r.stdout).group(1))
        r = self._run("update", str(sid), "MAIN", "--type", "bug")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(self._run("show", str(sid), "--full").stdout)["type"], "bug")

    def test_mcp_schema_optional_enum(self):
        for tool in ("kanban_add", "kanban_update"):
            schema = mcp_server.TOOLS[tool][1]
            self.assertEqual(schema["properties"]["type"]["enum"], list(k.TYPES))
            self.assertNotIn("type", schema.get("required") or [])

    def test_mcp_add_and_update(self):
        with McpClient(self.dbpath) as mcp:
            epic = mcp.tool("kanban_add", title="epic", type="epic", full=True)
            self.assertEqual(epic["type"], "epic")
            story = mcp.tool("kanban_add", title="story", type="story", parent_id=epic["id"], full=True)
            got = mcp.tool("kanban_update", id=story["id"], agent="MAIN", type="bug", full=True)
            self.assertEqual(got["type"], "bug")


class TestTypeWeb(TempDBTestCase):
    def test_add_update_and_board_payload(self):
        with WebServer() as web:
            status, _, epic = web.request("POST", "/api/add", body={"title": "Login", "board": "b", "type": "epic"})
            self.assertEqual(status, 200, epic)
            self.assertEqual(epic["type"], "epic")
            status, _, story = web.request(
                "POST", "/api/add", body={"title": "SSO", "board": "b", "type": "story", "parent_id": epic["id"]}
            )
            self.assertEqual(status, 200, story)
            status, _, body = web.request("POST", "/api/update", body={"id": story["id"], "type": "bug"})
            self.assertEqual(status, 200, body)
            self.assertEqual(body["type"], "bug")
            status, _, body = web.request("POST", "/api/update", body={"id": story["id"], "type": "epic"})
            self.assertEqual(status, 400, body)
            self.assertIn("an epic cannot have a parent", body["error"])
            _, _, board = web.request("GET", "/api/board?board=b")
        rows = {t["id"]: t for t in board["tasks"]}
        self.assertEqual(rows[story["id"]]["type"], "bug")
        self.assertEqual([a["title"] for a in rows[story["id"]]["ancestors"]], ["Login"])


if __name__ == "__main__":
    unittest.main()
