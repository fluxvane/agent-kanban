"""The Calendar tab: its day arithmetic and deadline field under node, and source-level pins of the wiring in the style of
tests/test_web_backlog.py; the page itself is browser-smoked manually (also at 320 px)."""

import os
import re
import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "src/agent_kanban/server/static"


def read(name):
    return (STATIC / name).read_text(encoding="utf-8")


class TestCalendarTab(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_calendar_js(self):
        # zones on both sides of UTC, and one that skips midnight when summer time starts
        for tz in ("UTC", "Asia/Ho_Chi_Minh", "America/Los_Angeles", "America/Santiago"):
            with self.subTest(tz):
                r = subprocess.run(
                    ["node", str(ROOT / "tests/js/calendar_test.js")],
                    capture_output=True,
                    text=True,
                    timeout=60,
                    env={**os.environ, "TZ": tz},
                )
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_the_tab_comes_last_so_the_number_keys_stay(self):
        tabs = re.findall(r'^  \["([a-z]+)", "[A-Za-z]+", "[a-z-]+"\],$', read("app-state.js"), re.M)
        self.assertEqual(tabs[-1], "calendar")
        self.assertRegex(
            read("app.js"), r'e\.key === "c"\) \{\n    e\.preventDefault\(\);\n    switchTab\("calendar"\);'
        )

    def test_its_script_loads_after_what_it_uses_and_before_the_app_starts(self):
        names = re.findall(r'<script src="/static/([a-z0-9_-]+\.js)"></script>', read("index.html"))
        self.assertLess(names.index("app-roadmap.js"), names.index("app-calendar.js"))
        self.assertLess(names.index("app-calendar.js"), names.index("app.js"))

    def test_today_week_and_month(self):
        self.assertEqual(
            re.findall(r'^  \["([a-z]+)", "([A-Za-z]+)"\],$', read("app-calendar.js"), re.M),
            [("today", "Today"), ("week", "Week"), ("month", "Month")],
        )

    def test_it_draws_the_filtered_board_payload(self):
        self.assertIn("const tasks = filteredTasks();", read("app-calendar.js"))
        self.assertIn('else if (state.tab === "calendar") renderCalendar();', read("app-board.js"))
        self.assertIn('.subbar[data-view="calendar"] .chip-select.board-only { display: none; }', read("app.css"))

    def test_the_view_and_the_day_survive_a_reload(self):
        src = read("app-state.js")
        self.assertIn('p.set("cal", state.cal.view);', src)
        self.assertIn('if (state.cal.day) p.set("day", state.cal.day);', src)
        self.assertIn('day: state.tab === "calendar" ? day : "",', src)

    def test_a_deadline_is_set_in_the_drawer_and_the_new_task_dialog_and_shown_on_cards(self):
        self.assertIn("dueField(t)", read("app-drawer.js"))
        self.assertIn("if (due.value) body.due_date = due.value;", read("app.js"))
        for name in ("app-board.js", "app-backlog.js"):
            self.assertIn("if (t.due_date)", read(name))


if __name__ == "__main__":
    unittest.main()
