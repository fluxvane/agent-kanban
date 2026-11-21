"""server ops: health probes, KANBAN_PUBLIC_URL / trusted proxies, body cap, access log, SIGTERM."""

import http.client
import json
import os
import signal
import subprocess
import sys
import threading
import time
import unittest
from types import SimpleNamespace
from unittest import mock

from agent_kanban import core as k
from agent_kanban.server import app as ws
from agent_kanban.server import runtime
from agent_kanban.storage import db
from tests.helpers import HANG_GUARD_SECS, TempDBTestCase, WebServer

POD_HOST = "10.42.7.19:8080"  # what the kubelet sends: Host = pod ip


class TestProbes(TempDBTestCase):
    def test_healthz_needs_no_database_no_auth_no_host_check(self):
        with WebServer() as web, mock.patch.object(db, "pool", side_effect=AssertionError("DB touched")):
            status, headers, body = web.request("GET", "/healthz", host=POD_HOST)
        self.assertEqual((status, body), (200, b"ok"))
        self.assertEqual(headers["X-Content-Type-Options"], "nosniff")

    def test_readyz_is_ready_when_the_database_answers(self):
        with WebServer() as web:
            status, _, body = web.request("GET", "/readyz", host=POD_HOST)
        self.assertEqual((status, body), (200, {"ok": True}))

    def test_readyz_503_without_details_when_the_database_is_down(self):
        boom = RuntimeError("could not connect to server: postgresql://bob:" + "pw" + "@db.internal:5432/x")
        with WebServer() as web, mock.patch.object(db, "pool", side_effect=boom):
            status, _, body = web.request("GET", "/readyz", host=POD_HOST)
        self.assertEqual((status, body), (503, {"error": "database unavailable"}))

    def test_readyz_503_while_draining(self):
        with WebServer() as web:
            web.server.draining = True
            status, _, body = web.request("GET", "/readyz", host=POD_HOST)
        self.assertEqual((status, body), (503, {"error": "shutting down"}))

    def test_probe_host_does_not_open_the_api(self):
        with WebServer() as web:
            self.assertEqual(web.request("GET", "/api/board", host=POD_HOST)[0], 403)
            self.assertEqual(web.request("POST", "/api/add", body={"title": "x"}, host=POD_HOST)[0], 403)
        self.assertEqual(k.list_tasks(), [])


class TestPublicUrl(TempDBTestCase):
    HOST = "kanban.example.test"

    def test_public_host_is_allowed_exactly_as_browsers_send_it(self):
        with WebServer(public=f"https://{self.HOST}") as web:
            self.assertEqual(web.request("GET", "/api/board", host=self.HOST)[0], 200)
            self.assertEqual(web.request("GET", "/api/board", host=self.HOST.upper())[0], 200)
            self.assertEqual(web.request("GET", "/api/board", host="evil.example.test")[0], 403)
            self.assertEqual(web.request("GET", "/api/board", host=f"{self.HOST}:9999")[0], 403)
            # loopback keeps working next to it (CLI / MCP proxy on the same pod)
            self.assertEqual(web.request("GET", "/api/board")[0], 200)

    def test_post_behind_tls_termination_accepts_the_https_origin_only(self):
        with WebServer(public=f"https://{self.HOST}") as web:
            post = lambda origin: web.request(  # noqa: E731
                "POST", "/api/add", body={"title": "t"}, headers={"Origin": origin}, host=self.HOST
            )
            self.assertEqual(post(f"https://{self.HOST}")[0], 200)
            self.assertEqual(post(f"http://{self.HOST}")[0], 403, "plain http is not our public origin")
            self.assertEqual(post("https://evil.example.test")[0], 403)
            self.assertEqual(post(f"https://{self.HOST}.evil.example.test")[0], 403)
            self.assertEqual(post("null")[0], 403)
        self.assertEqual(len(k.list_tasks()), 1)

    def test_http_public_url_also_accepts_the_http_origin(self):
        with WebServer(public=f"http://{self.HOST}") as web:
            for origin in (f"http://{self.HOST}", f"https://{self.HOST}"):
                status, _, _ = web.request(
                    "POST", "/api/add", body={"title": "t"}, headers={"Origin": origin}, host=self.HOST
                )
                self.assertEqual(status, 200, origin)

    def test_loopback_origin_still_http_only_as_before(self):
        with WebServer(public=f"https://{self.HOST}") as web:
            status, _, _ = web.request(
                "POST", "/api/add", body={"title": "t"}, headers={"Origin": f"http://127.0.0.1:{web.port}"}
            )
        self.assertEqual(status, 200)

    def test_without_public_url_nothing_extra_is_trusted(self):
        with WebServer() as web:
            self.assertEqual(web.request("GET", "/api/board", host=self.HOST)[0], 403)
            status, _, _ = web.request(
                "POST", "/api/add", body={"title": "t"}, headers={"Origin": f"https://127.0.0.1:{web.port}"}
            )
        self.assertEqual(status, 403)

    def test_public_url_from_the_environment(self):
        with mock.patch.dict(os.environ, {"KANBAN_PUBLIC_URL": f"https://{self.HOST}"}):
            with WebServer() as web:
                self.assertEqual(web.request("GET", "/api/board", host=self.HOST)[0], 200)

    def test_public_url_must_be_a_bare_origin(self):
        for bad in ("kanban.example.test", "ftp://x.test", "https://x.test/app", "https://x.test?a=1"):
            with self.assertRaises(ValueError, msg=bad):
                ws.make_server(0, public=bad)


