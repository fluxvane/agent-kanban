"""The Roadmap tab: the releases API of the web page, and source-level pins of the UI in the style of
tests/test_web_backlog.py; the page itself is browser-smoked manually (also at 320 px)."""

import re
import unittest
from pathlib import Path

from agent_kanban import core as k
from tests.helpers import TempDBTestCase, WebServer

STATIC = Path(__file__).resolve().parents[1] / "src/agent_kanban/server/static"


def read(name):
    return (STATIC / name).read_text(encoding="utf-8")


class TestReleasesApi(TempDBTestCase):
    def test_create_fill_read_release_and_edit(self):
        epic = k.add_task("epic", board="proj", type="epic")["id"]
        child = k.add_task("child", board="proj", parent_id=epic)["id"]
        with WebServer() as web:

            def post(**body):
                return web.request("POST", "/api/releases", {"board": "proj", "release": "Q1 / sharing", **body})

            status, _, out = post(create=True, target_date="2030-03-31", goal="share")
            self.assertEqual((status, out["created"]), (200, True))
            self.assertEqual(post(tasks=[epic])[2]["release_offer"], [child])
            self.assertEqual(post(tasks=[child])[2]["added"], [child])
            status, _, out = post(status="released")
            self.assertEqual(status, 400)
            self.assertIn(f"#{child} (todo)", out["error"])

            def get(path):
                return web.request("GET", path)

            listed = get("/api/releases?board=proj")[2]["releases"]
            self.assertEqual([(r["name"], r["open"], r["late"]) for r in listed], [("Q1 / sharing", 2, False)])
            self.assertEqual(get("/api/releases")[2]["releases"], listed, "no board = all boards")
            one = get("/api/release?board=proj&name=Q1%20%2F%20sharing")[2]
            self.assertEqual([c["id"] for c in one["cards"]], [epic, child])
            self.assertEqual(get("/api/release?board=proj&name=nope")[0], 400)
            self.assertEqual(get(f"/api/task/{child}")[2]["release"], "Q1 / sharing")
            board = get("/api/board?board=proj")[2]
            self.assertEqual({t["release"] for t in board["tasks"]}, {"Q1 / sharing"})
            self.assertEqual(post(status="released", force=True)[2]["status"], "released")

    def test_a_release_write_moves_the_board_etag(self):
        k.add_task("t", board="proj")
        with WebServer() as web:

            def tag():
                return web.request("GET", "/api/board?board=proj")[1]["ETag"]

            before = tag()
            k.write_release("v1", "MAIN", board="proj", create=True)
            created = tag()
            k.write_release("v1", "MAIN", board="proj", tasks=[1])
            filled = tag()
        self.assertEqual(len({before, created, filled}), 3)


class TestRoadmapTab(unittest.TestCase):
    def test_writes_name_the_release_s_board_and_keep_a_chosen_empty_release(self):
        src = read("app-roadmap.js")
        self.assertIn("const choices = r ? [{ name: r.board }] : visibleBoards();", src)
        self.assertIn("board: r ? r.board : board.value,", src)
        self.assertIn("tasks: epics, with_children: true", src)
        self.assertIn("data.tasks.map((t) => t.release), chosen]", read("app-state.js"))
        self.assertIn('state.release = "";\n  leaveDoc();', read("app-board.js"))

    def test_the_tab_is_ninth_and_its_script_loads_before_the_app_starts(self):
        tabs = re.findall(r'^  \["([a-z]+)", "[A-Za-z]+", "[a-z-]+"\],$', read("app-state.js"), re.M)
        self.assertEqual(tabs[8], "roadmap")
        self.assertIn("/^[1-9]$/.test(e.key) && TABS[e.key - 1]", read("app.js"))
        page = read("index.html")
        self.assertIn('id="view-roadmap"', page)
        names = re.findall(r'<script src="/static/([a-z0-9_-]+\.js)"></script>', page)
        self.assertLess(names.index("app-docs.js"), names.index("app-roadmap.js"))
        self.assertLess(names.index("app-roadmap.js"), names.index("app.js"))
        self.assertIn('else if (state.tab === "roadmap") renderRoadmap();', read("app-state.js"))

    def test_releases_reload_with_every_refresh_of_the_tabs_that_show_them(self):
        src = read("app-state.js")
        self.assertIn('const RELEASE_TABS = new Set(["roadmap", "backlog", "dashboard"]);', src)
        self.assertIn("RELEASE_TABS.has(state.tab) ? loadReleases() : null", src)
        self.assertIn("leaveReleases();", read("app-board.js"))

    def test_each_release_shows_date_days_progress_blockers_and_lateness(self):
        src = read("app-roadmap.js")
        for needle in (
            'return "No date";',
            'day")} left`',
            "progressBar(r.progress)",
            "`${r.blocked} blocked`",
            'plural(r.decisions, "open decision")',
            'r.late ? el("span", { class: "tag release-late", text: "Late" }) : null',
        ):
            self.assertIn(needle, src)

    def test_an_opened_release_groups_its_cards(self):
        src = read("app-roadmap.js")
        self.assertIn('["Blocked", cards.filter((c) => c.status === "blocked")]', src)
        self.assertIn('["Open", cards.filter((c) => c.status !== "blocked" && !CLOSED.has(c.status))]', src)
        self.assertIn('["Done", cards.filter((c) => CLOSED.has(c.status))]', src)
        self.assertIn('class: "tag release-kind", text: c.blocker_kind', src)

    def test_cards_go_in_from_the_drawer_and_in_bulk_from_the_backlog(self):
        self.assertIn("const releaseSel = releaseSelect(t);", read("app-drawer.js"))
        backlog = read("app-backlog.js")
        self.assertIn('id: "backlog-assign"', backlog)
        self.assertIn("await assignRelease(state.board, sel.value, [...backlogPick.ids]);", backlog)
        self.assertIn('const releases = state.board === "*" ? [] : openReleases(state.board);', backlog)
        self.assertIn("if (!shown.has(id)) backlogPick.ids.delete(id);", backlog)
        self.assertIn('confirmDialog("Add the epic\'s open tasks too?"', read("app-roadmap.js"))

    def test_the_board_filters_by_release(self):
        self.assertIn('id="f-release"', read("index.html"))
        self.assertIn('["f-release", "release"],', read("app-board.js"))
        state = read("app-state.js")
        self.assertIn("matchesRelease(t, state.release) &&", state)
        self.assertIn("return release === NO_RELEASE ? !t.release : t.release === release;", state)
        self.assertIn('state.release = p.get("release") || "";', state)
        self.assertIn(".chip-select[hidden] { display: none; }", read("app.css"))

    def test_create_and_edit_from_the_web_and_releasing_asks_first(self):
        src = read("app-roadmap.js")
        self.assertIn("body.create = true", src)
        self.assertIn('type: "date"', src)
        self.assertIn('confirmDialog("Release with open cards?"', src)
        self.assertIn("body.force = true;", src)

    def test_the_tabs_fit_a_narrow_phone(self):
        self.assertRegex(
            read("app.css"),
            r"@media \(max-width: 500px\) \{\n  \.bottom-nav \{[^}]*\}\n  \.bottom-nav \.tab \{ flex: 1 1 auto; "
            r"width: auto; padding: 0; font-size: 9\.5px;",
        )


if __name__ == "__main__":
    unittest.main()
