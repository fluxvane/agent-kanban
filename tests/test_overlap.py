"""repo/path overlap warning. claim/update accept repo + paths (a glob
list); claiming warns (event + overlap_warning in the result, never blocks)
when another claimed/in_progress/waiting_ci task in the same repo has
overlapping paths.
"""

import json
import os
import subprocess
import sys
import unittest

from agent_kanban import core as k
from agent_kanban.core import pathglobs as pg
from tests.helpers import McpClient, TempDBTestCase


class TestPathGlobs(TempDBTestCase):
    def test_identical_globs_overlap(self):
        self.assertTrue(pg.glob_overlap("src/*.py", "src/*.py"))

    def test_literal_matches_wildcard(self):
        self.assertTrue(pg.glob_overlap("src/main.py", "src/*.py"))
        self.assertTrue(pg.glob_overlap("src/*.py", "src/main.py"))

    def test_directory_prefix_overlap(self):
        self.assertTrue(pg.glob_overlap("src/services/album/**", "src/services/album/state.py"))
        self.assertTrue(pg.glob_overlap("src/**", "src/x/y/z.py"))

    def test_disjoint_trees_do_not_overlap(self):
        self.assertFalse(pg.glob_overlap("src/services/album/**", "src/services/photo/**"))
        self.assertFalse(pg.glob_overlap("docs/**", "src/**"))

    def test_similar_names_at_a_segment_boundary_do_not_overlap(self):
        # "album" must not look like a prefix of the unrelated "album2" dir.
        self.assertFalse(pg.glob_overlap("src/services/album", "src/services/album2/state.py"))
        self.assertFalse(pg.glob_overlap("src/services/album/**", "src/services/album2/state.py"))

    def test_non_string_items_do_not_crash(self):
        self.assertFalse(pg.glob_overlap(123, None))
        self.assertTrue(pg.paths_overlap([123], ["**"]))

    def test_empty_pattern_never_overlaps(self):
        self.assertFalse(pg.glob_overlap("", "src/**"))

    def test_paths_overlap_missing_list_means_everything(self):
        self.assertTrue(pg.paths_overlap([], ["src/x.py"]))
        self.assertTrue(pg.paths_overlap(None, ["src/x.py"]))
        self.assertTrue(pg.paths_overlap([], []))

    def test_paths_overlap_any_pair(self):
        self.assertTrue(pg.paths_overlap(["docs/**", "src/a/*.py"], ["src/a/main.py"]))
        self.assertFalse(pg.paths_overlap(["docs/**"], ["src/a/main.py"]))


