"""OAuth 2.1 authorization server for MCP clients and the CLI. No HTTP here: server/routes/oauth.py
maps requests onto these functions.

- Clients are public (no secret) and register themselves (RFC 7591). Redirect URIs: loopback http on any port
  (RFC 8252), or https on a host in `[oauth] redirect_hosts` (default claude.ai, www.cursor.com, api.devin.ai).
- The authorization code flow requires PKCE S256. An authorize request is stored (`oauth_requests`) until the
  signed-in user answers the consent page; the code (`oauth_codes`) lives CODE_TTL_SECS and works once.
- A grant (`oauth_grants`) holds the refresh token, rotated on every use. Its access tokens are api_tokens rows
  (`grant_id` set, ACCESS_TTL_SECS), so authz treats them exactly like an API token of the chosen role.
- A refresh token that was already spent and shows up again revokes the whole grant (it leaked). The grant keeps
  the hashes it has spent (`oauth_refresh_used`), so a token of an earlier rotation is recognised too; only the
  token of the last rotation is forgiven, and only for REUSE_GRACE_SECS: several processes of one client may
  refresh at once.

Every secret (request id, code, refresh token, access token) is stored as its SHA-256 hex only.
"""

import base64
import hashlib
import hmac
import json
import logging
import re
import secrets
import urllib.parse

from agent_kanban import config
from agent_kanban.auth import authz, tokens
from agent_kanban.storage import db as _db

log = logging.getLogger("agent_kanban.auth")

CLIENT_PREFIX = "akc_"
REFRESH_PREFIX = "akr_"
SCOPE = "kanban"
ACCESS_TTL_SECS = 3600
GRANT_TTL_SECS = 30 * 86400  # sliding: every refresh extends it
CODE_TTL_SECS = 60
REQUEST_TTL_SECS = 600
REUSE_GRACE_SECS = 120
USED_HISTORY_MAX = 32  # spent refresh hashes kept per grant, so an old token is still recognised
USED_HISTORY_TTL_SECS = 7 * 86400  # ...and how long they are kept
CLIENT_IDLE_SECS = 30 * 86400  # a client without grants and unused this long is deleted
UNUSED_CLIENT_SECS = 86400  # ...and one that never started an authorization, after a day
KEEP_DEAD_SECS = 86400  # expired/revoked grants and access tokens stay this long (audit), then go
MAX_CLIENTS = 10_000  # registration is unauthenticated: bound the table (ingress rate-limits too)
MAX_REQUESTS = 10_000
MAX_REDIRECT_URIS = 5
MAX_URI_LEN = 512
MAX_STATE_LEN = 512
NAME_MAX = 100
DEFAULT_REDIRECT_HOSTS = ("claude.ai", "www.cursor.com", "api.devin.ai")
LOOPBACK = ("127.0.0.1", "localhost", "[::1]")
ROLES = tokens.ROLES

_CHALLENGE_RE = re.compile(r"^[A-Za-z0-9_-]{43}$")
_VERIFIER_RE = re.compile(r"^[A-Za-z0-9._~-]{43,128}$")
_PRINTABLE_RE = re.compile(r"^[\x21-\x7e]*$")


class OAuthError(Exception):
    """An RFC 6749 error: `error` code, an optional description (fixed text, never caller input), HTTP status."""

    def __init__(self, error, description="", status=400):
        super().__init__(error)
        self.error, self.description, self.status = error, description, status

    def body(self):
        out = {"error": self.error}
        if self.description:
            out["error_description"] = self.description
        return out


def enabled():
    """OAuth is offered when browsers can sign in: KANBAN_AUTH=required and at least one IdP configured."""
    from agent_kanban.auth import oidc

    return authz.mode() == "required" and bool(oidc.providers())


def _hash(raw):
    return hashlib.sha256(raw.encode("utf-8", "replace")).hexdigest()


def _new(prefix=""):
    return prefix + secrets.token_urlsafe(32)


# --- redirect URIs ---------------------------------------------------------------------------


def redirect_hosts():
    """`[oauth] redirect_hosts` / KANBAN_OAUTH_REDIRECT_HOSTS (comma-separated): https hosts a client may use
    as its redirect URI. Loopback http is always allowed."""
    v = config.setting(
        "oauth", "redirect_hosts", list(DEFAULT_REDIRECT_HOSTS), env="KANBAN_OAUTH_REDIRECT_HOSTS", cast=None
    )
    if isinstance(v, str):
        v = v.split(",")
    return {str(h).strip().lower() for h in v or () if str(h).strip()}


