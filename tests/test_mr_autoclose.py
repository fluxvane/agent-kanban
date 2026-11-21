"""auto-close review tasks whose linked PR/MR is merged."""

import json
import os
import subprocess
import threading
import unittest
from unittest import mock

from agent_kanban import config
from agent_kanban import core as k
from agent_kanban.integrations import merge_poller
from tests.helpers import TempDBTestCase

GH_URL = "https://github.com/acme/widgets/pull/42"
GL_URL = "https://gitlab.example.com/acme/gadgets/-/merge_requests/7"


def _cp(stdout=""):
    return subprocess.CompletedProcess([], 0, stdout=stdout, stderr="")


class TestEnabled(TempDBTestCase):
    def tearDown(self):
        os.environ.pop("KANBAN_MERGE_POLLER", None)
        config._reset_cache()
        super().tearDown()

    def test_disabled_by_default(self):
        self.assertFalse(merge_poller.enabled())

    def test_enabled_via_env(self):
        os.environ["KANBAN_MERGE_POLLER"] = "1"
        self.assertTrue(merge_poller.enabled())
        os.environ["KANBAN_MERGE_POLLER"] = "0"
        self.assertFalse(merge_poller.enabled())

    def test_enabled_via_config_toml(self):
        os.makedirs(config.home(), exist_ok=True)
        with open(os.path.join(config.home(), "config.toml"), "w") as f:
            f.write("[merge_poller]\nenabled = true\n")
        config._reset_cache()
        self.assertTrue(merge_poller.enabled())


