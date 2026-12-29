"""The plan of a period (core/roadmap.py): what is in it, its percentages, deadlines, bugs and the health of a release."""

import unittest
from datetime import date, datetime, timedelta

from agent_kanban import core as k
from agent_kanban.auth import authz
from agent_kanban.core import roadmap
from agent_kanban.storage import gc
from tests.authz_helpers import AuthzCase
from tests.helpers import TempDBTestCase, WebServer

NOON = datetime(2026, 5, 20, 12, 0).timestamp()  # the second quarter of 2026: 1 April to 30 June


def day(offset):
    return (date(2026, 5, 20) + timedelta(days=offset)).isoformat()


def add(title="t", **kw):
    return k.add_task(title, **kw)["id"]


def make(release="v1", **kw):
    return k.write_release(release, "MAIN", create=True, **kw)


def ids(cards):
    return [c["id"] for c in cards]


class TestPeriods(unittest.TestCase):
    def test_quarters(self):
        for day_, first, last in (
            (date(2026, 1, 1), "2026-01-01", "2026-03-31"),
            (date(2026, 6, 30), "2026-04-01", "2026-06-30"),
            (date(2026, 9, 1), "2026-07-01", "2026-09-30"),
            (date(2026, 12, 28), "2026-10-01", "2026-12-31"),
            (date(2028, 2, 29), "2028-01-01", "2028-03-31"),
        ):
            self.assertEqual(tuple(d.isoformat() for d in roadmap.quarter(day_)), (first, last))


class Case(TempDBTestCase):
    def setUp(self):
        super().setUp()
        self.fake_clock(NOON)


