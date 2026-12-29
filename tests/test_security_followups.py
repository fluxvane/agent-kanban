"""Security follow-ups: findings from the security review that were initially left unfixed and the release needs.
One class per finding; every test here failed before its fix."""

import http.client
import json
import os
import re
import socket
import time
import unittest
from unittest import mock

from agent_kanban.auth import authz, sessions
from agent_kanban.server import app as server
from agent_kanban.server.routes import auth as auth_routes
from agent_kanban.storage import db as _db
from tests.authz_helpers import AuthzCase
from tests.helpers import TempDBTestCase, WebServer
from tests.test_login import LoginCase, raw_request


def open_stream(test, port, header):
    """Open /api/stream on a raw socket; returns (status line, socket). The socket closes with the test."""
    sock = socket.create_connection(("127.0.0.1", port), timeout=8)
    test.addCleanup(sock.close)
    sock.sendall(f"GET /api/stream HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n{header}\r\n\r\n".encode())
    head = b""
    while b"\r\n\r\n" not in head:
        chunk = sock.recv(4096)
        if not chunk:
            break
        head += chunk
    return head.split(b"\r\n", 1)[0], sock


class TestCspDepth(unittest.TestCase):
    """N-09: base-uri and form-action do not fall back to default-src."""

    def test_the_page_shell_pins_base_uri_and_form_action(self):
        with WebServer() as web:
            _, headers, _ = web.request("GET", "/")
        csp = headers.get("Content-Security-Policy", "")
        self.assertIn("base-uri 'none'", csp)
        self.assertIn("form-action 'self'", csp)
        self.assertIn("frame-ancestors 'none'", csp)


class TestSessionAbsoluteLifetime(AuthzCase):
    """N-07: a session slides with use, but never past created_at + the absolute lifetime."""

    def test_a_session_in_constant_use_still_ends(self):
        clock = self.fake_clock()
        raw = sessions.create(self.users["viewer"]["id"])
        day = 86400
        for _ in range(29):  # used every day: the 7-day sliding window never closes
            clock.advance(day)
            self.assertIsNotNone(sessions.lookup(raw))
        clock.advance(day + 1)  # 30 days after login
        self.assertIsNone(sessions.lookup(raw))

    def test_the_sliding_expiry_never_passes_the_absolute_end(self):
        clock = self.fake_clock()
        raw = sessions.create(self.users["viewer"]["id"])
        for _ in range(29):
            clock.advance(86400)
            self.assertIsNotNone(sessions.lookup(raw))
        row = self.sql("SELECT created_at, expires_at FROM sessions")[0]
        self.assertLessEqual(row["expires_at"], row["created_at"] + sessions.max_age_secs())

    def test_the_lifetime_is_configurable_and_purged(self):
        clock = self.fake_clock()
        with mock.patch.dict(os.environ, {"KANBAN_SESSION_MAX_AGE_SECS": "3600"}):
            raw = sessions.create(self.users["viewer"]["id"])
            clock.advance(3000)
            self.assertIsNotNone(sessions.lookup(raw))
            clock.advance(601)
            self.assertIsNone(sessions.lookup(raw))
            self.assertGreaterEqual(sessions.purge_expired(), 1)
        self.assertEqual(
            self.sql("SELECT count(*) AS n FROM sessions WHERE user_id=%s", (self.users["viewer"]["id"],)), [{"n": 0}]
        )


class TestStreamSlotsPerUser(AuthzCase):
    """N-04: one signed-in user (even one without any board) cannot take every stream slot of a pod."""

    def test_a_user_gets_a_few_streams_and_others_keep_theirs(self):
        with WebServer() as web:
            mine = [open_stream(self, web.port, f"Cookie: {self.cookies['outsider']}")[0] for _ in range(4)]
            self.assertEqual([b" 200 " in s for s in mine], [True, True, True, False])
            self.assertIn(b" 503 ", mine[3])
            theirs, _ = open_stream(self, web.port, f"Cookie: {self.cookies['viewer']}")
            self.assertIn(b" 200 ", theirs)

    def test_a_closed_stream_gives_its_slot_back(self):
        with WebServer() as web:
            socks = [open_stream(self, web.port, f"Cookie: {self.cookies['outsider']}")[1] for _ in range(3)]
            socks[0].close()
            for _ in range(50):  # the server notices the close within STREAM_WAKE_SECS
                status, s = open_stream(self, web.port, f"Cookie: {self.cookies['outsider']}")
                if b" 200 " in status:
                    break
                s.close()
                time.sleep(0.1)
            self.assertIn(b" 200 ", status)


