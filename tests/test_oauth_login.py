"""`agent-kanban login` through the browser and token refresh in the remote client, against a real server
on port 0. The "browser" is a function that walks authorize → consent with a signed-in session cookie and then
opens the redirect, which lands on the CLI's loopback callback server."""

import io
import os
import tomllib
import urllib.parse
import urllib.request
from types import SimpleNamespace
from unittest import mock

from agent_kanban import config
from agent_kanban.auth import oauth, tokens
from agent_kanban.client import oauth_login, remote
from tests.test_oauth import OAuthCase


class LoginFlowCase(OAuthCase):
    def setUp(self):
        super().setUp()
        for var in (remote.ENV_URL, remote.ENV_TOKEN):
            p = mock.patch.dict(os.environ, {var: ""})
            p.start()
            self.addCleanup(p.stop)
            os.environ.pop(var)
        self.opened = []

    def fake_browser(self, user="editor", role="worker", decision="allow"):
        def open_url(url):
            self.opened.append(url)
            p = urllib.parse.urlsplit(url)
            self.assertEqual(f"{p.scheme}://{p.netloc}", self.public_url)
            cookie = {"Cookie": self.cookies[user]}
            r = self.req("GET", p.path + "?" + p.query, headers=cookie)
            self.assertEqual(r.status, 302, r.text)
            req = urllib.parse.parse_qs(urllib.parse.urlsplit(r.header("Location")).query)["req"][0]
            r = self.consent(user, req, decision=decision, role=role)
            self.assertEqual(r.status, 200, r.text)
            with urllib.request.urlopen(r.json()["redirect"], timeout=5) as back:  # the CLI's loopback server
                self.landing = back.read().decode()
            return True

        return open_url

    def cli_login(self, **kw):
        out = io.StringIO()
        with mock.patch("sys.stdout", out), mock.patch.object(oauth_login, "open_browser", self.fake_browser(**kw)):
            rc = remote.main(
                SimpleNamespace(
                    cmd="login", url=self.public_url, token=None, token_stdin=False, no_verify=False, no_browser=False
                )
            )
        return rc, out.getvalue()

    def saved(self):
        with open(remote.config_path(), "rb") as f:
            return tomllib.load(f)["remote"]


class TestBrowserLogin(LoginFlowCase):
    def test_login_opens_the_browser_and_saves_a_refreshable_session(self):
        rc, out = self.cli_login()
        self.assertEqual(rc, 0, out)
        self.assertIn("logged in", out)
        self.assertIn("You can close this tab", self.landing)
        [url] = self.opened
        q = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
        self.assertEqual(q["code_challenge_method"], ["S256"])
        self.assertTrue(q["redirect_uri"][0].startswith("http://127.0.0.1:"))
        sec = self.saved()
        self.assertEqual(sec["url"], self.public_url)
        self.assertTrue(sec["token"].startswith("akt_"))
        self.assertTrue(sec["refresh_token"].startswith("akr_"))
        self.assertTrue(sec["oauth_client_id"].startswith("akc_"))
        self.assertGreater(sec["token_expires_at"], 0)
        self.assertEqual(os.stat(remote.config_path()).st_mode & 0o777, 0o600)
        self.assertNotIn(sec["token"], out)
        self.assertNotIn(sec["refresh_token"], out)
        me = remote.from_config().whoami()
        self.assertEqual((me["kind"], me["token_role"]), ("token", "worker"))

    def test_denied_in_the_browser_is_a_clean_error(self):
        out, err = io.StringIO(), io.StringIO()
        with (
            mock.patch("sys.stdout", out),
            mock.patch("sys.stderr", err),
            mock.patch.object(oauth_login, "open_browser", self.fake_browser(decision="deny")),
        ):
            rc = remote.main(
                SimpleNamespace(
                    cmd="login", url=self.public_url, token=None, token_stdin=False, no_verify=False, no_browser=False
                )
            )
        self.assertEqual(rc, 2)
        self.assertIn("denied", err.getvalue())
        self.assertFalse(os.path.exists(remote.config_path()))

    def test_a_server_without_oauth_keeps_the_old_token_login(self):
        self.set_env(KANBAN_AUTH="off")
        with mock.patch.object(oauth_login, "open_browser", side_effect=AssertionError("no browser")):
            with mock.patch("sys.stdin", io.StringIO("")), mock.patch("sys.stdout", io.StringIO()):
                rc = remote.main(
                    SimpleNamespace(
                        cmd="login",
                        url=self.public_url,
                        token=None,
                        token_stdin=False,
                        no_verify=False,
                        no_browser=False,
                    )
                )
        self.assertEqual(rc, 0)
        self.assertNotIn("token", self.saved())

    def test_no_browser_prints_the_url_instead(self):
        err = io.StringIO()
        browser = self.fake_browser()

        def walk_printed_url(*a, **kw):  # stands in for the person who copies the printed URL into a browser
            line = next(ln for ln in err.getvalue().splitlines() if ln.strip().startswith("http"))
            browser(line.strip())

        with (
            mock.patch("sys.stdout", io.StringIO()),
            mock.patch("sys.stderr", err),
            mock.patch.object(oauth_login, "open_browser", side_effect=AssertionError("must not open a browser")),
            mock.patch.object(oauth_login, "_after_prompt", walk_printed_url),
        ):
            rc = remote.main(
                SimpleNamespace(
                    cmd="login", url=self.public_url, token=None, token_stdin=False, no_verify=False, no_browser=True
                )
            )
        self.assertEqual(rc, 0, err.getvalue())
        self.assertTrue(self.saved()["refresh_token"].startswith("akr_"))


