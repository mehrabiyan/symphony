import os
import tempfile
import unittest
from unittest import mock

from symphony.config import ConfigError, build_config, validate_dispatch_config
from symphony.prompt import PromptError, render_prompt
from symphony.workflow import WorkflowError, load_workflow, parse_workflow_text, resolve_workflow_path

from .helpers import config_from, make_issue, register_fake_adapter

register_fake_adapter()


class WorkflowParsingTests(unittest.TestCase):
    def test_front_matter_and_trimmed_body(self):
        wf = parse_workflow_text("---\ntracker:\n  kind: linear\n---\n\n  Hello {{ issue.title }}  \n\n")
        self.assertEqual(wf.config, {"tracker": {"kind": "linear"}})
        self.assertEqual(wf.prompt_template, "Hello {{ issue.title }}")

    def test_no_front_matter_means_whole_body_and_empty_config(self):
        wf = parse_workflow_text("Just a prompt\n")
        self.assertEqual(wf.config, {})
        self.assertEqual(wf.prompt_template, "Just a prompt")

    def test_missing_file_is_typed_error(self):
        with self.assertRaises(WorkflowError) as ctx:
            load_workflow("/nonexistent/WORKFLOW.md")
        self.assertEqual(ctx.exception.code, "missing_workflow_file")

    def test_invalid_yaml_is_typed_error(self):
        with self.assertRaises(WorkflowError) as ctx:
            parse_workflow_text("---\ntracker: [unclosed\n---\nbody")
        self.assertEqual(ctx.exception.code, "workflow_parse_error")

    def test_unterminated_front_matter(self):
        with self.assertRaises(WorkflowError) as ctx:
            parse_workflow_text("---\ntracker: {}\nbody")
        self.assertEqual(ctx.exception.code, "workflow_parse_error")

    def test_non_map_front_matter(self):
        with self.assertRaises(WorkflowError) as ctx:
            parse_workflow_text("---\n- a\n- b\n---\nbody")
        self.assertEqual(ctx.exception.code, "workflow_front_matter_not_a_map")

    def test_path_precedence(self):
        self.assertEqual(resolve_workflow_path("/x/y/W.md"), "/x/y/W.md")
        with tempfile.TemporaryDirectory() as tmp:
            cwd = os.getcwd()
            try:
                os.chdir(tmp)
                self.assertEqual(resolve_workflow_path(None), os.path.join(os.path.realpath(tmp), "WORKFLOW.md"))
            finally:
                os.chdir(cwd)


