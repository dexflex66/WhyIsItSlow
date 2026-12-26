"""Read-only ambient leak scanner with settle gate and tiered rules."""
from collections import defaultdict
import os
from pathlib import Path
import re
import sys
import time

from .process import AmbientProcess, caller_exclusion_pids, capture_ambient_ps
from .redactor import Redactor

SYSTEM_PREFIXES = (
    "/System/",
    "/usr/libexec/",
    "/usr/sbin/",
    "/sbin/",
    "/Library/",
)

EXACT_DAEMONS = {
    "tmux",
    "screen",
    "zellij",
    "ssh-agent",
    "gpg-agent",
    "postgres",
    "redis-server",
    "mysqld",
    "limactl",
    "ollama",
    "tailscaled",
    "syncthing",
    "watchman",
    "pm2",
    "supervisord",
}

DAEMON_PREFIXES = ("docker", "orbstack", "colima")

AGENT_HOST_NAMES = {"codex", "claude", "cursor", "code", "zed", "windsurf"}
DEV_PARENT_NAMES = AGENT_HOST_NAMES | {
    "node",
    "bun",
    "deno",
    "uv",
    "cargo",
    "pytest",
    "go",
    "npm",
    "pnpm",
}

_APP_BUNDLE_RX = re.compile(r"^((?:/[^/\s]+)*/Applications/[^/]+\.app)/")
_BUILD_CACHE_RX = re.compile(
    r"\b(?:GradleDaemon|sccache|kotlin-daemon|KotlinCompileDaemon)\b|\bbazel(?:\(|\s|$)"
)
_STDIO_HELPER_RX = re.compile(
    r"(?:"
    r"\bmcp\b|mcp[-_]server|mcpServers|@modelcontextprotocol|fastmcp|"
    r"--stdio\b|-langserver\b|typescript-language-server|"
    r"\brust-analyzer\b|\bclangd\b|\bgopls\b|\bruff\s+server\b"
    r")",
    re.IGNORECASE,
)
_TEST_WORKER_RX = re.compile(
    r"(?:"
    r"\bpytest\b|\bunittest\b|\bvitest\b|\bjest\b|"
    r"\bnode\s+--test\b|\bcargo\s+test\b|"
    r"\bplaywright\b|\bchromedriver\b|\bgeckodriver\b"
    r")",
    re.IGNORECASE,
)
_GIT_OP_RX = re.compile(r"(?:^|/|\s)git\s+(?:.*\s)?(clone|fetch)\b")
_EPHEMERAL_TARGETS = (
    "/tmp/",
    "/private/tmp/",
    "/" + "var/" + "folders/",
    "/" + "private/" + "var/" + "folders/",
    "<TMPDIR>",
    ".tmp/plugins-clone-",
)
_DEV_SERVER_RX = re.compile(
    r"(?:"
    r"\bvite\b|\bnext-server\b|\bwebpack\b|\besbuild\s+--service\b|"
    r"\buvicorn\b|\bjupyter\b"
    r")",
    re.IGNORECASE,
)
_SCRIPT_RUNTIME_NAMES = {"python", "python3", "node", "bun", "deno", "uv"}
_PYTHON_VERSION_RX = re.compile(r"^python3?(?:\.\d+)*$")
_ELECTRON_SUBTYPE_RX = re.compile(
    r"--type=(?:renderer|gpu-process|utility|crashpad-handler|zygote|broker)"
)
_CODEX_DAEMON_RX = re.compile(r"\bcodex\s+app-server\s+daemon\b")
_CODEX_APP_SERVER_RX = re.compile(r"\bcodex\s+app-server\b")
_SYSTEMD_USER_RX = re.compile(r"(?:^|/)systemd\b.*--user\b")
_INIT_RX = re.compile(r"^(?:/sbin/init|/init)(?:\s|$)")


