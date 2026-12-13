"""hev work: do a real task on a real project through a harness, and measure it.

  1. Pick a harness (rotation across [work].harnesses, or --harness).
  2. Create a git worktree of the project at HEAD on branch hev/<slug>,
     carrying over uncommitted edits and untracked files, so the harness
     never touches the user's working copy.
  3. Open the harness's own interactive UI there, behind the recording proxy.
  4. On exit: commit the harness's changes to the branch, run the project's
     test command, ask whether it succeeded and whether to keep the changes.
  5. Keep: apply the changes to the working copy as uncommitted edits
     (checked first; never overwrites). The branch is kept either way.
  6. Remove the worktree and write run.json like any benchmark run.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path

from . import report
from .adapters import load_adapter
from .adapters.base import RunContext
from .metrics import load_proxy_log, summarize
from .pricing import index_prices
from .proxy import RecordingProxy
from .runner import GIT_ENV, ROOT, SECRET_ENV, load_toml, parse_unittest

STATE_FILE = ROOT / "results" / "work-state.json"


def _git(cwd: Path, *args: str, input: str | None = None, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=cwd, input=input, capture_output=True, text=True, check=check,
                          env={**os.environ, **GIT_ENV})


def _commit(cwd: Path, message: str, exclude: list[str] = ()) -> bool:
    """Commit everything in cwd except `exclude` paths. Skips the project's hooks and signing.
    Returns False if nothing changed."""
    _git(cwd, "add", "-A", "--", ".", *[f":(exclude){p}" for p in exclude])
    if not _git(cwd, "diff", "--cached", "--name-only").stdout.strip():
        return False
    _git(cwd, "-c", "commit.gpgsign=false", "commit", "-q", "--no-verify", "-m", message)
    return True


def _slug(text: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:40].strip("-")
    return f"{datetime.now().strftime('%Y%m%d-%H%M')}-{s or 'task'}"


def _ask(question: str) -> bool:
    while True:
        a = input(f"{question} [y/n] ").strip().lower()
        if a in ("y", "yes"):
            return True
        if a in ("n", "no"):
            return False


def _pick_harness(harnesses: list[str], requested: str | None) -> str:
    if requested:
        return requested
    state = json.loads(STATE_FILE.read_text()) if STATE_FILE.exists() else {"counter": 0}
    choice = harnesses[state["counter"] % len(harnesses)]
    state["counter"] += 1
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(state))
    return choice


def _carry_uncommitted(root: Path, worktree: Path) -> list[str]:
    """Copy tracked edits and untracked (non-ignored) files from the working copy into the worktree."""
    carried = []
    diff = _git(root, "diff", "HEAD", "--binary").stdout
    if diff.strip():
        _git(worktree, "apply", "--binary", "--whitespace=nowarn", input=diff)
        carried.append("tracked edits")
    untracked = [p for p in _git(root, "ls-files", "--others", "--exclude-standard", "-z").stdout.split("\0") if p]
    for rel in untracked:
        dest = worktree / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(root / rel, dest)
    if untracked:
        carried.append(f"{len(untracked)} untracked file(s)")
    return carried


MAX_UNTRACKED = 200


def _check_project(root: Path) -> None:
    """Stop before creating anything if the project can't be worked on cleanly."""
    if _git(root, "rev-parse", "--verify", "-q", "HEAD", check=False).returncode != 0:
        raise SystemExit(f"{root} has no commits yet. hev work starts from your latest commit, "
                         "so make a first commit and run it again.")
    untracked = [p for p in _git(root, "ls-files", "--others", "--exclude-standard", "-z").stdout.split("\0") if p]
    if len(untracked) > MAX_UNTRACKED:
        top: dict[str, int] = {}
        for rel in untracked:
            key = rel.split("/", 1)[0] + ("/" if "/" in rel else "")
            top[key] = top.get(key, 0) + 1
        lines = "\n".join(f"  {n:>6}  {name}" for name, n in sorted(top.items(), key=lambda kv: -kv[1])[:10])
        raise SystemExit(
            f"{root} has {len(untracked)} untracked files, and hev work copies them all into the worktree.\n"
            f"Largest untracked folders:\n{lines}\n"
            "Add the ones you don't need to .gitignore (or commit them), then run it again.")


