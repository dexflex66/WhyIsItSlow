#!/usr/bin/env python3
"""Offline reproduction and regression harness for the Codex app-server
subagent auto-subscription ownership leak on macOS and Linux.

No API key, account, model call, or external network traffic is required.
A loopback mock Responses server deterministically triggers `spawn_agent`
for both default `multi_agent_v1` and `multi_agent_v2` (ephemeral vs
persistent), while WhyIsItSlow's live Checkpoint compares descendant MCP
probes against independent `ps` checks and `thread/loaded/list`.
"""
import argparse
import hashlib
import http.server
import json
import os
from pathlib import Path
import signal
import socket
import subprocess as sp
import sys
import tempfile
import threading
import time

from websockets.sync.client import connect

from checkpoint import Checkpoint

HERE = Path(__file__).resolve().parent

# Preserve PID so why.py watches the exact codex app-server process.
LAUNCH = """import os, sys
with open('root', 'w', encoding='utf-8') as f:
    print(os.getpid(), file=f)
os.execv(sys.argv[1], sys.argv[1:])
"""

SCENARIOS = {
    "v2-persist-unsub": dict(
        v2=True, ephemeral=False, action="unsubscribe", observer=False,
        expected_bug=False, description="Control: MAv2 persistent, explicit unsubscribe",
    ),
    "v2-persist-observer-disconnect": dict(
        v2=True, ephemeral=False, action="disconnect", observer=True,
        expected_bug=False, description="Control: MAv2 persistent, passive observer stays connected after owner disconnect",
    ),
    "v2-ephemeral-disconnect": dict(
        v2=True, ephemeral=True, action="disconnect", observer=False,
        expected_bug=False, description="Control: MAv2 ephemeral, single client disconnects",
    ),
    "v1-default-unsub": dict(
        v2=False, ephemeral=False, action="unsubscribe", observer=False,
        expected_bug=True, description="Defect: default Codex (MAv1), explicit unsubscribe leaves subagent + MCP alive",
    ),
    "v2-ephemeral-unsub": dict(
        v2=True, ephemeral=True, action="unsubscribe", observer=False,
        expected_bug=True, description="Defect: MAv2 ephemeral, explicit unsubscribe leaves subagent + MCP alive",
    ),
    "v1-default-observer-disconnect": dict(
        v2=False, ephemeral=False, action="disconnect", observer=True,
        expected_bug=True, description="Defect: default Codex (MAv1), passive observer pins subagent + MCP after owner disconnect",
    ),
    "v2-ephemeral-observer-disconnect": dict(
        v2=True, ephemeral=True, action="disconnect", observer=True,
        expected_bug=True, description="Defect: MAv2 ephemeral, passive observer pins subagent + MCP after owner disconnect",
    ),
}

SPAWN_MARKER = "SPAWN_MARKER"
CHILD_MARKER = "CHILD_TASK_MARKER"


def _sse_body(events):
    return "".join(
        f"event: {ev['type']}\ndata: {json.dumps(ev)}\n\n" for ev in events
    ).encode("utf-8")


def build_responses_payload(body: dict, call_index: int, worker_num: int) -> tuple[bytes, bool]:
    """Return (SSE bytes, triggered_spawn) for one mock /v1/responses request."""
    inp_str = json.dumps(body.get("input", []))
    tools = body.get("tools", [])
    has_v2 = any(t.get("name") == "collaboration" for t in tools)
    has_v1 = any(t.get("name") == "multi_agent_v1" for t in tools)
    is_child = CHILD_MARKER in inp_str and "function_call_output" not in inp_str
    has_output = any(
        isinstance(item, dict) and item.get("type") == "function_call_output"
        for item in body.get("input", [])
    )
    if not is_child and not has_output and SPAWN_MARKER in inp_str:
        if has_v2:
            fc = {
                "type": "response.output_item.done",
                "item": {
                    "type": "function_call",
                    "call_id": f"call_spawn_{worker_num}",
                    "namespace": "collaboration",
                    "name": "spawn_agent",
                    "arguments": json.dumps({
                        "task_name": f"worker_{worker_num}",
                        "message": f"{CHILD_MARKER} reply ok",
                        "fork_turns": "none",
                    }),
                },
            }
        else:
            item = {
                "type": "function_call",
                "call_id": f"call_spawn_{worker_num}",
                "name": "spawn_agent",
                "arguments": json.dumps({"message": f"{CHILD_MARKER} reply ok"}),
            }
            if has_v1:
                item["namespace"] = "multi_agent_v1"
            fc = {"type": "response.output_item.done", "item": item}
        events = [
            {"type": "response.created", "response": {"id": f"r{call_index}"}},
            fc,
            {"type": "response.completed", "response": {"id": f"r{call_index}"}},
        ]
        return _sse_body(events), True

    events = [
        {"type": "response.created", "response": {"id": f"r{call_index}"}},
        {
            "type": "response.output_item.done",
            "item": {
                "type": "message",
                "role": "assistant",
                "id": f"m{call_index}",
                "phase": "final_answer",
                "content": [{"type": "output_text", "text": "done"}],
            },
        },
        {"type": "response.completed", "response": {"id": f"r{call_index}"}},
    ]
    return _sse_body(events), False


