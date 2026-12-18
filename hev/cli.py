"""hev: coding-harness evaluator.

  python -m hev run config/experiments/baseline.toml [--harness pi] [--task ID] [--repeats N]
  python -m hev report [results/<dir>]      # all experiments if omitted
  python -m hev show [results/<dir>]
  python -m hev index
  python -m hev work ~/path/to/project "task description" [--type bug] [--harness pi]
  python -m hev versions config/experiments/baseline.toml
"""

from __future__ import annotations

import argparse
from pathlib import Path

from . import report, runner
from .adapters import load_adapter


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(prog="hev")
    sub = p.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run", help="run an experiment and write a report")
    r.add_argument("experiment", type=Path)
    r.add_argument("--harness")
    r.add_argument("--task")
    r.add_argument("--repeats", type=int)
    rp = sub.add_parser("report", help="rebuild reports for a results directory (all of them if omitted)")
    rp.add_argument("results_dir", type=Path, nargs="?")
    v = sub.add_parser("versions", help="print installed harness versions")
    v.add_argument("experiment", type=Path)
    s = sub.add_parser("show", help="print a results summary (latest experiment by default)")
    s.add_argument("results_dir", type=Path, nargs="?")
    sub.add_parser("index", help="rebuild results/index.json for the dashboard")
    wk = sub.add_parser("work", help="do a real task on a project through the next harness in rotation")
    wk.add_argument("project", type=Path, nargs="?", help="path inside a git repository")
    wk.add_argument("task", nargs="?", help="short description of the task")
    wk.add_argument("--finish", type=Path, metavar="RUN_DIR",
                    help="record a session that stopped part way (its worktree was kept)")
    wk.add_argument("--harness", help="use this harness instead of the next in rotation")
    wk.add_argument("--type", default="other", choices=["feature", "bug", "refactor", "other"])
    wk.add_argument("--test", help="test command to run afterwards (overrides config)")
    wk.add_argument("--config", type=Path, default=runner.ROOT / "config" / "work.toml")
    args = p.parse_args(argv)
    results_root = runner.ROOT / "results"

    if args.cmd == "run":
        out = runner.run_experiment(args.experiment, args.harness, args.task, args.repeats)
        print(f"[hev] report: {report.build(out)}")
    elif args.cmd == "report":
        if args.results_dir:
            print(report.build(args.results_dir))
        else:
            for out in report.build_all(results_root):
                print(out)
    elif args.cmd == "show":
        print(report.show(args.results_dir or report.latest_results_dir(results_root)))
    elif args.cmd == "work":
        from .work import finish_work, run_work
        if args.finish:
            target = args.finish
            go = lambda: finish_work(args.finish, args.config, args.type, args.test)
        elif args.project and args.task:
            target = None
            go = lambda: run_work(args.project.expanduser().resolve(), args.task, args.harness, args.type,
                                  args.test, args.config)
        else:
            p.error("work needs a project and a task, or --finish RUN_DIR")
        try:
            run_dir = go()
        except (KeyboardInterrupt, Exception) as e:
            if target is not None and (Path(target) / "workspace").exists():
                print(f"\n[hev] Not recorded ({type(e).__name__}). The worktree is kept; run --finish again.")
            raise SystemExit(1) if isinstance(e, KeyboardInterrupt) else e
        print(f"[hev] recorded: {run_dir}")
    elif args.cmd == "index":
        print(report.write_index(results_root))
    elif args.cmd == "versions":
        exp = runner.load_toml(args.experiment)
        for h in exp["experiment"]["harnesses"]:
            a = load_adapter(h, exp.get("harness", {}).get(h, {}), runner.ROOT / "plugins")
            print(f"{h}: {a.version()}")


if __name__ == "__main__":
    main()
