"""the web UI's markdown renderer (static/md.js), run under node when it is installed."""

import shutil
import subprocess
import unittest
from pathlib import Path

JS_TEST = Path(__file__).parent / "js" / "md_test.js"


@unittest.skipUnless(shutil.which("node"), "node not installed")
class TestMarkdownJs(unittest.TestCase):
    def test_md_js(self):
        r = subprocess.run(["node", str(JS_TEST)], capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)


class TestMarkdownServed(unittest.TestCase):
    def test_index_loads_md_before_app(self):
        html = (Path(__file__).parents[1] / "src/agent_kanban/server/static/index.html").read_text()
        self.assertLess(html.index("/static/md.js"), html.index("/static/app.js"))
        self.assertNotIn("innerHTML", (JS_TEST.parents[2] / "src/agent_kanban/server/static/md.js").read_text())


if __name__ == "__main__":
    unittest.main()
