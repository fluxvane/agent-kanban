"""core/markdown.py is a port of the browser renderer (static/md.js): the same corpus must parse to the
same tree on both sides, and the lint must flag what silently degrades."""

import json
import shutil
import subprocess
import unittest
from pathlib import Path

from agent_kanban.core import markdown

FIXTURES = Path(__file__).parent / "fixtures"
CORPUS = json.loads((FIXTURES / "markdown_cases.json").read_text(encoding="utf-8"))
CFG = CORPUS["cfg"]
DUMP = Path(__file__).parent / "js" / "md_dump.js"


def codes(src, cfg=CFG):
    return [w["code"] for w in markdown.lint(src, cfg)["warnings"]]


def types(nodes):
    return [n["t"] for n in nodes]


class TestPortMatchesBrowser(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_every_corpus_case_parses_to_the_same_tree(self):
        r = subprocess.run(["node", str(DUMP)], input=json.dumps(CORPUS), capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        expected = json.loads(r.stdout)
        self.assertEqual(len(expected), len(CORPUS["cases"]))
        for src, want in zip(CORPUS["cases"], expected, strict=True):
            with self.subTest(src=src):
                # through JSON so the comparison is about data, not dict identity or key order
                self.assertEqual(json.loads(json.dumps(markdown.parse(src, CFG))), want)

    def test_the_corpus_covers_every_block_kind(self):
        seen = set()

        def walk(nodes):
            for n in nodes:
                seen.add(n["t"])
                if n.get("c"):
                    walk(n["c"])

        for src in CORPUS["cases"]:
            walk(markdown.parse(src, CFG))
        self.assertLessEqual({"p", "h", "ul", "ol", "li", "pre", "blockquote", "hr", "table", "tr", "th", "td"}, seen)


class TestBlocks(unittest.TestCase):
    def test_table(self):
        t = markdown.parse("| a | b |\n| --- | --- |\n| 1 | 2 |", CFG)[0]
        self.assertEqual(t["t"], "table")
        self.assertEqual([c["t"] for c in t["c"][0]["c"]], ["th", "th"])
        self.assertEqual([c["t"] for c in t["c"][1]["c"]], ["td", "td"])
        self.assertEqual(t["c"][1]["c"][1]["c"][0]["v"], "2")

    def test_table_without_delimiter_row_is_a_paragraph(self):
        self.assertEqual(types(markdown.parse("| a | b |\n| 1 | 2 |", CFG)), ["p"])

    def test_table_interrupts_a_paragraph(self):
        self.assertEqual(types(markdown.parse("intro:\n| a |\n| --- |\n| 1 |", CFG)), ["p", "table"])

    def test_nested_lists_and_task_items(self):
        ul = markdown.parse("- [ ] parent\n  - [x] child\n- plain", CFG)[0]
        self.assertEqual(len(ul["c"]), 2)
        self.assertEqual((ul["c"][0]["task"], ul["c"][0]["checked"]), (True, False))
        sub = next(n for n in ul["c"][0]["c"] if n["t"] == "ul")
        self.assertEqual((sub["c"][0]["task"], sub["c"][0]["checked"]), (True, True))
        self.assertNotIn("task", ul["c"][1])

    def test_ordered_list_start(self):
        self.assertEqual(markdown.parse("3. x\n4. y", CFG)[0]["start"], 3)
        self.assertNotIn("start", markdown.parse("1. x", CFG)[0])

    def test_bucket_references(self):
        nodes = markdown.inline("![s](230/a.png) [r](s3://agent-kanban/230/r.json) 230/b.webp", CFG)
        self.assertEqual([n["t"] for n in nodes], ["img", "text", "a", "text", "img"])
        self.assertEqual(nodes[0]["src"], "/api/s3/230/a.png")
        self.assertEqual(nodes[2]["href"], "/api/s3/230/r.json")

    def test_nothing_unsafe_becomes_a_link_or_image(self):
        nodes = markdown.inline(
            "[x](javascript:alert(1)) [y](data:text/html,hi) ![e](https://evil.test/t.png) "
            "![d](data:image/png;base64,AAAA)",
            CFG,
        )
        self.assertEqual([n["t"] for n in nodes if n["t"] == "img"], [], "no image from an external or data target")
        # the external image is the one link, and it points at the image itself (md.js: external images stay links)
        self.assertEqual([n["href"] for n in nodes if n["t"] == "a"], ["https://evil.test/t.png"])
        self.assertIsNone(markdown.safe_href("javascript:alert(1)", CFG))
        self.assertIsNone(markdown.safe_href("vbscript:x", CFG))


class TestLint(unittest.TestCase):
    def test_clean_text_has_no_warnings(self):
        self.assertEqual(
            codes("# T\n\n- [ ] a\n  - b\n\n| x | y |\n| --- | --- |\n| 1 | 2 |\n\n```\ncode\n```\n\n![s](230/a.png)"),
            [],
        )

    def test_unclosed_fence(self):
        w = markdown.lint("para\n\n```js\ncode\nmore", CFG)["warnings"]
        self.assertEqual([(x["line"], x["code"]) for x in w], [(3, "unclosed_fence")])

    def test_table_without_delimiter_row(self):
        w = markdown.lint("intro\n\n| a | b |\n| 1 | 2 |", CFG)["warnings"]
        self.assertEqual([(x["line"], x["code"]) for x in w], [(3, "table_without_delimiter")])

    def test_table_row_of_the_wrong_width(self):
        w = markdown.lint("| a | b |\n| --- | --- |\n| 1 |", CFG)["warnings"]
        self.assertEqual([(x["line"], x["code"]) for x in w], [(3, "table_row_width")])

    def test_images_and_links_that_will_not_render(self):
        self.assertEqual(codes("![s](https://evil.test/t.png)"), ["image_as_link"])
        self.assertEqual(codes("![s](./local.png)"), ["image_as_text"])
        self.assertEqual(codes("[x](data:text/html,hi) [y](ftp://host/f)"), ["link_as_text", "link_as_text"])
        self.assertEqual(codes("![s](230/a.png) [r](https://e.test) [m](mailto:a@example.com)"), [])

    def test_warnings_carry_the_line_inside_lists_and_quotes(self):
        w = markdown.lint("> q\n> ![s](./x.png)\n\n- a\n- ![s](./y.png)", CFG)["warnings"]
        self.assertEqual([x["line"] for x in w], [2, 5])

    def test_lint_returns_the_tree_too(self):
        out = markdown.lint("| a |\n| --- |\n| 1 |", CFG)
        self.assertEqual(types(out["tree"]), ["table"])
        self.assertEqual(out["warnings"], [])


if __name__ == "__main__":
    unittest.main()
