"""identity primitives: users, sessions, API tokens (hash-only storage, expiry, revoke)."""

import hashlib

from agent_kanban import core as k
from agent_kanban.auth import authz, identity, sessions, tokens
from agent_kanban.storage import db
from tests.helpers import TempDBTestCase

ISS = "https://iam.example"


def sha(raw):
    return hashlib.sha256(raw.encode()).hexdigest()


class IdentityBase(TempDBTestCase):
    def setUp(self):
        super().setUp()
        tokens.clear_cache()
        self.addCleanup(tokens.clear_cache)
        k.list_tasks()  # create the schema

    def rows(self, sql, args=None):
        with db.session("auto") as c:
            return [dict(r) for r in c.execute(sql, args).fetchall()]

    def user(self, n="a", **kw):
        u = identity.upsert_user("acme", ISS, f"sub-{n}", f"{n}@example.com", f"User {n}")
        if kw.get("owner"):
            self.rows("UPDATE users SET is_owner=TRUE WHERE id=%s RETURNING id", (u["id"],))
        return u


class TestUsers(IdentityBase):
    def test_create_then_relogin_is_the_same_user(self):
        a = identity.upsert_user("acme", ISS, "s1", "Alice@Example.com", "Alice")
        self.assertFalse(a["is_owner"], "login never grants owner")
        self.assertFalse(a["disabled"])
        self.assertIsNotNone(a["last_login_at"])
        self.fake_clock(a["created_at"] + 100)
        again = identity.upsert_user("acme", ISS, "s1", "Alice@Example.com", "Alice B")
        self.assertEqual(again["id"], a["id"])
        self.assertEqual(again["name"], "Alice B")
        self.assertEqual(again["last_login_at"], a["created_at"] + 100)

    def test_links_existing_user_by_email_case_insensitively_across_providers(self):
        a = identity.upsert_user("acme", ISS, "s1", "alice@example.com", "Alice")
        b = identity.upsert_user("second", "https://id.example.com", "other-sub", "ALICE@example.com", "Alice")
        self.assertEqual(a["id"], b["id"])
        self.assertEqual(len(self.rows("SELECT * FROM auth_identities WHERE user_id=%s", (a["id"],))), 2)
        self.assertEqual(len(self.rows("SELECT id FROM users")), 1)

    def test_identity_link_wins_over_email_and_email_is_not_stolen(self):
        a = identity.upsert_user("acme", ISS, "s1", "a@example.com", "A")
        b = identity.upsert_user("acme", ISS, "s2", "b@example.com", "B")
        # b's IdP now reports a's email: stays b (linked by subject) and a's email is untouched
        b2 = identity.upsert_user("acme", ISS, "s2", "a@example.com", "B")
        self.assertEqual(b2["id"], b["id"])
        self.assertEqual(b2["email"], "b@example.com")
        self.assertEqual(identity.get_user(a["id"])["email"], "a@example.com")

    def test_no_email_makes_separate_users(self):
        a = identity.upsert_user("acme", ISS, "s1", "", "A")
        b = identity.upsert_user("acme", ISS, "s2", None, "B")
        self.assertNotEqual(a["id"], b["id"])

    def test_requires_issuer_and_subject(self):
        with self.assertRaises(ValueError):
            identity.upsert_user("acme", "", "s1", "a@example.com", "A")
        with self.assertRaises(ValueError):
            identity.upsert_user("acme", ISS, "", "a@example.com", "A")

    def test_get_user_and_is_disabled_fail_closed(self):
        u = self.user()
        self.assertEqual(identity.get_user(u["id"])["email"], "a@example.com")
        self.assertIsNone(identity.get_user(999999))
        self.assertFalse(identity.is_disabled(u["id"]))
        identity.set_disabled(u["id"])
        self.assertTrue(identity.is_disabled(u["id"]))
        self.assertTrue(identity.is_disabled(999999), "an unknown user counts as disabled")


