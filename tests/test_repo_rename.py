"""A linked repository that is renamed or transferred keeps working: it is recognized by the provider's id."""

import json
import os
from datetime import UTC, datetime
from unittest import mock

from agent_kanban import core as k
from agent_kanban.auth import authz
from agent_kanban.core import repos
from agent_kanban.server import runtime
from tests.test_connect import PATH, ConnectCase
from tests.test_connect_github import PATH as GH_PATH
from tests.test_connect_github import GitHubCase, pr_row

NEW = "acme/platform/api"
GH_NEW = "acme/gadgets"
IGNORED = {"status": "ignored"}
SECRET = "gl" + "-shared-" + "t0ken"


class RenameMixin:
    def setUp(self):
        super().setUp()
        self.clock = self.fake_clock()
        self.logs = []
        patcher = mock.patch.object(runtime, "log", lambda msg, level="info", **f: self.logs.append((level, msg, f)))
        self.enterContext(patcher)

    def at(self, ago=0):
        return datetime.fromtimestamp(self.clock.t - ago, UTC).isoformat().replace("+00:00", "Z")

    def url(self, tid, i=0):
        return self.get(tid)["links"][i]["url"]

    def rows(self):
        return [(r["path"], r["external_id"]) for r in self.sql("SELECT * FROM repos ORDER BY id")]

    def last_event(self, board="alpha"):
        return [r["last_event_at"] for r in self.list(board=board)]

    def warnings(self):
        return [m for level, m, _ in self.logs if level == "warning"]


class GitLabRename(RenameMixin, ConnectCase):
    def setUp(self):
        super().setUp()
        self.connect()
        self.add()
        self.hook1 = list(self.gl.hooks.values())[0]

    def rename(self, path=NEW, pid=1):
        self.gl.projects[pid]["path"] = path

    def event(self, iid, action="merge", state="merged", *, pid=1, ago=0, path=None, sha="aaa"):
        path = path or self.gl.projects[pid]["path"]
        p = self.mr_event(iid, action, state, sha, pid)
        p["object_attributes"].update(
            url=f"https://{self.gl.host}/{path}/-/merge_requests/{iid}", updated_at=self.at(ago)
        )
        return {**p, "project": {"id": pid, "web_url": f"http://{self.gl.host}/{path}"}}

    def send(self, payload, hook=None):
        status, _, body = self.deliver(payload, hook=hook or self.hook1)
        self.assertEqual(status, 200, body)
        return body


