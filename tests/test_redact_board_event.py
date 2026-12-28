"""Text that used to reach the database unscrubbed: board descriptions and the `kind` of add_event."""

import unittest

from agent_kanban import core as k
from agent_kanban.core import boards
from tests.helpers import TempDBTestCase, WebServer

TOKEN = "gh" + "p_" + "a" * 36


class TestBoardDescription(TempDBTestCase):
    def stored(self, name):
        with k._session(write=False) as c:
            return c.execute("SELECT description FROM boards WHERE name=%s", (name,), last=True).fetchone()[
                "description"
            ]

    def test_create_and_update_scrub_secrets(self):
        out = boards.create_board("p", f"deploy with {TOKEN} please")
        self.assertEqual(out["description"], "deploy with [REDACTED:github_token] please")
        self.assertEqual(self.stored("p"), out["description"])
        boards.update_board("p", description=f"now {TOKEN}")
        self.assertEqual(self.stored("p"), "now [REDACTED:github_token]")

    def test_the_web_and_rpc_paths_scrub_too(self):
        with WebServer() as web:
            status, _, _ = web.request("POST", "/api/boards", body={"name": "w", "description": TOKEN})
            self.assertEqual(status, 200)
            self.assertEqual(self.stored("w"), "[REDACTED:github_token]")
            body = {"fn": "boards.update_board", "args": ["w"], "kwargs": {"description": f"x {TOKEN}"}}
            status, _, out = web.request("POST", "/api/rpc", body=body)
        self.assertEqual((status, out["description"]), (200, "x [REDACTED:github_token]"))

    def test_plain_text_and_the_length_limit_are_unchanged(self):
        self.assertEqual(boards.create_board("p", "  plain  ")["description"], "plain")
        self.assertEqual(boards.update_board("p", description="x" * 2000)["description"], "x" * 2000)
        with self.assertRaisesRegex(ValueError, "too long"):
            boards.update_board("p", description="x" * 2001)


class TestEventKind(TempDBTestCase):
    def setUp(self):
        super().setUp()
        self.tid = k.add_task("t")["id"]

    def kinds(self):
        return [e["kind"] for e in k.get_task(self.tid)["events"]]

    def test_a_kind_that_is_not_a_name_is_refused_and_not_repeated(self):
        for bad in (TOKEN, "a b", "Note", "", None, 5, ["x"], "x" * 41, "note\n", "sk-" + "a" * 24):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "event kind") as e:
                k.add_event(self.tid, "W1", bad, "m")
            if bad == TOKEN:
                self.assertNotIn(TOKEN, str(e.exception))
        self.assertEqual(self.kinds(), ["created"])

    def test_a_secret_kind_is_refused_over_rpc(self):
        with WebServer() as web:
            status, _, out = web.request(
                "POST", "/api/rpc", body={"fn": "add_event", "args": [self.tid, "W1", TOKEN, "m"]}
            )
        self.assertEqual(status, 400)
        self.assertNotIn(TOKEN, str(out))
        self.assertEqual(self.kinds(), ["created"])

    def test_the_kinds_in_use_still_work(self):
        used = ["session_end", "lease_expired", "note", "mr_state", "resumed_from_pause", "overlap_warning"]
        for kind in used:
            k.add_event(self.tid, "W1", kind, "m")
        self.assertEqual(self.kinds(), [*reversed(used), "created"])


if __name__ == "__main__":
    unittest.main()
