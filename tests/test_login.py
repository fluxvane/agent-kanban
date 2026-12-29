"""OAuth login: the full browser flow against a real server on port 0 and an in-process fake IdP
(tests/fake_idp.py). The "browser" never follows redirects on its own, so every hop is asserted."""

import http.client
import json
import logging
import os
import urllib.parse
from unittest import mock

from agent_kanban import config
from agent_kanban.auth import identity, oidc, sessions
from agent_kanban.server import app as server
from agent_kanban.server.routes import auth as auth_routes
from agent_kanban.storage import db, gc
from tests.authz_helpers import AuthzCase
from tests.fake_idp import FakeIdP
from tests.helpers import HANG_GUARD_SECS, TempDBTestCase, WebServer

OAUTH_ENV_PREFIX = "KANBAN_OAUTH_"


class Resp:
    def __init__(self, status, headers, body):
        self.status, self.headers, self.body = status, headers, body

    def header(self, name):
        return next((v for k, v in self.headers if k.lower() == name.lower()), None)

    def set_cookies(self):
        return [v for k, v in self.headers if k.lower() == "set-cookie"]

    def cookie(self, name):
        return next((c for c in self.set_cookies() if c.startswith(name + "=")), None)

    def json(self):
        return json.loads(self.body)

    @property
    def text(self):
        return self.body.decode("utf-8", "replace")

    def everything(self):
        """All bytes the client saw: status line material, headers and body."""
        return "\n".join(f"{k}: {v}" for k, v in self.headers) + "\n" + self.text


def raw_request(port, method, path, headers=None, body=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=HANG_GUARD_SECS)
    try:
        conn.request(method, path, body=body, headers=headers or {})
        r = conn.getresponse()
        return Resp(r.status, r.getheaders(), r.read())
    finally:
        conn.close()


class Browser:
    """A cookie jar plus manual redirects. It honors Max-Age=0 (cookie removal) like a real browser."""

    def __init__(self, app_port, idp, public_url):
        self.app_port, self.idp, self.public_url = app_port, idp, public_url
        self.jar = {}
        self.seen = []  # every Resp, for the "no secret in any response" assertions

    def app(self, method, path, body=None, headers=None, cookies=True, ctype="application/json"):
        h = dict(headers or {})
        if cookies and self.jar:
            h["Cookie"] = "; ".join(f"{k}={v}" for k, v in self.jar.items())
        data = None
        if body is not None:
            data = json.dumps(body).encode() if isinstance(body, (dict, list)) else body
            h.setdefault("Content-Type", ctype)
            h["Content-Length"] = str(len(data))
        r = raw_request(self.app_port, method, path, h, data)
        self.seen.append(r)
        for c in r.set_cookies():
            name, _, rest = c.partition("=")
            value, _, attrs = rest.partition(";")
            if "max-age=0" in attrs.lower():
                self.jar.pop(name, None)
            else:
                self.jar[name] = value
        return r

    def me(self):
        return self.app("GET", "/api/me")

    def start_login(self, provider=None, next_path=None):
        q = {}
        if provider:
            q["provider"] = provider
        if next_path is not None:
            q["next"] = next_path
        return self.app("GET", "/auth/login" + ("?" + urllib.parse.urlencode(q) if q else ""))

    def idp_hop(self, login_resp, idp=None):
        """Follow the 302 to the IdP's /authorize; returns the IdP's own 302 back to the app."""
        idp = idp or self.idp
        loc = login_resp.header("Location")
        assert loc and loc.startswith(idp.base + "/authorize"), loc
        p = urllib.parse.urlsplit(loc)
        return raw_request(idp.port, "GET", p.path + "?" + p.query)  # not an app response: not recorded

    def callback(self, idp_resp, extra_headers=None):
        """Deliver the IdP's redirect to the app as a cross-site navigation (what a browser sends)."""
        loc = idp_resp.header("Location")
        assert loc and loc.startswith(self.public_url + "/auth/callback"), loc
        p = urllib.parse.urlsplit(loc)
        return self.app(
            "GET", p.path + "?" + p.query, headers={"Sec-Fetch-Site": "cross-site", **(extra_headers or {})}
        )

    def login(self, sub=None, provider=None, next_path=None, idp=None):
        """The whole dance; returns the callback response."""
        idp = idp or self.idp
        if sub is not None:
            idp.sub = sub
        start = self.start_login(provider, next_path)
        assert start.status == 302, (start.status, start.text)
        return self.callback(self.idp_hop(start, idp))


class LoginCase(AuthzCase):
    """AuthzCase world (viewer/editor/admin/outsider/owner users with *@example.com emails and board alpha)
    plus a web server, a fake IdP and an OAuth provider named acme configured through env."""

    public_override = None

    def setUp(self):
        super().setUp()
        self.idp = FakeIdP().start()
        self.addCleanup(self.idp.stop)
        self.web = WebServer()
        self.web.__enter__()
        self.addCleanup(self.web.__exit__, None, None, None)
        self.public_url = self.public_override or f"http://127.0.0.1:{self.web.port}"
        env = {"KANBAN_PUBLIC_URL": self.public_url, **self.idp.provider_env()}
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        for var in [v for v in os.environ if v.startswith(OAUTH_ENV_PREFIX) and v not in env]:
            os.environ.pop(var)
        config._reset_cache()
        self.addCleanup(config._reset_cache)
        self.logs = _CaptureLogs()
        logging.getLogger().addHandler(self.logs)
        logging.getLogger().setLevel(logging.DEBUG)
        self.addCleanup(logging.getLogger().removeHandler, self.logs)

    def browser(self):
        return Browser(self.web.port, self.idp, self.public_url)

    def set_env(self, **kw):
        patcher = mock.patch.dict(os.environ, kw)
        patcher.start()
        self.addCleanup(patcher.stop)

    def write_config(self, text):
        home = os.environ["KANBAN_HOME"]
        os.makedirs(home, exist_ok=True)
        with open(os.path.join(home, "config.toml"), "w", encoding="utf-8") as f:
            f.write(text)
        config._reset_cache()

    def idp_user(self, sub, email=None, verified=True, name="Some One", **extra):
        claims = {"name": name, **extra}
        if email is not None:
            claims["email"] = email
            claims["email_verified"] = verified
        self.idp.users[sub] = claims
        return sub

    def trust_verified_claim(self):
        self.set_env(KANBAN_OAUTH_ACME_CLAIM_EMAIL_VERIFIED="true")


