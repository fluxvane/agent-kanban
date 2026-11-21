"""bucket key parsing and SigV4 presigning for the screenshot proxy."""

import calendar
import unittest
from urllib.parse import parse_qs, urlsplit

from agent_kanban.storage import s3

CFG = {
    "endpoint": "https://s3.example.test",
    "bucket": "agent-kanban",
    "region": "us-east-1",
    "access_key": "AK" + "TEST",
    "secret_key": "sk-" + "x" * 20,
}


class TestParseRef(unittest.TestCase):
    def test_accepted_forms(self):
        cases = {
            "https://s3.example.test/agent-kanban/230/after-a.png?X-Amz-Expires=604800&X-Amz-Signature=dead": "230/after-a.png",
            "https://s3.example.test/agent-kanban/85/qa%20404.png": "85/qa 404.png",
            "s3://agent-kanban/230/a.png": "230/a.png",
            "agent-kanban/230/sub/a.png": "230/sub/a.png",
            "230/a.png": "230/a.png",
            "  230/a.json  ": "230/a.json",
        }
        for ref, key in cases.items():
            self.assertEqual(s3.parse_ref(ref, CFG), key, ref)

    def test_rejected_forms(self):
        for ref in (
            "https://evil.test/agent-kanban/230/a.png",
            "http://s3.example.test/agent-kanban/230/a.png",
            "https://s3.example.test/other-bucket/230/a.png",
            "s3://other/230/a.png",
            "agent-kanban/../secret",
            "agent-kanban/230/",
            "https://s3.example.test/agent-kanban/230/%2e%2e/x",
            "abc/a.png",
            "/etc/passwd",
            "",
        ):
            self.assertIsNone(s3.parse_ref(ref, CFG), ref)

    def test_valid_key(self):
        self.assertEqual(s3.valid_key("230/a.png"), "230/a.png")
        for bad in ("", "/a", "a/", "a//b", "a/../b", "./a", "a\nb", "x" * 1025):
            self.assertIsNone(s3.valid_key(bad), repr(bad))

    def test_content_type_only_rasters_inline(self):
        self.assertEqual(s3.content_type("1/a.PNG"), ("image/png", True))
        self.assertEqual(s3.content_type("1/a.webp"), ("image/webp", True))
        self.assertEqual(s3.content_type("1/a.svg"), ("application/octet-stream", False))
        self.assertEqual(s3.content_type("1/a.html"), ("application/octet-stream", False))


class TestPresign(unittest.TestCase):
    def test_aws_documented_vector(self):
        # AWS SigV4 docs, "Example: presigned URL" (GET /test.txt, 24 May 2013).
        url = s3.sign_url(
            "examplebucket.s3.amazonaws.com",
            "/test.txt",
            None,
            access_key="AKIAIOSFODNN7EXAMPLE",
            secret_key="wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",
            region="us-east-1",
            expires=86400,
            now=calendar.timegm((2013, 5, 24, 0, 0, 0)),
        )
        self.assertTrue(
            url.endswith("X-Amz-Signature=aeeed9bbccd4d02ee5c0109b86d86835f995330da4c265957d157751f604d404")
        )

    def test_presign_is_path_style_and_short_lived(self):
        u = urlsplit(s3.presign("230/a b.png", now=0, cfg=CFG))
        self.assertEqual((u.scheme, u.netloc, u.path), ("https", "s3.example.test", "/agent-kanban/230/a%20b.png"))
        q = parse_qs(u.query)
        self.assertEqual(q["X-Amz-Expires"], [str(s3.PRESIGN_SECS)])
        self.assertTrue(q["X-Amz-Credential"][0].startswith("AKTEST/19700101/us-east-1/s3/"))
        self.assertNotIn(CFG["secret_key"], u.query)

    def test_list_presign_carries_params(self):
        q = parse_qs(urlsplit(s3.presign(params={"list-type": "2", "prefix": "230/"}, now=0, cfg=CFG)).query)
        self.assertEqual((q["list-type"], q["prefix"]), (["2"], ["230/"]))

    def test_enabled_needs_endpoint_and_both_keys(self):
        self.assertTrue(s3.enabled(CFG))
        self.assertFalse(s3.enabled({**CFG, "secret_key": ""}))
        self.assertFalse(s3.enabled({**CFG, "endpoint": ""}), "there is no default endpoint")


if __name__ == "__main__":
    unittest.main()
