---
# Local demo: issues live in issues.yaml next to this file. Edit it while Symphony runs.
tracker:
  kind: file
  provider:
    path: issues.yaml
  required_labels: [agent]
  active_states: [Todo, In Progress]
  terminal_states: [Done, Cancelled]
polling:
  interval_ms: 5000
workspace:
  root: ./workspaces
hooks:
  after_create: |
    git init -q .
agent:
  max_concurrent_agents: 2
  max_turns: 5
codex:
  command: codex app-server
server:
  port: 4000
---
You are an autonomous engineer working on issue `{{ issue.identifier }}`: {{ issue.title }}.

{% if attempt %}This is follow-up attempt #{{ attempt }}. Resume from the current workspace state; do not start over.{% endif %}

Description:
{{ issue.description or "No description provided." }}

Rules:
1. Work only inside the current directory (the issue workspace).
2. When you start, move the issue to `In Progress` with `tracker_update_issue`.
3. When the work is complete and verified, add a short summary comment and move the issue to `Done`
   with `tracker_update_issue`.
4. If you are blocked by missing access, comment with the blocker and move the issue to `Cancelled`.
