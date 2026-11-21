"""/api/s3/<key> streams bucket objects through a server-side presign;
/api/s3-list lists a card's folder. The signer is stubbed to a local server."""

import os
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock
from urllib.parse import quote

from agent_kanban.storage import s3
from tests.helpers import TempDBTestCase, WebServer

PNG = b"\x89PNG\r\n\x1a\nfake"
S3_ENV = {
    "KANBAN_S3_ENDPOINT": "https://s3.example.test",
    "KANBAN_S3_ACCESS_KEY": "AK" + "TEST",
    "KANBAN_S3_SECRET_KEY": "sk-" + "y" * 20,
}


class _Upstream(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        if self.path.startswith("/missing"):
            self.send_response(404)
            self.end_headers()
            return
        body = PNG if ".png" in self.path else b"<script>alert(1)</script>"
        self.send_response(200)
        self.send_header("Content-Type", "text/html")  # must not be trusted
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class TestS3Proxy(TempDBTestCase):
    def setUp(self):
        super().setUp()
        self.up = ThreadingHTTPServer(("127.0.0.1", 0), _Upstream)
        threading.Thread(target=self.up.serve_forever, daemon=True).start()
        self.signed = []

        def stub_presign(key=None, **_):
            self.signed.append(key)
            path = "/missing" if key.startswith("404/") else "/" + quote(key)
            return f"http://127.0.0.1:{self.up.server_address[1]}{path}"

        patches = [mock.patch.object(s3, "presign", stub_presign), mock.patch.dict(os.environ, S3_ENV)]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def tearDown(self):
        self.up.shutdown()
        self.up.server_close()
        super().tearDown()

    def test_image_streamed_inline_with_sandbox_csp(self):
        with WebServer() as web:
            status, headers, body = web.request("GET", "/api/s3/230/after%20a.png")
        self.assertEqual((status, body), (200, PNG))
        self.assertEqual(self.signed, ["230/after a.png"])
        self.assertEqual(headers["Content-Type"], "image/png")
        self.assertIn("sandbox", headers["Content-Security-Policy"])
        self.assertNotIn("Content-Disposition", headers)
        self.assertFalse(any(S3_ENV["KANBAN_S3_SECRET_KEY"] in v for v in headers.values()))

    def test_non_image_is_a_download(self):
        with WebServer() as web:
            status, headers, _ = web.request("GET", "/api/s3/230/page.html")
        self.assertEqual(status, 200)
        self.assertEqual(headers["Content-Type"], "application/octet-stream")
        self.assertEqual(headers["Content-Disposition"], "attachment")

    def test_upstream_missing_is_404(self):
        with WebServer() as web:
            status, _, _ = web.request("GET", "/api/s3/404/a.png")
        self.assertEqual(status, 404)

    def test_bad_keys_never_signed(self):
        with WebServer() as web:
            for path in ("/api/s3/", "/api/s3/230/../x.png", "/api/s3/230/%2e%2e/x.png", "/api/s3//etc/passwd"):
                status, _, _ = web.request("GET", path)
                self.assertEqual(status, 404, path)
        self.assertEqual(self.signed, [])

    def test_not_configured_is_503(self):
        with mock.patch.dict(os.environ, {"KANBAN_S3_SECRET_KEY": ""}), WebServer() as web:
            status, _, _ = web.request("GET", "/api/s3/230/a.png")
        self.assertEqual(status, 503)

    def test_foreign_host_blocked(self):
        with WebServer() as web:
            status, _, _ = web.request("GET", "/api/s3/230/a.png", host="evil.example")
        self.assertEqual(status, 403)
        self.assertEqual(self.signed, [])


class TestS3List(TempDBTestCase):
    def test_lists_card_folder(self):
        items = [{"key": "230/a.png", "size": 3, "modified": "2026-09-28T00:00:00Z"}]
        with mock.patch.dict(os.environ, S3_ENV), mock.patch.object(s3, "list_card", return_value=items) as lc:
            with WebServer() as web:
                status, _, body = web.request("GET", "/api/s3-list?card=230")
        self.assertEqual((status, body), (200, {"enabled": True, "items": items}))
        lc.assert_called_once_with(230)

    def test_card_must_be_numeric(self):
        with mock.patch.dict(os.environ, S3_ENV), WebServer() as web:
            status, _, _ = web.request("GET", "/api/s3-list?card=../x")
        self.assertEqual(status, 400)

    def test_disabled_returns_empty(self):
        env = {"KANBAN_S3_ACCESS_KEY": "", "KANBAN_S3_SECRET_KEY": ""}
        with mock.patch.dict(os.environ, env), WebServer() as web:
            status, _, body = web.request("GET", "/api/s3-list?card=230")
        self.assertEqual((status, body), (200, {"enabled": False, "items": []}))

    def test_meta_exposes_endpoint_not_secret(self):
        with mock.patch.dict(os.environ, S3_ENV), WebServer() as web:
            _, _, body = web.request("GET", "/api/meta")
        self.assertEqual(body["s3"]["bucket"], "agent-kanban")
        self.assertTrue(body["s3"]["enabled"])
        self.assertNotIn(S3_ENV["KANBAN_S3_SECRET_KEY"], str(body))
        self.assertNotIn(S3_ENV["KANBAN_S3_ACCESS_KEY"], str(body))


if __name__ == "__main__":
    unittest.main()
