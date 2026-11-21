"""the jira-sync leader job pushes queued rows to Jira (one transition + at most one comment), backs
off on 5xx/network/429, ends in `failed` / `waiting_user` with an event, and `jira_retry` re-queues."""

import time

from agent_kanban import core as k
from agent_kanban.auth import authz
from agent_kanban.integrations import jira_sync
from agent_kanban.server import app as server
from agent_kanban.server import rpc
from tests.helpers import WebServer
from tests.jira_fakes import OTHER_CLOUD, FakeJiraError, JiraFixture, fake_token

PR = "https://github.com/acme/widgets/pull/42"
MAP = {"done": {"id": "31", "name": "Done"}, "cancelled": {"id": "41", "name": "Won't Do"}}


class SyncCase(JiraFixture):
    def setUp(self):
        super().setUp()
        self.map_board("alpha", MAP)

    def anchor(self, key="PROJ-1", last_pushed=None):
        tid = self.fresh_task(board="alpha")
        self.sql(
            "INSERT INTO jira_sync(task_id, issue_key, last_pushed, updated_at) VALUES(%s,%s,%s,%s)",
            (tid, key, last_pushed, time.time()),
        )
        return tid

    def move(self, tid, status, who="admin", **kw):
        with authz.use(self.principals[who]):
            k.update(tid, "OWNER", status=status, **kw)

    def push(self, now=None):
        with self.as_system():
            return jira_sync.push_pending(now=time.time() + 1 if now is None else now)

    def row(self, tid):
        return self.sql("SELECT * FROM jira_sync WHERE task_id=%s", (tid,))[0]

    def events(self, tid, prefix="jira:"):
        rows = self.sql("SELECT kind, message, user_id FROM events WHERE task_id=%s ORDER BY id", (tid,))
        return [r for r in rows if r["kind"].startswith(prefix)]


