#!/usr/bin/env python3
"""Stdlib-only tests for the kanban hardening: leases, pause, redaction,
op_id idempotency, v0->v1 migration, and claim atomicity under threads.

Run: python3 -m unittest -v test_kanban
Each test gets its own throwaway Postgres schema (see tests/helpers.py).
"""

import json
import os
import subprocess
import sys
import threading
import time
import unittest
from unittest import mock

from agent_kanban import core as k
from tests.helpers import HANG_GUARD_SECS, TempDBTestCase


class TestClaimAtomicity(TempDBTestCase):
    def test_concurrent_claim_exactly_one_wins(self):
        t = k.add_task("race task")
        results = []
        lock = threading.Lock()

        def worker(name):
            try:
                r = k.claim(name, t["id"])
                with lock:
                    results.append((name, "ok" if r else "none"))
            except ValueError:
                with lock:
                    results.append((name, "error"))

        threads = [threading.Thread(target=worker, args=(f"W{i}",)) for i in range(12)]
        for th in threads:
            th.start()
        for th in threads:
            th.join()

        winners = [r for r in results if r[1] == "ok"]
        self.assertEqual(len(winners), 1, f"expected exactly one winner, got {results}")
        final = k.get_task(t["id"])
        self.assertEqual(final["status"], "claimed")
        self.assertEqual(final["assignee"], winners[0][0])
        # everyone else got either "error" (ValueError: already claimed) or "none"
        losers = [r for r in results if r[1] != "ok"]
        self.assertEqual(len(losers), 11)


