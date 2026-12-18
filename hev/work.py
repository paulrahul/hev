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

If hev stops after the harness started (an error, Ctrl-C at the wrong moment),
the worktree is kept and `hev work --finish <run dir>` does steps 4-6 later.
The rotation only moves on once a session is recorded.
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
from .insights import label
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
    return f"{datetime.now().strftime('%Y%m%d-%H%M%S')}-{s or 'task'}"


def _ask(question: str) -> bool | None:
    """y/n question. Ctrl-C or Ctrl-D skips it and returns None."""
    while True:
        try:
            a = input(f"{question} [y/n] ").strip().lower()
        except (KeyboardInterrupt, EOFError):
            print(" (skipped)")
            return None
        if a in ("y", "yes"):
            return True
        if a in ("n", "no"):
            return False


def _note() -> str:
    try:
        return input("Note (optional): ").strip()
    except (KeyboardInterrupt, EOFError):
        print(" (skipped)")
        return ""


def _pick_harness(harnesses: list[str], requested: str | None) -> tuple[str, bool]:
    """Returns (harness, from_rotation). Does not advance the rotation: _advance_rotation does,
    once a session is recorded, so failed starts don't skip a harness."""
    if requested:
        return requested, False
    state = json.loads(STATE_FILE.read_text()) if STATE_FILE.exists() else {"counter": 0}
    return harnesses[state["counter"] % len(harnesses)], True


def _advance_rotation() -> None:
    state = json.loads(STATE_FILE.read_text()) if STATE_FILE.exists() else {"counter": 0}
    state["counter"] += 1
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(state))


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


def _secrets() -> list[str]:
    secrets = [os.environ[k] for k in SECRET_ENV if os.environ.get(k)]
    if not secrets:
        raise SystemExit("ANTHROPIC_API_KEY is not set.")
    return secrets


def _prices(model: dict) -> dict:
    pricing = load_toml(ROOT / "config" / "pricing.toml")
    prices = index_prices(pricing)
    prices[model["id"]] = pricing[model["pricing"]]
    return prices


def _discard(root: Path, worktree: Path, branch: str, run_dir: Path) -> None:
    """Undo a start that failed before the harness ran: nothing in it is the harness's work."""
    _git(root, "worktree", "remove", "--force", str(worktree), check=False)
    _git(root, "branch", "-D", branch, check=False)
    shutil.rmtree(run_dir, ignore_errors=True)


def _next_harness(harnesses: list[str], current: str) -> str | None:
    if current not in harnesses:
        return harnesses[0] if harnesses else None
    nxt = harnesses[(harnesses.index(current) + 1) % len(harnesses)]
    return None if nxt == current else nxt


def _switch_text(current: str, nxt: str) -> dict:
    cur, n = label(current), label(nxt)
    return {
        "question": f"Switch to {n} for the rest of this task?",
        "pros": [f"{n} builds on {cur}'s changes, so you get a second harness on the same task",
                 "Each session is recorded separately, so you can compare the two harnesses"],
        "cons": [f"{n} won't see this conversation; it re-reads the code (more input tokens)",
                 "Switching mid-task makes the two runs harder to compare"],
        "options": [f"Keep going with {cur}", f"Switch to {n}", "Keep going, and don't ask again this session"],
    }


def _status_fn(run_dir: Path, worktree: Path, base_ref: callable, model: dict, current: str, nxt: str | None,
               excludes: list[str]):
    prices = _prices(model)

    def status() -> dict:
        usage = summarize(load_proxy_log(run_dir / "proxy.jsonl"), prices, model["pricing"])
        ex = [f":(exclude){e}" for e in excludes]
        files = set(_git(worktree, "diff", "--name-only", base_ref(), "--", ".", *ex, check=False).stdout.split())
        files |= set(_git(worktree, "ls-files", "--others", "--exclude-standard", "--", ".", *ex,
                          check=False).stdout.split())
        out = {"summary": f"So far: ${usage['cost_usd']['total']:.2f}, {usage['inference_calls']} API calls, "
                          f"{len(files)} file{'s' if len(files) != 1 else ''} changed.",
               "current": label(current), "next": label(nxt) if nxt else None}
        if nxt:
            out.update(_switch_text(current, nxt))
        return out
    return status