class _CaptureLogs(logging.Handler):
    def __init__(self):
        super().__init__(logging.DEBUG)
        self.lines = []

    def emit(self, record):
        self.lines.append(record.getMessage())

    def text(self):
        return "\n".join(self.lines)


class TestHappyPath(LoginCase):
    def test_login_sets_exact_cookie_and_session_works_until_logout(self):
        b = self.browser()
        self.assertEqual(b.me().status, 401)
        self.idp_user("sub-alice", "alice@example.com", name="Alice Example")
        r = b.login("sub-alice", next_path="/?board=alpha")
        self.assertEqual((r.status, r.header("Location")), (302, "/?board=alpha"))
        sess = r.cookie("ak_session")  # PUBLIC_URL is http loopback: plain name, no Secure
        self.assertIsNotNone(sess)
        attrs = {a.strip() for a in sess.split(";")[1:]}
        self.assertEqual(attrs, {"Max-Age=604800", "Path=/", "HttpOnly", "SameSite=Lax"})
        self.assertNotIn("Domain", sess)
        me = b.me()
        self.assertEqual(me.status, 200)
        body = me.json()
        self.assertEqual((body["kind"], body["user"]["name"]), ("user", "Alice Example"))
        self.assertEqual(body["user"]["email"], "", "an unverified email is not stored")
        raw_session = b.jar["ak_session"]
        out = b.app("POST", "/auth/logout", body={})
        self.assertEqual(out.status, 200)
        self.assertEqual(out.json()["ok"], True)
        self.assertIn("Max-Age=0", out.cookie("ak_session"))
        self.assertEqual(b.me().status, 401)
        stale = raw_request(self.web.port, "GET", "/api/me", {"Cookie": f"ak_session={raw_session}"})
        self.assertEqual(stale.status, 401, "the server-side session is gone, not just the browser cookie")

    def test_https_public_url_uses_host_prefixed_secure_cookie(self):
        self.set_env(KANBAN_PUBLIC_URL="https://agents.example.test")
        b = Browser(self.web.port, self.idp, "https://agents.example.test")
        self.idp_user("sub-s", "s@example.com")
        r = b.login("sub-s")
        self.assertEqual(r.status, 302)
        self.assertIsNone(r.cookie("ak_session"))
        sess = r.cookie("__Host-ak_session")
        attrs = {a.strip() for a in sess.split(";")[1:]}
        self.assertEqual(attrs, {"Max-Age=604800", "Path=/", "HttpOnly", "SameSite=Lax", "Secure"})
        self.assertEqual(b.me().status, 200)
        # the loopback-only plain name is NOT honored on an https deployment (no __Host- protection)
        raw = b.jar["__Host-ak_session"]
        plain = raw_request(self.web.port, "GET", "/api/me", {"Cookie": f"ak_session={raw}"})
        self.assertEqual(plain.status, 401)

    def test_authorize_redirect_carries_pkce_state_nonce_and_stores_only_hashes(self):
        b = self.browser()
        r = b.start_login()
        self.assertEqual(r.status, 302)
        loc = urllib.parse.urlsplit(r.header("Location"))
        self.assertEqual(f"{loc.scheme}://{loc.netloc}{loc.path}", self.idp.base + "/authorize")
        q = {k: v[0] for k, v in urllib.parse.parse_qs(loc.query).items()}
        self.assertEqual(
            set(q),
            {
                "response_type",
                "client_id",
                "redirect_uri",
                "scope",
                "state",
                "nonce",
                "code_challenge",
                "code_challenge_method",
            },
        )
        self.assertEqual(q["response_type"], "code")
        self.assertEqual(q["client_id"], self.idp.client_id)
        self.assertEqual(q["redirect_uri"], self.public_url + "/auth/callback")
        self.assertEqual(q["scope"], "openid profile email")
        self.assertEqual(q["code_challenge_method"], "S256")
        self.assertGreaterEqual(len(q["state"]), 43)  # 256 bits, urlsafe base64
        self.assertGreaterEqual(len(q["nonce"]), 43)
        self.assertNotEqual(q["state"], q["nonce"])
        rows = self.sql("SELECT * FROM auth_flows")
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["state_hash"], oidc.sha256_hex(q["state"]))
        self.assertNotIn(q["state"], json.dumps(row, default=str))
        self.assertEqual(q["code_challenge"], oidc.code_challenge(row["code_verifier"]))
        self.assertEqual((row["provider"], row["nonce"], row["next_path"]), ("acme", q["nonce"], "/"))
        flow_cookie = r.cookie("ak_flow")
        self.assertIn("HttpOnly", flow_cookie)
        self.assertIn("SameSite=Lax", flow_cookie)
        self.assertIn("Max-Age=600", flow_cookie)
        self.assertNotIn(b.jar["ak_flow"], json.dumps(row, default=str), "only the hash of the binder is stored")

    def test_token_request_uses_client_secret_post_with_the_verifier(self):
        b = self.browser()
        self.idp_user("sub-t", "t@example.com")
        b.login("sub-t")
        token_calls = [p for path, p in self.idp.requests if path == "/token"]
        self.assertEqual(len(token_calls), 1)
        call = token_calls[0]
        self.assertEqual(call["_content_type"], "application/x-www-form-urlencoded")
        self.assertEqual(call["client_secret"], self.idp.client_secret)
        self.assertEqual(call["redirect_uri"], self.public_url + "/auth/callback")
        self.assertEqual(call["grant_type"], "authorization_code")
        self.assertGreaterEqual(len(call["code_verifier"]), 43)

    def test_default_provider_and_unknown_provider(self):
        b = self.browser()
        self.assertEqual(b.start_login().status, 302)  # no ?provider=: the only configured provider
        self.assertEqual(b.start_login("nope").status, 404)
        self.assertEqual(b.start_login("ACME").status, 302, "provider names are case-insensitive")

    def test_missing_public_url_is_a_clear_error_and_creates_no_state(self):
        self.set_env(KANBAN_PUBLIC_URL="")
        r = self.browser().start_login()
        self.assertEqual(r.status, 503)
        self.assertIn("KANBAN_PUBLIC_URL", r.json()["error"])
        self.assertEqual(self.sql("SELECT count(*) AS n FROM auth_flows")[0]["n"], 0)

    def test_http_public_url_outside_loopback_is_refused(self):
        self.set_env(KANBAN_PUBLIC_URL="http://agents.example.test")
        r = self.browser().start_login()
        self.assertEqual(r.status, 503)
        self.assertIn("https", r.json()["error"])

    def test_callback_accepts_cross_site_but_other_routes_do_not(self):
        b = self.browser()
        self.assertEqual(b.app("GET", "/api/me", headers={"Sec-Fetch-Site": "cross-site"}).status, 403)
        self.assertEqual(b.app("GET", "/auth/login", headers={"Sec-Fetch-Site": "cross-site"}).status, 403)
        self.assertEqual(b.app("GET", "/auth/callback", headers={"Sec-Fetch-Site": "cross-site"}).status, 400)


