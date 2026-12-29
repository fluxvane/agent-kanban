"""The Dashboard tab: its behaviour under node, and source-level pins of the wiring."""

import re
import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "src/agent_kanban/server/static"


def read(name):
    return (STATIC / name).read_text(encoding="utf-8")


class TestDashboard(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_dashboard_js(self):
        cmd = ["node", str(ROOT / "tests/js/dashboard_test.js")]
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_it_took_the_place_of_metrics_and_old_links_still_open(self):
        src = read("app-state.js")
        tabs = re.findall(r'^  \["([a-z]+)", "', re.search(r"const TABS = \[\n(.*?)\n\];", src, re.S)[1], re.M)
        self.assertEqual(tabs.index("dashboard"), 4, "key 5, as Metrics had")
        self.assertNotIn("metrics", tabs)
        self.assertIn('if (p.get("tab") === "metrics") state.tab = "dashboard";', src)
        self.assertIn('else if (state.tab === "dashboard") renderDashboard();', src)

    def test_the_page_has_its_section_and_script(self):
        page = read("index.html")
        self.assertIn('<section id="view-dashboard"', page)
        self.assertIn('<script src="/static/app-dashboard.js"></script>', page)

    def test_another_board_starts_afresh(self):
        self.assertIn("leaveDashboard();", read("app-board.js"))


if __name__ == "__main__":
    unittest.main()