class TestClaimOverlapWarning(TempDBTestCase):
    def test_no_warning_when_no_other_task_in_repo(self):
        t = k.add_task("x")
        out = k.claim("W1", t["id"], repo="be-app", paths=["src/album/*.py"])
        self.assertNotIn("overlap_warning", out)

    def test_no_warning_for_different_repo(self):
        t1 = k.add_task("a")
        k.claim("W1", t1["id"], repo="be-app", paths=["src/album/*.py"])
        t2 = k.add_task("b")
        out = k.claim("W2", t2["id"], repo="fe-web", paths=["src/album/*.py"])
        self.assertNotIn("overlap_warning", out)

    def test_warns_on_overlapping_paths_same_repo(self):
        t1 = k.add_task("a")
        k.claim("W1", t1["id"], repo="be-app", paths=["src/album/*.py"])
        t2 = k.add_task("b")
        out = k.claim("W2", t2["id"], repo="be-app", paths=["src/album/state.py"])
        self.assertIn("overlap_warning", out)
        self.assertEqual(out["overlap_warning"][0]["id"], t1["id"])
        self.assertEqual(out["overlap_warning"][0]["assignee"], "W1")

    def test_every_overlapping_task_is_reported_even_with_identical_paths(self):
        a = k.add_task("a")
        b = k.add_task("b")
        k.claim("W1", a["id"], repo="be-app", paths=["src/album/*.py"])
        k.claim("W2", b["id"], repo="be-app", paths=["src/album/*.py"])
        c = k.add_task("c")
        out = k.claim("W3", c["id"], repo="be-app", paths=["src/album/state.py"])
        self.assertEqual({o["id"] for o in out["overlap_warning"]}, {a["id"], b["id"]})

    def test_no_warning_for_non_overlapping_paths_same_repo(self):
        t1 = k.add_task("a")
        k.claim("W1", t1["id"], repo="be-app", paths=["src/album/**"])
        t2 = k.add_task("b")
        out = k.claim("W2", t2["id"], repo="be-app", paths=["src/photo/**"])
        self.assertNotIn("overlap_warning", out)

    def test_no_paths_declared_treated_as_everything(self):
        t1 = k.add_task("a")
        k.claim("W1", t1["id"], repo="be-app")  # no paths -> assume whole repo
        t2 = k.add_task("b")
        out = k.claim("W2", t2["id"], repo="be-app", paths=["src/photo/**"])
        self.assertIn("overlap_warning", out)

    def test_overlap_does_not_block_the_claim(self):
        t1 = k.add_task("a")
        k.claim("W1", t1["id"], repo="be-app")
        t2 = k.add_task("b")
        out = k.claim("W2", t2["id"], repo="be-app")
        self.assertEqual(out["status"], "claimed")
        self.assertEqual(out["assignee"], "W2")

    def test_overlap_records_event(self):
        t1 = k.add_task("a")
        k.claim("W1", t1["id"], repo="be-app")
        t2 = k.add_task("b")
        k.claim("W2", t2["id"], repo="be-app")
        after = k.get_task(t2["id"], events_limit=10)
        ev = next(e for e in after["events"] if e["kind"] == "overlap_warning")
        self.assertIn(f"#{t1['id']}", ev["message"])

    def test_done_task_does_not_trigger_overlap(self):
        t1 = k.add_task("a")
        k.claim("W1", t1["id"], repo="be-app")
        k.update(t1["id"], "W1", status="done", report="shipped")
        t2 = k.add_task("b")
        out = k.claim("W2", t2["id"], repo="be-app")
        self.assertNotIn("overlap_warning", out)

    def test_review_task_does_trigger_overlap(self):
        # An open MR (status=review) still has files that aren't safely
        # touchable by someone else yet.
        t1 = k.add_task("a")
        k.claim("W1", t1["id"], repo="be-app")
        k.update(t1["id"], "W1", status="review", mr="be-app!1")
        t2 = k.add_task("b")
        out = k.claim("W2", t2["id"], repo="be-app")
        self.assertIn("overlap_warning", out)

    def test_different_board_same_repo_does_not_warn(self):
        t1 = k.add_task("a", board="boarda")
        k.claim("W1", t1["id"], repo="be-app", paths=["src/x.py"])
        t2 = k.add_task("b", board="boardb")
        out = k.claim("W2", t2["id"], repo="be-app", paths=["src/x.py"])
        self.assertNotIn("overlap_warning", out)

    def test_repo_is_redacted_like_add_task_and_update(self):
        secret = "glpat-" + "a" * 20
        t = k.add_task("a")
        k.claim("W1", t["id"], repo=secret)
        stored = k.get_task(t["id"])
        self.assertNotIn(secret, stored["repo"])
        self.assertIn("[REDACTED", stored["repo"])
        kinds = [e["kind"] for e in stored["events"]]
        self.assertIn("redacted", kinds)

    def test_non_string_path_item_rejected_cleanly(self):
        t = k.add_task("a")
        with self.assertRaises(ValueError):
            k.claim("W1", t["id"], repo="be-app", paths=[123, None])

    def test_non_string_path_item_rejected_on_update(self):
        t = k.add_task("a")
        k.claim("W1", t["id"])
        with self.assertRaises(ValueError):
            k.update(t["id"], "W1", repo="be-app", paths=[123])

    def test_claiming_by_lane_also_warns(self):
        t1 = k.add_task("a")
        k.claim("W1", t1["id"], repo="be-app")
        k.add_task("b")
        out = k.claim("W2", lane="worker", repo="be-app")
        self.assertIsNotNone(out)
        self.assertIn("overlap_warning", out)

    def test_update_can_set_repo_paths_without_triggering_warning(self):
        # Spec: overlap warning fires on claim, not on a plain update.
        t1 = k.add_task("a")
        k.claim("W1", t1["id"], repo="be-app")
        t2 = k.add_task("b")
        k.claim("W2", t2["id"])
        u = k.update(t2["id"], "W2", repo="be-app", paths=["**"])
        self.assertNotIn("overlap_warning", u)
        self.assertEqual(u["status"], "claimed")

    def test_reclaim_own_task_can_still_warn_against_others(self):
        t1 = k.add_task("a")
        k.claim("W1", t1["id"], repo="be-app")
        t2 = k.add_task("b")
        k.claim("W2", t2["id"])
        out = k.claim("W2", t2["id"], repo="be-app")  # reclaim + declare repo
        self.assertIn("overlap_warning", out)


class TestOverlapMcp(TempDBTestCase):
    def test_kanban_claim_repo_paths_and_warning(self):
        with McpClient(self.dbpath) as mcp:
            t1 = mcp.tool("kanban_add", title="a")
            mcp.tool("kanban_claim", agent="W1", id=t1["id"], repo="be-app", paths=["src/album/*.py"])
            t2 = mcp.tool("kanban_add", title="b")
            out = mcp.tool("kanban_claim", agent="W2", id=t2["id"], repo="be-app", paths=["src/album/state.py"])
        self.assertIn("overlap_warning", out)


class TestOverlapCli(TempDBTestCase):
    def _run(self, *args):
        return subprocess.run(
            [sys.executable, "-m", "agent_kanban", *args],
            capture_output=True,
            text=True,
            env={**os.environ, "KANBAN_DATABASE_URL": self.dbpath},
        )

    def test_claim_with_repo_and_paths_warns(self):
        self._run("add", "a")
        self._run("claim", "W1", "--id", "1", "--repo", "be-app", "--paths", "src/album/*.py")
        self._run("add", "b")
        r = self._run("claim", "W2", "--id", "2", "--repo", "be-app", "--paths", "src/album/state.py")
        self.assertEqual(r.returncode, 0, r.stderr)
        out = json.loads(r.stdout)
        self.assertIn("overlap_warning", out)

    def test_claim_no_overlap_no_warning_key(self):
        self._run("add", "a")
        self._run("claim", "W1", "--id", "1", "--repo", "be-app", "--paths", "docs/**")
        self._run("add", "b")
        r = self._run("claim", "W2", "--id", "2", "--repo", "be-app", "--paths", "src/**")
        out = json.loads(r.stdout)
        self.assertNotIn("overlap_warning", out)


if __name__ == "__main__":
    unittest.main()