class TestConnectionCap(unittest.TestCase):
    """N-06: every connection holds a handler thread (up to the socket timeout when idle); their number is capped."""

    def test_connections_above_the_cap_get_a_503_and_a_freed_slot_is_reused(self):
        with mock.patch.dict(os.environ, {"KANBAN_MAX_CONNECTIONS": "2"}), WebServer() as web:
            idle = [socket.create_connection(("127.0.0.1", web.port), timeout=8) for _ in range(2)]
            for s in idle:
                self.addCleanup(s.close)
            time.sleep(0.3)  # both are accepted and waiting for a request line
            extra = socket.create_connection(("127.0.0.1", web.port), timeout=8)
            self.addCleanup(extra.close)
            reply = b""
            while chunk := extra.recv(4096):
                reply += chunk
            self.assertTrue(reply.startswith(b"HTTP/1.1 503 "), reply)
            self.assertIn(b"Retry-After: 1", reply)
            idle[0].close()
            for _ in range(50):
                try:
                    if web.request("GET", "/healthz")[0] == 200:
                        break
                except OSError:
                    pass
                time.sleep(0.1)
            else:
                self.fail("a closed connection never gave its slot back")


class TestLoginFlood(LoginCase):
    """N-02: /auth/login is unauthenticated and writes a row per call; one client must not fill the flow table."""

    def test_one_client_is_capped_other_clients_are_not(self):
        self.set_env(KANBAN_LOGIN_MAX_PER_IP="3")
        proxy = WebServer(trusted_proxies=server.parse_trusted_proxies("127.0.0.1/32"))
        proxy.__enter__()
        self.addCleanup(proxy.__exit__, None, None, None)
        host = {"Host": f"127.0.0.1:{proxy.port}"}

        def start(ip):
            return raw_request(proxy.port, "GET", "/auth/login", {**host, "X-Forwarded-For": ip})

        self.assertEqual([start("203.0.113.7").status for _ in range(3)], [302, 302, 302])
        blocked = start("203.0.113.7")
        self.assertEqual(blocked.status, 429)
        self.assertIsNotNone(blocked.header("Retry-After"))
        self.assertEqual(start("198.51.100.9").status, 302)
        rows = self.sql("SELECT count(*) AS n FROM auth_flows")[0]["n"]
        self.assertEqual(rows, 4, "a refused start must not write a flow")

    def test_expired_flows_do_not_count_against_the_table_bound(self):
        clock = self.fake_clock()
        b = self.browser()
        with mock.patch.object(auth_routes, "MAX_FLOWS", 2), mock.patch.object(auth_routes, "purge_flows"):
            self.assertEqual([b.start_login().status for _ in range(2)], [302, 302])
            self.assertEqual(b.start_login().status, 429)
            clock.advance(auth_routes.FLOW_TTL_SECS + 1)
            self.assertEqual(b.start_login().status, 302)

    def test_the_leader_purges_flows_and_sessions(self):
        jobs = {j.name: j for j in server._jobs()}
        self.assertIn("auth-purge", jobs)
        clock = self.fake_clock()
        self.browser().start_login()
        sessions.create(self.users["viewer"]["id"], ttl_secs=60)
        clock.advance(auth_routes.FLOW_TTL_SECS + 1)
        jobs["auth-purge"].fn()
        self.assertEqual(self.sql("SELECT count(*) AS n FROM auth_flows")[0]["n"], 0)
        self.assertEqual(self.sql("SELECT count(*) AS n FROM sessions WHERE expires_at <= %s", (clock(),))[0]["n"], 0)


class TestBadCredentialsAreCheap(AuthzCase):
    """N-03: a wrong bearer token or session cookie cost one database round trip each, every time."""

    def count_sessions(self):
        calls = []
        real = _db.session

        def counting(*a, **kw):
            calls.append(a)
            return real(*a, **kw)

        patcher = mock.patch.object(_db, "session", counting)
        patcher.start()
        self.addCleanup(patcher.stop)
        return calls

    def test_a_repeated_bad_credential_hits_the_database_once(self):
        bad_token = "Bearer akt_" + "x" * 40
        bad_cookie = f"{authz.SESSION_COOKIE}={'y' * 43}"
        calls = self.count_sessions()
        for _ in range(5):
            self.assertIsNone(authz.authenticate(bad_token, None))
            self.assertIsNone(authz.authenticate(None, bad_cookie))
        self.assertEqual(len(calls), 2)

    def test_the_negative_entry_expires_and_good_credentials_are_unaffected(self):
        bad_cookie = f"{authz.SESSION_COOKIE}={'z' * 43}"
        self.assertIsNone(authz.authenticate(None, bad_cookie))
        with mock.patch.object(
            authz.time, "monotonic", return_value=authz.time.monotonic() + authz.NEGATIVE_TTL_SECS + 1
        ):
            calls = self.count_sessions()
            self.assertIsNone(authz.authenticate(None, bad_cookie))
            self.assertEqual(len(calls), 1)
        self.assertIsNotNone(authz.authenticate(None, self.cookies["viewer"]))
        self.assertIsNotNone(authz.authenticate(f"Bearer {self.bearers['wtoken']}", None))


