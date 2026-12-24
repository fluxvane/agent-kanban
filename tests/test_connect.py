"""Connecting GitLab from the board page: OAuth, project pick, per-repository webhooks (tests/fake_gitlab.py)."""

import json
import os
import unittest
import urllib.parse
import uuid
from unittest import mock

from agent_kanban import config
from agent_kanban import core as k
from agent_kanban.auth import authz, oidc
from agent_kanban.core import repos
from agent_kanban.integrations import connect, merge_poller
from tests.authz_helpers import AuthzCase
from tests.fake_gitlab import FakeGitLab
from tests.helpers import WebServer
from tests.test_login import raw_request

PATH = "acme/team/be-app"
AT = "2026-01-01T10:00:00.000Z"


class ConnectCase(AuthzCase):
    def setUp(self):
        super().setUp()
        self.gl = FakeGitLab().start()
        self.addCleanup(self.gl.stop)
        self.gl.project(1, PATH, mrs=[{"iid": 7, "state": "merged", "updated_at": AT, "sha": "aaa"}])
        self.gl.project(2, "acme/fe-web")
        self.gl.project(3, "acme/readonly", level=30)
        self.web = self.enterContext(WebServer())
        public = f"http://127.0.0.1:{self.web.port}"
        self.enterContext(mock.patch.dict(os.environ, {"KANBAN_PUBLIC_URL": public, **self.gl.env()}))
        config._reset_cache()
        self.addCleanup(config._reset_cache)
        self.jars = {}

    def call(self, who, method, path, body=None, headers=None):
        jar = self.jars.setdefault(who, dict([self.cookies_for(who)]))
        h = {"Cookie": "; ".join(f"{a}={b}" for a, b in jar.items()), **(headers or {})}
        data = None
        if method != "GET":
            data = json.dumps(body or {}).encode()
            h.update({"Content-Type": "application/json", "Content-Length": str(len(data))})
        r = raw_request(self.web.port, method, path, h, data)
        for c in r.set_cookies():
            name, _, rest = c.partition("=")
            value, _, attrs = rest.partition(";")
            if "max-age=0" in attrs.lower():
                jar.pop(name, None)
            else:
                jar[name] = value
        return r

    def cookies_for(self, who):
        from agent_kanban.auth import sessions

        return sessions.cookie_name(False), sessions.create(self.users[who]["id"])

    def start(self, who="admin", board="alpha"):
        r = self.call(who, "POST", f"/api/boards/{board}/connect", {"provider": "gitlab"})
        self.assertEqual(r.status, 200, r.text)
        u = urllib.parse.urlsplit(r.json()["url"])
        back = raw_request(self.gl.port, "GET", f"{u.path}?{u.query}").header("Location")
        u = urllib.parse.urlsplit(back)
        return f"{u.path}?{u.query}"

    def connect(self, who="admin", board="alpha"):
        r = self.call(who, "GET", self.start(who, board), headers={"Sec-Fetch-Site": "cross-site"})
        self.assertEqual(r.status, 302, r.text)
        return r

    def add(self, pid=1, who="admin", board="alpha"):
        return self.call(who, "POST", f"/api/boards/{board}/repos", {"project_id": pid})

    def list(self, who="admin", board="alpha"):
        return self.call(who, "GET", f"/api/boards/{board}/repos").json()["repos"]

    def task(self, mr, board="alpha", status="review"):
        with authz.use(authz.system()):
            tid = k.add_task("t", board=board, status=status)["id"]
            k.update(tid, "OWNER", mr=mr)
        return tid

    def get(self, tid):
        with authz.use(authz.system()):
            return k.get_task(tid)

    def state(self, tid):
        lk = self.get(tid)["links"][0]
        return lk["state"], lk["pipeline_status"]

    def deliver(self, payload, hook=None, token=None):
        hook = hook or list(self.gl.hooks.values())[-1]
        path = urllib.parse.urlsplit(hook["url"]).path
        headers = {"X-Gitlab-Token": token or hook["token"], "X-Gitlab-Event-UUID": str(uuid.uuid4())}
        return self.web.request("POST", path, payload, headers)

    def mr_event(self, iid=7, action="merge", state="merged", sha="aaa", pid=1):
        attrs = {
            "url": self.gl.mr_url(pid, iid),
            "action": action,
            "state": state,
            "updated_at": "2026-01-02T00:00:00Z",
            "last_commit": {"id": sha},
        }
        return {"object_kind": "merge_request", "object_attributes": attrs}


