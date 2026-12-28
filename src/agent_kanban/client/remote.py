"""Remote client mode: the CLI, the MCP stdio proxy, the hooks and the plugin talk to
a hosted agent-kanban over HTTPS instead of opening the database. Stdlib only (http.client), and it
works without psycopg installed: nothing here (or in what the client imports) needs the driver.

Selection: remote mode is on when `KANBAN_URL` is set or `[remote] url` is in config.toml. The token is
`KANBAN_TOKEN`, else `[remote] token`; a config file that holds a token must not be group/world readable
(`agent-kanban login` writes it 0600). With no remote configured everything stays local.

A browser sign-in (`agent-kanban login` against a server with OAuth) also saves `refresh_token`,
`token_expires_at` and `oauth_client_id`: the access token lasts an hour and is refreshed here, under a lock
on config.toml, so parallel hook processes share one refresh instead of burning the refresh token.

`RemoteCore` mirrors `core`: attribute access returns a callable that performs `POST /api/rpc`
(rpc.WHITELIST) and returns the same value core would; pure formatting helpers (compact, list_table,
STATUSES, ...) run locally. So `cli.py`, `mcp_server.py` and `hooks.py` swap `k = RemoteCore(...)` and
produce identical output. The board is resolved CLIENT-side (`boards.resolve`: .agent-kanban.toml, git,
KANBAN_BOARD) and sent along; the server never looks at its own cwd.

One persistent connection per process, reconnect once when a kept-alive connection turns out to be dead,
default TLS verification, 10 s timeout, never a traceback for network trouble.
"""

import json
import os
import sys
import time
from urllib.parse import urlsplit

from agent_kanban import __version__, config
from agent_kanban.server import rpc

ENV_URL, ENV_TOKEN = "KANBAN_URL", "KANBAN_TOKEN"
TIMEOUT_SECS = 10.0
REFRESH_MARGIN_SECS = 60  # refresh an OAuth access token this long before it expires
OAUTH_KEYS = ("refresh_token", "token_expires_at", "oauth_client_id")
# Every CLI command is either served remotely (or needs no server at all) or is an operator tool that touches
# the database directly and is refused in remote mode. tests/test_remote_surface.py makes a new command (or a
# new module imported by cli.py) pick a side.
REMOTE_COMMANDS = (
    "list add claim update move done block blocker-kind pause hb show get agents context board doc release mcp hook hooks worktree "
    "login logout whoami"
).split()
LOCAL_ONLY_COMMANDS = ("gc", "migrate", "doctor", "service", "serve", "mr-sync", "repo")
CLIENT_MODULES = ("authz", "boards", "config", "core", "docfiles", "hooks", "mcp_server", "remote", "worktree")
OPERATOR_MODULES = ("app", "db", "doctor", "gc", "mr_sync", "repos", "service")
LOOPBACK = ("127.0.0.1", "localhost", "::1")


class RemoteError(RuntimeError):
    """The server could not do it (5xx, rate limit, a reply that is not ours)."""


class AuthError(RemoteError):
    """401: no or bad token."""


class RemoteConnectionError(ConnectionError):
    """The server could not be reached (DNS, refused, TLS, timeout)."""


# ---- configuration ------------------------------------------------------------------------------


def _section():
    cfg = config.load().get("remote") or {}
    if not isinstance(cfg, dict):
        raise ValueError("[remote] in config.toml must be a table")
    return cfg


def configured():
    """True when remote mode is on (KANBAN_URL or [remote] url). Cheap; does not read the token."""
    return bool(os.environ.get(ENV_URL) or _section().get("url"))


def normalize_url(url):
    """'https://host[:port][/prefix]' without a trailing slash. Plain http is for loopback only: a token
    must not cross a network in clear text."""
    u = (url or "").strip().rstrip("/")
    p = urlsplit(u)
    if p.scheme not in ("http", "https") or not p.hostname or p.query or p.fragment or p.username:
        shown = "that value" if (p.username or p.password or p.query) else repr(url)  # never echo credentials
        raise ValueError(f"{shown} is not a server URL like https://agents.example.com")
    if p.scheme == "http" and p.hostname not in LOOPBACK:
        raise ValueError(f"refusing to use {u}: a token must not be sent over plain http; use https://")
    return u


def config_path():
    return os.path.join(config.home(), "config.toml")


def _check_private(path):
    """A file that holds a token must be readable by its owner only."""
    if os.name == "nt":
        return
    mode = os.stat(path).st_mode & 0o777
    if mode & 0o077:
        sys.stderr.write(f"warning: {path} holds an API token but is accessible by other users (mode {mode:04o})\n")
        raise AuthError(f"refusing to read the token from {path}: run `chmod 600 {path}` (or log in again)")


