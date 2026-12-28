"""Web login routes: `/auth/*` and the board invitation endpoint.

    GET  /auth/providers          [{name, label}] of the configured providers (for the sign-in screen)
    GET  /auth/site               {home_url, home_label}: the operator's own site (both null when not configured)
    GET  /auth/login?provider=&next=   302 to the IdP (authorization code + PKCE S256, state, nonce)
    GET  /auth/callback?code=&state=   finish the login, set the session cookie, 302 to `next`
    POST /auth/logout             end the session; {"ok": true, "logout_url": <IdP end-session URL> | null}
    POST /api/boards/<b>/invites  {email, role}   board admin only (see `invite_member`)

All `/auth/` paths are exempt from session auth (`server.route_class`); the POST goes through the same
Host / Origin / JSON-content-type checks as every other write. Login state lives in the database
(`auth_flows`), so any replica can finish a login another replica started.

Why the extra `ak_flow` cookie: `state` alone does not bind a login to the browser that started it, so an
attacker could start a flow, stop before the callback and trick a victim into opening
`/auth/callback?code=<attacker's>&state=<attacker's>` ("login CSRF": the victim ends up signed in as the
attacker). The flow row also stores the hash of a random value that only the starting browser holds, in a
HttpOnly SameSite=Lax cookie; the callback requires it.

Errors never echo anything the IdP said: the user sees one of the fixed messages in `_MESSAGES`, the log
gets a fixed reason code, and neither contains state, codes, verifiers, tokens or cookies.
"""

import collections
import hmac
import json
import logging
import re
import threading
import time
import urllib.parse

from agent_kanban import config
from agent_kanban.auth import authlimit, authz, identity, oidc, sessions
from agent_kanban.storage import db as _db

log = logging.getLogger("agent_kanban.auth")

FLOW_TTL_SECS = 600
MAX_FLOWS = 10_000  # unauthenticated /auth/login inserts a row: bound the table (ingress rate-limits too)
LOGIN_MAX_PER_IP_DEFAULT = 20  # login starts per client IP per FLOW_TTL_SECS, so one client cannot fill MAX_FLOWS
MAX_TRACKED_IPS = 10_000
NEXT_MAX_LEN = 512
FLOW_COOKIE_SECURE = "__Host-ak_flow"
FLOW_COOKIE_PLAIN = "ak_flow"
_STATE_RE = re.compile(r"^[A-Za-z0-9_-]{20,128}$")
_INVITES_RE = re.compile(r"^/api/boards/([^/]+)/invites$")

_MESSAGES = {
    "invalid": (400, "This sign-in link is invalid or has expired. Please start again."),
    "denied": (400, "Sign-in was cancelled or refused by the identity provider."),
    "idp": (502, "The identity provider could not complete the sign-in. Please try again later."),
    "disabled": (403, "This account is disabled."),
    "config": (503, "Sign-in is not available on this server."),
}


# --- small helpers ---------------------------------------------------------------------------


def safe_next(value):
    """A same-site absolute path to redirect to after login, else '/'. Accepts only `/` followed by printable
    ASCII (no space, control char, backslash), not `//` (protocol-relative), at most NEXT_MAX_LEN long."""
    if not isinstance(value, str) or not value.startswith("/") or value.startswith("//"):
        return "/"
    if len(value) > NEXT_MAX_LEN or "\\" in value or not all(0x21 <= ord(ch) <= 0x7E for ch in value):
        return "/"
    return value


def flow_cookie_name(secure):
    return FLOW_COOKIE_SECURE if secure else FLOW_COOKIE_PLAIN


def _reply(h, code, body, ctype="application/json", headers=()):
    """Send a response with the standard security headers plus extra (name, value) pairs (Set-Cookie may repeat)."""
    b = body.encode() if isinstance(body, str) else body
    h.send_response(code)
    h.send_header("Content-Type", ctype + "; charset=utf-8")
    h.send_header("Content-Length", str(len(b)))
    h.send_header("X-Content-Type-Options", "nosniff")
    h.send_header("Cache-Control", "no-store")
    h.send_header("Referrer-Policy", "no-referrer")
    if ctype == "text/html":
        h.send_header("Content-Security-Policy", "default-src 'none'; frame-ancestors 'none'")
    for name, value in headers:
        h.send_header(name, value)
    h.end_headers()
    h.wfile.write(b)