class TestFlow(ConnectCase):
    def test_connect_pick_and_receive_events(self):
        old = self.task("be-app!7")
        r = self.connect()
        self.assertEqual(r.header("Location"), "/?tab=boards&board=alpha&panel=details&connect=gitlab")
        projects = self.call("admin", "GET", "/api/boards/alpha/connect/projects?q=acme").json()["projects"]
        self.assertEqual([(p["path"], p["linked"]) for p in projects], [(PATH, False), ("acme/fe-web", False)])

        r = self.add()
        self.assertEqual((r.status, r.json()["imported"]), (200, 1), r.text)
        self.assertEqual(self.state(old), ("merged", ""), "the recent state is imported")
        self.assertEqual(self.get(old)["status"], "review", "history never closes a task")
        hook = list(self.gl.hooks.values())[0]
        self.assertTrue(hook["merge_requests_events"] and hook["pipeline_events"] and not hook["push_events"])
        [repo] = self.list()
        self.assertEqual((repo["path"], repo["webhook"], repo["last_event_at"]), (PATH, True, None))
        self.assertNotIn(hook["token"], json.dumps(repo))

        new = self.task("be-app!8")
        status, _, body = self.deliver(self.mr_event(8))
        self.assertEqual((status, body["closed"]), (200, [new]))
        self.assertIsNotNone(self.list()[0]["last_event_at"])
        projects = self.call("admin", "GET", "/api/boards/alpha/connect/projects").json()["projects"]
        self.assertTrue(projects[0]["linked"])

    def test_done_revokes_the_token(self):
        self.connect()
        self.assertEqual(self.call("admin", "DELETE", "/api/boards/alpha/connect").status, 200)
        self.assertEqual((len(self.gl.revoked), self.gl.tokens), (1, set()))
        self.assertEqual(self.sql("SELECT * FROM connect_grants"), [])
        r = self.add()
        self.assertEqual(r.status, 400)
        self.assertIn("Connect again", r.json()["error"])

    def test_the_database_alone_does_not_hold_the_token(self):
        self.connect()
        [token] = self.gl.tokens
        [row] = self.sql("SELECT * FROM connect_grants")
        self.assertNotIn(token, json.dumps(row))
        self.assertNotEqual(bytes.fromhex(row["token_ct"]), token.encode())
        self.assertNotIn(token, str(self.jars["admin"]))

    def test_a_grant_expires_and_is_purged(self):
        self.connect()
        self.sql("UPDATE connect_grants SET created_at = created_at - %s", (connect.GRANT_TTL_SECS + 1,))
        self.assertEqual(self.call("admin", "GET", "/api/boards/alpha/connect/projects").status, 400)
        self.assertEqual(connect.purge_grants(), 1)

    def test_a_grant_belongs_to_the_user_who_connected(self):
        self.connect()
        self.jars["editor"] = dict([self.cookies_for("editor")])
        self.jars["editor"]["ak_connect"] = self.jars["admin"]["ak_connect"]
        self.assertEqual(self.add(who="editor").status, 400)
        self.assertEqual(self.gl.hooks, {})

    def test_a_damaged_cookie_is_just_not_connected(self):
        self.connect()
        gid = self.jars["admin"]["ak_connect"].partition(".")[0]
        for bad in ("x", gid, gid + ".", gid + ".!!", gid + ".AAAA", gid + "." + "A" * 86):
            self.jars["admin"]["ak_connect"] = bad
            self.assertEqual(self.add().status, 400, bad)
        self.assertEqual(self.gl.hooks, {})


class TestCallback(ConnectCase):
    def test_another_browser_cannot_finish_the_flow(self):
        path = self.start()
        self.assertEqual(self.call("editor", "GET", path).status, 400)
        self.assertEqual(self.sql("SELECT * FROM connect_grants"), [])

    def test_a_flow_works_once_and_only_at_its_own_callback(self):
        path = self.start()
        self.assertEqual(
            self.call("admin", "GET", path.replace("/auth/connect/callback", "/auth/callback")).status, 400
        )
        self.assertEqual(self.call("admin", "GET", path).status, 302)
        self.assertEqual(self.call("admin", "GET", path).status, 400)

    def test_gitlab_errors_are_reported_without_detail(self):
        path = self.start()
        self.gl.token_status = 500
        r = self.call("admin", "GET", path)
        self.assertEqual(r.status, 502)
        self.assertNotIn("invalid_grant", r.text)

    def test_refusal(self):
        path = self.start()
        r = self.call("admin", "GET", path.partition("?")[0] + "?error=access_denied&" + path.partition("&")[2])
        self.assertEqual(r.status, 400)


