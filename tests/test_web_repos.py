"""The Repositories section of the board page (static/app-repos.js): its behaviour under node, and where it is used."""

import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "src/agent_kanban/server/static"


class TestRepositoriesSection(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_repos_js(self):
        r = subprocess.run(
            ["node", str(ROOT / "tests/js/repos_test.js")], capture_output=True, text=True, timeout=60, encoding="utf-8"
        )
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_the_board_page_shows_and_loads_it(self):
        boards = (STATIC / "app-boards.js").read_text(encoding="utf-8")
        self.assertIn("bdRepos(d, admin)", boards)
        self.assertIn("loadRepos(", boards)

    def test_the_picker_opens_after_the_provider_sent_the_browser_back(self):
        from agent_kanban.server.routes import repos

        self.assertIn("&connect=", Path(repos.__file__).read_text(encoding="utf-8"))
        self.assertIn(
            'let connectReturn = new URLSearchParams(location.search).get("connect");',
            (STATIC / "app-repos.js").read_text(encoding="utf-8"),
        )


if __name__ == "__main__":
    unittest.main()