def run_work(project: Path, task: str, harness: str | None, task_type: str, test_cmd: str | None,
             config_path: Path) -> Path:
    if not sys.stdin.isatty():
        raise SystemExit("hev work needs an interactive terminal.")
    secrets = [os.environ[k] for k in SECRET_ENV if os.environ.get(k)]
    if not secrets:
        raise SystemExit("ANTHROPIC_API_KEY is not set.")

    cfg = load_toml(config_path)
    w = cfg["work"]
    top = subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=project, capture_output=True, text=True)
    if top.returncode != 0:
        raise SystemExit(f"{project} is not inside a git repository.")
    root = Path(top.stdout.strip())
    _check_project(root)
    proj_cfg = cfg.get("projects", {}).get(root.name, {})
    test_cmd = test_cmd or proj_cfg.get("test_command")

    harness = _pick_harness(w["harnesses"], harness)
    opts = cfg.get("harness", {}).get(harness, {})
    adapter = load_adapter(harness, opts, ROOT / "plugins")
    if not adapter.supports_interactive:
        raise SystemExit(f"The {harness} adapter has no interactive mode yet.")
    model = load_toml(ROOT / "config" / "models.toml")[w["model"]]
    pricing = load_toml(ROOT / "config" / "pricing.toml")
    prices = index_prices(pricing)
    prices[model["id"]] = pricing[model["pricing"]]

    slug = _slug(task)
    branch = f"hev/{slug}"
    out_dir = ROOT / "results" / f"work-{root.name}"
    run_dir = out_dir / f"{harness}__{slug}"
    run_dir.mkdir(parents=True)
    worktree = run_dir / "workspace"
    start_commit = _git(root, "rev-parse", "HEAD").stdout.strip()
    _git(root, "worktree", "add", "-q", "-b", branch, str(worktree), "HEAD")

    done = False
    try:
        carried = _carry_uncommitted(root, worktree)
        if carried:
            _commit(worktree, "hev: uncommitted edits at start")
        base = _git(worktree, "rev-parse", "HEAD").stdout.strip()
        copied = []  # e.g. a gitignored .env the tests need; never committed or applied back
        for pattern in proj_cfg.get("copy_files", []):
            for src in root.glob(pattern):
                if src.is_file():
                    rel = str(src.relative_to(root))
                    dest = worktree / rel
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(src, dest)
                    copied.append(rel)
        if proj_cfg.get("setup_command"):
            print(f"[hev] setup: {proj_cfg['setup_command']}")
            s = subprocess.run(proj_cfg["setup_command"], shell=True, cwd=worktree, capture_output=True, text=True)
            (run_dir / "setup.log").write_text(s.stdout + s.stderr)
            if s.returncode != 0 and not _ask("Setup failed (see setup.log). Continue anyway?"):
                raise SystemExit("Stopped.")

        proxy = RecordingProxy(run_dir / "proxy.jsonl", upstream=model.get("upstream", "https://api.anthropic.com"),
                               first_request_path=run_dir / "first_request.json").start()
        ctx = RunContext(run_dir=run_dir, workspace=worktree, proxy_base_url=proxy.base_url, model=model,
                         harness_options=opts, timeout_s=0, secrets=secrets)
        started = datetime.now(timezone.utc).isoformat()
        try:
            adapter.prepare(ctx)
            print(f"\n[hev] {harness} on {root.name}, branch {branch}"
                  + (f" (carried over: {', '.join(carried)})" if carried else ""))
            print("[hev] Your working copy is untouched. Exit the harness when you're done.\n")
            time.sleep(1)
            session = adapter.interactive(ctx)
            native = adapter.collect_interactive(ctx)
        finally:
            proxy.stop()

        changed = _commit(worktree, f"hev: {task} ({harness})", exclude=copied + adapter.workspace_excludes)
        head = _git(worktree, "rev-parse", "HEAD").stdout.strip()
        patch = _git(worktree, "diff", "--binary", base, head).stdout
        (run_dir / "changes.patch").write_text(patch)
        diff_stat = _git(worktree, "diff", "--stat", base, head).stdout.strip()

        if test_cmd:
            print(f"\n[hev] tests: {test_cmd}")
            t0 = time.time()
            t = subprocess.run(test_cmd, shell=True, cwd=worktree, capture_output=True, text=True)
            out = t.stdout + t.stderr
            (run_dir / "acceptance.log").write_text(out)
            passed, total = parse_unittest(out)
            acceptance = {"command": test_cmd, "exit_code": t.returncode, "tests_passed": passed,
                          "tests_total": total, "pass_rate": round(passed / total, 4) if total else None,
                          "duration_s": round(time.time() - t0, 2)}
        else:
            acceptance = {"command": None, "exit_code": None, "tests_passed": None, "tests_total": None,
                          "pass_rate": None, "duration_s": None}

        usage = summarize(load_proxy_log(run_dir / "proxy.jsonl"), prices, model["pricing"])
        print("\n[hev] ---- session summary ----")
        print(f"  cost ${usage['cost_usd']['total']:.4f}, {usage['inference_calls']} API calls, "
              f"{native.tool_calls if native.tool_calls is not None else '?'} tool calls, "
              f"{round(session.duration_s / 60, 1)} min")
        print(f"  changes: {diff_stat.splitlines()[-1].strip() if diff_stat else 'none'}")
        if test_cmd:
            print(f"  tests: {'passed' if acceptance['exit_code'] == 0 else 'FAILED'} (exit {acceptance['exit_code']})")

        success = _ask("Did the harness complete the task?")
        keep = changed and _ask("Apply these changes to your project?")
        note = input("Note (optional): ").strip()

        applied, apply_error = False, None
        if keep:
            check = _git(root, "apply", "--check", "--binary", input=patch, check=False)
            if check.returncode == 0:
                _git(root, "apply", "--binary", input=patch)
                applied = True
                print(f"[hev] Applied to {root} as uncommitted changes.")
            else:
                apply_error = check.stderr.strip()
                print(f"[hev] Could not apply cleanly, nothing was changed:\n{apply_error}\n"
                      f"[hev] The changes are on branch {branch}; merge or cherry-pick them yourself.")

        result = {
            "run_id": run_dir.name, "experiment": out_dir.name, "harness": harness,
            "harness_version": adapter.version(),
            "adapter": type(adapter).__module__ + ":" + type(adapter).__name__,
            "task": root.name, "scenario": task_type, "repeat": 0,
            "repo_commit": start_commit, "model": {k: v for k, v in model.items() if k != "upstream"},
            "harness_options": opts, "started_at": started, "wall_clock_s": round(session.duration_s, 2),
            "turns": [], "timed_out": False, "success": success,
            "acceptance": acceptance, "diff_stat": diff_stat,
            "usage": usage, "native": asdict(native),
            "work": {"project": str(root), "task": task, "type": task_type, "branch": branch,
                     "carried_over": carried, "changed": changed, "kept": keep, "applied": applied,
                     "apply_error": apply_error, "note": note or None},
            "env": {"python": sys.version.split()[0]},
        }
        (run_dir / "run.json").write_text(json.dumps(result, indent=2))
        done = True
    finally:
        if done:
            _git(root, "worktree", "remove", "--force", str(worktree), check=False)
        else:  # something went wrong: never delete the harness's work
            print(f"[hev] Stopped early. The worktree is left at {worktree} (branch {branch}).\n"
                  f"[hev] Remove it later with: git -C {root} worktree remove --force {worktree}")
    if changed:
        print(f"[hev] Branch {branch} kept in {root}; delete it with: git -C {root} branch -D {branch}")
    else:
        _git(root, "branch", "-D", branch, check=False)
    report.build(out_dir)
    return run_dir
