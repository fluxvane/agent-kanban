"""what /api/board sends — description previews, bounded closed tasks."""

import os
import time
import unittest

from agent_kanban import core as k
from tests.helpers import TempDBTestCase, WebServer


class TestDescriptionPreview(TempDBTestCase):
    def test_board_sends_preview_and_task_endpoint_the_full_text(self):
        long_text = "intro " * 60 + "NEEDLE-DEEP-IN-THE-TEXT " + "tail " * 40
        t = k.add_task("has a long brief", description=long_text, board="b1")
        k.add_task("no brief", board="b1")
        with WebServer() as web:
            _, _, board = web.request("GET", "/api/board?board=b1")
            _, _, full = web.request("GET", f"/api/task/{t['id']}")
        by_title = {x["title"]: x for x in board["tasks"]}
        card = by_title["has a long brief"]
        self.assertNotIn("description", card)
        self.assertEqual(card["description_preview"], long_text[:200])
        self.assertNotIn("NEEDLE-DEEP-IN-THE-TEXT", card["description_preview"])
        self.assertEqual(by_title["no brief"]["description_preview"], "")
        self.assertEqual(full["description"], long_text)

    def test_server_search_still_finds_text_past_the_preview(self):
        k.add_task("plain title", description="x" * 300 + " zebra-crossing", board="b1")
        k.add_task("another", description="nothing here", board="b1")
        with WebServer() as web:
            _, _, hit = web.request("GET", "/api/board?board=b1&q=zebra-crossing")
            _, _, miss = web.request("GET", "/api/board?board=b1&q=nope")
        self.assertEqual([t["title"] for t in hit["tasks"]], ["plain title"])
        self.assertEqual(miss["tasks"], [])


class TestClosedWindow(TempDBTestCase):
    """/api/board?include_closed=1 is bounded: closed_days (7) and closed_limit (200)."""

    def setUp(self):
        super().setUp()
        self.open = k.add_task("still open", board="b1")
        self.closed = {}
        for days in (1, 3, 10, 30):
            t = k.add_task(f"closed {days}d ago", board="b1")
            k.update(t["id"], "OWNER", "done")
            self.set_updated(t["id"], days * 86400)
            self.closed[days] = t["id"]

    def set_updated(self, task_id, age_secs):
        with k._session(write=True) as c:
            c.execute("UPDATE tasks SET updated_at=%s WHERE id=%s", (time.time() - age_secs, task_id))

    def board(self, query=""):
        with WebServer() as web:
            status, _, body = web.request("GET", "/api/board?board=b1" + query)
        return status, body

    def closed_titles(self, body):
        return [t["title"] for t in body["tasks"] if t["status"] == "done"]

    def test_default_window_is_7_days_newest_first_and_flags_truncation(self):
        _, body = self.board()
        self.assertEqual(self.closed_titles(body), ["closed 1d ago", "closed 3d ago"])
        self.assertIn("still open", [t["title"] for t in body["tasks"]])
        self.assertIs(body["closed_truncated"], True)

    def test_limit_keeps_the_newest(self):
        _, body = self.board("&closed_days=0&closed_limit=3")
        self.assertEqual(self.closed_titles(body), ["closed 1d ago", "closed 3d ago", "closed 10d ago"])
        self.assertIs(body["closed_truncated"], True)

    def test_not_truncated_when_everything_closed_is_shown(self):
        _, body = self.board("&closed_days=0&closed_limit=10")
        self.assertEqual(len(self.closed_titles(body)), 4)
        self.assertIs(body["closed_truncated"], False)
        _, body = self.board("&closed_days=60")
        self.assertEqual(len(self.closed_titles(body)), 4)
        self.assertIs(body["closed_truncated"], False)

    def test_open_tasks_are_never_cut(self):
        for i in range(5):
            k.add_task(f"open {i}", board="b1")
        _, body = self.board("&closed_limit=1")
        self.assertEqual(len([t for t in body["tasks"] if t["status"] == "todo"]), 6)
        self.assertEqual(len(self.closed_titles(body)), 1)

    def test_include_closed_off_has_no_closed_and_no_flag(self):
        _, body = self.board("&include_closed=0")
        self.assertEqual(self.closed_titles(body), [])
        self.assertIs(body["closed_truncated"], False)

    def test_filters_apply_to_the_truncation_decision(self):
        _, body = self.board("&q=closed%201d")
        self.assertEqual(self.closed_titles(body), ["closed 1d ago"])
        self.assertIs(body["closed_truncated"], False)  # the 30d-old one doesn't match q

    def test_env_default_and_query_override(self):
        old = os.environ.get("KANBAN_CLOSED_LIMIT")
        os.environ["KANBAN_CLOSED_LIMIT"] = "1"
        try:
            _, body = self.board()
            self.assertEqual(self.closed_titles(body), ["closed 1d ago"])
            _, body = self.board("&closed_limit=2")
            self.assertEqual(len(self.closed_titles(body)), 2)
        finally:
            if old is None:
                del os.environ["KANBAN_CLOSED_LIMIT"]
            else:
                os.environ["KANBAN_CLOSED_LIMIT"] = old

    def test_changed_default_is_not_served_as_304(self):
        old = os.environ.get("KANBAN_CLOSED_LIMIT")
        try:
            with WebServer() as web:
                _, headers, _ = web.request("GET", "/api/board?board=b1")
                os.environ["KANBAN_CLOSED_LIMIT"] = "1"
                status, _, body = web.request("GET", "/api/board?board=b1", headers={"If-None-Match": headers["ETag"]})
            self.assertEqual(status, 200)
            self.assertEqual(len(self.closed_titles(body)), 1)
        finally:
            if old is None:
                os.environ.pop("KANBAN_CLOSED_LIMIT", None)
            else:
                os.environ["KANBAN_CLOSED_LIMIT"] = old

    def test_bad_number_is_400(self):
        status, _ = self.board("&closed_limit=lots")
        self.assertEqual(status, 400)

    def test_core_board_view_without_a_cap_returns_every_closed_task(self):
        view = k.board_view(board="b1", include_closed=True)
        self.assertEqual(len([t for t in view["tasks"] if t["status"] == "done"]), 4)
        self.assertIs(view["closed_truncated"], False)


if __name__ == "__main__":
    unittest.main()
