"""The authorization tables stay in step with the code they annotate (server/app.py ROUTE_AUTH,
mcp_server.py TOOL_AUTH). Both modules point at this file: a new MCP tool without a class, or a class that
means nothing to the authorization layer, must fail here rather than ship."""

import unittest

from agent_kanban.auth import authz
from agent_kanban.client import mcp_server
from agent_kanban.server import app as server

CLASSES = {"any", "read", "write", "admin"}


class TestAuthorizationTables(unittest.TestCase):
    def test_every_mcp_tool_has_an_authorization_class_and_no_class_is_orphaned(self):
        self.assertEqual(set(mcp_server.TOOL_AUTH), set(mcp_server.TOOLS))

    def test_classes_are_the_ones_the_authorization_layer_knows(self):
        self.assertLessEqual(set(mcp_server.TOOL_AUTH.values()), CLASSES)
        self.assertLessEqual(set(server.ROUTE_AUTH.values()), CLASSES)
        self.assertEqual(set(authz.ACTIONS) | {"any"}, CLASSES)

    def test_a_route_nobody_annotated_is_not_exempt(self):
        for method, path in (("GET", "/api/new-thing"), ("POST", "/api/new-thing"), ("DELETE", "/api/board")):
            with self.subTest(route=f"{method} {path}"):
                self.assertIsNone(server.route_class(method, path))


if __name__ == "__main__":
    unittest.main()
