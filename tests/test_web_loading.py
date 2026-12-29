"""#4060/classic UI loading skeletons + tab persistence (source-level pins,
source-level pins; DOM behaviour is browser-smoked manually)."""

import unittest
from pathlib import Path

STATIC = Path(__file__).parents[1] / "src/agent_kanban/server/static"


class TestTabPersistence(unittest.TestCase):
    def test_write_url_always_pins_the_tab(self):
        src = (STATIC / "app-state.js").read_text()
        self.assertIn('p.set("tab", state.tab);', src)
        self.assertNotIn('if (state.tab !== "board")', src)

    def test_read_url_reports_whether_tab_was_pinned(self):
        src = (STATIC / "app-state.js").read_text()
        self.assertIn('return p.has("tab")', src)


class TestLoadingSkeletons(unittest.TestCase):
    def test_board_renders_skeleton_before_first_payload(self):
        src = (STATIC / "app-board.js").read_text()
        self.assertIn("if (!data) {", src)
        self.assertIn("sk-card", src)
        self.assertIn('setBusy($("#board"), true)', src)
        self.assertIn('setBusy($("#board"), false)', src)

    def test_skeleton_helpers_live_in_app_base(self):
        src = (STATIC / "app-base.js").read_text()
        self.assertIn("function skEl(", src)
        self.assertIn("function setBusy(", src)

    def test_views_mark_themselves_busy_while_loading(self):
        for f in ("app-agents.js", "app-dashboard.js", "app-history.js", "app-needs.js"):
            with self.subTest(f):
                self.assertIn("setBusy(", (STATIC / f).read_text())

    def test_css_has_skeleton_shimmer(self):
        css = (STATIC / "app.css").read_text()
        self.assertIn(".sk-card", css)
        self.assertIn(".sk-line", css)
        self.assertIn(".skeleton", css)


class TestLoadingFeedback(unittest.TestCase):
    """Source-level pins for loading.js (progress bar, busy buttons)."""

    def test_api_routes_through_the_tracker_and_loading_js_loads_first(self):
        self.assertIn("trackRequest(", (STATIC / "app-base.js").read_text())
        page = (STATIC / "index.html").read_text()
        self.assertLess(page.index("/static/loading.js"), page.index("/static/app-base.js"))
        self.assertIn('id="progress"', page)

    def test_bar_is_delayed_and_buttons_are_marked_busy(self):
        src = (STATIC / "loading.js").read_text()
        self.assertIn("SHOW_AFTER_MS = 200", src)
        self.assertIn('setAttribute("aria-busy", "true")', src)
        self.assertIn('removeAttribute("aria-busy")', src)
        self.assertIn(".progress.on", (STATIC / "app.css").read_text())


if __name__ == "__main__":
    unittest.main()