def _json(h, code, obj, headers=()):
    _reply(h, code, json.dumps(obj), headers=headers)


def _redirect(h, location, headers=()):
    _reply(h, 302, b"", headers=[("Location", location), *headers])


def _fail(h, kind, headers=(), messages=None, title="Sign-in failed"):
    """The one failure answer of the OAuth client routes: a fixed message, as JSON for API clients, else a tiny
    page. `messages`/`title` let another flow use its own fixed wording."""
    code, msg = (messages or _MESSAGES)[kind]
    if "application/json" in (h.headers.get("Accept") or "") and "text/html" not in (h.headers.get("Accept") or ""):
        return _json(h, code, {"error": msg}, headers)
    page = (
        f'<!doctype html><html lang="en"><head><meta charset="utf-8"><title>{title}</title></head>'
        f'<body><h1>{title}</h1><p>{msg}</p><p><a href="/">Back to Agent Kanban</a></p></body></html>'
    )
    _reply(h, code, page, "text/html", headers)


# --- per-client cap on login starts ----------------------------------------------------------


def login_max_per_ip():
    """`[auth] login_max_per_ip` / KANBAN_LOGIN_MAX_PER_IP (0 = no cap)."""
    return config.setting("auth", "login_max_per_ip", LOGIN_MAX_PER_IP_DEFAULT, env="KANBAN_LOGIN_MAX_PER_IP")


class StartLimiter:
    """Sliding-window count of login starts per client IP (per process; replicas count their own). Checked before
    anything touches the database, so a refused start costs no write."""

    def __init__(self, window=FLOW_TTL_SECS, clock=time.monotonic):
        self.window, self.now = window, clock
        self._lock = threading.Lock()
        self._hits = {}  # ip -> deque of start times

    def allow(self, ip, limit):
        """Record one start for `ip` and return 0, or return the seconds until it may start again."""
        now = self.now()
        with self._lock:
            q = self._hits.get(ip)
            if q is None:
                if len(self._hits) >= MAX_TRACKED_IPS:
                    for key in [key for key, v in self._hits.items() if not v or now - v[-1] >= self.window]:
                        del self._hits[key]
                    while len(self._hits) >= MAX_TRACKED_IPS:  # a flood from many addresses: forget the oldest
                        del self._hits[next(iter(self._hits))]
                q = self._hits[ip] = collections.deque()
            while q and now - q[0] >= self.window:
                q.popleft()
            if len(q) >= limit:
                return int(self.window - (now - q[0])) + 1
            q.append(now)
            return 0


def start_limiter(server):
    """The StartLimiter of one server (each test server gets its own)."""
    lim = getattr(server, "login_limiter", None)
    if lim is None:
        lim = server.__dict__.setdefault("login_limiter", StartLimiter())
    return lim


# --- flow state (table auth_flows) -----------------------------------------------------------


def purge_flows():
    """Delete login flows older than FLOW_TTL_SECS; returns how many."""
    with _db.session("write") as c:
        return c.execute("DELETE FROM auth_flows WHERE created_at <= %s", (_db._now() - FLOW_TTL_SECS,)).rowcount


def _start_flow(provider, next_path, purpose="login", user_id=None):
    """Create a flow. Returns (state, nonce, verifier, browser_secret), or None when the table is full.
    `purpose` keeps flows apart: a callback only consumes flows of its own purpose. `user_id` binds a flow
    to the signed-in user who started it."""
    state, nonce, verifier, binder = (oidc.new_secret() for _ in range(4))
    now = _db._now()
    with _db.session("write") as c:
        n = c.execute(
            "INSERT INTO auth_flows(state_hash, provider, code_verifier, nonce, next_path, browser_hash, created_at, "
            "purpose, user_id) "
            "SELECT %s,%s,%s,%s,%s,%s,%s,%s,%s::bigint WHERE (SELECT count(*) FROM auth_flows WHERE created_at > %s) < %s",
            (
                oidc.sha256_hex(state),
                provider,
                verifier,
                nonce,
                next_path,
                oidc.sha256_hex(binder),
                now,
                purpose,
                user_id,
                now - FLOW_TTL_SECS,  # expired rows wait for the purge but no longer count
                MAX_FLOWS,
            ),
        ).rowcount
    return (state, nonce, verifier, binder) if n == 1 else None


