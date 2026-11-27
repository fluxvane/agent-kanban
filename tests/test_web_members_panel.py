"""The board members panel (auth.js): membership is flat, so the panel has no role picker.

A merge reintroduced a `roleSelect()` call built on `BOARD_ROLES`, a constant removed when roles went away,
so opening Members threw "BOARD_ROLES is not defined" and the list never loaded.
"""

import unittest
from pathlib import Path

from agent_kanban.server import app as server

STATIC = Path(server.__file__).parent / "static"


class TestMembersPanelHasNoRoles(unittest.TestCase):
    def test_no_role_picker(self):
        auth_js = (STATIC / "auth.js").read_text(encoding="utf-8")
        self.assertNotIn("BOARD_ROLES", auth_js)
        self.assertNotIn("roleSelect", auth_js)
        self.assertNotIn("member-role", auth_js)


if __name__ == "__main__":
    unittest.main()
