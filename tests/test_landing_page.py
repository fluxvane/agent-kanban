"""The public home page of a hosted server (KANBAN_LANDING_PAGE): who gets it instead of the board, and what search
engines and AI assistants read: robots.txt, sitemap.xml, llms.txt, canonical address, structured data."""

import gzip
import html
import http.client
import json
import os
import re
import struct
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest import mock

from agent_kanban import __version__
from agent_kanban.auth import sessions
from agent_kanban.server import app as server
from agent_kanban.server.routes import landing
from tests.helpers import HANG_GUARD_SECS, WebServer

STATIC = Path(__file__).resolve().parent.parent / "src" / "agent_kanban" / "server" / "static"
ORIGIN = "https://kanban.example.com"
ON = {"KANBAN_AUTH": "required", "KANBAN_PUBLIC_URL": ORIGIN, "KANBAN_LANDING_PAGE": "1"}
FILES = ("/robots.txt", "/sitemap.xml", "/llms.txt")
SHELL = b"/static/app.js"
LANDING = b"/static/home.css"


def image_size(b):
    """(width, height) of a lossy, lossless or extended WebP; None for another format."""
    if b[:4] != b"RIFF" or b[8:12] != b"WEBP":
        return None
    if b[12:16] == b"VP8 ":
        w, h = struct.unpack("<HH", b[26:30])
        return w & 0x3FFF, h & 0x3FFF
    if b[12:16] == b"VP8L":
        bits = int.from_bytes(b[21:25], "little")
        return (bits & 0x3FFF) + 1, (bits >> 14 & 0x3FFF) + 1
    return int.from_bytes(b[24:27], "little") + 1, int.from_bytes(b[27:30], "little") + 1


def text_of(fragment):
    return " ".join(html.unescape(re.sub(r"<[^>]+>", "", fragment)).split())


class LandingCase(unittest.TestCase):
    env = ON

    def setUp(self):
        patch = mock.patch.dict(os.environ, self.env)
        patch.start()
        self.addCleanup(patch.stop)
        for name in ("KANBAN_AUTH", "KANBAN_PUBLIC_URL", "KANBAN_LANDING_PAGE"):
            if name not in self.env:
                os.environ.pop(name, None)
        self.web = WebServer().__enter__()
        self.addCleanup(self.web.__exit__)

    def get(self, path, method="GET", **headers):
        return self.web.request(method, path, headers={k.replace("_", "-"): v for k, v in headers.items()})

    def raw(self, method, path, headers=None):
        """Without WebServer.request()'s own Accept-Encoding header and its JSON parsing."""
        conn = http.client.HTTPConnection("127.0.0.1", self.web.port, timeout=HANG_GUARD_SECS)
        self.addCleanup(conn.close)
        conn.request(method, path, headers=headers or {})
        res = conn.getresponse()
        return res.status, dict(res.getheaders()), res.read()


