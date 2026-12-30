# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [Unreleased]

## [0.12.2] - 2026-12-30

### Fixed
- Dashboard: the created and done chart ends on today. On a server ahead of UTC it left out today for the first
  hours of the day, and on a server behind UTC it could end on tomorrow.

## [0.12.1] - 2026-12-30

### Changed
- The source code is public on GitHub. CI and the PyPI release run on GitHub-hosted runners.
- The package page on PyPI and the README link to the product page, https://fluxvane.com/en/agent-kanban/, and to the
  setup guide.
- The Admin page shows the list of people first, 20 per page, with the *AI for tasks* switch next to each name.

## [0.12.0] - 2026-12-29

### Upgrade notes
- Migration 36 adds `users.ai_access`. A production release with this migration is not rolled back automatically if
  its deploy fails.
- With sign-in on, the AI writing help (Smart create) is now off for everybody until a super admin switches it on per
  person on the Admin page. Set `KANBAN_AUTH_SUPER_ADMINS` first.

### Added
- *AI help* switch per person on the Admin page.

## [0.11.1] - 2026-12-29

### Changed
- The public home page opens with an illustration of two agents requesting the same task. Scroll to enter the board tour.

### Fixed
- The public home page keeps Setup and FAQ in reach on phones, fits the tour to the available space, and shows
  comparisons and setup commands without sideways scrolling. Self-host now jumps directly to the server instructions.

## [0.11.0] - 2026-12-29

### Upgrade notes
- No database migration.
- Nothing changes at `/` until you set `KANBAN_LANDING_PAGE=1`.

### Added
- **A public home page for a hosted server**, off unless you set `KANBAN_LANDING_PAGE=1`. Visitors without a session see at `/`
  that two agents never claim the same task, how to set the server up, and answers to common questions, in one scroll
  through the life of a task. Signed-in people and links into the board work as before. The server then also answers
  `/robots.txt`, `/sitemap.xml` and `/llms.txt`, and the page carries a canonical address, a share image and structured
  data. It adds no dependency and the board loads none of it. See "Public home page" in `docs/OPERATIONS.md` and
  `docs/HOME_PAGE.md`.
- **Filter by deadline.** *Due* on the Board, Backlog and Calendar shows what is overdue, due today, due in the next 7 days, or
  has no deadline. It combines with the other filters, such as *Release*, and is part of the address.
- `HEAD` requests to the public pages and static files are answered instead of refused with 501.

### Changed
- The board's own page asks search engines not to index it.

## [0.10.1] - 2026-12-29

### Changed
- **Production releases use the GitHub Container Registry only.** The image is built, pushed and pinned as
  `ghcr.io/fluxvane/agent-kanban`; the second registry is gone. A host that pulls it needs access to that package.
- Running *Release (production)* by hand on a tag builds the image when the registry does not have it yet, instead of
  stopping with "publish the release first".

## [0.10.0] - 2026-12-29

### Upgrade notes
- This release moves the database schema from v31 to v35. A deploy that fails is therefore not rolled back automatically.
- Migration v32 adds the `due_date` column to `tasks`. Existing tasks have no deadline.
- Migration v33 adds a notify trigger for deleted docs. No existing data is changed.
- `kanban_list` and `agent-kanban list` answer in the paged form above 100 matches, and `add` refuses some statuses (see
  *Changed*). Files written by `doc export` now have a `base` line: `agent-kanban` 0.9.0 and older cannot push them.
- Migration v34 adds the `start_date` column to `releases` and an index on the archived tasks.
- **An owner (`KANBAN_AUTH_OWNERS`) no longer sees every board.** Migration v35 makes each owner a member of the boards
  they created and of the installation's boards that have no member. On other boards, and for other people's tasks on a
  shared board, they now see what any member sees. It also adds the table `user_activity`.
- On a server with customers, leave `KANBAN_AUTH_BOOTSTRAP_ADMINS` empty: it still puts its addresses on every board. Somebody
  who was in it keeps those boards also as a super admin: see "Super admin" in `docs/OPERATIONS.md`.

### Added
- **A Dashboard for every board.** One page with what waits for you or is stuck, tasks by status, created and done per
  day, what is due in the next 7 days, who works on what, the open releases, and what was finished last. It takes the
  place of the Metrics tab (key `5`) and keeps its numbers under *Speed*; old links to Metrics open it. `/api/metrics`
  also says how many tasks were `created` each day.