def _ask_switch_on_exit(current: str, nxt: str, status: dict) -> bool:
    t = _switch_text(current, nxt)
    print(f"\n[hev] {status.get('summary', '')}\n{t['question']}")
    for x in t["pros"]:
        print(f"  + {x}")
    for x in t["cons"]:
        print(f"  - {x}")
    return bool(_ask(f"Switch to {label(nxt)}?"))


def run_work(project: Path, task: str, harness: str | None, task_type: str, test_cmd: str | None,
             config_path: Path, continues: str | None = None) -> Path:
    if not sys.stdin.isatty():
        raise SystemExit("hev work needs an interactive terminal.")
    secrets = _secrets()

    cfg = load_toml(config_path)
    w = cfg["work"]
    top = subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=project, capture_output=True, text=True)
    if top.returncode != 0:
        raise SystemExit(f"{project} is not inside a git repository.")
    root = Path(top.stdout.strip())
    _check_project(root)
    proj_cfg = cfg.get("projects", {}).get(root.name, {})

    harness, from_rotation = _pick_harness(w["harnesses"], harness)
    opts = cfg.get("harness", {}).get(harness, {})
    adapter = load_adapter(harness, opts, ROOT / "plugins")
    if not adapter.supports_interactive:
        raise SystemExit(f"The {harness} adapter has no interactive mode yet.")
    model = load_toml(ROOT / "config" / "models.toml")[w["model"]]
    nxt = _next_harness(w["harnesses"], harness)
    ask = bool(w.get("ask_after_response", True)) and nxt is not None
    requested_test = test_cmd

    slug = _slug(task)
    branch = f"hev/{slug}"
    run_dir = ROOT / "results" / f"work-{root.name}" / f"{harness}__{slug}"
    run_dir.mkdir(parents=True)
    worktree = run_dir / "workspace"
    session = {"project": str(root), "task": task, "type": task_type, "harness": harness,
               "from_rotation": from_rotation, "model_key": w["model"], "branch": branch,
               "start_commit": _git(root, "rev-parse", "HEAD").stdout.strip(),
               "test_command": test_cmd or proj_cfg.get("test_command"), "continues": continues,
               "next_harness": nxt}

    harness_started = False
    try:
        _git(root, "worktree", "add", "-q", "-b", branch, str(worktree), "HEAD")
        carried = _carry_uncommitted(root, worktree)
        if carried:
            _commit(worktree, "hev: uncommitted edits at start")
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
        session.update(base=_git(worktree, "rev-parse", "HEAD").stdout.strip(), carried_over=carried,
                       copied=copied, started_at=datetime.now(timezone.utc).isoformat())
        (run_dir / "session.json").write_text(json.dumps(session, indent=2))

        proxy = RecordingProxy(run_dir / "proxy.jsonl", upstream=model.get("upstream", "https://api.anthropic.com"),
                               first_request_path=run_dir / "first_request.json").start()
        decision_file = run_dir / "decision"
        proxy.status_fn = _status_fn(run_dir, worktree, lambda: session["base"], model, harness, nxt,
                                     session["copied"] + adapter.workspace_excludes)
        ctx = RunContext(run_dir=run_dir, workspace=worktree, proxy_base_url=proxy.base_url, model=model,
                         harness_options=opts, timeout_s=0, secrets=secrets,
                         extra_env={"HEV_ASK": "1" if ask else "0",
                                    "HEV_STATUS_URL": f"{proxy.base_url}/__hev/status",
                                    "HEV_DECISION_FILE": str(decision_file)})
        try:
            adapter.prepare(ctx)
            print(f"\n[hev] {harness} on {root.name}, branch {branch}"
                  + (f" (carried over: {', '.join(carried)})" if carried else ""))
            print("[hev] Your working copy is untouched. Exit the harness when you're done.\n")
            time.sleep(1)
            harness_started = True
            result = adapter.interactive(ctx)
            decision = decision_file.read_text().strip() if decision_file.exists() else ""
            if decision != "switch" and ask and decision != "stop-asking":
                decision = "switch" if _ask_switch_on_exit(harness, nxt, proxy.status_fn()) else "stay"
        finally:
            proxy.stop()
        session["duration_s"] = round(result.duration_s, 2)
        session["decision"] = decision
        (run_dir / "session.json").write_text(json.dumps(session, indent=2))
    except BaseException:
        if harness_started:
            print(f"\n[hev] Stopped after the harness started. Its work is kept in {worktree}.\n"
                  f"[hev] Finish recording it with: python3 -m hev work --finish {run_dir}")
        else:
            _discard(root, worktree, branch, run_dir)
            print("\n[hev] Stopped before the harness started; nothing was kept.")
        raise
    finish_work(run_dir, config_path)
    if session["decision"] != "switch":
        return run_dir
    print(f"\n[hev] Switching to {label(nxt)} for the rest of \"{task}\".")
    # A rotation-picked harness already moved the rotation on to nxt; otherwise name it.
    return run_work(root, task, None if from_rotation else nxt, task_type, requested_test, config_path,
                    continues=run_dir.name)


