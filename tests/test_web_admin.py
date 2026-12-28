"""The Admin page: its behaviour under node, and source-level pins of the wiring (access is tested in
tests/test_super_admin.py)."""

import re
import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "src/agent_kanban/server/static"


def read(name):
    return (STATIC / name).read_text(encoding="utf-8")


class TestAdminPage(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_admin_js(self):
        cmd = ["node", str(ROOT / "tests/js/admin_test.js")]
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_the_tab_is_for_the_super_admin_and_stays_out_of_the_phone_bar(self):
        src = read("app-state.js")
        self.assertIn('const ADMIN_TAB = ["admin", "Admin", "shield"];', src)
        self.assertIn('isSuperAdmin() && !nav.classList.contains("bottom-nav") ? [...TABS, ADMIN_TAB] : TABS', src)
        self.assertIn('else if (state.tab === "admin") renderAdmin();', src)
        self.assertIn('$("#admin-btn").hidden = !auth.me.super_admin;', read("auth.js"))

    def test_the_page_has_its_section_and_script(self):
        page = read("index.html")
        self.assertIn('<section id="view-admin"', page)
        names = re.findall(r'<script src="/static/([a-z0-9_-]+\.js)"></script>', page)
        self.assertLess(names.index("app-admin.js"), names.index("app.js"))


if __name__ == "__main__":
    unittest.main()
