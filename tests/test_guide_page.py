"""/guide and /privacy: the public setup and privacy pages of a hosted server, and the pointers to them."""

import json
import os
import re
import unittest
from pathlib import Path
from unittest import mock

from agent_kanban.server import app as server
from tests.helpers import WebServer
from tests.test_remote_e2e import RemoteCase, remote_env

STATIC = Path(__file__).resolve().parent.parent / "src" / "agent_kanban" / "server" / "static"


class TestGuidePage(unittest.TestCase):
    def test_served_without_credentials_even_when_auth_is_required(self):
        self.assertEqual(server.route_class("GET", "/guide"), "exempt")
        with mock.patch.dict(os.environ, {"KANBAN_AUTH": "required"}), WebServer() as web:
            status, headers, body = web.request("GET", "/guide")
        self.assertEqual(status, 200, body)
        self.assertTrue(headers["Content-Type"].startswith("text/html"))
        page = body.decode()
        for needle in (
            "claude mcp add",
            "/mcp",
            "agent-kanban login",
            "--token-stdin",
            "plugin install",
            "X-Kanban-Board",
        ):
            self.assertIn(needle, page)

    def test_documents_the_markdown_subset_and_the_two_tools(self):
        with WebServer() as web:
            _, _, body = web.request("GET", "/guide")
        page = body.decode()
        for needle in ("Markdown in descriptions and notes", "kanban_render", "kanban_attach", "| --- | --- |"):
            self.assertIn(needle, page)

    def test_strict_csp_and_no_inline_script(self):
        with WebServer() as web:
            _, headers, body = web.request("GET", "/guide")
            js_status, _, _ = web.request("GET", "/static/guide.js")
        self.assertIn("script-src 'self'", headers.get("Content-Security-Policy", ""))
        self.assertEqual(headers.get("X-Frame-Options"), "DENY")
        scripts = re.findall(rb"<script\b([^>]*)>(.*?)</script>", body, re.S)
        self.assertTrue(scripts, "the copy buttons and server URL come from /static/guide.js")
        for attrs, inline in scripts:
            self.assertIn(b"src=", attrs)
            self.assertEqual(inline.strip(), b"")
        self.assertEqual(js_status, 200)

    def test_a_link_from_another_site_opens_it_but_framing_does_not(self):
        nav = {"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document"}
        with WebServer() as web:
            self.assertEqual(web.request("GET", "/guide", headers=nav)[0], 200)
            self.assertEqual(web.request("GET", "/guide", headers={**nav, "Sec-Fetch-Dest": "iframe"})[0], 403)


class TestPrivacyPage(unittest.TestCase):
    def test_served_publicly_even_when_auth_is_required(self):
        self.assertEqual(server.route_class("GET", "/privacy"), "exempt")
        with mock.patch.dict(os.environ, {"KANBAN_AUTH": "required"}), WebServer() as web:
            status, headers, body = web.request("GET", "/privacy")
        self.assertEqual(status, 200, body)
        self.assertTrue(headers["Content-Type"].startswith("text/html"))
        self.assertIn("script-src 'self'", headers.get("Content-Security-Policy", ""))
        self.assertEqual(headers.get("X-Frame-Options"), "DENY")
        page = body.decode()
        for needle in (
            "Privacy Policy",
            "Data we process",
            "Retention",
            "github.com/fluxvane/agent-kanban/security/policy",
            "/static/brand.css",
        ):
            self.assertIn(needle, page)
        self.assertNotIn("{{VERSION}}", page)
        self.assertNotRegex(body, rb"<script\b")

    def test_linked_from_the_public_and_sign_in_pages(self):
        for asset in ("guide.html", "consent.html"):
            with self.subTest(asset=asset):
                self.assertIn('href="/privacy"', (STATIC / asset).read_text(encoding="utf-8"))
        self.assertIn('href: "/privacy"', (STATIC / "auth.js").read_text(encoding="utf-8"))

    def test_a_link_from_another_site_opens_it_but_framing_does_not(self):
        nav = {"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document"}
        with WebServer() as web:
            self.assertEqual(web.request("GET", "/privacy", headers=nav)[0], 200)
            self.assertEqual(web.request("GET", "/privacy", headers={**nav, "Sec-Fetch-Dest": "iframe"})[0], 403)


class TestLoginPointsAtTheGuide(RemoteCase):
    def test_login_prints_the_next_steps_with_the_guide_url(self):
        r = self.cli(
            "login",
            "--url",
            self.url,
            "--token-stdin",
            stdin=self.bearers["wtoken"] + "\n",
            env=remote_env(None, None, self.home),
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(f"{self.url}/guide", r.stdout)
        self.assertIn("claude mcp add kanban -s user -- agent-kanban mcp", r.stdout)
        self.assertNotIn(self.bearers["wtoken"], r.stdout + r.stderr)


class TestPluginMarketplace(unittest.TestCase):
    """The repo is its own plugin marketplace: `claude plugin marketplace add fluxvane/agent-kanban` then
    `claude plugin install agent-kanban@agent-kanban` installs the skill, the MCP server and the hook."""

    REPO = Path(__file__).resolve().parent.parent

    def test_the_marketplace_lists_the_plugin_directory(self):
        market = json.loads((self.REPO / ".claude-plugin" / "marketplace.json").read_text(encoding="utf-8"))
        self.assertEqual(market["name"], "agent-kanban")
        self.assertTrue(market["owner"]["name"])
        [entry] = market["plugins"]
        self.assertEqual(entry["source"], "./plugin")
        manifest = json.loads((self.REPO / "plugin" / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))
        self.assertEqual(entry["name"], manifest["name"])
        self.assertTrue((self.REPO / "plugin" / ".mcp.json").is_file())
        self.assertTrue((self.REPO / "plugin" / "skills" / "agent-kanban" / "SKILL.md").is_file())


if __name__ == "__main__":
    unittest.main()
