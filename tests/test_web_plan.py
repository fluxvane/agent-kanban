"""The Plan and Timeline views of the Roadmap tab: their arithmetic and grouping under node, and source-level pins of the
wiring in the style of tests/test_web_roadmap.py; the page itself is browser-smoked manually (also at 320 px)."""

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


class TestRoadmapPlan(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_plan_js(self):
        for tz in ("UTC", "Asia/Ho_Chi_Minh", "America/Los_Angeles", "Europe/Berlin"):
            with self.subTest(tz):
                r = subprocess.run(
                    ["node", str(ROOT / "tests/js/plan_test.js")],
                    capture_output=True,
                    text=True,
                    timeout=60,
                    env={**os.environ, "TZ": tz},
                )
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_every_health_and_reason_of_the_server_has_words(self):
        core = (ROOT / "src/agent_kanban/core/roadmap.py").read_text(encoding="utf-8")
        src = read("app-plan.js")
        states = {"released", "empty", "ready", "off_track", "at_risk", "on_track"}
        for state in states:
            self.assertIn(f'"{state}"', core)
        words = re.search(r"const HEALTH = \{(.*?)\n\};", src, re.S).group(1)
        self.assertEqual(set(re.findall(r"^  (\w+):", words, re.M)), states)
        reasons = set(re.findall(r'\("(\w+)", ', core[core.index("def _health") : core.index("def _release_window")]))
        texts = re.search(r"function reasonText.*?return \{(.*?)\n  \}", src, re.S).group(1)
        self.assertEqual(set(re.findall(r"^    (\w+):", texts, re.M)), reasons)

    def test_the_tab_has_three_views_and_the_list_of_releases_is_one_of_them(self):
        src = read("app-plan.js")
        views = re.search(r"const PLAN_VIEWS = \[(.*?)\n\];", src, re.S).group(1)
        self.assertEqual(re.findall(r'\["(\w+)"', views), ["plan", "timeline", "releases"])
        self.assertIn('if (state.plan.view !== "releases") return renderPlan();', read("app-roadmap.js"))

    def test_it_loads_with_the_tab_follows_every_refresh_and_forgets_another_board(self):
        state = read("app-state.js")
        self.assertIn('state.tab === "roadmap" ? loadPlan() : null', state)
        self.assertIn('if (tab === "roadmap") loadPlan().then(render).catch(fail);', state)
        self.assertIn("leavePlan();", read("app-board.js"))

    def test_view_span_and_period_survive_a_reload(self):
        state = read("app-state.js")
        for needle in ('p.set("plan", state.plan.view);', 'p.set("span", state.plan.span);', 'p.get("plan")'):
            self.assertIn(needle, state)

    def test_the_script_loads_after_the_day_helpers(self):
        names = re.findall(r'<script src="/static/([a-z0-9_-]+\.js)"></script>', read("index.html"))
        self.assertLess(names.index("app-calendar.js"), names.index("app-plan.js"))
        self.assertLess(names.index("app-plan.js"), names.index("app.js"))

    def test_a_release_has_a_start_date_in_the_dialog(self):
        self.assertIn("start_date: start.value, target_date: date.value,", read("app-roadmap.js"))


if __name__ == "__main__":
    unittest.main()