class TestWhoSeesIt(LandingCase):
    def test_a_visitor_without_a_session_gets_the_home_page(self):
        status, headers, body = self.get("/")
        self.assertEqual(status, 200)
        self.assertIn(LANDING, body)
        self.assertNotIn(SHELL, body)
        self.assertIn("Cookie", headers["Vary"])
        self.assertIn("script-src 'self'", headers["Content-Security-Policy"])
        self.assertEqual(headers["X-Frame-Options"], "DENY")

    def test_a_session_cookie_gets_the_board(self):
        _, headers, body = self.get("/", Cookie=f"{sessions.cookie_name()}=whatever")
        self.assertIn(SHELL, body)
        self.assertIn("Cookie", headers["Vary"])

    def test_the_cached_home_page_is_not_confirmed_after_signing_in(self):
        etag = self.get("/")[1]["ETag"]
        self.assertEqual(self.get("/", If_None_Match=etag)[0], 304)
        status, _, body = self.get("/", If_None_Match=etag, Cookie=f"{sessions.cookie_name()}=whatever")
        self.assertEqual(status, 200)
        self.assertIn(SHELL, body)

    def test_links_into_the_board_still_open_the_sign_in_screen(self):
        for path in ("/?board=alpha", "/?tab=board&task=7", "/?signin=1", "/?connect=github", "/?new=", "/index.html"):
            with self.subTest(path=path):
                self.assertIn(SHELL, self.get(path)[2])

    def test_campaign_parameters_do_not_hide_the_home_page(self):
        for path in ("/?", "/?utm_source=x&utm_medium=y", "/?ref=news", "/?gclid=1"):
            with self.subTest(path=path):
                self.assertIn(LANDING, self.get(path)[2])
        self.assertIn(SHELL, self.get("/?utm_source=x&task=7")[2])

    def test_a_link_from_another_site_opens_every_public_file(self):
        nav = {"Sec_Fetch_Site": "cross-site", "Sec_Fetch_Mode": "navigate", "Sec_Fetch_Dest": "document"}
        for path in ("/", *FILES):
            with self.subTest(path=path):
                self.assertEqual(self.get(path, **nav)[0], 200)
                self.assertEqual(self.get(path, **{**nav, "Sec_Fetch_Dest": "iframe"})[0], 403)

    def test_head_answers_like_get_without_a_body(self):
        for path in ("/", "/guide", "/static/home.css", *FILES):
            with self.subTest(path=path):
                _, want, _ = self.get(path)
                status, headers, body = self.get(path, method="HEAD")
                self.assertEqual((status, body), (200, b""))
                self.assertEqual(headers["Content-Length"], want["Content-Length"])
        self.assertEqual(self.raw("HEAD", "/api/me")[0], 501)

    def test_the_page_is_compressed(self):
        _, headers, body = self.raw("GET", "/", {"Accept-Encoding": "gzip"})
        self.assertEqual(headers["Content-Encoding"], "gzip")
        self.assertIn(LANDING, gzip.decompress(body))
        self.assertIn("Accept-Encoding", headers["Vary"])


class TestOffByDefault(LandingCase):
    env = {k: v for k, v in ON.items() if k != "KANBAN_LANDING_PAGE"}

    def test_the_board_stays_at_the_root_and_there_are_no_crawler_files(self):
        self.assertIn(SHELL, self.get("/")[2])
        for path in FILES:
            with self.subTest(path=path):
                self.assertEqual(self.get(path)[0], 404)


class TestNeedsAHostedServer(LandingCase):
    """Without sign-in or a public address everybody at / is the board's owner: the board must stay there."""

    env = {"KANBAN_LANDING_PAGE": "1"}

    def test_a_local_board_never_shows_it(self):
        for extra in ({}, {"KANBAN_AUTH": "required"}, {"KANBAN_PUBLIC_URL": ORIGIN}):
            with self.subTest(extra=extra), mock.patch.dict(os.environ, extra):
                self.assertIn(SHELL, self.get("/")[2])
                self.assertEqual(self.get("/robots.txt")[0], 404)


