"""The super admin: sees how much the server is used and by whom, and never what is in it. Nobody else, an owner and
an API token included, sees every board."""

import json
import os
import re
import unittest

from agent_kanban import core as k
from agent_kanban.auth import authz, identity, sessions, tokens
from agent_kanban.core import usage
from agent_kanban.storage import db
from tests.authz_helpers import AuthzCase
from tests.helpers import WebServer

DAY = 86400


class SuperAdminCase(AuthzCase):
    def setUp(self):
        super().setUp()
        self.addCleanup(os.environ.pop, "KANBAN_AUTH_SUPER_ADMINS", None)
        os.environ["KANBAN_AUTH_SUPER_ADMINS"] = " Outsider@Example.com "
        self.principals["root"] = self.login("outsider")

    def overview(self):
        outcome, out = self.run_as("root", usage.overview)
        self.assertEqual(outcome, "ok", out)
        return out

    def user(self, key, out=None):
        uid = self.users[key]["id"]
        return next(u for u in (out or self.overview())["users"] if u["id"] == uid)


class TestAccess(SuperAdminCase):
    def test_only_the_configured_person_has_it(self):
        self.assertEqual(self.run_as("root", usage.overview)[0], "ok")
        for actor in ("viewer", "admin", "owner", "wtoken", "otoken"):
            self.assertEqual(self.run_as(actor, usage.overview)[0], "hidden", actor)
        self.assertEqual(self.run_as("anonymous", usage.overview)[0], "auth")

    def test_a_token_of_the_super_admin_does_not_have_it(self):
        raw, _ = tokens.create(self.users["outsider"]["id"], "t")
        self.principals["root-token"] = authz.authenticate(authorization=f"Bearer {raw}")
        self.assertEqual(self.run_as("root-token", usage.overview)[0], "hidden")
        self.assertFalse(self.run_as("root-token", authz.me)[1]["super_admin"])

    def test_taking_the_address_off_the_list_takes_it_away(self):
        os.environ["KANBAN_AUTH_SUPER_ADMINS"] = "someone@example.com"
        self.principals["root"] = self.login("outsider")
        self.assertEqual(self.run_as("root", usage.overview)[0], "hidden")

    def test_a_user_without_a_verified_address_never_matches(self):
        os.environ["KANBAN_AUTH_SUPER_ADMINS"] = ",,"
        self.assertFalse(authz.is_super_admin(""))
        self.assertFalse(authz.is_super_admin(None))

    def test_the_address_of_an_older_login_is_not_enough(self):
        """The account keeps an address the provider verified once; this login did not prove it again."""
        raw = sessions.create(self.users["outsider"]["id"])
        self.principals["root"] = authz.authenticate(cookie=f"{authz.SESSION_COOKIE}={raw}")
        self.assertEqual(self.run_as("root", usage.overview)[0], "hidden")

    def test_it_gives_no_access_to_boards(self):
        # the outsider is a member of beta and default, not of alpha
        self.assertEqual(authz.visible_boards(self.principals["root"]), {"beta", "default"})
        self.assertEqual(self.run_as("root", lambda: k.list_tasks(board="alpha"))[1], [])
        me = self.run_as("root", authz.me)[1]
        self.assertEqual((me["super_admin"], set(me["boards"])), (True, {"beta", "default"}))

    def test_bootstrap_admins_do_not_put_a_super_admin_on_every_board(self):
        os.environ["KANBAN_AUTH_BOOTSTRAP_ADMINS"] = "outsider@example.com, viewer@example.com"
        authz.apply_bootstrap(self.users["outsider"])
        with authz.use(self.principals["editor"]):
            k.add_task("x", board="later")
        members = "SELECT board FROM board_members WHERE user_id=%s"
        mine = {r["board"] for r in self.sql(members, (self.users["outsider"]["id"],))}
        self.assertEqual(mine, {"beta", "default"})
        self.assertIn("later", {r["board"] for r in self.sql(members, (self.users["viewer"]["id"],))})


class TestAiAccess(SuperAdminCase):
    def test_only_the_super_admin_gives_and_takes_it(self):
        uid = self.users["editor"]["id"]
        for actor in ("editor", "owner", "otoken"):
            self.assertEqual(self.run_as(actor, lambda: usage.set_ai_access(uid, True))[0], "hidden", actor)
        self.assertFalse(self.user("editor")["ai_access"])
        for enabled in (True, False):
            self.assertEqual(self.run_as("root", lambda: usage.set_ai_access(uid, enabled))[0], "ok")
            self.assertEqual(self.user("editor")["ai_access"], enabled)


