"""The language model behind the page's writing help: any service with an OpenAI-style `POST <base_url>/chat/completions`.
Stdlib only. Off until a base URL and a model are configured.

The operator chooses the service; a caller chooses neither its address nor the model. The key goes to that address and
nowhere else (redirects are refused), and neither the key nor what was sent or answered is ever logged.
"""

import http.client
import json
import urllib.error
import urllib.request
from urllib.parse import urlsplit

from agent_kanban import config
from agent_kanban.auth.sessions import is_loopback_url

MAX_ANSWER_BYTES = 1_048_576
NO_VISION = "none"
TIMEOUT_SECS = 120  # reading images can take a minute


class LLMError(Exception):
    """The service gave no usable answer. The text is written for the person at the page; it holds no detail of the
    request."""


def settings():
    """{base_url, api_key, model, vision_model, timeout}; read on every call, so a changed config.toml needs no restart.
    `vision_model` reads the images: the model itself unless another is set, and '' when it is set to `none`."""

    def text(key, env):
        return str(config.setting("llm", key, "", env=env, cast=str) or "").strip()

    model = text("model", "KANBAN_LLM_MODEL")
    vision = text("vision_model", "KANBAN_LLM_VISION_MODEL") or model
    try:
        timeout = config.setting("llm", "timeout_secs", TIMEOUT_SECS, env="KANBAN_LLM_TIMEOUT_SECS")
    except ValueError:  # /api/meta reads these settings: a typo here must not keep the board from loading
        timeout = TIMEOUT_SECS
    return {
        "base_url": text("base_url", "KANBAN_LLM_BASE_URL").rstrip("/"),
        "api_key": text("api_key", "KANBAN_LLM_API_KEY"),
        "model": model,
        "vision_model": "" if vision.lower() == NO_VISION else vision,
        "timeout": timeout,
    }


def enabled(cfg=None):
    """Whether there is a model at a usable address: https, or http on this machine. Over plain http to another one the
    key and the drafts could be read on the way."""
    cfg = cfg or settings()
    try:
        url = urlsplit(cfg["base_url"])
        url.port  # noqa: B018 - raises for a port that is no number
    except ValueError:
        return False
    secure = url.scheme == "https" or (url.scheme == "http" and is_loopback_url(cfg["base_url"]))
    return secure and bool(url.hostname) and bool(cfg["model"])


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """urllib repeats the Authorization header at the new address: refuse, whatever it is."""

    def redirect_request(self, *args, **kwargs):
        return None


_opener = urllib.request.build_opener(_NoRedirect)


def _refusal(status, images):
    if images and status in (400, 415, 422):  # what a service answers when its model takes text only
        return "The AI service refused the image: its model may not read images"
    if status in (401, 403):
        return "The AI service refused this server's key"
    if status == 404:
        return "The AI service does not know the configured address or model"
    if status == 413:
        return "That is too much for the AI service: use fewer or smaller images"
    if status == 429:
        return "The AI service is over its limit: try again in a minute"
    return f"The AI service answered with an error (HTTP {status})"


def _content(answer):
    """The text of an answer; a service may send it whole or in parts."""
    choice = answer["choices"][0]
    content = choice["message"]["content"]
    if isinstance(content, list):
        content = "".join(part.get("text") or "" for part in content if isinstance(part, dict))
    if not isinstance(content, str) or not content.strip():
        raise ValueError("no text")
    return content, choice.get("finish_reason")


def chat(system, content):
    """The model's answer to one user message. `content` is a text, or a list of OpenAI-style content
    parts when it holds images."""
    cfg = settings()
    if not enabled(cfg):
        raise LLMError("AI help is not set up on this server")
    images = isinstance(content, list)
    if images and not cfg["vision_model"]:
        raise LLMError("This server's AI model does not read images")
    body = {
        "model": cfg["vision_model"] if images else cfg["model"],
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": content}],
    }
    headers = {"Content-Type": "application/json", "Accept": "application/json", "User-Agent": "agent-kanban"}
    if cfg["api_key"]:
        headers["Authorization"] = "Bearer " + cfg["api_key"]
    req = urllib.request.Request(cfg["base_url"] + "/chat/completions", json.dumps(body).encode(), headers)
    try:
        with _opener.open(req, timeout=cfg["timeout"]) as r:
            raw = r.read(MAX_ANSWER_BYTES + 1)
    except urllib.error.HTTPError as e:
        e.close()
        raise LLMError(_refusal(e.code, images)) from None
    except TimeoutError:
        raise LLMError("The AI service took too long to answer: try again") from None
    except (OSError, ValueError, http.client.HTTPException) as e:
        # URLError is an OSError; a timeout while connecting is wrapped in one
        if isinstance(getattr(e, "reason", None), TimeoutError):
            raise LLMError("The AI service took too long to answer: try again") from None
        raise LLMError("The AI service cannot be reached") from None
    try:
        text, finish = _content(json.loads(raw))
    except (ValueError, KeyError, IndexError, TypeError, AttributeError):
        raise LLMError("The AI service gave an answer that cannot be used") from None
    if finish == "length":  # half a description looks like a whole one
        raise LLMError("The answer of the AI service was cut off: try with less text")
    return text
