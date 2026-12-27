#!/usr/bin/env python3
"""Automated unit and live integration tests for WhyIsItSlow v0.1 CLI and MCP server."""
from contextlib import redirect_stderr
import io
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import unittest

HERE = Path(__file__).resolve().parent
_SRC = str(HERE / "src")
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

from whyisitslow.formatters import scan_markdown  # noqa: E402
from whyisitslow.process import AmbientProcess, parse_ambient_ps, parse_etime  # noqa: E402
from whyisitslow.redactor import Redactor  # noqa: E402
from whyisitslow.scanner import scan_ambient, scan_exit_status  # noqa: E402

import why  # noqa: E402


def _make_proc(
    pid: int,
    ppid: int,
    command: str,
    *,
    uid: int = 501,
    tty: str = "??",
    stat: str = "S",
    etime_s: int = 120,
    rss_kib: int = 10240,
    lstart: str = "Sun Dec 20 21:07:43 2026",
) -> AmbientProcess:
    return AmbientProcess(
        uid=uid,
        pid=pid,
        ppid=ppid,
        pgid=pid,
        tty=tty,
        stat=stat,
        lstart=lstart,
        etime_s=etime_s,
        etime_raw="02:00",
        rss_kib=rss_kib,
        command=command,
    )


def _ps_alive(pid: int) -> bool:
    res = subprocess.run(
        ["/bin/ps", "-o", "stat=", "-p", str(pid)],
        capture_output=True,
        text=True,
        timeout=3,
    )
    if res.returncode == 1 and not res.stdout.strip():
        return False
    stat = res.stdout.strip()
    return bool(stat) and stat[0] not in "ZXx"


class ProcessParserTests(unittest.TestCase):
    def test_parse_etime_formats(self):
        self.assertEqual(parse_etime("00:05"), 5)
        self.assertEqual(parse_etime("21:58"), 21 * 60 + 58)
        self.assertEqual(parse_etime("03:54:55"), 3 * 3600 + 54 * 60 + 55)
        self.assertEqual(parse_etime("05-20:47:26"), 5 * 86400 + 20 * 3600 + 47 * 60 + 26)
        self.assertEqual(parse_etime(" 1:02:03 "), 3723)

    def test_parse_etime_invalid(self):
        for bad in ("", "abc", "12:60", "24:00:00", "1:2"):
            with self.assertRaises(ValueError):
                parse_etime(bad)

    def test_parse_ambient_ps_spaced_app_path(self):
        sample = (
            "  501  4242     1  4242 ??       S    Sun Dec 20 21:07:43 2026 "
            "01-02:03:04  65536 /Applications/Visual Studio Code.app/Contents/MacOS/Electron "
            "--ms-enable-electron-run-as-node /tmp/server.js --stdio\n"
            "    0     1     0     1 ??       Ss   Sun Dec 20 21:07:43 2026 "
            "05-20:47:41  19840 /sbin/launchd\n"
        )
        rows = parse_ambient_ps(sample)
        self.assertEqual(set(rows), {1, 4242})
        code_proc = rows[4242]
        self.assertEqual(code_proc.uid, 501)
        self.assertEqual(code_proc.ppid, 1)
        self.assertTrue(code_proc.detached_tty)
        self.assertEqual(code_proc.etime_s, 86400 + 2 * 3600 + 3 * 60 + 4)
        self.assertEqual(code_proc.rss_kib, 65536)
        self.assertTrue(
            code_proc.command.startswith("/Applications/Visual Studio Code.app/Contents/MacOS/Electron")
        )
        self.assertTrue(code_proc.command.endswith("--stdio"))