class TestSchemaAndTx(TempDBTestCase):
    def test_fresh_db_at_latest_schema(self):
        k.list_tasks()  # trigger schema creation
        with k._session(write=False) as c:
            version = c.execute("SELECT MAX(version) AS v FROM schema_version").fetchone()["v"]
        self.assertEqual(version, k.LATEST_SCHEMA)

    def test_same_op_id_concurrent_single_effect(self):
        results = []
        lock = threading.Lock()

        def worker():
            r = k.add_task("x", op_id="dup-1")
            with lock:
                results.append(r["id"])

        threads = [threading.Thread(target=worker) for _ in range(8)]
        for th in threads:
            th.start()
        for th in threads:
            th.join()

        self.assertEqual(len(set(results)), 1)
        self.assertEqual(len(k.list_tasks(include_closed=True)), 1)

    def test_error_inside_session_rolls_back_everything(self):
        t = k.add_task("rollback raw")
        with self.assertRaises(RuntimeError):
            with k._session(write=True) as c:
                c.execute("UPDATE tasks SET title=%s WHERE id=%s", ("changed", t["id"]))
                raise RuntimeError("boom")
        self.assertEqual(k.get_task(t["id"])["title"], "rollback raw")

    def test_error_midway_rolls_back(self):
        t = k.add_task("rollback me")
        k.claim("W1", t["id"])
        with mock.patch.object(k, "_touch_stmts", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                k.update(t["id"], "W1", status="in_progress", note="n")
        after = k.get_task(t["id"])
        self.assertEqual(after["status"], "claimed")
        kinds = [e["kind"] for e in after["events"]]
        self.assertNotIn("status:in_progress", kinds)

    def test_get_task_events_limit(self):
        t = k.add_task("many events")
        for i in range(40):
            k.update(t["id"], "W1", note=f"n{i}")
        self.assertEqual(len(k.get_task(t["id"])["events"]), 30)
        self.assertEqual(len(k.get_task(t["id"], events_limit=100)["events"]), 41)


class TestClaimRules(TempDBTestCase):
    def _set_status(self, task_id, status, assignee="", paused_until=None):
        with k._session(write=True) as c:
            c.execute(
                "UPDATE tasks SET status=%s, assignee=%s, paused_until=%s WHERE id=%s",
                (status, assignee, paused_until, task_id),
            )

    def test_b2_claim_done_task_rejected(self):
        t = k.add_task("owner task", lane="owner")
        self._set_status(t["id"], "done")
        with self.assertRaises(ValueError) as ctx:
            k.claim("W1", t["id"])
        self.assertIn("only todo tasks can be claimed", str(ctx.exception))
        self.assertEqual(k.get_task(t["id"])["status"], "done")

    def test_claim_rejected_for_non_todo(self):
        for status in ("review", "blocked", "cancelled", "paused"):
            t = k.add_task(f"s {status}")
            # a real paused row always has paused_until; NULL would be reaped to todo
            self._set_status(t["id"], status, paused_until=time.time() + 3600 if status == "paused" else None)
            with self.assertRaises(ValueError, msg=status):
                k.claim("W1", t["id"])
            self.assertEqual(k.get_task(t["id"])["status"], status)

    def test_claim_held_by_other_rejected(self):
        t = k.add_task("held")
        k.claim("W1", t["id"])
        with self.assertRaises(ValueError) as ctx:
            k.claim("W2", t["id"])
        self.assertIn("by W1", str(ctx.exception))

    def test_reclaim_own_in_progress_keeps_status(self):
        clock = self.fake_clock()
        t = k.add_task("reclaim")
        k.claim("W1", t["id"])
        k.update(t["id"], "W1", status="in_progress")
        old_lease = k.get_task(t["id"])["lease_expires_at"]
        clock.advance(1)
        r = k.claim("W1", t["id"])
        self.assertEqual(r["status"], "in_progress")
        self.assertGreater(r["lease_expires_at"], old_lease)
        kinds = [e["kind"] for e in r["events"]]
        self.assertIn("reclaimed", kinds)

    def test_claim_next_skips_owner_lane(self):
        owner_task = k.add_task("owner decision", lane="owner", priority=1)
        worker_task = k.add_task("worker job", lane="worker", priority=3)
        r = k.claim("W1")
        self.assertEqual(r["id"], worker_task["id"])
        r2 = k.claim("W1", lane="owner")
        self.assertEqual(r2["id"], owner_task["id"])

    def test_claim_next_rejects_star_board(self):
        k.add_task("on other board", board="other")
        with self.assertRaises(ValueError):
            k.claim("W1", board="*")
        # claim-by-id still ignores board
        t = k.list_tasks(board="other")[0]
        got = k.claim("W1", t["id"], board="*")
        self.assertEqual(got["id"], t["id"])


class TestLease(TempDBTestCase):
    # Behavior change (lease expiry keeps the assignee): reap() used to
    # demote the task to todo and clear the assignee; it now leaves both
    # alone and only marks the task `stale`, so a different agent needs
    # claim(force=True) to take over. See test_stale.py.
    def test_lease_expiry_keeps_status_and_assignee_marks_stale(self):
        clock = self.fake_clock()
        t = k.add_task("short lease task")
        k.claim("W1", t["id"], lease_secs=1)
        clock.advance(1.3)
        k.reap()
        after = k.get_task(t["id"])
        self.assertEqual(after["status"], "claimed")
        self.assertEqual(after["assignee"], "W1")
        self.assertIsNotNone(after["lease_expires_at"])
        self.assertIsNotNone(after["reaped_at"])
        self.assertTrue(after["stale"])
        kinds = [e["kind"] for e in after["events"]]
        self.assertIn("lease_expired", kinds)

    def test_heartbeat_extends_lease_prevents_reap(self):
        clock = self.fake_clock()
        t = k.add_task("extend lease task")
        k.claim("W1", t["id"], lease_secs=10)
        clock.advance(6)
        k.heartbeat("W1", t["id"], note="still going")
        clock.advance(6)  # 12s since the claim: would have expired w/o the extension (orig lease: 10s)
        k.reap()
        after = k.get_task(t["id"])
        self.assertEqual(after["status"], "claimed")
        self.assertEqual(after["assignee"], "W1")
        self.assertFalse(after["stale"])  # expiry no longer demotes the task; staleness is the observable

    def test_update_by_assignee_extends_lease(self):
        clock = self.fake_clock()
        t = k.add_task("update extends lease")
        k.claim("W1", t["id"], lease_secs=10)
        clock.advance(6)
        k.update(t["id"], "W1", status="in_progress", note="phase 2")
        clock.advance(6)  # 12s since the claim: would have expired w/o the extension (orig lease: 10s)
        k.reap()
        after = k.get_task(t["id"])
        self.assertEqual(after["status"], "in_progress")
        self.assertEqual(after["assignee"], "W1")
        self.assertFalse(after["stale"])

    def test_review_blocked_done_not_reaped(self):
        clock = self.fake_clock()
        for status in ("review", "blocked", "done"):
            t = k.add_task(f"never reap {status}")
            k.claim("W1", t["id"], lease_secs=1)
            k.update(t["id"], "W1", status=status, blocker_kind="decision" if status == "blocked" else None)
            clock.advance(1.2)
            k.reap()
            after = k.get_task(t["id"])
            self.assertEqual(after["status"], status, f"{status} task was reaped")
            self.assertEqual(after["assignee"], "W1")


class TestPause(TempDBTestCase):
    def test_pause_then_reap_returns_to_todo_with_resume_hint(self):
        clock = self.fake_clock()
        t = k.add_task("pausable")
        k.claim("W7", t["id"])
        k.pause(t["id"], "W7", "+1s", note="429 resets soon")
        paused = k.get_task(t["id"])
        self.assertEqual(paused["status"], "paused")
        self.assertEqual(paused["paused_until"], clock() + 1)

        clock.advance(1.3)
        k.reap()
        after = k.get_task(t["id"])
        self.assertEqual(after["status"], "todo")
        self.assertEqual(after["assignee"], "")
        self.assertEqual(after["resume_hint"], "W7")
        msgs = [e["message"] for e in after["events"] if e["kind"] == "resumed_from_pause"]
        self.assertTrue(any("prev_assignee=W7" in m for m in msgs))

    def test_pause_not_reaped_before_paused_until(self):
        t = k.add_task("pausable 2")
        k.claim("W7", t["id"])
        k.pause(t["id"], "W7", "+30m")
        k.reap()
        still = k.get_task(t["id"])
        self.assertEqual(still["status"], "paused")

    def test_paused_null_until_reaped(self):
        # Rows written by old proto code can have status='paused' with
        # paused_until NULL; the reaper must treat NULL as expired.
        t = k.add_task("proto paused")
        k.claim("W7", t["id"])
        with k._session(write=True) as c:
            c.execute(
                "UPDATE tasks SET status='paused', paused_until=NULL, lease_expires_at=NULL WHERE id=%s",
                (t["id"],),
            )
        k.reap()
        after = k.get_task(t["id"])
        self.assertEqual(after["status"], "todo")
        self.assertEqual(after["assignee"], "")

    def test_parse_until_variants(self):
        clock = self.fake_clock(start=1_800_000_000)
        now = clock()
        self.assertEqual(k._parse_until("+30m"), now + 1800)
        self.assertEqual(k._parse_until("+1h"), now + 3600)
        iso_future = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(now + 3600))
        self.assertEqual(k._parse_until(iso_future), now + 3600)
        with self.assertRaises(ValueError):
            k._parse_until("not-a-time")


