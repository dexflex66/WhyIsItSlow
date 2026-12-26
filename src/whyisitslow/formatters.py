"""Human-readable Markdown and JSON formatters for ambient scan reports."""
import json


def format_duration(seconds: int) -> str:
    if seconds >= 86400:
        days, rem = divmod(seconds, 86400)
        hours, rem = divmod(rem, 3600)
        mins, secs = divmod(rem, 60)
        return f"{days}d {hours:02d}h {mins:02d}m {secs:02d}s"
    if seconds >= 3600:
        hours, rem = divmod(seconds, 3600)
        mins, secs = divmod(rem, 60)
        return f"{hours:02d}h {mins:02d}m {secs:02d}s"
    mins, secs = divmod(seconds, 60)
    return f"{mins:02d}m {secs:02d}s"


def scan_json(report: dict) -> str:
    return json.dumps(report, indent=2) + "\n"


def scan_markdown(report: dict) -> str:
    s = report["summary"]
    lines = [
        "# WhyIsItSlow Ambient Leak Scan",
        "",
        (
            f"Platform `{report['platform']}` | Read-only | "
            f"Settle `{report['settle_ms']} ms` | Min age `{report['min_age_s']:g} s` | "
            f"Redacted `{'yes' if report['redacted'] else 'no'}` | "
            f"PIDs redacted `{'yes' if report['pids_redacted'] else 'no'}`"
        ),
        "",
        (
            f"**High:** {s['high']} | **Medium:** {s['medium']} | "
            f"**Total Leak RSS:** {s['total_leak_rss_mib']:.2f} MiB | "
            f"**Settled:** {report['settled_processes']} | "
            f"**Excluded:** {s['excluded']} | "
            f"**Build caches seen:** {s['intentional_caches_seen']}"
        ),
        "",
    ]
    findings = report["findings"]
    if not findings:
        lines.append("No suspected process leaks detected.")
        lines.append("")
        return "\n".join(lines)

    lines.extend(
        [
            "| Severity | Rule | PID | Parent | Age | RSS (MiB) | Details / Command |",
            "|---|---|---|---|---|---:|---|",
        ]
    )
    for f in findings:
        cmd = f["command"].replace("|", "\\|")
        if len(cmd) > 100:
            cmd = cmd[:97] + "..."
        if f["rule"] == "duplicate_live_helpers":
            members = ", ".join(str(p) for p in f["member_pids"])
            excess = f.get("excess_count", f["duplicate_count"] - 1)
            detail = (
                f"{f['duplicate_count']}x duplicates ({members}; "
                f"{excess} excess, reclaimable ~{f['reclaimable_rss_mib']:.2f} MiB): `{cmd}`"
            )
        elif f.get("detail_label"):
            detail = f"{f['detail_label']}: `{cmd}`"
        else:
            detail = f"`{cmd}`"
        lines.append(
            f"| **{f['severity'].upper()}** | `{f['rule']}` | `{f['pid']}` | "
            f"`{f['ppid']}` | {format_duration(f['etime_s'])} | "
            f"{f['rss_mib']:.2f} | {detail} |"
        )
    lines.append("")
    lines.append(
        "Read-only scan: no processes were signaled. Summed RSS may double-count shared pages."
    )
    lines.append("")
    return "\n".join(lines)
