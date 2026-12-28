"""policy: KANBAN_AUTH modes, fail-closed defaults, SYSTEM, the per-user access cache, config lists,
and the round-trip cost of authorization."""

import os
import threading
import unittest

from agent_kanban import core as k
from agent_kanban.auth import authz
from agent_kanban.core import boards as b
from agent_kanban.core import history, metrics
from agent_kanban.storage import db
from tests.authz_helpers import AuthzCase
from tests.helpers import TempDBTestCase


class TestModes(TempDBTestCase):
    def setUp(self):
        super().setUp()
        self._old = os.environ.pop("KANBAN_AUTH", None)
        self.addCleanup(self._restore)

    def _restore(self):
        os.environ.pop("KANBAN_AUTH", None)
        if self._old is not None:
            os.environ["KANBAN_AUTH"] = self._old

    def test_off_is_the_default_and_unset_principal_is_system(self):
        self.assertEqual(authz.mode(), "off")
        self.assertEqual(authz.effective(), authz.system())
        t = k.add_task("local", board="x")  # nobody logged in, no ACL tables touched
        self.assertEqual(k.get_task(t["id"])["title"], "local")

    def test_mode_values(self):
        for value, expected in (("off", "off"), ("OFF", "off"), ("0", "off"), ("required", "required")):
            os.environ["KANBAN_AUTH"] = value
            self.assertEqual(authz.mode(), expected, value)
        for typo in ("on", "requird", "true", "yes"):
            os.environ["KANBAN_AUTH"] = typo
            self.assertEqual(authz.mode(), "required", f"{typo!r} must fail closed")

    def test_required_without_principal_denies_every_core_entry_point(self):
        k.list_tasks()  # schema
        t = k.add_task("seed", board="x")["id"]
        os.environ["KANBAN_AUTH"] = "required"
        entry_points = {
            "list_tasks": lambda: k.list_tasks(),
            "board_view": lambda: k.board_view(),
            "needs_me": lambda: k.needs_me(),
            "agents": lambda: k.agents(),
            "get_task": lambda: k.get_task(t),
            "add_task": lambda: k.add_task("x", board="x"),
            "claim": lambda: k.claim("W1", t),
            "claim next": lambda: k.claim("W1", board="x"),
            "update": lambda: k.update(t, "W1", note="n"),
            "pause": lambda: k.pause(t, "W1", "+5m"),
            "heartbeat": lambda: k.heartbeat("W1", t),
            "heartbeat presence": lambda: k.heartbeat("W1"),
            "add_event": lambda: k.add_event(t, "W1", "note", "x"),
            "last_event_id": lambda: k.last_event_id(),
            "context": lambda: k.context("x"),
            "reap": lambda: k.reap(),
            "conn": lambda: k.conn(),
            "sync_mr_state": lambda: k.sync_mr_state(t, "r!1", "opened", ""),
            "metrics": lambda: metrics.compute("*"),
            "history": lambda: history.list_closed(board="*"),
            "get_closed_task": lambda: history.get_closed_task(t),
            "agent_work_log": lambda: history.agent_work_log("W1", board="*"),
            "list_boards": lambda: b.list_boards(),
            "add_lane": lambda: b.add_lane("x", "qa"),
            "set_wip": lambda: b.set_wip("x", "worker", 1),
            "list_wip": lambda: b.list_wip("x"),
            "rename_board": lambda: b.rename_board("x", "y", "OWNER"),
            "members": lambda: authz.list_members("x"),
            "me": lambda: authz.me(),
        }
        for name, call in entry_points.items():
            with self.subTest(entry=name), self.assertRaises(authz.AuthRequired):
                call()

    def test_explicit_system_works_under_required_and_background_threads_must_opt_in(self):
        os.environ["KANBAN_AUTH"] = "required"
        with authz.use(authz.system()):
            t = k.add_task("by system", board="x")
            self.assertEqual(k.get_task(t["id"])["title"], "by system")
            k.reap()
            c = k.conn()
            c.close()
            self.assertEqual(len(b.list_boards()), 2)  # default + x
        outcome = {}

        def loop(wrapped):
            try:
                (authz.as_system(k.reap) if wrapped else k.reap)()
                outcome[wrapped] = "ok"
            except authz.AuthRequired:
                outcome[wrapped] = "denied"

        for wrapped in (False, True):
            th = threading.Thread(target=loop, args=(wrapped,))
            th.start()
            th.join()
        self.assertEqual(outcome, {False: "denied", True: "ok"})

    def test_a_thread_does_not_inherit_the_callers_principal(self):
        os.environ["KANBAN_AUTH"] = "required"
        seen = []
        with authz.use(authz.system()):
            th = threading.Thread(target=lambda: seen.append(authz.current()))
            th.start()
            th.join()
        self.assertEqual(seen, [None])

    def test_use_nests_and_restores(self):
        a = authz.Principal(1, "user", False, None, "a")
        c = authz.Principal(2, "user", False, None, "c")
        with authz.use(a):
            with authz.use(c):
                self.assertIs(authz.current(), c)
            self.assertIs(authz.current(), a)
        self.assertIsNone(authz.current())

    def test_off_mode_still_enforces_an_explicit_principal(self):
        k.list_tasks()
        k.add_task("seed", board="x")
        nobody = authz.Principal(424242, "user", False, None, "ghost")  # no such user: no access
        with authz.use(nobody):
            self.assertEqual(k.list_tasks(board="*"), [])

    def test_principal_without_identity_sees_nothing(self):
        k.list_tasks()
        k.add_task("seed", board="x")
        with authz.use(authz.Principal(None, "user", False, None, "anon")):
            self.assertEqual(k.list_tasks(board="*"), [])
            self.assertFalse(authz.can(authz.current(), "x", "read"))


