# Why hev

Status: work in progress.

AI coding agents (Aider, OpenCode, Pi and others) can use the same model and still
cost very different amounts for the same work. Each one builds its own prompt,
re-sends history in its own way and uses prompt caching differently. Their
own cost reports don't use the same definitions, so you can't compare them directly.

hev measures them all the same way. Each agent's API calls go through a local
proxy that records the usage numbers and prices them with one table. Hidden
acceptance tests then check whether the work is actually done.

## What it answers

- What does a finished task cost, per agent?
- Where does the money go: new prompt content, re-sent conversation or output?
- How much does prompt caching save?
- How long does each agent take, and does the result pass the tests?

## A first look

![Cost and time per agent](docs/dashboard.png)

From one real session on this repo, with the work split between Pi, Aider and OpenCode,
all on Claude Sonnet 5.5:

- All three finished their part, and the tests passed.
- Pi was cheapest ($0.11) and fastest (41 s). OpenCode cost about 2.4x as much,
  mostly from new prompt content. Aider was the slowest (about 9 min).
- Caching made the biggest difference: it cut input cost by 73% for Pi, 60% for
  OpenCode and 0% for Aider.

Each agent did a different slice of the work, with one run each, so treat these
numbers as a demo of what hev shows, not a benchmark. Like-for-like comparisons
use `hev run` on the fixed tasks in `tasks/` with repeated runs.

## Next

- More agents (e.g. Claude Code) and more benchmark tasks
- Exact token split of the initial prompt
- Attributing compaction calls separately