- **A super admin and an Admin page.** The addresses in `KANBAN_AUTH_SUPER_ADMINS` can see how many people use the server,
  how many were active by day, week and month, and one line per person (name, email, joined, last active, number of
  boards and open tasks). Never a board name, a task title or content, and the role opens no board. Everybody else is an
  ordinary user. See "Super admin" in `docs/OPERATIONS.md`.
- **Smart create: AI help in the New task dialog.** Write a few words in any language or add a screenshot, and get a title,
  a structured description and a type in English to check. *Translate to English* changes the language only,
  and *Format Markdown* the layout only. It fills in the form, can be undone, and creates nothing by itself. Off until an
  operator sets `KANBAN_LLM_BASE_URL` and `KANBAN_LLM_MODEL` (any service with an OpenAI-style chat API). See "Smart create" in `docs/OPERATIONS.md`.
- **A `human` status for work that waits for a person.** An agent that needs a decision, an access or a manual step moves
  its task there and must say in the note what it needs. These tasks come first in the Inbox, with the question, and have
  their own column on the board. **Answer** writes your text into the task and sends it back to To do. Agents never claim
  them and they never go stale. You can create a task there too (`add --status human`, `kanban_add status="human"`,
  "Add to: Human"). See "Human" in `docs/OPERATIONS.md`. No migration.
- **Delete a doc** with its whole history, from its page or with `agent-kanban doc delete SLUG --yes`, for text that must
  not stay. If somebody deletes a doc you are editing, your text stays and can be saved as a new doc. A board whose docs are deleted can be deleted too. Migration v33.
- **Agents can read the history of a doc**: `kanban_doc_get history=true` and `agent-kanban doc history SLUG`.
- `agent-kanban doc push --remove-task ID` unlinks a task.
- **Agents can read archived tasks.** `kanban_get` and `agent-kanban show` answered `null` for a task that `gc` had moved
  to the archive, as if it never existed. They now return it, marked `archived: true`.
- **Tasks can have a deadline**, a calendar day: `agent-kanban add|update --due YYYY-MM-DD` (`''` clears it), `due_date`
  on `kanban_add` and `kanban_update`, and the web UI's task panel and New task dialog. Lists and cards show it, and every
  change is an event on the task.
- **The Roadmap shows the plan of a quarter or a year.** *Plan*: how much is done against how much time has gone, what is
  overdue, due soon, blocked or a bug, and every task under its release with its status, assignee and deadline.
  *Timeline*: the releases as bars with their progress, the deadlines of their tasks and today. Each release is on
  track, at risk or off track, computed from its tasks, and says why. The list of all releases stays as *Releases*.
- **Releases can have a start date**: `agent-kanban release add|update --start`, `start_date` on `kanban_release_write`,
  and the release dialog.
- **Calendar tab in the web UI** (key `c`): tasks on the day of their deadline, as Today, Week or Month. Open tasks past
  their deadline are marked overdue and listed first under Today. It shares the filters of the Board.
- A public `/privacy` page describing the data the application processes, linked from the sign-in screen, setup
  guide and OAuth consent screen.

### Changed
- **A compact task list stops at 100 tasks.** `kanban_list` and `agent-kanban list` without `full` or a limit
  returned every matching task: 137 KB for the 769 active tasks of one server, more than an agent can read in one
  reply. Up to 100 matches the answer is unchanged. Above that it is the first 100 in the paged form that `full`
  and `limit` already use, `{tasks,total,limit,offset}` (in text mode a `showing 100 of N` footer); read on with
  `offset` / `--offset`. `offset` alone now pages too. A compact `since` poll is still capped only by an explicit `limit`.
- **A long section of a doc is cut like a long doc.** Over 20,000 characters, `section` answers with the start of the
  section and the outline of its subsections; `full=true` / `--full` gives all of it. Asking for the title section used to
  return the whole doc, up to 256 KiB.
- **A new task starts in `todo`, `backlog` or `human`.** `kanban_add` refuses any other status, and `agent-kanban add --status` also
  takes `claimed` and `in_progress` together with `--assignee`. A task could be created `blocked` without a reason, or
  `done`; move it there with an update instead.
- **A very long note is cut in the short answers** of claim, update and `show`, after 500 characters. `kanban_get` and
  `show --full` return all of it.
- **The Docs list shows 50 docs at a time**, says how many match, and loads more on request. A search used to load the
  full text of every match on the board.