def _split(uri):
    """(scheme, host, port, path) of an acceptable redirect URI, or None."""
    if not isinstance(uri, str) or not uri or len(uri) > MAX_URI_LEN or not _PRINTABLE_RE.match(uri):
        return None
    try:
        u = urllib.parse.urlsplit(uri)
        port = u.port
    except ValueError:
        return None
    if u.fragment or u.username or u.password or not u.hostname:
        return None
    host = u.netloc.rsplit("@", 1)[-1].lower()
    host = host.rsplit(":", 1)[0] if not host.startswith("[") else host.split("]")[0] + "]"
    if u.scheme == "http" and host in LOOPBACK:
        return ("http", host, port, u.path or "/")
    if u.scheme == "https" and host in redirect_hosts():
        return ("https", host, port, u.path or "/")
    return None


def redirect_allowed(registered, uri):
    """`uri` is one of the client's registered URIs; for loopback the port may differ (RFC 8252 7.3)."""
    want = _split(uri)
    if want is None:
        return False
    for r in registered:
        have = _split(r)
        if have is None:
            continue
        if have == want or (want[0] == "http" and have[0] == "http" and have[1] == want[1] and have[3] == want[3]):
            return True
    return False


def with_query(uri, params):
    """`uri` plus `params` added to its query string."""
    u = urllib.parse.urlsplit(uri)
    q = urllib.parse.parse_qsl(u.query, keep_blank_values=True) + [(k, v) for k, v in params.items() if v is not None]
    return urllib.parse.urlunsplit((u.scheme, u.netloc, u.path, urllib.parse.urlencode(q), ""))


# --- clients ---------------------------------------------------------------------------------


def register(name, redirect_uris):
    """RFC 7591 registration of a public client; returns the registration response."""
    if not isinstance(redirect_uris, list) or not redirect_uris or len(redirect_uris) > MAX_REDIRECT_URIS:
        raise OAuthError("invalid_redirect_uri", "redirect_uris must list 1 to 5 URIs")
    if not all(_split(u) for u in redirect_uris):
        raise OAuthError(
            "invalid_redirect_uri",
            "redirect URIs must be http loopback (127.0.0.1, localhost) or an allowed https host",
        )
    name = " ".join(str(name or "").split())[:NAME_MAX] or "MCP client"
    client_id = _new(CLIENT_PREFIX)
    now = _db._now()
    with _db.session("write") as c:
        n = c.execute(
            "INSERT INTO oauth_clients(client_id, client_name, redirect_uris, created_at) "
            "SELECT %s,%s,%s,%s WHERE (SELECT count(*) FROM oauth_clients) < %s",
            (client_id, name, json.dumps(redirect_uris), now, MAX_CLIENTS),
        ).rowcount
    if n != 1:
        raise OAuthError("temporarily_unavailable", "too many registered clients", status=429)
    return {
        "client_id": client_id,
        "client_id_issued_at": int(now),
        "client_name": name,
        "redirect_uris": redirect_uris,
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "token_endpoint_auth_method": "none",
    }


def client(client_id):
    """The client row (redirect_uris as a list), or None."""
    if not isinstance(client_id, str) or not client_id.startswith(CLIENT_PREFIX) or len(client_id) > 100:
        return None
    with _db.session("auto") as c:
        row = c.execute(
            "SELECT client_id, client_name, redirect_uris FROM oauth_clients WHERE client_id=%s", (client_id,)
        ).fetchone()
    if row is None:
        return None
    out = dict(row)
    out["redirect_uris"] = json.loads(out["redirect_uris"])
    return out


# --- authorize request and consent -----------------------------------------------------------


def check_authorize(params, resources):
    """Validate an authorize request. Returns the client. Raises OAuthError with status 400 when the client or the
    redirect URI is bad (never redirect then); with `redirect` set on the error for everything else."""
    cl = client(params.get("client_id"))
    redirect_uri = params.get("redirect_uri") or ""
    if cl is None:
        raise OAuthError("invalid_client", "unknown client_id")
    if not redirect_allowed(cl["redirect_uris"], redirect_uri):
        raise OAuthError("invalid_request", "redirect_uri is not registered for this client")
    state = params.get("state") or ""

    def back(error, description):
        e = OAuthError(error, description)
        e.redirect = with_query(
            redirect_uri, {"error": error, "error_description": description, "state": state or None}
        )
        return e

    if len(state) > MAX_STATE_LEN:
        raise back("invalid_request", "state is too long")
    if params.get("response_type") != "code":
        raise back("unsupported_response_type", "only response_type=code is supported")
    if params.get("code_challenge_method") != "S256" or not _CHALLENGE_RE.match(params.get("code_challenge") or ""):
        raise back("invalid_request", "PKCE with code_challenge_method=S256 is required")
    resource = params.get("resource")
    if resource and resource.rstrip("/") not in resources:
        raise back("invalid_target", "unknown resource")
    return cl


