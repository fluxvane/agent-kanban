"""OAuth 2.1 endpoints for MCP clients and the CLI; the logic lives in auth/oauth.py.

    GET  /.well-known/oauth-protected-resource[/mcp]   RFC 9728 metadata of this resource server
    GET  /.well-known/oauth-authorization-server[/mcp] RFC 8414 metadata (also openid-configuration[/mcp])
    POST /oauth/register      RFC 7591 dynamic registration of a public client (JSON)
    GET  /oauth/authorize     validate, store the request, 302 to /oauth/consent?req=
    GET  /oauth/consent       the consent page (needs the browser's session; else 302 to /auth/login)
    POST /oauth/consent       {req, decision: allow|deny, role} -> {redirect} (JSON, same-origin, session)
    POST /oauth/token         authorization_code / refresh_token (form-encoded)
    POST /oauth/revoke        RFC 7009 (form-encoded)

All of it answers 404 while OAuth is off (oauth.enabled()). The paths are exempt from the generic session
check (server.route_class); the consent routes authenticate the browser session themselves.
"""

import json
import os
import urllib.parse

from agent_kanban import __version__, config
from agent_kanban.auth import authz, oauth

PREFIXES = ("/.well-known/", "/oauth/")
FORM = "application/x-www-form-urlencoded"
_STATIC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "static")
_LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "[::1]")


def issuer(h):
    """This server's origin: KANBAN_PUBLIC_URL, else (local runs) the request's Host, already allowlisted."""
    pub = config.public_url()
    if pub:
        return pub
    host = (h.headers.get("Host") or "").lower()
    name = host.split("]")[0] + "]" if host.startswith("[") else host.rsplit(":", 1)[0]
    return ("http://" if name in _LOOPBACK_HOSTS else "https://") + host


def resources(h):
    base = issuer(h)
    return {base, base + "/mcp"}


def challenge_headers(h, invalid=False):
    """WWW-Authenticate for a 401 on /mcp or /api/rpc while OAuth is on: where the client finds how to sign in."""
    if not oauth.enabled():
        return ()
    value = f'Bearer resource_metadata="{issuer(h)}/.well-known/oauth-protected-resource/mcp"'
    if invalid:
        value += ', error="invalid_token"'
    return (("WWW-Authenticate", value),)


def _json(h, code, obj, headers=()):
    h._send(code, json.dumps(obj), headers=headers)


def _limited(h):
    """True (429 sent) when this client IP started too many sign-ins: registrations and authorize requests count
    against the same per-IP budget as /auth/login (`[auth] login_max_per_ip`), since each inserts a row."""
    from agent_kanban.auth import authlimit
    from agent_kanban.server.routes import auth as auth_routes

    limit = auth_routes.login_max_per_ip()
    wait = auth_routes.start_limiter(h.server).allow(authlimit.client_ip(h), limit) if limit > 0 else 0
    if wait:
        _json(
            h,
            429,
            {"error": "slow_down", "error_description": "too many sign-in attempts"},
            [("Retry-After", str(wait))],
        )
    return bool(wait)


def _error(h, e):
    _json(h, e.status, e.body())


def _redirect(h, location):
    h.send_response(302)
    h.send_header("Location", location)
    h.send_header("Content-Length", "0")
    h.send_header("Cache-Control", "no-store")
    h.send_header("Referrer-Policy", "no-referrer")
    h.end_headers()


def _metadata_resource(h, path):
    base = issuer(h)
    return {
        "resource": base + path[len("/.well-known/oauth-protected-resource") :],
        "authorization_servers": [base],
        "bearer_methods_supported": ["header"],
        "scopes_supported": [oauth.SCOPE],
        "resource_name": "Agent Kanban",
        "resource_documentation": base + "/guide",
    }


def _metadata_server(h):
    base = issuer(h)
    return {
        "issuer": base,
        "authorization_endpoint": base + "/oauth/authorize",
        "token_endpoint": base + "/oauth/token",
        "registration_endpoint": base + "/oauth/register",
        "revocation_endpoint": base + "/oauth/revoke",
        "response_types_supported": ["code"],
        "response_modes_supported": ["query"],
        "grant_types_supported": ["authorization_code", "refresh_token"],
        "code_challenge_methods_supported": ["S256"],
        "token_endpoint_auth_methods_supported": ["none"],
        "revocation_endpoint_auth_methods_supported": ["none"],
        "scopes_supported": [oauth.SCOPE],
        "authorization_response_iss_parameter_supported": True,
        "service_documentation": base + "/guide",
    }


def _user(h):
    """The signed-in browser user (a session, never a token), or None."""
    p = authz.authenticate(cookie=h.headers.get("Cookie"))
    return p if p is not None and p.kind == "user" and p.user_id is not None else None


# --- GET -------------------------------------------------------------------------------------