def _consume_flow(state, purpose="login"):
    """Atomically take (and delete) the flow for `state` and `purpose`: a second callback with the same state
    finds nothing, and a callback never consumes another purpose's flow. Returns the row dict (expired flows
    included: the caller checks the age) or None."""
    with _db.session("write") as c:
        row = c.execute(
            "DELETE FROM auth_flows WHERE state_hash=%s AND purpose=%s "
            "RETURNING provider, code_verifier, nonce, next_path, browser_hash, created_at, purpose, user_id",
            (oidc.sha256_hex(state), purpose),
        ).fetchone()
    return dict(row) if row else None


def take_flow(h, q, purpose="login", fail=None, label="login"):
    """The checks every OAuth client callback starts with: well-formed `state`, flow consumed first (single use,
    own purpose only), TTL, and the browser binder cookie. Returns (flow, clear_cookie_headers), or None after
    `fail(h, "invalid", headers)` answered."""
    fail = fail or _fail
    secure = sessions.cookies_secure()
    clear = [("Set-Cookie", sessions.cookie_header(flow_cookie_name(secure), "", secure, 0))]
    state = (q.get("state") or [""])[0]
    flow = _consume_flow(state, purpose) if _STATE_RE.match(state) else None  # consumed first: a retry never works
    if flow is None:  # nothing proven about this browser: leave its own flow cookie alone
        fail(h, "invalid")
        return None
    if _db._now() - flow["created_at"] > FLOW_TTL_SECS:
        fail(h, "invalid", clear)
        return None
    binder = sessions.cookie_value(h.headers.get("Cookie"), flow_cookie_name(secure)) or ""
    if not hmac.compare_digest(oidc.sha256_hex(binder), flow["browser_hash"]):
        log.warning("%s rejected provider=%s reason=browser_mismatch", label, flow["provider"])
        fail(h, "invalid", clear)
        return None
    return flow, clear


def start_allowed(h):
    """Apply the per-client start cap. Returns True, or False after answering 429."""
    limit = login_max_per_ip()
    wait = start_limiter(h.server).allow(authlimit.client_ip(h), limit) if limit > 0 else 0
    if wait:
        _json(h, 429, {"error": "too many sign-in attempts; try again later"}, [("Retry-After", str(wait))])
        return False
    return True


# --- GET -------------------------------------------------------------------------------------


def handle_get(h, path, q):
    """Dispatch GET /auth/*. `q` is the parsed query string (parse_qs)."""
    if path == "/auth/providers":
        return _json(h, 200, [{"name": p.name, "label": p.label} for p in oidc.providers().values()])
    if path == "/auth/site":
        url, label = config.home_link()
        return _json(h, 200, {"home_url": url, "home_label": label})
    if path == "/auth/login":
        return _login(h, (q.get("provider") or [""])[0], (q.get("next") or ["/"])[0])
    if path == "/auth/callback":
        return _callback(h, q)
    _json(h, 404, {"error": "not found"})


def _login(h, provider_name, next_path):
    prov = oidc.pick(provider_name)
    if prov is None:
        return _json(h, 404, {"error": "unknown provider"})
    try:
        oidc.redirect_uri()  # fail early, with the operator-facing reason, before any state is created
    except ValueError as e:
        log.error("login unavailable: %s", e)
        return _json(h, 503, {"error": str(e)})
    if not start_allowed(h):
        return
    purge_flows()
    flow = _start_flow(prov.name, safe_next(next_path))
    if flow is None:
        return _json(h, 429, {"error": "too many logins in progress"})
    state, nonce, verifier, binder = flow
    secure = sessions.cookies_secure()
    cookie = sessions.cookie_header(flow_cookie_name(secure), binder, secure, FLOW_TTL_SECS)
    _redirect(
        h,
        prov.authorize_redirect(oidc.redirect_uri(), state, nonce, oidc.code_challenge(verifier)),
        [("Set-Cookie", cookie)],
    )


