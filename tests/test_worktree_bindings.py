"""Bound worktrees (#8038): claim/update carry the path, the compact shapes show it only when set,
worktree_bindings lists it, `worktree show` merges the board record with the on-disk bindings, and
`worktree gc` removes only done, clean, merged worktrees."""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from agent_kanban import core as k
from tests.helpers import TempDBTestCase


def git(cwd, *args):
    r = subprocess.run(
        ["git", "-C", str(cwd), "-c", "user.email=t@example.com", "-c", "user.name=T", *args],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert r.returncode == 0, (args, r.stderr)
    return r.stdout.strip()


class TestCoreBindings(TempDBTestCase):
    def test_claim_binds_the_worktree(self):
        t = k.add_task("work")
        claimed = k.claim("W1", t["id"], worktree="/tmp/wt-1")
        self.assertEqual(claimed["worktree"], "/tmp/wt-1")
        self.assertEqual(k.compact(claimed)["worktree"], "/tmp/wt-1")
        self.assertEqual(k.compact_list_item(k.list_tasks()[0])["worktree"], "/tmp/wt-1")
        self.assertEqual(k.get_task(t["id"])["worktree"], "/tmp/wt-1")

    def test_plain_tasks_pay_nothing(self):
        t = k.add_task("plain")
        claimed = k.claim("W1", t["id"])
        self.assertEqual(claimed["worktree"], "")
        self.assertNotIn("worktree", k.compact(claimed))
        self.assertNotIn("worktree", k.compact_list_item(k.list_tasks()[0]))
        # and a table without any bound worktree has no such column
        items = [k.compact_list_item(r) for r in k.list_tasks()]
        self.assertNotIn("worktree", k.list_table(items)["columns"])

    def test_update_sets_and_clears(self):
        t = k.add_task("work")
        k.claim("W1", t["id"], worktree="/tmp/wt-1")
        self.assertEqual(k.update(t["id"], "W1", worktree="/tmp/wt-2")["worktree"], "/tmp/wt-2")
        self.assertEqual(k.update(t["id"], "W1", worktree="")["worktree"], "")
        # an unrelated update leaves the binding alone
        k.update(t["id"], "W1", worktree="/tmp/wt-3")
        self.assertEqual(k.update(t["id"], "W1", note="progress")["worktree"], "/tmp/wt-3")

    def test_worktree_bindings_lists_only_bound_tasks(self):
        a = k.add_task("bound")
        k.add_task("unbound")
        k.claim("W1", a["id"], worktree="/tmp/wt-a")
        rows = k.worktree_bindings()
        self.assertEqual(
            [(r["id"], r["worktree"], r["status"], r["assignee"]) for r in rows],
            [(a["id"], "/tmp/wt-a", "claimed", "W1")],
        )

    def test_invalid_worktree_paths(self):
        t = k.add_task("work")
        for bad in (5, "x" * 1025, "a\tb", "a\nb"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    k.claim("W1", t["id"], worktree=bad)
        # nothing was claimed by the failed attempts
        self.assertEqual(k.get_task(t["id"])["status"], "todo")
        with self.assertRaises(ValueError):
            k.update(t["id"], "W1", worktree=5)


class CliCase(TempDBTestCase):
    def _run(self, *args, cwd=None):
        return subprocess.run(
            [sys.executable, "-m", "agent_kanban", *args],
            capture_output=True,
            text=True,
            cwd=cwd,
            env={**os.environ, "KANBAN_DATABASE_URL": self.dbpath},
            timeout=120,
        )

    def _repo(self, *branches):
        d = Path(tempfile.mkdtemp(prefix="ak_wt_"))
        self.addCleanup(lambda: shutil.rmtree(d, ignore_errors=True))
        git(d, "init", "-b", "main")
        (d / "f.txt").write_text("one\n")
        git(d, "add", ".")
        git(d, "commit", "-m", "base")
        for name in branches:
            git(d, "worktree", "add", "-b", name, str(d.parent / (d.name + "-" + name)))
        return d


class TestClaimBinds(CliCase):
    def test_claim_worktree_writes_the_binding_and_show_lists_it(self):
        with tempfile.TemporaryDirectory() as d:
            wt = Path(d) / "wt"
            wt.mkdir()
            t = k.add_task("via cli")
            r = self._run("claim", "W1", "--id", str(t["id"]), "--worktree", str(wt))
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn(str(wt), r.stdout)  # the claim answer carries the bound path
            binding = (wt / ".agent-kanban.toml").read_text()
            self.assertIn("W1", binding)
            self.assertIn(str(t["id"]), binding)
            self.assertEqual(k.get_task(t["id"])["worktree"], str(wt))

            r = self._run("worktree", "show")
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn(f"#{t['id']} W1 {wt} (claimed)", r.stdout)
            r = self._run("worktree", "show", "--json")
            rows = json.loads(r.stdout)
            self.assertTrue(any(row["path"] == str(wt) and row["task"] == t["id"] for row in rows), rows)

    def test_claim_worktree_rejects_a_missing_directory(self):
        t = k.add_task("via cli")
        r = self._run("claim", "W1", "--id", str(t["id"]), "--worktree", "/nonexistent/wt-x")
        self.assertNotEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(k.get_task(t["id"])["status"], "todo")

    def test_update_worktree_and_clear(self):
        with tempfile.TemporaryDirectory() as d:
            wt = Path(d) / "wt"
            wt.mkdir()
            t = k.add_task("via cli")
            k.claim("W1", t["id"])
            r = self._run("update", str(t["id"]), "W1", "--worktree", str(wt))
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(k.get_task(t["id"])["worktree"], str(wt))
            self.assertTrue((wt / ".agent-kanban.toml").is_file())
            r = self._run("update", str(t["id"]), "W1", "--clear-worktree")
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(k.get_task(t["id"])["worktree"], "")
            r = self._run("update", str(t["id"]), "W1", "--worktree", str(wt), "--clear-worktree")
            self.assertNotEqual(r.returncode, 0, r.stdout + r.stderr)


class TestWorktreeGc(CliCase):
    def _done_task_in(self, main, branch, *, dirty=False, commit=False):
        wt = main.parent / (main.name + "-" + branch)
        t = k.add_task(f"in {branch}")
        r = self._run("claim", "W1", "--id", str(t["id"]), "--worktree", str(wt))
        self.assertEqual(r.returncode, 0, r.stderr)
        if dirty or commit:
            (wt / "f.txt").write_text("changed\n")
        if commit:
            git(wt, "add", ".")
            git(wt, "commit", "-m", "worktree work")
        k.update(t["id"], "W1", status="done", note="finished")
        return t, wt

    def test_gc_removes_a_done_clean_merged_worktree(self):
        main = self._repo("wt1")
        t, wt = self._done_task_in(main, "wt1")
        r = self._run("worktree", "gc")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(f"would remove #{t['id']} {wt}", r.stdout)
        self.assertTrue(wt.is_dir(), "a dry run removes nothing")
        self.assertEqual(k.get_task(t["id"])["worktree"], str(wt))

        r = self._run("worktree", "gc", "--apply")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(f"removed #{t['id']} {wt}", r.stdout)
        self.assertFalse(wt.exists())
        self.assertEqual(k.get_task(t["id"])["worktree"], "")

    def test_gc_skips_dirty_and_unmerged_worktrees(self):
        main = self._repo("dirty", "unmerged", "live")
        td, wtd = self._done_task_in(main, "dirty", dirty=True)
        tu, wtu = self._done_task_in(main, "unmerged", commit=True)
        # a live claim (never finished): gc must not even consider it
        tl = k.add_task("still working")
        wtl = main.parent / (main.name + "-live")
        self.assertEqual(self._run("claim", "W1", "--id", str(tl["id"]), "--worktree", str(wtl)).returncode, 0)

        r = self._run("worktree", "gc", "--apply")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(f"skip #{td['id']} {wtd}: uncommitted changes", r.stdout)
        self.assertIn(f"skip #{tu['id']} {wtu}: not merged into", r.stdout)
        self.assertNotIn(f"#{tl['id']}", r.stdout)
        self.assertTrue(wtd.is_dir() and wtu.is_dir() and wtl.is_dir())
        self.assertEqual(k.get_task(td["id"])["worktree"], str(wtd))

    def test_gc_clears_the_binding_of_an_unassigned_done_task(self):
        # Regression: the clear used the worker name "gc", which check_update refuses for an
        # unassigned task — after the directory was already removed, aborting the sweep.
        main = self._repo("wt1")
        t, wt = self._done_task_in(main, "wt1")
        k.update(t["id"], "MAIN", assignee="")
        r = self._run("worktree", "gc", "--apply")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(f"removed #{t['id']} {wt}", r.stdout)
        self.assertFalse(wt.exists())
        self.assertEqual(k.get_task(t["id"])["worktree"], "")

    def test_gc_in_remote_mode_is_refused(self):
        main = self._repo("wt1")
        t, wt = self._done_task_in(main, "wt1")
        with tempfile.TemporaryDirectory() as home:
            env = {
                **os.environ,
                "KANBAN_HOME": home,
                "KANBAN_URL": "http://127.0.0.1:9",
                "KANBAN_TOKEN": "akt_" + "x" * 32,
            }
            env.pop("KANBAN_DATABASE_URL", None)
            r = subprocess.run(
                [sys.executable, "-m", "agent_kanban", "worktree", "gc"],
                capture_output=True,
                text=True,
                env=env,
                timeout=60,
            )
        self.assertNotEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("not available in remote mode", r.stdout + r.stderr)
        self.assertTrue(wt.is_dir())


if __name__ == "__main__":
    unittest.main()