def _extract_exec_basename(command: str) -> str:
    """Best-effort executable basename extraction handling env and spaced .app paths."""
    text = command.strip()
    if not text:
        return ""
    app_match = _APP_BUNDLE_RX.match(text)
    if app_match:
        tail = text[app_match.end():]
        macos_match = re.match(r"Contents/MacOS/(.+?)(?:\s--|\s-[A-Za-z]|\s/|$)", tail)
        if macos_match:
            return os.path.basename(macos_match.group(1).strip()).lower()
    tokens = text.split()
    idx = 0
    while idx < len(tokens):
        base = os.path.basename(tokens[idx]).lower()
        if base == "env":
            idx += 1
            while idx < len(tokens) and (tokens[idx].startswith("-") or "=" in tokens[idx]):
                idx += 1
            continue
        return base
    return ""


def _is_codex_daemon(command: str) -> bool:
    return bool(_CODEX_DAEMON_RX.search(command))


def _is_stdio_helper_cmd(command: str) -> bool:
    if _is_codex_daemon(command):
        return False
    if _STDIO_HELPER_RX.search(command):
        return True
    if _CODEX_APP_SERVER_RX.search(command):
        return True
    return False


def _describe_orphan_helper(command: str) -> tuple[str, str]:
    """Return (transport, human-readable label) without mislabeling ws:// servers as stdio."""
    low = command.lower()
    if "ws://" in low or "wss://" in low:
        return "websocket", "orphaned agent/WebSocket server"
    if "unix://" in low or ("--listen" in low and ".sock" in low):
        return "unix_socket", "orphaned agent/Unix-socket server"
    if (
        ("http://" in low or "https://" in low or "--sse" in low)
        and ("--listen" in low or "--port" in low or "--sse" in low)
    ):
        return "http", "orphaned agent/HTTP server"
    if "--stdio" in low or "stdio://" in low:
        return "stdio", "orphaned stdio helper"
    if _CODEX_APP_SERVER_RX.search(command):
        return "agent_server", "orphaned agent server"
    return "stdio", "orphaned stdio MCP/LSP helper"


def _is_reaper_parent(proc: AmbientProcess, all_rows: dict[int, AmbientProcess]) -> tuple[bool, str]:
    if proc.ppid == 1:
        return True, "init/launchd"
    parent = all_rows.get(proc.ppid)
    if parent is None:
        return False, "unknown"
    pcmd = parent.command.strip()
    if _SYSTEMD_USER_RX.search(pcmd):
        return True, "systemd --user"
    if _INIT_RX.search(pcmd):
        return True, "init"
    return False, "live_parent"


def _is_system_path(command: str) -> bool:
    return command.startswith(SYSTEM_PREFIXES)


def _live_app_bundles(all_rows: dict[int, AmbientProcess]) -> set[str]:
    bundles: set[str] = set()
    for proc in all_rows.values():
        if not proc.live:
            continue
        m = _APP_BUNDLE_RX.match(proc.command)
        if m and proc.command[m.end():].startswith("Contents/MacOS/"):
            bundles.add(m.group(1))
    return bundles


def _is_excluded_app(
    proc: AmbientProcess, live_bundles: set[str]
) -> bool:
    m = _APP_BUNDLE_RX.match(proc.command)
    if not m:
        return False
    bundle = m.group(1)
    rel = proc.command[m.end():]
    if rel.startswith("Contents/MacOS/"):
        return True
    return bundle in live_bundles


def _is_intentional_daemon(command: str) -> bool:
    if _is_codex_daemon(command):
        return True
    base = _extract_exec_basename(command)
    if base in EXACT_DAEMONS:
        return True
    return any(base.startswith(prefix) for prefix in DAEMON_PREFIXES)


def _is_agent_or_ide_host(proc: AmbientProcess) -> bool:
    if not proc.live or _ELECTRON_SUBTYPE_RX.search(proc.command):
        return False
    if _is_codex_daemon(proc.command):
        return False
    base = _extract_exec_basename(proc.command)
    if base in AGENT_HOST_NAMES:
        return True
    if base == "visual studio code":
        return True
    if "codex app-server" in proc.command:
        return True
    return False


def _is_dev_parent(proc: AmbientProcess | None) -> bool:
    if proc is None or not proc.live:
        return False
    if _is_agent_or_ide_host(proc):
        return True
    base = _extract_exec_basename(proc.command)
    return base in DEV_PARENT_NAMES or bool(_PYTHON_VERSION_RX.match(base))


