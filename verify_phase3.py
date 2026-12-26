#!/usr/bin/env python3
"""Verify recorded Phase 3 macOS evidence offline without running Codex or Claude."""
import json
from pathlib import Path
import re

HERE = Path(__file__).resolve().parent
EVIDENCE = HERE / "evidence_phase3"
PINS = json.loads((HERE / "versions_phase3.json").read_text(encoding="utf-8"))

EXPECTED_CODEX = {
    "0.180.0-v2-persist-unsub",
    "0.180.0-v2-persist-observer-disconnect",
    "0.180.0-v2-ephemeral-disconnect",
    "0.180.0-v1-default-unsub",
    "0.180.0-v2-ephemeral-unsub",
    "0.180.0-v1-default-observer-disconnect",
    "0.180.0-v2-ephemeral-observer-disconnect",
    "0.180.0-v2-persist-unsub-repeat",
    "0.180.0-v1-default-unsub-repeat",
    "0.180.0-v2-ephemeral-unsub-repeat",
    "0.180.0-v2-persist-unsub-long",
    "0.180.0-v1-default-unsub-long",
    "0.180.0-v2-ephemeral-unsub-long",
    "0.179.0-v2-persist-unsub-repeat",
    "0.179.0-v1-default-unsub-repeat",
    "0.179.0-v2-ephemeral-unsub-repeat",
    "0.181.0-alpha.23-v2-persist-unsub",
    "0.181.0-alpha.23-v1-default-unsub",
}
EXPECTED_CLAUDE = {"claude-2.1.326-macos"}

FORBIDDEN_CODEX = (
    "/" + "Users/",
    "/" + "var/" + "folders",
    "/" + "private/" + "var/" + "folders",
    "sk" + "-",
    "gho" + "_",
)
FORBIDDEN_CLAUDE = FORBIDDEN_CODEX + ("sk" + "-ant-",)


