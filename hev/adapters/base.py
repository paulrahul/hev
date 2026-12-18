"""Common harness-adapter interface.

An adapter knows how to configure one harness for a run, send it one user
turn, and translate whatever native telemetry it emits into NativeTelemetry.
It never computes cost or correctness: the runner does that from the proxy
log and the task's acceptance checks, so all harnesses are measured the same
way.

Values a harness does not expose must stay None (unknown), never 0.
"""

from __future__ import annotations

import os
import signal
import subprocess
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class RunContext:
    run_dir: Path            # per-run output dir (logs, harness config)
    workspace: Path          # isolated copy of the task repo
    proxy_base_url: str      # point the harness's Anthropic base URL here
    model: dict              # [models.<name>] table from models.toml
    harness_options: dict    # [harness.<name>] table from the experiment config
    timeout_s: int
    secrets: list[str] = field(default_factory=list)  # values to redact from logs
    extra_env: dict = field(default_factory=dict)      # set by hev work for its harness extensions


@dataclass
class TurnResult:
    exit_code: int | None
    timed_out: bool
    duration_s: float


@dataclass
class NativeTelemetry:
    """What the harness itself reports. None = not observable."""
    tool_calls: int | None = None
    tool_calls_by_name: dict | None = None
    compactions: int | None = None
    retries: int | None = None
    assistant_messages: int | None = None
    native_usage: dict | None = None   # harness-reported totals, for cross-checking the proxy
    native_cost_usd: float | None = None
    notes: list[str] = field(default_factory=list)


class Adapter(ABC):
    name: str = "base"
    # Files the harness writes into the workspace that are not part of its work
    # (caches, history). Excluded from diffs, commits and applied changes.
    workspace_excludes: list[str] = []

    @abstractmethod
    def version(self) -> str: ...

    @abstractmethod
    def prepare(self, ctx: RunContext) -> None:
        """Write harness config into ctx.run_dir; must not touch the user's global config."""

    @abstractmethod
    def run_turn(self, ctx: RunContext, prompt: str, turn_index: int) -> TurnResult:
        """Send one user turn. turn_index > 0 must continue the same session."""

    @abstractmethod
    def collect(self, ctx: RunContext) -> NativeTelemetry: ...

    # ---- interactive sessions (hev work) ----

    supports_interactive: bool = False

    def interactive(self, ctx: RunContext) -> TurnResult:
        """Open the harness's own UI in ctx.workspace, attached to this terminal, until the user exits."""
        raise NotImplementedError(f"{self.name} has no interactive mode")

    def collect_interactive(self, ctx: RunContext) -> NativeTelemetry:
        return NativeTelemetry(notes=["no native telemetry for interactive sessions"])

    # ---- helpers shared by CLI-based adapters ----

    @staticmethod
    def run_attached(ctx: RunContext, argv: list[str], env: dict) -> TurnResult:
        """Run argv with the terminal attached. Ctrl-C goes to the harness, not to hev.

        hev catches SIGINT with a no-op handler rather than ignoring it: an ignored
        signal stays ignored in the child, a caught one is reset to default on exec,
        so the harness still gets Ctrl-C normally."""
        import signal as _signal
        t0 = time.time()
        old = _signal.signal(_signal.SIGINT, lambda *_: None)
        try:
            code = subprocess.call(argv, cwd=ctx.workspace, env=env)
        finally:
            _signal.signal(_signal.SIGINT, old)
        return TurnResult(exit_code=code, timed_out=False, duration_s=time.time() - t0)

    def transcript(self, ctx: RunContext) -> str | None:
        """The session's conversation as plain Markdown, or None if the harness keeps none."""
        return None

    @staticmethod
    def redact(text: str, secrets: list[str]) -> str:
        for s in secrets:
            if s and len(s) >= 8:
                text = text.replace(s, "[REDACTED]")
        return text

    def run_process(self, ctx: RunContext, argv: list[str], env: dict, log_prefix: str,
                    stdin: str | None = None) -> TurnResult:
        """Run argv in the workspace, kill the process group on timeout, write redacted logs."""
        t0 = time.time()
        proc = subprocess.Popen(
            argv, cwd=ctx.workspace, env=env, start_new_session=True,
            stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        timed_out = False
        try:
            out, err = proc.communicate(input=stdin, timeout=ctx.timeout_s)
        except subprocess.TimeoutExpired:
            timed_out = True
            os.killpg(proc.pid, signal.SIGKILL)
            out, err = proc.communicate()
        (ctx.run_dir / f"{log_prefix}.stdout").write_text(self.redact(out or "", ctx.secrets))
        (ctx.run_dir / f"{log_prefix}.stderr").write_text(self.redact(err or "", ctx.secrets))
        return TurnResult(exit_code=proc.returncode, timed_out=timed_out, duration_s=time.time() - t0)


def clip(text: str, max_lines: int = 40) -> str:
    """Shorten long tool output for transcripts."""
    lines = (text or "").rstrip().splitlines()
    if len(lines) <= max_lines:
        return "\n".join(lines)
    return "\n".join(lines[:max_lines] + [f"... ({len(lines) - max_lines} more lines)"])
