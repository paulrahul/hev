"""Comparative reports from run.json files: runs.csv, summary.csv/json, report.md."""

from __future__ import annotations

import csv
import json
import statistics
from pathlib import Path

from . import insights as insights_mod

RUN_COLUMNS = [
    "run_id", "harness", "harness_version", "task", "repeat", "success", "timed_out", "pass_rate",
    "wall_clock_s", "inference_calls", "failed_calls", "tool_calls", "compactions",
    "initial_prompt_tokens", "input", "cache_write", "cache_read", "output", "prompt_total",
    "cache_read_ratio", "cost_usd", "native_cost_usd",
]


def _flat(r: dict) -> dict:
    u, n, a = r["usage"], r["native"], r["acceptance"]
    return {
        "run_id": r["run_id"], "harness": r["harness"], "harness_version": r["harness_version"],
        "task": r["task"], "repeat": r["repeat"], "success": r["success"], "timed_out": r["timed_out"],
        "pass_rate": a["pass_rate"], "wall_clock_s": r["wall_clock_s"],
        "inference_calls": u["inference_calls"], "failed_calls": u["failed_calls"],
        "tool_calls": n["tool_calls"], "compactions": n["compactions"],
        "initial_prompt_tokens": u["initial_prompt"]["tokens"],
        **{k: u["tokens"][k] for k in ["input", "cache_write", "cache_read", "output", "prompt_total"]},
        "cache_read_ratio": u["cache_read_ratio"], "cost_usd": u["cost_usd"]["total"],
        "native_cost_usd": n["native_cost_usd"],
    }


def _stats(values: list) -> dict:
    vals = [v for v in values if v is not None]
    if not vals:
        return {"mean": None, "stdev": None, "n": 0}
    return {"mean": round(statistics.mean(vals), 6),
            "stdev": round(statistics.stdev(vals), 6) if len(vals) > 1 else None, "n": len(vals)}


def build(results_dir: Path) -> Path:
    runs = [json.loads(p.read_text()) for p in sorted(results_dir.glob("*/run.json"))]
    if not runs:
        raise SystemExit(f"No run.json files under {results_dir}")
    ins = insights_mod.build(results_dir, runs)
    rows = [_flat(r) for r in runs]
    with (results_dir / "runs.csv").open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=RUN_COLUMNS)
        w.writeheader()
        w.writerows(rows)

    groups: dict[tuple, list[dict]] = {}
    for row in rows:
        groups.setdefault((row["harness"], row["task"]), []).append(row)
    summary = []
    for (h, t), g in sorted(groups.items()):
        total_cost = sum(r["cost_usd"] for r in g)
        successes = sum(1 for r in g if r["success"])
        summary.append({
            "harness": h, "task": t, "runs": len(g), "successes": successes,
            "success_rate": round(successes / len(g), 4),
            # Includes failed attempts: total spend / successful runs.
            "cost_per_success_usd": round(total_cost / successes, 6) if successes else None,
            "total_cost_usd": round(total_cost, 6),
            "cost_usd": _stats([r["cost_usd"] for r in g]),
            "wall_clock_s": _stats([r["wall_clock_s"] for r in g]),
            "inference_calls": _stats([r["inference_calls"] for r in g]),
            "tool_calls": _stats([r["tool_calls"] for r in g]),
            "compactions": _stats([r["compactions"] for r in g]),
            "initial_prompt_tokens": _stats([r["initial_prompt_tokens"] for r in g]),
            "prompt_total": _stats([r["prompt_total"] for r in g]),
            "output": _stats([r["output"] for r in g]),
            "cache_read_ratio": _stats([r["cache_read_ratio"] for r in g]),
            "pass_rate": _stats([r["pass_rate"] for r in g]),
        })
    (results_dir / "summary.json").write_text(json.dumps(summary, indent=2))
    with (results_dir / "summary.csv").open("w", newline="") as f:
        flat = [{k: (v["mean"] if isinstance(v, dict) else v) for k, v in s.items()} for s in summary]
        w = csv.DictWriter(f, fieldnames=list(flat[0]))
        w.writeheader()
        w.writerows(flat)

    def fmt(v, nd=0):
        if v is None:
            return "unknown"
        return f"{v:,.{nd}f}" if isinstance(v, (int, float)) else str(v)

    lines = [f"# {results_dir.name}", "", "## Summary", ""]
    lines += [f"- {b}" for b in ins["bullets"]]
    lines += ["", "```", glance(ins), "```", "",
              "## Details", "",
              "Means across repeats. `unknown` = not observable for that harness, not zero.", "",
             "| Harness | Task | Runs | Success | Cost/success | Mean cost | Calls | Tool calls | Compactions | Initial prompt tok | Prompt tok | Output tok | Cache-read share | Wall s |",
             "|---|---|---|---|---|---|---|---|---|---|---|---|---|---|"]
    for s in summary:
        lines.append("| " + " | ".join([
            s["harness"], s["task"], str(s["runs"]), f"{s['successes']}/{s['runs']}",
            ("$" + fmt(s["cost_per_success_usd"], 4)) if s["cost_per_success_usd"] is not None else "n/a",
            "$" + fmt(s["cost_usd"]["mean"], 4), fmt(s["inference_calls"]["mean"], 1),
            fmt(s["tool_calls"]["mean"], 1), fmt(s["compactions"]["mean"], 1),
            fmt(s["initial_prompt_tokens"]["mean"]), fmt(s["prompt_total"]["mean"]),
            fmt(s["output"]["mean"]), fmt(s["cache_read_ratio"]["mean"], 2), fmt(s["wall_clock_s"]["mean"], 1),
        ]) + " |")
    lines += ["", "## Runs", "", "| Run | Version | Success | Tests | Cost | Native cost | Calls |",
              "|---|---|---|---|---|---|---|"]
    for r in rows:
        lines.append(f"| {r['run_id']} | {r['harness_version']} | {r['success']} | {fmt(r['pass_rate'], 2)} | "
                     f"${r['cost_usd']:.4f} | {('$' + fmt(r['native_cost_usd'], 4)) if r['native_cost_usd'] is not None else 'unknown'} | {r['inference_calls']} |")
    lines += ["", "Costs are computed from proxy-recorded API usage and `pricing.json`. "
              "Native cost is what the harness itself reports, shown for cross-checking.", ""]
    out = results_dir / "report.md"
    out.write_text("\n".join(lines))
    write_index(results_dir.parent)
    return out


