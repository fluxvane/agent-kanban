"""paste an image into a task description. POST /api/s3-upload?card=<id> stores the image in the
screenshot bucket under "<id>/" (signed PUT) and returns the markdown to insert. The bucket is a local stub."""

import os
import socket
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock
from urllib.parse import urlsplit

from agent_kanban import core as k
from agent_kanban.server import app as server
from agent_kanban.storage import s3
from tests.authz_helpers import AuthzCase
from tests.helpers import TempDBTestCase, WebServer

PNG = b"\x89PNG\r\n\x1a\n" + b"\0" * 64
JPEG = b"\xff\xd8\xff\xe0" + b"\0" * 64
S3_ENV = {
    "KANBAN_S3_ENDPOINT": "https://s3.example.test",
    "KANBAN_S3_ACCESS_KEY": "AK" + "TEST",
    "KANBAN_S3_SECRET_KEY": "sk-" + "y" * 20,
}


class _Bucket(BaseHTTPRequestHandler):
    """Records every PUT (path, content type, body)."""

    puts = None
    fail = False

    def log_message(self, *a):
        pass

    def do_PUT(self):
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        self.puts.append((self.path, self.headers.get("Content-Type"), body))
        self.send_response(500 if self.fail else 200)
        self.send_header("Content-Length", "0")
        self.end_headers()


class BucketMixin:
    def start_bucket(self):
        _Bucket.puts, _Bucket.fail = [], False
        self.bucket = ThreadingHTTPServer(("127.0.0.1", 0), _Bucket)
        threading.Thread(target=self.bucket.serve_forever, daemon=True).start()
        self.addCleanup(self.bucket.server_close)
        self.addCleanup(self.bucket.shutdown)
        env = {**S3_ENV, "KANBAN_S3_ENDPOINT": f"http://127.0.0.1:{self.bucket.server_address[1]}"}
        p = mock.patch.dict(os.environ, env)
        p.start()
        self.addCleanup(p.stop)
        return _Bucket.puts


class TestSigning(unittest.TestCase):
    def test_a_put_is_signed_as_a_put(self):
        cfg = {
            "endpoint": "https://s3.example",
            "bucket": "b",
            "region": "us-east-1",
            "access_key": "AK",
            "secret_key": "SK",
        }
        get = s3.presign("1/a.png", now=1_800_000_000, cfg=cfg)
        put = s3.presign("1/a.png", now=1_800_000_000, cfg=cfg, method="PUT")
        self.assertEqual(get.split("X-Amz-Signature=")[0], put.split("X-Amz-Signature=")[0])
        self.assertNotEqual(get.split("X-Amz-Signature=")[1], put.split("X-Amz-Signature=")[1])

    def test_image_sniffing(self):
        self.assertEqual(s3.sniff_image(PNG), ".png")
        self.assertEqual(s3.sniff_image(JPEG), ".jpg")
        self.assertEqual(s3.sniff_image(b"GIF89a" + b"\0" * 8), ".gif")
        self.assertEqual(s3.sniff_image(b"RIFF\0\0\0\0WEBPVP8 "), ".webp")
        for junk in (b"", b"<svg onload=alert(1)>", b"%PDF-1.7", b"RIFF\0\0\0\0WAVE"):
            self.assertIsNone(s3.sniff_image(junk), junk)

    def test_new_keys_live_under_the_card(self):
        a, b = s3.new_key(42, ".png"), s3.new_key(42, ".png")
        self.assertTrue(a.startswith("42/") and a.endswith(".png"))
        self.assertNotEqual(a, b)
        self.assertEqual(s3.valid_key(a), a)
        self.assertEqual(s3.parse_ref(a), a)  # the markdown renderer recognises it as an attachment


