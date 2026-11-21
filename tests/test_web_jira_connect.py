"""a signed-in browser user connects, inspects, re-sites and disconnects their own Jira account.

Real server on port 0; Atlassian is a fake transport patched into `integrations.jira` (the server thread runs
in this process). The "browser" is tests.test_login.Browser: a cookie jar with manual redirects.
"""

import base64
import json
import os
import urllib.parse
from unittest import mock

from agent_kanban import config
from agent_kanban.auth import oidc, secretbox, sessions
from agent_kanban.integrations import jira
from tests.authz_helpers import AuthzCase
from tests.helpers import WebServer
from tests.test_login import Browser

CLOUD_A = "11111111-2222-3333-4444-555555555555"
CLOUD_B = "99999999-8888-7777-6666-555555555555"
SITE_A = {"id": CLOUD_A, "url": "https://acme.atlassian.net", "name": "acme", "scopes": ["read:jira-work"]}
SITE_B = {"id": CLOUD_B, "url": "https://other.atlassian.net", "name": "other", "scopes": ["read:jira-work"]}
AT = "at_" + "q" * 32
RT = "rt_" + "w" * 32

try:
    secretbox._aesgcm()
    HAVE_CRYPTO = True
except secretbox.SecretboxError:
    HAVE_CRYPTO = False


class FakeAtlassian:
    def __init__(self):
        self.sites = [SITE_A]
        self.token_bodies = []
        self.revoked = []

    def __call__(self, method, url, headers, body):
        data = json.loads(body) if body else None
        if url == jira.TOKEN_URL:
            self.token_bodies.append(data)
            out = {"access_token": AT, "refresh_token": RT, "expires_in": 3600, "scope": jira.SCOPES}
            return 200, {}, json.dumps(out).encode()
        if url == jira.RESOURCES_URL:
            assert headers.get("Authorization") == "Bearer " + AT
            return 200, {}, json.dumps(self.sites).encode()
        if url == jira.REVOKE_URL:
            self.revoked.append(data.get("token"))
            return 200, {}, b""
        return 404, {}, b"{}"


class JiraConnectCase(AuthzCase):
    def setUp(self):
        super().setUp()
        if not HAVE_CRYPTO:
            self.skipTest("cryptography not installed")
        self.web = WebServer()
        self.web.__enter__()
        self.addCleanup(self.web.__exit__, None, None, None)
        self.public_url = f"http://127.0.0.1:{self.web.port}"
        env = {
            "KANBAN_PUBLIC_URL": self.public_url,
            "KANBAN_JIRA_CLIENT_ID": "cid-test",
            "KANBAN_JIRA_CLIENT_SECRET": "cs_" + "t" * 20,
            "KANBAN_ENCRYPTION_KEYS": "k1:" + base64.urlsafe_b64encode(b"\x02" * 32).decode(),
        }
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        config._reset_cache()
        self.addCleanup(config._reset_cache)
        self.atl = FakeAtlassian()
        http_patch = mock.patch.object(jira, "_default_http", self.atl)
        http_patch.start()
        self.addCleanup(http_patch.stop)

    def browser(self, who=None):
        b = Browser(self.web.port, None, self.public_url)
        if who:
            b.jar[sessions.cookie_name(False)] = sessions.create(self.users[who]["id"])
        return b

    def start(self, b):
        r = b.app("POST", "/api/jira/connect", body={})
        self.assertEqual(r.status, 200, r.text)
        url = r.json()["redirect"]
        self.assertTrue(url.startswith(jira.AUTHORIZE_URL + "?"), url)
        return dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))

    def callback(self, b, state, code="c0de", **extra):
        q = urllib.parse.urlencode({"code": code, "state": state, **extra})
        return b.app("GET", f"/auth/jira/callback?{q}", headers={"Sec-Fetch-Site": "cross-site"})

    def account(self, who):
        rows = self.sql("SELECT * FROM jira_accounts WHERE user_id=%s", (self.users[who]["id"],))
        return rows[0] if rows else None


