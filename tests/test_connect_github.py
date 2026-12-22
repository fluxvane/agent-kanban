"""Connecting GitHub through a GitHub App, and the events it sends (tests/fake_github.py)."""

import hashlib
import hmac
import json
import os
import urllib.parse
import uuid
from datetime import UTC, datetime
from unittest import mock

from agent_kanban import core as k
from agent_kanban.auth import authz
from agent_kanban.core import repos
from agent_kanban.integrations import connect, github_app
from tests.fake_github import FakeGitHub
from tests.test_connect import ConnectCase
from tests.test_login import raw_request

PATH = "acme/widgets"
URL = f"https://github.com/{PATH}"
NOW = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def pr_row(number, state="open", merged=False, at=NOW, sha="aaa"):
    return {
        "number": number,
        "state": state,
        "merged_at": at if merged else None,
        "updated_at": at,
        "head": {"sha": sha},
    }


class GitHubCase(ConnectCase):
    def setUp(self):
        super().setUp()
        self.gh = FakeGitHub().start()
        self.addCleanup(self.gh.stop)
        self.gh.repo(1, PATH, prs=[pr_row(7, "closed", merged=True)])
        self.gh.repo(2, "acme/readonly", push=False)
        self.gh.repo(3, "acme/not-installed", installation=None)
        self.gh.repo(4, "other/tools", installation=9)
        self.enterContext(self.gh.patch())
        self.enterContext(mock.patch.dict(os.environ, self.gh.env()))

    def connect_github(self, who="admin", board="alpha"):
        r = self.call(who, "POST", f"/api/boards/{board}/connect", {"provider": "github"})
        self.assertEqual(r.status, 200, r.text)
        u = urllib.parse.urlsplit(r.json()["url"])
        back = urllib.parse.urlsplit(raw_request(self.gh.port, "GET", f"{u.path}?{u.query}").header("Location"))
        r = self.call(who, "GET", f"{back.path}?{back.query}", headers={"Sec-Fetch-Site": "cross-site"})
        self.assertEqual(r.status, 302, r.text)
        return r

    def projects(self, q=""):
        r = self.call("admin", "GET", f"/api/boards/alpha/connect/projects?provider=github&q={q}")
        self.assertEqual(r.status, 200, r.text)
        return r.json()

    def add_github(self, rid=1, who="admin", board="alpha"):
        return self.call(who, "POST", f"/api/boards/{board}/repos", {"provider": "github", "project_id": rid})

    def event(self, kind, payload, secret=None):
        raw = json.dumps(payload).encode()
        sig = hmac.new((secret or self.gh.hook_secret).encode(), raw, hashlib.sha256).hexdigest()
        headers = {
            "Content-Type": "application/json",
            "X-GitHub-Event": kind,
            "X-GitHub-Delivery": str(uuid.uuid4()),
            "X-Hub-Signature-256": "sha256=" + sig,
        }
        status, _, body = self.web.request("POST", "/hooks/github", body=raw, headers=headers)
        self.assertEqual(status, 200, body)
        return body

    def pr(self, number=7, action="synchronize", state="open", merged=False, sha="aaa", at="2026-02-01T00:00:00Z"):
        pull = {
            "html_url": f"{URL}/pull/{number}",
            "state": state,
            "merged": merged,
            "updated_at": at,
            "head": {"sha": sha},
        }
        return self.event("pull_request", {"action": action, "pull_request": pull, "repository": {"html_url": URL}})

    def run_event(
        self, status, conclusion=None, *, wf=1, run=10, sha="aaa", at="2026-02-01T00:00:01Z", on="pull_request"
    ):
        body = {
            "id": run,
            "workflow_id": wf,
            "event": on,
            "status": status,
            "conclusion": conclusion,
            "head_sha": sha,
            "updated_at": at,
        }
        return self.event("workflow_run", {"action": "x", "workflow_run": body, "repository": {"html_url": URL}})


