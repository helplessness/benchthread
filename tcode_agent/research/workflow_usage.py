"""Account only for observable usage of a single workflow. Never infer a price."""

from __future__ import annotations

from decimal import ROUND_CEILING, Decimal
from typing import Any

_LIMIT = 10**16


def _key(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _tokens(usage: dict, payload: dict) -> int | None:
    from ..session.usage import normalize_usage

    names = ("input_tokens", "output_tokens", "prompt_tokens", "completion_tokens", "total_tokens")
    counts = {name: usage[name] for name in names if usage.get(name) is not None}
    if not counts and payload.get("token_count") is None:
        return None
    if not counts.get("total_tokens") and payload.get("token_count") is not None:
        counts["total_tokens"] = payload["token_count"]
    if any(type(n) is not int or not 0 <= n <= _LIMIT for n in counts.values()):
        raise ValueError("invalid token count")
    normalized = normalize_usage(counts)
    return max(normalized["total_tokens"], normalized["prompt_tokens"] + normalized["completion_tokens"])


def _micros(usage: dict, payload: dict) -> int | None:
    currency = usage.get("currency") or payload.get("currency") or "USD"
    if currency != "USD":
        return None
    for source, key, scale in (
        (usage, "cost_micros", 1),
        (payload, "cost_micros", 1),
        (usage, "cost_usd", 1_000_000),
    ):
        amount = source.get(key)
        if amount is None:
            continue
        if type(amount) not in (float, int) or not 0 <= amount <= _LIMIT // scale:
            return None
        return int((Decimal(str(amount)) * scale).to_integral_value(rounding=ROUND_CEILING))
    return None


def run_usage(run: Any) -> tuple[int, int, int, int, bool, bool]:
    """Tokens, tool calls, failures, reported micros, all priced, any priced.

    A request can surface both in the session and the stage timeline. Use only
    the run's own events, never the entire session. Distinct IDs with identical
    amounts are distinct requests. For conflicts, keep a conservative lower
    bound on observed consumption and withhold the complete-pricing flag.
    """
    requests: dict[tuple, tuple[int | None, int | None]] = {}
    tools = set()
    uncertain = False
    for index, event in enumerate(getattr(run, "events", None) or ()):
        payload = getattr(event, "payload", None) or {}
        if not isinstance(payload, dict):
            uncertain = True
            continue
        fallback = ("event", _key(getattr(event, "event_id", None)) or index)
        kind = str(getattr(event, "kind", "")).lower()
        if "tool" in kind and any(word in kind for word in ("completed", "failed", "result")):
            tool_id = _key(payload.get("tool_call_id")) or _key(payload.get("call_id"))
            tools.add(("tool", tool_id) if tool_id else fallback)
        usage = payload.get("usage") or {}
        if not isinstance(usage, dict):
            uncertain = True
            continue
        if not usage and payload.get("token_count") is None and payload.get("cost_micros") is None:
            continue
        request_id = _key(usage.get("request_id")) or _key(payload.get("request_id"))
        key = ("request", request_id) if request_id else fallback
        try:
            tokens = _tokens(usage, payload)
        except ValueError:
            uncertain = True
            tokens = None
        cost = _micros(usage, payload)
        previous_tokens, previous_cost = requests.get(key, (None, None))
        if previous_tokens is not None:
            uncertain |= tokens not in (None, previous_tokens)
            tokens = max(previous_tokens, tokens or 0)
        if previous_cost is not None:
            uncertain |= cost not in (None, previous_cost)
            cost = max(previous_cost, cost or 0)
        requests[key] = tokens, cost

    prices = [cost for _, cost in requests.values() if cost is not None]
    priced = bool(prices)
    complete = priced and len(prices) == len(requests) and not uncertain
    tokens = sum(count or 0 for count, _ in requests.values())
    failed = int(str(getattr(run, "status", "")).lower() in {"failed", "error"})
    return tokens, len(tools), failed, sum(prices), complete, priced
