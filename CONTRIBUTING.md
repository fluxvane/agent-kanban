# Contributing to agent-kanban

Thanks for helping. `agent-kanban` is a PostgreSQL-backed task board for many AI agents working in parallel
(atomic claims, leases, heartbeats, pause on 429) with an MCP server, a CLI and a web board.

By taking part you agree to the [Code of Conduct](CODE_OF_CONDUCT.md). Report security problems privately, see
[SECURITY.md](SECURITY.md).

## Getting set up

```bash
git clone https://github.com/fluxvane/agent-kanban.git
cd agent-kanban
uv sync --extra server        # .venv with the project in editable mode and the server extra
docker run -d --name ak-test-pg -e POSTGRES_PASSWORD=pw -e POSTGRES_DB=ak_test -p 55432:5432 postgres:17-alpine
export KANBAN_TEST_DATABASE_URL=postgresql://postgres:pw@127.0.0.1:55432/ak_test
```

You need Python 3.11+, [uv](https://docs.astral.sh/uv/) and Docker (or any local PostgreSQL 14+).

## Ground rules

The full list is in [AGENTS.md](AGENTS.md); it applies to humans and AI agents alike. The short version:

- **Client code is Python stdlib only** (CLI, hooks, MCP stdio proxy, plugin). The server's third-party packages
  live in the `[server]` extra and are imported lazily. New dependencies need a maintainer's OK.
- **Compatibility is contractual.** The 8 original `kanban_*` MCP tools and the CLI commands and flags do not change
  incompatibly; `tests/test_compat_*.py` enforce it and must not be edited to make a test pass.
- **Schema changes are migrations.** `schema.sql` is frozen; add an ordered entry to `MIGRATIONS` in
  `src/agent_kanban/storage/db.py`, additive where you can.
- **No secrets, real hostnames or personal data** anywhere. Fake tokens in tests are assembled at runtime so that
  secret scanners do not trip.
- **English only** in code, docs, UI text and commit messages.

## Workflow

1. Open an issue first for anything bigger than a small fix, so we can agree on the approach.
2. Branch from `main` and open the pull request against `main`, the only long-lived branch. Maintainers may push to it directly once the checks below pass.
3. Write the failing test first, then make it pass. Keep the change focused.
4. Run the checks:

   ```bash
   uv run python -m unittest discover -s tests -v   # full suite, several minutes
   uv run --python 3.11 --extra server --isolated python -m unittest discover -s tests   # the oldest supported Python
   uv run ruff check . && uv run ruff format --check .
   ```

5. Commit messages: `<type>(<scope>): <short description>` with type one of `feat`, `fix`, `refactor`, `test`,
   `docs`, `chore`, `style`. One logical change per commit.
6. Add a line to `CHANGELOG.md` under *Unreleased* for anything users or operators will notice.
7. CI only lints: the tests, end-to-end ones included, run on your machine. Say in the pull request that the full suite
   passed on the last commit. A maintainer reviews and merges.

## Testing notes

- Tests need a **local** PostgreSQL (`KANBAN_TEST_DATABASE_URL`); the suite runs thousands of statements, so never
  point it at a remote or shared server. `tests/helpers.py` gives every test its own schema (`CREATE SCHEMA
  t_<rand>`) and drops it afterwards. Without the variable, DB tests are skipped with a loud message (and fail when
  `CI` is set). Raw SQL in tests: `with k._session(write=True) as c: c.execute("... %s", (arg,))`, rows are dicts.
- Tests bind port `0` (OS-assigned), never a fixed port.
- **No wall-clock dependence.** Shared CI runners can stall for seconds, so a test must never `time.sleep()` past a
  lease or pause deadline or assert that something finishes within N seconds:
  - leases, pauses, staleness: `self.fake_clock()` (`TempDBTestCase`) freezes `core._now`; move time with
    `clock.advance(secs)`. For a CLI subprocess, backdate the row via SQL instead.
  - threads and servers: synchronize on an event, a queue or the response itself, never on a sleep.
  - waits on another thread or process use `HANG_GUARD_SECS` from `tests/helpers.py`; it only turns a deadlock
    into a failure, no result may depend on it.
- Web UI changes: there is no build step. Run a local board (see `AGENTS.md` > Commands), check it in a browser at
  phone, tablet and desktop widths in light and dark, and add a source-level pin in `tests/test_web_*.py`.

## Releases

| Event | What runs |
|---|---|
| Push or merge into `main` | `ci.yml`: lint. The tests run locally before the merge. Nothing is built or deployed; there is no dev environment. |
| GitHub Release `vX.Y.Z` published on `main` | `release-prod.yml`: checks that the tag is on `main` and that `pyproject.toml`, `__init__.py` and `CHANGELOG.md` say `X.Y.Z`, refuses a version that was already published, builds `vX.Y.Z`, pushes it to `ghcr.io/fluxvane/agent-kanban`, pins it by digest (`vX.Y.Z@sha256:...`) in the GitOps repo and deploys production, then checks that production serves exactly that version. A failed deploy is rolled back automatically only if the database schema did not change. `release.yml` publishes the wheel to PyPI. |

To ship: bump the version in `pyproject.toml` and `src/agent_kanban/__init__.py`, move *Unreleased* in
`CHANGELOG.md` to `## [X.Y.Z] - <date>` on `main`, then publish a GitHub release
with a new tag `vX.Y.Z` targeting `main`. Never move or reuse a release tag; ship a new patch version instead.
The tag needs its `v`: a Release tagged `X.Y.Z` deploys nothing, and renaming its tag afterwards starts nothing either.
To redeploy or roll back to an earlier version, run *Release (production)* from the Actions tab on that version's tag. It
builds the image only if the registry does not have it yet.