class RedactorTests(unittest.TestCase):
    def test_default_redaction_and_pid_mapping(self):
        fake_home = "/" + "Users/" + "alice"
        fake_tmp = "/" + "private/" + "var/" + "folders/ab/cd1234/T"
        fake_secret = "sk" + "-ant-testvalue999"
        fake_gh = "gho" + "_1234567890abcdef"
        cmd = (
            f"{fake_home}/bin/tool --tmpdir {fake_tmp}/work "
            f"--api-key {fake_secret} TOKEN={fake_gh} Bearer eyJhbGciOiJIUzI1NiJ9.abcdef12345.sig123456"
        )
        red = Redactor(redact=True, redact_pids=True, home=fake_home, tmpdir=fake_tmp)
        cleaned = red.command(cmd)
        self.assertNotIn("alice", cleaned)
        self.assertNotIn(fake_tmp, cleaned)
        self.assertNotIn(fake_secret, cleaned)
        self.assertNotIn(fake_gh, cleaned)
        self.assertIn("~/bin/tool", cleaned)
        self.assertIn("<TMPDIR>", cleaned)
        self.assertIn("<REDACTED>", cleaned)
        self.assertEqual(red.pid(1), "init(1)")
        self.assertEqual(red.pid(500), "P1")
        self.assertEqual(red.pid(600), "P2")
        self.assertEqual(red.pid(500), "P1")

    def test_no_redact_passthrough(self):
        raw = "--api-key demo-value-123"
        red = Redactor(redact=False, redact_pids=False)
        self.assertEqual(red.command(raw), raw)
        self.assertEqual(red.pid(42), 42)