class TestProxyHeaders(unittest.TestCase):
    def handler(self, peer, headers=None, trusted=("10.0.0.0/8",), public=None):
        return SimpleNamespace(
            client_address=(peer, 4242),
            headers=headers or {},
            server=SimpleNamespace(trusted_proxies=ws.parse_trusted_proxies(list(trusted)), public_url=public),
        )

    def test_forwarded_proto_is_trusted_only_from_a_trusted_proxy(self):
        xfp = {"X-Forwarded-Proto": "https"}
        self.assertTrue(ws.is_secure_request(self.handler("10.1.2.3", xfp)))
        self.assertFalse(ws.is_secure_request(self.handler("203.0.113.9", xfp)), "spoofable by any client")
        self.assertFalse(ws.is_secure_request(self.handler("10.1.2.3", xfp, trusted=())), "default: trust nothing")
        self.assertFalse(ws.is_secure_request(self.handler("10.1.2.3", {"X-Forwarded-Proto": "http"})))
        self.assertTrue(ws.is_secure_request(self.handler("10.1.2.3", {"X-Forwarded-Proto": "https, http"})))

    def test_public_https_host_counts_as_secure_without_a_trusted_proxy(self):
        pub = "https://kanban.example.test"
        h = self.handler("203.0.113.9", {"Host": "kanban.example.test"}, trusted=(), public=pub)
        self.assertTrue(ws.is_secure_request(h))
        self.assertFalse(ws.is_secure_request(self.handler("203.0.113.9", {"Host": "127.0.0.1:8765"}, public=pub)))
        self.assertFalse(
            ws.is_secure_request(self.handler("203.0.113.9", {"Host": "kanban.example.test"}, public="http://x"))
        )

    def test_a_trusted_proxy_saying_http_wins_over_the_public_url(self):
        h = self.handler(
            "10.1.2.3",
            {"X-Forwarded-Proto": "http", "Host": "kanban.example.test"},
            public="https://kanban.example.test",
        )
        self.assertFalse(ws.is_secure_request(h))

    def test_client_ip_rules(self):
        cases = [
            # (peer, X-Forwarded-For, trusted, expected)
            ("203.0.113.9", "1.2.3.4", ("10.0.0.0/8",), "203.0.113.9"),  # untrusted peer: header is a lie
            ("10.1.2.3", "1.2.3.4", ("10.0.0.0/8",), "1.2.3.4"),
            ("10.1.2.3", "9.9.9.9, 1.2.3.4", ("10.0.0.0/8",), "1.2.3.4"),  # right-most untrusted wins
            ("10.1.2.3", "1.2.3.4, 10.9.9.9", ("10.0.0.0/8",), "1.2.3.4"),  # inner proxy skipped
            ("10.1.2.3", "", ("10.0.0.0/8",), "10.1.2.3"),
            ("10.1.2.3", "garbage", ("10.0.0.0/8",), "10.1.2.3"),
            ("10.1.2.3", "1.2.3.4", (), "10.1.2.3"),
            ("::ffff:10.1.2.3", "1.2.3.4", ("10.0.0.0/8",), "1.2.3.4"),  # v4-mapped peer
            ("fd00::5", "2001:db8::1", ("fd00::/8",), "2001:db8::1"),
        ]
        for peer, xff, trusted, want in cases:
            h = self.handler(peer, {"X-Forwarded-For": xff}, trusted=trusted)
            self.assertEqual(ws.client_ip(h), want, (peer, xff, trusted))

    def test_trusted_proxies_parsing(self):
        self.assertEqual(
            [str(n) for n in ws.parse_trusted_proxies("10.0.0.0/8, 192.0.2.5 ,")], ["10.0.0.0/8", "192.0.2.5/32"]
        )
        self.assertEqual(ws.parse_trusted_proxies(None), [])
        self.assertEqual(ws.parse_trusted_proxies(""), [])
        with self.assertRaises(ValueError):
            ws.parse_trusted_proxies("10.0.0.0/8, not-an-ip")

    def test_trusted_proxies_come_from_the_environment(self):
        with mock.patch.dict(os.environ, {"KANBAN_TRUSTED_PROXIES": "10.0.0.0/8,172.16.0.0/12"}):
            srv = ws.make_server(0)
        try:
            self.assertEqual([str(n) for n in srv.trusted_proxies], ["10.0.0.0/8", "172.16.0.0/12"])
        finally:
            srv.server_close()
        srv = ws.make_server(0)
        try:
            self.assertEqual(srv.trusted_proxies, [])
        finally:
            srv.server_close()


