"""WhyIsItSlow: zero-dependency process and AI-agent leak diagnostics."""

__version__ = "0.1.1"

from .engine import Checkpoint, History, exit_status, markdown, watch
from .process import (
    AmbientProcess,
    Row,
    caller_exclusion_pids,
    capture_ambient_ps,
    linux_row,
    mac_rows,
    parse_ambient_ps,
    parse_etime,
    snapshot,
)
from .redactor import Redactor
from .scanner import classify_settled, scan_ambient, scan_exit_status

__all__ = [
    "__version__",
    "AmbientProcess",
    "Checkpoint",
    "History",
    "Redactor",
    "Row",
    "caller_exclusion_pids",
    "capture_ambient_ps",
    "classify_settled",
    "exit_status",
    "linux_row",
    "mac_rows",
    "markdown",
    "parse_ambient_ps",
    "parse_etime",
    "scan_ambient",
    "scan_exit_status",
    "snapshot",
    "watch",
]
