# WhyIsItSlow

Zero-dependency live process-tree and AI-agent leak detector for macOS and Linux (`why scan`, `why check`, `why mcp`).

No `psutil`, no `sudo`, no third-party runtime dependencies — Python 3.10+ standard library only.

## Quickstart

Run a pinned, read-only ambient leak scan via PyPI:

```sh
uvx whyisitslow==0.1.1 scan --markdown --redact-pids
```

Or run from a pinned Git tag (you can substitute a full 40-character commit SHA for `@v0.1.1`):

```sh
uvx --from git+https://github.com/dexflex66/WhyIsItSlow@v0.1.1 whyisitslow scan
```

Install globally with `pipx` (exposes both `why` and `whyisitslow`):

```sh
pipx install whyisitslow==0.1.1
```

Run a strict JSON ambient scan for CI or scripts:

```sh
why scan --json --strict --fail-on high
```

Check whether a command leaves surviving helper processes on exit:

```sh
why check --strict --grace 2 -- <command> [args...]
```

### MCP Server (`why mcp`)

Expose the strictly read-only `scan_leaks` tool (`readOnlyHint: true`, `destructiveHint: false`, `openWorldHint: false`) over stdio JSON-RPC 2.0:

```json
{
  "mcpServers": {
    "whyisitslow": {
      "command": "uvx",
      "args": ["whyisitslow==0.1.1", "mcp"]
    }
  }
}
```

**Security model:** `why mcp` is **read-only by default** — it exposes only `scan_leaks` and rejects calls to `check_command`. Because `check_command` executes an arbitrary argv array (`shell=False`, bounded `timeout_s <= 30`, process-group cleanup), it is annotated `readOnlyHint: false`, `destructiveHint: true`, `openWorldHint: true` and stays disabled unless explicitly opted in:

- Enable with `--allow-check-command` (or env `WHYISITSLOW_MCP_ALLOW_CHECK_COMMAND=1`).
- Force-disable even if the env var is set with `--disable-check-command`.
- Restrict allowed executables with repeatable `--allow-command <executable>` (or comma-separated env `WHYISITSLOW_MCP_COMMAND_ALLOWLIST`).