def start_request(params):
    """Store a validated authorize request until the user answers; returns its id (for /oauth/consent?req=)."""
    raw = _new()
    now = _db._now()
    with _db.session("write") as c:
        n = c.execute(
            "INSERT INTO oauth_requests(req_hash, client_id, redirect_uri, state, code_challenge, scope, created_at) "
            "SELECT %s,%s,%s,%s,%s,%s,%s WHERE (SELECT count(*) FROM oauth_requests WHERE created_at > %s) < %s",
            (
                _hash(raw),
                params["client_id"],
                params["redirect_uri"],
                params.get("state") or "",
                params["code_challenge"],
                SCOPE,
                now,
                now - REQUEST_TTL_SECS,
                MAX_REQUESTS,
            ),
        ).rowcount
        c.execute("UPDATE oauth_clients SET last_used_at=%s WHERE client_id=%s", (now, params["client_id"]))
    if n != 1:
        raise OAuthError("temporarily_unavailable", "too many authorizations in progress", status=429)
    return raw


def _live_request(c, raw, take):
    if not isinstance(raw, str) or not raw or len(raw) > 100:
        return None
    sql = (
        "DELETE FROM oauth_requests r USING oauth_clients c WHERE r.req_hash=%s AND c.client_id=r.client_id "
        "RETURNING r.*, c.client_name"
        if take
        else "SELECT r.*, c.client_name FROM oauth_requests r JOIN oauth_clients c USING (client_id) WHERE r.req_hash=%s"
    )
    row = c.execute(sql, (_hash(raw),)).fetchone()
    if row is None or _db._now() - row["created_at"] > REQUEST_TTL_SECS:
        return None
    return dict(row)


def pending(raw):
    """The waiting request (with client_name) for the consent page, or None."""
    with _db.session("auto") as c:
        return _live_request(c, raw, take=False)


def role_allowed(c, user_id, role):
    """The same rule as API tokens: worker for anyone, orchestrator for owners and board admins."""
    if role not in ROLES:
        return False
    if role == "worker":
        return True
    if c.execute("SELECT 1 FROM users WHERE id=%s AND is_owner", (user_id,)).fetchone():
        return True
    # memberships are flat: every member of a board administers it
    return c.execute("SELECT 1 FROM board_members WHERE user_id=%s LIMIT 1", (user_id,)).fetchone() is not None


def decide(raw, user_id, allow, role):
    """The user's answer on the consent page. Returns the URL to send the browser to (the client's redirect URI
    with a code, or with error=access_denied). Raises OAuthError for an unknown/used request (400) or a role the
    user may not grant (403); the request is kept in that case so the user can choose again."""
    with _db.session("write") as c:
        if allow and role not in ROLES:
            raise OAuthError("invalid_request", "role must be worker or orchestrator")
        if allow and not role_allowed(c, user_id, role):
            raise OAuthError("access_denied", "only an owner or a board admin can grant the orchestrator role", 403)
        req = _live_request(c, raw, take=True)
        if req is None:
            raise OAuthError("invalid_request", "this authorization request is unknown, used or expired")
        params = {"state": req["state"] or None}
        if not allow:
            return with_query(req["redirect_uri"], {"error": "access_denied", **params})
        code = _new()
        c.execute(
            "INSERT INTO oauth_codes(code_hash, client_id, user_id, role, redirect_uri, code_challenge, scope, created_at) "
            "VALUES(%s,%s,%s,%s,%s,%s,%s,%s)",
            (
                _hash(code),
                req["client_id"],
                user_id,
                role,
                req["redirect_uri"],
                req["code_challenge"],
                req["scope"],
                _db._now(),
            ),
        )
    return with_query(req["redirect_uri"], {"code": code, **params})


# --- token endpoint --------------------------------------------------------------------------


def _pkce_ok(verifier, challenge):
    if not isinstance(verifier, str) or not _VERIFIER_RE.match(verifier):
        return False
    digest = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return hmac.compare_digest(digest, challenge)


def _mint(c, grant_id, user_id, role, client_name, refresh):
    """An access token for the grant plus the token response (inside the caller's transaction)."""
    now = _db._now()
    access, _ = tokens.create(
        user_id, f"OAuth: {client_name}"[:NAME_MAX], role, expires_at=now + ACCESS_TTL_SECS, grant_id=grant_id, c=c
    )
    return {
        "access_token": access,
        "token_type": "Bearer",
        "expires_in": ACCESS_TTL_SECS,
        "refresh_token": refresh,
        "scope": SCOPE,
    }