class TestUpload(BucketMixin, TempDBTestCase):
    def setUp(self):
        super().setUp()
        self.puts = self.start_bucket()
        self.web = WebServer()
        self.web.__enter__()
        self.addCleanup(self.web.__exit__, None, None, None)
        self.task = k.add_task("needs a screenshot")["id"]

    def upload(self, body, ctype="image/png", card=None, headers=None):
        card = self.task if card is None else card
        return self.web.request(
            "POST", f"/api/s3-upload?card={card}", body=body, headers={"Content-Type": ctype, **(headers or {})}
        )

    def test_an_image_is_stored_under_the_card_and_markdown_comes_back(self):
        status, _, body = self.upload(PNG)
        self.assertEqual(status, 201, body)
        key = body["key"]
        self.assertTrue(key.startswith(f"{self.task}/") and key.endswith(".png"), key)
        self.assertEqual(body["markdown"], f"![image]({key})")
        [(path, ctype, stored)] = self.puts
        self.assertEqual(urlsplit(path).path, f"/agent-kanban/{key}")
        self.assertIn("X-Amz-Signature=", path)
        self.assertEqual((ctype, stored), ("image/png", PNG))

    def test_the_stored_type_follows_the_bytes_not_the_header(self):
        status, _, body = self.upload(JPEG, ctype="image/png")
        self.assertEqual(status, 201, body)
        self.assertTrue(body["key"].endswith(".jpg"))
        self.assertEqual(self.puts[0][1], "image/jpeg")

    def test_only_images_are_accepted(self):
        cases = {
            "json": (b"{}", "application/json"),
            "svg": (b"<svg onload=alert(1)/>", "image/svg+xml"),
            "html as png": (b"<html><script>alert(1)</script>", "image/png"),
            "empty": (b"", "image/png"),
        }
        for name, (data, ctype) in cases.items():
            with self.subTest(name):
                status, _, _ = self.upload(data, ctype)
                self.assertIn(status, (400, 415))
        self.assertEqual(self.puts, [])

    def test_a_missing_task_or_bad_card_is_refused(self):
        self.assertEqual(self.upload(PNG, card=987654)[0], 404)
        self.assertEqual(self.upload(PNG, card="x")[0], 400)
        self.assertEqual(
            self.web.request("POST", "/api/s3-upload", body=PNG, headers={"Content-Type": "image/png"})[0], 400
        )
        self.assertEqual(self.puts, [])

    def test_the_upload_cap_is_larger_than_the_json_cap_but_still_a_cap(self):
        big = PNG + b"\0" * (server.MAX_BODY_BYTES + 10)  # above the 1 MiB JSON cap
        self.assertEqual(self.upload(big)[0], 201)
        self.assertEqual(
            self.web.request(  # announce the size, send little: the 413 comes before any byte is read
                "POST",
                "/api/add",
                body=b"{}",
                headers={"Content-Type": "application/json", "Content-Length": str(len(big))},
            )[0],
            413,
        )
        with mock.patch.object(server, "MAX_UPLOAD_BYTES", 1000):
            self.assertEqual(self.upload(PNG + b"\0" * 2000)[0], 413)

    def test_s3_not_configured_or_failing(self):
        with mock.patch.dict(os.environ, {"KANBAN_S3_ACCESS_KEY": ""}):
            self.assertEqual(self.upload(PNG)[0], 503)
        _Bucket.fail = True
        status, _, body = self.upload(PNG)
        self.assertEqual((status, body), (502, {"error": "upload failed"}))

    def test_a_refused_upload_closes_the_connection(self):
        """Answered before the body is read: the image bytes must never be parsed as a next request."""
        body = b"GET /api/meta HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n"
        req = (
            f"POST /api/s3-upload?card={self.task} HTTP/1.1\r\nHost: 127.0.0.1:{self.web.port}\r\n"
            f"Content-Type: text/plain\r\nContent-Length: {len(body)}\r\n\r\n"
        ).encode() + body
        s = socket.create_connection(("127.0.0.1", self.web.port), timeout=5)
        self.addCleanup(s.close)
        s.sendall(req)
        got = b""
        while chunk := s.recv(65536):
            got += chunk
        self.assertEqual(got.count(b"HTTP/1.1 "), 1, got)
        self.assertIn(b" 415 ", got)

    def test_meta_tells_the_page_the_upload_limit(self):
        status, _, body = self.web.request("GET", "/api/meta")
        self.assertEqual(status, 200)
        self.assertEqual(body["s3"]["upload_max_bytes"], server.MAX_UPLOAD_BYTES)


class TestUploadAccess(BucketMixin, AuthzCase):
    def setUp(self):
        super().setUp()
        self.puts = self.start_bucket()
        self.web = WebServer()
        self.web.__enter__()
        self.addCleanup(self.web.__exit__, None, None, None)
        self.alpha = self.fresh_task()

    def test_board_members_can_upload(self):
        # outsider and owner are not members of alpha: upload on that board's task is hidden
        expect = {"anonymous": 401, "outsider": 404, "viewer": 201, "editor": 201, "wtoken": 201, "owner": 404}
        for who, want in expect.items():
            with self.subTest(who=who):
                h = {"Content-Type": "image/png"}
                if who in self.cookies:
                    h["Cookie"] = self.cookies[who]
                elif who in self.bearers:
                    h["Authorization"] = f"Bearer {self.bearers[who]}"
                status, _, body = self.web.request("POST", f"/api/s3-upload?card={self.alpha}", body=PNG, headers=h)
                self.assertEqual(status, want, body)
        self.assertEqual(len(self.puts), 3)

    def test_a_missing_card_is_not_found(self):
        h = {"Content-Type": "image/png", "Cookie": self.cookies["outsider"]}
        missing = self.web.request("POST", "/api/s3-upload?card=987654", body=PNG, headers=h)
        self.assertEqual(missing[0], 404)

    def test_non_ascii_digits_are_not_a_task_id(self):
        h = {"Content-Type": "image/png", "Cookie": self.cookies["editor"]}
        status, _, _ = self.web.request("POST", "/api/s3-upload?card=%D9%A1", body=PNG, headers=h)
        self.assertEqual(status, 400)

    def test_a_database_error_is_a_500_not_a_dropped_connection(self):
        h = {"Content-Type": "image/png", "Cookie": self.cookies["editor"]}
        with mock.patch.object(k, "get_task", side_effect=RuntimeError("boom")):
            status, _, body = self.web.request("POST", f"/api/s3-upload?card={self.alpha}", body=PNG, headers=h)
        self.assertEqual((status, body), (500, {"error": "internal"}))


if __name__ == "__main__":
    unittest.main()
