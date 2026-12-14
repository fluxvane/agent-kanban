"""Optional Sentry for the hosted server process.

Off unless `SENTRY_DSN` is set. `sentry-sdk` is an `[server]` extra and is imported
only then, so client code (CLI, hooks, MCP stdio) stays stdlib-only. The DSN is never
hard-coded: it is a credential and lives in the environment (or the pod secret).

With `enable_logs` on, the app's own stdout lines are ALSO mirrored to Sentry Logs:
`runtime.log()`/`runtime.access()` call `forward()` here. Volume is bounded by
`SENTRY_LOGS_LEVEL` (default `info`; the SDK has no per-log sampling): access lines
are forwarded at `debug`, so they only ship when the level is lowered to `debug`.
"""

import os
import re

_client = None
_logger = None

_LOG_LEVELS = {"trace": 0, "debug": 1, "info": 2, "warn": 3, "warning": 3, "error": 4, "fatal": 5}
# Attribute keys that may carry credentials are redacted before a line leaves the process.
_SENSITIVE_KEY = re.compile(r"authorization|cookie|token|secret|password|api[-_]?key", re.I)


def _min_log_level():
    return _LOG_LEVELS.get(os.environ.get("SENTRY_LOGS_LEVEL", "info").strip().lower(), 2)


def _log_attrs(fields):
    """Attribute values the SDK accepts (str/int/float/bool), sensitive keys redacted."""
    out = {}
    for key, value in fields.items():
        if _SENSITIVE_KEY.search(str(key)):
            out[str(key)] = "[redacted]"
        elif isinstance(value, (str, int, float, bool)):
            out[str(key)] = value
        else:
            out[str(key)] = str(value)
    return out


def forward(level, msg, **fields):
    """Mirror one app log line into Sentry Logs. No-op when Sentry is off or the line is
    below `SENTRY_LOGS_LEVEL`. Never raises: logging must not break the thing it logs."""
    if _client is None or _logger is None:
        return
    level = (level or "info").lower()
    if _LOG_LEVELS.get(level, 2) < _min_log_level():
        return
    try:
        fn = getattr(_logger, "warning" if level == "warn" else level, None) or _logger.info
        fn(str(msg), **_log_attrs(fields))
    except Exception:
        pass


def _scrub_log(log, _hint):
    """Redact credential-bearing attributes on a Sentry log entry (catches lines that did
    not come through `forward()`, e.g. the stdlib-logging integration)."""
    attrs = log.get("attributes") if isinstance(log, dict) else None
    if isinstance(attrs, dict):
        for key in list(attrs):
            if _SENSITIVE_KEY.search(str(key)):
                attrs[key] = "[redacted]"
    return log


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
    global _client, _logger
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
        enable_logs=True,
        before_send_log=_scrub_log,
        traces_sample_rate=traces,
        environment=os.environ.get("SENTRY_ENVIRONMENT") or None,
        release=os.environ.get("SENTRY_RELEASE") or f"agent-kanban@{__version__}",
    )
    _client = sentry_sdk
    try:
        from sentry_sdk import logger as sentry_logger

        _logger = sentry_logger
    except ImportError:
        _logger = None  # a pre-logs SDK still reports errors; forward() stays a no-op
    return True


def capture(exc):
    """Report an exception the server already caught (500s, background jobs). No-op if off."""
    if _client is None or exc is None:
        return
    _client.capture_exception(exc)
