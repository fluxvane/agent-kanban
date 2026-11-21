"""OAuth 2.1 authorization server for MCP and the CLI: discovery, dynamic client registration, the
authorize → consent → token dance, refresh rotation and the 401 challenge, against a real server on port 0.
The signed-in browser is a session cookie from the AuthzCase world (sign-in itself is tested in test_login)."""

import base64
import hashlib
import json
import os
import secrets
import urllib.parse
from unittest import mock

from agent_kanban.auth import authz, oauth, sessions, tokens
from tests.test_login import LoginCase, raw_request

CB = "http://127.0.0.1:8976/callback"


def pkce():
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


class OAuthCase(LoginCase):
    def setUp(self):
        super().setUp()
        # KANBAN_PUBLIC_URL is loopback http here, so the server reads the plain cookie name
        plain = sessions.cookie_name(False)
        self.cookies = {n: plain + "=" + c.split("=", 1)[1] for n, c in self.cookies.items()}

    def req(self, method, path, body=None, headers=None, ctype="application/json"):
        h = dict(headers or {})
        data = None
        if body is not None:
            if isinstance(body, (dict, list)) and ctype == "application/json":
                data = json.dumps(body).encode()
            elif isinstance(body, dict):
                data = urllib.parse.urlencode(body).encode()
            else:
                data = body
            h["Content-Type"] = ctype
            h["Content-Length"] = str(len(data))
        return raw_request(self.web.port, method, path, h, data)

    def register(self, redirect_uris=(CB,), name="Claude Code (kanban)"):
        r = self.req("POST", "/oauth/register", {"client_name": name, "redirect_uris": list(redirect_uris)})
        return r

    def client(self, **kw):
        r = self.register(**kw)
        self.assertEqual(r.status, 201, r.text)
        return r.json()["client_id"]

    def authorize_url(self, client_id, challenge, redirect_uri=CB, state="st-123", **extra):
        q = {
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "state": state,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "resource": self.public_url + "/mcp",
            **extra,
        }
        return "/oauth/authorize?" + urllib.parse.urlencode(q)

    def consent(self, user, req, decision="allow", role="worker"):
        return self.req(
            "POST",
            "/oauth/consent",
            {"req": req, "decision": decision, "role": role},
            {"Cookie": self.cookies[user], "Origin": self.public_url},
        )

    def code_for(self, user="editor", role="worker", client_id=None, state="st-123"):
        """register (unless given) → authorize → consent; returns (client_id, verifier, code)."""
        client_id = client_id or self.client()
        verifier, challenge = pkce()
        r = self.req(
            "GET", self.authorize_url(client_id, challenge, state=state), headers={"Cookie": self.cookies[user]}
        )
        self.assertEqual(r.status, 302, r.text)
        loc = urllib.parse.urlsplit(r.header("Location"))
        self.assertEqual(loc.path, "/oauth/consent")
        req = urllib.parse.parse_qs(loc.query)["req"][0]
        page = self.req("GET", "/oauth/consent?req=" + req, headers={"Cookie": self.cookies[user]})
        self.assertEqual(page.status, 200, page.text)
        r = self.consent(user, req, role=role)
        self.assertEqual(r.status, 200, r.text)
        back = urllib.parse.urlsplit(r.json()["redirect"])
        self.assertEqual(f"{back.scheme}://{back.netloc}{back.path}", CB)
        q = urllib.parse.parse_qs(back.query)
        self.assertEqual(q["state"], [state])
        self.assertEqual(q["iss"], [self.public_url])
        return client_id, verifier, q["code"][0]

    def token(self, **form):
        return self.req("POST", "/oauth/token", form, ctype="application/x-www-form-urlencoded")

    def exchange(self, client_id, verifier, code, redirect_uri=CB):
        return self.token(
            grant_type="authorization_code",
            code=code,
            redirect_uri=redirect_uri,
            client_id=client_id,
            code_verifier=verifier,
        )

    def tokens_for(self, user="editor", role="worker"):
        client_id, verifier, code = self.code_for(user, role)
        r = self.exchange(client_id, verifier, code)
        self.assertEqual(r.status, 200, r.text)
        return client_id, r.json()

    def mcp(self, access_token, method="tools/list", board="alpha"):
        headers = {"Authorization": f"Bearer {access_token}", "X-Kanban-Board": board, "Accept": "application/json"}
        return self.req("POST", "/mcp", {"jsonrpc": "2.0", "id": 1, "method": method}, headers)


