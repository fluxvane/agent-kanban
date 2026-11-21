#!/usr/bin/env python3
"""Smoke test of a deployed server ("verify after deploy"). Stdlib only, read-mostly.

Usage: python scripts/smoke.py https://kanban.example.com
       KANBAN_TOKEN=akt_... python scripts/smoke.py https://kanban.example.com   # also checks the token

Checks that the URL is served by agent-kanban itself (not the ingress default backend) and that the hosted
settings took effect: probes, page security headers, KANBAN_AUTH=required, OAuth configured (login redirects to
the IdP with PKCE S256 and the right redirect URI), webhooks refuse unsigned deliveries, and, with a token,
that the token authenticates. Prints one line per check and exits 1 when any check fails.

Side effects: one login start (a row in auth_flows that expires in 10 minutes, and one of the 20 starts per IP
per 10 minutes) and one refused webhook delivery. Nothing else is written. TLS certificates are verified and
HTTPS_PROXY is honoured. The token is read from the environment only and never printed.
"""

import json
import os
import ssl
import sys
import urllib.error
import urllib.parse
import urllib.request

TIMEOUT = 15
UA = "agent-kanban-smoke/1"


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None  # a 302 is something to check, not to follow


def _opener():
    return urllib.request.build_opener(_NoRedirect, urllib.request.HTTPSHandler(context=ssl.create_default_context()))


def fetch(base, path, method="GET", headers=None, body=None):
    """(status, headers as a case-insensitive Message, body bytes). HTTP errors are answers, not exceptions."""
    req = urllib.request.Request(base + path, data=body, method=method, headers={"User-Agent": UA, **(headers or {})})
    try:
        with _opener().open(req, timeout=TIMEOUT) as r:
            return r.status, r.headers, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.headers, e.read()


def _json(raw):
    try:
        return json.loads(raw)
    except ValueError:
        return None


def checks(base, token=None):
    """Yield (name, ok, detail) for every check, in order."""
    secure = base.startswith("https://")

    st, _, body = fetch(base, "/healthz")
    yield "healthz served by the app", st == 200 and body.strip() == b"ok", f"{st} {body[:40]!r}"

    st, _, body = fetch(base, "/readyz")
    yield "readyz: database reachable", st == 200 and _json(body) == {"ok": True}, f"{st} {body[:80]!r}"

    st, h, _ = fetch(base, "/")
    csp = h.get("Content-Security-Policy") or ""
    yield (
        "page shell with security headers",
        st == 200
        and "frame-ancestors 'none'" in csp
        and "base-uri 'none'" in csp
        and h.get("X-Frame-Options") == "DENY",
        f"{st} csp={csp!r}",
    )

    st, _, body = fetch(base, "/api/board")
    yield "KANBAN_AUTH=required (anonymous /api/board is 401)", st == 401, f"{st} {body[:60]!r}"

    st, _, body = fetch(base, "/auth/providers")
    providers = _json(body) if st == 200 else None
    names = [p.get("name") for p in providers or [] if isinstance(p, dict)]
    yield "an OAuth provider is configured", bool(names), f"{st} {names}"

    if names:
        q = urllib.parse.urlencode({"provider": names[0], "next": "/"})
        st, h, body = fetch(base, "/auth/login?" + q, headers={"Accept": "application/json"})
        loc = h.get("Location") or ""
        params = urllib.parse.parse_qs(urllib.parse.urlsplit(loc).query)
        cookies = h.get_all("Set-Cookie") or []
        flow = next((c for c in cookies if c.split("=", 1)[0] in ("__Host-ak_flow", "ak_flow")), "")
        ok = (
            st == 302
            and params.get("code_challenge_method") == ["S256"]
            and params.get("redirect_uri") == [base + "/auth/callback"]
            and bool(flow)
            and (not secure or (flow.startswith("__Host-ak_flow=") and "Secure" in flow))
        )
        detail = f"{st} redirect_uri={params.get('redirect_uri')} pkce={params.get('code_challenge_method')}"
        yield "login redirects to the IdP (PKCE S256, redirect URI, flow cookie)", ok, detail

    st, _, body = fetch(base, "/.well-known/oauth-authorization-server")
    meta = (_json(body) if st == 200 else None) or {}
    mst, mh, _ = fetch(base, "/mcp", "POST", {"Content-Type": "application/json"}, b"{}")
    challenge = mh.get("WWW-Authenticate") or ""
    yield (
        "MCP OAuth sign-in: metadata and the 401 challenge on /mcp",
        meta.get("issuer") == base
        and "S256" in (meta.get("code_challenge_methods_supported") or [])
        and mst == 401
        and f'resource_metadata="{base}/.well-known/oauth-protected-resource/mcp"' in challenge,
        f"{st} issuer={meta.get('issuer')!r} /mcp={mst} challenge={challenge[:80]!r}",
    )

    hook = json.dumps({"zen": "smoke"}).encode()
    st, _, body = fetch(
        base,
        "/hooks/github",
        "POST",
        {"Content-Type": "application/json", "X-GitHub-Event": "ping", "X-Hub-Signature-256": "sha256=" + "0" * 64},
        hook,
    )
    yield "webhook refuses a bad signature", st == 401, f"{st} {body[:60]!r}"

    if token:
        st, _, body = fetch(base, "/api/me", headers={"Authorization": "Bearer " + token})
        me = _json(body) or {}
        yield "token authenticates (/api/me)", st == 200 and me.get("kind") == "token", f"{st} kind={me.get('kind')!r}"


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) != 1 or not argv[0].startswith(("https://", "http://")):
        print(__doc__.split("\n\n")[1], file=sys.stderr)
        return 2
    base = argv[0].rstrip("/")
    failed = 0
    for name, ok, detail in checks(base, os.environ.get("KANBAN_TOKEN") or None):
        failed += not ok
        print(f"{'PASS' if ok else 'FAIL'}  {name}  [{detail}]")
    print(f"{'OK' if not failed else 'FAILED'}: {failed} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