class TestSessions(IdentityBase):
    def test_only_the_sha256_is_stored(self):
        u = self.user()
        raw = sessions.create(u["id"])
        self.assertGreaterEqual(len(raw), 43)  # 256 bits urlsafe
        self.assertRegex(raw, r"^[A-Za-z0-9_-]+$")
        rows = self.rows("SELECT * FROM sessions")
        self.assertEqual([r["id_hash"] for r in rows], [sha(raw)])
        self.assertNotIn(raw, " ".join(str(v) for v in rows[0].values()))
        self.assertNotEqual(sessions.create(u["id"]), raw)

    def test_lookup_returns_the_user(self):
        u = self.user("s")
        raw = sessions.create(u["id"])
        got = sessions.lookup(raw)
        self.assertEqual((got["id"], got["email"], got["is_owner"]), (u["id"], "s@example.com", False))
        self.assertIsNone(sessions.lookup(raw + "x"))
        self.assertIsNone(sessions.lookup(""))
        self.assertIsNone(sessions.lookup(None))

    def test_expiry_with_fake_clock(self):
        u = self.user()
        clock = self.fake_clock()
        raw = sessions.create(u["id"], ttl_secs=100)
        clock.advance(99)
        self.assertIsNotNone(sessions.lookup(raw))  # slides to now+100
        clock.advance(99)
        self.assertIsNotNone(sessions.lookup(raw))
        clock.advance(101)
        self.assertIsNone(sessions.lookup(raw))

    def test_expires_without_use(self):
        u = self.user()
        clock = self.fake_clock()
        raw = sessions.create(u["id"], ttl_secs=100)
        clock.advance(100)
        self.assertIsNone(sessions.lookup(raw), "expires_at is exclusive")

    def test_sliding_expiry_writes_at_most_once_a_minute(self):
        u = self.user()
        clock = self.fake_clock()
        raw = sessions.create(u["id"], ttl_secs=1000)
        t0 = clock.t
        clock.advance(30)
        sessions.lookup(raw)
        row = self.rows("SELECT * FROM sessions")[0]
        self.assertEqual((row["last_seen_at"], row["expires_at"]), (t0, t0 + 1000), "no write inside a minute")
        clock.advance(31)
        sessions.lookup(raw)
        row = self.rows("SELECT * FROM sessions")[0]
        self.assertEqual((row["last_seen_at"], row["expires_at"]), (t0 + 61, t0 + 61 + 1000))

    def test_disabled_user_session_is_dead_and_revives_with_enable(self):
        u = self.user()
        raw = sessions.create(u["id"])
        identity.set_disabled(u["id"])
        self.assertIsNone(sessions.lookup(raw))
        identity.set_disabled(u["id"], False)
        self.assertIsNotNone(sessions.lookup(raw))

    def test_delete_and_purge(self):
        u = self.user()
        clock = self.fake_clock()
        gone = sessions.create(u["id"])
        old = sessions.create(u["id"], ttl_secs=10)
        keep = sessions.create(u["id"], ttl_secs=1000)
        self.assertTrue(sessions.delete(gone))
        self.assertFalse(sessions.delete(gone))
        self.assertIsNone(sessions.lookup(gone))
        clock.advance(11)
        self.assertEqual(sessions.purge_expired(), 1)
        self.assertEqual([r["id_hash"] for r in self.rows("SELECT id_hash FROM sessions")], [sha(keep)])
        self.assertIsNone(sessions.lookup(old))

    def test_rejects_bad_ttl(self):
        with self.assertRaises(ValueError):
            sessions.create(self.user()["id"], ttl_secs=0)


