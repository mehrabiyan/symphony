"""Typed configuration layer (SPEC section 6).

`build_config` turns a parsed WorkflowDefinition into an immutable ServiceConfig snapshot,
applying defaults, `$VAR` indirection for path values, `~` expansion and coercion.
`validate_dispatch_config` is the scheduler preflight (SPEC 6.3).
"""

from __future__ import annotations

import os
import re
import tempfile
from dataclasses import dataclass, field
from typing import Any

from .issue import normalize_state
from .workflow import WorkflowDefinition

ENV_REF = re.compile(r"^\$([A-Za-z_][A-Za-z0-9_]*)$")

DEFAULT_APPROVAL_POLICY: dict[str, Any] = {
    "reject": {"sandbox_approval": True, "rules": True, "mcp_elicitations": True}
}
DEFAULT_THREAD_SANDBOX = "workspace-write"


class ConfigError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


@dataclass(frozen=True)
class TrackerConfig:
    kind: str | None
    provider: dict[str, Any]
    required_labels: tuple[str, ...]
    active_states: tuple[str, ...]
    terminal_states: tuple[str, ...]
    workflow_dir: str

    def is_active(self, state: str) -> bool:
        return normalize_state(state) in {normalize_state(s) for s in self.active_states}

    def is_terminal(self, state: str) -> bool:
        return normalize_state(state) in {normalize_state(s) for s in self.terminal_states}


@dataclass(frozen=True)
class HooksConfig:
    after_create: str | None = None
    before_run: str | None = None
    after_run: str | None = None
    before_remove: str | None = None
    timeout_ms: int = 60_000


AGENT_RUNTIMES = ("codex", "acp")


@dataclass(frozen=True)
class AgentConfig:
    runtime: str = "codex"  # which agent protocol runs each issue: `codex` app-server or `acp`
    max_concurrent_agents: int = 10
    max_turns: int = 20
    max_retry_backoff_ms: int = 300_000
    max_concurrent_agents_by_state: dict[str, int] = field(default_factory=dict)


@dataclass(frozen=True)
class CodexConfig:
    command: str = "codex app-server"
    approval_policy: Any = field(default_factory=lambda: dict(DEFAULT_APPROVAL_POLICY))
    thread_sandbox: Any = DEFAULT_THREAD_SANDBOX
    turn_sandbox_policy: Any = None  # None => per-workspace default, see turn_sandbox_policy_for
    turn_timeout_ms: int = 3_600_000
    read_timeout_ms: int = 5_000
    stall_timeout_ms: int = 300_000

    def turn_sandbox_policy_for(self, workspace_path: str) -> Any:
        if self.turn_sandbox_policy is not None:
            return self.turn_sandbox_policy
        return {
            "type": "workspaceWrite",
            "writableRoots": [workspace_path],
            "networkAccess": False,
            "excludeTmpdirEnvVar": False,
            "excludeSlashTmp": False,
        }

    @property
    def auto_approve_requests(self) -> bool:
        """Documented posture: approval requests are auto-approved only with approval_policy=never."""
        return self.approval_policy == "never"


@dataclass(frozen=True)
class ModelRule:
    """Use `model` for issues carrying any of `labels` (normalized lowercase)."""

    labels: tuple[str, ...]
    model: str


@dataclass(frozen=True)
class SizingConfig:
    """AI task sizing (`acp.sizing`): a cheap model picks small/medium/large -> agent model."""

    enabled: bool = False
    endpoint: str = ""  # OpenAI-compatible base URL, e.g. https://api.example.com/v1
    api_key: str | None = None  # `$VAR` recommended
    model: str = ""  # classifier model id as the endpoint names it
    models: dict[str, str] = field(default_factory=dict)  # size -> agent model id
    comment: bool = True  # post the decision as an issue comment
    timeout_ms: int = 60_000


@dataclass(frozen=True)
class TeamConfig:
    """Multi-agent teamwork (`acp.team`): a lead agent splits large issues into sub-issues that run
    in parallel, then integrates their branches once all of them are finished."""

    enabled: bool = False
    split_sizes: tuple[str, ...] = ("large",)  # AI sizes that get a planning lead instead of one agent
    max_subtasks: int = 8
    split_label: str | None = "split"  # a card with this label always gets a planning lead
    no_split_label: str | None = "no-split"  # a card with this label is never split
    branch_prefix: str = "symphony/"  # branch of an issue = prefix + identifier (matches the hooks)


