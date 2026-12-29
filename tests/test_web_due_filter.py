"""The deadline filter of the board: its behaviour under node, and source-level pins of the wiring."""

import os
import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "src/agent_kanban/server/static"


def read(name):
    return (STATIC / name).read_text(encoding="utf-8")


class TestDueFilter(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_due_filter_js(self):
        for tz in ("UTC", "Asia/Ho_Chi_Minh", "America/Los_Angeles"):
            with self.subTest(tz):
                r = subprocess.run(
                    ["node", str(ROOT / "tests/js/due_filter_test.js")],
                    capture_output=True,
                    text=True,
                    timeout=60,
                    env={**os.environ, "TZ": tz},
                )
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_it_sits_next_to_the_release_filter_and_is_wired(self):
        page = read("index.html")
        self.assertLess(page.index('id="f-release"'), page.index('id="f-due"'))
        self.assertLess(page.index('id="f-due"'), page.index('id="f-group"'))
        self.assertIn('["f-due", "due"],', read("app-board.js"))

    def test_a_board_without_deadlines_hides_it_but_never_while_it_filters(self):
        self.assertIn("!data.tasks.some((t) => t.due_date) && !state.due;", read("app-state.js"))

    def test_clear_filters_resets_it_and_repaints(self):
        self.assertIn('release: "", due: "" });', read("app-board.js"))
        self.assertIn("state.release || state.due);", read("app-state.js"))
        for view in ("app-board.js", "app-backlog.js"):  # part of the scope key: a change repaints the list
            self.assertIn("state.release, state.due", read(view))


if __name__ == "__main__":
    unittest.main()
