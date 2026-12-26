#!/usr/bin/env python3
"""Evaluate Claude Code CLI MCP stdio helper lifecycle on macOS using WhyIsItSlow.

Uses a loopback-only mock Anthropic /v1/messages endpoint with --bare mode,
--strict-mcp-config, --no-session-persistence, and a dummy API key.
No external network traffic or personal credentials are used.
"""
import argparse
import hashlib
import http.server
import json
import os
from pathlib import Path
import signal
import subprocess as sp
import sys
import tempfile
import threading
import time

from checkpoint import Checkpoint

HERE = Path(__file__).resolve().parent


def _sse_message_events(text: str, msg_id: str) -> bytes:
    events = [
        ("message_start", {
            "type": "message_start",
            "message": {
                "id": msg_id, "type": "message", "role": "assistant", "model": "mock-claude",
                "content": [], "stop_reason": None, "stop_sequence": None,
                "usage": {"input_tokens": 10, "output_tokens": 1},
            },
        }),
        ("content_block_start", {
            "type": "content_block_start", "index": 0,
            "content_block": {"type": "text", "text": ""},
        }),
        ("content_block_delta", {
            "type": "content_block_delta", "index": 0,
            "delta": {"type": "text_delta", "text": text},
        }),
        ("content_block_stop", {"type": "content_block_stop", "index": 0}),
        ("message_delta", {
            "type": "message_delta",
            "delta": {"stop_reason": "end_turn", "stop_sequence": None},
            "usage": {"output_tokens": 2},
        }),
        ("message_stop", {"type": "message_stop"}),
    ]
    return "".join(f"event: {name}\ndata: {json.dumps(data)}\n\n" for name, data in events).encode("utf-8")


class MockAnthropicServer:
    def __init__(self):
        self.lock = threading.Lock()
        self.calls = 0
        self.paths: list[str] = []
        owner = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format, *args):  # noqa: A002
                pass

            def do_POST(self):
                self.close_connection = True
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length)
                body = json.loads(raw.decode("utf-8")) if raw else {}
                with owner.lock:
                    owner.calls += 1
                    idx = owner.calls
                    owner.paths.append(self.path.split("?", 1)[0])
                if body.get("stream"):
                    payload = _sse_message_events("ok", f"msg_mock_{idx}")
                    ctype = "text/event-stream"
                else:
                    payload = json.dumps({
                        "id": f"msg_mock_{idx}",
                        "type": "message",
                        "role": "assistant",
                        "model": body.get("model", "mock-claude"),
                        "content": [{"type": "text", "text": "ok"}],
                        "stop_reason": "end_turn",
                        "stop_sequence": None,
                        "usage": {"input_tokens": 10, "output_tokens": 2},
                    }).encode("utf-8")
                    ctype = "application/json"
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Connection", "close")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def do_GET(self):
                self.close_connection = True
                payload = b"{}"
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Connection", "close")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    @property
    def port(self) -> int:
        return self.server.server_address[1]

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, exc_type, exc, tb):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)


def ps_alive(pid: int) -> bool:
    result = sp.run(
        ["ps", "-o", "stat=", "-p", str(pid)],
        text=True, capture_output=True, timeout=3,
    )
    if result.returncode == 1 and not result.stdout.strip() and not result.stderr.strip():
        return False
    result.check_returncode()
    stat = result.stdout.strip()
    return bool(stat) and stat[0] not in "ZXx"


def read_probe_pids(log: Path) -> list[int]:
    if not log.exists():
        return []
    return [int(line) for line in log.read_text(encoding="utf-8").splitlines() if line.strip()]


def run_oneshot(exe: Path, mock_port: int) -> dict:
    with tempfile.TemporaryDirectory(prefix="why3-claude-") as name:
        tmp = Path(name)
        log = tmp / "hello"
        mcp_cfg = tmp / "mcp.json"
        mcp_cfg.write_text(json.dumps({
            "mcpServers": {
                "probe": {
                    "command": sys.executable,
                    "args": [str(HERE / "probe.py"), str(log)],
                }
            }
        }), encoding="utf-8")
        env = dict(
            HOME=name,
            PATH=os.environ["PATH"],
            LC_ALL="C",
            TMPDIR=name,
            PYTHONDONTWRITEBYTECODE="1",
            ANTHROPIC_BASE_URL=f"http://127.0.0.1:{mock_port}",
            ANTHROPIC_API_KEY="mock-local-anthropic-test-token",
            CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1",
            DISABLE_AUTOUPDATER="1",
        )
        out_json = tmp / "why.json"
        cmd = [
            sys.executable, str(HERE / "why.py"),
            "--grace", "2", "--interval", ".05",
            "--require-child", "--fail-on-survivors",
            "--json", str(out_json),
            "--",
            str(exe), "--bare", "--strict-mcp-config",
            "--mcp-config", str(mcp_cfg),
            "--no-session-persistence",
            "--model", "claude-sonnet-4-5",
            "-p", "Say ok",
        ]
        t0 = time.monotonic()
        res = sp.run(cmd, env=env, cwd=tmp, stdin=sp.DEVNULL, capture_output=True, text=True, timeout=45)
        elapsed = round(time.monotonic() - t0, 3)
        pids = read_probe_pids(log)
        why_report = json.loads(out_json.read_text(encoding="utf-8")) if out_json.exists() else None
        return dict(
            mode="oneshot_print",
            elapsed_s=elapsed,
            wrapper_exit=res.returncode,
            probe_handshakes=len(pids),
            probes_alive_after_exit=sum(ps_alive(p) for p in pids),
            output_received=bool(res.stdout.strip()),
            output_has_ok=("ok" in res.stdout.lower()),
            stderr_nonempty=bool(res.stderr.strip()),
            original=why_report,
        )


