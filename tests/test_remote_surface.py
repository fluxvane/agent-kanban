"""The remote surface cannot silently drift from what the clients call.

cli.py, mcp_server.py and hooks.py call core/boards functions; in remote mode each of those is either an RPC
(rpc.WHITELIST), a pure local helper (rpc.LOCAL_PURE), or the command is an operator tool refused in remote
mode (remote.LOCAL_ONLY_COMMANDS). A new call or command that nobody classified fails here.
"""

import ast
import unittest
from pathlib import Path

from agent_kanban import core
from agent_kanban.client import cli, remote
from agent_kanban.server import rpc

SRC = Path(__file__).resolve().parent.parent / "src" / "agent_kanban"

CORE_OK = set(rpc.CORE) | set(rpc.HOOK) | rpc.LOCAL_PURE["core"]
BOARDS_OK = set(rpc.BOARDS) | rpc.LOCAL_PURE["boards"]
# receiver names that stand for `core` / `boards` in each client module
RECEIVERS = {
    "client/cli.py": {"k": CORE_OK, "boards": BOARDS_OK},
    "client/mcp_server.py": {"k": CORE_OK, "boards": BOARDS_OK},
    "client/hooks.py": {"core": CORE_OK, "rc": CORE_OK, "boards": BOARDS_OK},
    "client/worktree.py": {"core": CORE_OK},
}


def attribute_uses(path, receivers, source=None):
    tree = ast.parse(source if source is not None else (SRC / path).read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id in receivers:
            yield node.value.id, node.attr, node.lineno


class TestSurface(unittest.TestCase):
    def test_every_core_or_boards_call_in_the_clients_is_classified(self):
        seen = 0
        for path, receivers in RECEIVERS.items():
            for recv, attr, line in attribute_uses(path, receivers):
                seen += 1
                with self.subTest(where=f"{path}:{line}", call=f"{recv}.{attr}"):
                    self.assertIn(
                        attr,
                        receivers[recv],
                        f"{path}:{line} uses {recv}.{attr}, which is neither in rpc.WHITELIST nor rpc.LOCAL_PURE: "
                        "whitelist it (server-meaningful task operation) or keep the command local-only",
                    )
        self.assertGreater(seen, 40, "the scan found almost nothing: the client modules were restructured")

    def test_read_only_and_op_id_tables_match_the_whitelist_and_core(self):
        import inspect

        self.assertLessEqual(set(rpc.READ_ONLY), set(rpc.WHITELIST))
        for fn, pos in rpc.OP_ID_ARG.items():
            self.assertIn(fn, rpc.CORE, fn)
            params = list(inspect.signature(getattr(core, fn)).parameters)
            self.assertEqual(params[pos], "op_id", fn)

    def test_the_scan_flags_a_client_that_starts_calling_an_unclassified_function(self):
        """The guard above is only worth something if it can fail: feed it clients that went astray."""
        receivers = RECEIVERS["client/cli.py"]
        astray = "def f():\n    k.reap()\n    k.conn()\n    boards.sneaky()\n    k.claim('a')\n    boards.resolve()\n"
        flagged = [
            attr
            for recv, attr, _ in attribute_uses("client/cli.py", receivers, source=astray)
            if attr not in receivers[recv]
        ]
        self.assertEqual(flagged, ["reap", "conn", "sneaky"])

    def test_whitelist_names_exist_and_pure_helpers_are_not_rpcs(self):
        from agent_kanban.core import boards

        for name in rpc.CORE:
            self.assertTrue(callable(getattr(core, name)), name)
        for name in rpc.BOARDS:
            self.assertTrue(callable(getattr(boards, name)), name)
        for name in rpc.HOOK:
            self.assertTrue(callable(getattr(rpc, name)), name)
        self.assertFalse(set(rpc.CORE) & rpc.LOCAL_PURE["core"])
        for name in rpc.LOCAL_PURE["core"]:
            self.assertTrue(hasattr(core, name), name)

    def test_nothing_operator_shaped_is_exposed(self):
        banned = {"reap", "conn", "migrate", "gc", "sync_mr_state", "set_mr_state", "task_board", "run", "main"}
        self.assertFalse(banned & set(rpc.WHITELIST))
        self.assertFalse({n for n in rpc.WHITELIST if n.startswith("_") or ".." in n})

    def test_every_cli_command_is_remote_or_declared_local_only(self):
        sub = next(a for a in cli._parser()._actions if a.dest == "cmd")
        commands = set(sub.choices)
        classified = set(remote.REMOTE_COMMANDS) | set(remote.LOCAL_ONLY_COMMANDS)
        self.assertEqual(
            commands, classified, "classify new CLI commands in remote.REMOTE_COMMANDS / LOCAL_ONLY_COMMANDS"
        )
        self.assertFalse(set(remote.REMOTE_COMMANDS) & set(remote.LOCAL_ONLY_COMMANDS))

    def test_modules_imported_by_the_cli_are_classified(self):
        tree = ast.parse((SRC / "client" / "cli.py").read_text(encoding="utf-8"))
        modules = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module and node.module.startswith("agent_kanban"):
                pkg = SRC.joinpath(*node.module.split(".")[1:])
                if pkg.is_dir():  # `from agent_kanban.client import hooks`: the names are modules
                    modules |= {a.name for a in node.names if not a.name.startswith("__")}
                else:  # `from agent_kanban.client.doctor import main`: the module is the leaf
                    modules.add(pkg.name)
        known = set(remote.CLIENT_MODULES) | set(remote.OPERATOR_MODULES)
        self.assertEqual(modules - known, set(), "classify new modules in remote.CLIENT_MODULES / OPERATOR_MODULES")


if __name__ == "__main__":
    unittest.main()