- The board details page shows one section at a time (Overview, General, Lanes, Repositories, Members) behind a menu, and
  a link can open a section directly. Renaming a board moved out of the danger zone.
- Static CSS, JavaScript and SVG assets now use ETag revalidation and gzip compression.
- Modal dialogs trap keyboard focus and make background content inert; Inbox rows also open with Space.

### Fixed
- **`doc push` no longer undoes changes made on the board.** Pushing an exported file sent its kind, status and task
  links as they were at the export, which revived replaced plans and restored removed links. The export now remembers
  them (`base` in the header) and a push sends only what the file changed; a task taken out of `tasks` is unlinked.
- **A stale `base_rev` is refused when only the title changed**, so two people renaming a doc no longer overwrite each other.
- `doc push` says which task links it changed instead of `unchanged`, and `doc export` onto an existing file is an error
  instead of a traceback.
- **Secrets are removed from board descriptions** before storing, as in tasks and docs. Text stored earlier is not
  changed: save such a description again. The `kind` of an event must be a short name.
- `format=table` together with `fields` crashed when `fields` left out a standard column. The columns are now the fields
  asked for.
- `total` counts only the changed tasks when a `since` poll is paged.
- `agent-kanban ... | head` ends quietly instead of printing `Broken pipe`.
- **An open Docs page no longer downloads the whole doc on every board event.** The docs API answers 304 when nothing
  the reader sees has changed.
- **A doc editor you have not typed in follows the newest revision** instead of reporting a conflict, and "Replaced by"
  lists only active docs.
- The New task dialog keeps its size when a possible parent has a long title. It used to grow with it and run off the
  screen.
- **Number keys open every tab:** `5` (now Dashboard), `6` History and `7` Boards did nothing.
- **A renamed or transferred repository keeps updating.** A repository connected from the board page is now recognized by
  its GitLab or GitHub id: the next event moves it, its task links and its MR states to the new path. Before, states
  froze and merged MRs stopped closing tasks while the board still showed a recent "Last event". An event that does not
  match the linked repository no longer counts as one and is logged as a warning. Adding a renamed repository again
  updates it instead of linking it twice.
- **Errors of notifications and the merge poller are in the server log** (JSON with `LOG_FORMAT=json`), not only in
  `<KANBAN_HOME>/web.log`. They never contain the Slack webhook URL.
- **Documentation:** an expired lease does not return a task to `todo`: the task turns stale and another agent takes it with
  a forced claim. Settings for notifications, the merge poller, MR sync and identity providers are now documented.

## [0.9.0] - 2026-12-28

### Upgrade notes

- Migration v31 adds the `releases` and `release_tasks` tables. A production release with this migration is not
  rolled back automatically if its deploy fails.

### Added
- **Releases: a roadmap for each board.** A release has a name, a target date, a status, a short goal and optionally a
  doc of the board; a card is in at most one release. `agent-kanban release add|list|show|update`, `add --release`,
  `update --release` and `list --release`, or the `kanban_release_list`, `kanban_release_show` and
  `kanban_release_write` tools. An epic comes alone: you are told which open children are left and add them with
  `--with-children`. Marking a release as released while cards are open needs `--force`. Archived cards keep counting.
  See "Releases" in `docs/OPERATIONS.md`. Migration v31.
- **Roadmap tab in the web UI** (key `9`): releases by target date with days left, progress, blocked cards, open
  decisions and a late mark; open one to see its cards grouped into blocked, open and done; create and edit releases.
  Cards go into a release from the task drawer or in bulk from the Backlog, and the Board filters by release. On narrow
  phones the bottom bar labels are smaller so that all nine fit.
- **Dependencies can be changed after a card is created.** `agent-kanban update <id> <agent> --depends-on ID` /
  `--remove-depends-on ID`, `kanban_update add_depends_on` / `remove_depends_on`, and the task drawer add and remove
  them. A change that would make a circle is refused with the circle named, and every change is an event on the card.
- **Title, description and parent can be corrected from the CLI and MCP.** `agent-kanban update --title`, `--desc`,
  `--parent` / `--clear-parent` and `kanban_update title` / `description` / `parent_id` (`0` detaches). Replaced text
  stays in the card's history, also for edits made in the web UI.
- **Blocked cards by reason.** The web Inbox groups blocked cards by their blocker reason, shows the cards without one
  as their own group, and names the cards a blocked card still waits for. Tick several cards to set their reason at
  once, or run `agent-kanban blocker-kind <agent> <kind> <id>...`: each card follows the usual permission rules,
  refused ones are listed, and every change is recorded on the card.
