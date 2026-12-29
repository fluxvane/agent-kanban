"""Users and their links to identity providers. Stdlib + psycopg (via db).

`user_id` is internal and independent of the IdP's `sub`: adding a second provider later is one
more `auth_identities` row for the same user, tasks and events keep their keys.
"""

from datetime import UTC, datetime

from agent_kanban.storage import db as _db

_USER_COLS = "id, email, name, is_owner, created_at, last_login_at, disabled"


ACTIVITY_KEEP_DAYS = 400  # more than a year, so that a month can be compared with the same one a year before


def utc_day(ts):
    return datetime.fromtimestamp(ts, UTC).strftime("%Y-%m-%d")


def activity_stmt(sql, args, now, agent=False):
    """The statement `sql` (a write of one row that has a user_id) that also notes that its user was active today: one
    round trip for both. Only the day is kept, and whether one of their agents called (`agent`), for the Admin page's
    counts (core/usage.py): tokens come and go, so they cannot tell."""
    seen = "DO UPDATE SET agent=TRUE WHERE NOT user_activity.agent" if agent else "DO NOTHING"
    return (
        f"WITH seen AS ({sql} RETURNING user_id) "
        "INSERT INTO user_activity(day, user_id, agent) SELECT %s, user_id, %s FROM seen "
        f"ON CONFLICT (day, user_id) {seen}",
        (*args, utc_day(now), agent),
    )


def purge_activity():
    """Forget days older than ACTIVITY_KEEP_DAYS; returns how many rows went."""
    oldest = utc_day(_db._now() - ACTIVITY_KEEP_DAYS * 86400)
    with _db.session("write") as c:
        return c.execute("DELETE FROM user_activity WHERE day < %s", (oldest,)).rowcount


def _norm_email(email):
    return (email or "").strip()


def upsert_user(provider, issuer, subject, email, name):
    """Return the user (dict: id, email, name, is_owner, created_at, last_login_at, disabled) for an
    identity that just logged in, creating or linking as needed, and stamp last_login_at.

    Lookup order: (issuer, subject) -> existing user with the same email (case-insensitive; the
    caller must pass only an email the IdP verified, else pass '') -> new user. Never grants
    is_owner (that is `authz.apply_bootstrap`). A disabled user is returned as is: the caller
    must refuse the login.

    An email match is refused when that user already has a DIFFERENT identity at the same issuer: one
    IdP account per user per issuer, so a recycled or re-assigned address at the IdP cannot inherit an
    account that belongs to another IdP subject. The newcomer then becomes a separate user without
    the (taken) email."""
    if not issuer or not subject:
        raise ValueError("issuer and subject are required")
    email = _norm_email(email)
    name = (name or "").strip()
    now = _db._now()
    with _db.session("write") as c:
        row = c.execute(
            "SELECT user_id FROM auth_identities WHERE issuer=%s AND subject=%s", (issuer, subject)
        ).fetchone()
        uid = row["user_id"] if row else None
        if uid is None and email:
            r = c.execute("SELECT id FROM users WHERE lower(email)=lower(%s)", (email,)).fetchone()
            uid = r["id"] if r else None
            if (
                uid is not None
                and c.execute("SELECT 1 FROM auth_identities WHERE user_id=%s AND issuer=%s", (uid, issuer)).fetchone()
            ):
                uid, email = None, ""  # the address belongs to another subject of this issuer
        if uid is None:
            r = c.execute(
                "INSERT INTO users(email, name, created_at, last_login_at) VALUES(%s,%s,%s,%s) "
                "ON CONFLICT DO NOTHING RETURNING id",
                (email, name, now, now),
            ).fetchone()
            if r is None:  # lost a race on the unique email: the winner's row is there now
                r = c.execute("SELECT id FROM users WHERE lower(email)=lower(%s)", (email,)).fetchone()
            uid = r["id"]
        c.execute(
            "INSERT INTO auth_identities(provider, issuer, subject, user_id) VALUES(%s,%s,%s,%s) "
            "ON CONFLICT (issuer, subject) DO NOTHING",
            (provider, issuer, subject, uid),
        )
        user = c.execute(
            "UPDATE users SET last_login_at=%s, name=CASE WHEN %s <> '' THEN %s ELSE name END, "
            "email=CASE WHEN %s <> '' AND NOT EXISTS (SELECT 1 FROM users o WHERE lower(o.email)=lower(%s) "
            "AND o.id <> users.id) THEN %s ELSE email END "
            f"WHERE id=%s RETURNING {_USER_COLS}",
            (now, name, name, email, email, email, uid),
        ).fetchone()
        return dict(user)


def get_user(user_id):
    """The user dict, or None."""
    with _db.session("auto") as c:
        row = c.execute(f"SELECT {_USER_COLS} FROM users WHERE id=%s", (user_id,)).fetchone()
        return dict(row) if row else None


def is_disabled(user_id):
    """True for a disabled user and for one that does not exist (fail closed)."""
    with _db.session("auto") as c:
        row = c.execute("SELECT disabled FROM users WHERE id=%s", (user_id,)).fetchone()
        return True if row is None else bool(row["disabled"])


def set_disabled(user_id, disabled=True):
    """Disable/enable a user. A disabled user's sessions and tokens stop resolving (token lookups
    may lag by the 60 s token cache; see tokens.lookup)."""
    with _db.session("write") as c:
        n = c.execute("UPDATE users SET disabled=%s WHERE id=%s", (bool(disabled), user_id)).rowcount
    from agent_kanban.auth import tokens  # lazy: tokens imports authz, identity stays import-light

    tokens.clear_cache()
    return n == 1


def invite_user(email):
    """The user (dict) that owns `email`, creating a placeholder row (no identity, no login yet) when there
    is none. The placeholder is claimed by `upsert_user` on the first login whose IdP-VERIFIED email
    matches; until then it only exists so a board admin can grant it a role. Raises ValueError for a
    malformed address."""
    email = _norm_email(email)
    if not valid_email(email):
        raise ValueError("a valid email address is required")
    now = _db._now()
    with _db.session("write") as c:
        row = c.execute(f"SELECT {_USER_COLS} FROM users WHERE lower(email)=lower(%s)", (email,)).fetchone()
        if row is None:
            row = c.execute(
                f"INSERT INTO users(email, name, created_at) VALUES(%s,'',%s) ON CONFLICT DO NOTHING RETURNING {_USER_COLS}",
                (email, now),
            ).fetchone()
        if row is None:  # lost a race on the unique email
            row = c.execute(f"SELECT {_USER_COLS} FROM users WHERE lower(email)=lower(%s)", (email,)).fetchone()
        return dict(row)


def valid_email(email):
    """Deliberately plain: 3-254 printable ASCII chars, one '@' with something on both sides, a dot in the
    domain, no whitespace/control characters. Deliverability is the IdP's business."""
    if not isinstance(email, str) or not 3 <= len(email) <= 254:
        return False
    if not all(0x21 <= ord(ch) <= 0x7E for ch in email):
        return False
    local, sep, domain = email.rpartition("@")
    return bool(sep and local and "." in domain and not domain.startswith(".") and not domain.endswith("."))
