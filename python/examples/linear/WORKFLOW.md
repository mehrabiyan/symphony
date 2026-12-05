---
tracker:
  kind: linear
  provider:
    project_slug: your-project-slug-0123456789ab   # Linear project URL slug id
    api_key: $LINEAR_API_KEY                        # host-side secret, never passed to the agent
    # assignee: me                                  # only dispatch issues assigned to the API key's user
  required_labels: []
  active_states: [Todo, In Progress, Rework]
  terminal_states: [Done, Closed, Cancelled, Canceled, Duplicate]
polling:
  interval_ms: 15000
workspace:
  root: ~/symphony-workspaces
hooks:
  after_create: |
    git clone --depth 1 git@github.com:your-org/your-repo.git .
  before_run: |
    git fetch origin --quiet || true
  timeout_ms: 120000
agent:
  max_concurrent_agents: 4
  max_turns: 20
  max_concurrent_agents_by_state:
    rework: 1
codex:
  command: codex app-server
  thread_sandbox: workspace-write
  turn_sandbox_policy:
    type: workspaceWrite
    networkAccess: true          # needed to push branches / open PRs
server:
  port: 4000
---
You are working on Linear ticket `{{ issue.identifier }}`: {{ issue.title }}
URL: {{ issue.url }}
Current status: {{ issue.state }}
Labels: {{ issue.labels | join(", ") }}

{% if attempt %}
Follow-up attempt #{{ attempt }} (continuation or retry). Resume from the current workspace state
instead of restarting; do not repeat completed investigation.
{% endif %}

Description:
{% if issue.description %}{{ issue.description }}{% else %}No description provided.{% endif %}

This is an unattended session: never ask a human for follow-up actions.
1. Use the `linear_graphql` tool to move the issue to `In Progress` when you start.
2. Implement the change in this repository copy only, with tests.
3. Push a branch, open a PR, link it in a Linear comment, and move the issue to `Human Review`.
4. If truly blocked (missing access or secrets), comment with the blocker and stop.
