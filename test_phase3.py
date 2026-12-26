#!/usr/bin/env python3
"""Automated unit and integration tests for WhyIsItSlow Phase 3 (macOS + upstream)."""
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest
import urllib.request

from checkpoint import Checkpoint
import reproduce_phase3 as r3
import verify_phase3

HERE = Path(__file__).resolve().parent


class MockResponsesTests(unittest.TestCase):
    def test_v2_spawn_routing_and_completion(self):
        body = {
            "input": [{"type": "message", "role": "user", "content": r3.SPAWN_MARKER}],
            "tools": [{"type": "namespace", "name": "collaboration"}],
        }
        payload, spawned = r3.build_responses_payload(body, 1, 2)
        self.assertTrue(spawned)
        text = payload.decode("utf-8")
        self.assertIn('"namespace": "collaboration"', text)
        self.assertIn('"name": "spawn_agent"', text)
        self.assertIn("worker_2", text)
        self.assertIn(r3.CHILD_MARKER, text)

    def test_v1_spawn_routing(self):
        body = {
            "input": [{"type": "message", "role": "user", "content": r3.SPAWN_MARKER}],
            "tools": [{"type": "namespace", "name": "multi_agent_v1"}],
        }
        payload, spawned = r3.build_responses_payload(body, 1, 1)
        self.assertTrue(spawned)
        text = payload.decode("utf-8")
        self.assertIn('"namespace": "multi_agent_v1"', text)
        self.assertIn('"name": "spawn_agent"', text)

    def test_child_and_post_tool_return_final_answer(self):
        child_body = {
            "input": [{"type": "message", "role": "user", "content": r3.CHILD_MARKER}],
            "tools": [{"type": "namespace", "name": "collaboration"}],
        }
        payload_c, spawned_c = r3.build_responses_payload(child_body, 2, 2)
        self.assertFalse(spawned_c)
        self.assertIn("final_answer", payload_c.decode("utf-8"))

        post_body = {
            "input": [
                {"type": "message", "role": "user", "content": r3.SPAWN_MARKER},
                {"type": "function_call_output", "call_id": "call_spawn_1", "output": "{}"},
            ],
            "tools": [{"type": "namespace", "name": "collaboration"}],
        }
        payload_p, spawned_p = r3.build_responses_payload(post_body, 3, 2)
        self.assertFalse(spawned_p)
        self.assertIn("final_answer", payload_p.decode("utf-8"))

    def test_server_closes_connections_cleanly(self):
        with r3.MockResponsesServer() as mock:
            req = urllib.request.Request(
                f"http://127.0.0.1:{mock.port}/v1/responses",
                data=json.dumps({
                    "input": [{"role": "user", "content": "hi"}],
                    "tools": [],
                }).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                self.assertEqual(resp.headers.get("Connection"), "close")
                self.assertIn("response.completed", resp.read().decode("utf-8"))
            self.assertEqual(mock.calls, 1)
            self.assertEqual(mock.spawns, 0)


class LiveMacOSCheckpointTests(unittest.TestCase):
    def test_partial_release_and_reparenting_on_live_host(self):
        """Spawn two helpers under a live host; exit one while the other stays alive."""
        script = (
            "import os, subprocess, sys, time\n"
            "a = subprocess.Popen([sys.executable, '-c', 'import sys; sys.stdin.read()'], "
            "stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
            "b = subprocess.Popen([sys.executable, '-c', 'import sys; sys.stdin.read()'], "
            "stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
            "print(f'{a.pid} {b.pid}', flush=True)\n"
            "sys.stdin.readline()\n"
            "a.stdin.close(); a.wait()\n"
            "print('a_closed', flush=True)\n"
            "sys.stdin.readline()\n"
            "b.stdin.close(); b.wait()\n"
        )
        with subprocess.Popen(
            [sys.executable, "-c", script],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
        ) as host:
            try:
                tracker = Checkpoint(host.pid)
                pid_a, pid_b = map(int, host.stdout.readline().split())
                self.assertEqual(tracker.mark(), 2)
                host.stdin.write("release_a\n")
                host.stdin.flush()
                self.assertEqual(host.stdout.readline().strip(), "a_closed")
                chk = tracker.check(1.0, 0.5)
                self.assertEqual(chk["state"], "over_budget")
                self.assertEqual(chk["remaining"], 1)
                self.assertEqual(chk["observed"], 2)
                self.assertEqual({k[0] for k in tracker.cohort.intersection(tracker.history.visible)}, {pid_b})
                self.assertNotIn(pid_a, {k[0] for k in tracker.history.visible})
                host.stdin.write("release_b\n")
                host.stdin.flush()
                host.wait(timeout=5)
            finally:
                if host.poll() is None:
                    host.kill()
                    host.wait()
                for stream in (host.stdin, host.stdout):
                    if stream is not None and not stream.closed:
                        stream.close()

    def test_scenario_matrix_has_controls_and_defects(self):
        controls = [k for k, v in r3.SCENARIOS.items() if not v["expected_bug"]]
        defects = [k for k, v in r3.SCENARIOS.items() if v["expected_bug"]]
        self.assertGreaterEqual(len(controls), 3)
        self.assertGreaterEqual(len(defects), 4)
        self.assertIn("v1-default-unsub", defects)
        self.assertIn("v2-ephemeral-unsub", defects)
        self.assertIn("v2-persist-unsub", controls)


class EvidenceVerificationTests(unittest.TestCase):
    def test_phase3_evidence_verifies(self):
        if not (HERE / "evidence_phase3").is_dir():
            self.skipTest("evidence_phase3 not populated")
        runs, obs = verify_phase3.verify_all()
        self.assertEqual(runs, len(verify_phase3.EXPECTED_CODEX) + len(verify_phase3.EXPECTED_CLAUDE))
        self.assertGreater(obs, 30)

    def test_repository_privacy_audit(self):
        skip_dirs = {"bin", "__pycache__", ".pytest_cache", ".venv", ".git"}
        personal_rx = re.compile(
            "|".join([
                "/" + "Users/",
                "/" + "home/[a-zA-Z0-9_]+",
                "/" + "var/" + "folders",
                "/" + "private/" + "var/" + "folders",
            ])
        )
        token_rx = re.compile(
            "|".join([
                "sk" + "-ant-",
                "sk" + "-[A-Za-z0-9_-]{8,}",
                "gho" + "_[A-Za-z0-9_]+",
                "ghp" + "_[A-Za-z0-9_]+",
            ])
        )
        pid_rx = re.compile(r'"pid"\s*:\s*\d+|\bPID\s+\d+')
        host_user = Path.home().name.lower()
        hits = []
        for path in sorted(HERE.rglob("*")):
            if any(part in skip_dirs for part in path.parts) or not path.is_file():
                continue
            try:
                text = path.read_text(encoding="utf-8")
            except UnicodeDecodeError:
                continue
            rel = path.relative_to(HERE)
            for idx, line in enumerate(text.splitlines(), 1):
                if personal_rx.search(line):
                    hits.append(f"personal_path:{rel}:{idx}")
                if token_rx.search(line):
                    hits.append(f"token_prefix:{rel}:{idx}")
                if "evidence_phase3" in path.parts and path.suffix == ".json" and pid_rx.search(line):
                    hits.append(f"pid:{rel}:{idx}")
                if "upstream" in path.parts and host_user and len(host_user) >= 3 and host_user in line.lower():
                    hits.append(f"username:{rel}:{idx}")
        self.assertEqual(hits, [], f"Privacy audit hits: {hits}")

    def test_github_issue_draft_and_upstream_package(self):
        pkg = verify_phase3.verify_upstream_package()
        self.assertEqual(pkg["rows_verified"], len(verify_phase3.EXPECTED_CODEX))
        self.assertEqual(pkg["observations_verified"], 69)
        self.assertLessEqual(pkg["summary_sentences"], 3)
        self.assertEqual(pkg["bonus_paragraphs"], 1)
        self.assertEqual(pkg["privacy_hits"], 0)

    def test_phase2_evidence_unchanged(self):
        out = subprocess.check_output([sys.executable, str(HERE / "verify.py")], text=True)
        self.assertIn("Validated 17 runs and 75 observations.", out)


if __name__ == "__main__":
    unittest.main()
