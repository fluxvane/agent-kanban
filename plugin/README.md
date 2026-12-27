# agent-kanban Claude Code plugin

Packages the [agent-kanban](https://github.com/fluxvane/agent-kanban) board for Claude Code:

| Component | What it provides |
| --- | --- |
| `.mcp.json` | MCP server `kanban` running `agent-kanban mcp` (stdio) — the `kanban_*` tools appear without `claude mcp add` |
| `skills/agent-kanban/` | The `agent-kanban` skill: `SKILL.md` (≈3.6 KB: claim protocol, statuses, monitoring, common errors) + `reference.md` (loaded on demand). A byte-identical copy of the repo's `skills/agent-kanban/`, enforced by `tests/test_skill_files.py` |
| `hooks/hooks.json` + `scripts/session_start.py` | A `SessionStart` hook that injects the resolved board, its lanes, the open-task count and the board's event cursor (with a one-line polling hint) into session context |

## Prerequisite

`agent-kanban` must be on `PATH`, and logged in to a hosted server (or pointed at a database):

```bash
uv tool install "agent-kanban @ git+https://github.com/fluxvane/agent-kanban@v0.3.0"
agent-kanban login --url https://<server>      # browser sign-in; renews itself
```

On a machine without a browser, create an API token in the web UI and use
`printf %s "$KANBAN_TOKEN" | agent-kanban login --url https://<server> --token-stdin`.

## Install

The repository is its own marketplace (`.claude-plugin/marketplace.json` lists `./plugin`). With read access to
`fluxvane/agent-kanban` on GitHub:

```bash
claude plugin marketplace add fluxvane/agent-kanban
claude plugin install agent-kanban@agent-kanban
claude plugin update agent-kanban@agent-kanban      # later
```

In a session: `/plugin marketplace add fluxvane/agent-kanban`, then `/plugin install agent-kanban@agent-kanban`.
From a checkout (development): `claude --plugin-dir /path/to/agent-kanban/plugin`. Every hosted server also
serves the full setup guide at `<server>/guide`.

Verify after enabling:

- `/mcp` shows `plugin:agent-kanban:kanban` as connected
- `/agent-kanban:agent-kanban` runs the skill
- a new session starts with an `agent-kanban board '<board>' (lanes: …): N open tasks; cursor=C; poll cheaply: kanban_list since=C include_closed=true` reminder (under 300 bytes); the agent polls with that cursor instead of re-listing the board

## Notes

- The SessionStart hook makes one call, `agent-kanban context --json`, with a 2.5 s budget and always
  exits 0 — it can never break or stall a session. When the binary is missing or the board unreachable,
  it prints nothing; a server too old to report `open_tasks` or `event_cursor` just omits the count, or
  the cursor and hint.
- `AGENT_KANBAN_BIN` overrides the binary name (useful for non-PATH installs).
- The plugin does not install the PostToolUse/SessionEnd heartbeat hooks; those stay per-directory
  opt-in via `agent-kanban hooks install` (see `agent-kanban hooks --help`).