def verify_upstream_package() -> dict:
    """Cross-check upstream/GITHUB_ISSUE_DRAFT.md and companion drafts against evidence."""
    upstream = HERE / "upstream"
    draft_path = upstream / "GITHUB_ISSUE_DRAFT.md"
    bonus_path = upstream / "BONUS_PLUGINS_ORPHAN_NOTE.md"
    rust_path = upstream / "codex_app_server_regression_test.rs"
    pins = json.loads((HERE / "versions_phase3.json").read_text(encoding="utf-8"))

    # 1. Regression test banner check (uncompiled draft).
    rust_lines = rust_path.read_text(encoding="utf-8").splitlines()
    assert any(
        "UNCOMPILED DRAFT — DO NOT ATTACH WITHOUT RUST CI VERIFICATION" in line
        for line in rust_lines[:2]
    ), "Missing uncompiled draft banner in codex_app_server_regression_test.rs"

    # 2. Exclusion rule and summary length check for GITHUB_ISSUE_DRAFT.md.
    draft = draft_path.read_text(encoding="utf-8")
    assert "codex_app_server_regression_test.rs" not in draft, "Draft must not reference uncompiled Rust file"
    assert "#[tokio::test]" not in draft, "Draft must not embed Rust test code"
    summary_match = re.search(r"## Summary\s+(.+?)\s+## ", draft, flags=re.DOTALL)
    assert summary_match, "Missing ## Summary section in GITHUB_ISSUE_DRAFT.md"
    summary_text = " ".join(summary_match.group(1).splitlines()).strip()
    summary_sentences = [s for s in re.split(r"(?<=[.!?])\s+", summary_text) if s.strip()]
    assert 1 <= len(summary_sentences) <= 3, f"Summary must be <= 3 sentences, got {len(summary_sentences)}"

    # 3. Bonus note single-paragraph check.
    bonus = bonus_path.read_text(encoding="utf-8")
    bonus_paragraphs = [
        p.strip()
        for p in re.split(r"\n\s*\n", bonus.strip())
        if p.strip() and not p.strip().startswith("#") and not p.strip().startswith(">")
    ]
    assert len(bonus_paragraphs) == 1, f"Bonus note must be 1 paragraph, got {len(bonus_paragraphs)}"
    for token in ("PPID=1", ".tmp/plugins-clone-*", "#47735", "#16004"):
        assert token in bonus_paragraphs[0], f"Bonus note missing {token}"

    # 4. Every version and SHA-256 in versions_phase3.json must match GITHUB_ISSUE_DRAFT.md.
    for ver, meta in pins.items():
        assert f"`codex-cli {ver}`" in draft, f"Draft missing build codex-cli {ver}"
        assert f"`{meta['binary_sha256']}`" in draft, f"Draft missing SHA-256 for {ver}"

    # 5. Parse and cross-check every Reproduction Matrix row against evidence_phase3/*.json.
    matrix_match = re.search(r"## Reproduction Matrix\s+(.+?)\s+## ", draft, flags=re.DOTALL)
    assert matrix_match, "Missing ## Reproduction Matrix section"
    table_lines = [
        line.strip() for line in matrix_match.group(1).splitlines()
        if line.strip().startswith("|")
    ]
    assert len(table_lines) >= 3, "Incomplete Reproduction Matrix table"
    data_rows = table_lines[2:]  # skip header + separator

    seen_stems = set()
    obs_total = 0
    for row in data_rows:
        cols = [c.strip().replace("`", "") for c in row.strip("|").split("|")]
        assert len(cols) == 7, f"Unexpected column count in row: {row}"
        build, scen_col, delay_col, trace_col, rss_col, state_col, exit_col = cols

        m = re.fullmatch(
            r"([a-z0-9-]+)(?:\s+(--repeat|--duration 65))?\s+\((control|defect)\)",
            scen_col,
        )
        assert m, f"Unexpected Scenario cell format: {scen_col}"
        scenario_base, flag, kind = m.groups()
        suffix = "-repeat" if flag == "--repeat" else ("-long" if flag == "--duration 65" else "")
        stem = f"{build}-{scenario_base}{suffix}"
        assert stem not in seen_stems, f"Duplicate table row for {stem}"
        seen_stems.add(stem)

        ev_path = EVIDENCE / f"{stem}.json"
        assert ev_path.is_file(), f"Missing evidence JSON for table row: {ev_path.name}"
        data = json.loads(ev_path.read_text(encoding="utf-8"))

        assert build == data["version"].removeprefix("codex-cli "), stem
        assert (kind == "defect") == data["expected_bug"], stem
        assert (flag == "--repeat") == data["repeat"], stem
        if flag == "--duration 65":
            assert data["duration_s"] == 65 and data["budget_s"] == 63, stem
            assert delay_col == "default (60 s)" and data["unload_delay_config_s"] is None, stem
        else:
            assert data["duration_s"] == 5 and data["budget_s"] == 3, stem
            assert delay_col == "0 s" and data["unload_delay_config_s"] == 0, stem

        trace = data["trace"]
        obs_total += len(trace)
        rem_actual = [r["remaining"] for r in trace]
        rem_table = [int(x.strip()) for x in trace_col.split(",")]
        assert rem_table == rem_actual, f"Trace mismatch in {stem}: {rem_table} != {rem_actual}"

        rss_kib = [r["rss_kib"] for r in trace]
        if all(k == 0 for k in rss_kib):
            rss_expected = "0.00"
        elif data["repeat"]:
            rss_expected = ", ".join(f"{k / 1024.0:.2f}" for k in rss_kib)
        elif data["duration_s"] == 65:
            assert len(set(rss_kib[:6])) == 1 and len(set(rss_kib[6:])) == 1, stem
            rss_expected = f"{rss_kib[0] / 1024.0:.2f} -> {rss_kib[-1] / 1024.0:.2f}"
        else:
            assert len(set(rss_kib)) == 1, stem
            rss_expected = f"{rss_kib[0] / 1024.0:.2f}"
        assert rss_col == rss_expected, f"RSS mismatch in {stem}: {rss_col!r} != {rss_expected!r}"

        assert state_col == trace[-1]["state"], f"State mismatch in {stem}"
        assert exit_col == data["original"]["verdict"], f"Exit verdict mismatch in {stem}"

    assert seen_stems == EXPECTED_CODEX, (
        f"Draft matrix mismatch: missing={sorted(EXPECTED_CODEX - seen_stems)} "
        f"extra={sorted(seen_stems - EXPECTED_CODEX)}"
    )
    assert f"**{len(EXPECTED_CODEX)}** controlled macOS runs (**{obs_total}** observations)" in draft, (
        "Aggregate run/observation counts mismatch in GITHUB_ISSUE_DRAFT.md"
    )
    for phrase in ("duration = 5 s", "budget = 3 s", "duration = 65 s", "budget = 63 s", "default `60 s` unload delay"):
        assert phrase in draft, f"Missing expected timing phrase in draft: {phrase}"

    # 6. Privacy audit across upstream/.
    host_user = Path.home().name.lower()
    pid_rx = re.compile(r'"pid"\s*:\s*\d+|\bPID\s+\d+|\bPPID=(?!1\b)\d+')
    for path in sorted(upstream.iterdir()):
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8")
        for forbidden in FORBIDDEN_CLAUDE:
            assert forbidden not in text, f"Privacy leak ({forbidden}) in {path.name}"
        if host_user and len(host_user) >= 3:
            assert host_user not in text.lower(), f"Host username leak in {path.name}"
        assert not pid_rx.search(text), f"Numeric PID leak in {path.name}"

    return {
        "rows_verified": len(seen_stems),
        "observations_verified": obs_total,
        "builds_verified": sorted(pins),
        "summary_sentences": len(summary_sentences),
        "bonus_paragraphs": len(bonus_paragraphs),
        "privacy_hits": 0,
    }


