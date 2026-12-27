"""Unified CLI entrypoint for `why scan`, `why check`, `why mcp`, and legacy flags."""
import argparse
import json
import math
from pathlib import Path
import subprocess
import sys

from . import __version__
from .engine import exit_status, markdown, watch as default_watch
from .formatters import scan_json, scan_markdown
from .mcp_server import serve
from .scanner import scan_ambient, scan_exit_status


def _validate_new_output_path(path: Path, parser: argparse.ArgumentParser) -> None:
    if path.exists() or path.is_symlink() or not path.parent.is_dir():
        parser.error("Select a new file in an existing folder")


def _worker_demo_path() -> Path:
    # Support both source-tree execution and installed editable package layout.
    here = Path(__file__).resolve()
    for parent in here.parents:
        candidate = parent / "examples" / "worker.py"
        if candidate.is_file():
            return candidate
    raise FileNotFoundError("Could not locate examples/worker.py for --demo")


def run_check(argv: list[str], watch_fn=default_watch) -> int:
    """Run legacy `why` or `why check` descendant monitoring."""
    p = argparse.ArgumentParser(
        prog="why check",
        description="Observe descendants of one command. No dependencies, cleanup or network.",
        allow_abbrev=False,
    )
    p.add_argument("--demo", action="store_true", help="Run two bounded examples")
    p.add_argument("--interval", type=float, default=0.1, help="Sample spacing in seconds")
    p.add_argument("--grace", type=float, default=2, help="Seconds to wait after exit")
    p.add_argument("--require-child", action="store_true", help="Require a helper observation")
    p.add_argument(
        "--fail-on-survivors",
        "--strict",
        dest="fail_on_survivors",
        action="store_true",
        help="Exit 3 for survivors",
    )
    p.add_argument(
        "--show-pids",
        action="store_true",
        help="Local stderr only, omitted from files",
    )
    p.add_argument("--json", type=Path)
    p.add_argument("--markdown", type=Path)
    p.add_argument("command", nargs=argparse.REMAINDER, help="-- executable [args ...]")
    a = p.parse_args(argv)
    cmd = a.command[1:] if a.command[:1] == ["--"] else a.command
    if not (
        math.isfinite(a.interval)
        and a.interval >= 0.01
        and math.isfinite(a.grace)
        and a.grace >= 0
    ):
        p.error("Use an interval >= 0.01 and a nonnegative grace period")
    if a.demo:
        if cmd or a.json or a.markdown:
            p.error("Run --demo alone. Use examples/worker.py for report files.")
        worker = _worker_demo_path()
        statuses = []
        for mode in ("before", "after"):
            print("\n" + mode.upper(), flush=True)
            result, _ = watch_fn([sys.executable, str(worker), mode], 0.3, 0.05, True)
            print(markdown(result), flush=True)
            statuses.append(exit_status(result, True))
        return 0 if statuses == [3, 0] else 4
    if not cmd:
        p.error("Use --demo or supply a command after --")
    files = [f for f in (a.json, a.markdown) if f]
    if len(set(f.resolve() for f in files)) != len(files):
        p.error("Use different output paths")
    for f in files:
        _validate_new_output_path(f, p)
    result, history = watch_fn(cmd, a.grace, a.interval, a.require_child)
    md = markdown(result)
    print(md, file=sys.stderr)
    if a.show_pids:
        for key in history.visible:
            print(history.names[key], "last seen as PID", key[0], file=sys.stderr)
    for f, data in [(a.markdown, md), (a.json, json.dumps(result, indent=2) + "\n")]:
        if f:
            with f.open("x", encoding="utf-8") as stream:
                stream.write(data)
    return exit_status(result, a.fail_on_survivors)


