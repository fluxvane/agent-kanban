"""Archiving a task takes its dependency edges with it: task_deps has no FK, so the rows would
survive and a live task would still list a task that no longer exists."""

import time
import unittest

from agent_kanban import core as k
from agent_kanban.storage import gc
from tests.helpers import TempDBTestCase

DAY = 86400


class TestGcDeps(TempDBTestCase):
    def setUp(self):
        super().setUp()
        k.list_tasks()  # make sure the schema exists

    def age(self, sql, *args):
        with k._session(write=True) as c:
            c.execute(sql, args)

    def count(self, sql, *args):
        with k._session(write=False) as c:
            return c.execute(sql, args).fetchone()["n"]

    def test_an_archived_task_leaves_no_dependency_edge_behind(self):
        old = k.add_task("old done")
        k.update(old["id"], "OWNER", status="done")
        live = k.add_task("live depends on the old one", depends_on=[old["id"]])
        self.age("UPDATE tasks SET updated_at=%s WHERE id=%s", time.time() - 20 * DAY, old["id"])

        out = gc.run()
        self.assertEqual(out["archived"], 1)
        self.assertIsNone(k.get_task(old["id"]))
        self.assertEqual(
            self.count("SELECT COUNT(*) AS n FROM task_deps WHERE task_id=%s OR depends_on=%s", old["id"], old["id"]),
            0,
        )
        self.assertEqual(k.get_task(live["id"])["depends_on"], [], "the live task lists a task that is gone")

    def test_the_edges_of_a_live_task_survive(self):
        first = k.add_task("first")
        second = k.add_task("second", depends_on=[first["id"]])
        self.age("UPDATE tasks SET updated_at=%s WHERE id=%s", time.time() - 20 * DAY, first["id"])

        gc.run()
        self.assertEqual(self.count("SELECT COUNT(*) AS n FROM task_deps WHERE task_id=%s", second["id"]), 1)


if __name__ == "__main__":
    unittest.main()
