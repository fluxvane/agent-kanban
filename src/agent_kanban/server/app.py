#!/usr/bin/env python3
"""Local kanban web board: http://127.0.0.1:8765 by default (binds localhost only).
`--host`/`KANBAN_HOST` can bind a LAN address instead; `--allow-host`/`KANBAN_ALLOW_HOSTS`
extends the Host/Origin allowlist so DNS rebinding is still blocked for anything else.
Hosted: `KANBAN_PUBLIC_URL` names the external host (and https origin); X-Forwarded-* is
trusted only from `[server] trusted_proxies`; /healthz and /readyz bypass the Host check;
SIGTERM drains and exits 0. Stdlib only."""

import fnmatch
import gzip
import hashlib
import html
import json
import mimetypes
import os
import re
import signal
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlsplit

from agent_kanban import __version__, config
from agent_kanban import core as k
from agent_kanban.auth import authlimit, authz, identity, oauth, sessions
from agent_kanban.core.transitions import WORKER_TRANSITIONS
from agent_kanban.integrations import merge_poller, notify, webhooks
from agent_kanban.server import mcp_http, rpc, runtime
from agent_kanban.server.caching import (  # noqa: F401
    GZIP_MIN_BYTES,
    TAG_BUCKET_SECS,
    _accepts_gzip,
    _etag,
    _if_none_match,
)
from agent_kanban.server.net import (  # noqa: F401  (client_ip: authlimit finds it here)
    _compute_allowed_hosts,
    _compute_allowed_origins,
    _env_allow_hosts,
    _normalize_host_entry,
    _trusted_proxies,
    client_ip,
    is_secure_request,
    parse_trusted_proxies,
    public_url,
    require_ipv4_host,
)
from agent_kanban.server.routes import admin as admin_routes
from agent_kanban.server.routes import assist as assist_routes
from agent_kanban.server.routes import auth as auth_routes
from agent_kanban.server.routes import docs as doc_routes
from agent_kanban.server.routes import landing as landing_routes
from agent_kanban.server.routes import oauth as oauth_routes
from agent_kanban.server.routes import releases as release_routes
from agent_kanban.server.routes import repos as repo_routes
from agent_kanban.server.routes import tokens as token_routes
from agent_kanban.server.routes.attachments import UPLOAD_PATH, UPLOAD_TYPES, AttachmentRoutes  # noqa: F401
from agent_kanban.server.routes.board import _MEMBERS_RE, UNHANDLED, BoardRoutes  # noqa: F401
from agent_kanban.server.routes.stream import StreamRoutes
from agent_kanban.storage import db as _db
from agent_kanban.storage import s3

PORT = config.setting("server", "port", 8765, env="KANBAN_PORT")
HOST = config.setting("server", "host", "127.0.0.1", env="KANBAN_HOST", cast=str)
REAP_INTERVAL_SECS = config.setting("server", "reap_interval_secs", 30, env="KANBAN_REAP_INTERVAL_SECS")
# mr-sync hits the GitLab API, so it runs far less often than the reap tick,
# and only when a token is configured (KANBAN_GITLAB_TOKEN or `glab auth token`).
MR_SYNC_INTERVAL_SECS = config.setting("server", "mr_sync_interval_secs", 300, env="KANBAN_MR_SYNC_INTERVAL_SECS")
AUTH_PURGE_INTERVAL_SECS = 60
MAX_BODY_BYTES = config.setting("server", "max_body_bytes", 1_048_576, env="KANBAN_MAX_BODY_BYTES")
# Image uploads get their own cap: the ingress body limit (2 MiB), not the JSON one. The page shrinks bigger images.
MAX_UPLOAD_BYTES = config.setting("server", "max_upload_bytes", 2_097_152, env="KANBAN_MAX_UPLOAD_BYTES")

STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
STATIC_NAME_RE = re.compile(r"^[a-z0-9_-]+\.(js|css|svg|png|webp|avif)$")
RASTER = frozenset({"image/png", "image/webp", "image/avif"})  # the static types without a charset
CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self'; frame-ancestors 'none'; "
    "base-uri 'none'; form-action 'self'"  # neither falls back to default-src
)

