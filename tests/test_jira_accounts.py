"""integrations.jira_accounts — encrypted per-user Jira tokens with a locked, rotation-safe refresh."""

import base64
import json
import os
import threading
import time
import unittest

from agent_kanban import config
from agent_kanban.auth import secretbox
from agent_kanban.integrations import jira
from agent_kanban.integrations import jira_accounts as ja
from tests.authz_helpers import AuthzCase

CLOUD_A = "11111111-2222-3333-4444-555555555555"
CLOUD_B = "99999999-8888-7777-6666-555555555555"
SITE_A = {"cloud_id": CLOUD_A, "url": "https://acme.atlassian.net", "name": "acme", "scopes": []}
SITE_B = {"cloud_id": CLOUD_B, "url": "https://other.atlassian.net", "name": "other", "scopes": []}
JIRA_ENV = ("KANBAN_ENCRYPTION_KEYS", "KANBAN_JIRA_CLIENT_ID", "KANBAN_JIRA_CLIENT_SECRET", "KANBAN_PUBLIC_URL")

try:
    secretbox._aesgcm()
    HAVE_CRYPTO = True
except secretbox.SecretboxError:
    HAVE_CRYPTO = False


def fake_at(tag):
    return "at_" + tag + "x" * 32


def fake_rt(tag):
    return "rt_" + tag + "y" * 32


class FakeAtlassian:
    """Token endpoint with rotating refresh tokens: each works once, reuse -> 403 invalid_grant."""

    def __init__(self, latency=0.0):
        self.lock = threading.Lock()
        self.latency = latency
        self.valid = set()
        self.refresh_calls = 0
        self.invalid = 0
        self.revoked = []
        self.n = 0
        self.fail_status = None

    def mint(self):
        self.n += 1
        rt = fake_rt(str(self.n))
        self.valid.add(rt)
        return rt

    def __call__(self, method, url, headers, body):
        data = json.loads(body) if body else {}
        if url == jira.REVOKE_URL:
            self.revoked.append(data.get("token"))
            return 200, {}, b""
        assert url == jira.TOKEN_URL, url
        time.sleep(self.latency)
        with self.lock:
            self.refresh_calls += 1
            if self.fail_status:
                return self.fail_status, {}, b"{}"
            rt = data.get("refresh_token")
            if rt not in self.valid:
                self.invalid += 1
                return 403, {}, json.dumps({"error": "invalid_grant"}).encode()
            self.valid.discard(rt)
            out = {"access_token": fake_at(str(self.n)), "refresh_token": self.mint(), "expires_in": 3600}
            return 200, {}, json.dumps(out).encode()


def no_http(*_a, **_k):
    raise AssertionError("no Atlassian call expected")


@unittest.skipUnless(HAVE_CRYPTO, "cryptography not installed")
class JiraAccountsCase(AuthzCase):
    def setUp(self):
        super().setUp()
        saved = {v: os.environ.get(v) for v in JIRA_ENV}

        def restore():
            for var, old in saved.items():
                if old is None:
                    os.environ.pop(var, None)
                else:
                    os.environ[var] = old
            config._reset_cache()

        self.addCleanup(restore)
        os.environ["KANBAN_ENCRYPTION_KEYS"] = "k1:" + base64.urlsafe_b64encode(b"\x01" * 32).decode()
        os.environ["KANBAN_JIRA_CLIENT_ID"] = "cid"
        os.environ["KANBAN_JIRA_CLIENT_SECRET"] = "cs_" + "s" * 16
        os.environ["KANBAN_PUBLIC_URL"] = "https://kanban.example.com"
        config._reset_cache()
        self.fake = FakeAtlassian()
        self.uid = self.users["editor"]["id"]

    def connect(self, uid=None, sites=(SITE_A,)):
        rt = self.fake.mint()
        at = fake_at("0")
        ja.save_from_exchange(
            uid or self.uid, {"access_token": at, "refresh_token": rt, "expires_in": 3600}, list(sites)
        )
        return at, rt

    def row(self, uid=None):
        rows = self.sql("SELECT * FROM jira_accounts WHERE user_id=%s", (uid or self.uid,))
        return rows[0] if rows else None

    def expire(self, uid=None):
        self.sql("UPDATE jira_accounts SET access_expires_at=%s WHERE user_id=%s", (time.time() - 1, uid or self.uid))


