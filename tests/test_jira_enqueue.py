"""an anchor task entering a mapped status (or reopening) queues one Jira push in the same transaction."""

import json
import time

from agent_kanban import core as k
from agent_kanban.auth import authz
from agent_kanban.core import jira_outbox
from agent_kanban.integrations import merge_poller
from tests.authz_helpers import AuthzCase

PR = "https://github.com/acme/widgets/pull/42"


class TestJiraEnqueue(AuthzCase):
    def anchor(self, status_map=None, board="alpha", last_pushed=None, **task_kw):
        """A task linked to PROJ-1 on a board connected to Jira; returns its id."""
        status_map = {"done": {"id": "31", "name": "Done"}} if status_map is None else status_map
        self.sql(
            "INSERT INTO board_jira(board, cloud_id, project_key, status_map, updated_at) VALUES(%s,%s,%s,%s,%s) "
            "ON CONFLICT (board) DO UPDATE SET status_map=EXCLUDED.status_map",
            (board, "c" * 8, "PROJ", json.dumps(status_map), time.time()),
        )
        tid = self.fresh_task(board=board, **task_kw)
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

    def test_done_on_anchor_queues_one_row_with_closer(self):
        tid = self.anchor()
        self.assertEqual(self.sync(tid)["state"], "idle")
        self.move(tid, "done")
        row = self.sync(tid)
        self.assertEqual((row["state"], row["pending"], row["attempts"]), ("queued", "done", 0))
        self.assertEqual(row["pending_user_id"], self.users["owner"]["id"])
        self.assertLessEqual(row["next_at"], time.time())

    def test_child_and_unmapped_status_queue_nothing(self):
        tid = self.anchor()
        with self.as_system():
            child = k.add_task("child", board="alpha", parent_id=tid)["id"]
        self.move(child, "done")
        self.assertIsNone(self.sync(child))
        self.assertEqual(self.sync(tid)["state"], "idle")
        self.move(tid, "in_progress")  # not mappable
        self.move(tid, "review")  # mappable, but this board did not map it
        self.move(tid, "cancelled")  # same
        self.assertEqual(self.sync(tid)["state"], "idle")
        self.assertIsNone(self.sync(tid)["pending"])

    def test_optional_statuses_queue_when_mapped(self):
        tid = self.anchor({"done": {"id": "31", "name": "Done"}, "review": {"id": "21", "name": "In Review"}})
        self.move(tid, "review")
        self.assertEqual(self.sync(tid)["pending"], "review")

    def test_board_without_mapping_queues_nothing(self):
        tid = self.anchor(board="alpha")
        self.sql("DELETE FROM board_jira WHERE board=%s", ("alpha",))
        self.move(tid, "done")
        self.assertEqual(self.sync(tid)["state"], "idle")

    def test_done_twice_does_not_enqueue_again(self):
        tid = self.anchor()
        self.move(tid, "done")
        self.sql("UPDATE jira_sync SET state='idle', pending=NULL, pending_user_id=NULL WHERE task_id=%s", (tid,))
        self.move(tid, "done")  # same status again
        self.assertEqual(self.sync(tid)["state"], "idle")

    def test_already_pushed_status_is_not_requeued(self):
        tid = self.anchor(last_pushed="done")
        self.move(tid, "done")
        self.assertEqual(self.sync(tid)["state"], "idle")

    def test_reopen_queues_a_comment_not_a_transition(self):
        tid = self.anchor(last_pushed="done")
        self.move(tid, "done")
        self.move(tid, "in_progress")
        row = self.sync(tid)
        self.assertEqual((row["state"], row["pending"]), ("queued", "reopened"))
        self.assertEqual(row["pending_user_id"], self.users["owner"]["id"])

    def test_requeue_resets_attempts_and_error(self):
        tid = self.anchor()
        self.sql("UPDATE jira_sync SET state='failed', attempts=8, last_error_code='http_400' WHERE task_id=%s", (tid,))
        self.move(tid, "done")
        row = self.sync(tid)
        self.assertEqual((row["state"], row["attempts"], row["last_error_code"]), ("queued", 0, ""))

    def test_system_merge_close_uses_last_human_as_closer(self):
        tid = self.anchor()
        self.move(tid, "review", who="admin")  # newest human on the task
        with self.as_system():
            self.assertTrue(merge_poller.close_merged(tid, PR))
        row = self.sync(tid)
        self.assertEqual((row["state"], row["pending"]), ("queued", "done"))
        self.assertEqual(row["pending_user_id"], self.users["admin"]["id"])

    def test_system_merge_close_of_a_child_queues_nothing(self):
        tid = self.anchor()
        with self.as_system():
            child = k.add_task("child", board="alpha", parent_id=tid, status="review")["id"]
            self.assertTrue(merge_poller.close_merged(child, PR))
        self.assertIsNone(self.sync(child))
        self.assertEqual(self.sync(tid)["state"], "idle")

    def test_closer_stmt_picks_newest_human_event(self):
        tid = self.anchor()
        self.move(tid, "in_progress", who="editor")
        self.move(tid, "review", who="admin")
        with self.as_system():
            k.update(tid, "SYSTEM", note="bot")  # SYSTEM event has no user
        sql, args = jira_outbox.closer_stmt(tid)
        self.assertEqual(self.sql(sql, args)[0]["user_id"], self.users["admin"]["id"])

    def test_pending_for_ignores_bad_mapping_json(self):
        row = {"last_pushed": None, "status_map": "{not json"}
        self.assertIsNone(jira_outbox.pending_for(row, "review", "done"))
        self.assertIsNone(jira_outbox.pending_for(None, "review", "done"))