class ConfigTests(unittest.TestCase):
    def test_defaults(self):
        cfg = config_from({"tracker": {"kind": "linear", "provider": {"project_slug": "p"}}})
        self.assertEqual(cfg.poll_interval_ms, 30_000)
        self.assertEqual(cfg.workspace_root, os.path.join(tempfile.gettempdir(), "symphony_workspaces"))
        self.assertEqual(cfg.hooks.timeout_ms, 60_000)
        self.assertEqual(cfg.agent.max_concurrent_agents, 10)
        self.assertEqual(cfg.agent.max_turns, 20)
        self.assertEqual(cfg.agent.max_retry_backoff_ms, 300_000)
        self.assertEqual(cfg.agent.max_concurrent_agents_by_state, {})
        self.assertEqual(cfg.codex.command, "codex app-server")
        self.assertEqual(cfg.codex.turn_timeout_ms, 3_600_000)
        self.assertEqual(cfg.codex.read_timeout_ms, 5_000)
        self.assertEqual(cfg.codex.stall_timeout_ms, 300_000)
        self.assertEqual(cfg.tracker.required_labels, ())
        self.assertEqual(cfg.tracker.active_states, ("Todo", "In Progress"))  # Linear adapter defaults
        self.assertIn("Done", cfg.tracker.terminal_states)
        self.assertIsNone(cfg.server.port)

    def test_unknown_keys_ignored_and_provider_preserved(self):
        cfg = config_from({"tracker": {"kind": "linear", "provider": {"project_slug": "p", "custom": {"x": 1}}},
                           "something_else": {"a": 1}})
        self.assertEqual(cfg.tracker.provider["custom"], {"x": 1})

    def test_workspace_root_tilde_var_and_relative(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = config_from({"workspace": {"root": "ws"}}, directory=tmp)
            self.assertEqual(cfg.workspace_root, os.path.join(tmp, "ws"))
            cfg = config_from({"workspace": {"root": "~/symphony-ws"}}, directory=tmp)
            self.assertEqual(cfg.workspace_root, os.path.join(os.path.expanduser("~"), "symphony-ws"))
            with mock.patch.dict(os.environ, {"SYM_ROOT": "/srv/ws"}):
                cfg = config_from({"workspace": {"root": "$SYM_ROOT"}}, directory=tmp)
            self.assertEqual(cfg.workspace_root, "/srv/ws")

    def test_codex_command_preserved_verbatim(self):
        command = "codex --config 'model=\"x\"' app-server ~/not-expanded $HOME"
        cfg = config_from({"codex": {"command": command}})
        self.assertEqual(cfg.codex.command, command)

    def test_per_state_limits_normalized_invalid_ignored(self):
        cfg = config_from({"agent": {"max_concurrent_agents_by_state": {" In Progress ": 2, "Todo": 0, "Rework": "x", "Merging": "3"}}})
        self.assertEqual(cfg.agent.max_concurrent_agents_by_state, {"in progress": 2, "merging": 3})
        self.assertEqual(cfg.max_for_state("IN PROGRESS"), 2)
        self.assertEqual(cfg.max_for_state("todo"), 10)

    def test_invalid_values_fail(self):
        for front in ({"hooks": {"timeout_ms": 0}}, {"hooks": {"timeout_ms": "abc"}},
                      {"agent": {"max_turns": 0}}, {"polling": {"interval_ms": "soon"}}, {"tracker": "linear"}):
            with self.subTest(front=front), self.assertRaises(ConfigError):
                config_from(front)

    def test_dispatch_validation(self):
        with self.assertRaises(ConfigError) as ctx:
            validate_dispatch_config(config_from({}))
        self.assertEqual(ctx.exception.code, "missing_tracker_kind")
        with self.assertRaises(ConfigError) as ctx:
            validate_dispatch_config(config_from({"tracker": {"kind": "jira"}}))
        self.assertEqual(ctx.exception.code, "unsupported_tracker_kind")
        with self.assertRaises(ConfigError):
            validate_dispatch_config(config_from({"tracker": {"kind": "fake"}, "codex": {"command": "  "}}))
        validate_dispatch_config(config_from({"tracker": {"kind": "fake"}}))

    def test_linear_provider_validation_and_secret_resolution(self):
        with mock.patch.dict(os.environ, {"LINEAR_API_KEY": "", "MY_LINEAR": ""}, clear=False):
            cfg = config_from({"tracker": {"kind": "linear", "provider": {"project_slug": "p", "api_key": "$MY_LINEAR"}}})
            with self.assertRaises(ConfigError) as ctx:
                validate_dispatch_config(cfg)
            self.assertEqual(ctx.exception.code, "missing_tracker_secret")  # empty $VAR == missing
        with mock.patch.dict(os.environ, {"MY_LINEAR": "lin_123"}):
            validate_dispatch_config(cfg)
        with mock.patch.dict(os.environ, {"LINEAR_API_KEY": "lin_456"}):
            cfg = config_from({"tracker": {"kind": "linear", "provider": {}}})
            with self.assertRaises(ConfigError) as ctx:
                validate_dispatch_config(cfg)
            self.assertEqual(ctx.exception.code, "invalid_tracker_config")


class PromptTests(unittest.TestCase):
    def test_renders_issue_and_attempt(self):
        issue = make_issue("MT-1", labels=["bug", "ui"])
        text = render_prompt("{{ issue.identifier }} {% for l in issue.labels %}[{{ l }}]{% endfor %}"
                             "{% if attempt %} retry {{ attempt }}{% endif %}", issue, None)
        self.assertEqual(text, "MT-1 [bug][ui]")
        text = render_prompt("{% if attempt %}retry {{ attempt }}{% endif %}", issue, 3)
        self.assertEqual(text, "retry 3")

    def test_unknown_variable_fails(self):
        with self.assertRaises(PromptError) as ctx:
            render_prompt("{{ issue.nope }}", make_issue(), None)
        self.assertEqual(ctx.exception.code, "template_render_error")
        with self.assertRaises(PromptError):
            render_prompt("{{ whatever }}", make_issue(), None)

    def test_unknown_filter_fails(self):
        with self.assertRaises(PromptError) as ctx:
            render_prompt("{{ issue.title | shout }}", make_issue(), None)
        self.assertEqual(ctx.exception.code, "template_parse_error")

    def test_empty_body_uses_default_prompt(self):
        self.assertIn("configured tracker", render_prompt("   ", make_issue(), None))


if __name__ == "__main__":
    unittest.main()
