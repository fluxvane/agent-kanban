"""Browser sessions. The cookie value is a 256-bit random string; the
database only ever holds its SHA-256 hex, so a leaked table cannot be replayed."""

import hashlib
import secrets
from http.cookies import CookieError, SimpleCookie
from urllib.parse import urlsplit

from agent_kanban import config
from agent_kanban.auth import identity
from agent_kanban.storage import db as _db

TTL_SECS_DEFAULT = 7 * 86400
MAX_AGE_SECS_DEFAULT = 30 * 86400  # absolute lifetime: a session in constant use still ends (a stolen cookie too)
SLIDE_MIN_INTERVAL_SECS = 60  # sliding expiry write happens at most once per this interval

COOKIE_SECURE = (
    "__Host-ak_session"  # HTTPS (everything but loopback): the __Host- prefix pins Secure + Path=/ + no Domain
)
COOKIE_PLAIN = "ak_session"  # http://127.0.0.1 / localhost only: browsers refuse Secure cookies there
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def is_loopback_url(url):
    """True for an http(s) URL whose host is 127.0.0.1 / localhost / ::1."""
    try:
        return (urlsplit(url or "").hostname or "").lower() in LOOPBACK_HOSTS
    except ValueError:
        return False


def cookies_secure():
    """Whether browser cookies carry `Secure` (and the `__Host-` name): always, except when
    KANBAN_PUBLIC_URL is an http loopback URL (local development). Unset PUBLIC_URL -> secure (fail safe).
    Derived from configuration only, never from request headers a client can forge."""
    pub = config.public_url()
    return not (pub and pub.lower().startswith("http://") and is_loopback_url(pub))


def cookie_name(secure=True):
    """Name of the session cookie for the given mode (see COOKIE_SECURE / COOKIE_PLAIN)."""
    return COOKIE_SECURE if secure else COOKIE_PLAIN


def cookie_header(name, value, secure, max_age, same_site="Lax"):
    """A Set-Cookie value: HttpOnly, SameSite=Lax, Path=/, no Domain, Secure unless `secure` is False."""
    parts = [f"{name}={value}", f"Max-Age={int(max_age)}", "Path=/", "HttpOnly", f"SameSite={same_site}"]
    if secure:
        parts.append("Secure")
    return "; ".join(parts)


def session_cookie(raw, secure=None, max_age=TTL_SECS_DEFAULT):
    """Set-Cookie value that installs session `raw`."""
    secure = cookies_secure() if secure is None else secure
    return cookie_header(cookie_name(secure), raw, secure, max_age)


def clear_session_cookie(secure=None):
    """Set-Cookie value that expires the session cookie."""
    secure = cookies_secure() if secure is None else secure
    return cookie_header(cookie_name(secure), "", secure, 0)


def cookie_value(cookie_header_value, name):
    """Value of cookie `name` in a request `Cookie` header, else None (malformed headers count as absent)."""
    if not cookie_header_value:
        return None
    jar = SimpleCookie()
    try:
        jar.load(cookie_header_value)
    except CookieError:
        return None
    morsel = jar.get(name)
    return morsel.value if morsel else None


def request_session(cookie_header_value):
    """The raw session id a request presents, honoring only the cookie name of the current mode (the plain
    name is never read on an https deployment: it is not protected by the __Host- prefix)."""
    return cookie_value(cookie_header_value, cookie_name(cookies_secure()))


def max_age_secs():
    """Absolute session lifetime from login: `[auth] session_max_age_secs` / KANBAN_SESSION_MAX_AGE_SECS, default 30 days."""
    return max(
        1, config.setting("auth", "session_max_age_secs", MAX_AGE_SECS_DEFAULT, env="KANBAN_SESSION_MAX_AGE_SECS")
    )


def _hash(raw):
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def create(user_id, ttl_secs=TTL_SECS_DEFAULT, provider="", verified_email=""):
    """Start a session for `user_id` (`provider`: the login provider, for IdP logout; `verified_email`: the
    address this login proved, which a super admin is recognized by); returns the raw
    cookie value (shown once, never stored)."""
    if ttl_secs <= 0:
        raise ValueError("ttl_secs must be positive")
    raw = secrets.token_urlsafe(32)  # 256 bits
    now = _db._now()
    with _db.session("write") as c:
        insert = (
            "INSERT INTO sessions(id_hash, user_id, created_at, expires_at, last_seen_at, ttl_secs, provider, "
            "verified_email) VALUES(%s,%s,%s,%s,%s,%s,%s,%s)"
        )
        row = (_hash(raw), user_id, now, now + ttl_secs, now, int(ttl_secs), provider, verified_email)
        c.execute(*identity.activity_stmt(insert, row, now))
    return raw


def lookup(raw):
    """The user dict (id, email, name, is_owner, ...) of a live session, else None. Expired
    sessions and sessions of disabled users resolve to None. Expiry slides forward by the
    session's ttl, written at most once a minute per session, but never past created_at + max_age_secs()."""
    if not raw or not isinstance(raw, str):
        return None
    h = _hash(raw)
    now = _db._now()
    max_age = max_age_secs()
    with _db.session("auto") as c:
        row = c.execute(
            "SELECT u.id, u.email, u.name, u.is_owner, u.created_at, u.last_login_at, u.disabled, u.ai_access, "
            "s.verified_email, s.last_seen_at, s.ttl_secs, s.created_at AS s_created FROM sessions s JOIN users u ON u.id = s.user_id "
            "WHERE s.id_hash=%s AND s.expires_at > %s AND s.created_at > %s AND NOT u.disabled",
            (h, now, now - max_age),
        ).fetchone()
        if row is None:
            return None
        if now - row["last_seen_at"] >= SLIDE_MIN_INTERVAL_SECS:
            slide = (now, min(now + row["ttl_secs"], row["s_created"] + max_age), h)
            sql = "UPDATE sessions SET last_seen_at=%s, expires_at=%s WHERE id_hash=%s"
            c.execute(*identity.activity_stmt(sql, slide, now))
        user = dict(row)
        del user["last_seen_at"], user["ttl_secs"], user["s_created"]
        return user


def end(raw):
    """End a session (logout). Returns the provider it was created by ('' when unknown), or None
    when no such session existed."""
    if not raw or not isinstance(raw, str):
        return None
    with _db.session("write") as c:
        row = c.execute("DELETE FROM sessions WHERE id_hash=%s RETURNING provider", (_hash(raw),)).fetchone()
        return None if row is None else row["provider"]


def delete(raw):
    """End a session (logout). True if one existed."""
    return end(raw) is not None


def purge_expired():
    """Delete expired sessions (sliding expiry or absolute lifetime); returns how many."""
    now = _db._now()
    with _db.session("write") as c:
        return c.execute(
            "DELETE FROM sessions WHERE expires_at <= %s OR created_at <= %s", (now, now - max_age_secs())
        ).rowcount
