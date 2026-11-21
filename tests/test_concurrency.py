"""Concurrency guarantees of the Postgres claim path (WIP limits, dependency guard, op_id)."""

import os
import tempfile
import threading
import unittest
from unittest import mock

from agent_kanban import core as k
from agent_kanban.core import boards
from agent_kanban.storage import db
from tests.helpers import HANG_GUARD_SECS, TempDBTestCase

WIP = 3
TASKS = 20
THREADS = 8


def _run_threads(target, n):
    """Start n threads together (barrier) and collect exceptions instead of losing them."""
    barrier = threading.Barrier(n)
    errors = []

    def wrap(i):
        try:
            barrier.wait(timeout=HANG_GUARD_SECS)
            target(i)
        except BaseException as e:  # noqa: BLE001 - reported to the test thread
            errors.append(e)

    threads = [threading.Thread(target=wrap, args=(i,), daemon=True) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=HANG_GUARD_SECS)
        assert not t.is_alive(), "worker thread hung"
    if errors:
        raise errors[0]


def _held(lane="worker"):
    with k._session(write=False) as c:
        return c.execute(
            "SELECT COUNT(*) AS n FROM tasks WHERE lane=%s AND status IN ('claimed','in_progress')", (lane,), last=True
        ).fetchone()["n"]


class TestConcurrentClaims(TempDBTestCase):
    def setUp(self):
        super().setUp()
        boards.set_wip("default", "worker", WIP)
        for i in range(TASKS):
            k.add_task(f"t{i}", lane="worker")

    def test_wip_limit_is_never_exceeded_and_nothing_is_claimed_twice(self):
        # Several independent rounds (fresh board each): a missing lock only loses the race some of the time.
        for rnd in range(6):
            board = f"round{rnd}"
            boards.set_wip(board, "worker", WIP)
            for i in range(TASKS):
                k.add_task(f"t{i}", lane="worker", board=board)
            claimed = [[] for _ in range(THREADS)]
            limit_hits = [0] * THREADS

            def worker(i):
                # Every thread asks for more than its share; the lane only has room for WIP tasks.
                for _ in range(TASKS):
                    try:
                        t = k.claim(f"W{i}", lane="worker", board=board)
                    except ValueError as e:
                        assert "WIP limit" in str(e), e
                        limit_hits[i] += 1
                        continue
                    if t is None:
                        return
                    claimed[i].append(t["id"])

            _run_threads(worker, THREADS)

            won = [tid for ids in claimed for tid in ids]
            self.assertEqual(len(won), WIP, f"{board}: exactly the WIP limit may be claimed, never more")
            self.assertEqual(len(set(won)), len(won), "a task was claimed twice")
            with k._session(write=False) as c:
                held = c.execute(
                    "SELECT COUNT(*) AS n FROM tasks WHERE board=%s AND status IN ('claimed','in_progress')",
                    (board,),
                    last=True,
                ).fetchone()["n"]
            self.assertEqual(held, WIP)
            self.assertGreater(sum(limit_hits), 0, "losers must be told about the WIP limit")

    def test_drain_with_workers_finishing_never_exceeds_limit(self):
        done_by = [[] for _ in range(THREADS)]
        stop = threading.Event()
        peak = [0]

        def sampler():
            while not stop.is_set():
                peak[0] = max(peak[0], _held())

        s = threading.Thread(target=sampler, daemon=True)
        s.start()

        def worker(i):
            idle = 0
            while idle < 200:
                try:
                    t = k.claim(f"W{i}", lane="worker")
                except ValueError:  # at the limit right now: someone else holds the slots
                    idle += 1
                    continue
                if t is None:
                    return
                k.update(t["id"], f"W{i}", status="done", report="ok")
                done_by[i].append(t["id"])

        try:
            _run_threads(worker, THREADS)
        finally:
            stop.set()
            s.join(timeout=HANG_GUARD_SECS)

        finished = [tid for ids in done_by for tid in ids]
        self.assertEqual(sorted(finished), sorted({t["id"] for t in k.list_tasks(include_closed=True)}))
        self.assertEqual(len(finished), TASKS, "every task is finished exactly once")
        self.assertLessEqual(peak[0], WIP, f"saw {peak[0]} tasks held with a limit of {WIP}")

    def test_claim_by_id_race_has_one_winner(self):
        t = k.add_task("contested", lane="worker")
        boards.set_wip("default", "worker", None)
        wins, losses = [], []

        def worker(i):
            try:
                k.claim(f"W{i}", t["id"])
                wins.append(i)
            except ValueError as e:
                losses.append(str(e))

        _run_threads(worker, THREADS)
        self.assertEqual(len(wins), 1)
        self.assertEqual(len(losses), THREADS - 1)
        self.assertEqual(k.get_task(t["id"])["assignee"], f"W{wins[0]}")

    def test_by_id_claims_respect_wip_limit(self):
        ids = [t["id"] for t in k.list_tasks(lane="worker")][:THREADS]

        def worker(i):
            try:
                k.claim(f"W{i}", ids[i])
            except ValueError:
                pass

        _run_threads(worker, THREADS)
        self.assertEqual(_held(), WIP)


class TestConcurrentDeps(TempDBTestCase):
    def test_dependent_task_is_not_claimable_until_dependency_is_done(self):
        dep = k.add_task("dep", status="blocked", assignee="MAIN")
        blocked = k.add_task("blocked", depends_on=[dep["id"]])
        results = []

        def worker(i):
            try:
                results.append(k.claim(f"W{i}", lane="worker"))
            except ValueError as e:
                results.append(str(e))

        _run_threads(worker, 4)
        self.assertEqual(results, [None] * 4)
        self.assertEqual(k.get_task(blocked["id"])["status"], "todo")


class TestConcurrentOpId(TempDBTestCase):
    def test_same_op_id_runs_once(self):
        out = []

        def worker(i):
            out.append(k.add_task("once", op_id="op-concurrent")["id"])

        _run_threads(worker, 6)
        self.assertEqual(len(set(out)), 1, out)
        self.assertEqual(len(k.list_tasks(include_closed=True)), 1)

    def test_same_claim_op_id_runs_once(self):
        k.add_task("a")
        k.add_task("b")
        out = []

        def worker(i):
            out.append(k.claim("W1", lane="worker", op_id="op-claim")["id"])

        _run_threads(worker, 4)
        self.assertEqual(len(set(out)), 1, out)
        self.assertEqual(sum(1 for t in k.list_tasks() if t["status"] == "claimed"), 1)


class TestPoolSize(unittest.TestCase):
    def test_pool_max_is_configurable(self):
        with tempfile.TemporaryDirectory() as home:
            env = {"KANBAN_HOME": home, "KANBAN_DB_POOL_MAX": "5", "KANBAN_DB_POOL_MIN": "9"}
            with mock.patch.dict(os.environ, env):
                self.assertEqual(db._pool_size(), (5, 5), "min is clamped to max")
            with mock.patch.dict(os.environ, {"KANBAN_HOME": home}):
                os.environ.pop("KANBAN_DB_POOL_MAX", None)
                os.environ.pop("KANBAN_DB_POOL_MIN", None)
                self.assertEqual(db._pool_size(), (db.POOL_MIN_DEFAULT, db.POOL_MAX_DEFAULT))


if __name__ == "__main__":
    unittest.main()