class TestPoll(TempDBTestCase):
    def _add_review_task(self, link):
        t = k.add_task("ship it", lane="worker", status="review", assignee="W1")
        k.update(t["id"], "OWNER", link=link)
        return t

    def _mock_run(self, states):
        """states: url -> {'stdout': ...}; missing url -> CLI binary not found."""
        calls = []

        def fake_run(argv, **kw):
            calls.append(argv)
            url = next((a for a in argv if a.startswith("http")), None)
            spec = states.get(url)
            if spec is None:
                raise FileNotFoundError(argv[0])
            return _cp(stdout=spec.get("stdout", ""))

        return calls, fake_run

    def test_merged_github_pr_closes_task(self):
        t = self._add_review_task(GH_URL)
        calls, fake = self._mock_run({GH_URL: {"stdout": json.dumps({"state": "MERGED"})}})
        with mock.patch.object(merge_poller.subprocess, "run", fake):
            merged = merge_poller.poll()
        self.assertEqual(merged, 1)
        self.assertEqual(calls[0][:3], ["gh", "pr", "view"])
        task = k.get_task(t["id"])
        self.assertEqual(task["status"], "done")
        kinds = [(e["agent"], e["kind"], e["message"]) for e in task["events"]]
        self.assertIn(("SYSTEM", "merged", GH_URL), kinds)

    def test_merged_gitlab_mr_closes_task_from_mr_state_without_spawning(self):
        t = self._add_review_task(GL_URL)
        k.sync_mr_state(t["id"], GL_URL, "merged", "success")
        calls, fake = self._mock_run({})
        with mock.patch.object(merge_poller.subprocess, "run", fake):
            merged = merge_poller.poll()
        self.assertEqual(merged, 1)
        self.assertEqual(calls, [])
        task = k.get_task(t["id"])
        self.assertEqual(task["status"], "done")
        self.assertIn(("SYSTEM", "merged", GL_URL), [(e["agent"], e["kind"], e["message"]) for e in task["events"]])

    def test_gitlab_mr_not_merged_or_not_synced_is_left_alone_without_spawning(self):
        opened = self._add_review_task(GL_URL)
        k.sync_mr_state(opened["id"], GL_URL, "opened", "running")
        closed_url = "https://gitlab.example.com/acme/gadgets/-/merge_requests/8"
        closed = self._add_review_task(closed_url)
        k.sync_mr_state(closed["id"], closed_url, "closed", "")
        unsynced = self._add_review_task("https://gitlab.example.com/acme/gadgets/-/merge_requests/9")
        calls, fake = self._mock_run({})
        with mock.patch.object(merge_poller.subprocess, "run", fake):
            self.assertEqual(merge_poller.poll(), 0)
        self.assertEqual(calls, [])
        for t in (opened, closed, unsynced):
            self.assertEqual(k.get_task(t["id"])["status"], "review")

    def test_gitlab_merged_state_for_other_ref_does_not_close(self):
        t = self._add_review_task(GL_URL)
        k.sync_mr_state(t["id"], "https://gitlab.example.com/acme/other/-/merge_requests/1", "merged", "")
        with mock.patch.object(merge_poller.subprocess, "run", self._mock_run({})[1]):
            self.assertEqual(merge_poller.poll(), 0)
        self.assertEqual(k.get_task(t["id"])["status"], "review")

    def test_one_spawn_per_github_task_and_none_for_gitlab(self):
        urls = [f"https://github.com/acme/widgets/pull/{n}" for n in range(1, 7)]
        for u in urls:
            self._add_review_task(u)
        for n in range(20, 25):
            gl = f"https://gitlab.example.com/acme/gadgets/-/merge_requests/{n}"
            k.sync_mr_state(self._add_review_task(gl)["id"], gl, "merged", "")
        calls, fake = self._mock_run({u: {"stdout": json.dumps({"state": "OPEN"})} for u in urls})
        with mock.patch.object(merge_poller.subprocess, "run", fake):
            self.assertEqual(merge_poller.poll(), 5)
        self.assertEqual(sorted(c[3] for c in calls), urls)
        self.assertTrue(all(c[0] == "gh" for c in calls))

    def test_failed_check_does_not_block_others(self):
        urls = [f"https://github.com/acme/widgets/pull/{n}" for n in range(1, 5)]
        tasks = [self._add_review_task(u) for u in urls]
        stdout = json.dumps({"state": "MERGED"})
        _, fake = self._mock_run({u: {"stdout": stdout} for u in urls[1:]})  # urls[0] -> FileNotFoundError
        with mock.patch.object(merge_poller.subprocess, "run", fake):
            self.assertEqual(merge_poller.poll(), 3)
        self.assertEqual([k.get_task(t["id"])["status"] for t in tasks], ["review", "done", "done", "done"])

    def test_github_checks_run_in_parallel_but_bounded(self):
        urls = [f"https://github.com/acme/widgets/pull/{n}" for n in range(1, 13)]
        for u in urls:
            self._add_review_task(u)
        lock = threading.Lock()
        state = {"now": 0, "peak": 0}
        pool_full = threading.Event()

        def fake_run(argv, **kw):
            with lock:
                state["now"] += 1
                state["peak"] = max(state["peak"], state["now"])
                if state["now"] >= merge_poller.MAX_WORKERS:
                    pool_full.set()
            # Hold the first workers until the pool is saturated, so the overlap
            # doesn't depend on how long a sleep happens to outlast thread start-up.
            pool_full.wait(timeout=60)
            with lock:
                state["now"] -= 1
            return _cp(stdout=json.dumps({"state": "MERGED"}))

        with mock.patch.object(merge_poller.subprocess, "run", fake_run):
            self.assertEqual(merge_poller.poll(), 12)
        self.assertEqual(state["peak"], merge_poller.MAX_WORKERS)
        self.assertEqual(merge_poller.MAX_WORKERS, 4)

    def test_open_pr_leaves_task_alone(self):
        t = self._add_review_task(GH_URL)
        _, fake = self._mock_run({GH_URL: {"stdout": json.dumps({"state": "OPEN"})}})
        with mock.patch.object(merge_poller.subprocess, "run", fake):
            merge_poller.poll()
        task = k.get_task(t["id"])
        self.assertEqual(task["status"], "review")
        self.assertNotIn("merged", [e["kind"] for e in task["events"]])

    def test_missing_cli_leaves_task_alone(self):
        t = self._add_review_task(GH_URL)
        _, fake = self._mock_run({})  # FileNotFoundError
        with mock.patch.object(merge_poller.subprocess, "run", fake):
            merge_poller.poll()
        self.assertEqual(k.get_task(t["id"])["status"], "review")

    def test_cli_error_exit_leaves_task_alone(self):
        t = self._add_review_task(GH_URL)
        _, fake = self._mock_run({GH_URL: {"stdout": ""}})
        with mock.patch.object(merge_poller.subprocess, "run", fake):
            merge_poller.poll()
        self.assertEqual(k.get_task(t["id"])["status"], "review")

    def test_non_url_mr_ref_skipped(self):
        t = self._add_review_task("acme!99")  # parses as kind 'mr' but has no URL
        calls, fake = self._mock_run({})
        with mock.patch.object(merge_poller.subprocess, "run", fake):
            merge_poller.poll()
        self.assertEqual(calls, [])
        self.assertEqual(k.get_task(t["id"])["status"], "review")

    def test_non_review_task_not_polled(self):
        t = k.add_task("wip", lane="worker")
        k.update(t["id"], "OWNER", link=GH_URL)
        calls, fake = self._mock_run({GH_URL: {"stdout": json.dumps({"state": "MERGED"})}})
        with mock.patch.object(merge_poller.subprocess, "run", fake):
            merge_poller.poll()
        self.assertEqual(calls, [])
        self.assertEqual(k.get_task(t["id"])["status"], "todo")


if __name__ == "__main__":
    unittest.main()