class TestPush(SyncCase):
    def test_queued_done_gets_one_transition_and_one_comment(self):
        tid = self.anchor()
        self.move(tid, "done", report="shipped it", mr=PR)
        self.assertEqual(self.row(tid)["state"], "queued")
        out = self.push()
        self.assertEqual((out["pushed"], out["failed"], out["retry"], out["waiting"]), (1, 0, 0, 0), out)
        self.assertEqual(self.jira.names(), ["issue", "transitions", "transition", "comment"])
        transition = [c for c in self.jira.calls if c[0] == "transition"]
        self.assertEqual(len(transition), 1)
        self.assertEqual(transition[0][3:], ("PROJ-1", "7"))
        comment = [c for c in self.jira.calls if c[0] == "comment"]
        self.assertEqual(len(comment), 1)
        _, _, _, key, text, links = comment[0]
        self.assertEqual(key, "PROJ-1")
        self.assertIn("shipped it", text)
        self.assertEqual(links, [PR])
        row = self.row(tid)
        self.assertEqual(
            (row["state"], row["last_pushed"], row["pending"], row["pending_user_id"], row["attempts"]),
            ("idle", "done", None, None, 0),
        )
        self.assertEqual([e["kind"] for e in self.events(tid)], ["jira:pushed"])
        self.assertEqual(self.push()["pushed"], 0, "nothing left to push")

    def test_only_the_closers_token_is_used(self):
        tid = self.anchor()
        self.move(tid, "in_progress", who="editor")
        self.move(tid, "done", who="admin")
        self.push()
        admin = self.users["admin"]["id"]
        self.assertEqual({c[1] for c in self.jira.calls}, {fake_token(admin)})
        self.assertEqual(self.token_calls, [admin])

    def test_comment_off_and_cancelled_push_no_comment(self):
        self.map_board("alpha", MAP, comment_on_done=False)
        tid = self.anchor()
        self.move(tid, "done")
        self.push()
        self.assertNotIn("comment", self.jira.names())
        tid2 = self.anchor("PROJ-2")
        self.jira.issues["PROJ-2"] = dict(
            self.jira.issues["PROJ-1"], key="PROJ-2", status={"id": "10", "name": "To Do"}
        )
        self.move(tid2, "cancelled")
        self.push()
        self.assertEqual([c[4] for c in self.jira.calls if c[0] == "transition"], ["7", "9"])
        self.assertNotIn("comment", self.jira.names())

    def test_issue_already_in_the_target_status_is_a_success_without_transition(self):
        self.jira.issues["PROJ-1"]["status"] = {"id": "31", "name": "Done"}
        tid = self.anchor()
        self.move(tid, "done")
        self.assertEqual(self.push()["pushed"], 1)
        self.assertNotIn("transition", self.jira.names())
        self.assertNotIn("transitions", self.jira.names())
        self.assertEqual(self.jira.names().count("comment"), 1)
        self.assertEqual(self.row(tid)["state"], "idle")

    def test_reopen_is_a_comment_only(self):
        tid = self.anchor(last_pushed="done")
        self.move(tid, "done")
        self.move(tid, "in_progress")
        self.assertEqual(self.row(tid)["pending"], "reopened")
        self.push()
        self.assertEqual(self.jira.names(), ["comment"])
        self.assertIn("in_progress", self.jira.calls[0][4])
        self.assertEqual(self.row(tid)["last_pushed"], "reopened")

    def test_no_matching_transition_fails_with_an_event(self):
        self.jira.transition_list = [t for t in self.jira.transition_list if t["to"]["id"] != "31"]
        tid = self.anchor()
        self.move(tid, "done")
        self.assertEqual(self.push()["failed"], 1)
        row = self.row(tid)
        self.assertEqual((row["state"], row["last_error_code"]), ("failed", "no_transition"))
        self.assertEqual(row["pending"], "done", "kept for a retry")
        ev = self.events(tid)
        self.assertEqual([e["kind"] for e in ev], ["jira:failed"])
        self.assertIn("no_transition", ev[0]["message"])
        self.assertNotIn("comment", self.jira.names())

    def test_a_4xx_fails_at_once(self):
        self.jira.fail["transition"] = FakeJiraError("http_400")
        tid = self.anchor()
        self.move(tid, "done")
        self.push()
        row = self.row(tid)
        self.assertEqual((row["state"], row["last_error_code"], row["attempts"]), ("failed", "http_400", 1))
        self.assertIn("http_400", self.events(tid)[-1]["message"])

    def test_429_backs_off_at_least_retry_after(self):
        self.jira.fail["issue"] = FakeJiraError("rate_limited", retry_after=120)
        tid = self.anchor()
        self.move(tid, "done")
        now = time.time() + 1
        self.assertEqual(self.push(now)["retry"], 1)
        row = self.row(tid)
        self.assertEqual((row["state"], row["attempts"], row["last_error_code"]), ("queued", 1, "rate_limited"))
        self.assertGreaterEqual(row["next_at"], now + 120)
        self.assertEqual(self.events(tid), [], "a retry is not an event")
        calls = len(self.jira.calls)
        self.assertEqual(self.push(now + 60)["retry"], 0, "not due yet")
        self.assertEqual(len(self.jira.calls), calls)

    def test_5xx_backs_off_exponentially_then_fails_after_max_attempts(self):
        self.jira.fail["issue"] = FakeJiraError("http_503")
        tid = self.anchor()
        self.move(tid, "done")
        now = time.time() + 1
        delays = []
        for _ in range(jira_sync.MAX_ATTEMPTS - 1):
            self.push(now)
            row = self.row(tid)
            self.assertEqual(row["state"], "queued")
            delays.append(round(row["next_at"] - now))
            now = row["next_at"]
        self.assertEqual(delays, [30, 60, 120, 240, 480, 960, 1920])
        self.push(now)
        row = self.row(tid)
        self.assertEqual((row["state"], row["attempts"], row["last_error_code"]), ("failed", 8, "http_503"))
        self.assertEqual([e["kind"] for e in self.events(tid)], ["jira:failed"])

    def test_backoff_is_capped(self):
        self.assertEqual(jira_sync.backoff_secs(0), 30)
        self.assertEqual(jira_sync.backoff_secs(20), 3600)
        self.assertEqual(jira_sync.backoff_secs(0, retry_after=99999), 3600)

    def test_no_account_waits_for_the_user_and_retry_requeues(self):
        admin = self.users["admin"]["id"]
        self.connected.discard(admin)
        tid = self.anchor()
        self.move(tid, "done")
        self.assertEqual(self.push()["waiting"], 1)
        row = self.row(tid)
        self.assertEqual(
            (row["state"], row["last_error_code"], row["pending_user_id"]), ("waiting_user", "not_connected", admin)
        )
        self.assertEqual(self.jira.calls, [])
        self.assertEqual([e["kind"] for e in self.events(tid)], ["jira:waiting_user"])
        self.assertIn(tid, [t["id"] for t in self.run_as("viewer", lambda: k.needs_me("alpha"))[1]["jira_pending"]])
        # the user reconnects (reconnecting re-queues on its own; an editor can also retry by hand)
        self.connected.add(admin)
        outcome, out = self.run_as("editor", lambda: k.jira_retry(tid))
        self.assertEqual((outcome, out["state"]), ("ok", "queued"), out)
        row = self.row(tid)
        self.assertEqual((row["state"], row["attempts"], row["pending_user_id"]), ("queued", 0, admin))
        self.assertEqual(self.push()["pushed"], 1)
        self.assertEqual({c[1] for c in self.jira.calls}, {fake_token(admin)}, "still the closer's token")

    def test_account_on_another_site_waits(self):
        self.clouds[self.users["admin"]["id"]] = OTHER_CLOUD
        tid = self.anchor()
        self.move(tid, "done")
        self.push()
        row = self.row(tid)
        self.assertEqual((row["state"], row["last_error_code"]), ("waiting_user", "site_mismatch"))
        self.assertEqual(self.jira.calls, [])

    def test_system_close_without_any_human_waits(self):
        tid = self.anchor()
        with self.as_system():
            k.update(tid, "OWNER", status="done")
        self.push()
        self.assertEqual(self.row(tid)["state"], "waiting_user")
        self.assertEqual(self.token_calls, [], "no token is ever looked up without a user")

    def test_board_disconnected_after_queueing_fails(self):
        tid = self.anchor()
        self.move(tid, "done")
        self.sql("DELETE FROM board_jira WHERE board='alpha'")
        self.push()
        row = self.row(tid)
        self.assertEqual((row["state"], row["last_error_code"]), ("failed", "not_mapped"))

    def test_secrets_in_the_report_are_redacted_and_the_comment_is_capped(self):
        secret = "gh" + "p_" + "b" * 36
        tid = self.anchor()
        self.move(tid, "done")
        self.sql("UPDATE tasks SET report=%s WHERE id=%s", (f"key {secret} " + "y" * 5000, tid))
        self.push()
        text = next(c for c in self.jira.calls if c[0] == "comment")[4]
        self.assertNotIn(secret, text)
        self.assertLessEqual(len(text.encode("utf-8")), jira_sync.COMMENT_MAX_BYTES)

    def test_a_crashing_row_backs_off_and_the_pass_goes_on(self):
        first, second = self.anchor("PROJ-1"), self.anchor("PROJ-2")
        self.jira.issues["PROJ-2"] = dict(self.jira.issues["PROJ-1"], key="PROJ-2", status={"id": "10", "name": "x"})
        self.move(first, "done")
        self.move(second, "done")
        real = self.jira.issue

        def flaky(at, cloud_id, key, **kw):
            if key == "PROJ-1":
                raise RuntimeError("bug")
            return real(at, cloud_id, key, **kw)

        self.jira.issue = flaky
        out = self.push()
        self.assertEqual((out["retry"], out["pushed"]), (1, 1), out)
        self.assertEqual(self.row(first)["last_error_code"], "internal")

    def test_at_most_one_batch_per_pass(self):
        ids = [self.anchor(f"PROJ-{n}") for n in range(1, jira_sync.BATCH + 4)]
        for n, tid in enumerate(ids, 1):
            key = f"PROJ-{n}"
            self.jira.issues[key] = dict(self.jira.issues["PROJ-1"], key=key, status={"id": "31", "name": "Done"})
            self.move(tid, "done")
        self.assertEqual(self.push()["pushed"], jira_sync.BATCH)
        self.assertEqual(self.push()["pushed"], 3)

    def test_push_is_system_only_and_off_without_jira(self):
        with authz.use(self.principals["admin"]):
            with self.assertRaises(authz.PermissionDenied):
                jira_sync.push_pending()
        self.jira_on = False
        self.assertFalse(self.push()["ok"])

    def test_the_leader_runs_the_job_only_when_jira_is_on(self):
        jobs = {j.name: j for j in server._jobs()}
        self.assertIn("jira-sync", jobs)
        self.assertEqual(jobs["jira-sync"].interval(), 30)
        self.assertTrue(jobs["jira-sync"].enabled())
        self.jira_on = False
        self.assertFalse(jobs["jira-sync"].enabled())