class TestOwnerIsAnOrdinaryUser(SuperAdminCase):
    def test_an_owner_sees_only_the_boards_they_belong_to(self):
        self.assertEqual(authz.visible_boards(self.principals["owner"]), {"beta", "default"})
        self.assertEqual(self.run_as("owner", lambda: k.list_tasks(board="alpha"))[1], [])

    def test_becoming_an_owner_joins_the_boards_of_the_installation_not_those_of_customers(self):
        os.environ["KANBAN_AUTH_OWNERS"] = "new@example.com"
        with authz.use(self.principals["editor"]):
            k.add_task("x", board="customer")
        self.sql("DELETE FROM board_members WHERE board IN ('customer', 'default')")  # one was left, one never had any
        new = authz.apply_bootstrap(self.new_user("new"))
        boards = {r["board"] for r in self.sql("SELECT board FROM board_members WHERE user_id=%s", (new["id"],))}
        self.assertEqual(boards, {"default"})

    def test_a_board_the_operator_creates_belongs_to_the_owners(self):
        with self.as_system():
            k.add_task("x", board="ops")
        members = self.sql("SELECT user_id FROM board_members WHERE board='ops'")
        self.assertEqual([m["user_id"] for m in members], [self.users["owner"]["id"]])

    def test_the_upgrade_keeps_an_owner_on_the_boards_that_are_theirs(self):
        import psycopg

        owner, editor = self.users["owner"]["id"], self.users["editor"]["id"]
        self.sql("DELETE FROM board_members")
        self.sql("INSERT INTO boards(name, owner_user_id) VALUES('mine', %s), ('left', %s)", (owner, editor))
        self.sql("INSERT INTO boards(name, owner_user_id) VALUES('shared', NULL)")
        self.sql("INSERT INTO board_members(board, user_id, role) VALUES('shared', %s, 'admin')", (editor,))
        self.sql("DROP TABLE user_activity")
        self.sql("ALTER TABLE sessions DROP COLUMN verified_email")
        with psycopg.connect(self.dbpath, autocommit=True) as c:
            c.execute(dict(db.MIGRATIONS)[35])
        rows = self.sql("SELECT board FROM board_members WHERE user_id=%s", (owner,))
        self.assertEqual({r["board"] for r in rows}, {"alpha", "beta", "default", "mine"})
        known = self.sql("SELECT user_id, agent FROM user_activity ORDER BY user_id")
        self.assertEqual({r["user_id"] for r in known if r["agent"]}, {editor, self.users["admin"]["id"]})


class TestOverview(SuperAdminCase):
    def test_no_board_name_no_title_and_no_content(self):
        with authz.use(self.principals["editor"]):
            k.add_task("SECRET-TITLE", description="SECRET-TEXT", board="secret-board", repo="secret-repo")
        text = json.dumps(self.overview()).lower()
        for word in ("secret", "alpha", "beta seed"):
            self.assertNotIn(word, text)

    def test_counts_of_people(self):
        clock = self.fake_clock()
        self.sql("UPDATE users SET created_at=%s, last_login_at=%s", (clock.t - 40 * DAY, clock.t - 40 * DAY))
        self.sql("DELETE FROM user_activity")
        identity.invite_user("waiting@example.com")
        self.new_user("fresh")
        out = self.overview()
        self.assertEqual(out["people"]["total"], 6, "without the invited and the disabled one")
        self.assertEqual(out["people"]["invited"], 1)
        self.assertEqual(out["people"]["disabled"], 1)
        self.assertEqual((out["people"]["new_7d"], out["people"]["new_30d"]), (1, 1))
        waiting = next(u for u in out["users"] if u["email"] == "waiting@example.com")
        self.assertEqual((waiting["status"], waiting["last_active"]), ("invited", None))
        self.assertEqual(self.user("ghost", out)["status"], "disabled")

    def test_active_people_by_day(self):
        clock = self.fake_clock()
        self.sql("DELETE FROM user_activity")
        self.sql("UPDATE users SET last_login_at=NULL WHERE id=%s", (self.users["viewer"]["id"],))

        def active(key, days_ago):
            day = identity.utc_day(clock.t - days_ago * DAY)
            self.sql("INSERT INTO user_activity(day, user_id) VALUES(%s,%s)", (day, self.users[key]["id"]))

        for key, days_ago in (("admin", 0), ("admin", 1), ("editor", 6), ("viewer", 7), ("owner", 29), ("ghost", 30)):
            active(key, days_ago)
        out = self.overview()
        people = out["people"]
        self.assertEqual((people["active_today"], people["active_7d"], people["active_30d"]), (1, 2, 4))
        self.assertEqual((people["active_prev_7d"], people["active_prev_30d"]), (1, 1))
        self.assertEqual(len(out["daily"]), 30)
        self.assertEqual(out["daily"][-1], {"day": identity.utc_day(clock.t), "active": 1})
        self.assertEqual(sum(d["active"] for d in out["daily"]), 5)
        self.assertEqual(self.user("admin", out)["last_active"], identity.utc_day(clock.t))
        self.assertEqual(self.user("outsider", out)["last_active"], None)
        self.assertEqual(out["users"][0]["id"], self.users["admin"]["id"], "the most recent first")

    def test_numbers_of_a_person(self):
        with authz.use(self.principals["editor"]):
            open_id = k.add_task("one", board="alpha")["id"]
            done = k.add_task("two", board="alpha")["id"]
            k.update(done, "MAIN", status="done")
        self.assertTrue(open_id)
        row = self.user("editor")
        self.assertEqual((row["boards"], row["open_tasks"], row["agents"]), (3, 1, True))
        self.assertFalse(self.user("viewer")["agents"])
        self.assertEqual(self.overview()["work"]["tasks_new_7d"], 4)

    def test_agents_that_signed_in_through_the_browser_count_after_their_token_is_gone(self):
        clock = self.fake_clock()
        self.sql("UPDATE api_tokens SET last_used_at=NULL")
        self.sql("DELETE FROM user_activity")
        tokens.clear_cache()
        tokens.lookup(self.bearers["wtoken"])
        self.sql("DELETE FROM api_tokens")  # what oauth.purge_expired() does to a short-lived one after a day
        clock.advance(3 * DAY)
        self.assertEqual((self.overview()["work"]["agent_users_30d"], self.user("editor")["agents"]), (1, True))
        clock.advance(30 * DAY)
        self.assertEqual((self.overview()["work"]["agent_users_30d"], self.user("editor")["agents"]), (0, False))

    def test_a_day_with_a_page_open_and_an_agent_is_one_day_with_an_agent(self):
        self.sql("DELETE FROM user_activity")
        self.sql("UPDATE api_tokens SET last_used_at=NULL")
        tokens.clear_cache()
        sessions.create(self.users["editor"]["id"])
        tokens.lookup(self.bearers["wtoken"])
        sessions.create(self.users["editor"]["id"])
        self.assertEqual([r["agent"] for r in self.sql("SELECT agent FROM user_activity")], [True])

    def test_one_round_trip(self):
        with authz.use(self.principals["root"]), db.count_round_trips() as n:
            usage.overview()
        self.assertEqual(n["round_trips"], 1)

    def test_a_long_list_says_that_it_was_cut(self):
        self.addCleanup(setattr, usage, "USERS_MAX", usage.USERS_MAX)
        usage.USERS_MAX = 2
        out = self.overview()
        self.assertEqual((len(out["users"]), out["users_total"]), (2, 6))