# Authorization class of every route (`authz` module doc has the role semantics). "exempt": no credentials
# needed; "any": any authenticated principal; "read"/"write"/"admin": authenticated, and the board-level
# check is made at the core/authz choke point (a hidden board or task answers exactly like a missing one).
# A route that is not listed here is unreachable without credentials when KANBAN_AUTH=required (fail
# closed); tests/test_authz_routes.py keeps this table in step with the handlers below.
ROUTE_AUTH = {
    ("GET", "/api/health"): "any",
    ("GET", "/api/me"): "any",
    ("GET", "/api/meta"): "any",
    ("GET", "/api/admin/usage"): "any",  # a super admin only, checked in core/usage.py
    ("GET", "/api/boards"): "read",
    ("GET", "/api/board"): "read",
    ("GET", "/api/needs-me"): "read",
    ("GET", "/api/metrics"): "read",
    ("GET", "/api/docs"): "read",
    ("GET", "/api/docs/*"): "read",
    ("GET", "/api/releases"): "read",
    ("GET", "/api/release"): "read",
    ("GET", "/api/roadmap"): "read",
    ("GET", "/api/history"): "read",
    ("GET", "/api/agent-log"): "read",
    ("GET", "/api/task/*"): "read",
    ("GET", "/api/s3/*"): "read",
    ("GET", "/api/s3-list"): "read",
    ("GET", "/api/stream"): "read",
    ("GET", "/api/boards/*/members"): "admin",
    ("GET", "/api/boards/*/connect/projects"): "admin",
    ("GET", "/api/boards/*/repos"): "read",
    ("GET", "/api/boards/*"): "read",  # `*` also matches "/": keep it below the longer patterns, the first match wins
    ("POST", "/api/boards"): "write",
    ("PUT", "/api/boards/*/repos/*"): "admin",
    ("PUT", "/api/boards/*"): "admin",
    ("DELETE", "/api/boards/*/repos/*"): "admin",
    ("DELETE", "/api/boards/*/connect"): "admin",
    ("DELETE", "/api/boards/*"): "admin",
    ("POST", "/api/boards/*/rename"): "admin",
    ("POST", "/api/boards/*/archive"): "admin",
    ("POST", "/api/boards/*/invites"): "admin",
    ("POST", "/api/boards/*/connect"): "admin",
    ("POST", "/api/boards/*/repos"): "admin",
    ("POST", "/api/docs/*"): "write",
    ("DELETE", "/api/docs/*"): "admin",
    ("POST", "/api/releases"): "write",
    ("POST", "/api/add"): "write",
    ("POST", "/api/assist"): "write",
    ("POST", "/api/admin/ai-access"): "any",  # a super admin only, checked in core/usage.py
    ("POST", "/api/update"): "write",
    ("POST", "/api/note"): "write",
    ("POST", "/api/blocker-kind"): "write",
    ("POST", "/api/pause"): "write",
    ("POST", "/api/s3-upload"): "write",
    ("PUT", "/api/boards/*/members/*"): "admin",
    ("DELETE", "/api/boards/*/members/*"): "admin",
    # machine endpoints (bearer token) and token management (signed-in user): see EXTRA_* below
    ("POST", "/api/rpc"): "any",
    ("GET", "/mcp"): "any",
    ("POST", "/mcp"): "any",
    ("GET", "/api/tokens"): "any",
    ("POST", "/api/tokens"): "any",
    ("DELETE", "/api/tokens/*"): "any",
    ("GET", "/api/oauth/grants"): "any",
    ("DELETE", "/api/oauth/grants/*"): "any",
}
# Routes whose handlers live in their own modules; each takes the request handler (and the raw body).
EXTRA_GET = {
    "/mcp": mcp_http.get,
    "/api/tokens": token_routes.list_own,
    "/api/oauth/grants": token_routes.list_grants,
}
EXTRA_WRITE = {
    ("POST", "/api/rpc"): rpc.serve,
    ("POST", "/mcp"): mcp_http.post,
    ("POST", "/api/tokens"): token_routes.create,
}
# Machine endpoints: a 401 there carries WWW-Authenticate pointing at the OAuth metadata.
MACHINE_PATHS = frozenset({"/mcp", "/api/rpc"})
# Served without credentials: the static shell, and the paths other subsystems authenticate themselves
# (health probes, signature-checked webhooks, the login flow).
PAGES = frozenset({"/", "/index.html", "/guide", "/privacy", *landing_routes.FILES})
# /guide: public client/MCP setup page; /privacy: public privacy policy; the crawler files: routes/landing.py
EXEMPT_PATHS = PAGES
EXEMPT_PREFIXES = ("/static/", "/healthz", "/readyz", "/hooks/", "/auth/", *oauth_routes.PREFIXES)


def route_class(method, path):
    """'exempt', one of ROUTE_AUTH's classes, or None for a route nobody annotated."""
    if path in EXEMPT_PATHS or path.startswith(EXEMPT_PREFIXES):
        return "exempt"
    cls = ROUTE_AUTH.get((method, path))
    if cls is not None:
        return cls
    for (m, pattern), c in ROUTE_AUTH.items():
        if m == method and "*" in pattern and fnmatch.fnmatchcase(path, pattern):
            return c
    return None