def _same_server(a, b):
    """True when two configured URLs name the same server (compared normalized)."""
    if not a or not b:
        return False
    try:
        return normalize_url(str(a)) == normalize_url(str(b))
    except ValueError:
        return False


def settings():
    """(url, token) for remote mode, or (None, None). Raises ValueError (bad URL/config) and AuthError
    (token file not private).

    A saved token belongs to the server it was saved for: when KANBAN_URL points somewhere else the
    saved token (and the saved refresh token) stay behind - a credential must never be handed to a
    different server."""
    sec = _section()
    url = os.environ.get(ENV_URL) or sec.get("url")
    if not url:
        return None, None
    token = os.environ.get(ENV_TOKEN)
    if not token and sec.get("token") and _same_server(url, sec.get("url")):
        _check_private(config_path())
        token = str(sec["token"])
    return normalize_url(str(url)), (token or None)


def from_config(budget=None):
    """A RemoteCore when remote mode is on, else None. `budget`: total seconds all its calls may take."""
    url, token = settings()
    if not url:
        return None
    sec = _section()
    session = None
    if (
        not os.environ.get(ENV_TOKEN)
        and sec.get("refresh_token")
        and sec.get("oauth_client_id")
        and _same_server(url, sec.get("url"))
    ):
        session = OAuthSession(url, token, sec)
    return RemoteCore(url, token, budget=budget, session=session)


class OAuthSession:
    """The refreshable sign-in saved by a browser login. `token()` answers the access token to send, refreshing it
    when it is about to expire; `refresh()` forces a refresh (after a 401)."""

    def __init__(self, url, token, sec):
        self.url, self.access = url, token
        self.refresh_token = str(sec.get("refresh_token") or "")
        self.client_id = str(sec.get("oauth_client_id") or "")
        self.expires_at = float(sec.get("token_expires_at") or 0)

    def token(self):
        if self.expires_at - time.time() < REFRESH_MARGIN_SECS:
            self.refresh(stale=self.access)
        return self.access

    def refresh(self, stale):
        """Get a token newer than `stale`: one another process already saved, or a fresh one from the server."""
        from agent_kanban.client import oauth_login

        with _config_lock():
            config._reset_cache()
            sec = _section()
            saved = str(sec.get("token") or "")
            if sec.get("url") == self.url and saved and saved != stale:
                self._adopt(sec)
                if self.expires_at - time.time() >= REFRESH_MARGIN_SECS:
                    return
            try:
                new = oauth_login.refresh(
                    self.url,
                    str(sec.get("oauth_client_id") or self.client_id),
                    str(sec.get("refresh_token") or self.refresh_token),
                )
            except oauth_login.LoginError as e:
                if e.error in ("invalid_grant", "invalid_client"):
                    raise AuthError(
                        f"your sign-in to {self.url} expired or was revoked: run `agent-kanban login --url {self.url}`"
                    ) from None
                raise RemoteConnectionError(str(e)) from None
            new["oauth_client_id"] = str(sec.get("oauth_client_id") or self.client_id)
            save_login(self.url, new["token"], new)
            self._adopt(new)

    def _adopt(self, sec):
        self.access = str(sec["token"])
        self.refresh_token = str(sec.get("refresh_token") or self.refresh_token)
        self.client_id = str(sec.get("oauth_client_id") or self.client_id)
        self.expires_at = float(sec.get("token_expires_at") or 0)


class _config_lock:
    """An exclusive lock on <config.toml>.lock for the refresh-and-save step (no-op where fcntl is missing)."""

    def __enter__(self):
        try:
            import fcntl
        except ImportError:
            self._fd = None
            return self
        path = config_path() + ".lock"
        os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
        self._fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
        fcntl.flock(self._fd, fcntl.LOCK_EX)
        return self

    def __exit__(self, *exc):
        if self._fd is not None:
            import fcntl

            fcntl.flock(self._fd, fcntl.LOCK_UN)
            os.close(self._fd)


# ---- the client ---------------------------------------------------------------------------------


class _Namespace:
    """`remote.boards.add_lane(...)`: the boards module over RPC."""

    def __init__(self, rc):
        self._rc = rc

    def __getattr__(self, name):
        if name in rpc.BOARDS:
            return lambda *a, **kw: self._rc.call(f"boards.{name}", a, kw)
        if name in rpc.LOCAL_PURE["boards"]:
            from agent_kanban.core import boards

            return getattr(boards, name)
        raise AttributeError(f"boards.{name} is not available in remote mode")


