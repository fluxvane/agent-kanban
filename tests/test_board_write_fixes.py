"""The web UI's write routes match the path, not the full request target: a POST that carries a
query string (?board=dev) must reach its route instead of answering 404."""

import unittest

from agent_kanban import core as k
from tests.helpers import TempDBTestCase, WebServer


class TestBoardWriteQueryString(TempDBTestCase):
    def post(self, path, body):
        with WebServer() as web:
            return web.request("POST", path, body=body)

    def test_add_with_a_query_string_reaches_the_route(self):
        status, _, body = self.post("/api/add?board=b1", {"title": "with a query", "board": "b1"})
        self.assertEqual(status, 200, body)
        self.assertEqual(k.get_task(body["id"])["title"], "with a query")

    def test_update_with_a_query_string_reaches_the_route(self):
        t = k.add_task("update me", board="b1")
        status, _, body = self.post("/api/update?board=b1", {"id": t["id"], "title": "renamed"})
        self.assertEqual(status, 200, body)
        self.assertEqual(k.get_task(t["id"])["title"], "renamed")

    def test_note_with_a_query_string_reaches_the_route(self):
        t = k.add_task("noted", board="b1")
        status, _, body = self.post("/api/note?board=b1", {"id": t["id"], "note": "hello"})
        self.assertEqual(status, 200, body)
        ev = k.get_task(t["id"])["events"][0]
        self.assertEqual((ev["kind"], ev["message"]), ("note", "hello"))

    def test_pause_with_a_query_string_reaches_the_route(self):
        t = k.add_task("pause me", board="b1")
        k.claim("W1", t["id"])  # only a claimed task can be paused
        status, _, body = self.post("/api/pause?board=b1", {"id": t["id"], "until": "+10m"})
        self.assertEqual(status, 200, body)
        self.assertEqual(k.get_task(t["id"])["status"], "paused")

    def test_an_unknown_route_with_a_query_string_is_still_not_found(self):
        status, _, body = self.post("/api/nosuchroute?board=b1", {"title": "x"})
        self.assertEqual((status, body), (404, {"error": "not found"}))


if __name__ == "__main__":
    unittest.main()
