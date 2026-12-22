"""GitLab MR state sync — gitlab.py parsing/token, core mr_state storage
and the done-blocking rule, mr_sync.run(), and the `mr-sync` CLI command.
"""

import os
import subprocess
import sys
import unittest

from agent_kanban import core as k
from agent_kanban.integrations import gitlab as gl
from agent_kanban.integrations import mr_sync
from tests.helpers import TempDBTestCase


class TestGitlabParsing(TempDBTestCase):
    def test_parse_short_ref_default_host(self):
        self.assertEqual(gl.parse_mr_ref("be-app!123"), ("gitlab.com", "be-app", 123))

    def test_parse_short_ref_with_group_path(self):
        self.assertEqual(
            gl.parse_mr_ref("example-org/backend/web-app!42"),
            ("gitlab.com", "example-org/backend/web-app", 42),
        )

    def test_parse_full_url(self):
        self.assertEqual(
            gl.parse_mr_ref("https://gitlab.com/example-org/backend/web-app/-/merge_requests/42"),
            ("gitlab.com", "example-org/backend/web-app", 42),
        )

    def test_parse_full_url_trailing_slash(self):
        self.assertEqual(
            gl.parse_mr_ref("https://gitlab.com/g/p/-/merge_requests/7/diffs"),
            ("gitlab.com", "g/p", 7),
        )

    def test_parse_rejects_github_pr(self):
        self.assertIsNone(gl.parse_mr_ref("https://github.com/org/repo/pull/9"))
        self.assertIsNone(gl.parse_mr_ref("org/repo#9"))

    def test_parse_rejects_plain_link(self):
        self.assertIsNone(gl.parse_mr_ref("https://docs.example.com/x"))

    def test_default_host_env_override(self):
        os.environ["KANBAN_GITLAB_HOST"] = "gitlab.example.com"
        try:
            self.assertEqual(gl.parse_mr_ref("g/p!1"), ("gitlab.example.com", "g/p", 1))
        finally:
            os.environ.pop("KANBAN_GITLAB_HOST", None)

    def test_token_env_wins(self):
        os.environ["KANBAN_GITLAB_TOKEN"] = "tok-from-env"
        try:
            self.assertEqual(gl.token(), "tok-from-env")
        finally:
            os.environ.pop("KANBAN_GITLAB_TOKEN", None)

    def test_token_empty_env_explicitly_disables_glab_fallback(self):
        # Set (even empty) means "don't fall through to glab" — lets an
        # operator force mr-sync off regardless of the host's own glab login,
        # and keeps this test deterministic on a machine that *is* glab-authed.
        os.environ["KANBAN_GITLAB_TOKEN"] = ""
        try:
            self.assertIsNone(gl.token())
        finally:
            os.environ.pop("KANBAN_GITLAB_TOKEN", None)

    def test_token_falls_back_to_glab_when_unset(self):
        os.environ.pop("KANBAN_GITLAB_TOKEN", None)
        fake_token = "glpat-" + "a" * 20  # built at runtime, never a literal secret-shaped string

        class FakeResult:
            returncode = 0
            stdout = ""
            # glab prints this line to stderr, not stdout (verified against the
            # real `glab auth status --show-token`) — token() must check both.
            stderr = f"  Token found in configuration file (plaintext): {fake_token}\n"

        self.assertEqual(gl.token(runner=lambda *a, **kw: FakeResult()), fake_token)

    def test_token_none_when_glab_not_authenticated(self):
        os.environ.pop("KANBAN_GITLAB_TOKEN", None)

        class FakeResult:
            returncode = 1
            stdout = ""
            stderr = ""

        self.assertIsNone(gl.token(runner=lambda *a, **kw: FakeResult()))

    def test_fetch_mr_state_no_token_returns_none(self):
        self.assertIsNone(gl.fetch_mr_state("gitlab.com", "g/p", 1, None))

    def test_fetch_mr_state_uses_injected_http(self):
        calls = []

        def fake_http(url, tok):
            calls.append((url, tok))
            return {"state": "opened", "head_pipeline": {"status": "running"}}

        out = gl.fetch_mr_state("gitlab.com", "g/p", 1, "tok", http=fake_http)
        self.assertEqual(out, {"state": "opened", "pipeline_status": "running", "pipeline_detail": ""})
        self.assertEqual(calls, [("https://gitlab.com/api/v4/projects/g%2Fp/merge_requests/1", "tok")])

    def test_fetch_mr_state_http_error_returns_none(self):
        def boom(url, tok):
            raise OSError("network down")

        self.assertIsNone(gl.fetch_mr_state("gitlab.com", "g/p", 1, "tok", http=boom))


