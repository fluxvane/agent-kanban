"""The Backlog tab in the web UI. Source-level pins in the style of tests/test_web_shell.py; the page itself is
browser-smoked manually (create into the backlog, move both ways, the board never shows a backlog card)."""

import re
import unittest
from pathlib import Path

from agent_kanban import core as k

STATIC = Path(__file__).resolve().parents[1] / "src/agent_kanban/server/static"


def read(name):
    return (STATIC / name).read_text(encoding="utf-8")


class TestBacklogTab(unittest.TestCase):
    def test_every_tab_has_a_view_and_backlog_sits_after_the_board(self):
        """render() shows `#view-<tab>` for every entry of TABS: a tab without a section breaks every paint."""
        tabs = re.findall(r'^  \["([a-z]+)", "[A-Za-z]+", "[a-z-]+"\],$', read("app-state.js"), re.M)
        self.assertEqual(tabs[:4], ["needs", "board", "backlog", "agents"])
        page = read("index.html")
        for key in tabs:
            self.assertIn(f'id="view-{key}"', page)

    def test_url_accepts_exactly_the_known_tabs(self):
        self.assertIn(
            'state.tab = TABS.some(([key]) => key === p.get("tab")) ? p.get("tab") : "board";', read("app-state.js")
        )

    def test_backlog_script_loads_between_the_inbox_helpers_and_the_drawer(self):
        """It reuses inboxRow/act/move from app-needs.js; app.js calls renderBacklog through render()."""
        names = re.findall(r'<script src="/static/([a-z0-9_-]+\.js)"></script>', read("index.html"))
        self.assertLess(names.index("app-needs.js"), names.index("app-backlog.js"))
        self.assertLess(names.index("app-backlog.js"), names.index("app.js"))

    def test_every_server_status_has_a_label(self):
        labels = re.search(r"const STATUS_LABEL = \{(.*?)\};", read("app-base.js"), re.S).group(1)
        self.assertEqual(re.findall(r"^\s*([a-z_]+):", labels, re.M), k.STATUSES)

    def test_board_never_shows_a_backlog_column_or_card(self):
        src = read("app-board.js")
        self.assertIn(
            "const statuses = data.statuses.filter((s) => s !== BACKLOG && (state.closed || !CLOSED.has(s)));", src
        )
        self.assertIn("const tasks = filteredTasks().filter((t) => t.status !== BACKLOG);", src)

    def test_backlog_lists_only_backlog_tasks_and_promotes_to_todo(self):
        src = read("app-backlog.js")
        self.assertIn("const tasks = filteredTasks().filter((t) => t.status === BACKLOG);", src)
        self.assertIn('act(b, () => move(t.id, "todo")', src)

    def test_backlog_shares_the_filter_bar_without_the_board_only_controls(self):
        self.assertIn('const TASK_TABS = new Set(["board", "backlog", "calendar"]);', read("app-state.js"))
        self.assertIn("const taskView = TASK_TABS.has(state.tab);", read("app-state.js"))
        self.assertIn('$("#subbar").dataset.view = state.tab;', read("app-state.js"))
        self.assertIn('.subbar[data-view="backlog"] .board-only { display: none; }', read("app.css"))
        self.assertEqual(len(re.findall(r'class="[a-z-]+ board-only"', read("index.html"))), 2)  # group by, show closed

    def test_search_stays_on_the_backlog(self):
        self.assertIn('if (!TASK_TABS.has(state.tab)) switchTab("board");', read("app-board.js"))

    def test_open_count_leaves_the_backlog_out_and_links_to_it(self):
        src = read("app-state.js")
        self.assertIn("const open = ts.filter((t) => !CLOSED.has(t.status) && t.status !== BACKLOG).length;", src)
        self.assertIn('more.addEventListener("click", () => switchTab("backlog"));', src)

    def test_new_task_dialog_picks_where_the_task_starts(self):
        src = read("app.js")
        self.assertIn('statusSel.value = state.tab === "backlog" ? BACKLOG : "todo";', src)
        self.assertIn("status: statusSel.value };", src)

    def test_drawer_says_a_backlog_task_is_parked_and_offers_the_way_out(self):
        src = read("app-drawer.js")
        self.assertIn("if (t.status === BACKLOG) {", src)
        self.assertIn("Agents will not pick it up until it moves to To do.", src)

    def test_css_marks_the_backlog_as_planned(self):
        css = read("app.css")
        self.assertIn('[data-status="backlog"] {', css)
        self.assertIn('.status-pill[data-status="backlog"] { border: 1px dashed', css)


if __name__ == "__main__":
    unittest.main()