class TestRefresh(LoginFlowCase):
    def expire_saved_token(self):
        sec = self.saved()
        remote.save_login(sec["url"], sec["token"], {**sec, "token_expires_at": 1.0})

    def test_an_expired_token_is_refreshed_before_the_call(self):
        self.cli_login()
        before = self.saved()
        self.expire_saved_token()
        me = remote.from_config().whoami()
        self.assertEqual(me["kind"], "token")
        after = self.saved()
        self.assertNotEqual(after["token"], before["token"])
        self.assertNotEqual(after["refresh_token"], before["refresh_token"])
        self.assertGreater(after["token_expires_at"], before["token_expires_at"] - 5)

    def test_a_401_triggers_one_refresh_and_a_retry(self):
        self.cli_login()
        old = self.saved()["token"]
        self.sql("UPDATE api_tokens SET revoked_at=1 WHERE grant_id IS NOT NULL")
        tokens.clear_cache()
        rc = remote.from_config()
        self.assertEqual(rc.whoami()["kind"], "token")
        self.assertNotEqual(self.saved()["token"], old)

    def test_two_processes_with_the_same_stale_token_do_not_burn_the_grant(self):
        self.cli_login()
        self.expire_saved_token()
        first, second = remote.from_config(), remote.from_config()  # both read the same expired token
        self.assertEqual(first.whoami()["kind"], "token")
        self.assertEqual(second.whoami()["kind"], "token")  # adopts the token `first` saved, no second refresh
        live = self.sql("SELECT count(*) AS n FROM oauth_grants WHERE revoked_at IS NULL")[0]["n"]
        self.assertEqual(live, 1)
        self.assertEqual(remote.from_config().whoami()["kind"], "token")

    def test_a_revoked_grant_asks_for_a_new_login(self):
        self.cli_login()
        [g] = self.sql("SELECT id FROM oauth_grants")
        oauth.revoke_grant(g["id"], self.users["editor"]["id"])
        self.expire_saved_token()
        with self.assertRaises(remote.AuthError) as e:
            remote.from_config().whoami()
        self.assertIn(f"agent-kanban login --url {self.public_url}", str(e.exception))

    def test_env_token_is_never_refreshed_or_rewritten(self):
        self.cli_login()
        self.expire_saved_token()
        with open(remote.config_path()) as f:
            text = f.read()
        self.set_env(KANBAN_TOKEN=self.bearers["wtoken"])
        config._reset_cache()
        self.assertEqual(remote.from_config().whoami()["kind"], "token")
        with open(remote.config_path()) as f:
            self.assertEqual(f.read(), text)
