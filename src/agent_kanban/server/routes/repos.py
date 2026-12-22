"""Repositories of a board: the "Repositories" section of the board page.

    GET    /api/boards/<b>/repos                 {repos, providers}: linked repositories, and what can be connected
    POST   /api/boards/<b>/connect               {provider} -> {url}: start OAuth; the page navigates to `url`
    GET    /auth/connect/callback                GitLab sends the browser back here
    GET    /api/boards/<b>/connect/projects?q=   projects the connected user can add
    POST   /api/boards/<b>/repos                 {project_id}: create the webhook, link, import recent MR states
    PUT    /api/boards/<b>/repos/<id>            {auto_close}
    DELETE /api/boards/<b>/repos/<id>            unlink (and delete the webhook, when still connected)
    DELETE /api/boards/<b>/connect               done: revoke the GitLab token

Everything that changes something needs a board admin. The project is always read back from GitLab with the user's
own token; nothing the browser says about it is trusted. See integrations/connect.py for how the token is kept.
"""

import logging
import re
import secrets
from urllib.parse import quote, unquote

from agent_kanban.auth import authz, oidc, sessions
from agent_kanban.core import boards, repos
from agent_kanban.integrations import connect
from agent_kanban.server.routes import auth as auth_routes

log = logging.getLogger("agent_kanban.connect")

CALLBACK = "/auth/connect/callback"
PURPOSE = "connect"
_ROUTE = re.compile(r"^/api/boards/([^/]+)/(repos|connect|connect/projects|repos/(\d{1,18}))$")
_MESSAGES = {
    "invalid": (400, "This connection link is invalid or has expired. Please start again from the board page."),
    "denied": (400, "The connection was cancelled or refused by GitLab."),
    "idp": (502, "GitLab could not complete the connection. Please try again later."),
    "config": (503, "GitLab is not available on this server."),
}


def _fail(h, kind, headers=()):
    auth_routes._fail(h, kind, headers, _MESSAGES, "Connection failed")


def _cookie_name():
    return "__Host-ak_connect" if sessions.cookies_secure() else "ak_connect"


def _grant_cookie(value, max_age):
    return ("Set-Cookie", sessions.cookie_header(_cookie_name(), value, sessions.cookies_secure(), max_age))


def _sent_cookie(h):
    return sessions.cookie_value(h.headers.get("Cookie"), _cookie_name())


def _user_id():
    return authz.effective().user_id


def _token(h):
    return connect.load_grant(_sent_cookie(h), _user_id())


# ---- GET ---------------------------------------------------------------------------------------


def handle_get(h, path, q):
    """Returns True when the path is one of ours."""
    if path == CALLBACK:
        _callback(h, q)
        return True
    m = _ROUTE.match(path)
    if not m or m.group(3):
        return False
    board, what = unquote(m.group(1)), m.group(2)
    if what == "repos":
        prov = connect.provider()
        rows = repos.list_repos(board)
        for r in rows:
            r["hooks_url"] = r["url"] + "/-/hooks" if r["provider"] == "gitlab" else None
        auth_routes._json(
            h, 200, {"repos": rows, "providers": [{"name": prov.name, "label": prov.label}] if prov else []}
        )
        return True
    if what == "connect/projects":
        boards.require_existing(board, "admin")
        query = (q.get("q") or [""])[0].strip()[:200]
        linked = {(r["host"], r["path"].lower()) for r in repos.list_repos(board)}
        out = connect.list_projects(_token(h), query)
        for p in out:
            p["linked"] = tuple(x.lower() for x in repos.parse_repo(p["url"], "gitlab")[1:]) in linked
        auth_routes._json(h, 200, {"projects": out})
        return True
    return False


def _callback(h, q):
    taken = auth_routes.take_flow(h, q, PURPOSE, _fail, "connect")
    if taken is None:
        return
    flow, clear = taken
    prov = connect.provider()
    code = (q.get("code") or [""])[0]
    if prov is None:
        return _fail(h, "config", clear)
    if "error" in q or not code or len(code) > 2048:
        return _fail(h, "denied", clear)
    try:
        token = oidc.exchange_code(prov, code, flow["code_verifier"], oidc.redirect_uri(CALLBACK))
        cookie = connect.save_grant(flow["user_id"], token)
    except oidc.LoginError as e:
        log.warning("connect failed reason=%s", e.code)
        return _fail(h, "idp", clear)
    except connect.ConnectError:
        return _fail(h, "idp", clear)
    except ValueError as e:  # redirect_uri(): PUBLIC_URL went away mid-flow
        log.error("connect unavailable: %s", e)
        return _fail(h, "config", clear)
    auth_routes._redirect(h, flow["next_path"], [_grant_cookie(cookie, connect.GRANT_TTL_SECS), *clear])


