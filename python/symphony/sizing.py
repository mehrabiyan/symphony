"""AI task sizing: a cheap model reads the issue and picks small / medium / large, which maps to the
agent model for the run (`acp.sizing`).

The classifier is any OpenAI-compatible `/chat/completions` endpoint, called host-side by Symphony.
Decisions are cached per issue (keyed by a hash of title + description) in a JSON file under the
workspace root, so retries, continuation turns and restarts never re-size or re-comment. Any failure
returns None and the caller falls back to the normal model rules: sizing never blocks work.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import subprocess
import tempfile
import threading
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any, Callable

from .config import SizingConfig, resolve_env_ref
from .issue import Issue
from .logutil import kv

log = logging.getLogger("symphony.sizing")

SIZES = ("small", "medium", "large")
CACHE_FILE = ".symphony-sizing.json"
MAX_FILES_LISTED = 300
MAX_DESCRIPTION_CHARS = 6_000
_cache_lock = threading.Lock()

SYSTEM_PROMPT = """You size software tasks for an autonomous coding agent that works alone in a git checkout.
Pick exactly one size:
- small: a quick, low-risk change (typo, config value, one small function, a doc edit, a no-op or question).
- medium: a normal feature or bug fix touching a few files, with tests.
- large: broad or deep work (many files, new subsystems, migrations, big API surfaces, tricky debugging).
Judge by the work the issue really asks for, not by how it is phrased.
Answer with only a JSON object: {"size": "small|medium|large", "reason": "<one short sentence>"}"""


@dataclass(frozen=True)
class SizingDecision:
    size: str
    reason: str
    model: str | None
    cached: bool = False


Transport = Callable[[str, dict[str, Any], dict[str, str], float], tuple[int, str]]


def _urllib_transport(url: str, payload: dict[str, Any], headers: dict[str, str], timeout_s: float) -> tuple[int, str]:
    request = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"), method="POST", headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=timeout_s) as response:
            return response.status, response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, (exc.read().decode("utf-8", "replace") if exc.fp else "")


class Sizer:
    def __init__(self, config: SizingConfig, workspace_root: str, *, transport: Transport | None = None):
        self.config = config
        self.cache_path = os.path.join(workspace_root, CACHE_FILE)
        self.transport = transport or _urllib_transport

    # ------------------------------------------------------------------ public

    async def decide(self, issue: Issue, workspace_path: str | None = None) -> SizingDecision | None:
        key = _content_key(issue)
        cached = self._cache_get(issue.id, key)
        if cached is not None:
            size, reason = cached
            return SizingDecision(size, reason, self.config.models.get(size), cached=True)
        api_key = resolve_env_ref(self.config.api_key) if self.config.api_key else None
        if not api_key:
            log.warning(kv(action="sizing", outcome="skipped", reason="no api key", issue_identifier=issue.identifier))
            return None
        files = await asyncio.to_thread(_list_files, workspace_path) if workspace_path else []
        try:
            size, reason = await asyncio.to_thread(self._classify, issue, files, api_key)
        except SizingError as exc:
            log.warning(kv(action="sizing", outcome="failed", reason=str(exc), issue_identifier=issue.identifier))
            return None
        self._cache_put(issue.id, key, size, reason)
        log.info(kv(action="sizing", outcome="decided", size=size, issue_identifier=issue.identifier))
        return SizingDecision(size, reason, self.config.models.get(size))

    # ------------------------------------------------------------------ classifier

    def _classify(self, issue: Issue, files: list[str], api_key: str) -> tuple[str, str]:
        description = (issue.description or "(no description)")[:MAX_DESCRIPTION_CHARS]
        user = (
            f"Issue {issue.identifier}: {issue.title}\n"
            f"Labels: {', '.join(issue.labels) or '(none)'}\n\n"
            f"Description:\n{description}\n\n"
            f"Repository files ({len(files)} shown):\n" + ("\n".join(files) if files else "(unknown)")
        )
        payload = {
            "model": self.config.model,
            "stream": False,
            "max_tokens": 200,
            "temperature": 0,
            "messages": [{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": user}],
        }
        url = self.config.endpoint.rstrip("/") + "/chat/completions"
        headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json",
                   "User-Agent": "symphony-sizing"}
        try:
            status, body = self.transport(url, payload, headers, self.config.timeout_ms / 1000.0)
        except Exception as exc:  # network failures, timeouts
            raise SizingError(f"request failed: {exc}") from exc
        if status != 200:
            raise SizingError(f"HTTP {status}: {body[:200]}")
        return parse_decision(_completion_text(body))

    # ------------------------------------------------------------------ cache

    def _cache_read(self) -> dict[str, Any]:
        try:
            with open(self.cache_path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _cache_get(self, issue_id: str, key: str) -> tuple[str, str] | None:
        with _cache_lock:
            entry = self._cache_read().get(issue_id)
        if isinstance(entry, dict) and entry.get("key") == key and entry.get("size") in SIZES:
            return entry["size"], str(entry.get("reason") or "")
        return None

    def _cache_put(self, issue_id: str, key: str, size: str, reason: str) -> None:
        with _cache_lock:
            data = self._cache_read()
            data[issue_id] = {"key": key, "size": size, "reason": reason}
            try:
                os.makedirs(os.path.dirname(self.cache_path), exist_ok=True)
                fd, tmp = tempfile.mkstemp(dir=os.path.dirname(self.cache_path), prefix=".sizing-")
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    json.dump(data, handle, indent=1)
                os.replace(tmp, self.cache_path)
            except OSError as exc:
                log.warning(kv(action="sizing_cache", outcome="write_failed", reason=str(exc)))


class SizingError(Exception):
    pass


def parse_decision(text: str) -> tuple[str, str]:
    match = re.search(r"\{.*\}", text or "", re.DOTALL)
    if match:
        try:
            data = json.loads(match.group(0))
        except ValueError:
            data = None
        if isinstance(data, dict):
            size = str(data.get("size") or "").strip().lower()
            if size in SIZES:
                return size, str(data.get("reason") or "").strip()[:300]
    # Tolerate a bare answer such as "large".
    words = re.findall(r"[a-z]+", (text or "").lower())
    found = [w for w in words if w in SIZES]
    if len(set(found)) == 1:
        return found[0], ""
    raise SizingError(f"unusable classifier answer: {(text or '')[:200]!r}")


def _completion_text(body: str) -> str:
    """Text of an OpenAI-style completion; also accepts a server-sent-events stream."""
    text = body.strip()
    if text.startswith("data:") or "\ndata:" in text:
        parts = []
        for line in text.splitlines():
            line = line.strip()
            if not line.startswith("data:") or line == "data: [DONE]":
                continue
            try:
                chunk = json.loads(line[5:].strip())
            except ValueError:
                continue
            for choice in chunk.get("choices") or []:
                delta = choice.get("delta") or choice.get("message") or {}
                if isinstance(delta.get("content"), str):
                    parts.append(delta["content"])
        return "".join(parts)
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise SizingError("classifier returned non-JSON body") from exc
    choices = data.get("choices") if isinstance(data, dict) else None
    if not choices:
        raise SizingError(f"classifier returned no choices: {text[:200]}")
    message = choices[0].get("message") or {}
    content = message.get("content")
    if isinstance(content, list):  # content parts
        content = "".join(p.get("text", "") for p in content if isinstance(p, dict))
    return content if isinstance(content, str) else ""


def _content_key(issue: Issue) -> str:
    return hashlib.sha256(f"{issue.title}\n{issue.description or ''}".encode("utf-8")).hexdigest()[:16]


def _list_files(path: str | None) -> list[str]:
    if not path or not os.path.isdir(path):
        return []
    try:
        out = subprocess.run(["git", "ls-files"], cwd=path, capture_output=True, text=True, timeout=10)
        if out.returncode == 0 and out.stdout.strip():
            return out.stdout.splitlines()[:MAX_FILES_LISTED]
    except (OSError, subprocess.SubprocessError):
        pass
    files = []
    for root, dirs, names in os.walk(path):
        dirs[:] = [d for d in dirs if d not in (".git", "node_modules", ".venv", "__pycache__")]
        for name in names:
            files.append(os.path.relpath(os.path.join(root, name), path))
            if len(files) >= MAX_FILES_LISTED:
                return files
    return files
