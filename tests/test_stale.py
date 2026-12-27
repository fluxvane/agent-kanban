"""lease expiry keeps the assignee; waiting_ci status for CI/deploy polling.

- A claimed/in_progress/waiting_ci task whose lease lapses is marked `stale`
  (status and assignee untouched) instead of being demoted to todo.
- Only the current assignee (any note/update) or an explicit
  claim(force=True) / --force steal can move it forward again.
- waiting_ci gets a much longer default lease (KANBAN_WAITING_LEASE_SECS,
  default 2h) than the normal claimed/in_progress lease.
"""

import os
import subprocess
import sys
import time
import unittest

from agent_kanban import core as k
from tests.helpers import TempDBTestCase


class TestStaleKeepsAssignee(TempDBTestCase):
    def test_stale_flag_false_before_expiry(self):
        t = k.add_task("x")
        k.claim("W1", t["id"], lease_secs=60)
        self.assertFalse(k.get_task(t["id"])["stale"])

    def test_stale_flag_true_after_expiry(self):
        clock = self.fake_clock()
        t = k.add_task("x")
        k.claim("W1", t["id"], lease_secs=1)
        clock.advance(1.3)
        after = k.get_task(t["id"])
        self.assertTrue(after["stale"])
        self.assertEqual(after["status"], "claimed")
        self.assertEqual(after["assignee"], "W1")

    def test_lease_expiry_note_skips_card_bookkeeping(self):
        clock = self.fake_clock()
        t = k.add_task("x", board="b1")
        k.claim("W1", t["id"], lease_secs=1)
        k.update(t["id"], "W1", note="half way")
        k.write_release("v1", "OWNER", board="b1", create=True, tasks=[t["id"]])
        clock.advance(10_000)
        k.reap()
        expired = [e for e in k.get_task(t["id"])["events"] if e["kind"] == "lease_expired"]
        self.assertEqual([e["message"] for e in expired], ["agent=W1; last_note=half way"])

    def test_list_tasks_reports_stale(self):
        clock = self.fake_clock()
        t = k.add_task("x")
        k.claim("W1", t["id"], lease_secs=1)
        clock.advance(1.3)
        row = next(r for r in k.list_tasks(include_closed=True) if r["id"] == t["id"])
        self.assertTrue(row["stale"])

    def test_reap_does_not_spam_duplicate_lease_expired_events(self):
        clock = self.fake_clock()
        t = k.add_task("x")
        k.claim("W1", t["id"], lease_secs=1)
        clock.advance(1.3)
        k.reap()
        k.reap()
        k.reap()
        kinds = [e["kind"] for e in k.get_task(t["id"], events_limit=100)["events"]]
        self.assertEqual(kinds.count("lease_expired"), 1)

    def test_same_assignee_reclaims_stale_task_without_force(self):
        clock = self.fake_clock()
        t = k.add_task("x")
        k.claim("W1", t["id"], lease_secs=1)
        clock.advance(1.3)
        again = k.claim("W1", t["id"])
        self.assertEqual(again["status"], "claimed")
        self.assertEqual(again["assignee"], "W1")
        self.assertFalse(again["stale"])

    def test_any_update_by_assignee_unstales_and_heartbeats(self):
        clock = self.fake_clock()
        t = k.add_task("x")
        k.claim("W1", t["id"], lease_secs=1)
        k.update(t["id"], "W1", status="in_progress")
        clock.advance(1.3)
        self.assertTrue(k.get_task(t["id"])["stale"])
        k.update(t["id"], "W1", note="still working")
        after = k.get_task(t["id"])
        self.assertFalse(after["stale"])
        self.assertEqual(after["assignee"], "W1")
        self.assertGreater(after["lease_expires_at"], clock())

    def test_other_agent_claim_without_force_rejected(self):
        clock = self.fake_clock()
        t = k.add_task("x")
        k.claim("W1", t["id"], lease_secs=1)
        clock.advance(1.3)
        with self.assertRaises(ValueError) as ctx:
            k.claim("W2", t["id"])
        self.assertIn("force", str(ctx.exception))
        after = k.get_task(t["id"])
        self.assertEqual(after["assignee"], "W1")
        self.assertEqual(after["status"], "claimed")

    def test_other_agent_claim_active_lease_rejected_even_with_force(self):
        t = k.add_task("x")
        k.claim("W1", t["id"], lease_secs=60)
        with self.assertRaises(ValueError):
            k.claim("W2", t["id"], force=True)
        self.assertEqual(k.get_task(t["id"])["assignee"], "W1")

    def test_force_steal_succeeds_and_records_event(self):
        clock = self.fake_clock()
        t = k.add_task("x")
        k.claim("W1", t["id"], lease_secs=1)
        clock.advance(1.3)
        stolen = k.claim("W2", t["id"], force=True, note="W1 gone")
        self.assertEqual(stolen["assignee"], "W2")
        self.assertEqual(stolen["status"], "claimed")
        self.assertFalse(stolen["stale"])
        after = k.get_task(t["id"], events_limit=100)
        kinds = [e["kind"] for e in after["events"]]
        self.assertIn("stolen", kinds)
        stolen_ev = next(e for e in after["events"] if e["kind"] == "stolen")
        self.assertIn("from=W1", stolen_ev["message"])
        self.assertIn("note=W1 gone", stolen_ev["message"])

    def test_needs_me_reaped_shows_still_held_stale_tasks(self):
        clock = self.fake_clock()
        t = k.add_task("x")
        k.claim("W1", t["id"], lease_secs=1)
        clock.advance(1.3)
        k.reap()
        needs = k.needs_me()
        ids = [r["id"] for r in needs["reaped"]]
        self.assertIn(t["id"], ids)
        row = next(r for r in needs["reaped"] if r["id"] == t["id"])
        self.assertEqual(row["assignee"], "W1")
        self.assertEqual(row["status"], "claimed")