def handle_get(h, path, q):
    """Answer a GET under PREFIXES; returns False for a path this module does not serve."""
    if not path.startswith(PREFIXES):
        return False
    if not oauth.enabled():
        _json(h, 404, {"error": "not found"})
        return True
    one = {k: v[0] for k, v in q.items() if v}
    if path in ("/.well-known/oauth-protected-resource", "/.well-known/oauth-protected-resource/mcp"):
        _json(h, 200, _metadata_resource(h, path))
    elif path in (
        "/.well-known/oauth-authorization-server",
        "/.well-known/oauth-authorization-server/mcp",
        "/.well-known/openid-configuration",
        "/.well-known/openid-configuration/mcp",
    ):
        _json(h, 200, _metadata_server(h))
    elif path == "/oauth/authorize":
        _authorize(h, one)
    elif path == "/oauth/consent":
        _consent_page(h, one.get("req") or "")
    else:
        _json(h, 404, {"error": "not found"})
    return True


def _authorize(h, params):
    if _limited(h):
        return
    try:
        oauth.check_authorize(params, resources(h))
        req = oauth.start_request(params)
    except oauth.OAuthError as e:
        if getattr(e, "redirect", None):
            return _redirect(h, oauth.with_query(e.redirect, {"iss": issuer(h)}))
        # a bad client or redirect URI: never send the browser anywhere
        return h._send(e.status if e.status != 401 else 400, e.description or e.error, "text/plain")
    _redirect(h, "/oauth/consent?" + urllib.parse.urlencode({"req": req}))


def _consent_page(h, req):
    user = _user(h)
    if user is None:
        nxt = "/oauth/consent?" + urllib.parse.urlencode({"req": req})
        return _redirect(h, "/auth/login?" + urllib.parse.urlencode({"next": nxt}))
    pending = oauth.pending(req)
    if pending is None:
        return h._send(
            400, "This sign-in request is unknown, already used or expired. Start again from your app.", "text/plain"
        )
    target = urllib.parse.urlsplit(pending["redirect_uri"]).netloc
    h._send_file(
        os.path.join(_STATIC, "consent.html"),
        csp=True,
        cache="no-store",
        fill={
            "{{CLIENT}}": pending["client_name"],
            "{{TARGET}}": target,
            "{{USER}}": user.name or "you",
            "{{REQ}}": req,
            "{{VERSION}}": __version__,
        },
    )


# --- POST ------------------------------------------------------------------------------------


def handle_write(h, method, path):
    """Answer a write under /oauth/ (body not read yet; _admit validated and capped Content-Length). The token and
    revoke endpoints take form encoding as RFC 6749 says, and JSON too (some MCP clients send it)."""
    if not oauth.enabled():
        return _json(h, 404, {"error": "not found"})
    if method != "POST":
        return _json(h, 405, {"error": "method not allowed"})
    ctype = (h.headers.get("Content-Type") or "").split(";")[0].strip().lower()
    allowed = (FORM, "application/json") if path in ("/oauth/token", "/oauth/revoke") else ("application/json",)
    if ctype not in allowed:
        return h._send(415, json.dumps({"error": "content-type must be " + " or ".join(allowed)}))
    h.connection.settimeout(30)
    raw = h._read_body(int(h.headers.get("Content-Length", 0)))
    try:
        if ctype == FORM:
            body = {k: v[0] for k, v in urllib.parse.parse_qs(raw.decode("utf-8", "strict")).items()}
        else:
            body = json.loads(raw or b"{}")
            if not isinstance(body, dict):
                raise ValueError("not an object")
    except (ValueError, UnicodeDecodeError):
        return _json(h, 400, {"error": "invalid_request", "error_description": "malformed body"})
    try:
        return _dispatch(h, path, body)
    except oauth.OAuthError as e:
        return _error(h, e)
    except Exception as e:  # the server's business (a database error carries SQL text): log it, say little
        from agent_kanban.server import runtime

        runtime.log("oauth request failed", level="error", path=path, error=type(e).__name__)
        return _json(h, 500, {"error": "server_error"})


def _dispatch(h, path, body):
    if path == "/oauth/register":
        if _limited(h):
            return
        uris = body.get("redirect_uris")
        return _json(h, 201, oauth.register(body.get("client_name"), uris))
    if path == "/oauth/token":
        return _json(h, 200, _token(body))
    if path == "/oauth/revoke":
        oauth.revoke_token(body.get("token"), body.get("client_id"))
        return _json(h, 200, {})
    if path == "/oauth/consent":
        return _consent(h, body)
    _json(h, 404, {"error": "not found"})


def _token(body):
    grant = body.get("grant_type")
    if grant == "authorization_code":
        return oauth.exchange_code(
            body.get("client_id"), body.get("code"), body.get("redirect_uri"), body.get("code_verifier")
        )
    if grant == "refresh_token":
        return oauth.refresh(body.get("client_id"), body.get("refresh_token"))
    raise oauth.OAuthError("unsupported_grant_type", "grant_type must be authorization_code or refresh_token")


def _consent(h, body):
    user = _user(h)
    if user is None:
        return _json(h, 401, {"error": "authentication required"})
    decision = body.get("decision")
    if decision not in ("allow", "deny"):
        return _json(h, 400, {"error": "invalid_request", "error_description": "decision must be allow or deny"})
    url = oauth.decide(body.get("req"), user.user_id, decision == "allow", body.get("role") or "worker")
    _json(h, 200, {"redirect": oauth.with_query(url, {"iss": issuer(h)})})