class TestFlowState(LoginCase):
    def setUp(self):
        super().setUp()
        self.idp_user("sub-f", "f@example.com")
        self.idp.sub = "sub-f"

    def flow(self, b):
        start = b.start_login()
        return start, b.idp_hop(start)

    def test_replaying_the_callback_fails_and_creates_no_second_session(self):
        b = self.browser()
        start, hop = self.flow(b)
        binder = b.jar["ak_flow"]
        self.assertEqual(b.callback(hop).status, 302)
        n_sessions = self.sql("SELECT count(*) AS n FROM sessions")[0]["n"]
        replay = self.browser()
        replay.jar["ak_flow"] = binder  # even a replay that still holds the flow cookie
        r = replay.callback(hop)
        self.assertEqual(r.status, 400)
        self.assertIsNone(r.cookie("ak_session"))
        self.assertEqual(self.sql("SELECT count(*) AS n FROM sessions")[0]["n"], n_sessions)
        self.assertEqual(self.sql("SELECT count(*) AS n FROM auth_flows")[0]["n"], 0)

    def test_wrong_missing_and_malformed_state_fail(self):
        b = self.browser()
        _, hop = self.flow(b)
        loc = urllib.parse.urlsplit(hop.header("Location"))
        q = {k: v[0] for k, v in urllib.parse.parse_qs(loc.query).items()}
        for label, state in (
            ("wrong", "A" * 43),
            ("missing", None),
            ("empty", ""),
            ("junk", "../../x;drop"),
            ("long", "A" * 5000),
        ):
            with self.subTest(label):
                params = {"code": q["code"]}
                if state is not None:
                    params["state"] = state
                r = b.app(
                    "GET", "/auth/callback?" + urllib.parse.urlencode(params), headers={"Sec-Fetch-Site": "cross-site"}
                )
                self.assertEqual(r.status, 400)
                self.assertIsNone(r.cookie("ak_session"))
        # none of those consumed the genuine flow: it still completes
        self.assertEqual(b.callback(hop).status, 302)

    def test_missing_code_fails_and_burns_the_flow(self):
        b = self.browser()
        _, hop = self.flow(b)
        state = urllib.parse.parse_qs(urllib.parse.urlsplit(hop.header("Location")).query)["state"][0]
        r = b.app("GET", "/auth/callback?" + urllib.parse.urlencode({"state": state}))
        self.assertEqual(r.status, 400)
        self.assertEqual(b.callback(hop).status, 400, "the flow was consumed by the failed attempt")

    def test_expired_flow_fails(self):
        clock = self.fake_clock()
        b = self.browser()
        _, hop = self.flow(b)
        clock.advance(auth_routes.FLOW_TTL_SECS + 1)
        r = b.callback(hop)
        self.assertEqual(r.status, 400)
        self.assertIsNone(r.cookie("ak_session"))
        self.assertEqual(self.idp_token_calls(), 0, "an expired flow must not reach the IdP")

    def test_flow_within_ttl_still_works(self):
        clock = self.fake_clock()
        b = self.browser()
        _, hop = self.flow(b)
        clock.advance(auth_routes.FLOW_TTL_SECS - 5)
        self.assertEqual(b.callback(hop).status, 302)

    def test_login_start_purges_expired_flows(self):
        clock = self.fake_clock()
        b = self.browser()
        self.flow(b)
        self.flow(b)
        self.assertEqual(self.sql("SELECT count(*) AS n FROM auth_flows")[0]["n"], 2)
        clock.advance(auth_routes.FLOW_TTL_SECS + 1)
        b.start_login()
        self.assertEqual(self.sql("SELECT count(*) AS n FROM auth_flows")[0]["n"], 1)

    def test_gc_purges_expired_flows_and_sessions(self):
        clock = self.fake_clock()
        b = self.browser()
        self.flow(b)
        sessions.create(self.users["viewer"]["id"], ttl_secs=60)
        clock.advance(auth_routes.FLOW_TTL_SECS + 1)
        gc.run()
        self.assertEqual(self.sql("SELECT count(*) AS n FROM auth_flows")[0]["n"], 0)
        self.assertEqual(self.sql("SELECT count(*) AS n FROM sessions WHERE expires_at <= %s", (db._now(),))[0]["n"], 0)

    def test_login_csrf_victim_cannot_finish_the_attackers_flow(self):
        attacker, victim = self.browser(), self.browser()
        _, hop = self.flow(attacker)  # the attacker stops here and hands the callback URL to the victim
        r = victim.callback(hop)
        self.assertEqual(r.status, 400)
        self.assertIsNone(r.cookie("ak_session"))
        self.assertEqual(victim.me().status, 401)

    def test_login_csrf_with_a_different_flow_cookie_fails(self):
        attacker, victim = self.browser(), self.browser()
        _, hop = self.flow(attacker)
        self.flow(victim)  # the victim has a flow (and cookie) of their own
        self.assertEqual(victim.callback(hop).status, 400)

    def test_flow_cookie_is_cleared_after_the_callback(self):
        b = self.browser()
        _, hop = self.flow(b)
        r = b.callback(hop)
        self.assertIn("Max-Age=0", r.cookie("ak_flow"))
        self.assertNotIn("ak_flow", b.jar)

    def test_pkce_mismatch_at_the_idp_is_a_clean_failure(self):
        self.idp.corrupt_challenge = True
        b = self.browser()
        r = b.login()
        self.assertEqual(r.status, 502)
        self.assertIsNone(r.cookie("ak_session"))
        self.assertNotIn("IDP-ERROR-TEXT", r.everything())
        self.assertNotIn("invalid_grant", r.everything())
        self.assertEqual(b.me().status, 401)

    def test_idp_server_error_is_a_clean_failure(self):
        self.idp.token_status = 500
        r = self.browser().login()
        self.assertEqual(r.status, 502)
        self.assertNotIn("IDP-ERROR-TEXT", r.everything())

    def test_unreachable_idp_is_a_clean_failure(self):
        b = self.browser()
        _, hop = self.flow(b)
        self.set_env(KANBAN_OAUTH_ACME_TOKEN_URL="http://127.0.0.1:1/token")
        r = b.callback(hop)
        self.assertEqual(r.status, 502)
        self.assertIsNone(r.cookie("ak_session"))

    def test_idp_error_callback_never_echoes_idp_text(self):
        self.idp.deny_with = "access_denied"
        b = self.browser()
        r = b.login()
        self.assertEqual(r.status, 400)
        text = r.everything()
        for leaked in ("IDP-ERROR-TEXT", "<img", "onerror", "access_denied", "error_description"):
            self.assertNotIn(leaked, text)
        self.assertEqual(r.header("Content-Type").split(";")[0], "text/html")
        self.assertIn("default-src 'none'", r.header("Content-Security-Policy"))
        self.assertEqual(self.idp_token_calls(), 0)
        self.assertEqual(self.sql("SELECT count(*) AS n FROM auth_flows")[0]["n"], 0, "the flow is spent")
        # an API client asking for JSON gets a JSON error, equally generic
        self.idp.deny_with = "access_denied"
        start = b.start_login()
        hop = b.idp_hop(start)
        p = urllib.parse.urlsplit(hop.header("Location"))
        j = b.app("GET", p.path + "?" + p.query, headers={"Accept": "application/json"})
        self.assertEqual(j.status, 400)
        self.assertNotIn("IDP-ERROR-TEXT", j.everything())
        self.assertIn("error", j.json())

    def idp_token_calls(self):
        return len([1 for path, _ in self.idp.requests if path == "/token"])