class TestSave(JiraAccountsCase):
    def test_single_site_is_ok_and_row_holds_no_plaintext(self):
        at, rt = self.connect()
        row = self.row()
        self.assertEqual(
            (row["status"], row["cloud_id"], row["site_url"]), ("ok", CLOUD_A, "https://acme.atlassian.net")
        )
        self.assertTrue(row["access_ct"].startswith("v1:k1:"))
        self.assertTrue(row["refresh_ct"].startswith("v1:k1:"))
        dump = json.dumps(row, default=str)
        self.assertNotIn(at, dump)
        self.assertNotIn(rt, dump)
        self.assertEqual(
            ja.status(self.uid), {"connected": True, "status": "ok", "site_url": "https://acme.atlassian.net"}
        )

    def test_status_without_account(self):
        self.assertEqual(ja.status(self.uid), {"connected": False, "status": None, "site_url": None})

    def test_blob_is_bound_to_its_user(self):
        self.connect()
        with self.assertRaises(secretbox.SecretboxError):
            secretbox.open_(self.row()["refresh_ct"], f"jira:{self.uid + 1}:refresh")

    def test_several_sites_need_a_pick(self):
        self.connect(sites=(SITE_A, SITE_B))
        st = ja.status(self.uid)
        self.assertEqual((st["connected"], st["status"]), (False, "pick_site"))
        self.assertEqual([s["cloud_id"] for s in st["sites"]], [CLOUD_A, CLOUD_B])
        self.assertIsNone(ja.access_token(self.uid, http=no_http))
        with self.assertRaises(ValueError):
            ja.pick_site(self.uid, "22222222-2222-3333-4444-555555555555")
        with self.assertRaises(ValueError):
            ja.pick_site(self.uid, "not-a-uuid")
        st = ja.pick_site(self.uid, CLOUD_B)
        self.assertEqual(st, {"connected": True, "status": "ok", "site_url": "https://other.atlassian.net"})
        self.assertEqual(self.row()["cloud_id"], CLOUD_B)
        self.assertIsNone(self.row()["sites"])

    def test_pick_site_without_account(self):
        with self.assertRaises(LookupError):
            ja.pick_site(self.uid, CLOUD_A)

    def test_no_site_rejected(self):
        with self.assertRaises(ValueError):
            ja.save_from_exchange(self.uid, {"access_token": fake_at("1"), "refresh_token": fake_rt("1")}, [])
        self.assertIsNone(self.row())

    def test_reconnect_requeues_waiting_user_rows(self):
        tid = self.fresh_task()
        other = self.fresh_task()
        for task, owner in ((tid, self.uid), (other, self.users["admin"]["id"])):
            self.sql(
                "INSERT INTO jira_sync(task_id, issue_key, pending, pending_user_id, state, attempts, "
                "last_error_code, updated_at) VALUES(%s,'PROJ-1','done',%s,'waiting_user',3,'no_account',%s)",
                (task, owner, time.time()),
            )
        self.connect()
        mine = self.sql("SELECT * FROM jira_sync WHERE task_id=%s", (tid,))[0]
        self.assertEqual((mine["state"], mine["attempts"], mine["last_error_code"]), ("queued", 0, ""))
        self.assertLessEqual(mine["next_at"], time.time())
        theirs = self.sql("SELECT state FROM jira_sync WHERE task_id=%s", (other,))[0]
        self.assertEqual(theirs["state"], "waiting_user")