def write_index(results_root: Path) -> Path:
    """results/index.json: every experiment folder and its runs, newest first. Read by the dashboard."""
    experiments = []
    for d in sorted((p for p in results_root.iterdir() if p.is_dir()), key=lambda p: p.name, reverse=True):
        runs = sorted(p.parent.name for p in d.glob("*/run.json"))
        if not runs:
            continue
        experiments.append({
            "name": d.name,
            "has_summary": (d / "summary.json").exists(),
            "runs": runs,
            "modified": max((d / r / "run.json").stat().st_mtime for r in runs),
        })
    experiments.sort(key=lambda e: e["modified"], reverse=True)
    out = results_root / "index.json"
    out.write_text(json.dumps({"experiments": experiments}, indent=2))
    return out


def latest_results_dir(results_root: Path) -> Path:
    dirs = [p for p in results_root.iterdir() if p.is_dir() and any(p.glob("*/run.json"))]
    if not dirs:
        raise SystemExit(f"No results under {results_root}")
    return max(dirs, key=lambda p: max(r.stat().st_mtime for r in p.glob("*/run.json")))


def _bar(value: float | None, top: float, width: int = 28) -> str:
    if value is None or not top:
        return ""
    n = value / top * width
    return "█" * int(n) + ("▌" if n - int(n) >= 0.5 else "")


def glance(ins: dict) -> str:
    """Text bars: cost per successful task and time, per harness."""
    stats = ins["harnesses"]
    w = max(len(s["label"]) for s in stats)
    out = []
    top = max((s["cost_per_success"] or 0) for s in stats)
    out.append("Cost per successful task")
    for s in stats:
        v = s["cost_per_success"]
        out.append(f"  {s['label']:<{w}}  {_bar(v, top):<29} {insights_mod.usd(v) if v is not None else 'no success'}")
    top = max((s["wall_mean"] or 0) for s in stats)
    out.append("")
    out.append("Time to finish")
    for s in stats:
        out.append(f"  {s['label']:<{w}}  {_bar(s['wall_mean'], top):<29} {insights_mod.secs(s['wall_mean'])}")
    return "\n".join(out)


def build_all(results_root: Path) -> list[Path]:
    return [build(d) for d in sorted(results_root.iterdir()) if d.is_dir() and any(d.glob("*/run.json"))]


def _table(headers: list[str], rows: list[list[str]], right: set[int]) -> str:
    widths = [max(len(h), *(len(r[i]) for r in rows)) if rows else len(h) for i, h in enumerate(headers)]
    def line(cells):
        return "  ".join(c.rjust(w) if i in right else c.ljust(w) for i, (c, w) in enumerate(zip(cells, widths)))
    return "\n".join([line(headers), line(["-" * w for w in widths])] + [line(r) for r in rows])


def show(results_dir: Path) -> str:
    """Plain-text summary for the terminal."""
    if not (results_dir / "insights.json").exists():
        build(results_dir)
    summary = json.loads((results_dir / "summary.json").read_text())
    ins = json.loads((results_dir / "insights.json").read_text())
    runs = [_flat(json.loads(p.read_text())) for p in sorted(results_dir.glob("*/run.json"))]

    def n(v, nd=0):
        return "unknown" if v is None else f"{v:,.{nd}f}"

    def money(v):
        return "n/a" if v is None else f"${v:.4f}"

    s_rows = [[s["harness"], s["task"], f"{s['successes']}/{s['runs']}", money(s["cost_per_success_usd"]),
               money(s["cost_usd"]["mean"]), n(s["inference_calls"]["mean"], 1), n(s["tool_calls"]["mean"], 1),
               n(s["compactions"]["mean"], 1), n(s["initial_prompt_tokens"]["mean"]), n(s["prompt_total"]["mean"]),
               n(s["output"]["mean"]), n(s["cache_read_ratio"]["mean"], 2), n(s["wall_clock_s"]["mean"], 1)]
              for s in summary]
    r_rows = [[r["run_id"], r["harness_version"] or "?", "yes" if r["success"] else "no", n(r["pass_rate"], 2),
               money(r["cost_usd"]), money(r["native_cost_usd"]) if r["native_cost_usd"] is not None else "unknown",
               str(r["inference_calls"]), n(r["tool_calls"]), n(r["wall_clock_s"], 1)] for r in runs]
    return "\n".join([
        results_dir.name, "",
        *[f"- {b}" for b in ins["bullets"]], "",
        glance(ins), "",
        "Details", "",
        _table(["harness", "task", "success", "cost/success", "mean cost", "calls", "tools", "compact",
                "init prompt", "prompt tok", "output tok", "cache read", "wall s"], s_rows,
               right=set(range(2, 13))),
        "", "Runs", "",
        _table(["run", "version", "success", "tests", "cost", "native cost", "calls", "tools", "wall s"], r_rows,
               right=set(range(3, 9))),
        "", "Means across repeats. 'unknown' = not observable for that harness.",
    ])
