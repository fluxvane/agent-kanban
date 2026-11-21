"""GET /api/stream: server-sent events fed by the process-wide LISTEN/NOTIFY hub (runtime.Hub), with a global
and a per-user cap on open streams."""

import json
import select
import socket
import threading
import time

from agent_kanban import config
from agent_kanban.auth import authz
from agent_kanban.storage import db as _db

MAX_STREAMS = config.setting("server", "max_streams", 20, env="KANBAN_MAX_STREAMS")
# Per signed-in user (session or token): one user, even one without a board, must not take every slot of a pod.
MAX_STREAMS_PER_USER = config.setting("server", "max_streams_per_user", 3, env="KANBAN_MAX_STREAMS_PER_USER")
STREAM_WAKE_SECS = 1.0  # an idle stream wakes this often to notice a client that went away
STREAM_PING_SECS = 15
LISTENER_WAIT_SECS = 5.0  # how long a new stream waits for the LISTEN connection before going on anyway
STREAM_AUTH_RECHECK_SECS = 30.0  # an open stream re-authenticates this often: logout, disabled user, revoked token
_streams = 0
_user_streams = {}  # user_id -> open streams (signed-in principals only; SYSTEM / auth off has no per-user cap)
_streams_lock = threading.Lock()


class StreamRoutes:
    def _stream(self, allowed_boards=None):
        """SSE: 'changed' when a board-relevant event is committed, 'presence' when only heartbeat
        events arrived (at most one per second), `: ping` every 15 s, a final `: shutdown` comment when
        the server drains. Fed by the process-wide LISTEN/NOTIFY hub: a stream holds no DB connection.
        `allowed_boards` is the visible-board set computed once at connect (None = all boards)."""
        global _streams
        p = authz.current()
        uid = p.user_id if p is not None and p.kind in ("user", "token") else None
        with _streams_lock:
            if _streams >= MAX_STREAMS:
                return self._send(503, '{"error":"too many streams"}')
            if uid is not None and _user_streams.get(uid, 0) >= MAX_STREAMS_PER_USER:
                return self._send(503, '{"error":"too many streams for this user"}')
            _streams += 1
            if uid is not None:
                _user_streams[uid] = _user_streams.get(uid, 0) + 1
        sub = None
        try:
            _db.pool()  # the database is reachable and migrated (the NOTIFY trigger exists)
            srv = self.server
            srv.listener.start()
            srv.listener.wait_ready(LISTENER_WAIT_SECS)  # on timeout the reconnect path resyncs us
            sub = srv.hub.subscribe(allowed_boards)
            self.close_connection = True  # the body ends when the connection does
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()

            last_ping = last_auth = time.monotonic()
            while True:
                ev = sub.next_event(STREAM_WAKE_SECS)
                if ev is not None and ev[0] == "closed":
                    self.wfile.write(b": shutdown\n\n")
                    self.wfile.flush()
                    break
                # Detect a disconnected client even when nothing was written
                # recently: a readable socket that peeks empty is closed.
                if select.select([self.connection], [], [], 0)[0]:
                    if not self.connection.recv(1, socket.MSG_PEEK):
                        break
                if authz.mode() == "required" and time.monotonic() - last_auth >= STREAM_AUTH_RECHECK_SECS:
                    last_auth = time.monotonic()
                    if not self._still_allowed(sub):
                        self.wfile.write(b": unauthorized\n\n")
                        self.wfile.flush()
                        break
                if ev is not None:
                    self.wfile.write(f"event: {ev[0]}\ndata: {json.dumps({'seq': ev[1]})}\n\n".encode())
                    self.wfile.flush()
                if time.monotonic() - last_ping >= STREAM_PING_SECS:
                    self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
                    last_ping = time.monotonic()
        except OSError:  # BrokenPipe, ConnectionReset, ...: the client went away
            pass
        finally:
            if sub is not None:
                self.server.hub.unsubscribe(sub)
            self.close_connection = True
            with _streams_lock:
                _streams -= 1
                if uid is not None:
                    left = _user_streams.pop(uid) - 1
                    if left > 0:
                        _user_streams[uid] = left

    def _still_allowed(self, sub):
        """Re-authenticate an open stream with the credentials it connected with: a logout, an expired session, a
        disabled user or a revoked token ends it, and a changed membership changes the boards it delivers."""
        try:
            p = authz.authenticate(self.headers.get("Authorization"), self.headers.get("Cookie"))
            visible = None if p is None else authz.visible_boards(p)
        except Exception:
            return True  # a database blip must not drop every stream; the next check tries again
        if p is None:
            return False
        sub.allowed = None if visible is None else frozenset(visible)
        return True
