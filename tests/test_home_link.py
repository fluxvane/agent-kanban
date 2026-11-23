"""KANBAN_HOME_URL: the operator's own site, linked from the sign-in screen and the sidebar (`GET /auth/site`)."""

import os
import unittest
from pathlib import Path
from unittest import mock

from agent_kanban import config
from agent_kanban.server import app as server
from tests.helpers import WebServer

STATIC = Path(server.__file__).parent / "static"


class TestHomeLinkConfig(unittest.TestCase):
    def setUp(self):
        home = mock.patch.dict(os.environ, {"KANBAN_HOME": "/nonexistent-kanban-home"})
        home.start()
        self.addCleanup(home.stop)
        for var in ("KANBAN_HOME_URL", "KANBAN_HOME_LABEL"):
            os.environ.pop(var, None)
        config._reset_cache()
        self.addCleanup(config._reset_cache)

    def link(self, **env):
        with mock.patch.dict(os.environ, env):
            return config.home_link()

    def test_unset_means_no_link(self):
        self.assertEqual(self.link(), (None, None))

    def test_label_defaults_to_the_host(self):
        self.assertEqual(
            self.link(KANBAN_HOME_URL="https://acme.example.com/"), ("https://acme.example.com/", "acme.example.com")
        )

    def test_label_is_cleaned_and_capped(self):
        url, label = self.link(
            KANBAN_HOME_URL="https://acme.example.com", KANBAN_HOME_LABEL="  Acme\n\tSite " + "x" * 80
        )
        self.assertEqual(url, "https://acme.example.com")
        self.assertTrue(label.startswith("Acme Site x"))
        self.assertEqual(len(label), 60)

    def test_only_absolute_http_urls_become_links(self):
        for bad in (
            "javascript:alert(1)",
            "data:text/html,x",
            "//acme.example.com",
            "acme.example.com",
            "https://",
            "ftp://acme.example.com",
        ):
            self.assertEqual(self.link(KANBAN_HOME_URL=bad), (None, None), bad)


class TestHomeLinkRoute(unittest.TestCase):
    def test_public_even_when_auth_is_required(self):
        self.assertEqual(server.route_class("GET", "/auth/site"), "exempt")
        env = {"KANBAN_AUTH": "required", "KANBAN_HOME_URL": "https://acme.example.com", "KANBAN_HOME_LABEL": "Acme"}
        with mock.patch.dict(os.environ, env), WebServer() as web:
            status, _, body = web.request("GET", "/auth/site")
        self.assertEqual((status, body), (200, {"home_url": "https://acme.example.com", "home_label": "Acme"}))

    def test_ui_shows_it_in_the_sidebar_and_on_the_sign_in_screen(self):
        index = (STATIC / "index.html").read_text()
        auth_js = (STATIC / "auth.js").read_text()
        self.assertIn('id="home-link"', index)
        self.assertIn('id="home-label"', index)
        self.assertIn('fetch("/auth/site")', auth_js)
        self.assertIn("Back to ${s.home_label}", auth_js)
