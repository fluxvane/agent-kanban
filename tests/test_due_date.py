"""The deadline of a task (`due_date`): validation, history, who may set it, and the CLI, MCP, web and list surfaces."""

import json
import os
import subprocess
import sys
import unittest

from agent_kanban import core as k
from agent_kanban.storage import db
from tests.helpers import McpClient, McpToolError, TempDBTestCase, WebServer

DAY = "2030-03-31"


def events(task_id, kind="due_date"):
    return [e["message"] for e in k.get_task(task_id)["events"] if e["kind"] == kind]


class TestDueDate(TempDBTestCase):
    def test_set_on_create_change_and_clear(self):
        t = k.add_task("t", due_date=DAY)
        self.assertEqual(t["due_date"], DAY)
        self.assertEqual(k.update(t["id"], "MAIN", due_date="2030-04-01")["due_date"], "2030-04-01")
        self.assertEqual(k.update(t["id"], "MAIN", due_date="")["due_date"], "")
        self.assertEqual(events(t["id"]), ["2030-04-01 -> none", f"{DAY} -> 2030-04-01"])

    def test_without_one_it_is_empty_and_other_updates_leave_it(self):
        self.assertEqual(k.add_task("none")["due_date"], "")
        t = k.add_task("t", due_date=DAY)["id"]
        self.assertEqual(k.update(t, "MAIN", note="n", priority=1)["due_date"], DAY)
        k.update(t, "MAIN", due_date=DAY)
        self.assertEqual(events(t), [], "the same day again is no change")

    def test_only_a_real_calendar_day_is_accepted(self):
        t = k.add_task("t", due_date=DAY)["id"]
        for bad in ("2030-02-30", "31/03/2030", "2030-3-1", "20300331", "2030-03-31T10:00", "tomorrow", 20300331, 0):
            with self.subTest(bad):
                with self.assertRaisesRegex(ValueError, "due_date must be YYYY-MM-DD or empty"):
                    k.add_task("bad", due_date=bad)
                with self.assertRaisesRegex(ValueError, "due_date must be YYYY-MM-DD or empty"):
                    k.update(t, "MAIN", due_date=bad)
        self.assertEqual(k.get_task(t)["due_date"], DAY)

    def test_a_worker_changes_it_only_on_its_own_task(self):
        t = k.add_task("t")["id"]
        with self.assertRaisesRegex(ValueError, "not the assignee"):
            k.update(t, "W1", due_date=DAY)
        k.claim("W1", task_id=t)
        self.assertEqual(k.update(t, "W1", due_date=DAY)["due_date"], DAY)

    def test_compact_shapes_carry_it_only_when_set(self):
        k.add_task("plain")
        self.assertNotIn("due_date", k.compact_list_item(k.list_tasks()[0]))
        t = k.add_task("dated", due_date=DAY)
        self.assertEqual(k.compact(t)["due_date"], DAY)
        table = k.list_table([k.compact_list_item(x) for x in k.list_tasks()])
        at = table["columns"].index("due_date")
        self.assertEqual([row[at] for row in table["rows"]], ["", DAY])
        self.assertEqual(k.project_fields(k.list_tasks(), ["due_date"]), [{"due_date": ""}, {"due_date": DAY}])

    def test_it_is_not_a_blocked_card_s_last_note(self):
        t = k.add_task("t")["id"]
        k.update(t, "MAIN", status="blocked", note="needs a key", blocker_kind="credential")
        k.update(t, "MAIN", due_date=DAY)
        self.assertEqual(k.needs_me()["blocked"][0]["last_note"], "needs a key")

    def test_the_migration_adds_it_to_existing_tasks(self):
        self.assertIn(32, [v for v, _ in db.MIGRATIONS])
        with k._session(write=True) as c:
            c.execute("ALTER TABLE tasks DROP COLUMN due_date")
            c.execute(
                "INSERT INTO tasks(title,status,created_at,updated_at,board) VALUES('old','todo',1,1,'default')",
            )
            c.execute(dict(db.MIGRATIONS)[32])
            self.assertEqual(c.execute("SELECT due_date FROM tasks").fetchone()["due_date"], "")


class TestSurfaces(TempDBTestCase):
    def _cli(self, *args):
        return subprocess.run(
            [sys.executable, "-m", "agent_kanban.client.cli", *args],
            capture_output=True,
            text=True,
            env=dict(os.environ),
            timeout=60,
        )

    def test_cli(self):
        r = self._cli("add", "t", "--due", DAY, "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        t = json.loads(r.stdout)
        self.assertEqual(t["due_date"], DAY)
        self.assertIn(f"due {DAY}", self._cli("list").stdout)
        self.assertEqual(self._cli("update", str(t["id"]), "MAIN", "--due", "").returncode, 0)
        self.assertNotIn("due", self._cli("list").stdout)
        bad = self._cli("add", "t", "--due", "soon")
        self.assertEqual(bad.returncode, 2)
        self.assertIn("due_date must be YYYY-MM-DD or empty", bad.stderr)

    def test_mcp(self):
        with McpClient(self.dbpath) as client:
            t = client.tool("kanban_add", title="t", due_date=DAY)
            self.assertEqual(t["due_date"], DAY)
            self.assertEqual(client.tool("kanban_list")[0]["due_date"], DAY)
            self.assertNotIn("due_date", client.tool("kanban_update", id=t["id"], agent="MAIN", due_date=""))
            with self.assertRaisesRegex(McpToolError, "due_date must be YYYY-MM-DD or empty"):
                client.tool("kanban_update", id=t["id"], agent="MAIN", due_date="soon")

    def test_web(self):
        with WebServer() as web:
            status, _, t = web.request("POST", "/api/add", {"title": "t", "board": "default", "due_date": DAY})
            self.assertEqual((status, t["due_date"]), (200, DAY))

            def board():
                return web.request("GET", "/api/board?include_closed=0")

            _, before, payload = board()
            self.assertEqual([x["due_date"] for x in payload["tasks"]], [DAY])
            status, _, t = web.request("POST", "/api/update", {"id": t["id"], "due_date": ""})
            self.assertEqual((status, t["due_date"]), (200, ""))
            self.assertNotEqual(before["ETag"], board()[1]["ETag"])
            status, _, out = web.request("POST", "/api/update", {"id": t["id"], "due_date": "2030-02-30"})
            self.assertEqual(status, 400)
            self.assertIn("due_date must be YYYY-MM-DD", out["error"])


if __name__ == "__main__":
    unittest.main()
