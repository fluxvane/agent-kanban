"""State machine, roles, and lease rules (B3, B4)."""

import unittest

from agent_kanban import core as k
from tests.helpers import TempDBTestCase, WebServer


class TestTransitions(TempDBTestCase):
    def test_b3_review_roundtrip_gets_fresh_lease(self):
        clock = self.fake_clock()
        t = k.add_task("roundtrip")
        k.claim("W3", t["id"], lease_secs=1)
        k.update(t["id"], "W3", status="in_progress")
        k.update(t["id"], "W3", status="review")
        clock.advance(1.3)  # the lease from before the review has lapsed
        k.update(t["id"], "W3", status="in_progress")
        k.reap()
        after = k.get_task(t["id"])
        self.assertEqual(after["status"], "in_progress")
        self.assertEqual(after["assignee"], "W3")
        self.assertGreater(after["lease_expires_at"], clock())

    def test_b4_update_to_paused_rejected(self):
        t = k.add_task("no pause via update")
        k.claim("W1", t["id"])
        for agent in ("W1", "OWNER"):
            with self.assertRaises(ValueError) as ctx:
                k.update(t["id"], agent, status="paused")
            self.assertEqual(str(ctx.exception), "use pause (with until) to pause a task")

    def test_worker_cannot_change_others_task(self):
        t = k.add_task("w1 task")
        k.claim("W1", t["id"])
        with self.assertRaises(ValueError) as ctx:
            k.update(t["id"], "W2", status="in_progress")
        self.assertEqual(
            str(ctx.exception),
            f"task {t['id']}: W2 is not the assignee (W1); only the assignee, MAIN or OWNER can change it",
        )

    def test_worker_cannot_reassign(self):
        t = k.add_task("reassign")
        k.claim("W1", t["id"])
        with self.assertRaises(ValueError) as ctx:
            k.update(t["id"], "W1", assignee="W2")
        self.assertEqual(str(ctx.exception), f"task {t['id']}: only MAIN or OWNER can reassign a task")

    def test_worker_illegal_transition(self):
        t = k.add_task("illegal")
        k.claim("W1", t["id"])
        k.update(t["id"], "W1", status="in_progress")
        k.update(t["id"], "W1", status="review")
        with self.assertRaises(ValueError) as ctx:
            k.update(t["id"], "W1", status="todo")
        self.assertEqual(str(ctx.exception), f"task {t['id']}: transition review -> todo not allowed for role worker")

    def test_worker_note_on_any_task_allowed(self):
        t = k.add_task("noted")
        k.claim("W1", t["id"])
        lease_before = k.get_task(t["id"])["lease_expires_at"]
        k.update(t["id"], "W2", note="drive-by note")
        after = k.get_task(t["id"])
        kinds = [e["kind"] for e in after["events"]]
        self.assertIn("note", kinds)
        self.assertEqual(after["lease_expires_at"], lease_before)

    def test_worker_same_status_update_allowed(self):
        t = k.add_task("preassigned", assignee="W1", status="in_progress")
        u = k.update(t["id"], "W1", status="in_progress", note="start")
        self.assertEqual(u["status"], "in_progress")

    def test_privileged_any_transition(self):
        t = k.add_task("privileged")
        u = k.update(t["id"], "MAIN", status="done")
        self.assertEqual(u["status"], "done")
        u = k.update(t["id"], "OWNER", status="todo")
        self.assertEqual(u["status"], "todo")

    def test_release_to_todo_clears_assignee_and_lease(self):
        t = k.add_task("release")
        k.claim("W1", t["id"])
        u = k.update(t["id"], "W1", status="todo")
        self.assertEqual(u["status"], "todo")
        self.assertEqual(u["assignee"], "")
        self.assertIsNone(u["lease_expires_at"])

    def test_leaving_leased_clears_lease(self):
        t = k.add_task("to review")
        k.claim("W1", t["id"], lease_secs=600)
        u = k.update(t["id"], "W1", status="in_progress")
        self.assertEqual(u["lease_secs"], 600)
        u = k.update(t["id"], "W1", status="review")
        self.assertIsNone(u["lease_expires_at"])
        self.assertEqual(u["lease_secs"], 600)

    def test_privileged_assignee_gets_no_lease(self):
        t = k.add_task("owner work", lane="owner")
        u = k.update(t["id"], "OWNER", status="in_progress")
        self.assertEqual(u["assignee"], "OWNER")
        self.assertIsNone(u["lease_expires_at"])

    def test_main_preassign_sets_worker_lease(self):
        t = k.add_task("preassign")
        u = k.update(t["id"], "MAIN", assignee="W5", status="in_progress")
        self.assertEqual(u["assignee"], "W5")
        self.assertIsNotNone(u["lease_expires_at"])

    def test_add_task_paused_rejected(self):
        with self.assertRaises(ValueError) as ctx:
            k.add_task("born paused", status="paused")
        self.assertEqual(str(ctx.exception), "use pause (with until) to pause a task")

    def test_add_task_leased_requires_assignee(self):
        for status in ("claimed", "in_progress"):
            with self.assertRaises(ValueError) as ctx:
                k.add_task("no assignee", status=status)
            self.assertEqual(str(ctx.exception), f"status {status} requires an assignee")

    def test_pause_rules(self):
        todo = k.add_task("todo task")
        with self.assertRaises(ValueError) as ctx:
            k.pause(todo["id"], "W1", "+1h")
        self.assertEqual(
            str(ctx.exception),
            f"task {todo['id']}: can only pause a claimed/in_progress task (it is todo)",
        )

        t = k.add_task("pausable")
        k.claim("W1", t["id"])
        with self.assertRaises(ValueError) as ctx:
            k.pause(t["id"], "W1", "2000-01-01T00:00:00")
        self.assertEqual(str(ctx.exception), "until must be in the future")
        with self.assertRaises(ValueError) as ctx:
            k.pause(t["id"], "W1", "+8d")
        self.assertEqual(str(ctx.exception), "until must be within 7 days")
        with self.assertRaises(ValueError) as ctx:
            k.pause(t["id"], "W2", "+1h")
        self.assertEqual(
            str(ctx.exception),
            f"task {t['id']}: W2 is not the assignee (W1); only the assignee, MAIN or OWNER can change it",
        )

        p = k.pause(t["id"], "MAIN", "+1h")
        self.assertEqual(p["status"], "paused")
        self.assertEqual(p["resume_hint"], "W1")
        self.assertIsNone(p["lease_expires_at"])

    def test_leaving_paused_clears_paused_until(self):
        t = k.add_task("paused task")
        k.claim("W1", t["id"])
        k.pause(t["id"], "W1", "+1h")
        u = k.update(t["id"], "OWNER", status="todo")
        self.assertEqual(u["status"], "todo")
        self.assertIsNone(u["paused_until"])

    def test_web_update_to_paused_returns_400(self):
        t = k.add_task("web pause")
        with WebServer() as web:
            status, _, body = web.request("POST", "/api/update", body={"id": t["id"], "status": "paused"})
        self.assertEqual(status, 400)
        self.assertIn("use pause", body["error"])


if __name__ == "__main__":
    unittest.main()
