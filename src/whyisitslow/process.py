"""Portable process snapshot models and parsers for macOS and Linux."""
from dataclasses import dataclass
import os
import re
import subprocess
import sys

AMBIENT_PS_CMD = [
    "/bin/ps",
    "-axww",
    "-o",
    "uid=,pid=,ppid=,pgid=,tty=,stat=,lstart=,etime=,rss=,command=",
]

_ETIME_RX = re.compile(r"^(?:(?:(\d+)-)?(\d{1,2}):)?(\d{1,2}):(\d{2})$")


@dataclass(frozen=True)
class Row:
    pid: int
    parent: int
    born: str
    state: str
    rss_kib: int

    @property
    def key(self):
        return (self.pid, self.born)

    @property
    def live(self):
        return self.state[0] not in "ZXx"


@dataclass(frozen=True)
class AmbientProcess:
    uid: int
    pid: int
    ppid: int
    pgid: int
    tty: str
    stat: str
    lstart: str
    etime_s: int
    etime_raw: str
    rss_kib: int
    command: str

    @property
    def key(self) -> tuple[int, str]:
        return (self.pid, self.lstart)

    @property
    def is_zombie(self) -> bool:
        return bool(self.stat) and self.stat.startswith("Z")

    @property
    def live(self) -> bool:
        return bool(self.stat) and self.stat[0] not in "ZXx"

    @property
    def detached_tty(self) -> bool:
        return self.tty in {"?", "??", "-", ""}


def parse_etime(raw: str) -> int:
    """Parse ps etime format ([[DD-]HH:]MM:SS) into integer seconds."""
    text = raw.strip()
    match = _ETIME_RX.fullmatch(text)
    if not match:
        raise ValueError(f"Unexpected etime format: {raw!r}")
    days_s, hours_s, mins_s, secs_s = match.groups()
    days = int(days_s) if days_s is not None else 0
    hours = int(hours_s) if hours_s is not None else 0
    mins = int(mins_s)
    secs = int(secs_s)
    if hours >= 24 or mins >= 60 or secs >= 60:
        raise ValueError(f"Out-of-range etime components: {raw!r}")
    return (((days * 24) + hours) * 60 + mins) * 60 + secs


def linux_row(raw: bytes, page_kib: int) -> Row:
    # Field 2 (comm) may contain spaces and right parentheses. Discard it.
    pid, _, rest = raw.partition(b"(")
    fields = rest.rsplit(b")", 1)[1].split()  # fields[0] is field 3, state
    return Row(
        int(pid),
        int(fields[1]),
        fields[19].decode("ascii"),
        chr(fields[0][0]),
        max(0, int(fields[21])) * page_kib,
    )


def mac_rows(output: str) -> dict[int, Row]:
    rows: dict[int, Row] = {}
    for line in output.splitlines():
        if not line.strip():
            continue
        pid, parent, rss, state, born = line.split(None, 4)
        if len(born.split()) != 5:
            raise ValueError("Unexpected start time from ps")
        row = Row(int(pid), int(parent), born.strip(), state, int(rss))
        rows[row.pid] = row
    return rows


def snapshot() -> dict[int, Row]:
    if sys.platform == "linux":
        rows: dict[int, Row] = {}
        page = os.sysconf("SC_PAGE_SIZE") // 1024
        for pid in os.listdir("/proc"):
            if pid.isdigit():
                try:
                    with open("/proc/" + pid + "/stat", "rb") as handle:
                        row = linux_row(handle.read(), page)
                    rows[row.pid] = row
                except (FileNotFoundError, ProcessLookupError, PermissionError):
                    continue
    elif sys.platform == "darwin":
        data = subprocess.check_output(
            [
                "/bin/ps",
                "-A",
                "-o",
                "pid=",
                "-o",
                "ppid=",
                "-o",
                "rss=",
                "-o",
                "stat=",
                "-o",
                "lstart=",
            ],
            env={"LC_ALL": "C"},
            text=True,
        )
        rows = mac_rows(data)
    else:
        raise RuntimeError("Only Linux and macOS are supported")
    if os.getpid() not in rows:
        raise RuntimeError("Monitor cannot observe its own process")
    return rows


def parse_ambient_ps(output: str) -> dict[int, AmbientProcess]:
    """Parse cross-platform ambient ps output using split(None, 13)."""
    rows: dict[int, AmbientProcess] = {}
    for line in output.splitlines():
        if not line.strip():
            continue
        parts = line.split(None, 13)
        if len(parts) < 14:
            raise ValueError(f"Unexpected ambient ps line ({len(parts)} fields): {line!r}")
        uid = int(parts[0])
        pid = int(parts[1])
        ppid = int(parts[2])
        pgid = int(parts[3])
        tty = parts[4]
        stat = parts[5]
        lstart = " ".join(parts[6:11])
        etime_raw = parts[11]
        etime_s = parse_etime(etime_raw)
        rss_kib = max(0, int(parts[12]))
        command = parts[13].strip()
        rows[pid] = AmbientProcess(
            uid=uid,
            pid=pid,
            ppid=ppid,
            pgid=pgid,
            tty=tty,
            stat=stat,
            lstart=lstart,
            etime_s=etime_s,
            etime_raw=etime_raw,
            rss_kib=rss_kib,
            command=command,
        )
    return rows


def capture_ambient_ps() -> dict[int, AmbientProcess]:
    """Capture a cross-platform ambient process table using /bin/ps."""
    if sys.platform not in {"darwin", "linux"}:
        raise RuntimeError("Only Linux and macOS are supported")
    ps_bin = "/bin/ps"
    data = subprocess.check_output(
        [ps_bin, *AMBIENT_PS_CMD[1:]],
        env={"LC_ALL": "C"},
        text=True,
    )
    return parse_ambient_ps(data)


def caller_exclusion_pids(
    rows: dict[int, AmbientProcess], self_pid: int | None = None
) -> set[int]:
    """Return self_pid, its ancestor chain up to (excluding) PID 1, and direct children."""
    root = os.getpid() if self_pid is None else self_pid
    excluded: set[int] = {root}
    cur = root
    visited: set[int] = set()
    while cur > 1 and cur not in visited:
        visited.add(cur)
        proc = rows.get(cur)
        if proc is None:
            break
        excluded.add(cur)
        if proc.ppid <= 1:
            break
        cur = proc.ppid
    for pid, proc in rows.items():
        if proc.ppid == root:
            excluded.add(pid)
    return excluded
