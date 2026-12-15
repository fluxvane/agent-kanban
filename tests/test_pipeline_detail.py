"""Why a pipeline failed, in the done-block message (#8042): the failing job's name and failure_reason
ride from the GitLab fetch through mr_state into the refusal, and a detail-less sync (a webhook) never
erases a recorded one."""

import unittest

from agent_kanban import core as k
from agent_kanban.integrations import gitlab as gl
from tests.helpers import TempDBTestCase

REF = "example-org/backend/web-app!42"


class TestFetchDetail(unittest.TestCase):
    def test_failed_pipeline_reads_the_failing_job(self):
        def http(url, tok):
            if url.endswith("/jobs"):
                return [
                    {"name": "build", "status": "success"},
                    {"name": "mr-check", "status": "failed", "failure_reason": "job_execution_timeout"},
                ]
            return {"state": "opened", "head_pipeline": {"id": 9, "status": "failed"}}

        out = gl.fetch_mr_state("gitlab.com", "g/p", 1, "tok", http=http)
        self.assertEqual(out["pipeline_detail"], "mr-check: job_execution_timeout")
        self.assertEqual(out["pipeline_status"], "failed")

    def test_non_failed_pipeline_never_asks_for_jobs(self):
        calls = []

        def http(url, tok):
            calls.append(url)
            return {"state": "opened", "head_pipeline": {"id": 9, "status": "running"}}

        out = gl.fetch_mr_state("gitlab.com", "g/p", 1, "tok", http=http)
        self.assertEqual(out["pipeline_detail"], "")
        self.assertEqual(len(calls), 1)

    def test_a_jobs_failure_keeps_the_mr_state(self):
        def http(url, tok):
            if url.endswith("/jobs"):
                raise OSError("down")
            return {"state": "opened", "head_pipeline": {"id": 9, "status": "failed"}}

        out = gl.fetch_mr_state("gitlab.com", "g/p", 1, "tok", http=http)
        self.assertEqual(out["pipeline_status"], "failed")
        self.assertEqual(out["pipeline_detail"], "")


class TestDoneBlockDetail(TempDBTestCase):
    def _task_with_mr(self):
        t = k.add_task("has an MR")
        k.claim("W1", t["id"])
        k.update(t["id"], "W1", mr=REF)
        return t

    def test_block_message_names_the_failing_job(self):
        t = self._task_with_mr()
        k.sync_mr_state(t["id"], REF, "opened", "failed", "mr-check: job_execution_timeout")
        with self.assertRaises(ValueError) as cm:
            k.update(t["id"], "W1", status="done")
        self.assertIn(f"{REF} (mr-check: job_execution_timeout)", str(cm.exception))

    def test_open_mr_without_detail_says_opened(self):
        t = self._task_with_mr()
        k.sync_mr_state(t["id"], REF, "opened", "running")
        with self.assertRaises(ValueError) as cm:
            k.update(t["id"], "W1", status="done")
        self.assertIn(f"{REF} (opened)", str(cm.exception))

    def test_detail_survives_a_sync_without_one(self):
        t = self._task_with_mr()
        k.sync_mr_state(t["id"], REF, "opened", "failed", "mr-check: job_execution_timeout")
        # a webhook-style sync (no detail) must not erase it, and reports no change when nothing else moved
        self.assertFalse(k.sync_mr_state(t["id"], REF, "opened", "failed"))
        link = next(link for link in k.get_task(t["id"])["links"] if link["ref"] == REF)
        self.assertEqual(link["pipeline_detail"], "mr-check: job_execution_timeout")

    def test_force_with_note_still_overrides(self):
        t = self._task_with_mr()
        k.sync_mr_state(t["id"], REF, "opened", "failed", "mr-check: job_execution_timeout")
        out = k.update(t["id"], "W1", status="done", note="infra timeout, verified locally", force=True)
        self.assertEqual(out["status"], "done")


if __name__ == "__main__":
    unittest.main()
