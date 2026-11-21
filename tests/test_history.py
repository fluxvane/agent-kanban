"""read-only History — closed tasks (live + archived by gc),
task detail for archived tasks via /api/task/<id>, per-agent work log.
Nothing here may prune or hide closed cards; gc's own retention is untouched.
"""

import time

from agent_kanban import core as k
from agent_kanban.core import history
from agent_kanban.storage import gc
from tests.helpers import TempDBTestCase, WebServer

DAY = 86400


class HistoryCase(TempDBTestCase):
    def age(self, sql, *args):
        with k._session(write=True) as c:
            c.execute(sql, args)

    def archive_task(self, task_id, days_old=30):
        # matches tests/test_gc.py's pattern: back-date updated_at, then run
        # gc so the task is actually archived to task_archive and removed from tasks.
        now = time.time()
        self.age("UPDATE tasks SET updated_at=%s WHERE id=%s", now - days_old * DAY, task_id)
        gc.run(now=now)


class TestHistoryListClosed(HistoryCase):
    def test_live_closed_tasks_are_listed(self):
        t = k.add_task("shipped thing")
        k.update(t["id"], "MAIN", status="done", report="all good")
        out = history.list_closed(board="default")
        self.assertEqual([r["id"] for r in out["tasks"]], [t["id"]])

    def test_open_tasks_are_excluded(self):
        k.add_task("still open")
        out = history.list_closed(board="default")
        self.assertEqual(out["tasks"], [])

    def test_archived_tasks_are_listed_too(self):
        t = k.add_task("old shipped thing")
        k.update(t["id"], "MAIN", status="done", report="done ages ago")
        self.archive_task(t["id"])
        self.assertIsNone(k.get_task(t["id"]))  # really gone from the live DB
        out = history.list_closed(board="default")
        self.assertEqual([r["id"] for r in out["tasks"]], [t["id"]])
        self.assertTrue(out["tasks"][0]["_archived"])

    def test_live_and_archived_merge_sorted_newest_first(self):
        old = k.add_task("old")
        k.update(old["id"], "MAIN", status="done")
        self.archive_task(old["id"])
        new = k.add_task("new")
        k.update(new["id"], "MAIN", status="done")
        out = history.list_closed(board="default")
        self.assertEqual([r["id"] for r in out["tasks"]], [new["id"], old["id"]])

    def test_filter_by_assignee(self):
        t1 = k.add_task("a")
        k.claim("W1", t1["id"])
        k.update(t1["id"], "W1", status="done")
        t2 = k.add_task("b")
        k.claim("W2", t2["id"])
        k.update(t2["id"], "W2", status="done")
        out = history.list_closed(board="default", assignee="W1")
        self.assertEqual([r["id"] for r in out["tasks"]], [t1["id"]])

    def test_filter_by_lane(self):
        t1 = k.add_task("a", lane="owner")
        k.update(t1["id"], "OWNER", status="done")
        t2 = k.add_task("b", lane="worker")
        k.update(t2["id"], "OWNER", status="done")
        out = history.list_closed(board="default", lane="owner")
        self.assertEqual([r["id"] for r in out["tasks"]], [t1["id"]])

    def test_filter_by_text_search(self):
        t1 = k.add_task("fix the album bug")
        k.update(t1["id"], "OWNER", status="done")
        t2 = k.add_task("unrelated task")
        k.update(t2["id"], "OWNER", status="done")
        out = history.list_closed(board="default", q="album")
        self.assertEqual([r["id"] for r in out["tasks"]], [t1["id"]])

    def test_filter_by_date_range(self):
        old = k.add_task("old")
        k.update(old["id"], "MAIN", status="done")
        self.age("UPDATE tasks SET updated_at=%s WHERE id=%s", time.time() - 10 * DAY, old["id"])
        new = k.add_task("new")
        k.update(new["id"], "MAIN", status="done")
        out = history.list_closed(board="default", since=time.time() - DAY)
        self.assertEqual([r["id"] for r in out["tasks"]], [new["id"]])

    def test_pagination(self):
        for i in range(5):
            t = k.add_task(f"t{i}")
            k.update(t["id"], "MAIN", status="done")
        out = history.list_closed(board="default", limit=2, offset=0)
        self.assertEqual(out["total"], 5)
        self.assertEqual(len(out["tasks"]), 2)
        out2 = history.list_closed(board="default", limit=2, offset=4)
        self.assertEqual(len(out2["tasks"]), 1)

    def test_board_scoping(self):
        t1 = k.add_task("a", board="boarda")
        k.update(t1["id"], "MAIN", status="done")
        t2 = k.add_task("b", board="boardb")
        k.update(t2["id"], "MAIN", status="done")
        out = history.list_closed(board="boarda")
        self.assertEqual([r["id"] for r in out["tasks"]], [t1["id"]])

    def test_board_none_resolves_consistently_for_live_and_archived(self):
        # board=None must scope live and archived rows to the *same* resolved
        # board (not "default" for live vs every board for archived).
        t1 = k.add_task("a", board="default")
        k.update(t1["id"], "MAIN", status="done")
        self.archive_task(t1["id"])
        t2 = k.add_task("b", board="boardb")
        k.update(t2["id"], "MAIN", status="done")
        self.archive_task(t2["id"])
        out = history.list_closed(board=None)
        self.assertEqual([r["id"] for r in out["tasks"]], [t1["id"]])