class TestGitHubFlow(GitHubCase):
    def test_connect_pick_and_receive_events(self):
        old = self.task("widgets#7")
        r = self.connect_github()
        self.assertTrue(r.header("Location").endswith("&connect=github"))
        out = self.projects()
        self.assertCountEqual(
            [(p["path"], p["linked"]) for p in out["projects"]], [(PATH, False), ("other/tools", False)]
        )
        self.assertTrue(out["install_url"].endswith("/apps/acme-kanban/installations/new"))
        self.assertEqual([p["path"] for p in self.projects("TOOLS")["projects"]], ["other/tools"])

        r = self.add_github()
        self.assertEqual((r.status, r.json()["imported"]), (200, 1), r.text)
        self.assertEqual(self.state(old), ("merged", ""), "the recent state is imported")
        self.assertEqual(self.get(old)["status"], "review", "history never closes a task")
        [repo] = self.list()
        self.assertEqual((repo["path"], repo["webhook"], repo["last_event_at"]), (PATH, True, None))
        self.assertTrue(next(p for p in self.projects()["projects"] if p["path"] == PATH)["linked"])

        new = self.task("widgets#8")
        body = self.pr(8, "closed", "closed", merged=True)
        self.assertEqual((body["closed"], body["synced"]), ([new], [new]))
        self.assertEqual((self.get(new)["status"], self.state(new)[0]), ("done", "merged"))
        self.assertIsNotNone(self.list()[0]["last_event_at"])

    def test_done_revokes_the_token(self):
        self.connect_github()
        self.assertEqual(self.call("admin", "DELETE", "/api/boards/alpha/connect").status, 200)
        self.assertEqual((len(self.gh.revoked), self.gh.tokens, self.gl.revoked), (1, set(), []))
        self.assertIn("Connect again", self.add_github().json()["error"])

    def test_a_grant_is_only_good_for_its_provider(self):
        self.connect_github()
        self.assertIn("Connect again", self.add(1).json()["error"])
        self.connect()
        self.assertIn("Connect again", self.add_github().json()["error"])
        self.assertEqual((self.gl.hooks, self.list()), ({}, []))

    def test_only_installed_and_writable_repositories_can_be_added(self):
        self.connect_github()
        for rid in (2, 3, 99):
            r = self.add_github(rid)
            self.assertEqual(r.status, 400, rid)
            self.assertIn("Install the GitHub App", r.json()["error"])
        self.assertEqual(self.list(), [])

    def test_an_installation_without_access_does_not_hide_the_others(self):
        self.gh.blocked.add(1)
        self.connect_github()
        self.assertEqual([p["path"] for p in self.projects()["projects"]], ["other/tools"])

    def test_every_page_is_read_within_the_request_budget(self):
        for i in range(100, 350):
            self.gh.repo(i, f"many/r{i}")
        self.connect_github()
        self.assertEqual([p["path"] for p in self.projects("r349")["projects"]], ["many/r349"])
        self.assertEqual(len(self.projects("many/")["projects"]), connect.PAGE)
        with mock.patch.object(github_app, "MAX_LIST_REQUESTS", 1):
            self.assertEqual(self.projects("r349")["projects"], [])

    def test_a_failed_import_still_links(self):
        self.connect_github()
        self.gh.prs_status = 500
        self.assertIsNone(self.add_github().json()["imported"])
        self.assertEqual(len(self.list()), 1)

    def test_old_pull_requests_are_not_imported(self):
        self.gh.repos[1]["prs"].append(pr_row(6, at="2020-01-01T00:00:00Z"))
        self.connect_github()
        self.assertEqual(self.add_github().json()["imported"], 1)

    def test_every_setting_is_needed(self):
        for name in self.gh.env():
            with mock.patch.dict(os.environ, {name: ""}):
                providers = self.call("admin", "GET", "/api/boards/alpha/repos").json()["providers"]
                self.assertEqual([p["name"] for p in providers], ["gitlab"], name)
                r = self.call("admin", "POST", "/api/boards/alpha/connect", {"provider": "github"})
                self.assertEqual(r.status, 400, name)
        for bad in (None, [], "bitbucket"):
            r = self.call("admin", "POST", "/api/boards/alpha/connect", {"provider": bad})
            self.assertEqual(r.status, 400, bad)

    def test_removing_leaves_nothing_behind(self):
        self.connect_github()
        self.add_github()
        r = self.call("admin", "DELETE", f"/api/boards/alpha/repos/{self.list()[0]['id']}")
        self.assertEqual((r.status, r.json()["hook_left"]), (200, False))
        self.assertEqual(self.list(), [])