def verify_all() -> tuple[int, int]:
    if not __debug__:
        raise SystemExit("Run verify_phase3.py without Python optimization (-O)")
    pins = json.loads((HERE / "versions_phase3.json").read_text(encoding="utf-8"))
    files = sorted(EVIDENCE.glob("*.json"))
    stems = {p.stem for p in files}
    expected = EXPECTED_CODEX | EXPECTED_CLAUDE
    if stems != expected:
        missing = sorted(expected - stems)
        extra = sorted(stems - expected)
        raise SystemExit(f"Evidence mismatch: missing={missing} extra={extra}")

    total_obs = 0
    for name in sorted(EXPECTED_CODEX):
        data = json.loads((EVIDENCE / f"{name}.json").read_text(encoding="utf-8"))
        matches = [v for v in sorted(pins, key=len, reverse=True) if name.startswith(v + "-")]
        assert matches, f"Unknown version prefix in {name}"
        version = matches[0]
        assert data["version"] == f"codex-cli {version}", name
        assert data["platform"] == "darwin", name
        assert data["binary_sha256"] == pins[version]["binary_sha256"], name
        assert data["original_exit"] == 0, name
        assert data["original"]["command_exit"] == 0, name
        assert data["original"]["descendants"], name
        assert data["original"]["verdict"] == "none_observed", name
        assert not data["helper_alive_after_shutdown"], name

        raw_text = json.dumps(data)
        for forbidden in FORBIDDEN_CODEX:
            assert forbidden not in raw_text, f"Privacy leak ({forbidden}) in {name}"

        trace = data["trace"]
        assert trace, f"Empty trace in {name}"
        is_bug = data["expected_bug"]
        is_repeat = data["repeat"]
        is_long = name.endswith("-long")

        for i, row in enumerate(trace):
            total_obs += 1
            assert row["probe_match"], f"probe_match false in {name} idx={i}: {row}"
            if is_repeat:
                exp = (i + 1) if is_bug else 0
                assert row["remaining"] == exp, f"{name} cycle {i+1}: {row}"
                assert row["helpers_alive_ps"] == exp, f"{name} cycle {i+1}: {row}"
                assert row["children_loaded"] == exp, f"{name} cycle {i+1}: {row}"
                assert row["parents_loaded"] == 0, f"{name} cycle {i+1}: {row}"
                assert row["threads_loaded"] == exp, f"{name} cycle {i+1}: {row}"
                expected_state = "over_budget" if (exp > 0 and row["wait_s"] >= data["budget_s"]) else (
                    "waiting" if exp > 0 else "released"
                )
                assert row["state"] == expected_state, f"{name} cycle {i+1}: {row}"
            elif is_long:
                assert data["unload_delay_config_s"] is None, name
                if row["time_s"] < 59.5:
                    assert row["remaining"] == 2, f"{name} pre-60s: {row}"
                    assert row["parent_loaded"] and row["child_loaded"] == 1, row
                    assert row["state"] == "waiting", row
                else:
                    assert not row["parent_loaded"], f"{name} parent stayed loaded past 60s: {row}"
                    exp = 1 if is_bug else 0
                    assert row["remaining"] == exp == row["helpers_alive_ps"] == row["child_loaded"], row
                    expected_state = "over_budget" if (exp > 0 and row["time_s"] >= data["budget_s"]) else (
                        "waiting" if exp > 0 else "released"
                    )
                    assert row["state"] == expected_state, row
            else:
                # Single short run with delay=0.
                assert data["unload_delay_config_s"] == 0, name
                exp = 1 if is_bug else 0
                if row["time_s"] >= 1.5:
                    assert not row["parent_loaded"], f"{name}: {row}"
                    assert row["remaining"] == exp == row["helpers_alive_ps"] == row["child_loaded"], row
                if row["time_s"] >= data["budget_s"]:
                    expected_state = "over_budget" if is_bug else "released"
                    assert row["state"] == expected_state, f"{name}: {row}"
        summary = " ".join(str(r["remaining"]) for r in trace)
        print(f"{name}: {summary} (exit_check={data['original']['verdict']})")

    claude = json.loads((EVIDENCE / "claude-2.1.326-macos.json").read_text(encoding="utf-8"))
    claude_text = json.dumps(claude)
    for forbidden in FORBIDDEN_CLAUDE:
        assert forbidden not in claude_text, f"Privacy leak ({forbidden}) in claude evidence"
    assert claude["tool"] == "claude-code" and claude["platform"] == "darwin"
    assert claude["oneshot"]["probes_alive_after_exit"] == 0
    if claude["oneshot"]["original"] is not None:
        assert claude["oneshot"]["original"]["verdict"] == "none_observed"
    print(
        f"claude-2.1.326-macos: oneshot_exit={claude['oneshot']['wrapper_exit']} "
        f"handshakes={claude['oneshot']['probe_handshakes']} "
        f"stream_turns={claude['stream_json'].get('turns_completed', 0)}"
    )

    print(
        f"Validated {len(EXPECTED_CODEX)} Codex macOS runs ({total_obs} observations) "
        f"+ 1 Claude Code macOS run. All services exited with zero observed survivors."
    )
    pkg = verify_upstream_package()
    print(
        f"Cross-checked upstream/GITHUB_ISSUE_DRAFT.md: "
        f"{pkg['rows_verified']} rows, {pkg['observations_verified']} observations, "
        f"{pkg['summary_sentences']} summary sentences, {pkg['privacy_hits']} privacy hits."
    )
    return len(EXPECTED_CODEX) + 1, total_obs


if __name__ == "__main__":
    verify_all()