def run_stream_json_session(exe: Path, mock_port: int) -> dict:
    """Start a persistent stream-json Claude session, run 2 turns, observe live Checkpoint."""
    with tempfile.TemporaryDirectory(prefix="why3-claude-stream-") as name:
        tmp = Path(name)
        log = tmp / "hello"
        mcp_cfg = tmp / "mcp.json"
        mcp_cfg.write_text(json.dumps({
            "mcpServers": {
                "probe": {
                    "command": sys.executable,
                    "args": [str(HERE / "probe.py"), str(log)],
                }
            }
        }), encoding="utf-8")
        env = dict(
            HOME=name,
            PATH=os.environ["PATH"],
            LC_ALL="C",
            TMPDIR=name,
            PYTHONDONTWRITEBYTECODE="1",
            ANTHROPIC_BASE_URL=f"http://127.0.0.1:{mock_port}",
            ANTHROPIC_API_KEY="mock-local-anthropic-test-token",
            CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1",
            DISABLE_AUTOUPDATER="1",
        )
        cmd = [
            str(exe), "--bare", "--strict-mcp-config",
            "--mcp-config", str(mcp_cfg),
            "--no-session-persistence",
            "--model", "claude-sonnet-4-5",
            "--input-format", "stream-json",
            "--output-format", "stream-json",
            "--verbose",
            "-p",
        ]
        proc = sp.Popen(
            cmd, env=env, cwd=tmp,
            stdin=sp.PIPE, stdout=sp.PIPE, stderr=sp.PIPE,
            text=True, start_new_session=True,
        )
        turns_completed = 0
        observations = []
        try:
            tracker = Checkpoint(proc.pid)
            for turn_idx in (1, 2):
                msg = json.dumps({
                    "type": "user",
                    "message": {"role": "user", "content": f"Turn {turn_idx}: say ok"},
                })
                assert proc.stdin is not None
                proc.stdin.write(msg + "\n")
                proc.stdin.flush()
                deadline = time.monotonic() + 20
                while time.monotonic() < deadline:
                    line = proc.stdout.readline() if proc.stdout else ""
                    if not line:
                        break
                    tracker.sample()
                    try:
                        ev = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if ev.get("type") == "result":
                        turns_completed += 1
                        break
                pids = read_probe_pids(log)
                if pids:
                    tracker.mark()
                time.sleep(0.5)
                chk = tracker.check(0.5, 5.0) if tracker.cohort is not None else None
                observations.append(dict(
                    turn=turn_idx,
                    probe_handshakes=len(pids),
                    probes_alive_ps=sum(ps_alive(p) for p in pids),
                    checkpoint=chk,
                ))
            # Close stdin to signal clean EOF exit.
            assert proc.stdin is not None
            proc.stdin.close()
            proc.wait(timeout=10)
        except Exception as exc:
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            try:
                proc.wait(timeout=5)
            except sp.TimeoutExpired:
                os.killpg(proc.pid, signal.SIGKILL)
                proc.wait()
            return dict(
                mode="stream_json_two_turns",
                error=type(exc).__name__,
                turns_completed=turns_completed,
                observations=observations,
            )
        finally:
            if proc.poll() is None:
                try:
                    os.killpg(proc.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
                try:
                    proc.wait(timeout=5)
                except sp.TimeoutExpired:
                    os.killpg(proc.pid, signal.SIGKILL)
                    proc.wait()
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream is not None and not stream.closed:
                    stream.close()
        pids = read_probe_pids(log)
        time.sleep(0.5)
        return dict(
            mode="stream_json_two_turns",
            exit_code=proc.returncode,
            turns_completed=turns_completed,
            probe_handshakes=len(pids),
            probes_alive_after_exit=sum(ps_alive(p) for p in pids),
            observations=observations,
        )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("claude", type=Path, help="Path to the claude executable")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()

    exe = args.claude.resolve()
    version = sp.check_output([str(exe), "--version"], text=True, timeout=10).strip()
    digest = hashlib.sha256(exe.read_bytes()).hexdigest()

    with MockAnthropicServer() as mock:
        oneshot = run_oneshot(exe, mock.port)
        stream = run_stream_json_session(exe, mock.port)
        with mock.lock:
            calls = mock.calls
            paths = sorted(set(mock.paths))

    report = dict(
        tool="claude-code",
        version=version,
        platform=sys.platform,
        binary_sha256=digest,
        mock_api_calls=calls,
        mock_api_paths=paths,
        oneshot=oneshot,
        stream_json=stream,
    )
    content = json.dumps(report, indent=2) + "\n"
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        with args.output.open("x", encoding="utf-8") as fh:
            fh.write(content)
    else:
        print(content)


if __name__ == "__main__":
    main()
