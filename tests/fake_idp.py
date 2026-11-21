"""In-process fake OpenID/OAuth2 provider for the login tests (no network beyond loopback).

Mimics the parts of a typical OpenID provider the login uses: `/authorize` auto-approves the user
set in `idp.sub` and redirects back with a code, `/token` checks the client secret, the redirect URI
and the PKCE S256 verifier (single-use codes) and returns a fake OPAQUE access token (plus a junk
`id_token` that a correct client must ignore), `/userinfo` answers claims for that bearer token.

Run it standalone for a manual smoke test:  python -m tests.fake_idp PORT [email]
"""

import base64
import hashlib
import json
import secrets
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

CLIENT_ID = "ak-test-client"


def _s256(verifier):
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")


class FakeIdP:
    def __init__(self, client_id=CLIENT_ID, client_secret=None, port=0):
        self.client_id = client_id
        self.client_secret = client_secret or ("s3" + "cret-" + secrets.token_hex(12))  # assembled at runtime
        self.users = {}  # sub -> userinfo claims (dicts), without "sub"
        self.sub = None  # who the next /authorize approves
        self.deny_with = None  # str: redirect back with error=<this> (+ hostile error_description)
        self.corrupt_challenge = False  # remember a different challenge: the token call then fails PKCE
        self.token_status = None  # force /token to answer this HTTP status
        self.requests = []  # [(path, params)] seen by the IdP
        self.codes = {}  # code -> (challenge, redirect_uri, sub)
        self.tokens = {}  # access token -> sub
        self.authorize_params = []  # decoded query of every /authorize call
        self._srv = ThreadingHTTPServer(("127.0.0.1", port), self._handler())
        self._srv.daemon_threads = True
        self.port = self._srv.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self._srv.serve_forever, daemon=True)

    def provider_env(self, name="ACME"):
        """Env vars that configure a provider pointing here (the secret/id the way production passes them)."""
        p = f"KANBAN_OAUTH_{name}_"
        return {
            p + "ISSUER": self.base,
            p + "AUTHORIZE_URL": self.base + "/authorize",
            p + "TOKEN_URL": self.base + "/token",
            p + "USERINFO_URL": self.base + "/userinfo",
            p + "LOGOUT_URL": self.base + "/logout",
            p + "CLIENT_ID": self.client_id,
            p + "CLIENT_SECRET": self.client_secret,
        }

    def toml(self, name, **extra):
        """A `[auth.providers.<name>]` TOML table pointing here (secret left out: it comes from env)."""
        keys = {
            "issuer": self.base,
            "authorize_url": self.base + "/authorize",
            "token_url": self.base + "/token",
            "userinfo_url": self.base + "/userinfo",
            "client_id": self.client_id,
            "client_secret": self.client_secret,
            **extra,
        }
        lines = [f"[auth.providers.{name}]"]
        for k, v in keys.items():
            lines.append(f"{k} = {json.dumps(v)}")
        return "\n".join(lines) + "\n"

    def start(self):
        self._thread.start()
        return self

    def stop(self):
        self._srv.shutdown()
        self._srv.server_close()

    def _handler(self):
        idp = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, code, body=b"", headers=(), ctype="application/json"):
                b = body if isinstance(body, bytes) else json.dumps(body).encode()
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(b)))
                for k, v in headers:
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(b)

            def do_GET(self):
                u = urllib.parse.urlsplit(self.path)
                q = {k: v[0] for k, v in urllib.parse.parse_qs(u.query).items()}
                idp.requests.append((u.path, q))
                if u.path == "/authorize":
                    return self._authorize(q)
                if u.path == "/userinfo":
                    tok = (self.headers.get("Authorization") or "").removeprefix("Bearer ")
                    sub = idp.tokens.get(tok)
                    if sub is None:
                        return self._send(401, {"error": "invalid_token"})
                    return self._send(200, {"sub": sub, **idp.users.get(sub, {})})
                if u.path == "/logout":
                    return self._send(200, b"bye", ctype="text/plain")
                self._send(404, {})

            def _authorize(self, q):
                idp.authorize_params.append(q)
                redirect = q.get("redirect_uri", "")
                if (
                    q.get("response_type") != "code"
                    or q.get("client_id") != idp.client_id
                    or q.get("code_challenge_method") != "S256"  # OpenIddict: PKCE S256 only
                    or not q.get("code_challenge")
                    or not q.get("state")
                    or not redirect
                ):
                    return self._send(400, {"error": "invalid_request"})
                sep = "&" if "?" in redirect else "?"
                if idp.deny_with:
                    err = urllib.parse.urlencode(
                        {
                            "error": idp.deny_with,
                            "error_description": "<img src=x onerror=alert(1)>IDP-ERROR-TEXT",
                            "state": q["state"],
                        }
                    )
                    return self._send(302, headers=[("Location", f"{redirect}{sep}{err}")])
                code = secrets.token_urlsafe(24)
                challenge = q["code_challenge"] + ("x" if idp.corrupt_challenge else "")
                idp.codes[code] = (challenge, redirect, idp.sub)
                loc = f"{redirect}{sep}{urllib.parse.urlencode({'code': code, 'state': q['state']})}"
                self._send(302, headers=[("Location", loc)])

            def do_POST(self):
                u = urllib.parse.urlsplit(self.path)
                n = int(self.headers.get("Content-Length") or 0)
                form = {k: v[0] for k, v in urllib.parse.parse_qs(self.rfile.read(n).decode()).items()}
                idp.requests.append((u.path, {**form, "_content_type": self.headers.get("Content-Type")}))
                if u.path != "/token":
                    return self._send(404, {})
                if idp.token_status:
                    return self._send(
                        idp.token_status, {"error": "server_error", "error_description": "IDP-ERROR-TEXT"}
                    )
                if form.get("client_id") != idp.client_id or not secrets.compare_digest(
                    form.get("client_secret", ""), idp.client_secret
                ):
                    return self._send(401, {"error": "invalid_client"})
                if form.get("grant_type") != "authorization_code":
                    return self._send(400, {"error": "unsupported_grant_type"})
                entry = idp.codes.pop(form.get("code", ""), None)  # single use
                if entry is None:
                    return self._send(400, {"error": "invalid_grant"})
                challenge, redirect, sub = entry
                if form.get("redirect_uri") != redirect or _s256(form.get("code_verifier", "")) != challenge:
                    return self._send(400, {"error": "invalid_grant", "error_description": "IDP-ERROR-TEXT"})
                tok = "opaque-" + secrets.token_urlsafe(24)
                idp.tokens[tok] = sub
                self._send(
                    200,
                    {
                        "access_token": tok,
                        "token_type": "Bearer",
                        "expires_in": 3600,
                        "id_token": "not.a.jwt",
                        "ts": time.time(),
                    },
                )

        return Handler


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 0
    email = sys.argv[2] if len(sys.argv) > 2 else "alice@example.com"
    idp = FakeIdP(client_id="ak-smoke", client_secret="smoke-client-secret", port=port)
    idp.users["alice-sub"] = {"email": email, "email_verified": True, "name": "Alice Example"}
    idp.sub = "alice-sub"
    print(f"fake IdP on {idp.base}", flush=True)
    idp._srv.serve_forever()
