# AGENTS.md: rules for coding agents (and humans) working in this repo

`agent-kanban` is a task board (PostgreSQL) for many AI agents working in parallel: atomic claims, leases and
heartbeats, pause on HTTP 429, with an MCP server, a CLI and a web board.

Start with `docs/ARCHITECTURE.md` (code map, test seams), then `CONTRIBUTING.md` (workflow). Operator-facing
behavior is described in `docs/OPERATIONS.md`.

## Hard rules

Breaking one of these is a stop-and-ask, not a judgment call.

1. **Stdlib only on the client.** The CLI, the MCP stdio proxy, hooks and the plugin run on Python >= 3.11 with
   no third-party imports. The hosted server has the `[server]` extra (`psycopg[binary,pool]`, `sentry-sdk`),
   always imported lazily. Adding any other dependency needs a maintainer's approval. The only
   dev tool is `ruff`. Tests use `unittest`, not pytest.
2. **Backward compatibility is part of the API.**
   - Do not rename or remove the 8 `kanban_*` MCP tools or add `required` fields to them. New tools and new
     optional properties are fine.
   - Do not remove or rename CLI commands or flags.
   - `tests/test_compat_*.py` and `tests/fixtures/*` pin both contracts. **Never edit them to make a test pass**:
     if one fails, the code is wrong.
   - `src/agent_kanban/storage/schema.sql` is frozen. Schema changes are new, ordered `(version, sql)` entries in
     `MIGRATIONS` (`storage/db.py`), numbered max+1 **as of the branch you are merging into**, and additive where
     possible.
3. **No real secrets, hosts or personal data** in code, tests, docs, fixtures or commit messages. Fake tokens in
   tests are assembled at runtime (for example `"gh" + "p_" + "a" * 36`) so secret scanners stay quiet. Use
   `example.com` / `acme` style placeholders, never a real company, domain, IP or person.
4. **Everything in the repo is English**: code, comments, docs, UI text, tests and commit messages.
5. **Never point tests at a shared or remote database.** DB tests run against a local, throwaway PostgreSQL via
   `KANBAN_TEST_DATABASE_URL` (see Commands). Tests bind port `0`; for manual runs use a free port such as
   `18765`, never a port a real instance may be using.
6. **Do not touch the user's real board or configuration**: `~/.agent-kanban`, a running service, a real
   `KANBAN_URL`. For local work use an isolated `KANBAN_HOME` (a temp directory).
7. **Authorization is a choke point.** Every `core` entry goes through `authz`; a hidden board or task must answer
   exactly like a missing one. New routes are added to `ROUTE_AUTH` in `server/app.py`
   (`tests/test_authz_web.py` fails on a route without a class).

## Code and test conventions

- Python 3.11+, `ruff` (line length 120, rules E, F, W, I). Run `uv run ruff format` on files you create.
- Round trips are the performance budget: batch statements with `Session.batch()` (see ARCHITECTURE).
- Core test seams (`_now`, `_touch_stmts`, `_reap_at`, `REAP_THROTTLE_SECS`) are called through the package as
  `_k.<name>()`; keep that pattern for new callers.
- The web UI is plain scripts with no build step and a strict CSP (`script-src 'self'`): text reaches the DOM through
  `el()` / `textContent`, never `innerHTML`, and scripts never set a `style` attribute (use the CSSOM).
  Keep element ids stable: scripts look elements up by id.
- No wall-clock dependence in tests: freeze time with `fake_clock()` and synchronize threads on events, not sleeps.
- Test first. A bug fix comes with a test that fails without it; a feature comes with tests for its edge cases.
  Source-level pins (`tests/test_web_*.py`) are the convention for UI behavior.
- Redaction: anything that stores user text goes through `core/redact.py`.

## Workflow

1. `main` is the only long-lived branch: maintainers push to it, pull requests branch from it and target it. A push
   deploys nothing (see `CONTRIBUTING.md` > Releases), but what is on `main` must be ready to release: run the checks first.
2. Write the failing test, make it pass, change nothing unrelated.
3. Run the checks (below) and keep them green. CI only lints: nobody else runs the tests before a merge.
4. One commit per logical change, `<type>(<scope>): <short description>`, types `feat`, `fix`, `refactor`,
   `test`, `docs`, `chore`, `style`. Update `CHANGELOG.md` under *Unreleased* for user-visible changes.

## Stop and ask a human when

- the task is ambiguous or contradicts existing code or tests;
- a compat test fails and the code cannot be fixed to satisfy it;
- you need a new dependency, a non-additive schema change, or a change outside this repository.

## Commands

```bash
uv sync --extra server                                # create .venv, install editable + the server extra
docker run -d --name ak-test-pg -e POSTGRES_PASSWORD=pw -e POSTGRES_DB=ak_test -p 55432:5432 postgres:17-alpine
export KANBAN_TEST_DATABASE_URL=postgresql://postgres:pw@127.0.0.1:55432/ak_test   # unset: DB tests are skipped
uv run python -m unittest discover -s tests -v        # the whole suite (several minutes)
uv run python -m unittest tests.test_core -v          # one module
uv run ruff check . && uv run ruff format --check .   # lint and format
# a local board to click through (isolated config, separate schema, throwaway port):
KANBAN_HOME=$(mktemp -d) KANBAN_DATABASE_URL=$KANBAN_TEST_DATABASE_URL uv run python scripts/seed_demo.py --schema ak_demo
KANBAN_HOME=$(mktemp -d) KANBAN_DATABASE_URL="$KANBAN_TEST_DATABASE_URL?options=-c%20search_path%3Dak_demo" \
  uv run agent-kanban serve --port 18765
```

## Code map

See `docs/ARCHITECTURE.md`. Packages under `src/agent_kanban/`: `core/` (task logic, `from agent_kanban import core
as k`), `storage/` (Postgres, migrations), `auth/`, `server/` (web, `/api/rpc`, `/mcp`, static UI), `client/` (CLI,
MCP stdio, hooks), `integrations/` (GitHub/GitLab webhooks, MR sync, notifications).