class TestNextRedirect(LoginCase):
    HOSTILE = (
        "//evil.example/x",
        "///evil.example",
        "https://evil.example/",
        "http://evil.example",
        "/\\evil.example",
        "\\\\evil.example",
        "javascript:alert(1)",
        "evil.example",
        "",
        "/ok\r\nSet-Cookie: pwn=1",
        "/ok\nLocation: https://evil.example",
        "/ok\x00",
        "/ok path",
        "/caf\u00e9",
        "/" + "a" * 600,
    )

    def setUp(self):
        super().setUp()
        self.idp_user("sub-n", "n@example.com")

    def test_hostile_next_values_fall_back_to_root(self):
        for value in self.HOSTILE:
            with self.subTest(next=value[:40]):
                b = self.browser()
                r = b.login("sub-n", next_path=value)
                self.assertEqual((r.status, r.header("Location")), (302, "/"))

    def test_good_next_values_are_kept(self):
        for value in ("/", "/?board=alpha&tab=agents", "/some/page?x=1#frag", "/a%20b"):
            with self.subTest(next=value):
                r = self.browser().login("sub-n", next_path=value)
                self.assertEqual(r.header("Location"), value)

    def test_safe_next_directly(self):
        self.assertEqual(auth_routes.safe_next(None), "/")
        self.assertEqual(auth_routes.safe_next(["/x"]), "/")
        self.assertEqual(auth_routes.safe_next("/" + "a" * 511), "/" + "a" * 511)
        self.assertEqual(auth_routes.safe_next("/" + "a" * 512), "/")

    def test_next_is_stored_server_side_not_taken_from_the_callback(self):
        b = self.browser()
        self.idp.sub = "sub-n"
        start = b.start_login(next_path="/safe")
        hop = b.idp_hop(start)
        loc = hop.header("Location") + "&next=https://evil.example"
        hop.headers = [("Location", loc)]
        r = b.callback(hop)
        self.assertEqual((r.status, r.header("Location")), (302, "/safe"), r.text)


