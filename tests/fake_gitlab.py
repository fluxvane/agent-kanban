"""In-process fake GitLab for the connect tests: OAuth, projects, webhooks and merge requests on loopback.

`/oauth/authorize` approves at once. Projects are {id: {path, level, mrs}}; a hook can only be created on a project
where `level` >= 40, as on the real one. Run it standalone for a manual check:  python -m tests.fake_gitlab PORT
"""

import base64
import hashlib
import json
import re
import secrets
import sys
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class FakeGitLab:
    def __init__(self, port=0):
        self.client_id, self.client_secret = "ak-gitlab", "s3" + "cret-" + "gitlab"
        self.projects = {}
        self.hooks = {}  # (project id, hook id) -> the body it was created with
        self.codes, self.tokens, self.revoked = {}, set(), []
        self.token_status = self.mrs_status = self.hook_status = None  # force an error answer
        self._next = 100
        self._srv = ThreadingHTTPServer(("127.0.0.1", port), self._handler())
        self._srv.daemon_threads = True
        self.port = self._srv.server_address[1]
        self.host = f"127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self._srv.serve_forever, daemon=True)

    def env(self):
        return {
            "KANBAN_GITLAB_HOST": self.host,
            "KANBAN_GITLAB_CLIENT_ID": self.client_id,
            "KANBAN_GITLAB_CLIENT_SECRET": self.client_secret,
        }

    def project(self, pid, path, level=40, mrs=()):
        self.projects[pid] = {"path": path, "level": level, "mrs": list(mrs)}

    def mr_url(self, pid, iid):
        return f"https://{self.host}/{self.projects[pid]['path']}/-/merge_requests/{iid}"  # task links must be https

    def start(self):
        self._thread.start()
        return self

    def stop(self):
        self._srv.shutdown()
        self._srv.server_close()

    def _json(self, pid):
        path = self.projects[pid]["path"]
        return {"id": pid, "path_with_namespace": path, "web_url": f"http://{self.host}/{path}"}

    def _handler(self):
        gl = self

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

            def _body(self):
                raw = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                if "json" in (self.headers.get("Content-Type") or ""):
                    return json.loads(raw)
                return {k: v[0] for k, v in urllib.parse.parse_qs(raw.decode()).items()}

            def _authed(self):
                ok = (self.headers.get("Authorization") or "").removeprefix("Bearer ") in gl.tokens
                if not ok:
                    self._send(401, {"message": "401 Unauthorized"})
                return ok

            def do_GET(self):
                u = urllib.parse.urlsplit(self.path)
                q = {k: v[0] for k, v in urllib.parse.parse_qs(u.query).items()}
                if u.path == "/oauth/authorize":
                    assert q["scope"] == "api" and q["code_challenge_method"] == "S256", q
                    code = secrets.token_urlsafe(16)
                    gl.codes[code] = (q["code_challenge"], q["redirect_uri"])
                    back = q["redirect_uri"] + "?" + urllib.parse.urlencode({"code": code, "state": q["state"]})
                    return self._send(302, headers=[("Location", back)])
                if not self._authed():
                    return
                if u.path == "/api/v4/projects":
                    low = int(q["min_access_level"])
                    hits = [p for p, v in gl.projects.items() if v["level"] >= low and q.get("search", "") in v["path"]]
                    return self._send(200, [gl._json(p) for p in hits])
                m = re.fullmatch(r"/api/v4/projects/(\d+)(/merge_requests)?", u.path)
                if not m or int(m.group(1)) not in gl.projects:
                    return self._send(404, {})
                pid = int(m.group(1))
                if not m.group(2):
                    return self._send(200, gl._json(pid))
                if gl.mrs_status:
                    return self._send(gl.mrs_status, {})
                page = int(q["page"])
                self._send(200, gl.projects[pid]["mrs"][(page - 1) * 100 : page * 100])

            def do_POST(self):
                body = self._body()
                if self.path == "/oauth/token":
                    challenge, redirect = gl.codes.pop(body.get("code"), (None, None))
                    digest = hashlib.sha256(body.get("code_verifier", "").encode()).digest()
                    good = (
                        base64.urlsafe_b64encode(digest).rstrip(b"=").decode() == challenge
                        and redirect == body.get("redirect_uri")
                        and body.get("client_secret") == gl.client_secret
                    )
                    if gl.token_status or not good:
                        return self._send(gl.token_status or 400, {"error": "invalid_grant"})
                    tok = secrets.token_hex(32)
                    gl.tokens.add(tok)
                    return self._send(200, {"access_token": tok, "token_type": "Bearer", "refresh_token": "junk"})
                if self.path == "/oauth/revoke":
                    gl.tokens.discard(body["token"])
                    gl.revoked.append(body["token"])
                    return self._send(200, {})
                if not self._authed():
                    return
                m = re.fullmatch(r"/api/v4/projects/(\d+)/hooks", self.path)
                pid = int(m.group(1)) if m else None
                if pid not in gl.projects:
                    return self._send(404, {})
                if gl.hook_status or gl.projects[pid]["level"] < 40:
                    return self._send(gl.hook_status or 403, {})
                gl._next += 1
                gl.hooks[(pid, gl._next)] = body
                self._send(201, {"id": gl._next})

            def do_DELETE(self):
                if not self._authed():
                    return
                m = re.fullmatch(r"/api/v4/projects/(\d+)/hooks/(\d+)", self.path)
                gone = gl.hooks.pop((int(m.group(1)), int(m.group(2))), None)
                self._send(204 if gone else 404)

        return Handler


if __name__ == "__main__":
    fake = FakeGitLab(int(sys.argv[1]))
    at = "2026-01-01T10:00:00.000Z"
    mr = [{"iid": 1492, "state": "merged", "updated_at": at, "sha": "abc"}]
    fake.project(1, "acme/team/be-app", mrs=mr)
    fake.project(2, "acme/team/fe-web")
    fake.project(3, "acme/infra")
    for key, value in fake.env().items():
        print(f"{key}={value}", flush=True)
    fake._srv.serve_forever()
