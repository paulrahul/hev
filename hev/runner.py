"""Executes one experiment: harnesses x tasks x repeats, each in isolation."""

from __future__ import annotations

import json
import os
import platform
import re
import shutil
import subprocess
import sys
import time
import tomllib
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path

from .adapters import load_adapter
from .adapters.base import RunContext
from .metrics import load_proxy_log, summarize
from .pricing import index_prices
from .proxy import RecordingProxy

ROOT = Path(__file__).resolve().parent.parent
SECRET_ENV = ["ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"]
GIT_ENV = {"GIT_AUTHOR_NAME": "hev", "GIT_AUTHOR_EMAIL": "hev@localhost",
           "GIT_COMMITTER_NAME": "hev", "GIT_COMMITTER_EMAIL": "hev@localhost"}


def load_toml(path: Path) -> dict:
    with path.open("rb") as f:
        return tomllib.load(f)


def load_task(task_id: str) -> dict:
    task_dir = ROOT / "tasks" / task_id
    task = load_toml(task_dir / "task.toml")
    task["_dir"] = task_dir
    return task


def _git(cwd: Path, *args: str) -> str:
    env = {**os.environ, **GIT_ENV}
    return subprocess.run(["git", *args], cwd=cwd, env=env, capture_output=True, text=True, check=True).stdout


def make_workspace(task: dict, dest: Path) -> str:
    """Copy the task's repo snapshot and commit it, so changes are diffable. Returns the commit sha."""
    shutil.copytree(task["_dir"] / task["task"].get("repo", "repo"), dest)
    _git(dest, "init", "-q", "-b", "main")
    _git(dest, "add", "-A")
    _git(dest, "commit", "-q", "-m", "task snapshot")
    return _git(dest, "rev-parse", "HEAD").strip()


def parse_unittest(output: str) -> tuple[int | None, int | None]:
    m = re.search(r"Ran (\d+) tests?", output)
    if not m:
        return None, None
    total = int(m.group(1))
    failed = sum(int(x) for x in re.findall(r"(?:failures|errors)=(\d+)", output))
    return total - failed, total


def run_acceptance(task: dict, workspace: Path, run_dir: Path) -> dict:
    acc = task.get("acceptance", {})
    hidden = task["_dir"] / acc.get("hidden_tests", "acceptance")
    if hidden.exists():  # copied in only after the agent finishes, so it cannot see them
        shutil.copytree(hidden, workspace / "_acceptance", dirs_exist_ok=True)
    t0 = time.time()
    try:
        p = subprocess.run(acc["command"], shell=True, cwd=workspace, capture_output=True, text=True,
                           timeout=acc.get("timeout_s", 300))
        out, code = p.stdout + p.stderr, p.returncode
    except subprocess.TimeoutExpired:
        out, code = "acceptance timed out", None
    (run_dir / "acceptance.log").write_text(out)
    passed, total = parse_unittest(out) if acc.get("format", "unittest") == "unittest" else (None, None)
    return {"command": acc["command"], "exit_code": code, "tests_passed": passed, "tests_total": total,
            "pass_rate": round(passed / total, 4) if total else None, "duration_s": round(time.time() - t0, 2)}