class TestCoreMrState(TempDBTestCase):
    def test_nested_group_mr_ref_classified_as_mr_and_syncs(self):
        # links.parse() used to reject '/' in a short MR ref, so a nested
        # group path (a normal shape on this GitLab) fell back to kind="ref"
        # and mr-sync/the done-gate silently ignored it.
        t = k.add_task("x")
        ref = "example-org/backend/web-app!42"
        k.update(t["id"], "MAIN", mr=ref)
        link = next(link for link in k.get_task(t["id"])["links"] if link["ref"] == ref)
        self.assertEqual(link["kind"], "mr")
        self.assertTrue(k.sync_mr_state(t["id"], ref, "opened", "running"))

    def test_sync_mr_state_upserts_and_reports_change(self):
        t = k.add_task("x")
        k.update(t["id"], "MAIN", mr="be-app!1")
        self.assertTrue(k.sync_mr_state(t["id"], "be-app!1", "opened", "running"))
        self.assertFalse(k.sync_mr_state(t["id"], "be-app!1", "opened", "running"))  # no change
        self.assertTrue(k.sync_mr_state(t["id"], "be-app!1", "merged", "success"))  # changed

    def test_sync_mr_state_records_event_only_on_change(self):
        t = k.add_task("x")
        k.update(t["id"], "MAIN", mr="be-app!1")
        k.sync_mr_state(t["id"], "be-app!1", "opened", "running")
        k.sync_mr_state(t["id"], "be-app!1", "opened", "running")  # repeat, no new event
        after = k.get_task(t["id"], events_limit=20)
        kinds = [e["kind"] for e in after["events"]]
        self.assertEqual(kinds.count("mr_state"), 1)

    def test_get_task_links_show_synced_mr_state(self):
        t = k.add_task("x")
        k.update(t["id"], "MAIN", mr="be-app!1")
        k.sync_mr_state(t["id"], "be-app!1", "merged", "success")
        after = k.get_task(t["id"])
        link = next(link for link in after["links"] if link["ref"] == "be-app!1")
        self.assertEqual(link["state"], "merged")
        self.assertEqual(link["pipeline_status"], "success")

    def test_list_tasks_links_show_synced_mr_state(self):
        t = k.add_task("x")
        k.update(t["id"], "MAIN", mr="be-app!1")
        k.sync_mr_state(t["id"], "be-app!1", "opened", "failed")
        row = next(r for r in k.list_tasks() if r["id"] == t["id"])
        link = next(link for link in row["links"] if link["ref"] == "be-app!1")
        self.assertEqual(link["state"], "opened")

    def test_mr_link_without_sync_has_empty_state(self):
        t = k.add_task("x")
        k.update(t["id"], "MAIN", mr="be-app!1")
        link = next(link for link in k.get_task(t["id"])["links"] if link["ref"] == "be-app!1")
        self.assertEqual(link["state"], "")
        self.assertEqual(link["pipeline_status"], "")


