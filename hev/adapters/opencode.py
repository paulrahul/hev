"""Adapter for OpenCode, verified against opencode 1.19.6 (CLI help, `debug config`)
with a local fake Anthropic server.

- Config: 1.19.6 uses the `provider` / `permission` schema, not the
  `providers` / `permissions` schema the current docs describe (that one is
  silently ignored).
- Isolation: XDG_CONFIG_HOME / XDG_DATA_HOME / XDG_STATE_HOME per run, so
  ~/.config/opencode and the user's sessions are not used. XDG_CACHE_HOME is
  shared (model catalog, binaries). The npm packages OpenCode installs into
  its config dir on first start are cached in a template dir and copied in,
  so later runs don't pay that setup time.
- Proxy: provider.anthropic.options.baseURL = <proxy>/v1.
- Effort: provider.anthropic.models.<id>.options.effort (works in both modes;
  `agent.<name>.variant` in config does not).
- Benchmarks: `opencode run --format json --auto`; stdin must be closed or
  it waits for piped input. Later turns use --continue.
- Telemetry (both modes): `opencode session list --format json` and
  `opencode export <id>`: per-assistant-message tokens (input, output,
  reasoning, cache read/write) and cost, tool parts by name. OpenCode also
  calls claude-haiku-5-5 for session titles; the proxy records those.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from pathlib import Path

from .base import clip, Adapter, NativeTelemetry, RunContext, TurnResult

ROOT = Path(__file__).resolve().parents[2]
TEMPLATE = ROOT / ".cache" / "opencode-config-template"
SHARED_CACHE = ROOT / ".cache" / "opencode-xdg-cache"
TEMPLATE_FILES = ["node_modules", "package.json", "package-lock.json", "bun.lock"]


def _default_bin() -> str:
    local = ROOT / ".venv" / "node" / "node_modules" / ".bin" / "opencode"
    return str(local) if local.exists() else (shutil.which("opencode") or "opencode")


def _merge(a: dict, b: dict) -> dict:
    out = dict(a)
    for k, v in b.items():
        out[k] = _merge(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else v
    return out


class OpenCodeAdapter(Adapter):
    name = "opencode"
    supports_interactive = True

    def __init__(self, options: dict | None = None):
        self.options = options or {}
        self.bin = self.options.get("bin") or _default_bin()

    def version(self) -> str:
        out = subprocess.run([self.bin, "--version"], capture_output=True, text=True, timeout=60,
                             stdin=subprocess.DEVNULL)
        return out.stdout.strip() or out.stderr.strip()

    def _xdg(self, ctx: RunContext) -> dict[str, Path]:
        d = ctx.run_dir / "opencode"
        return {"XDG_CONFIG_HOME": d / "config", "XDG_DATA_HOME": d / "data", "XDG_STATE_HOME": d / "state",
                "XDG_CACHE_HOME": SHARED_CACHE}

    def _env(self, ctx: RunContext) -> dict:
        env = dict(os.environ)
        env.update({k: str(v) for k, v in self._xdg(ctx).items()})
        env.update(ctx.extra_env)
        return env

    def prepare(self, ctx: RunContext) -> None:
        xdg = self._xdg(ctx)
        for p in xdg.values():
            p.mkdir(parents=True, exist_ok=True)
        cfg_dir = xdg["XDG_CONFIG_HOME"] / "opencode"
        cfg_dir.mkdir(parents=True, exist_ok=True)
        if TEMPLATE.exists():
            for name in TEMPLATE_FILES:
                src = TEMPLATE / name
                if src.is_dir():
                    shutil.copytree(src, cfg_dir / name, symlinks=True)
                elif src.exists():
                    shutil.copy2(src, cfg_dir / name)
        model_opts = {"effort": ctx.model["effort"]} if ctx.model.get("effort") else {}
        config = {
            "$schema": "https://opencode.ai/config.json",
            "provider": {"anthropic": {
                "options": {"baseURL": ctx.proxy_base_url + "/v1"},
                "models": {ctx.model["id"]: {"options": model_opts}},
            }},
            "autoupdate": False,
            "share": "disabled",
        }
        config = _merge(config, self.options.get("config", {}))  # tuning hook: compaction, agents, etc.
        (cfg_dir / "opencode.json").write_text(json.dumps(config, indent=2))

    def _save_template(self, ctx: RunContext) -> None:
        cfg_dir = self._xdg(ctx)["XDG_CONFIG_HOME"] / "opencode"
        if TEMPLATE.exists() or not (cfg_dir / "node_modules").exists():
            return
        tmp = TEMPLATE.with_name(TEMPLATE.name + ".tmp")
        shutil.rmtree(tmp, ignore_errors=True)
        tmp.mkdir(parents=True)
        for name in TEMPLATE_FILES:
            src = cfg_dir / name
            if src.is_dir():
                shutil.copytree(src, tmp / name, symlinks=True)
            elif src.exists():
                shutil.copy2(src, tmp / name)
        tmp.rename(TEMPLATE)

    def run_turn(self, ctx: RunContext, prompt: str, turn_index: int) -> TurnResult:
        argv = [self.bin, "run", "--format", "json", "--auto", "-m", f"anthropic/{ctx.model['id']}"]
        if turn_index > 0:
            argv.append("--continue")
        argv += list(self.options.get("extra_args", []))
        argv.append(prompt)
        result = self.run_process(ctx, argv, self._env(ctx), log_prefix=f"turn-{turn_index}")
        self._save_template(ctx)
        return result

    def interactive(self, ctx: RunContext) -> TurnResult:
        plugin_dir = self._xdg(ctx)["XDG_CONFIG_HOME"] / "opencode" / "plugin"
        plugin_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(Path(__file__).resolve().parent.parent / "harness_ext" / "opencode_hev.js", plugin_dir / "hev.js")
        argv = [self.bin, "-m", f"anthropic/{ctx.model['id']}"] + list(self.options.get("extra_args", []))
        result = self.run_attached(ctx, argv, self._env(ctx))
        self._save_template(ctx)
        return result

    def _cli_json(self, ctx: RunContext, *args: str):
        out = subprocess.run([self.bin, *args], cwd=ctx.workspace, env=self._env(ctx), capture_output=True,
                             text=True, timeout=120, stdin=subprocess.DEVNULL)
        try:
            return json.loads(out.stdout)
        except ValueError:
            return None

    def transcript(self, ctx: RunContext) -> str | None:
        out = []
        for f in sorted((ctx.run_dir / "opencode" / "exports").glob("*.json")):
            data = json.loads(f.read_text())
            title = (data.get("info") or {}).get("title")
            if title:
                out.append(f"# {title}\n")
            for m in data.get("messages", []):
                role = (m.get("info") or {}).get("role")
                for p in m.get("parts", []):
                    t = p.get("type")
                    if t == "text" and (p.get("text") or "").strip() and not p.get("synthetic"):
                        out.append(f"## {'You' if role == 'user' else 'OpenCode'}\n\n{p['text'].strip()}\n")
                    elif t == "tool":
                        st = p.get("state") or {}
                        inp = st.get("input") or {}
                        shown = inp.get("command") or inp.get("filePath") or inp.get("description") or json.dumps(inp)[:300]
                        out.append(f"**{p.get('tool', 'tool')}**: `{str(shown)[:300]}`\n")
                        if st.get("output"):
                            out.append(f"```\n{clip(str(st['output']))}\n```\n")
                    elif t == "compaction":
                        out.append("---\n*Context compacted.*\n")
        return "\n".join(out) if out else None

    def collect(self, ctx: RunContext) -> NativeTelemetry:
        tel = NativeTelemetry(tool_calls=0, tool_calls_by_name={}, compactions=0, retries=None,
                              assistant_messages=0)
        usage = {"input": 0, "output": 0, "reasoning": 0, "cache_read": 0, "cache_write": 0}
        cost = 0.0
        sessions = self._cli_json(ctx, "session", "list", "--format", "json") or []
        exports_dir = ctx.run_dir / "opencode" / "exports"
        exports_dir.mkdir(parents=True, exist_ok=True)
        if not sessions:
            time.sleep(2)
            sessions = self._cli_json(ctx, "session", "list", "--format", "json") or []
        for s in sessions:
            data = None
            for attempt in range(3):  # the export can fail right after the TUI exits
                data = self._cli_json(ctx, "export", s["id"])
                if data:
                    break
                time.sleep(2)
            if not data:
                tel.notes.append(f"could not export session {s['id']}")
                continue
            (exports_dir / f"{s['id']}.json").write_text(json.dumps(data, indent=1))
            for m in data.get("messages", []):
                info = m.get("info", {})
                if info.get("role") == "assistant":
                    tel.assistant_messages += 1
                    t = info.get("tokens") or {}
                    usage["input"] += t.get("input") or 0
                    usage["output"] += t.get("output") or 0
                    usage["reasoning"] += t.get("reasoning") or 0
                    usage["cache_read"] += (t.get("cache") or {}).get("read") or 0
                    usage["cache_write"] += (t.get("cache") or {}).get("write") or 0
                    cost += info.get("cost") or 0
                    if info.get("summary") is True:  # compaction summary message
                        tel.compactions += 1
                for p in m.get("parts", []):
                    if p.get("type") == "tool":
                        n = p.get("tool", "?")
                        tel.tool_calls += 1
                        tel.tool_calls_by_name[n] = tel.tool_calls_by_name.get(n, 0) + 1
                    elif p.get("type") == "compaction":
                        tel.compactions += 1
        if tel.assistant_messages:
            tel.native_usage = usage
            tel.native_cost_usd = cost
        else:
            tel.notes.append("no assistant messages found in opencode session export")
        tel.notes += [
            "compaction detection (summary messages / compaction parts) is from the schema, not yet seen in a real run",
            "session-title calls (claude-haiku-5-5) are in proxy totals; OpenCode's own cost may leave them out",
        ]
        return tel

    collect_interactive = collect