class TestWhatIsInThePlan(Case):
    def test_the_default_is_the_current_quarter(self):
        plan = k.roadmap_plan()
        self.assertEqual((plan["start"], plan["end"], plan["today"]), ("2026-04-01", "2026-06-30", "2026-05-20"))
        self.assertEqual(plan["elapsed"], 100 * 50 // 91)
        self.assertEqual((plan["figures"]["total"], plan["figures"]["percent"]), (0, None))

    def test_releases_that_touch_the_period(self):
        make("inside", target_date="2026-06-01")
        make("spans", start_date="2026-01-10", target_date="2026-09-01")
        make("starts inside", start_date="2026-06-30", target_date="2026-08-01")
        make("open end", start_date="2026-04-10")
        make("next", target_date="2026-07-01")
        make("dropped", target_date="2026-06-02", status="cancelled")
        make("no dates")
        plan = k.roadmap_plan()
        self.assertEqual([r["name"] for r in plan["releases"]], ["inside", "starts inside", "spans", "open end"])
        self.assertEqual([r["name"] for r in plan["undated"]], ["no dates"])

    def test_the_current_period_carries_unshipped_releases_and_active_ones_without_dates(self):
        make("slipped", target_date="2026-03-20")
        make("shipped", target_date="2026-03-20", status="released")
        make("running", status="active")
        self.assertEqual([r["name"] for r in k.roadmap_plan()["releases"]], ["slipped", "running"])
        later = k.roadmap_plan(start="2026-07-01", end="2026-09-30")
        self.assertEqual(later["releases"], [])
        before = k.roadmap_plan(start="2026-01-01", end="2026-03-31")
        self.assertEqual([r["name"] for r in before["releases"]], ["shipped", "slipped"])

    def test_a_release_with_only_a_start_runs_until_it_ships_and_stays_where_it_started(self):
        make("open end", start_date="2026-02-01")
        add("undated", release="open end", status="done")
        quarters = [("2026-01-01", "2026-03-31"), ("2026-04-01", "2026-06-30"), ("2026-07-01", "2026-09-30")]

        def seen():
            return [k.roadmap_plan(start=a, end=b)["figures"]["done"] for a, b in quarters]

        self.assertEqual(seen(), [1, 1, 1])
        k.write_release("open end", "MAIN", status="released")
        self.assertEqual(seen(), [1, 0, 0])

    def test_cards_due_in_the_period_without_such_a_release(self):
        make("next", target_date="2026-08-01")
        make("now", target_date="2026-06-01")
        planned = add("in a release", release="now", due_date=day(1))
        due = add("due", due_date=day(5))
        elsewhere = add("due now, ships later", due_date=day(2), release="next")
        add("due next quarter", due_date="2026-07-01")
        add("no deadline")
        slipped = add("slipped", due_date="2026-03-01")
        add("done long ago", due_date="2026-03-01", status="done")
        plan = k.roadmap_plan()
        self.assertEqual(ids(plan["releases"][0]["cards"]), [planned])
        self.assertEqual(ids(plan["tasks"]), [slipped, elsewhere, due])
        self.assertEqual([c["release"] for c in plan["tasks"]], ["", "next", ""])
        self.assertEqual(plan["figures"]["total"], 4, "a card counts once")
        self.assertEqual(ids(k.roadmap_plan(start="2026-07-01", end="2026-09-30")["tasks"])[0:1], [due + 2])

    def test_open_bugs_outside_the_plan_are_listed_apart(self):
        make("now", target_date="2026-06-01")
        add("planned bug", type="bug", release="now")
        done = add("fixed", type="bug", release="now")
        k.update(done, "MAIN", status="done")
        stray = add("stray bug", type="bug", status="backlog")
        add("closed stray", type="bug", status="cancelled")
        plan = k.roadmap_plan()
        self.assertEqual(ids(plan["bugs"]), [stray])
        self.assertEqual((plan["figures"]["bugs"], plan["figures"]["bugs_open"]), (2, 1))

    def test_archived_cards_keep_counting(self):
        make("now", target_date="2026-06-01")
        a = add("in the release", release="now", due_date=day(1))
        b = add("on its own", due_date=day(2))
        for tid in (a, b):
            k.update(tid, "MAIN", status="done")
        with k._session(write=True) as c:
            c.execute("UPDATE tasks SET updated_at = 1")
        gc.run(now=NOON)
        self.assertIsNone(k.get_task(a))
        plan = k.roadmap_plan()
        self.assertEqual((ids(plan["releases"][0]["cards"]), ids(plan["tasks"])), ([a], [b]))
        self.assertEqual(plan["figures"]["percent"], 100)

    def test_bad_periods(self):
        for kw in (
            {"start": "2026-07-01", "end": "2026-06-30"},
            {"start": "2026-01-01"},
            {"end": "2026-01-01"},
            {"start": "2020-01-01", "end": "2026-01-01"},
            {"start": "soon", "end": "2026-01-01"},
            {"today": "yesterday"},
        ):
            with self.subTest(kw), self.assertRaises(ValueError):
                k.roadmap_plan(**kw)


class TestFigures(Case):
    def test_groups_add_up_and_cancelled_cards_are_left_out(self):
        make("v1", target_date=day(20))
        for status in ("todo", "backlog", "done", "done", "cancelled"):
            add(status, status=status, release="v1")
        t = add("busy", release="v1")
        k.claim("W1", task_id=t)
        b = add("stuck", release="v1")
        k.update(b, "MAIN", status="blocked", blocker_kind="external")
        f = k.roadmap_plan()["releases"][0]["figures"]
        self.assertEqual([f[x] for x in ("done", "in_progress", "blocked", "todo", "cancelled")], [2, 1, 1, 2, 1])
        self.assertEqual((f["total"], f["percent"]), (6, 33))

    def test_every_status_has_a_group_and_waiting_for_a_person_is_not_progress(self):
        groups = {s: roadmap._GROUP.get(s, "in_progress") for s in k.STATUSES}
        working = {s for s, group in groups.items() if group == "in_progress"}
        self.assertEqual(working, {"claimed", "in_progress", "waiting_ci", "review", "paused"})
        self.assertEqual(groups["human"], "human")

    def test_a_hundred_percent_means_everything(self):
        make("v1", target_date=day(20))
        for i in range(200):
            add(str(i), status="todo" if i == 0 else "done", release="v1")
        self.assertEqual(k.roadmap_plan()["figures"]["percent"], 99)

    def test_deadline_states_follow_the_reader_s_day(self):
        offsets = {"overdue": -1, "today": 0, "soon": 7, "later": 8}
        for name, offset in offsets.items():
            add(name, due_date=day(offset))
        add("done", due_date=day(-1), status="done")
        plan = k.roadmap_plan()
        self.assertEqual({c["title"]: c["deadline"] for c in plan["tasks"]}, {n: n for n in (*offsets, "done")})
        f = plan["figures"]
        self.assertEqual((f["overdue"], f["due_soon"], f["no_deadline"]), (1, 2, 0))
        tomorrow = {c["title"]: c["deadline"] for c in k.roadmap_plan(today=day(1))["tasks"]}
        self.assertEqual((tomorrow["today"], tomorrow["later"]), ("overdue", "soon"))


class TestHealth(Case):
    def health(self, name="v1"):
        r = next(r for r in k.roadmap_plan()["releases"] if r["name"] == name)
        return r["health"], {x["kind"]: x["n"] for x in r["reasons"]}

    def test_the_way_of_a_release(self):
        make("v1", target_date=day(20))
        self.assertEqual(self.health(), ("empty", {}))
        t = add(release="v1")
        self.assertEqual(self.health(), ("on_track", {}))
        k.update(t, "MAIN", due_date=day(-1))
        self.assertEqual(self.health(), ("at_risk", {"overdue": 1}))
        k.update(t, "MAIN", due_date=day(21))
        self.assertEqual(self.health(), ("at_risk", {"after_target": 1}))
        k.update(t, "MAIN", due_date="", status="blocked", blocker_kind="decision")
        self.assertEqual(self.health(), ("at_risk", {"blocked": 1}))
        k.update(t, "MAIN", status="human", note="which plan?")
        self.assertEqual(self.health(), ("at_risk", {"human": 1}))
        k.update(t, "MAIN", status="blocked", blocker_kind="decision")
        k.write_release("v1", "MAIN", target_date=day(-1))
        self.assertEqual(self.health(), ("off_track", {"late": 1, "blocked": 1}))
        k.update(t, "MAIN", status="done")
        self.assertEqual(self.health(), ("ready", {}))
        k.write_release("v1", "MAIN", status="released")
        self.assertEqual(self.health(), ("released", {}))

    def test_trailing_the_time_is_a_risk(self):
        make("v1", start_date=day(-30), target_date=day(29))  # 31 of 60 days
        for status in ("todo", "todo", "todo", "done"):
            add(status, status=status, release="v1")
        self.assertEqual(self.health(), ("at_risk", {"behind": 51}))
        k.update(1, "MAIN", status="done")
        self.assertEqual(self.health(), ("on_track", {}))

    def test_one_that_has_not_started_is_not_behind(self):
        make("v1", start_date=day(1), target_date=day(30))
        add(release="v1")
        self.assertEqual(self.health(), ("on_track", {}))


class TestStartDate(Case):
    def test_set_change_clear_and_refuse_a_reversed_pair(self):
        make("v1", start_date=day(0), target_date=day(9))
        self.assertEqual(k.get_release("v1")["start_date"], day(0))
        with self.assertRaisesRegex(ValueError, "is after target_date"):
            k.write_release("v1", "MAIN", target_date=day(-1))
        with self.assertRaisesRegex(ValueError, "start_date must be YYYY-MM-DD"):
            k.write_release("v1", "MAIN", start_date="soon")
        k.write_release("v1", "MAIN", goal="keeps both dates")
        self.assertEqual(k.get_release("v1")["start_date"], day(0))
        k.write_release("v1", "MAIN", start_date="")
        self.assertNotIn("start_date", k.get_release("v1"), "only a release that has one pays for it")


class TestAccess(AuthzCase):
    PERIOD = {"start": "2026-04-01", "end": "2026-06-30", "today": "2026-05-20"}

    def test_a_hidden_board_answers_like_a_missing_one(self):
        with self.as_system():
            add("secret", board="alpha", due_date="2026-05-21", type="bug")
            make("v1", board="alpha", target_date="2026-05-30")
        with authz.use(self.principals["outsider"]):
            for board in ("alpha", "nowhere"):
                with self.assertRaises(authz.PermissionDenied) as e:
                    k.roadmap_plan(board=board, **self.PERIOD)
                self.assertTrue(e.exception.hidden)
            plan = k.roadmap_plan(board="*", **self.PERIOD)
        self.assertEqual((plan["releases"], plan["tasks"], plan["bugs"]), ([], [], []))
        with self.assertRaises(authz.AuthRequired):
            k.roadmap_plan(board="alpha")

    def test_cards_another_user_may_not_see_are_not_counted(self):
        with authz.use(self.principals["admin"]):
            make("v1", board="alpha", target_date="2026-05-30")
        with authz.use(self.principals["editor"]):
            add("theirs", board="alpha", release="v1")
            add("theirs too", board="alpha", due_date="2026-05-21")
            add("their bug", board="alpha", type="bug")
        with authz.use(self.principals["viewer"]):
            plan = k.roadmap_plan(board="alpha", **self.PERIOD)
        self.assertEqual([r["name"] for r in plan["releases"]], ["v1"])
        self.assertEqual((plan["figures"]["total"], plan["tasks"], plan["bugs"]), (0, [], []))


class TestWeb(Case):
    def test_the_route(self):
        make("v1", target_date=day(3))
        add("bug", type="bug", release="v1")
        with WebServer() as web:

            def get(query):
                return web.request("GET", "/api/roadmap?" + query)

            status, headers, plan = get("start=2026-04-01&end=2026-06-30&today=2026-05-20")
            self.assertEqual((status, plan["board"], plan["figures"]["bugs_open"]), (200, "*", 1))
            self.assertIn("ETag", headers)
            self.assertEqual(get("start=2026-06-30&end=2026-04-01")[0], 400)
            status, _, out = web.request(
                "POST", "/api/releases", {"board": "default", "release": "v1", "start_date": day(1)}
            )
            self.assertEqual(status, 200, out)
            self.assertEqual(get("today=2026-05-20")[2]["releases"][0]["start_date"], day(1))


if __name__ == "__main__":
    unittest.main()
