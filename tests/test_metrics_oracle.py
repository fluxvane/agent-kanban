"""the SQL metrics (agent_kanban.metrics) must equal the original
Python implementation on the same data, and be cached by MAX(events.id).

`_oracle_metrics` is the original implementation, verbatim from the web server
before the SQL metrics: it reads every event of the board into Python.
"""

import os
import random
import re
import time
import unittest
from unittest import mock

from agent_kanban import core as k
from agent_kanban.core import boards, metrics
from agent_kanban.storage import db as _db
from tests.helpers import TempDBTestCase, create_schema, drop_schema

DAY = 86400


def _oracle_metrics(board="*"):
    board = board or "*"
    b, _ = boards.resolve(board)
    c = k.conn()
    try:
        where, args = (" AND t.board=%s", (b,)) if b != "*" else ("", ())
        rows = c.execute(
            f"SELECT e.id, e.task_id, e.agent, e.kind, e.message, e.ts FROM events e "
            f"LEFT JOIN tasks t ON t.id = e.task_id WHERE 1=1{where} ORDER BY e.id",
            args,
        ).fetchall()
        created = [r["ts"] for r in c.execute(f"SELECT t.created_at AS ts FROM tasks t WHERE 1=1{where}", args)]
    finally:
        c.close()
    now = time.time()
    cutoff30, cutoff14 = now - 30 * 86400, now - 14 * 86400

    per_task = {}
    for e in rows:
        per_task.setdefault(e["task_id"], []).append(e)

    cycles, review_secs, open_review = [], [], 0
    reaps, pauses, done_by_day = {}, {}, {}
    for evs in per_task.values():
        first_claim = None
        review_enter = None
        for e in evs:
            kind = e["kind"]
            if kind in ("claimed", "reclaimed") and first_claim is None:
                first_claim = e["ts"]
            if kind.startswith("status:"):
                status = kind.split(":", 1)[1]
                if status == "paused":
                    pauses[e["agent"]] = pauses.get(e["agent"], 0) + 1
                if status == "review":
                    review_enter = e["ts"]
                else:
                    if review_enter is not None and e["ts"] and e["ts"] >= review_enter:
                        review_secs.append(e["ts"] - review_enter)
                    review_enter = None
                if status == "done":
                    if first_claim is not None and e["ts"] >= cutoff30:
                        cycles.append(e["ts"] - first_claim)
                    if e["ts"] >= cutoff14:
                        day = time.strftime("%Y-%m-%d", time.localtime(e["ts"]))
                        done_by_day[day] = done_by_day.get(day, 0) + 1
        if review_enter is not None and review_enter >= cutoff30:
            open_review += 1
    for e in rows:
        if e["kind"] == "lease_expired" and e["ts"] >= cutoff30:
            m = re.match(r"agent=([^;]*)", e["message"] or "")
            name = m.group(1) if m else e["agent"]
            reaps[name] = reaps.get(name, 0) + 1

    throughput = []
    base = int(now // 86400)
    for d in range(13, -1, -1):
        day = time.strftime("%Y-%m-%d", time.localtime((base - d) * 86400 + 43200))
        made = sum(time.strftime("%Y-%m-%d", time.localtime(ts)) == day for ts in created if ts >= cutoff14)
        throughput.append({"day": day, "created": made, "done": done_by_day.get(day, 0)})

    def _stat(xs):
        if not xs:
            return {"count": 0, "avg": None, "median": None}
        xs = sorted(xs)
        mid = len(xs) // 2
        median = xs[mid] if len(xs) % 2 else (xs[mid - 1] + xs[mid]) / 2
        return {"count": len(xs), "avg": round(sum(xs) / len(xs), 1), "median": round(median, 1)}

    return {
        "board": b,
        "cycle_secs": _stat(cycles),
        "review_secs": _stat(review_secs),
        "in_review": open_review,
        "reaps": dict(sorted(reaps.items())),
        "pauses": dict(sorted(pauses.items())),
        "throughput": throughput,
        "now": now,
    }


class OracleCase(TempDBTestCase):
    def setUp(self):
        super().setUp()
        metrics._CACHE.clear()
        self.now = time.time()

    def task(self, board="default"):
        return k.add_task("t", lane="worker", board=board)["id"]

    def ev(self, task_id, kind, age_secs, agent="W1", message=""):
        """Insert one event `age_secs` ago (ids ascend in call order)."""
        with k._session(write=True) as c:
            c.execute(
                "INSERT INTO events(task_id,agent,kind,message,ts) VALUES(%s,%s,%s,%s,%s)",
                (task_id, agent, kind, message, self.now - age_secs),
            )

    def assertSame(self, board="*"):
        want = _oracle_metrics(board)
        got = metrics.compute(board)
        want.pop("now")
        got = {k_: v for k_, v in got.items() if k_ != "now"}
        self.assertEqual(got, want)
        return got


class TestMetricsMatchOracle(OracleCase):
    def test_empty_board(self):
        got = self.assertSame("*")
        self.assertEqual(got["cycle_secs"], {"count": 0, "avg": None, "median": None})
        self.assertEqual(got["in_review"], 0)
        self.assertEqual(got["reaps"], {})

    def test_cycle_edge_cases(self):
        never_claimed = self.task()
        self.ev(never_claimed, "status:done", 2 * DAY)
        reclaimed_first = self.task()
        self.ev(reclaimed_first, "reclaimed", 5 * DAY)
        self.ev(reclaimed_first, "claimed", 4 * DAY)  # later claim must not replace the first
        self.ev(reclaimed_first, "status:done", 1 * DAY)
        done_twice = self.task()  # reopened and finished again: each done is a cycle
        self.ev(done_twice, "claimed", 9 * DAY)
        self.ev(done_twice, "status:done", 8 * DAY)
        self.ev(done_twice, "status:in_progress", 7 * DAY)
        self.ev(done_twice, "status:done", 3 * DAY)
        claim_after_done = self.task()  # claim recorded after the done does not count for it
        self.ev(claim_after_done, "status:done", 6 * DAY)
        self.ev(claim_after_done, "claimed", 5 * DAY)
        old_done = self.task()
        self.ev(old_done, "claimed", 45 * DAY)
        self.ev(old_done, "status:done", 40 * DAY)
        got = self.assertSame("*")
        self.assertEqual(got["cycle_secs"]["count"], 3)

    def test_review_edge_cases(self):
        reenter = self.task()  # review -> in_progress -> review -> done: two closed spans
        for kind, age in (
            ("status:review", 10 * 3600),
            ("status:in_progress", 9 * 3600),
            ("status:review", 8 * 3600),
            ("status:done", 6 * 3600),
        ):
            self.ev(reenter, kind, age)
        consecutive = self.task()  # only the latest review entry starts the span
        for kind, age in (("status:review", 5000), ("status:review", 3000), ("status:blocked", 1000)):
            self.ev(consecutive, kind, age)
        clock_skew = self.task()  # closing event older than the review entry: skipped
        self.ev(clock_skew, "status:review", 1000)
        self.ev(clock_skew, "status:done", 5000)
        still_open = self.task()
        self.ev(still_open, "status:review", 900)
        reopened_then_review = self.task()
        self.ev(reopened_then_review, "status:review", 7000)
        self.ev(reopened_then_review, "status:in_progress", 6000)
        self.ev(reopened_then_review, "status:review", 500)
        stale_review = self.task()  # in review for 40 days: closed-span logic n/a, not counted as open
        self.ev(stale_review, "status:review", 40 * DAY)
        with_heartbeats = self.task()  # non-status events between review and its closer are ignored
        self.ev(with_heartbeats, "status:review", 4000)
        self.ev(with_heartbeats, "heartbeat", 3900)
        self.ev(with_heartbeats, "note", 3800)
        self.ev(with_heartbeats, "status:done", 3500)
        got = self.assertSame("*")
        self.assertEqual(got["in_review"], 2)  # still_open + reopened_then_review
        self.assertEqual(got["review_secs"]["count"], 5)

    def test_pauses_per_agent_are_all_time(self):
        a, b = self.task(), self.task()
        self.ev(a, "status:paused", 100 * DAY, agent="W1")
        self.ev(a, "status:paused", 1 * DAY, agent="W1")
        self.ev(b, "status:paused", 1 * DAY, agent="W2")
        self.ev(b, "status:in_progress", 1000, agent="W2")
        got = self.assertSame("*")
        self.assertEqual(got["pauses"], {"W1": 2, "W2": 1})

    def test_lease_expired_agent_parsing(self):
        t = self.task()
        for message, agent in (
            ("agent=W1; last_note=x", "SYSTEM"),
            ("agent=W1; last_note=y", "SYSTEM"),
            ("agent=W2", "SYSTEM"),  # no ';'
            ("agent=; last_note=z", "SYSTEM"),  # empty name stays empty
            ("agent=W;3; last_note=z", "SYSTEM"),  # name ends at the first ';'
            ("AGENT=upper", "SYSTEM"),  # prefix is case-sensitive: falls back to event agent
            ("no prefix here", "OWNER"),
            ("", "SYSTEM"),
        ):
            self.ev(t, "lease_expired", 3600, agent=agent, message=message)
        self.ev(t, "lease_expired", 40 * DAY, message="agent=OLD; last_note=")  # outside the 30d window
        with k._session(write=True) as c:  # NULL message falls back to the event agent
            c.execute(
                "INSERT INTO events(task_id,agent,kind,message,ts) VALUES(%s,%s,%s,NULL,%s)",
                (t, "NULLMSG", "lease_expired", self.now - 10),
            )
        got = self.assertSame("*")
        self.assertEqual(got["reaps"]["W1"], 2)
        self.assertNotIn("OLD", got["reaps"])

    def test_throughput_days(self):
        t = self.task()
        for age in (100, 3 * 3600, DAY + 10, 2 * DAY, 5 * DAY + 50, 13 * DAY, 15 * DAY, 20 * DAY):
            self.ev(t, "status:done", age)
        self.assertSame("*")

    def test_boards_and_orphan_events(self):
        a, b = self.task("default"), self.task("other")
        for tid in (a, b):
            self.ev(tid, "claimed", 5000)
            self.ev(tid, "status:review", 4000)
            self.ev(tid, "status:done", 3000)
        self.ev(a, "status:paused", 100)
        self.ev(987654, "claimed", 9000)  # event of a task that no longer exists: only in '*'
        self.ev(987654, "status:done", 1000)
        for board in ("*", "default", "other"):
            with self.subTest(board=board):
                self.assertSame(board)
        self.assertEqual(metrics.compute("*")["cycle_secs"]["count"], 3)
        self.assertEqual(metrics.compute("other")["cycle_secs"]["count"], 1)

    def test_random_histories(self):
        rng = random.Random(20261001)
        kinds = [
            "created",
            "claimed",
            "reclaimed",
            "heartbeat",
            "note",
            "status:in_progress",
            "status:review",
            "status:review",
            "status:blocked",
            "status:paused",
            "status:done",
            "status:todo",
            "lease_expired",
        ]
        agents = ["W1", "W2", "SYSTEM", "OWNER"]
        tids = [self.task(rng.choice(["default", "other"])) for _ in range(25)] + [424242]
        with k._session(write=True) as c:
            for _ in range(900):
                kind = rng.choice(kinds)
                age = rng.uniform(1, 60 * DAY)
                msg = f"agent={rng.choice(agents)}; last_note=" if kind == "lease_expired" else ""
                c.execute(
                    "INSERT INTO events(task_id,agent,kind,message,ts) VALUES(%s,%s,%s,%s,%s)",
                    (rng.choice(tids), rng.choice(agents), kind, msg, self.now - age),
                )
        for board in ("*", "default", "other"):
            with self.subTest(board=board):
                got = self.assertSame(board)
                self.assertGreater(got["cycle_secs"]["count"] + got["review_secs"]["count"], 0)


class TestMetricsCache(OracleCase):
    def computes(self):
        real = metrics._compute
        calls = []

        def spy(c, b, now):
            calls.append(b)
            return real(c, b, now)

        return calls, mock.patch.object(metrics, "_compute", spy)

    def test_second_call_without_new_events_does_not_recompute(self):
        t = self.task()
        self.ev(t, "claimed", 100)
        calls, patch = self.computes()
        with patch:
            first = metrics.compute("*")
            second = metrics.compute("*")
            self.assertEqual(calls, ["*"])
            self.assertIs(first, second)
            metrics.compute("default")  # other board: own entry
            self.assertEqual(calls, ["*", "default"])

    def test_new_event_invalidates(self):
        t = self.task()
        self.ev(t, "claimed", 100)
        calls, patch = self.computes()
        with patch:
            self.assertEqual(metrics.compute("*")["cycle_secs"]["count"], 0)
            self.ev(t, "status:done", 10)
            self.assertEqual(metrics.compute("*")["cycle_secs"]["count"], 1)
            self.assertEqual(len(calls), 2)

    def test_ttl_expires_entry(self):
        t = self.task()
        self.ev(t, "claimed", 100)
        calls, patch = self.computes()
        with patch, mock.patch.object(metrics, "CACHE_TTL_SECS", 30):
            metrics.compute("*")
            key, (max_id, computed_at, result) = next(iter(metrics._CACHE.items()))
            metrics._CACHE[key] = (max_id, computed_at - 31, result)
            metrics.compute("*")
            self.assertEqual(len(calls), 2)

    def test_cache_is_per_database(self):
        t = self.task()
        self.ev(t, "claimed", 100)
        self.ev(t, "status:done", 10)
        self.assertEqual(metrics.compute("*")["cycle_secs"]["count"], 1)
        other_schema, other_url = create_schema()
        self.addCleanup(drop_schema, other_schema)
        self.addCleanup(_db.close_pool)
        old = os.environ["KANBAN_DATABASE_URL"]
        os.environ["KANBAN_DATABASE_URL"] = other_url
        try:
            with k._session(write=True) as c:  # same MAX(events.id) as the first DB would give
                c.execute("INSERT INTO events(task_id,agent,kind,message,ts) VALUES(1,'W1','heartbeat','',%s)", (1.0,))
                c.execute("INSERT INTO events(task_id,agent,kind,message,ts) VALUES(1,'W1','heartbeat','',%s)", (1.0,))
            self.assertEqual(metrics.compute("*")["cycle_secs"]["count"], 0)
        finally:
            os.environ["KANBAN_DATABASE_URL"] = old


class TestEventsIndexes(TempDBTestCase):
    def test_events_indexes_exist_in_the_schema(self):
        with k._session(write=False) as c:
            names = {
                r["indexname"]
                for r in c.execute("SELECT indexname FROM pg_indexes WHERE schemaname = current_schema()")
            }
        self.assertTrue({"idx_events_ts", "idx_events_kind_ts"} <= names)


if __name__ == "__main__":
    unittest.main()
