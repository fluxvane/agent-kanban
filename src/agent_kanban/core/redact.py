"""Secret redaction for user/agent-supplied text.

Patterns follow the common public API-key shapes.
Order matters: specific token shapes first, generic catch-alls last.
"""

import re

_SECRET_PATTERNS = [
    ("private_key", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----")),
    ("bearer_token", re.compile(r"Bearer\s+[A-Za-z0-9._~+/=-]{8,}", re.IGNORECASE)),
    ("url_credentials", re.compile(r"(?<=://)[^/\s:@]{1,64}:[^/\s@]{1,256}(?=@)")),
    ("anthropic_key", re.compile(r"sk-ant-[A-Za-z0-9_-]{20,}")),
    ("openai_project_key", re.compile(r"sk-proj-[A-Za-z0-9_-]{20,}")),
    ("openrouter_key", re.compile(r"sk-or-[A-Za-z0-9_-]{20,}")),
    ("openai_key", re.compile(r"(?<![A-Za-z0-9_-])sk-[A-Za-z0-9][A-Za-z0-9_-]{19,}")),
    ("google_api_key", re.compile(r"AIza[0-9A-Za-z_-]{35}")),
    ("groq_key", re.compile(r"gsk_[A-Za-z0-9]{20,}")),
    ("huggingface_token", re.compile(r"hf_[A-Za-z0-9]{20,}")),
    ("replicate_token", re.compile(r"r8_[A-Za-z0-9]{20,}")),
    ("xai_key", re.compile(r"xai-[A-Za-z0-9_-]{20,}")),
    ("perplexity_key", re.compile(r"pplx-[A-Za-z0-9_-]{20,}")),
    ("nvidia_key", re.compile(r"nvapi-[A-Za-z0-9_-]{20,}")),
    ("slack_token", re.compile(r"xox[abposr]-[A-Za-z0-9-]{10,}")),
    ("slack_webhook", re.compile(r"https://hooks\.slack\.com/services/[A-Za-z0-9/_-]+")),
    ("github_token", re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}")),
    ("github_pat", re.compile(r"github_pat_[A-Za-z0-9_]{22,}")),
    ("gitlab_pat", re.compile(r"glpat-[A-Za-z0-9_-]{10,}")),
    ("gitlab_token", re.compile(r"gl(?:ptt|dt|rt|cbt|oas)-[A-Za-z0-9_-]{10,}")),
    ("aws_key", re.compile(r"(?:AKIA|ASIA)[0-9A-Z]{16}")),
    ("stripe_key", re.compile(r"(?:sk|rk)_(?:live|test)_[A-Za-z0-9]{16,}")),
    # Group 1 missing = not a JWT: matching the first part anyway keeps the scan from retrying inside it.
    ("jwt", re.compile(r"eyJ[A-Za-z0-9_-]++(\.eyJ[A-Za-z0-9_-]++\.[A-Za-z0-9_-]+)?")),
    # Key names may carry a prefix/suffix (DB_PASSWORD, PGPASSWORD, AWS_SECRET_ACCESS_KEY)
    # and may be quoted JSON keys ("password": "..."), so no \b before the keyword.
    # A key name is tried once, from its first character, and never backtracked into ((?>...), *+): otherwise a long
    # run of word characters costs quadratic time.
    (
        "password_field",
        re.compile(
            r"(?i)(?:(?<![A-Za-z0-9_])(?>[A-Za-z0-9_]*pass(?:word|wd))[A-Za-z0-9_]*+|(?<![A-Za-z0-9])pwd)"
            r"[\"']?\s*[=:]\s*[\"']?[^;\s\"',}]+"
        ),
    ),
    (
        "secret_assignment",
        re.compile(
            r"(?i)(?<![A-Za-z0-9_])(?>[A-Za-z0-9_]*"
            r"(?:api[_-]?key|secret[_-]?key|client[_-]?secret|access[_-]?key|access[_-]?token|auth[_-]?token|secret|token))"
            r"[A-Za-z0-9_]*+[\"']?\s*[=:]\s*['\"]?[A-Za-z0-9_\-./+=]{16,}"
        ),
    ),
]


_KEY_END = re.compile(r"-----END [A-Z0-9 ]*PRIVATE KEY-----")


def redact(text):
    """Return (clean_text, found: bool). Replaces secrets with [REDACTED:<kind>]."""
    if not text:
        return text, False
    found = False
    out = text
    for kind, pat in _SECRET_PATTERNS:

        def _sub(m, kind=kind):
            nonlocal found
            if kind == "jwt" and not m.group(1):
                return m.group()
            found = True
            return f"[REDACTED:{kind}]"

        if kind == "private_key":  # a BEGIN after the last END cannot match, and each would scan to the end of the text
            end = max((m.end() for m in _KEY_END.finditer(out)), default=0)
            out = pat.sub(_sub, out[:end]) + out[end:]
        else:
            out = pat.sub(_sub, out)
    return out, found