def exchange_code(client_id, code, redirect_uri, verifier):
    """grant_type=authorization_code. The code is used up by the first attempt, right or wrong."""
    if not isinstance(code, str) or not code or len(code) > 100:
        raise OAuthError("invalid_grant", "invalid authorization code")
    with _db.session("write") as c:
        row = c.execute(
            "DELETE FROM oauth_codes o USING oauth_clients c WHERE o.code_hash=%s AND c.client_id=o.client_id "
            "RETURNING o.*, c.client_name",
            (_hash(code),),
        ).fetchone()
    if (
        row is None
        or _db._now() - row["created_at"] > CODE_TTL_SECS
        or row["client_id"] != client_id
        or row["redirect_uri"] != redirect_uri
        or not _pkce_ok(verifier, row["code_challenge"])
    ):
        raise OAuthError("invalid_grant", "invalid authorization code")
    refresh = _new(REFRESH_PREFIX)
    now = _db._now()
    try:
        with _db.session("write") as c:
            gid = c.execute(
                "INSERT INTO oauth_grants(client_id, user_id, role, scope, refresh_hash, created_at, last_used_at, expires_at) "
                "VALUES(%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id",
                (
                    row["client_id"],
                    row["user_id"],
                    row["role"],
                    row["scope"],
                    _hash(refresh),
                    now,
                    now,
                    now + GRANT_TTL_SECS,
                ),
            ).fetchone()["id"]
            c.execute("UPDATE oauth_clients SET last_used_at=%s WHERE client_id=%s", (now, row["client_id"]))
            return _mint(c, gid, row["user_id"], row["role"], row["client_name"], refresh)
    except authz.PermissionDenied:  # disabled user, or no longer allowed the role
        raise OAuthError("invalid_grant", "the user can no longer be granted this access") from None


def refresh(client_id, refresh_token):
    """grant_type=refresh_token: rotate the refresh token and mint a new access token."""
    if not isinstance(refresh_token, str) or not refresh_token.startswith(REFRESH_PREFIX) or len(refresh_token) > 100:
        raise OAuthError("invalid_grant", "invalid refresh token")
    h = _hash(refresh_token)
    now = _db._now()
    new = _new(REFRESH_PREFIX)
    leaked = None
    try:
        with _db.session("write") as c:
            row = c.execute(
                "SELECT g.*, c.client_name FROM oauth_grants g JOIN oauth_clients c USING (client_id) "
                "WHERE g.refresh_hash=%s FOR UPDATE OF g",
                (h,),
            ).fetchone()
            if row is not None:
                if row["client_id"] != client_id or row["revoked_at"] is not None or row["expires_at"] <= now:
                    raise OAuthError("invalid_grant", "invalid refresh token")
                c.execute(
                    "UPDATE oauth_grants SET prev_refresh_hash=refresh_hash, refresh_hash=%s, rotated_at=%s, "
                    "last_used_at=%s, expires_at=%s WHERE id=%s",
                    (_hash(new), now, now, now + GRANT_TTL_SECS, row["id"]),
                )
                _spend(c, row["id"], h, now)
                c.execute("UPDATE oauth_clients SET last_used_at=%s WHERE client_id=%s", (now, client_id))
                return _mint(c, row["id"], row["user_id"], row["role"], row["client_name"], new)
            old = c.execute(
                "SELECT id, rotated_at, revoked_at FROM oauth_grants WHERE prev_refresh_hash=%s", (h,)
            ).fetchone()
            if old is not None:
                # the token of the last rotation: inside the grace window it is only refused, several
                # processes of one client may refresh at once
                if old["revoked_at"] is None and now - (old["rotated_at"] or 0) > REUSE_GRACE_SECS:
                    leaked = old["id"]
            else:
                # a token of an earlier rotation: it was spent, so whoever presents it now holds a copy
                spent = c.execute(
                    "SELECT u.grant_id, g.revoked_at FROM oauth_refresh_used u "
                    "JOIN oauth_grants g ON g.id=u.grant_id WHERE u.token_hash=%s",
                    (h,),
                ).fetchone()
                if spent is not None and spent["revoked_at"] is None:
                    leaked = spent["grant_id"]
    except authz.PermissionDenied:
        raise OAuthError("invalid_grant", "the user can no longer be granted this access") from None
    if leaked is not None:
        log.warning("oauth refresh token reused after rotation grant=%s: grant revoked", leaked)
        _revoke(leaked)
    raise OAuthError("invalid_grant", "invalid refresh token")


