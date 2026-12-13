"""Turn the proxy log into per-run usage and cost metrics."""

from __future__ import annotations

import json
from pathlib import Path

from .pricing import call_cost

COST_KEYS = ["input", "output", "cache_read", "cache_write_5m", "cache_write_1h", "total", "input_without_cache"]


def load_proxy_log(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(l) for l in path.read_text().splitlines() if l.strip()]


def _prompt_tokens(u: dict) -> int:
    return (u.get("input_tokens") or 0) + (u.get("cache_creation_input_tokens") or 0) + (u.get("cache_read_input_tokens") or 0)


def _caching(cost: dict) -> dict:
    """What prompt caching changed. Input side = uncached input + cache reads + cache writes."""
    actual_input = cost["input"] + cost["cache_read"] + cost["cache_write_5m"] + cost["cache_write_1h"]
    no_cache_input = cost["input_without_cache"]
    saved = no_cache_input - actual_input  # negative when write premiums outweigh reads
    return {
        "input_cost_usd": round(actual_input, 6),
        "input_cost_without_cache_usd": round(no_cache_input, 6),
        "total_without_cache_usd": round(no_cache_input + cost["output"], 6),
        "saved_usd": round(saved, 6),
        "saved_share_of_input": round(saved / no_cache_input, 4) if no_cache_input else None,
    }


def summarize(records: list[dict], prices: dict[str, dict], default_price_key: str | None = None) -> dict:
    """prices maps model id -> price table (see pricing.index_prices). Calls to a model with
    no price are left out of cost and listed in unpriced_models, never priced as another model."""
    calls = [r for r in records if r.get("kind") == "messages"]
    ok = [r for r in calls if r.get("status") == 200 and r.get("usage")]
    tokens = {"input": 0, "cache_write": 0, "cache_read": 0, "output": 0}
    cost = {k: 0.0 for k in COST_KEYS}
    unpriced = []
    models_used: dict[str, int] = {}
    tool_use_blocks = 0
    tool_result_chars = 0
    max_prompt = 0
    for r in ok:
        u = r["usage"]
        tokens["input"] += u.get("input_tokens") or 0
        tokens["cache_write"] += u.get("cache_creation_input_tokens") or 0
        tokens["cache_read"] += u.get("cache_read_input_tokens") or 0
        tokens["output"] += u.get("output_tokens") or 0
        max_prompt = max(max_prompt, _prompt_tokens(u))
        model = r.get("response_model") or (r.get("request") or {}).get("model") or "?"
        models_used[model] = models_used.get(model, 0) + 1
        price = prices.get(model) or prices.get((r.get("request") or {}).get("model"))
        c = call_cost(u, price) if price else None
        if c is None:
            unpriced.append(model)
        else:
            for k in COST_KEYS:
                cost[k] += c[k]
        tool_use_blocks += (r.get("content_blocks") or {}).get("tool_use", 0)
        tool_result_chars += (r.get("request") or {}).get("new_tool_result_chars", 0)

    prompt_total = tokens["input"] + tokens["cache_write"] + tokens["cache_read"]
    first = ok[0] if ok else None
    first_req = (first or {}).get("request") or {}
    return {
        "inference_calls": len(ok),
        "failed_calls": len(calls) - len(ok),
        "other_requests": len(records) - len(calls),
        "models_used": models_used,
        "tokens": {
            **tokens,
            "prompt_total": prompt_total,
            "reasoning": None,  # Anthropic bills thinking inside output_tokens; not reported separately
        },
        "cache_read_ratio": round(tokens["cache_read"] / prompt_total, 4) if prompt_total else None,
        "max_prompt_tokens": max_prompt or None,
        "initial_prompt": {
            # Whole first request: system + tools + first user message.
            "tokens": _prompt_tokens(first["usage"]) if first else None,
            "cache_read_tokens": (first["usage"].get("cache_read_input_tokens") or 0) if first else None,
            "system_chars": first_req.get("system_chars"),
            "tools_chars": first_req.get("tools_chars"),
            "n_tools": first_req.get("n_tools"),
            "messages_chars": first_req.get("messages_chars"),
        },
        "tool_use_blocks": tool_use_blocks,
        "tool_result_chars": tool_result_chars,
        "cost_usd": {k: round(v, 6) for k, v in cost.items() if k != "input_without_cache"},
        "caching": _caching(cost),
        "unpriced_models": sorted(set(unpriced)) or None,
    }