class TestTokens(IdentityBase):
    def test_format_and_hash_only_storage(self):
        u = self.user()
        raw, row = tokens.create(u["id"], "laptop")
        self.assertRegex(raw, r"^akt_[A-Za-z0-9_-]{32}$")
        self.assertEqual((row["role"], row["name"], row["user_id"]), ("worker", "laptop", u["id"]))
        self.assertNotIn("token_hash", row)
        stored = self.rows("SELECT * FROM api_tokens")
        self.assertEqual([r["token_hash"] for r in stored], [sha(raw)])
        self.assertNotIn(raw, " ".join(str(v) for v in stored[0].values()))
        self.assertNotIn(raw, repr(tokens.list_for_user(u["id"])))
        self.assertNotIn("token_hash", tokens.list_for_user(u["id"])[0])

    def test_role_argument_is_ignored(self):
        plain = self.user("p")
        for sent in ("owner", "admin", "", None, "Worker", "orchestrator"):
            row = tokens.create(plain["id"], "t", role=sent)[1]
            self.assertEqual(row["role"], "worker", sent)

    def test_validation(self):
        u = self.user()
        clock = self.fake_clock()
        with self.assertRaises(ValueError):
            tokens.create(u["id"], "  ")
        with self.assertRaises(ValueError):
            tokens.create(u["id"], "t", expires_at=clock.t - 1)
        with self.assertRaises(authz.PermissionDenied):
            tokens.create(999999, "t")
        identity.set_disabled(u["id"])
        with self.assertRaises(authz.PermissionDenied):
            tokens.create(u["id"], "t")

    def test_lookup_gives_a_token_principal(self):
        u = self.user("w", owner=True)
        raw, _ = tokens.create(u["id"], "ci", role="orchestrator")
        p = tokens.lookup(raw)
        self.assertEqual(
            p, authz.Principal(user_id=u["id"], kind="token", is_owner=True, token_role="worker", name="User w")
        )
        for bad in (None, "", "akt_" + "x" * 32, raw[:-1] + ("A" if raw[-1] != "A" else "B"), "Bearer " + raw):
            self.assertIsNone(tokens.lookup(bad), bad)

    def test_revoke_invalidates_the_cache_immediately(self):
        u = self.user()
        raw, row = tokens.create(u["id"], "t")
        self.assertIsNotNone(tokens.lookup(raw))
        self.assertIsNotNone(tokens.lookup(raw))  # served from cache
        self.assertTrue(tokens.revoke(row["id"], u["id"]))
        self.assertIsNone(tokens.lookup(raw), "revoke must not wait for the cache TTL")
        self.assertFalse(tokens.revoke(row["id"], u["id"]), "already revoked")
        self.assertIsNotNone(tokens.list_for_user(u["id"])[0]["revoked_at"])

    def test_revoke_authority(self):
        a, b, owner = self.user("a"), self.user("b"), self.user("o", owner=True)
        raw, row = tokens.create(a["id"], "t")
        self.assertFalse(tokens.revoke(row["id"], b["id"]), "someone else's token looks like a missing one")
        self.assertFalse(tokens.revoke(row["id"], owner["id"]), "an owner does not manage another user's tokens")
        self.assertIsNotNone(tokens.lookup(raw))
        self.assertTrue(tokens.revoke(row["id"], a["id"]))
        self.assertIsNone(tokens.lookup(raw))

    def test_expiry_even_while_cached(self):
        u = self.user()
        clock = self.fake_clock()
        raw, _ = tokens.create(u["id"], "t", expires_at=clock.t + 30)
        self.assertIsNotNone(tokens.lookup(raw))
        clock.advance(29)
        self.assertIsNotNone(tokens.lookup(raw))
        clock.advance(2)
        self.assertIsNone(tokens.lookup(raw), "a cached token must not outlive its expires_at")

    def test_cache_ttl_bounds_cross_process_revocation_lag(self):
        u = self.user()
        clock = self.fake_clock()
        raw, row = tokens.create(u["id"], "t")
        self.assertIsNotNone(tokens.lookup(raw))
        # another process revokes (no in-process invalidation)
        self.rows("UPDATE api_tokens SET revoked_at=%s WHERE id=%s RETURNING 1", (clock.t, row["id"]))
        clock.advance(59)
        self.assertIsNotNone(tokens.lookup(raw))
        clock.advance(2)
        self.assertIsNone(tokens.lookup(raw))

    def test_disabled_user_token_is_dead_after_cache_clears(self):
        u = self.user()
        raw, _ = tokens.create(u["id"], "t")
        self.assertIsNotNone(tokens.lookup(raw))
        identity.set_disabled(u["id"])  # in-process disable clears the cache
        self.assertIsNone(tokens.lookup(raw))
        identity.set_disabled(u["id"], False)
        self.assertIsNotNone(tokens.lookup(raw))

    def test_last_used_at_is_written_at_most_once_a_minute(self):
        u = self.user()
        clock = self.fake_clock()
        raw, row = tokens.create(u["id"], "t")
        self.assertIsNone(row["last_used_at"])

        def last_used():
            return self.rows("SELECT last_used_at FROM api_tokens")[0]["last_used_at"]

        t0 = clock.t
        tokens.lookup(raw)
        self.assertEqual(last_used(), t0)
        clock.advance(10)
        tokens.lookup(raw)
        self.assertEqual(last_used(), t0, "cache hit inside a minute: no write")
        clock.advance(55)
        tokens.lookup(raw)
        self.assertEqual(last_used(), t0 + 65)
        # a fresh process (cold cache) also respects the minute
        tokens.clear_cache()
        clock.advance(5)
        tokens.lookup(raw)
        self.assertEqual(last_used(), t0 + 65)

    def test_token_and_session_namespaces_are_separate(self):
        u = self.user()
        raw, _ = tokens.create(u["id"], "t")
        cookie = sessions.create(u["id"])
        self.assertIsNone(tokens.lookup(cookie))
        self.assertIsNone(sessions.lookup(raw))
