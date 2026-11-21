"""retention — archive old closed tasks, trim heartbeats, forget idle agents."""

import json
import os
import time

from agent_kanban import core as k
from agent_kanban.storage import gc
from tests.helpers import TempDBTestCase

DAY = 86400


class GcCase(TempDBTestCase):
    def age(self, sql, *args):
        k.list_tasks()  # make sure the schema exists
        with k._session(write=True) as c:
            c.execute(sql, args)

    def rows(self, sql, *args):
        with k._session(write=False) as c:
            return c.execute(sql, args).fetchall()

    def count(self, sql, *args):
        return self.rows(sql, *args)[0]["n"]


class TestGc(GcCase):
    def test_empty_db_does_nothing(self):
        k.list_tasks()
        out = gc.run()
        self.assertFalse(any(out["counts"].values()))
        self.assertEqual(out["archived"], 0)

    def test_archives_old_closed_tasks_only(self):
        old = k.add_task("old done")
        k.update(old["id"], "OWNER", status="done")
        recent = k.add_task("recent done")
        k.update(recent["id"], "OWNER", status="done")
        live = k.add_task("old but open")
        self.age("UPDATE tasks SET updated_at=%s WHERE id IN (%s,%s)", time.time() - 20 * DAY, old["id"], live["id"])

        self.assertEqual(gc.plan()["counts"]["closed_tasks"], 1)
        out = gc.run()
        self.assertEqual(out["counts"]["closed_tasks"], 1)
        self.assertEqual(out["archived"], 1)
        self.assertIsNone(k.get_task(old["id"]))
        self.assertIsNotNone(k.get_task(recent["id"]))
        self.assertIsNotNone(k.get_task(live["id"]))
        self.assertEqual(self.count("SELECT COUNT(*) AS n FROM events WHERE task_id=%s", old["id"]), 0)
        rows = self.rows("SELECT task_id, board, payload FROM task_archive")
        self.assertEqual([r["task_id"] for r in rows], [old["id"]])
        payload = json.loads(rows[0]["payload"])
        self.assertEqual(payload["task"]["id"], old["id"])
        self.assertEqual(rows[0]["board"], payload["task"]["board"])
        self.assertTrue(any(e["kind"] == "created" for e in payload["events"]))
        # ids are never reused
        self.assertGreater(k.add_task("next")["id"], live["id"])

    def test_trims_old_heartbeats_keeping_latest(self):
        t = k.add_task("hb")
        k.claim("W1", t["id"])
        for i in range(5):
            k.heartbeat("W1", t["id"], note=f"hb {i}")
        self.age("UPDATE events SET ts=%s WHERE kind='heartbeat'", time.time() - 5 * DAY)
        out = gc.run()
        self.assertEqual(out["counts"]["old_heartbeats"], 4)
        left = [e for e in k.get_task(t["id"], events_limit=100)["events"] if e["kind"] == "heartbeat"]
        self.assertEqual([e["message"] for e in left], ["hb 4"])

    def test_forgets_idle_agents_without_open_tasks(self):
        held = k.add_task("held")
        k.claim("W1", held["id"])
        k.heartbeat("W2")
        k.heartbeat("W3")
        self.age("UPDATE presence SET last_seen=%s", time.time() - 10 * DAY)
        k.heartbeat("W3")  # W3 is active again
        gc.run()
        names = {a["name"] for a in k.agents(board="*")}
        self.assertIn("W1", names, "idle but still holds an open task")
        self.assertIn("W3", names)
        self.assertNotIn("W2", names)

    def test_dry_run_changes_nothing(self):
        t = k.add_task("old")
        k.update(t["id"], "OWNER", status="cancelled")
        self.age("UPDATE tasks SET updated_at=%s", time.time() - 30 * DAY)
        out = gc.run(dry_run=True)
        self.assertEqual(out["counts"]["closed_tasks"], 1)
        self.assertIsNotNone(k.get_task(t["id"]))

    def test_retention_config(self):
        os.makedirs(os.environ["KANBAN_HOME"], exist_ok=True)
        with open(os.path.join(os.environ["KANBAN_HOME"], "config.toml"), "w") as f:
            f.write("[retention]\nclosed_days = 1\nauto = false\n")
        t = k.add_task("two days old")
        k.update(t["id"], "OWNER", status="done")
        self.age("UPDATE tasks SET updated_at=%s", time.time() - 2 * DAY)
        self.assertEqual(gc.plan()["counts"]["closed_tasks"], 1)
        self.assertIsNone(gc.maybe_auto())

    def test_maybe_auto_runs_once_per_day(self):
        k.list_tasks()
        now = time.time()
        self.assertIsNotNone(gc.maybe_auto(now=now))
        self.assertIsNone(gc.maybe_auto(now=now + 3600))
        self.assertIsNotNone(gc.maybe_auto(now=now + DAY + 1))