class MockResponsesServer:
    """Loopback-only HTTP/1.1 Responses SSE server that closes every connection."""

    def __init__(self):
        self.lock = threading.Lock()
        self.calls = 0
        self.spawns = 0
        owner = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format, *args):  # noqa: A002
                pass

            def do_GET(self):
                self.close_connection = True
                self.send_response(405)
                self.send_header("Connection", "close")
                self.send_header("Content-Length", "0")
                self.end_headers()

            def do_POST(self):
                self.close_connection = True
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length)
                body = json.loads(raw.decode("utf-8"))
                with owner.lock:
                    owner.calls += 1
                    idx = owner.calls
                    next_worker = owner.spawns + 1
                    payload, spawned = build_responses_payload(body, idx, next_worker)
                    if spawned:
                        owner.spawns += 1
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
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


def rpc(ws, seq: int, method: str, **params):
    ws.send(json.dumps({"id": seq, "method": method, "params": params}))
    deadline = time.monotonic() + 15
    while True:
        msg = json.loads(ws.recv(timeout=max(0.05, deadline - time.monotonic())))
        if msg.get("id") == seq:
            if "error" in msg:
                raise RuntimeError(f"RPC {method} error: {msg['error']}")
            return msg["result"]


def wait_turn_completed(ws, thread_id: str, timeout_s: float = 15.0):
    deadline = time.monotonic() + timeout_s
    while True:
        msg = json.loads(ws.recv(timeout=max(0.05, deadline - time.monotonic())))
        if msg.get("method") == "turn/completed":
            params = msg.get("params") or {}
            if params.get("threadId") == thread_id:
                return
        if time.monotonic() > deadline:
            raise TimeoutError(f"Timed out waiting for turn/completed on {thread_id}")


def connect_client(url: str, name: str, experimental: bool = True):
    deadline = time.monotonic() + 12
    while True:
        try:
            ws = connect(url, proxy=None, open_timeout=3, close_timeout=2)
            break
        except OSError:
            if time.monotonic() > deadline:
                raise
            time.sleep(0.05)
    params = {"clientInfo": {"name": name, "version": "0.1"}}
    if experimental:
        params["capabilities"] = {"experimentalApi": True}
    rpc(ws, 1, "initialize", **params)
    ws.send(json.dumps({"method": "initialized"}))
    return ws


def ps_alive(pid: int, parent: int) -> bool:
    result = sp.run(
        ["ps", "-o", "ppid=,stat=", "-p", str(pid)],
        text=True, capture_output=True, timeout=3,
    )
    if result.returncode == 1 and not result.stdout.strip() and not result.stderr.strip():
        return False
    result.check_returncode()
    ppid, stat = result.stdout.split()
    if stat[0] in "ZXx":
        return False
    if int(ppid) != parent:
        raise RuntimeError(f"Probe changed parent or PID recycled (got ppid={ppid}, expected {parent})")
    return True


def read_probe_pids(log: Path) -> list[int]:
    if not log.exists():
        return []
    return [int(line) for line in log.read_text(encoding="utf-8").splitlines() if line.strip()]


def wait_for_probe_count(log: Path, expected: int, tracker: Checkpoint, timeout_s: float = 15.0):
    deadline = time.monotonic() + timeout_s
    while len(read_probe_pids(log)) < expected:
        if time.monotonic() > deadline:
            raise RuntimeError(f"Expected {expected} MCP probe handshakes, saw {len(read_probe_pids(log))}")
        tracker.sample()
        time.sleep(0.04)


