"""boards, presence."""

import os
import shutil
import subprocess
import tempfile
import unittest

from agent_kanban import core as k
from agent_kanban.core import boards
from tests.helpers import TempDBTestCase


class ResolveCase(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.mkdtemp(prefix="ak_resolve_")
        self._old_board = os.environ.get("KANBAN_BOARD")
        os.environ.pop("KANBAN_BOARD", None)
        boards._reset_cache()

    def tearDown(self):
        if self._old_board is None:
            os.environ.pop("KANBAN_BOARD", None)
        else:
            os.environ["KANBAN_BOARD"] = self._old_board
        boards._reset_cache()
        shutil.rmtree(self._tmpdir)

    def _git(self, *args, cwd):
        r = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r

    def test_explicit_wins(self):
        os.environ["KANBAN_BOARD"] = "envboard"
        self.assertEqual(boards.resolve("myboard"), ("myboard", "arg"))
        self.assertEqual(boards.resolve("*"), ("*", "arg"))

    def test_env(self):
        os.environ["KANBAN_BOARD"] = "alpha"
        self.assertEqual(boards.resolve(cwd=self._tmpdir), ("alpha", "env"))

    def test_toml(self):
        with open(os.path.join(self._tmpdir, ".agent-kanban.toml"), "w") as f:
            f.write('board = "tomlboard"\n')
        sub = os.path.join(self._tmpdir, "a", "b")
        os.makedirs(sub)
        board, source = boards.resolve(cwd=sub)
        self.assertEqual(board, "tomlboard")
        self.assertTrue(source.startswith("toml:"))

    def test_toml_beats_git(self):
        self._git("init", "repo", cwd=self._tmpdir)
        repo = os.path.join(self._tmpdir, "repo")
        with open(os.path.join(repo, ".agent-kanban.toml"), "w") as f:
            f.write('board = "tomlboard"\n')
        self.assertEqual(boards.resolve(cwd=repo)[0], "tomlboard")

    def test_git_repo(self):
        self._git("init", "myrepo", cwd=self._tmpdir)
        self.assertEqual(boards.resolve(cwd=os.path.join(self._tmpdir, "myrepo"))[0], "myrepo")

    def test_git_worktree_maps_to_main_repo(self):
        self._git("init", "main", cwd=self._tmpdir)
        main = os.path.join(self._tmpdir, "main")
        self._git("-c", "user.email=t@t", "-c", "user.name=t", "commit", "--allow-empty", "-m", "x", cwd=main)
        self._git("worktree", "add", "../wt", cwd=main)
        self.assertEqual(boards.resolve(cwd=os.path.join(self._tmpdir, "wt"))[0], "main")

    def test_default(self):
        self.assertEqual(boards.resolve(cwd=self._tmpdir), ("default", "default"))

    def test_invalid_names_raise(self):
        with self.assertRaises(ValueError):
            boards.resolve("Bad Name!")
        os.environ["KANBAN_BOARD"] = "Bad Name!"
        with self.assertRaises(ValueError):
            boards.resolve(cwd=self._tmpdir)

    def test_toml_non_string_board_raises_valueerror(self):
        with open(os.path.join(self._tmpdir, ".agent-kanban.toml"), "w") as f:
            f.write("board = 5\n")
        with self.assertRaises(ValueError):
            boards.resolve(cwd=self._tmpdir)

    def test_slugify(self):
        self.assertEqual(boards.slugify("Acme App"), "acme-app")
        self.assertEqual(boards.slugify(""), "default")
        self.assertEqual(boards.slugify("---"), "default")


class TestBoards(TempDBTestCase):
    def setUp(self):
        super().setUp()
        boards._reset_cache()

    def tearDown(self):
        boards._reset_cache()
        super().tearDown()

    def test_fresh_db_has_default_board(self):
        k.list_tasks()  # first use creates the schema, which seeds the 'default' board
        names = [b["name"] for b in boards.list_boards()]
        self.assertEqual(names, ["default"])

    def test_task_dicts_have_board(self):
        t = k.add_task("x")
        self.assertEqual(t["board"], "default")
        self.assertEqual(k.get_task(t["id"])["board"], "default")
        self.assertEqual(k.list_tasks()[0]["board"], "default")

    def test_lane_not_in_board_raises(self):
        with self.assertRaises(ValueError) as cm:
            k.add_task("x", lane="standin")
        self.assertIn("board add-lane", str(cm.exception))

    def test_add_lane_then_add_task(self):
        boards.add_lane("default", "qa")
        t = k.add_task("x", lane="qa")
        self.assertEqual(t["lane"], "qa")

    def test_add_lane_invalid_board_rejected(self):
        with self.assertRaises(ValueError):
            boards.add_lane("Bad Board!", "qa")
        self.assertNotIn("Bad Board!", [b["name"] for b in boards.list_boards()])

    def test_board_isolation(self):
        ta = k.add_task("in a", board="boarda")
        k.add_task("in b", board="boardb")
        self.assertEqual([t["id"] for t in k.list_tasks(board="boarda")], [ta["id"]])
        self.assertEqual([t["title"] for t in k.list_tasks(board="boardb")], ["in b"])
        self.assertEqual(len(k.list_tasks(board="*")), 2)
        # claim-next from boardb does not see boarda's task
        got = k.claim("W1", board="boardb")
        self.assertEqual(got["title"], "in b")
        # but claim-by-id ignores board
        got2 = k.claim("W2", ta["id"], board="boardb")
        self.assertEqual(got2["id"], ta["id"])

    def test_presence_per_board(self):
        k.add_task("ta", board="boarda")
        k.add_task("tb", board="boardb")
        k.heartbeat("MAIN", note="on a")  # resolved board = default (env)
        ta = k.list_tasks(board="boarda")[0]
        k.heartbeat("MAIN", ta["id"])
        tb = k.list_tasks(board="boardb")[0]
        k.heartbeat("MAIN", tb["id"])
        rows = k.agents(board="*")
        main_rows = [r for r in rows if r["name"] == "MAIN"]
        self.assertEqual({r["board"] for r in main_rows}, {"default", "boarda", "boardb"})
        a_rows = k.agents(board="boarda")
        self.assertEqual([(r["name"], r["board"]) for r in a_rows], [("MAIN", "boarda")])

    def test_rename_board(self):
        t = k.add_task("x")
        k.heartbeat("W1", t["id"])
        boards.rename_board("default", "acme", "OWNER")
        self.assertEqual(k.get_task(t["id"])["board"], "acme")
        self.assertEqual(k.get_task(t["id"])["id"], t["id"])
        names = [b["name"] for b in boards.list_boards()]
        self.assertEqual(names, ["acme"])
        rows = k.agents(board="acme")
        self.assertIn("W1", [r["name"] for r in rows])

    def test_rename_board_worker_rejected(self):
        k.list_tasks()
        with self.assertRaises(ValueError):
            boards.rename_board("default", "x", "W1")

    def test_rename_board_existing_target(self):
        k.add_task("x", board="other")
        with self.assertRaises(ValueError):
            boards.rename_board("default", "other", "OWNER")

    def test_rename_board_clears_resolve_cache(self):
        # resolve() caches results; after a rename the cached old name must not
        # survive — otherwise ensure_board silently recreates the old board.
        os.environ.pop("KANBAN_BOARD", None)
        old_cwd = os.getcwd()
        self.addCleanup(os.chdir, old_cwd)
        os.chdir(self._tmpdir)
        toml = os.path.join(self._tmpdir, ".agent-kanban.toml")
        with open(toml, "w") as f:
            f.write('board = "oldboard"\n')
        self.assertEqual(boards.resolve()[0], "oldboard")  # caches the result
        k.add_task("x")
        boards.rename_board("oldboard", "newboard", "OWNER")
        with open(toml, "w") as f:
            f.write('board = "newboard"\n')
        self.assertEqual(boards.resolve()[0], "newboard")
        k.add_task("y")
        self.assertNotIn("oldboard", [b["name"] for b in boards.list_boards()])

    def test_list_boards_counts(self):
        k.add_task("a")
        k.add_task("b", board="two")
        t = k.add_task("c", board="two")
        k.update(t["id"], "MAIN", status="done")
        counts = {b["name"]: b["counts"] for b in boards.list_boards()}
        self.assertEqual(counts["default"], {"todo": 1})
        self.assertEqual(counts["two"], {"todo": 1, "done": 1})


if __name__ == "__main__":
    unittest.main()