class TestBodyCapAndAccessLog(TempDBTestCase):
    def test_body_over_the_cap_is_413_before_reading_for_every_method(self):
        with mock.patch.object(ws, "MAX_BODY_BYTES", 100), WebServer() as web:
            headers = {"Content-Type": "application/json", "Content-Length": "101"}
            self.assertEqual(web.request("POST", "/api/add", body=b"{}", headers=headers)[0], 413)
            self.assertEqual(web.request("POST", "/hooks/github", body=b"{}", headers=headers)[0], 413)
            self.assertEqual(web.request("GET", "/api/board", body=b"{}", headers={"Content-Length": "101"})[0], 413)
            exactly_at_cap = json.dumps({"title": "x" * 87}).encode()
            self.assertEqual(len(exactly_at_cap), 100)
            self.assertEqual(
                web.request("POST", "/api/add", body=exactly_at_cap, headers={"Content-Type": "application/json"})[0],
                200,
            )

    def test_chunked_bodies_are_refused_instead_of_desyncing_the_connection(self):
        with WebServer() as web:
            status, _, _ = web.request(
                "POST", "/api/add", body=b"0\r\n\r\n", headers={"Transfer-Encoding": "chunked", "Content-Length": "5"}
            )
        self.assertEqual(status, 411)

    def test_one_access_line_per_request_without_query_headers_or_body(self):
        lines, arrived = [], threading.Semaphore(0)

        def sink(line):
            lines.append(line)
            arrived.release()

        secret = "tok" + "en-value"
        with mock.patch.object(runtime, "_write_line", sink), WebServer() as web:
            web.server.access_log = True
            status, headers, _ = web.request(
                "GET",
                f"/api/board?q={secret}",
                headers={"Cookie": f"sid={secret}", "Authorization": f"Bearer {secret}", "X-Request-Id": "trace-42"},
            )
            self.assertEqual(status, 200)
            self.assertEqual(headers["X-Request-Id"], "trace-42")
            self.assertTrue(arrived.acquire(timeout=HANG_GUARD_SECS))
            status, _, _ = web.request("POST", "/api/add", body={"title": secret})
            self.assertTrue(arrived.acquire(timeout=HANG_GUARD_SECS))
        self.assertEqual(len(lines), 2)
        self.assertIn("GET /api/board 200", lines[0])
        self.assertIn("rid=trace-42", lines[0])
        self.assertIn("POST /api/add 200", lines[1])
        for line in lines:
            self.assertNotIn(secret, line)

    def test_access_log_is_off_unless_the_server_enables_it(self):
        with mock.patch.object(runtime, "_write_line") as sink, WebServer() as web:
            web.request("GET", "/healthz", host=POD_HOST)
        sink.assert_not_called()

    def test_failed_requests_are_logged_with_their_status(self):
        lines, arrived = [], threading.Semaphore(0)
        with mock.patch.object(runtime, "_write_line", lambda line: (lines.append(line), arrived.release())):
            with WebServer() as web:
                web.server.access_log = True
                web.request("GET", "/api/board", host="evil.example")
                self.assertTrue(arrived.acquire(timeout=HANG_GUARD_SECS))
        self.assertIn("GET /api/board 403", lines[0])


