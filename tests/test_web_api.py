"""multi-board web API — health, boards, board filter, add with board."""

import unittest

from agent_kanban import core as k
from agent_kanban.storage import db
from tests.helpers import TempDBTestCase, WebServer


class TestWebApi(TempDBTestCase):
    def test_health(self):
        with WebServer() as web:
            status, _, body = web.request("GET", "/api/health")
        self.assertEqual(status, 200)
        for key in ("ok", "version", "db", "schema_version", "pid"):
            self.assertIn(key, body)
        self.assertTrue(body["ok"])
        self.assertEqual(body["db"], db.describe())

    def test_boards_counts(self):
        k.add_task("a")
        k.add_task("b", board="two")
        with WebServer() as web:
            status, _, body = web.request("GET", "/api/boards")
        self.assertEqual(status, 200)
        names = {b["name"]: b for b in body}
        self.assertEqual(names["default"]["counts"], {"todo": 1})
        self.assertEqual(names["two"]["counts"], {"todo": 1})
        self.assertIn("lanes", names["default"])

    def test_board_filter(self):
        k.add_task("in a", board="boarda")
        k.add_task("in b", board="boardb")
        with WebServer() as web:
            status, _, body = web.request("GET", "/api/board?board=boarda")
            self.assertEqual(status, 200)
            self.assertEqual([t["title"] for t in body["tasks"]], ["in a"])
            status, _, body = web.request("GET", "/api/board?board=*")
            self.assertEqual(len(body["tasks"]), 2)
            status, _, body = web.request("GET", "/api/board?board=boarda&include_closed=0")
            self.assertEqual(status, 200)

    def test_add_with_board(self):
        with WebServer() as web:
            status, _, body = web.request("POST", "/api/add", body={"title": "web task", "board": "webboard"})
            self.assertEqual(status, 200, body)
            self.assertEqual(body["board"], "webboard")
        self.assertEqual(k.get_task(body["id"])["board"], "webboard")

    def test_add_board_star_rejected(self):
        with WebServer() as web:
            status, _, body = web.request("POST", "/api/add", body={"title": "x", "board": "*"})
        self.assertEqual(status, 400)
        self.assertIn("board required", body["error"])


if __name__ == "__main__":
    unittest.main()
