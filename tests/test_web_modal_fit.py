"""Dialogs fit the viewport: the body scrolls, the footer stays on screen, wide tables scroll sideways.

The wrapper pads the top by 10vh, so a dialog allowed `100vh - 40px` ran off the bottom of the screen: the API
tokens dialog (right after creating a token) pushed its Close button out of view and the whole dialog scrolled
instead of its body. The connected-apps table squeezed its columns to a few characters on a phone.
"""

import re
import unittest
from pathlib import Path

STATIC = Path(__file__).resolve().parents[1] / "src/agent_kanban/server/static"


def rule(css, selector):
    m = re.search(r"(?m)^\s*" + re.escape(selector) + r"\s*\{([^}]*)\}", css)
    return m.group(1) if m else ""


class TestModalFitsViewport(unittest.TestCase):
    def test_max_height_leaves_room_for_the_wrapper_padding(self):
        css = (STATIC / "app.css").read_text(encoding="utf-8")
        self.assertIn("padding: 10vh 16px 16px", rule(css, ".modal-wrap"))
        modal = rule(css, ".modal")
        self.assertIn("max-height: calc(90vh - 16px)", modal)
        self.assertNotIn("100vh - 40px", modal)

    def test_a_long_option_does_not_push_the_dialog_off_a_phone(self):
        """The New task dialog's Parent select is as wide as its longest task title."""
        css = (STATIC / "app.css").read_text(encoding="utf-8")
        self.assertIn(".modal-wrap { grid-template-columns: minmax(0, 1fr); }", css)
        self.assertIn(".opt { min-width: 0; max-width: 100%; }", css)
        self.assertIn(".opt select { min-width: 0;", css)
        # the list that opens is drawn by the browser, as wide as its longest text
        self.assertIn("${shortTitle(t.title)}`", (STATIC / "app.js").read_text(encoding="utf-8"))

    def test_phone_wrapper_has_its_own_height(self):
        css = (STATIC / "app.css").read_text(encoding="utf-8")
        self.assertRegex(css, r"\.modal-wrap \{ padding: 12px; \}\s*\.modal \{ max-height: calc\(100dvh - 24px\); \}")


class TestTokensDialogWidth(unittest.TestCase):
    def test_grants_table_scrolls_sideways(self):
        js = (STATIC / "tokens.js").read_text(encoding="utf-8")
        self.assertRegex(js, r'el\(\s*"div",\s*\{ class: "tk-table-wrap" \},\s*el\(\s*"table"')
        css = (STATIC / "tokens.css").read_text(encoding="utf-8")
        self.assertIn("overflow-x: auto", rule(css, ".tk-table-wrap"))
        self.assertIn("min-width:", rule(css, ".tk-table"))

    def test_flex_children_can_shrink(self):
        css = (STATIC / "tokens.css").read_text(encoding="utf-8")
        self.assertIn("min-width: 0", rule(css, ".tk-secret"))
        self.assertIn("min-width: 0", rule(css, ".tk-modal .modal-body"))


if __name__ == "__main__":
    unittest.main()
