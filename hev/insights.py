"""Plain-English takeaways from an experiment's runs, written to insights.json.

Everything here is computed from the numbers with fixed sentence templates
(no model call), so it is reproducible. Used by report.md, `hev show` and
the dashboard overview.
"""

from __future__ import annotations

import json
from pathlib import Path

from .metrics import load_proxy_log, summarize
from .pricing import index_prices

BUCKETS = [
    ("new", "new prompt content"),
    ("resent", "re-sent conversation"),
    ("output", "output"),
]
DEFINITIONS = {
    "cost_per_success": "Total spend, failed runs included, divided by the number of successful runs.",
    "new": "Prompt tokens the API had not seen before: uncached input plus cache writes (1.25x the input price).",
    "resent": "Earlier conversation sent again and served from the prompt cache, at 1/20 of the input price.",
    "output": "Tokens the model wrote, including thinking.",
    "initial_prompt": "Size of the first request: the harness's instructions, its tool definitions and your task. "
                      "Every later call repeats it.",
    "caching": "What the prompt tokens would have cost at the plain input price, compared with what they did cost.",
    "calls": "Requests sent to the model API.",
    "time": "Wall-clock time from start to finish, without the tests.",
    "tool_calls": "Actions the harness took, such as reading a file or running a command.",
}


NAMES = {"pi": "Pi", "aider": "Aider", "opencode": "OpenCode", "goose": "Goose"}


def label(h: str) -> str:
    return NAMES.get(h, h[:1].upper() + h[1:])


def usd(v: float | None) -> str:
    if v is None:
        return "unknown"
    if abs(v) < 0.01:
        return f"${v:.4f}"
    return f"${v:.3f}" if abs(v) < 1 else f"${v:.2f}"


def secs(v: float | None) -> str:
    if v is None:
        return "unknown"
    return f"{v:.0f} s" if v < 90 else f"{v / 60:.1f} min"


def ktok(v: float | None) -> str:
    if v is None:
        return "unknown"
    return f"{v / 1000:.1f}k" if v >= 1000 else f"{v:.0f}"


def times(a: float, b: float) -> str:
    return f"{a / b:.1f}x" if b else "n/a"


def join(items: list[str]) -> str:
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + " and " + items[-1]


def _mean(vals):
    vals = [v for v in vals if v is not None]
    return sum(vals) / len(vals) if vals else None


def _ensure_caching(run: dict, results_dir: Path) -> None:
    """Older run.json files lack the caching block: recompute usage from the proxy log."""
    if "caching" in run["usage"]:
        return
    pricing_file = results_dir / "pricing.json"
    if not pricing_file.exists():
        return
    prices = index_prices(json.loads(pricing_file.read_text()))
    log = load_proxy_log(results_dir / run["run_id"] / "proxy.jsonl")
    if log:
        run["usage"] = summarize(log, prices)


def _harness_stats(h: str, runs: list[dict]) -> dict:
    n = len(runs)
    succ = sum(1 for r in runs if r["success"])
    total = sum(r["usage"]["cost_usd"]["total"] for r in runs)
    buckets = {
        "new": _mean([r["usage"]["cost_usd"]["input"] + r["usage"]["cost_usd"]["cache_write_5m"]
                      + r["usage"]["cost_usd"]["cache_write_1h"] for r in runs]),
        "resent": _mean([r["usage"]["cost_usd"]["cache_read"] for r in runs]),
        "output": _mean([r["usage"]["cost_usd"]["output"] for r in runs]),
    }
    caching = [r["usage"].get("caching") for r in runs]
    if all(caching):
        no_cache_in = sum(c["input_cost_without_cache_usd"] for c in caching)
        saved = sum(c["saved_usd"] for c in caching)
        cache = {"input_cost": _mean([c["input_cost_usd"] for c in caching]),
                 "input_cost_without_cache": _mean([c["input_cost_without_cache_usd"] for c in caching]),
                 "total_without_cache": _mean([c["total_without_cache_usd"] for c in caching]),
                 "saved": saved / n, "saved_share": saved / no_cache_in if no_cache_in else None}
    else:
        cache = None
    tool_calls = [r["native"]["tool_calls"] for r in runs]
    compactions = [r["native"]["compactions"] for r in runs]
    unknown = {}
    if any(v is None for v in tool_calls):
        unknown["tool_calls"] = (f"{label(h)} edits files through text blocks, not tool calls" if h == "aider"
                                 else f"Not reported by {label(h)}")
    if any(v is None for v in compactions):
        unknown["compactions"] = f"{label(h)} does not report when it compacts its context"
    return {
        "harness": h, "label": label(h), "runs": n, "successes": succ,
        "cost_mean": total / n, "cost_total": total,
        "cost_per_success": total / succ if succ else None,
        "wall_mean": _mean([r["wall_clock_s"] for r in runs]),
        "calls_mean": _mean([r["usage"]["inference_calls"] for r in runs]),
        "initial_prompt_mean": _mean([r["usage"]["initial_prompt"]["tokens"] for r in runs]),
        "tool_calls_mean": None if "tool_calls" in unknown else _mean(tool_calls),
        "compactions_mean": None if "compactions" in unknown else _mean(compactions),
        "buckets": buckets, "caching": cache, "unknown": unknown,
    }