class TestHistoryGetClosedTask(HistoryCase):
    def test_get_live_closed_task(self):
        t = k.add_task("x")
        k.update(t["id"], "MAIN", status="done", report="shipped")
        got = history.get_closed_task(t["id"])
        self.assertEqual(got["id"], t["id"])
        self.assertEqual(got["report"], "shipped")

    def test_get_archived_task_with_events_and_links(self):
        t = k.add_task("x")
        k.update(t["id"], "MAIN", mr="be-app!1")
        k.update(t["id"], "MAIN", status="done", report="shipped")
        self.archive_task(t["id"])
        got = history.get_closed_task(t["id"])
        self.assertIsNotNone(got)
        self.assertEqual(got["report"], "shipped")
        self.assertTrue(got["_archived"])
        self.assertTrue(any(e["kind"] == "created" for e in got["events"]))
        self.assertEqual(got["links"][0]["ref"], "be-app!1")

    def test_get_open_task_returns_none(self):
        t = k.add_task("x")
        self.assertIsNone(history.get_closed_task(t["id"]))

    def test_get_nonexistent_task_returns_none(self):
        self.assertIsNone(history.get_closed_task(999999))

    def test_gc_never_deletes_the_archive_copy(self):
        # The whole point of History: gc's normal retention must not make
        # closed work unqueryable, just move it out of the live DB.
        t = k.add_task("x")
        k.update(t["id"], "MAIN", status="done", report="shipped")
        self.archive_task(t["id"])
        self.assertIsNotNone(history.get_closed_task(t["id"]))
        # run gc a few more times; the archived copy must keep being found
        for _ in range(3):
            gc.run()
        self.assertIsNotNone(history.get_closed_task(t["id"]))


class TestAgentWorkLog(HistoryCase):
    def test_agent_work_log_live(self):
        t = k.add_task("x")
        k.claim("W1", t["id"])
        k.update(t["id"], "W1", status="done", report="shipped")
        out = history.agent_work_log("W1", board="default")
        self.assertEqual([r["id"] for r in out["tasks"]], [t["id"]])

    def test_agent_work_log_includes_archived(self):
        t = k.add_task("x")
        k.claim("W1", t["id"])
        k.update(t["id"], "W1", status="done", report="shipped")
        self.archive_task(t["id"])
        out = history.agent_work_log("W1", board="default")
        self.assertEqual([r["id"] for r in out["tasks"]], [t["id"]])

    def test_agent_work_log_other_agent_excluded(self):
        t = k.add_task("x")
        k.claim("W1", t["id"])
        k.update(t["id"], "W1", status="done")
        out = history.agent_work_log("W2", board="default")
        self.assertEqual(out["tasks"], [])


class TestHistoryWebApi(HistoryCase):
    def test_api_history_lists_closed(self):
        t = k.add_task("x")
        k.update(t["id"], "MAIN", status="done", report="shipped")
        with WebServer() as web:
            status, _, body = web.request("GET", "/api/history?board=default")
        self.assertEqual(status, 200)
        self.assertEqual([r["id"] for r in body["tasks"]], [t["id"]])

    def test_api_task_falls_back_to_archive(self):
        t = k.add_task("x")
        k.update(t["id"], "MAIN", status="done", report="shipped")
        self.archive_task(t["id"])
        with WebServer() as web:
            status, _, body = web.request("GET", f"/api/task/{t['id']}")
        self.assertEqual(status, 200)
        self.assertEqual(body["report"], "shipped")
        self.assertTrue(body["_archived"])

    def test_api_task_404_for_missing(self):
        with WebServer() as web:
            status, _, body = web.request("GET", "/api/task/999999")
        self.assertEqual(status, 404)

    def test_api_agent_log(self):
        t = k.add_task("x")
        k.claim("W1", t["id"])
        k.update(t["id"], "W1", status="done", report="shipped")
        with WebServer() as web:
            status, _, body = web.request("GET", "/api/agent-log?name=W1&board=default")
        self.assertEqual(status, 200)
        self.assertEqual([r["id"] for r in body["tasks"]], [t["id"]])

    def test_api_agent_log_requires_name(self):
        with WebServer() as web:
            status, _, _ = web.request("GET", "/api/agent-log")
        self.assertEqual(status, 400)


if __name__ == "__main__":
    import unittest

    unittest.main()
