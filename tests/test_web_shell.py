"""the app shell (sidebar on desktop, drawer + bottom bar on phones). Source-level pins in the style of
tests/test_web_loading.py; the layout itself is browser-smoked manually."""

import re
import unittest
from pathlib import Path

STATIC = Path(__file__).parents[1] / "src/agent_kanban/server/static"


class TestShell(unittest.TestCase):
    def test_index_has_both_navs_and_the_phone_controls(self):
        page = (STATIC / "index.html").read_text()
        for needle in ('id="side"', 'id="tabs"', 'id="tabs-m"', 'id="menu-btn"', 'id="search-btn"', 'id="side-scrim"'):
            self.assertIn(needle, page)
        # every view button is rendered by JS into both tab lists; neither is hard-coded
        self.assertEqual(len(re.findall(r'<nav class="tabs[^"]*"', page)), 2)

    def test_tabs_render_into_every_nav_and_close_the_phone_drawer(self):
        src = (STATIC / "app-state.js").read_text()
        self.assertIn('for (const nav of $$("nav.tabs"))', src)
        self.assertIn("closeSide();\n  render();", src)

    def test_sidebar_state_is_remembered_and_escape_closes_the_drawer(self):
        self.assertIn('store.set("ak-side"', (STATIC / "app-state.js").read_text())
        self.assertIn('classList.contains("side-open")) return closeSide();', (STATIC / "app.js").read_text())

    def test_phone_drawer_is_modal(self):
        """While the drawer is open the page behind it is inert, and closing hands focus back to the menu button."""
        src = (STATIC / "app-state.js").read_text()
        self.assertIn('$(".main").inert = true;', src)
        self.assertIn('$(".main").inert = false;', src)
        self.assertIn('if (wasOpen) $("#menu-btn").focus();', src)

    def test_css_switches_layout_at_the_phone_breakpoint(self):
        css = (STATIC / "app.css").read_text()
        self.assertIn(".bottom-nav, #menu-btn, #search-btn { display: none; }", css)
        self.assertIn("@media (max-width: 860px)", css)
        # the phone width in JS and CSS must agree, or the close button and the drawer disagree
        self.assertIn('matchMedia("(max-width: 860px)")', (STATIC / "app-state.js").read_text())

    def test_a_reload_on_the_history_tab_loads_history(self):
        """The tab is pinned in the URL, so a reload boots straight into History: it must fetch its payload."""
        src = (STATIC / "app.js").read_text()
        self.assertIn('if (state.tab === "history" && !historyData) loadHistory().then(render).catch(fail);', src)

    def test_no_two_scripts_declare_the_same_global_name(self):
        """The scripts share one global scope: a second `const x` stops its whole file from loading."""
        page = (STATIC / "index.html").read_text()
        owner = {}
        for name in re.findall(r'<script src="/static/([a-z0-9_-]+\.js)"></script>', page):
            src = (STATIC / name).read_text(encoding="utf-8")
            names = re.findall(r"^(?:const|let|var|class|(?:async )?function\*?) (\w+)", src, re.M)
            for group in re.findall(r"^(?:const|let|var) \{([^}]*)\} =", src, re.M):
                names += [part.split(":")[-1].strip() for part in group.split(",") if part.strip()]
            for declared in names:
                self.assertIsNone(owner.get(declared), f"{declared} is declared in {owner.get(declared)} and {name}")
                owner[declared] = name
        self.assertGreater(len(owner), 200)

    def test_number_keys_follow_the_tab_order(self):
        """The first nine tabs open with the number of their place, and the help dialog lists them from the same table."""
        tabs = re.search(r"const TABS = \[\n(.*?)\n\];", (STATIC / "app-state.js").read_text(), re.S)[1]
        names = re.findall(r'^  \["([a-z]+)"', tabs, re.M)
        self.assertEqual(names[9:], ["calendar"], "a tab after the ninth needs a key of its own: calendar has c")
        self.assertEqual([names.index(t) + 1 for t in ("backlog", "agents", "docs")], [3, 4, 8], "documented keys")
        src = (STATIC / "app.js").read_text()
        self.assertIn("/^[1-9]$/.test(e.key) && TABS[e.key - 1]", src)
        self.assertIn("switchTab(TABS[e.key - 1][0]);", src)
        self.assertIn("TABS.slice(0, 9).map((_, i) => i + 1)", src)

    def test_hidden_checkbox_stays_inside_its_toggle(self):
        """An absolutely positioned input with no positioned ancestor escapes the scrolling filter bar and
        widens the page on phones."""
        css = (STATIC / "app.css").read_text()
        self.assertRegex(css, r"\.toggle \{ position: relative;")


if __name__ == "__main__":
    unittest.main()
