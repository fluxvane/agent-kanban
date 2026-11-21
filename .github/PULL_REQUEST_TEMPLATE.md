## What and why

<!-- What does this change, and why? Link the issue. -->

## Checklist

- [ ] Tests added or updated; a bug fix has a test that fails without it
- [ ] `uv run python -m unittest discover -s tests` and `uv run ruff check . && uv run ruff format --check .` pass
- [ ] No edits to `tests/test_compat_*.py` or `tests/fixtures/*`; MCP tools and CLI flags stay backward compatible
- [ ] Schema change? New ordered entry in `MIGRATIONS`, `schema.sql` untouched
- [ ] No secrets, real hostnames or personal data; everything in English
- [ ] `CHANGELOG.md` updated under *Unreleased* if users or operators will notice