class TestAccountLinking(LoginCase):
    def test_unverified_email_does_not_link_to_an_existing_user(self):
        self.idp_user("sub-x", "editor@example.com", verified=False)  # claim says unverified
        self.trust_verified_claim()
        b = self.browser()
        self.assertEqual(b.login("sub-x").status, 302)
        me = b.me().json()
        self.assertNotEqual(me["user"]["id"], self.users["editor"]["id"])
        # a fresh account has no memberships: its board map is empty until invited
        self.assertEqual(me["boards"], {})
        self.assertEqual(me["user"]["email"], "")
        self.assertEqual(identity.get_user(self.users["editor"]["id"])["email"], "editor@example.com")

    def test_default_policy_without_a_verification_setting_never_links_by_email(self):
        self.idp_user(
            "sub-d", "editor@example.com", verified=True
        )  # the IdP says verified, we were not told to believe it
        b = self.browser()
        self.assertEqual(b.login("sub-d").status, 302)
        me = b.me().json()
        self.assertNotEqual(me["user"]["id"], self.users["editor"]["id"])
        self.assertEqual(me["boards"], {})

    def test_verified_email_links_and_inherits_memberships_but_never_owner(self):
        self.idp_user("sub-v", "editor@example.com", verified=True)
        self.trust_verified_claim()
        b = self.browser()
        self.assertEqual(b.login("sub-v").status, 302)
        me = b.me().json()
        self.assertEqual(me["user"]["id"], self.users["editor"]["id"])
        self.assertEqual(set(me["boards"].values()), {"admin"})
        self.assertFalse(me["is_owner"])
        self.assertEqual(
            self.sql("SELECT count(*) AS n FROM auth_identities WHERE user_id=%s", (self.users["editor"]["id"],))[0][
                "n"
            ],
            2,
        )

    def test_trust_email_policy_links_without_a_claim(self):
        self.idp.users["sub-t"] = {"email": "viewer@example.com", "name": "V"}  # no email_verified claim at all
        self.set_env(KANBAN_OAUTH_ACME_TRUST_EMAIL="true")
        b = self.browser()
        b.login("sub-t")
        self.assertEqual(b.me().json()["user"]["id"], self.users["viewer"]["id"])

    def test_claim_email_verified_can_name_a_custom_claim(self):
        self.idp.users["sub-c"] = {"email": "viewer@example.com", "mail_ok": "true"}
        self.set_env(KANBAN_OAUTH_ACME_CLAIM_EMAIL_VERIFIED="mail_ok")
        b = self.browser()
        b.login("sub-c")
        self.assertEqual(b.me().json()["user"]["id"], self.users["viewer"]["id"])

    def test_verified_email_in_owners_config_makes_an_owner_only_when_verified(self):
        self.set_env(KANBAN_AUTH_OWNERS="boss@example.com")
        self.idp_user("sub-b", "boss@example.com", verified=True)
        b = self.browser()
        b.login("sub-b")
        self.assertFalse(b.me().json()["is_owner"], "default policy: email not verified, no owner")
        self.trust_verified_claim()
        b2 = self.browser()
        b2.login("sub-b")
        self.assertTrue(b2.me().json()["is_owner"])

    def test_only_a_login_that_proves_the_address_makes_a_super_admin(self):
        self.set_env(KANBAN_AUTH_SUPER_ADMINS="boss@example.com", KANBAN_AUTH_OWNERS="boss@example.com")
        self.trust_verified_claim()
        self.idp_user("sub-b", "boss@example.com", verified=True)
        b = self.browser()
        b.login("sub-b")
        me = b.me().json()
        self.assertEqual((me["super_admin"], me["is_owner"]), (True, True))
        self.sql("UPDATE users SET is_owner=FALSE")
        # the provider no longer vouches for the address the account still has
        for address, verified in (("boss@example.com", False), ("other@example.com", False), ("", False)):
            with self.subTest(address=address):
                self.idp_user("sub-b", address, verified=verified)
                again = self.browser()
                again.login("sub-b")
                me = again.me().json()
                self.assertEqual(me["user"]["email"], "boss@example.com")
                self.assertEqual((me["super_admin"], me["is_owner"]), (False, False))

    def test_disabled_user_cannot_log_in(self):
        self.idp_user("sub-dis", "editor@example.com", verified=True)
        self.trust_verified_claim()
        b = self.browser()
        self.assertEqual(b.login("sub-dis").status, 302)
        identity.set_disabled(self.users["editor"]["id"])
        self.assertEqual(b.me().status, 401, "the live session of a disabled user stops working")
        b2 = self.browser()
        r = b2.login("sub-dis")
        self.assertEqual(r.status, 403)
        self.assertIsNone(r.cookie("ak_session"))
        self.assertEqual(b2.me().status, 401)

    def test_same_subject_logs_in_again_as_the_same_user(self):
        self.idp_user("sub-same", "same@example.com")
        a, b = self.browser(), self.browser()
        a.login("sub-same")
        b.login("sub-same")
        self.assertEqual(a.me().json()["user"]["id"], b.me().json()["user"]["id"])

    def test_another_subject_of_the_same_issuer_cannot_take_over_an_account_by_email(self):
        self.idp_user("sub-1", "shared@example.com", verified=True)
        self.idp_user("sub-2", "shared@example.com", verified=True)  # e.g. the address was recycled at the IdP
        self.trust_verified_claim()
        a, b = self.browser(), self.browser()
        a.login("sub-1")
        b.login("sub-2")
        ua, ub = a.me().json()["user"], b.me().json()["user"]
        self.assertNotEqual(ua["id"], ub["id"])
        self.assertEqual((ua["email"], ub["email"]), ("shared@example.com", ""))