class TestCacheAndConfig(AuthzCase):
    def test_disable_is_cached_until_invalidate(self):
        from agent_kanban.auth import identity

        clock = self.fake_clock()
        # outsider is not a member of alpha: the whole board is invisible, so disable needs a
        # board they CAN read to prove the cached-access cutoff
        self.assertGreater(len(self.run_as("outsider", lambda: k.list_tasks(board="beta"))[1]), 0)
        identity.set_disabled(self.users["outsider"]["id"])
        authz.invalidate(self.users["outsider"]["id"])
        self.sql("UPDATE users SET disabled=true WHERE id=%s", (self.users["outsider"]["id"],))
        # invalidate already dropped the cache; the next call sees the disable at once
        self.assertEqual(self.run_as("outsider", lambda: k.list_tasks(board="beta"))[1], [])
        identity.set_disabled(self.users["outsider"]["id"], False)
        authz.invalidate(self.users["outsider"]["id"])
        clock.advance(1)

    def test_disabling_a_user_cuts_a_live_principal_off_within_the_ttl(self):
        from agent_kanban.auth import identity

        clock = self.fake_clock()
        self.assertEqual(len(self.run_as("editor", lambda: k.list_tasks(board="alpha"))[1]), 1)
        identity.set_disabled(self.users["editor"]["id"])
        clock.advance(authz.CACHE_TTL_SECS + 1)
        self.assertEqual(self.run_as("editor", lambda: k.list_tasks(board="alpha"))[1], [])

    def test_can_and_require(self):
        p = self.principals
        for actor in ("viewer", "editor", "admin", "outsider", "wtoken", "otoken", "owner"):
            with self.subTest(actor=actor):
                board = "beta" if actor in ("outsider", "owner") else "alpha"  # these are not alpha members
                self.assertEqual(
                    (
                        authz.can(p[actor], board, "read"),
                        authz.can(p[actor], board, "write"),
                        authz.can(p[actor], board, "admin"),
                    ),
                    (True, True, True),
                )
        self.assertTrue(authz.can(authz.system(), "anything", "admin"))
        with self.assertRaises(ValueError):
            authz.can(p["viewer"], "alpha", "root")
        self.assertEqual(authz.require("alpha", "write", p["viewer"]), "admin")

    def test_visible_boards(self):
        p = self.principals
        # members, owners included, get the board set they belong to; the system gets None = every board
        self.assertEqual(authz.visible_boards(p["viewer"]), {"alpha", "beta", "default"})
        self.assertEqual(authz.visible_boards(p["outsider"]), {"beta", "default"})
        self.assertEqual(authz.visible_boards(p["owner"]), {"beta", "default"})
        self.assertEqual(authz.visible_boards(p["wtoken"]), {"alpha", "beta", "default"})
        self.assertIsNone(authz.visible_boards(authz.system()))
        self.assertEqual(authz.visible_boards(self.bearer_owner()), {"beta", "default"})

    def bearer_owner(self):
        from agent_kanban.auth import tokens

        raw, _ = tokens.create(self.users["owner"]["id"], "o")
        return authz.authenticate(authorization=f"Bearer {raw}")

    def test_config_lists_from_env_and_file(self):
        self.assertEqual(authz.owners(), frozenset())
        os.environ["KANBAN_AUTH_OWNERS"] = " A@x.example , b@x.example,"
        self.assertEqual(authz.owners(), {"a@x.example", "b@x.example"})
        os.environ.pop("KANBAN_AUTH_OWNERS")
        home = os.environ["KANBAN_HOME"]
        os.makedirs(home, exist_ok=True)
        with open(os.path.join(home, "config.toml"), "w") as f:
            f.write(
                '[auth]\nowners = ["Boss@x.example"]\nboard_creators = "c@x.example"\nbootstrap_admins = ["d@x.example"]\n'
            )
        from agent_kanban import config

        config._reset_cache()
        self.addCleanup(config._reset_cache)
        self.assertEqual(authz.owners(), {"boss@x.example"})
        self.assertEqual(authz.board_creators(), {"c@x.example"})
        self.assertEqual(authz.bootstrap_admins(), {"d@x.example"})
        os.environ["KANBAN_AUTH_OWNERS"] = "env@x.example"
        self.assertEqual(authz.owners(), {"env@x.example"}, "env wins over the file")

    def test_authenticate_header_parsing(self):
        c = self.cookies["editor"]
        self.assertEqual(authz.authenticate(cookie=f"theme=dark; {c}; other=1").user_id, self.users["editor"]["id"])
        self.assertEqual(authz.authenticate(authorization=f"bearer {self.bearers['wtoken']}").kind, "token")
        for bad in ("", "Bearer", "Bearer ", "Basic abc", self.bearers["wtoken"]):
            self.assertIsNone(authz.authenticate(authorization=bad), bad)
        self.assertIsNone(authz.authenticate(cookie="\x00;;="))
        self.assertIsNone(authz.authenticate())

    def test_owner_flag_is_not_granted_by_upsert(self):
        from agent_kanban.auth import identity

        u = identity.upsert_user("p", "https://iam.example", "sub-x", "boss@x.example", "Boss")
        self.assertFalse(u["is_owner"])