def _is_temp_clone(command: str, tmpdir: str) -> bool:
    if not _GIT_OP_RX.search(command):
        return False
    targets = _EPHEMERAL_TARGETS + ((tmpdir.rstrip("/") + "/",) if tmpdir else ())
    return any(target in command for target in targets if target)


def _is_workspace_script_runtime(command: str) -> bool:
    if "LaunchAgents" in command or ".app/" in command:
        return False
    base = _extract_exec_basename(command)
    if base in _SCRIPT_RUNTIME_NAMES or _PYTHON_VERSION_RX.match(base):
        # Avoid flagging interactive bare REPL shells with no arguments.
        return len(command.split()) >= 2
    return False


def _is_duplicate_candidate(proc: AmbientProcess, min_age_s: float) -> bool:
    if not proc.live or proc.etime_s < max(15.0, min_age_s):
        return False
    cmd = proc.command
    if ".app/Contents/Frameworks/" in cmd or _ELECTRON_SUBTYPE_RX.search(cmd):
        return False
    if "codex-code-mode-host" in cmd or _is_codex_daemon(cmd):
        return False
    if _is_stdio_helper_cmd(cmd):
        return True
    base = _extract_exec_basename(cmd)
    if base in {"node", "python", "python3", "uv", "npx", "bun", "deno"} or _PYTHON_VERSION_RX.match(base):
        return bool(re.search(r"mcp|--stdio|langserver|language-server", cmd, re.IGNORECASE))
    return False