class TestAccess(ConnectCase):
    def test_a_board_you_cannot_see_is_missing(self):
        for method, path in (
            ("POST", "connect"),
            ("DELETE", "connect"),
            ("POST", "repos"),
            ("DELETE", "repos/1"),
            ("GET", "repos"),
            ("GET", "connect/projects"),
        ):
            hidden = self.call("outsider", method, f"/api/boards/alpha/{path}", {"provider": "gitlab"})
            missing = self.call("outsider", method, f"/api/boards/nope/{path}", {"provider": "gitlab"})
            self.assertGreaterEqual(hidden.status, 400)
            self.assertEqual(
                (hidden.status, hidden.text.replace("alpha", "nope")), (missing.status, missing.text), path
            )

    def test_anonymous_and_api_tokens_cannot_connect(self):
        for headers, want in (({}, 401), ({"Authorization": "Bearer " + self.bearers["otoken"]}, 403)):
            r = self.web.request("POST", "/api/boards/alpha/connect", {"provider": "gitlab"}, headers)
            self.assertEqual(r[0], want)

    def test_not_configured(self):
        with mock.patch.dict(os.environ, {"KANBAN_GITLAB_CLIENT_ID": ""}):
            self.assertEqual(self.call("admin", "GET", "/api/boards/alpha/repos").json()["providers"], [])
            r = self.call("admin", "POST", "/api/boards/alpha/connect", {"provider": "gitlab"})
            self.assertEqual(r.status, 400)

    def test_a_project_needs_the_maintainer_role_and_must_exist(self):
        self.connect()
        r = self.add(3)
        self.assertEqual(r.status, 400)
        self.assertIn("Maintainer", r.json()["error"])
        self.assertEqual(self.add(99).status, 400)
        self.assertEqual(self.add("1; drop").status, 400)
        self.assertEqual(self.list(), [])


class TestLinking(ConnectCase):
    def test_adding_again_renews_the_webhook(self):
        self.connect()
        self.add()
        [first] = self.gl.hooks.values()
        self.assertEqual(self.add().status, 200)
        self.assertEqual(len(self.gl.hooks), 1)
        self.assertEqual(self.deliver(self.mr_event(), hook=first)[0], 401)
        self.assertEqual(self.deliver(self.mr_event())[0], 200)

    def test_a_failed_import_still_links(self):
        self.connect()
        self.gl.mrs_status = 500
        r = self.add()
        self.assertEqual((r.status, r.json()["imported"]), (200, None))
        self.assertEqual(len(self.list()), 1)

    def test_a_refused_webhook_links_nothing(self):
        self.connect()
        self.gl.hook_status = 422
        self.assertIn("public URL", self.add().json()["error"])
        self.assertEqual(self.list(), [])

    def test_a_failed_link_takes_its_webhook_back(self):
        self.connect()
        with mock.patch.object(repos, "link_repo", side_effect=ValueError("no")):
            self.assertEqual(self.add().status, 400)
        self.assertEqual(self.gl.hooks, {})

    def test_removing_deletes_the_webhook_while_connected(self):
        self.connect()
        self.add()
        r = self.call("admin", "DELETE", f"/api/boards/alpha/repos/{self.list()[0]['id']}")
        self.assertEqual((r.status, r.json()["hook_left"], self.gl.hooks), (200, False, {}))

    def test_removing_later_says_the_webhook_is_left_and_refuses_it(self):
        self.connect()
        self.add()
        self.call("admin", "DELETE", "/api/boards/alpha/connect")
        r = self.call("admin", "DELETE", f"/api/boards/alpha/repos/{self.list()[0]['id']}")
        self.assertTrue(r.json()["hook_left"])
        self.assertEqual(self.deliver(self.mr_event())[0], 401)

    def test_the_webhook_stays_while_another_board_uses_it(self):
        self.connect()
        self.add()
        self.connect(board="beta")
        self.add(board="beta")
        r = self.call("admin", "DELETE", f"/api/boards/alpha/repos/{self.list()[0]['id']}")
        self.assertFalse(r.json()["hook_left"])
        self.assertEqual(self.deliver(self.mr_event())[0], 200)


