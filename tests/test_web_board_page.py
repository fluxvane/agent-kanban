"""The board details page (static/app-boards.js): one section at a time behind a menu. Source-level pins in the style of
tests/test_web_backlog.py; the page itself is browser-smoked manually (also at 320 px)."""

import re
import unittest
from pathlib import Path

STATIC = Path(__file__).resolve().parents[1] / "src/agent_kanban/server/static"


def read(name):
    return (STATIC / name).read_text(encoding="utf-8")


class TestBoardPage(unittest.TestCase):
    def test_every_section_of_the_menu_has_content(self):
        src = read("app-boards.js")
        keys = re.findall(r'^  \["([a-z]+)", "[A-Za-z]+", "[a-z-]+"\],$', src, re.M)
        self.assertEqual(keys, ["overview", "general", "lanes", "repos", "members"])
        for key in keys:
            self.assertRegex(src, rf"\n    {key}: \(\) => \[")

    def test_members_are_for_admins_and_an_unavailable_section_falls_back(self):
        src = read("app-boards.js")
        self.assertIn('BD_SECTIONS.filter(([key]) => key !== "members" || admin);', src)
        self.assertIn(
            "if (!bdSections(admin).some(([key]) => key === state.section)) state.section = BD_SECTIONS[0][0];", src
        )

    def test_the_section_is_in_the_url_and_connecting_a_provider_returns_to_the_repositories(self):
        src = read("app-state.js")
        self.assertIn('p.set("section", state.section);', src)
        self.assertIn('const section = p.has("connect") ? "repos" : p.get("section");', src)

    def test_leaving_a_section_keeps_what_was_typed(self):
        """A pending WIP limit is committed by the blur; the description draft outlives its textarea and is flagged."""
        src = read("app-boards.js")
        self.assertIn("if (a && bpage.contains(a) && panelTyping()) a.blur();", src)
        self.assertIn("ta.value = bp.draft !== null ? bp.draft : d.description", src)
        self.assertIn('key === "general" && unsaved', src)

    def test_renaming_is_not_in_the_danger_zone(self):
        src = read("app-boards.js")
        danger = src[src.index("function bdDanger(d)") : src.index("// ---", src.index("function bdDanger(d)"))]
        self.assertNotIn("renameBoardModal", danger)
        self.assertIn("deleteBoardModal", danger)


if __name__ == "__main__":
    unittest.main()