- The agent skill now says that blocking needs `blocker_kind`, what `waiting_ci` is for, and that an expired lease
  keeps its assignee.
- `kanban_context` and `agent-kanban context --json` report `open_tasks`, the number of open tasks on the board.

### Fixed
- The Claude Code SessionStart line no longer says "unknown open tasks" on a large hosted board: it takes the count
  from the one `context` call instead of listing every card. With an older server the line carries no count.

### Changed
- Agent Kanban has a new card-shaped K logo and a shared cobalt and mint palette across the board, sign-in,
  setup guide and consent screen, in both light and dark mode.

## [0.8.0] - 2026-12-24

### Added
- **Docs: plans, decisions and notes on the board.** Every member of a board shares its Markdown docs, with history
  and links to tasks, through `kanban_doc_list`, `kanban_doc_get` and `kanban_doc_write` or
  `agent-kanban doc list|show|push|export`. Two agents cannot overwrite each other: replacing a doc needs the
  revision it was based on, while find/replace edits and appends apply to the latest text.
  See "Docs" in `docs/OPERATIONS.md`. Migration v28.
- **Agents see the plan of the task they claim.** `kanban_claim`, `kanban_get` and `agent-kanban show` list the docs
  linked to the task, its parent or its epic. Reading a doc shows the progress of its tasks, archived ones included.
  Migration v29.
- **Docs tab in the web UI** (key `8`): read, write, search and link docs, see the progress of their tasks, and restore
  an old revision. Pages update live, and text you are writing is kept when somebody else saves the same doc. The task
  drawer lists the docs of a task. Migration v30.
- **Connect GitHub from the board page.** "Add from GitHub" lists the repositories your GitHub App is installed on and
  links the ones you pick; the App's single webhook then reports them all. Pull requests now show their state and a
  CI status, the worst of all workflows and checks of the head commit. They are shown only: an open or failing pull
  request does not block `done`. The App is read-only and needs no private key. Set `KANBAN_GITHUB_APP_SLUG`,
  `KANBAN_GITHUB_CLIENT_ID`, `KANBAN_GITHUB_CLIENT_SECRET` and `KANBAN_WEBHOOK_GITHUB_SECRET`. Migration v27.
- **Connect GitLab from the board page.** A new Repositories section signs in to GitLab, lists your projects and
  sets up a webhook for the ones you add, each with its own token and limited to its own repository. Recent merge
  request states are imported, "Close on merge" is a switch per repository, and branch pipelines are matched to
  their MR by commit. The GitLab token is revoked when you finish, never stored. Needs a GitLab OAuth application
  (`KANBAN_GITLAB_CLIENT_ID`, `KANBAN_GITLAB_CLIENT_SECRET`); see "Linked repositories" in `docs/OPERATIONS.md`.
  Migration v26.
- **Repositories linked to a board** (`agent-kanban repo link|unlink|list`, operator command). Short MR refs such
  as `be-app!12` never got a merge or pipeline state, because the project's full path was unknown; on a board that
  links the repository they now resolve, existing ones included. The GitLab webhook remembers the MR states of
  linked repositories, so an MR attached after it merged shows its state at once. Migration v25 adds `repos`,
  `board_repos` and `repo_mrs`. See "Linked repositories" in `docs/OPERATIONS.md`.
- **A backlog for planned work.** `backlog` is a new status before `todo`: open, but parked. Create a task
  there (`add --status backlog`, `kanban_add status="backlog"`, or "Add to: Backlog" in the web dialog) and
  it is never handed out by `claim`: claim-next only draws from `todo`, and claim-by-id answers
  `… is in the backlog …`. The orchestrator/owner (any signed-in user on a hosted server) promotes it with
  `update --status todo` and parks a task with `--status backlog`, which clears its assignee; workers can do
  neither. The web board has a **Backlog** tab (shortcut `3`) that lists these tasks with a "Move to To do"
  action; the Board tab keeps showing only the active work. See "Backlog" in `docs/OPERATIONS.md`.

### Changed
- **The default list is the active work, not everything open.** `list` / `kanban_list` / `count_tasks`
  without a status leave backlog tasks out; ask with `--status backlog`, or `--all` / `include_closed=true`
  for every status. The owner inbox and an agent's held-task count ignore the backlog too. Boards with no
  backlog tasks see no difference.
