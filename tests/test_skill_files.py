"""The skill ships twice (skills/ for standalone use, plugin/skills/ inside the Claude Code plugin).

A plugin is copied on install, so a symlink out of plugin/ would not survive; the copy is instead
enforced byte-for-byte here. To refresh it after editing the skill:
    cp skills/agent-kanban/*.md plugin/skills/agent-kanban/
"""

import unittest
from pathlib import Path

from agent_kanban import core as k

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "skills" / "agent-kanban"
PLUGIN = ROOT / "plugin" / "skills" / "agent-kanban"


class TestSkillFiles(unittest.TestCase):
    def test_plugin_copy_is_identical(self):
        self.assertEqual(sorted(p.name for p in SRC.iterdir()), sorted(p.name for p in PLUGIN.iterdir()))
        for p in SRC.iterdir():
            self.assertEqual(
                p.read_bytes(),
                (PLUGIN / p.name).read_bytes(),
                f"{p.name} differs: cp skills/agent-kanban/*.md plugin/skills/agent-kanban/",
            )

    def test_core_skill_points_at_reference(self):
        text = (SRC / "SKILL.md").read_text()
        self.assertTrue(text.startswith("---\nname: agent-kanban\n"))
        self.assertIn("reference.md", text)
        self.assertTrue((SRC / "reference.md").is_file())

    def test_core_skill_names_every_status_and_blocker_reason(self):
        text = (SRC / "SKILL.md").read_text()
        for word in (*k.STATUSES, *k.BLOCKER_KINDS, "blocker_kind"):
            self.assertIn(word, text)


if __name__ == "__main__":
    unittest.main()
