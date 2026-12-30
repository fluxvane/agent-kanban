"""/api/metrics — cycle time, review time, reap/pause counts, throughput."""

import datetime
import os
import time
import unittest
from unittest import mock

from agent_kanban import core as k
from agent_kanban.core import metrics
from tests.helpers import TempDBTestCase, WebServer

_metrics = metrics.compute


def _insert_events(task_id, events):
    """events: [(kind, agent, ts), ...] in order."""
    with k._session(write=True) as c:
        for kind, agent, ts in events:
            c.execute(
                "INSERT INTO events(task_id,agent,kind,message,ts) VALUES(%s,%s,%s,%s,%s)",
                (task_id, agent, kind, "", ts),
            )


class TestMetrics(TempDBTestCase):
    def test_cycle_and_throughput(self):
        t = k.add_task("cycle me", lane="worker")
        now = time.time()
        _insert_events(
            t["id"],
            [
                ("claimed", "W1", now - 4 * 86400),
                ("status:done", "W1", now - 2 * 86400),
            ],
        )
        m = _metrics(board="*")
        self.assertEqual(m["cycle_secs"]["count"], 1)
        self.assertAlmostEqual(m["cycle_secs"]["avg"], 2 * 86400, places=0)
        # done 2 days ago lands in that day's throughput bucket
        two_days_ago = (datetime.date.today() - datetime.timedelta(days=2)).isoformat()
        row = next(r for r in m["throughput"] if r["day"] == two_days_ago)
        self.assertEqual(row["done"], 1)
        self.assertEqual(len(m["throughput"]), 14)

    def test_created_per_day_counts_the_tasks_of_the_board(self):
        with k._session(write=True) as c:
            for board, days_ago in (("a", 0), ("a", 2), ("a", 2), ("b", 2), ("a", 20)):
                tid = k.add_task("t", board=board)["id"]
                c.execute("UPDATE tasks SET created_at=%s WHERE id=%s", (time.time() - days_ago * 86400, tid))
        day = (datetime.date.today() - datetime.timedelta(days=2)).isoformat()
        for board, on_day, in_all in (("a", 2, 3), ("b", 1, 1), ("*", 3, 4)):
            with self.subTest(board=board):
                rows = _metrics(board=board)["throughput"]
                self.assertEqual(next(r for r in rows if r["day"] == day)["created"], on_day)
                self.assertEqual(sum(r["created"] for r in rows), in_all)

    def test_throughput_ends_on_the_local_today(self):
        # 20:00 UTC is already tomorrow at +07; 03:00 UTC is still yesterday at -07.
        self.addCleanup(time.tzset)
        cases = (("east", "Etc/GMT-7", 20, "2026-01-16"), ("west", "Etc/GMT+7", 3, "2026-01-14"))
        for board, zone, utc_hour, today in cases:
            now = datetime.datetime(2026, 1, 15, utc_hour, tzinfo=datetime.timezone.utc).timestamp()
            with self.subTest(zone=zone), mock.patch.dict(os.environ, {"TZ": zone}):
                time.tzset()
                tid = k.add_task("t", board=board)["id"]
                with k._session(write=True) as c:
                    c.execute("UPDATE tasks SET created_at=%s WHERE id=%s", (now - 60, tid))
                with mock.patch("time.time", return_value=now):
                    rows = _metrics(board=board)["throughput"]
                self.assertEqual((rows[-1]["day"], rows[-1]["created"]), (today, 1))

    def test_done_older_than_30d_not_in_cycle(self):
        t = k.add_task("old", lane="worker")
        now = time.time()
        _insert_events(t["id"], [("claimed", "W1", now - 40 * 86400), ("status:done", "W1", now - 35 * 86400)])
        m = _metrics(board="*")
        self.assertEqual(m["cycle_secs"]["count"], 0)
        self.assertIsNone(m["cycle_secs"]["avg"])

    def test_review_time_closed_and_open(self):
        now = time.time()
        t1 = k.add_task("reviewed", lane="worker")
        _insert_events(t1["id"], [("status:review", "W1", now - 7200), ("status:done", "W1", now - 3600)])
        t2 = k.add_task("in review", lane="worker", status="review", assignee="W1")
        _insert_events(t2["id"], [("status:review", "W1", now - 900)])
        m = _metrics(board="*")
        self.assertEqual(m["review_secs"]["count"], 1)
        self.assertAlmostEqual(m["review_secs"]["avg"], 3600, places=0)
        self.assertEqual(m["in_review"], 1)

    def test_reaps_and_pauses_by_agent(self):
        t1 = k.add_task("one", lane="worker")
        t2 = k.add_task("two", lane="worker")
        k.claim("W1", t2["id"])
        k.pause(t2["id"], "W1", "+1h", note="quota")
        with k._session(write=True) as c:
            for tid, agent in ((t1["id"], "W1"), (t1["id"], "W1"), (t2["id"], "W2")):
                c.execute(
                    "INSERT INTO events(task_id,agent,kind,message,ts) VALUES(%s,%s,%s,%s,%s)",
                    (tid, "SYSTEM", "lease_expired", f"agent={agent}; last_note=", time.time()),
                )
        m = _metrics(board="*")
        self.assertEqual(m["reaps"], {"W1": 2, "W2": 1})
        self.assertEqual(m["pauses"], {"W1": 1})

    def test_board_filter(self):
        t1 = k.add_task("a", lane="worker", board="default")
        t2 = k.add_task("b", lane="worker", board="other")
        now = time.time()
        for tid, dur in ((t1["id"], 3600), (t2["id"], 7200)):
            _insert_events(tid, [("claimed", "W1", now - dur - 100), ("status:done", "W1", now - 100)])
        m = _metrics(board="other")
        self.assertEqual(m["board"], "other")
        self.assertEqual(m["cycle_secs"]["count"], 1)
        self.assertAlmostEqual(m["cycle_secs"]["avg"], 7200, places=0)
        m_all = _metrics(board="*")
        self.assertEqual(m_all["cycle_secs"]["count"], 2)


class TestMetricsEndpoint(TempDBTestCase):
    def test_api_metrics_shape(self):
        with WebServer() as web:
            status, _, body = web.request("GET", "/api/metrics")
        self.assertEqual(status, 200)
        for key in ("board", "cycle_secs", "review_secs", "in_review", "reaps", "pauses", "throughput", "now"):
            self.assertIn(key, body)
        self.assertEqual(body["board"], "*")

    def test_api_metrics_board_param(self):
        with WebServer() as web:
            status, _, body = web.request("GET", "/api/metrics?board=default")
        self.assertEqual(status, 200)
        self.assertEqual(body["board"], "default")


if __name__ == "__main__":
    unittest.main()
