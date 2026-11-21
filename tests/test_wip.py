"""per-lane WIP limits — boards.wip_limits, claim refusal at n+1."""

import os
import subprocess
import sys
import unittest

from agent_kanban import core as k
from agent_kanban.core import boards
from tests.helpers import TempDBTestCase


class TestWipBoards(TempDBTestCase):
    def test_set_and_list_wip(self):
        out = boards.set_wip("default", "worker", 2)
        self.assertEqual(out["wip_limits"], {"worker": 2})
        self.assertEqual(boards.list_wip("default")["wip_limits"], {"worker": 2})
        rows = {b["name"]: b for b in boards.list_boards()}
        self.assertEqual(rows["default"]["wip_limits"], {"worker": 2})

    def test_clear_wip(self):
        boards.set_wip("default", "worker", 1)
        out = boards.set_wip("default", "worker", None)
        self.assertEqual(out["wip_limits"], {})
        self.assertEqual(boards.list_wip("default")["wip_limits"], {})

    def test_invalid_wip_args(self):
        with self.assertRaises(ValueError):
            boards.set_wip("Bad Board!", "worker", 1)
        with self.assertRaises(ValueError):
            boards.set_wip("default", "Bad Lane", 1)
        with self.assertRaises(ValueError):
            boards.set_wip("default", "worker", -1)

    def test_other_lanes_untouched(self):
        boards.set_wip("default", "worker", 1)
        boards.set_wip("default", "owner", 3)
        self.assertEqual(boards.list_wip("default")["wip_limits"], {"worker": 1, "owner": 3})


class TestWipClaim(TempDBTestCase):
    def test_nth_plus_one_claim_raises(self):
        boards.set_wip("default", "worker", 2)
        t1 = k.add_task("t1")
        t2 = k.add_task("t2")
        k.add_task("t3")
        k.claim("W1", t1["id"])
        k.claim("W2", t2["id"])
        with self.assertRaisesRegex(ValueError, r"lane 'worker' is at WIP limit 2 \(2 tasks claimed/in_progress\)"):
            k.claim("W3")

    def test_count_includes_in_progress(self):
        boards.set_wip("default", "worker", 1)
        t1 = k.add_task("t1")
        k.add_task("t2")
        k.claim("W1", t1["id"])
        k.update(t1["id"], "W1", "in_progress")
        with self.assertRaisesRegex(ValueError, "WIP limit"):
            k.claim("W2")

    def test_no_limit_is_unlimited(self):
        for _ in range(4):
            k.add_task("t")
        for i in range(4):
            self.assertIsNotNone(k.claim(f"W{i}"))

    def test_per_lane_isolation(self):
        boards.add_lane("default", "qa")
        boards.set_wip("default", "qa", 1)
        qa1 = k.add_task("qa1", lane="qa")
        k.add_task("qa2", lane="qa")
        k.add_task("w1")
        self.assertEqual(k.claim("W1", qa1["id"])["lane"], "qa")
        with self.assertRaisesRegex(ValueError, "WIP limit"):
            k.claim("W2", lane="qa")
        self.assertIsNotNone(k.claim("W3"))  # worker lane unaffected

    def test_free_lane_still_claims_next(self):
        boards.add_lane("default", "qa")
        boards.set_wip("default", "worker", 1)
        k.add_task("w1", priority=1)
        k.add_task("w2", priority=1)
        q = k.add_task("qa1", lane="qa", priority=3)
        self.assertEqual(k.claim("W1")["lane"], "worker")
        got = k.claim("W2")
        self.assertEqual(got["id"], q["id"])

    def test_claim_by_id_at_limit_raises(self):
        boards.set_wip("default", "worker", 1)
        t1 = k.add_task("t1")
        t2 = k.add_task("t2")
        k.claim("W1", t1["id"])
        with self.assertRaisesRegex(ValueError, "WIP limit"):
            k.claim("W2", t2["id"])

    def test_reclaim_own_at_limit_allowed(self):
        boards.set_wip("default", "worker", 1)
        t1 = k.add_task("t1")
        k.claim("W1", t1["id"])
        got = k.claim("W1", t1["id"])
        self.assertEqual(got["status"], "claimed")

    def test_slot_frees_after_done(self):
        boards.set_wip("default", "worker", 1)
        t1 = k.add_task("t1")
        t2 = k.add_task("t2")
        k.claim("W1", t1["id"])
        k.update(t1["id"], "W1", "done")
        self.assertEqual(k.claim("W2")["id"], t2["id"])

    def test_empty_board_still_returns_none(self):
        boards.set_wip("default", "worker", 1)
        self.assertIsNone(k.claim("W1"))

    def test_zero_limit_lane_hands_out_nothing(self):
        boards.add_lane("default", "qa")
        boards.set_wip("default", "qa", 0)
        k.add_task("qa1", lane="qa", priority=1)
        w = k.add_task("w1", priority=3)
        self.assertEqual(k.claim("W1")["id"], w["id"])  # other lane still served
        with self.assertRaisesRegex(ValueError, r"lane 'qa' is at WIP limit 0 \(0 tasks claimed/in_progress\)"):
            k.claim("W2", lane="qa")

    def test_other_board_holdings_do_not_count(self):
        boards.set_wip("default", "worker", 1)
        other = k.add_task("elsewhere", board="other")
        k.claim("W1", other["id"])
        mine = k.add_task("mine")
        self.assertEqual(k.claim("W2")["id"], mine["id"])

    def test_limit_counts_only_held_statuses(self):
        boards.set_wip("default", "worker", 1)
        t1 = k.add_task("t1")
        t2 = k.add_task("t2")
        k.claim("W1", t1["id"])
        k.update(t1["id"], "W1", "review")  # review no longer holds a WIP slot
        self.assertEqual(k.claim("W2")["id"], t2["id"])

    def test_blocked_dep_still_blocked_even_at_limit(self):
        boards.set_wip("default", "worker", 5)
        dep = k.add_task("dep", status="blocked", assignee="MAIN")
        k.add_task("blocked", depends_on=[dep["id"]])
        self.assertIsNone(k.claim("W1"))


class TestWipCli(TempDBTestCase):
    def _run(self, *args):
        return subprocess.run(
            [sys.executable, "-m", "agent_kanban", *args],
            capture_output=True,
            text=True,
            env={**os.environ, "KANBAN_DATABASE_URL": self.dbpath},
        )

    def test_set_wip_and_wip_listing(self):
        r = self._run("board", "set-wip", "default", "worker", "2")
        self.assertEqual(r.returncode, 0, r.stderr)
        r = self._run("board", "wip", "default")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("worker=2", r.stdout)

    def test_set_wip_requires_limit_or_clear(self):
        r = self._run("board", "set-wip", "default", "worker")
        self.assertEqual(r.returncode, 2)
        r = self._run("board", "set-wip", "default", "worker", "--clear")
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_wip_empty(self):
        r = self._run("board", "wip", "default")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("no WIP limits", r.stdout)


if __name__ == "__main__":
    unittest.main()
