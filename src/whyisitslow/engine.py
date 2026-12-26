"""Descendant history tracking, live checkpoints, and post-exit monitoring."""
import subprocess
import sys
import time

from .process import snapshot as default_snapshot


class History:
    """Record first observed parentage. A descendant can outlive its parent."""

    def __init__(self, root):
        self.root = root
        self.root_key = None
        self.names = {}
        self.parents = {}
        self.observed = 0
        self.visible = {}
        self.last_live = set()

    def update(self, rows, running):
        # Never rediscover a reaped command, even if its PID gets reused.
        root = rows.get(self.root)
        seeds = [r for r in rows.values() if r.key in self.last_live]
        if running and root and root.live:
            if self.root_key is None:
                self.root_key = root.key
            if root.key == self.root_key:
                self.observed += 1
                seeds.append(root)
        children = {}
        for r in rows.values():
            if r.live:
                children.setdefault(r.parent, []).append(r)
        visited = set()
        self.visible = {}
        while seeds:
            parent = seeds.pop()
            if parent.key in visited or not parent.live:
                continue
            visited.add(parent.key)
            if parent.key in self.names:
                self.visible[parent.key] = parent
            for r in children.get(parent.pid, ()):
                if r.key == self.root_key:
                    continue
                if r.key not in self.names:
                    self.names[r.key] = "P" + str(len(self.names) + 1)
                    self.parents[r.key] = self.names.get(parent.key, "command")
                seeds.append(r)
        self.last_live = set(self.visible)

    def report(self, code, grace, period, elapsed, require_child):
        descendants = []
        for key, label in self.names.items():
            row = self.visible.get(key)
            descendants.append(
                dict(
                    id=label,
                    first_parent=self.parents[key],
                    alive=bool(row),
                    final_rss_kib=row.rss_kib if row else None,
                )
            )
        if self.visible:
            verdict = "survivors_observed"
        elif not self.observed or (require_child and not self.names):
            verdict = "inconclusive"
        else:
            verdict = "none_observed"
        return dict(
            schema=1,
            platform=sys.platform,
            verdict=verdict,
            command_exit=code,
            live_root_samples=self.observed,
            require_child=require_child,
            requested_interval_s=period,
            grace_s=grace,
            actual_wait_s=round(elapsed, 3),
            survivors=len(self.visible),
            descendants=descendants,
            sum_survivor_rss_kib=sum(r.rss_kib for r in self.visible.values()),
        )


class Checkpoint:
    """Scoped checkpoint while a monitored service stays alive."""

    def __init__(self, root, snapshot_fn=default_snapshot):
        self._snapshot = snapshot_fn
        self.history = History(root)
        self.root = root
        self.sample()
        self.baseline = set(self.history.visible)
        self.cohort = None

    def sample(self):
        rows = self._snapshot()
        leader = rows.get(self.root)
        if (
            leader is None
            or not leader.live
            or self.history.root_key not in (None, leader.key)
        ):
            raise RuntimeError("Service ended or changed identity")
        self.history.update(rows, True)
        return self.history.visible

    def mark(self):
        """Call while the work is active and its helper is visible."""
        self.cohort = set(self.sample()) - self.baseline
        return len(self.cohort)

    def check(self, elapsed, budget):
        """Track only the helpers added before mark(). Exclude later work."""
        if self.cohort is None:
            raise RuntimeError("Mark the active work first")
        current = self.sample()
        seen = self.cohort.intersection(current)
        if not self.cohort:
            state = "inconclusive"
        elif not seen:
            state = "released"
        elif elapsed < budget:
            state = "waiting"
        else:
            state = "over_budget"
        return dict(
            state=state,
            remaining=len(seen),
            observed=len(self.cohort),
            rss_kib=sum(current[k].rss_kib for k in seen),
        )


def watch(argv, grace, period, require_child, snapshot_fn=default_snapshot):
    snapshot_fn()  # Validate support before starting a user's command.
    child = subprocess.Popen(argv)
    history = History(child.pid)
    try:
        while True:
            running = child.poll() is None
            if not running:
                break
            history.update(snapshot_fn(), True)
            try:
                child.wait(timeout=period)
                break
            except subprocess.TimeoutExpired:
                pass
        exited = time.monotonic()
        while True:
            remaining = exited + grace - time.monotonic()
            history.update(snapshot_fn(), False)
            if remaining <= 0:
                break
            time.sleep(min(period, max(0, exited + grace - time.monotonic())))
        result = history.report(
            child.returncode, grace, period, time.monotonic() - exited, require_child
        )
        return result, history
    except (ValueError, OSError, subprocess.SubprocessError, RuntimeError, IndexError):
        print("Sampling failed. Waiting for the command to finish.", file=sys.stderr)
        child.wait()
        raise


def markdown(r):
    headlines = {
        "survivors_observed": "Helpers still running",
        "none_observed": "No surviving helpers observed",
        "inconclusive": "Insufficient observations",
    }
    lines = [
        "# " + headlines[r["verdict"]],
        "",
        f"Command exit {r['command_exit']} on {r['platform']}. "
        f"Checked {r['actual_wait_s']:.3f} s after exit was detected.",
        "",
        f"**{r['survivors']} of {len(r['descendants'])} observed helpers still running.** "
        f"Summed resident memory at the last sample was {r['sum_survivor_rss_kib']/1024:.1f} MiB.",
        "",
        f"Live command samples {r['live_root_samples']}. "
        f"Requested interval {r['requested_interval_s']:g} s. Grace {r['grace_s']:g} s.",
        "",
    ]
    if r["descendants"]:
        lines.extend(
            [
                "| Helper | First observed parent | Still running | Final RSS |",
                "|---|---|---|---:|",
            ]
        )
        for x in r["descendants"]:
            size = "unknown" if not x["alive"] else f"{x['final_rss_kib']/1024:.1f} MiB"
            lines.append(
                f"| {x['id']} | {x['first_parent']} | "
                f"{'yes' if x['alive'] else 'no longer visible'} | {size} |"
            )
        lines.append("")
    if r["verdict"] == "inconclusive":
        lines += [
            "The command or an expected helper escaped sampling. "
            "Repeat with a longer workload or shorter interval.",
            "",
        ]
    elif r["survivors"]:
        lines += [
            "Check whether these helpers should persist. Repeat with a longer grace "
            "period before treating this as a shutdown bug.",
            "",
        ]
    lines += [
        "Polling can miss processes. Shared pages can count more than once. "
        "This report cannot establish a leak, slowdown or energy cost.",
        "",
    ]
    return "\n".join(lines)


def exit_status(result, strict):
    rc = result["command_exit"]
    if rc:
        return rc if rc > 0 else 128 - rc
    if result["verdict"] == "inconclusive":
        return 4
    return 3 if strict and result["survivors"] else 0