class TestWaitingCi(TempDBTestCase):
    def test_enter_waiting_ci_gets_long_lease(self):
        t = k.add_task("x")
        k.claim("W1", t["id"], lease_secs=5)
        u = k.update(t["id"], "W1", status="waiting_ci", note="polling pipeline")
        self.assertEqual(u["status"], "waiting_ci")
        self.assertGreater(u["lease_expires_at"], time.time() + 3600)

    def test_waiting_lease_secs_setting_respects_env_override(self):
        from agent_kanban import config

        os.environ["KANBAN_WAITING_LEASE_SECS"] = "50"
        try:
            self.assertEqual(
                config.setting("defaults", "waiting_lease_secs", 2 * 3600, env="KANBAN_WAITING_LEASE_SECS"), 50
            )
        finally:
            os.environ.pop("KANBAN_WAITING_LEASE_SECS", None)

    def test_waiting_ci_heartbeat_renews_long_lease_not_short_default(self):
        t = k.add_task("x")
        k.claim("W1", t["id"], lease_secs=5)
        k.update(t["id"], "W1", status="waiting_ci")
        k.update(t["id"], "W1", note="still polling")
        after = k.get_task(t["id"])
        self.assertGreater(after["lease_expires_at"], time.time() + 3600)

    def test_waiting_ci_worker_transitions(self):
        t = k.add_task("x")
        k.claim("W1", t["id"])
        k.update(t["id"], "W1", status="in_progress")
        k.update(t["id"], "W1", status="waiting_ci")
        k.update(t["id"], "W1", status="done")
        self.assertEqual(k.get_task(t["id"])["status"], "done")

    def test_waiting_ci_included_in_open_listing(self):
        t = k.add_task("x")
        k.claim("W1", t["id"])
        k.update(t["id"], "W1", status="waiting_ci")
        self.assertIn(t["id"], [r["id"] for r in k.list_tasks()])


