"""Smart create: POST /api/assist, its prompt and answer format, limits, access, and the client of the model service."""

import base64
import json
import os
import threading
import unittest
from unittest import mock

from agent_kanban import core as k
from agent_kanban.integrations import llm
from agent_kanban.server import app as server
from agent_kanban.server.routes import assist
from tests.authz_helpers import AuthzCase
from tests.fake_llm import FakeLLM
from tests.helpers import TempDBTestCase, WebServer

PNG = b"\x89PNG\r\n\x1a\n" + b"\0" * 24


def b64(data):
    return base64.b64encode(data).decode()


class TestAnswerFormat(unittest.TestCase):
    def test_the_format_and_what_models_make_of_it(self):
        want = {"title": "Fix it", "type": "bug", "description": "## Goal\n\nText\n\n---\n\nmore"}
        body = "## Goal\n\nText\n\n---\n\nmore"
        for text in (
            f"TITLE: Fix it\nTYPE: bug\n---\n{body}",
            f"\nTitle:  Fix  it\r\nType: Bug.\r\n\r\n-----\r\n{body}\n",
            f"**TITLE:** Fix it\n**TYPE:** `bug`\n---\n{body}",
            f"```markdown\nTITLE: Fix it\nTYPE: bug\n---\n{body}\n```",
            f"TITLE: Fix it\nTYPE: bug\n\n{body}",
        ):
            with self.subTest(text):
                self.assertEqual(assist.parse_answer(text), want)

    def test_an_answer_without_a_header_is_all_description(self):
        self.assertEqual(
            assist.parse_answer("Just text.\nTITLE: not a header here"),
            {"title": "", "type": "", "description": "Just text.\nTITLE: not a header here"},
        )

    def test_a_title_stays_one_short_line(self):
        self.assertEqual(len(assist.parse_answer("TITLE: " + "x" * 900 + "\n---\n")["title"]), assist.ANSWER_TITLE_MAX)


class TestGate(unittest.TestCase):
    def setUp(self):
        self.t = 0.0
        self.gate = assist._Gate(clock=lambda: self.t)

    def test_so_many_a_minute_for_each_user(self):
        for _ in range(assist.PER_MINUTE):
            with self.gate(1):
                pass
        with self.assertRaises(assist.Busy):
            self.gate(1)
        with self.gate(2):
            pass
        self.t = 60.0
        with self.gate(1):
            pass

    def test_so_many_at_a_time_and_a_failed_call_gives_its_place_back(self):
        held = [self.gate(user) for user in range(assist.CONCURRENT)]
        with self.assertRaises(assist.Busy):
            self.gate(99)
        with self.assertRaises(RuntimeError), held[0]:
            raise RuntimeError
        with self.gate(99):
            pass


class LLMCase:
    """Mixin: a fake model service, configured through the environment."""

    def start_llm(self):
        self.llm = FakeLLM()
        self.addCleanup(self.llm.stop)
        patch = mock.patch.dict(os.environ, self.llm.env())
        patch.start()
        self.addCleanup(patch.stop)
        gate = mock.patch.object(assist, "_gate", assist._Gate())
        gate.start()
        self.addCleanup(gate.stop)

    def sent(self):
        """(system text, user content) of the last request."""
        system, user = self.llm.requests[-1][2]["messages"]
        return system["content"], user["content"]


