"""Regression tests for the core fixes: a reopen -> re-done cycle must not lose the `done` push to
Jira, the archive must be cut with the key the merge sorts by, './' paths must overlap their plain
spelling, needs_me must not count a task twice, resolve() must not serve a stale board name, a
renamed board must not break the replay of a stored op, and the metrics cache must not grow forever.

Each test fails on the code as it was and passes on the fixed code.
"""

import json
import os
import shutil
import subprocess
import tempfile
import time
import unittest

from agent_kanban import core as k
from agent_kanban.auth import authz
from agent_kanban.core import boards, history, metrics
from agent_kanban.core import pathglobs as pg
from tests.authz_helpers import AuthzCase
from tests.helpers import TempDBTestCase


class TestJiraReopenRedone(AuthzCase):
    """A task that is reopened and set back to `done` before the push job runs: the queued
    `reopened` push is stale and must be replaced by the `done` one."""

    def anchor(self, board="alpha", last_pushed=None):
        self.sql(
            "INSERT INTO board_jira(board, cloud_id, project_key, status_map, updated_at) VALUES(%s,%s,%s,%s,%s) "
            "ON CONFLICT (board) DO UPDATE SET status_map=EXCLUDED.status_map",
            (board, "c" * 8, "PROJ", json.dumps({"done": {"id": "31", "name": "Done"}}), time.time()),
        )
        tid = self.fresh_task(board=board)
        self.sql(
            "INSERT INTO jira_sync(task_id, issue_key, last_pushed, updated_at) VALUES(%s,%s,%s,%s)",
            (tid, "PROJ-1", last_pushed, time.time()),
        )
        return tid

    def sync(self, tid):
        rows = self.sql("SELECT * FROM jira_sync WHERE task_id=%s", (tid,))
        return rows[0] if rows else None

    def move(self, tid, status, who="owner"):
        with authz.use(self.principals[who]):
            k.update(tid, "OWNER", status=status)

    def test_reopen_then_redone_queues_the_done_push(self):
        tid = self.anchor(last_pushed="done")
        self.move(tid, "done")  # done, and Jira already has that status
        self.move(tid, "in_progress")  # reopened: a `reopened` comment is queued
        row = self.sync(tid)
        self.assertEqual((row["state"], row["pending"]), ("queued", "reopened"))
        self.move(tid, "done")  # back to done, before the push job ran
        row = self.sync(tid)
        self.assertEqual((row["state"], row["pending"]), ("queued", "done"))

    def test_a_queued_push_is_not_queued_twice(self):
        tid = self.anchor()
        self.move(tid, "done")
        self.assertEqual(self.sync(tid)["pending"], "done")
        self.move(tid, "in_progress")
        self.move(tid, "done")
        self.assertEqual(self.sync(tid)["pending"], "done")


class TestHistoryArchiveOrder(TempDBTestCase):
    """The archived page is cut with the key the merge sorts by, not with `closed_at`."""

    def archive(self, task_id, updated_at, closed_at, board="archfix"):
        payload = {
            "archived_at": closed_at,
            "task": {
                "id": task_id,
                "title": f"archived {task_id}",
                "description": "",
                "lane": "worker",
                "status": "done",
                "assignee": "",
                "priority": 0,
                "created_at": 1.0,
                "updated_at": updated_at,
                "board": board,
                "links": "[]",
            },
            "events": [],
            "mr_state": [],
        }
        with k._session(write=True) as c:
            c.execute(
                "INSERT INTO task_archive(task_id, board, closed_at, payload) VALUES(%s,%s,%s,%s)",
                (task_id, board, closed_at, json.dumps(payload)),
            )

    def test_the_page_follows_the_merge_key(self):
        self.archive(101, updated_at=300.0, closed_at=10.0)
        self.archive(102, updated_at=200.0, closed_at=20.0)
        self.archive(103, updated_at=100.0, closed_at=30.0)
        out = history.list_closed(board="archfix", limit=1, offset=0)
        self.assertEqual([t["id"] for t in out["tasks"]], [101])
        out = history.list_closed(board="archfix", limit=1, offset=1)
        self.assertEqual([t["id"] for t in out["tasks"]], [102])
        self.assertEqual(out["total"], 3)


class TestPathglobsDotPrefix(unittest.TestCase):
    """'./src/**' and 'src/services/album/**' name the same tree."""

    def test_dot_prefix_overlaps_the_plain_spelling(self):
        self.assertTrue(pg.glob_overlap("./src/**", "src/services/album/**"))
        self.assertTrue(pg.glob_overlap("src/services/album/**", "./src/**"))
        self.assertTrue(pg.paths_overlap(["./src/**"], ["src/services/album/**"]))

    def test_dot_prefix_of_a_literal_file(self):
        self.assertTrue(pg.glob_overlap("./src/main.py", "src/main.py"))

    def test_unrelated_trees_still_do_not_overlap(self):
        self.assertFalse(pg.glob_overlap("./src/**", "docs/**"))
        self.assertFalse(pg.glob_overlap("./src/services/album/**", "./src/services/photo/**"))


