"""Docs of a board: revisions, concurrent writers, access, task links, MCP tools and the CLI file round trip."""

import json
import os
import subprocess
import sys
import threading
import unittest
from pathlib import Path

from agent_kanban import core as k
from agent_kanban.auth import authz
from agent_kanban.client import docfiles, remote
from agent_kanban.core import boards
from agent_kanban.core import docs as core_docs
from agent_kanban.storage import gc
from tests.authz_helpers import AuthzCase
from tests.helpers import HANG_GUARD_SECS, McpClient, McpToolError, TempDBTestCase, WebServer

FAKE_TOKEN = "gh" + "p_" + "a" * 36


def rows(sql, args=None):
    c = k.conn()
    try:
        cur = c.execute(sql, args)
        return cur.fetchall() if cur.description else []
    finally:
        c.close()


class TestWrite(TempDBTestCase):
    def test_create_takes_the_title_from_the_first_h1_outside_code(self):
        out = k.write_doc("plan", "W1", body="```\n# not me\n```\n# Real title\r\ntext\n\n\n", kind="plan")
        self.assertEqual((out["title"], out["rev"], out["created"]), ("Real title", 1, True))
        d = k.get_doc("plan")
        self.assertEqual(d["body"], "```\n# not me\n```\n# Real title\ntext\n")
        self.assertEqual((d["kind"], d["status"], d["updated_by"], d["age_days"]), ("plan", "active", "W1", 0))

    def test_replacing_needs_the_revision_that_was_read(self):
        k.write_doc("d", "A", body="one")
        with self.assertRaisesRegex(ValueError, "already exists at rev 1"):
            k.write_doc("d", "B", body="two")
        self.assertEqual(k.write_doc("d", "B", body="two", base_rev=1)["rev"], 2)
        with self.assertRaisesRegex(ValueError, "at rev 2, not 1"):
            k.write_doc("d", "C", body="three", base_rev=1)
        self.assertEqual(k.get_doc("d")["body"], "two\n")
        self.assertEqual(k.get_doc("d", rev=1)["body"], "one\n")
        with self.assertRaisesRegex(ValueError, "no revision 9"):
            k.get_doc("d", rev=9)

    def test_a_stale_base_does_not_overwrite_a_title(self):
        k.write_doc("d", "A", body="same")
        k.write_doc("d", "B", title="By B")
        with self.assertRaisesRegex(ValueError, "at rev 2, not 1"):
            k.write_doc("d", "A", title="By A", body="same", base_rev=1)
        self.assertEqual(k.get_doc("d")["title"], "By B")
        self.assertFalse(k.write_doc("d", "A", title="By B", body="same", base_rev=1)["changed"], "nothing to lose")
        self.assertEqual(k.write_doc("d", "A", title="By A", body="same", base_rev=2)["rev"], 3)

    def test_a_link_is_a_change_but_not_a_revision(self):
        one, two = (k.add_task(t)["id"] for t in "ab")
        k.write_doc("d", "A", body="x", tasks=[one])
        out = k.write_doc("d", "A", tasks=[one, two])
        self.assertEqual((out["changed"], out["rev"], out["linked"]), (True, 1, [two]))
        out = k.write_doc("d", "A", remove_tasks=[one, 999])
        self.assertEqual((out["changed"], out["unlinked"]), (True, [one]))
        out = k.write_doc("d", "A", tasks=[two])
        self.assertFalse(out["changed"])
        self.assertNotIn("linked", out)

    def test_same_text_is_not_a_revision(self):
        k.write_doc("d", "A", body="same")
        out = k.write_doc("d", "B", body="same\n\n")
        self.assertEqual((out["rev"], out["changed"]), (1, False))
        self.assertEqual(k.get_doc("d")["updated_by"], "A")

    def test_edits_apply_together_or_not_at_all(self):
        k.write_doc("d", "A", body="alpha\nbeta\nbeta")
        for edits, msg in (
            ([{"old": "alpha", "new": "x"}, {"old": "nope", "new": "y"}], r"edits\[1\].*not in the latest"),
            ([{"old": "alpha", "new": "x"}, {"old": "beta", "new": "y"}], r"edits\[1\].*occurs 2 times"),
            ([{"old": "", "new": "y"}], "old not empty"),
            ([], "non-empty list"),
        ):
            with self.subTest(msg=msg), self.assertRaisesRegex(ValueError, msg):
                k.write_doc("d", "B", edits=edits)
        self.assertEqual(k.get_doc("d")["body"], "alpha\nbeta\nbeta\n")
        k.write_doc("d", "B", edits=[{"old": "alpha", "new": "x"}, {"old": "x\nbeta", "new": "y"}])
        self.assertEqual(k.get_doc("d")["body"], "y\nbeta\n")

    def test_edits_and_append_do_not_create_a_mistyped_slug(self):
        for kw in ({"append": "x"}, {"edits": [{"old": "a", "new": "b"}]}, {"status": "archived"}):
            with self.subTest(kw=kw), self.assertRaisesRegex(ValueError, "'tpyo' not found"):
                k.write_doc("tpyo", "A", **kw)

    def test_bad_input(self):
        for args, kw, msg in (
            (("../etc", "A"), {"body": "x"}, "slug must be"),
            (("Bad", "A"), {"body": "x"}, "slug must be"),
            (("d\n", "A"), {"body": "x"}, "slug must be"),
            (("d", ""), {"body": "x"}, "agent is required"),
            (("d", "A"), {"body": "x", "append": "y"}, "one of body"),
            (("d", "A"), {}, "nothing to change"),
            (("d", "A"), {"body": "x", "kind": "epic"}, "kind must be one of"),
            (("d", "A"), {"body": "x" * (core_docs.BODY_MAX_BYTES + 1)}, "too long"),
            (("d", "A"), {"body": "x", "board": "*"}, "one board"),
        ):
            with self.subTest(msg=msg, args=args), self.assertRaisesRegex(ValueError, msg):
                k.write_doc(*args, **kw)

    def test_secrets_are_removed_and_their_lines_reported(self):
        out = k.write_doc("d", "A", body=f"ok\ntoken {FAKE_TOKEN}\nok", summary=f"has {FAKE_TOKEN}")
        self.assertEqual(out["redacted_lines"], [2])
        out = k.write_doc("d", "A", append=f"later {FAKE_TOKEN}")
        self.assertEqual(out["redacted_lines"], [5], "the line redacted earlier is not reported again")
        stored = json.dumps([dict(r) for r in rows("SELECT body, summary FROM doc_revisions")])
        self.assertNotIn(FAKE_TOKEN, stored)

    def test_a_secret_split_over_two_edits_is_still_removed(self):
        k.write_doc("d", "A", body="AAA BBB")
        half = len(FAKE_TOKEN) // 2
        k.write_doc(
            "d", "A", edits=[{"old": "AAA ", "new": FAKE_TOKEN[:half]}, {"old": "BBB", "new": FAKE_TOKEN[half:]}]
        )
        self.assertNotIn(FAKE_TOKEN, k.get_doc("d")["body"])

    def test_repetitive_text_is_stored(self):
        """The redaction patterns were quadratic on such text: it took minutes to hours and blocked the process."""
        for i, unit in enumerate(("_", "eyJ", "-----BEGIN PRIVATE KEY-----")):
            with self.subTest(unit=unit):
                self.assertEqual(k.write_doc(f"d{i}", "A", body=unit * (200_000 // len(unit)))["rev"], 1)

    def test_op_id_replays_one_append(self):
        k.write_doc("log", "A", body="start")
        first = k.write_doc("log", "A", append="once", op_id="op1")
        self.assertEqual(k.write_doc("log", "A", append="once", op_id="op1"), first)
        self.assertEqual(k.get_doc("log")["body"], "start\n\nonce\n")

    def test_superseded(self):
        k.write_doc("old", "A", body="x")
        k.write_doc("new", "A", body="y")
        with self.assertRaisesRegex(ValueError, "needs superseded_by"):
            k.write_doc("old", "A", status="superseded")
        with self.assertRaisesRegex(ValueError, "'gone' not found"):
            k.write_doc("old", "A", superseded_by="gone")
        k.write_doc("old", "A", superseded_by="new")
        self.assertEqual([d["slug"] for d in k.list_docs()["docs"]], ["new"])
        self.assertEqual(k.list_docs(status="all")["total"], 2)
        d = k.get_doc("old")
        self.assertIn("'new'", d["notice"])
        self.assertEqual(next(iter(d)), "notice", "an agent reads the notice before the text")
        with self.assertRaisesRegex(ValueError, "superseded itself"):
            k.write_doc("new", "A", superseded_by="old")
        k.write_doc("old", "A", status="active")
        self.assertIsNone(k.get_doc("old")["superseded_by"])

    def test_parallel_writers_lose_nothing(self):
        k.write_doc("log", "A", body="start")
        n, gate, errors = 6, threading.Barrier(6), []

        def run(i):
            try:
                gate.wait(HANG_GUARD_SECS)
                k.write_doc("log", f"W{i}", append=f"line {i}")
                k.write_doc("fresh", f"W{i}", body=f"by {i}")
            except ValueError as e:
                errors.append(str(e))

        threads = [threading.Thread(target=run, args=(i,)) for i in range(n)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(HANG_GUARD_SECS)
        d = k.get_doc("log")
        self.assertEqual(d["rev"], n + 1)
        self.assertEqual(
            sorted(d["body"].split()), sorted("start ".split() + " ".join(f"line {i}" for i in range(n)).split())
        )
        self.assertEqual(len(errors), n - 1, "exactly one writer creates the doc, the others are told")
        self.assertEqual(k.get_doc("fresh")["rev"], 1)


class TestRead(TempDBTestCase):
    def test_a_long_doc_answers_with_its_outline(self):
        body = (
            "intro\n# A\n"
            + "x" * core_docs.OUTLINE_OVER_CHARS
            + "\n## Step\none\n```\n# code\n```\n# B\n## Step\ntwo\n"
        )
        k.write_doc("big", "A", body=body)
        d = k.get_doc("big")
        self.assertNotIn("body", d)
        self.assertEqual(
            [(s["n"], s["level"], s["title"]) for s in d["outline"]],
            [(0, 0, ""), (1, 1, "A"), (2, 2, "Step"), (3, 1, "B"), (4, 2, "Step")],
        )
        self.assertEqual(k.get_doc("big", section="b")["body"], "# B\n## Step\ntwo\n")
        self.assertEqual(k.get_doc("big", section=2)["body"], "## Step\none\n```\n# code\n```\n")
        self.assertEqual(k.get_doc("big", section="0")["body"], "intro\n")
        with self.assertRaisesRegex(ValueError, r"ambiguous: use its number \(2, 4\)"):
            k.get_doc("big", section="Step")
        with self.assertRaisesRegex(ValueError, "no section"):
            k.get_doc("big", section="nope")
        self.assertEqual(k.get_doc("big", full=True)["body"], body)

    def test_a_long_section_answers_with_its_start_and_its_own_outline(self):
        big = "x" * core_docs.OUTLINE_OVER_CHARS
        k.write_doc("big", "A", body=f"# T\nintro\n## A\n{big}\n## B\nshort\n### C\nc\n")
        d = k.get_doc("big", section=1)
        self.assertEqual(d["body"], "# T\nintro\n")
        self.assertEqual([(s["n"], s["title"]) for s in d["outline"]], [(2, "A"), (3, "B"), (4, "C")])
        self.assertIn("full=true", d["hint"])
        d = k.get_doc("big", section="A")
        self.assertEqual(d["body"], ("## A\n" + big)[: core_docs.OUTLINE_OVER_CHARS])
        self.assertEqual(d["outline"], [])
        self.assertIn("full=true", d["hint"])
        self.assertTrue(k.get_doc("big", section="T", full=True)["body"].endswith("### C\nc\n"))
        self.assertNotIn("hint", k.get_doc("big", section="B"))

    def test_search_is_literal_and_shows_lines(self):
        k.write_doc("a", "A", body="first\nset KANBAN_AUTH_mode here")
        k.write_doc("b", "A", body="KANBANxAUTH")
        out = k.list_docs(q="kanban_auth")
        self.assertEqual([d["slug"] for d in out["docs"]], ["a"], "_ is not a wildcard")
        self.assertEqual(out["docs"][0]["matches"], [{"line": 2, "text": "set KANBAN_AUTH_mode here"}])
        self.assertNotIn("body", out["docs"][0])

    def test_filters_and_paging(self):
        clock = self.fake_clock()
        for i, kind in enumerate(("plan", "note", "note")):
            clock.advance(86400)
            k.write_doc(f"d{i}", "A", body="x", kind=kind)
        self.assertEqual([d["slug"] for d in k.list_docs(kind="note")["docs"]], ["d2", "d1"])
        page = k.list_docs(limit=1, offset=1)
        self.assertEqual(([d["slug"] for d in page["docs"]], page["total"]), (["d1"], 3))
        self.assertEqual(k.get_doc("d0")["age_days"], 2)


class TestLifecycle(TempDBTestCase):
    def test_links_survive_the_archive_of_a_task_and_a_board_rename(self):
        clock = self.fake_clock()
        tid = k.add_task("t", board="proj")["id"]
        k.write_doc("plan", "A", board="proj", body="x", tasks=[tid], op_id="o")
        k.update(tid, "OWNER", "done")
        clock.advance(20 * 86400)
        self.assertEqual(gc.run(now=clock())["archived"], 1)
        self.assertEqual(k.get_doc("plan", board="proj")["tasks"], [tid])
        self.assertEqual(k.list_docs(board="proj", task_id=tid)["total"], 1)
        k.write_doc("late", "A", board="proj", body="x", tasks=[tid])
        boards.rename_board("proj", "new", "OWNER")
        self.assertEqual(k.get_doc("plan", board="new")["tasks"], [tid])
        with self.assertRaisesRegex(ValueError, "doc"):
            boards.delete_board("new")
        k.write_doc("plan", "A", board="new", remove_tasks=[tid])
        self.assertEqual(k.get_doc("plan", board="new")["tasks"], [])

    def test_a_task_of_another_board_cannot_be_linked(self):
        other = k.add_task("t", board="other")["id"]
        with self.assertRaisesRegex(ValueError, f"task {other} not found"):
            k.write_doc("plan", "A", body="x", tasks=[other])
        with self.assertRaisesRegex(ValueError, "'plan' not found"):
            k.get_doc("plan")

    def test_gc_keeps_the_newest_revisions(self):
        k.write_doc("d", "A", body="0")
        for i in range(1, core_docs.KEEP_REVISIONS + 3):
            k.write_doc("d", "A", body=str(i), base_rev=i)
        self.assertEqual(gc.plan()["counts"]["old_doc_revisions"], 3)
        gc.run()
        left = [r["rev"] for r in rows("SELECT rev FROM doc_revisions ORDER BY rev")]
        self.assertEqual((left[0], len(left)), (4, core_docs.KEEP_REVISIONS))

    def test_delete_removes_text_history_and_links_so_the_board_can_go(self):
        tid = k.add_task("t")["id"]
        boards.create_board("p")
        k.write_doc("d", "A", board="p", body="one")
        k.write_doc("d", "A", board="p", append="two")
        k.write_doc("keep", "A", body="x", tasks=[tid])
        self.assertEqual(k.delete_doc("d", board="p"), {"ok": True, "board": "p", "slug": "d"})
        self.assertEqual([r["slug"] for r in rows("SELECT slug FROM docs")], ["keep"])
        self.assertEqual(rows("SELECT COUNT(*) AS n FROM doc_revisions")[0]["n"], 1)
        with self.assertRaisesRegex(ValueError, "doc 'd' not found"):
            k.delete_doc("d", board="p")
        self.assertEqual(boards.delete_board("p"), {"ok": True})
        k.delete_doc("keep")
        self.assertEqual(rows("SELECT COUNT(*) AS n FROM doc_tasks")[0]["n"], 0)

    def test_a_doc_that_replaces_another_is_not_deleted(self):
        k.write_doc("new", "A", body="x")
        k.write_doc("old", "A", body="x")
        k.write_doc("old", "A", superseded_by="new")
        with self.assertRaisesRegex(ValueError, "replaces 'old'"):
            k.delete_doc("new")
        k.delete_doc("old")
        k.delete_doc("new")

    def test_an_archived_board_takes_no_new_doc(self):
        boards.create_board("p")
        k.write_doc("d", "A", board="p", body="x")
        boards.archive_board("p")
        with self.assertRaisesRegex(ValueError, "archived"):
            k.write_doc("e", "A", board="p", body="x")
        self.assertEqual(k.write_doc("d", "A", board="p", append="y")["rev"], 2)


class TestTaskDocs(TempDBTestCase):
    def slugs(self, task):
        return [d["slug"] for d in task["docs"]]

    def test_a_subtask_brings_the_docs_of_its_parents_plans_first(self):
        epic = k.add_task("epic", type="epic")["id"]
        story = k.add_task("story", parent_id=epic)["id"]
        sub = k.add_task("sub", parent_id=story)["id"]
        sibling = k.add_task("sibling", parent_id=epic)["id"]
        k.write_doc("the-plan", "A", body="# Plan", kind="plan", tasks=[epic, story])
        k.write_doc("own-note", "A", body="x", tasks=[sub])
        k.write_doc("not-mine", "A", body="x", tasks=[sibling])
        got = k.claim("W1", sub)
        self.assertEqual(self.slugs(got), ["the-plan", "own-note"])
        self.assertEqual(
            got["docs"][0],
            {"board": "default", "slug": "the-plan", "kind": "plan", "title": "Plan", "age_days": 0},
        )
        self.assertEqual(self.slugs(k.get_task(sub)), ["the-plan", "own-note"])
        self.assertEqual(self.slugs(k.get_task(epic)), ["the-plan"])
        self.assertEqual(self.slugs(k.claim("W2", repo="r", board="default")), ["the-plan"])  # the next task: story
        self.assertEqual(k.compact(got)["docs"], got["docs"])
        self.assertNotIn("docs", k.update(sub, "W1", "in_progress"))

    def test_a_replaced_doc_leads_to_the_current_one(self):
        tid = k.add_task("t")["id"]
        k.write_doc("v1", "A", body="x", tasks=[tid])
        k.write_doc("v2", "A", body="x")
        k.write_doc("v3", "A", body="x")
        k.write_doc("gone", "A", body="x", tasks=[tid], status="archived")
        k.write_doc("v1", "A", superseded_by="v2")
        self.assertEqual(self.slugs(k.get_task(tid)), ["v2"])
        k.write_doc("v2", "A", superseded_by="v3")
        self.assertEqual(self.slugs(k.get_task(tid)), ["v3"])
        k.write_doc("v3", "A", status="archived")
        self.assertEqual(self.slugs(k.get_task(tid)), [])
        self.assertNotIn("docs", k.compact(k.get_task(tid)))

    def test_progress_counts_children_and_archived_tasks(self):
        clock = self.fake_clock()
        epic = k.add_task("epic", type="epic")["id"]
        done, dropped = (k.add_task(t, parent_id=epic)["id"] for t in ("done", "dropped"))
        loose = k.add_task("loose")["id"]
        k.write_doc("plan", "A", body="x", tasks=[epic, loose, done])
        k.update(done, "OWNER", "done")
        k.update(dropped, "OWNER", "cancelled")
        clock.advance(20 * 86400)
        self.assertEqual(gc.run(now=clock())["archived"], 2)
        left = k.add_task("left", parent_id=epic)["id"]
        d = k.get_doc("plan")
        self.assertEqual(
            [(t["id"], t["status"]) for t in d["work"]],
            [(done, "done"), (dropped, "cancelled"), (loose, "todo"), (left, "todo")],
        )
        self.assertEqual(d["work"][0], {"id": done, "title": "done", "status": "done", "type": "task"})
        self.assertEqual(d["progress"], {"done": 1, "total": 4})
        self.assertNotIn("work", k.get_doc("plan", rev=1))
        k.write_doc("free", "A", body="x")
        self.assertNotIn("progress", k.get_doc("free"))


class TestAccess(AuthzCase):
    def test_members_share_docs_and_outsiders_cannot_tell_they_exist(self):
        with authz.use(self.principals["viewer"]):
            k.write_doc("plan", "W1", board="alpha", body="x")
        with authz.use(self.principals["editor"]):
            self.assertEqual(k.write_doc("plan", "W2", board="alpha", append="y")["rev"], 2)
        with authz.use(self.principals["outsider"]):
            calls = (
                lambda b: k.get_doc("plan", board=b),
                lambda b: k.list_docs(board=b),
                lambda b: k.write_doc("plan", "W3", board=b, append="z"),
            )
            for call in calls[:2]:
                with self.assertRaises(authz.PermissionDenied) as hidden:
                    call("alpha")
                with self.assertRaises(authz.PermissionDenied) as missing:
                    call("nowhere")
                self.assertEqual(str(hidden.exception).replace("alpha", "nowhere"), str(missing.exception))
            with self.assertRaisesRegex(authz.PermissionDenied, "board 'alpha' not found"):
                calls[2]("alpha")
        with self.assertRaises(authz.AuthRequired):
            k.list_docs(board="alpha")

    def test_a_member_deletes_a_doc_and_an_outsider_cannot(self):
        with authz.use(self.principals["editor"]):
            k.write_doc("plan", "W1", board="alpha", body="x")
        with authz.use(self.principals["outsider"]):
            for call in (k.delete_doc, k.list_revisions):
                with (
                    self.subTest(call=call.__name__),
                    self.assertRaisesRegex(authz.PermissionDenied, "'alpha' not found"),
                ):
                    call("plan", board="alpha")
        with authz.use(self.principals["editor"]):
            self.assertTrue(k.delete_doc("plan", board="alpha")["ok"])

    def test_a_task_the_reader_may_not_see_is_left_out(self):
        with authz.use(self.principals["viewer"]):
            secret = k.add_task("private", board="alpha")["id"]
            k.write_doc("plan", "W1", board="alpha", body="x", tasks=[secret])
            self.assertEqual(k.get_doc("plan", board="alpha")["tasks"], [secret])
        with authz.use(self.principals["editor"]):
            self.assertEqual(k.get_doc("plan", board="alpha")["tasks"], [])
            self.assertEqual(k.list_docs(board="alpha")["docs"][0]["tasks"], [])
            self.assertEqual(k.list_docs(board="alpha", task_id=secret)["total"], 0)
            with self.assertRaisesRegex(ValueError, f"task {secret} not found"):
                k.write_doc("plan", "W2", board="alpha", tasks=[secret])

    def test_a_hidden_parent_brings_no_docs_and_hidden_work_is_not_counted(self):
        with authz.use(self.principals["viewer"]):
            epic = k.add_task("private epic", board="alpha", type="epic")["id"]
            child = k.add_task("child", board="alpha", parent_id=epic)["id"]
            shared = k.add_task("shared", board="alpha")["id"]
            k.write_doc("plan", "W1", board="alpha", body="x", tasks=[epic])
            k.write_doc("other", "W1", board="alpha", body="x", tasks=[shared])
            self.assertEqual([d["slug"] for d in k.get_task(child)["docs"]], ["plan"])
        with self.as_system(), k._session(write=True) as c:
            c.execute(
                "UPDATE tasks SET user_id=%s WHERE id = ANY(%s::bigint[])",
                (self.principals["editor"].user_id, [child, shared]),
            )
        with authz.use(self.principals["editor"]):
            self.assertEqual(k.get_task(child)["docs"], [])
            self.assertEqual([d["slug"] for d in k.get_task(shared)["docs"]], ["other"])
            self.assertNotIn("work", k.get_doc("plan", board="alpha"))
        with authz.use(self.principals["viewer"]):
            self.assertEqual([t["id"] for t in k.get_doc("plan", board="alpha")["work"]], [epic])

    def test_the_history_names_the_person_and_stays_on_the_board(self):
        with authz.use(self.principals["editor"]):
            k.write_doc("plan", "OWNER", board="alpha", body="x", summary="first")
            r = core_docs.list_revisions("plan", board="alpha")["revisions"][0]
        with self.as_system(), k._session(write=False) as c:
            u = c.execute("SELECT name, email FROM users WHERE id=%s", (self.principals["editor"].user_id,)).fetchone()
        self.assertEqual((r["rev"], r["agent"], r["summary"]), (1, "OWNER", "first"))
        self.assertEqual(r["user"], u["name"] or u["email"])
        with authz.use(self.principals["outsider"]), self.assertRaises(authz.PermissionDenied):
            core_docs.list_revisions("plan", board="alpha")


class TestWeb(TempDBTestCase):
    def test_write_read_list_and_history(self):
        k.add_task("t", board="proj")
        with WebServer() as web:

            def post(slug, **body):
                return web.request("POST", f"/api/docs/{slug}", {"board": "proj", **body})

            status, _, out = post("plan", body="# Plan\none", kind="plan", tasks=[1], agent="W9")
            self.assertEqual((status, out["rev"]), (200, 1))
            self.assertEqual(post("plan", body="two", base_rev=1, summary="s")[2]["rev"], 2)
            status, _, out = post("plan", body="three", base_rev=1)
            self.assertEqual(status, 400)
            self.assertIn("rev 2, not 1", out["error"])

            def get(path):
                return web.request("GET", path)

            doc = get("/api/docs/plan?board=proj")[2]
            self.assertEqual((doc["body"], doc["updated_by"], doc["progress"]["total"]), ("two\n", "OWNER", 1))
            self.assertEqual(get("/api/docs/plan?board=proj&rev=1")[2]["body"], "# Plan\none\n")
            revs = get("/api/docs/plan/revisions?board=proj")[2]["revisions"]
            self.assertEqual([(r["rev"], r["summary"]) for r in revs], [(2, "s"), (1, "")])
            self.assertEqual(get("/api/docs?board=proj&kind=plan&q=two")[2]["total"], 1)
            self.assertEqual(get("/api/docs?board=proj&kind=note")[2]["total"], 0)
            self.assertEqual(get("/api/docs/nope?board=proj")[0], 400)
            self.assertEqual(get("/api/docs/nope/revisions?board=proj")[0], 400)

    def test_delete(self):
        k.write_doc("d", "A", board="proj", body="x")
        with WebServer() as web:
            self.assertEqual(
                web.request("DELETE", "/api/docs/d", {"board": "proj"})[::2],
                (200, {"ok": True, "board": "proj", "slug": "d"}),
            )
            status, _, out = web.request("DELETE", "/api/docs/d", {"board": "proj"})
            self.assertEqual(status, 400)
            self.assertIn("not found", out["error"])

    def test_a_long_doc_is_sent_whole(self):
        body = "# A\n" + "x" * (core_docs.OUTLINE_OVER_CHARS + 1) + "\n"
        k.write_doc("long", "A", body=body)
        with WebServer() as web:
            self.assertEqual(web.request("GET", "/api/docs/long?board=default")[2]["body"], body)

    def test_open_pages_hear_about_a_changed_doc(self):
        import psycopg

        tid = k.add_task("t")["id"]
        k.write_doc("d", "A", body="x")
        c = psycopg.connect(self.dbpath, autocommit=True)
        self.addCleanup(c.close)
        c.execute("LISTEN kanban_events")
        for change in ({"append": "y"}, {"tasks": [tid]}, {"remove_tasks": [tid]}):
            with self.subTest(change=change):
                k.write_doc("d", "A", **change)
                got = [json.loads(n.payload) for n in c.notifies(timeout=HANG_GUARD_SECS, stop_after=1)]
                self.assertEqual([(n["board"], n["kind"]) for n in got], [("default", "doc")])
        k.write_doc("d", "A", tasks=[tid])
        list(c.notifies(timeout=HANG_GUARD_SECS, stop_after=1))
        k.delete_doc("d")
        # the link goes first, then the doc: neither may lose its board
        got = [json.loads(n.payload) for n in c.notifies(timeout=HANG_GUARD_SECS, stop_after=1)]
        self.assertEqual({(n["board"], n["kind"]) for n in got}, {("default", "doc")})

    def test_open_pages_hear_about_a_deleted_doc_without_links(self):
        import psycopg

        k.write_doc("d", "A", body="x")
        c = psycopg.connect(self.dbpath, autocommit=True)
        self.addCleanup(c.close)
        c.execute("LISTEN kanban_events")
        k.delete_doc("d")
        got = [json.loads(n.payload) for n in c.notifies(timeout=HANG_GUARD_SECS, stop_after=1)]
        self.assertEqual([(n["board"], n["kind"]) for n in got], [("default", "doc")])


class TestSurfaces(TempDBTestCase):
    def cli(self, *args, code=0):
        r = subprocess.run([sys.executable, "-m", "agent_kanban", *args], capture_output=True, text=True)
        self.assertEqual(r.returncode, code, r.stderr)
        return r

    def test_an_agent_sees_the_plan_when_it_claims(self):
        epic = k.add_task("epic", type="epic")["id"]
        first, second = (k.add_task(t, parent_id=epic)["id"] for t in "ab")
        k.write_doc("plan", "A", body="text", kind="plan", tasks=[epic])
        k.update(first, "OWNER", "done")
        with McpClient(self.dbpath) as mcp:
            self.assertEqual(mcp.tool("kanban_claim", agent="W1", id=second)["docs"][0]["slug"], "plan")
            d = mcp.tool("kanban_doc_get", slug="plan")
        self.assertEqual(([t["id"] for t in d["work"]], d["progress"]), ([second], {"done": 1, "total": 2}))
        r = self.cli("doc", "show", "plan")
        self.assertEqual((r.stdout, r.stderr.strip()), ("text\n", f"1/2 tasks done; open: #{second}"))
        self.assertEqual(json.loads(self.cli("show", str(second)).stdout)["docs"][0]["slug"], "plan")

    def test_mcp_tools(self):
        with McpClient(self.dbpath) as mcp:
            out = mcp.tool("kanban_doc_write", slug="plan", agent="W1", body="# Plan\none", kind="plan", op_id="x")
            self.assertEqual(out["rev"], 1)
            mcp.tool("kanban_doc_write", slug="plan", agent="W1", edits=[{"old": "one", "new": "two"}])
            self.assertEqual(mcp.tool("kanban_doc_get", slug="plan")["body"], "# Plan\ntwo\n")
            self.assertEqual(mcp.tool("kanban_doc_list", query="two")["docs"][0]["matches"][0]["line"], 2)
            self.assertEqual(mcp.tool("kanban_doc_get", slug="plan", section="Plan")["rev"], 2)
            with self.assertRaisesRegex(McpToolError, "pass base_rev=2"):
                mcp.tool("kanban_doc_write", slug="plan", agent="W1", body="z")

    def test_cli_round_trip(self):
        d = Path(self._tmpdir)
        src = d / "Đồng bộ Drive.md"
        src.write_text("---\ntags: [x]\n---\n# Sync\none\n", encoding="utf-8")
        tid = k.add_task("t")["id"]
        r = self.cli("doc", "push", str(src), "--kind", "plan", "--task", str(tid))
        self.assertIn("created dong-bo-drive (rev 1)", r.stdout)
        self.assertIn("Sync", self.cli("doc", "list", "--task", str(tid)).stdout)
        self.assertIn("tags: [x]", k.get_doc("dong-bo-drive")["body"], "a foreign header stays in the text")

        out = d / "out"
        self.assertIn("1 written", self.cli("doc", "export", str(out)).stdout)
        self.assertIn("1 unchanged", self.cli("doc", "export", str(out)).stdout)
        f = out / "dong-bo-drive.md"
        for text, rev in (("two", 2), ("three", 3)):  # the header's rev follows, so pushing again works
            f.write_text(f.read_text(encoding="utf-8").replace("one" if rev == 2 else "two", text), encoding="utf-8")
            self.cli("doc", "push", str(f))
            self.assertIn(f"rev: {rev}\n", f.read_text(encoding="utf-8"))
        self.assertTrue(self.cli("doc", "show", "dong-bo-drive").stdout.endswith("# Sync\nthree\n"))
        self.assertEqual(k.get_doc("dong-bo-drive")["tasks"], [tid])

        k.write_doc("dong-bo-drive", "W9", append="from W9")
        f.write_text(f.read_text(encoding="utf-8") + "mine\n", encoding="utf-8")
        mine = f.read_text(encoding="utf-8")
        self.assertIn("at rev 4, not 3", self.cli("doc", "push", str(f), code=2).stderr)
        self.assertIn("skipped", self.cli("doc", "export", str(out), code=2).stderr)
        self.assertEqual(f.read_text(encoding="utf-8"), mine, "unpushed edits are never overwritten")
        self.cli("doc", "export", str(out), "--force")
        self.assertIn("from W9", f.read_text(encoding="utf-8"))

    def exported(self, slug, **fields):
        """The file of a new doc, exported."""
        k.write_doc(slug, "A", body="text", **fields)
        out = Path(self._tmpdir) / "out"
        docfiles.export(k, str(out), force=True)
        return out / f"{slug}.md"

    def test_push_leaves_what_the_file_did_not_change(self):
        tid = k.add_task("t")["id"]
        k.write_doc("new", "A", body="x")
        f = self.exported("old", kind="plan", tasks=[tid])
        k.write_doc("old", "B", superseded_by="new", kind="decision", remove_tasks=[tid])
        f.write_text(f.read_text(encoding="utf-8").replace("\ntext", "\nmine"), encoding="utf-8")
        docfiles.push(k, str(f), "A")
        d = k.get_doc("old")
        self.assertEqual((d["body"], d["rev"]), ("mine\n", 2))
        self.assertEqual(
            (d["status"], d["superseded_by"], d["kind"], d["tasks"]), ("superseded", "new", "decision", [])
        )

    def test_push_sends_what_the_file_changed(self):
        one, two, three = (k.add_task(t)["id"] for t in "abc")
        f = self.exported("d", tasks=[one, two])
        k.write_doc("d", "B", tasks=[three])
        raw = f.read_text(encoding="utf-8")
        f.write_text(
            raw.replace("kind: note", "kind: plan")
            .replace("status: active", "status: archived")
            .replace(f"tasks: [{one}, {two}]", f"tasks: [{two}]"),
            encoding="utf-8",
        )
        docfiles.push(k, str(f), "A")
        d = k.get_doc("d")
        self.assertEqual((d["kind"], d["status"], d["tasks"]), ("plan", "archived", [two, three]))
        # what was pushed is the new base: pushing again does not undo a later change on the board
        k.write_doc("d", "B", kind="note", status="active")
        docfiles.push(k, str(f), "A")
        d = k.get_doc("d")
        self.assertEqual((d["kind"], d["status"]), ("note", "active"))

    def test_an_emptied_task_list_unlinks_and_a_missing_one_does_not(self):
        tid = k.add_task("t")["id"]
        f = self.exported("d", tasks=[tid])
        raw = f.read_text(encoding="utf-8")
        f.write_text(raw.replace(f"tasks: [{tid}]\n", "", 1), encoding="utf-8")
        docfiles.push(k, str(f), "A")
        self.assertEqual(k.get_doc("d")["tasks"], [tid])
        f.write_text(raw.replace(f"tasks: [{tid}]", "tasks: []", 1), encoding="utf-8")
        docfiles.push(k, str(f), "A")
        self.assertEqual(k.get_doc("d")["tasks"], [])
        self.assertEqual(docfiles.export(k, str(f.parent))[2], [], "the file matches the board again")

    def test_a_file_without_a_base_still_sets_its_header(self):
        """Written by hand, or exported by 0.8.0."""
        f = Path(self._tmpdir) / "d.md"
        f.write_text("---\nslug: d\nkind: plan\nstatus: archived\n---\nx\n", encoding="utf-8")
        docfiles.push(k, str(f), "A")
        self.assertEqual((k.get_doc("d")["kind"], k.get_doc("d")["status"]), ("plan", "archived"))
        f = self.exported("old")
        raw = f.read_text(encoding="utf-8")
        f.write_text("".join(ln for ln in raw.splitlines(True) if not ln.startswith("base:")), encoding="utf-8")
        self.assertEqual(docfiles.export(k, str(f.parent))[2], [], "only the base is missing: it is added")
        self.assertEqual(f.read_text(encoding="utf-8"), raw)

    def test_a_file_that_creates_a_doc_sends_its_whole_header(self):
        """An exported file used on another board, or to bring a deleted doc back."""
        tid = k.add_task("t")["id"]
        f = self.exported("d", kind="plan", tasks=[tid])
        raw = f.read_text(encoding="utf-8")
        k.delete_doc("d")
        with self.assertRaisesRegex(ValueError, "not found"):
            docfiles.push(k, str(f), "A")
        docfiles.push(k, str(f), "A", base_rev=0)
        self.assertEqual((k.get_doc("d")["kind"], k.get_doc("d")["tasks"]), ("plan", [tid]))
        k.delete_doc("d")
        f.write_text(raw.replace("rev: 1\n", "", 1), encoding="utf-8")
        docfiles.push(k, str(f), "A")
        self.assertEqual((k.get_doc("d")["kind"], k.get_doc("d")["tasks"]), ("plan", [tid]))

    def test_bad_header_values_are_errors(self):
        for line in ("tasks: 5", 'tasks: ["a"]', "base: 5", "base: {"):
            with self.subTest(line=line), self.assertRaisesRegex(ValueError, "bad header"):
                docfiles.parse(f"---\nslug: d\n{line}\n---\nx")

    def test_export_onto_a_file_is_an_error_not_a_traceback(self):
        f = Path(self._tmpdir) / "file.md"
        f.write_text("x", encoding="utf-8")
        r = self.cli("doc", "export", str(f), code=2)
        self.assertTrue(r.stderr.startswith("error:"), r.stderr)
        self.assertNotIn("Traceback", r.stderr)

    def test_cli_links_history_and_delete(self):
        one, two = (k.add_task(t)["id"] for t in "ab")
        f = Path(self._tmpdir) / "d.md"
        f.write_text("x\n", encoding="utf-8")
        self.cli("doc", "push", str(f), "--task", str(one), "--summary", "first")
        r = self.cli("doc", "push", str(f), "--task", str(two), "--remove-task", str(one))
        self.assertIn(f"updated d (rev 1), linked #{two}, unlinked #{one}", r.stdout)
        k.write_doc("d", "W2", append="y", summary="more")
        r = self.cli("doc", "history", "d")
        self.assertEqual([ln.split()[0] for ln in r.stdout.splitlines()], ["2", "1"])
        self.assertIn("W2", r.stdout)
        self.assertIn("more", r.stdout)
        self.assertEqual(
            json.loads(self.cli("doc", "history", "d", "--json").stdout)["revisions"][1]["summary"], "first"
        )
        self.assertIn("--yes", self.cli("doc", "delete", "d", code=2).stderr)
        self.assertEqual(k.get_doc("d")["rev"], 2)
        self.assertIn("deleted d", self.cli("doc", "delete", "d", "--yes").stdout)
        self.assertEqual(k.list_docs(status="all")["total"], 0)

    def test_cli_says_when_a_section_is_cut(self):
        body = "# T\nintro\n## A\n" + "x" * core_docs.OUTLINE_OVER_CHARS + "\n"
        k.write_doc("big", "A", body=body)
        r = self.cli("doc", "show", "big", "--section", "T")
        self.assertEqual(r.stdout, "# T\nintro\n")
        self.assertIn("A", r.stderr)
        self.assertIn("--full", r.stderr)
        self.assertEqual(self.cli("doc", "show", "big", "--section", "T", "--full").stdout, body)

    def test_mcp_history(self):
        k.write_doc("d", "W1", body="x", summary="first")
        k.write_doc("d", "W2", append="y")
        with McpClient(self.dbpath) as mcp:
            out = mcp.tool("kanban_doc_get", slug="d", history=True)
        self.assertEqual([(r["rev"], r["agent"]) for r in out["revisions"]], [(2, "W2"), (1, "W1")])
        self.assertNotIn("body", out)

    def test_remote_mode_uses_the_board_the_client_resolved(self):
        f = Path(self._tmpdir) / "plan.md"
        f.write_text("# Plan\none\n", encoding="utf-8")
        with WebServer() as web:
            os.environ["KANBAN_BOARD"] = "mine"
            rc = remote.RemoteCore(f"http://127.0.0.1:{web.port}")
            self.addCleanup(rc.close)
            self.assertEqual(docfiles.push(rc, str(f), "W1")["board"], "mine")
            with self.assertRaisesRegex(ValueError, "already exists at rev 1"):
                rc.write_doc("plan", "W1", body="z")
            written, _, _ = docfiles.export(rc, os.path.join(self._tmpdir, "out"))
            self.assertEqual(rc.list_revisions("plan")["revisions"][0]["rev"], 1)
            text = Path(written[0]).read_text(encoding="utf-8")
            self.assertEqual(rc.delete_doc("plan"), {"ok": True, "board": "mine", "slug": "plan"})
        self.assertTrue(text.endswith("\n---\n# Plan\none\n"))

    def test_one_bad_file_does_not_stop_the_others(self):
        good = os.path.join(self._tmpdir, "good.md")
        Path(good).write_text("x", encoding="utf-8")
        r = self.cli("doc", "push", os.path.join(self._tmpdir, "gone.md"), good, code=2)
        self.assertIn("No such file", r.stderr)
        self.assertIn("created good", r.stdout)

    def test_header_round_trip_keeps_awkward_titles_and_line_endings(self):
        doc = {"slug": "a", "title": 'x: "y" # z', "kind": "note", "status": "active", "superseded_by": None}
        doc |= {"rev": 3, "tasks": [1, 2], "body": "---\nrev: 9\n---\n"}
        head, body = docfiles.parse(docfiles.render(doc).replace("\n", "\r\n"))
        self.assertEqual((head["title"], head["rev"], head["tasks"], body), (doc["title"], 3, [1, 2], doc["body"]))


if __name__ == "__main__":
    unittest.main()
