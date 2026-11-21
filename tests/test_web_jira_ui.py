"""Jira web UI wiring. File-level checks (no server, no DB): script order, hooks in index.html, the
routes the UI calls, and the DOM rules every static script follows."""

import re
import unittest
from pathlib import Path

STATIC = Path(__file__).resolve().parent.parent / "src" / "agent_kanban" / "server" / "static"


def _read(name):
    return (STATIC / name).read_text(encoding="utf-8")


class TestJiraUiWiring(unittest.TestCase):
    def test_index_loads_jira_js_right_after_tokens_js(self):
        scripts = re.findall(r'<script src="/static/([a-z0-9_-]+\.js)"></script>', _read("index.html"))
        self.assertIn("jira.js", scripts)
        self.assertEqual(scripts.index("jira.js"), scripts.index("tokens.js") + 1)
        self.assertEqual(scripts[-1], "jira.js")

    def test_index_has_hidden_board_button_and_menu_hook(self):
        page = _read("index.html")
        self.assertRegex(page, r'<button[^>]*id="jira-btn"[^>]*hidden')
        self.assertIn('id="menu-jira-hook"', page)

    def test_jira_js_calls_the_spec_routes(self):
        src = _read("jira.js")
        for route in (
            "/api/jira/account",
            "/api/jira/connect",
            "/api/jira/projects",
            "/api/boards/",
            "/statuses?",
            "/import",
        ):
            with self.subTest(route=route):
                self.assertIn(route, src)
        for status in ('"done"', '"cancelled"', '"review"'):
            self.assertIn(status, src)

    def test_connect_is_top_level_navigation(self):
        src = _read("jira.js")
        self.assertIn("location.assign(redirect)", src)
        self.assertNotIn("window.open", src)

    def test_board_modal_is_admin_gated(self):
        src = _read("jira.js")
        self.assertIn('=== "admin"', src)
        self.assertIn('jira.me.kind === "user"', src)

    def test_jira_js_never_uses_inner_html(self):
        src = _read("jira.js")
        for bad in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write"):
            self.assertNotIn(bad, src)

    def test_needs_me_renders_jira_group_with_retry(self):
        src = _read("app-needs.js")
        self.assertIn("needs.jira_pending", src)
        self.assertIn("/jira/push", src)

    def test_drawer_has_jira_link_icon(self):
        src = _read("app-drawer.js")
        self.assertIn("ICONS.jira", src)
        self.assertIn('kind === "jira"', src)


if __name__ == "__main__":
    unittest.main()