def run_single(url, tmp, root, cfg, duration, budget, observer_ws):
    log = tmp / "hello"
    tracker = Checkpoint(root)
    with connect_client(url, "owner-client") as owner:
        tid = rpc(owner, 2, "thread/start", cwd=str(tmp), ephemeral=cfg["ephemeral"])["thread"]["id"]
        rpc(owner, 3, "turn/start", threadId=tid, input=[{"type": "text", "text": f"{SPAWN_MARKER} please"}])
        wait_turn_completed(owner, tid, timeout_s=15.0)
        wait_for_probe_count(log, 2, tracker, timeout_s=12.0)
        time.sleep(0.4)
        pids = read_probe_pids(log)
        if len(pids) != 2:
            raise RuntimeError(f"Expected exactly 2 probe PIDs (parent + subagent), saw {len(pids)}")
        if not all(ps_alive(p, root) for p in pids):
            raise RuntimeError("Parent or subagent MCP probe exited before checkpoint mark")
        loaded_before = rpc(owner, 4, "thread/loaded/list")["data"]
        if tid not in loaded_before or len(loaded_before) != 2:
            raise RuntimeError(f"Expected parent + subagent loaded before teardown, got {len(loaded_before)} threads")
        child_ids = [x for x in loaded_before if x != tid]
        tracker.mark()
        cohort_pids = {k[0] for k in tracker.cohort}
        if not set(pids).issubset(cohort_pids):
            raise RuntimeError("Checkpoint missed one or more active MCP probes at mark")
        if cfg["action"] == "unsubscribe":
            result = rpc(owner, 5, "thread/unsubscribe", threadId=tid)
            if result["status"] != "unsubscribed":
                raise RuntimeError(f"Unexpected unsubscribe status: {result}")
            t0 = time.monotonic()
            samples = _poll_single(
                owner, t0, duration, budget, tid, child_ids, pids, root, tracker,
            )
            return samples, pids

    # disconnect path
    t0 = time.monotonic()
    if observer_ws is not None:
        samples = _poll_single(
            observer_ws, t0, duration, budget, tid, child_ids, pids, root, tracker,
        )
    else:
        with connect_client(url, "post-disconnect-observer") as obs:
            samples = _poll_single(
                obs, t0, duration, budget, tid, child_ids, pids, root, tracker,
            )
    return samples, pids


def _poll_single(ws, t0, duration, budget, parent_tid, child_ids, pids, root, tracker):
    points = sorted({t for t in (0.3, 2, 5, 10, 30, 58, 63, duration) if t <= duration})
    samples = []
    for i, target in enumerate(points):
        time.sleep(max(0.0, t0 + target - time.monotonic()))
        loaded = set(rpc(ws, 100 + i, "thread/loaded/list")["data"])
        live_ps = {p for p in pids if ps_alive(p, root)}
        elapsed = time.monotonic() - t0
        check = tracker.check(elapsed, budget)
        detected_probes = {k[0] for k in tracker.history.visible} & set(pids)
        parent_loaded = parent_tid in loaded
        child_loaded = len(set(child_ids) & loaded)
        tracked_loaded = (1 if parent_loaded else 0) + child_loaded
        probe_match = (
            detected_probes == live_ps
            and check["remaining"] == len(live_ps)
        )
        samples.append(dict(
            time_s=round(elapsed, 3),
            parent_loaded=parent_loaded,
            child_loaded=child_loaded,
            threads_loaded=tracked_loaded,
            helpers_alive_ps=len(live_ps),
            probe_match=probe_match,
            **check,
        ))
    return samples