def _takeaways(stats: list[dict]) -> dict:
    t = {}
    names = [s["label"] for s in stats]
    max_runs = max(s["runs"] for s in stats)

    # Result
    full = [s["label"] for s in stats if s["successes"] == s["runs"]]
    partial = [f"{s['label']} passed {s['successes']} of {s['runs']}" for s in stats if s["successes"] < s["runs"]]
    if len(stats) == 1:
        s = stats[0]
        t["result"] = f"{s['label']} passed {s['successes']} of {s['runs']} run{'s' if s['runs'] > 1 else ''}."
    elif not partial:
        t["result"] = f"All {len(stats)} harnesses passed every run."
    else:
        t["result"] = (f"{join(full)} passed every run; " if full else "") + join(partial) + "."

    # Cost per success
    ok = sorted([s for s in stats if s["cost_per_success"] is not None], key=lambda s: s["cost_per_success"])
    failed = [s["label"] for s in stats if s["cost_per_success"] is None]
    if not ok:
        t["cost"] = "No harness succeeded, so there is no cost per successful task."
    elif len(stats) == 1:
        t["cost"] = f"{ok[0]['label']} cost {usd(ok[0]['cost_per_success'])} per successful task."
    elif len(ok) == 1:
        t["cost"] = f"{ok[0]['label']} was the only one to succeed, at {usd(ok[0]['cost_per_success'])} per task."
    else:
        best = ok[0]
        rest = [f"{s['label']} {times(s['cost_per_success'], best['cost_per_success'])}" for s in ok[1:]]
        t["cost"] = (f"{best['label']} was cheapest at {usd(best['cost_per_success'])} per successful task; "
                     f"{join(rest)} as much.")
    if failed and ok and len(stats) > 1:
        t["cost"] += f" {join(failed)} had no successful run."

    # Where the money went
    labels = dict(BUCKETS)
    biggest = {s["label"]: max(s["buckets"], key=lambda k: s["buckets"][k] or 0) for s in stats}
    if len(set(biggest.values())) == 1:
        k = next(iter(biggest.values()))
        t["money"] = (f"{labels[k].capitalize()} was the largest cost"
                      + (" for every harness." if len(stats) > 1 else "."))
    else:
        t["money"] = "Largest cost: " + join([f"{h}, {labels[k]}" for h, k in biggest.items()]) + "."
    if len(stats) > 1:
        lo = min(stats, key=lambda s: s["cost_mean"])
        hi = max(stats, key=lambda s: s["cost_mean"])
        if hi is not lo:
            diffs = {k: (hi["buckets"][k] or 0) - (lo["buckets"][k] or 0) for k, _ in BUCKETS}
            k = max(diffs, key=diffs.get)
            t["money"] += (f" {hi['label']}'s extra {usd(hi['cost_mean'] - lo['cost_mean'])} over "
                           f"{lo['label']} came mostly from {labels[k]}.")

    # Time
    timed = sorted([s for s in stats if s["wall_mean"] is not None], key=lambda s: s["wall_mean"])
    if len(timed) == 1:
        t["time"] = f"{timed[0]['label']} took {secs(timed[0]['wall_mean'])} on average."
    elif timed:
        best = timed[0]
        rest = [f"{s['label']} {times(s['wall_mean'], best['wall_mean'])}" for s in timed[1:]]
        t["time"] = f"{best['label']} was fastest at {secs(best['wall_mean'])}; {join(rest)} as long."

    # Caching
    parts = []
    for s in stats:
        c = s["caching"]
        if not c or c["saved_share"] is None:
            continue
        pct = round(abs(c["saved_share"]) * 100)
        parts.append((s["label"], c["saved_share"], f"{pct}% for {s['label']}"))
    if parts:
        cut = [p[2] for p in parts if p[1] >= 0]
        raised = [p[2] for p in parts if p[1] < 0]
        sentences = []
        if cut:
            sentences.append(f"Caching cut input cost by {join(cut)}.")
        if raised:
            sentences.append(f"It raised input cost by {join(raised)}: cache writes cost more than the reads saved.")
        t["cache"] = " ".join(sentences)

    # Fixed setup
    t["setup"] = "Initial prompt: " + join(
        [f"{s['label']} {ktok(s['initial_prompt_mean'])} tokens" for s in stats]) + "."

    if max_runs < 3:
        t["caution"] = (f"Based on {max_runs} run{'s' if max_runs > 1 else ''} per harness: "
                        "small differences may be noise until you repeat runs.")
    return t


def build(results_dir: Path, runs: list[dict]) -> dict:
    for r in runs:
        _ensure_caching(r, results_dir)
    by_h: dict[str, list[dict]] = {}
    for r in runs:
        by_h.setdefault(r["harness"], []).append(r)
    stats = [_harness_stats(h, rs) for h, rs in sorted(by_h.items())]
    t = _takeaways(stats)
    ok = [s for s in stats if s["cost_per_success"] is not None]
    timed = [s for s in stats if s["wall_mean"] is not None]
    out = {
        "harnesses": stats,
        "takeaways": t,
        "bullets": [t[k] for k in ["result", "cost", "money", "time", "cache", "setup", "caution"] if t.get(k)],
        "best": {
            "cheapest": min(ok, key=lambda s: s["cost_per_success"])["harness"] if len(ok) > 1 else None,
            "fastest": min(timed, key=lambda s: s["wall_mean"])["harness"] if len(timed) > 1 else None,
        },
        "buckets": [{"key": k, "label": l} for k, l in BUCKETS],
        "definitions": DEFINITIONS,
        "tasks": sorted({r["task"] for r in runs}),
        "model": runs[0]["model"].get("id") if runs else None,
    }
    (results_dir / "insights.json").write_text(json.dumps(out, indent=2))
    return out