class TestHealthDetailsForSuperAdmins(AuthzCase):
    """N-08: process details of /api/health (pid, schema version, leader) are for super admins, not every signed-in user."""

    def health(self, header):
        with WebServer() as web:
            name, _, value = header.partition(": ")
            return web.request("GET", "/api/health", headers={name: value})

    def test_members_and_tokens_see_ok_and_version_only(self):
        for header in (f"Cookie: {self.cookies['outsider']}", f"Authorization: Bearer {self.bearers['otoken']}"):
            with self.subTest(header=header.split(":")[0]):
                status, _, body = self.health(header)
                self.assertEqual(status, 200)
                self.assertEqual(set(body), {"ok", "version", "db"})
                self.assertEqual(body["db"], "")

    def test_super_admins_see_the_details(self):
        with mock.patch.dict(os.environ, {"KANBAN_AUTH_SUPER_ADMINS": "admin@example.com"}):
            status, _, body = self.health(f"Cookie: {self.cookies['admin']}")
        self.assertEqual(status, 200)
        self.assertTrue({"pid", "schema_version", "leader"} <= set(body))


def exchange(port, data, timeout=5):
    """Send raw bytes on a new connection and read until the server closes it (or `timeout` passes quietly).
    Returns (bytes read, closed_by_server)."""
    sock = socket.create_connection(("127.0.0.1", port), timeout=timeout)
    try:
        sock.sendall(data)
        got = b""
        while True:
            try:
                chunk = sock.recv(65536)
            except TimeoutError:
                return got, False
            if not chunk:
                return got, True
            got += chunk
    finally:
        sock.close()


def responses(raw):
    return re.findall(rb"HTTP/1\.[01] (\d{3}) ", raw)  # not anchored: a JSON body ends without a newline


