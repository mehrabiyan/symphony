"""WORKFLOW.md loader (SPEC section 5)."""

from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass, field
from typing import Any

import yaml


class WorkflowError(Exception):
    """Typed workflow error. `code` is one of the SPEC 5.5 error classes."""

    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


@dataclass(frozen=True)
class WorkflowDefinition:
    config: dict[str, Any]
    prompt_template: str
    path: str
    digest: str = field(default="", compare=False)

    @property
    def directory(self) -> str:
        return os.path.dirname(os.path.abspath(self.path))


def resolve_workflow_path(explicit: str | None) -> str:
    """Explicit runtime path wins, otherwise ./WORKFLOW.md (SPEC 5.1)."""
    if explicit:
        return os.path.abspath(os.path.expanduser(explicit))
    return os.path.abspath(os.path.join(os.getcwd(), "WORKFLOW.md"))


def parse_workflow_text(text: str, path: str = "WORKFLOW.md") -> WorkflowDefinition:
    if text.startswith("﻿"):
        text = text[1:]
    lines = text.splitlines()
    config: Any = {}
    body_lines = lines
    if lines and lines[0].strip() == "---":
        end = None
        for index in range(1, len(lines)):
            if lines[index].strip() == "---":
                end = index
                break
        if end is None:
            raise WorkflowError("workflow_parse_error", "front matter is not terminated by '---'")
        front_matter = "\n".join(lines[1:end])
        body_lines = lines[end + 1 :]
        try:
            config = yaml.safe_load(front_matter) if front_matter.strip() else {}
        except yaml.YAMLError as exc:
            raise WorkflowError("workflow_parse_error", f"invalid YAML front matter: {exc}") from exc
        if config is None:
            config = {}
        if not isinstance(config, dict):
            raise WorkflowError(
                "workflow_front_matter_not_a_map",
                f"front matter must decode to a map, got {type(config).__name__}",
            )
    prompt = "\n".join(body_lines).strip()
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    return WorkflowDefinition(config=config, prompt_template=prompt, path=os.path.abspath(path), digest=digest)


def load_workflow(path: str) -> WorkflowDefinition:
    try:
        with open(path, "r", encoding="utf-8") as handle:
            text = handle.read()
    except (OSError, UnicodeDecodeError) as exc:
        raise WorkflowError("missing_workflow_file", f"cannot read workflow file {path}: {exc}") from exc
    return parse_workflow_text(text, path)
