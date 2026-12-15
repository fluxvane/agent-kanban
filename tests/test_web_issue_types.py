"""Issue types in the web UI: hierarchy.js mirrors core/hierarchy.py, and the board, filters, new-task dialog and
drawer use it."""

import itertools
import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from agent_kanban.core import hierarchy

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "src/agent_kanban/server/static"
JS_TEST = ROOT / "tests/js/hierarchy_test.js"


def _valid(t, parent, children):
    try:
        hierarchy.check_parent(t, parent)
        hierarchy.check_children(t, children)
    except ValueError:
        return False
    return True


def server_cases():
    """Every parent type x children mix x current type, with the types the server would accept."""
    mixes = [[]] + [[k] for k in hierarchy.TYPES] + [list(p) for p in itertools.combinations(hierarchy.TYPES, 2)]
    return [
        {
            "type": cur,
            "parent": parent,
            "children": kids,
            "allowed": [x for x in hierarchy.TYPES if _valid(x, parent, kids)],
        }
        for parent in (None, *hierarchy.TYPES)
        for kids in mixes
        for cur in hierarchy.TYPES
    ]


@unittest.skipUnless(shutil.which("node"), "node not installed")
class TestHierarchyJs(unittest.TestCase):
    def test_js_matches_server_rules(self):
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            json.dump(server_cases(), f)
        try:
            r = subprocess.run(["node", str(JS_TEST), f.name], capture_output=True, text=True, timeout=60)
        finally:
            Path(f.name).unlink()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)


class TestIssueTypesUiSource(unittest.TestCase):
    def read(self, name):
        return (STATIC / name).read_text(encoding="utf-8")

    def test_hierarchy_loads_before_the_app(self):
        html = self.read("index.html")
        self.assertLess(html.index("/static/hierarchy.js"), html.index("/static/app-base.js"))

    def test_types_match_server(self):
        self.assertIn('const TYPES = ["epic", "story", "task", "bug", "subtask"];', self.read("hierarchy.js"))
        self.assertEqual(hierarchy.TYPES, ("epic", "story", "task", "bug", "subtask"))

    def test_filters_and_grouping_exist(self):
        html = self.read("index.html")
        for fid in ("f-type", "f-epic", "f-group"):
            self.assertIn(f'id="{fid}"', html)
        state = self.read("app-state.js")
        for key in ('p.set("type"', 'p.set("epic"', 'p.set("group"'):
            self.assertIn(key, state)

    def test_card_shows_type_and_hierarchy(self):
        board = self.read("app-board.js")
        self.assertIn("typeIcon(type)", board)
        self.assertIn("hierarchyChips(t, inLane)", board)
        self.assertIn("progressBar(t.progress)", board)
        self.assertIn("epicLanes(tasks, data.tasks)", board)

    def test_long_chips_do_not_widen_the_column(self):
        # A flex item does not shrink below its min-content width unless min-width is 0: a long, nowrap epic chip
        # used to stretch its card and the whole column sideways.
        css = self.read("app.css")
        self.assertIn(".col, .card, .card-tags { min-width: 0; }", css)
        self.assertIn(".card-tags > .tag { max-width: 100%; min-width: 0; overflow: hidden; }", css)
        self.assertIn(".tag.epic-chip span, .tag.parent-chip span { min-width: 0; overflow: hidden;", css)
        self.assertIn(".card-tags > .tag.repo { display: block; line-height: 18px; text-overflow: ellipsis; }", css)
        # the Epic and Repo filters list full titles; a select grows to its longest option
        self.assertIn("max-width: 220px; text-overflow: ellipsis;", css)

    def test_new_task_sends_type_and_parent(self):
        app = self.read("app.js")
        self.assertIn("type: typeSel.value", app)
        self.assertIn("body.parent_id = +parentSel.value", app)

    def test_drawer_edits_type_and_lists_children(self):
        drawer = self.read("app-drawer.js")
        self.assertIn("save(id, { type: typeSel.value }", drawer)
        self.assertIn("childrenSection(t)", drawer)
        self.assertIn("breadcrumb(t)", drawer)

    def test_no_inner_html_or_style_attribute(self):
        for name in (
            "hierarchy.js",
            "app-base.js",
            "mdfield.js",
            "app-board.js",
            "app-state.js",
            "app-drawer.js",
            "app.js",
        ):
            src = self.read(name)
            self.assertNotIn(".innerHTML", src, name)
            self.assertNotIn('setAttribute("style"', src, name)
            self.assertNotIn('style: "', src, name)


if __name__ == "__main__":
    unittest.main()