class TestRedaction(unittest.TestCase):
    """Pure function tests, no DB needed."""

    def test_positive_gitlab_pat(self):
        clean, hit = k.redact("token is glpat-A1b2C3d4E5f6G7h8I9j0")
        self.assertTrue(hit)
        self.assertNotIn("glpat-", clean)
        self.assertIn("[REDACTED:gitlab_pat]", clean)

    def test_positive_github_token(self):
        for prefix in ("ghp_", "gho_", "ghu_", "ghs_", "ghr_"):
            tok = prefix + "A" * 36
            clean, hit = k.redact(f"use {tok} to auth")
            self.assertTrue(hit, prefix)
            self.assertNotIn(tok, clean)

    def test_positive_jwt(self):
        fake_jwt = (
            "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9."
            "eyJzdWIiOiIxMjM0NTY3ODkwIiwibmFtZSI6IkpvaG4ifQ."
            "SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"
        )
        clean, hit = k.redact(f"Authorization token: {fake_jwt}")
        self.assertTrue(hit)
        self.assertNotIn("eyJ", clean)

    def test_positive_bearer_header(self):
        clean, hit = k.redact("curl -H 'Bearer abcdEFGH12345678' https://example.test")
        self.assertTrue(hit)
        self.assertNotIn("abcdEFGH12345678", clean)

    def test_positive_password_field(self):
        clean, hit = k.redact("conn: Server=x;Password=Sup3rSecret!;Database=y")
        self.assertTrue(hit)
        self.assertNotIn("Sup3rSecret!", clean)
        clean2, hit2 = k.redact("password=hunter2 in the .env")
        self.assertTrue(hit2)
        self.assertNotIn("hunter2", clean2)

    def test_positive_aws_key(self):
        clean, hit = k.redact("AKIAABCDEFGHIJKLMNOP is the access key")
        self.assertTrue(hit)
        self.assertNotIn("AKIAABCDEFGHIJKLMNOP", clean)

    def test_positive_private_key(self):
        pem = "-----BEGIN RSA PRIVATE KEY-----\nMIIBOgIBAAJBAK...\n-----END RSA PRIVATE KEY-----"
        clean, hit = k.redact(f"here is the key: {pem}")
        self.assertTrue(hit)
        self.assertNotIn("MIIBOgIBAAJBAK", clean)

    def test_negative_plain_text(self):
        text = "be-app passthrough done, moving to sa-portal composer, MR !1492 green"
        clean, hit = k.redact(text)
        self.assertFalse(hit)
        self.assertEqual(clean, text)

    def test_negative_looks_similar_but_isnt(self):
        text = "the password policy doc explains rotation; see glossary-pat pattern; token type is opaque"
        clean, hit = k.redact(text)
        self.assertFalse(hit)

    def test_empty_and_none(self):
        self.assertEqual(k.redact(""), ("", False))
        self.assertEqual(k.redact(None), (None, False))