class TestForceCli(TempDBTestCase):
    def _run(self, *args):
        return subprocess.run(
            [sys.executable, "-m", "agent_kanban", *args],
            capture_output=True,
            text=True,
            env={**os.environ, "KANBAN_DATABASE_URL": self.dbpath},
        )

    def _expire_lease(self, task_id):
        # The CLI runs in a subprocess, so the clock can't be faked: backdate the
        # lease instead of sleeping past a 1s one.
        with k._session(write=True) as c:
            c.execute("UPDATE tasks SET lease_expires_at=%s WHERE id=%s", (time.time() - 60, task_id))

    def test_claim_without_force_fails_on_stale_task(self):
        self._run("add", "x")
        self._run("claim", "W1", "--id", "1", "--lease", "1")
        self._expire_lease(1)
        r = self._run("claim", "W2", "--id", "1")
        self.assertEqual(r.returncode, 2)
        self.assertIn("force", r.stderr)

    def test_claim_with_force_flag_steals(self):
        self._run("add", "x")
        self._run("claim", "W1", "--id", "1", "--lease", "1")
        self._expire_lease(1)
        r = self._run("claim", "W2", "--id", "1", "--force")
        self.assertNotEqual(r.returncode, 0)  # a steal needs its audit note
        r = self._run("claim", "W2", "--id", "1", "--force", "--note", "W1 gone")
        self.assertEqual(r.returncode, 0, r.stderr)
        r = self._run("show", "1", "--compact")
        self.assertIn('"assignee": "W2"', r.stdout)


class TestStaleReviewFixes(TempDBTestCase):
    """Regression tests for self-review findings on this item."""

    def test_heartbeat_extends_waiting_ci_lease(self):
        # _extend_lease() (used by kanban_heartbeat/`hb`) must not silently
        # no-op on waiting_ci — that would defeat the point of its long lease.
        clock = self.fake_clock()
        t = k.add_task("x")
        k.claim("W1", t["id"], lease_secs=5)
        k.update(t["id"], "W1", status="waiting_ci")
        before = k.get_task(t["id"])["lease_expires_at"]
        clock.advance(1)
        k.heartbeat("W1", t["id"], note="still polling")
        after = k.get_task(t["id"])
        self.assertGreater(after["lease_expires_at"], before)
        self.assertGreater(after["lease_expires_at"], clock() + 3600)

    def test_needs_me_reaped_drops_task_that_self_healed_via_note(self):
        clock = self.fake_clock()
        t = k.add_task("x")
        k.claim("W1", t["id"], lease_secs=1)
        clock.advance(1.3)
        k.reap()
        self.assertIn(t["id"], [r["id"] for r in k.needs_me()["reaped"]])
        k.update(t["id"], "W1", note="back online")  # un-stales, but reaped_at stays set
        self.assertFalse(k.get_task(t["id"])["stale"])
        self.assertNotIn(t["id"], [r["id"] for r in k.needs_me()["reaped"]])

    def test_leaving_waiting_ci_resets_lease_secs_to_normal_default(self):
        t = k.add_task("x")
        k.claim("W1", t["id"], lease_secs=5)
        k.update(t["id"], "W1", status="waiting_ci")
        u = k.update(t["id"], "W1", status="in_progress")
        self.assertLess(u["lease_expires_at"], time.time() + 3600)
        # a later heartbeat must not fall back to the leftover long lease
        k.heartbeat("W1", t["id"])
        after = k.get_task(t["id"])
        self.assertLess(after["lease_expires_at"], time.time() + 3600)

    def test_leaving_waiting_ci_to_non_leased_status_resets_lease_secs(self):
        t = k.add_task("x")
        k.claim("W1", t["id"], lease_secs=5)
        k.update(t["id"], "W1", status="waiting_ci")
        k.update(t["id"], "W1", status="blocked", blocker_kind="decision")
        # re-entering LEASED later must reuse the normal default, not 2h
        u = k.update(t["id"], "W1", status="in_progress")
        self.assertLess(u["lease_expires_at"], time.time() + 3600)


if __name__ == "__main__":
    unittest.main()