class TestGitLabRename(GitLabRename):
    def test_the_next_event_moves_the_repository_its_links_and_its_states(self):
        short, full = self.task("be-app!8"), self.task(self.gl.mr_url(1, 9) + "/diffs?tab=1#note_3")
        self.send(self.event(8, "open", "opened"))
        self.rename()
        self.clock.advance(60)
        self.assertEqual(self.send(self.event(8))["closed"], [short], "the link was attached under the old name")
        self.assertEqual((self.get(short)["status"], self.state(short)[0]), ("done", "merged"))
        [repo] = self.list()
        self.assertEqual((repo["path"], repo["last_event_at"]), (NEW, self.clock.t))
        self.assertEqual(repo["url"], f"https://{self.gl.host}/{NEW}")
        self.assertEqual(self.url(short), self.gl.mr_url(1, 8))
        self.assertEqual(self.url(full), self.gl.mr_url(1, 9) + "/diffs?tab=1#note_3")
        self.assertEqual(self.get(short)["links"][0]["ref"], "be-app!8")
        self.assertEqual(self.state(self.task("api!8")), ("merged", ""), "new refs resolve, known states are kept")
        self.assertIn("linked repository moved", [m for _, m, _ in self.logs])
        self.assertEqual(self.send(self.event(9))["closed"], [full])

    def test_links_that_already_use_the_new_name_start_to_work(self):
        self.rename()
        short, full = self.task("api!8"), self.task(self.gl.mr_url(1, 8))
        self.assertIsNone(self.url(short))
        self.assertCountEqual(self.send(self.event(8))["closed"], [short, full])

    def test_one_mr_attached_under_both_names_is_synced_under_both(self):
        tid = self.task("be-app!8")
        self.rename()
        with authz.use(authz.system()):
            k.update(tid, "OWNER", mr=self.gl.mr_url(1, 8))
        body = self.send(self.event(8))
        self.assertEqual((body["closed"], body["synced"]), ([tid], [tid]))
        self.assertEqual([x["state"] for x in self.get(tid)["links"]], ["merged", "merged"])

    def test_a_branch_pipeline_can_be_the_first_event(self):
        tid = self.task("be-app!8")
        self.send(self.event(8, "open", "opened", sha="bbb"))
        self.rename()
        payload = {
            "object_kind": "pipeline",
            "object_attributes": {"id": 5, "status": "failed", "sha": "bbb", "finished_at": self.at()},
            "project": {"id": 1, "web_url": f"http://{self.gl.host}/{NEW}"},
        }
        self.assertEqual(self.send(payload)["synced"], [tid])
        self.assertEqual((self.state(tid), self.rows()), (("opened", "failed"), [(NEW, "1")]))

    def test_a_redelivered_event_with_the_old_path_counts_but_does_not_move_it_back(self):
        tid = self.task("be-app!8")
        self.rename()
        self.send(self.event(7))
        self.clock.advance(3600)
        self.assertEqual(self.send(self.event(8, path=PATH, ago=7200))["closed"], [tid])
        self.assertEqual(self.rows(), [(NEW, "1")])

    def test_every_board_that_links_it_follows_and_others_do_not(self):
        self.connect(board="beta")
        self.add(board="beta")
        [hook] = self.gl.hooks.values()
        with authz.use(authz.system()):
            k.add_task("x", board="gamma")
        old = self.gl.mr_url(1, 8)
        beta, gamma = self.task(old, board="beta"), self.task(old, board="gamma")
        self.rename()
        self.assertEqual(self.send(self.event(8), hook)["closed"], [beta])
        self.assertEqual((self.url(gamma), self.get(gamma)["status"]), (old, "review"))


class TestGitLabHookScope(GitLabRename):
    """What the token of one repository's webhook cannot do, whatever the payload says."""

    def refused(self, payload):
        before = self.last_event()
        self.clock.advance(60)
        self.assertEqual(self.send(payload), IGNORED)
        self.assertEqual(self.last_event(), before, "not a healthy event")
        self.assertTrue(self.warnings())

    def test_another_id_or_host_or_none_is_not_a_rename(self):
        tid = self.task(self.gl.mr_url(2, 8))
        self.refused(self.event(8, pid=2))
        other_id = self.event(8, path=PATH)
        other_id["project"]["id"] = 2
        self.refused(other_id)
        for bad in (None, True, "1", [1]):
            unknown = self.event(8, path=NEW)
            unknown["project"]["id"] = bad
            self.refused(unknown)
        host = self.event(8)
        host["project"]["web_url"] = f"https://gitlab.example.com/{PATH}"
        self.refused(host)
        self.assertEqual((self.rows(), self.get(tid)["status"]), ([(PATH, "1")], "review"))

    def test_it_cannot_take_the_path_of_another_linked_repository(self):
        self.connect(board="beta")
        self.add(2, board="beta")
        tid = self.task(self.gl.mr_url(2, 8), board="beta")
        self.refused(self.event(8, path="acme/fe-web"))
        with authz.use(authz.system()):
            repos.link_repo("beta", "acme/by-path")  # linked by an operator: no id to compare
        self.refused(self.event(8, path="ACME/by-path"))
        self.assertEqual(self.rows(), [(PATH, "1"), ("acme/fe-web", "2"), ("acme/by-path", "")])
        self.assertEqual(self.get(tid)["status"], "review")

    def test_a_matching_project_does_not_cover_a_foreign_mr(self):
        tid = self.task(self.gl.mr_url(2, 8))
        payload = self.event(8)
        payload["object_attributes"]["url"] = self.gl.mr_url(2, 8)
        self.assertEqual(self.send(payload), IGNORED)
        self.assertEqual((self.get(tid)["status"], self.state(tid)), ("review", ("", "")))

    def test_an_unmatched_delivery_never_shows_as_an_event(self):
        self.assertEqual(self.send({"object_kind": "push"}), IGNORED)
        self.assertEqual(self.last_event(), [None])

    def test_the_shared_secret_does_not_move_a_repository(self):
        with mock.patch.dict(os.environ, {"KANBAN_WEBHOOK_GITLAB_SECRET": SECRET}):
            self.web.request("POST", "/hooks/gitlab", self.event(8, path=NEW), {"X-Gitlab-Token": SECRET})
        self.assertEqual((self.rows(), self.last_event()), ([(PATH, "1")], [None]))


