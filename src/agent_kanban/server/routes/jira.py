"""Personal Jira connection routes, for signed-in browser users only:

    POST   /api/jira/connect     -> {redirect}: the Atlassian consent URL; sets the flow binder cookie
    GET    /auth/jira/callback   Atlassian sends the browser back here; 302 to /?jira=connected or a fixed page
    GET    /api/jira/account     the caller's own connection: {connected, status, site_url[, sites]}
    PUT    /api/jira/account     {cloud_id}: pick one site of a `pick_site` account
    DELETE /api/jira/account     disconnect (best-effort revoke at Atlassian, then delete the row)

The OAuth client flow is the login one (`routes/auth.py`) with `purpose='jira'`: the `auth_flows` row also
holds the id of the user who started it, and the callback only completes when the browser's session is that
same user (so an attacker cannot make a victim's browser attach the attacker's Jira, or the reverse). State
is single-use, expires after FLOW_TTL_SECS, and is bound to the starting browser by the `ak_flow` cookie.

API and OAuth tokens get 403 everywhere: connecting someone's Jira is a browser action. Jira off (no client
id/secret, or no usable encryption keys) answers 404 on every route. Tokens and ciphertext never appear in
a response, a log line or an error text.
"""

import json
import logging

from agent_kanban.auth import authz, oidc, secretbox, sessions
from agent_kanban.integrations import jira, jira_accounts
from agent_kanban.server.routes import auth as auth_routes

log = logging.getLogger("agent_kanban.auth")

CONNECT_PATH = "/api/jira/connect"
ACCOUNT_PATH = "/api/jira/account"
CALLBACK_PATH = jira.CALLBACK_PATH  # /auth/jira/callback
PURPOSE = "jira"
DONE_REDIRECT = "/?jira=connected"
_TITLE = "Jira connection failed"
_MESSAGES = {
    "invalid": (400, "This Jira connection link is invalid or has expired. Please start again from the board."),
    "denied": (400, "The Jira connection was cancelled or refused by Atlassian."),
    "idp": (502, "Atlassian could not complete the Jira connection. Please try again later."),
    "config": (503, "Jira is not available on this server."),
}


def enabled():
    """Jira features are on only with an Atlassian client AND a usable encryption key ring."""
    return jira.configured() and secretbox.enabled()


def _not_found(h):
    h._send(404, '{"error":"not found"}')


def _user(h):
    """The signed-in browser user's id, or None after sending 401/403."""
    p = authz.current()
    if p is None:
        h._send(401, '{"error":"authentication required"}')
        return None
    if p.kind != "user" or p.user_id is None:
        h._send(403, '{"error":"a Jira account is connected by a signed-in user in the web UI, not by a token"}')
        return None
    return p.user_id


def _fail(h, kind, headers=()):
    auth_routes._fail(h, kind, headers, messages=_MESSAGES, title=_TITLE)


# --- connect ---------------------------------------------------------------------------------


def connect(h, raw):
    """POST /api/jira/connect: start a flow bound to this user and browser; answer the consent URL."""
    if not enabled():
        return _not_found(h)
    uid = _user(h)
    if uid is None:
        return
    try:
        jira.redirect_uri()  # fail early, with the operator-facing reason, before any state is created
    except ValueError as e:
        log.error("jira connect unavailable: %s", e)
        return h._send(503, json.dumps({"error": str(e)}))
    if not auth_routes.start_allowed(h):
        return
    auth_routes.purge_flows()
    flow = auth_routes._start_flow(PURPOSE, "/", purpose=PURPOSE, user_id=uid)
    if flow is None:
        return h._send(429, '{"error":"too many sign-ins in progress"}')
    state, _nonce, verifier, binder = flow
    secure = sessions.cookies_secure()
    cookie = sessions.cookie_header(auth_routes.flow_cookie_name(secure), binder, secure, auth_routes.FLOW_TTL_SECS)
    url = jira.authorize_url(state, oidc.code_challenge(verifier))
    h._send(200, json.dumps({"redirect": url}), headers=[("Set-Cookie", cookie)])


# --- callback --------------------------------------------------------------------------------


def callback(h, q):
    """GET /auth/jira/callback: exempt from request authentication (like /auth/callback), so it checks the
    browser's session itself and requires it to be the user who started the flow."""
    if not enabled():
        return _not_found(h)
    taken = auth_routes.take_flow(h, q, purpose=PURPOSE, fail=_fail, label="jira connect")
    if taken is None:
        return
    flow, clear = taken
    p = authz.authenticate(cookie=h.headers.get("Cookie"))
    if p is None or p.kind != "user" or flow.get("user_id") is None or p.user_id != flow["user_id"]:
        log.warning("jira connect rejected reason=user_mismatch")
        return _fail(h, "invalid", clear)
    code = (q.get("code") or [""])[0]
    if "error" in q or not code or len(code) > 2048:
        log.warning("jira connect refused user=%s reason=idp_error", p.user_id)
        return _fail(h, "denied", clear)
    try:
        jira.redirect_uri()
    except ValueError as e:  # PUBLIC_URL went away mid-flow
        log.error("jira connect unavailable: %s", e)
        return _fail(h, "config", clear)
    try:
        tokens = jira.exchange(code, flow["code_verifier"])
        sites = jira.accessible_resources(tokens["access_token"])
        jira_accounts.save_from_exchange(p.user_id, tokens, sites)
    except jira.JiraError as e:
        log.warning("jira connect failed user=%s reason=%s", p.user_id, e.code)
        return _fail(h, "idp", clear)
    except secretbox.SecretboxError:
        log.error("jira connect unavailable: encryption keys")
        return _fail(h, "config", clear)
    except ValueError:  # no accessible site, or a token Atlassian sent is unusable
        log.warning("jira connect failed user=%s reason=no_site", p.user_id)
        return _fail(h, "idp", clear)
    log.info("jira connect ok user=%s", p.user_id)
    auth_routes._redirect(h, DONE_REDIRECT, clear)


# --- own account -----------------------------------------------------------------------------


def get_account(h):
    """GET /api/jira/account."""
    if not enabled():
        return _not_found(h)
    uid = _user(h)
    if uid is None:
        return
    h._send(200, json.dumps(jira_accounts.status(uid)))


def put_account(h, raw):
    """PUT /api/jira/account {cloud_id}: pick a site."""
    if not enabled():
        return _not_found(h)
    uid = _user(h)
    if uid is None:
        return
    try:
        body = json.loads(raw or b"{}")
    except ValueError:
        return h._send(400, '{"error":"body must be JSON"}')
    cloud_id = body.get("cloud_id") if isinstance(body, dict) else None
    if not isinstance(cloud_id, str) or not cloud_id:
        return h._send(400, '{"error":"cloud_id required"}')
    try:
        out = jira_accounts.pick_site(uid, cloud_id)
    except LookupError:
        return _not_found(h)
    except ValueError as e:
        return h._send(400, json.dumps({"error": str(e)}))
    h._send(200, json.dumps(out))


def delete_account(h, raw):
    """DELETE /api/jira/account."""
    if not enabled():
        return _not_found(h)
    uid = _user(h)
    if uid is None:
        return
    h._send(200, json.dumps({"ok": True, "deleted": jira_accounts.disconnect(uid)}))
