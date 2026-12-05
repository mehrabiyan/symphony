"""Structured `key=value` logging helpers (SPEC section 13.1/13.2)."""

from __future__ import annotations

import logging
import os
import sys
from logging.handlers import RotatingFileHandler
from typing import Any

_SAFE = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_./:@+")


def _fmt(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    text = str(value)
    if len(text) > 500:
        text = text[:500] + "...<truncated>"
    if text and all(ch in _SAFE for ch in text):
        return text
    escaped = text.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n").replace("\r", "\\r")
    return f'"{escaped}"'


def kv(**fields: Any) -> str:
    """Render fields as stable `key=value` pairs, skipping keys whose value is omitted (...)."""
    return " ".join(f"{key}={_fmt(value)}" for key, value in fields.items() if value is not Ellipsis)


class _Formatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        timestamp = self.formatTime(record, "%Y-%m-%dT%H:%M:%S")
        line = f"{timestamp}.{int(record.msecs):03d} level={record.levelname.lower()} logger={record.name} {record.getMessage()}"
        if record.exc_info:
            line += "\n" + self.formatException(record.exc_info)
        return line


def configure_logging(level: str = "info", logs_root: str | None = None) -> None:
    root = logging.getLogger("symphony")
    root.handlers.clear()
    root.setLevel(getattr(logging, level.upper(), logging.INFO))
    root.propagate = False
    stderr_handler = logging.StreamHandler(sys.stderr)
    stderr_handler.setFormatter(_Formatter())
    root.addHandler(stderr_handler)
    if logs_root:
        try:
            os.makedirs(logs_root, exist_ok=True)
            file_handler = RotatingFileHandler(
                os.path.join(logs_root, "symphony.log"), maxBytes=10 * 1024 * 1024, backupCount=5
            )
            file_handler.setFormatter(_Formatter())
            root.addHandler(file_handler)
        except OSError as exc:
            # A failing sink must not stop the service; warn through the remaining sink.
            root.warning(kv(action="configure_log_sink", outcome="failed", path=logs_root, reason=str(exc)))