class TestGitHubEvents(GitHubCase):
    def setUp(self):
        super().setUp()
        self.connect_github()
        self.add_github()
        self.tid = self.task("widgets#20")
        self.pr(20, "opened")

    def test_open_pull_requests_are_tracked(self):
        self.assertEqual(self.state(self.tid), ("opened", ""))
        later = self.task(f"{URL}/pull/20")
        self.assertEqual(self.state(later), ("opened", ""), "known before the task linked it")

    def test_one_failed_workflow_fails_the_pull_request(self):
        self.run_event("in_progress", wf=1)
        self.assertEqual(self.state(self.tid)[1], "running")
        self.run_event("completed", "failure", wf=1, at="2026-02-01T00:01:00Z")
        self.run_event("completed", "success", wf=2, run=11, at="2026-02-01T00:02:00Z")
        self.assertEqual(self.state(self.tid)[1], "failed")
        self.run_event("in_progress", wf=1, at="2026-02-01T00:03:00Z")  # re-run of the failed one
        self.assertEqual(self.state(self.tid)[1], "running")
        self.run_event("completed", "success", wf=1, at="2026-02-01T00:04:00Z")
        self.assertEqual(self.state(self.tid)[1], "success")

    def test_late_deliveries_are_dropped(self):
        self.run_event("completed", "success", run=12, at="2026-02-01T00:01:00Z")
        self.run_event("in_progress", run=12, at="2026-02-01T00:01:00Z")
        self.run_event("queued", run=12, at="2026-02-01T00:00:30Z")
        self.run_event("completed", "failure", run=11, at="2026-02-01T00:09:00Z")  # an older run of that workflow
        self.assertEqual(self.state(self.tid)[1], "success")
        self.pr(20, "closed", "closed", merged=True, at="2026-02-02T00:00:00Z")
        self.pr(20, "edited", at="2026-02-01T12:00:00Z")
        self.assertEqual(self.state(self.tid)[0], "merged")

    def test_a_new_push_starts_from_the_checks_of_its_commit(self):
        self.run_event("completed", "failure")
        self.run_event("in_progress", sha="bbb", run=11)  # arrives before the push itself
        self.assertEqual(self.state(self.tid)[1], "failed")
        self.pr(20, sha="bbb", at="2026-02-01T00:05:00Z")
        self.assertEqual(self.state(self.tid)[1], "running")
        self.pr(20, sha="ccc", at="2026-02-01T00:06:00Z")
        self.assertEqual(self.state(self.tid)[1], "")

    def test_other_ci_counts_and_nightly_runs_do_not(self):
        def suite(slug, app_id, conclusion):
            body = {
                "id": app_id * 100,
                "head_sha": "aaa",
                "status": "completed",
                "conclusion": conclusion,
                "updated_at": "2026-02-01T00:01:00Z",
                "app": {"id": app_id, "slug": slug},
            }
            return self.event(
                "check_suite", {"action": "completed", "check_suite": body, "repository": {"html_url": URL}}
            )

        self.assertEqual(self.run_event("completed", "failure", on="schedule"), {"status": "ignored"})
        self.assertEqual(suite("github-actions", 1, "failure"), {"status": "ignored"})
        suite("acme-ci", 2, "success")
        self.assertEqual(self.state(self.tid)[1], "success")
        suite("other-ci", 3, "timed_out")
        self.assertEqual(self.state(self.tid)[1], "failed")

    def test_state_only_reaches_boards_that_link_the_repository(self):
        there = self.task(f"{URL}/pull/20", board="beta")
        self.pr(20, "edited", at="2026-02-01T01:00:00Z")
        self.run_event("completed", "failure")
        self.assertNotIn("state", self.get(there)["links"][0])

    def test_an_open_or_red_pull_request_does_not_block_done(self):
        self.run_event("completed", "failure")
        with authz.use(authz.system()):
            self.assertEqual(k.update(self.tid, "OWNER", status="done")["status"], "done")

    def test_auto_close_off_keeps_the_task(self):
        rid = self.list()[0]["id"]
        self.call("admin", "PUT", f"/api/boards/alpha/repos/{rid}", {"auto_close": False})
        self.pr(20, "closed", "closed", merged=True, at="2026-02-02T00:00:00Z")
        self.assertEqual((self.get(self.tid)["status"], self.state(self.tid)[0]), ("review", "merged"))

    def test_losing_the_app_shows_and_adding_again_repairs_it(self):
        for kind, action, key in (
            ("installation_repositories", "removed", "repositories_removed"),
            ("installation", "deleted", "repositories"),
        ):
            self.event(kind, {"action": action, key: [{"id": 4}]})
            self.assertTrue(self.list()[0]["webhook"], "another repository")
            self.event(kind, {"action": action, key: [{"id": 1}]})
            self.assertFalse(self.list()[0]["webhook"], kind)
            self.assertFalse(next(p for p in self.projects()["projects"] if p["path"] == PATH)["linked"])
            self.assertEqual(self.add_github().status, 200)
            self.assertTrue(self.list()[0]["webhook"])
        self.assertEqual(self.event("installation", {"action": "created"}), {"status": "ignored"})

    def test_unknown_repositories_and_odd_payloads_are_ignored(self):
        ignored = {"status": "ignored"}
        other = {"html_url": "https://github.com/acme/unlinked"}
        pull = {"html_url": other["html_url"] + "/pull/1", "state": "open", "updated_at": NOW, "head": {"sha": "x"}}
        self.assertEqual(
            self.event("pull_request", {"action": "opened", "pull_request": pull, "repository": other}), ignored
        )
        for body in ({}, {"workflow_run": 1, "repository": {"html_url": URL}}, {"repository": {"html_url": "nope"}}):
            self.assertEqual(self.event("workflow_run", body), ignored)
        with authz.use(authz.system()):
            self.assertEqual(repos.record_check(other["html_url"], "x", "n", 1, "failed", 1.0), [])


del ConnectCase  # its own module runs its tests