class TestRetry(SyncCase):
    def test_retry_rules(self):
        tid = self.anchor()
        outcome, msg = self.run_as("editor", lambda: k.jira_retry(tid))
        self.assertEqual(outcome, "error")
        self.assertIn("nothing to push", msg)
        plain = self.fresh_task(board="alpha")
        self.assertIn("not linked", self.run_as("editor", lambda: k.jira_retry(plain))[1])
        self.assertEqual(self.run_as("editor", lambda: k.jira_retry(999999))[0], "hidden")
        self.assertEqual(self.run_as("disabled", lambda: k.jira_retry(tid))[0], "hidden")
        self.assertEqual(self.run_as("anonymous", lambda: k.jira_retry(tid))[0], "auth")
        self.assertIn("jira_retry", rpc.WHITELIST)

    def test_route(self):
        self.jira.fail["transition"] = FakeJiraError("http_400")
        tid = self.anchor()
        self.move(tid, "done")
        self.push()
        self.assertEqual(self.row(tid)["state"], "failed")
        web = WebServer()
        web.__enter__()
        self.addCleanup(web.__exit__, None, None, None)
        headers = {"Cookie": self.cookies["editor"]}
        status, _, out = web.request("POST", f"/api/tasks/{tid}/jira/push", body={}, headers=headers)
        self.assertEqual((status, out["state"]), (200, "queued"), out)
        self.assertEqual(web.request("POST", "/api/tasks/999999/jira/push", body={}, headers=headers)[0], 404)
        self.assertEqual(web.request("GET", f"/api/tasks/{tid}/jira/push", headers=headers)[0], 404)
        self.jira_on = False
        self.assertEqual(web.request("POST", f"/api/tasks/{tid}/jira/push", body={}, headers=headers)[0], 404)
        row = self.row(tid)
        self.assertEqual((row["state"], row["attempts"], row["last_error_code"]), ("queued", 0, ""))
        self.assertIn("jira:retry", [e["kind"] for e in self.events(tid)])
