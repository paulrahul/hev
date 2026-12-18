"""Adapter for Pi (pi.dev), verified against pi 1.3.0 docs (docs/json.md, models.md,
session-format.md, environment-variables.md in the installed package).

- Isolation: PI_CODING_AGENT_DIR points at a per-run agent dir, so the user's
  ~/.pi/agent settings, auth, extensions and sessions are not used.
- Proxy: models.json overrides the built-in `anthropic` provider's baseUrl.
- Benchmark telemetry: `--mode json` JSONL events (tool_execution_end,
  compaction_end, auto_retry_start, assistant message_end with usage and cost).
- Interactive telemetry: the session JSONL file (toolResult messages,
  compaction entries, assistant and cache-warm usage).
- Multi-turn benchmarks: one process per turn; later turns use --continue
  against a per-run --session-dir.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

from .base import clip, Adapter, NativeTelemetry, RunContext, TurnResult

EFFORT_TO_THINKING = {"low": "low", "medium": "medium", "high": "high", "xhigh": "xhigh", "max": "max"}
USAGE_KEYS = ["input", "output", "cacheRead", "cacheWrite"]


def _jsonl(path):
    for line in path.read_text().split("\n"):
        line = line.strip()
        if line:
            try:
                yield json.loads(line)
            except ValueError:
                continue


class PiAdapter(Adapter):
    name = "pi"
    supports_interactive = True

    def __init__(self, options: dict | None = None):
        self.options = options or {}
        self.bin = shutil.which(self.options.get("bin", "pi")) or self.options.get("bin", "pi")

    def version(self) -> str:
        out = subprocess.run([self.bin, "--version"], capture_output=True, text=True, timeout=30)
        return out.stdout.strip() or out.stderr.strip()

    def _agent_dir(self, ctx: RunContext):
        return ctx.run_dir / "pi-agent"

    def _env(self, ctx: RunContext) -> dict:
        env = dict(os.environ)
        env["PI_CODING_AGENT_DIR"] = str(self._agent_dir(ctx))
        env["PI_OFFLINE"] = "1"
        env.update(ctx.extra_env)
        return env

    def _common_args(self, ctx: RunContext) -> list[str]:
        argv = ["--provider", "anthropic", "--model", ctx.model["id"],
                "--session-dir", str(ctx.run_dir / "pi-sessions"), "--offline"]
        effort = ctx.model.get("effort")
        if effort:
            argv += ["--thinking", EFFORT_TO_THINKING.get(effort, effort)]
        return argv + list(self.options.get("extra_args", []))

    def prepare(self, ctx: RunContext) -> None:
        agent_dir = self._agent_dir(ctx)
        agent_dir.mkdir(parents=True, exist_ok=True)
        models = {"providers": {"anthropic": {"baseUrl": ctx.proxy_base_url}}}
        (agent_dir / "models.json").write_text(json.dumps(models, indent=2))
        settings = {"defaultProvider": "anthropic", "defaultModel": ctx.model["id"]}
        settings.update(self.options.get("settings", {}))  # tuning hook: compaction etc.
        (agent_dir / "settings.json").write_text(json.dumps(settings, indent=2))

    def run_turn(self, ctx: RunContext, prompt: str, turn_index: int) -> TurnResult:
        argv = [self.bin, "--mode", "json", "-p"] + self._common_args(ctx)
        if turn_index > 0:
            argv.append("--continue")
        argv += ["--", prompt]
        return self.run_process(ctx, argv, self._env(ctx), log_prefix=f"turn-{turn_index}")

    def interactive(self, ctx: RunContext) -> TurnResult:
        ext = Path(__file__).resolve().parent.parent / "harness_ext" / "pi_hev.js"
        return self.run_attached(ctx, [self.bin, "--extension", str(ext)] + self._common_args(ctx), self._env(ctx))

    def transcript(self, ctx: RunContext) -> str | None:
        out = []
        for path in sorted((ctx.run_dir / "pi-sessions").rglob("*.jsonl")):
            for e in _jsonl(path):
                if e.get("type") == "compaction":
                    out.append("---\n*Context compacted.*\n")
                if e.get("type") != "message":
                    continue
                m = e.get("message") or {}
                role, content = m.get("role"), m.get("content")
                blocks = [{"type": "text", "text": content}] if isinstance(content, str) else (content or [])
                if role == "user":
                    text = "\n".join(b.get("text", "") for b in blocks if b.get("type") == "text").strip()
                    if text:
                        out.append(f"## You\n\n{text}\n")
                elif role == "assistant":
                    for b in blocks:
                        if b.get("type") == "text" and b.get("text", "").strip():
                            out.append(f"## Pi\n\n{b['text'].strip()}\n")
                        elif b.get("type") == "toolCall":
                            args = b.get("arguments") or {}
                            shown = args.get("command") or args.get("path") or json.dumps(args)[:300]
                            out.append(f"**{b.get('name', 'tool')}**: `{str(shown)[:300]}`\n")
                elif role == "toolResult":
                    text = "\n".join(b.get("text", "") for b in blocks if b.get("type") == "text")
                    if text.strip():
                        out.append(f"```\n{clip(text)}\n```\n")
        return "\n".join(out) if out else None

    def collect(self, ctx: RunContext) -> NativeTelemetry:
        tel = NativeTelemetry(tool_calls=0, tool_calls_by_name={}, compactions=0, retries=0,
                              assistant_messages=0)
        usage = dict.fromkeys(USAGE_KEYS, 0)
        cost, saw_usage = 0.0, False
        for path in sorted(ctx.run_dir.glob("turn-*.stdout")):
            for ev in _jsonl(path):
                t = ev.get("type")
                if t == "tool_execution_end":
                    tel.tool_calls += 1
                    n = ev.get("toolName", "?")
                    tel.tool_calls_by_name[n] = tel.tool_calls_by_name.get(n, 0) + 1
                elif t == "compaction_end" and ev.get("result"):
                    tel.compactions += 1
                elif t == "auto_retry_start":
                    tel.retries += 1
                elif t == "message_end" and (ev.get("message") or {}).get("role") == "assistant":
                    tel.assistant_messages += 1
                    u = ev["message"].get("usage") or {}
                    if u:
                        saw_usage = True
                        for k in USAGE_KEYS:
                            usage[k] += u.get(k) or 0
                        cost += ((u.get("cost") or {}).get("total")) or 0
        self._finish(tel, usage, cost, saw_usage)
        return tel

    def collect_interactive(self, ctx: RunContext) -> NativeTelemetry:
        # Retries are not recorded in the session file.
        tel = NativeTelemetry(tool_calls=0, tool_calls_by_name={}, compactions=0, retries=None,
                              assistant_messages=0)
        usage = dict.fromkeys(USAGE_KEYS, 0)
        cost, saw_usage = 0.0, False
        for path in sorted((ctx.run_dir / "pi-sessions").rglob("*.jsonl")):
            for entry in _jsonl(path):
                t = entry.get("type")
                msg = entry.get("message") or {}
                u = None
                if t == "compaction":
                    tel.compactions += 1
                elif t == "usage":  # e.g. cache warming requests
                    u = entry.get("usage")
                elif t == "message" and msg.get("role") == "toolResult":
                    tel.tool_calls += 1
                    n = msg.get("toolName", "?")
                    tel.tool_calls_by_name[n] = tel.tool_calls_by_name.get(n, 0) + 1
                elif t == "message" and msg.get("role") == "assistant":
                    tel.assistant_messages += 1
                    u = msg.get("usage")
                if u:
                    saw_usage = True
                    for k in USAGE_KEYS:
                        usage[k] += u.get(k) or 0
                    cost += ((u.get("cost") or {}).get("total")) or 0
        self._finish(tel, usage, cost, saw_usage)
        return tel

    @staticmethod
    def _finish(tel: NativeTelemetry, usage: dict, cost: float, saw_usage: bool) -> None:
        if saw_usage:
            tel.native_usage = usage
            tel.native_cost_usd = cost
        else:
            tel.notes.append("no assistant usage found in pi output")
        tel.notes.append("compaction LLM calls are included in proxy totals but not attributed to compaction")