class TestHappyPath(JiraConnectCase):
    def test_connect_stores_an_ok_account(self):
        b = self.browser("editor")
        q = self.start(b)
        self.assertEqual(q["redirect_uri"], self.public_url + "/auth/jira/callback")
        self.assertEqual(
            (q["audience"], q["prompt"], q["code_challenge_method"]), ("api.atlassian.com", "consent", "S256")
        )
        self.assertIn("ak_flow", b.jar)
        flow = self.sql("SELECT * FROM auth_flows")[0]
        self.assertEqual((flow["purpose"], flow["user_id"]), ("jira", self.users["editor"]["id"]))
        self.assertEqual(oidc.code_challenge(flow["code_verifier"]), q["code_challenge"])

        r = self.callback(b, q["state"])
        self.assertEqual(r.status, 302, r.text)
        self.assertEqual(r.header("Location"), "/?jira=connected")
        self.assertNotIn("ak_flow", b.jar, "the flow cookie is cleared")
        self.assertEqual(self.atl.token_bodies[0]["code_verifier"], flow["code_verifier"])
        self.assertEqual(self.atl.token_bodies[0]["code"], "c0de")
        row = self.account("editor")
        self.assertEqual((row["status"], row["cloud_id"]), ("ok", CLOUD_A))
        self.assertEqual(self.sql("SELECT count(*) AS n FROM auth_flows")[0]["n"], 0)

        r = b.app("GET", "/api/jira/account")
        self.assertEqual(r.json(), {"connected": True, "status": "ok", "site_url": "https://acme.atlassian.net"})
        for resp in b.seen:
            text = resp.everything()
            self.assertNotIn(AT, text)
            self.assertNotIn(RT, text)
            self.assertNotIn("v1:k1:", text)

    def test_several_sites_then_pick_then_disconnect(self):
        self.atl.sites = [SITE_A, SITE_B]
        b = self.browser("viewer")
        self.assertEqual(self.callback(b, self.start(b)["state"]).status, 302)
        st = b.app("GET", "/api/jira/account").json()
        self.assertEqual(st["status"], "pick_site")
        self.assertEqual({s["cloud_id"] for s in st["sites"]}, {CLOUD_A, CLOUD_B})
        bad = b.app("PUT", "/api/jira/account", body={"cloud_id": "22222222-2222-3333-4444-555555555555"})
        self.assertEqual(bad.status, 400)
        r = b.app("PUT", "/api/jira/account", body={"cloud_id": CLOUD_B})
        self.assertEqual(r.json(), {"connected": True, "status": "ok", "site_url": "https://other.atlassian.net"})
        r = b.app("DELETE", "/api/jira/account")
        self.assertEqual(r.json(), {"ok": True, "deleted": True})
        self.assertEqual(self.atl.revoked, [RT])
        self.assertIsNone(self.account("viewer"))
        self.assertEqual(b.app("GET", "/api/jira/account").json()["connected"], False)


