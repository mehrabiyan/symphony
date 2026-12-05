# Symphony (Python implementation)

Symphony is a long-running service that polls an issue tracker, creates an isolated workspace for
each eligible issue, and runs a coding-agent session for that issue inside the workspace: either a
[Codex app-server](https://developers.openai.com/codex/app-server/) or any
[Agent Client Protocol](https://agentclientprotocol.com/) (ACP) agent such as `opencode acp`, which
can use many model providers and pick the model per issue. This repository implements
[Symphony Service Specification Draft v1](https://github.com/mehrabiyan/symphony/blob/main/SPEC.md).

- Language: Python ≥ 3.11, asyncio. Runtime dependencies: `PyYAML`, `Jinja2`.
- Trackers: `github` (GitHub Issues on a GitHub Projects board), `linear` (Linear GraphQL) and `file`
  (local YAML/JSON file, for local use and tests).
- Agent runtimes: `codex` (Codex app-server, default) and `acp` (Agent Client Protocol, e.g. OpenCode).
- Extensions shipped: HTTP dashboard + JSON API (SPEC 13.7), provider-native agent tools (SPEC 10.5).
- Not shipped: SSH worker extension (Appendix A), persistent retry queue (TODO in SPEC 18.2).

## Quick start

```bash
pip install -e .                      # or: PYTHONPATH=. python3 -m symphony ...
export LINEAR_API_KEY=lin_api_...     # host-side secret; never passed to the agent
symphony path/to/WORKFLOW.md --port 4000 --logs-root ./logs
open http://127.0.0.1:4000/
```

```
symphony [WORKFLOW.md] [--port N] [--host HOST] [--logs-root DIR] [--log-level debug|info|warning|error]
```

- The positional path is optional; the default is `./WORKFLOW.md`. A missing explicit or default
  file exits with status `1`.
- Startup validation failure (bad YAML, unknown tracker kind, missing secret, empty
  `codex.command`, ...) exits with status `1` and prints the reason.
- `SIGINT`/`SIGTERM` stop the service: workers are cancelled, app-server processes are killed,
  `after_run` hooks run, and the process exits `0`.
- `--port` overrides `server.port`; `0` picks an ephemeral port. The HTTP server binds `127.0.0.1`
  unless `--host`/`server.host` says otherwise.

To try it without Linear, see [`examples/local/`](examples/local/), which uses the `file` tracker. To run
it from GitHub Issues, see [`examples/github/`](examples/github/).

## WORKFLOW.md

A Markdown file with optional YAML front matter. The front matter is the configuration; the body
is the per-issue prompt template.

```markdown
---
tracker:
  kind: linear
  provider:
    project_slug: my-project-0c79b11b75ea
    api_key: $LINEAR_API_KEY
  active_states: [Todo, In Progress, Rework]
  terminal_states: [Done, Closed, Cancelled, Canceled, Duplicate]
workspace:
  root: ~/symphony-workspaces
hooks:
  after_create: git clone --depth 1 git@github.com:me/repo.git .
agent:
  max_concurrent_agents: 4
codex:
  command: codex app-server
---
You are working on {{ issue.identifier }}: {{ issue.title }}.
{% if attempt %}This is follow-up attempt #{{ attempt }}; resume from the workspace state.{% endif %}

{{ issue.description }}
```

### Configuration reference

| Key | Type | Default | Notes |
|---|---|---|---|
| `tracker.kind` | string | — (required) | `linear` or `file` |
| `tracker.provider` | map | `{}` | adapter-owned, see adapter profiles below; unknown keys preserved |
| `tracker.required_labels` | list | `[]` | issue must carry every label (case/whitespace-insensitive); a blank label matches nothing |
| `tracker.active_states` | list | adapter default | compared trimmed + lowercase |
| `tracker.terminal_states` | list | adapter default | compared trimmed + lowercase |
| `polling.interval_ms` | int ≥ 1 | `30000` | applied live on reload |
| `workspace.root` | path | `<tmp>/symphony_workspaces` | `$VAR`, `~`; relative to the WORKFLOW.md directory; an unset/empty `$VAR` falls back to the default |
| `hooks.after_create` / `before_run` / `after_run` / `before_remove` | shell script | none | run with `bash -lc` in the workspace; the issue is exported as `SYMPHONY_ISSUE_ID`, `_IDENTIFIER`, `_STATE`, `_URL` and one `SYMPHONY_ISSUE_REF_<KEY>` per scalar `native_ref` entry (GitHub: `_REF_REPO`, `_REF_NUMBER`) |
| `hooks.timeout_ms` | int ≥ 1 | `60000` | applies to every hook |
| `agent.runtime` | string | `codex` | `codex` or `acp`; selects which section below launches the agent |
| `agent.max_concurrent_agents` | int ≥ 0 | `10` | global slot limit |
| `agent.max_turns` | int ≥ 1 | `20` | turns per worker session |
| `agent.max_retry_backoff_ms` | int ≥ 1 | `300000` | cap for failure backoff |
| `agent.max_concurrent_agents_by_state` | map | `{}` | keys normalized; non-positive or non-numeric entries ignored |
| `codex.command` | string | `codex app-server` | launched as `bash -lc <command>`; never path-expanded |
| `codex.approval_policy` | Codex `AskForApproval` | `{reject: {sandbox_approval: true, rules: true, mcp_elicitations: true}}` | passed through |
| `codex.thread_sandbox` | Codex `SandboxMode` | `workspace-write` | passed through |
| `codex.turn_sandbox_policy` | Codex `SandboxPolicy` | `workspaceWrite`, `writableRoots: [<issue workspace>]`, `networkAccess: false` | passed through when set |
| `codex.turn_timeout_ms` | int | `3600000` | max *silence* while a turn streams |
| `codex.read_timeout_ms` | int | `5000` | request/response timeout (startup, `turn/start`) |
| `codex.stall_timeout_ms` | int | `300000` | orchestrator inactivity kill; `<= 0` disables |
| `acp.command` | string | `opencode acp` | ACP agent, launched as `bash -lc <command>` in the workspace |
| `acp.model` | string | unset | default model id (e.g. `openai/gpt-5.4`); unset keeps the agent's own default |
| `acp.model_rules` | list | `[]` | `[{labels: [bug, small], model: <id>}]`; the first rule with any matching label wins |
| `acp.model_label_prefix` | string | `model:` | an issue label `model:<id>` overrides the model; empty disables |
| `acp.permission_policy` | `allow`/`reject` | `allow` | answer to the agent's permission requests (nothing ever waits for a human) |
| `acp.sizing` | map | off | AI task sizing; see below. Keys: `endpoint`, `api_key` (`$VAR`), `model`, `models` (`small`/`medium`/`large` -> model id), `comment` (default `true`), `timeout_ms` (default `60000`), `enabled` (default `true` when the map is present) |
| `acp.team` | map | off | multi-agent teamwork; see "Teams" below. Keys: `split_sizes` (default `[large]`), `max_subtasks` (default `8`), `split_label` (default `split`), `no_split_label` (default `no-split`, opts a card out), `branch_prefix` (default `symphony/`), `enabled` (default `true` when the map is present) |
| `acp.turn_timeout_ms` / `read_timeout_ms` / `stall_timeout_ms` | int | `3600000` / `60000` / `300000` | as for `codex.*` |
| `server.port` | int ≥ 0 | unset | enables the HTTP extension; restart required to change |
| `server.host` | string | `127.0.0.1` | restart required to change |

Unknown top-level keys are ignored. Invalid integers (e.g. `hooks.timeout_ms: 0`,
`agent.max_turns: 0`) fail validation.

### Dynamic reload

The workflow file is checked every second (mtime + size, then content hash) and again
defensively before each poll tick. A valid change is re-applied without restart: poll cadence,
concurrency limits, states, labels, tracker adapter, hooks, workspace root, Codex settings and the
prompt all apply to future dispatches, retries, reconciliation and launches. In-flight sessions keep
the configuration (and tracker tool binding) they started with. An invalid change is logged once,
shown on the dashboard, and blocks *new* dispatch while reconciliation keeps running on the last
known good configuration. `server.*` changes require a restart.

### Prompt template

Templates are rendered with Jinja2 in strict mode: unknown variables fail with
`template_render_error`, unknown filters fail with `template_parse_error`, and either error fails
only that run attempt. The common Liquid subset (`{{ x.y }}`, `{% if %}`, `{% for %}`) has the same
syntax in both engines. Liquid filter syntax with arguments (`| join: ", "`) is Jinja's
`| join(", ")`.

Variables: `issue` (all normalized fields: `id`, `native_ref`, `identifier`, `title`,
`description`, `priority`, `state`, `branch_name`, `url`, `assignee_id`, `labels`, `blocked_by`
(list of `{id, identifier, state}`), `dispatchable`, `created_at`, `updated_at` as ISO strings)
and `attempt` (`null` on the first run, otherwise the 1-based retry/continuation count). An empty
body uses `You are working on an issue from the configured tracker.`

The first turn of a worker session gets the rendered prompt. Later turns in the same session
(while the issue stays active, up to `agent.max_turns`) get a short continuation message on the same
Codex thread instead of the full prompt again.

## ACP agents (`agent.runtime: acp`)

Symphony speaks [ACP](https://agentclientprotocol.com/) (JSON-RPC 2.0 over stdio) to any compliant
agent. It was built against OpenCode (`opencode acp`), which reaches 75+ model providers.

- **Session:** `initialize` (no file-system or terminal capabilities advertised) -> `session/new`
  with the workspace as `cwd` -> model selection -> one `session/prompt` per turn on the same
  session, so continuation turns keep context. Stopping sends `session/cancel`, closes stdin, then
  terminates the process group.
- **Model per issue:** a label `model:<id>` wins, then the AI sizing decision (`acp.sizing`), then
  the first matching `acp.model_rules` entry, then `acp.model`, then the agent's default. The model is set through the agent's `model` config
  option (`session/set_config_option`) or `session/set_model`. A model the agent does not offer
  fails the attempt with `model_unavailable`, listing the available ids. The chosen model and why it
  was chosen appear in the dashboard events.
- **AI sizing:** with `acp.sizing`, before the agent starts, Symphony sends the issue (title,
  description, labels and up to 300 repository file paths) to a cheap model on an OpenAI-compatible
  `/chat/completions` endpoint, which answers `small`, `medium` or `large` with a one-line reason.
  `acp.sizing.models` maps the size to the agent model. The decision is posted as an issue comment
  (via `tracker_update_issue`, when the tracker has it) and shown on the dashboard. Decisions are
  cached per issue in `<workspace.root>/.symphony-sizing.json`, keyed by a hash of title and
  description: retries and restarts reuse them, and editing the issue sizes it again. A `model:`
  label skips sizing. Any sizing failure falls back to the model rules and never blocks the run.
- **Tracker tools:** offered to the agent as a stdio MCP server named `symphony`
  (`python -m symphony.mcp_bridge <socket>`), a relay to a private Unix socket in a `0700` temp
  directory outside the workspace. The tools run inside Symphony, so tracker credentials never
  reach the agent. Tracker secret env vars are also removed from the agent's environment.
- **Permissions:** `session/request_permission` is answered by `acp.permission_policy`
  (`allow` picks allow-always/allow-once; `reject` picks reject). Agent requests for `fs/*`,
  `terminal/*` or anything unknown get a JSON-RPC `-32601` error. Nothing waits for a human.
- **Events and tokens:** tool calls, plans and the final reply are summarized on the dashboard. ACP
  reports usage per turn; Symphony accumulates it per session for the token totals.
- **Errors:** `agent_not_found` (exit 127), `response_timeout`, `auth_required` (the agent has no
  working provider login), `model_unavailable`, `turn_failed` (including refusals and JSON-RPC
  errors), `turn_cancelled`, `turn_timeout`, `port_exit`. All of them retry with backoff.
- **Teams (`acp.team`):** big cards are worked on by several agents in parallel instead of one long
  run. See the next section.
- **Speed:** most of an agent run is model time, and hidden reasoning before each step dominates it.
  If steps stay silent for a minute or more, lower the model's reasoning effort in the agent's own
  configuration (for OpenCode, a `body: {reasoning_effort: medium}` entry on the model) before
  looking at Symphony. A provider that rejects parallel requests also slows teams: failed turns
  retry with backoff.
- **Safety:** ACP agents such as OpenCode have no Codex-style sandbox: with `permission_policy:
  allow` they can run any command as the Symphony user. Run Symphony as a dedicated, unprivileged
  user when using this runtime.

### Teams: splitting big issues across agents

With `acp.team`, an issue that AI sizing rates as one of `split_sizes` (or that carries the
`split_label`) gets a **lead** instead of a single worker. Each run picks a role:

| Role | When | What the agent is told |
| --- | --- | --- |
| plan | no subtasks yet and the issue should be split | study the repo briefly, then call `tracker_create_subtasks` once with 2..`max_subtasks` self-contained subtasks (with `depends_on` for real dependencies), and end the turn without implementing. A task that turns out to be small is implemented normally. |
| subtask | the issue is itself a sub-issue | stay within its scope; siblings run at the same time; never split again |
| integrate | it has subtasks and every one is terminal | merge the subtask branches, run the whole test suite, fix the seams, then finish the issue |
| solo | anything else | the normal single-agent run |

The roles are appended to the workflow prompt, so a workflow needs no changes.
`tracker_create_subtasks` (GitHub and file trackers) creates real sub-issues: on GitHub they
become native sub-issues of the parent with the `required_labels`, go to the first active column
(Todo) on the board, and are linked with GitHub's "blocked by" dependencies. The issue gets a
comment with the plan. The tool refuses to split a subtask or to split an issue twice.

The orchestrator runs subtasks like any other card, up to `agent.max_concurrent_agents` at a time.
Subtasks are assigned to the tracker's `assignee` user. Dependent subtasks wait for their blockers. While any subtask is unfinished the parent is never
dispatched, and its lead stops after the planning turn. When the last subtask reaches a terminal
state (Cancelled counts), the next poll dispatches the parent again as the integrator. Nothing
limits how long a team works; `agent.max_turns` still bounds each run.

Branches follow `<branch_prefix><identifier>`, and the hooks in `examples/github/WORKFLOW.md` do the
git side. A subtask starts from its lead's branch, creating it from the default branch if it is
new. It merges the branches of the subtasks it depends on, and its pull request targets the lead's
branch. The integrator merges everything and opens one pull request to the default branch. Hooks see
`SYMPHONY_ISSUE_REF_PARENT_IDENTIFIER`, `_PARENT_NUMBER`, `_PARENT_TITLE`,
`_BLOCKER_IDENTIFIERS` and `_SUB_ISSUE_IDENTIFIERS` (space-separated) on GitHub.

## Scheduling behaviour

- Each tick: reconcile running issues (stall check, then a tracker refresh), validate the config,
  fetch active candidates, sort by priority (1–4 first, other/null after), then oldest `created_at`,
  then identifier, and dispatch while global and per-state slots remain.
- Eligible issues have every required field, are in an active and non-terminal state, have
  `dispatchable: true`, carry every required label, and are not already running or claimed.
- A clean worker exit schedules a continuation re-check after 1 s (attempt 1). A failed exit
  (workspace, hook, prompt, startup, turn failure/timeout, input required, subprocess exit) retries
  after `min(10000 * 2^(attempt-1), agent.max_retry_backoff_ms)`.
- When a retry fires, the issue is refreshed by ID: if it is missing, the claim is released. If it
  is terminal, the workspace is removed and the claim released. If it is no longer active or
  routable, the claim is released. If no slot is free, it is requeued with
  `no available orchestrator slots`. Otherwise it is dispatched again.
- Reconciliation: a terminal state stops the worker and removes its workspace. A non-active state,
  an issue that is no longer routable, or an issue that is no longer visible stops the worker and
  keeps the workspace. If the refresh fails, workers keep running.
- At startup, workspaces of issues already in terminal states are removed. A failed fetch only
  logs a warning.
- Scheduler state is in memory only. After a restart, recovery comes from the tracker and the
  preserved workspaces.

## Trust and safety posture

This implementation is intended for **trusted environments**: repositories, tracker content and
hook scripts you control, on a host where you accept that a coding agent executes commands.
Workspace isolation and path checks are baseline controls, not a sandbox.

- **Default Codex policy (restrictive):** `approval_policy` rejects sandbox escalations, rule
  prompts and MCP elicitations inside Codex. Turns run with `workspaceWrite`, the only writable
  root is the issue workspace, and network access is off. Loosen these explicitly in `WORKFLOW.md`
  if your workflow needs it, for example `networkAccess: true` to push branches.
- **Approval requests** (`item/commandExecution/requestApproval`,
  `item/fileChange/requestApproval` and the legacy `execCommandApproval`/`applyPatchApproval`):
  when `codex.approval_policy` is `never` (the high-trust mode), they are auto-approved for the
  session (`acceptForSession`). Under any other policy, Symphony answers `decline` and fails the
  attempt with `approval_required`, which then retries with backoff. No operator approval channel
  exists, so nothing waits indefinitely.
- **User input:** `item/tool/requestUserInput` prompts that are MCP tool-approval questions
  (`mcp_tool_call_approval_*`) are auto-answered "Approve this Session" only when
  `approval_policy: never`. Any other user-input request, MCP elicitation or `turn/*`
  input-required signal fails the attempt immediately with `turn_input_required`.
- **Unknown server requests** get a JSON-RPC `-32601` error. Unsupported dynamic tool calls get
  `success: false`. Either way the session continues and never stalls.
- **Secrets:** tracker credentials are read host-side only. The adapter's secret environment names
  (`LINEAR_API_KEY` and any `$VAR` used for `provider.api_key`) are removed from the app-server
  environment and `unset` again inside the login shell before the command runs. Tracker tools run
  in the Symphony process, and the agent receives results only. Do not put literal tokens in a
  repository-owned `WORKFLOW.md`. Secrets are never logged.
- **Hooks** are fully trusted shell scripts. They run with the service's environment (including
  tracker secrets, so a hook can, for example, use a token to clone) and a timeout. Their output is
  truncated in logs.
- **Filesystem invariants:** workspace keys contain only `[A-Za-z0-9._-]`. An identifier that
  needs sanitizing gets a 64-bit SHA-256 suffix, so distinct identifiers never collide, and `.`/`..`
  are never used as-is. The canonical (symlink-resolved) workspace must sit strictly inside the
  canonical root, and the agent is launched with that path as its `cwd`. Otherwise launch is
  refused with `invalid_workspace_cwd`.
- **HTTP:** loopback by default, no authentication. The only mutating endpoint is
  `POST /api/v1/refresh`.

Hardening suggestions: run under a dedicated OS user, put `workspace.root` on its own volume, scope
the Linear key to the project, filter dispatch with `required_labels`, and keep the restrictive
Codex defaults.

### Workspace policies (implementation-defined behaviour)

- A non-directory at the workspace path fails the attempt (`workspace_path_not_directory`) and is
  never deleted.
- A failure or timeout in `after_create` removes the brand-new directory and fails the attempt.
- Reused workspaces are never reset or cleaned on failure. Successful runs keep their workspace.
- `after_run` runs after every attempt once the workspace exists, including when `before_run`
  fails and when the attempt is cancelled by reconciliation. Its failures are ignored.
- `before_remove` runs before any workspace deletion. Its failures are ignored.

## Tracker adapter profiles

### `linear`

| | |
|---|---|
| `tracker.kind` | `linear` |
| `provider.project_slug` | **required**; Linear project `slugId` used to scope every query |
| `provider.api_key` | secret; `$VAR` supported; if omitted, falls back to env `LINEAR_API_KEY`; an empty value counts as missing (`missing_tracker_secret`) |
| `provider.endpoint` | default `https://api.linear.app/graphql` |
| `provider.assignee` | optional; a Linear user ID, or `me` (resolved via `viewer`); only issues assigned to it are dispatchable |
| `provider.request_timeout_ms` | default `30000` |
| Secret env names | `LINEAR_API_KEY` + the `$VAR` named by `provider.api_key` |
| Default states | active `Todo, In Progress`; terminal `Closed, Cancelled, Canceled, Duplicate, Done` |
| Validation errors | `invalid_tracker_config` (missing `project_slug`, blank `endpoint`/`assignee`), `missing_tracker_secret` |

- **Scope and pagination:** `issues(filter: {project: {slugId: {eq}}, state: {name: {in}}})`,
  50 per page, following `pageInfo.endCursor` in order. ID refresh uses `id: {in}` within the same
  project, in batches of 50. IDs outside the scope are omitted.
- **Mapping:** `id` = Linear issue ID, `native_ref` = `null`, `identifier` = Linear key, `state` =
  `state.name` as spelled, `labels` trimmed, lowercased and de-duplicated, `priority` = Linear
  integer (0 = none sorts after 1–4), `blocked_by` = inverse relations of type `blocks`,
  `created_at`/`updated_at` parsed as RFC 3339 (unparseable values become `null`).
- **`dispatchable`:** true when the issue is assigned to `provider.assignee` (if configured), and,
  for issues in `Todo`, no blocker is in a non-terminal or unknown state.
- **Malformed records** (missing `id`, `identifier`, `title` or `state.name`) are dropped with a
  warning from state-list reads, and fail ID-refresh reads with `tracker_response`.
- **Tool `linear_graphql`** `{query: string, variables?: object}` runs any query or **mutation**
  with the configured key. It is the agent's way to comment and move issues. Its scope is whatever
  the API key can reach. The result is the GraphQL body, and `success` is false when `errors` is
  present or on transport failure (`{error: {category, message}}`). It has no idempotency
  guarantees and follows Linear's rate limits.
- **Error categories** (`TrackerError.category`): `tracker_request` (network/timeout),
  `tracker_status` (non-200), `tracker_rate_limited` (HTTP 429 or GraphQL `RATELIMITED`),
  `tracker_response` (non-JSON, GraphQL errors, unexpected shape, malformed requested record),
  `tracker_pagination` (`hasNextPage` without `endCursor`), `missing_tracker_secret`.

### `github`

Issues live in GitHub repositories and are worked from a **GitHub Projects (v2) board**. The board's
single-select status field (its columns) is the workflow state, so the board is the kanban that
people and the agent share.

| | |
|---|---|
| `tracker.kind` | `github` |
| `provider.project_owner` | **required**; user or organization login that owns the board |
| `provider.project_number` | **required**; the board number from its URL (`.../projects/<n>`) |
| `provider.repo` | optional `owner/name`; only issues from this repository are considered |
| `provider.status_field` | default `Status`; must be a single-select field |
| `provider.priority_field` | optional; a single-select field (first option = priority 1) or a number field |
| `provider.assignee` | optional; a GitHub login, or `me` (the token's user); only issues assigned to it are dispatchable |
| `provider.close_on_terminal` | default `true`; moving a card to a terminal state also closes the issue |
| `provider.allowed_owners` | optional list of logins; issues from other owners' repositories are ignored (recommended with `assignee`) |
| `provider.auto_add` | default `true` when `assignee` is set; assigned open issues are put on the board in the first active column |
| `provider.accept_invitations` | default `true` when `allowed_owners` is set; accepts repository invitations from those owners (requires `allowed_owners`) |
| `provider.sync_columns` | default `true`; closed issues are moved out of active columns to Done/Cancelled |
| `provider.token` | secret; `$VAR` supported; if omitted, falls back to env `GITHUB_TOKEN`, then `GH_TOKEN`. Needs scopes `repo` and `project` (`read:project` is enough for reads) |
| `provider.endpoint` | default `https://api.github.com/graphql` |
| `provider.request_timeout_ms` | default `30000` |
| Secret env names | `GITHUB_TOKEN`, `GH_TOKEN` + the `$VAR` named by `provider.token` |
| Default states | active `Todo, In Progress`; terminal `Done, Closed, Cancelled, Canceled, Duplicate` |
| Validation errors | `invalid_tracker_config` (missing owner, non-positive number, malformed `repo`, blank strings, non-boolean `close_on_terminal`), `missing_tracker_secret` |

- **Scope:** every item of the board (50 per page, following `pageInfo.endCursor`). Polls for active
  states ask the server for open issues only (`is:issue is:open`); polls that include a terminal
  state also return closed issues. Draft items, pull requests, archived items and (with `repo`)
  other repositories are ignored. ID refresh uses `nodes(ids:)` in batches of 50; items that no
  longer exist or moved to another board are omitted.
- **Mapping:** `id` = project item ID, `identifier` = `<repo name>-<issue number>` (e.g. `webapp-12`,
  which is also the workspace folder name), `state` = the status option name as spelled (`No Status`
  when unset), `title`/`description`/`url` from the issue, `labels` trimmed, lowercased and
  de-duplicated, `assignee_id` = first assignee login, `branch_name` = `null`, `native_ref` =
  `{repo, number, issue_id, issue_state, project_item_id, project_url}`.
- **Closed issues** keep their status if it is terminal; otherwise they map to the configured
  terminal state `Done`/`Closed` (completed) or `Cancelled`/`Canceled`/`Duplicate` (not planned,
  duplicate). A closed issue is therefore never dispatched.
- **`dispatchable`:** true when the issue is assigned to `provider.assignee` (if configured), and,
  for issues in `Todo`, every GitHub "blocked by" issue is in a terminal state. A blocker's state is
  its status on this board when known, otherwise derived from open/closed (`Open` for open
  blockers that are not on the board).
- **Tools** (same names as the `file` tracker, so prompts are portable): `tracker_get_issue {}`
  returns status, body, labels, assignees, the latest 30 comments and the allowed status names.
  `tracker_update_issue {state?, comment?}` (**mutating**) posts the comment first, then moves the
  card. With `close_on_terminal`, a terminal state also closes the issue (`NOT_PLANNED` for
  cancelled-like names, otherwise `COMPLETED`), and an active state reopens a closed issue. Unknown
  status names fail with the list of allowed names. Both tools only touch the session's own issue.
  `tracker_create_subtasks {subtasks: [{key, title, body, depends_on?, labels?}]}` (**mutating**,
  for teams) creates sub-issues of the session's issue in its repository, adds them to the board in
  the first active column, and links dependencies with "blocked by".
- **Assignment as the trigger (repository-agnostic):** with `assignee: me` and `required_labels: []`,
  assigning an issue to the token's user in any repository starts work; unassigning stops it. Each
  poll runs a housekeeping `sync` before fetching candidates (failures are logged, never block
  dispatch):
  - `auto_add` (default on when `assignee` is set): a GitHub search for open issues assigned to that
    user, limited to `allowed_owners`, puts missing ones on the board in the first active column.
  - `accept_invitations` (default on when `allowed_owners` is set): every 10th poll, pending
    repository invitations from `allowed_owners` are accepted, so inviting the bot is the only setup a
    new repository needs. Invitations from anyone else are ignored.
  - `sync_columns` (default on): a closed issue whose card is outside the terminal columns moves to
    Done (Cancelled when closed as not planned). This undoes board automations such as "Pull request
    linked to issue", which move a finished card back to In Progress when Symphony opens its pull request.
  - `allowed_owners`: repositories of other owners are out of scope everywhere. Without it, anyone
    who can assign issues in a repository the bot can see can make an agent run on your host.
  When an agent starts, its card moves from the first active column to the second (Todo -> In Progress). Each poll
  repeats this for running cards, so a card that something else pushes back to Todo returns to In Progress.
- **Sub-issues:** an issue's sub-issues (up to 50) and parent are read with it. Open sub-issues not
  on the polled page are looked up for their board status, like blockers.
- **Pushing and pull requests:** the default Codex sandbox has no network access, so the agent
  commits and the host-side hooks push. See [`examples/github/WORKFLOW.md`](examples/github/WORKFLOW.md):
  `after_create` clones and creates a `symphony/<identifier>` branch, and `after_run` (repeated as
  `before_remove`) pushes new commits and opens one pull request that closes the issue.
- **Rate limits:** each poll page costs several GraphQL points against GitHub's 5,000 per hour, so
  keep `polling.interval_ms` at 30000 or more for boards with many items.
- **Error categories:** `tracker_request` (network/timeout), `tracker_status` (non-200, or missing
  token scopes), `tracker_rate_limited` (HTTP 429, HTTP 403 rate limit, GraphQL `RATE_LIMITED`),
  `tracker_response` (non-JSON, GraphQL errors, unknown owner/board/field, malformed requested
  record), `tracker_pagination`, `missing_tracker_secret`.

### `file`

| | |
|---|---|
| `tracker.kind` | `file` |
| `provider.path` | **required**; YAML (or `.json`) file, relative to WORKFLOW.md; re-read on every call |
| Secret env names | none |
| Default states | active `Todo, In Progress`; terminal `Done, Closed, Cancelled, Canceled, Duplicate` |
| Validation errors | `invalid_tracker_config` (missing path, file not found) |

- **Format:** `issues:` is a list of records with the normalized field names (`id`, `identifier`,
  `title`, `state` required; `description`, `priority`, `labels`, `blocked_by`, `url`,
  `branch_name`, `assignee_id`, `native_ref`, `created_at`, `updated_at`, `dispatchable` optional).
- **`dispatchable`:** the record's `dispatchable` (default `true`), and, for `Todo` issues, no
  non-terminal blockers. A blocker's state is taken live from the referenced record (matched by
  `id` or `identifier`) when it is in the same file, otherwise from the blocker entry. A
  non-boolean `dispatchable` makes the record malformed.
- **Tools:** `tracker_get_issue {}` (read) and `tracker_update_issue {state?, comment?}`
  (**mutating**). Both are scoped to the issue the session is working on and write atomically.
- **Errors:** `tracker_request` (unreadable file), `tracker_response` (parse failure, bad shape,
  malformed requested record).

## Observability

- **Logs:** stable `key=value` lines on stderr (plus `<logs-root>/symphony.log`, rotated). Issue
  logs carry `issue_id` and `issue_identifier`, and session logs carry `session_id`. If the file
  sink cannot be opened, a warning goes to stderr and the service continues.
- **Codex session logs:** with `--logs-root`, raw protocol traffic per issue goes to
  `<logs-root>/codex/<workspace_key>/latest.log` (`>>` sent, `<<` received, `!!` stderr).
- **Dashboard** (`/`): styled with the Lever design system (tokens from LeverRelayServer
  `apps/dashboard/src/styles/tokens.css`, Geist type, light and dark with a toggle). It refreshes
  every 2 s from the JSON API and shows:
  - **At work:** one card per agent with its team role, AI size, model, live clock, current
    activity (amber when silent for 3 minutes), turn and tokens.
  - **Teams:** each split issue with a progress bar and its subtasks.
  - **Up next:** every other active card and why it waits (queued, blocked by X, waiting for its
    team, retrying, not assigned).
  - **Activity:** key moments by default (dispatch, sizing, role, model, results), or everything,
    with a text filter.
  - Tiles for capacity, waiting cards, tokens, agent time and the next poll; health banners; the
    setup; and a per-issue drawer with a timeline.
  The fonts load from Google Fonts and fall back to system fonts offline.
- **API:** `GET /api/v1/state` (includes `board`: the active issues of the last poll with a
  `status` and `why`, and `key_events`: events without per-tool chatter), `GET /api/v1/<identifier>` (404 `issue_not_found`),
  `POST /api/v1/refresh` (202, coalesced). Wrong methods get 405 with `Allow`. Errors use
  `{"error": {"code", "message"}}`.
- **Token accounting:** only absolute thread totals count (`thread/tokenUsage/updated` →
  `tokenUsage.total`, or `total_token_usage` in wrapper events). Deltas against the last reported
  totals are added to the aggregate, so repeated updates are never double-counted.

## Development

```bash
python3 -m unittest discover -s tests -t .
```

The suite has 143 tests. They cover workflow and config parsing, prompt strictness, workspace
safety and hooks, all three adapters (pagination, normalization, error mapping, tools), the Codex client
against a fake stdio app-server (`tests/fake_codex.py`), the ACP client and MCP tool relay against a fake ACP agent
(`tests/fake_acp.py`), AI sizing, multi-agent teams (split, dependency order, integration), orchestrator dispatch, retry,
reconciliation and stall handling, the HTTP API, CLI exit codes, and end-to-end runs (file tracker
+ fake Codex + real runner). The real-integration profile (live Linear or GitHub plus a real `codex`
binary) is not part of the automated suite.
