"""/api/stream: SSE fed by LISTEN/NOTIFY. No sleeps as synchronization: a stream is
subscribed (and the LISTEN connection ready) before the response headers are sent, and every
assertion blocks on the stream itself."""

import http.client
import json
import threading
import time
import unittest
from unittest import mock

from agent_kanban import core as k
from agent_kanban.server import app as ws
from agent_kanban.server import runtime
from agent_kanban.server.routes import stream
from agent_kanban.storage import db
from tests.helpers import HANG_GUARD_SECS, TempDBTestCase, WebServer


class _FakeClock:
    def __init__(self):
        self.t = 100.0

    def __call__(self):
        return self.t


class TestSubscription(unittest.TestCase):
    """The coalescing rules, with a fake clock and no database."""

    def setUp(self):
        self.clock = _FakeClock()
        self.hub = runtime.Hub(clock=self.clock)

    def test_burst_of_changes_is_one_changed_with_the_newest_seq(self):
        sub = self.hub.subscribe()
        for seq in (1, 2, 3):
            self.hub.publish(seq, "b1", "created")
        self.assertEqual(sub.poll(), ("changed", 3))
        self.assertIsNone(sub.poll())

    def test_heartbeats_alone_are_presence_at_most_once_a_second(self):
        sub = self.hub.subscribe()
        self.hub.publish(1, "b1", "heartbeat")
        self.assertEqual(sub.poll(), ("presence", 1))
        self.hub.publish(2, "b1", "heartbeat")
        self.hub.publish(3, "b1", "heartbeat")
        self.assertIsNone(sub.poll(), "held back: a presence event was sent less than a second ago")
        self.clock.t += runtime.PRESENCE_MIN_INTERVAL_SECS
        self.assertEqual(sub.poll(), ("presence", 3))

    def test_changed_wins_over_pending_presence_and_is_never_held_back(self):
        sub = self.hub.subscribe()
        self.hub.publish(1, "b1", "heartbeat")
        self.assertEqual(sub.poll(), ("presence", 1))
        self.hub.publish(2, "b1", "heartbeat")
        self.hub.publish(3, "b1", "note")
        self.assertEqual(sub.poll(), ("changed", 3))
        self.clock.t += 10
        self.assertIsNone(sub.poll(), "the refetch triggered by 'changed' already covers the heartbeat")

    def test_restricted_subscription_only_sees_allowed_boards(self):
        everyone, only_b1, nobody = self.hub.subscribe(None), self.hub.subscribe({"b1"}), self.hub.subscribe(set())
        self.hub.publish(1, "b2", "created")
        self.assertEqual(everyone.poll(), ("changed", 1))
        self.assertIsNone(only_b1.poll())
        self.hub.publish(2, "b1", "created")
        self.assertEqual(only_b1.poll(), ("changed", 2))
        self.assertIsNone(nobody.poll())

    def test_event_with_unknown_board_reaches_only_unrestricted_subscriptions(self):
        everyone, only_b1 = self.hub.subscribe(None), self.hub.subscribe({"b1"})
        self.hub.publish(1, None, "created")
        self.assertEqual(everyone.poll(), ("changed", 1))
        self.assertIsNone(only_b1.poll())

    def test_resync_reaches_every_subscription(self):
        only_b1 = self.hub.subscribe({"b1"})
        self.hub.publish_resync()
        self.assertEqual(only_b1.poll(), ("changed", 0))

    def test_close_wakes_a_blocked_reader_and_later_subscriptions_start_closed(self):
        sub = self.hub.subscribe()
        got = []
        t = threading.Thread(target=lambda: got.append(sub.next_event(HANG_GUARD_SECS)))
        t.start()
        self.hub.close()
        t.join(HANG_GUARD_SECS)
        self.assertEqual(got, [("closed", 0)])
        self.assertEqual(self.hub.subscribe().poll(), ("closed", 0))


class _RecordingHub:
    def __init__(self):
        self.published = []

    def publish(self, seq, board, kind):
        self.published.append((seq, board, kind))


class TestListenerPayloads(unittest.TestCase):
    def dispatch(self, payload, schema="app"):
        hub = _RecordingHub()
        runtime.Listener(hub)._dispatch(payload, schema)
        return hub.published

    def test_payload_of_our_schema_is_published(self):
        self.assertEqual(
            self.dispatch('{"s": "app", "seq": 7, "board": "b1", "kind": "created"}'), [(7, "b1", "created")]
        )

    def test_notify_channels_are_per_database_so_other_schemas_are_ignored(self):
        self.assertEqual(self.dispatch('{"s": "other", "seq": 7, "board": "b1", "kind": "created"}'), [])

    def test_garbage_payloads_are_dropped_not_raised(self):
        for bad in ("", "not json", "[]", '{"s": "app"}', '{"s": "app", "seq": "x"}'):
            self.assertEqual(self.dispatch(bad), [], bad)


