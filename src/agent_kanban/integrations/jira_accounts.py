"""Per-user Jira accounts: encrypted Atlassian tokens with a race-safe refresh.

One `jira_accounts` row per user. Both tokens are sealed with `auth.secretbox` under the AAD
`jira:<user_id>:access` / `jira:<user_id>:refresh`, so a blob copied onto another user's row does not open.
Nothing this module returns carries a token or ciphertext, except `access_token()`, whose whole purpose is to
hand the push job a usable access token in memory.

Refresh: Atlassian refresh tokens ROTATE, and reusing an old one fails with `invalid_grant`. With
several pods refreshing at once, all but one would kill the account. So:

    unlocked read -> fresh? return it
    else a dedicated short transaction: SET LOCAL lock_timeout='15s'; SELECT ... FOR UPDATE
         -> re-check (someone may have refreshed while we waited) -> refresh -> save the new pair -> commit

`needs_reconnect` is set only by compare-and-set on the `refresh_ct` that was actually sent, so a stale
loser never flips an account that a winner just refreshed. This never runs inside the core pipeline.
"""

import json

from agent_kanban.auth import secretbox
from agent_kanban.integrations import jira
from agent_kanban.storage import db

REFRESH_MARGIN_SECS = 60  # refresh when the access token has less than this left
LOCK_TIMEOUT = "15s"
_LOCK_NOT_AVAILABLE = "55P03"

_COLS = (
    "a.user_id, a.cloud_id, a.site_url, a.access_ct, a.refresh_ct, a.access_expires_at, a.status, "
    "u.disabled AS user_disabled"
)


def _aad(user_id, kind):
    return f"jira:{int(user_id)}:{kind}"


def _requeue_stmt(user_id, now):
    """Push rows parked because this user had no usable token go back to the queue, due now."""
    return (
        "UPDATE jira_sync SET state='queued', attempts=0, next_at=%s, last_error_code='', updated_at=%s "
        "WHERE state='waiting_user' AND pending_user_id=%s",
        (now, now, int(user_id)),
    )


def _public_sites(sites):
    out = []
    for s in sites or ():
        if isinstance(s, dict) and jira.valid_cloud_id(s.get("cloud_id")):
            out.append(
                {"cloud_id": s["cloud_id"], "url": str(s.get("url") or ""), "name": str(s.get("name") or "")[:200]}
            )
    return out


def save_from_exchange(user_id, tokens, sites):
    """Store the tokens of a fresh OAuth exchange. `sites` is `jira.accessible_resources()`: one site ->
    status `ok` on it; several -> `pick_site` with the list kept for `pick_site()`. Raises ValueError when no
    site is accessible. Re-queues the user's `waiting_user` pushes when the account becomes `ok`. Returns
    `status(user_id)`."""
    sites = _public_sites(sites)
    if not sites:
        raise ValueError("no accessible Jira site")
    at, rt = tokens.get("access_token"), tokens.get("refresh_token")
    if not isinstance(at, str) or not at or not isinstance(rt, str) or not rt:
        raise ValueError("incomplete Jira tokens")
    access_ct = secretbox.seal(at, _aad(user_id, "access"))
    refresh_ct = secretbox.seal(rt, _aad(user_id, "refresh"))
    now = db._now()
    expires_at = now + int(tokens.get("expires_in") or 3600)
    if len(sites) == 1:
        state, cloud_id, site_url, sites_json = "ok", sites[0]["cloud_id"], sites[0]["url"], None
    else:
        state, cloud_id, site_url, sites_json = "pick_site", None, "", json.dumps(sites)
    stmts = [
        (
            "INSERT INTO jira_accounts (user_id, cloud_id, site_url, scopes, access_ct, refresh_ct, "
            "access_expires_at, status, sites, last_error_code, created_at, updated_at) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,'',%s,%s) "
            "ON CONFLICT (user_id) DO UPDATE SET cloud_id=EXCLUDED.cloud_id, site_url=EXCLUDED.site_url, "
            "scopes=EXCLUDED.scopes, access_ct=EXCLUDED.access_ct, refresh_ct=EXCLUDED.refresh_ct, "
            "access_expires_at=EXCLUDED.access_expires_at, status=EXCLUDED.status, sites=EXCLUDED.sites, "
            "last_error_code='', updated_at=EXCLUDED.updated_at",
            (
                int(user_id),
                cloud_id,
                site_url,
                str(tokens.get("scope") or ""),
                access_ct,
                refresh_ct,
                expires_at,
                state,
                sites_json,
                now,
                now,
            ),
        )
    ]
    if state == "ok":
        stmts.append(_requeue_stmt(user_id, now))
    with db.session("write") as c:
        c.batch(*stmts, last=True)
    return status(user_id)