class TestWhatCrawlersRead(LandingCase):
    def setUp(self):
        super().setUp()
        self.page = self.get("/")[2].decode()

    def meta(self, name):
        found = re.findall(rf'<meta (?:name|property)="{re.escape(name)}" content="([^"]*)">', self.page)
        self.assertEqual(len(found), 1, name)
        return html.unescape(found[0])

    def graph(self):
        [data] = re.findall(r'<script type="application/ld\+json">(.*?)</script>', self.page, re.S)
        return {node["@type"]: node for node in json.loads(data)["@graph"]}

    def test_every_placeholder_is_filled(self):
        for path in ("/", *FILES):
            with self.subTest(path=path):
                self.assertNotIn(b"{{", self.get(path)[2])

    def test_title_description_and_one_h1(self):
        [title] = re.findall(r"<title>(.*?)</title>", self.page)
        self.assertLessEqual(len(html.unescape(title)), 60)
        self.assertTrue(110 <= len(self.meta("description")) <= 160, len(self.meta("description")))
        self.assertEqual(len(re.findall(r"<h1\b", self.page)), 1)
        self.assertNotIn("noindex", self.page)

    def test_canonical_and_social_addresses_are_absolute(self):
        self.assertIn(f'<link rel="canonical" href="{ORIGIN}/">', self.page)
        self.assertEqual(self.meta("og:url"), ORIGIN + "/")
        self.assertEqual(self.meta("twitter:card"), "summary_large_image")
        image = self.meta("og:image")
        self.assertTrue(image.startswith(ORIGIN + "/static/"))
        status, headers, body = self.get(image.removeprefix(ORIGIN))
        self.assertEqual((status, headers["Content-Type"]), (200, "image/png"))
        self.assertEqual(struct.unpack(">II", body[16:24]), (1200, 630))

    def test_structured_data_describes_the_software(self):
        app = self.graph()["SoftwareApplication"]
        self.assertEqual(app["softwareVersion"], __version__)
        self.assertEqual(app["url"], ORIGIN + "/")

    def test_structured_questions_are_the_ones_on_the_page(self):
        [faq] = re.findall(r'<section[^>]* id="faq".*?</section>', self.page, re.S)
        shown = [(text_of(q), text_of(a)) for q, a in re.findall(r"<h3>(.*?)</h3>\s*<p>(.*?)</p>", faq, re.S)]
        listed = [(q["name"], q["acceptedAnswer"]["text"]) for q in self.graph()["FAQPage"]["mainEntity"]]
        self.assertGreaterEqual(len(shown), 5)
        self.assertEqual(shown, listed)

    def test_local_links_and_images_resolve(self):
        ids = set(re.findall(r'\bid="([^"]+)"', self.page))
        for ref in set(re.findall(r'(?:href|src|srcset)="([^"]+)"', self.page)):
            with self.subTest(ref=ref):
                if ref.startswith("#"):
                    self.assertIn(ref[1:], ids)
                elif ref.startswith("/"):
                    self.assertEqual(self.get(ref)[0], 200)
        for tag in re.findall(r"<img\b[^>]*>", self.page):
            for attr in ("alt=", "width=", "height="):
                self.assertIn(attr, tag)

    def test_self_host_link_lands_on_the_server_instructions(self):
        [target] = [
            fragment
            for fragment, label in re.findall(r'href="#([^"]+)"[^>]*>(.*?)</a>', self.page, re.S)
            if text_of(label) == "Self-host"
        ]
        [instructions] = re.findall(rf'<div id="{target}">(.*?)</div>', self.page, re.S)
        self.assertIn("agent-kanban serve", instructions)

    def test_stacked_comparison_keeps_each_result_with_its_column_name(self):
        [table] = re.findall(r"<table\b[^>]*>(.*?)</table>", self.page, re.S)
        header, *rows = re.findall(r"<tr\b[^>]*>(.*?)</tr>", table, re.S)
        columns = re.findall(r"<th\b[^>]*>(.*?)</th>", header)[1:]
        self.assertTrue(rows and columns)
        for row in rows:
            labels = re.findall(r'<td\b[^>]*><span aria-hidden="true">(.*?)</span>', row)
            self.assertEqual(labels, columns)

    def test_scripts_are_files_or_data(self):
        for attrs in re.findall(r"<script\b([^>]*)>", self.page):
            self.assertTrue("src=" in attrs or "application/ld+json" in attrs, attrs)

    def test_every_screenshot_comes_from_the_manifest_at_its_real_size(self):
        shots = json.loads((STATIC / "home-shots.json").read_text(encoding="utf-8"))
        template = (STATIC / "home.html").read_text(encoding="utf-8")
        self.assertEqual(set(re.findall(r"\{\{SHOT ([a-z-]+)", template)), set(shots))
        self.assertNotIn("home-shot-", template.replace("home-shot-board.webp", "", 1), "only the structured data")
        for name, shot in shots.items():
            with self.subTest(shot=name):
                self.assertTrue(shot["alt"])
                size = image_size((STATIC / shot["file"]).read_bytes())
                self.assertIn(size, ((shot["width"], shot["height"]), None))
                figure = re.search(
                    rf'<figure class="shot"[^>]*><img src="/static/{shot["file"]}".*?</figure>', self.page
                )
                self.assertEqual("Temporary screenshot" in figure[0], bool(shot.get("temporary")))

    def test_a_replaced_screenshot_loses_its_note(self):
        shot = {"file": "a.avif", "width": 10, "height": 20, "alt": 'a "b"', "focus": [0.5, 1]}
        out = landing.shot_html(shot)
        self.assertNotIn("figcaption", out)
        self.assertIn('data-focus="0.5 1.0"', out)
        self.assertIn("a &quot;b&quot;", out)
        self.assertIn('loading="lazy"', out)
        self.assertIn('fetchpriority="high"', landing.shot_html(shot, eager=True))

    def test_the_board_loads_nothing_of_the_home_page(self):
        self.assertNotIn("/static/home", (STATIC / "index.html").read_text(encoding="utf-8"))

    def test_motion_is_an_extra_that_people_can_do_without(self):
        css = (STATIC / "home.css").read_text(encoding="utf-8")
        script = (STATIC / "home-motion.js").read_text(encoding="utf-8")
        self.assertNotIn("motion", re.search(r"<html[^>]*>", self.page)[0])  # the script adds it
        self.assertIn("(prefers-reduced-motion: reduce)", script)
        self.assertIn("{ passive: true }", script)  # the page scrolls natively
        self.assertNotIn("preventDefault", script)
        for line in css.splitlines():
            if "position: sticky" in line:
                self.assertTrue(line.startswith(".motion"), line)

    def test_what_a_script_moves_can_be_put_back(self):
        """home-motion.js undoes the scenes by clearing the style of every [data-moves]."""
        for name in (
            "pin",
            "card",
            "c-face",
            "c-rim",
            "c-bar",
            "e-text",
            "e-plane",
            "i-view",
            "i-sheet",
            "g-track",
            "f-text",
        ):
            tags = [t for t in re.findall(rf'<[a-z]+ class="{name}"[^>]*>', self.page)]
            self.assertTrue(tags, name)
            if name != "pin":
                for tag in tags:
                    self.assertIn("data-moves", tag)

    def test_robots_lets_crawlers_in_and_names_the_sitemap(self):
        _, headers, body = self.get("/robots.txt")
        self.assertTrue(headers["Content-Type"].startswith("text/plain"))
        lines = body.decode().splitlines()
        self.assertIn("User-agent: *", lines)
        self.assertIn("Disallow: /api/", lines)
        self.assertNotIn("Disallow: /", lines)
        self.assertIn(f"Sitemap: {ORIGIN}/sitemap.xml", lines)

    def test_sitemap_lists_only_public_pages(self):
        _, headers, body = self.get("/sitemap.xml")
        self.assertIn("xml", headers["Content-Type"])
        urls = [n.text for n in ET.fromstring(body).iter("{http://www.sitemaps.org/schemas/sitemap/0.9}loc")]
        self.assertEqual(urls, [ORIGIN + p for p in ("/", "/guide", "/privacy")])
        for url in urls:
            self.assertEqual(self.get(url.removeprefix(ORIGIN))[0], 200)

    def test_llms_txt_follows_the_format(self):
        _, headers, body = self.get("/llms.txt")
        self.assertTrue(headers["Content-Type"].startswith("text/plain"))
        text = body.decode()
        self.assertTrue(text.startswith("# Agent Kanban\n\n> "))
        self.assertIn(f"({ORIGIN}/guide)", text)

    def test_the_board_itself_is_never_indexed(self):
        self.assertIn('<meta name="robots" content="noindex">', (STATIC / "index.html").read_text(encoding="utf-8"))

    def test_every_route_is_public(self):
        for path in ("/", *FILES):
            self.assertEqual(server.route_class("GET", path), "exempt")


if __name__ == "__main__":
    unittest.main()