class TestKeepAlive(TempDBTestCase):
    """N-01: HTTP/1.1 keep-alive, and no request desync on any path that answers without reading the body."""

    SMUGGLED = b"GET /api/meta HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n"

    def setUp(self):
        super().setUp()
        self.web = WebServer()
        self.web.__enter__()
        self.addCleanup(self.web.__exit__, None, None, None)
        self.host = f"127.0.0.1:{self.web.port}".encode()

    def test_one_connection_serves_several_requests(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.web.port, timeout=5)
        self.addCleanup(conn.close)
        hdr = {"Host": self.host.decode()}
        conn.request("GET", "/api/meta", headers=hdr)
        first = conn.getresponse()
        first.read()
        self.assertEqual((first.status, first.version), (200, 11))
        self.assertIsNone(first.getheader("Connection"))
        sock = conn.sock
        self.assertIsNotNone(sock, "the server closed a keep-alive connection")
        body = json.dumps({"title": "kept alive"}).encode()
        conn.request("POST", "/api/add", body=body, headers={**hdr, "Content-Type": "application/json"})
        second = conn.getresponse()
        second.read()
        self.assertEqual(second.status, 200)
        conn.request("GET", "/healthz", headers=hdr)
        third = conn.getresponse()
        third.read()
        self.assertEqual(third.status, 200)
        self.assertIs(conn.sock, sock, "all three requests went over one connection")

    def test_pipelined_requests_after_a_read_body_are_all_answered(self):
        body = b'{"title":"p"}'
        post = (
            b"POST /api/add HTTP/1.1\r\nHost: " + self.host + b"\r\nContent-Type: application/json\r\n"
            b"Content-Length: " + str(len(body)).encode() + b"\r\n\r\n" + body
        )
        last = b"GET /healthz HTTP/1.1\r\nHost: " + self.host + b"\r\nConnection: close\r\n\r\n"
        raw, closed = exchange(self.web.port, post + last)
        self.assertTrue(closed)
        self.assertEqual(responses(raw), [b"200", b"200"])

    def assert_no_desync(self, head, body=None):
        body = self.SMUGGLED if body is None else body
        req = head.replace(b"{host}", self.host) + b"Content-Length: " + str(len(body)).encode() + b"\r\n\r\n" + body
        raw, closed = exchange(self.web.port, req)
        self.assertEqual(len(responses(raw)), 1, raw)
        self.assertTrue(closed, "a connection with an unread body must be closed")
        self.assertIn(b"Connection: close", raw)

    def test_early_answers_close_the_connection_instead_of_parsing_the_body(self):
        cases = {
            "forbidden origin": b"POST /api/add HTTP/1.1\r\nHost: {host}\r\nOrigin: http://evil.example\r\n"
            b"Content-Type: application/json\r\n",
            "wrong content type": b"POST /api/add HTTP/1.1\r\nHost: {host}\r\nContent-Type: text/plain\r\n",
            "forbidden host": b"POST /api/add HTTP/1.1\r\nHost: evil.example\r\nContent-Type: application/json\r\n",
            "cross-site": b"POST /api/add HTTP/1.1\r\nHost: {host}\r\nSec-Fetch-Site: cross-site\r\n"
            b"Content-Type: application/json\r\n",
            "GET with a body": b"GET /api/meta HTTP/1.1\r\nHost: {host}\r\n",
            "probe with a body": b"GET /healthz HTTP/1.1\r\nHost: {host}\r\n",
            "unsupported method": b"PATCH /api/add HTTP/1.1\r\nHost: {host}\r\n",
            "OPTIONS": b"OPTIONS /api/add HTTP/1.1\r\nHost: {host}\r\n",
            "two lengths": b"GET /api/meta HTTP/1.1\r\nHost: {host}\r\nContent-Length: 0\r\n",
        }
        for name, head in cases.items():
            with self.subTest(name):
                self.assert_no_desync(head)

    def test_a_write_with_conflicting_lengths_is_refused_and_closed(self):
        body = b'{"title":"x"}'
        smuggled = body + self.SMUGGLED
        req = (
            b"POST /api/add HTTP/1.1\r\nHost: " + self.host + b"\r\nContent-Type: application/json\r\n"
            b"Content-Length: "
            + str(len(body)).encode()
            + b"\r\nContent-Length: "
            + str(len(smuggled)).encode()
            + b"\r\n\r\n"
            + smuggled
        )
        raw, closed = exchange(self.web.port, req)
        self.assertEqual(responses(raw), [b"400"], raw)
        self.assertTrue(closed)

    def test_http_1_0_clients_get_close(self):
        raw, closed = exchange(self.web.port, b"GET /healthz HTTP/1.0\r\nConnection: keep-alive\r\n\r\n")
        self.assertTrue(closed)
        self.assertEqual(responses(raw), [b"200"])

    def test_a_draining_server_closes_after_the_response(self):
        self.web.server.draining = True
        raw, closed = exchange(self.web.port, b"GET /api/meta HTTP/1.1\r\nHost: " + self.host + b"\r\n\r\n")
        self.assertTrue(closed)
        self.assertIn(b"Connection: close", raw)


class TestKeepAliveIdleTimeout(TempDBTestCase):
    """N-01: a write raises the socket timeout to 30 s for its body; the next idle wait is back to the normal one."""

    def test_an_idle_keep_alive_connection_ends_at_the_socket_timeout_after_a_write(self):
        with mock.patch.dict(os.environ, {"KANBAN_SOCKET_TIMEOUT_SECS": "0.5"}), WebServer() as web:
            body = b'{"title":"t"}'
            req = (
                b"POST /api/add HTTP/1.1\r\nHost: 127.0.0.1:" + str(web.port).encode() + b"\r\n"
                b"Content-Type: application/json\r\nContent-Length: " + str(len(body)).encode() + b"\r\n\r\n" + body
            )
            started = time.monotonic()
            raw, closed = exchange(web.port, req, timeout=10)
            self.assertEqual(responses(raw), [b"200"])
            self.assertTrue(closed)
            self.assertLess(time.monotonic() - started, 5)


class TestKeepAliveAuth(AuthzCase):
    """N-01: the 401 of an unauthenticated write does not read the body either."""

    def test_an_unauthenticated_write_closes(self):
        with WebServer() as web:
            body = b"GET /api/meta HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n"
            req = (
                b"POST /api/add HTTP/1.1\r\nHost: 127.0.0.1:" + str(web.port).encode() + b"\r\n"
                b"Content-Type: application/json\r\nContent-Length: " + str(len(body)).encode() + b"\r\n\r\n" + body
            )
            raw, closed = exchange(web.port, req)
        self.assertEqual(responses(raw), [b"401"])
        self.assertTrue(closed)


if __name__ == "__main__":
    unittest.main()
