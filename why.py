#!/usr/bin/env python3
"""Compatibility entrypoint for Phase 2/3 callers and v0.1 CLI subcommands.

Supports both:
  - Legacy: python3 why.py [flags] -- <command>
  - v0.1:   python3 why.py scan | check | mcp [options]
"""
from pathlib import Path
import subprocess
import sys

_SRC = str(Path(__file__).resolve().parent / "src")
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

from whyisitslow import cli as _cli  # noqa: E402
from whyisitslow import engine as _engine  # noqa: E402
from whyisitslow import process as _process  # noqa: E402

Row = _process.Row
linux_row = _process.linux_row
mac_rows = _process.mac_rows
History = _engine.History
markdown = _engine.markdown
exit_status = _engine.exit_status


def snapshot():
    """Capture a process snapshot (kept here so patches on why.snapshot work)."""
    return _process.snapshot()


def watch(argv, grace, period, require_child):
    return _engine.watch(argv, grace, period, require_child, snapshot_fn=snapshot)


def main(argv=None):
    return _cli.main(argv, watch_fn=watch)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
    except (OSError, ValueError, RuntimeError, IndexError, subprocess.SubprocessError) as exc:
        print("Cannot finish observation:", exc, file=sys.stderr)
        sys.exit(2)
