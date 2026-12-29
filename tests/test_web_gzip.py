"""gzip for JSON responses over 1 KB when the client accepts it."""

import gzip
import http.client
import json
import unittest

from agent_kanban import core as k
from agent_kanban.server import app as ws
from tests.helpers import HANG_GUARD_SECS, TempDBTestCase, WebServer


class TestGzip(TempDBTestCase):
    def setUp(self):
        super().setUp()
        for i in range(12):
            k.add_task(f"task {i}", description="lorem ipsum " * 30, board="b1")

    def get(self, web, path, accept=None, inm=None):
        # WebServer.request already sends Accept-Encoding: identity via http.client
        conn = http.client.HTTPConnection("127.0.0.1", web.port, timeout=HANG_GUARD_SECS)
        try:
            conn.putrequest("GET", path, skip_host=True, skip_accept_encoding=True)
            conn.putheader("Host", f"127.0.0.1:{web.port}")
            if accept is not None:
                conn.putheader("Accept-Encoding", accept)
            if inm is not None:
                conn.putheader("If-None-Match", inm)
            conn.endheaders()
            res = conn.getresponse()
            return res.status, dict(res.getheaders()), res.read()
        finally:
            conn.close()

    def test_large_json_is_gzipped_and_decodes_to_the_same_payload(self):
        with WebServer() as web:
            _, plain_headers, plain = self.get(web, "/api/board?board=b1")
            status, headers, raw = self.get(web, "/api/board?board=b1", "gzip, deflate")
        self.assertEqual(status, 200)
        self.assertGreater(len(plain), ws.GZIP_MIN_BYTES)
        self.assertNotIn("Content-Encoding", plain_headers)
        self.assertEqual(headers["Content-Encoding"], "gzip")
        self.assertEqual(headers["Vary"], "Accept-Encoding")
        self.assertEqual(headers["Content-Length"], str(len(raw)))
        self.assertLess(len(raw), len(plain) / 3)
        self.assertEqual(headers["Content-Type"], "application/json; charset=utf-8")
        self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
        self.assertEqual(headers["Cache-Control"], "no-store")
        a, b = json.loads(gzip.decompress(raw)), json.loads(plain)
        a.pop("now"), b.pop("now")
        self.assertEqual(a, b)

    def test_client_without_gzip_gets_identity(self):
        with WebServer() as web:
            for accept in (None, "identity", "gzip;q=0", "br"):
                with self.subTest(accept=accept):
                    _, headers, raw = self.get(web, "/api/board?board=b1", accept)
                    self.assertNotIn("Content-Encoding", headers)
                    json.loads(raw)

    def test_small_bodies_are_not_compressed(self):
        with WebServer() as web:
            _, headers, raw = self.get(web, "/api/health", "gzip")
        self.assertLess(len(raw), ws.GZIP_MIN_BYTES)
        self.assertNotIn("Content-Encoding", headers)
        json.loads(raw)

    def test_304_is_unaffected_and_static_assets_are_gzipped_and_revalidated(self):
        with WebServer() as web:
            _, headers, _ = self.get(web, "/api/board?board=b1", "gzip")
            conn = http.client.HTTPConnection("127.0.0.1", web.port, timeout=HANG_GUARD_SECS)
            conn.putrequest("GET", "/api/board?board=b1", skip_host=True, skip_accept_encoding=True)
            conn.putheader("Host", f"127.0.0.1:{web.port}")
            conn.putheader("Accept-Encoding", "gzip")
            conn.putheader("If-None-Match", headers["ETag"])
            conn.endheaders()
            res = conn.getresponse()
            self.assertEqual(res.status, 304)
            self.assertEqual(res.read(), b"")
            self.assertEqual(res.getheader("Vary"), "Accept-Encoding")
            conn.close()
            _, plain_h, plain = self.get(web, "/static/app.js")
            st, h, raw = self.get(web, "/static/app.js", "gzip")
            self.assertEqual(st, 200)
            self.assertEqual(h["Content-Encoding"], "gzip")
            self.assertEqual(h["Vary"], "Accept-Encoding")
            self.assertEqual(gzip.decompress(raw), plain)
            self.assertNotEqual(h["ETag"], plain_h["ETag"])
            st, h304, raw304 = self.get(web, "/static/app.js", "gzip", h["ETag"])
            self.assertEqual((st, raw304), (304, b""))
            self.assertEqual(h304["ETag"], h["ETag"])
            _, h, _ = self.get(web, "/", "gzip")
            self.assertIn("Content-Security-Policy", h)
            self.assertNotIn("Content-Encoding", h)

    def test_event_stream_is_never_gzipped(self):
        with WebServer() as web:
            conn = http.client.HTTPConnection("127.0.0.1", web.port, timeout=HANG_GUARD_SECS)
            try:
                conn.putrequest("GET", "/api/stream", skip_host=True, skip_accept_encoding=True)
                conn.putheader("Host", f"127.0.0.1:{web.port}")
                conn.putheader("Accept-Encoding", "gzip")
                conn.endheaders()
                res = conn.getresponse()
                self.assertEqual(res.getheader("Content-Type"), "text/event-stream")
                self.assertIsNone(res.getheader("Content-Encoding"))
            finally:
                conn.close()


if __name__ == "__main__":
    unittest.main()