class TestSigterm(TempDBTestCase):
    """Real process: `agent-kanban serve`, SIGTERM -> streams end, exit 0 in < 10 s."""

    def start(self, **env):
        proc = subprocess.Popen(
            [sys.executable, "-m", "agent_kanban", "serve", "--port", "0"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env={**os.environ, "LOG_FORMAT": "json", **env},
        )
        self.addCleanup(lambda: proc.poll() is None and proc.kill())
        self.addCleanup(proc.stdout.close)
        self.addCleanup(proc.stderr.close)
        while True:  # blocks on the child's own "listening" line
            line = proc.stdout.readline()
            if not line:
                self.fail(f"server exited early: {proc.stderr.read()}")
            rec = json.loads(line)
            if rec["msg"] == "listening":
                return proc, rec["port"]

    def wait_ready(self, port):
        """Probe /readyz like the kubelet does until it is green. The first probe opens the pool and migrates the
        fresh test schema, which can outlast the 2 s probe budget on a loaded runner (503 until it is done)."""
        deadline = time.monotonic() + HANG_GUARD_SECS
        while True:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=HANG_GUARD_SECS)
            try:
                conn.request("GET", "/readyz", headers={"Host": "10.9.9.9:80"})
                res = conn.getresponse()
                res.read()
                if res.status == 200:
                    return
                self.assertEqual(res.status, 503)  # not ready yet is the only other acceptable answer
            finally:
                conn.close()
            self.assertLess(time.monotonic(), deadline, "/readyz never became ready")
            time.sleep(0.1)

    def test_sigterm_drains_streams_and_exits_zero(self):
        proc, port = self.start()
        self.wait_ready(port)
        stream = http.client.HTTPConnection("127.0.0.1", port, timeout=HANG_GUARD_SECS)
        stream.request("GET", "/api/stream")
        res = stream.getresponse()
        self.assertEqual(res.status, 200)

        proc.send_signal(signal.SIGTERM)
        self.assertEqual(proc.wait(timeout=10), 0)
        self.assertIn(b": shutdown", res.read())
        out = proc.stdout.read()
        self.assertIn('"msg": "draining"', out)
        self.assertIn('"msg": "stopped"', out)
        stream.close()

    def test_sigint_is_graceful_too(self):
        proc, _ = self.start()
        proc.send_signal(signal.SIGINT)
        self.assertEqual(proc.wait(timeout=10), 0)


if __name__ == "__main__":
    unittest.main()