def _callback(h, q):
    secure = sessions.cookies_secure()
    code = (q.get("code") or [""])[0]
    taken = take_flow(h, q)
    if taken is None:
        return
    flow, clear = taken
    prov = oidc.providers().get(flow["provider"])
    if prov is None:
        return _fail(h, "config", clear)
    if "error" in q or not code or len(code) > 2048:
        log.warning("login refused provider=%s reason=idp_error", prov.name)
        return _fail(h, "denied", clear)
    try:
        access_token = oidc.exchange_code(prov, code, flow["code_verifier"], oidc.redirect_uri())
        sub, email, verified, name = prov.profile(oidc.fetch_userinfo(prov, access_token))
    except oidc.LoginError as e:
        log.warning("login failed provider=%s reason=%s", prov.name, e.code)
        return _fail(h, "idp", clear)
    except ValueError as e:  # redirect_uri(): PUBLIC_URL went away mid-flow
        log.error("login unavailable: %s", e)
        return _fail(h, "config", clear)
    # The email reaches identity.upsert_user (which links accounts by it) only when the provider's policy
    # says it is verified; otherwise the user is keyed by (issuer, sub) alone and gets no email.
    user = identity.upsert_user(prov.name, prov.issuer, sub, email if verified else "", name or email)
    if user["disabled"]:
        log.warning("login refused provider=%s reason=user_disabled user=%s", prov.name, user["id"])
        return _fail(h, "disabled", clear)
    # Roles by address (super admin, owner, bootstrap admin) need one this login proved, not one the account still has.
    proven = email if verified and email and email.lower() == user["email"].lower() else ""
    if proven:
        authz.apply_bootstrap(user)
    raw = sessions.create(user["id"], provider=prov.name, verified_email=proven)
    log.info("login ok provider=%s user=%s", prov.name, user["id"])
    _redirect(h, safe_next(flow["next_path"]), [("Set-Cookie", sessions.session_cookie(raw, secure)), *clear])


# --- POST ------------------------------------------------------------------------------------


def dispatch_write(h, method, path, body):
    """Handle the write routes this module owns; returns True when it answered, False for any other path."""
    if path.startswith("/auth/"):
        if method == "POST" and path == "/auth/logout":
            _logout(h)
        else:
            _json(h, 404, {"error": "not found"})
        return True
    m = _INVITES_RE.match(path)
    if m:
        if method != "POST":
            _json(h, 405, {"error": "method not allowed"})
            return True
        board = urllib.parse.unquote(m.group(1))
        if not isinstance(body, dict) or not isinstance(body.get("email"), str):
            _json(h, 400, {"error": "email required"})
            return True
        # Membership is flat: a role other than "admin" is refused, not silently upgraded.
        role = body.get("role", "admin")
        if role != "admin":
            _json(h, 400, {"error": "board roles were removed: every board member is an admin"})
            return True
        try:
            _json(h, 200, invite_member(board, body["email"]))
        except authz.AuthRequired:
            _json(h, 401, {"error": "authentication required"})
        except authz.PermissionDenied as e:
            if e.hidden:
                _json(h, 404, {"error": "not found"})
            else:
                _json(h, 403, {"error": str(e)})
        except ValueError as e:
            _json(h, 400, {"error": str(e)})
        return True
    return False


def _logout(h):
    secure = sessions.cookies_secure()
    provider = sessions.end(sessions.request_session(h.headers.get("Cookie")))
    logout_url = None
    prov = oidc.providers().get(provider) if provider else None
    pub = config.public_url()
    if prov is not None and pub:
        logout_url = prov.end_session_url(pub + "/")
    _json(h, 200, {"ok": True, "logout_url": logout_url}, [("Set-Cookie", sessions.clear_session_cookie(secure))])


def invite_member(board, email):
    """Add `email` to `board` (board members only). A user with that email gets the membership at once;
    otherwise a placeholder user (no identity) is created, and the first login whose IdP-verified email matches
    claims it (`identity.upsert_user`). Membership is flat: every member administers the board.
    Returns {board, user_id, email, role, pending}; `pending` is True while nobody has signed in as that user."""
    authz.require(board, "admin")
    with _db.session("auto") as c:
        if not c.execute("SELECT 1 FROM boards WHERE name=%s", (board,)).fetchone():
            raise authz.PermissionDenied(f"board {board!r} not found", hidden=True)
    user = identity.invite_user(email)
    if user["disabled"]:
        raise ValueError("that user is disabled")
    authz.set_member(board, user["id"])
    with _db.session("auto") as c:
        pending = c.execute("SELECT 1 FROM auth_identities WHERE user_id=%s", (user["id"],)).fetchone() is None
    return {"board": board, "user_id": user["id"], "email": user["email"], "role": "admin", "pending": pending}