class TestClaimOverlapDotPrefix(TempDBTestCase):
    """The claim warning sees the overlap too."""

    def test_claim_warns_for_a_dot_prefixed_path(self):
        t1 = k.add_task("a")
        k.claim("W1", t1["id"], repo="be-app", paths=["./src/**"])
        t2 = k.add_task("b")
        out = k.claim("W2", t2["id"], repo="be-app", paths=["src/services/album/**"])
        self.assertIn("overlap_warning", out)
        self.assertEqual(out["overlap_warning"][0]["id"], t1["id"])


class TestNeedsMeTotal(TempDBTestCase):
    """The inbox total counts the tasks, not the groups they appear in."""

    def test_a_blocked_anchor_counts_once(self):
        t = k.add_task("blocked anchor", board="b1")
        k.update(t["id"], "OWNER", status="blocked")
        with k._session(write=True) as c:
            c.execute(
                "INSERT INTO jira_sync(task_id, issue_key, state, last_pushed, updated_at) VALUES(%s,%s,%s,%s,%s)",
                (t["id"], "PROJ-1", "failed", "done", time.time()),
            )
        out = k.needs_me("b1")
        self.assertEqual([x["id"] for x in out["blocked"]], [t["id"]])
        self.assertEqual([x["id"] for x in out["jira_pending"]], [t["id"]])
        self.assertEqual(out["total"], 1)


class TestResolveCache(unittest.TestCase):
    """resolve() must not serve a board name the filesystem has moved on from."""

    def setUp(self):
        self._tmpdir = tempfile.mkdtemp(prefix="ak_resolve_fix_")
        self._old_board = os.environ.get("KANBAN_BOARD")
        os.environ.pop("KANBAN_BOARD", None)
        boards._reset_cache()

    def tearDown(self):
        if self._old_board is None:
            os.environ.pop("KANBAN_BOARD", None)
        else:
            os.environ["KANBAN_BOARD"] = self._old_board
        boards._reset_cache()
        shutil.rmtree(self._tmpdir, ignore_errors=True)

    def _toml(self, path, board):
        with open(path, "w") as f:
            f.write(f'board = "{board}"\n')

    def test_edited_toml_is_picked_up(self):
        toml = os.path.join(self._tmpdir, ".agent-kanban.toml")
        self._toml(toml, "alpha")
        self.assertEqual(boards.resolve(cwd=self._tmpdir)[0], "alpha")
        self._toml(toml, "beta")
        os.utime(toml, (time.time() + 10, time.time() + 10))  # same size, later mtime
        self.assertEqual(boards.resolve(cwd=self._tmpdir)[0], "beta")

    def test_new_toml_is_picked_up(self):
        sub = os.path.join(self._tmpdir, "sub")
        os.makedirs(sub)
        self.assertEqual(boards.resolve(cwd=sub)[0], "default")
        self._toml(os.path.join(self._tmpdir, ".agent-kanban.toml"), "alpha")
        self.assertEqual(boards.resolve(cwd=sub)[0], "alpha")

    def test_new_git_repo_is_picked_up(self):
        repo = os.path.join(self._tmpdir, "myrepo")
        os.makedirs(repo)
        self.assertEqual(boards.resolve(cwd=repo)[0], "default")
        subprocess.run(["git", "init", repo], capture_output=True, check=True)
        self.assertEqual(boards.resolve(cwd=repo)[0], "myrepo")


class TestRenameBoardOpReplay(AuthzCase):
    """A rename must not break the replay of a call made before it."""

    def test_replay_after_rename_returns_the_stored_result(self):
        tid = self.fresh_task(board="alpha")
        with authz.use(self.principals["admin"]):
            first = k.update(tid, "OWNER", status="done", op_id="op-1")
        self.assertEqual(first["board"], "alpha")
        with authz.use(self.principals["admin"]):
            boards.rename_board("alpha", "gamma", "OWNER")
        with authz.use(self.principals["admin"]):
            again = k.update(tid, "OWNER", status="done", op_id="op-1")
        self.assertEqual(again["id"], first["id"])
        self.assertEqual(again["board"], "gamma")


class TestMetricsCacheEviction(TempDBTestCase):
    """The metrics cache must not keep one payload per (user, board) forever."""

    def test_expired_entries_are_dropped_when_a_new_one_is_stored(self):
        metrics._CACHE.clear()
        self.addCleanup(metrics._CACHE.clear)
        for i in range(50):
            metrics._CACHE[("db", f"board{i}", None, i)] = (0, time.time() - 1000, {})
        k.add_task("x")  # the schema
        metrics.compute(board="default")
        self.assertEqual(len(metrics._CACHE), 1)


if __name__ == "__main__":
    unittest.main()
