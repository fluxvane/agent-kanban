"""The inbox's blocked section: grouped by blocker reason, with a bulk "set reason" bar (node-tested)."""

import json
import shutil
import subprocess
import unittest
from pathlib import Path

from agent_kanban import core as k

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "src/agent_kanban/server/static"
JS_TEST = ROOT / "tests/js/needs_test.js"


class TestInboxBlockedSection(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_needs_js(self):
        r = subprocess.run(
            ["node", str(JS_TEST), json.dumps(k.BLOCKER_KINDS)], capture_output=True, text=True, timeout=60
        )
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_the_blocked_section_renders_through_the_grouped_body(self):
        src = (STATIC / "app-needs.js").read_text(encoding="utf-8")
        self.assertIn('key === "blocked" ? blockedBody(rows, render.blocked)', src)


if __name__ == "__main__":
    unittest.main()