class TestDoneBlockedByMr(TempDBTestCase):
    def _task_with_mr(self, state, pipeline_status):
        t = k.add_task("x")
        k.claim("W1", t["id"])
        k.update(t["id"], "W1", mr="be-app!1")
        k.sync_mr_state(t["id"], "be-app!1", state, pipeline_status)
        return t

    def test_open_mr_blocks_done(self):
        t = self._task_with_mr("opened", "success")
        with self.assertRaises(ValueError) as ctx:
            k.update(t["id"], "W1", status="done")
        self.assertIn("done blocked by MR(s) be-app!1 (opened)", str(ctx.exception))
        self.assertEqual(k.get_task(t["id"])["status"], "claimed")

    def test_failed_pipeline_blocks_done_even_if_merged(self):
        t = self._task_with_mr("opened", "failed")
        with self.assertRaises(ValueError):
            k.update(t["id"], "W1", status="done")

    def test_merged_success_does_not_block_done(self):
        t = self._task_with_mr("merged", "success")
        u = k.update(t["id"], "W1", status="done", report="shipped")
        self.assertEqual(u["status"], "done")

    def test_no_sync_ever_run_does_not_block(self):
        t = k.add_task("x")
        k.claim("W1", t["id"])
        k.update(t["id"], "W1", mr="be-app!1")  # never synced
        u = k.update(t["id"], "W1", status="done", report="shipped")
        self.assertEqual(u["status"], "done")

    def test_force_without_note_rejected(self):
        t = self._task_with_mr("opened", "success")
        with self.assertRaises(ValueError) as ctx:
            k.update(t["id"], "W1", status="done", force=True)
        self.assertIn("reason", str(ctx.exception))

    def test_force_with_note_succeeds_and_records_event(self):
        t = self._task_with_mr("opened", "success")
        u = k.update(t["id"], "W1", status="done", force=True, note="owner said ship it, MR follows")
        self.assertEqual(u["status"], "done")
        after = k.get_task(t["id"], events_limit=20)
        kinds = [e["kind"] for e in after["events"]]
        self.assertIn("done_forced", kinds)
        ev = next(e for e in after["events"] if e["kind"] == "done_forced")
        self.assertIn("be-app!1", ev["message"])

    def test_privileged_agent_still_blocked_by_open_mr(self):
        # The MR gate is separate from the role/transition checks: MAIN is
        # exempt from transition rules, not from the MR gate.
        t = self._task_with_mr("opened", "success")
        with self.assertRaises(ValueError):
            k.update(t["id"], "MAIN", status="done")