class TestRedactionV2(unittest.TestCase):
    """B5: broader secret coverage. All fake tokens are built by string
    concatenation at runtime so secret scanning never sees a real-looking key."""

    def _check(self, kind, token, ctx=None):
        text = (ctx or "key: ") + token
        clean, hit = k.redact(text)
        self.assertTrue(hit, kind)
        self.assertNotIn(token, clean, kind)
        self.assertIn(f"[REDACTED:{kind}]", clean, kind)

    def test_anthropic_key(self):
        self._check("anthropic_key", "sk-" + "ant-" + "api03-" + "a" * 40)

    def test_openai_project_key(self):
        self._check("openai_project_key", "sk-" + "proj-" + "b" * 40)

    def test_openrouter_key(self):
        self._check("openrouter_key", "sk-" + "or-" + "v1-" + "c" * 40)

    def test_openai_key(self):
        self._check("openai_key", "sk-" + "d" * 40)

    def test_anthropic_not_mislabeled_as_openai(self):
        tok = "sk-" + "ant-" + "e" * 40
        clean, hit = k.redact(tok)
        self.assertTrue(hit)
        self.assertIn("[REDACTED:anthropic_key]", clean)
        self.assertNotIn("openai_key", clean)

    def test_google_api_key(self):
        self._check("google_api_key", "AI" + "za" + "f" * 35)

    def test_groq_key(self):
        self._check("groq_key", "gsk_" + "g" * 30)

    def test_huggingface_token(self):
        self._check("huggingface_token", "hf_" + "h" * 30)

    def test_replicate_token(self):
        self._check("replicate_token", "r8_" + "i" * 30)

    def test_xai_key(self):
        self._check("xai_key", "xai-" + "j" * 30)

    def test_perplexity_key(self):
        self._check("perplexity_key", "pplx-" + "k" * 30)

    def test_nvidia_key(self):
        self._check("nvidia_key", "nvapi-" + "l" * 30)

    def test_slack_token(self):
        self._check("slack_token", "xox" + "b-" + "m" * 20)

    def test_slack_webhook(self):
        url = "https://hooks.slack.com/services/" + "T" * 9 + "/" + "B" * 9 + "/" + "n" * 24
        clean, hit = k.redact(f"post to {url}")
        self.assertTrue(hit)
        self.assertNotIn("hooks.slack.com/services/", clean)
        self.assertIn("[REDACTED:slack_webhook]", clean)

    def test_github_pat(self):
        self._check("github_pat", "github_pat_" + "o" * 30)

    def test_gitlab_token(self):
        self._check("gitlab_token", "gl" + "rt-" + "p" * 20)

    def test_stripe_key(self):
        self._check("stripe_key", "sk_" + "live_" + "q" * 24)

    def test_url_credentials(self):
        clean, hit = k.redact("postgres://app:" + "s3cretpass" + "@db:5432/x")
        self.assertTrue(hit)
        self.assertEqual(clean, "postgres://[REDACTED:url_credentials]@db:5432/x")

    def test_secret_assignment(self):
        clean, hit = k.redact("api_key = " + "r" * 32)
        self.assertTrue(hit)
        self.assertIn("[REDACTED:secret_assignment]", clean)

    def test_negatives(self):
        for text in (
            "sk-learn is great",
            "risk-assessment for task-1234567890abcdefghijk",
            "0539ba755e2fe525c0e6b71cbb655bfd15501b05",
            "123e4567-e89b-12d3-a456-426614174000",
            "https://gitlab.com/g/r/-/merge_requests/1492",
            "postgres://localhost:5432/db",
            "AIza" + "short",
            "password reset flow is broken",
            "the token type is opaque",
        ):
            clean, hit = k.redact(text)
            self.assertFalse(hit, text)
            self.assertEqual(clean, text)