class TestAddingAgain(GitLabRename):
    def linked(self, board="alpha"):
        r = self.call("admin", "GET", f"/api/boards/{board}/connect/projects").json()["projects"]
        return {p["id"]: p["linked"] for p in r}

    def test_adding_a_renamed_repository_updates_its_row(self):
        tid = self.task("be-app!8")
        self.rename()
        self.assertTrue(self.linked()[1], "still the linked one, under its new name")
        self.assertEqual(self.add().status, 200)
        self.assertEqual((self.rows(), self.url(tid)), ([(NEW, "1")], self.gl.mr_url(1, 8)))
        self.assertEqual(len(self.gl.hooks), 1, "the replaced webhook is deleted")

    def test_adding_it_merges_a_link_by_path(self):
        self.rename()
        with authz.use(authz.system()):
            k.add_task("x", board="beta")
            repos.link_repo("beta", NEW, auto_close=False)
        self.assertEqual(self.add().status, 200)
        self.assertEqual(self.rows(), [(NEW, "1")])
        self.assertEqual([r["auto_close"] for b in ("alpha", "beta") for r in self.list(board=b)], [True, False])

    def test_two_rows_of_one_repository_become_one(self):
        """Before renames were followed, adding a renamed repository again made a second row."""
        self.connect(board="beta")
        self.add(board="beta")
        self.sql(
            "INSERT INTO repos(provider, host, path, external_id, created_at) VALUES('gitlab',%s,%s,'1',0)",
            (self.gl.host, NEW),
        )
        self.sql(
            "INSERT INTO board_repos(board, repo_id, created_at, auto_close) SELECT 'alpha', id, 0, FALSE FROM repos WHERE path=%s",
            (NEW,),
        )
        tid = self.task("be-app!8", board="beta")
        self.rename()
        [hook] = self.gl.hooks.values()
        self.assertEqual(self.send(self.event(8), hook)["closed"], [tid])
        self.assertEqual(self.rows(), [(NEW, "1")])
        self.assertEqual([r["auto_close"] for b in ("alpha", "beta") for r in self.list(board=b)], [False, True])

    def test_a_new_project_under_the_old_name_does_not_take_the_row_over(self):
        self.gl.project(5, "acme/other")
        self.rename()
        self.rename(PATH, pid=5)
        self.assertEqual(self.linked(), {1: True, 2: False, 5: False})
        self.connect(board="beta")
        self.assertEqual(self.add(5, board="beta").status, 200)
        self.assertEqual(self.rows(), [("projects/1", "1"), (PATH, "5")])
        self.assertEqual([r["path"] for r in self.list()], ["projects/1"], "alpha sees nothing of the new project")
        self.send(self.event(7))
        self.assertEqual(self.rows(), [(NEW, "1"), (PATH, "5")])


