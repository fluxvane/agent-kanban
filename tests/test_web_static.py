"""static assets — /static/<name> route, traversal guards, strict CSP."""

import re
import unittest
from pathlib import Path

from tests.helpers import TempDBTestCase, WebServer


class TestStaticFiles(TempDBTestCase):
    def test_app_js_served(self):
        # the UI is several ordered plain scripts (app-base.js ... app.js): every one index.html loads is served
        with WebServer() as web:
            _, _, page = web.request("GET", "/")
            names = re.findall(rb'<script src="/static/([a-z0-9_-]+\.js)"></script>', page)
            self.assertIn(b"app.js", names)
            bodies = []
            for name in names:
                status, headers, body = web.request("GET", "/static/" + name.decode())
                self.assertEqual(status, 200, name)
                self.assertIn("javascript", headers.get("Content-Type", ""))
                self.assertEqual(headers.get("Cache-Control"), "no-cache")
                bodies.append(body)
        self.assertIn(b"fetch(", b"".join(bodies))

    def test_app_css_served(self):
        with WebServer() as web:
            status, headers, _ = web.request("GET", "/static/app.css")
        self.assertEqual(status, 200)
        self.assertIn("text/css", headers.get("Content-Type", ""))
        self.assertTrue(headers.get("ETag"))
        self.assertEqual(headers.get("Cache-Control"), "no-cache")

    def test_static_asset_revalidates_with_etag(self):
        with WebServer() as web:
            status, headers, body = web.request("GET", "/static/app.css")
            self.assertEqual(status, 200)
            etag = headers["ETag"]
            status, headers2, body2 = web.request("GET", "/static/app.css", headers={"If-None-Match": etag})
        self.assertEqual(status, 304)
        self.assertEqual(body2, b"")
        self.assertEqual(headers2["ETag"], etag)
        self.assertEqual(headers2["Cache-Control"], "no-cache")
        self.assertTrue(body)

    def test_index_html_not_served_via_static(self):
        # index.html is only served at "/" with CSP/frame-ancestors headers;
        # serving it bare under /static/ would be a clickjacking vector.
        with WebServer() as web:
            status, _, _ = web.request("GET", "/static/index.html")
        self.assertEqual(status, 404)

    def test_traversal_dotdot_404(self):
        with WebServer() as web:
            status, _, _ = web.request("GET", "/static/../app.py")
        self.assertEqual(status, 404)

    def test_traversal_encoded_404(self):
        with WebServer() as web:
            status, _, _ = web.request("GET", "/static/%2e%2e/app.py")
        self.assertEqual(status, 404)

    def test_disallowed_extension_404(self):
        with WebServer() as web:
            status, _, _ = web.request("GET", "/static/nope.py")
        self.assertEqual(status, 404)

    def test_missing_file_404(self):
        with WebServer() as web:
            status, _, _ = web.request("GET", "/static/nope.js")
        self.assertEqual(status, 404)

    def test_subdirectory_rejected(self):
        with WebServer() as web:
            status, _, _ = web.request("GET", "/static/sub/app.js")
        self.assertEqual(status, 404)

    def test_root_serves_index_with_strict_csp(self):
        with WebServer() as web:
            status, headers, body = web.request("GET", "/")
        self.assertEqual(status, 200)
        csp = headers.get("Content-Security-Policy", "")
        self.assertIn("script-src 'self'", csp)
        self.assertNotIn("unsafe-inline", csp)
        self.assertIn(b"/static/app.js", body)
        self.assertIn(b"/static/app.css", body)

    def test_favicon_served_as_svg(self):
        # the brand mark is the favicon AND the .logo/.g-logo header glyph: a broken
        # asset would silently blank every header, so the route is pinned down here.
        with WebServer() as web:
            status, headers, body = web.request("GET", "/static/favicon.svg")
        self.assertEqual(status, 200)
        self.assertIn("svg", headers.get("Content-Type", ""))
        self.assertTrue(body.lstrip().startswith(b"<svg"), body[:80])


STATIC = Path(__file__).resolve().parent.parent / "src" / "agent_kanban" / "server" / "static"


class TestNoInlineStyleAttributes(unittest.TestCase):
    """CSP `style-src 'self'` refuses style ATTRIBUTES (the browser logs an error and drops the style), so the UI
    sets styles through the CSSOM (`node.style.width = ...`, `style.setProperty`), which the CSP allows."""

    def test_scripts_never_set_a_style_attribute(self):
        pattern = re.compile(r"""\bstyle\s*:|setAttribute\(\s*["']style["']|\.style\.cssText|style=""")
        for f in sorted(STATIC.glob("*.js")) + sorted(STATIC.glob("*.html")):
            for n, line in enumerate(f.read_text(encoding="utf-8").splitlines(), 1):
                with self.subTest(where=f"{f.name}:{n}"):
                    self.assertIsNone(pattern.search(line), line.strip())


class TestBrandMark(unittest.TestCase):
    """File-level checks that need no server: the favicon is valid SVG and the CSS logo
    spans actually point at it (a stale gradient class would render the old glyph)."""

    def test_favicon_is_valid_svg(self):
        import xml.etree.ElementTree as ET

        root = ET.parse(STATIC / "favicon.svg").getroot()
        self.assertTrue(root.tag.endswith("svg"))

    def test_header_logos_use_favicon(self):
        for css in ("app.css", "guide.css"):
            with self.subTest(css=css):
                text = (STATIC / css).read_text(encoding="utf-8")
                logo_rules = re.findall(r"\.(?:g-)?logo\s*{[^}]*}", text)
                self.assertTrue(logo_rules, f"no .logo rule in {css}")
                for rule in logo_rules:
                    self.assertIn('url("favicon.svg")', rule)


if __name__ == "__main__":
    unittest.main()