@dataclass(frozen=True)
class AcpConfig:
    """Agent Client Protocol runtime (`agent.runtime: acp`), e.g. `opencode acp`."""

    command: str = "opencode acp"
    model: str | None = None  # default model id; None keeps the agent's own default
    model_rules: tuple[ModelRule, ...] = ()
    model_label_prefix: str | None = "model:"  # label `model:<id>` overrides the model per issue
    permission_policy: str = "allow"  # answer to agent permission requests: allow | reject
    turn_timeout_ms: int = 3_600_000
    read_timeout_ms: int = 60_000
    stall_timeout_ms: int = 300_000
    sizing: SizingConfig = field(default_factory=SizingConfig)
    team: TeamConfig = field(default_factory=TeamConfig)


@dataclass(frozen=True)
class ServerConfig:
    port: int | None = None
    host: str = "127.0.0.1"


@dataclass(frozen=True)
class ServiceConfig:
    tracker: TrackerConfig
    poll_interval_ms: int
    workspace_root: str
    hooks: HooksConfig
    agent: AgentConfig
    codex: CodexConfig
    server: ServerConfig
    prompt_template: str
    workflow_path: str
    acp: AcpConfig = field(default_factory=AcpConfig)

    @property
    def agent_command(self) -> str:
        return self.acp.command if self.agent.runtime == "acp" else self.codex.command

    @property
    def stall_timeout_ms(self) -> int:
        return self.acp.stall_timeout_ms if self.agent.runtime == "acp" else self.codex.stall_timeout_ms

    def max_for_state(self, state: str) -> int:
        return self.agent.max_concurrent_agents_by_state.get(
            normalize_state(state), self.agent.max_concurrent_agents
        )


# --------------------------------------------------------------------------- coercion helpers


def _section(config: dict[str, Any], key: str) -> dict[str, Any]:
    value = config.get(key)
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ConfigError("invalid_config", f"`{key}` must be a map")
    return value


def _int(section: dict[str, Any], key: str, default: int, *, name: str, minimum: int | None = None) -> int:
    if key not in section or section[key] is None:
        return default
    raw = section[key]
    value: int | None = None
    if isinstance(raw, bool):
        value = None
    elif isinstance(raw, int):
        value = raw
    elif isinstance(raw, str) and re.fullmatch(r"\s*-?\d+\s*", raw):
        value = int(raw)
    if value is None:
        raise ConfigError("invalid_config", f"`{name}` must be an integer")
    if minimum is not None and value < minimum:
        raise ConfigError("invalid_config", f"`{name}` must be >= {minimum}")
    return value


def _optional_script(section: dict[str, Any], key: str) -> str | None:
    value = section.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise ConfigError("invalid_config", f"`hooks.{key}` must be a shell script string")
    return value if value.strip() else None


def _string_list(value: Any, name: str) -> tuple[str, ...] | None:
    if value is None:
        return None
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise ConfigError("invalid_config", f"`{name}` must be a list of strings")
    return tuple(value)


def resolve_env_ref(value: Any) -> Any:
    """Resolve a value that is exactly `$VAR_NAME`. Missing/empty env resolves to None."""
    if isinstance(value, str):
        match = ENV_REF.match(value.strip())
        if match:
            resolved = os.environ.get(match.group(1), "")
            return resolved if resolved != "" else None
    return value


def env_ref_name(value: Any) -> str | None:
    if isinstance(value, str):
        match = ENV_REF.match(value.strip())
        if match:
            return match.group(1)
    return None


def resolve_path(value: Any, base_dir: str, default: str) -> str:
    """`$VAR` indirection, `~` expansion, relative-to-workflow-dir, absolute normalization."""
    if value is None:
        raw = default
    elif not isinstance(value, str):
        raise ConfigError("invalid_config", "path values must be strings")
    else:
        raw = value
        name = env_ref_name(raw)
        if name is not None:
            raw = os.environ.get(name, "") or default
        elif "$" in raw:
            raw = os.path.expandvars(raw)
        if not raw.strip():
            raw = default
    raw = os.path.expanduser(raw)
    if not os.path.isabs(raw):
        raw = os.path.join(base_dir, raw)
    return os.path.abspath(raw)


