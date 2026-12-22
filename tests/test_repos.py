"""Repositories linked to boards: short refs resolve, webhooks remember MR states, closed tasks stay current."""

import json
import os
import subprocess
import sys
import unittest
from unittest import mock

from agent_kanban import core as k
from agent_kanban.auth import authz
from agent_kanban.core import boards, repos
from agent_kanban.integrations import gitlab, mr_sync, webhooks
from agent_kanban.storage import gc
from tests.helpers import TempDBTestCase

HOST = "gitlab.example.com"
PATH = "acme/team/be-app"
URL = f"https://{HOST}/{PATH}/-/merge_requests/7"
SECRET = "gl" + "-hook-" + "t0ken"


def mr_event(state, at="2026-01-01T10:00:00Z", action="update", url=URL):
    return {
        "object_kind": "merge_request",
        "object_attributes": {"action": action, "state": state, "url": url, "updated_at": at},
    }


def pipeline_event(status, pid, mr_state="opened"):
    return {
        "object_kind": "pipeline",
        "object_attributes": {"id": pid, "status": status},
        "merge_request": {"url": URL, "state": mr_state},
    }


class RepoCase(TempDBTestCase):
    def setUp(self):
        super().setUp()
        self.enterContext(
            mock.patch.dict(os.environ, {"KANBAN_WEBHOOK_GITLAB_SECRET": SECRET, "KANBAN_GITLAB_HOST": HOST})
        )

    def task(self, mr=None, **kw):
        tid = k.add_task("t", board="acme", **kw)["id"]
        if mr:
            k.update(tid, "MAIN", mr=mr)
        return tid

    def link(self, tid, i=0):
        return k.get_task(tid)["links"][i]

    def state(self, tid):
        lk = self.link(tid)
        return lk["state"], lk["pipeline_status"]

    def hook(self, payload):
        headers = {"X-Gitlab-Token": SECRET, "Content-Type": "application/json"}
        status, body = webhooks.handle("gitlab", headers, json.dumps(payload).encode())
        self.assertEqual(status, 200, body)
        return body


class TestParsing(unittest.TestCase):
    def test_repo_specs(self):
        with mock.patch.dict(os.environ, {"KANBAN_GITLAB_HOST": HOST}):
            for spec, provider, want in (
                (PATH, None, ("gitlab", HOST, PATH)),
                (f"https://{HOST}/{PATH}.git", None, ("gitlab", HOST, PATH)),
                (URL, None, ("gitlab", HOST, PATH)),
                ("https://github.com/acme/widgets/", None, ("github", "github.com", "acme/widgets")),
                ("acme/widgets", "github", ("github", "github.com", "acme/widgets")),
            ):
                self.assertEqual(repos.parse_repo(spec, provider), want, spec)

    def test_a_bare_name_is_not_a_repository(self):
        for bad in ("be-app", "", None, "a b/c", f"https://{HOST}/"):
            with self.assertRaises(ValueError, msg=bad):
                repos.parse_repo(bad)


class TestShortRefs(RepoCase):
    def test_a_short_ref_gets_its_url_when_attached(self):
        self.task()
        repos.link_repo("acme", PATH)
        for ref in ("be-app!7", "team/be-app!7", f"{PATH}!7", "BE-APP!7"):
            lk = self.link(self.task(ref))
            self.assertEqual((lk["ref"], lk["url"]), (ref, URL))

    def test_only_whole_path_segments_match(self):
        self.task()
        repos.link_repo("acme", PATH)
        self.assertIsNone(self.link(self.task("app!7"))["url"])

    def test_the_repository_of_another_board_does_not_resolve(self):
        self.task()
        k.add_task("x", board="other")
        repos.link_repo("other", PATH)
        self.assertIsNone(self.link(self.task("be-app!7"))["url"])

    def test_an_ambiguous_ref_is_refused_and_a_full_path_is_not(self):
        tid = self.task()
        repos.link_repo("acme", PATH)
        repos.link_repo("acme", "acme/legacy/be-app")
        with self.assertRaisesRegex(ValueError, "ambiguous"):
            k.update(tid, "MAIN", mr="be-app!7")
        self.assertEqual(k.get_task(tid)["links"], [])
        k.update(tid, "MAIN", mr="team/be-app!7")
        self.assertEqual(self.link(tid)["url"], URL)

    def test_linking_completes_existing_refs_on_open_and_closed_tasks(self):
        opened, closed, other = self.task("be-app!7"), self.task("be-app!8"), self.task("fe-web!1")
        k.update(closed, "MAIN", status="cancelled")
        before = k.get_task(closed)["updated_at"]
        self.assertEqual(repos.link_repo("acme", PATH)["tasks_updated"], 2)
        self.assertEqual(self.link(opened)["url"], URL)
        self.assertTrue(self.link(closed)["url"].endswith("/8"))
        self.assertEqual(k.get_task(closed)["updated_at"], before)
        self.assertIsNone(self.link(other)["url"])
        self.assertEqual(repos.link_repo("acme", PATH)["tasks_updated"], 0, "idempotent")
        self.assertEqual(len(repos.list_repos("acme")), 1)

    def test_a_github_short_ref_resolves_to_the_pull_request(self):
        self.task()
        repos.link_repo("acme", "https://github.com/acme/widgets")
        lk = self.link(self.task("widgets#42"))
        self.assertEqual((lk["kind"], lk["url"]), ("pr", "https://github.com/acme/widgets/pull/42"))

    def test_mr_sync_polls_the_full_path(self):
        tid = self.task("be-app!7")
        repos.link_repo("acme", PATH)
        seen = []

        def fetch(host, path, iid, tok):
            seen.append((host, path, iid))
            return {"state": "merged", "pipeline_status": "success"}

        mr_sync.run(tok="tok", fetch=fetch)
        self.assertEqual(seen, [(HOST, PATH, 7)])
        self.assertEqual(self.state(tid), ("merged", "success"))

    def test_an_unresolved_short_ref_costs_no_request(self):
        def http(*a):
            self.fail("no request expected")

        self.assertIsNone(gitlab.fetch_mr_state(HOST, "be-app", 7, "tok", http=http))