class TestStream(TempDBTestCase):
    def tearDown(self):
        # Stream threads leave when their server closes (hub.close) or the client goes away; a
        # leaked stream must not count against the cap of the next test.
        deadline = time.monotonic() + HANG_GUARD_SECS
        while stream._streams and time.monotonic() < deadline:
            time.sleep(0.01)
        leaked = stream._streams
        super().tearDown()
        self.assertEqual(leaked, 0, "stream threads did not exit after their server closed")

    def _open_stream(self, port):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=HANG_GUARD_SECS)
        conn.putrequest("GET", "/api/stream", skip_host=True)
        conn.putheader("Host", f"127.0.0.1:{port}")
        conn.endheaders()
        return conn, conn.getresponse()

    def _read_until(self, res, wanted):
        """Read SSE lines until `wanted`; returns the `event:` lines seen (wanted last)."""
        seen = []
        while True:  # the socket timeout bounds a missing event
            raw = res.fp.readline()
            self.assertTrue(raw, f"stream closed before {wanted!r}")
            line = raw.decode().strip()
            if line.startswith("event:"):
                seen.append(line)
                if line == wanted:
                    return seen

    def test_changed_event_after_a_write(self):
        with WebServer() as web:
            conn, res = self._open_stream(web.port)
            try:
                self.assertEqual(res.status, 200)
                self.assertEqual(res.getheader("Content-Type"), "text/event-stream")
                self.assertIsNone(res.getheader("Content-Length"))
                k.add_task("trigger", board="b1")
                self.assertEqual(self._read_until(res, "event: changed"), ["event: changed"])
            finally:
                conn.close()

    def test_stream_holds_no_pool_connection_and_does_not_poll(self):
        with WebServer() as web, mock.patch.object(db, "open_session", wraps=db.open_session) as spy:
            conns = []
            try:
                for _ in range(5):
                    conn, res = self._open_stream(web.port)
                    self.assertEqual(res.status, 200)
                    conns.append((conn, res))
                self.assertEqual(db.pool().get_stats()["pool_size"] - db.pool().get_stats()["pool_available"], 0)
                self.assertEqual(spy.call_count, 0, "a stream must not open sessions of its own")
                k.add_task("still notices changes")
                for _, res in conns:
                    self._read_until(res, "event: changed")
            finally:
                for conn, _ in conns:
                    conn.close()

    def test_heartbeat_note_is_presence_not_changed(self):
        t = k.add_task("held", lane="worker")
        k.claim("W1", t["id"])
        with WebServer() as web:
            conn, res = self._open_stream(web.port)
            try:
                k.heartbeat("W1", t["id"], "still working")  # a heartbeat event only
                self.assertEqual(self._read_until(res, "event: presence"), ["event: presence"])
                k.update(t["id"], "W1", note="a real change")  # any other kind
                self.assertEqual(self._read_until(res, "event: changed"), ["event: changed"])
            finally:
                conn.close()

    def test_stream_only_gets_events_of_its_allowed_boards(self):
        # H._stream(allowed_boards) is what the authz wiring calls; here a fixed visible set stands in.
        k.add_task("seed", board="b1")
        k.add_task("seed", board="b2")
        original = ws.H._stream
        with (
            mock.patch.object(ws.H, "_stream", lambda self, allowed_boards=None: original(self, {"b1"})),
            WebServer() as web,
        ):
            conn, res = self._open_stream(web.port)
            try:
                k.add_task("hidden", board="b2")  # not visible to this stream
                visible = k.add_task("visible", board="b1")
                c = k.conn()
                try:
                    seq_of_visible = c.execute(
                        "SELECT MAX(id) AS n FROM events WHERE task_id=%s", (visible["id"],)
                    ).fetchone()["n"]
                finally:
                    c.close()
                self._read_until(res, "event: changed")
                data = res.fp.readline().decode().strip()
                self.assertGreaterEqual(json.loads(data.removeprefix("data:"))["seq"], seq_of_visible)
            finally:
                conn.close()

    def test_listener_reconnect_resyncs_clients(self):
        with (
            mock.patch.object(runtime.Listener, "BACKOFF_INITIAL_SECS", 0.01),
            mock.patch.object(runtime, "_write_line"),  # the reconnect is logged
            WebServer() as web,
        ):
            conn, res = self._open_stream(web.port)
            try:
                pid = web.server.listener.backend_pid
                admin = db.pool().getconn()
                try:
                    admin.execute("SELECT pg_terminate_backend(%s)", (pid,))
                finally:
                    db.pool().putconn(admin)
                # no write happens: the catch-up 'changed' alone tells the client to refetch
                self.assertEqual(self._read_until(res, "event: changed"), ["event: changed"])
                self.assertNotEqual(web.server.listener.backend_pid, pid)
            finally:
                conn.close()

    def test_server_close_ends_streams_with_a_final_comment(self):
        with WebServer() as web:
            conn, res = self._open_stream(web.port)
            self.assertEqual(res.status, 200)
        # WebServer.__exit__ closed the server: the stream said goodbye and ended
        tail = res.fp.read().decode()
        conn.close()
        self.assertIn(": shutdown", tail)

    def test_stream_limit_503(self):
        with WebServer() as web:
            conns = []
            try:
                for _ in range(stream.MAX_STREAMS):
                    conn, res = self._open_stream(web.port)
                    self.assertEqual(res.status, 200)
                    conns.append(conn)
                conn, res = self._open_stream(web.port)
                self.assertEqual(res.status, 503)
                res.read()
                conn.close()
            finally:
                for c in conns:
                    c.close()

    def test_guard_applies_to_stream(self):
        with WebServer() as web:
            status, _, _ = web.request("GET", "/api/stream", host=f"evil.example:{web.port}")
        self.assertEqual(status, 403)


if __name__ == "__main__":
    unittest.main()
