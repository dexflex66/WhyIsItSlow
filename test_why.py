"""Tests with process snapshots and live bounded commands."""
from contextlib import redirect_stderr
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

import why


def row(pid, parent, born="a", state="S"):
    return why.Row(pid, parent, born, state, 128)


def index(*rows):
    return {r.pid: r for r in rows}


class HistoryTests(unittest.TestCase):
    def setUp(self):
        self.h = why.History(10)
        self.start = index(row(10, 1), row(20, 10), row(30, 20), row(40, 1))

    def report(self, require=True):
        return self.h.report(0, .2, .05, .2, require)

    def test_reparented_grandchild(self):
        self.h.update(self.start, True)
        self.h.update(index(row(30, 1), row(40, 1)), False)
        r = self.report()
        self.assertEqual(r["survivors"], 1)
        self.assertEqual(r["sum_survivor_rss_kib"], 128)
        self.assertEqual(r["descendants"][1]["first_parent"], "P1")

    def test_late_descendant(self):
        self.h.update(self.start, True)
        self.h.update(index(row(20, 1), row(60, 20)), False)
        self.assertEqual(self.report()["survivors"], 2)
        self.assertEqual(len(self.report()["descendants"]), 3)

    def test_ignore_zombies(self):
        self.h.update(self.start, True)
        self.h.update(index(row(30, 1, state="Z+")), False)
        self.assertEqual(self.report()["verdict"], "none_observed")

    def test_recycled_child_and_root_ignored(self):
        self.h.update(self.start, True)
        self.h.update(index(row(10, 1, "b"), row(20, 1, "b"), row(31, 20), row(32, 10)), False)
        self.assertEqual(self.report()["survivors"], 0)

    def test_missed_root(self):
        self.h.update(index(row(20, 1)), False)
        self.assertEqual(why.exit_status(self.report(False), False), 4)

    def test_expected_child(self):
        self.h.update(index(row(10, 1)), True)
        self.assertEqual(self.report()["verdict"], "inconclusive")
        self.assertEqual(self.report(False)["verdict"], "none_observed")

    def test_child_exit_precedence(self):
        self.h.update(self.start, True)
        self.assertEqual(why.exit_status(self.report(), True), 3)
        self.assertEqual(why.exit_status(self.report(), False), 0)
        for rc, expected in [(7, 7), (-15, 143)]:
            self.assertEqual(why.exit_status(dict(self.report(), command_exit=rc), True), expected)

    def test_mac_parser(self):
        raw = "   41    1  976 S+    Thu Oct  1 12:23:01 2026\n"
        self.assertEqual(why.mac_rows(raw)[41], why.Row(41, 1, "Thu Oct  1 12:23:01 2026", "S+", 976))

    def test_linux_parenthesis(self):
        raw = b"50 (a) b) S 10 " + b"0 " * 17 + b"320 0 12 0"
        self.assertEqual(why.linux_row(raw, 4), why.Row(50, 10, "320", "S", 48))


class CLITests(unittest.TestCase):
    def run_cli(self, args):
        with redirect_stderr(io.StringIO()):
            return why.main(args)

    def test_report_privacy_and_reparenting(self):
        with tempfile.TemporaryDirectory() as folder:
            md = Path(folder, "result.md")
            js = Path(folder, "result.json")
            script = str(Path(__file__).parent / "examples" / "worker.py")
            sentinel = "NEVER_PUBLISH_THIS_ARGUMENT"
            status = self.run_cli(["--grace", ".15", "--interval", ".04",
                                   "--fail-on-survivors", "--show-pids",
                                   "--markdown", str(md), "--json", str(js),
                                   "--", sys.executable, script, "before", sentinel])
            self.assertEqual(status, 3)
            text = md.read_text() + js.read_text()
            for unwanted in (sentinel, script, folder, sys.executable, "pid", "PID", "worker.py"):
                self.assertNotIn(unwanted, text)
            self.assertEqual(json.loads(js.read_text())["survivors"], 1)

    def test_real_command_failure(self):
        rc = self.run_cli(["--grace", "0", "--", sys.executable, "-c", "raise SystemExit(7)"])
        self.assertEqual(rc, 7)

    def test_clean_command_with_helper(self):
        script = "import subprocess,sys; subprocess.run([sys.executable,'-c','import time; time.sleep(.5)'],check=True)"
        rc = self.run_cli(["--grace", ".1", "--interval", ".05", "--require-child",
                           "--fail-on-survivors", "--", sys.executable, "-c", script])
        self.assertEqual(rc, 0)

    def test_refuse_overwrite(self):
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder, "existing")
            target.write_text("keep")
            with self.assertRaises(SystemExit):
                self.run_cli(["--json", str(target), "--", "no-command"])
            self.assertEqual(target.read_text(), "keep")

    def test_reject_invalid_interval(self):
        for flag, value in [("--interval", "0"), ("--grace", "nan"), ("--grace", "-1")]:
            with self.assertRaises(SystemExit):
                self.run_cli([flag, value, "--", "no-command"])


if __name__ == "__main__":
    unittest.main()