class TestRepositoryHook(ConnectCase):
    def setUp(self):
        super().setUp()
        self.connect()
        self.add()

    def test_bad_token_and_unknown_hook_look_the_same(self):
        hook = list(self.gl.hooks.values())[0]
        bad = self.deliver(self.mr_event(), token="wrong")
        other = self.deliver(self.mr_event(), hook={"url": "http://x/hooks/gitlab/nope", "token": hook["token"]})
        self.assertEqual((bad[0], bad[2]), (401, {"error": "unauthorized"}))
        self.assertEqual((other[0], other[2]), (bad[0], bad[2]))

    def test_it_cannot_speak_about_another_repository(self):
        tid = self.task(self.gl.mr_url(2, 7))
        self.assertEqual(self.deliver(self.mr_event(pid=2))[2], {"status": "ignored"})
        payload = {
            "object_kind": "pipeline",
            "object_attributes": {"id": 1, "status": "failed"},
            "merge_request": {"url": self.gl.mr_url(2, 7), "state": "opened"},
        }
        self.assertEqual(self.deliver(payload)[2], {"status": "ignored"})
        self.assertEqual((self.get(tid)["status"], self.state(tid)), ("review", ("", "")))

    def test_it_only_reaches_boards_that_link_the_repository(self):
        here, there = self.task(self.gl.mr_url(1, 7)), self.task(self.gl.mr_url(1, 7), board="beta")
        self.assertEqual(self.deliver(self.mr_event())[2]["closed"], [here])
        self.assertEqual((self.get(there)["status"], self.state(there)), ("review", ("", "")))

    def test_auto_close_off_keeps_the_task_and_updates_its_state(self):
        rid = self.list()[0]["id"]
        self.assertEqual(self.call("admin", "PUT", f"/api/boards/alpha/repos/{rid}", {"auto_close": "no"}).status, 400)
        self.assertEqual(self.call("admin", "PUT", f"/api/boards/alpha/repos/{rid}", {"auto_close": False}).status, 200)
        tid = self.task("be-app!8")
        self.assertEqual(self.deliver(self.mr_event(8))[2]["closed"], [])
        self.assertEqual((self.get(tid)["status"], self.state(tid)[0]), ("review", "merged"))
        with authz.use(authz.system()):
            self.assertEqual(merge_poller.poll(), 0, "the poller honours it too")
        self.add()
        self.assertFalse(self.list()[0]["auto_close"], "renewing the webhook keeps the choice")

    def test_a_branch_pipeline_is_matched_by_the_head_commit(self):
        tid = self.task("be-app!9")
        self.deliver(self.mr_event(9, action="open", state="opened", sha="bbb"))
        attrs = {"id": 5, "status": "failed", "sha": "bbb", "tag": False}
        project = {"web_url": f"http://{self.gl.host}/{PATH}"}
        payload = {"object_kind": "pipeline", "object_attributes": attrs, "project": project, "merge_request": None}
        self.assertEqual(self.deliver(payload)[2]["synced"], [tid])
        self.assertEqual(self.state(tid), ("opened", "failed"))
        for change in ({"sha": "ccc"}, {"tag": True}):
            other = {**payload, "object_attributes": {**attrs, "id": 6, "status": "success", **change}}
            self.assertEqual(self.deliver(other)[2], {"status": "ignored"})
        self.assertEqual(self.state(tid), ("opened", "failed"))


class TestGrantLimits(unittest.TestCase):
    def test_a_token_too_long_for_the_cookie_is_refused(self):
        with self.assertRaises(connect.ConnectError):
            connect.save_grant(1, "x" * (connect.MAX_TOKEN_BYTES + 1))

    def test_https_except_on_loopback(self):
        for host, want in (
            ("gitlab.example.com", "https://gitlab.example.com"),
            ("127.0.0.1:81", "http://127.0.0.1:81"),
        ):
            with mock.patch.dict(os.environ, {"KANBAN_GITLAB_HOST": host}):
                self.assertEqual(connect.base_url(), want)

    def test_the_secret_is_not_in_the_repr(self):
        env = {"KANBAN_GITLAB_CLIENT_ID": "id", "KANBAN_GITLAB_CLIENT_SECRET": "hush" + "hush"}
        with mock.patch.dict(os.environ, env):
            self.assertIsInstance(connect.provider(), oidc.Provider)
            self.assertNotIn("hushhush", repr(connect.provider()))


if __name__ == "__main__":
    unittest.main()
