"""Security review: one regression test per finding that was fixed.
Every test here failed on develop before its fix."""

import http.client
import os
import socket
import tempfile
import threading
import time
import unittest
from contextlib import contextmanager
from unittest import mock

import psycopg.errors

from agent_kanban import core as k
from agent_kanban.auth import authz, identity, sessions, tokens
from agent_kanban.integrations import gitlab
from agent_kanban.server import app as server
from agent_kanban.server.routes import stream
from tests.authz_helpers import AuthzCase
from tests.helpers import TempDBTestCase, WebServer


@contextmanager
def env(**values):
    """Set (str) or remove (None) environment variables for the block, with an empty KANBAN_HOME."""
    with tempfile.TemporaryDirectory() as home, mock.patch.dict(os.environ, {"KANBAN_HOME": home}):
        for name, value in values.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value
        yield


class TestConnectionBurst(unittest.TestCase):
    """F-02: the listen backlog."""

    def test_a_burst_of_new_connections_is_all_served(self):
        n, results = 150, []

        def one(port):
            try:
                c = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
                c.request("GET", "/healthz")
                results.append(c.getresponse().status)
                c.close()
            except OSError as e:
                results.append(type(e).__name__)

        with WebServer() as web:
            threads = [threading.Thread(target=one, args=(web.port,)) for _ in range(n)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
        self.assertEqual(results, [200] * n)


class TestIdleSockets(unittest.TestCase):
    """F-03: idle and half-sent connections."""

    def test_a_zero_timeout_means_none_not_non_blocking_sockets(self):
        with env(KANBAN_SOCKET_TIMEOUT_SECS="0"), WebServer() as web:
            s = socket.create_connection(("127.0.0.1", web.port), timeout=10)
            self.addCleanup(s.close)
            time.sleep(0.3)  # the handler is already waiting for the request line: a non-blocking socket fails here
            s.sendall(b"GET /healthz HTTP/1.1\r\nHost: x\r\n\r\n")
            self.assertTrue(s.recv(100).startswith(b"HTTP/1."))

    def test_idle_and_half_sent_requests_are_dropped(self):
        with env(KANBAN_SOCKET_TIMEOUT_SECS="0.3"), WebServer() as web:
            for sent in (b"", b"GET /api/board HTTP/1.1\r\nHost: 127.0.0.1"):
                with self.subTest(sent=sent):
                    s = socket.create_connection(("127.0.0.1", web.port), timeout=10)
                    self.addCleanup(s.close)
                    s.sendall(sent)
                    try:
                        self.assertEqual(s.recv(1), b"")
                    except TimeoutError:
                        self.fail("the server holds a connection that sends nothing, for ever")


class TestPublicUrlNeedsAuth(unittest.TestCase):
    """F-01: a public address with KANBAN_AUTH=off would make every visitor the board owner."""

    def test_public_https_url_with_auth_off_refuses_to_start(self):
        for auth in (None, "off", "0"):
            with self.subTest(auth=auth), env(KANBAN_PUBLIC_URL="https://kanban.example.test", KANBAN_AUTH=auth):
                with self.assertRaisesRegex(ValueError, "KANBAN_AUTH=required"):
                    server.main(0)  # raises before binding a port

    def test_the_guard_lets_proper_configurations_through(self):
        for url, auth in (
            ("https://kanban.example.test", "required"),
            (None, None),  # local board: no public address, no auth, as ever
            ("http://127.0.0.1:18765", None),  # loopback "public" URL (local OAuth development)
        ):
            with self.subTest(url=url, auth=auth), env(KANBAN_PUBLIC_URL=url, KANBAN_AUTH=auth):
                server.require_auth_when_public()


class TestGuardLetsLinksIn(unittest.TestCase):
    """F-04: opening the board from a link on another site (Slack, GitLab, mail) is a cross-site navigation."""

    NAV = {"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document"}

    def test_cross_site_navigation_to_the_shell_is_served_everything_else_is_refused(self):
        with WebServer() as web:
            self.assertEqual(web.request("GET", "/", headers=self.NAV)[0], 200)
            self.assertEqual(web.request("GET", "/index.html", headers=self.NAV)[0], 200)
            framed = {**self.NAV, "Sec-Fetch-Dest": "iframe"}
            self.assertEqual(web.request("GET", "/", headers=framed)[0], 403)
            self.assertEqual(web.request("GET", "/api/board", headers=self.NAV)[0], 403)
            self.assertEqual(web.request("GET", "/api/board", headers={**self.NAV, "Sec-Fetch-Mode": "cors"})[0], 403)
            self.assertEqual(web.request("POST", "/api/add", body={"title": "x"}, headers=self.NAV)[0], 403)


class TestErrorTextStaysInside(TempDBTestCase):
    """F-05: a database error must not reach the client with its SQL text."""

    def test_a_non_string_op_id_is_a_plain_validation_error(self):
        with WebServer() as web:
            status, _, body = web.request("POST", "/api/add", body={"title": "x", "op_id": 5})
        self.assertEqual((status, body), (400, {"error": "op_id must be a string"}))

    def test_unexpected_database_errors_are_a_generic_500(self):
        boom = psycopg.errors.UndefinedFunction("function hashtextextended(smallint) does not exist\nLINE 1: SELECT 1")
        with WebServer() as web, mock.patch.object(k, "add_task", side_effect=boom):
            status, _, body = web.request("POST", "/api/add", body={"title": "x"})
        self.assertEqual((status, body), (500, {"error": "internal"}))

    def test_bad_input_that_postgres_rejects_stays_a_400_with_a_fixed_message(self):
        with WebServer() as web:
            status, _, body = web.request("POST", "/api/add", body={"title": "a\u0000b"})
        self.assertEqual((status, body), (400, {"error": "invalid value"}))


class TestGitlabTokenStaysHome(unittest.TestCase):
    """F-06: the GitLab token goes to the configured GitLab host only, never to a host named in a task link."""

    def test_foreign_hosts_are_never_sent_the_token(self):
        sent = []

        def fake_http(url, tok):
            sent.append((url, tok))
            return {"state": "opened"}

        with env(KANBAN_GITLAB_HOST=None):
            for host in ("evil.example", "gitlab.com.evil.example", "gitlab.com@evil.example", "gitlab.com:444"):
                with self.subTest(host=host):
                    self.assertIsNone(gitlab.fetch_mr_state(host, "g/p", 1, "tok", http=fake_http))
            self.assertEqual(sent, [])
            self.assertEqual(gitlab.fetch_mr_state("GitLab.com", "g/p", 1, "tok", http=fake_http)["state"], "opened")
            self.assertEqual([u.split("/")[2] for u, _ in sent], ["GitLab.com"])
        with env(KANBAN_GITLAB_HOST="gitlab.example.com"):
            self.assertIsNone(gitlab.fetch_mr_state("gitlab.com", "g/p", 1, "tok", http=fake_http))
            self.assertIsNotNone(gitlab.fetch_mr_state("gitlab.example.com", "g/p", 1, "tok", http=fake_http))


class TestStreamOutlivesItsCredentials(AuthzCase):
    """F-07: an open /api/stream is re-authenticated, so logout, a disabled user or a revoked token end it."""

    def setUp(self):
        super().setUp()
        self.web = WebServer()
        self.web.__enter__()
        self.addCleanup(self.web.__exit__, None, None, None)
        patch = mock.patch.object(stream, "STREAM_AUTH_RECHECK_SECS", 0.1)
        patch.start()
        self.addCleanup(patch.stop)

    def open_stream(self, header):
        sock = socket.create_connection(("127.0.0.1", self.web.port), timeout=8)
        self.addCleanup(sock.close)
        sock.sendall(f"GET /api/stream HTTP/1.1\r\nHost: 127.0.0.1:{self.web.port}\r\n{header}\r\n\r\n".encode())
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = sock.recv(4096)
            self.assertTrue(chunk, "the server closed the stream before the headers")
            head += chunk
        self.assertIn(b"200 OK", head)
        return sock

    def assert_open_then(self, sock, end_credentials):
        sock.settimeout(1.0)
        with self.assertRaises(TimeoutError, msg="a valid session must keep its stream"):
            sock.recv(4096)
        end_credentials()
        sock.settimeout(8)
        try:
            while sock.recv(4096):
                pass
        except TimeoutError:
            self.fail("the stream is still open after its credentials ended")

    def test_a_new_membership_reaches_an_open_stream(self):
        sock = self.open_stream(f"Cookie: {self.cookies['outsider']}")  # sees no board yet
        with self.as_system():
            authz.set_member("alpha", self.users["outsider"]["id"])
            task = self.fresh_task()
        sock.settimeout(0.5)
        seen, deadline = b"", time.monotonic() + 8
        while b"event: changed" not in seen and time.monotonic() < deadline:
            with self.as_system():
                k.update(task, "OWNER", note="poke")  # one write per round, until the refreshed stream sees it
            try:
                seen += sock.recv(4096)
            except TimeoutError:
                pass
        self.assertIn(b"event: changed", seen)

    def test_logout_ends_the_stream(self):
        cookie = self.cookies["viewer"]
        sock = self.open_stream(f"Cookie: {cookie}")
        self.assert_open_then(sock, lambda: sessions.end(cookie.split("=", 1)[1]))

    def test_disabling_the_user_ends_the_stream(self):
        sock = self.open_stream(f"Cookie: {self.cookies['viewer']}")
        self.assert_open_then(sock, lambda: identity.set_disabled(self.users["viewer"]["id"]))

    def test_revoking_the_token_ends_the_stream(self):
        raw, row = tokens.create(self.users["editor"]["id"], "stream", role="worker")
        sock = self.open_stream(f"Authorization: Bearer {raw}")
        self.assert_open_then(sock, lambda: tokens.revoke(row["id"], self.users["editor"]["id"]))


class TestReplayAfterLosingAccess(AuthzCase):
    """F-08: a stored idempotent result is not served to someone who can no longer see the board (disabled)."""

    def test_a_replayed_op_id_is_hidden_once_the_user_is_disabled(self):
        tid = self.fresh_task()
        editor = self.principals["editor"]
        with authz.use(editor):
            first = k.claim("W1", tid, op_id="op-1")
            k.update(tid, "W1", note="n", op_id="op-2")
            self.assertEqual(k.claim("W1", tid, op_id="op-1"), first)  # a member's retry still replays
        identity.set_disabled(self.users["editor"]["id"])
        authz.reset()
        with authz.use(editor):
            for replay in (
                lambda: k.claim("W1", tid, op_id="op-1"),
                lambda: k.update(tid, "W1", note="n", op_id="op-2"),
            ):
                with self.assertRaises(authz.PermissionDenied) as cm:
                    replay()
                self.assertTrue(cm.exception.hidden)


if __name__ == "__main__":
    unittest.main()
