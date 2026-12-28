"""Smart create in the New task dialog: its behaviour under node, and source-level pins of the wiring; the page itself is
browser-smoked manually against tests/fake_llm.py."""

import re
import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "src/agent_kanban/server/static"


def read(name):
    return (STATIC / name).read_text(encoding="utf-8")


class TestSmartCreate(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_assist_js(self):
        cmd = ["node", str(ROOT / "tests/js/assist_test.js")]
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_the_dialog_shows_it_and_cannot_be_sent_while_it_writes(self):
        src = read("app.js")
        self.assertIn("const assist = smartCreate({", src)
        self.assertIn("assist && assist.root,", src)
        self.assertIn("if (assist && assist.busy()) return;", src)

    def test_it_loads_after_the_editor_and_before_the_dialog(self):
        names = re.findall(r'<script src="/static/([a-z0-9_-]+\.js)"></script>', read("index.html"))
        self.assertLess(names.index("mdfield.js"), names.index("app-assist.js"))
        self.assertLess(names.index("app-assist.js"), names.index("app.js"))

    def test_the_privacy_page_says_that_text_and_images_leave_the_server(self):
        self.assertIn("AI writing help", read("privacy.html"))


if __name__ == "__main__":
    unittest.main()