class ClassifierMatrixTests(unittest.TestCase):
    def _scan_rows(self, rows_list, *, include_all=False, min_age_s=5.0, target_uid=501):
        table = {p.pid: p for p in rows_list}
        return scan_ambient(
            settle_ms=0,
            min_age_s=min_age_s,
            include_all=include_all,
            redact=True,
            redact_pids=True,
            target_uid=target_uid,
            self_pid=99999,
            snapshot_fn=lambda: table,
            sleep_fn=lambda _: None,
        )

    def test_macos_true_positives_and_exclusions(self):
        rows = [
            _make_proc(1, 0, "/sbin/launchd", uid=0),
            # True positives (HIGH)
            _make_proc(101, 1, "node @modelcontextprotocol/server-filesystem --stdio", rss_kib=20480),
            _make_proc(102, 1, "python3 -m pytest tests/", rss_kib=30720),
            _make_proc(103, 1, "git clone https://github.com/openai/plugins.git /tmp/plugins-clone-abc", rss_kib=15360),
            # True positives (MEDIUM)
            _make_proc(201, 1, "python3 my_dev_server.py", etime_s=60, rss_kib=8192),
            # Live agent host + duplicate MCP helpers (HIGH duplicate_live_helpers)
            _make_proc(299, 1, "-zsh", tty="ttys001", etime_s=4000, rss_kib=4096),
            _make_proc(300, 299, "codex app-server --listen unix:///tmp/codex.sock", tty="ttys001", etime_s=3600, rss_kib=50000),
            _make_proc(301, 300, "python3 /workspace/mcp_server.py", etime_s=90, rss_kib=16384),
            _make_proc(302, 300, "python3 /workspace/mcp_server.py", etime_s=30, rss_kib=16384),
            # Zombie under live dev parent (MEDIUM unreaped_zombie)
            _make_proc(303, 300, "python3 old_worker.py", stat="Z", etime_s=20, rss_kib=0),
            # False-positive exclusions
            _make_proc(401, 1, "tmux new-session -d"),
            _make_proc(402, 1, "/Applications/Visual Studio Code.app/Contents/MacOS/Electron"),
            _make_proc(403, 1, "/Applications/Visual Studio Code.app/Contents/Frameworks/Helper --stdio"),
            _make_proc(404, 1, "/System/Library/CoreServices/Finder.app/Contents/MacOS/Finder"),
            _make_proc(405, 1, "/opt/homebrew/bin/postgres -D /opt/homebrew/var/postgres"),
            _make_proc(406, 1, "/opt/homebrew/opt/ollama/bin/ollama serve"),
            _make_proc(407, 1, "codex app-server daemon pid-update-loop"),
            _make_proc(408, 1, "java org.gradle.launcher.daemon.bootstrap.GradleDaemon"),
            # Transient too-young orphan (dropped by min_age_s=5)
            _make_proc(501, 1, "node mcp_server.py --stdio", etime_s=2),
        ]
        report = self._scan_rows(rows)
        rules = [f["rule"] for f in report["findings"]]
        self.assertIn("orphaned_stdio_helper", rules)
        self.assertIn("orphaned_test_worker", rules)
        self.assertIn("stale_temp_clone", rules)
        self.assertIn("duplicate_live_helpers", rules)
        self.assertIn("detached_dev_runtime", rules)
        self.assertIn("unreaped_zombie", rules)
        self.assertNotIn("intentional_cache", rules)
        self.assertEqual(report["summary"]["high"], 4)
        self.assertEqual(report["summary"]["medium"], 2)
        self.assertEqual(report["summary"]["intentional_caches_seen"], 1)
        self.assertEqual(scan_exit_status(report, strict=True, fail_on="high"), 3)
        self.assertEqual(scan_exit_status(report, strict=False, fail_on="high"), 0)

        dup = next(f for f in report["findings"] if f["rule"] == "duplicate_live_helpers")
        self.assertEqual(dup["duplicate_count"], 2)
        self.assertEqual(dup["rss_kib"], 32768)
        self.assertEqual(dup["reclaimable_rss_kib"], 16384)

        all_report = self._scan_rows(rows, include_all=True)
        cache_findings = [f for f in all_report["findings"] if f["rule"] == "intentional_cache"]
        self.assertEqual(len(cache_findings), 1)
        self.assertEqual(cache_findings[0]["severity"], "info")

    def test_linux_systemd_user_subreaper_and_fail_on_medium(self):
        rows = [
            _make_proc(1, 0, "/sbin/init", uid=0),
            _make_proc(1200, 1, "/lib/systemd/systemd --user", uid=1000, etime_s=7200),
            _make_proc(1210, 1200, "typescript-language-server --stdio", uid=1000, etime_s=40),
            _make_proc(1211, 1200, "git fetch https://example.com/repo.git .tmp/plugins-clone-xyz", uid=1000, etime_s=20),
        ]
        report = self._scan_rows(rows, target_uid=1000)
        rules = {f["rule"] for f in report["findings"]}
        self.assertEqual(rules, {"orphaned_stdio_helper", "stale_temp_clone"})
        for f in report["findings"]:
            self.assertEqual(f["reaper_reason"], "systemd --user")

        med_only = [
            _make_proc(1, 0, "/sbin/init", uid=0),
            _make_proc(200, 1, "python3 worker_script.py", uid=1000, etime_s=30),
        ]
        med_report = self._scan_rows(med_only, target_uid=1000)
        self.assertEqual(med_report["summary"]["high"], 0)
        self.assertEqual(med_report["summary"]["medium"], 1)
        self.assertEqual(scan_exit_status(med_report, strict=True, fail_on="high"), 0)
        self.assertEqual(scan_exit_status(med_report, strict=True, fail_on="medium"), 3)

    def test_intentional_cache_never_fails_strict(self):
        rows = [
            _make_proc(1, 0, "/sbin/launchd", uid=0),
            _make_proc(700, 1, "java org.gradle.launcher.daemon.bootstrap.GradleDaemon", etime_s=300),
        ]
        report = self._scan_rows(rows, include_all=True)
        self.assertEqual(report["summary"]["high"], 0)
        self.assertEqual(report["summary"]["medium"], 0)
        self.assertEqual(report["summary"]["info"], 1)
        self.assertEqual(scan_exit_status(report, strict=True, fail_on="medium"), 0)

    def test_four_way_duplicate_reclaimable_rss_and_ws_transport_label(self):
        rows = [
            _make_proc(1, 0, "/sbin/launchd", uid=0),
            _make_proc(100, 1, "-zsh", tty="ttys001", etime_s=7200, rss_kib=4096),
            _make_proc(200, 100, "codex app-server --listen unix:///tmp/host.sock", tty="ttys001", etime_s=3600, rss_kib=60000),
            # 4x duplicate helpers with asymmetric RSS: max is 20480 KiB (20 MiB), 3 excess total 49152 KiB (48 MiB).
            _make_proc(201, 200, "python3 /workspace/docs-mcp/server.py --stdio", etime_s=900, rss_kib=16384),
            _make_proc(202, 200, "python3 /workspace/docs-mcp/server.py --stdio", etime_s=600, rss_kib=20480),
            _make_proc(203, 200, "python3 /workspace/docs-mcp/server.py --stdio", etime_s=300, rss_kib=16384),
            _make_proc(204, 200, "python3 /workspace/docs-mcp/server.py --stdio", etime_s=60, rss_kib=16384),
            # 4x uniform duplicates: total 128 MiB, 3 excess = 96 MiB.
            _make_proc(211, 200, "node /workspace/search-mcp/index.js --stdio", etime_s=900, rss_kib=32768),
            _make_proc(212, 200, "node /workspace/search-mcp/index.js --stdio", etime_s=600, rss_kib=32768),
            _make_proc(213, 200, "node /workspace/search-mcp/index.js --stdio", etime_s=300, rss_kib=32768),
            _make_proc(214, 200, "node /workspace/search-mcp/index.js --stdio", etime_s=60, rss_kib=32768),
            # Orphaned WebSocket agent server vs genuine stdio helper.
            _make_proc(301, 1, "codex app-server --listen ws://127.0.0.1:61200", tty="??", etime_s=1200, rss_kib=36864),
            _make_proc(302, 1, "node /workspace/lint-mcp/server.js --stdio", tty="??", etime_s=120, rss_kib=12288),
        ]
        report = self._scan_rows(rows)
        dups = [f for f in report["findings"] if f["rule"] == "duplicate_live_helpers"]
        self.assertEqual(len(dups), 2)
        docs_dup = next(f for f in dups if "docs-mcp" in f["command"])
        self.assertEqual(docs_dup["duplicate_count"], 4)
        self.assertEqual(docs_dup["excess_count"], 3)
        self.assertEqual(docs_dup["rss_kib"], 69632)
        self.assertEqual(docs_dup["reclaimable_rss_kib"], 49152)
        self.assertEqual(docs_dup["reclaimable_rss_mib"], 48.0)

        search_dup = next(f for f in dups if "search-mcp" in f["command"])
        self.assertEqual(search_dup["duplicate_count"], 4)
        self.assertEqual(search_dup["excess_count"], 3)
        self.assertEqual(search_dup["rss_kib"], 131072)
        self.assertEqual(search_dup["reclaimable_rss_kib"], 98304)
        self.assertEqual(search_dup["reclaimable_rss_mib"], 96.0)

        orphans = [f for f in report["findings"] if f["rule"] == "orphaned_stdio_helper"]
        ws_orphan = next(f for f in orphans if "ws://" in f["command"])
        stdio_orphan = next(f for f in orphans if "lint-mcp" in f["command"])
        self.assertEqual(ws_orphan["transport"], "websocket")
        self.assertEqual(ws_orphan["detail_label"], "orphaned agent/WebSocket server")
        self.assertEqual(stdio_orphan["transport"], "stdio")
        self.assertEqual(stdio_orphan["detail_label"], "orphaned stdio helper")

        md = scan_markdown(report)
        self.assertIn("3 excess, reclaimable ~48.00 MiB", md)
        self.assertIn("3 excess, reclaimable ~96.00 MiB", md)
        self.assertIn("orphaned agent/WebSocket server", md)
        self.assertIn("orphaned stdio helper", md)

    def test_cli_module_help_smoke(self):
        env = dict(os.environ, PYTHONPATH=str(HERE / "src"), PYTHONDONTWRITEBYTECODE="1")
        for sub in ([], ["scan"], ["check"], ["mcp"]):
            res = subprocess.run(
                [sys.executable, "-m", "whyisitslow", *sub, "--help"],
                env=env,
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertIn("usage:", res.stdout.lower())


class LiveMacOSIntegrationTests(unittest.TestCase):
    def test_live_scan_detects_detached_dummy_stdio_helper(self):
        dummy_pid = None
        marker = "--why-test-dummy-mcp"
        with tempfile.TemporaryDirectory(prefix="why-v01-scan-") as folder:
            pid_file = Path(folder) / "dummy.pid"
            launcher = (
                "import pathlib, subprocess, sys\n"
                "p = subprocess.Popen("
                f"[sys.executable, '-c', 'import time; time.sleep(60)', '{marker}', '--stdio'], "
                "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, "
                "start_new_session=True)\n"
                f"pathlib.Path({str(pid_file)!r}).write_text(str(p.pid), encoding='utf-8')\n"
            )
            try:
                subprocess.run(
                    [sys.executable, "-c", launcher],
                    check=True,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                deadline = time.monotonic() + 3.0
                while not pid_file.exists() and time.monotonic() < deadline:
                    time.sleep(0.02)
                dummy_pid = int(pid_file.read_text(encoding="utf-8").strip())
                time.sleep(0.1)
                self.assertTrue(_ps_alive(dummy_pid))

                res = subprocess.run(
                    [
                        sys.executable,
                        str(HERE / "why.py"),
                        "scan",
                        "--json",
                        "--strict",
                        "--min-age",
                        "0",
                        "--settle-ms",
                        "50",
                    ],
                    capture_output=True,
                    text=True,
                    timeout=15,
                )
                self.assertEqual(res.returncode, 3, res.stderr)
                report = json.loads(res.stdout)
                matches = [
                    f for f in report["findings"]
                    if f["rule"] == "orphaned_stdio_helper" and marker in f["command"]
                ]
                self.assertTrue(matches, f"Expected dummy helper in findings: {report['findings']}")
            finally:
                if dummy_pid is not None:
                    try:
                        os.kill(dummy_pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    wait_until = time.monotonic() + 3.0
                    while _ps_alive(dummy_pid) and time.monotonic() < wait_until:
                        time.sleep(0.02)
                    self.assertFalse(_ps_alive(dummy_pid))

    def test_live_mcp_stdio_handshake_tools_and_eof_exit(self):
        with subprocess.Popen(
            [sys.executable, "-W", "error::ResourceWarning", str(HERE / "why.py"), "mcp"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        ) as proc:
            try:
                def send(obj):
                    assert proc.stdin is not None
                    proc.stdin.write(json.dumps(obj) + "\n")
                    proc.stdin.flush()

                def recv():
                    assert proc.stdout is not None
                    line = proc.stdout.readline()
                    self.assertTrue(line, "Unexpected EOF from why mcp")
                    return json.loads(line)

                send({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}})
                init = recv()
                self.assertEqual(init["result"]["serverInfo"]["name"], "whyisitslow")

                send({"jsonrpc": "2.0", "method": "notifications/initialized"})
                send({"jsonrpc": "2.0", "id": 2, "method": "ping"})
                self.assertEqual(recv()["result"], {})

                send({"jsonrpc": "2.0", "id": 3, "method": "tools/list"})
                tools = recv()["result"]["tools"]
                self.assertEqual([t["name"] for t in tools], ["scan_leaks"])
                scan_ann = tools[0]["annotations"]
                self.assertIs(scan_ann["readOnlyHint"], True)
                self.assertIs(scan_ann["destructiveHint"], False)
                self.assertIs(scan_ann["openWorldHint"], False)

                send({
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "tools/call",
                    "params": {
                        "name": "scan_leaks",
                        "arguments": {"settle_ms": 20, "min_age_s": 5, "redact_pids": True},
                    },
                })
                scan_resp = recv()
                self.assertFalse(scan_resp["result"]["isError"])
                structured = scan_resp["result"]["structuredContent"]
                self.assertTrue(structured["read_only"])
                self.assertTrue(structured["redacted"])
                self.assertTrue(structured["pids_redacted"])
                self.assertIn("total_leak_rss_mib", structured["summary"])

                send({
                    "jsonrpc": "2.0",
                    "id": 5,
                    "method": "tools/call",
                    "params": {
                        "name": "check_command",
                        "arguments": {
                            "command": [sys.executable, "-c", "pass"],
                            "grace_s": 0.05,
                            "interval_s": 0.02,
                            "timeout_s": 5,
                        },
                    },
                })
                denied_resp = recv()
                self.assertIn("error", denied_resp)
                self.assertEqual(denied_resp["error"]["code"], -32602)
                self.assertIn("disabled by default", denied_resp["error"]["message"])

                assert proc.stdin is not None
                proc.stdin.close()
                rc = proc.wait(timeout=5)
                stderr_text = proc.stderr.read() if proc.stderr else ""
                self.assertEqual(rc, 0, stderr_text)
                self.assertEqual(stderr_text, "")
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()
                for stream in (proc.stdin, proc.stdout, proc.stderr):
                    if stream is not None and not stream.closed:
                        stream.close()

    def test_live_mcp_opt_in_check_command_and_allowlist(self):
        with subprocess.Popen(
            [
                sys.executable,
                "-W",
                "error::ResourceWarning",
                str(HERE / "why.py"),
                "mcp",
                "--allow-check-command",
                "--allow-command",
                sys.executable,
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        ) as proc:
            try:
                def send(obj):
                    assert proc.stdin is not None
                    proc.stdin.write(json.dumps(obj) + "\n")
                    proc.stdin.flush()

                def recv():
                    assert proc.stdout is not None
                    line = proc.stdout.readline()
                    self.assertTrue(line, "Unexpected EOF from why mcp")
                    return json.loads(line)

                send({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
                by_name = {t["name"]: t for t in recv()["result"]["tools"]}
                self.assertEqual(set(by_name), {"scan_leaks", "check_command"})
                chk_ann = by_name["check_command"]["annotations"]
                self.assertIs(chk_ann["readOnlyHint"], False)
                self.assertIs(chk_ann["destructiveHint"], True)
                self.assertIs(chk_ann["openWorldHint"], True)

                send({
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {
                        "name": "check_command",
                        "arguments": {
                            "command": [sys.executable, "-c", "pass"],
                            "grace_s": 0.05,
                            "interval_s": 0.02,
                            "timeout_s": 5,
                        },
                    },
                })
                ok_resp = recv()
                self.assertFalse(ok_resp["result"]["isError"])
                self.assertEqual(ok_resp["result"]["structuredContent"]["verdict"], "none_observed")

                send({
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {
                        "name": "check_command",
                        "arguments": {"command": ["/usr/bin/true"]},
                    },
                })
                blocked_resp = recv()
                self.assertTrue(blocked_resp["result"]["isError"])
                self.assertIn("allowlist", blocked_resp["result"]["content"][0]["text"])

                assert proc.stdin is not None
                proc.stdin.close()
                rc = proc.wait(timeout=5)
                stderr_text = proc.stderr.read() if proc.stderr else ""
                self.assertEqual(rc, 0, stderr_text)
                self.assertEqual(stderr_text, "")
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()
                for stream in (proc.stdin, proc.stdout, proc.stderr):
                    if stream is not None and not stream.closed:
                        stream.close()

    def test_mcp_disable_flag_overrides_env(self):
        env = dict(os.environ, WHYISITSLOW_MCP_ALLOW_CHECK_COMMAND="1")
        with subprocess.Popen(
            [
                sys.executable,
                "-W",
                "error::ResourceWarning",
                str(HERE / "why.py"),
                "mcp",
                "--disable-check-command",
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        ) as proc:
            try:
                assert proc.stdin is not None and proc.stdout is not None
                proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}) + "\n")
                proc.stdin.flush()
                tools = json.loads(proc.stdout.readline())["result"]["tools"]
                self.assertEqual([t["name"] for t in tools], ["scan_leaks"])
                proc.stdin.close()
                rc = proc.wait(timeout=5)
                stderr_text = proc.stderr.read() if proc.stderr else ""
                self.assertEqual(rc, 0, stderr_text)
                self.assertEqual(stderr_text, "")
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()
                for stream in (proc.stdin, proc.stdout, proc.stderr):
                    if stream is not None and not stream.closed:
                        stream.close()

    def test_legacy_and_check_subcommand_parity(self):
        with tempfile.TemporaryDirectory() as folder:
            legacy_js = Path(folder) / "legacy.json"
            check_js = Path(folder) / "check.json"
            worker = str(HERE / "examples" / "worker.py")
            with redirect_stderr(io.StringIO()):
                rc_legacy = why.main([
                    "--grace", "0.15", "--interval", "0.04",
                    "--fail-on-survivors", "--json", str(legacy_js),
                    "--", sys.executable, worker, "before",
                ])
                rc_check = why.main([
                    "check", "--grace", "0.15", "--interval", "0.04",
                    "--strict", "--json", str(check_js),
                    "--", sys.executable, worker, "before",
                ])
            self.assertEqual(rc_legacy, 3)
            self.assertEqual(rc_check, 3)
            d_leg = json.loads(legacy_js.read_text(encoding="utf-8"))
            d_chk = json.loads(check_js.read_text(encoding="utf-8"))
            self.assertEqual(d_leg["verdict"], "survivors_observed")
            self.assertEqual(d_chk["verdict"], "survivors_observed")
            self.assertEqual(d_leg["survivors"], 1)
            self.assertEqual(d_chk["survivors"], 1)


if __name__ == "__main__":
    unittest.main()
