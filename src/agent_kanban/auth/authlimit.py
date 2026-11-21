"""Brute-force damper for bearer tokens: failed token lookups are counted per client IP; MAX_FAILURES
within WINDOW_SECS block that IP for BLOCK_SECS (HTTP 429, even for a valid token, so a guesser learns
nothing from the block). Tokens carry 192+ bits of entropy, so this is defense in depth against a
sweeping client and against a misconfigured agent hammering with a revoked token; it is per process
(replicas each count their own) and bounded in memory.

The client IP is the socket peer, or `server.app.client_ip(handler)` when the server provides
it (honours X-Forwarded-For only from trusted proxies). Only bearer tokens are counted: session cookies
are 256-bit random and not worth guessing.
"""

import sys
import threading
import time

MAX_FAILURES = 20
WINDOW_SECS = 60
BLOCK_SECS = 60
MAX_TRACKED = 10_000


class Blocked(Exception):
    def __init__(self, retry_after):
        super().__init__(f"too many failed token attempts; retry in {retry_after}s")
        self.retry_after = retry_after

    def body(self):
        import json

        return json.dumps({"error": str(self), "retry_after": self.retry_after})


class Limiter:
    """Failure counters of one server (each test server gets its own, so tests cannot trip each other)."""

    def __init__(self, clock=time.monotonic):
        self.now = clock  # tests replace it
        self._lock = threading.Lock()
        self._state = {}  # ip -> [window_start, failures, blocked_until]

    def check(self, ip):
        """Raise Blocked while `ip` is in its penalty window."""
        now = self.now()
        with self._lock:
            st = self._state.get(ip)
            if st and st[2] > now:
                raise Blocked(int(st[2] - now) + 1)

    def fail(self, ip):
        """Count one failed lookup; the MAX_FAILURES-th inside the window starts the block."""
        now = self.now()
        with self._lock:
            if len(self._state) >= MAX_TRACKED:
                for k in [k for k, v in self._state.items() if v[2] <= now and now - v[0] > WINDOW_SECS]:
                    del self._state[k]
                while len(self._state) >= MAX_TRACKED:  # still full: a flood from many IPs; forget the oldest
                    del self._state[next(iter(self._state))]
            st = self._state.get(ip)
            if st is None or (st[2] <= now and now - st[0] > WINDOW_SECS):
                st = self._state[ip] = [now, 0, 0.0]
            st[1] += 1
            if st[1] >= MAX_FAILURES:
                st[2] = now + BLOCK_SECS
                st[0], st[1] = now, 0


def limiter_for(server):
    """The Limiter of one server (created on first use)."""
    lim = getattr(server, "token_limiter", None)
    if lim is None:
        lim = server.__dict__.setdefault("token_limiter", Limiter())
    return lim


def limiter(h):
    """The Limiter of the server that owns request handler `h`."""
    return limiter_for(h.server)


def client_ip(h):
    server = sys.modules.get("agent_kanban.server.app")
    fn = getattr(server, "client_ip", None)
    if fn is not None:
        try:
            return str(fn(h))
        except Exception:
            pass
    return str(h.client_address[0])


def authenticate(h, cookie=True):
    """authz.authenticate for one request with the failure counter around it: Blocked while the IP is
    penalised, a failed BEARER lookup is counted. Returns the Principal or None."""
    from agent_kanban.auth import authz

    auth = h.headers.get("Authorization")
    if not auth:
        return authz.authenticate(None, h.headers.get("Cookie") if cookie else None)
    lim, ip = limiter(h), client_ip(h)
    lim.check(ip)
    p = authz.authenticate(auth, None)
    if p is None:
        lim.fail(ip)
    return p
