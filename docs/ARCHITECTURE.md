# Architecture: code map

Short on purpose: use it to find the file you need, then read the module docstring. Rules for agents live in
`AGENTS.md`. Running the server is covered in `docs/OPERATIONS.md`.

## Packages (`src/agent_kanban/`)

| Package | What lives there |
| --- | --- |
| `config.py`, `__init__.py` | Settings (env > `config.toml` > default), `__version__` |
| `core/` | Task logic. `from agent_kanban import core as k` is the public surface |
| `storage/` | Postgres pool, sessions and migrations, frozen `schema.sql`, GC, S3 bucket |
| `auth/` | Principals and board ACL (`authz`), sessions, users and their IdP identities (`identity`), API tokens, OIDC login, the OAuth 2.1 server for MCP/CLI (`oauth`), the bearer brute-force damper (`authlimit`) |
| `server/` | Hosted HTTP server: handler and dispatch (`app`), runtime, `/api/rpc`, `/mcp`, static UI |
| `client/` | Runs on the agent's machine: CLI, stdio MCP server, remote client (`remote`) and its browser sign-in (`oauth_login`), docs as files (`docfiles`), hooks, worktree binding, service, doctor |
| `integrations/` | GitLab MR sync (`gitlab`, `mr_sync`), merge poller, GitHub/GitLab webhooks, connecting repositories from the board page (`connect` for GitLab, `github_app`), notifications (`notify`), the language model client (`llm`) |

Everything a client runs is stdlib-only. psycopg and sentry-sdk come from the `[server]` extra and
are imported lazily (`storage/db.py`, `server/sentry_init.py`).

## core/

| Module | Contents |
| --- | --- |
| `__init__.py` | Re-exports every public and test-used name; holds no logic |
| `_base.py` | `STATUSES`, `OPEN`, `ACTIVE` (open minus `backlog`: what lists show and agents work on), lease defaults, `_now()`, roles, `_event_stmt`, `_parse_until`, `dumps` |
| `reaper.py` | `_session()` (every core call: throttled lazy reap, then one pooled transaction), `reap()`, `conn()` |
| `ops.py` | `op_id` idempotency (scoped per user, advisory lock, replay from `ops`) |
| `hierarchy.py` | Issue types and the epic > story/task/bug > subtask rules (`resolve`, `check_parent`, `check_children`) |
| `tasks.py` | `add_task`, hydration (links, deps, children and ancestors, MR state in one pipeline), `get_task`, `read_task` (get_task plus the archive, for readers), `list_tasks`, compact views |
| `claims.py` | `claim` (WIP limits, deps, path-overlap warning), `update`, `pause` |
| `deps.py` | Editing the dependencies of an existing task: the graph lock and circle detection |
| `presence.py` | `heartbeat`, `add_event`, `agents`, presence upserts |
| `views.py` | `board_view`, `needs_me`, `context` |
| `transitions.py` | State machine and role rules (`check_update`, `role_of`) |
| `boards.py` | Board resolution (arg > env > `.agent-kanban.toml` > git repo > `default`) and board admin |
| `links.py`, `pathglobs.py`, `redact.py` | Task links, glob overlap heuristic, secret redaction |
| `repos.py` | Repositories linked to a board: completes short MR refs, keeps the MR/PR and check states webhooks report |
| `markdown.py` | Python port of `static/md.js` `parse()` plus the lint behind `kanban_render` |
| `docs.py` | Shared Markdown docs of a board: revisions, outline/sections, `write_doc` (body with `base_rev`, `edits` or `append`), task links. File format of `doc push`/`export`: `client/docfiles.py` |
| `releases.py` | A board's releases (roadmap): dates, counts, `late`, one release per card, the open-cards gate |
| `usage.py` | The super admin's numbers: people, activity by day, counts. Never a name of a board or a text |
| `roadmap.py` | The plan of a period: releases with their cards, other cards due in it, unplanned bugs, health and percentages |
| `history.py`, `metrics.py` | Closed-task history (live + `task_archive`), board metrics |

**Test seams:** tests patch `_now`, `_touch_stmts`, `_reap_at` and `REAP_THROTTLE_SECS` on the `core` package.
Submodules therefore call them as `_k.<name>(...)` (`from agent_kanban import core as _k`), never as imported
names. Keep that pattern when you add a caller.

**Round trips are the budget.** `storage.db.Session.batch()` sends several statements in one pipeline. A claim
is 2 round trips (3 when the task names a repo), an update 2, a heartbeat 1, a `get_task` 1. Build statements first and batch them.

**Authorization choke point:** every core entry calls `authz` (`effective`, `require`, `read_filter`,
`task_scope`, `check_task`). A hidden board or task answers exactly like a missing one.

## server/