def _spend(c, grant_id, token_hash, now):
    """Remember the refresh token a grant has just spent (inside the caller's transaction). `prev_refresh_hash`
    holds one generation only, so without this a replay of an older token matches no grant at all."""
    c.execute(
        "INSERT INTO oauth_refresh_used(grant_id, token_hash, used_at) VALUES(%s,%s,%s) "
        "ON CONFLICT (grant_id, token_hash) DO NOTHING",
        (grant_id, token_hash, now),
    )


def _revoke(grant_id, user_id=None):
    """Revoke a grant and its access tokens; returns True when a live grant was revoked."""
    now = _db._now()
    with _db.session("write") as c:
        n = c.execute(
            "UPDATE oauth_grants SET revoked_at=%s WHERE id=%s AND revoked_at IS NULL"
            + (" AND user_id=%s" if user_id is not None else ""),
            (now, grant_id, user_id) if user_id is not None else (now, grant_id),
        ).rowcount
        c.execute("UPDATE api_tokens SET revoked_at=%s WHERE grant_id=%s AND revoked_at IS NULL", (now, grant_id))
    tokens.clear_cache()  # this replica forgets at once; others within tokens.CACHE_TTL_SECS
    return n == 1


def revoke_token(token, client_id):
    """RFC 7009 for refresh tokens: revoke the grant behind `token` when it belongs to `client_id`. Unknown tokens
    are not an error (the endpoint always answers 200)."""
    if not isinstance(token, str) or not token.startswith(REFRESH_PREFIX) or len(token) > 100:
        return
    with _db.session("auto") as c:
        row = c.execute(
            "SELECT id, client_id FROM oauth_grants WHERE refresh_hash=%s OR prev_refresh_hash=%s",
            (_hash(token), _hash(token)),
        ).fetchone()
    if row is not None and row["client_id"] == client_id:
        _revoke(row["id"])


# --- connected apps and housekeeping ---------------------------------------------------------


def grants_for_user(user_id):
    """The user's live grants (connected apps), newest first; never a token or its hash."""
    with _db.session("auto") as c:
        rows = c.execute(
            "SELECT g.id, c.client_name, g.role, g.created_at, g.last_used_at, g.expires_at "
            "FROM oauth_grants g JOIN oauth_clients c USING (client_id) "
            "WHERE g.user_id=%s AND g.revoked_at IS NULL AND g.expires_at > %s ORDER BY g.id DESC",
            (user_id, _db._now()),
        ).fetchall()
    return [dict(r) for r in rows]


def revoke_grant(grant_id, user_id):
    """Revoke one of the user's own grants; False when it is not theirs, unknown or already revoked."""
    return _revoke(grant_id, user_id)


def purge_expired():
    """Delete expired requests and codes, dead grants and access tokens after KEEP_DEAD_SECS, idle clients."""
    now = _db._now()
    dead = now - KEEP_DEAD_SECS
    with _db.session("write") as c:
        c.execute("DELETE FROM oauth_requests WHERE created_at <= %s", (now - REQUEST_TTL_SECS,))
        c.execute("DELETE FROM oauth_codes WHERE created_at <= %s", (now - CODE_TTL_SECS,))
        c.execute(
            "DELETE FROM api_tokens WHERE grant_id IS NOT NULL AND (expires_at <= %s OR revoked_at <= %s)", (dead, dead)
        )
        c.execute("DELETE FROM oauth_grants WHERE expires_at <= %s OR revoked_at <= %s", (dead, dead))
        # the spent hashes of a live grant: the newest USED_HISTORY_MAX of them, and none older than the TTL
        c.execute(
            "DELETE FROM oauth_refresh_used u WHERE u.used_at <= %s OR u.id IN ("
            "SELECT id FROM (SELECT id, row_number() OVER (PARTITION BY grant_id ORDER BY id DESC) AS rn "
            "FROM oauth_refresh_used) t WHERE rn > %s)",
            (now - USED_HISTORY_TTL_SECS, USED_HISTORY_MAX),
        )
        c.execute(
            "DELETE FROM oauth_clients c WHERE NOT EXISTS (SELECT 1 FROM oauth_grants g WHERE g.client_id = c.client_id) "
            "AND ((c.last_used_at IS NULL AND c.created_at <= %s) OR c.last_used_at <= %s)",
            (now - UNUSED_CLIENT_SECS, now - CLIENT_IDLE_SECS),
        )