class TestInvites(LoginCase):
    def setUp(self):
        super().setUp()
        self.trust_verified_claim()
        for key in ("admin", "editor", "viewer", "outsider"):
            self.idp_user(f"sub-{key}", f"{key}@example.com")
        self.admin = self.browser()
        self.admin.login("sub-admin")
        self.assertIn("alpha", self.admin.me().json()["boards"])

    def invite(self, b, email, board="alpha"):
        return b.app("POST", f"/api/boards/{board}/invites", body={"email": email})

    def test_invite_then_first_verified_login_claims_the_membership(self):
        r = self.invite(self.admin, "Newbie@Example.com")
        self.assertEqual(r.status, 200, r.text)
        out = r.json()
        self.assertEqual((out["role"], out["pending"], out["email"]), ("admin", True, "Newbie@Example.com"))
        members = self.admin.app("GET", "/api/boards/alpha/members").json()["members"]
        self.assertIn(out["user_id"], [m["user_id"] for m in members])
        self.idp_user("sub-newbie", "newbie@example.com")
        nb = self.browser()
        nb.login("sub-newbie")
        me = nb.me().json()
        self.assertEqual(me["user"]["id"], out["user_id"], "the placeholder user was claimed, not duplicated")
        self.assertEqual(set(me["boards"].values()), {"admin"})
        again = self.invite(self.admin, "newbie@example.com").json()
        self.assertEqual((again["user_id"], again["pending"], again["role"]), (out["user_id"], False, "admin"))

    def test_invite_is_not_claimed_by_an_unverified_email(self):
        out = self.invite(self.admin, "squat@example.com").json()
        self.idp.users["sub-squat"] = {"email": "squat@example.com", "email_verified": False}
        s = self.browser()
        s.login("sub-squat")
        me = s.me().json()
        self.assertNotEqual(me["user"]["id"], out["user_id"])
        self.assertEqual(me["boards"], {})  # unclaimed invite: no memberships yet

    def test_existing_user_is_added_directly(self):
        out = self.invite(self.admin, "outsider@example.com").json()
        self.assertEqual(out["user_id"], self.users["outsider"]["id"])
        self.assertEqual(
            self.sql("SELECT count(*) AS n FROM users WHERE lower(email)='outsider@example.com'")[0]["n"], 1
        )

    def test_any_signed_in_member_may_invite(self):
        before = self.sql("SELECT count(*) AS n FROM users")[0]["n"]
        editor, outsider = self.browser(), self.browser()
        editor.login("sub-editor")
        outsider.login("sub-outsider")
        self.assertEqual(self.invite(editor, "x@example.com").status, 200)
        # outsider is a member of beta only: invites work there, alpha stays hidden
        self.assertEqual(self.invite(outsider, "y@example.com").status, 404)
        self.assertEqual(self.invite(outsider, "y@example.com", board="beta").status, 200)
        self.assertEqual(self.invite(self.browser(), "z@example.com").status, 401)
        self.assertEqual(self.sql("SELECT count(*) AS n FROM users")[0]["n"], before + 2)

    def test_invite_validation(self):
        # membership is flat (2026-10-22): a role is not part of the invite any more
        self.assertEqual(
            self.admin.app("POST", "/api/boards/alpha/invites", body={"email": "a@example.com", "role": "root"}).status,
            400,
        )
        self.assertEqual(self.invite(self.admin, "not-an-email").status, 400)
        self.assertEqual(self.invite(self.admin, "a b@example.com").status, 400)
        self.assertEqual(self.invite(self.admin, "a@example.com", board="nope").status, 404)
        self.assertEqual(
            self.admin.app("POST", "/api/boards/alpha/invites", body={"email": "a@example.com"}).status, 200
        )
        self.assertEqual(
            self.admin.app(
                "POST", "/api/boards/alpha/invites", body="email=a", ctype="application/x-www-form-urlencoded"
            ).status,
            415,
        )
        self.assertEqual(self.admin.app("GET", "/api/boards/alpha/invites").status, 404)
        self.assertEqual(
            self.sql("SELECT count(*) AS n FROM users WHERE email IN ('a@example.com','not-an-email')")[0]["n"], 1
        )

    def test_invite_to_a_disabled_user_is_refused(self):
        identity.set_disabled(self.users["outsider"]["id"])
        self.assertEqual(self.invite(self.admin, "outsider@example.com").status, 400)


