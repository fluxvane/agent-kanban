"""LAN binding (--host / --allow-host): the Host/Origin allowlist must accept
whatever address the operator explicitly opted in, while still rejecting
everything else (DNS rebinding)."""

import unittest

from agent_kanban import core as k
from agent_kanban.server import app as server
from tests.helpers import TempDBTestCase, WebServer


class TestAllowedHostsHelpers(unittest.TestCase):
    def test_normalize_bare_host_gets_port(self):
        self.assertEqual(server._normalize_host_entry("192.0.2.10", 8765), "192.0.2.10:8765")

    def test_normalize_host_with_port_kept(self):
        self.assertEqual(server._normalize_host_entry("example.internal:9000", 8765), "example.internal:9000")

    def test_normalize_bracketed_ipv6_gets_port(self):
        self.assertEqual(server._normalize_host_entry("[::1]", 8765), "[::1]:8765")

    def test_normalize_bracketed_ipv6_with_port_kept(self):
        self.assertEqual(server._normalize_host_entry("[2001:db8::1]:9000", 8765), "[2001:db8::1]:9000")

    def test_normalize_blank_entry_ignored(self):
        self.assertIsNone(server._normalize_host_entry("  ", 8765))

    def test_default_bind_only_trusts_loopback(self):
        hosts = server._compute_allowed_hosts("127.0.0.1", 8765)
        self.assertEqual(hosts, {"127.0.0.1:8765", "localhost:8765", "[::1]:8765"})

    def test_wildcard_bind_alone_does_not_widen_allowlist(self):
        # Binding 0.0.0.0 must not, by itself, trust every Host header — that
        # would defeat the point of the allowlist (DNS rebinding).
        hosts = server._compute_allowed_hosts("0.0.0.0", 8765)
        self.assertEqual(hosts, {"127.0.0.1:8765", "localhost:8765", "[::1]:8765"})

    def test_specific_bind_address_is_auto_trusted(self):
        # Binding a specific LAN interface is itself an explicit choice to
        # accept that address.
        hosts = server._compute_allowed_hosts("192.0.2.10", 8765)
        self.assertIn("192.0.2.10:8765", hosts)

    def test_allow_hosts_extends_wildcard_bind(self):
        hosts = server._compute_allowed_hosts("0.0.0.0", 8765, allow_hosts=["192.0.2.10"])
        self.assertIn("192.0.2.10:8765", hosts)
        self.assertIn("127.0.0.1:8765", hosts)

    def test_allow_hosts_does_not_trust_unlisted_hosts(self):
        hosts = server._compute_allowed_hosts("0.0.0.0", 8765, allow_hosts=["192.0.2.10"])
        self.assertNotIn("attacker.example:8765", hosts)

    def test_allow_host_hostname_is_case_insensitive(self):
        # The incoming Host header is lowercased by _guard(); an allow-host
        # entered with mixed case must still match it.
        hosts = server._compute_allowed_hosts("0.0.0.0", 8765, allow_hosts=["MyBox.local"])
        self.assertIn("mybox.local:8765", hosts)

    def test_bind_host_hostname_is_case_insensitive(self):
        hosts = server._compute_allowed_hosts("MyBox.local", 8765)
        self.assertIn("mybox.local:8765", hosts)


class TestRequireIpv4Host(unittest.TestCase):
    def test_ipv4_and_hostnames_pass(self):
        server.require_ipv4_host("127.0.0.1")
        server.require_ipv4_host("0.0.0.0")
        server.require_ipv4_host("192.0.2.10")
        server.require_ipv4_host("myhost.local")
        server.require_ipv4_host(None)

    def test_ipv6_literal_rejected(self):
        for bad in ("::1", "::", "[::1]", "2001:db8::1"):
            with self.assertRaises(ValueError):
                server.require_ipv4_host(bad)

    def test_make_server_rejects_ipv6_host_cleanly(self):
        with self.assertRaises(ValueError):
            server.make_server(0, host="::1")


class TestLanHostGuard(TempDBTestCase):
    def test_allow_host_accepted(self):
        with WebServer(allow_hosts=["192.0.2.10"]) as web:
            status, _, _ = web.request("GET", "/api/board", host=f"192.0.2.10:{web.port}")
        self.assertEqual(status, 200)

    def test_unlisted_host_still_rejected(self):
        with WebServer(allow_hosts=["192.0.2.10"]) as web:
            status, _, _ = web.request("GET", "/api/board", host=f"attacker.example:{web.port}")
        self.assertEqual(status, 403)

    def test_loopback_still_accepted_alongside_allow_host(self):
        with WebServer(allow_hosts=["192.0.2.10"]) as web:
            status, _, _ = web.request("GET", "/api/board", host=f"127.0.0.1:{web.port}")
        self.assertEqual(status, 200)

    def test_post_with_allow_host_origin_accepted(self):
        with WebServer(allow_hosts=["192.0.2.10"]) as web:
            status, _, _ = web.request(
                "POST",
                "/api/add",
                body={"title": "from-lan"},
                headers={"Origin": f"http://192.0.2.10:{web.port}"},
                host=f"192.0.2.10:{web.port}",
            )
        self.assertEqual(status, 200)
        self.assertEqual(len(k.list_tasks()), 1)

    def test_post_with_foreign_origin_still_rejected_even_with_allow_host(self):
        with WebServer(allow_hosts=["192.0.2.10"]) as web:
            status, _, _ = web.request(
                "POST",
                "/api/add",
                body={"title": "pwn"},
                headers={"Origin": "https://evil.example"},
                host=f"192.0.2.10:{web.port}",
            )
        self.assertEqual(status, 403)
        self.assertEqual(k.list_tasks(), [])


class TestMakeServerHostDefault(unittest.TestCase):
    def test_default_host_is_loopback(self):
        srv = server.make_server(0)
        try:
            self.assertEqual(srv.server_address[0], "127.0.0.1")
        finally:
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