def classify_settled(
    settled: dict[int, AmbientProcess],
    all_rows: dict[int, AmbientProcess],
    *,
    target_uid: int,
    excluded_pids: set[int],
    min_age_s: float = 5.0,
    include_all: bool = False,
    redactor: Redactor | None = None,
) -> tuple[list[dict], dict[str, int]]:
    """Classify settled processes into tiered leak findings and summary counts."""
    red = redactor if redactor is not None else Redactor(redact=True, redact_pids=False)
    live_bundles = _live_app_bundles(all_rows)
    tmpdir = os.environ.get("TMPDIR", "")
    findings: list[dict] = []
    excluded_count = 0
    cache_count = 0
    high_matched_pids: set[int] = set()

    # 1. Per-process HIGH / MEDIUM / intentional_cache checks.
    for pid in sorted(settled):
        proc = settled[pid]
        if proc.uid != target_uid or proc.pid in excluded_pids:
            continue

        # Intentional build caches (never leak findings; surfaced as info if include_all).
        if _BUILD_CACHE_RX.search(proc.command):
            cache_count += 1
            if include_all:
                findings.append(
                    {
                        "severity": "info",
                        "rule": "intentional_cache",
                        "pid": red.pid(proc.pid),
                        "ppid": red.pid(proc.ppid),
                        "tty": proc.tty,
                        "stat": proc.stat,
                        "etime_s": proc.etime_s,
                        "rss_kib": proc.rss_kib,
                        "rss_mib": round(proc.rss_kib / 1024.0, 2),
                        "reaper_reason": "build_cache",
                        "command": red.command(proc.command),
                    }
                )
            continue

        if not include_all:
            if _is_system_path(proc.command):
                excluded_count += 1
                continue
            if _is_excluded_app(proc, live_bundles):
                excluded_count += 1
                continue
            if _is_intentional_daemon(proc.command):
                excluded_count += 1
                continue

        is_reaper, reaper_reason = _is_reaper_parent(proc, all_rows)

        # Zombie check (MEDIUM).
        if proc.is_zombie:
            parent = all_rows.get(proc.ppid)
            if _is_dev_parent(parent) or include_all:
                findings.append(
                    {
                        "severity": "medium",
                        "rule": "unreaped_zombie",
                        "pid": red.pid(proc.pid),
                        "ppid": red.pid(proc.ppid),
                        "tty": proc.tty,
                        "stat": proc.stat,
                        "etime_s": proc.etime_s,
                        "rss_kib": proc.rss_kib,
                        "rss_mib": round(proc.rss_kib / 1024.0, 2),
                        "reaper_reason": "live_dev_parent",
                        "command": red.command(proc.command),
                    }
                )
            continue

        if not proc.live:
            continue

        # HIGH rules.
        if (
            is_reaper
            and proc.detached_tty
            and proc.etime_s >= min_age_s
            and _is_stdio_helper_cmd(proc.command)
        ):
            high_matched_pids.add(pid)
            transport, detail_label = _describe_orphan_helper(proc.command)
            findings.append(
                {
                    "severity": "high",
                    "rule": "orphaned_stdio_helper",
                    "transport": transport,
                    "detail_label": detail_label,
                    "pid": red.pid(proc.pid),
                    "ppid": red.pid(proc.ppid),
                    "tty": proc.tty,
                    "stat": proc.stat,
                    "etime_s": proc.etime_s,
                    "rss_kib": proc.rss_kib,
                    "rss_mib": round(proc.rss_kib / 1024.0, 2),
                    "reaper_reason": reaper_reason,
                    "command": red.command(proc.command),
                }
            )
            continue

        if (
            is_reaper
            and proc.detached_tty
            and proc.etime_s >= min_age_s
            and _TEST_WORKER_RX.search(proc.command)
        ):
            high_matched_pids.add(pid)
            findings.append(
                {
                    "severity": "high",
                    "rule": "orphaned_test_worker",
                    "pid": red.pid(proc.pid),
                    "ppid": red.pid(proc.ppid),
                    "tty": proc.tty,
                    "stat": proc.stat,
                    "etime_s": proc.etime_s,
                    "rss_kib": proc.rss_kib,
                    "rss_mib": round(proc.rss_kib / 1024.0, 2),
                    "reaper_reason": reaper_reason,
                    "command": red.command(proc.command),
                }
            )
            continue

        if (
            proc.etime_s >= min_age_s
            and _is_temp_clone(proc.command, tmpdir)
            and (is_reaper or (proc.detached_tty and proc.etime_s >= 60))
        ):
            high_matched_pids.add(pid)
            findings.append(
                {
                    "severity": "high",
                    "rule": "stale_temp_clone",
                    "pid": red.pid(proc.pid),
                    "ppid": red.pid(proc.ppid),
                    "tty": proc.tty,
                    "stat": proc.stat,
                    "etime_s": proc.etime_s,
                    "rss_kib": proc.rss_kib,
                    "rss_mib": round(proc.rss_kib / 1024.0, 2),
                    "reaper_reason": reaper_reason if is_reaper else "detached_stale",
                    "command": red.command(proc.command),
                }
            )
            continue

        # MEDIUM rule: detached dev runtime.
        if (
            is_reaper
            and proc.detached_tty
            and proc.etime_s >= max(10.0, min_age_s)
            and (
                _DEV_SERVER_RX.search(proc.command)
                or _is_workspace_script_runtime(proc.command)
            )
        ):
            findings.append(
                {
                    "severity": "medium",
                    "rule": "detached_dev_runtime",
                    "pid": red.pid(proc.pid),
                    "ppid": red.pid(proc.ppid),
                    "tty": proc.tty,
                    "stat": proc.stat,
                    "etime_s": proc.etime_s,
                    "rss_kib": proc.rss_kib,
                    "rss_mib": round(proc.rss_kib / 1024.0, 2),
                    "reaper_reason": reaper_reason,
                    "command": red.command(proc.command),
                }
            )

    # 2. Group-based HIGH rule: duplicate_live_helpers under active agent/IDE hosts.
    children_by_parent: dict[int, list[AmbientProcess]] = defaultdict(list)
    for pid, proc in settled.items():
        if proc.uid == target_uid and pid not in excluded_pids:
            children_by_parent[proc.ppid].append(proc)

    for host_pid in sorted(all_rows):
        host = all_rows[host_pid]
        if host.uid != target_uid or not _is_agent_or_ide_host(host):
            continue
        groups: dict[str, list[AmbientProcess]] = defaultdict(list)
        for child in children_by_parent.get(host_pid, ()):
            if not _is_duplicate_candidate(child, min_age_s):
                continue
            norm_cmd = " ".join(child.command.split())
            groups[norm_cmd].append(child)
        for norm_cmd in sorted(groups):
            members = sorted(groups[norm_cmd], key=lambda p: p.etime_s, reverse=True)
            if len(members) < 2:
                continue
            total_rss_kib = sum(m.rss_kib for m in members)
            max_member_rss_kib = max(m.rss_kib for m in members)
            reclaim_rss_kib = total_rss_kib - max_member_rss_kib
            findings.append(
                {
                    "severity": "high",
                    "rule": "duplicate_live_helpers",
                    "host_pid": red.pid(host_pid),
                    "host_command": red.command(host.command),
                    "duplicate_count": len(members),
                    "excess_count": len(members) - 1,
                    "member_pids": red.pids([m.pid for m in members]),
                    "pid": red.pid(members[0].pid),
                    "ppid": red.pid(host_pid),
                    "tty": members[0].tty,
                    "stat": members[0].stat,
                    "etime_s": members[0].etime_s,
                    "newest_etime_s": members[-1].etime_s,
                    "rss_kib": total_rss_kib,
                    "rss_mib": round(total_rss_kib / 1024.0, 2),
                    "reclaimable_rss_kib": reclaim_rss_kib,
                    "reclaimable_rss_mib": round(reclaim_rss_kib / 1024.0, 2),
                    "reaper_reason": "live_agent_host",
                    "command": red.command(norm_cmd),
                }
            )

    order = {"high": 0, "medium": 1, "info": 2}
    findings.sort(key=lambda item: (order[item["severity"]], -item["rss_kib"], item["rule"]))

    counts = {
        "high": sum(1 for f in findings if f["severity"] == "high"),
        "medium": sum(1 for f in findings if f["severity"] == "medium"),
        "info": sum(1 for f in findings if f["severity"] == "info"),
        "excluded": excluded_count,
        "intentional_caches_seen": cache_count,
    }
    return findings, counts