class TestAssist(LLMCase, TempDBTestCase):
    def setUp(self):
        super().setUp()
        self.start_llm()
        self.web = WebServer()
        self.web.__enter__()
        self.addCleanup(self.web.__exit__, None, None, None)

    def ask(self, **body):
        status, _, out = self.web.request("POST", "/api/assist", {"board": "default", "action": "draft", **body})
        return status, out

    def test_a_draft_from_notes_in_another_language(self):
        status, out = self.ask(title="lỗi upload", description="mạng chậm thì bị treo", types=["task", "bug"])
        self.assertEqual(status, 200, out)
        self.assertEqual(out, {"title": "Fix the upload", "type": "bug", "description": "## What happens\nIt hangs."})
        path, headers, body = self.llm.requests[-1]
        self.assertEqual((path, body["model"]), ("/v1/chat/completions", "test-model"))
        self.assertEqual(headers["Authorization"], "Bearer " + self.llm.key)
        system, user = self.sent()
        self.assertIn("one of: task, bug.", system)
        self.assertEqual(user, "<title>\nlỗi upload\n</title>\n<notes>\nmạng chậm thì bị treo\n</notes>")
        self.assertEqual(k.list_tasks(include_closed=True), [], "nothing is created")

    def test_a_type_the_dialog_does_not_offer_is_left_out(self):
        self.assertEqual(self.ask(title="x", types=["subtask"])[1]["type"], "")

    def test_translate_has_its_own_rules_and_sends_no_image(self):
        self.llm.answer = "TITLE: Fix upload\n---\nIt hangs on a slow network"
        status, out = self.ask(action="translate", description="mạng chậm", images=[b64(PNG)])
        self.assertEqual((status, out["description"], out["type"]), (200, "It hangs on a slow network", ""))
        system, user = self.sent()
        self.assertIn("add nothing, leave nothing out", system)
        self.assertNotIn("Open questions", system)
        self.assertIsInstance(user, str)

    def test_format_keeps_the_language_and_the_title(self):
        self.llm.answer = "TITLE: Something else\nTYPE: bug\n---\n- mạng chậm\n- bị treo"
        status, out = self.ask(action="format", title="lỗi upload", description="mạng chậm, bị treo", images=[b64(PNG)])
        self.assertEqual((status, out), (200, {"title": "", "type": "", "description": "- mạng chậm\n- bị treo"}))
        system, user = self.sent()
        self.assertIn("Keep every word", system)
        self.assertNotIn("in English", system)
        self.assertNotIn("Open questions", system)
        self.assertEqual(user, "<title>\nlỗi upload\n</title>\n<notes>\nmạng chậm, bị treo\n</notes>")

    def test_the_other_actions_answer_in_english(self):
        for action in ("draft", "translate"):
            self.ask(action=action, title="x")
            self.assertIn("Write in English", self.sent()[0], action)

    def test_images_go_along_by_their_real_type(self):
        self.assertEqual(self.ask(images=[b64(PNG)])[0], 200)
        text, image = self.sent()[1]
        self.assertEqual(text["type"], "text")
        self.assertEqual(image, {"type": "image_url", "image_url": {"url": "data:image/png;base64," + b64(PNG)}})

    def test_images_can_have_a_model_of_their_own(self):
        with mock.patch.dict(os.environ, {"KANBAN_LLM_VISION_MODEL": "sees"}):
            self.ask(title="x")
            self.ask(title="x", images=[b64(PNG)])
            self.assertEqual([body["model"] for _, _, body in self.llm.requests], ["test-model", "sees"])
        with mock.patch.dict(os.environ, {"KANBAN_LLM_VISION_MODEL": "none"}):
            self.assertEqual(self.web.request("GET", "/api/meta")[2]["llm"], {"enabled": True, "images_max": 0})
            self.assertIn("does not read images", self.ask(images=[b64(PNG)])[1]["error"])
        self.assertEqual(len(self.llm.requests), 2)

    def test_a_model_that_takes_text_only_is_named_as_the_reason(self):
        self.llm.status = 400
        self.assertIn("may not read images", self.ask(images=[b64(PNG)])[1]["error"])
        self.assertNotIn("image", self.ask(title="x")[1]["error"])

    def test_a_secret_in_the_notes_is_not_sent(self):
        secret = "gh" + "p_" + "a" * 36
        self.ask(title="deploy", description=f"use {secret} to deploy")
        self.assertNotIn(secret, json.dumps(self.llm.requests[-1][2]))
        self.assertIn("[REDACTED:github_token]", self.sent()[1])

    def test_bad_requests_never_reach_the_model(self):
        for body in (
            {"action": "write"},
            {"board": "*"},
            {"board": None},
            {"title": "", "description": "  "},
            {"action": "format", "title": "only a title"},
            {"title": "", "description": "[[image-1]]\n\n[[image-2]]"},
            {"title": ["x"]},
            {"title": "x" * (assist.TITLE_MAX + 1)},
            {"description": "x" * (assist.TEXT_MAX + 1)},
            {"images": [b64(b"<svg onload=alert(1)>")]},
            {"images": ["not base64!"]},
            {"images": [7]},
            {"images": [b64(PNG)] * (assist.IMAGES_MAX + 1)},
            {"action": "translate", "images": [b64(PNG)]},
        ):
            with self.subTest(body):
                status, out = self.ask(**{"title": "", **body} if "images" in body else {"title": "x", **body})
                self.assertEqual(status, 400, out)
        self.assertEqual(self.llm.requests, [])

    def test_what_the_service_says_about_an_error_stays_here(self):
        for code, words in (
            (401, "key"),
            (404, "address or model"),
            (413, "smaller images"),
            (429, "limit"),
            (500, "500"),
        ):
            with self.subTest(code):
                self.llm.status = code
                status, out = self.ask(title="x")
                self.assertEqual(status, 502)
                self.assertIn(words, out["error"])
                self.assertNotIn("internal detail", out["error"])

    def test_answers_that_cannot_be_used(self):
        for raw in (b"<html>", b"[]", b'{"choices":[]}', b'{"choices":[{"message":{"content":null}}]}'):
            with self.subTest(raw):
                self.llm.raw = raw
                self.assertEqual(self.ask(title="x")[0], 502)
        self.llm.raw, self.llm.finish = None, "length"
        self.assertIn("cut off", self.ask(title="x")[1]["error"])

    def test_text_in_parts_is_joined(self):
        self.llm.answer = [{"type": "text", "text": "TITLE: A\n---\n"}, {"type": "text", "text": "b"}]
        self.assertEqual(self.ask(title="x")[1], {"title": "A", "type": "", "description": "b"})

    def test_the_key_does_not_follow_a_redirect(self):
        other = FakeLLM()
        self.addCleanup(other.stop)
        self.llm.status, self.llm.location = 302, f"http://127.0.0.1:{other.port}/v1/chat/completions"
        self.assertEqual(self.ask(title="x")[0], 502)
        self.assertEqual(other.requests, [])

    def test_a_service_that_does_not_answer(self):
        self.llm.hold = threading.Event()
        with mock.patch.dict(os.environ, {"KANBAN_LLM_TIMEOUT_SECS": "1"}):
            self.assertIn("too long", self.ask(title="x")[1]["error"])
        self.llm.stop()
        self.assertIn("cannot be reached", self.ask(title="x")[1]["error"])

    def test_a_broken_setting_does_not_stop_the_board_from_loading(self):
        for env in ({"KANBAN_LLM_BASE_URL": "https://[llm.example.com/v1"}, {"KANBAN_LLM_TIMEOUT_SECS": "a minute"}):
            with self.subTest(env), mock.patch.dict(os.environ, env):
                self.assertEqual(self.web.request("GET", "/api/meta")[0], 200)

    def test_something_that_does_not_speak_http_counts_as_not_reached(self):
        self.llm.garbled = True
        status, out = self.ask(title="x")
        self.assertEqual((status, out["error"]), (502, "The AI service cannot be reached"))

    def test_a_translated_title_is_not_shortened(self):
        long = "Error: " + "x" * 300
        self.llm.answer = f"TITLE: {long}\n---\n"
        self.assertEqual(self.ask(action="translate", title=long)[1]["title"], long)
        self.assertEqual(len(self.ask(title=long)[1]["title"]), assist.ANSWER_TITLE_MAX)

    def test_over_the_limit_is_a_429(self):
        with mock.patch.object(assist, "PER_MINUTE", 1):
            self.assertEqual([self.ask(title="x")[0] for _ in range(2)], [200, 429])

    def test_the_page_learns_whether_it_is_on_and_nothing_else(self):
        on = self.web.request("GET", "/api/meta")[2]["llm"]
        with mock.patch.dict(os.environ, {"KANBAN_LLM_MODEL": ""}):
            off = self.web.request("GET", "/api/meta")[2]["llm"]
            self.assertEqual(self.ask(title="x")[0], 503)
        self.assertEqual(on, {"enabled": True, "images_max": assist.IMAGES_MAX})
        self.assertFalse(off["enabled"])

    def test_images_may_be_larger_than_other_json(self):
        big = b64(PNG + b"\0" * server.MAX_BODY_BYTES)
        self.assertEqual(self.ask(images=[big])[0], 200)


