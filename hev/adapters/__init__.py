"""Adapter registry.

Built-in adapters are listed here. Any other adapter is loaded from a
"module:Class" string in the experiment config ([harness.<name>] adapter = ...),
with the project's plugins/ directory on sys.path, so new harnesses need no
change to the evaluator core.
"""

from __future__ import annotations

import importlib
import sys
from pathlib import Path

from .base import Adapter

BUILTIN = {
    "pi": "hev.adapters.pi:PiAdapter",
    "aider": "hev.adapters.aider:AiderAdapter",
    "opencode": "hev.adapters.opencode:OpenCodeAdapter",
}


def load_adapter(name: str, options: dict, plugins_dir: Path | None = None) -> Adapter:
    spec = options.get("adapter") or BUILTIN.get(name)
    if not spec:
        raise SystemExit(f"No adapter for harness '{name}'. Set [harness.{name}] adapter = \"module:Class\".")
    if plugins_dir and str(plugins_dir) not in sys.path:
        sys.path.insert(0, str(plugins_dir))
    module_name, _, cls_name = spec.partition(":")
    cls = getattr(importlib.import_module(module_name), cls_name)
    adapter = cls(options)
    if not isinstance(adapter, Adapter):
        raise SystemExit(f"{spec} is not an hev Adapter")
    return adapter