def run_scan(argv: list[str]) -> int:
    """Run read-only ambient leak scan (`why scan`)."""
    p = argparse.ArgumentParser(
        prog="why scan",
        description="Read-only ambient process and AI-agent leak scanner (macOS/Linux).",
        allow_abbrev=False,
    )
    p.add_argument(
        "--json",
        nargs="?",
        const=True,
        default=False,
        metavar="PATH",
        help="Emit JSON to stdout (or save to PATH if provided)",
    )
    p.add_argument(
        "--markdown",
        nargs="?",
        const=True,
        default=False,
        metavar="PATH",
        help="Emit Markdown to stdout (or save to PATH if provided)",
    )
    p.add_argument(
        "--strict",
        action="store_true",
        help="Exit 3 when leak findings match --fail-on severity",
    )
    p.add_argument(
        "--fail-on",
        choices=("high", "medium"),
        default="high",
        help="Minimum severity triggering exit 3 under --strict (default: high)",
    )
    p.add_argument(
        "--settle-ms",
        type=int,
        default=250,
        help="Milliseconds between the two settle snapshots (default: 250)",
    )
    p.add_argument(
        "--min-age",
        type=float,
        default=5.0,
        help="Minimum process age in seconds (default: 5)",
    )
    p.add_argument(
        "--no-redact",
        action="store_true",
        help="Disable default path/secret redaction",
    )
    p.add_argument(
        "--redact-pids",
        action="store_true",
        help="Replace numeric PIDs with deterministic labels (P1, P2, ...)",
    )
    p.add_argument(
        "--include-all",
        action="store_true",
        help="Include excluded system/app/daemon processes and intentional build caches",
    )
    a = p.parse_args(argv)
    if a.settle_ms < 0:
        p.error("--settle-ms must be >= 0")
    if not (math.isfinite(a.min_age) and a.min_age >= 0):
        p.error("--min-age must be a finite number >= 0")

    json_path = Path(a.json) if isinstance(a.json, str) else None
    md_path = Path(a.markdown) if isinstance(a.markdown, str) else None
    if json_path and md_path and json_path.resolve() == md_path.resolve():
        p.error("Use different output paths")
    for path in (json_path, md_path):
        if path is not None:
            _validate_new_output_path(path, p)

    saving_file = bool(json_path or md_path)
    redact = not a.no_redact
    redact_pids = bool(a.redact_pids or (saving_file and redact))

    report = scan_ambient(
        settle_ms=a.settle_ms,
        min_age_s=a.min_age,
        include_all=a.include_all,
        redact=redact,
        redact_pids=redact_pids,
    )

    json_text = scan_json(report) if a.json is not False else None
    md_text = scan_markdown(report) if a.markdown is not False else None

    if json_path is not None:
        with json_path.open("x", encoding="utf-8") as stream:
            stream.write(json_text)
    if md_path is not None:
        with md_path.open("x", encoding="utf-8") as stream:
            stream.write(md_text)

    if a.json is True:
        sys.stdout.write(json_text)
    elif a.markdown is True:
        sys.stdout.write(md_text)
    elif not saving_file:
        sys.stdout.write(scan_markdown(report))

    return scan_exit_status(report, strict=a.strict, fail_on=a.fail_on)


def run_mcp(argv: list[str]) -> int:
    """Run the zero-dependency stdio MCP server (`why mcp`)."""
    p = argparse.ArgumentParser(
        prog="why mcp",
        description=(
            "Run the zero-dependency JSON-RPC 2.0 stdio MCP server "
            "(read-only scan_leaks only by default)."
        ),
        allow_abbrev=False,
    )
    p.add_argument(
        "--allow-check-command",
        action="store_true",
        help=(
            "Expose the opt-in check_command tool (also controlled by "
            "WHYISITSLOW_MCP_ALLOW_CHECK_COMMAND=1)"
        ),
    )
    p.add_argument(
        "--disable-check-command",
        action="store_true",
        help="Force-disable check_command even if WHYISITSLOW_MCP_ALLOW_CHECK_COMMAND is set",
    )
    p.add_argument(
        "--allow-command",
        action="append",
        default=[],
        metavar="EXECUTABLE",
        help=(
            "Restrict check_command to allowlisted executable(s); repeatable "
            "(also reads comma-separated WHYISITSLOW_MCP_COMMAND_ALLOWLIST)"
        ),
    )
    a = p.parse_args(argv)
    if a.allow_check_command and a.disable_check_command:
        p.error("Cannot combine --allow-check-command and --disable-check-command")
    return serve(
        allow_check_command=True if a.allow_check_command else None,
        disable_check_command=a.disable_check_command,
        allow_commands=a.allow_command,
    )


_TOP_HELP = """usage: why [-h] [--version] {scan,check,mcp} ...
       why [check-options] -- <command> [args ...]

Zero-dependency live process-tree and AI-agent leak diagnostics (macOS/Linux).

subcommands:
  scan     Read-only ambient scan for orphaned/duplicate helpers and zombies
  check    Run a command under descendant tracking and report survivors on exit
  mcp      Run the stdio JSON-RPC 2.0 MCP server (read-only scan_leaks by default; opt-in check_command)

options:
  -h, --help   Show this help message and exit
  -V, --version  Show version and exit
"""


def main(argv: list[str] | None = None, watch_fn=default_watch) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args[0] in {"-h", "--help"}:
        sys.stdout.write(_TOP_HELP)
        return 0
    if args[0] in {"--version", "-V"}:
        print(f"why {__version__}")
        return 0
    if args[0] == "scan":
        return run_scan(args[1:])
    if args[0] == "check":
        return run_check(args[1:], watch_fn=watch_fn)
    if args[0] == "mcp":
        return run_mcp(args[1:])
    return run_check(args, watch_fn=watch_fn)


def entrypoint() -> int:
    try:
        return main()
    except KeyboardInterrupt:
        return 130
    except (OSError, ValueError, RuntimeError, IndexError, subprocess.SubprocessError) as exc:
        print("Cannot finish observation:", exc, file=sys.stderr)
        return 2