def _infer_session(run_dir: Path, task_type: str, cfg: dict) -> dict:
    """Rebuild session.json for a run that stopped before hev wrote one."""
    worktree = run_dir / "workspace"
    common = _git(worktree, "rev-parse", "--path-format=absolute", "--git-common-dir").stdout.strip()
    root = Path(common).parent
    branch = _git(worktree, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    carry = _git(worktree, "log", "--format=%H", "--grep=^hev: uncommitted edits at start$", "HEAD").stdout.split()
    if carry:
        base = carry[-1]
        start = _git(worktree, "rev-parse", f"{base}^").stdout.strip()
    else:
        start = base = _git(worktree, "merge-base", "HEAD", _git(root, "rev-parse", "HEAD").stdout.strip()).stdout.strip()
    harness, slug = run_dir.name.split("__", 1)
    task = re.sub(r"^\d{8}-\d{4,6}-", "", slug).replace("-", " ")
    proj_cfg = cfg.get("projects", {}).get(root.name, {})
    first = run_dir / "first_request.json"
    last = run_dir / "proxy.jsonl"
    started = datetime.fromtimestamp(first.stat().st_mtime, timezone.utc).isoformat() if first.exists() else None
    duration = round(last.stat().st_mtime - first.stat().st_mtime, 2) if first.exists() and last.exists() else None
    return {"project": str(root), "task": task, "type": task_type, "harness": harness, "from_rotation": True,
            "model_key": cfg["work"]["model"], "branch": branch, "start_commit": start, "base": base,
            "test_command": proj_cfg.get("test_command"),
            "carried_over": ["tracked edits"] if carry else [], "copied": [], "started_at": started,
            "duration_s": duration,
            "inferred": "session.json was missing; task name and time (first to last API call) are approximate"}


def finish_work(run_dir: Path, config_path: Path, task_type: str = "other", test_cmd: str | None = None) -> Path:
    """Steps 4-6: commit, test, ask, apply, record. Safe to run again if it stops part way."""
    run_dir = run_dir.expanduser().resolve()
    worktree = run_dir / "workspace"
    if (run_dir / "run.json").exists() and not worktree.exists():
        raise SystemExit(f"{run_dir.name} is already recorded.")
    if not worktree.exists():
        raise SystemExit(f"No worktree in {run_dir}; nothing to finish.")
    cfg = load_toml(config_path)
    sf = run_dir / "session.json"
    if sf.exists():
        session = json.loads(sf.read_text())
    else:
        session = _infer_session(run_dir, task_type, cfg)
        sf.write_text(json.dumps(session, indent=2))
    if test_cmd:
        session["test_command"] = test_cmd
    root, branch, base = Path(session["project"]), session["branch"], session["base"]
    harness = session["harness"]
    opts = cfg.get("harness", {}).get(harness, {})
    adapter = load_adapter(harness, opts, ROOT / "plugins")
    model = load_toml(ROOT / "config" / "models.toml")[session["model_key"]]
    ctx = RunContext(run_dir=run_dir, workspace=worktree, proxy_base_url="", model=model,
                     harness_options=opts, timeout_s=0, secrets=_secrets())

    native = adapter.collect_interactive(ctx)
    transcript = adapter.transcript(ctx)
    if transcript:
        (run_dir / "transcript.md").write_text(adapter.redact(transcript, ctx.secrets))

    _commit(worktree, f"hev: {session['task']} ({harness})",
            exclude=session.get("copied", []) + adapter.workspace_excludes)
    head = _git(worktree, "rev-parse", "HEAD").stdout.strip()
    # Some harnesses (Aider) commit as they go, so compare against the start, not hev's own commit.
    changed = bool(_git(worktree, "diff", "--name-only", base, head).stdout.strip())
    patch = _git(worktree, "diff", "--binary", base, head).stdout
    (run_dir / "changes.patch").write_text(patch)
    diff_stat = _git(worktree, "diff", "--stat", base, head).stdout.strip()

    tc = session.get("test_command")
    acceptance = {"command": tc, "exit_code": None, "tests_passed": None, "tests_total": None,
                  "pass_rate": None, "duration_s": None}
    if tc:
        print(f"\n[hev] tests: {tc} (Ctrl-C to skip)")
        t0 = time.time()
        try:
            t = subprocess.run(tc, shell=True, cwd=worktree, capture_output=True, text=True)
            out = t.stdout + t.stderr
            (run_dir / "acceptance.log").write_text(out)
            passed, total = parse_unittest(out)
            acceptance.update(exit_code=t.returncode, tests_passed=passed, tests_total=total,
                              pass_rate=round(passed / total, 4) if total else None,
                              duration_s=round(time.time() - t0, 2))
        except KeyboardInterrupt:
            print(" (tests skipped)")

    usage = summarize(load_proxy_log(run_dir / "proxy.jsonl"), _prices(model), model["pricing"])
    duration = session.get("duration_s")
    print("\n[hev] ---- session summary ----")
    print(f"  cost ${usage['cost_usd']['total']:.4f}, {usage['inference_calls']} API calls, "
          f"{native.tool_calls if native.tool_calls is not None else '?'} tool calls, "
          f"{'?' if duration is None else round(duration / 60, 1)} min")
    print(f"  changes: {diff_stat.splitlines()[-1].strip() if diff_stat else 'none'}")
    if acceptance["exit_code"] is not None:
        print(f"  tests: {'passed' if acceptance['exit_code'] == 0 else 'FAILED'} (exit {acceptance['exit_code']})")
    if transcript:
        print(f"  transcript: {run_dir / 'transcript.md'}")

    success = _ask("Did the harness complete the task?")
    switching = session.get("decision") == "switch" and session.get("next_harness")
    hint = (f" ({label(session['next_harness'])} starts from your working copy, so yes builds on them)"
            if switching else "")
    keep = bool(changed and _ask(f"Apply these changes to your project?{hint}"))
    note = _note()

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

    out_dir = run_dir.parent
    result = {
        "run_id": run_dir.name, "experiment": out_dir.name, "harness": harness,
        "harness_version": adapter.version(),
        "adapter": type(adapter).__module__ + ":" + type(adapter).__name__,
        "task": root.name, "scenario": session["type"], "repeat": 0,
        "repo_commit": session["start_commit"], "model": {k: v for k, v in model.items() if k != "upstream"},
        "harness_options": opts, "started_at": session.get("started_at"), "wall_clock_s": duration,
        "turns": [], "timed_out": False, "success": success,
        "acceptance": acceptance, "diff_stat": diff_stat,
        "usage": usage, "native": asdict(native),
        "work": {"project": str(root), "task": session["task"], "type": session["type"], "branch": branch,
                 "carried_over": session.get("carried_over", []), "changed": changed, "kept": keep,
                 "applied": applied, "apply_error": apply_error, "note": note or None,
                 "transcript": "transcript.md" if transcript else None,
                 "continues": session.get("continues"),
                 "switched_to": session["next_harness"] if switching else None,
                 **({"inferred": session["inferred"]} if session.get("inferred") else {})},
        "env": {"python": sys.version.split()[0]},
    }
    (run_dir / "run.json").write_text(json.dumps(result, indent=2))

    _git(root, "worktree", "remove", "--force", str(worktree), check=False)
    if changed:
        print(f"[hev] Branch {branch} kept in {root}; delete it with: git -C {root} branch -D {branch}")
    else:
        _git(root, "branch", "-D", branch, check=False)
    if session.get("from_rotation"):
        _advance_rotation()
    report.build(out_dir)
    return run_dir