def run_one(exp: dict, harness: str, task: dict, repeat: int, out_dir: Path, prices: dict, model: dict,
            secrets: list[str]) -> dict:
    opts = exp.get("harness", {}).get(harness, {})
    adapter = load_adapter(harness, opts, ROOT / "plugins")
    run_id = f"{harness}__{task['task']['id']}__r{repeat}"
    run_dir = out_dir / run_id
    if run_dir.exists():
        shutil.rmtree(run_dir)
    run_dir.mkdir(parents=True)
    workspace = run_dir / "workspace"
    commit = make_workspace(task, workspace)

    proxy = RecordingProxy(run_dir / "proxy.jsonl", upstream=model.get("upstream", "https://api.anthropic.com"),
                           first_request_path=run_dir / "first_request.json").start()
    limits = exp["experiment"]
    ctx = RunContext(run_dir=run_dir, workspace=workspace, proxy_base_url=proxy.base_url, model=model,
                     harness_options=opts, timeout_s=limits.get("turn_timeout_s", 900), secrets=secrets)
    started = datetime.now(timezone.utc).isoformat()
    t0 = time.time()
    turns = []
    try:
        adapter.prepare(ctx)
        for i, prompt in enumerate(task["task"]["turns"]):
            proxy.set_label(f"turn-{i}")
            r = adapter.run_turn(ctx, prompt, i)
            turns.append(asdict(r))
            if r.timed_out:
                break
        native = adapter.collect(ctx)
    finally:
        proxy.stop()
    wall = time.time() - t0

    excludes = [f":(exclude){p}" for p in adapter.workspace_excludes]
    subprocess.run(["git", "add", "-A", "--", ".", *excludes], cwd=workspace, capture_output=True)
    diff = subprocess.run(["git", "diff", "--cached", "--stat", commit], cwd=workspace, capture_output=True,
                          text=True).stdout
    (run_dir / "changes.patch").write_text(
        subprocess.run(["git", "diff", "--cached", commit], cwd=workspace, capture_output=True, text=True).stdout)
    acceptance = run_acceptance(task, workspace, run_dir)
    timed_out = any(t["timed_out"] for t in turns)
    usage = summarize(load_proxy_log(run_dir / "proxy.jsonl"), prices, model["pricing"])

    result = {
        "run_id": run_id, "experiment": exp["experiment"]["name"], "harness": harness,
        "harness_version": adapter.version(), "adapter": type(adapter).__module__ + ":" + type(adapter).__name__,
        "task": task["task"]["id"], "scenario": task["task"].get("scenario"), "repeat": repeat,
        "repo_commit": commit, "model": {k: v for k, v in model.items() if k != "upstream"},
        "harness_options": opts, "started_at": started, "wall_clock_s": round(wall, 2),
        "turns": turns, "timed_out": timed_out,
        "success": (acceptance["exit_code"] == 0) and not timed_out,
        "acceptance": acceptance, "diff_stat": diff.strip(),
        "usage": usage, "native": asdict(native),
        "env": {"python": sys.version.split()[0], "platform": platform.platform()},
    }
    (run_dir / "run.json").write_text(json.dumps(result, indent=2))
    return result


def run_experiment(exp_path: Path, only_harness: str | None = None, only_task: str | None = None,
                   repeats: int | None = None) -> Path:
    exp = load_toml(exp_path)
    meta = exp["experiment"]
    models = load_toml(ROOT / "config" / "models.toml")
    pricing = load_toml(ROOT / "config" / "pricing.toml")
    model = models[meta["model"]]
    prices = index_prices(pricing)
    prices[model["id"]] = pricing[model["pricing"]]

    secrets = [os.environ[k] for k in SECRET_ENV if os.environ.get(k)]
    if not secrets:
        raise SystemExit("ANTHROPIC_API_KEY is not set.")

    harnesses = [only_harness] if only_harness else meta["harnesses"]
    tasks = [only_task] if only_task else meta["tasks"]
    n = repeats or meta.get("repeats", 1)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    out_dir = ROOT / "results" / f"{meta['name']}-{stamp}"
    out_dir.mkdir(parents=True)
    shutil.copy(exp_path, out_dir / "experiment.toml")
    (out_dir / "pricing.json").write_text(json.dumps(pricing, indent=2))

    cooldown = meta.get("cooldown_s", 0)
    first = True
    for r in range(n):
        for task_id in tasks:
            task = load_task(task_id)
            for h in harnesses:
                if not first and cooldown:
                    time.sleep(cooldown)  # let prompt caches expire for cold-cache runs
                first = False
                print(f"[hev] {h} / {task_id} / repeat {r} ...", flush=True)
                res = run_one(exp, h, task, r, out_dir, prices, model, secrets)
                print(f"[hev]   success={res['success']} cost=${res['usage']['cost_usd']['total']:.4f} "
                      f"calls={res['usage']['inference_calls']} wall={res['wall_clock_s']}s", flush=True)
    return out_dir