class TestActivity(SuperAdminCase):
    def days(self, key):
        rows = self.sql("SELECT day FROM user_activity WHERE user_id=%s ORDER BY day", (self.users[key]["id"],))
        return [r["day"] for r in rows]

    def test_the_page_and_the_agents_both_count_once_a_day(self):
        clock = self.fake_clock()
        self.sql("DELETE FROM user_activity")
        raw = sessions.create(self.users["viewer"]["id"])
        first = identity.utc_day(clock.t)
        self.assertEqual(self.days("viewer"), [first], "signing in is activity")
        clock.advance(120)
        sessions.lookup(raw)
        self.assertEqual(self.days("viewer"), [first])
        clock.advance(DAY)
        sessions.lookup(raw)
        tokens.clear_cache()
        tokens.lookup(self.bearers["wtoken"])
        second = identity.utc_day(clock.t)
        self.assertEqual((self.days("viewer"), self.days("editor")), ([first, second], [second]))
        clock.advance(DAY)
        tokens.lookup(self.bearers["wtoken"])
        self.assertEqual(self.days("editor")[-1], identity.utc_day(clock.t))

    def test_old_days_are_forgotten(self):
        clock = self.fake_clock()
        self.sql("DELETE FROM user_activity")
        for days_ago in (0, 399, 401):
            day = identity.utc_day(clock.t - days_ago * DAY)
            self.sql("INSERT INTO user_activity(day, user_id) VALUES(%s,%s)", (day, self.users["admin"]["id"]))
        self.assertEqual(identity.purge_activity(), 1)
        self.assertEqual(len(self.days("admin")), 2)


class TestRoute(SuperAdminCase):
    def test_everybody_else_gets_what_a_missing_page_gives(self):
        with WebServer() as web:

            def get(path, name):
                return web.request("GET", path, headers={"Cookie": self.cookies[name]})

            status, headers, out = get("/api/admin/usage", "outsider")
            self.assertEqual((status, out["people"]["total"]), (200, 5))
            self.assertRegex({key.lower(): v for key, v in dict(headers).items()}["cache-control"], "no-store|no-cache")
            for name in ("viewer", "admin", "owner"):
                missing = get("/api/no-such-thing", name)
                self.assertEqual(get("/api/admin/usage", name)[::2], missing[::2], name)
            self.assertEqual(web.request("GET", "/api/admin/usage")[0], 401)
            self.assertEqual(web.request("POST", "/api/admin/usage", {}, {"Cookie": self.cookies["outsider"]})[0], 404)

    def test_the_privacy_page_says_what_a_super_admin_sees(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(root, "src/agent_kanban/server/static/privacy.html"), encoding="utf-8") as f:
            text = re.sub(r"\s+", " ", f.read())
        self.assertIn("never board names, task titles or content", text)


if __name__ == "__main__":
    unittest.main()
