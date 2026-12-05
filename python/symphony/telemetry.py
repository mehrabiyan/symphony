"""Token usage / rate-limit extraction and humanized event summaries (SPEC 13.5, 13.6)."""

from __future__ import annotations

from typing import Any

_INPUT_KEYS = ("inputTokens", "input_tokens", "prompt_tokens", "promptTokens")
_OUTPUT_KEYS = ("outputTokens", "output_tokens", "completion_tokens", "completionTokens")
_TOTAL_KEYS = ("totalTokens", "total_tokens")


def _first_int(source: dict[str, Any], keys: tuple[str, ...]) -> int | None:
    for key in keys:
        value = source.get(key)
        if isinstance(value, int) and not isinstance(value, bool):
            return value
        if isinstance(value, float):
            return int(value)
    return None


def lenient_usage(source: Any) -> dict[str, int] | None:
    if not isinstance(source, dict):
        return None
    input_tokens = _first_int(source, _INPUT_KEYS)
    output_tokens = _first_int(source, _OUTPUT_KEYS)
    total_tokens = _first_int(source, _TOTAL_KEYS)
    if input_tokens is None and output_tokens is None and total_tokens is None:
        return None
    input_tokens = input_tokens or 0
    output_tokens = output_tokens or 0
    if total_tokens is None:
        total_tokens = input_tokens + output_tokens
    return {"input_tokens": input_tokens, "output_tokens": output_tokens, "total_tokens": total_tokens}


def extract_absolute_usage(method: str | None, params: Any) -> dict[str, int] | None:
    """Absolute thread totals only; delta payloads (`last`, `last_token_usage`) are ignored."""
    if not isinstance(params, dict):
        return None
    if method == "thread/tokenUsage/updated":
        usage = params.get("tokenUsage") or params.get("token_usage") or {}
        if isinstance(usage, dict):
            return lenient_usage(usage.get("total") or usage.get("total_token_usage"))
        return None
    # Wrapper events (e.g. codex/event/token_count): {msg: {type: token_count, info: {total_token_usage}}}
    for container in (params, params.get("msg"), params.get("info"), (params.get("msg") or {}).get("info") if isinstance(params.get("msg"), dict) else None):
        if isinstance(container, dict):
            for key in ("total_token_usage", "totalTokenUsage"):
                if isinstance(container.get(key), dict):
                    return lenient_usage(container[key])
    return None


def extract_rate_limits(method: str | None, params: Any) -> Any:
    if not isinstance(params, dict):
        return None
    if method == "account/rateLimits/updated":
        return params.get("rateLimits") or params.get("rate_limits") or params
    for container in (params, params.get("msg")):
        if isinstance(container, dict):
            for key in ("rateLimits", "rate_limits"):
                if container.get(key) is not None:
                    return container[key]
    return None


def _clip(text: Any, limit: int = 240) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def summarize(method: str | None, params: Any) -> str:
    """Observability-only humanized summary. Orchestrator logic never depends on it."""
    if not isinstance(params, dict):
        return method or ""
    item = params.get("item") if isinstance(params.get("item"), dict) else None
    if method in ("item/started", "item/completed") and item:
        kind = item.get("type")
        verb = "started" if method == "item/started" else "finished"
        if kind == "agentMessage":
            return _clip(item.get("text") or "agent message")
        if kind == "commandExecution":
            return _clip(f"command {verb}: {item.get('command')}")
        if kind == "fileChange":
            changes = item.get("changes") or []
            paths = [c.get("path") for c in changes if isinstance(c, dict)]
            return _clip(f"file change {verb}: {', '.join(p for p in paths if p) or 'files'}")
        if kind == "reasoning":
            summary = item.get("summary")
            if isinstance(summary, list) and summary:
                return _clip(summary[-1])
            return "reasoning"
        if kind in ("mcpToolCall", "dynamicToolCall"):
            return _clip(f"tool call {verb}: {item.get('tool') or item.get('name')}")
        if kind == "webSearch":
            return _clip(f"web search: {item.get('query')}")
        return f"{kind} {verb}"
    if method == "turn/plan/updated":
        steps = params.get("plan") or []
        current = next((s for s in steps if isinstance(s, dict) and s.get("status") == "inProgress"), None)
        if current:
            return _clip(f"plan: {current.get('step')}")
        return "plan updated"
    if method == "turn/started":
        return "turn started"
    if method == "turn/completed":
        turn = params.get("turn") or {}
        return f"turn {turn.get('status', 'completed')}"
    if method == "thread/tokenUsage/updated":
        usage = extract_absolute_usage(method, params) or {}
        return f"tokens total={usage.get('total_tokens', 0)}"
    if method == "error":
        error = params.get("error") or {}
        return _clip(f"error: {error.get('message') if isinstance(error, dict) else error}")
    if method:
        return method
    return ""