def pick_site(user_id, cloud_id):
    """Choose one of the sites offered by a `pick_site` account. Raises LookupError (no account) or
    ValueError (cloud id not offered). Re-queues the user's `waiting_user` pushes. Returns `status()`."""
    if not jira.valid_cloud_id(cloud_id):
        raise ValueError("invalid Jira cloud id")
    with db.session("write") as c:
        row = c.execute("SELECT sites FROM jira_accounts WHERE user_id=%s FOR UPDATE", (int(user_id),)).fetchone()
        if row is None:
            raise LookupError("no Jira account")
        try:
            offered = json.loads(row["sites"] or "[]")
        except (TypeError, ValueError):
            offered = []
        site = next(
            (s for s in _public_sites(offered if isinstance(offered, list) else []) if s["cloud_id"] == cloud_id), None
        )
        if site is None:
            raise ValueError("cloud id is not one of the account's sites")
        now = db._now()
        c.batch(
            (
                "UPDATE jira_accounts SET cloud_id=%s, site_url=%s, status='ok', sites=NULL, last_error_code='', "
                "updated_at=%s WHERE user_id=%s",
                (site["cloud_id"], site["url"], now, int(user_id)),
            ),
            _requeue_stmt(user_id, now),
            last=True,
        )
    return status(user_id)


def status(user_id):
    """{connected, status, site_url} for the user, plus `sites` (cloud_id, url, name) while the status is
    `pick_site` so a UI can offer them. Never tokens or ciphertext."""
    with db.session("read") as c:
        row = c.execute(
            "SELECT status, site_url, sites FROM jira_accounts WHERE user_id=%s", (int(user_id),)
        ).fetchone()
    if row is None:
        return {"connected": False, "status": None, "site_url": None}
    out = {"connected": row["status"] == "ok", "status": row["status"], "site_url": row["site_url"] or None}
    if row["status"] == "pick_site":
        try:
            out["sites"] = _public_sites(json.loads(row["sites"] or "[]"))
        except (TypeError, ValueError):
            out["sites"] = []
    return out


def disconnect(user_id, *, http=None):
    """Revoke the refresh token at Atlassian (best effort) and delete the row. Returns True if a row existed."""
    with db.session("read") as c:
        row = c.execute("SELECT refresh_ct FROM jira_accounts WHERE user_id=%s", (int(user_id),)).fetchone()
    if row is None:
        return False
    if row["refresh_ct"] and jira.configured():
        try:
            jira.revoke(secretbox.open_(row["refresh_ct"], _aad(user_id, "refresh")), http=http)
        except (jira.JiraError, secretbox.SecretboxError, ValueError):
            pass  # best effort: the row goes either way, and the token dies at Atlassian on its own schedule
    with db.session("write") as c:
        c.execute("DELETE FROM jira_accounts WHERE user_id=%s", (int(user_id),), last=True)
    return True


def _usable(row):
    return row is not None and not row["user_disabled"] and row["status"] == "ok" and bool(row["cloud_id"])


def _fresh(row, now):
    return row["access_expires_at"] is not None and row["access_expires_at"] > now + REFRESH_MARGIN_SECS


def _open_access(row):
    try:
        return secretbox.open_(row["access_ct"], _aad(row["user_id"], "access"))
    except secretbox.SecretboxError:
        return None


def mark_needs_reconnect_stmt(user_id, used_refresh_ct, code="invalid_grant"):
    """Compare-and-set: flip to `needs_reconnect` only if the row still holds the refresh token we sent."""
    return (
        "UPDATE jira_accounts SET status='needs_reconnect', last_error_code=%s, updated_at=%s "
        "WHERE user_id=%s AND refresh_ct=%s AND status='ok'",
        (code, db._now(), int(user_id), used_refresh_ct),
    )


