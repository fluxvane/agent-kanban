"""The shared markdown editor (static/mdfield.js) in the web UI: its behaviour under node, and the
places that use it — the create dialog (staged images, templates), the drawer description and the
note composer."""

import re
import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "src/agent_kanban/server/static"
JS_TEST = ROOT / "tests/js/mdfield_test.js"


class TestMarkdownFieldJs(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_mdfield_js(self):
        r = subprocess.run(["node", str(JS_TEST)], capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)


class TestEditorWiring(unittest.TestCase):
    """Source-level pins: the UI is plain scripts, so "the dialog uses the editor" is a fact about the text."""

    def read(self, name):
        return (STATIC / name).read_text(encoding="utf-8")

    def test_loaded_after_the_helpers_it_uses_and_before_the_views(self):
        html = self.read("index.html")
        self.assertLess(html.index("/static/app-base.js"), html.index("/static/mdfield.js"))
        self.assertLess(html.index("/static/mdfield.js"), html.index("/static/app-drawer.js"))
        self.assertLess(html.index("/static/mdfield.js"), html.index("/static/app.js"))

    def test_the_upload_helpers_live_in_one_place(self):
        # mdfield.js defines them; a second copy in app-drawer.js would be a duplicate top-level const
        for name in ("const UPLOAD_TYPES", "const canUpload", "const imageFiles", "function autosize"):
            self.assertEqual(len(re.findall(re.escape(name), self.read("app-drawer.js"))), 0, name)

    def test_create_dialog_uses_the_editor_and_no_longer_blocks_image_paste(self):
        app = self.read("app.js")
        self.assertIn("const descField = mdField({", app)
        self.assertIn("staged: canUpload()", app)
        self.assertNotIn("Create the task first", app)

    def test_create_dialog_templates(self):
        app = self.read("app.js")
        for key in ("bug:", "story:", "investigation:"):
            self.assertIn(key, app)
        self.assertIn('el("label", { class: "opt" }, "Template", tplSel)', app)

    def test_create_dialog_uploads_staged_images_after_the_task_exists(self):
        app = self.read("app.js")
        # the task is created without the marks (they name files only this page holds) ...
        self.assertIn("description: descField.clean()", app)
        # ... then every staged image is uploaded under the new id and the description is patched
        add = app.index('await post("/api/add", body)')
        flush = app.index("descField.flushStaged((f) => uploadImage(t.id, f))", add)
        patch = app.index('await post("/api/update", { id: t.id, description: text })', flush)
        self.assertLess(add, flush)
        self.assertLess(flush, patch)

    def test_create_dialog_is_spent_once_the_task_exists(self):
        # after /api/add answers, a failed image upload must not re-offer submit (it would duplicate the task)
        app = self.read("app.js")
        self.assertIn("let created = null", app)
        self.assertIn("if (created) {", app)
        self.assertIn("add them in the task panel", app)

    def test_drawer_description_and_note_use_the_editor(self):
        drawer = self.read("app-drawer.js")
        self.assertIn("const descField = mdField({", drawer)
        self.assertIn("const noteField = mdField({", drawer)
        self.assertIn("descView, descField.root)", drawer)
        self.assertIn('el("div", { class: "composer" }, noteField.root', drawer)
        # saving is the drawer's own rule: focus leaving the whole editor, not the textarea
        self.assertIn('descField.root.addEventListener("focusout"', drawer)


if __name__ == "__main__":
    unittest.main()
