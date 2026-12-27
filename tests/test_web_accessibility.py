"""Keyboard accessibility pins: dialogs trap focus and inbox rows support Enter and Space."""

import unittest
from pathlib import Path

STATIC = Path(__file__).resolve().parent.parent / "src" / "agent_kanban" / "server" / "static"


class TestKeyboardAccessibility(unittest.TestCase):
    def test_modal_and_sign_in_dialogs_trap_focus_and_inert_the_background(self):
        base = (STATIC / "app-base.js").read_text(encoding="utf-8")
        for needle in (
            "function trapFocus(e, root)",
            '$("#modal").addEventListener("keydown", (e) => trapFocus(e, $("#modal")));',
            ".map((n) => [n, n.inert]);",
            "for (const [n] of modalInert) n.inert = true;",
            "for (const [n, wasInert] of modalInert) n.inert = wasInert;",
        ):
            with self.subTest(needle=needle):
                self.assertIn(needle, base)
        auth = (STATIC / "auth.js").read_text(encoding="utf-8")
        self.assertIn('gate.addEventListener("keydown", (e) => trapFocus(e, gate));', auth)
        self.assertIn("node.inert = true;", auth)

    def test_inbox_rows_activate_with_enter_and_space(self):
        src = (STATIC / "app-needs.js").read_text(encoding="utf-8")
        self.assertIn('if (e.key === "Enter" || e.key === " ") {', src)
        self.assertIn("e.preventDefault();", src)


if __name__ == "__main__":
    unittest.main()
