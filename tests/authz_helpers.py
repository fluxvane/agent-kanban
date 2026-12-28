"""Fixture for the authorization tests: one database with five users, tokens, two boards and the same
task set for everybody, switched to KANBAN_AUTH=required after the (SYSTEM) setup.

Actors (name -> principal):

    viewer / editor / admin / outsider / owner / wtoken / otoken
        signed in; all equal (login is enough, tokens included)
    anonymous / revoked   no principal
    disabled              principal of a user who was then disabled
"""

import os

from agent_kanban import core as k
from agent_kanban.auth import authz, identity, sessions, tokens
from agent_kanban.storage import db
from tests.helpers import TempDBTestCase

ISS = "https://iam.example"
ENV_VARS = (
    "KANBAN_AUTH",
    "KANBAN_AUTH_OWNERS",
    "KANBAN_AUTH_BOARD_CREATORS",
    "KANBAN_AUTH_BOOTSTRAP_ADMINS",
)
ACTORS = (
    "viewer",
    "editor",
    "admin",
    "outsider",
    "owner",
    "wtoken",
    "otoken",
    "anonymous",
    "revoked",
    "disabled",
)
NO_PRINCIPAL = ("anonymous", "revoked")
HIDDEN = ("disabled",)
SIGNED_IN = ("viewer", "editor", "admin", "outsider", "owner", "wtoken", "otoken")
READERS = SIGNED_IN
WRITERS = SIGNED_IN


class AuthzCase(TempDBTestCase):
    def setUp(self):
        super().setUp()
        self._saved_env = {v: os.environ.pop(v, None) for v in ENV_VARS}
        self.addCleanup(self._restore_env)
        authz.reset()
        tokens.clear_cache()
        self.addCleanup(authz.reset)
        self.addCleanup(tokens.clear_cache)
        k.list_tasks()  # create the schema
        self.build_world()
        os.environ["KANBAN_AUTH"] = "required"

    def _restore_env(self):
        for var, old in self._saved_env.items():
            if old is None:
                os.environ.pop(var, None)
            else:
                os.environ[var] = old

    # -- raw SQL for fixtures ---------------------------------------------------------------
    def sql(self, q, args=None):
        with db.session("write") as c:
            cur = c.execute(q, args)
            return [dict(r) for r in cur.fetchall()] if cur.description else []

    def new_user(self, key, role=None, board="alpha", owner=False):
        u = identity.upsert_user("acme", ISS, f"sub-{key}", f"{key}@example.com", key.title())
        if owner:
            self.sql("UPDATE users SET is_owner=TRUE WHERE id=%s", (u["id"],))
            u["is_owner"] = True
        if role:
            self.sql("INSERT INTO board_members(board, user_id, role) VALUES(%s,%s,%s)", (board, u["id"], role))
        return u

    def make_member(self, user, *board_names, role="admin"):
        """Per-user scope: membership is what makes a board visible (the invite screen's rows)."""
        for bname in board_names:
            self.sql(
                "INSERT INTO board_members(board, user_id, role) VALUES(%s,%s,%s) ON CONFLICT DO NOTHING",
                (bname, user["id"], role),
            )

    def cookie(self, user):
        return f"{authz.SESSION_COOKIE}={sessions.create(user['id'], verified_email=user['email'])}"

    def build_world(self):
        with authz.use(authz.system()):
            k.add_task("alpha seed", board="alpha")
            k.add_task("beta seed", board="beta")
        self.users = {
            "viewer": self.new_user("viewer", "viewer"),
            "editor": self.new_user("editor", "editor"),
            "admin": self.new_user("admin", "admin"),
            "outsider": self.new_user("outsider"),
            "owner": self.new_user("owner", owner=True),
            "ghost": self.new_user("ghost", "editor"),
        }
        for u in (self.users["viewer"], self.users["editor"], self.users["ghost"], self.users["admin"]):
            self.make_member(u, "alpha", "beta", "default")
        self.make_member(self.users["outsider"], "beta", "default")
        self.make_member(self.users["owner"], "beta", "default")
        self.cookies = {n: self.cookie(u) for n, u in self.users.items()}
        raw_w, _ = tokens.create(self.users["editor"]["id"], "w", role="worker")
        raw_o, _ = tokens.create(self.users["admin"]["id"], "o", role="orchestrator")
        raw_r, row_r = tokens.create(self.users["editor"]["id"], "r", role="worker")
        tokens.revoke(row_r["id"], self.users["editor"]["id"])
        self.bearers = {"wtoken": raw_w, "otoken": raw_o, "revoked": raw_r}
        self.principals = {
            "viewer": self.login("viewer"),
            "editor": self.login("editor"),
            "admin": self.login("admin"),
            "outsider": self.login("outsider"),
            "owner": self.login("owner"),
            "wtoken": self.bearer("wtoken"),
            "otoken": self.bearer("otoken"),
            "anonymous": None,
            "revoked": self.bearer("revoked"),
            "disabled": self.login("ghost"),
        }
        identity.set_disabled(self.users["ghost"]["id"])  # `disabled` keeps its stale principal
        authz.reset()
        for n in ("wtoken", "otoken", "revoked"):
            assert (self.principals[n] is None) == (n == "revoked"), n

    def login(self, name):
        p = authz.authenticate(cookie=self.cookies[name])
        assert p is not None and p.kind == "user", name
        return p

    def bearer(self, name):
        return authz.authenticate(authorization=f"Bearer {self.bearers[name]}")

    # -- helpers ----------------------------------------------------------------------------
    def as_system(self):
        return authz.use(authz.system())

    def fresh_task(self, lane="worker", board="alpha", claimed_by=None, title="fixture"):
        with self.as_system():
            t = k.add_task(title, lane=lane, board=board)
            if claimed_by:
                k.claim(claimed_by, t["id"])
        return t["id"]

    def run_as(self, actor, fn):
        """(outcome, detail): ok | auth | hidden | denied | error."""
        with authz.use(self.principals[actor]):
            try:
                return "ok", fn()
            except authz.AuthRequired as e:
                return "auth", str(e)
            except authz.PermissionDenied as e:
                return ("hidden" if e.hidden else "denied"), str(e)
            except ValueError as e:
                return "error", str(e)