class TestAccessToken(JiraAccountsCase):
    def test_fresh_token_needs_no_call(self):
        at, _ = self.connect()
        self.assertEqual(ja.access_token(self.uid, http=no_http), (at, CLOUD_A))

    def test_expired_token_refreshes_and_rotates(self):
        _, rt = self.connect()
        old_ct = self.row()["refresh_ct"]
        self.expire()
        token, cloud = ja.access_token(self.uid, http=self.fake)
        self.assertEqual(cloud, CLOUD_A)
        self.assertEqual(self.fake.refresh_calls, 1)
        row = self.row()
        self.assertNotEqual(row["refresh_ct"], old_ct)
        self.assertGreater(row["access_expires_at"], time.time() + 3000)
        self.assertNotIn(token, json.dumps(row, default=str))
        self.assertEqual(ja.access_token(self.uid, http=no_http), (token, CLOUD_A))

    def test_eight_threads_refresh_once(self):
        self.fake.latency = 0.3
        self.connect()
        self.expire()
        results, errors, barrier = [], [], threading.Barrier(8)

        def worker():
            barrier.wait()
            try:
                results.append(ja.access_token(self.uid, http=self.fake))
            except Exception as e:  # surfaced below
                errors.append(e)

        threads = [threading.Thread(target=worker) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        self.assertEqual(self.fake.refresh_calls, 1)
        self.assertEqual(self.fake.invalid, 0)
        self.assertEqual(len(results), 8)
        self.assertEqual(len(set(results)), 1)
        self.assertIsNotNone(results[0])
        self.assertEqual(self.row()["status"], "ok")

    def test_invalid_grant_marks_needs_reconnect(self):
        self.connect()
        self.fake.valid.clear()  # the stored refresh token is dead at Atlassian
        self.expire()
        self.assertIsNone(ja.access_token(self.uid, http=self.fake))
        row = self.row()
        self.assertEqual((row["status"], row["last_error_code"]), ("needs_reconnect", "invalid_grant"))
        self.assertEqual(ja.status(self.uid)["connected"], False)
        self.assertIsNone(ja.access_token(self.uid, http=no_http))

    def test_stale_loser_does_not_flip(self):
        self.connect()
        stale_ct = self.row()["refresh_ct"]
        self.expire()
        self.assertIsNotNone(ja.access_token(self.uid, http=self.fake))  # the winner rotates the pair
        sql, args = ja.mark_needs_reconnect_stmt(self.uid, stale_ct)
        self.sql(sql, args)  # a loser that used the old refresh token
        self.assertEqual(self.row()["status"], "ok")

    def test_transient_failure_raises_and_keeps_account(self):
        self.connect()
        self.expire()
        self.fake.fail_status = 503
        with self.assertRaises(jira.JiraError) as cm:
            ja.access_token(self.uid, http=self.fake)
        self.assertEqual(cm.exception.code, "http_503")
        row = self.row()
        self.assertEqual((row["status"], row["last_error_code"]), ("ok", "http_503"))

    def test_disabled_user_gets_none(self):
        ghost = self.users["ghost"]["id"]
        self.connect(uid=ghost)
        self.assertIsNone(ja.access_token(ghost, http=no_http))

    def test_no_account_or_encryption_off_gets_none(self):
        self.assertIsNone(ja.access_token(self.uid, http=no_http))
        self.connect()
        os.environ.pop("KANBAN_ENCRYPTION_KEYS")
        config._reset_cache()
        self.assertIsNone(ja.access_token(self.uid, http=no_http))


class TestDisconnect(JiraAccountsCase):
    def test_disconnect_revokes_and_deletes(self):
        _, rt = self.connect()
        self.assertTrue(ja.disconnect(self.uid, http=self.fake))
        self.assertEqual(self.fake.revoked, [rt])
        self.assertIsNone(self.row())
        self.assertFalse(ja.disconnect(self.uid, http=self.fake))

    def test_disconnect_deletes_even_when_revoke_fails(self):
        self.connect()

        def down(*_a):
            raise OSError("down")

        self.assertTrue(ja.disconnect(self.uid, http=down))
        self.assertIsNone(self.row())


if __name__ == "__main__":
    unittest.main()
