"""worktree binding + Claude Code hooks (auto heartbeat, MR attach, session end)."""

import json
import os
import subprocess
import sys
import time

from agent_kanban import core as k
from agent_kanban.client import hooks, worktree
from tests.helpers import HANG_GUARD_SECS, TempDBTestCase


class HookCase(TempDBTestCase):
    def setUp(self):
        super().setUp()
        self.wt = os.path.join(self._tmpdir, "wt")
        os.makedirs(os.path.join(self.wt, "src"))
        self.task = k.add_task("bound task")
        k.claim("W7", self.task["id"])

    def bind(self, agent="W7"):
        return worktree.bind(self.wt, agent, self.task["id"])

    def bash(self, command, stdout, cwd=None):
        return {
            "hook_event_name": "PostToolUse",
            "cwd": cwd or os.path.join(self.wt, "src"),
            "tool_name": "Bash",
            "tool_input": {"command": command},
            "tool_response": {"stdout": stdout, "stderr": ""},
        }

    def kinds(self):
        return [e["kind"] for e in k.get_task(self.task["id"], events_limit=100)["events"]]


class TestWorktreeBinding(HookCase):
    def test_bind_find_unbind(self):
        out = self.bind()
        self.assertTrue(out["path"].endswith(".agent-kanban.toml"))
        b = worktree.find_binding(os.path.join(self.wt, "src"))
        self.assertEqual((b["agent"], b["task"]), ("W7", self.task["id"]))
        worktree.unbind(self.wt)
        self.assertIsNone(worktree.find_binding(self.wt))
        self.assertFalse(os.path.exists(out["path"]))

    def test_bind_keeps_board_and_board_resolution_still_works(self):
        with open(os.path.join(self.wt, ".agent-kanban.toml"), "w") as f:
            f.write('board = "default"\n')
        self.bind()
        text = open(os.path.join(self.wt, ".agent-kanban.toml")).read()
        self.assertIn('board = "default"', text)
        worktree.unbind(self.wt)
        self.assertIn('board = "default"', open(os.path.join(self.wt, ".agent-kanban.toml")).read())

    def test_root_file_without_agent_is_not_a_binding(self):
        with open(os.path.join(self._tmpdir, ".agent-kanban.toml"), "w") as f:
            f.write('board = "default"\n')
        self.assertIsNone(worktree.find_binding(os.path.join(self.wt, "src")))

    def test_bind_rejects_unknown_task_and_bad_agent(self):
        with self.assertRaises(ValueError):
            worktree.bind(self.wt, "W7", 9999)
        with self.assertRaises(ValueError):
            worktree.bind(self.wt, "bad name!", self.task["id"])

    def test_bind_adds_git_exclude(self):
        subprocess.run(["git", "init", "-q", self.wt], check=True)
        out = self.bind()
        self.assertTrue(out["git_exclude"].endswith(os.path.join("info", "exclude")))
        self.assertIn(".agent-kanban.toml", open(out["git_exclude"]).read().splitlines())
        status = subprocess.run(["git", "-C", self.wt, "status", "--porcelain"], capture_output=True, text=True).stdout
        self.assertNotIn(".agent-kanban.toml", status)
        self.bind()  # idempotent
        self.assertEqual(open(out["git_exclude"]).read().count(".agent-kanban.toml"), 1)


class TestPostToolUse(HookCase):
    def test_no_binding_is_a_cheap_noop(self):
        out = hooks.post_tool_use({"cwd": self._tmpdir, "tool_name": "Read"})
        self.assertEqual(out["action"], "noop")
        self.assertNotIn("heartbeat", self.kinds())

    def test_heartbeat_is_throttled(self):
        self.bind()
        before = k.get_task(self.task["id"])["lease_expires_at"]
        t0 = time.time()
        self.assertEqual(hooks.post_tool_use({"cwd": self.wt, "tool_name": "Edit"}, now=t0)["action"], "heartbeat")
        self.assertGreaterEqual(k.get_task(self.task["id"])["lease_expires_at"], before)
        self.assertEqual(hooks.post_tool_use({"cwd": self.wt, "tool_name": "Edit"}, now=t0 + 60)["reason"], "throttled")
        self.assertEqual(
            hooks.post_tool_use({"cwd": self.wt, "tool_name": "Edit"}, now=t0 + 301)["action"], "heartbeat"
        )
        self.assertEqual(self.kinds().count("heartbeat"), 2)

    def test_mr_url_attached_from_glab_output(self):
        self.bind()
        url = "https://gitlab.com/nera/be-app/-/merge_requests/1492"
        out = hooks.post_tool_use(self.bash("glab mr create --fill", f"Creating merge request...\n{url}\n"))
        self.assertIn("mr", out["action"])
        t = k.get_task(self.task["id"])
        self.assertIn(url, t["mrs"])
        self.assertEqual(t["status"], "claimed", "hooks never change status")

    def test_github_pr_and_git_push_view_link(self):
        self.bind()
        pr = "https://github.com/fluxvane/agent-kanban/pull/2"
        hooks.post_tool_use(self.bash("gh pr create --fill", pr))
        push = "remote: View merge request for feat:\nremote:   https://gitlab.com/g/r/-/merge_requests/7\n"
        hooks.post_tool_use(self.bash("git push -u origin feat", push))
        refs = [x["ref"] for x in k.get_task(self.task["id"])["links"]]
        self.assertEqual(refs, [pr, "https://gitlab.com/g/r/-/merge_requests/7"])

    def test_urls_ignored_for_unrelated_commands(self):
        self.bind()
        hooks.post_tool_use(
            self.bash("curl -s https://gitlab.com/g/r/-/merge_requests/9", "https://gitlab.com/g/r/-/merge_requests/9")
        )
        hooks.post_tool_use(
            self.bash("git push", "To create a merge request, visit:\n https://gitlab.com/g/r/-/merge_requests/new?x=1")
        )
        self.assertEqual(k.get_task(self.task["id"])["mrs"], "")

    def test_task_not_held_by_agent_is_left_alone(self):
        self.bind(agent="W8")  # binding says W8, but W7 holds the task
        out = hooks.post_tool_use({"cwd": self.wt, "tool_name": "Edit"})
        self.assertEqual(out["reason"], "task not held by agent")
        k.update(self.task["id"], "W7", status="done", report="x")
        self.bind()
        self.assertEqual(hooks.post_tool_use({"cwd": self.wt, "tool_name": "Edit"})["reason"], "task not held by agent")


