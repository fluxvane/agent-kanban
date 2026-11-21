"""A JSON-RPC request without a method is an Invalid Request (-32600), not a notification: the
client waits for a reply that a 202 never gives."""

import unittest

from tests.helpers import TempDBTestCase, WebServer


class TestMcpInvalidRequest(TempDBTestCase):
    def post(self, msg):
        with WebServer() as web:
            return web.request("POST", "/mcp", body=msg, headers={"Content-Type": "application/json"})

    def test_a_request_without_a_method_is_an_invalid_request(self):
        status, _, body = self.post({"jsonrpc": "2.0", "id": 13})
        self.assertEqual(status, 400)
        self.assertEqual(body["error"]["code"], -32600)
        self.assertIn("method", body["error"]["message"])

    def test_a_notification_is_still_accepted(self):
        status, _, body = self.post({"jsonrpc": "2.0", "method": "notifications/initialized"})
        self.assertEqual((status, body), (202, b""))

    def test_a_response_shaped_message_is_not_a_request(self):
        """A message with an id and a result but no method is not a request either."""
        status, _, body = self.post({"jsonrpc": "2.0", "id": 13, "result": {}})
        self.assertEqual(status, 400)
        self.assertEqual(body["error"]["code"], -32600)


if __name__ == "__main__":
    unittest.main()
