"""Minimal zero-dependency JSON-RPC 2.0 stdio MCP server (`why mcp`)."""
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from typing import TextIO

from . import __version__
from .engine import History
from .process import snapshot
from .scanner import scan_ambient

PROTOCOL_VERSION = "2024-11-05"
ALLOW_CHECK_ENV = "WHYISITSLOW_MCP_ALLOW_CHECK_COMMAND"
ALLOWLIST_ENV = "WHYISITSLOW_MCP_COMMAND_ALLOWLIST"

SCAN_LEAKS_TOOL = {
    "name": "scan_leaks",
    "description": (
        "Run a read-only ambient process leak scan (macOS/Linux) with privacy "
        "redaction enabled. Returns summary counts, total leak RSS MiB, and findings."
    ),
    "annotations": {
        "title": "Read-Only Ambient Leak Scan",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
    "inputSchema": {
        "type": "object",
        "properties": {
            "settle_ms": {"type": "integer", "minimum": 0, "default": 250},
            "min_age_s": {"type": "number", "minimum": 0, "default": 5},
            "include_all": {"type": "boolean", "default": False},
            "redact_pids": {"type": "boolean", "default": True},
        },
        "additionalProperties": False,
    },
}

CHECK_COMMAND_TOOL = {
    "name": "check_command",
    "description": (
        "Run an explicit bounded command under descendant tracking and return "
        "a redacted post-exit survivor report. Ensures clean termination on timeout. "
        "Opt-in only because it executes an argv command."
    ),
    "annotations": {
        "title": "Run Command Under Descendant Leak Check",
        "readOnlyHint": False,
        "destructiveHint": True,
        "idempotentHint": False,
        "openWorldHint": True,
    },
    "inputSchema": {
        "type": "object",
        "properties": {
            "command": {
                "type": "array",
                "items": {"type": "string"},
                "minItems": 1,
            },
            "grace_s": {"type": "number", "minimum": 0, "maximum": 10, "default": 0.5},
            "interval_s": {"type": "number", "minimum": 0.01, "maximum": 1, "default": 0.05},
            "timeout_s": {"type": "number", "minimum": 0.1, "maximum": 30, "default": 10},
            "require_child": {"type": "boolean", "default": False},
        },
        "required": ["command"],
        "additionalProperties": False,
    },
}

# Backwards-compatible list containing all defined tool descriptors.
TOOLS = [SCAN_LEAKS_TOOL, CHECK_COMMAND_TOOL]


def _resolve_executable_path(entry: str) -> str:
    resolved = shutil.which(entry) or entry
    return os.path.realpath(resolved)


def _is_truthy(val: str | None) -> bool:
    if val is None:
        return False
    return val.strip().lower() in {"1", "true", "yes", "on"}


def resolve_mcp_policy(
    *,
    allow_check_command: bool | None = None,
    disable_check_command: bool = False,
    allow_commands: list[str] | None = None,
    env: dict[str, str] | None = None,
) -> tuple[bool, tuple[str, ...]]:
    """Resolve whether `check_command` is enabled and its optional executable allowlist."""
    source_env = os.environ if env is None else env
    if disable_check_command:
        enabled = False
    elif allow_check_command is True:
        enabled = True
    else:
        enabled = _is_truthy(source_env.get(ALLOW_CHECK_ENV))

    raw_entries: list[str] = []
    if allow_commands:
        raw_entries.extend(item.strip() for item in allow_commands if item and item.strip())
    env_allowlist = source_env.get(ALLOWLIST_ENV, "")
    if env_allowlist:
        raw_entries.extend(item.strip() for item in env_allowlist.split(",") if item.strip())

    normalized: list[str] = []
    seen: set[str] = set()
    for entry in raw_entries:
        resolved = _resolve_executable_path(entry)
        if resolved not in seen:
            seen.add(resolved)
            normalized.append(resolved)
    return enabled, tuple(normalized)


def _bounded_check_command(args: dict, *, command_allowlist: tuple[str, ...] = ()) -> dict:
    command = args.get("command")
    if not isinstance(command, list) or not command or not all(isinstance(c, str) for c in command):
        raise ValueError("'command' must be a non-empty array of strings")
    if command_allowlist:
        resolved_cmd = _resolve_executable_path(command[0])
        if resolved_cmd not in command_allowlist:
            raise PermissionError(
                f"Executable '{command[0]}' is not permitted by the configured command allowlist"
            )
    grace_s = float(args.get("grace_s", 0.5))
    interval_s = float(args.get("interval_s", 0.05))
    timeout_s = float(args.get("timeout_s", 10.0))
    require_child = bool(args.get("require_child", False))
    if grace_s < 0 or grace_s > 10:
        raise ValueError("'grace_s' must be within [0, 10]")
    if interval_s < 0.01 or interval_s > 1:
        raise ValueError("'interval_s' must be within [0.01, 1]")
    if timeout_s < 0.1 or timeout_s > 30:
        raise ValueError("'timeout_s' must be within [0.1, 30]")

    snapshot()  # Validate platform support before spawning.
    timed_out = False
    with subprocess.Popen(
        command,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    ) as child:
        history = History(child.pid)
        deadline = time.monotonic() + timeout_s
        try:
            while True:
                if child.poll() is not None:
                    break
                history.update(snapshot(), True)
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    timed_out = True
                    break
                try:
                    child.wait(timeout=min(interval_s, remaining))
                    break
                except subprocess.TimeoutExpired:
                    pass
            if timed_out and child.poll() is None:
                try:
                    os.killpg(child.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
                try:
                    child.wait(timeout=1.5)
                except subprocess.TimeoutExpired:
                    try:
                        os.killpg(child.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    child.wait()
            exited = time.monotonic()
            while True:
                rem = exited + grace_s - time.monotonic()
                history.update(snapshot(), False)
                if rem <= 0:
                    break
                time.sleep(min(interval_s, max(0.0, rem)))
            report = history.report(
                child.returncode,
                grace_s,
                interval_s,
                time.monotonic() - exited,
                require_child,
            )
            report["timed_out"] = timed_out
            return report
        finally:
            if child.poll() is None:
                try:
                    os.killpg(child.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                child.wait()


def _handle_tool_call(
    name: str,
    arguments: dict,
    *,
    allow_check_command: bool = False,
    command_allowlist: tuple[str, ...] = (),
) -> dict:
    if name == "scan_leaks":
        settle_ms = int(arguments.get("settle_ms", 250))
        min_age_s = float(arguments.get("min_age_s", 5.0))
        include_all = bool(arguments.get("include_all", False))
        redact_pids = bool(arguments.get("redact_pids", True))
        if settle_ms < 0 or settle_ms > 5000:
            raise ValueError("'settle_ms' must be within [0, 5000]")
        if min_age_s < 0:
            raise ValueError("'min_age_s' must be >= 0")
        report = scan_ambient(
            settle_ms=settle_ms,
            min_age_s=min_age_s,
            include_all=include_all,
            redact=True,
            redact_pids=redact_pids,
        )
        return {
            "content": [{"type": "text", "text": json.dumps(report, indent=2)}],
            "structuredContent": report,
            "isError": False,
        }
    if name == "check_command":
        if not allow_check_command:
            raise KeyError(
                "Tool 'check_command' is disabled by default (read-only mode); "
                "pass --allow-check-command to enable it"
            )
        report = _bounded_check_command(arguments, command_allowlist=command_allowlist)
        return {
            "content": [{"type": "text", "text": json.dumps(report, indent=2)}],
            "structuredContent": report,
            "isError": False,
        }
    raise KeyError(f"Unknown tool: {name}")


def handle_request(
    req: dict,
    *,
    allow_check_command: bool = False,
    command_allowlist: tuple[str, ...] = (),
) -> dict | None:
    """Process one JSON-RPC 2.0 request dict; return response dict or None for notifications."""
    method = req.get("method")
    req_id = req.get("id")
    has_id = "id" in req
    params = req.get("params") or {}

    if method == "notifications/initialized" or not has_id:
        return None
    if method == "initialize":
        proto = params.get("protocolVersion") or PROTOCOL_VERSION
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": proto,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "whyisitslow", "version": __version__},
            },
        }
    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}
    if method == "tools/list":
        tools = [SCAN_LEAKS_TOOL, CHECK_COMMAND_TOOL] if allow_check_command else [SCAN_LEAKS_TOOL]
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": tools}}
    if method == "tools/call":
        name = params.get("name", "")
        arguments = params.get("arguments") or {}
        if not isinstance(arguments, dict):
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32602, "message": "Tool arguments must be an object"},
            }
        try:
            result = _handle_tool_call(
                name,
                arguments,
                allow_check_command=allow_check_command,
                command_allowlist=command_allowlist,
            )
            return {"jsonrpc": "2.0", "id": req_id, "result": result}
        except KeyError as exc:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32602, "message": str(exc)},
            }
        except (ValueError, PermissionError, RuntimeError, OSError, subprocess.SubprocessError) as exc:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps({"error": str(exc)})}],
                    "isError": True,
                },
            }
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    }


def serve(
    stdin: TextIO | None = None,
    stdout: TextIO | None = None,
    *,
    allow_check_command: bool | None = None,
    disable_check_command: bool = False,
    allow_commands: list[str] | None = None,
) -> int:
    """Serve JSON-RPC 2.0 requests line-by-line until stdin EOF."""
    inp = sys.stdin if stdin is None else stdin
    out = sys.stdout if stdout is None else stdout
    enabled, allowlist = resolve_mcp_policy(
        allow_check_command=allow_check_command,
        disable_check_command=disable_check_command,
        allow_commands=allow_commands,
    )
    for line in inp:
        stripped = line.strip()
        if not stripped:
            continue
        try:
            req = json.loads(stripped)
        except json.JSONDecodeError:
            resp = {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32700, "message": "Parse error"},
            }
            out.write(json.dumps(resp) + "\n")
            out.flush()
            continue
        if not isinstance(req, dict):
            resp = {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32600, "message": "Invalid Request"},
            }
            out.write(json.dumps(resp) + "\n")
            out.flush()
            continue
        resp = handle_request(
            req,
            allow_check_command=enabled,
            command_allowlist=allowlist,
        )
        if resp is not None:
            out.write(json.dumps(resp) + "\n")
            out.flush()
    return 0