def access_token(user_id, *, http=None):
    """(access_token, cloud_id) for the user, refreshing under a row lock when it is about to expire.

    None when there is no account, it is not `ok` (pick_site / needs_reconnect), the user is disabled,
    encryption is off, a stored blob does not open, or another pod held the lock longer than 15 s.
    A dead refresh token (`invalid_grant`) marks the account `needs_reconnect` and returns None. Transient
    refresh failures (network, 5xx, 429) raise `jira.JiraError` so the caller backs off instead; any other
    failure during the refresh (database, sealing) raises `jira.JiraError("internal")`.

    Every failure is re-raised from THIS frame, after the frames that held the refresh token, the client
    secret (the token request body) and the sealed blobs are gone, with no chained cause: a traceback that
    reaches Sentry (which records frame locals) or a log carries no secret."""
    if not secretbox.enabled():
        return None
    uid = int(user_id)
    got = _cached_token(uid)
    if got is not _REFRESH:
        return got
    try:
        return _refresh_locked(uid, http)
    except jira.JiraError as e:
        code, retry_after = e.code, e.retry_after
    except Exception as e:
        if getattr(e, "sqlstate", None) == _LOCK_NOT_AVAILABLE:
            return None  # another pod is refreshing and slow: skip this round, never refresh concurrently
        code, retry_after = "internal", None
    raise jira.JiraError(code, retry_after=retry_after)


_REFRESH = object()  # _cached_token(): the stored access token is (nearly) expired or does not open


def _cached_token(uid):
    """(token, cloud_id) from the unlocked read when the stored access token is fresh, None when the account
    is unusable, else _REFRESH. Kept apart from access_token() so the row (sealed blobs) never sits in a frame
    an exception passes through."""
    with db.session("read") as c:
        row = c.execute(
            f"SELECT {_COLS} FROM jira_accounts a JOIN users u ON u.id=a.user_id WHERE a.user_id=%s", (uid,)
        ).fetchone()
    if not _usable(row):
        return None
    if _fresh(row, db._now()):
        token = _open_access(row)
        if token is not None:
            return token, row["cloud_id"]
    return _REFRESH


def _refresh_locked(uid, http):
    with db.session("write") as c:
        _, cur = c.batch(
            (f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'", None),
            (
                f"SELECT {_COLS} FROM jira_accounts a JOIN users u ON u.id=a.user_id WHERE a.user_id=%s FOR UPDATE OF a",
                (uid,),
            ),
        )
        row = cur.fetchone()
        if not _usable(row):
            return None
        if _fresh(row, db._now()):  # refreshed by someone else while we waited for the lock
            token = _open_access(row)
            if token is not None:
                return token, row["cloud_id"]
        used_ct = row["refresh_ct"]
        try:
            refresh_token = secretbox.open_(used_ct, _aad(uid, "refresh"))
        except secretbox.SecretboxError:
            return None
        try:
            tokens = jira.refresh(refresh_token, http=http)
        except jira.JiraError as e:
            if e.code == "invalid_grant":
                c.execute(*mark_needs_reconnect_stmt(uid, used_ct), last=True)
                return None
            c.execute(
                "UPDATE jira_accounts SET last_error_code=%s, updated_at=%s WHERE user_id=%s",
                (e.code, db._now(), uid),
                last=True,
            )
            raise
        now = db._now()
        sets, args = (
            ["access_ct=%s", "refresh_ct=%s", "access_expires_at=%s"],
            [
                secretbox.seal(tokens["access_token"], _aad(uid, "access")),
                secretbox.seal(tokens["refresh_token"], _aad(uid, "refresh")),
                now + int(tokens["expires_in"]),
            ],
        )
        if tokens["scope"]:
            sets.append("scopes=%s")
            args.append(tokens["scope"])
        c.execute(
            f"UPDATE jira_accounts SET {', '.join(sets)}, last_error_code='', updated_at=%s WHERE user_id=%s",
            (*args, now, uid),
            last=True,
        )
        return tokens["access_token"], row["cloud_id"]
