"""Personal API token routes, for signed-in users only:

    POST   /api/tokens        {name, expires_in_days: 1..365 (default 90)}
                              -> 201 {token, id, name, role, created_at, expires_at}; `token` appears here ONCE
    GET    /api/tokens        the caller's own tokens (never the secret or its hash)
    DELETE /api/tokens/<id>   revoke one of the caller's own tokens
    GET    /api/oauth/grants       the caller's connected apps (OAuth grants)
    DELETE /api/oauth/grants/<id>  revoke one of them: its refresh token and access tokens stop working

A token principal gets 403 on all three: a leaked token must not mint or list its siblings.
Every token has the same rule as the login that created it. `role` in the body is ignored.
The secret is never logged: this module neither prints nor stores it.
"""

import json
import re

from agent_kanban.auth import authz, oauth, tokens

DEFAULT_DAYS = 90
MAX_DAYS = 365
_ID_RE = re.compile(r"^/api/tokens/(\d+)$")
_GRANT_RE = re.compile(r"^/api/oauth/grants/(\d{1,18})$")


def is_item(path):
    """True for /api/tokens/<id>."""
    return _ID_RE.match(path) is not None


def is_grant(path):
    """True for /api/oauth/grants/<id>."""
    return _GRANT_RE.match(path) is not None


def _user(h):
    """The signed-in user's id, or None after sending 401/403."""
    p = authz.current()
    if p is None:
        h._send(401, '{"error":"authentication required"}')
        return None
    if p.kind != "user" or p.user_id is None:
        h._send(403, '{"error":"API tokens are managed by signed-in users in the web UI, not by tokens"}')
        return None
    return p.user_id


def _public(row):
    r = dict(row)
    r["revoked"] = r.get("revoked_at") is not None
    return r


def _days(v):
    if v is None:
        return DEFAULT_DAYS
    if isinstance(v, bool) or not isinstance(v, (int, float)) or int(v) != v or not 1 <= v <= MAX_DAYS:
        raise ValueError(f"expires_in_days must be a whole number of days from 1 to {MAX_DAYS}")
    return int(v)


def create(h, raw):
    uid = _user(h)
    if uid is None:
        return
    try:
        body = json.loads(raw or b"{}")
        if not isinstance(body, dict):
            raise ValueError("body must be a JSON object")
        name = body.get("name")
        if not isinstance(name, str) or not name.strip():
            raise ValueError("name is required")
        if len(name.strip()) > 100:
            raise ValueError("name is too long (100 characters at most)")
        days = _days(body.get("expires_in_days"))
        from agent_kanban.storage import db

        secret, row = tokens.create(uid, name, expires_at=db._now() + days * 86400)
    except authz.PermissionDenied as e:
        return h._send(403, json.dumps({"error": str(e)}))
    except ValueError as e:
        return h._send(400, json.dumps({"error": str(e)}))
    h._send(201, json.dumps({**_public(row), "token": secret}))


def list_own(h):
    uid = _user(h)
    if uid is None:
        return
    h._send(200, json.dumps({"tokens": [_public(r) for r in tokens.list_for_user(uid)]}))


def revoke(h, raw=b""):
    uid = _user(h)
    if uid is None:
        return
    m = _ID_RE.match(h.path.partition("?")[0])
    if not m or not tokens.revoke(int(m.group(1)), uid):
        return h._send(404, '{"error":"not found"}')
    h._send(200, '{"ok":true}')


def list_grants(h):
    uid = _user(h)
    if uid is None:
        return
    h._send(200, json.dumps({"grants": oauth.grants_for_user(uid)}))


def revoke_grant(h, raw=b""):
    uid = _user(h)
    if uid is None:
        return
    m = _GRANT_RE.match(h.path.partition("?")[0])
    if not m or not oauth.revoke_grant(int(m.group(1)), uid):
        return h._send(404, '{"error":"not found"}')
    h._send(200, '{"ok":true}')
