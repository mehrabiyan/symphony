"""Strict prompt rendering (SPEC sections 5.4 and 12).

Templates use Jinja2 with StrictUndefined: unknown variables and unknown filters fail.
The common Liquid subset ({{ var }}, {{ a.b }}, {% if %}/{% else %}/{% endif %},
{% for x in list %}/{% endfor %}) has identical syntax in both engines.
"""

from __future__ import annotations

from functools import lru_cache
from typing import Any

import jinja2

from .issue import Issue

DEFAULT_PROMPT = "You are working on an issue from the configured tracker."


class PromptError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


_ENV = jinja2.Environment(
    undefined=jinja2.StrictUndefined,
    autoescape=False,
    keep_trailing_newline=False,
)


@lru_cache(maxsize=32)
def _compile(source: str) -> jinja2.Template:
    try:
        return _ENV.from_string(source)
    except jinja2.TemplateSyntaxError as exc:  # includes unknown filters (TemplateAssertionError)
        raise PromptError("template_parse_error", f"line {exc.lineno}: {exc.message}") from exc


def render_prompt(template: str, issue: Issue, attempt: int | None) -> str:
    source = template.strip() or DEFAULT_PROMPT
    compiled = _compile(source)
    context: dict[str, Any] = {"issue": issue.to_dict(), "attempt": attempt}
    try:
        return compiled.render(**context).strip()
    except jinja2.UndefinedError as exc:
        raise PromptError("template_render_error", str(exc)) from exc
    except jinja2.TemplateError as exc:
        raise PromptError("template_render_error", str(exc)) from exc
    except Exception as exc:  # invalid interpolation (e.g. arithmetic on None)
        raise PromptError("template_render_error", f"{type(exc).__name__}: {exc}") from exc


def continuation_prompt(issue: Issue, turn_number: int, max_turns: int) -> str:
    """Guidance for in-worker continuation turns; never resends the original task prompt."""
    return (
        f"Continuation turn {turn_number} of {max_turns} for {issue.identifier}.\n\n"
        f"The issue is still in the active state `{issue.state}` in the tracker. Continue working on it "
        "in this same workspace from where you left off. Do not restart from scratch or repeat "
        "completed investigation. When the work is complete, move the issue to the workflow's "
        "handoff state using the available tracker tools; if you are blocked by missing access, "
        "record the blocker on the issue and move it according to the workflow."
    )