| Module | Contents |
| --- | --- |
| `app.py` | Settings, `ROUTE_AUTH` (every route's auth class), `route_class`, the handler `H` (HTTP/1.1 plumbing, desync guard, `_get`/`_write` dispatch), `KanbanServer`, `make_server`, `main` |
| `routes/board.py` | Mixin: board data API (`/api/board`, `/api/task/*`, needs-me, metrics, history, members), board management (`/api/boards[/<name>[/rename\|archive]]`, logic in `core/boards.py`) and UI writes |
| `routes/attachments.py` | Mixin: `/api/s3/*`, `/api/s3-list`, `/api/s3-upload` |
| `routes/stream.py` | Mixin: `/api/stream` SSE and the stream caps |
| `routes/docs.py` | `/api/docs*`: the Docs tab (logic in `core/docs.py`) |
| `routes/repos.py` | `/api/boards/<name>/{repos,connect}*` and `/auth/connect/callback`: the Repositories section (logic in `core/repos.py`, `integrations/connect.py`, `integrations/github_app.py`) |
| `routes/assist.py` | `POST /api/assist`: smart create, its prompts, answer format and limits (model client in `integrations/llm.py`) |
| `routes/admin.py` | `GET /api/admin/usage`, for a super admin (404 for anybody else) |
| `routes/auth.py`, `routes/tokens.py` | `/auth/*` login flow and invites; `/api/tokens`, `/api/oauth/grants` (connected apps) |
| `routes/oauth.py` | OAuth 2.1 for MCP clients and `agent-kanban login`: `/.well-known/*`, `/oauth/{register,authorize,consent,token,revoke}` (logic in `auth/oauth.py`) |
| `routes/landing.py` | The public home page at `/` for visitors, `/robots.txt`, `/sitemap.xml`, `/llms.txt`; off unless `KANBAN_LANDING_PAGE` (page and scripts: `docs/HOME_PAGE.md`) |
| `net.py` | Public URL, trusted proxies, client IP, Host/Origin allowlist |
| `caching.py` | gzip negotiation, ETag from one whole-DB change token (the docs API hashes its answer instead: `H._send_hashed`) |
| `rpc.py` | `POST /api/rpc`: allowlisted core calls for remote clients |
| `mcp_http.py` | `POST /mcp` (Streamable HTTP, JSON mode); tool definitions come from `client/mcp_server.py` |
| `runtime.py` | JSON logs, LISTEN/NOTIFY hub, leader election and leader-only jobs, readiness |
| `static/` | Web UI, see below |

New route: add it to `ROUTE_AUTH` (`tests/test_authz_web.py` fails on a route without a class). Then handle it in a `routes/`
mixin, a module called from `app.EXTRA_GET` / `EXTRA_WRITE`, or one with `handle_get` / `dispatch_write` called
from `H._get` / `H._write` (as `routes/docs.py` does).

## How calls reach core

- **Local:** CLI, stdio MCP server and hooks call `core` directly against `KANBAN_DATABASE_URL`.
- **Remote** (`KANBAN_URL` or `[remote] url` set; `agent-kanban login` signs in through the browser with
  `client/oauth_login.py`, and `remote.OAuthSession` refreshes the token): `client/remote.py` sends the same calls to `POST /api/rpc`
  with a bearer token. MCP clients can also use `POST /mcp` directly.
- **Web UI:** `server/app.py` and its `routes/` call `core` as the signed-in principal (or SYSTEM when auth is
  off).

## Web UI (`server/static/`)

Plain scripts, no build step, CSP `script-src 'self'`. `index.html` loads them in this order:

1. `md.js`, `hierarchy.js` (issue-type rules, mirrors `core/hierarchy.py`; node-tested), `auth.js`, `loading.js` (the
   progress bar and the spinner on a busy button)
2. `app-base.js` (helpers, `api`, formatting, modal), then `mdfield.js` (the shared markdown editor field: toolbar, Write/Preview tabs, image upload; calls `md.js`/`el` from earlier files)
3. `app-state.js`
4. the views: `app-board.js`, `app-needs.js`, `app-backlog.js` (the Backlog tab: `backlog` tasks, kept off the
   board), `app-agents.js`, `app-dashboard.js` (the Dashboard tab: figures worked out from the board payload, plus
   `/api/metrics` and `/api/history`), `app-history.js`
5. `app-drawer.js`, `app-boards.js`, `app-repos.js`, `app-docs.js` (the Docs tab; API in `routes/docs.py`),
   `app-roadmap.js` (the Roadmap tab and putting cards into releases; API in `routes/releases.py`),
   `app-calendar.js` (the Calendar tab and the deadline tag and field; draws the `/api/board` payload),
   `app-plan.js` (the Roadmap's Plan and Timeline views; `GET /api/roadmap`),
   `app-assist.js` (Smart create in the New task dialog; `POST /api/assist`),
   `app-admin.js` (the super admin's Admin page; `GET /api/admin/usage`, `core/usage.py`)
6. `app.js` (keyboard shortcuts, live updates, init)
7. `tokens.js`

They share one global scope. Top-level code may only call what an earlier file defines. Text reaches the DOM
through `textContent` (`el()`), never `innerHTML`. `/static/` serves only flat names (`[a-z0-9_-]+.(js|css|svg|png|webp|avif)`).
`guide.html` (`/guide`) is the public setup page; `consent.html` is the page of `/oauth/consent`;
`home*` is the public home page, separate from the board: neither loads a script of the other (`docs/HOME_PAGE.md`).

**Shell.** `index.html` is a sidebar (`#side`: the view tabs, Guide, status, theme, account) next
to a main column (top bar with the board switcher, search and New task; the views). `renderTabs()` fills every
`nav.tabs`: the sidebar one and `#tabs-m`, the bottom bar phones use (≤ 860 px, where the sidebar is a drawer).
Scripts find elements by id, so moving an element inside the shell needs no JS change.

## Database

`storage/schema.sql` is the frozen v10 base; later changes are ordered entries in `storage/db.py` `MIGRATIONS`.
Tests run against local Postgres (`KANBAN_TEST_DATABASE_URL`), one schema per test (`tests/helpers.py`).

## Tests

`unittest`, one file per area (`tests/test_<area>.py`). `tests/test_compat_*.py` are the compatibility contract
and must not be edited. Helpers: `TempDBTestCase` (fresh schema, `fake_clock()`), `WebServer` (port 0),
`AuthzCase` (users, boards, tokens). `tests/js/` runs under node (16 or newer; CI pins 24) when it is installed;
`tests/js/ui_stub.js` loads the real UI scripts under a small DOM stub, for behavior tests of a view.