class TestSessionEndAndRun(HookCase):
    def test_session_end_notes_without_touching_lease(self):
        self.bind()
        lease = k.get_task(self.task["id"])["lease_expires_at"]
        out = hooks.session_end({"cwd": self.wt, "reason": "logout"})
        self.assertEqual(out["action"], "session_end")
        t = k.get_task(self.task["id"])
        self.assertEqual(t["events"][0]["kind"], "session_end")
        self.assertIn("logout", t["events"][0]["message"])
        self.assertEqual(t["lease_expires_at"], lease)

    def test_run_never_raises(self):
        self.assertEqual(hooks.run("post-tool-use", "not json")["action"], "error")
        self.assertEqual(hooks.run("post-tool-use", "[]")["action"], "noop")

    def test_cli_hook_always_exits_zero(self):
        self.bind()
        env = {**os.environ, "KANBAN_DATABASE_URL": self.dbpath}
        for stdin in (json.dumps({"cwd": self.wt, "tool_name": "Edit"}), "garbage"):
            r = subprocess.run(
                [sys.executable, "-m", "agent_kanban", "hook", "post-tool-use"],
                input=stdin,
                capture_output=True,
                text=True,
                env=env,
                timeout=HANG_GUARD_SECS,
            )
            self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("heartbeat", self.kinds())

    def test_throttled_cli_hook_stays_off_the_heavy_imports(self):
        # The hook runs on every Claude tool call; a throttled one must not pay
        # for argparse/psycopg/core (~35 ms of a ~65 ms process).
        self.bind()
        hooks._mark("W7", self.task["id"], time.time())
        code = (
            "import json, os, sys\n"
            "def _exit(c):\n"
            "    print(json.dumps([m for m in ('argparse', 'psycopg', 'subprocess', 'agent_kanban.core')"
            " if m in sys.modules]))\n"
            "    sys.stdout.flush()\n"
            "    raise SystemExit(c)\n"
            "os._exit = _exit\n"
            "from agent_kanban.client import cli\n"
            "cli.main(['hook', 'post-tool-use'])\n"
        )
        r = subprocess.run(
            [sys.executable, "-c", code],
            input=json.dumps({"cwd": self.wt, "tool_name": "Edit"}),
            capture_output=True,
            text=True,
            env={**os.environ},
            timeout=HANG_GUARD_SECS,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout), [])
        self.assertEqual(self.kinds().count("heartbeat"), 0)


class TestInstallSettings(TempDBTestCase):
    def test_install_is_idempotent_and_keeps_other_hooks(self):
        path = os.path.join(self._tmpdir, "cfg", "settings.json")
        os.makedirs(os.path.dirname(path))
        other = {"matcher": "Write", "hooks": [{"type": "command", "command": "guard.py"}]}
        with open(path, "w") as f:
            json.dump({"theme": "dark", "hooks": {"PostToolUse": [other]}}, f)
        hooks.install(path, "/bin/agent-kanban")
        hooks.install(path, "/bin/agent-kanban")
        s = json.load(open(path))
        self.assertEqual(s["theme"], "dark")
        post = s["hooks"]["PostToolUse"]
        self.assertIn(other, post)
        self.assertEqual(sum(hooks.MARKER in json.dumps(g) for g in post), 1)
        self.assertEqual(len(s["hooks"]["SessionEnd"]), 1)
        self.assertTrue(any(f.startswith("settings.json.bak-agent-kanban-") for f in os.listdir(os.path.dirname(path))))
        hooks.uninstall(path)
        s = json.load(open(path))
        self.assertEqual(s["hooks"], {"PostToolUse": [other]})

    def test_dry_run_writes_nothing(self):
        path = os.path.join(self._tmpdir, "settings.json")
        hooks.install(path, "/bin/agent-kanban", dry_run=True)
        self.assertFalse(os.path.exists(path))

    def test_the_installed_command_carries_a_marker_the_cli_accepts(self):
        """The command we install must be recognisable (that is what the marker is for) and it
        must still run: the flag is not an argument of the hook."""
        from agent_kanban.client import cli

        path = os.path.join(self._tmpdir, "settings.json")
        hooks.install(path, "/bin/agent-kanban")
        s = json.load(open(path))
        cmd = s["hooks"]["PostToolUse"][0]["hooks"][0]["command"]
        self.assertIn(hooks.MARKER_FLAG, cmd)
        # argparse must not choke on it
        a = cli._parser().parse_args(cmd.split()[1:])
        self.assertEqual(a.event, "post-tool-use")
        # and the fast path (the one that runs on every Claude tool call) must ignore it
        calls = []
        real = cli._hook
        cli._hook = lambda event: calls.append(event)
        try:
            cli.main(cmd.split()[1:])
        finally:
            cli._hook = real
        self.assertEqual(calls, ["post-tool-use"])