class TestDiscovery(OAuthCase):
    def test_protected_resource_and_authorization_server_metadata(self):
        for path, resource in (
            ("/.well-known/oauth-protected-resource/mcp", self.public_url + "/mcp"),
            ("/.well-known/oauth-protected-resource", self.public_url),
        ):
            r = self.req("GET", path)
            self.assertEqual(r.status, 200, r.text)
            meta = r.json()
            self.assertEqual(meta["resource"], resource)
            self.assertEqual(meta["authorization_servers"], [self.public_url])
            self.assertEqual(meta["bearer_methods_supported"], ["header"])
        for path in ("/.well-known/oauth-authorization-server", "/.well-known/openid-configuration"):
            r = self.req("GET", path)
            self.assertEqual(r.status, 200, r.text)
            meta = r.json()
            self.assertEqual(meta["issuer"], self.public_url)
            self.assertEqual(meta["authorization_endpoint"], self.public_url + "/oauth/authorize")
            self.assertEqual(meta["token_endpoint"], self.public_url + "/oauth/token")
            self.assertEqual(meta["registration_endpoint"], self.public_url + "/oauth/register")
            self.assertEqual(meta["code_challenge_methods_supported"], ["S256"])
            self.assertEqual(meta["token_endpoint_auth_methods_supported"], ["none"])
            self.assertEqual(set(meta["grant_types_supported"]), {"authorization_code", "refresh_token"})

    def test_mcp_and_rpc_401_point_at_the_metadata(self):
        want = f'Bearer resource_metadata="{self.public_url}/.well-known/oauth-protected-resource/mcp"'
        for path in ("/mcp", "/api/rpc"):
            with self.subTest(path=path):
                r = self.req("POST", path, {"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
                self.assertEqual(r.status, 401, r.text)
                self.assertEqual(r.header("WWW-Authenticate"), want)
                bad = self.req("POST", path, {}, {"Authorization": "Bearer akt_" + "x" * 32})
                self.assertEqual(bad.status, 401)
                self.assertIn('error="invalid_token"', bad.header("WWW-Authenticate"))

    def test_off_without_required_auth(self):
        self.set_env(KANBAN_AUTH="off")
        for path in ("/.well-known/oauth-authorization-server", "/.well-known/oauth-protected-resource/mcp"):
            self.assertEqual(self.req("GET", path).status, 404, path)
        self.assertEqual(self.register().status, 404)


class TestRegistration(OAuthCase):
    def test_loopback_and_allowlisted_https_redirects_only(self):
        ok = (
            ["http://127.0.0.1:8976/callback"],
            ["http://localhost:51234/callback"],
            ["http://[::1]:5000/cb"],
            ["https://claude.ai/api/mcp/auth_callback"],
            ["https://www.cursor.com/agents/mcp/oauth/callback"],
            ["https://api.devin.ai/mcp/oauth/callback"],
            ["http://127.0.0.1:8787/callback", "https://www.cursor.com/agents/mcp/oauth/callback"],
        )
        for uris in ok:
            with self.subTest(uris=uris):
                r = self.register(redirect_uris=uris)
                self.assertEqual(r.status, 201, r.text)
                body = r.json()
                self.assertTrue(body["client_id"].startswith("akc_"))
                self.assertEqual(body["redirect_uris"], uris)
                self.assertEqual(body["token_endpoint_auth_method"], "none")
                self.assertNotIn("client_secret", body)
        bad = (
            [],
            ["https://evil.example/cb"],
            ["http://evil.example/cb"],
            ["http://www.cursor.com/agents/mcp/oauth/callback"],
            ["https://cursor.com.evil.example/cb"],
            ["http://127.0.0.1:8787/callback", "https://evil.example/cb"],
            ["http://127.0.0.1.evil.example/cb"],
            ["javascript:alert(1)"],
            ["http://127.0.0.1:8976/cb#frag"],
            ["x" * 3000],
            "http://127.0.0.1/cb",
        )
        for uris in bad:
            with self.subTest(uris=uris):
                r = self.req("POST", "/oauth/register", {"client_name": "x", "redirect_uris": uris})
                self.assertEqual(r.status, 400, r.text)
                self.assertEqual(r.json()["error"], "invalid_redirect_uri")

    def test_extra_redirect_hosts_come_from_config(self):
        self.set_env(KANBAN_OAUTH_REDIRECT_HOSTS="tools.example.com")
        self.assertEqual(self.register(redirect_uris=["https://tools.example.com/cb"]).status, 201)
        self.assertEqual(self.register(redirect_uris=["https://claude.ai/api/mcp/auth_callback"]).status, 400)

    def test_client_name_is_bounded_text(self):
        r = self.register(name="x" * 500)
        self.assertEqual(r.status, 201)
        self.assertLessEqual(len(r.json()["client_name"]), 100)


class TestAuthorizeFlow(OAuthCase):
    def test_full_flow_reaches_mcp_as_the_user_with_the_chosen_role(self):
        _, tok = self.tokens_for("editor", "worker")
        self.assertEqual(tok["token_type"], "Bearer")
        self.assertEqual(tok["expires_in"], oauth.ACCESS_TTL_SECS)
        self.assertTrue(tok["access_token"].startswith("akt_"))
        self.assertTrue(tok["refresh_token"].startswith("akr_"))
        r = self.mcp(tok["access_token"])
        self.assertEqual(r.status, 200, r.text)
        self.assertIn("kanban_list", r.text)
        p = authz.authenticate(authorization="Bearer " + tok["access_token"])
        self.assertEqual((p.kind, p.user_id, p.token_role), ("token", self.users["editor"]["id"], "worker"))

    def test_signed_out_browser_goes_through_login_and_comes_back(self):
        client_id = self.client()
        _, challenge = pkce()
        r = self.req("GET", self.authorize_url(client_id, challenge))
        self.assertEqual(r.status, 302)
        consent = r.header("Location")
        page = self.req("GET", urllib.parse.urlsplit(consent).path + "?" + urllib.parse.urlsplit(consent).query)
        self.assertEqual(page.status, 302)
        login = urllib.parse.urlsplit(page.header("Location"))
        self.assertEqual(login.path, "/auth/login")
        nxt = urllib.parse.parse_qs(login.query)["next"][0]
        self.assertTrue(nxt.startswith("/oauth/consent?req="), nxt)

    def test_consent_page_names_the_client_and_where_the_code_goes(self):
        client_id = self.client(name="Evil <script>alert(1)</script>")
        _, challenge = pkce()
        r = self.req("GET", self.authorize_url(client_id, challenge), headers={"Cookie": self.cookies["editor"]})
        page = self.req("GET", r.header("Location"), headers={"Cookie": self.cookies["editor"]})
        self.assertEqual(page.status, 200)
        self.assertIn("text/html", page.header("Content-Type"))
        self.assertIn("script-src 'self'", page.header("Content-Security-Policy"))
        self.assertEqual(page.header("X-Frame-Options"), "DENY")
        self.assertIn("127.0.0.1:8976", page.text)
        self.assertIn("&lt;script&gt;", page.text)
        self.assertNotIn("<script>alert", page.text)

    def test_deny_returns_access_denied_to_the_client(self):
        client_id = self.client()
        _, challenge = pkce()
        r = self.req("GET", self.authorize_url(client_id, challenge), headers={"Cookie": self.cookies["editor"]})
        req = urllib.parse.parse_qs(urllib.parse.urlsplit(r.header("Location")).query)["req"][0]
        r = self.consent("editor", req, decision="deny")
        self.assertEqual(r.status, 200)
        q = urllib.parse.parse_qs(urllib.parse.urlsplit(r.json()["redirect"]).query)
        self.assertEqual((q["error"], q["state"]), (["access_denied"], ["st-123"]))
        self.assertEqual(self.consent("editor", req).status, 400)  # the request was used up

    def test_bad_client_or_redirect_never_redirects(self):
        client_id = self.client()
        _, challenge = pkce()
        for url in (
            self.authorize_url("akc_unknown", challenge),
            self.authorize_url(client_id, challenge, redirect_uri="http://127.0.0.1:8976/other"),
            self.authorize_url(client_id, challenge, redirect_uri="https://evil.example/cb"),
        ):
            with self.subTest(url=url):
                r = self.req("GET", url, headers={"Cookie": self.cookies["editor"]})
                self.assertEqual(r.status, 400, r.text)
                self.assertIsNone(r.header("Location"))

    def test_loopback_port_may_differ_from_the_registered_one(self):
        client_id = self.client()
        _, challenge = pkce()
        url = self.authorize_url(client_id, challenge, redirect_uri="http://127.0.0.1:40001/callback")
        r = self.req("GET", url, headers={"Cookie": self.cookies["editor"]})
        self.assertEqual(r.status, 302, r.text)

    def test_protocol_errors_go_back_to_the_client(self):
        client_id = self.client()
        _, challenge = pkce()
        cases = {
            "no pkce": {"code_challenge": ""},
            "plain pkce": {"code_challenge_method": "plain"},
            "token flow": {"response_type": "token"},
            "foreign resource": {"resource": "https://other.example/mcp"},
        }
        for name, extra in cases.items():
            with self.subTest(name):
                q = dict(urllib.parse.parse_qsl(self.authorize_url(client_id, challenge).split("?", 1)[1]))
                q.update(extra)
                r = self.req(
                    "GET", "/oauth/authorize?" + urllib.parse.urlencode(q), headers={"Cookie": self.cookies["editor"]}
                )
                self.assertEqual(r.status, 302, r.text)
                loc = urllib.parse.urlsplit(r.header("Location"))
                self.assertEqual(f"{loc.scheme}://{loc.netloc}{loc.path}", CB)
                err = urllib.parse.parse_qs(loc.query)
                self.assertIn(err["error"][0], ("invalid_request", "unsupported_response_type", "invalid_target"))
                self.assertEqual(err["state"], ["st-123"])

    def test_consent_needs_the_session_and_a_same_origin_request(self):
        client_id = self.client()
        _, challenge = pkce()
        r = self.req("GET", self.authorize_url(client_id, challenge), headers={"Cookie": self.cookies["editor"]})
        req = urllib.parse.parse_qs(urllib.parse.urlsplit(r.header("Location")).query)["req"][0]
        body = {"req": req, "decision": "allow", "role": "worker"}
        self.assertEqual(self.req("POST", "/oauth/consent", body).status, 401)
        cross = self.req(
            "POST", "/oauth/consent", body, {"Cookie": self.cookies["editor"], "Origin": "https://evil.example"}
        )
        self.assertEqual(cross.status, 403)
        form = self.req(
            "POST",
            "/oauth/consent",
            body,
            {"Cookie": self.cookies["editor"], "Origin": self.public_url},
            ctype="application/x-www-form-urlencoded",
        )
        self.assertEqual(form.status, 415)
        self.assertEqual(self.consent("editor", req).status, 200)  # none of the above used it up

    def test_orchestrator_needs_owner_or_board_admin(self):
        client_id = self.client()
        memberless = self.new_user("memberless")  # signed in, but belongs to no board
        self.cookies["memberless"] = f"{sessions.cookie_name(False)}={sessions.create(memberless['id'])}"
        for user, want in (("editor", 200), ("admin", 200), ("owner", 200)):
            with self.subTest(user=user):
                _, challenge = pkce()
                r = self.req("GET", self.authorize_url(client_id, challenge), headers={"Cookie": self.cookies[user]})
                req = urllib.parse.parse_qs(urllib.parse.urlsplit(r.header("Location")).query)["req"][0]
                self.assertEqual(self.consent(user, req, role="orchestrator").status, want)
        _, challenge = pkce()
        r = self.req("GET", self.authorize_url(client_id, challenge), headers={"Cookie": self.cookies["memberless"]})
        req = urllib.parse.parse_qs(urllib.parse.urlsplit(r.header("Location")).query)["req"][0]
        self.assertEqual(self.consent("memberless", req, role="orchestrator").status, 403)
        self.assertEqual(self.consent("memberless", req, role="worker").status, 200)
        _, tok = self.tokens_for("admin", "orchestrator")
        p = authz.authenticate(authorization="Bearer " + tok["access_token"])
        self.assertEqual(p.token_role, "worker")


class TestCrossSiteSignIn(OAuthCase):
    """The MCP host (claude.ai, Cursor) opens /oauth/authorize from its own site. A browser keeps
    `Sec-Fetch-Site: cross-site` on every hop of a redirect chain that started there, so the consent page and
    /auth/login (and the IdP's way back) arrive as cross-site navigations, not same-origin requests."""

    NAV = {"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document"}

    def test_a_browser_sent_from_another_site_signs_in_and_reaches_consent(self):
        client_id = self.client()
        _, challenge = pkce()
        b = self.browser()
        self.idp.sub = "sub-cross"
        r = b.app("GET", self.authorize_url(client_id, challenge), headers=self.NAV)
        self.assertEqual(r.status, 302, r.text)
        consent = r.header("Location")
        r = b.app("GET", consent, headers=self.NAV)
        self.assertEqual(r.status, 302, r.text)
        self.assertEqual(urllib.parse.urlsplit(r.header("Location")).path, "/auth/login")
        login = b.app("GET", r.header("Location"), headers=self.NAV)
        self.assertEqual(login.status, 302, login.text)
        back = b.callback(b.idp_hop(login), extra_headers=self.NAV)
        self.assertEqual((back.status, back.header("Location")), (302, consent))
        page = b.app("GET", consent, headers=self.NAV)
        self.assertEqual(page.status, 200, page.text)
        self.assertEqual(page.header("X-Frame-Options"), "DENY")
        req = urllib.parse.parse_qs(urllib.parse.urlsplit(consent).query)["req"][0]
        r = b.app(
            "POST",
            "/oauth/consent",
            {"req": req, "decision": "allow", "role": "worker"},
            {"Origin": self.public_url, "Sec-Fetch-Site": "same-origin"},
        )
        self.assertEqual(r.status, 200, r.text)
        self.assertTrue(r.json()["redirect"].startswith(CB + "?"))

    def test_only_a_top_level_navigation_to_consent_crosses_sites(self):
        client_id = self.client()
        _, challenge = pkce()
        cookie = {"Cookie": self.cookies["editor"]}
        r = self.req("GET", self.authorize_url(client_id, challenge), headers={**cookie, **self.NAV})
        consent = r.header("Location")
        req = urllib.parse.parse_qs(urllib.parse.urlsplit(consent).query)["req"][0]
        for name, extra in (("iframe", {"Sec-Fetch-Dest": "iframe"}), ("fetch", {"Sec-Fetch-Mode": "cors"})):
            with self.subTest(name):
                self.assertEqual(self.req("GET", consent, headers={**cookie, **self.NAV, **extra}).status, 403)
        body = {"req": req, "decision": "allow", "role": "worker"}
        post = self.req("POST", "/oauth/consent", body, {**cookie, **self.NAV, "Origin": self.public_url})
        self.assertEqual(post.status, 403)
        self.assertEqual(self.req("GET", consent, headers={**cookie, **self.NAV}).status, 200)


class TestTokenEndpoint(OAuthCase):
    def test_pkce_redirect_and_client_must_match(self):
        client_id, verifier, code = self.code_for()
        other = self.client()
        for name, kw in {
            "wrong verifier": {"code_verifier": pkce()[0]},
            "wrong redirect": {"redirect_uri": "http://127.0.0.1:8976/other"},
            "wrong client": {"client_id": other},
        }.items():
            with self.subTest(name):
                form = {
                    "grant_type": "authorization_code",
                    "code": code,
                    "redirect_uri": CB,
                    "client_id": client_id,
                    "code_verifier": verifier,
                    **kw,
                }
                r = self.token(**form)
                self.assertEqual(r.status, 400, r.text)
                self.assertEqual(r.json()["error"], "invalid_grant")
                client_id, verifier, code = self.code_for()  # a failed exchange used the code up

    def test_a_code_works_once_and_expires(self):
        client_id, verifier, code = self.code_for()
        self.assertEqual(self.exchange(client_id, verifier, code).status, 200)
        again = self.exchange(client_id, verifier, code)
        self.assertEqual((again.status, again.json()["error"]), (400, "invalid_grant"))
        clock = self.fake_clock()
        client_id, verifier, code = self.code_for()
        clock.advance(oauth.CODE_TTL_SECS + 1)
        self.assertEqual(self.exchange(client_id, verifier, code).json()["error"], "invalid_grant")

    def test_json_body_and_unknown_grant_type(self):
        r = self.req("POST", "/oauth/token", {"grant_type": "authorization_code"})
        self.assertEqual(r.status, 400)
        self.assertEqual(
            self.token(grant_type="password", username="a", password="b").json()["error"], "unsupported_grant_type"
        )

    def test_refresh_rotates_and_reuse_after_the_grace_window_revokes_everything(self):
        clock = self.fake_clock()
        client_id, first = self.tokens_for()
        r = self.token(grant_type="refresh_token", refresh_token=first["refresh_token"], client_id=client_id)
        self.assertEqual(r.status, 200, r.text)
        second = r.json()
        self.assertNotEqual(second["refresh_token"], first["refresh_token"])
        self.assertNotEqual(second["access_token"], first["access_token"])
        self.assertEqual(self.mcp(second["access_token"]).status, 200)
        # another process of the same client raced us with the old token: refused, nothing revoked
        r = self.token(grant_type="refresh_token", refresh_token=first["refresh_token"], client_id=client_id)
        self.assertEqual(r.json()["error"], "invalid_grant")
        self.assertEqual(self.mcp(second["access_token"]).status, 200)
        # the old token shows up again much later: it leaked, so the whole grant goes
        clock.advance(oauth.REUSE_GRACE_SECS + 1)
        r = self.token(grant_type="refresh_token", refresh_token=first["refresh_token"], client_id=client_id)
        self.assertEqual(r.json()["error"], "invalid_grant")
        tokens.clear_cache()
        authz.reset()
        self.assertEqual(self.mcp(second["access_token"]).status, 401)
        r = self.token(grant_type="refresh_token", refresh_token=second["refresh_token"], client_id=client_id)
        self.assertEqual(r.json()["error"], "invalid_grant")

    def test_access_token_expires_and_refresh_token_belongs_to_its_client(self):
        clock = self.fake_clock()
        client_id, tok = self.tokens_for()
        other = self.client()
        r = self.token(grant_type="refresh_token", refresh_token=tok["refresh_token"], client_id=other)
        self.assertEqual(r.json()["error"], "invalid_grant")
        clock.advance(oauth.ACCESS_TTL_SECS + 1)
        tokens.clear_cache()
        authz.reset()
        self.assertEqual(self.mcp(tok["access_token"]).status, 401)
        r = self.token(grant_type="refresh_token", refresh_token=tok["refresh_token"], client_id=client_id)
        self.assertEqual(r.status, 200, r.text)

    def test_disabled_user_cannot_refresh(self):
        from agent_kanban.auth import identity

        client_id, tok = self.tokens_for()
        identity.set_disabled(self.users["editor"]["id"])
        r = self.token(grant_type="refresh_token", refresh_token=tok["refresh_token"], client_id=client_id)
        self.assertEqual(r.json()["error"], "invalid_grant")

    def test_revoke_endpoint_ends_the_grant(self):
        client_id, tok = self.tokens_for()
        r = self.token(token=tok["refresh_token"], client_id=client_id)  # wrong path on purpose: not a grant
        self.assertEqual(r.status, 400)
        r = self.req(
            "POST",
            "/oauth/revoke",
            {"token": tok["refresh_token"], "client_id": client_id},
            ctype="application/x-www-form-urlencoded",
        )
        self.assertEqual(r.status, 200)
        tokens.clear_cache()
        authz.reset()
        self.assertEqual(self.mcp(tok["access_token"]).status, 401)
        r = self.token(grant_type="refresh_token", refresh_token=tok["refresh_token"], client_id=client_id)
        self.assertEqual(r.json()["error"], "invalid_grant")

    def test_no_secret_is_stored_in_clear(self):
        client_id, tok = self.tokens_for()
        dump = json.dumps(
            self.sql("SELECT * FROM oauth_grants")
            + self.sql("SELECT * FROM oauth_codes")
            + self.sql("SELECT * FROM api_tokens"),
            default=str,
        )
        for secret in (tok["access_token"], tok["refresh_token"]):
            self.assertNotIn(secret, dump)
            self.assertNotIn(secret[4:], dump)


class TestHousekeeping(OAuthCase):
    def test_oauth_access_tokens_stay_out_of_the_api_token_list(self):
        self.tokens_for("editor")
        names = [t["name"] for t in tokens.list_for_user(self.users["editor"]["id"])]
        self.assertNotIn(True, [n.startswith("OAuth") for n in names])

    def test_purge_drops_expired_rows(self):
        clock = self.fake_clock()
        self.tokens_for()
        self.code_for()
        clock.advance(oauth.GRANT_TTL_SECS + 2 * 86400)
        oauth.purge_expired()
        left = {
            t: self.sql(f"SELECT count(*) AS n FROM {t}")[0]["n"]
            for t in ("oauth_codes", "oauth_requests", "oauth_grants")
        }
        self.assertEqual(left, {"oauth_codes": 0, "oauth_requests": 0, "oauth_grants": 0})
        self.assertEqual(self.sql("SELECT count(*) AS n FROM api_tokens WHERE grant_id IS NOT NULL")[0]["n"], 0)

    def test_registration_is_capped(self):
        with mock.patch.object(oauth, "MAX_CLIENTS", 2):
            self.assertEqual(self.register().status, 201)
            self.assertEqual(self.register().status, 201)
            r = self.register()
        self.assertEqual(r.status, 429)

    def test_registration_and_authorize_count_against_the_per_ip_login_limit(self):
        self.set_env(KANBAN_LOGIN_MAX_PER_IP="2")
        client_id = self.client()
        _, challenge = pkce()
        self.assertEqual(self.req("GET", self.authorize_url(client_id, challenge)).status, 302)
        r = self.register()
        self.assertEqual(r.status, 429)
        self.assertTrue(r.header("Retry-After"))
        self.assertEqual(self.req("GET", self.authorize_url(client_id, challenge)).status, 429)

    def test_a_client_that_never_authorized_is_purged_after_a_day(self):
        clock = self.fake_clock()
        idle = self.client()
        used = self.client()
        _, challenge = pkce()
        self.req("GET", self.authorize_url(used, challenge))
        clock.advance(oauth.UNUSED_CLIENT_SECS + 1)
        oauth.purge_expired()
        self.assertIsNone(oauth.client(idle))
        self.assertIsNotNone(oauth.client(used))

    def test_public_url_is_required_for_a_non_loopback_host(self):
        os.environ.pop("KANBAN_PUBLIC_URL")
        r = self.req("GET", "/.well-known/oauth-authorization-server")
        self.assertEqual(r.json()["issuer"], f"http://127.0.0.1:{self.web.port}")


class TestConnectedApps(OAuthCase):
    def test_the_user_sees_and_revokes_their_grants(self):
        client_id, tok = self.tokens_for("editor")
        cookie = {"Cookie": self.cookies["editor"]}
        r = self.req("GET", "/api/oauth/grants", headers=cookie)
        self.assertEqual(r.status, 200, r.text)
        [g] = r.json()["grants"]
        self.assertEqual((g["client_name"], g["role"]), ("Claude Code (kanban)", "worker"))
        self.assertNotIn("refresh_hash", g)
        self.assertEqual(
            self.req("GET", "/api/oauth/grants", headers={"Cookie": self.cookies["admin"]}).json()["grants"], []
        )
        # someone else's grant answers like a missing one
        other = {"Cookie": self.cookies["admin"], "Origin": self.public_url}
        self.assertEqual(self.req("DELETE", f"/api/oauth/grants/{g['id']}", headers=other).status, 404)
        r = self.req("DELETE", f"/api/oauth/grants/{g['id']}", headers={**cookie, "Origin": self.public_url})
        self.assertEqual(r.status, 200, r.text)
        self.assertEqual(self.mcp(tok["access_token"]).status, 401)  # this replica forgot it at once
        r = self.token(grant_type="refresh_token", refresh_token=tok["refresh_token"], client_id=client_id)
        self.assertEqual(r.json()["error"], "invalid_grant")
        self.assertEqual(self.req("GET", "/api/oauth/grants", headers=cookie).json()["grants"], [])
        self.assertEqual(
            self.req("DELETE", f"/api/oauth/grants/{g['id']}", headers={**cookie, "Origin": self.public_url}).status,
            404,
        )

    def test_only_signed_in_browsers_manage_grants(self):
        _, tok = self.tokens_for("editor")
        self.assertEqual(self.req("GET", "/api/oauth/grants").status, 401)
        bearer = {"Authorization": "Bearer " + tok["access_token"]}
        self.assertEqual(self.req("GET", "/api/oauth/grants", headers=bearer).status, 403)
        self.assertEqual(self.req("DELETE", "/api/oauth/grants/1", headers=bearer).status, 403)
