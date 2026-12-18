# hev: coding-harness evaluator

Measures token use, actual inference cost and correctness of AI coding
harnesses on identical tasks. Standard library only (Python 3.11+).

Work in progress. See [WRITEUP.md](WRITEUP.md) for why it exists and a first look at results.

## Run

```bash
export ANTHROPIC_API_KEY=...
python3 -m hev versions config/experiments/baseline.toml
python3 -m hev run config/experiments/baseline.toml
python3 -m hev report results/<dir>      # rebuild reports
```

## View results

```bash
python3 -m hev show                      # latest experiment, in the terminal
python3 -m hev show results/<dir>        # a specific one
```

Dashboard: serve the repo root and open `/dashboard/`.

```bash
npx serve .                              # then http://localhost:3000/dashboard/
```

It lists every experiment in `results/index.json` (written by `hev run` and
`hev report`; rebuild with `python3 -m hev index`). Each experiment opens with
an overview: a scoreboard and four charts (cost per successful task, where the
money went, time, what caching saved), each with a one-line takeaway. Hover a
`?` for a definition. Below that: tables by task, and per-run detail.

The takeaways come from `hev/insights.py` (fixed templates over the numbers,
no model call) and are also at the top of `report.md` and `hev show`.
`python3 -m hev report` with no argument rebuilds every experiment's reports.

## Real tasks on your projects

```bash
python3 -m hev work ~/path/to/project "add CSV export" --type feature
```

- Picks the next harness in `[work].harnesses` (config/work.toml), or `--harness`.
- Creates a git worktree of the project at HEAD on branch `hev/<date>-<task>`,
  carrying over your uncommitted edits and untracked files. Your working copy
  is not touched while the harness runs.
- Opens the harness's normal interactive UI there, behind the recording proxy.
- When you exit: commits the harness's changes to the branch, runs the
  project's test command, then asks whether it succeeded and whether to keep
  the changes.
- Keep: applies the changes to your working copy as uncommitted edits, after
  checking they apply cleanly. If they don't, nothing is changed and the
  branch is left for you to merge.
- The branch is kept unless there were no changes; the worktree is removed.
- Each session's conversation is saved as `transcript.md` (linked in the
  dashboard), since the harnesses' screens don't keep scroll history.

**Switching harness mid-task.** After each response, hev offers to hand the
rest of the task to the next harness, with the cost so far and the trade-offs:

- Pi: a dialog inside Pi (a hev extension). "Switch" closes Pi.
- OpenCode: a notice after each response; hev asks when you exit.
- Aider: no hooks, so hev asks when you exit.

Switching records this session, then starts the next harness on the same task
from your working copy (say yes to applying the changes to build on them).
"Don't ask again" lasts for the session; `ask_after_response = false` in
`config/work.toml` turns it off.

**If hev stops part way** after the harness started, the worktree is kept.
Record it with `python3 -m hev work --finish results/work-<project>/<run>`.
The rotation only moves on once a session is recorded.

Per-project `test_command`, `setup_command` (e.g. `npm ci`, since worktrees
have no `node_modules`) and `copy_files` (gitignored files such as `.env`)
go in `config/work.toml`. Runs appear in `hev show` and the dashboard as
experiment `work-<project>`.

## How it measures

- **Recording proxy** (`hev/proxy.py`): each run starts a local proxy; the
  harness's Anthropic base URL points at it. Every Messages call is forwarded
  unchanged and its usage (`input`, `cache_creation`, `cache_read`,
  `output`), request size breakdown and tool-use blocks are logged to
  `proxy.jsonl`. Same numbers for every harness, whatever hooks it has.
  Headers (API keys) are never written.
- **Native telemetry** (adapter `collect()`): tool calls, compactions,
  retries and the harness's own usage/cost, for cross-checking.
  Unobservable values are `null` (unknown), never 0.
- **Cost** (`hev/pricing.py`, `config/pricing.toml`): Anthropic's usage
  categories are disjoint, so each token is priced once. 5m and 1h cache
  writes are priced separately when the API reports the split.
- **Correctness**: hidden acceptance tests are copied into the workspace only
  after the harness finishes.

## Layout

| Path | Purpose |
|---|---|
| `config/models.toml` | Model id, effort, pricing key |
| `config/pricing.toml` | USD per MTok by category |
| `config/experiments/*.toml` | Harnesses, tasks, repeats, limits, per-harness options |
| `tasks/<id>/` | `task.toml` (turns, acceptance command), `repo/` snapshot, `acceptance/` hidden tests |
| `hev/adapters/` | Adapter interface and built-in adapters |
| `plugins/` | Extra adapters, loaded by `adapter = "module:Class"` |
| `dashboard/index.html` | Static results viewer (reads `results/`) |
| `results/<experiment>-<time>/` | One folder per run plus `runs.csv`, `summary.{csv,json}`, `report.md` |

Each run folder keeps `run.json` (config, versions, metrics), `proxy.jsonl`,
`first_request.json` (initial prompt), harness stdout/stderr, `changes.patch`
and `acceptance.log`.

## Known gaps (milestone 1)

- Adapters: Pi (`pi` on PATH), Aider and OpenCode (from `.venv/`, see
  requirements.txt). Each adapter's docstring lists how it was verified and
  what it cannot observe.
- Aider 0.86.2 has no settings for Sonnet 5.5; hev generates them from
  aider's Sonnet 4.5 entry (see `hev/adapters/aider.py`). Aider has no tool
  calls and no compaction event, so those are `unknown`.
- OpenCode 1.19.6 uses the older `provider`/`permission` config schema.
  Benchmarks run it with `--auto` (approve permissions), matching Aider's
  `--yes-always` and Pi, which doesn't ask. Its compaction detection has not
  been seen in a real run yet.
- Thinking tokens are inside `output_tokens`; Anthropic doesn't report them separately.
- Compaction calls are counted in totals but not yet attributed to compaction.
- Initial prompt overhead is the whole first request (system + tools + first
  message), with char-level split; an exact token split via `count_tokens` is
  a later step.
- Prompt caches are shared across runs on the same key; set `cooldown_s = 360`
  for cold-cache runs. The first call's cache-read tokens are recorded either way.
