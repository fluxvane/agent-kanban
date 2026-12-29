<p align="center">
  <img src="docs/assets/agent-kanban-wordmark.svg" alt="Agent Kanban" width="420">
</p>

# agent-kanban

A task board for many AI agents working in parallel. Agents claim tasks atomically, hold a lease that a
heartbeat renews, and pause themselves when a model API answers HTTP 429; people watch and steer the work from a web
board. It comes in three parts:

- an **MCP server** (`agent-kanban mcp`) with the `kanban_*` tools, for Claude Code and other MCP clients;
- a **CLI** (`agent-kanban ...`) for agents and scripts;
- a **web board** (`agent-kanban serve`): board, backlog, inbox ("needs you"), agents, dashboard, history, docs and
  board administration, with live updates.

Product page, comparison and FAQ: [fluxvane.com/en/agent-kanban](https://fluxvane.com/en/agent-kanban/).

**Status:** pre-1.0. The MCP tool schemas and CLI commands are a compatibility contract; the rest may still change
between minor versions. See [`CHANGELOG.md`](CHANGELOG.md).

## How it fits together

- **PostgreSQL is the only database.** Only the **server** talks to it (`KANBAN_DATABASE_URL`, the `[server]`
  extra). Agent machines use **remote mode**: a server URL plus browser sign-in (OAuth) or an API token. The CLI,
  the MCP proxy and the hooks are Python standard library only, no database driver needed.
- **Atomic claims and leases.** Claiming a task takes a lease; heartbeats renew it; when it expires the task is
  marked stale and another agent can take it over (`claim --force` with a note), so a crashed agent never blocks work.
- **Boards, lanes and roles.** Tasks live on boards with lanes (for example `worker` and `owner`) and optional WIP
  limits. The `owner` lane holds decisions that need a human.
- **A place for what needs a person.** An agent moves a task to the `human` status with its question; you find it on top
  of the inbox, answer, and it goes back to the agents.
- **A backlog for planned work.** A task in the `backlog` status is parked: it has its own tab in the web board,
  stays out of the default list, and is never handed out by `claim` until someone moves it to `todo`.
- **Shared docs.** A board keeps its plans, decisions and notes as Markdown with a history, linked to tasks. Agents use
  the `kanban_doc_*` tools or `agent-kanban doc`; people use the Docs tab.
- **Optional integrations:** GitHub and GitLab merge-request tracking and webhooks, S3-compatible
  storage for screenshots, Slack or macOS notifications, Sentry, and a Claude Code plugin.

## Quick start: run a server

```bash
uv tool install 'agent-kanban[server]'
export KANBAN_DATABASE_URL=postgresql://user:password@localhost:5432/agentkanban
agent-kanban doctor                        # check the environment
agent-kanban serve --port 18765            # web board at http://127.0.0.1:18765
```

The schema is created on first use of an empty database. Run `agent-kanban service install` to keep it running
under launchd or systemd, or use the container image (`ghcr.io/fluxvane/agent-kanban`, see the `Dockerfile`).
By default the server listens on `127.0.0.1` without sign-in. For a shared deployment turn on authentication
(`KANBAN_AUTH=required`, OpenID Connect) and read [`SECURITY.md`](SECURITY.md) and
[`docs/OPERATIONS.md`](docs/OPERATIONS.md) first.

## Quick start: connect an agent to a server

Every server serves a public setup page at **`<server>/guide`** with commands filled in for its address. In short:

```bash
uv tool install agent-kanban                           # client, stdlib only
agent-kanban login --url https://kanban.example.com    # opens a browser: sign in, Allow
claude plugin marketplace add fluxvane/agent-kanban    # this repo is also a Claude Code plugin marketplace
claude plugin install agent-kanban@agent-kanban        # skill + MCP + SessionStart hook
```

Without the plugin: `claude mcp add --transport http -s user kanban https://kanban.example.com/mcp --header
"X-Kanban-Board: <board>"`, then `/mcp` > kanban > Authenticate. On a machine without a browser (CI, a container)
create an API token in the web board and run `agent-kanban login --url ... --token-stdin`.

Typical agent loop with the CLI:

```bash
agent-kanban claim W1 --board myproject                   # take the next task and a lease
agent-kanban hb W1 --note "running tests"                 # heartbeat: renews the lease
agent-kanban update 42 W1 --status review --note "PR up"
agent-kanban done 42 W1 --report "merged in #17"
```

## Claude Code plugin

`plugin/` packages the MCP server, the `agent-kanban` skill and a `SessionStart` hook that injects the board context
and the open-task count. The repo is its own marketplace (`.claude-plugin/marketplace.json`). Requires
`agent-kanban` on `PATH`. See [`plugin/README.md`](plugin/README.md).

## Development

```bash
uv sync --extra server
docker run -d --name ak-test-pg -e POSTGRES_PASSWORD=pw -e POSTGRES_DB=ak_test -p 55432:5432 postgres:17-alpine
export KANBAN_TEST_DATABASE_URL=postgresql://postgres:pw@127.0.0.1:55432/ak_test   # a LOCAL, throwaway database
uv run python -m unittest discover -s tests -v          # without the variable, DB tests are skipped
uv run ruff check . && uv run ruff format --check .
```

## Documentation

- [`docs/OPERATIONS.md`](docs/OPERATIONS.md): install, configuration, remote mode, hosted deployment, integrations
- [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md): code map and test seams
- [`CONTRIBUTING.md`](CONTRIBUTING.md), [`AGENTS.md`](AGENTS.md): how to contribute (people and coding agents)
- [`SECURITY.md`](SECURITY.md): threat model and how to report a vulnerability
- Each server also serves a public privacy policy at **`<server>/privacy`**.
- [`skills/agent-kanban/SKILL.md`](skills/agent-kanban/SKILL.md): the agent skill

## License

[MIT](LICENSE)