# ---- writes ------------------------------------------------------------------------------------


def dispatch_write(h, method, path, body):
    """Returns True when the path is one of ours. PermissionDenied and ValueError are the caller's to answer."""
    m = _ROUTE.match(path)
    if not m:
        return False
    board, what, repo_id = unquote(m.group(1)), m.group(2), m.group(3)
    boards.require_existing(board, "admin")
    if not isinstance(body, dict):
        raise ValueError("a JSON object is required")
    if what == "connect" and method == "POST":
        _start(h, board, body)
    elif what == "connect" and method == "DELETE":
        connect.end_grant(_sent_cookie(h), _user_id())
        auth_routes._json(h, 200, {"ok": True}, [_grant_cookie("", 0)])
    elif what == "repos" and method == "POST":
        auth_routes._json(h, 200, _add(h, board, body.get("project_id")))
    elif repo_id and method == "PUT":
        repos.set_auto_close(board, int(repo_id), body.get("auto_close"))
        auth_routes._json(h, 200, {"ok": True})
    elif repo_id and method == "DELETE":
        auth_routes._json(h, 200, _remove(h, board, int(repo_id)))
    else:
        auth_routes._json(h, 405, {"error": "method not allowed"})
    return True


def _start(h, board, body):
    if authz.effective().kind == "token":
        raise authz.PermissionDenied("connect from the web page, not with an API token")
    prov = connect.provider()
    if prov is None or body.get("provider") != prov.name:
        raise ValueError("that provider is not configured on this server")
    redirect = oidc.redirect_uri(CALLBACK)
    if not auth_routes.start_allowed(h):
        return
    auth_routes.purge_flows()
    back = f"/?tab=boards&board={quote(board, safe='')}&panel=details&connect={prov.name}"
    flow = auth_routes._start_flow(prov.name, back, PURPOSE, _user_id())
    if flow is None:
        return auth_routes._json(h, 429, {"error": "too many sign-ins in progress"})
    state, nonce, verifier, binder = flow
    secure = sessions.cookies_secure()
    cookie = sessions.cookie_header(auth_routes.flow_cookie_name(secure), binder, secure, auth_routes.FLOW_TTL_SECS)
    url = prov.authorize_redirect(redirect, state, nonce, oidc.code_challenge(verifier))
    auth_routes._json(h, 200, {"url": url}, [("Set-Cookie", cookie)])


def _add(h, board, project_id):
    if isinstance(project_id, bool) or not isinstance(project_id, int):
        raise ValueError("project_id is required")
    token = _token(h)
    project = connect.get_project(token, project_id)
    uid, secret = secrets.token_urlsafe(18), secrets.token_urlsafe(32)
    ref = connect.create_hook(token, project["id"], oidc.redirect_uri("/hooks/gitlab/" + uid), secret)
    hook = {"uid": uid, "token_hash": oidc.sha256_hex(secret), "ref": ref, "external_id": str(project["id"])}
    with authz.use(authz.system()):  # the caller is a board admin and just proved to be a Maintainer
        try:
            repo = repos.link_repo(board, project["url"], "gitlab", hook=hook)
        except BaseException:
            _delete_hook(token, project["id"], ref)
            raise
        if repo["old_hook_ref"]:
            _delete_hook(token, project["id"], repo["old_hook_ref"])
        try:
            imported = repos.import_mrs(board, project["url"], connect.recent_mrs(token, project["id"]))
        except connect.ConnectError:
            imported = None  # the webhook works; only the history is missing
    log.info("repository linked board=%s repo=%s", board, repo["id"])
    return {"id": repo["id"], "path": repo["path"], "imported": imported}


def _delete_hook(token, project_id, ref):
    try:
        return connect.delete_hook(token, project_id, ref)
    except connect.ConnectError:
        return False


def _remove(h, board, repo_id):
    repo = next((r for r in repos.list_repos(board) if r["id"] == repo_id), None)
    if repo is None:
        raise ValueError("that repository is not linked to this board")
    with authz.use(authz.system()):
        ref = repos.hook_ref(repo_id)
        forgotten = repos.unlink_repo(board, repo["url"], repo["provider"])["forgotten"]
    left = bool(forgotten and ref)
    if left:
        try:
            left = not _delete_hook(_token(h), repo["external_id"], ref)
        except connect.NotConnected:
            pass
    return {"ok": True, "hook_left": left}
