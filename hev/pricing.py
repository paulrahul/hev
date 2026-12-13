"""Cost from Anthropic usage records.

Anthropic usage fields are disjoint, so each token is priced exactly once:
  input_tokens                 uncached input (after the last cache breakpoint)
  cache_creation_input_tokens  written to cache (5m or 1h TTL, see cache_creation)
  cache_read_input_tokens      served from cache
  output_tokens                output, including thinking tokens
Total prompt = input + cache_creation + cache_read.
"""

from __future__ import annotations


def index_prices(pricing: dict) -> dict:
    """Price tables keyed by both "provider/model" and the bare model id the API reports."""
    out = dict(pricing)
    for key, table in pricing.items():
        out.setdefault(key.split("/", 1)[-1], table)
    return out


def call_cost(usage: dict | None, price: dict) -> dict | None:
    """Return a per-category cost breakdown in USD, or None if usage is unknown."""
    if not usage:
        return None
    per = 1_000_000
    inp = usage.get("input_tokens") or 0
    out = usage.get("output_tokens") or 0
    read = usage.get("cache_read_input_tokens") or 0
    write_total = usage.get("cache_creation_input_tokens") or 0
    # Models with a long-context tier price the whole request at the higher rate.
    threshold = price.get("long_context_threshold")
    if threshold and inp + read + write_total > threshold:
        price = {**price, **price["long_context"]}
    split = usage.get("cache_creation") or {}
    w1h = split.get("ephemeral_1h_input_tokens") or 0
    w5m = split.get("ephemeral_5m_input_tokens")
    if w5m is None:  # no breakdown reported: treat all writes as 5-minute
        w5m = write_total - w1h
    cost = {
        "input": inp * price["input"] / per,
        "output": out * price["output"] / per,
        "cache_read": read * price["cache_read"] / per,
        "cache_write_5m": w5m * price["cache_write_5m"] / per,
        "cache_write_1h": w1h * price["cache_write_1h"] / per,
    }
    cost["total"] = sum(cost.values())
    # Same call if every prompt token were billed as plain input (no caching).
    cost["input_without_cache"] = (inp + read + write_total) * price["input"] / per
    return cost