def run_repeat(url, tmp, root, cfg, duration, budget, observer_ws):
    """Run three successive parent->subagent sessions on one app-server."""
    log = tmp / "hello"
    tracker = Checkpoint(root)
    all_pids: list[int] = []
    all_parent_ids: list[str] = []
    all_child_ids: list[str] = []
    samples = []
    began = time.monotonic()

    persistent_owner = connect_client(url, "persistent-owner") if cfg["action"] == "unsubscribe" else None
    try:
        for cycle in range(1, 4):
            owner_cm = None
            if persistent_owner is not None:
                owner = persistent_owner
            else:
                owner_cm = connect_client(url, f"owner-{cycle}")
                owner = owner_cm.__enter__()
            try:
                tid = rpc(owner, 10 * cycle + 2, "thread/start", cwd=str(tmp), ephemeral=cfg["ephemeral"])["thread"]["id"]
                all_parent_ids.append(tid)
                rpc(owner, 10 * cycle + 3, "turn/start", threadId=tid, input=[{"type": "text", "text": f"{SPAWN_MARKER} cycle {cycle}"}])
                wait_turn_completed(owner, tid, timeout_s=15.0)
                wait_for_probe_count(log, cycle * 2, tracker, timeout_s=12.0)
                time.sleep(0.4)
                pids = read_probe_pids(log)
                if len(pids) != cycle * 2:
                    raise RuntimeError(f"Cycle {cycle}: expected {cycle * 2} probe PIDs, got {len(pids)}")
                new_pids = pids[-2:]
                all_pids = pids
                if not all(ps_alive(p, root) for p in new_pids):
                    raise RuntimeError(f"Cycle {cycle}: active MCP probe exited before mark")
                loaded_before = set(rpc(owner, 10 * cycle + 4, "thread/loaded/list")["data"])
                known = set(all_parent_ids) | set(all_child_ids)
                new_children = sorted(loaded_before - known)
                if tid not in loaded_before or len(new_children) != 1:
                    raise RuntimeError(f"Cycle {cycle}: expected 1 new subagent thread, got {len(new_children)}")
                all_child_ids.extend(new_children)
                tracker.mark()
                cohort_pids = {k[0] for k in tracker.cohort}
                if not set(new_pids).issubset(cohort_pids):
                    raise RuntimeError(f"Cycle {cycle}: Checkpoint missed new MCP probes")
                if cfg["action"] == "unsubscribe":
                    result = rpc(owner, 10 * cycle + 5, "thread/unsubscribe", threadId=tid)
                    if result["status"] != "unsubscribed":
                        raise RuntimeError(f"Cycle {cycle}: unexpected unsubscribe status: {result}")
                    t0 = time.monotonic()
                    time.sleep(max(0.0, t0 + duration - time.monotonic()))
                    loaded = set(rpc(owner, 10 * cycle + 6, "thread/loaded/list")["data"])
                    elapsed = time.monotonic() - t0
            finally:
                if owner_cm is not None:
                    owner_cm.__exit__(None, None, None)

            if cfg["action"] == "disconnect":
                t0 = time.monotonic()
                time.sleep(max(0.0, t0 + duration - time.monotonic()))
                if observer_ws is not None:
                    loaded = set(rpc(observer_ws, 200 + cycle, "thread/loaded/list")["data"])
                else:
                    with connect_client(url, f"obs-{cycle}") as obs:
                        loaded = set(rpc(obs, 2, "thread/loaded/list")["data"])
                elapsed = time.monotonic() - t0

            live_ps = {p for p in all_pids if ps_alive(p, root)}
            check = tracker.check(elapsed, budget)
            detected_probes = {k[0] for k in tracker.history.visible} & set(all_pids)
            parents_loaded = len(set(all_parent_ids) & loaded)
            children_loaded = len(set(all_child_ids) & loaded)
            tracked_loaded = parents_loaded + children_loaded
            probe_match = (
                detected_probes == live_ps
                and check["remaining"] == len(live_ps)
            )
            samples.append(dict(
                cycle=cycle,
                elapsed_s=round(time.monotonic() - began, 3),
                wait_s=round(elapsed, 3),
                parents_loaded=parents_loaded,
                children_loaded=children_loaded,
                threads_loaded=tracked_loaded,
                helpers_alive_ps=len(live_ps),
                probe_match=probe_match,
                **check,
            ))
    finally:
        if persistent_owner is not None:
            persistent_owner.close()
    return samples, all_pids