class TestLogout(LoginCase):
    def setUp(self):
        super().setUp()
        self.idp_user("sub-l", "l@example.com")

    def test_logout_returns_the_idp_end_session_url(self):
        b = self.browser()
        b.login("sub-l")
        out = b.app("POST", "/auth/logout", body={}).json()
        u = urllib.parse.urlsplit(out["logout_url"])
        self.assertEqual(f"{u.scheme}://{u.netloc}{u.path}", self.idp.base + "/logout")
        q = urllib.parse.parse_qs(u.query)
        self.assertEqual(q["client_id"], [self.idp.client_id])
        self.assertEqual(q["post_logout_redirect_uri"], [self.public_url + "/"])

    def test_logout_url_is_null_without_logout_configured_or_without_a_session(self):
        self.set_env(KANBAN_OAUTH_ACME_LOGOUT_URL="")
        self.write_config("")
        b = self.browser()
        b.login("sub-l")
        self.assertIsNone(b.app("POST", "/auth/logout", body={}).json()["logout_url"])
        r = self.browser().app("POST", "/auth/logout", body={})
        self.assertEqual((r.status, r.json()), (200, {"ok": True, "logout_url": None}))

    def test_logout_post_is_protected_like_every_write(self):
        b = self.browser()
        b.login("sub-l")
        self.assertEqual(b.app("POST", "/auth/logout", body="", ctype="text/plain").status, 415)
        self.assertEqual(b.app("POST", "/auth/logout", body={}, headers={"Origin": "https://evil.example"}).status, 403)
        self.assertEqual(b.app("POST", "/auth/logout", body={}, headers={"Sec-Fetch-Site": "cross-site"}).status, 403)
        self.assertEqual(b.me().status, 200, "none of the rejected attempts ended the session")
        self.assertEqual(b.app("GET", "/auth/logout").status, 404, "logout is POST only")

    def test_other_sessions_of_the_user_survive_a_logout(self):
        a, b = self.browser(), self.browser()
        a.login("sub-l")
        b.login("sub-l")
        a.app("POST", "/auth/logout", body={})
        self.assertEqual(b.me().status, 200)


class TestProviderConfig(LoginCase):
    def test_providers_list_exposes_only_name_and_label(self):
        self.set_env(KANBAN_OAUTH_ACME_LABEL="Acme IAM")
        r = self.browser().app("GET", "/auth/providers")
        self.assertEqual((r.status, r.json()), (200, [{"name": "acme", "label": "Acme IAM"}]))
        self.assertNotIn(self.idp.client_secret, r.everything())
        self.assertNotIn(self.idp.client_id, r.everything())

    def test_second_provider_from_config_needs_no_code_change(self):
        idp2 = FakeIdP(client_id="second-client").start()
        self.addCleanup(idp2.stop)
        idp2.users["fx-1"] = {"email": "fx@example.com", "email_verified": True, "name": "Fx User"}
        idp2.sub = "fx-1"
        self.write_config(
            idp2.toml("second", label="Second SSO", claim_email_verified=True, scopes=["openid", "profile", "email"])
        )
        b = self.browser()
        listed = b.app("GET", "/auth/providers").json()
        self.assertEqual(sorted((p["name"], p["label"]) for p in listed), [("acme", "acme"), ("second", "Second SSO")])
        self.assertEqual(b.start_login().status, 404, "with two providers ?provider= is required")
        r = b.login(provider="second", idp=idp2)
        self.assertEqual(r.status, 302)
        me = b.me().json()
        self.assertEqual(me["user"]["name"], "Fx User")
        self.assertEqual(me["user"]["email"], "fx@example.com", "claim_email_verified = true in the TOML table")
        row = self.sql("SELECT provider, issuer FROM auth_identities WHERE subject='fx-1'")[0]
        self.assertEqual((row["provider"], row["issuer"]), ("second", idp2.base))
        out = b.app("POST", "/auth/logout", body={}).json()
        self.assertIsNone(out["logout_url"], "second has no logout_url configured")
        # acme keeps working next to it
        self.idp_user("sub-p", "p@example.com")
        self.assertEqual(self.browser().login("sub-p", provider="acme").status, 302)

    def test_env_overrides_the_toml_secret_and_id(self):
        self.set_env(KANBAN_OAUTH_ACME_CLIENT_SECRET="x" * 12)
        self.write_config(self.idp.toml("acme"))  # TOML carries the right secret, env overrides it
        self.idp_user("sub-o", "o@example.com")
        r = self.browser().login("sub-o")
        self.assertEqual(r.status, 502, "the env secret wins, so the IdP rejects the client")

    def test_incomplete_or_insecure_providers_are_not_offered(self):
        self.set_env(KANBAN_OAUTH_ACME_CLIENT_SECRET="")
        self.assertEqual(oidc.providers(), {})
        self.assertEqual(self.browser().start_login().status, 404)
        self.write_config(self.idp.toml("remote", authorize_url="http://idp.example.test/authorize"))
        self.assertNotIn("remote", oidc.providers(), "plain http to a non-loopback IdP would leak the secret")

    def test_a_provider_declared_only_through_env_is_discovered(self):
        self.set_env(**{k.replace("ACME", "OTHER_IDP"): v for k, v in self.idp.provider_env().items()})
        self.assertIn("other_idp", oidc.providers())

    def test_scopes_default_and_override(self):
        self.assertEqual(oidc.providers()["acme"].scopes, "openid profile email")
        self.set_env(KANBAN_OAUTH_ACME_SCOPES="openid email roles")
        self.assertEqual(oidc.providers()["acme"].scopes, "openid email roles")

    def test_claim_name_overrides(self):
        self.idp.users["sub-cn"] = {"mail": "cn@example.com", "full_name": "Custom Name", "ok": True}
        self.set_env(
            KANBAN_OAUTH_ACME_CLAIM_EMAIL="mail",
            KANBAN_OAUTH_ACME_CLAIM_NAME="full_name",
            KANBAN_OAUTH_ACME_CLAIM_EMAIL_VERIFIED="ok",
        )
        b = self.browser()
        b.login("sub-cn")
        u = b.me().json()["user"]
        self.assertEqual((u["name"], u["email"]), ("Custom Name", "cn@example.com"))

    def test_routes_are_classified(self):
        for path in ("/auth/providers", "/auth/login", "/auth/callback"):
            self.assertEqual(server.route_class("GET", path), "exempt")
        self.assertEqual(server.route_class("POST", "/auth/logout"), "exempt")
        self.assertEqual(server.route_class("POST", "/api/boards/alpha/invites"), "admin")


