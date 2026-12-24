"""Connect a board to GitLab: OAuth, project list, webhook setup. Stdlib only.

An operator registers one OAuth application on GitLab (scope `api`, the only scope that can create webhooks) and
sets KANBAN_GITLAB_CLIENT_ID / KANBAN_GITLAB_CLIENT_SECRET. The user's token can do anything that user can, so it is
never kept: it lives for at most GRANT_TTL_SECS while the user picks projects, then it is revoked. Until then it is
split: the database holds the token XORed with a random pad of the same length, the browser holds the pad in an
HttpOnly cookie. Either half alone is noise.

What GitLab says is never shown or logged; the user sees one of the fixed messages below.
"""

import base64
import json
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import UTC, datetime

from agent_kanban import config
from agent_kanban.auth import oidc
from agent_kanban.auth.sessions import is_loopback_url
from agent_kanban.integrations import gitlab
from agent_kanban.storage import db as _db

GRANT_TTL_SECS = 900
MAX_TOKEN_BYTES = 2000  # the pad has to fit in a cookie
TIMEOUT_SECS = 10
MAX_RESPONSE_BYTES = 8 << 20
PAGE = 50
IMPORT_DAYS = 30
IMPORT_PAGES = 3  # of 100 merge requests
MAINTAINER = 40


class ConnectError(ValueError):
    """The message is ours and safe to show."""


class NotConnected(ConnectError):
    def __init__(self):
        super().__init__("Your connection has expired. Connect again.")


class NoAccess(ConnectError):
    pass


def base_url():
    host = gitlab.default_host()
    return ("http://" if is_loopback_url("http://" + host) else "https://") + host


def provider():
    """The configured GitLab application, or None."""
    cid = config.setting("gitlab", "client_id", "", env="KANBAN_GITLAB_CLIENT_ID", cast=str).strip()
    secret = config.setting("gitlab", "client_secret", "", env="KANBAN_GITLAB_CLIENT_SECRET", cast=str).strip()
    if not cid or not secret:
        return None
    base = base_url()
    return oidc.Provider(
        name="gitlab",
        label="GitLab",
        issuer=base,
        authorize_url=base + "/oauth/authorize",
        token_url=base + "/oauth/token",
        userinfo_url="",
        logout_url="",
        client_id=cid,
        client_secret=secret,
        scopes="api",
        claim_email="",
        claim_name="",
        claim_email_verified="",
        trust_email=False,
    )


# ---- the short-lived grant ---------------------------------------------------------------------


def save_grant(user_id, token, provider="gitlab"):
    """Keep `token` for GRANT_TTL_SECS; returns the cookie value that is needed to read it back."""
    raw = token.encode()
    if len(raw) > MAX_TOKEN_BYTES:
        raise ConnectError("The provider answered with an unusable token.")
    gid, pad = secrets.token_urlsafe(24), secrets.token_bytes(len(raw))
    with _db.session("write") as c:
        c.execute(
            "INSERT INTO connect_grants(id_hash, user_id, provider, token_ct, created_at) VALUES(%s,%s,%s,%s,%s)",
            (oidc.sha256_hex(gid), user_id, provider, bytes(a ^ b for a, b in zip(raw, pad)).hex(), _db._now()),
        )
    return gid + "." + base64.urlsafe_b64encode(pad).decode().rstrip("=")


def load_grant(cookie, user_id, provider="gitlab"):
    """The token behind a cookie, for the user who connected to `provider`. Raises NotConnected."""
    name, token = _read_grant(cookie, user_id)
    if name != provider:
        raise NotConnected
    return token


def _read_grant(cookie, user_id):
    gid, _, pad = (cookie or "").partition(".")
    with _db.session("auto") as c:
        row = c.execute(
            "SELECT provider, token_ct FROM connect_grants WHERE id_hash=%s AND user_id IS NOT DISTINCT FROM %s::bigint "
            "AND created_at > %s",
            (oidc.sha256_hex(gid), user_id, _db._now() - GRANT_TTL_SECS),
        ).fetchone()
    if row is None:
        raise NotConnected
    try:
        ct, key = bytes.fromhex(row["token_ct"]), base64.urlsafe_b64decode(pad + "=" * (-len(pad) % 4))
        if len(ct) != len(key):
            raise NotConnected
        return row["provider"], bytes(a ^ b for a, b in zip(ct, key)).decode("ascii")
    except ValueError:  # a damaged cookie
        raise NotConnected from None


def take_grant(cookie, user_id):
    """Forget the grant. Returns (provider, token) for the caller to revoke, or None."""
    try:
        found = _read_grant(cookie, user_id)
    except NotConnected:
        return None
    with _db.session("write") as c:
        c.execute("DELETE FROM connect_grants WHERE id_hash=%s", (oidc.sha256_hex(cookie.partition(".")[0]),))
    return found


def purge_grants():
    with _db.session("write") as c:
        return c.execute("DELETE FROM connect_grants WHERE created_at <= %s", (_db._now() - GRANT_TTL_SECS,)).rowcount


# ---- HTTP, shared with github_app.py -----------------------------------------------------------