def trial(exe: Path, scenario: str, duration: int, delay, budget: int, repeat: bool = False) -> dict:
    cfg = SCENARIOS[scenario]
    with MockResponsesServer() as mock, tempfile.TemporaryDirectory(prefix="why3-") as name:
        tmp = Path(name)
        sp.run(["git", "init", "-q", name], check=True)
        env = dict(
            HOME=name, CODEX_HOME=name, PATH=os.environ["PATH"],
            LC_ALL="C", TMPDIR=name, PYTHONDONTWRITEBYTECODE="1",
        )
        version = sp.check_output(
            [str(exe), "--version"], env=env, cwd=tmp, text=True, timeout=10
        ).strip()
        delay_line = f"thread_unload_delay_secs = {delay}\n" if delay is not None else ""
        v2_line = "multi_agent_v2 = true\n" if cfg["v2"] else "multi_agent_v2 = false\n"
        conf = (
            "check_for_update_on_startup = false\n"
            "project_doc_max_bytes = 0\n"
            'model = "gpt-5.2-codex"\n'
            'model_provider = "mock"\n'
            f"{delay_line}"
            'approvals_reviewer = "user"\n'
            "[model_providers.mock]\n"
            'name = "Mock"\n'
            f'base_url = "http://127.0.0.1:{mock.port}/v1"\n'
            'wire_api = "responses"\n'
            "supports_websockets = false\n"
            "[agents]\n"
            "max_depth = 3\n"
            "[features]\n"
            "enable_request_compression = false\n"
            "mcp_lazy_stdio_startup = false\n"
            "code_mode_host = false\n"
            "plugins = false\n"
            f"{v2_line}"
            "[analytics]\n"
            "enabled = false\n"
            f"[projects.{json.dumps(name)}]\n"
            'trust_level = "trusted"\n'
            "[mcp_servers.probe]\n"
            f"command = {json.dumps(sys.executable)}\n"
            f"args = {json.dumps([str(HERE / 'probe.py'), str(tmp / 'hello')])}\n"
        )
        (tmp / "config.toml").write_text(conf, encoding="utf-8")
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            url = f"ws://127.0.0.1:{sock.getsockname()[1]}"

        argv = [
            sys.executable, str(HERE / "why.py"),
            "--grace", "2", "--interval", ".05",
            "--fail-on-survivors", "--require-child",
            "--json", "original.json",
            "--", sys.executable, "-c", LAUNCH, str(exe), "app-server", "--listen", url,
        ]
        observer_ws = None
        root = None
        pids = []
        with (tmp / "private.log").open("w", encoding="utf-8") as trace:
            wrapper = sp.Popen(
                argv, env=env, cwd=tmp, stdin=sp.DEVNULL, stdout=trace,
                stderr=trace, start_new_session=True,
            )
            try:
                deadline = time.monotonic() + 12
                while not (tmp / "root").exists() or not (tmp / "root").read_text(encoding="utf-8").strip():
                    if time.monotonic() > deadline or wrapper.poll() is not None:
                        raise RuntimeError("app-server launch failed")
                    time.sleep(0.02)
                root = int((tmp / "root").read_text(encoding="utf-8"))
                if cfg["observer"]:
                    observer_ws = connect_client(url, "passive-observer", experimental=False)
                if repeat:
                    samples, pids = run_repeat(url, tmp, root, cfg, duration, budget, observer_ws)
                else:
                    samples, pids = run_single(url, tmp, root, cfg, duration, budget, observer_ws)
            finally:
                if observer_ws is not None:
                    try:
                        observer_ws.close()
                    except Exception:
                        pass
                if wrapper.poll() is None:
                    try:
                        if root and os.getpgid(root) == wrapper.pid:
                            os.kill(root, signal.SIGINT)
                    except ProcessLookupError:
                        pass
                    try:
                        wrapper.wait(timeout=12)
                    except sp.TimeoutExpired:
                        os.killpg(wrapper.pid, signal.SIGKILL)
                        wrapper.wait()
                        raise
        orig = json.loads((tmp / "original.json").read_text(encoding="utf-8"))
        with exe.open("rb") as binary:
            digest = hashlib.file_digest(binary, "sha256").hexdigest()
        with mock.lock:
            mock_calls = mock.calls
            mock_spawns = mock.spawns
        return dict(
            version=version,
            platform=sys.platform,
            binary_sha256=digest,
            scenario=scenario,
            multi_agent_v2=cfg["v2"],
            ephemeral=cfg["ephemeral"],
            action=cfg["action"],
            observer_client=cfg["observer"],
            expected_bug=cfg["expected_bug"],
            repeat=repeat,
            unload_delay_config_s=delay,
            duration_s=duration,
            budget_s=budget,
            mock_model_calls=mock_calls,
            mock_spawns=mock_spawns,
            trace=samples,
            original=orig,
            original_exit=wrapper.returncode,
            helper_alive_after_shutdown=any(ps_alive(p, root) for p in pids),
        )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("codex", type=Path)
    parser.add_argument("--scenario", choices=sorted(SCENARIOS), required=True)
    parser.add_argument("--repeat", action="store_true", help="Run three sessions on one app-server")
    parser.add_argument("--duration", type=int, choices=range(3, 76), metavar="3..75", default=5)
    parser.add_argument("--delay", type=int, choices=[0, 1, 60])
    parser.add_argument("--budget", type=int, default=3)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--strict", action="store_true", help="Exit 3 on over_budget, 4 on inconclusive/mismatch")
    args = parser.parse_args()

    if not 0 <= args.budget <= args.duration:
        parser.error("Budget must fall inside observation duration")
    if args.repeat and args.duration > 15:
        parser.error("Repeated sessions require duration <= 15 s")

    out = trial(args.codex.resolve(), args.scenario, args.duration, args.delay, args.budget, args.repeat)
    content = json.dumps(out, indent=2) + "\n"
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        with args.output.open("x", encoding="utf-8") as fh:
            fh.write(content)
    else:
        print(content)

    if args.strict:
        if (
            out["original_exit"] != 0
            or out["helper_alive_after_shutdown"]
            or any(not x["probe_match"] or x["state"] == "inconclusive" for x in out["trace"])
        ):
            sys.exit(4)
        if any(x["state"] == "over_budget" for x in out["trace"]):
            sys.exit(3)


if __name__ == "__main__":
    main()
