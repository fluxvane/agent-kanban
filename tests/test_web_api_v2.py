"""UI API — meta, board filters, task detail, note, OWNER-forced writes."""

import unittest

from agent_kanban import __version__
from agent_kanban import core as k
from tests.helpers import TempDBTestCase, WebServer


class TestMeta(TempDBTestCase):
    def test_meta_shape(self):
        with WebServer() as web:
            status, _, body = web.request("GET", "/api/meta")
        self.assertEqual(status, 200)
        self.assertEqual(body["statuses"], k.STATUSES)
        self.assertEqual(body["version"], __version__)
        self.assertEqual(body["transitions"]["privileged"], "any-except-paused")
        self.assertIn("in_progress", body["transitions"]["worker"]["claimed"])


class TestBoardFilters(TempDBTestCase):
    def setUp(self):
        super().setUp()
        k.add_task("fix worker bug", lane="worker", board="b1")
        k.add_task("decide pricing", lane="owner", board="b1")
        t = k.add_task("write docs", description="Update the README file", lane="worker", board="b1")
        k.update(t["id"], "OWNER", assignee="W1")

    def test_lane_filter(self):
        with WebServer() as web:
            status, _, body = web.request("GET", "/api/board?board=b1&lane=owner")
        self.assertEqual(status, 200)
        self.assertEqual([t["title"] for t in body["tasks"]], ["decide pricing"])

    def test_assignee_filter(self):
        with WebServer() as web:
            status, _, body = web.request("GET", "/api/board?board=b1&assignee=W1")
        self.assertEqual(status, 200)
        self.assertEqual([t["title"] for t in body["tasks"]], ["write docs"])

    def test_q_filter_title_and_description(self):
        with WebServer() as web:
            status, _, body = web.request("GET", "/api/board?board=b1&q=WORKER")
            self.assertEqual([t["title"] for t in body["tasks"]], ["fix worker bug"])
            status, _, body = web.request("GET", "/api/board?board=b1&q=readme")
            self.assertEqual([t["title"] for t in body["tasks"]], ["write docs"])
            status, _, body = web.request("GET", "/api/board?board=b1&q=nomatch")
            self.assertEqual(body["tasks"], [])


class TestTaskDetail(TempDBTestCase):
    def test_task_shape(self):
        t = k.add_task("detail me", description="d", board="b1")
        k.update(t["id"], "OWNER", note="first note", link="https://github.com/o/r/pull/7")
        with WebServer() as web:
            status, _, body = web.request("GET", f"/api/task/{t['id']}")
        self.assertEqual(status, 200)
        self.assertEqual(body["id"], t["id"])
        self.assertEqual(body["links"][0]["kind"], "pr")
        kinds = [e["kind"] for e in body["events"]]
        self.assertEqual(kinds[0], "link")  # newest first
        self.assertIn("created", kinds)

    def test_task_events_limit(self):
        t = k.add_task("many events", board="b1")
        for i in range(5):
            k.update(t["id"], "OWNER", note=f"n{i}")
        with WebServer() as web:
            status, _, body = web.request("GET", f"/api/task/{t['id']}?events_limit=2")
        self.assertEqual(status, 200)
        self.assertEqual(len(body["events"]), 2)

    def test_task_404(self):
        with WebServer() as web:
            status, _, _ = web.request("GET", "/api/task/9999")
        self.assertEqual(status, 404)


class TestOwnerWrites(TempDBTestCase):
    def test_note_endpoint(self):
        t = k.add_task("noted", board="b1")
        with WebServer() as web:
            status, _, body = web.request("POST", "/api/note", body={"id": t["id"], "note": "hello"})
        self.assertEqual(status, 200)
        ev = k.get_task(t["id"])["events"][0]
        self.assertEqual(ev["kind"], "note")
        self.assertEqual(ev["agent"], "OWNER")
        self.assertEqual(ev["message"], "hello")

    def test_update_ignores_agent_field(self):
        t = k.add_task("spoof", board="b1")
        with WebServer() as web:
            status, _, _ = web.request("POST", "/api/update", body={"id": t["id"], "agent": "W1", "note": "x"})
        self.assertEqual(status, 200)
        self.assertEqual(k.get_task(t["id"])["events"][0]["agent"], "OWNER")

    def test_update_extended_fields(self):
        t = k.add_task("extend", board="b1")
        with WebServer() as web:
            status, _, body = web.request(
                "POST",
                "/api/update",
                body={
                    "id": t["id"],
                    "title": "new title",
                    "description": "new desc",
                    "priority": 1,
                    "assignee": "W9",
                    "link": "https://gitlab.com/g/r/-/merge_requests/3",
                },
            )
        self.assertEqual(status, 200, body)
        t2 = k.get_task(t["id"])
        self.assertEqual(t2["title"], "new title")
        self.assertEqual(t2["description"], "new desc")
        self.assertEqual(t2["priority"], 1)
        self.assertEqual(t2["assignee"], "W9")
        self.assertEqual(t2["links"][0]["kind"], "mr")

    def test_add_ignores_created_by_field(self):
        with WebServer() as web:
            status, _, body = web.request("POST", "/api/add", body={"title": "x", "board": "b1", "created_by": "W1"})
        self.assertEqual(status, 200)
        self.assertEqual(k.get_task(body["id"])["created_by"], "OWNER")

    def test_update_priority_coerced_to_int(self):
        t = k.add_task("prio", board="b1")
        with WebServer() as web:
            status, _, body = web.request("POST", "/api/update", body={"id": t["id"], "priority": "99"})
        self.assertEqual(status, 200, body)
        self.assertEqual(k.get_task(t["id"])["priority"], 99)

    def test_update_priority_non_numeric_400(self):
        t = k.add_task("prio", board="b1")
        with WebServer() as web:
            status, _, body = web.request("POST", "/api/update", body={"id": t["id"], "priority": "abc"})
        self.assertEqual(status, 400)
        self.assertIn("error", body)
        self.assertEqual(k.get_task(t["id"])["priority"], 2)


class TestNeedsMeShape(TempDBTestCase):
    def test_needs_me_keys(self):
        with WebServer() as web:
            status, _, body = web.request("GET", "/api/needs-me?board=*")
        self.assertEqual(status, 200)
        for key in ("owner_todo", "blocked", "reaped", "stale_holders", "jira_pending", "total"):
            self.assertIn(key, body)


if __name__ == "__main__":
    unittest.main()