class RemoteCore:
    def __init__(self, url, token=None, *, timeout=TIMEOUT_SECS, budget=None, session=None):
        self.url = normalize_url(url)
        self._session = session
        p = urlsplit(self.url)
        self._https = p.scheme == "https"
        self._host, self._port = p.hostname, p.port
        self._prefix = p.path
        self._token = token
        self._timeout = timeout
        self._deadline = time.monotonic() + budget if budget else None
        self._conn = None
        self._reused = False
        self.boards = _Namespace(self)

    # -- core's surface --
    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)
        if name in rpc.CORE or name in rpc.HOOK:

            def call(*args, **kwargs):
                return self.call(name, args, kwargs)

            call.__name__ = name
            setattr(self, name, call)
            return call
        if name in rpc.LOCAL_PURE["core"]:
            from agent_kanban import core

            return getattr(core, name)
        raise AttributeError(f"core.{name} is not available in remote mode")

    def call(self, fn, args, kwargs):
        body = {"fn": fn, "args": list(args), "kwargs": kwargs}
        if fn in rpc.NEEDS_DEFAULT_BOARD:
            explicit = kwargs.get("board") or (args[0] if fn in ("context", "agents") and args else None)
            if not explicit:
                from agent_kanban.core import boards

                body["board"], body["source"] = boards.resolve()
        try:
            return self._json("POST", "/api/rpc", body)
        except RemoteConnectionError as e:
            # The request may or may not have landed; say so, with the op_id when there is one.
            raise RemoteConnectionError(str(e) + _op_suffix("/api/rpc", body)) from None

    def read_task(self, task_id, events_limit=30):
        """core.read_task, sent under the name every server knows: `get_task` answers archived tasks too
        since the server learned to, and only live ones before."""
        return self.call("get_task", (task_id, events_limit), {})

    def whoami(self):
        return self._json("GET", "/api/me")

    def meta(self):
        """GET /api/meta: statuses, transitions, version and the screenshot bucket (endpoint, bucket,
        upload_max_bytes)."""
        return self._json("GET", "/api/meta")

    def upload_image(self, card, data, content_type):
        """POST one image to /api/s3-upload?card=<task id> as raw bytes (not JSON, so the 1 MiB JSON
        body cap does not apply). -> {"key", "markdown"}; the markdown is what a note embeds."""
        return self._json("POST", f"/api/s3-upload?card={card}", raw_body=data, content_type=content_type, ok=201)

    # -- transport --
    def _timeout_left(self):
        if self._deadline is None:
            return self._timeout
        left = self._deadline - time.monotonic()
        if left <= 0:
            raise RemoteConnectionError(f"timed out talking to {self.url} (time budget used up)")
        return min(self._timeout, left)

    def _connect(self, timeout):
        import http.client

        if self._https:
            import ssl

            return http.client.HTTPSConnection(
                self._host, self._port, timeout=timeout, context=ssl.create_default_context()
            )
        return http.client.HTTPConnection(self._host, self._port, timeout=timeout)

    def close(self):
        if self._conn is not None:
            try:
                self._conn.close()
            finally:
                self._conn = None

    def _send(self, method, path, payload, raw_body=None, content_type=None):
        import http.client
        import socket

        headers = {
            "Accept": "application/json",
            "Accept-Encoding": "gzip",
            "User-Agent": f"agent-kanban/{__version__}",
        }
        if self._session is not None:
            self._token = self._session.token()
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        data = None
        if raw_body is not None:  # raw bytes (image upload): http.client frames them with Content-Length
            data = raw_body
            headers["Content-Type"] = content_type
        elif payload is not None:
            data = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), default=str).encode()
            headers["Content-Type"] = "application/json"
        for attempt in (0, 1):
            timeout = self._timeout_left()
            reused = self._conn is not None and self._conn.sock is not None
            try:
                if self._conn is None:
                    self._conn = self._connect(timeout)
                elif self._conn.sock is not None:
                    self._conn.sock.settimeout(timeout)
                self._conn.timeout = timeout
                self._conn.request(method, self._prefix + path, data, headers)
                res = self._conn.getresponse()
                raw = res.read()
                break
            except socket.timeout:
                self.close()
                raise RemoteConnectionError(f"timed out talking to {self.url}") from None
            except (OSError, http.client.HTTPException) as e:
                self.close()
                # a kept-alive connection the server already closed: reconnect once, not forever
                stale = reused and isinstance(
                    e, (http.client.RemoteDisconnected, BrokenPipeError, ConnectionResetError)
                )
                if attempt == 0 and stale:
                    continue
                raise RemoteConnectionError(f"cannot reach {self.url}: {_describe(e)}") from None
        if res.getheader("Content-Encoding") == "gzip":
            import gzip

            raw = gzip.decompress(raw)
        return res.status, raw

    def _json(self, method, path, payload=None, *, raw_body=None, content_type=None, ok=200):
        status, raw = self._send(method, path, payload, raw_body=raw_body, content_type=content_type)
        if status == 401 and self._session is not None:  # revoked or expired early: refresh once, then retry
            self._session.refresh(stale=self._token)
            status, raw = self._send(method, path, payload, raw_body=raw_body, content_type=content_type)
        # A 5xx on a read (or on a write carrying an op_id, which the server applies at most once) is
        # retried twice with a short backoff; a write without an op_id is never retried blindly.
        tries = 0
        while status >= 500 and 2 > tries and _retryable(method, path, payload):
            tries += 1
            time.sleep((0.25, 0.75)[tries - 1])
            status, raw = self._send(method, path, payload, raw_body=raw_body, content_type=content_type)
        try:
            body = json.loads(raw) if raw else None
            parsed = True
        except ValueError:
            body, parsed = None, False
        if status == ok:
            if not parsed:  # a JSON `null` is a valid value (claim: nothing to claim); prose is not
                raise RemoteError(f"{self.url} sent a reply that is not JSON: is the URL right?")
            return body
        msg = body.get("error") if isinstance(body, dict) else None
        if status == 401:
            raise AuthError(
                f"{self.url} rejected the credentials ({msg or 'unauthorized'}): "
                f"run `agent-kanban login --url {self.url}` to sign in again"
            )
        if status == 429:
            raise RemoteError(msg or "too many requests; try again shortly")
        if status in (400, 403, 404, 413, 415) and msg:  # the server refused this request, in words
            raise ValueError(msg)
        if 300 <= status < 400:
            raise RemoteError(f"{self.url} redirected to another address: check the URL (http vs https?)")
        suffix = _op_suffix(path, payload) if status >= 500 else ""
        raise RemoteError(f"{self.url} answered HTTP {status}" + (f": {msg}" if msg else "") + suffix)