class TestGitHubRename(RenameMixin, GitHubCase):
    def setUp(self):
        super().setUp()
        self.connect_github()
        self.add_github()

    def send(self, number, *, rid=1, path=GH_NEW, ago=0, action="closed", merged=True, kind="pull_request"):
        url = f"https://github.com/{path}"
        pull = {
            "html_url": f"{url}/pull/{number}",
            "state": "closed" if merged else "open",
            "merged": merged,
            "updated_at": self.at(ago),
            "head": {"sha": "aaa"},
        }
        repo = {"id": rid, "html_url": url}
        return self.event(kind, {"action": action, "pull_request": pull, "repository": repo})

    def test_the_next_event_moves_the_repository(self):
        tid, pasted = self.task("widgets#20"), self.task(f"https://github.com/{GH_NEW}/pull/20", board="beta")
        body = self.send(20)
        self.assertCountEqual(body["closed"], [tid, pasted])
        self.assertEqual((body["synced"], self.state(tid)[0]), ([tid], "merged"))
        self.assertEqual((self.rows(), self.last_event()), ([(GH_NEW, "1")], [self.clock.t]))
        self.assertEqual(self.url(tid), f"https://github.com/{GH_NEW}/pull/20")

    def test_a_check_can_be_the_first_event(self):
        tid = self.task("widgets#20")
        self.send(20, path=GH_PATH, action="opened", merged=False)
        run = {
            "id": 1,
            "workflow_id": 1,
            "event": "push",
            "status": "completed",
            "conclusion": "failure",
            "head_sha": "aaa",
            "updated_at": self.at(),
        }
        repo = {"id": 1, "html_url": f"https://github.com/{GH_NEW}"}
        self.assertEqual(self.event("workflow_run", {"workflow_run": run, "repository": repo})["synced"], [tid])
        self.assertEqual((self.state(tid), self.rows()), (("opened", "failed"), [(GH_NEW, "1")]))

    def test_the_repository_event_itself_is_enough(self):
        repo = {"id": 1, "html_url": f"https://github.com/{GH_NEW}", "updated_at": self.at()}
        self.assertEqual(self.event("repository", {"action": "renamed", "repository": repo}), {"closed": []})
        self.assertEqual(self.rows(), [(GH_NEW, "1")])

    def test_a_redelivery_from_before_the_rename_still_closes(self):
        self.send(7)
        self.clock.advance(3600)
        tid, pasted = (
            self.task(f"{GH_NEW}#20".split("/")[1]),
            self.task(f"https://github.com/{GH_PATH}/pull/20", board="beta"),
        )
        body = self.send(20, path=GH_PATH, ago=7200)
        self.assertCountEqual(body["closed"], [tid, pasted])
        self.assertEqual(self.rows(), [(GH_NEW, "1")])

    def test_a_new_repository_under_the_old_name_is_not_the_linked_one(self):
        tid, pasted = self.task("widgets#20"), self.task(f"https://github.com/{GH_PATH}/pull/20", board="beta")
        body = self.send(20, rid=5, path=GH_PATH)
        self.assertEqual(body["closed"], [pasted], "a pasted URL works without a link, as ever")
        self.assertEqual((self.get(tid)["status"], self.last_event()), ("review", [None]))
        self.assertTrue(self.warnings())

    def test_the_path_of_another_linked_repository_is_left_alone(self):
        self.gh.repo(4, "other/tools", prs=[pr_row(1)])
        self.add_github(4)
        with authz.use(authz.system()):
            repos.link_repo("beta", "https://github.com/acme/by-path")
        self.send(20, path="other/tools")
        self.assertEqual(self.last_event(), [None, None])
        self.send(20, path="acme/by-path")
        self.assertEqual(self.last_event("beta"), [self.clock.t], "matched by its path, as before")
        self.assertEqual(self.rows(), [(GH_PATH, "1"), ("other/tools", "4"), ("acme/by-path", "")])
        self.assertEqual(len(self.warnings()), 2)

    def test_a_repository_without_an_id_is_matched_by_path_only(self):
        self.event("installation", {"action": "deleted", "repositories": [{"id": 1}]})
        self.send(20)
        self.assertEqual((self.rows(), self.last_event()), ([(GH_PATH, "")], [None]))
        self.send(20, path=GH_PATH)
        self.assertEqual((self.rows(), self.last_event()), ([(GH_PATH, "")], [self.clock.t]))

    def test_logs_hold_no_payload_content(self):
        self.send(20, rid=5, path=GH_PATH)
        self.send(20)
        self.assertNotIn("acme", json.dumps(self.logs))


del ConnectCase, GitHubCase, GitLabRename  # their own modules run their tests