class TestSecretsStayOut(LoginCase):
    def test_no_secret_reaches_logs_or_any_response(self):
        self.trust_verified_claim()
        self.idp_user("sub-ok", "ok@example.com")
        good, bad = self.browser(), self.browser()
        good.login("sub-ok")
        good.app("POST", "/auth/logout", body={})
        # failures of every kind, so their log lines and pages are covered too
        self.idp.corrupt_challenge = True
        bad.login("sub-ok")
        self.idp.corrupt_challenge = False
        self.idp.deny_with = "access_denied"
        bad.login("sub-ok")
        self.idp.deny_with = None
        self.idp.token_status = 500
        bad.login("sub-ok")
        self.idp.token_status = None
        self.set_env(KANBAN_PUBLIC_URL="")
        bad.start_login()

        responses = good.seen + bad.seen
        cookie_values = {
            c.partition("=")[2].partition(";")[0] for r in responses for c in r.set_cookies() if "Max-Age=0" not in c
        }
        self.assertGreaterEqual(len(cookie_values), 2)  # a session id and flow binders
        tokens = list(self.idp.tokens)
        verifiers = [p["code_verifier"] for path, p in self.idp.requests if path == "/token"]
        codes = [p["code"] for path, p in self.idp.requests if path == "/token"]
        states = [p["state"] for p in self.idp.authorize_params]
        nonces = [p["nonce"] for p in self.idp.authorize_params]
        self.assertTrue(tokens and verifiers and codes and states and nonces)
        logs = self.logs.text()
        self.assertIn("login ok", logs, "the success is logged, without secrets")
        self.assertIn("reason=", logs, "the failures are logged by fixed reason code")
        for secret in (self.idp.client_secret, *tokens, *verifiers, *codes, *states, *nonces, *cookie_values):
            self.assertNotIn(secret, logs)
        # responses: tokens, the client secret, codes and verifiers are never sent to the browser
        for r in responses:
            blob = r.everything()
            for secret in (self.idp.client_secret, *tokens, *verifiers, *codes):
                self.assertNotIn(secret, blob)

    def test_provider_repr_hides_the_secret(self):
        self.assertNotIn(self.idp.client_secret, repr(oidc.providers()["acme"]))

    def test_profile_requires_a_subject(self):
        prov = oidc.providers()["acme"]
        for claims in ({}, {"sub": ""}, {"sub": None}, {"sub": True}, {"sub": "x" * 300}, [], "x"):
            with self.assertRaises(oidc.LoginError, msg=repr(claims)):
                prov.profile(claims)
        self.assertEqual(prov.profile({"sub": 42, "email": "a@b.co"})[:2], ("42", "a@b.co"))

    def test_idp_call_does_not_use_the_python_urllib_user_agent(self):
        captured = {}

        class _Resp:
            def read(self, n):
                return b'{"access_token":"tok","token_type":"bearer"}'

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        class _Opener:
            def open(self, req, timeout=None):
                captured["ua"] = req.get_header("User-agent")
                return _Resp()

        orig = oidc._opener
        oidc._opener = _Opener()
        try:
            prov = oidc.providers()["acme"]
            token = oidc.exchange_code(prov, "c", "v", "https://kanban.example.com/auth/callback")
        finally:
            oidc._opener = orig
        self.assertEqual(token, "tok")
        self.assertEqual(captured["ua"], "agent-kanban")

    def test_userinfo_envelope_is_unwrapped(self):
        wrapped = {
            "status": "Success",
            "message": "Success",
            "data": {"sub": "user-1", "email": "a@b.co", "email_verified": True, "name": "A"},
            "_metadata": {},
        }
        claims = oidc._userinfo_claims(wrapped)
        prov = oidc.providers()["acme"]
        self.assertEqual(prov.profile(claims)[:2], ("user-1", "a@b.co"))
        flat = {"sub": "user-2", "email": "c@d.co"}
        self.assertIs(oidc._userinfo_claims(flat), flat)


class TestIdentityUnits(TempDBTestCase):
    def test_valid_email(self):
        for ok in ("a@b.co", "first.last+tag@sub.example.com"):
            self.assertTrue(identity.valid_email(ok), ok)
        for bad in ("", "a", "a@b", "@b.co", "a@.co", "a@b.", "a b@c.de", "a@b.c\n", "a@b.c" + "x" * 300, None, 5):
            self.assertFalse(identity.valid_email(bad), bad)

    def test_invite_user_is_idempotent_and_case_insensitive(self):
        a = identity.invite_user("  Bob@Example.com ")
        b = identity.invite_user("bob@example.com")
        self.assertEqual((a["id"], a["email"]), (b["id"], "Bob@Example.com"))
        with self.assertRaises(ValueError):
            identity.invite_user("nope")