class TestRedactionV2Wired(TempDBTestCase):
    def test_update_mr_redacted(self):
        t = k.add_task("mr redact")
        k.claim("W1", t["id"])
        u = k.update(t["id"], "W1", mr="https://oauth2:" + "glpat-" + "x" * 20 + "@gitlab.com/g/r")
        self.assertNotIn("glpat-", u["mrs"])
        self.assertNotIn("oauth2:", u["mrs"])
        kinds = [e["kind"] for e in u["events"]]
        self.assertIn("redacted", kinds)

    def test_add_task_repo_redacted(self):
        t = k.add_task("repo redact", repo="https://oauth2:" + "glpat-" + "y" * 20 + "@gitlab.com/g/r")
        self.assertNotIn("glpat-", t["repo"])
        kinds = [e["kind"] for e in t["events"]]
        self.assertIn("redacted", kinds)


class TestRedactionWiredIntoStorage(TempDBTestCase):
    def test_add_task_redacts_title_and_description(self):
        t = k.add_task("token glpat-ABCDEFGHIJ1234567890", description="Password=hunter2;")
        self.assertNotIn("glpat-", t["title"])
        self.assertNotIn("hunter2", t["description"])
        kinds = [e["kind"] for e in t["events"]]
        self.assertIn("redacted", kinds)

    def test_update_redacts_note_and_report(self):
        t = k.add_task("plain")
        k.claim("W1", t["id"])
        u = k.update(t["id"], "W1", note="Bearer abcdEFGH12345678", report="AKIAABCDEFGHIJKLMNOP leaked")
        self.assertNotIn("abcdEFGH12345678", "".join(e["message"] for e in u["events"]))
        self.assertNotIn("AKIAABCDEFGHIJKLMNOP", u["report"])

    def test_heartbeat_redacts_note(self):
        t = k.add_task("plain2")
        k.claim("W1", t["id"])
        k.heartbeat("W1", t["id"], note="using glpat-ZZZZZZZZZZZZZZZZZZZZ now")
        after = k.get_task(t["id"])
        hb_events = [e for e in after["events"] if e["kind"] == "heartbeat"]
        self.assertTrue(hb_events)
        self.assertNotIn("glpat-", hb_events[0]["message"])