class TestRoundTrips(AuthzCase):
    """Authorization adds at most one cheap query per request (the cached access lookup) and no per-row work."""

    def trips(self, actor, fn):
        with db.count_round_trips() as n, authz.use(self.principals[actor]):
            out = fn()
        return n["round_trips"], out

    def setUp(self):
        super().setUp()
        from unittest import mock

        patcher = mock.patch.object(k, "REAP_THROTTLE_SECS", 3600)
        patcher.start()
        self.addCleanup(patcher.stop)
        with self.as_system():
            k.reap()

    def test_hot_paths_cost_the_same_with_a_warm_cache(self):
        tid = self.fresh_task()
        for actor in ("editor", "wtoken"):
            self.trips(actor, lambda: k.list_tasks(board="alpha"))  # warm the access cache
            with self.subTest(actor=actor):
                n, _ = self.trips(actor, lambda: k.get_task(tid))
                self.assertEqual(n, 1)
                n, _ = self.trips(actor, lambda: k.list_tasks(board="alpha"))
                self.assertLessEqual(n, 2)
                n, claimed = self.trips(actor, lambda: k.claim("W1", tid))
                self.assertLessEqual(n, 3)
                n, _ = self.trips(actor, lambda: k.heartbeat("W1", tid, "hb"))
                self.assertEqual(n, 1, "heartbeat stays one pipeline even with the SQL guards and probe")
                n, _ = self.trips(actor, lambda: k.update(tid, "W1", status="in_progress"))
                self.assertLessEqual(n, 3)
                n, _ = self.trips(actor, lambda: k.agents(board="alpha"))
                self.assertEqual(n, 1)
                n, _ = self.trips(actor, lambda: k.board_view("alpha", closed_limit=50, closed_days=7))
                self.assertLessEqual(n, 4)
                n, _ = self.trips(actor, lambda: k.needs_me("alpha"))
                self.assertLessEqual(n, 4)
                with self.as_system():
                    k.update(tid, "OWNER", status="todo")

    def test_a_cold_cache_costs_exactly_one_extra_trip(self):
        tid = self.fresh_task()
        authz.reset()
        cold, _ = self.trips("editor", lambda: k.get_task(tid))
        warm, _ = self.trips("editor", lambda: k.get_task(tid))
        self.assertEqual((cold, warm), (2, 1))

    def test_a_cold_signed_in_lookup_costs_one_access_query(self):
        tid = self.fresh_task()
        authz.reset()
        n, _ = self.trips("owner", lambda: k.get_task(tid))
        self.assertEqual(n, 2)
        with db.count_round_trips() as counted, self.as_system():
            k.get_task(tid)
        self.assertEqual(counted["round_trips"], 1)

    def test_visibility_is_not_per_row_work(self):
        with self.as_system():
            for i in range(30):
                k.add_task(f"bulk {i}", board="alpha")
        self.trips("editor", lambda: k.list_tasks(board="alpha"))
        small, _ = self.trips("editor", lambda: k.list_tasks(board="alpha", lane="owner"))
        big, rows = self.trips("editor", lambda: k.list_tasks(board="alpha"))
        self.assertGreater(len(rows), 30)
        self.assertEqual(small, big)


if __name__ == "__main__":
    unittest.main()