def _op_id_of(payload):
    """The op_id an RPC envelope carries (the kwarg, or the documented positional slot), else None."""
    if not isinstance(payload, dict):
        return None
    op = (payload.get("kwargs") or {}).get("op_id")
    if op:
        return op
    args = payload.get("args") or []
    pos = rpc.OP_ID_ARG.get(payload.get("fn"))
    return args[pos] if pos is not None and len(args) > pos and args[pos] else None


def _retryable(method, path, payload):
    """True when a 5xx may be retried safely: a GET, a read-only RPC, or any call carrying an op_id
    (the server applies each op_id at most once, so a retry cannot double-apply)."""
    if method == "GET":
        return True
    if path != "/api/rpc" or not isinstance(payload, dict):
        return False
    return payload.get("fn") in rpc.READ_ONLY or _op_id_of(payload) is not None


def _op_suffix(path, payload):
    """What a failed write tells its caller about retrying ('' for reads and non-RPC paths)."""
    if path != "/api/rpc" or not isinstance(payload, dict):
        return ""
    fn = payload.get("fn") or ""
    op = _op_id_of(payload)
    if op:
        return f" (op_id={op}: re-run with the same op_id — the server applies each op_id at most once)"
    if fn and fn not in rpc.READ_ONLY:
        return " (no op_id was sent: this write may have landed; re-run with an op_id to retry safely)"
    return ""


def _describe(e):
    """One line for a network error, without a stack trace or the request."""
    import ssl

    if isinstance(e, ssl.SSLCertVerificationError):
        return f"TLS certificate not trusted ({e.verify_message})"
    if isinstance(e, ssl.SSLError):
        return f"TLS error ({e.reason or e})"
    reason = getattr(e, "reason", None) or getattr(e, "strerror", None) or str(e) or type(e).__name__
    return str(reason)


# ---- login / logout / whoami --------------------------------------------------------------------


def _strip_remote_table(text):
    """config.toml text without its `[remote]` table (header line up to the next table header)."""
    out, skipping = [], False
    for line in text.splitlines(keepends=True):
        head = line.strip()
        if head.startswith("[") and not head.startswith("[["):
            skipping = head.split("#")[0].strip() == "[remote]"
        elif head.startswith("[["):
            skipping = False
        if not skipping:
            out.append(line)
    return "".join(out)