def meta_payload():
    """What the UI and the in-process MCP tools need to know about this server. The screenshot bucket's
    endpoint/bucket are what md.js (and core.markdown) rewrite image references with; upload_max_bytes
    is the cap on one POST /api/s3-upload body."""
    cfg = s3.settings()
    return {
        "statuses": k.STATUSES,
        "transitions": {
            "worker": {s: sorted(t) for s, t in WORKER_TRANSITIONS.items()},
            "privileged": "any-except-paused",
        },
        "version": __version__,
        "s3": {
            "enabled": s3.enabled(cfg),
            "endpoint": cfg["endpoint"],
            "bucket": cfg["bucket"],
            "upload_max_bytes": MAX_UPLOAD_BYTES,
        },
        "llm": assist_routes.meta(),
    }


DRAIN_WAIT_SECS = 4.0  # SIGTERM: in-flight requests get this long to finish


def _jobs():
    """The leader-only background loops (see runtime.JobRunner). The reaper also runs lazily on
    every core call; the loop keeps leases/pauses fresh when nobody hits the API."""
    from agent_kanban.integrations import connect, gitlab, mr_sync
    from agent_kanban.storage import gc

    warned_no_token = []

    def sync_mrs():
        if gitlab.token():
            mr_sync.run()
        elif not warned_no_token:  # once per process: every 300s would bury the log
            warned_no_token.append(1)
            runtime.log(
                "mr-sync: no GitLab token (KANBAN_GITLAB_TOKEN or glab auth); MR states stay unsynced",
                level="warning",
            )

    def purge_auth():  # expired login flows and sessions: the daily gc alone lets them pile up
        auth_routes.purge_flows()
        sessions.purge_expired()
        oauth.purge_expired()
        identity.purge_activity()
        connect.purge_grants()

    return [
        runtime.Job("reaper", k.reap, lambda: REAP_INTERVAL_SECS),
        runtime.Job("gc", gc.maybe_auto, lambda: REAP_INTERVAL_SECS),  # retention, at most daily ([retention] auto)
        runtime.Job("mr-sync", sync_mrs, lambda: MR_SYNC_INTERVAL_SECS),
        runtime.Job("auth-purge", purge_auth, lambda: AUTH_PURGE_INTERVAL_SECS),
        runtime.Job("notify", notify.poll, notify.interval_secs, notify.enabled),
        runtime.Job("merge-poller", merge_poller.poll, merge_poller.interval_secs, merge_poller.enabled),
    ]


def _static_path(name):
    """Resolve a /static/<name> request to a file directly inside STATIC_DIR.
    Returns None for anything else (bad name, traversal, subdirectory)."""
    if not STATIC_NAME_RE.match(name):
        return None
    p = os.path.realpath(os.path.join(STATIC_DIR, name))
    if os.path.dirname(p) != os.path.realpath(STATIC_DIR) or not os.path.isfile(p):
        return None
    return p


def _announces_body(headers):
    """True when the request says a body follows, or is ambiguous about it: any Transfer-Encoding, a Content-Length
    that is not 0, or more than one Content-Length (the handlers read the first one; the connection must end)."""
    if headers.get("Transfer-Encoding") or len(headers.get_all("Content-Length") or ()) > 1:
        return True
    return (headers.get("Content-Length") or "0").strip() != "0"


def _ctype_for(path):
    if path.endswith(".js"):
        return "text/javascript"
    if path.endswith(".css"):
        return "text/css"
    if path.endswith(".svg"):
        return "image/svg+xml"
    if path.endswith((".webp", ".avif")):  # unknown to mimetypes before Python 3.13
        return "image/" + path[-4:]
    return mimetypes.guess_type(path)[0] or "application/octet-stream"


