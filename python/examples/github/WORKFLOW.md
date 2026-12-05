---
# GitHub Issues on a GitHub Projects (v2) board. The board's Status column is the workflow state.
# Token: GITHUB_TOKEN or GH_TOKEN in Symphony's environment (e.g. `export GITHUB_TOKEN=$(gh auth token)`),
# with scopes `repo` and `project`. It stays host-side and is never passed to the agent.
tracker:
  kind: github
  provider:
    project_owner: your-user-or-org     # board: github.com/users/<owner>/projects/<number>
    project_number: 2
    assignee: me                        # work on issues assigned to the token's user (everdesk-ai), in any repo
    allowed_owners: [your-user-or-org]      # only repos of these owners; invitations are accepted only from them
    # auto_add: true                    # put assigned open issues on the board in Todo (default with assignee)
    # accept_invitations: true          # auto-accept repo invites from allowed_owners (default with allowed_owners)
    # sync_columns: true                # closed issues move to Done/Cancelled even if an automation moved them back
    # status_field: Status              # the board's single-select column field
    # close_on_terminal: true           # moving a card to Done/Cancelled also closes the issue
  required_labels: []                   # no labels needed: assignment is the trigger
  active_states: [Todo, In Progress]    # an agent starting moves the card Todo -> In Progress
  terminal_states: [Done, Cancelled]
polling:
  interval_ms: 30000                    # each poll costs GitHub GraphQL rate-limit points; keep >= 30s
workspace:
  root: ~/symphony-workspaces
hooks:
  # Hooks run on the host with Symphony's environment (git + gh are already authenticated there).
  # Hooks also get the issue in env vars: SYMPHONY_ISSUE_IDENTIFIER, SYMPHONY_ISSUE_URL,
  # SYMPHONY_ISSUE_REF_REPO (owner/name) and SYMPHONY_ISSUE_REF_NUMBER, so one board can span many repos.
  # Teamwork adds SYMPHONY_ISSUE_REF_PARENT_IDENTIFIER / _PARENT_NUMBER (for subtasks) and
  # SYMPHONY_ISSUE_REF_BLOCKER_IDENTIFIERS (space-separated). Branch names must match acp.team.branch_prefix.
  after_create: |
    gh repo clone "$SYMPHONY_ISSUE_REF_REPO" . -- --quiet
    branch="symphony/$SYMPHONY_ISSUE_IDENTIFIER"
    if [ -n "$SYMPHONY_ISSUE_REF_PARENT_IDENTIFIER" ]; then
      # Subtask of a team: start from the lead's branch (create it from the default branch if new),
      # then bring in the finished work of the subtasks this one depends on.
      lead="symphony/$SYMPHONY_ISSUE_REF_PARENT_IDENTIFIER"
      if git fetch -q origin "$lead" 2>/dev/null; then
        git checkout -q -b "$branch" FETCH_HEAD
      else
        git push -q origin "HEAD:refs/heads/$lead" || true
        git checkout -q -b "$branch"
      fi
      for dep in $SYMPHONY_ISSUE_REF_BLOCKER_IDENTIFIERS; do
        if git fetch -q origin "symphony/$dep" 2>/dev/null; then
          git merge -q --no-edit FETCH_HEAD || git merge --abort
        fi
      done
    else
      git checkout -q -b "$branch"
    fi
  before_run: |
    git fetch origin --quiet || true
  after_run: &push |
    # Push the agent's commits and open (once) a pull request. A subtask's pull request targets its
    # lead's branch; the lead's own pull request (after integration) targets the default branch.
    base="$(git symbolic-ref --short refs/remotes/origin/HEAD 2>/dev/null | sed 's@^origin/@@')"
    base="${base:-main}"
    body="Closes #${SYMPHONY_ISSUE_REF_NUMBER}. Opened by Symphony."
    if [ -n "$SYMPHONY_ISSUE_REF_PARENT_IDENTIFIER" ] && \
       git fetch -q origin "symphony/$SYMPHONY_ISSUE_REF_PARENT_IDENTIFIER" 2>/dev/null; then
      base="symphony/$SYMPHONY_ISSUE_REF_PARENT_IDENTIFIER"
      body="Subtask #${SYMPHONY_ISSUE_REF_NUMBER} of #${SYMPHONY_ISSUE_REF_PARENT_NUMBER}; the lead agent merges it. Opened by Symphony."
    fi
    if [ "$(git rev-list --count "origin/$base..HEAD" 2>/dev/null || echo 0)" -gt 0 ]; then
      git push --quiet -u origin HEAD || {
        git pull --quiet --no-rebase --no-edit origin "$(git branch --show-current)" && git push --quiet -u origin HEAD
      }
      if ! gh pr view --json url >/dev/null 2>&1; then
        gh pr create --base "$base" --title "$(git log -1 --format=%s)" --body "$body"
      fi
    fi
  # Safety net: the same push runs before a finished issue's workspace is deleted. Pushing twice is harmless.
  before_remove: *push
  timeout_ms: 120000
agent:
  runtime: acp                          # `acp` (OpenCode and other ACP agents) or `codex`
  max_concurrent_agents: 4             # how many agents (team members) work at the same time
  max_turns: 20
acp:
  command: opencode acp                 # any ACP agent works; OpenCode reaches 75+ providers
  model: openai/gpt-5.4                 # default model (`opencode models` lists the ids)
  model_rules:                          # used when AI sizing is off or fails; first match wins
    - labels: [small, docs]
      model: openai/gpt-5.4-mini
  # A card label `model:<id>` (e.g. model:openai/gpt-5.5) overrides the model for that card.
  permission_policy: allow              # unattended: allow the agent's edits and commands
  sizing:                               # AI decides the task size, which picks the model
    endpoint: https://your-provider.example/v1 # OpenAI-compatible endpoint used for the sizing call
    api_key: $SIZING_API_KEY
    model: your-cheap-model             # the cheap model that does the sizing
    models:                             # size -> model the agent works with
      small: openai/gpt-5.4-mini
      medium: openai/gpt-5.4
      large: openai/gpt-5.4
    comment: true                       # post the decision and reason on the issue
  team:                                 # multi-agent: a lead splits big cards into sub-issues
    split_sizes: [large]                # AI sizes that get a lead + team instead of one agent
    max_subtasks: 8
    # Opt-outs, only when wanted (create the label right in the issue): `no-split` = one agent does it all;
    # `model:<id>` = fixed model, no sizing. A `split` label forces a team even for smaller cards.
server:
  port: 4000
---
You are working on GitHub issue #{{ issue.native_ref.number }} in `{{ issue.native_ref.repo }}`: {{ issue.title }}
URL: {{ issue.url }}
Board status: {{ issue.state }}
Labels: {{ issue.labels | join(", ") }}

{% if attempt %}
Follow-up attempt #{{ attempt }}. Resume from the current workspace state instead of restarting;
do not repeat completed investigation.
{% endif %}

Description:
{% if issue.description %}{{ issue.description }}{% else %}No description provided.{% endif %}

This is an unattended session: never ask a human for follow-up actions.
1. Call `tracker_update_issue` with `state: "In Progress"` when you start. Use `tracker_get_issue`
   to read the latest comments (reviewers may have left feedback there).
2. Implement the change in this repository checkout only, with tests, and run them.
3. Commit your work on the current branch with a clear message. Do not push: Symphony pushes the
   branch and opens the pull request for you after this session.
4. When done, call `tracker_update_issue` with a short summary `comment` and `state: "Done"`.
5. If you are truly blocked (missing access, unclear requirements), comment with the blocker and
   move the issue to `Cancelled`.