# --------------------------------------------------------------------------- build


def build_config(workflow: WorkflowDefinition) -> ServiceConfig:
    from .trackers import adapter_class  # local import: trackers depend on config types

    cfg = workflow.config
    base_dir = workflow.directory

    tracker_raw = _section(cfg, "tracker")
    kind = tracker_raw.get("kind")
    if kind is not None and not isinstance(kind, str):
        raise ConfigError("invalid_config", "`tracker.kind` must be a string")
    kind = kind.strip() if isinstance(kind, str) and kind.strip() else None
    provider = tracker_raw.get("provider") or {}
    if not isinstance(provider, dict):
        raise ConfigError("invalid_config", "`tracker.provider` must be a map")
    required_labels = _string_list(tracker_raw.get("required_labels"), "tracker.required_labels") or ()
    active = _string_list(tracker_raw.get("active_states"), "tracker.active_states")
    terminal = _string_list(tracker_raw.get("terminal_states"), "tracker.terminal_states")
    cls = adapter_class(kind) if kind else None
    if active is None:
        active = tuple(cls.DEFAULT_ACTIVE_STATES) if cls else ()
    if terminal is None:
        terminal = tuple(cls.DEFAULT_TERMINAL_STATES) if cls else ()
    tracker = TrackerConfig(
        kind=kind,
        provider=dict(provider),
        required_labels=tuple(required_labels),
        active_states=tuple(active),
        terminal_states=tuple(terminal),
        workflow_dir=base_dir,
    )

    polling = _section(cfg, "polling")
    poll_interval_ms = _int(polling, "interval_ms", 30_000, name="polling.interval_ms", minimum=1)

    workspace = _section(cfg, "workspace")
    default_root = os.path.join(tempfile.gettempdir(), "symphony_workspaces")
    workspace_root = resolve_path(workspace.get("root"), base_dir, default_root)

    hooks_raw = _section(cfg, "hooks")
    hooks = HooksConfig(
        after_create=_optional_script(hooks_raw, "after_create"),
        before_run=_optional_script(hooks_raw, "before_run"),
        after_run=_optional_script(hooks_raw, "after_run"),
        before_remove=_optional_script(hooks_raw, "before_remove"),
        timeout_ms=_int(hooks_raw, "timeout_ms", 60_000, name="hooks.timeout_ms", minimum=1),
    )

    agent_raw = _section(cfg, "agent")
    by_state: dict[str, int] = {}
    raw_by_state = agent_raw.get("max_concurrent_agents_by_state") or {}
    if isinstance(raw_by_state, dict):
        for state, limit in raw_by_state.items():
            if not isinstance(state, str) or isinstance(limit, bool):
                continue
            if isinstance(limit, str) and limit.strip().isdigit():
                limit = int(limit.strip())
            if isinstance(limit, int) and limit > 0:
                by_state[normalize_state(state)] = limit
    runtime = agent_raw.get("runtime", "codex")
    if not isinstance(runtime, str) or runtime.strip().lower() not in AGENT_RUNTIMES:
        raise ConfigError("invalid_config", f"`agent.runtime` must be one of {', '.join(AGENT_RUNTIMES)}")
    agent = AgentConfig(
        runtime=runtime.strip().lower(),
        max_concurrent_agents=_int(
            agent_raw, "max_concurrent_agents", 10, name="agent.max_concurrent_agents", minimum=0
        ),
        max_turns=_int(agent_raw, "max_turns", 20, name="agent.max_turns", minimum=1),
        max_retry_backoff_ms=_int(
            agent_raw, "max_retry_backoff_ms", 300_000, name="agent.max_retry_backoff_ms", minimum=1
        ),
        max_concurrent_agents_by_state=by_state,
    )

    codex_raw = _section(cfg, "codex")
    command = codex_raw.get("command", "codex app-server")
    if command is None:
        command = ""
    if not isinstance(command, str):
        raise ConfigError("invalid_config", "`codex.command` must be a shell command string")
    codex = CodexConfig(
        command=command,  # preserved verbatim, never path-expanded
        approval_policy=codex_raw.get("approval_policy", dict(DEFAULT_APPROVAL_POLICY)),
        thread_sandbox=codex_raw.get("thread_sandbox", DEFAULT_THREAD_SANDBOX),
        turn_sandbox_policy=codex_raw.get("turn_sandbox_policy"),
        turn_timeout_ms=_int(codex_raw, "turn_timeout_ms", 3_600_000, name="codex.turn_timeout_ms", minimum=1),
        read_timeout_ms=_int(codex_raw, "read_timeout_ms", 5_000, name="codex.read_timeout_ms", minimum=1),
        stall_timeout_ms=_int(codex_raw, "stall_timeout_ms", 300_000, name="codex.stall_timeout_ms"),
    )

    acp = _acp_config(_section(cfg, "acp"))

    server_raw = _section(cfg, "server")
    port = None
    if "port" in server_raw and server_raw["port"] is not None:
        port = _int(server_raw, "port", 0, name="server.port", minimum=0)
    host = server_raw.get("host") or "127.0.0.1"
    if not isinstance(host, str):
        raise ConfigError("invalid_config", "`server.host` must be a string")

    return ServiceConfig(
        tracker=tracker,
        poll_interval_ms=poll_interval_ms,
        workspace_root=workspace_root,
        hooks=hooks,
        agent=agent,
        codex=codex,
        server=ServerConfig(port=port, host=host),
        prompt_template=workflow.prompt_template,
        workflow_path=workflow.path,
        acp=acp,
    )