class H(BoardRoutes, AttachmentRoutes, StreamRoutes, BaseHTTPRequestHandler):
    # The route groups live in server/routes/ as mixins; this class is the HTTP plumbing and the dispatch.
    # HTTP/1.1: a connection serves several requests (ingress-nginx reuses upstream connections). Desync guard: any
    # response sent while the request body is still unread closes the connection (see send_response), so an unread
    # body is never parsed as the next request.
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def setup(self):
        # An idle or half-sent connection must not hold a handler thread for ever (dead peers, slowloris).
        self.timeout = self.server.socket_timeout
        super().setup()

    # --- per-request bookkeeping: request id, access log, in-flight count (for SIGTERM) ---------

    _t0 = _status = _rid = None
    _counted = False
    _body_pending = False

    def parse_request(self):
        self._t0 = time.monotonic()
        self._status = None
        ok = super().parse_request()
        self._rid = runtime.new_request_id(self.headers.get("X-Request-Id") if ok else None)
        self._body_pending = not ok or _announces_body(self.headers)
        self.server.begin_request()
        self._counted = True
        return ok

    def _read_body(self, n):
        """Read the request body (n = the validated Content-Length); afterwards the connection may be kept."""
        raw = self.rfile.read(n)
        if len(raw) == n and len(self.headers.get_all("Content-Length") or ()) <= 1:
            self._body_pending = False
        return raw

    def handle_one_request(self):
        self._t0 = None
        self._counted = False
        self._body_pending = False
        # A write raised the timeout to 30 s for its body; the idle wait for the next request uses the normal one.
        self.connection.settimeout(self.timeout)
        try:
            super().handle_one_request()
        finally:
            if self._counted:
                self.server.end_request()
                self._counted = False
            if self._t0 is not None and self.server.access_log:
                runtime.access(
                    getattr(self, "command", None) or "-",
                    getattr(self, "path", None) or "-",
                    self._status or 0,
                    (time.monotonic() - self._t0) * 1000,
                    self._rid or "-",
                )

    def send_response(self, code, message=None):
        self._status = code
        super().send_response(code, message)
        if self._rid:
            self.send_header("X-Request-Id", self._rid)
        if (
            self.close_connection
            or self._body_pending  # answered without reading the body: those bytes must not become a request
            or self.request_version != "HTTP/1.1"  # HTTP/1.0 keep-alive would need its own response header
            or self.server.draining
        ):
            self.send_header("Connection", "close")  # also sets close_connection

    def send_error(self, code, message=None, explain=None):
        # BaseHTTPRequestHandler.send_error emits bare HTML without the
        # security headers every other response carries; route it through
        # _send so 4xx/5xx (incl. 501 for unimplemented methods) get them too.
        # A protocol-level error leaves the stream in an unknown state: close it.
        self.close_connection = True
        short = self.responses.get(code, ("error",))[0]
        self._send(code, json.dumps({"error": message or short}))

    def _send(self, code, body, ctype="application/json", etag=None, headers=()):
        b = body.encode() if isinstance(body, str) else body
        gz = ctype == "application/json" and len(b) > GZIP_MIN_BYTES and _accepts_gzip(self)
        if gz:
            b = gzip.compress(b, 6, mtime=0)
        self.send_response(code)
        self.send_header("Content-Type", ctype + "; charset=utf-8")
        self.send_header("Content-Length", str(len(b)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cache-Control", "no-store")
        if ctype == "application/json":
            self.send_header("Vary", "Accept-Encoding")
        if gz:
            self.send_header("Content-Encoding", "gzip")
        if etag:
            self.send_header("ETag", etag)
        for name, value in headers:
            self.send_header(name, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(b)

    def _send_tagged(self, build, extra=""):
        """200 with an ETag, or a bodiless 304 when the client's If-None-Match is
        still current. The tag is read *before* the body is built, so a write that
        lands in between only makes the next request see a newer tag."""
        etag = _etag(self.path + extra)
        if etag and _if_none_match(self.headers.get("If-None-Match"), etag):
            return self._send_not_modified(etag)
        self._send(200, build(), etag=etag)

    def _send_hashed(self, body):
        """_send_tagged() for an answer the change token does not cover: the tag is a hash of `body`, which was built
        for this caller. So a 304 saves the transfer, not the query, and only ever confirms what the 200 would say."""
        etag = '"' + hashlib.sha256(body.encode()).hexdigest()[:32] + '"'
        if _if_none_match(self.headers.get("If-None-Match"), etag):
            return self._send_not_modified(etag)
        self._send(200, body, etag=etag)

    def _send_not_modified(self, etag):
        self.send_response(304)
        self.send_header("ETag", etag)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Vary", "Accept-Encoding")
        self.end_headers()

    def _send_file(self, path, **options):
        with open(path, "rb") as f:
            self._send_asset(f.read(), _ctype_for(path), **options)

    def _send_asset(self, b, ctype, csp=False, fill=None, cache="no-cache", compress=False, vary=None):
        """A page or static file with an ETag of its content, or a 304 for a client that has it."""
        for marker, value in (fill or {}).items():
            b = b.replace(marker.encode(), html.escape(value).encode())
        compressible = compress and ctype in ("text/css", "text/javascript", "image/svg+xml", "text/html")
        vary = ", ".join(filter(None, (vary, "Accept-Encoding" if compressible else None)))
        gz = compressible and len(b) > GZIP_MIN_BYTES and _accepts_gzip(self)
        etag = '"' + hashlib.sha1(b).hexdigest()[:20] + ("-gzip" if gz else "") + '"'
        if _if_none_match(self.headers.get("If-None-Match"), etag):
            self.send_response(304)
            self.send_header("ETag", etag)
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Cache-Control", cache)
            if vary:
                self.send_header("Vary", vary)
            self.end_headers()
            return
        if gz:
            b = gzip.compress(b, 6, mtime=0)
        self.send_response(200)
        self.send_header("Content-Type", ctype if ctype in RASTER else ctype + "; charset=utf-8")
        self.send_header("Content-Length", str(len(b)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cache-Control", cache)
        if vary:
            self.send_header("Vary", vary)
        if gz:
            self.send_header("Content-Encoding", "gzip")
        self.send_header("ETag", etag)
        if csp:
            self.send_header("Content-Security-Policy", CSP)
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(b)

    def _allowed_hosts(self):
        return self.server.allowed_hosts

    def _guard(self):
        """Host allowlist + Sec-Fetch-Site check, applied to every request.
        Returns True if the request may proceed."""
        host = (self.headers.get("Host") or "").lower()
        if host not in self._allowed_hosts():
            self._send(403, '{"error":"forbidden host"}')
            return False
        fetch_site = self.headers.get("Sec-Fetch-Site")
        path = self.path.partition("?")[0]
        # Two cross-site navigations are legitimate, both plain GETs that carry no board data: the IdP
        # sending the browser back to /auth/callback (state + the flow cookie are
        # checked there), and a link on another site
        # (Slack, GitLab, mail) opening the page shell (framing it stays refused: Sec-Fetch-Dest must be `document`).
        # An MCP host's sign-in link starts at /oauth/authorize, and a browser keeps `cross-site` on every hop of a
        # redirect chain that began on another site: authorize -> /oauth/consent -> /auth/login -> IdP -> /auth/callback
        # -> /oauth/consent. Those GETs only show a page or start a login; the consent answer is a same-origin POST.
        # Every other route still refuses a cross-site request.
        idp_return = self.command == "GET" and path in ("/auth/callback", repo_routes.CALLBACK)
        opens_shell = (
            self.command == "GET"
            and (path in PAGES or path in ("/oauth/authorize", "/oauth/consent", "/auth/login"))
            and self.headers.get("Sec-Fetch-Mode") == "navigate"
            and self.headers.get("Sec-Fetch-Dest") == "document"
        )
        if fetch_site is not None and fetch_site not in ("same-origin", "none") and not (idp_return or opens_shell):
            self._send(403, '{"error":"cross-site request"}')
            return False
        return True

    def _authn(self, method, path):
        """Authenticate this request when KANBAN_AUTH=required and bind its principal to the handler thread
        (released by _with_principal). Sends 401 and returns False when a non-exempt route has no valid
        credentials; unknown routes count as non-exempt."""
        if authz.mode() != "required" or route_class(method, path) == "exempt":
            return True
        if authz.current() is None:
            try:
                p = authlimit.authenticate(self)
            except authlimit.Blocked as e:
                self._send(429, e.body())
                return False
            if p is None:
                challenge = oauth_routes.challenge_headers(self, invalid=bool(self.headers.get("Authorization")))
                self._send(
                    401, '{"error":"authentication required"}', headers=challenge if path in MACHINE_PATHS else ()
                )
                return False
            self._principal_token = authz.set_current(p)
        return True

    def _with_principal(self, fn):
        """Run one request handler with a clean principal slot: a thread must never inherit a principal
        (set by an earlier request on a keep-alive connection, or by thread-context inheritance)."""
        self._principal_token = authz.set_current(None)
        try:
            fn()
        finally:
            authz.reset_current(self._principal_token)

    def _deny(self, e):
        """Map PermissionDenied to a response: 401 (no credentials), 403 (can see it, may not do it),
        and for a hidden object the same answer as for a missing one."""
        if isinstance(e, authz.AuthRequired):
            return self._send(401, '{"error":"authentication required"}')
        if e.hidden:
            return self._send(404, '{"error":"not found"}')
        self._send(403, json.dumps({"error": str(e)}))

    def _admit(self):
        """_guard() plus the global request-body cap, decided from Content-Length BEFORE any byte
        of the body is read (the connection is closed afterwards: the body is left unread)."""
        if not self._guard():
            return False
        if self.headers.get("Transfer-Encoding"):
            self.close_connection = True
            self._send(411, '{"error":"content-length required"}')
            return False
        if len(self.headers.get_all("Content-Length") or ()) > 1:  # RFC 9112 6.3: ambiguous framing, refuse and close
            self.close_connection = True
            self._send(400, '{"error":"bad content-length"}')
            return False
        try:
            n = int(self.headers.get("Content-Length", 0))
        except ValueError:
            n = -1
        if n < 0:
            self.close_connection = True
            self._send(400, '{"error":"bad content-length"}')
            return False
        carries_images = self.path.partition("?")[0] in (UPLOAD_PATH, assist_routes.PATH)
        if n > (MAX_UPLOAD_BYTES if carries_images else MAX_BODY_BYTES):
            self.close_connection = True
            self._send(413, '{"error":"body too large"}')
            return False
        return True

    def do_HEAD(self):
        """Link checkers and some crawlers ask with HEAD first. Only for the public pages and assets: an API answer
        would cost its full query to throw the body away."""
        path = self.path.partition("?")[0]
        if path in PAGES or path.startswith("/static/"):
            return self.do_GET()
        self.send_error(501)

    def do_GET(self):
        try:
            self._with_principal(self._get)
        except authz.PermissionDenied as e:
            self._deny(e)
        except ValueError as e:
            self._send(400, json.dumps({"error": str(e)}))
        except Exception:
            self.close_connection = True
            try:
                self._send(500, '{"error":"internal"}')
            except OSError:
                pass

    def _get(self):
        path, _, qs = self.path.partition("?")
        # Probes come from the kubelet with Host=<pod ip>: no auth, no Host check, no DB for /healthz.
        if path == "/healthz":
            return self._send(200, "ok", "text/plain")
        if path == "/readyz":
            return self._readyz()
        if not self._admit():
            return
        if not self._authn("GET", path):
            return
        q = parse_qs(qs)
        if repo_routes.handle_get(self, path, q) or doc_routes.handle_get(self, path, q):
            return
        if release_routes.handle_get(self, path, q):
            return
        if path.startswith("/auth/"):
            return auth_routes.handle_get(self, path, q)
        if oauth_routes.handle_get(self, path, q):
            return
        if path in EXTRA_GET:
            return EXTRA_GET[path](self)
        if landing_routes.handle_get(self, STATIC_DIR, path, qs):
            return
        if path in ("/", "/index.html"):
            return self._send_file(os.path.join(STATIC_DIR, "index.html"), csp=True)
        if path in ("/guide", "/privacy"):  # guide.js fills in the address on /guide
            page = "guide.html" if path == "/guide" else "privacy.html"
            return self._send_file(os.path.join(STATIC_DIR, page), csp=True, fill={"{{VERSION}}": __version__})
        if path.startswith("/static/"):
            p = _static_path(path[len("/static/") :])
            if p is None:
                return self._send(404, '{"error":"not found"}')
            return self._send_file(p, compress=True)
        if path == "/api/health":
            p = authz.effective()
            out = {"ok": True, "version": __version__, "db": _db.describe() if p.kind == "system" else ""}
            if p.kind == "system" or p.super_admin:  # process details: operators only
                out.update(schema_version=k.LATEST_SCHEMA, pid=os.getpid(), leader=runtime.is_leader())
            return self._send(200, k.dumps(out))
        if admin_routes.handle_get(self, path):
            return
        if path == "/api/me":
            return self._send(200, k.dumps(authz.me()))
        if path == "/api/meta":
            return self._send(200, k.dumps(meta_payload()))
        if path.startswith("/api/s3/"):
            return self._s3_object(unquote(path[len("/api/s3/") :]))
        if path == "/api/s3-list":
            return self._s3_list((q.get("card") or [""])[0])
        if self._board_get(path, q) is not UNHANDLED:
            return
        if path == "/api/stream":
            return self._stream(authz.visible_boards())  # computed once at connect; None = unrestricted
        self._send(404, '{"error":"not found"}')

    def _readyz(self):
        if self.server.draining:
            return self._send(503, '{"error":"shutting down"}')
        ok, reason = runtime.ready()
        if ok:
            return self._send(200, '{"ok":true}')
        self._send(503, json.dumps({"error": reason}))

    def _hook(self, handle):
        """POST /hooks/...: read the (capped) raw body, let webhooks.py authenticate and apply it."""
        self.connection.settimeout(30)
        raw = self._read_body(int(self.headers.get("Content-Length", 0)))
        status, out = handle(raw)
        self._send(status, json.dumps(out))

    def do_OPTIONS(self):
        if not self._guard():
            return
        self._send(405, '{"error":"method not allowed"}')

    def do_POST(self):
        self._with_principal(lambda: self._write("POST"))

    def do_PUT(self):
        self._with_principal(lambda: self._write("PUT"))

    def do_DELETE(self):
        self._with_principal(lambda: self._write("DELETE"))

    def _write(self, method):
        if not self._admit():
            return
        origin = self.headers.get("Origin")
        if origin is not None and origin not in self.server.allowed_origins:
            return self._send(403, '{"error":"forbidden origin"}')
        route = self.path.partition("?")[0]
        if route in webhooks.ROUTES:  # server-to-server, signature-authenticated: no Origin is normal
            return self._hook(lambda raw: webhooks.handle(webhooks.ROUTES[route], self.headers, raw))
        if route.startswith(webhooks.REPO_HOOK_PREFIX) and method == "POST":
            uid = route[len(webhooks.REPO_HOOK_PREFIX) :]
            return self._hook(lambda raw: webhooks.handle_repo(uid, self.headers, raw))
        if route.startswith("/oauth/"):  # its own content types (the token endpoint is form-encoded) and errors
            return oauth_routes.handle_write(self, method, route)
        if not self._authn(method, route):
            return
        if route == UPLOAD_PATH and method == "POST":
            return self._upload()
        ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        n = int(self.headers.get("Content-Length", 0))  # _admit() already validated and capped it
        if ctype != "application/json" and (method == "POST" or n > 0):
            return self._send(415, '{"error":"content-type must be application/json"}')
        # A client that announces more bytes than it sends must not hang the
        # handler thread forever.
        self.connection.settimeout(30)

        try:
            raw = self._read_body(n)
            path = self.path.partition("?")[0]
            handler = EXTRA_WRITE.get((method, path))
            if handler is None and method == "DELETE" and token_routes.is_item(path):
                handler = token_routes.revoke
            if handler is None and method == "DELETE" and token_routes.is_grant(path):
                handler = token_routes.revoke_grant
            if handler is not None:
                return handler(self, raw)
            a = json.loads(raw or b"{}")
            if auth_routes.dispatch_write(self, method, path, a) or repo_routes.dispatch_write(self, method, path, a):
                return
            if doc_routes.dispatch_write(self, method, path, a) or self._boards_write(method, path, a):
                return
            if release_routes.dispatch_write(self, method, path, a) or assist_routes.dispatch_write(
                self, method, path, a
            ):
                return
            if method != "POST":
                return self._members_write(method, a)
            return self._board_write(a)
        except authz.PermissionDenied as e:
            if isinstance(e, authz.AuthRequired) or not e.hidden:
                return self._deny(e)
            # a hidden board/task: the same 400 text a missing one gets (nothing to tell them apart)
            self._send(400, json.dumps({"error": str(e)}))
        except (ValueError, KeyError, TypeError, AttributeError, RecursionError) as e:
            self._send(400, json.dumps({"error": str(e)}))
        except Exception as e:
            # Anything else is the server's business: a database error carries SQL text and object names.
            import psycopg

            if isinstance(e, psycopg.DataError):  # Postgres rejected a value the client sent (NUL byte, out of range)
                return self._send(400, '{"error":"invalid value"}')
            from agent_kanban.server.sentry_init import capture

            capture(e)
            runtime.log("request failed", level="error", method=method, error=type(e).__name__)
            self._send(500, '{"error":"internal"}')


_BUSY_BODY = b'{"error":"server busy"}'
BUSY_RESPONSE = (
    b"HTTP/1.1 503 Service Unavailable\r\nContent-Type: application/json; charset=utf-8\r\n"
    b"Content-Length: " + str(len(_BUSY_BODY)).encode() + b"\r\nRetry-After: 1\r\nConnection: close\r\n"
    b"X-Content-Type-Options: nosniff\r\nCache-Control: no-store\r\n\r\n" + _BUSY_BODY
)


class KanbanServer(ThreadingHTTPServer):
    """ThreadingHTTPServer plus the per-process runtime state the handlers use."""

    daemon_threads = True  # open SSE streams must not block shutdown
    request_queue_size = 128  # the stdlib default of 5 resets new connections as soon as a burst arrives

    def __init__(self, addr, handler):
        super().__init__(addr, handler)
        # Every connection holds a handler thread (an idle one until the socket timeout): cap how many exist.
        self.max_connections = None
        self._connections = 0
        self._connections_lock = threading.Lock()
        self.allowed_hosts = set()
        self.allowed_origins = set()
        self.trusted_proxies = []
        self.socket_timeout = None
        self.public_url = None
        self.access_log = False
        self.draining = False  # SIGTERM received: /readyz says 503
        self.hub = runtime.Hub()
        self.listener = runtime.Listener(self.hub)
        self._inflight = 0
        self._idle = threading.Condition()

    def process_request(self, request, client_address):
        with self._connections_lock:
            full = self.max_connections is not None and self._connections >= self.max_connections
            if not full:
                self._connections += 1
        if not full:
            try:
                return super().process_request(request, client_address)
            except (
                BaseException
            ):  # no thread started (e.g. RuntimeError: can't start new thread): nothing will release it
                with self._connections_lock:
                    self._connections -= 1
                raise
        try:  # answered from the accept loop: a fresh socket's send buffer takes this without blocking
            request.setblocking(False)
            request.send(BUSY_RESPONSE)
        except OSError:
            pass
        self.shutdown_request(request)

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            with self._connections_lock:
                self._connections -= 1

    def begin_request(self):
        with self._idle:
            self._inflight += 1

    def end_request(self):
        with self._idle:
            self._inflight -= 1
            if self._inflight <= 0:
                self._idle.notify_all()

    def wait_idle(self, timeout):
        """Wait for in-flight (non-stream) requests to finish; True if none are left."""
        with self._idle:
            return self._idle.wait_for(lambda: self._inflight <= 0, timeout)

    def server_close(self):
        self.hub.close()  # SSE streams send their final comment and return
        self.listener.stop()
        super().server_close()


def make_server(
    port: int, host: str = "127.0.0.1", allow_hosts=None, public=None, trusted_proxies=None
) -> KanbanServer:
    """Bind host:port without serving. port=0 lets the OS pick a free port;
    callers read the real port from srv.server_address[1]. Default host keeps
    today's localhost-only behaviour. `public` is KANBAN_PUBLIC_URL, `trusted_proxies` the
    parsed [server] trusted_proxies networks (both default to the configuration)."""
    require_ipv4_host(host)
    public = public_url() if public is None else public
    if public:
        u = urlsplit(public)
        if u.scheme not in ("http", "https") or not u.hostname or u.path.strip("/") or u.query or u.fragment:
            raise ValueError("KANBAN_PUBLIC_URL must look like https://host[:port] (no path)")
    nets = _trusted_proxies() if trusted_proxies is None else trusted_proxies
    srv = KanbanServer((host, port), H)
    srv.allowed_hosts = _compute_allowed_hosts(host, srv.server_address[1], allow_hosts, public)
    srv.allowed_origins = _compute_allowed_origins(srv.allowed_hosts, public)
    srv.public_url = public
    srv.trusted_proxies = nets
    timeout = config.setting("server", "socket_timeout_secs", 75.0, env="KANBAN_SOCKET_TIMEOUT_SECS", cast=float)
    srv.socket_timeout = (
        timeout if timeout > 0 else None
    )  # 0 = no timeout (a 0 timeout would make sockets non-blocking)
    cap = config.setting("server", "max_connections", 256, env="KANBAN_MAX_CONNECTIONS")
    srv.max_connections = cap if cap > 0 else None  # 0 = no cap
    return srv


def require_auth_when_public():
    """Refuse to serve a public address without authentication. KANBAN_AUTH defaults to `off`, where every caller
    is SYSTEM, so `KANBAN_PUBLIC_URL=https://...` on its own would publish the whole board with owner powers."""
    pub = public_url()
    if pub and not sessions.is_loopback_url(pub) and authz.mode() != "required":
        raise ValueError(
            f"KANBAN_PUBLIC_URL={pub} is a public address but KANBAN_AUTH is {authz.mode()}: every visitor would be the "
            "board owner. Set KANBAN_AUTH=required (or unset KANBAN_PUBLIC_URL for a local board)"
        )


def main(port: int | None = None, host: str | None = None, allow_hosts=None):
    """Serve until SIGTERM/SIGINT, then drain and return (exit 0): stop accepting, end the SSE
    streams, give in-flight requests DRAIN_WAIT_SECS, stop the leader loops, close the pool."""
    from agent_kanban.server.sentry_init import init as init_sentry

    init_sentry()
    require_auth_when_public()
    srv = make_server(PORT if port is None else port, host or HOST, allow_hosts if allow_hosts else _env_allow_hosts())
    srv.access_log = True
    runner = runtime.JobRunner(runtime.Leader(), _jobs())

    def stop(signum, frame):
        srv.draining = True
        threading.Thread(target=srv.shutdown, daemon=True).start()  # not from the serving thread

    if threading.current_thread() is threading.main_thread():
        signal.signal(signal.SIGTERM, stop)
        signal.signal(signal.SIGINT, stop)
    runner.start()
    runtime.log("listening", host=srv.server_address[0], port=srv.server_address[1], version=__version__)
    try:
        srv.serve_forever(poll_interval=0.2)
    finally:
        srv.draining = True
        runtime.log("draining")
        srv.hub.close()
        srv.wait_idle(DRAIN_WAIT_SECS)
        runner.stop(timeout=3.0)
        srv.server_close()
        _db.close_pool()
        runtime.log("stopped")


if __name__ == "__main__":
    main()
