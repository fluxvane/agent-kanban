"""Optional Sentry for the hosted server process.

Off unless `SENTRY_DSN` is set. `sentry-sdk` is an `[server]` extra and is imported
only then, so client code (CLI, hooks, MCP stdio) stays stdlib-only. The DSN is never
hard-coded: it is a credential and lives in the environment (or the pod secret).
"""

import os

_client = None


def enabled():
    return _client is not None


def _scrub_event(event, _hint):
    """Drop credential-bearing request fields before an event leaves the process."""
    request = event.get("request")
    if isinstance(request, dict):
        headers = request.get("headers")
        if isinstance(headers, dict):
            for name in ("authorization", "cookie", "x-api-key"):
                for key in (k for k in headers if k.lower() == name):
                    headers[key] = "[redacted]"
        request.pop("cookies", None)
        request.pop("data", None)
    return event


def init():
    """Start the SDK when `SENTRY_DSN` is set. Returns True iff events will be sent.

    Safe to call more than once. A missing SDK or an empty DSN is a no-op (the server
    still starts). `send_default_pii` matches the project setup: request headers and
    IP are attached. Tracing is on at `SENTRY_TRACES_SAMPLE_RATE` (default 0.1).

    Privacy guardrails: frame locals are never sent (`include_local_variables=False`)
    because secrets live in locals on auth/integration frames (OIDC verifier, Jira
    client_secret, secretbox keys). Request bodies are dropped entirely
    (`max_request_body_size="never"`), and `before_send` strips Authorization/Cookie
    headers and cookies that `send_default_pii` would otherwise attach.
    """
    global _client
    if _client is not None:
        return True
    dsn = os.environ.get("SENTRY_DSN", "").strip()
    if not dsn:
        return False
    try:
        import sentry_sdk
    except ImportError:
        return False
    rate = os.environ.get("SENTRY_TRACES_SAMPLE_RATE", "0.1").strip() or "0"
    try:
        traces = float(rate)
    except ValueError:
        traces = 0.1
    from agent_kanban import __version__

    sentry_sdk.init(
        dsn=dsn,
        send_default_pii=True,
        include_local_variables=False,
        max_request_body_size="never",
        before_send=_scrub_event,
        traces_sample_rate=traces,
        environment=os.environ.get("SENTRY_ENVIRONMENT") or None,
        release=os.environ.get("SENTRY_RELEASE") or f"agent-kanban@{__version__}",
    )
    _client = sentry_sdk
    return True


def capture(exc):
    """Report an exception the server already caught (500s, background jobs). No-op if off."""
    if _client is None or exc is None:
        return
    _client.capture_exception(exc)
