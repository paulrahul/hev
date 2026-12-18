"""Adapter for Aider, verified against aider 0.86.2 (CLI help and source) with a
local fake Anthropic server.

- Model: aider 0.86.2 has no settings for claude-sonnet-5-5, and Sonnet 5.5
  rejects a non-default temperature. hev writes a model-settings file that
  copies aider's own claude-sonnet-4-5 entry (diff edit format, repo map,
  prompt caching) with `use_temperature: false`, effort in
  `extra_params.output_config`, and claude-haiku-5-5 as the weak model
  (commit messages, chat summaries). Override with [harness.aider] options.
- Proxy: ANTHROPIC_API_BASE (read by LiteLLM).
- Isolation: explicit --config and --env-file (empty), so neither
  ~/.aider.conf.yml nor the project's .env is loaded; history files go to
  the run dir; --no-gitignore so the project's .gitignore is not edited.
- Telemetry: --analytics-log JSONL. `message_send` events carry aider's own
  token estimate and cost. Aider has no tool calls (it edits via text
  blocks), and chat-history summarisation emits no event: both unknown.
- Multi-turn benchmarks: one process per turn, --restore-chat-history.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

from .base import Adapter, NativeTelemetry, RunContext, TurnResult

ROOT = Path(__file__).resolve().parents[2]


def _default_bin() -> str:
    local = ROOT / ".venv" / "bin" / "aider"
    return str(local) if local.exists() else (shutil.which("aider") or "aider")


def _model_settings(model_id: str, effort: str | None, weak_id: str) -> str:
    extra = ["    max_tokens: 64000"]
    if effort:
        extra += ["    output_config:", f"      effort: {effort}"]
    return "\n".join([
        f"- name: anthropic/{model_id}",
        "  edit_format: diff",
        f"  weak_model_name: anthropic/{weak_id}",
        "  use_repo_map: true",
        "  examples_as_sys_msg: false",
        "  use_temperature: false",
        "  cache_control: true",
        "  extra_params:", *extra,
        f"  editor_model_name: anthropic/{model_id}",
        "  editor_edit_format: editor-diff",
        f"- name: anthropic/{weak_id}",
        "  edit_format: diff",
        f"  weak_model_name: anthropic/{weak_id}",
        "  use_temperature: false",
        "  cache_control: true",
        "  extra_params:",
        "    max_tokens: 32000",
        "",
    ])


class AiderAdapter(Adapter):
    name = "aider"
    supports_interactive = True
    workspace_excludes = [".aider*"]

    def __init__(self, options: dict | None = None):
        self.options = options or {}
        self.bin = self.options.get("bin") or _default_bin()

    def version(self) -> str:
        out = subprocess.run([self.bin, "--version"], capture_output=True, text=True, timeout=60)
        return (out.stdout.strip() or out.stderr.strip()).replace("aider ", "")

    def _dir(self, ctx: RunContext) -> Path:
        return ctx.run_dir / "aider"

    def prepare(self, ctx: RunContext) -> None:
        d = self._dir(ctx)
        d.mkdir(parents=True, exist_ok=True)
        weak = self.options.get("weak_model", "claude-haiku-5-5")
        settings = self.options.get("model_settings_file")
        if settings:
            shutil.copy(settings, d / "model.settings.yml")
        else:
            (d / "model.settings.yml").write_text(_model_settings(ctx.model["id"], ctx.model.get("effort"), weak))
        (d / "aider.conf.yml").write_text("analytics: false\n")
        (d / "empty.env").write_text("")

    def _args(self, ctx: RunContext) -> list[str]:
        d = self._dir(ctx)
        return [
            self.bin,
            "--config", str(d / "aider.conf.yml"), "--env-file", str(d / "empty.env"),
            "--model", f"anthropic/{ctx.model['id']}", "--model-settings-file", str(d / "model.settings.yml"),
            "--analytics-log", str(d / "analytics.jsonl"), "--no-analytics",
            "--no-check-update", "--no-show-release-notes", "--no-gitignore", "--no-show-model-warnings",
            "--chat-history-file", str(d / "chat.history.md"),
            "--input-history-file", str(d / "input.history"),
            "--llm-history-file", str(d / "llm.history"),
        ] + list(self.options.get("extra_args", []))

    def _env(self, ctx: RunContext) -> dict:
        env = dict(os.environ)
        env["ANTHROPIC_API_BASE"] = ctx.proxy_base_url
        env.pop("ANTHROPIC_BASE_URL", None)
        env.update(ctx.extra_env)
        return env

    def run_turn(self, ctx: RunContext, prompt: str, turn_index: int) -> TurnResult:
        argv = self._args(ctx) + ["--yes-always", "--no-pretty"]
        if turn_index > 0:
            argv.append("--restore-chat-history")
        argv += ["--message", prompt]
        return self.run_process(ctx, argv, self._env(ctx), log_prefix=f"turn-{turn_index}")

    def interactive(self, ctx: RunContext) -> TurnResult:
        return self.run_attached(ctx, self._args(ctx), self._env(ctx))

    def transcript(self, ctx: RunContext) -> str | None:
        f = ctx.run_dir / "aider" / "chat.history.md"
        return f.read_text(errors="replace") if f.exists() else None

    def collect(self, ctx: RunContext) -> NativeTelemetry:
        tel = NativeTelemetry(tool_calls=None, compactions=None, retries=None, assistant_messages=0)
        log = self._dir(ctx) / "analytics.jsonl"
        usage = {"prompt_tokens": 0, "completion_tokens": 0}
        cost, errors = 0.0, 0
        if log.exists():
            for line in log.read_text().splitlines():
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                p = ev.get("properties", {})
                if ev.get("event") == "message_send":
                    tel.assistant_messages += 1
                    usage["prompt_tokens"] += p.get("prompt_tokens") or 0
                    usage["completion_tokens"] += p.get("completion_tokens") or 0
                    cost += p.get("cost") or 0
                elif ev.get("event") == "message_send_exception":
                    errors += 1
        if tel.assistant_messages:
            tel.native_usage = usage
            tel.native_cost_usd = cost
        else:
            tel.notes.append("no message_send events in aider analytics log")
        if errors:
            tel.notes.append(f"{errors} message_send_exception event(s)")
        tel.notes += [
            "aider edits through text blocks, not tool calls: tool calls not applicable",
            "chat-history summaries (weak model) are in proxy totals; no compaction event exists",
            "aider's native tokens and cost are its own estimates (LiteLLM prices), not API-reported",
        ]
        return tel

    collect_interactive = collect