def scan_ambient(
    *,
    settle_ms: int = 250,
    min_age_s: float = 5.0,
    include_all: bool = False,
    redact: bool = True,
    redact_pids: bool = False,
    target_uid: int | None = None,
    self_pid: int | None = None,
    snapshot_fn=capture_ambient_ps,
    sleep_fn=time.sleep,
) -> dict:
    """Run a read-only two-snapshot ambient leak scan."""
    uid = os.getuid() if target_uid is None else target_uid
    snap1 = snapshot_fn()
    if settle_ms > 0:
        sleep_fn(settle_ms / 1000.0)
        snap2 = snapshot_fn()
    else:
        snap2 = snap1

    settled = {
        pid: proc
        for pid, proc in snap2.items()
        if pid in snap1 and snap1[pid].key == proc.key
    }
    excluded = caller_exclusion_pids(snap2, self_pid)
    redactor = Redactor(redact=redact, redact_pids=redact_pids)
    findings, counts = classify_settled(
        settled,
        snap2,
        target_uid=uid,
        excluded_pids=excluded,
        min_age_s=min_age_s,
        include_all=include_all,
        redactor=redactor,
    )

    leak_findings = [f for f in findings if f["severity"] in {"high", "medium"}]
    total_leak_rss_kib = sum(f["rss_kib"] for f in leak_findings)
    return {
        "schema": 1,
        "mode": "ambient_scan",
        "platform": sys.platform,
        "read_only": True,
        "settle_ms": settle_ms,
        "min_age_s": min_age_s,
        "include_all": include_all,
        "redacted": redact,
        "pids_redacted": redact_pids,
        "settled_processes": len(settled),
        "user_processes_checked": sum(
            1 for pid, p in settled.items() if p.uid == uid and pid not in excluded
        ),
        "summary": {
            "high": counts["high"],
            "medium": counts["medium"],
            "info": counts["info"],
            "excluded": counts["excluded"],
            "intentional_caches_seen": counts["intentional_caches_seen"],
            "total_leak_rss_kib": total_leak_rss_kib,
            "total_leak_rss_mib": round(total_leak_rss_kib / 1024.0, 2),
        },
        "findings": findings,
    }


def scan_exit_status(report: dict, *, strict: bool, fail_on: str = "high") -> int:
    if not strict:
        return 0
    summary = report["summary"]
    if fail_on == "medium":
        return 3 if (summary["high"] + summary["medium"]) > 0 else 0
    return 3 if summary["high"] > 0 else 0