def _acp_config(raw: dict[str, Any]) -> AcpConfig:
    command = raw.get("command", "opencode acp")
    if not isinstance(command, str):
        raise ConfigError("invalid_config", "`acp.command` must be a shell command string")
    model = raw.get("model")
    if model is not None and not (isinstance(model, str) and model.strip()):
        raise ConfigError("invalid_config", "`acp.model` must be a non-empty model id")
    rules = []
    raw_rules = raw.get("model_rules") or []
    if not isinstance(raw_rules, list):
        raise ConfigError("invalid_config", "`acp.model_rules` must be a list")
    for index, rule in enumerate(raw_rules):
        name = f"acp.model_rules[{index}]"
        if not isinstance(rule, dict):
            raise ConfigError("invalid_config", f"`{name}` must be a map with `labels` and `model`")
        labels = rule.get("labels")
        if isinstance(labels, str):
            labels = [labels]
        if not isinstance(labels, list) or not labels or not all(isinstance(l, str) and l.strip() for l in labels):
            raise ConfigError("invalid_config", f"`{name}.labels` must be a non-empty list of label names")
        rule_model = rule.get("model")
        if not isinstance(rule_model, str) or not rule_model.strip():
            raise ConfigError("invalid_config", f"`{name}.model` must be a non-empty model id")
        rules.append(ModelRule(labels=tuple(l.strip().lower() for l in labels), model=rule_model.strip()))
    prefix = raw.get("model_label_prefix", "model:")
    if prefix is not None and not isinstance(prefix, str):
        raise ConfigError("invalid_config", "`acp.model_label_prefix` must be a string")
    policy = raw.get("permission_policy", "allow")
    if not isinstance(policy, str) or policy.strip().lower() not in ("allow", "reject"):
        raise ConfigError("invalid_config", "`acp.permission_policy` must be `allow` or `reject`")
    return AcpConfig(
        command=command,
        model=model.strip() if isinstance(model, str) else None,
        model_rules=tuple(rules),
        model_label_prefix=prefix.strip().lower() if isinstance(prefix, str) and prefix.strip() else None,
        permission_policy=policy.strip().lower(),
        turn_timeout_ms=_int(raw, "turn_timeout_ms", 3_600_000, name="acp.turn_timeout_ms", minimum=1),
        read_timeout_ms=_int(raw, "read_timeout_ms", 60_000, name="acp.read_timeout_ms", minimum=1),
        stall_timeout_ms=_int(raw, "stall_timeout_ms", 300_000, name="acp.stall_timeout_ms"),
        sizing=_sizing_config(_section(raw, "sizing")),
        team=_team_config(_section(raw, "team")),
    )