[![dexflex66/WhyIsItSlow MCP server](https://glama.ai/mcp/servers/dexflex66/WhyIsItSlow/badges/score.svg)](https://glama.ai/mcp/servers/dexflex66/WhyIsItSlow)

Listed on the [Glama MCP Directory](https://glama.ai/mcp/servers/dexflex66/WhyIsItSlow), where you can browse tool schemas, check its quality score, and test it with [MCP Inspector](https://glama.ai/mcp/inspector).

### Exit Codes

- `0` — clean (or advisory mode without `--strict`)
- `3` — leak or surviving descendant detected under `--strict` / `--fail-on-survivors`
- `4` — inconclusive observation (e.g., command or expected helper exited between samples)
- `2` — invalid arguments or unsupported environment

## Example Output (`why scan --markdown --redact-pids`)

Synthetic fixture illustrating redacted output across duplicate live MCP helpers, an orphaned WebSocket agent server, and a detached dev server:

```markdown
# WhyIsItSlow Ambient Leak Scan

Platform `darwin` | Read-only | Settle `0 ms` | Min age `5 s` | Redacted `yes` | PIDs redacted `yes`

**High:** 2 | **Medium:** 1 | **Total Leak RSS:** 118.00 MiB | **Settled:** 9 | **Excluded:** 1 | **Build caches seen:** 0

| Severity | Rule | PID | Parent | Age | RSS (MiB) | Details / Command |
|---|---|---|---|---|---:|---|
| **HIGH** | `duplicate_live_helpers` | `P4` | `P3` | 30m 00s | 68.00 | 4x duplicates (P4, P5, P6, P7; 3 excess, reclaimable ~48.00 MiB): `python3 ~/workspace/docs-mcp/server.py --stdio` |
| **HIGH** | `orphaned_stdio_helper` | `P1` | `init(1)` | 04h 00m 00s | 36.00 | orphaned agent/WebSocket server: `~/.local/bin/codex app-server --listen ws://127.0.0.1:61200` |
| **MEDIUM** | `detached_dev_runtime` | `P2` | `init(1)` | 01h 00m 00s | 14.00 | `node ~/workspace/web/node_modules/.bin/vite` |

Read-only scan: no processes were signaled. Summed RSS may double-count shared pages.
```

For `duplicate_live_helpers` (`N >= 2`), reclaimable RSS is reported conservatively as `sum(rss) - max(rss)` — the resident memory of the `N - 1` excess copies when keeping one active helper. Privacy redaction is enabled by default (replacing home paths with `~`, temp buckets with `<TMPDIR>`, secret-shaped flags/tokens with `<REDACTED>`, and PIDs with deterministic labels `P1`, `P2`, ... when `--redact-pids` or file output is requested).

## Case Study #1 — OpenAI Codex Subagent Auto-Subscription Leak

Upstream issue: [openai/codex#70920](https://github.com/openai/codex/issues/70920) *(local reproduction draft: [`upstream/GITHUB_ISSUE_DRAFT.md`](upstream/GITHUB_ISSUE_DRAFT.md))*.

Across **18 controlled macOS (`darwin-arm64`) runs (69 observations)** on official `codex-cli 0.179.0`, `0.180.0`, and `0.181.0-alpha.23` binaries (with the same condition observed on `openai/codex` `main` commit `2c3aa99b28a441c46d5ccff3deb0e794d7cef93b` on `2026-12-26`), default Codex (`multi_agent_v2 = false`) and ephemeral Multi-Agent V2 (`multi_agent_v2 = true`, `ephemeral = true`) retain spawned subagent threads and their stdio MCP helpers after parent unload:

| Build | Scenario | Delay | Helpers After Unload | Probe RSS (MiB) | Live Verdict | Exit-Only Verdict |
|---|---|---:|---|---:|---|---|
| `0.180.0` | `v2-persist-unsub --repeat` (control) | `0 s` | `0, 0, 0` | `0.00` | `released` (exit `0`) | `none_observed` |
| `0.180.0` | `v1-default-unsub --repeat` (defect) | `0 s` | `1, 2, 3` | `11.33, 22.77, 34.31` | `over_budget` (exit `3`) | `none_observed` |
| `0.180.0` | `v2-ephemeral-unsub --repeat` (defect) | `0 s` | `1, 2, 3` | `11.44, 22.75, 34.16` | `over_budget` (exit `3`) | `none_observed` |
| `0.180.0` | `v2-persist-unsub --duration 65` (control) | default (`60 s`) | `2, 2, 2, 2, 2, 2, 0, 0` | `24.64 -> 0.00` | `released` (exit `0`) | `none_observed` |
| `0.180.0` | `v1-default-unsub --duration 65` (defect) | default (`60 s`) | `2, 2, 2, 2, 2, 2, 1, 1` | `24.23 -> 11.67` | `over_budget` (exit `3`) | `none_observed` |
| `0.180.0` | `v2-ephemeral-unsub --duration 65` (defect) | default (`60 s`) | `2, 2, 2, 2, 2, 2, 1, 1` | `25.00 -> 12.19` | `over_budget` (exit `3`) | `none_observed` |
| `0.179.0` | `v1-default-unsub --repeat` (defect) | `0 s` | `1, 2, 3` | `12.23, 23.80, 35.09` | `over_budget` (exit `3`) | `none_observed` |
| `0.181.0-alpha.23` | `v2-persist-unsub` (control) | `0 s` | `0, 0, 0` | `0.00` | `released` (exit `0`) | `none_observed` |
| `0.181.0-alpha.23` | `v1-default-unsub` (defect) | `0 s` | `1, 1, 1` | `11.11` | `over_budget` (exit `3`) | `none_observed` |

**Why exit-only checks miss it:** When `app-server` itself exits, `shutdown_threads()` terminates the retained subagents, so exit-only checks report `none_observed` (`0` survivors). Live checkpointing catches the `over_budget` accumulation while the service remains running.

**Root cause pointer:** PR `#67290` (`a03d1f5990`) switched auto-attached subagent listeners in `codex-rs/app-server/src/request_processors/thread_lifecycle.rs` (`start_listener`) to `SubscriptionRetention::InheritFromAncestors(&ancestors)` only when `created && is_v2_child && !config_snapshot.ephemeral`. Default Codex (`multi_agent_v1`) and ephemeral MAv2 children fall back to `SubscriptionRetention::Retain`, keeping the subagent owned past parent unload.

**Historical baseline (Phase 2, Linux x86-64):** All `17` runs (`75` observations) reproducing [OpenAI Codex #16660](https://github.com/openai/codex/issues/16660) (`0.117.0` retaining `1, 2, 3` helpers vs. `0.120.0` releasing `0, 0, 0`) remain preserved in `evidence/` and verified by `verify.py`.

## Single-Agent Baseline Control & Scope

- **Claude Code `2.1.326` (macOS `darwin-arm64`):** Evaluated strictly as a **single-agent MCP lifecycle control** (`--bare --strict-mcp-config --no-session-persistence` against a loopback mock server; `evidence_phase3/claude-2.1.326-macos.json`). One-shot `-p` exited `0` with `0` surviving probes, and persistent two-turn `stream-json` reused a single MCP probe and exited `0` on stdin EOF. This is **not** a multi-agent subagent parity benchmark.
- **Secondary observation:** See [`upstream/BONUS_PLUGINS_ORPHAN_NOTE.md`](upstream/BONUS_PLUGINS_ORPHAN_NOTE.md) for the separate orphaned `plugins.git` clone note (`#47735` / `#16004`).

## Post-v0.1 Roadmap

- Longitudinal RSS drift snapshots for detecting slow in-process growth across multi-hour agent sessions.
- Opt-in host CPU and thermal throttling correlation alongside process-tree diagnostics.
- Separate mobile/device power trace adapters (e.g., PowerTrace and battery/thermal workflows) outside the core stdlib CLI.

## Reproducibility & Verification

```sh
python3 scripts/release_audit.py
python3 verify.py
python3 verify_phase3.py
python3 -W error::ResourceWarning -m unittest discover -v
pytest -p no:cacheprovider -v
```

Optional live Codex harness reproduction on macOS (`darwin-arm64`) — note that the `whyisitslow` CLI/package itself has zero runtime dependencies, while `requirements.txt` (`websockets==16.0`) is solely for the offline Phase 3 `codex app-server` WebSocket reproduction harness:

```sh
python3 -m pip install -r requirements.txt
python3 fetch_phase3.py 0.180.0
python3 reproduce_phase3.py bin/0.180.0-darwin-arm64/codex \
  --scenario v1-default-unsub --delay 0 --duration 5 --budget 3 --strict
```

## License

MIT — see [`LICENSE`](LICENSE).