class TestWebhook(RepoCase):
    def test_merge_reaches_a_short_ref_and_closes_the_task(self):
        tid = self.task("be-app!7", status="review")
        repos.link_repo("acme", PATH)
        self.assertEqual(self.hook(mr_event("merged", action="merge"))["closed"], [tid])
        self.assertEqual(k.get_task(tid)["status"], "done")

    def test_a_closed_task_still_gets_the_state_but_no_note(self):
        tid = self.task(URL)
        k.update(tid, "MAIN", status="cancelled")
        self.hook(pipeline_event("success", 1))
        self.assertEqual(self.state(tid), ("opened", "success"))
        self.assertEqual(self.hook(mr_event("closed", action="close"))["noted"], [])
        self.assertEqual(self.state(tid), ("closed", "success"))
        self.assertEqual(k.get_task(tid)["status"], "cancelled")

    def test_an_mr_attached_after_its_events_shows_its_state(self):
        self.task()
        repos.link_repo("acme", PATH)
        self.hook(pipeline_event("success", 1))
        self.hook(mr_event("merged", action="merge"))
        self.assertEqual(self.state(self.task("be-app!7")), ("merged", "success"))
        self.assertEqual(self.state(self.task(URL)), ("merged", "success"))

    def test_out_of_order_events_are_dropped(self):
        tid = self.task("be-app!7")
        repos.link_repo("acme", PATH)
        self.hook(mr_event("merged", "2026-01-01 12:00:00 UTC", action="merge"))
        self.hook(mr_event("opened", "2026-01-01 11:00:00 UTC"))
        self.hook(pipeline_event("failed", 9))
        self.hook(pipeline_event("success", 8))
        self.assertEqual(self.state(tid), ("merged", "failed"))
        self.hook(pipeline_event("success", 9))  # the same pipeline, retried
        self.hook(mr_event("opened", "2026-01-01 13:00:00 UTC", action="reopen"))
        self.assertEqual(self.state(tid), ("opened", "success"))

    def test_a_repository_nobody_links_is_not_remembered(self):
        self.assertEqual(self.hook(mr_event("opened")), {"status": "ignored"})
        self.assertIsNone(repos.record_mr(URL, "opened"))


class TestLifecycle(RepoCase):
    def test_links_follow_a_rename_and_go_with_the_board(self):
        boards.create_board("acme")
        repos.link_repo("acme", PATH)
        boards.rename_board("acme", "acme2", "OWNER")
        self.assertEqual([r["path"] for r in repos.list_repos("acme2")], [PATH])
        boards.delete_board("acme2")
        self.assertIsNone(repos.record_mr(URL, "opened"), "a repository without boards is forgotten")

    def test_unlink_keeps_a_repository_another_board_links(self):
        for b in ("acme", "other"):
            boards.create_board(b)
            repos.link_repo(b, PATH)
        repos.unlink_repo("acme", PATH.upper())
        self.assertIsNotNone(repos.record_mr(URL, "opened"))
        with self.assertRaisesRegex(ValueError, "not linked"):
            repos.unlink_repo("acme", PATH)

    def test_an_unknown_board_is_refused(self):
        with self.assertRaises(authz.PermissionDenied):
            repos.link_repo("nope", PATH)

    def test_changes_are_system_only(self):
        boards.create_board("acme")
        user = authz.Principal(user_id=1, kind="user", is_owner=True, token_role=None, name="u")
        with authz.use(user):
            for call in (
                lambda: repos.link_repo("acme", PATH),
                lambda: repos.unlink_repo("acme", PATH),
                lambda: repos.record_mr(URL, "merged"),
            ):
                self.assertRaises(authz.PermissionDenied, call)

    def test_gc_forgets_old_mr_states(self):
        boards.create_board("acme")
        repos.link_repo("acme", PATH)
        repos.record_mr(URL, "merged")
        self.assertEqual(gc.run()["counts"]["old_repo_mrs"], 0)
        c = k.conn()
        try:
            c.execute("UPDATE repo_mrs SET updated_at = updated_at - %s", (gc.REPO_MR_TTL_SECS + 60,))
        finally:
            c.close()
        self.assertEqual(gc.run()["counts"]["old_repo_mrs"], 1)

    def test_cli(self):
        self.task("be-app!7")

        def run(*args):
            return subprocess.run(
                [sys.executable, "-m", "agent_kanban", "repo", *args, "--board", "acme"],
                capture_output=True,
                text=True,
                env={**os.environ, "KANBAN_DATABASE_URL": self.dbpath},
            )

        r = run("link", PATH)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("1 task(s)", r.stdout)
        self.assertEqual(run("list").stdout.strip(), f"gitlab {HOST}/{PATH}")
        self.assertEqual(run("unlink", PATH).returncode, 0)
        self.assertEqual(run("list").stdout.strip(), "no linked repository")


if __name__ == "__main__":
    unittest.main()
