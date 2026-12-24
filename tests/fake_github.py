"""In-process fake GitHub for the connect tests: App OAuth, installations, repositories and pull requests on loopback.

`/login/oauth/authorize` approves at once. Repositories are {id: {path, push, prs, installation}}; one with
installation None exists, but the App is not installed on it. Web pages keep their github.com URL, as the server
only knows that host. Run standalone (a server patched to talk to it) for a manual check:
    python -m tests.fake_github PORT -- agent-kanban arguments...
"""

import base64
import hashlib
import json
import os
import re
import secrets
import sys
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock


class FakeGitHub:
    def __init__(self, port=0):
        self.client_id, self.client_secret = "Iv1.fake", "s3" + "cret-" + "github"
        self.hook_secret = "hook-" + "s3cret"
        self.repos = {}
        self.blocked = set()  # installations that answer 403
        self.codes, self.tokens, self.revoked = {}, set(), []
        self.prs_status = None
        self._srv = ThreadingHTTPServer(("127.0.0.1", port), self._handler())
        self._srv.daemon_threads = True
        self.port = self._srv.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self._srv.serve_forever, daemon=True)

    def env(self):
        return {
            "KANBAN_GITHUB_APP_SLUG": "acme-kanban",
            "KANBAN_GITHUB_CLIENT_ID": self.client_id,
            "KANBAN_GITHUB_CLIENT_SECRET": self.client_secret,
            "KANBAN_WEBHOOK_GITHUB_SECRET": self.hook_secret,
        }

    def patch(self):
        """Point the server at this instance."""
        return mock.patch.multiple("agent_kanban.integrations.github_app", WEB=self.url, API=self.url)

    def repo(self, rid, path, push=True, prs=(), installation=1):
        self.repos[rid] = {"path": path, "push": push, "prs": list(prs), "installation": installation}

    def start(self):
        self._thread.start()
        return self

    def stop(self):
        self._srv.shutdown()
        self._srv.server_close()

    def _json(self, rid):
        r = self.repos[rid]
        return {
            "id": rid,
            "full_name": r["path"],
            "html_url": f"https://github.com/{r['path']}",
            "archived": False,
            "pushed_at": f"2026-01-01T00:00:{99 - rid % 40:02d}Z",
            "permissions": {"pull": True, "push": r["push"]},
        }

    def _handler(self):
        gh = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, code, body=None, headers=()):
                b = b"" if body is None else json.dumps(body).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(b)))
                for k, v in headers:
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(b)

            def _raw(self):
                return self.rfile.read(int(self.headers.get("Content-Length", 0)))

            def do_GET(self):
                u = urllib.parse.urlsplit(self.path)
                q = {k: v[0] for k, v in urllib.parse.parse_qs(u.query).items()}
                if u.path == "/login/oauth/authorize":
                    code = secrets.token_urlsafe(16)
                    gh.codes[code] = (q["code_challenge"], q["redirect_uri"])
                    back = q["redirect_uri"] + "?" + urllib.parse.urlencode({"code": code, "state": q["state"]})
                    return self._send(302, headers=[("Location", back)])
                if (self.headers.get("Authorization") or "").removeprefix("Bearer ") not in gh.tokens:
                    return self._send(401, {"message": "Bad credentials"})
                page = int(q.get("page", 1))
                cut = slice((page - 1) * 100, page * 100)
                if u.path == "/user/installations":
                    ids = sorted({r["installation"] for r in gh.repos.values() if r["installation"]})
                    return self._send(200, {"installations": [{"id": i} for i in ids]})
                m = re.fullmatch(r"/user/installations/(\d+)/repositories", u.path)
                if m:
                    if int(m.group(1)) in gh.blocked:
                        return self._send(403, {})
                    ids = [i for i, r in gh.repos.items() if r["installation"] == int(m.group(1))]
                    return self._send(200, {"repositories": [gh._json(i) for i in ids][cut]})
                m = re.fullmatch(r"/repos/(.+)/pulls", u.path)
                hits = [r for r in gh.repos.values() if m and r["path"] == m.group(1)]
                if not hits:
                    return self._send(404, {})
                if gh.prs_status:
                    return self._send(gh.prs_status, {})
                self._send(200, hits[0]["prs"][cut])

            def do_POST(self):
                body = {k: v[0] for k, v in urllib.parse.parse_qs(self._raw().decode()).items()}
                challenge, redirect = gh.codes.pop(body.get("code"), (None, None))
                digest = hashlib.sha256(body.get("code_verifier", "").encode()).digest()
                good = (
                    self.path == "/login/oauth/access_token"
                    and base64.urlsafe_b64encode(digest).rstrip(b"=").decode() == challenge
                    and redirect == body.get("redirect_uri")
                    and body.get("client_secret") == gh.client_secret
                )
                if not good:
                    return self._send(200, {"error": "bad_verification_code"})  # GitHub reports errors with a 200
                tok = "tok-" + secrets.token_hex(20)
                gh.tokens.add(tok)
                self._send(200, {"access_token": tok, "token_type": "bearer", "scope": "", "refresh_token": "junk"})

            def do_DELETE(self):
                body = json.loads(self._raw())
                basic = base64.b64encode(f"{gh.client_id}:{gh.client_secret}".encode()).decode()
                if (
                    self.path != f"/applications/{gh.client_id}/token"
                    or self.headers["Authorization"] != "Basic " + basic
                ):
                    return self._send(404, {})
                gh.tokens.discard(body["access_token"])
                gh.revoked.append(body["access_token"])
                self._send(204)

        return Handler


if __name__ == "__main__":
    from datetime import UTC, datetime

    from agent_kanban.client import cli

    fake = FakeGitHub(int(sys.argv[1])).start()
    now = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    pr = {"number": 42, "state": "closed", "merged_at": now, "updated_at": now, "head": {"sha": "abc"}}
    fake.repo(1, "acme/widgets", prs=[pr])
    fake.repo(2, "acme/site")
    fake.repo(3, "acme/tools", installation=2)
    os.environ.update(fake.env())
    sys.argv = ["agent-kanban", *sys.argv[3:]]
    with fake.patch():
        cli.main()
