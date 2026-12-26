"""Isolated Linux reproduction of openai/codex #16660. No model turn."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import signal
import socket
import subprocess as sp
import sys
import tempfile
import time

from websockets.sync.client import connect
from checkpoint import Checkpoint

HERE = Path(__file__).resolve().parent
# Record the root PID without patching why.py. exec preserves the PID.
LAUNCH = """import os,sys
with open('root','w') as f:
    print(os.getpid(), file=f)
os.execv(sys.argv[1],sys.argv[1:])
"""


def rpc(ws, seq, method, **params):
    ws.send(json.dumps(dict(id=seq, method=method, params=params)))
    deadline = time.monotonic() + 12
    while True:
        msg = json.loads(ws.recv(timeout=max(.01, deadline - time.monotonic())))
        if msg.get('id') == seq:
            if 'error' in msg:
                raise RuntimeError(msg['error'])
            return msg['result']


def client(url):
    deadline = time.monotonic() + 12
    while True:
        try:
            ws = connect(url, proxy=None, open_timeout=3, close_timeout=2)
            break
        except OSError:
            if time.monotonic() > deadline:
                raise
            time.sleep(.05)
    rpc(ws, 1, 'initialize', clientInfo=dict(name="shutdown-check", version="0.1"))
    ws.send(json.dumps(dict(method='initialized')))
    return ws


def ps_alive(pid, parent):
    # Cross-check via an independently logged PID and ps, without why.snapshot.
    result = sp.run(['ps', '-o', 'ppid=,stat=', '-p', str(pid)], text=True,
                    capture_output=True, timeout=3)
    if result.returncode == 1 and not result.stdout.strip() and not result.stderr.strip():
        return False
    result.check_returncode()
    ppid, stat = result.stdout.split()
    if stat[0] in 'ZXx':
        return False
    if int(ppid) != parent:
        raise RuntimeError("Probe changed parent or PID was recycled")
    return True


def exercise(url, tmp, root, unsubscribe, duration, budget):
    log = tmp / 'hello'
    with client(url) as a:
        tracker = Checkpoint(root)
        tid = rpc(a, 2, 'thread/start', cwd=str(tmp))['thread']['id']
        deadline = time.monotonic() + 12
        while not log.exists() or not log.read_text().strip():
            if time.monotonic() > deadline:
                raise RuntimeError("No MCP tools/list handshake")
            tracker.sample()
            time.sleep(.05)
        time.sleep(.4)
        pid = int(log.read_text().splitlines()[0])
        if not ps_alive(pid, root) or tid not in rpc(a, 3, 'thread/loaded/list')['data']:
            raise RuntimeError("Missing initial live state")
        tracker.mark()
        if not any(k[0] == pid for k in tracker.cohort):
            raise RuntimeError("Checkpoint missed known helper at start")
        if unsubscribe:
            result = rpc(a, 4, 'thread/unsubscribe', threadId=tid)
            if result['status'] != 'unsubscribed':
                raise RuntimeError(result)
    t0 = time.monotonic()
    samples = []
    with client(url) as b:
        points = sorted(set(t for t in [.3, 2, 5, 10, 30, 58, 63, duration] if t <= duration))
        for i, target in enumerate(points):
            time.sleep(max(0, t0 + target - time.monotonic()))
            loaded = tid in rpc(b, i+2, 'thread/loaded/list')['data']
            alive = ps_alive(pid, root)
            elapsed = time.monotonic() - t0
            check = tracker.check(elapsed, budget)
            match = (any(k[0] == pid for k in tracker.history.visible) == alive)
            samples.append(dict(time_s=round(elapsed, 3), thread_loaded=loaded,
                                probe_alive_ps=alive, probe_match=match, **check))
    return samples, pid


def accumulation(url, tmp, root, duration, budget):
    """Three different threads on a single Codex process. Never send a turn."""
    log = tmp / 'hello'
    pids, ids, samples = [], [], []
    all_threads = Checkpoint(root)
    began = time.monotonic()
    for cycle in range(1,4):
        with client(url) as a:
            tid = rpc(a, 2, 'thread/start', cwd=str(tmp))['thread']['id']
            ids.append(tid)
            deadline = time.monotonic() + 12
            while not log.exists() or len(log.read_text().splitlines()) < cycle:
                if time.monotonic() > deadline:
                    raise RuntimeError("No new MCP handshake")
                all_threads.sample()
                time.sleep(.05)
            time.sleep(.4)
            pids.append(int(log.read_text().splitlines()[-1]))
            if not ps_alive(pids[-1], root) or tid not in rpc(a, 3, 'thread/loaded/list')['data']:
                raise RuntimeError("Missing live state")
            all_threads.mark()
            if not any(k[0] == pids[-1] for k in all_threads.cohort):
                raise RuntimeError("Probe wasn't observed")
        t0 = time.monotonic()
        with client(url) as b:
            time.sleep(max(0, t0 + duration - time.monotonic()))
            loaded = rpc(b, 2, 'thread/loaded/list')['data']
            live = {pid for pid in pids if ps_alive(pid, root)}
            elapsed = time.monotonic() - t0
            check = all_threads.check(elapsed, budget)
            detected = {k[0] for k in all_threads.history.visible}
            samples.append(dict(cycle=cycle, elapsed_s=round(time.monotonic()-began, 3),
                                wait_s=round(elapsed, 3), threads_loaded=len(set(ids) & set(loaded)),
                                helpers_alive_ps=len(live), probe_match=live == detected, **check))
    return samples, pids


def trial(exe, unsubscribe, duration, delay, budget, repeat=False):
    with tempfile.TemporaryDirectory(prefix="shutdown-check-") as name:
        tmp = Path(name)
        env = dict(HOME=name, CODEX_HOME=name, PATH=os.environ['PATH'], LC_ALL='C',
                   TMPDIR=name, PYTHONDONTWRITEBYTECODE='1')
        version = sp.check_output([exe, '--version'], env=env, cwd=tmp,
                                  text=True, timeout=10).strip()
        conf = ('check_for_update_on_startup = false\nproject_doc_max_bytes = 0\n'
                'openai_base_url = "http://127.0.0.1:1/v1"\n')
        if delay is not None:
            conf += f'thread_unload_delay_secs = {delay}\n'
        conf += f'''[analytics]
enabled = false
[projects.{json.dumps(name)}]
trust_level = "trusted"
[mcp_servers.probe]
command = {json.dumps(sys.executable)}
args = {json.dumps([str(HERE / "probe.py"), str(tmp / "hello")])}
'''
        (tmp/'config.toml').write_text(conf)
        with socket.socket() as s:
            s.bind(('127.0.0.1', 0))
            url = f'ws://127.0.0.1:{s.getsockname()[1]}'
        argv = [sys.executable, str(HERE/'why.py'), '--grace', '2', '--interval', '.05',
                '--fail-on-survivors', '--require-child', '--json', 'original.json',
                '--', sys.executable, '-c', LAUNCH, str(exe), 'app-server', '--listen', url]
        with (tmp/'private.log').open('w') as trace:
            wrapper = sp.Popen(argv, env=env, cwd=tmp, stdin=sp.DEVNULL, stdout=trace,
                               stderr=trace, start_new_session=True)
            root = None
            try:
                deadline = time.monotonic() + 10
                while not (tmp/'root').exists() or not (tmp/'root').read_text().strip():
                    if time.monotonic() > deadline or wrapper.poll() is not None:
                        raise RuntimeError('Launch failed')
                    time.sleep(.02)
                root = int((tmp/'root').read_text())
                if repeat:
                    samples, pids = accumulation(url, tmp, root, duration, budget)
                else:
                    samples, pid = exercise(url, tmp, root, unsubscribe, duration, budget)
                    pids = [pid]
            finally:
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
        orig = json.loads((tmp/'original.json').read_text())
        with exe.open('rb') as binary:
            digest = hashlib.file_digest(binary, 'sha256').hexdigest()
        return dict(version=version, binary_sha256=digest,
                    action='three_disconnects' if repeat else ('unsubscribe' if unsubscribe else 'disconnect'),
                    unload_delay_config_s=delay, budget_s=budget, trace=samples,
                    original=orig, original_exit=wrapper.returncode,
                    helper_alive_after_shutdown=any(ps_alive(pid, root) for pid in pids))


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('codex', type=Path)
    p.add_argument('--unsubscribe', action='store_true')
    p.add_argument('--repeat', action='store_true', help='Three sessions on one server')
    p.add_argument('--duration', type=int, choices=range(5, 76), metavar='5..75', default=10)
    p.add_argument('--delay', type=int, choices=[0, 1, 60])
    p.add_argument('--budget', type=int, default=5)
    p.add_argument('--output', type=Path)
    p.add_argument('--strict', action='store_true', help='Exit 3 on observed overrun, 4 on conflicting evidence')
    args = p.parse_args()
    if not 0 <= args.budget <= args.duration:
        p.error('Budget must fall inside observation period')
    if args.repeat and (args.unsubscribe or args.duration > 15):
        p.error('Repeated sessions require disconnect and a duration of 5 to 15 seconds')
    out = trial(args.codex.resolve(), args.unsubscribe, args.duration, args.delay, args.budget, args.repeat)
    content = json.dumps(out, indent=2) + '\n'
    if args.output:
        with args.output.open('x') as f:
            f.write(content)
    else:
        print(content)

    if args.strict:
        if (out['original_exit'] or out['helper_alive_after_shutdown']
                or any(not x['probe_match'] or x['state'] == 'inconclusive'
                       for x in out['trace'])):
            sys.exit(4)
        if any(x['state'] == 'over_budget' for x in out['trace']):
            sys.exit(3)
