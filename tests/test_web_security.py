"""Web security guards (B1): Host allowlist, Origin, Sec-Fetch-Site, JSON-only,
body size cap, no CORS headers, security headers on the HTML page."""

import unittest

from agent_kanban import core as k
from tests.helpers import TempDBTestCase, WebServer


class TestWebSecurity(TempDBTestCase):
    def test_1_form_csrf_rejected(self):
        with WebServer() as web:
            status, _, _ = web.request(
                "POST",
                "/api/add",
                body='{"title":"pwn","lane":"worker","x":"="}\r\n',
                headers={"Content-Type": "text/plain"},
            )
        self.assertEqual(status, 415)
        self.assertEqual(k.list_tasks(), [])

    def test_2_foreign_origin_rejected(self):
        with WebServer() as web:
            status, _, _ = web.request(
                "POST",
                "/api/add",
                body={"title": "pwn"},
                headers={"Origin": "https://evil.example"},
            )
        self.assertEqual(status, 403)
        self.assertEqual(k.list_tasks(), [])

    def test_3_post_bad_host_rejected(self):
        with WebServer() as web:
            status, _, _ = web.request("POST", "/api/add", body={"title": "pwn"}, host=f"attacker.example:{web.port}")
        self.assertEqual(status, 403)

    def test_4_get_bad_host_rejected(self):
        with WebServer() as web:
            status, _, _ = web.request("GET", "/api/board", host=f"evil.example:{web.port}")
        self.assertEqual(status, 403)

    def test_5_cross_site_fetch_rejected(self):
        with WebServer() as web:
            status, _, _ = web.request(
                "POST", "/api/add", body={"title": "pwn"}, headers={"Sec-Fetch-Site": "cross-site"}
            )
        self.assertEqual(status, 403)
        self.assertEqual(k.list_tasks(), [])

    def test_6_same_origin_accepted(self):
        with WebServer() as web:
            status, _, _ = web.request(
                "POST",
                "/api/add",
                body={"title": "legit"},
                headers={"Origin": f"http://127.0.0.1:{web.port}"},
            )
        self.assertEqual(status, 200)
        self.assertEqual(len(k.list_tasks()), 1)

    def test_7_post_without_origin_accepted(self):
        with WebServer() as web:
            status, _, _ = web.request("POST", "/api/add", body={"title": "curl-style"})
        self.assertEqual(status, 200)

    def test_8_localhost_host_accepted(self):
        with WebServer() as web:
            status, _, _ = web.request("GET", "/api/board", host=f"localhost:{web.port}")
        self.assertEqual(status, 200)

    def test_9_options_rejected_no_cors(self):
        with WebServer() as web:
            status, headers, _ = web.request("OPTIONS", "/api/add")
        self.assertEqual(status, 405)
        for name in headers:
            self.assertFalse(name.lower().startswith("access-control-"), name)

    def test_10_oversized_body_rejected(self):
        with WebServer() as web:
            status, _, _ = web.request(
                "POST",
                "/api/add",
                body=b"{}",
                headers={"Content-Type": "application/json", "Content-Length": "2000000"},
            )
        self.assertEqual(status, 413)

    def test_11_page_security_headers(self):
        with WebServer() as web:
            status, headers, _ = web.request("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn("frame-ancestors 'none'", headers.get("Content-Security-Policy", ""))
        self.assertEqual(headers.get("X-Frame-Options"), "DENY")

    def test_12_negative_content_length_rejected(self):
        with WebServer() as web:
            status, _, _ = web.request(
                "POST",
                "/api/add",
                body=b"{}",
                headers={"Content-Type": "application/json", "Content-Length": "-5"},
            )
        self.assertEqual(status, 400)

    def test_13_bad_board_name_400_json(self):
        with WebServer() as web:
            status, headers, body = web.request("GET", "/api/board?board=INVALID!!")
        self.assertEqual(status, 400)
        self.assertIn("application/json", headers.get("Content-Type", ""))
        self.assertIn("error", body)

    def test_14_error_responses_have_security_headers(self):
        # send_error() paths (501 for unimplemented methods) must carry the
        # same nosniff/no-store headers as every other response.
        with WebServer() as web:
            status, headers, _ = web.request("PATCH", "/api/health")
        self.assertEqual(status, 501)
        self.assertEqual(headers.get("X-Content-Type-Options"), "nosniff")
        self.assertEqual(headers.get("Cache-Control"), "no-store")


if __name__ == "__main__":
    unittest.main()