class TestSettings(unittest.TestCase):
    def test_only_a_web_address_and_a_model_turn_it_on(self):
        for url, model, on in (
            ("https://llm.example.com/v1", "m", True),
            ("https://llm.example.com/v1/", "m", True),
            ("https://llm.example.com/v1", "", False),
            ("", "m", False),
            ("file:///etc/passwd", "m", False),
            ("llm.example.com/v1", "m", False),
            ("http://127.0.0.1:4000/v1", "m", True),
            ("http://localhost:4000/v1", "m", True),
            ("http://[::1]:4000/v1", "m", True),
            ("http://llm.example.com/v1", "m", False),  # the key and the drafts would cross the network in the open
            ("https://[llm.example.com/v1", "m", False),
            ("https://llm.example.com:port/v1", "m", False),
        ):
            with self.subTest(url=url, model=model):
                self.assertEqual(llm.enabled({"base_url": url, "model": model}), on)


class TestAccess(LLMCase, AuthzCase):
    def test_only_who_may_add_tasks_to_the_board(self):
        self.start_llm()
        with WebServer() as web:

            def ask(actor, board):
                headers = {"Cookie": self.cookies[actor]} if actor in self.cookies else {}
                return web.request("POST", "/api/assist", {"board": board, "action": "draft", "title": "x"}, headers)

            self.assertEqual(ask("anonymous", "alpha")[0], 401)
            hidden, missing = ask("outsider", "alpha"), ask("outsider", "nowhere")
            self.assertEqual((hidden[0], missing[0]), (400, 400))
            self.assertEqual(hidden[2]["error"].replace("alpha", "nowhere"), missing[2]["error"])
            self.assertEqual(self.llm.requests, [])
            status, _, out = ask("editor", "alpha")
            self.assertEqual(status, 403, out)
            self.assertFalse(
                web.request("GET", "/api/meta", headers={"Cookie": self.cookies["editor"]})[2]["llm"]["enabled"]
            )
            self.assertEqual(self.llm.requests, [])
            self.sql("UPDATE users SET ai_access=TRUE WHERE id=%s", (self.users["editor"]["id"],))
            self.assertTrue(
                web.request("GET", "/api/meta", headers={"Cookie": self.cookies["editor"]})[2]["llm"]["enabled"]
            )
            self.assertEqual(ask("editor", "alpha")[0], 200)

    def test_an_agent_s_token_cannot_spend_it(self):
        self.start_llm()
        with WebServer() as web:
            for actor in ("wtoken", "otoken"):
                headers = {"Authorization": f"Bearer {self.bearers[actor]}"}
                body = {"board": "alpha", "action": "draft", "title": "x"}
                status, _, out = web.request("POST", "/api/assist", body, headers)
                self.assertEqual(status, 403, out)
        self.assertEqual(self.llm.requests, [])


if __name__ == "__main__":
    unittest.main()
