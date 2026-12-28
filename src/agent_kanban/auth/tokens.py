"""Personal API tokens `akt_<32 urlsafe chars>`.

The raw token is shown once at creation; only its SHA-256 hex is stored. The `akt_` prefix lets
secret scanners catch leaks. A token is the issuing user's authority: the same as being
signed in. The role column stays for the check constraint and is always worker.

`lookup` keeps a 60 s in-process cache keyed by the hash. Revoking in this process invalidates
the entry at once; a revoke or user-disable made by another process takes up to
CACHE_TTL_SECS to be seen here. `last_used_at` is written at most once a minute per token.
"""

import hashlib
import secrets
import threading

from agent_kanban.auth import identity
from agent_kanban.auth.authz import PermissionDenied, Principal
from agent_kanban.storage import db as _db

PREFIX = "akt_"
ROLES = ("worker", "orchestrator")
CACHE_TTL_SECS = 60
TOUCH_MIN_INTERVAL_SECS = 60

_PUBLIC_COLS = "id, user_id, name, role, created_at, last_used_at, expires_at, revoked_at"

_cache = {}  # token_hash -> {"until", "principal", "id", "touched"}
_cache_lock = threading.Lock()


def _hash(raw):
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def clear_cache():
    with _cache_lock:
        _cache.clear()


def _invalidate_id(token_id):
    with _cache_lock:
        for h in [h for h, e in _cache.items() if e["id"] == token_id]:
            del _cache[h]


def create(user_id, name, role="worker", expires_at=None, grant_id=None, c=None):
    """Mint a token for `user_id`; returns (raw, row). `raw` is never retrievable again. `grant_id` marks
    an OAuth access token (auth/oauth.py); `c` runs it inside the caller's write transaction.

    `role` is accepted and ignored: every token has the same rule as a login."""
    name = (name or "").strip()
    if not name:
        raise ValueError("token name is required")
    if len(name) > 100:
        raise ValueError("name is too long (100 characters at most)")
    now = _db._now()
    if expires_at is not None and expires_at <= now:
        raise ValueError("expires_at must be in the future")
    raw = PREFIX + secrets.token_urlsafe(24)  # 24 bytes -> exactly 32 urlsafe chars
    if c is not None:
        return raw, _insert(c, raw, user_id, name, role, now, expires_at, grant_id)
    with _db.session("write") as c:
        return raw, _insert(c, raw, user_id, name, role, now, expires_at, grant_id)


def _insert(c, raw, user_id, name, role, now, expires_at, grant_id):
    user = c.execute("SELECT disabled FROM users WHERE id=%s", (user_id,)).fetchone()
    if user is None or user["disabled"]:
        raise PermissionDenied("user not found or disabled")
    row = c.execute(
        "INSERT INTO api_tokens(user_id, name, token_hash, role, created_at, expires_at, grant_id) "
        f"VALUES(%s,%s,%s,%s,%s,%s,%s) RETURNING {_PUBLIC_COLS}",
        (user_id, name, _hash(raw), "worker", now, expires_at, grant_id),
    ).fetchone()
    return dict(row)


def lookup(raw):
    """The token's Principal (kind 'token'), or None for an unknown, malformed, revoked or expired
    token and for a disabled user."""
    if not raw or not isinstance(raw, str) or not raw.startswith(PREFIX):
        return None
    h = _hash(raw)
    now = _db._now()
    with _cache_lock:
        hit = _cache.get(h)
        if hit is not None:
            if now < hit["until"]:
                principal, token_id = hit["principal"], hit["id"]
                touch = now - hit["touched"] >= TOUCH_MIN_INTERVAL_SECS
                if touch:
                    hit["touched"] = now
            else:
                del _cache[h]
                hit = None
    if hit is not None:
        if touch:
            _touch(token_id, now)
        return principal
    with _db.session("auto") as c:
        row = c.execute(
            "SELECT t.id, t.role, t.expires_at, t.last_used_at, u.id AS uid, u.name, u.email, u.is_owner "
            "FROM api_tokens t JOIN users u ON u.id = t.user_id "
            "WHERE t.token_hash=%s AND t.revoked_at IS NULL AND NOT u.disabled "
            "AND (t.expires_at IS NULL OR t.expires_at > %s)",
            (h, now),
        ).fetchone()
        if row is None:
            return None
        principal = Principal(
            user_id=row["uid"],
            kind="token",
            is_owner=bool(row["is_owner"]),
            token_role=row["role"],
            name=row["name"] or row["email"] or f"user{row['uid']}",
        )
        last = row["last_used_at"]
        touched = now
        if last is None or now - last >= TOUCH_MIN_INTERVAL_SECS:
            c.execute(*_touch_stmt(row["id"], now))
        else:
            touched = last
    until = now + CACHE_TTL_SECS
    if row["expires_at"] is not None:
        until = min(until, row["expires_at"])
    with _cache_lock:
        _cache[h] = {"until": until, "principal": principal, "id": row["id"], "touched": touched}
    return principal


def _touch_stmt(token_id, now):
    sql = "UPDATE api_tokens SET last_used_at=%s WHERE id=%s"
    return identity.activity_stmt(sql, (now, token_id), now, agent=True)


def _touch(token_id, now):
    with _db.session("auto") as c:
        c.execute(*_touch_stmt(token_id, now))


def revoke(token_id, by_user_id):
    """Revoke one of `by_user_id`'s tokens. Returns True when a live token was revoked, False when
    there is no such token (or it is not yours: indistinct, so ids cannot be probed)."""
    now = _db._now()
    with _db.session("write") as c:
        row = c.execute(
            "UPDATE api_tokens SET revoked_at=%s WHERE id=%s AND revoked_at IS NULL AND user_id=%s RETURNING id",
            (now, token_id, by_user_id),
        ).fetchone()
    _invalidate_id(token_id)
    return row is not None


def list_for_user(user_id):
    """The user's API tokens (never the secret or its hash), newest first; revoked ones included. OAuth access
    tokens (short-lived, one per refresh) are not listed: their grant is (auth/oauth.py `grants_for_user`)."""
    with _db.session("auto") as c:
        rows = c.execute(
            f"SELECT {_PUBLIC_COLS} FROM api_tokens WHERE user_id=%s AND grant_id IS NULL ORDER BY id DESC", (user_id,)
        ).fetchall()
        return [dict(r) for r in rows]
