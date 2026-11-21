"""Browser sign-in for `agent-kanban login` and token refresh for the remote client. Stdlib only.

`login(base)` reads the server's OAuth metadata (None when the server offers no browser sign-in), registers a
client for a loopback redirect URI (`http://127.0.0.1:<random port>/callback`, RFC 8252), opens the browser on
the authorize URL with PKCE S256 and a state, waits for the redirect on that loopback server and exchanges the
code. `refresh(...)` rotates the refresh token. Nothing here prints a token.
"""

import base64
import hashlib
import http.server
import json
import secrets
import socket
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from agent_kanban import __version__

CALLBACK_TIMEOUT_SECS = 300
HTTP_TIMEOUT_SECS = 10
_LOOPBACK = ("127.0.0.1", "localhost", "::1")

_DONE_PAGE = (
    b'<!doctype html><html lang="en"><head><meta charset="utf-8"><title>Agent Kanban</title></head><body>'
    b"<h1>%s</h1><p>You can close this tab and go back to the terminal.</p></body></html>"
)


class LoginError(RuntimeError):
    """Browser sign-in or refresh failed; `error` is the OAuth error code when the server sent one."""

    def __init__(self, message, error=None):
        super().__init__(message)
        self.error = error


def open_browser(url):
    """Open `url` in the user's browser; False when no browser could be started."""
    import webbrowser

    try:
        return webbrowser.open(url)
    except webbrowser.Error:
        return False


def _after_prompt():
    """Called once the sign-in URL is printed (a test seam: a test plays the person who opens it)."""


def _endpoint(url):
    """An endpoint from the server's metadata: https, or http on loopback only (a code or token must not cross a
    network in clear text)."""
    p = urllib.parse.urlsplit(url or "")
    if p.scheme == "https" and p.hostname or (p.scheme == "http" and p.hostname in _LOOPBACK):
        return url
    raise LoginError("the server advertised an OAuth endpoint that is not https; refusing to use it")


def _call(url, body=None, form=False):
    """(status, JSON dict) of a GET (body None) or POST; network trouble raises LoginError."""
    headers = {"Accept": "application/json", "User-Agent": f"agent-kanban/{__version__}"}
    data = None
    if body is not None:
        if form:
            data = urllib.parse.urlencode(body).encode()
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        else:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method="POST" if data is not None else "GET")
    try:
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_SECS) as r:
            status, raw = r.status, r.read()
    except urllib.error.HTTPError as e:
        status, raw = e.code, e.read()
    except (OSError, ValueError) as e:
        raise LoginError(
            f"cannot reach {urllib.parse.urlsplit(url).netloc}: {getattr(e, 'reason', None) or e}"
        ) from None
    try:
        out = json.loads(raw) if raw else {}
    except ValueError:
        out = {}
    return status, out if isinstance(out, dict) else {}


def metadata(base):
    """The server's RFC 8414 metadata, or None when it does not offer browser sign-in."""
    status, meta = _call(base + "/.well-known/oauth-authorization-server")
    if status != 200 or not meta.get("authorization_endpoint") or not meta.get("token_endpoint"):
        return None
    return meta


class _Callback(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        u = urllib.parse.urlsplit(self.path)
        if u.path != "/callback" or self.server.result is not None:
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self.server.result = {k: v[0] for k, v in urllib.parse.parse_qs(u.query).items()}
        ok = "code" in self.server.result
        page = _DONE_PAGE % (b"Signed in to Agent Kanban" if ok else b"Sign-in was not completed")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(page)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(page)
        self.server.done.set()


def _tokens(out):
    if not str(out.get("access_token", "")).startswith("akt_") or not out.get("refresh_token"):
        raise LoginError("the server sent an unexpected token response")
    return {
        "token": out["access_token"],
        "refresh_token": out["refresh_token"],
        "token_expires_at": time.time() + float(out.get("expires_in") or 3600),
    }


def login(base, no_browser=False, err=None, timeout=CALLBACK_TIMEOUT_SECS):
    """Sign in through the browser. Returns {token, refresh_token, token_expires_at, oauth_client_id}, or None when
    the server has no OAuth (the caller falls back to an API token)."""
    err = err or sys.stderr
    meta = metadata(base)
    if meta is None:
        return None
    srv = http.server.HTTPServer(("127.0.0.1", 0), _Callback)
    srv.result, srv.done = None, threading.Event()
    threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.2}, daemon=True).start()
    try:
        redirect = f"http://127.0.0.1:{srv.server_address[1]}/callback"
        status, reg = _call(
            _endpoint(meta.get("registration_endpoint")),
            {"client_name": f"agent-kanban CLI ({socket.gethostname()[:40]})", "redirect_uris": [redirect]},
        )
        if status != 201 or not reg.get("client_id"):
            raise LoginError(
                f"the server refused to register this CLI ({reg.get('error_description') or reg.get('error') or status})"
            )
        client_id = reg["client_id"]
        verifier = secrets.token_urlsafe(48)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        state = secrets.token_urlsafe(24)
        url = (
            _endpoint(meta["authorization_endpoint"])
            + "?"
            + urllib.parse.urlencode(
                {
                    "response_type": "code",
                    "client_id": client_id,
                    "redirect_uri": redirect,
                    "state": state,
                    "code_challenge": challenge,
                    "code_challenge_method": "S256",
                    "scope": "kanban",
                }
            )
        )
        if no_browser:
            err.write(f"Open this URL in a browser on this machine and sign in:\n  {url}\n")
            err.flush()
            _after_prompt()
        else:
            err.write(f"Opening your browser to sign in. If it does not open, visit:\n  {url}\n")
            err.flush()
            open_browser(url)
        if not srv.done.wait(timeout):
            raise LoginError("timed out waiting for the browser sign-in")
        res = srv.result or {}
        if res.get("error"):
            if res["error"] == "access_denied":
                raise LoginError("sign-in was denied in the browser", "access_denied")
            raise LoginError(f"sign-in failed: {res['error']}", res["error"])
        if res.get("state") != state or not res.get("code"):
            raise LoginError("the browser came back with an unexpected answer; try again")
        if res.get("iss") and res["iss"] != meta.get("issuer"):
            raise LoginError("the sign-in answer came from a different server; try again")
        status, out = _call(
            _endpoint(meta["token_endpoint"]),
            {
                "grant_type": "authorization_code",
                "code": res["code"],
                "redirect_uri": redirect,
                "client_id": client_id,
                "code_verifier": verifier,
            },
            form=True,
        )
        if status != 200:
            raise LoginError(f"the server refused the sign-in code ({out.get('error') or status})", out.get("error"))
        return {**_tokens(out), "oauth_client_id": client_id}
    finally:
        srv.shutdown()
        srv.server_close()


def refresh(base, client_id, refresh_token):
    """Rotate the refresh token: {token, refresh_token, token_expires_at}. LoginError("...", "invalid_grant") when
    the grant is gone (revoked, expired, user disabled)."""
    meta = metadata(base)
    if meta is None:
        raise LoginError("the server no longer offers browser sign-in", "invalid_grant")
    status, out = _call(
        _endpoint(meta["token_endpoint"]),
        {"grant_type": "refresh_token", "refresh_token": refresh_token, "client_id": client_id},
        form=True,
    )
    if status != 200:
        raise LoginError(f"token refresh failed ({out.get('error') or status})", out.get("error") or "server_error")
    return _tokens(out)