class TestOpIdIdempotency(TempDBTestCase):
    def test_add_task_idempotent(self):
        r1 = k.add_task("idem", op_id="op-add-1")
        r2 = k.add_task("idem but different title", op_id="op-add-1")
        self.assertEqual(r1["id"], r2["id"])
        self.assertEqual(r1["title"], r2["title"])
        self.assertEqual(len(k.list_tasks(include_closed=True)), 1)

    def test_claim_idempotent(self):
        t = k.add_task("claimable")
        r1 = k.claim("W1", t["id"], op_id="op-claim-1")
        r2 = k.claim("W2", t["id"], op_id="op-claim-1")  # different agent, same op_id
        self.assertEqual(r1["assignee"], r2["assignee"])
        self.assertEqual(r1["assignee"], "W1")

    def test_update_idempotent_single_effect(self):
        t = k.add_task("updatable")
        k.claim("W1", t["id"])
        k.update(t["id"], "W1", status="done", report="shipped", op_id="op-upd-1")
        k.update(t["id"], "W1", status="blocked", report="oops", op_id="op-upd-1")
        after = k.get_task(t["id"])
        self.assertEqual(after["status"], "done")
        self.assertEqual(after["report"], "shipped")

    def test_pause_idempotent(self):
        t = k.add_task("pauseidem")
        k.claim("W1", t["id"])
        r1 = k.pause(t["id"], "W1", "+30m", op_id="op-pause-1")
        r2 = k.pause(t["id"], "W1", "+90m", op_id="op-pause-1")
        self.assertEqual(r1["paused_until"], r2["paused_until"])

    def test_op_id_scoped_to_operation(self):
        # op_id is only unique within an operation type: reusing it across
        # different ops must raise, not silently replay the wrong result.
        k.add_task("first", op_id="shared-op")
        with self.assertRaises(ValueError) as cm:
            k.claim("W1", op_id="shared-op")
        self.assertIn("already used by a different operation", str(cm.exception))
        # same op_id + same op type still replays
        r1 = k.add_task("x", op_id="add-again")
        r2 = k.add_task("y", op_id="add-again")
        self.assertEqual(r1["id"], r2["id"])


class TestMCPSmoke(TempDBTestCase):
    """Spawns the MCP stdio server and drives it over stdio, like a real MCP client."""

    def test_initialize_list_and_call(self):
        env = dict(os.environ, KANBAN_DATABASE_URL=self.dbpath)
        proc = subprocess.Popen(
            [sys.executable, "-m", "agent_kanban", "mcp"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )
        try:

            def send(obj):
                proc.stdin.write(json.dumps(obj) + "\n")
                proc.stdin.flush()

            def recv():
                line = proc.stdout.readline()
                if not line:
                    # only touch stderr on the failure path: it's a live pipe to a
                    # still-running server, so reading it unconditionally would block
                    self.fail(f"no response; stderr={proc.stderr.read()}")
                return json.loads(line)

            send({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}})
            init = recv()
            self.assertEqual(init["result"]["serverInfo"]["name"], "kanban")

            send({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
            tl = recv()
            names = {t["name"] for t in tl["result"]["tools"]}
            for expected in (
                "kanban_add",
                "kanban_claim",
                "kanban_update",
                "kanban_pause",
                "kanban_heartbeat",
                "kanban_list",
                "kanban_get",
                "kanban_agents",
            ):
                self.assertIn(expected, names)

            send(
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {"name": "kanban_add", "arguments": {"title": "mcp smoke task"}},
                }
            )
            created = recv()
            payload = json.loads(created["result"]["content"][0]["text"])
            self.assertEqual(payload["title"], "mcp smoke task")

            send(
                {
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "tools/call",
                    "params": {"name": "kanban_claim", "arguments": {"agent": "W1", "id": payload["id"], "full": True}},
                }
            )
            claimed = recv()
            claimed_payload = json.loads(claimed["result"]["content"][0]["text"])
            self.assertEqual(claimed_payload["status"], "claimed")
            self.assertIsNotNone(claimed_payload["lease_expires_at"])
        finally:
            proc.stdin.close()
            proc.terminate()
            proc.wait(timeout=HANG_GUARD_SECS)
            proc.stdout.close()
            proc.stderr.close()


if __name__ == "__main__":
    unittest.main()