- **Number keys follow the tab order:** `3` now opens Backlog and `4` Agents (was `3`).

### Fixed
- **Secret redaction no longer stalls on repetitive text.** A note or description with thousands of consecutive word
  characters (such as `____`) or unfinished key headers took time quadratic in its length and could block the server.
- **GitLab webhooks update closed tasks.** A merge or pipeline event now refreshes the MR state of tasks that
  were already closed; out-of-order deliveries no longer overwrite newer states of linked repositories.
- **MR state for closed tasks.** `mr-sync` now refreshes the MR links of tasks closed in the last 30 days
  until the MR is merged or closed, instead of only ever scanning open tasks: a ticket closed before its
  MR finished no longer keeps a blank merge/pipeline state. `doctor` D09 reports whether a GitLab token is
  configured and how many MR links actually have a synced state, and the server logs one warning when the
  periodic sync is skipped for lack of a token.
- **Blocking needs a reason.** A task can no longer move to `blocked` without a `blocker_kind`: `core.update`
  refuses it for CLI `block` / `update --status blocked`, MCP `kanban_update` and the web API alike, with
  `--force` (CLI) / `force=true` (MCP) as the urgent bypass. The web drawer and drag-and-drop ask for the kind
  before blocking, and `/api/update` accepts `blocker_kind`.
- **The CLI takes either argument order.** `update`, `move`, `done`, `block` and `pause` accept `ID AGENT` or
  `AGENT ID`; `claim` and `hb` accept the id first too (`claim 12 W97`, `hb 12 W97`). `get` is an alias of
  `show`, which now prints the compact summary by default (`--full` for the whole task with events;
  `--compact` is still accepted). A bare `hb` inside a worktree bound by `worktree bind` heartbeats that
  agent and task.

### Upgrade notes
- Migrations 25-30 add the tables `repos`, `board_repos`, `repo_mrs`, `connect_grants`, `repo_checks`, `docs`,
  `doc_revisions` and `doc_tasks`, an index on `task_archive` and notify triggers for docs. No existing data is
  changed. A production release with these migrations is not rolled back automatically if its deploy fails.
- Scripts and agents that block tasks must now pass a `blocker_kind` (or force), and scripts that parse
  `agent-kanban show` need `--full` for the whole task with its events.

## [0.7.1] - 2026-12-18

### Changed
- **Install instructions use PyPI.** `/guide` and `docs/OPERATIONS.md` now install with
  `uv tool install agent-kanban` (agents) / `uv tool install 'agent-kanban[server]'` (a hosted server)
  instead of the git+tag URL, since the package is published on PyPI.

## [0.7.0] - 2026-12-18

### Removed
- **The Jira integration is gone**: the per-user Atlassian OAuth connection, the board ↔ project mapping,
  issue import and the status-push job, the `agent-kanban jira` CLI commands, the web UI controls and the
  Inbox "Jira" group. Migration v24 drops `jira_accounts` (including the sealed tokens), `board_jira` and
  `jira_sync`. The `cryptography` dependency, the `secretbox` key ring, doctor D09 and
  `KANBAN_ENCRYPTION_KEYS` / `KANBAN_JIRA_CLIENT_ID` / `KANBAN_JIRA_CLIENT_SECRET` go with it. The integration
  never ran against a live Atlassian app. The passive `jira` link kind for `*.atlassian.net/browse/…` URLs is
  gone too: they parse as plain links, and links already stored with `kind: "jira"` render with the generic
  link icon.

### Upgrade notes
- Migration 24 drops `jira_accounts`, `board_jira` and `jira_sync` irreversibly; whatever sealed tokens
  and sync state they hold is gone with them. Take the pre-release database dump seriously: the deploy
  cannot be rolled back onto the dropped schema, and `KANBAN_ENCRYPTION_KEYS` /
  `KANBAN_JIRA_CLIENT_ID` / `KANBAN_JIRA_CLIENT_SECRET` can be retired after the upgrade.

## [0.6.0] - 2026-12-15