class TestFlowChecks(JiraConnectCase):
    def test_replayed_state_fails_and_stores_nothing_new(self):
        b = self.browser("editor")
        q = self.start(b)
        binder = b.jar["ak_flow"]
        self.assertEqual(self.callback(b, q["state"]).status, 302)
        self.sql("DELETE FROM jira_accounts")
        b.jar["ak_flow"] = binder
        r = self.callback(b, q["state"])
        self.assertEqual(r.status, 400)
        self.assertIn("invalid or has expired", r.text)
        self.assertIsNone(self.account("editor"))
        self.assertEqual(len(self.atl.token_bodies), 1)

    def test_other_users_flow_is_rejected(self):
        attacker = self.browser("editor")
        q = self.start(attacker)
        victim = self.browser("viewer")
        victim.jar["ak_flow"] = attacker.jar["ak_flow"]  # even holding the binder
        r = self.callback(victim, q["state"])
        self.assertEqual(r.status, 400)
        self.assertIsNone(self.account("viewer"))
        self.assertIsNone(self.account("editor"))
        self.assertEqual(self.atl.token_bodies, [], "a mismatched user must not reach Atlassian")

    def test_missing_binder_is_rejected(self):
        b = self.browser("editor")
        q = self.start(b)
        b.jar.pop("ak_flow")
        self.assertEqual(self.callback(b, q["state"]).status, 400)
        self.assertIsNone(self.account("editor"))
        self.assertEqual(self.atl.token_bodies, [])

    def test_signed_out_callback_is_rejected(self):
        b = self.browser("editor")
        q = self.start(b)
        b.jar.pop(sessions.cookie_name(False))
        self.assertEqual(self.callback(b, q["state"]).status, 400)
        self.assertIsNone(self.account("editor"))

    def test_denied_at_atlassian(self):
        b = self.browser("editor")
        q = self.start(b)
        r = self.callback(b, q["state"], code="", error="access_denied")
        self.assertEqual(r.status, 400)
        self.assertIn("cancelled or refused", r.text)
        self.assertIsNone(self.account("editor"))

    def test_login_callback_does_not_consume_a_jira_flow(self):
        b = self.browser("editor")
        q = self.start(b)
        r = b.app("GET", f"/auth/callback?code=x&state={q['state']}", headers={"Sec-Fetch-Site": "cross-site"})
        self.assertEqual(r.status, 400)
        self.assertEqual(self.callback(b, q["state"]).status, 302, "the jira flow survived")

    def test_malformed_state(self):
        b = self.browser("editor")
        self.start(b)
        self.assertEqual(self.callback(b, "short").status, 400)
        self.assertIsNone(self.account("editor"))


class TestAccess(JiraConnectCase):
    def test_bearer_token_gets_403(self):
        h = {"Authorization": f"Bearer {self.bearers['wtoken']}"}
        b = self.browser()
        self.assertEqual(b.app("POST", "/api/jira/connect", body={}, headers=h).status, 403)
        self.assertEqual(b.app("GET", "/api/jira/account", headers=h).status, 403)
        self.assertEqual(b.app("PUT", "/api/jira/account", body={"cloud_id": CLOUD_A}, headers=h).status, 403)
        self.assertEqual(b.app("DELETE", "/api/jira/account", headers=h).status, 403)
        self.assertEqual(self.sql("SELECT count(*) AS n FROM auth_flows")[0]["n"], 0)

    def test_anonymous_gets_401(self):
        b = self.browser()
        self.assertEqual(b.app("POST", "/api/jira/connect", body={}).status, 401)
        self.assertEqual(b.app("GET", "/api/jira/account").status, 401)

    def test_cross_site_only_on_the_callback(self):
        b = self.browser("editor")
        xs = {"Sec-Fetch-Site": "cross-site"}
        self.assertEqual(b.app("GET", "/api/jira/account", headers=xs).status, 403)
        self.assertEqual(b.app("POST", "/api/jira/connect", body={}, headers=xs).status, 403)
        self.assertEqual(b.app("GET", "/auth/jira/callback", headers=xs).status, 400)

    def test_jira_off_is_404(self):
        b = self.browser("editor")
        q = self.start(b)
        os.environ.pop("KANBAN_JIRA_CLIENT_SECRET")
        config._reset_cache()
        self.assertEqual(b.app("POST", "/api/jira/connect", body={}).status, 404)
        self.assertEqual(b.app("GET", "/api/jira/account").status, 404)
        self.assertEqual(self.callback(b, q["state"]).status, 404)
        os.environ["KANBAN_JIRA_CLIENT_SECRET"] = "cs_" + "t" * 20
        os.environ.pop("KANBAN_ENCRYPTION_KEYS")
        config._reset_cache()
        self.assertEqual(b.app("GET", "/api/jira/account").status, 404)
