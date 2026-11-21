"""motion cues for live updates. Source-level pins in the style of tests/test_web_loading.py; the motion
itself is browser-smoked manually (drive a task with the CLI while the board is open)."""

import unittest
from pathlib import Path

STATIC = Path(__file__).parents[1] / "src/agent_kanban/server/static"


class TestLiveMotion(unittest.TestCase):
    def test_motion_is_off_for_reduced_motion_and_hidden_tabs(self):
        """The global CSS rule stops CSS animations only; the Web Animations calls need their own gate."""
        src = (STATIC / "app-base.js").read_text()
        self.assertIn('matchMedia("(prefers-reduced-motion: reduce)")', src)
        self.assertIn("const motionOK = () => !REDUCED_MOTION.matches && !document.hidden;", src)
        self.assertIn("if (!node || !motionOK()) return;", src)

    def test_board_animates_only_a_new_payload_under_the_same_filters(self):
        """Changing a filter or the board repaints different cards: that is not a live change."""
        src = (STATIC / "app-board.js").read_text()
        self.assertIn(
            "const live = !!paintedData && paintedData !== data && paintedScope === scope && motionOK();", src
        )
        self.assertIn("if (live) animateBoard(before, bumped);", src)

    def test_flying_copies_are_always_removed_and_bulk_changes_do_not_fly(self):
        src = (STATIC / "app-board.js").read_text()
        self.assertEqual(src.count(".finished.then(done, done)"), 2)  # resolved or cancelled: the copy goes away
        self.assertIn("if (moved.length <= FLY_MAX)", src)
        self.assertIn("if (gone.length <= FLY_MAX)", src)
        self.assertIn('g.setAttribute("aria-hidden", "true");', src)

    def test_stream_event_pings_the_live_dot(self):
        self.assertIn('flash($("#live"), "ping", 800);', (STATIC / "app.js").read_text())

    def test_open_task_marks_events_newer_than_its_last_paint(self):
        src = (STATIC / "app-drawer.js").read_text()
        self.assertIn('e.ts > drawerFreshTs ? " ev-new" : ""', src)
        self.assertIn("const fresh = quiet && drawerSeen.task === id && motionOK() ? drawerSeen : null;", src)

    def test_css_defines_every_cue(self):
        css = (STATIC / "app.css").read_text()
        for name in ("card-enter", "card-flash", "bump", "ping", "row-enter", "ev-enter"):
            self.assertIn(f"@keyframes {name} ", css)
        self.assertIn(".card-ghost { position: fixed;", css)


if __name__ == "__main__":
    unittest.main()