def _write_config(text):
    """Replace config.toml atomically, readable by its owner only."""
    path = config_path()
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    tmp = f"{path}.tmp-{os.getpid()}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    config._reset_cache()


def _current_text():
    try:
        with open(config_path(), encoding="utf-8") as f:
            return f.read()
    except FileNotFoundError:
        return ""


def save_login(url, token, oauth=None):
    """Write `[remote] url/token` (plus the OAUTH_KEYS of a browser sign-in) into config.toml (0600), keeping
    everything else."""
    import tomllib

    base = _strip_remote_table(_current_text()).rstrip("\n")
    block = f"[remote]\nurl = {json.dumps(url)}\n" + (f"token = {json.dumps(token)}\n" if token else "")
    for key in OAUTH_KEYS if token and oauth else ():
        if oauth.get(key) is not None:
            value = oauth[key]
            block += f"{key} = {json.dumps(float(value) if key == 'token_expires_at' else str(value))}\n"
    text = (base + "\n\n" if base else "") + block
    try:
        parsed = tomllib.loads(text)
    except tomllib.TOMLDecodeError as e:
        raise ValueError(f"cannot update {config_path()} safely ({e}); fix the file or remove its [remote] part")
    if parsed.get("remote", {}).get("url") != url:
        raise ValueError(f"cannot update {config_path()} safely; remove its [remote] part by hand")
    _write_config(text)


def _read_token(a):
    if a.token_stdin:
        return sys.stdin.readline().strip()
    if a.token:
        sys.stderr.write("warning: --token puts the secret in the process list; prefer --token-stdin\n")
        return a.token.strip()
    if sys.stdin.isatty():
        import getpass

        return getpass.getpass("API token (input hidden, empty = none): ").strip()
    return ""


def _next_steps(url):
    print(f"saved to {config_path()}")
    print("next: connect Claude Code with one of")
    print("  claude plugin marketplace add fluxvane/agent-kanban && claude plugin install agent-kanban@agent-kanban")
    print("  claude mcp add kanban -s user -- agent-kanban mcp")
    print(f"setup guide: {url}/guide")


def _say_who(url, me):
    who = ((me.get("user") or {}).get("email") or (me.get("user") or {}).get("name")) or me.get("kind")
    role = f", {me['token_role']}" if me.get("token_role") else ""
    print(f"logged in to {url} as {who} ({me.get('kind')}{role})")


def cmd_login(a):
    url = normalize_url(a.url)
    if not (a.token or a.token_stdin):
        from agent_kanban.client import oauth_login

        got = oauth_login.login(url, no_browser=getattr(a, "no_browser", False))
        if got is not None:  # the server signs in through the browser; else fall back to an API token
            if not a.no_verify:
                _say_who(url, RemoteCore(url, got["token"]).whoami())
            save_login(url, got["token"], got)
            return _next_steps(url)
    token = _read_token(a)
    if token and not token.startswith("akt_"):
        raise ValueError("that does not look like an agent-kanban API token (they start with akt_)")
    if not a.no_verify:
        _say_who(url, RemoteCore(url, token or None).whoami())
    save_login(url, token or None)
    _next_steps(url)


def cmd_logout(a):
    text = _current_text()
    stripped = _strip_remote_table(text)
    if stripped == text:
        print("not logged in (no [remote] in config.toml)")
    else:
        _write_config(stripped.rstrip("\n") + "\n" if stripped.strip() else "")
        print(f"removed [remote] from {config_path()}")
    if os.environ.get(ENV_URL):
        sys.stderr.write(f"note: {ENV_URL} is still set in your environment\n")


def cmd_whoami(a):
    rc = from_config()
    if rc is None:
        print("local mode (no KANBAN_URL / [remote] url): using the database directly")
        return
    me = rc.whoami()
    if a.json:
        print(json.dumps(me, ensure_ascii=False, indent=2, default=str))
        return
    user = me.get("user") or {}
    print(f"server: {rc.url}")
    print(f"user:   {user.get('name') or '-'} <{user.get('email') or '-'}>")
    print(f"kind:   {me.get('kind')}" + (f" ({me['token_role']})" if me.get("token_role") else ""))
    print("boards: " + (", ".join(f"{b}={r}" for b, r in sorted((me.get("boards") or {}).items())) or "none"))


def main(a):
    """login | logout | whoami. Returns the exit status."""
    try:
        {"login": cmd_login, "logout": cmd_logout, "whoami": cmd_whoami}[a.cmd](a)
    except (ValueError, RuntimeError, ConnectionError, OSError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    return 0
