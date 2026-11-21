"""ETag / If-None-Match on /api/board and /api/needs-me."""

import time
import unittest
from unittest import mock

from agent_kanban import core as k
from agent_kanban.server import caching
from tests.helpers import TempDBTestCase, WebServer


class TestEtag(TempDBTestCase):
    def setUp(self):
        super().setUp()
        self.task = k.add_task("held", lane="worker", board="b1")
        k.claim("W1", self.task["id"])

    def get(self, web, path, inm=None):
        return web.request("GET", path, headers={"If-None-Match": inm} if inm else None)

    def test_unchanged_board_answers_304_with_empty_body(self):
        for path in ("/api/board?board=b1", "/api/needs-me?board=b1"):
            with self.subTest(path=path), WebServer() as web:
                status, headers, body = self.get(web, path)
                self.assertEqual(status, 200)
                etag = headers["ETag"]
                self.assertTrue(body)
                status, headers2, body2 = self.get(web, path, etag)
                self.assertEqual(status, 304)
                self.assertEqual(body2, b"")
                self.assertEqual(headers2["ETag"], etag)
                self.assertEqual(headers2["Cache-Control"], "no-store")
                self.assertEqual(headers2["X-Content-Type-Options"], "nosniff")
                # weak form and list form both validate; a stale tag does not
                self.assertEqual(self.get(web, path, f"W/{etag}")[0], 304)
                self.assertEqual(self.get(web, path, f'"other", {etag}')[0], 304)
                self.assertEqual(self.get(web, path, '"other"')[0], 200)

    def test_event_invalidates(self):
        with WebServer() as web:
            _, headers, _ = self.get(web, "/api/board?board=b1")
            k.add_task("new", board="b1")
            status, headers2, body = self.get(web, "/api/board?board=b1", headers["ETag"])
        self.assertEqual(status, 200)
        self.assertNotEqual(headers2["ETag"], headers["ETag"])
        self.assertEqual(len(body["tasks"]), 2)

    def test_change_without_event_invalidates(self):
        # A heartbeat with no note/task writes presence + lease but logs no event.
        before = k.last_event_id()
        with WebServer() as web:
            _, headers, first = self.get(web, "/api/board?board=b1")
            time.sleep(0.01)
            k.heartbeat("W1", self.task["id"])
            self.assertEqual(k.last_event_id(), before)  # precondition: really no event
            status, headers2, second = self.get(web, "/api/board?board=b1", headers["ETag"])
        self.assertEqual(status, 200)
        self.assertNotEqual(headers2["ETag"], headers["ETag"])
        w1 = lambda b: next(a for a in b["agents"] if a["name"] == "W1")  # noqa: E731
        self.assertGreater(w1(second)["last_seen"], w1(first)["last_seen"])

    def test_tag_depends_on_query(self):
        with WebServer() as web:
            tags = {
                self.get(web, p)[1]["ETag"]
                for p in ("/api/board?board=b1", "/api/board?board=b1&include_closed=0", "/api/board?board=*")
            }
        self.assertEqual(len(tags), 3)

    def test_tag_changes_with_the_clock_for_stale_flags(self):
        # `stale` is derived from now(): it flips without any write.
        bucket = caching.TAG_BUCKET_SECS
        t0 = 1_800_000_000 // bucket * bucket + 1
        clock = mock.Mock(wraps=time)
        with WebServer() as web, mock.patch.object(caching, "time", clock):
            clock.time.return_value = t0
            _, headers, _ = self.get(web, "/api/board?board=b1")
            clock.time.return_value = t0 + bucket - 2
            self.assertEqual(self.get(web, "/api/board?board=b1", headers["ETag"])[0], 304)
            clock.time.return_value = t0 + bucket
            self.assertEqual(self.get(web, "/api/board?board=b1", headers["ETag"])[0], 200)

    def test_other_endpoints_have_no_etag(self):
        with WebServer() as web:
            _, headers, _ = web.request("GET", "/api/boards")
        self.assertNotIn("ETag", headers)


if __name__ == "__main__":
    unittest.main()