### Fixed
- **The remote client retries a 502 on reads and op-id writes, and says why a write may have landed.**
  GETs, read-only RPC calls and calls carrying an `op_id` are retried twice with a short backoff; a failed
  write names its `op_id` ("safe to re-run with the same op_id"), and one without warns that it may have
  landed. (#8043)
- **The done-block now says why a pipeline failed.** `update --status done` refused by a red MR names the
  failing job and its `failure_reason` (e.g. `be-app!1 (mr-check: job_execution_timeout)`) instead of just
  the ref, so an infrastructure timeout can be classified without leaving the CLI. (#8042)

### Changed
- **`list --full` / `kanban_list full=true` return an envelope, not a bare list.** They now page
  (`{tasks,total,limit,offset}`) and ship `description_preview` instead of `description`; use
  `--with-description` / `with_description=true` for full text in bulk, or `show`/`kanban_get` per card. (#8050)
- **Stealing an expired lease needs a note.** `claim --force` (CLI) / `force=true` (MCP) now requires a reason, recorded on the `stolen` event — mirroring `update --force`. The refusal names the holder, how long ago the lease expired and when the task was last touched; the compact shapes carry `lease_expires_at` for leased tasks so a live holder is visible in `list`. (#8039)

### Added
- **Paged, projected list output.** `list` / `kanban_list` accept `--limit`/`--offset` (capped at 1000) and
  `--fields` / `fields` to project each item to the requested keys. Compact lists are unchanged. (#8050)
- **File links as evidence.** A card can link a repository path (`knowledge/50-Reports/brief.md`, `./x.md`,
  or an explicit `file:` prefix) as a `file` link next to its MR links — visible in `show` and the task
  panel (file icon), never counted as an MR. Plain URLs were already `link` kind. (#8044)
- **A structured blocker kind.** Blocked tasks can say why: `decision`, `credential`, `external`,
  `upstream` or `infra` (`block --blocker-kind`, `update --blocker-kind`, MCP `blocker_kind`). It shows on
  the card and in list rows, filters with `list --blocker-kind credential`, and clears when the task
  leaves `blocked`. (#8041)
- **`list --query` / `kanban_list query`.** Text search over title and description (case-insensitive,
  wildcards literal), combining with the lane/status/assignee filters, so "does a card like this
  already exist?" no longer means dumping the board. (#8040)
- **A claim can bind its worktree.** The `claim --worktree DIR` flag (and `update --worktree DIR`) records
  the directory on the task, so the card shows it, `worktree_bindings` lists it and a cleanup cannot sweep
  a live agent's directory: `agent-kanban worktree show` lists every binding, and `worktree gc` removes only done tasks whose worktree is clean and merged. (#8038)
- **`board set-description`.** Set or clear a board's description from the terminal (`agent-kanban board set-description NAME TEXT|--clear`); it was already readable in `board show`/the UI but had no CLI setter (and no RPC path). (#8037)
- **A Markdown editor in the board.** The description and note fields share one editor: a formatting toolbar,
  Write / Preview tabs, ⌘B / ⌘I / ⌘K / ⌘E shortcuts, and image paste, drop or pick. In the New task dialog images
  are attached while you write and uploaded when the task is created, and a Template picker fills in a bug,
  story or investigation skeleton.
- **Tables, task lists and nested lists render.** Task text written by agents often contains pipe tables,
  `- [ ]` checkboxes and indented sub-lists; they used to collapse into flat paragraphs.
- **`kanban_attach` and `kanban_render` MCP tools.** `kanban_attach {id, path | data_base64}` uploads an image
  to a task's screenshot folder and answers with the markdown to embed in its description or a note (an agent
  could not attach a screenshot before). `kanban_render {text}` answers with the block tree the board will
  build plus lint warnings (unclosed fence, table without a delimiter row, image or link that will not render).
  `/guide` now documents the Markdown subset the board renders. `tools/list` grows by about 800 bytes.

### Upgrade notes
- Migrations 21-23 add `tasks.worktree`, `tasks.blocker_kind` and `mr_state.pipeline_detail` (all
  `TEXT NOT NULL DEFAULT ''`). A production release with these migrations is not rolled back
  automatically if its deploy fails.

## [0.5.0] - 2026-12-14

### Added
- **Server logs in Sentry.** When `SENTRY_DSN` is set, the server now mirrors its own log lines into Sentry Logs
  (`enable_logs`), not just unhandled exceptions. `SENTRY_LOGS_LEVEL` (default `info`) sets the minimum forwarded
  level; the per-request access lines forward at `debug`, so they only ship with `SENTRY_LOGS_LEVEL=debug`.
  Credential-named attributes (`token`, `secret`, `password`, `authorization`, `cookie`, api keys) are redacted
  before a line leaves the process.

## [0.4.1] - 2026-12-14

### Fixed
- **Board: a long epic title no longer widens its column.** The epic chip on a card (and a long repo name) kept
  the column from shrinking, so one card could stretch a column across the screen. Chips now end with "…", and
  the Epic and Repo filters cap their width the same way.
- **PyPI publish.** The release job's own `permissions:` block replaced the workflow's `contents: read`, so it could
  not check out the repository and no version since 0.3.0 reached PyPI. The job now keeps `contents: read`.

## [0.4.0] - 2026-12-10

### Added
- **Issue types and a three-level hierarchy, Jira style.** A task is an `epic`, `story`, `task`, `bug` or
  `subtask`: epic > story/task/bug > subtask. `kanban_add` / `kanban_update` take an optional `type`, the CLI
  `add` / `update` take `--type`, and the web API takes `type` on `/api/add` and `/api/update`. A type that does
  not fit its parent or children is refused with the reason. Left out, the type follows the parent (none or an
  epic: `task`; a story, task or bug: `subtask`), so callers that predate types keep working. Changing a type
  records a `type` event.
- **Board UI for issue types.** Cards show a type icon, the epic they belong to, the parent of a subtask, and a
  progress bar on parents. New filters for type and epic, and **Group by: Epic** shows one swimlane per epic with
  its progress. The new-task dialog picks a type and parent; the drawer changes the type, links to the parents and
  lists the children with an "Add issue" / "Add subtask" button.
- Task rows (`kanban_get`, the board API) carry `type` and `ancestors` (parent and grandparent, root first).
  Compact list items stay as they were (token budget).

### Changed
- A child can now have children of its own (subtasks), up to three levels. Before, any parent was an "epic" and
  children could not nest.

### Fixed
- **Dialogs fit the screen.** A tall dialog (API tokens right after creating a token, a long new task) ran off the
  bottom of a desktop screen: its Close button was out of view and the whole dialog scrolled instead of its body.
  Dialogs now stop above the bottom edge and scroll inside. In API tokens, the connected-apps table keeps readable
  columns and scrolls sideways on a phone, and a long token no longer widens the dialog.

### Upgrade notes
- Migration 20 adds `tasks.type` (default `task`) and marks every existing parent as an `epic`. A production
  release with this migration is not rolled back automatically if its deploy fails.

## [0.3.5] - 2026-12-10

### Fixed
- **Production release verify step.** The check that production serves the new version piped `curl` into
  `grep -q` under `pipefail`, so a successful match could fail the step (curl error 23) and roll back a healthy
  deploy. The page is now fetched first and then checked.

## [0.3.4] - 2026-12-10

### Fixed
- **Board members panel.** Opening Members (modal or board details) failed with "BOARD_ROLES is not defined" and
  the list never loaded: a merge had brought back the removed per-member role picker. Membership has a single role,
  so the panel lists members with invite and remove only.

## [0.3.2] - 2026-11-23

### Added
- **Link back to your own site.** `KANBAN_HOME_URL` (and optional `KANBAN_HOME_LABEL`) adds a link to the
  operator's site in the sidebar and a "Back to ..." link on the sign-in screen; `GET /auth/site` serves it without
  sign-in. Only absolute http(s) URLs are accepted.

## [0.3.1] - 2026-11-23

### Changed
- **Release flow.** A merge into `develop` deploys the hosted dev board on its own; a merge into `main` deploys
  nothing; production is deployed only by publishing a GitHub Release `vX.Y.Z` on `main`. The release pipeline
  checks the tag, the versions and the changelog, refuses a version that was already published, pins the image by
  digest, verifies that production serves exactly that version, and rolls back automatically only when the
  database schema did not change. Running it on an older release tag redeploys that version.

## [0.3.0] - 2026-11-23

### Added
- **Board management.** Create, rename, describe, archive and delete boards, edit lanes and WIP limits, and see a
  board's details (counts, members, recent activity) as a full page with a Back to Boards button, from the web board (`GET|POST /api/boards`,
  `GET|PUT|DELETE /api/boards/<name>`, `/rename`, `/archive`). Schema v19 adds `boards.description` and
  `boards.archived_at`. A board is deleted only when nothing references it.
- **A new web shell.** Sidebar navigation that collapses to an icon rail, a slimmer top bar, a bottom tab bar and a
  navigation drawer on phones, a larger and higher-contrast type scale, calmer stale-work styling.
- **Loading feedback.** A thin progress bar and a spinner on the button that triggered a write.
- **Live-update motion.** When an agent changes something while the board is open, new cards drop in, cards fly to
  their new column, the open task's timeline slides in new events, and the Inbox badge bumps. Off for
  `prefers-reduced-motion` and hidden tabs.
- **`/guide`**: a public page on every server that explains how to connect agents (token, Claude Code plugin, MCP
  over HTTPS, CLI and stdio proxy, troubleshooting), with the server's address filled in.
- **One-command plugin install**: the repository is a Claude Code plugin marketplace
  (`claude plugin marketplace add fluxvane/agent-kanban`).
- **Images in task descriptions**: paste, drop or pick an image in the drawer; it is stored in the S3-compatible
  screenshot bucket under `<task-id>/` and inserted as markdown (`POST /api/s3-upload`, `KANBAN_MAX_UPLOAD_BYTES`,
  png/jpeg/gif/webp checked by content). The S3 key needs `s3:PutObject`.
- Open-source project files: Code of Conduct, issue and pull request templates, Dependabot, gitleaks config, a
  rewritten security policy and contributor guide.

### Changed
- **No board or token roles.** Signing in is enough: a user and their API token can do the same things on every
  board. Membership is flat (every member administers the board); a role other than `admin` in the members API is
  refused instead of being silently upgraded.
- CI, image and release run on the organization's self-hosted runners (pull requests from forks are skipped); a secret scan config ships with the repo.
- **launchd label** is now `io.github.fluxvane.agent-kanban`. An existing service installed under the old label
  is not detected any more: unload it by hand, then run `agent-kanban service install --force`.
- **S3 screenshot proxy has no default endpoint.** Set `KANBAN_S3_ENDPOINT` (or `[s3] endpoint`) to enable it; the
  web page reads it from `/api/meta`.
- **OIDC has no default provider.** With several providers configured, `/auth/login` needs `?provider=<name>`.

### Removed
- **The 3D office view (`/vibe`)**, its Office link and the `o` shortcut, and the vendored three.js (681 KB).
- **The SQLite importer (`agent-kanban db import-sqlite`)** and the migration notes for the pre-release prototype.
- Internal operations material that does not belong to a public project: deployment manifests, planning documents
  and scripts tied to one organization's infrastructure.

### Fixed
- A client could forge the owner of a task through `add_task(user_id=...)`; the owner is now the server's stamp.
- With `KANBAN_AUTH=required` every claim stored a `NULL` lease, so nothing went stale or could be reaped. The lease
  now follows the agent name's role, as it does with the auth off.
- A task belongs to the user that holds it, not to whoever uses its agent name (schema v16, `assignee_user_id`).
- A stolen refresh token is caught whatever its age: spent hashes are kept (schema v17, `oauth_refresh_used`) and a
  replay of any of them revokes the whole grant.
- The remote client sent a saved token to whatever server `KANBAN_URL` pointed at; a saved credential is now used
  only for the server it was saved for.
- `secretbox.open_` rejected the seal of an empty string.
- The mutating CLI commands honour `--json`; `login` and `logout` accept the global flags after the subcommand; a
  heartbeat for a task that is gone says so; the Jira board modal opens even when the account request fails.
- History stayed on its loading skeleton after a reload on that tab.

## [0.3.0rc2] - 2026-10-06

### Security
- HTTP/1.1 keep-alive with `Connection: close` on any response sent before the body was read, and a refusal of a
  request with several `Content-Length` headers.
- Login flooding limit per client IP, bad-credential damper, per-user stream cap, a connection cap, an absolute
  session lifetime (`KANBAN_SESSION_MAX_AGE_SECS`), owner-only process details in `/api/health`, and
  `base-uri 'none'; form-action 'self'` in the page CSP.

### Added
- `scripts/smoke.py`: an end-to-end check of a deployed server.
- Optional Sentry for the hosted server when `SENTRY_DSN` is set.

## Earlier pre-releases

`0.3.0rc1` moved the server to PostgreSQL only (the SQLite runtime was removed) and added remote mode for the CLI,
MCP proxy and hooks, OAuth login with per-board access control, API tokens, GitHub and GitLab webhooks, server-sent
events over Postgres LISTEN/NOTIFY, and the container image. The `0.2.0` series packaged the original local board as
an installable CLI, MCP server and web board with atomic claims, leases, heartbeats, pause on 429 and the Claude Code
plugin.