def http(label, method, url, authorization, body=None):
    """(status, parsed JSON | None). HTTP errors come back as a status; only an unreachable server raises."""
    headers = {"Accept": "application/json", "User-Agent": "agent-kanban"}
    if authorization:
        headers["Authorization"] = authorization
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with oidc._opener.open(req, timeout=TIMEOUT_SECS) as r:  # follows no redirect: the token stays here
            raw, status = r.read(MAX_RESPONSE_BYTES + 1), r.status
    except urllib.error.HTTPError as e:
        e.close()
        return e.code, None
    except (urllib.error.URLError, OSError, ValueError):
        raise ConnectError(f"{label} could not be reached. Try again.") from None
    if len(raw) > MAX_RESPONSE_BYTES:
        raise ConnectError(f"{label}'s answer is too large.")
    try:
        return status, json.loads(raw) if raw else None
    except ValueError:
        raise ConnectError(f"{label} answered something unexpected.") from None


def checked(label, url, token, params=None):
    """The JSON of a GET as the user, or a ConnectError."""
    status, data = http(label, "GET", url + ("?" + urllib.parse.urlencode(params) if params else ""), f"Bearer {token}")
    if status == 401:
        raise NotConnected
    if status in (403, 404):
        raise NoAccess(f"You have no access to that project on {label}.")
    if status == 429:
        raise ConnectError(f"{label} is rate limiting requests. Try again in a minute.")
    if status != 200:
        raise ConnectError(f"{label} could not answer. Try again.")
    return data


# ---- GitLab API --------------------------------------------------------------------------------


def _request(method, path, token, body=None):
    return http("GitLab", method, base_url() + path, f"Bearer {token}" if token else None, body)


def _get(path, token, params=None):
    return checked("GitLab", base_url() + path, token, params)


def revoke(token):
    prov = provider()
    if prov:
        body = {"client_id": prov.client_id, "client_secret": prov.client_secret, "token": token}
        _request("POST", "/oauth/revoke", None, body)


def _project(p):
    return {"id": p["id"], "path": p["path_with_namespace"], "url": p["web_url"]}


def list_projects(token, query=""):
    """Projects the user can create webhooks on (Maintainer or Owner), most recently active first."""
    params = {
        "membership": "true",
        "min_access_level": MAINTAINER,
        "archived": "false",
        "simple": "true",
        "order_by": "last_activity_at",
        "per_page": PAGE,
    }
    if query:
        params.update(search=query, search_namespaces="true")
    data = _get("/api/v4/projects", token, params)
    try:
        return [_project(p) for p in data]
    except (KeyError, TypeError):
        raise ConnectError("GitLab answered something unexpected.") from None


def get_project(token, project_id):
    try:
        return _project(_get(f"/api/v4/projects/{int(project_id)}", token))
    except (KeyError, TypeError):
        raise ConnectError("GitLab answered something unexpected.") from None


def create_hook(token, project_id, url, hook_token):
    """Create the project webhook; returns its id. GitLab allows it to Maintainers only, which is also what
    proves that this user may connect the project."""
    status, data = _request(
        "POST",
        f"/api/v4/projects/{int(project_id)}/hooks",
        token,
        {
            "url": url,
            "token": hook_token,
            "name": "Agent Kanban",
            "push_events": False,
            "merge_requests_events": True,
            "pipeline_events": True,
            "enable_ssl_verification": True,
        },
    )
    if status == 201 and isinstance(data, dict) and isinstance(data.get("id"), int):
        return str(data["id"])
    if status == 401:
        raise NotConnected
    if status in (403, 404):
        raise ConnectError("You need the Maintainer or Owner role on that project to add its webhook.")
    if status in (400, 422):
        raise ConnectError("GitLab refused the webhook: this server's public URL must be reachable from GitLab.")
    raise ConnectError("GitLab could not create the webhook. Try again.")


def delete_hook(token, project_id, hook_ref):
    """True when the hook is gone."""
    status, _ = _request("DELETE", f"/api/v4/projects/{int(project_id)}/hooks/{int(hook_ref)}", token)
    return status in (200, 202, 204, 404)


def recent_mrs(token, project):
    """Merge requests updated in the last IMPORT_DAYS days, as core.repos.import_mrs takes them."""
    since = datetime.fromtimestamp(time.time() - IMPORT_DAYS * 86400, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    out = []
    for page in range(1, IMPORT_PAGES + 1):
        data = _get(
            f"/api/v4/projects/{int(project['id'])}/merge_requests",
            token,
            {"scope": "all", "updated_after": since, "order_by": "updated_at", "per_page": 100, "page": page},
        )
        if not isinstance(data, list):
            raise ConnectError("GitLab answered something unexpected.")
        for mr in data:
            try:
                if mr["state"] in ("opened", "merged", "closed"):
                    at = datetime.fromisoformat(mr["updated_at"]).timestamp()
                    out.append(
                        {"number": int(mr["iid"]), "state": mr["state"], "state_at": at, "head_sha": mr["sha"] or ""}
                    )
            except (KeyError, TypeError, ValueError):
                continue
        if len(data) < 100:
            break
    return out