def _team_config(raw: dict[str, Any]) -> TeamConfig:
    enabled = raw.get("enabled", bool(raw))
    if not isinstance(enabled, bool):
        raise ConfigError("invalid_config", "`acp.team.enabled` must be true or false")
    if not enabled:
        return TeamConfig()
    sizes = raw.get("split_sizes", ["large"])
    if isinstance(sizes, str):
        sizes = [sizes]
    if not isinstance(sizes, list) or not all(isinstance(x, str) for x in sizes):
        raise ConfigError("invalid_config", "`acp.team.split_sizes` must be a list such as [large]")
    names = tuple(x.strip().lower() for x in sizes if x.strip())
    for name in names:
        if name not in ("small", "medium", "large"):
            raise ConfigError("invalid_config", f"`acp.team.split_sizes` has unknown size {name!r}")
    prefix = raw.get("branch_prefix", "symphony/")
    if not isinstance(prefix, str):
        raise ConfigError("invalid_config", "`acp.team.branch_prefix` must be a string")
    label = raw.get("split_label", "split")
    if label is not None and not isinstance(label, str):
        raise ConfigError("invalid_config", "`acp.team.split_label` must be a label name")
    no_label = raw.get("no_split_label", "no-split")
    if no_label is not None and not isinstance(no_label, str):
        raise ConfigError("invalid_config", "`acp.team.no_split_label` must be a label name")
    return TeamConfig(
        enabled=True,
        split_sizes=names,
        max_subtasks=_int(raw, "max_subtasks", 8, name="acp.team.max_subtasks", minimum=2),
        split_label=label.strip().lower() if isinstance(label, str) and label.strip() else None,
        no_split_label=no_label.strip().lower() if isinstance(no_label, str) and no_label.strip() else None,
        branch_prefix=prefix.strip(),
    )


def _sizing_config(raw: dict[str, Any]) -> SizingConfig:
    enabled = raw.get("enabled", bool(raw))
    if not isinstance(enabled, bool):
        raise ConfigError("invalid_config", "`acp.sizing.enabled` must be true or false")
    if not enabled:
        return SizingConfig()
    def text(key: str) -> str:
        value = raw.get(key)
        if not isinstance(value, str) or not value.strip():
            raise ConfigError("invalid_config", f"`acp.sizing.{key}` must be a non-empty string")
        return value.strip()
    api_key = raw.get("api_key")
    if api_key is not None and not (isinstance(api_key, str) and api_key.strip()):
        raise ConfigError("invalid_config", "`acp.sizing.api_key` must be a string such as `$MY_KEY`")
    models = raw.get("models")
    if not isinstance(models, dict) or not models:
        raise ConfigError("invalid_config", "`acp.sizing.models` must map small/medium/large to model ids")
    mapped: dict[str, str] = {}
    for size, model in models.items():
        size_name = str(size).strip().lower()
        if size_name not in ("small", "medium", "large"):
            raise ConfigError("invalid_config", f"`acp.sizing.models` has unknown size {size!r} (use small/medium/large)")
        if not isinstance(model, str) or not model.strip():
            raise ConfigError("invalid_config", f"`acp.sizing.models.{size_name}` must be a model id")
        mapped[size_name] = model.strip()
    comment = raw.get("comment", True)
    if not isinstance(comment, bool):
        raise ConfigError("invalid_config", "`acp.sizing.comment` must be true or false")
    return SizingConfig(
        enabled=True,
        endpoint=text("endpoint"),
        api_key=api_key.strip() if isinstance(api_key, str) else None,
        model=text("model"),
        models=mapped,
        comment=comment,
        timeout_ms=_int(raw, "timeout_ms", 60_000, name="acp.sizing.timeout_ms", minimum=1),
    )


def validate_dispatch_config(config: ServiceConfig) -> None:
    """Dispatch preflight (SPEC 6.3). Raises ConfigError on failure."""
    from .trackers import adapter_class

    if not config.tracker.kind:
        raise ConfigError("missing_tracker_kind", "`tracker.kind` is required")
    cls = adapter_class(config.tracker.kind)
    if cls is None:
        raise ConfigError("unsupported_tracker_kind", f"unsupported tracker.kind {config.tracker.kind!r}")
    cls.validate_config(config.tracker)
    if not config.tracker.active_states:
        raise ConfigError("invalid_tracker_config", "`tracker.active_states` must not be empty")
    if config.agent.runtime == "acp":
        if not config.acp.command.strip():
            raise ConfigError("invalid_acp_command", "`acp.command` must be a non-empty shell command")
    elif not config.codex.command.strip():
        raise ConfigError("invalid_codex_command", "`codex.command` must be a non-empty shell command")