class TestMrSyncRun(TempDBTestCase):
    def test_no_token_skips_with_reason(self):
        os.environ.pop("KANBAN_GITLAB_TOKEN", None)
        out = mr_sync.run(tok="")
        self.assertFalse(out["ok"])
        self.assertIn("token", out["reason"])

    def test_syncs_all_mr_links_and_counts(self):
        t1 = k.add_task("a")
        k.update(t1["id"], "MAIN", mr="be-app!1")
        t2 = k.add_task("b")
        # gh-repo#3 is a GitHub PR ref (kind="pr"), not a GitLab MR — mr_sync
        # only ever looks at kind="mr" links, so it's not even attempted.
        k.update(t2["id"], "MAIN", mr="be-app!2,gh-repo#3")

        def fake_fetch(host, path, iid, tok):
            return {"state": "opened", "pipeline_status": "running"}

        out = mr_sync.run(tok="tok", fetch=fake_fetch)
        self.assertTrue(out["ok"])
        self.assertEqual(out["checked"], 2)  # be-app!1, be-app!2
        self.assertEqual(out["changed"], 2)  # both newly synced
        self.assertEqual(out["skipped"], 0)

        out2 = mr_sync.run(tok="tok", fetch=fake_fetch)
        self.assertEqual(out2["changed"], 0)  # unchanged this time

    def test_fetch_returning_none_is_skipped_not_crashing(self):
        t = k.add_task("a")
        k.update(t["id"], "MAIN", mr="be-app!1")
        out = mr_sync.run(tok="tok", fetch=lambda *a: None)
        self.assertTrue(out["ok"])
        self.assertEqual(out["skipped"], 1)
        self.assertEqual(out["changed"], 0)

    def test_recently_closed_task_mr_is_synced(self):
        # A ticket can close before its MR finishes; its state must still be refreshed.
        t = k.add_task("a")
        k.update(t["id"], "MAIN", mr="be-app!1")
        k.sync_mr_state(t["id"], "be-app!1", "opened", "running")
        k.update(t["id"], "MAIN", status="cancelled")
        seen = []

        def fake_fetch(host, path, iid, tok):
            seen.append(iid)
            return {"state": "merged", "pipeline_status": "success"}

        out = mr_sync.run(tok="tok", fetch=fake_fetch)
        self.assertEqual((out["checked"], out["changed"]), (1, 1))
        self.assertEqual(seen, [1])

    def test_terminal_mr_on_a_closed_task_is_not_resynced(self):
        t = k.add_task("a")
        k.update(t["id"], "MAIN", mr="be-app!1")
        k.sync_mr_state(t["id"], "be-app!1", "merged", "success")
        k.update(t["id"], "MAIN", status="done")
        calls = []

        def fake_fetch(*a):
            calls.append(a)
            return {"state": "merged", "pipeline_status": "success"}

        out = mr_sync.run(tok="tok", fetch=fake_fetch)
        self.assertEqual(out["checked"], 0)
        self.assertEqual(calls, [])

    def test_closed_days_bounds_the_closed_scan(self):
        t = k.add_task("a")
        k.update(t["id"], "MAIN", mr="be-app!1")
        k.sync_mr_state(t["id"], "be-app!1", "opened", "running")
        k.update(t["id"], "MAIN", status="cancelled")
        out = mr_sync.run(tok="tok", fetch=lambda *a: {"state": "opened", "pipeline_status": "running"}, closed_days=0)
        self.assertEqual(out["checked"], 0)

    def test_terminal_mr_on_an_open_task_is_not_resynced(self):
        t = k.add_task("a")
        k.update(t["id"], "MAIN", mr="be-app!1")
        k.sync_mr_state(t["id"], "be-app!1", "merged", "success")
        calls = []

        def fake_fetch(*a):
            calls.append(a)
            return {"state": "merged", "pipeline_status": "success"}

        out = mr_sync.run(tok="tok", fetch=fake_fetch)
        self.assertEqual(out["checked"], 0)
        self.assertEqual(calls, [])

    def test_merged_mr_with_a_running_pipeline_is_resynced(self):
        t = k.add_task("a")
        k.update(t["id"], "MAIN", mr="be-app!1")
        k.sync_mr_state(t["id"], "be-app!1", "merged", "running")
        out = mr_sync.run(tok="tok", fetch=lambda *a: {"state": "merged", "pipeline_status": "success"})
        self.assertEqual(out["checked"], 1)


class TestMrSyncCli(TempDBTestCase):
    def _run(self, *args, env=None):
        return subprocess.run(
            [sys.executable, "-m", "agent_kanban", *args],
            capture_output=True,
            text=True,
            env={**os.environ, "KANBAN_GITLAB_TOKEN": "", **(env or {})},
        )

    def test_mr_sync_without_token_reports_skip(self):
        r = self._run("mr-sync")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("skipped:", r.stdout)

    def test_done_blocked_via_cli(self):
        self._run("add", "x")
        self._run("claim", "W1", "--id", "1")
        self._run("update", "1", "W1", "--mr", "be-app!1")
        k.sync_mr_state(1, "be-app!1", "opened", "success")
        r = self._run("done", "1", "W1")
        self.assertEqual(r.returncode, 2)
        self.assertIn("force", r.stderr)

    def test_done_force_without_note_rejected_via_cli(self):
        self._run("add", "x")
        self._run("claim", "W1", "--id", "1")
        self._run("update", "1", "W1", "--mr", "be-app!1")
        k.sync_mr_state(1, "be-app!1", "opened", "success")
        r = self._run("done", "1", "W1", "--force")
        self.assertEqual(r.returncode, 2)
        self.assertIn("reason", r.stderr)

    def test_done_force_with_note_succeeds_via_cli(self):
        self._run("add", "x")
        self._run("claim", "W1", "--id", "1")
        self._run("update", "1", "W1", "--mr", "be-app!1")
        k.sync_mr_state(1, "be-app!1", "opened", "success")
        r = self._run("done", "1", "W1", "--force", "--note", "owner override")
        self.assertEqual(r.returncode, 0, r.stderr)


if __name__ == "__main__":
    unittest.main()
